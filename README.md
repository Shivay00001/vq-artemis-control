# ARTEMIS Control

A small, safety-first web control panel for the [ARTEMIS](https://github.com/google/artemis)
phone-agent CLI, built for VisionQuantech. Python standard library only — no
pip installs, no build step, $0 to run.

The panel lets you send one approved instruction at a time to ARTEMIS
(`artemis run "<instruction>" --profile flash|pro`), watch live logs, and see
run history. Safety is the point: every run is token-gated, approval-gated,
blocklist-checked, rate-limited, and **dry-run by default** — nothing touches
the phone until you explicitly turn live mode on.

## Run it

```bash
cd ~/workspace/vq-artemis-control
CONTROL_TOKEN='choose-a-long-random-token' python3 server.py
# open http://127.0.0.1:8765
```

The server binds to `127.0.0.1` (this machine only) on port **8765** by
default. Enter the same token in the dashboard's "Control token" field — it
is kept only in `sessionStorage` (cleared when the tab closes).

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `CONTROL_TOKEN` | *(unset)* | Required for runs. If unset, every run is rejected with 401 (fail closed). |
| `DRY_RUN` | `1` (on) | Dry-run echoes the exact command and executes nothing. Set `DRY_RUN=0` only when you deliberately want live execution. |
| `ARTEMIS_CLI` | `~/workspace/artemis-venv/bin/artemis` | Path to the ARTEMIS CLI executable. |
| `PORT` | `8765` | HTTP port. |
| `HOST` | `127.0.0.1` | Bind address. Keep it local unless you understand the exposure. |
| `ARTEMIS_TIMEOUT` | `600` | Max seconds for one live run (10–3600). |
| `RUNS_FILE` | `./runs.json` | Where run history is persisted (git-ignored). |

Example live mode (only after dry-run checks and `GUIDE.md`):

```bash
CONTROL_TOKEN='choose-a-long-random-token' DRY_RUN=0 python3 server.py
```

## API

| Endpoint | Description |
|---|---|
| `GET /` | Dashboard (`index.html`). |
| `GET /api/status` | Real checks: ARTEMIS CLI present/executable, `adb` present, device connected, dry-run mode, rate-limit remaining. |
| `POST /api/run` | Body `{instruction, profile, approved}` + header `X-Control-Token`. |
| `GET /api/logs` | In-memory log ring buffer (last 200 events). |
| `GET /api/runs` | Persisted run history, newest first (last 100). |

## Safety rules (enforced server-side, in order)

1. **Token gate** — `X-Control-Token` must match `CONTROL_TOKEN`
   (constant-time compare). Missing/wrong/unconfigured → **401**.
2. **Approval gate** — body must contain `"approved": true`, set only by
   ticking the approval box for that specific run → otherwise **403**.
3. **Validation** — instruction 3–500 characters; profile must be `flash`
   or `pro` → otherwise **400**.
4. **Blocklist** — instructions involving delete, erase, uninstall, factory
   reset, format, wipe, pay/payment, purchase/buy, send money, or transfer
   are refused with **422** and never execute, in any mode.
5. **Single-run lock** — one run at a time → **409** while busy.
6. **Rate limit** — max **6 accepted runs per rolling hour** → **429**.
7. **Dry-run default** — `DRY_RUN=1` unless explicitly disabled; the UI shows
   a large DRY-RUN badge, and dry-run history entries are labeled.
8. **No shell** — ARTEMIS is invoked with an argv list and `shell=False`, so
   instruction text can never become shell syntax.
9. **No secrets in code** — the token comes only from the environment;
   `runs.json` and `.env` are git-ignored.

## Tests

```bash
cd ~/workspace/vq-artemis-control
python3 -m unittest -v
```

Covers the token gate, approval gate, blocklist, validation, dry-run echo,
shell-injection safety, rate limit, single-run lock, status shape, logs, and
history persistence.

## Files

- `server.py` — stdlib-only backend (`http.server`, threaded).
- `index.html` — single-file premium dashboard (no external assets).
- `test_server.py` — unittest suite.
- `GUIDE.md` — how to connect the phone and use the panel safely.
- `runs.json` — generated run history (git-ignored, do not commit).
