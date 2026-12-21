# ARTEMIS Control — User Guide

How to connect your phone and control it safely from the panel. Read the
"Never ask ARTEMIS to…" section before your first live run.

## 1. Turn on USB debugging on the phone

1. Open **Settings → About phone**.
2. Tap **Build number** 7 times. You will see "You are now a developer!"
   (enter your PIN if asked).
3. Go back to **Settings → System → Developer options**
   (on some phones: **Settings → Additional settings → Developer options**).
4. Turn on **USB debugging** and confirm the warning dialog.
5. Connect the phone to this computer with a USB cable.
6. On the phone, tap **Allow** on the "Allow USB debugging?" prompt.
   Tick "Always allow from this computer" only for your own computer.

## 2. Verify the connection with adb

`adb` is part of Android platform-tools. On the computer:

```bash
adb devices
```

Healthy output looks like:

```
List of devices attached
R5CX123ABC	device
```

- `device` = connected and authorized. 
- `unauthorized` = unlock the phone and tap **Allow** on the prompt.
- Empty list = try another cable/port, confirm USB debugging is on, and set
  the USB mode to file transfer if the phone asks.

The dashboard's status cards run this same check for real: ARTEMIS CLI,
adb, and phone connection. Trust the cards, not assumptions.

## 3. Start the panel (dry-run first, always)

```bash
cd ~/workspace/vq-artemis-control
CONTROL_TOKEN='choose-a-long-random-token' python3 server.py
```

Open http://127.0.0.1:8765. You should see the big amber
**DRY-RUN MODE — NOTHING EXECUTES** badge. In dry-run, an approved run only
echoes the exact command that *would* run, for example:

```
[DRY-RUN] No command was executed. Would run:
~/workspace/artemis-venv/bin/artemis run 'Open Settings and tell me the battery level' --profile flash
```

Do a few dry-runs first. Only when the echoed commands look right, the phone
shows **Connected**, and you are watching the phone, restart with live mode:

```bash
CONTROL_TOKEN='choose-a-long-random-token' DRY_RUN=0 python3 server.py
```

The badge turns red: **LIVE MODE — RUNS EXECUTE**.

## 4. Send an instruction (approval flow)

1. Type one clear instruction (max 500 characters).
2. Pick a profile: **flash** for everyday tasks, **pro** for harder ones.
3. Enter the control token (kept only for this browser session).
4. Read the instruction once more, then tick **"I approve this run"**.
   Approval is per-run — the box unticks itself after every attempt.
5. Press **Run instruction** and watch the phone, the live log, and the
   run history.

Rules the server enforces for you: one run at a time, max 6 runs per hour,
and destructive/money instructions are blocked outright (see below).

## 5. Safe example instructions

Start read-only. Good first instructions:

- "Open Settings and tell me the battery level"
- "Open Settings and tell me the Android version"
- "Open the Clock app and tell me what alarms are set"
- "Open the Calendar app and tell me what is scheduled today"
- "Open Settings and tell me how much storage is free"
- "Open the Camera app and tell me what mode it is in" (do not ask it to
  take or share photos until you trust the flow)

Write instructions like you would brief a careful assistant: one goal,
name the app, say what to report back.

## 6. Never ask ARTEMIS to…

The server blocks these words before anything runs — delete, erase,
uninstall, factory reset, format, wipe, pay/payment, purchase/buy,
send money, transfer — but the blocklist is a seatbelt, not a license.
Never route around it with synonyms. In particular, never use this panel for:

- **Payments or purchases** of any kind, including UPI, banking, or shopping
  checkout. Money moves only by your own hand in the app.
- **Deleting** photos, chats, files, contacts, or accounts.
- **Uninstalling** apps or changing security settings (PIN, biometrics,
  developer options, app permissions).
- **Sending messages** as you without reading the exact text first —
  a wrong message cannot be unsent.
- Anything on a phone that is not yours, or while you cannot watch the
  screen. If you cannot see what it is doing, stop and go back to dry-run.

If a legitimate task is blocked, that is the system working. Do that task
manually on the phone instead of rephrasing to dodge the block.

## 7. Troubleshooting

| Symptom | Fix |
|---|---|
| Phone card: "Not connected" | Run `adb devices`; fix cable/authorization (step 2). |
| ARTEMIS CLI card: "Not found" | Check the install finished, or set `ARTEMIS_CLI` to the real path. Dry-run still works meanwhile. |
| Run rejected 401 | Token in the panel must match the server's `CONTROL_TOKEN`. |
| Run rejected 403 | Tick the approval box for this specific run. |
| Run blocked 422 | The instruction hit the destructive/money blocklist. Do it manually. |
| Run rejected 429 | 6 runs/hour reached. Wait for the window to roll. |
| Run rejected 409 | A run is already in progress. Watch the log and wait. |

Keep the panel on `127.0.0.1`. Do not expose it to the internet — it can
drive your phone.
