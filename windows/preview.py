"""Read-only Windows preview. This entry point never starts the scheduler."""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from datetime import datetime
import io
from pathlib import Path
import queue
import sys
import threading
import time

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "codex-usage" / "scripts"
sys.path.insert(0, str(SCRIPTS))
try:
    import autoresume as app
finally:
    sys.path.pop(0)

LABELS = {300: "5 小时", 10080: "每周"}
PHASES = {"waiting": "等待中", "queued": "已排队", "continued": "已继续", "paused": "已暂停"}


def snapshot(raw, state, now):
    """Only pass display-safe values to Tk. Never mix tasks across accounts."""
    policy = app.policy
    account = policy.account_key(raw)
    mismatch = state["enabled"] and state["account"] != account
    try:
        quota = policy.quota(raw, now, require_clear=True)
        permission = "普通额度可用" if not quota["reset"] else "额度已耗尽"
    except policy.Unsafe as exc:
        permission = str(exc) + " · 不可确认恢复"
    if mismatch:
        permission = "当前账号与原监控绑定不同 · 不接管原任务"

    # Render a single, unambiguous Codex bucket. Rendering is not permission.
    usage = app.usage.normalize_usage(raw)
    buckets = [b for b in usage["buckets"] if b["id"] == "codex"]
    if len(buckets) != 1:
        raise ValueError("无法唯一确认额度窗口")
    # Plans are labels only, never a substitute for the account digest.
    plan = str(buckets[0].get("plan_type")).lower()
    if plan in ("free", "plus", "pro", "team", "business", "enterprise", "edu"):
        permission = plan.capitalize() + " · " + permission
    rows = {}
    for w in buckets[0]["windows"]:
        length = w["window_duration_minutes"]
        if length not in LABELS or length in rows:
            raise ValueError("无法区分额度窗口")
        reset = w["resets_at"]
        stamp = policy.local_time(reset) if reset and reset > now else "等待服务器更新"
        rows[length] = (w["remaining_percent"], stamp)
    if set(rows) != set(LABELS):
        raise ValueError("额度窗口缺失")

    counts = {phase: 0 for phase in PHASES}
    if not mismatch:
        for job in state["jobs"].values():
            counts[job["state"]] += 1
    summary = "    ".join(f"{name} {counts[key]}" for key, name in PHASES.items())
    if mismatch:
        summary = "已隐藏其他账号的任务，未修改绑定"
    return rows, permission, summary


def read_quota():
    with app.Monitor() as rpc:
        raw = rpc.request("account/rateLimits/read")
    return snapshot(raw, app.Store(app.ROOT).read(), time.time())


def doctor():
    # Share the CLI's read-only lock and RPC allowlist, not the write path.
    output = io.StringIO()
    with redirect_stdout(output):
        rc = app.main(["--doctor"])
    return rc, output.getvalue().strip()


def report(data):
    rows, permission, summary = data
    out = [permission]
    for minutes, label in LABELS.items():
        percent, stamp = rows[minutes]
        out.append(f"{label}：剩余 {percent:g}% · 重置 {stamp}")
    return "\n".join(out + [summary])


def run_window():
    import tkinter as tk
    from tkinter import messagebox, ttk

    root = tk.Tk()
    root.title("QuotaWake · Windows 只读预览")
    root.resizable(False, False)
    style = ttk.Style(root)
    if "vista" in style.theme_names():
        style.theme_use("vista")
    frame = ttk.Frame(root, padding=22)
    frame.grid()
    ttk.Label(frame, text="QuotaWake", font=("Segoe UI", 20, "bold")).grid(row=0, column=0, sticky="w")
    ttk.Label(frame, text="只读预览  /  不调度、不发送").grid(row=0, column=1, sticky="e")
    headline = ttk.Label(frame, text="正在读取本机额度…")
    headline.grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 14))
    controls = {}
    for i, (minutes, label) in enumerate(LABELS.items()):
        row = 2 + 2 * i
        title = ttk.Label(frame, text=label)
        title.grid(row=row, column=0, sticky="w")
        stamp = ttk.Label(frame, text="—")
        stamp.grid(row=row, column=1, sticky="e")
        bar = ttk.Progressbar(frame, length=440, maximum=100)
        bar.grid(row=row+1, column=0, columnspan=2, sticky="ew", pady=(6, 16))
        controls[minutes] = title, stamp, bar
    counts = ttk.Label(frame, text="本地任务状态待核对")
    counts.grid(row=6, column=0, columnspan=2, sticky="w")
    footer = ttk.Label(frame, text="仅读取额度和本地任务数")
    footer.grid(row=7, column=0, columnspan=2, sticky="w", pady=(5, 16))
    replies = queue.Queue()
    scheduled = None

    def query(check):
        try:
            replies.put(("doctor", doctor()) if check else ("quota", read_quota()))
        except Exception:
            replies.put(("error", None))

    def finish():
        nonlocal scheduled
        try:
            kind, data = replies.get_nowait()
        except queue.Empty:
            root.after(100, finish)
            return
        if kind == "doctor":
            code, text = data
            notify = messagebox.showinfo if code == 0 else messagebox.showwarning
            notify("只读自检", text, parent=root)
        elif kind == "quota":
            rows, reason, summary = data
            headline.configure(text=reason)
            counts.configure(text=summary)
            for minutes, (percent, stamp) in rows.items():
                title, label, bar = controls[minutes]
                title.configure(text=f"{LABELS[minutes]} · 剩余 {percent:g}%")
                label.configure(text="重置：" + stamp)
                bar.configure(value=percent)
            footer.configure(text=datetime.now().strftime("更新于 %H:%M:%S · 每 5 分钟只读刷新"))
        else:
            headline.configure(text="读取失败，请核对原生 codex.exe、登录状态和接口兼容性")
            counts.configure(text="本地任务状态未确认")
            for minutes, (title, stamp, bar) in controls.items():
                title.configure(text=LABELS[minutes])
                stamp.configure(text="—")
                bar.configure(value=0)
            footer.configure(text="未获取有效快照")
        for button in (refresh, checkup):
            button.configure(state="normal")
        scheduled = root.after(app.policy.NORMAL_INTERVAL * 1000, start)

    def start(check=False):
        nonlocal scheduled
        if scheduled is not None:
            root.after_cancel(scheduled)
            scheduled = None
        for button in (refresh, checkup):
            button.configure(state="disabled")
        threading.Thread(target=query, args=(check,), daemon=True).start()
        root.after(100, finish)

    refresh = ttk.Button(frame, text="刷新额度", command=start)
    checkup = ttk.Button(frame, text="只读自检", command=lambda: start(True))
    refresh.grid(row=8, column=0, sticky="w")
    checkup.grid(row=8, column=1, sticky="e")
    start()
    root.mainloop()


def main():
    app.usage.configure_stdio()
    parser = argparse.ArgumentParser(description="QuotaWake Windows 只读预览")
    parser.add_argument("--console", action="store_true", help="打印一次只读状态，不加载 Tk")
    args = parser.parse_args()
    if args.console:
        try:
            print(report(read_quota()))
        except Exception:
            print("无法读取额度。请核对 codex.exe 后运行只读自检。", file=sys.stderr)
            return 2
    else:
        try:
            run_window()
        except ImportError:
            print("缺少 Tk，请安装 Tcl/Tk 或加 --console。", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
