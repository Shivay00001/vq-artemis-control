#!/usr/bin/env python3
"""
ARTEMIS Control — a small, safety-first control panel for the ARTEMIS CLI.

Python standard library only. No pip dependencies.

Safety model (fail closed, in this order):
  1. Token gate      — POST /api/run requires header X-Control-Token matching
                       the CONTROL_TOKEN environment variable (401 otherwise,
                       including when CONTROL_TOKEN is not configured).
  2. Approval gate   — the JSON body must contain "approved": true (403 otherwise).
  3. Validation      — instruction length limits + profile allowlist (400).
  4. Blocklist       — destructive / money instructions are refused (422)
                       and are never executed, in any mode.
  5. Rate limit      — max 6 accepted runs per rolling hour (429).
  6. Single-run lock — one run at a time (409 while busy).
  7. Dry-run default — DRY_RUN=1 (default) echoes the exact command instead
                       of executing it. Live execution is opt-in only.

Execution safety: subprocess is always called with a list argv and
shell=False, so instruction text can never become shell syntax.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

BASE_DIR = Path(__file__).resolve().parent
INDEX_FILE = BASE_DIR / "index.html"

DEFAULT_PORT = 8765
DEFAULT_HOST = "127.0.0.1"
DEFAULT_ARTEMIS_CLI = "~/workspace/artemis-venv/bin/artemis"

ALLOWED_PROFILES = ("flash", "pro")
MIN_INSTRUCTION_LEN = 3
MAX_INSTRUCTION_LEN = 500
MAX_BODY_BYTES = 16 * 1024
MAX_OUTPUT_CHARS = 4000
RATE_LIMIT_RUNS = 6
RATE_LIMIT_WINDOW_SECONDS = 3600
MAX_HISTORY_RUNS = 100
MAX_LOG_ENTRIES = 200
STATUS_CHECK_TIMEOUT = 3  # seconds, per external check

# Destructive / money-moving instructions are refused outright (422).
# Word-boundary patterns so safe words like "formatted text" reading tasks
# still get blocked only when the destructive verb itself appears; when in
# doubt we block — a false block costs a rephrase, a false allow can cost data.
BLOCKLIST: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bdelete\b", re.I), "deleting data"),
    (re.compile(r"\berase\b", re.I), "erasing data"),
    (re.compile(r"\buninstall\b", re.I), "uninstalling apps"),
    (re.compile(r"\bfactory\s+reset\b", re.I), "factory reset"),
    (re.compile(r"\bformat\b", re.I), "formatting storage"),
    (re.compile(r"\bwipe\b", re.I), "wiping data"),
    (re.compile(r"\bpay\b", re.I), "making a payment"),
    (re.compile(r"\bpayment\b", re.I), "making a payment"),
    (re.compile(r"\bpurchase\b", re.I), "making a purchase"),
    (re.compile(r"\bbuy\b", re.I), "making a purchase"),
    (re.compile(r"\bsend\s+money\b", re.I), "sending money"),
    (re.compile(r"\btransfer\b", re.I), "transferring money or data"),
)


# --------------------------------------------------------------------------
# Configuration (read dynamically so env changes/tests take effect)
# --------------------------------------------------------------------------

def control_token() -> str:
    return os.environ.get("CONTROL_TOKEN", "")


def dry_run_enabled() -> bool:
    # Default ON. Only an explicit false-y value turns live execution on.
    raw = os.environ.get("DRY_RUN", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def artemis_cli_path() -> str:
    raw = os.environ.get("ARTEMIS_CLI", DEFAULT_ARTEMIS_CLI).strip()
    return os.path.expanduser(raw or DEFAULT_ARTEMIS_CLI)


def runs_file_path() -> Path:
    raw = os.environ.get("RUNS_FILE", "").strip()
    if raw:
        return Path(os.path.expanduser(raw))
    return BASE_DIR / "runs.json"


def run_timeout_seconds() -> int:
    try:
        value = int(os.environ.get("ARTEMIS_TIMEOUT", "600"))
    except ValueError:
        value = 600
    return max(10, min(value, 3600))


def build_command(instruction: str, profile: str) -> list[str]:
    """Argv list form only — instruction stays one argument, never shell syntax."""
    return [artemis_cli_path(), "run", instruction, "--profile", profile]


def blocklist_reason(instruction: str) -> str | None:
    for pattern, reason in BLOCKLIST:
        if pattern.search(instruction):
            return reason
    return None


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# Shared state
# --------------------------------------------------------------------------

class AppState:
    def __init__(self) -> None:
        self.run_lock = threading.Lock()
        self.logs: deque[dict] = deque(maxlen=MAX_LOG_ENTRIES)
        self.rate_timestamps: deque[float] = deque()
        self._mutex = threading.Lock()

    def reset(self) -> None:
        """Used by tests; also safe to call at startup."""
        with self._mutex:
            self.logs.clear()
            self.rate_timestamps.clear()

    def log(self, level: str, message: str) -> None:
        entry = {"ts": utc_now_iso(), "level": level, "message": message[:500]}
        with self._mutex:
            self.logs.append(entry)

    def get_logs(self) -> list[dict]:
        with self._mutex:
            return list(self.logs)

    def rate_limit_status(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        with self._mutex:
            self._prune_rate(now)
            used = len(self.rate_timestamps)
        return {
            "limit": RATE_LIMIT_RUNS,
            "used": used,
            "remaining": max(0, RATE_LIMIT_RUNS - used),
            "window_seconds": RATE_LIMIT_WINDOW_SECONDS,
        }

    def try_consume_rate_slot(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self._mutex:
            self._prune_rate(now)
            if len(self.rate_timestamps) >= RATE_LIMIT_RUNS:
                return False
            self.rate_timestamps.append(now)
            return True

    def _prune_rate(self, now: float) -> None:
        cutoff = now - RATE_LIMIT_WINDOW_SECONDS
        while self.rate_timestamps and self.rate_timestamps[0] <= cutoff:
            self.rate_timestamps.popleft()


STATE = AppState()


# --------------------------------------------------------------------------
# Run history persistence (runs.json, atomic replace, capped)
# --------------------------------------------------------------------------

_history_mutex = threading.Lock()


def load_runs() -> list[dict]:
    path = runs_file_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)][-MAX_HISTORY_RUNS:]


def append_run(record: dict) -> None:
    with _history_mutex:
        runs = load_runs()
        runs.append(record)
        runs = runs[-MAX_HISTORY_RUNS:]
        path = runs_file_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(runs, indent=2), encoding="utf-8")
        os.replace(tmp, path)  # atomic on POSIX


# --------------------------------------------------------------------------
# Real environment checks for /api/status (subprocess, hard timeouts)
# --------------------------------------------------------------------------

def check_artemis_cli() -> dict:
    path = artemis_cli_path()
    present = os.path.isfile(path)
    executable = present and os.access(path, os.X_OK)
    return {"path": path, "present": present, "executable": executable}


def check_adb_and_device() -> dict:
    adb_path = shutil.which("adb")
    result = {
        "adb": {"present": adb_path is not None, "path": adb_path or ""},
        "device": {"connected": False, "count": 0, "devices": []},
    }
    if not adb_path:
        return result
    try:
        proc = subprocess.run(
            [adb_path, "devices"],
            shell=False,
            capture_output=True,
            text=True,
            timeout=STATUS_CHECK_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired):
        return result
    devices = []
    for line in proc.stdout.splitlines()[1:]:  # skip "List of devices attached"
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            devices.append(parts[0])
    result["device"] = {
        "connected": len(devices) > 0,
        "count": len(devices),
        "devices": devices,
    }
    return result


def status_payload() -> dict:
    adb_info = check_adb_and_device()
    return {
        "artemis_cli": check_artemis_cli(),
        "adb": adb_info["adb"],
        "device": adb_info["device"],
        "dry_run": dry_run_enabled(),
        "profiles": list(ALLOWED_PROFILES),
        "rate_limit": STATE.rate_limit_status(),
        "running": STATE.run_lock.locked(),
        "server_time": utc_now_iso(),
    }


# --------------------------------------------------------------------------
# Run execution
# --------------------------------------------------------------------------

def execute_run(instruction: str, profile: str) -> dict:
    """Execute (or dry-run echo) one approved instruction. Caller holds lock."""
    command = build_command(instruction, profile)
    started = time.monotonic()
    record: dict = {
        "id": uuid.uuid4().hex[:12],
        "ts": utc_now_iso(),
        "instruction": instruction,
        "profile": profile,
        "dry_run": dry_run_enabled(),
        "command": shlex.join(command),
    }

    if record["dry_run"]:
        record.update(
            status="dry-run",
            exit_code=0,
            output=(
                "[DRY-RUN] No command was executed. "
                f"Would run: {shlex.join(command)}"
            ),
        )
        STATE.log("info", f"Dry-run echoed: {shlex.join(command)}")
    else:
        STATE.log("info", f"Running: {shlex.join(command)}")
        try:
            proc = subprocess.run(
                command,
                shell=False,
                capture_output=True,
                text=True,
                timeout=run_timeout_seconds(),
            )
            output = (proc.stdout or "") + (proc.stderr or "")
            record.update(
                status="completed" if proc.returncode == 0 else "failed",
                exit_code=proc.returncode,
                output=output[-MAX_OUTPUT_CHARS:],
            )
            STATE.log(
                "info" if proc.returncode == 0 else "error",
                f"Run {record['id']} finished with exit code {proc.returncode}.",
            )
        except subprocess.TimeoutExpired:
            record.update(
                status="timeout",
                exit_code=None,
                output=f"Timed out after {run_timeout_seconds()} seconds.",
            )
            STATE.log("error", f"Run {record['id']} timed out.")
        except OSError as exc:
            record.update(status="failed", exit_code=None, output=str(exc))
            STATE.log("error", f"Run {record['id']} could not start: {exc}")

    record["duration_ms"] = int((time.monotonic() - started) * 1000)
    append_run(record)
    return record


# --------------------------------------------------------------------------
# HTTP handler
# --------------------------------------------------------------------------

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "connect-src 'self'; base-uri 'none'; form-action 'self'"
    ),
}


class Handler(BaseHTTPRequestHandler):
    server_version = "ArtemisControl/1.0"

    # Quieter logs; our own ring buffer is the log panel source.
    def log_message(self, fmt: str, *args) -> None:  # noqa: A002
        pass

    # -- helpers -----------------------------------------------------------
    def _send(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in SECURITY_HEADERS.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, code: int, payload: dict) -> None:
        self._send(code, json.dumps(payload).encode("utf-8"), "application/json")

    def _error(self, code: int, message: str, **extra) -> None:
        payload = {"ok": False, "error": message}
        payload.update(extra)
        self._send_json(code, payload)

    # -- routing -----------------------------------------------------------
    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            try:
                body = INDEX_FILE.read_bytes()
            except OSError:
                self._error(500, "Dashboard file (index.html) is missing.")
                return
            self._send(200, body, "text/html; charset=utf-8")
        elif path == "/api/status":
            self._send_json(200, {"ok": True, **status_payload()})
        elif path == "/api/logs":
            self._send_json(200, {"ok": True, "logs": STATE.get_logs()})
        elif path == "/api/runs":
            runs = list(reversed(load_runs()))  # newest first
            self._send_json(200, {"ok": True, "runs": runs})
        else:
            self._error(404, "Not found.")

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path != "/api/run":
            self._error(404, "Not found.")
            return
        self._handle_run()

    def _handle_run(self) -> None:
        # 1) Token gate (fail closed when CONTROL_TOKEN is unset).
        expected = control_token()
        provided = self.headers.get("X-Control-Token", "")
        if not expected or not provided or not hmac.compare_digest(provided, expected):
            STATE.log("warn", "Run rejected: missing or invalid control token.")
            self._error(401, "Missing or invalid control token.")
            return

        # Parse body with a hard size cap.
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY_BYTES:
            self._error(400, "Request body missing or too large.")
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._error(400, "Request body must be valid JSON.")
            return
        if not isinstance(payload, dict):
            self._error(400, "Request body must be a JSON object.")
            return

        # 2) Approval gate — explicit human approval per run.
        if payload.get("approved") is not True:
            STATE.log("warn", "Run rejected: approval checkbox not confirmed.")
            self._error(403, "Approval required: confirm you approve this run.")
            return

        # 3) Validation.
        instruction = payload.get("instruction")
        profile = payload.get("profile", "flash")
        if not isinstance(instruction, str) or not instruction.strip():
            self._error(400, "Instruction is required.", field="instruction")
            return
        instruction = instruction.strip()
        if len(instruction) < MIN_INSTRUCTION_LEN:
            self._error(400, "Instruction is too short.", field="instruction")
            return
        if len(instruction) > MAX_INSTRUCTION_LEN:
            self._error(
                400,
                f"Instruction is too long (max {MAX_INSTRUCTION_LEN} characters).",
                field="instruction",
            )
            return
        if profile not in ALLOWED_PROFILES:
            self._error(
                400,
                f"Profile must be one of: {', '.join(ALLOWED_PROFILES)}.",
                field="profile",
            )
            return

        # 4) Blocklist — never executed, in any mode including dry-run echo
        #    of a destructive command is refused so it cannot be rehearsed
        #    into a habit.
        reason = blocklist_reason(instruction)
        if reason:
            STATE.log("warn", f"Run blocked ({reason}): {instruction[:120]}")
            self._error(
                422,
                f"Blocked: this instruction involves {reason}. "
                "Destructive and money-moving instructions are never run from here.",
                field="instruction",
            )
            return

        # Live mode needs the CLI present; dry-run works without it so the
        # panel can be reviewed before installation finishes.
        if not dry_run_enabled() and not check_artemis_cli()["executable"]:
            self._error(
                503,
                f"ARTEMIS CLI not found or not executable at {artemis_cli_path()}.",
            )
            return

        # 5) Single-run lock (checked before consuming a rate slot).
        if not STATE.run_lock.acquire(blocking=False):
            self._error(409, "Another run is already in progress. Wait for it to finish.")
            return
        try:
            # 6) Rate limit.
            if not STATE.try_consume_rate_slot():
                STATE.log("warn", "Run rejected: hourly rate limit reached.")
                self._error(
                    429,
                    f"Rate limit reached: max {RATE_LIMIT_RUNS} runs per hour.",
                )
                return
            record = execute_run(instruction, profile)
        finally:
            STATE.run_lock.release()

        self._send_json(200, {"ok": True, "run": record})


def create_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), Handler)


def main() -> None:
    host = os.environ.get("HOST", DEFAULT_HOST)
    try:
        port = int(os.environ.get("PORT", str(DEFAULT_PORT)))
    except ValueError:
        port = DEFAULT_PORT
    server = create_server(host, port)
    mode = "DRY-RUN (no execution)" if dry_run_enabled() else "LIVE execution"
    STATE.log("info", f"ARTEMIS Control started on http://{host}:{port} — {mode}.")
    print(f"ARTEMIS Control: http://{host}:{port}  [{mode}]")
    if not control_token():
        print("WARNING: CONTROL_TOKEN is not set — runs will be rejected (401) until it is.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
