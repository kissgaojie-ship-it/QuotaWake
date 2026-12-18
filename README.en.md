# QuotaWake

> **Windows development branch:** [handoff checklist (Chinese)](windows/HANDOFF.md) · [read-only preview](windows/preview.py). Native Windows validation, tray integration, scheduling and packaging are pending. The following instructions target macOS.

[中文说明](README.md) · [MIT](LICENSE) · macOS 13+ on Apple Silicon

See the remaining five-hour and weekly Codex allowances in your menu bar. Optionally, let QuotaWake send one fixed message, **“继续”** (“continue”), to the same desktop thread after a confirmed quota interruption. It does not reset quotas or buy credits.

## Quick start

Install the Xcode Command Line Tools (Swift and `/usr/bin/python3`). Sign in to the Codex desktop client. Its local CLI must support the relevant app-server methods. No third-party Python packages are needed.

From the repository root:

```sh
./menubar/build.sh
./menubar/build/QuotaWake.app/Contents/MacOS/QuotaWake --doctor
# After reviewing the read-only check:
open menubar/build/QuotaWake.app
```

The local build is ad-hoc signed. The doctor checks quota, thread metadata, revision and queue access without taking a writer lock or sending a message. It cannot prove that the desktop app will release a thread for writing.

The menu UI is in Chinese. **Auto-resume is off by default.** Click the percentage, then select **开启自动续跑…** and confirm to opt in. This covers eligible new failures across the current account, not just the visible thread. Continuing a task can consume quota and run commands or modify files. Do not run two auto-resume tools at once.

## Recovery rules

- When healthy, QuotaWake checks quota about every five minutes without scanning thread history. It schedules a preflight three minutes before the relevant server reset and checks again at the deadline or after wake.
- The latest turn must have failed with a structured `usageLimitExceeded` error. Time alone, a message mentioning limits, cancellation, authentication failure, context overflow or an unfinished task do not qualify.
- A workspace credit block requires an explicit matching account signal. A window reset is a checkpoint, not proof that credits returned. If the signal was missed, recovery may be skipped.
- Both windows and ordinary usage must be available. QuotaWake rechecks the account, original thread and failed turn, revision, model, input queue and writer state. It never forks a thread or approves interactive requests.
- A definite refusal may be retried after 30, 60, 120 and 240 seconds, with at most five attempts per thread in a rolling hour. An uncertain delivery is paused instead of sent twice. “已继续” means the turn was accepted, not that the task finished.

Select **立即关闭自动续跑** to revoke pending work. Quitting preserves the setting and does not cancel already accepted tasks. To uninstall, turn recovery off, quit and remove the app. No login item is installed.

## Data and compatibility

This independent project communicates with the local Codex app-server over stdio. Some methods, including queue inspection, are experimental. Only verifiable local, persistent desktop threads with paginated history are supported. Missing signals or an active desktop writer can prevent recovery.

QuotaWake adds no telemetry and does not save transcripts or read login tokens directly. Codex itself communicates with its service for usage checks and tasks. Local settings, an account digest, thread and turn IDs, revisions, timestamps and counters live in `~/Library/Application Support/QuotaWake/Recovery/`. Never include that directory, credentials or private conversations in public reports.

## Offline tests

```sh
/usr/bin/python3 -B -m unittest discover -s tests -q
PRINT_REPLAY=1 /usr/bin/python3 -B tests/test_process_resume.py -v
```

The replay runs a fake server and real worker processes against synthetic data in a temporary home directory. It does not send messages to Codex.

Based on Codex Usage Monitor. Original copyright notice retained in [LICENSE](LICENSE).
