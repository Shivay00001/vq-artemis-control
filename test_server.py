#!/usr/bin/env python3
"""Stdlib unittest suite for ARTEMIS Control. Run: python3 -m unittest -v"""

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import server

TEST_TOKEN = "test-token-not-a-real-secret"


class ArtemisControlTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.runs_file = str(Path(cls.tmp.name) / "runs.json")
        os.environ["CONTROL_TOKEN"] = TEST_TOKEN
        os.environ["DRY_RUN"] = "1"
        os.environ["RUNS_FILE"] = cls.runs_file
        os.environ["ARTEMIS_CLI"] = "/nonexistent/artemis"
        cls.httpd = server.create_server("127.0.0.1", 0)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def setUp(self):
        server.STATE.reset()
        os.environ["CONTROL_TOKEN"] = TEST_TOKEN
        os.environ["DRY_RUN"] = "1"
        if os.path.exists(self.runs_file):
            os.remove(self.runs_file)

    # -- helpers -----------------------------------------------------------
    def request(self, method, path, body=None, token=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if token is not None:
            req.add_header("X-Control-Token", token)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode()
                return resp.status, (json.loads(raw) if raw.startswith("{") else raw)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode()
            return exc.code, (json.loads(raw) if raw.startswith("{") else raw)

    def do_run(self, instruction="Open Settings and tell me the battery level",
            profile="flash", approved=True, token=TEST_TOKEN):
        return self.request(
            "POST", "/api/run",
            {"instruction": instruction, "profile": profile, "approved": approved},
            token=token,
        )

    # -- dashboard + status -------------------------------------------------
    def test_dashboard_served_with_dry_run_badge(self):
        code, body = self.request("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("ARTEMIS Control", body)
        self.assertIn("DRY-RUN", body)

    def test_status_shape(self):
        code, data = self.request("GET", "/api/status")
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        for key in ("artemis_cli", "adb", "device", "dry_run",
                    "profiles", "rate_limit", "running", "server_time"):
            self.assertIn(key, data)
        self.assertIn("present", data["artemis_cli"])
        self.assertIn("executable", data["artemis_cli"])
        self.assertIn("connected", data["device"])
        self.assertTrue(data["dry_run"])  # dry-run is the default
        self.assertEqual(data["profiles"], ["flash", "pro"])
        self.assertEqual(data["rate_limit"]["limit"], 6)

    def test_unknown_route_404(self):
        code, _ = self.request("GET", "/nope")
        self.assertEqual(code, 404)

    # -- token + approval gates ---------------------------------------------
    def test_missing_token_401(self):
        code, data = self.do_run(token=None)
        self.assertEqual(code, 401)
        self.assertFalse(data["ok"])

    def test_wrong_token_401(self):
        code, _ = self.do_run(token="wrong-token")
        self.assertEqual(code, 401)

    def test_unconfigured_server_token_fails_closed_401(self):
        os.environ["CONTROL_TOKEN"] = ""
        code, _ = self.do_run(token="anything")
        self.assertEqual(code, 401)

    def test_missing_approval_403(self):
        code, data = self.do_run(approved=False)
        self.assertEqual(code, 403)
        self.assertIn("Approval", data["error"])

    def test_approval_must_be_boolean_true(self):
        code, _ = self.do_run(approved="yes")
        self.assertEqual(code, 403)

    # -- validation -----------------------------------------------------------
    def test_empty_instruction_400(self):
        code, data = self.do_run(instruction="   ")
        self.assertEqual(code, 400)
        self.assertEqual(data["field"], "instruction")

    def test_too_long_instruction_400(self):
        code, _ = self.do_run(instruction="Open Settings " + "x" * 600)
        self.assertEqual(code, 400)

    def test_invalid_profile_400(self):
        code, data = self.do_run(profile="ultra")
        self.assertEqual(code, 400)
        self.assertEqual(data["field"], "profile")

    # -- blocklist -------------------------------------------------------------
    def test_blocklist_refuses_destructive_and_money(self):
        for instruction in (
            "Delete all photos",
            "Uninstall WhatsApp",
            "Do a factory reset",
            "Format the SD card",
            "Wipe the phone",
            "Pay the electricity bill",
            "Purchase this item",
            "Send money to Ravi",
            "Transfer 500 rupees",
        ):
            with self.subTest(instruction=instruction):
                code, data = self.do_run(instruction=instruction)
                self.assertEqual(code, 422)
                self.assertIn("Blocked", data["error"])
        # Nothing was recorded as a run.
        code, data = self.request("GET", "/api/runs")
        self.assertEqual(data["runs"], [])

    def test_safe_instruction_not_blocked(self):
        code, _ = self.do_run("Open Settings and tell me the battery level")
        self.assertEqual(code, 200)

    # -- dry-run -----------------------------------------------------------------
    def test_dry_run_echoes_command_without_executing(self):
        code, data = self.do_run()
        self.assertEqual(code, 200)
        run = data["run"]
        self.assertTrue(run["dry_run"])
        self.assertEqual(run["status"], "dry-run")
        self.assertIn("[DRY-RUN]", run["output"])
        self.assertIn("--profile flash", run["output"])
        # History persisted to runs.json and served newest-first.
        self.assertTrue(os.path.exists(self.runs_file))
        code, history = self.request("GET", "/api/runs")
        self.assertEqual(len(history["runs"]), 1)
        self.assertEqual(history["runs"][0]["id"], run["id"])

    def test_pro_profile_accepted(self):
        code, data = self.do_run(profile="pro")
        self.assertEqual(code, 200)
        self.assertIn("--profile pro", data["run"]["output"])

    # -- injection safety ---------------------------------------------------------
    def test_command_is_argv_list_instruction_is_single_arg(self):
        evil = "Open Settings; rm -rf / $(touch /tmp/pwned) `id`"
        command = server.build_command(evil, "flash")
        self.assertIsInstance(command, list)
        self.assertEqual(command[1], "run")
        self.assertEqual(command[2], evil)  # one argument, never shell syntax
        self.assertEqual(command[3:], ["--profile", "flash"])

    def test_injection_instruction_only_echoed_in_dry_run(self):
        marker = Path(self.tmp.name) / "pwned"
        code, data = self.do_run(
            instruction=f"Open Settings $(touch {marker}) ; echo hacked"
        )
        self.assertEqual(code, 200)
        self.assertEqual(data["run"]["status"], "dry-run")
        self.assertFalse(marker.exists())

    # -- rate limit + lock ---------------------------------------------------------
    def test_rate_limit_six_per_hour(self):
        for i in range(6):
            code, _ = self.do_run(instruction=f"Open Settings and read item {i}")
            self.assertEqual(code, 200)
        code, data = self.do_run(instruction="Open Settings and read one more")
        self.assertEqual(code, 429)
        self.assertIn("Rate limit", data["error"])

    def test_single_run_lock_409(self):
        self.assertTrue(server.STATE.run_lock.acquire(blocking=False))
        try:
            code, _ = self.do_run()
            self.assertEqual(code, 409)
        finally:
            server.STATE.run_lock.release()

    # -- logs -----------------------------------------------------------------------
    def test_logs_record_rejections_and_runs(self):
        self.do_run(token=None)          # 401, logged
        self.do_run()                    # dry-run, logged
        code, data = self.request("GET", "/api/logs")
        self.assertEqual(code, 200)
        messages = " ".join(entry["message"] for entry in data["logs"])
        self.assertIn("invalid control token", messages)
        self.assertIn("Dry-run echoed", messages)


if __name__ == "__main__":
    unittest.main()
