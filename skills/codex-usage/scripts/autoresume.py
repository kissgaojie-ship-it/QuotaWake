#!/usr/bin/env python3
"""Companion to codex_usage.py. No external dependencies. No default write operation."""
from __future__ import annotations

import errno
import json
import os
import queue
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import codex_usage as usage
import recovery as policy


def recovery_root():
    if sys.platform == "win32":
        local = Path(os.environ.get("LOCALAPPDATA", ""))
        if not local.is_absolute():
            raise RuntimeError("需要当前 Windows 用户的 LOCALAPPDATA 绝对路径")
        return local / "QuotaWake" / "Recovery"
    return Path.home() / "Library/Application Support/QuotaWake/Recovery"


ROOT = recovery_root()
READ = frozenset(("initialize", "initialized", "thread/list", "thread/read", "thread/turns/list",
                  "account/rateLimits/read", "thread/queue/list"))
WRITE = frozenset(("thread/resume", "turn/start"))


class Stale(Exception):
    pass


@contextmanager
def file_lock(stream, *, wait, shared=False):
    # Lock the same byte, including on empty files. A doctor never writes
    # padding or creates a lock file. Windows may serialize two doctors.
    if sys.platform != "win32":
        import fcntl
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(stream, mode | (0 if wait else fcntl.LOCK_NB))
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)
        return

    import msvcrt
    stream.seek(0)
    mode = msvcrt.LK_NBRLCK if shared else msvcrt.LK_NBLCK
    # Never silently continue without a lock. Bound the wait for a wedged writer.
    deadline = time.monotonic() + 10
    while True:
        try:
            msvcrt.locking(stream.fileno(), mode, 1)
            break
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) and getattr(exc, "winerror", None) != 33:
                raise
            if not wait or time.monotonic() >= deadline:
                raise BlockingIOError(errno.EAGAIN, "状态锁正忙") from exc
            time.sleep(0.05)
    try:
        yield
    finally:
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def replace_state(temp, target):
    # A short-lived Windows reader may not share delete access. Retry only
    # replacement of the same closed temp file, never the operation it records.
    for delay in (0.02, 0.04, 0.08, 0.16, None):
        try:
            os.replace(temp, target)
            return
        except PermissionError as exc:
            if delay is None or getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
            time.sleep(delay)


class Store:
    def __init__(self, root):
        self.root = root
        self.path = root / "state.json"

    def read(self):
        try:
            with self.path.open(encoding="utf-8") as f:
                s = json.load(f)
        except FileNotFoundError:
            return policy.fresh()
        if (s["version"] != 1 or type(s["enabled"]) is not bool
                or not set(policy.fresh()).issubset(s)):
            raise ValueError("state")
        return s

    @contextmanager
    def lock(self, name="control", wait=True):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.root / (name + ".lock")).open("a+b") as stream:
            with file_lock(stream, wait=wait):
                yield

    def validate(self, state):
        if self.read()["serial"] != state["serial"]:
            raise Stale()

    def save(self, state):
        with self.lock():
            self.validate(state)
            next_state = dict(state, serial=state["serial"] + 1)
            temp = None
            try:
                with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=self.root, delete=False) as f:
                    temp = Path(f.name)
                    json.dump(next_state, f, ensure_ascii=False, allow_nan=False)
                    f.flush()
                    os.fsync(f.fileno())
                replace_state(temp, self.path)
                state["serial"] = next_state["serial"]
            finally:
                if temp is not None:
                    temp.unlink(missing_ok=True)


class Monitor(usage.CodexRPCClient):
    """Allowlist at the final pipe boundary, including notifications. Doctor uses this class."""
    methods = READ

    def __init__(self):
        binary = usage.discover_codex_binary()
        self.calls = []
        super().__init__(binary, 10, command=self.command(binary))

    def command(self, binary):
        return usage.build_app_server_command(binary)

    def __enter__(self):
        try:
            self.request("initialize", {
                "clientInfo": {"name": "quotawake", "version": usage.PLUGIN_VERSION},
                "capabilities": {"experimentalApi": True},
            })
            self.notify("initialized")
            return self
        except BaseException:
            self.close()
            raise

    def _send(self, payload):
        method = payload.get("method")
        policy.check(method in self.methods, "拒绝非允许的操作")
        self.calls.append(method)
        super()._send(payload)

    def handle_error(self, method, error):
        # Do not surface raw diagnostics or parse error strings as a quota signal.
        msg = str(error.get("message", "")).lower()
        if method == "thread/resume" and "already has an active writer" in msg:
            raise policy.Busy()
        if error.get("code") == -32001:
            raise policy.Busy()
        if error.get("code") in (401, 403, -32600, -32601, -32602) or any(
                word in msg for word in ("unauthorized", "sign in", "not logged", "forbidden", "401", "403")):
            raise policy.Unsafe("登录、参数或接口不可用")
        raise usage.UsageReadError("本地接口读取失败")


class Writer(Monitor):
    """Only instantiated by the authorized worker. No permission or model overrides."""
    methods = READ | WRITE

    def __init__(self, store, state, tid):
        self.store, self.state, self.tid = store, state, tid
        self.completed = {}
        self.denied = False
        super().__init__()

    def command(self, binary):
        return [binary, "app-server", *usage.PRIVATE_FLAGS]

    def _send(self, payload):
        method = payload.get("method")
        if method not in WRITE:
            return super()._send(payload)
        with self.store.lock():
            self.store.validate(self.state)
            policy.check(self.state["enabled"] and payload["params"]["threadId"] == self.tid
                         and not self.denied and method not in self.calls, "操作未获准")
            if method == "turn/start":
                policy.check("thread/resume" in self.calls and
                             self.state["jobs"][self.tid]["state"] == "paused", "缺少写前保护")
            super()._send(payload)

    def start(self, tid, original):
        policy.check(tid == self.tid and self.state["jobs"][tid]["turn"] == original,
                     "目标轮次已变化")
        return self.request("turn/start", {
            "threadId": tid,
            "input": [{"type": "text", "text": "继续", "text_elements": []}],
        })

    def handle_event(self, msg):
        if msg.get("method") == "turn/completed":
            params = msg.get("params") or {}
            if params.get("threadId") == self.tid:
                turn = params.get("turn") or {}
                self.completed[turn.get("id")] = (turn.get("status"),
                                                  (turn.get("error") or {}).get("codexErrorInfo"))
        if "id" in msg and "method" in msg:
            # Never grant approvals, answer questions, or execute dynamic tools automatically.
            self.denied = True
            usage.CodexRPCClient._send(self, {"id": msg["id"], "error": {
                "code": -32601, "message": "Interactive input requires the original client"}})

    def follow(self, turn):
        # EOF or a cancelled turn must never be interpreted as a retry signal.
        while turn["status"] == "inProgress" and turn["id"] not in self.completed:
            try:
                line = self._stdout_queue.get(timeout=60)
            except queue.Empty:
                if self.process.poll() is not None:
                    return False
                continue
            if line is None:
                return False
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                self.handle_event(event)
        status, code = self.completed.get(turn["id"], (turn["status"], None))
        return not self.denied and (status == "completed" or
                                    (status == "failed" and code == "usageLimitExceeded"))


def view(s, now):
    jobs = s["jobs"]
    plan = s.get("schedule", {})
    deadlines = [plan.get("next") or (now + policy.NORMAL_INTERVAL)]
    for job in jobs.values():
        if job["state"] in ("waiting", "queued"):
            # One short follow-up sees a detached worker's receipt or retry deadline.
            deadlines.append(job["next"] if job["next"] > now else now + 10)
    next_time = s["retry"] or min(deadlines)
    summary = "平时每 5 分钟查额度 · 按重置时间复核"
    if plan.get("blocked"):
        summary = ("已预检 · 等待重置后复核" if plan.get("prepared")
                   else "等待额度重置 · 提前 3 分钟预检")
    return {"enabled": s["enabled"], "nextCheck": next_time if s["enabled"] else None,
            "summary": s["reason"] or (summary if s["enabled"] else "自动续跑已关闭"),
            "tasks": [{"id": tid[-8:], "state": j["state"], "detail": j["detail"]}
                      for tid, j in sorted(jobs.items(), key=lambda pair: -pair[1]["at"])],
            "alerts": list(s["alerts"])}


def doctor(store):
    """No state initialization on disk, no worker, no resume/queue/add or model calls."""
    print("QuotaWake " + usage.PLUGIN_VERSION + " · 只读自检")
    try:
        state = store.read()
        print("自动续跑：" + ("已开启（本次不调度）" if state["enabled"] else "关闭"))
        with Monitor() as rpc:
            raw = rpc.request("account/rateLimits/read")
            if state["enabled"]:
                policy.check(policy.account_key(raw) == state["account"], "监控与当前账号不匹配")
            q = policy.quota(raw, time.time(), require_clear=True)
            print("工作区限制字段可核验 · 消费上限未触发")
            for minutes, label in ((300, "5 小时"), (10080, "一周")):
                used, reset = q["windows"][minutes]
                print(f"{label}：剩余 {100-used:g}% · {policy.local_time(reset)} 重置")
            print("后端普通额度许可：" + ("已耗尽" if q["reset"] else "可用"))
            target = os.getenv("CODEX_THREAD_ID")
            policy.check(target is None or policy.identifier(target), "当前会话 ID 格式不可确认")
            tid = next(policy.threads(rpc, tid=target, sample=True), None)
            if target:
                policy.check(tid == target, "当前会话不在本账号的可核验范围，请检查个人/工作区选择及会话来源；不会改查其他会话")
            else:
                policy.check(tid, "未找到可核验的本机桌面会话")
            row = rpc.request("thread/read", dict(threadId=tid, includeTurns=False))["thread"]
            policy.check(policy.desktop(row, tid), "会话 ID 或来源不符")
            turn, rev = policy.last(rpc, tid)
            policy.check(turn and policy.identifier(turn.get("id")) and rev, "无法校验末轮版本")
            empty = policy.queue_empty(rpc, tid)
            print(("当前会话" if target else "抽样桌面会话") + " ID 一致 · 末轮版本可读 · 未请求轮次正文")
            print("待发队列可核验" + ("（空）" if empty else "（非空，不会自动发送）"))
            status = row["status"]["type"]
            print("运行态：" + str(status) + " · 未申请独占写入，未验证实际发送")
            print("已调用：" + "、".join(dict.fromkeys(rpc.calls)))
            print(f"恢复请求 {rpc.calls.count('thread/resume')} · 发送请求 {rpc.calls.count('turn/start')}")
        return 0
    except policy.Unsafe as exc:
        print("未通过：" + str(exc))
    except Exception:
        print("未通过：请检查本机 Codex 登录、网络、接口版本及本地状态。")
    return 2


def worker(store):
    """One ready job per pass; keep the writer alive until the actual turn completes."""
    if not store.read()["enabled"]:
        return
    rpc = None
    try:
        with store.lock("scan", wait=False):
            s = store.read()
            now = int(time.time())
            if not s["enabled"] or s["retry"]:
                return
            ready = [tid for tid, j in s["jobs"].items() if j["state"] == "queued" and j["next"] <= now]
            if not ready:
                return
            tid = min(ready, key=lambda k: s["jobs"][k]["next"])
            try:
                rpc = Writer(store, s, tid).__enter__()
            except (usage.UsageReadError, OSError, policy.Busy):
                policy.retry(s, tid, s["jobs"][tid], now, "启动失败")
                store.save(s)
                return
            except policy.Unsafe as exc:
                policy.pause(s, tid, s["jobs"][tid], str(exc))
                store.save(s)
                return
            def checkpoint(state):
                try:
                    store.save(state)
                except Stale:
                    # Disabling after admission must not tear down a running turn.
                    # The persisted write-ahead marker still prevents another send.
                    if state["jobs"][tid]["state"] != "continued":
                        raise

            turn = policy.dispatch(s, rpc, tid, checkpoint, now)
        try:
            needs_help = turn and not rpc.follow(turn)
        except (OSError, usage.UsageReadError):
            needs_help = True
        if needs_help:
            with store.lock("scan"):
                current = store.read()
                job = current["jobs"].get(tid)
                if job and job["turn"] == s["jobs"][tid]["turn"]:
                    policy.pause(current, tid, job, "续跑中断或需要人工处理，请检查原会话")
                    store.save(current)
    finally:
        if rpc is not None:
            rpc.close()


def handle(command, store):
    s = store.read()
    now = int(time.time())
    if command == "--status" or (command == "--tick" and not s["enabled"]):
        return view(s, now)
    if command == "--disable":
        policy.disable(s)
    elif command == "--enable":
        if s["enabled"]:
            return view(s, now)
        with Monitor() as rpc:
            q = policy.quota(rpc.request("account/rateLimits/read"), time.time())
            tid = next(policy.threads(rpc, sample=True), None)
            policy.check(tid, "缺少可核验的本机桌面会话")
            turn, rev = policy.last(rpc, tid)
            policy.check(turn and rev, "无法校验轮次版本")
            policy.queue_empty(rpc, tid)
        now = int(time.time())
        s.pop("schedule", None)
        s.update(enabled=True, account=q["account"], watermark={}, since=now, cursor=now, retry=0, misses=0, reason="")
    elif command == "--clear-paused":
        with store.lock("scan", wait=False):
            s["jobs"] = {k: j for k, j in s["jobs"].items() if j["state"] != "paused"}
            s["alerts"] = []
            store.save(s)
            return view(s, now)
    elif command == "--tick":
        # During a scheduled workspace wait, a wake or user refresh may
        # re-read quota, never create an early turn. Respect RPC backoff.
        if s["retry"] > now and (s["misses"] or not s.get("schedule", {}).get("workspace")):
            return view(s, now)
        with store.lock("scan", wait=False):
            store.validate(s)
            display = None
            try:
                with Monitor() as rpc:
                    raw = policy.schedule(s, rpc, now)
                display = usage.normalize_usage(raw)
                credits = display.get("rate_limit_reset_credits")
                if isinstance(credits, dict):
                    display["rate_limit_reset_credits"] = {"availableCount": credits.get("availableCount")}
            except policy.Unsafe as exc:
                policy.disable(s, str(exc))
            except (usage.UsageReadError, OSError, policy.Busy, KeyError, TypeError, ValueError):
                s["misses"] += 1
                if s["misses"] >= 5:
                    policy.disable(s, "连续 5 次无法读取状态，自动续跑已停止")
                else:
                    s.update(retry=now + policy.backoff(s["misses"]), reason="接口不可用，稍后只读复核")
            # schedule() reads quota before marking jobs due. Its timestamp can
            # be later than the start of this process, even on a normal network.
            now = max(now, int(time.time()))
            report = view(s, now)
            if display:
                report["usage"] = display
            s["alerts"] = []
            store.save(s)
        if s["enabled"] and not s["retry"] and any(
                j["state"] == "queued" and j["next"] <= now for j in s["jobs"].values()):
            try:
                subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), "--worker"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 close_fds=True, **usage.process_options(worker=True))
            except OSError:
                tid = min((k for k, j in s["jobs"].items() if j["state"] == "queued"),
                          key=lambda k: s["jobs"][k]["next"])
                policy.retry(s, tid, s["jobs"][tid], now, "调度失败")
                store.save(s)
                return view(s, now)
        return report
    else:
        raise ValueError("unknown operation")
    store.save(s)
    return view(s, now)


def main(argv):
    if sys.platform != "win32":
        os.umask(0o077)
    store = Store(ROOT)
    if argv == ["--doctor"]:
        # Never create a directory or lock file just for a diagnostic.
        try:
            with (store.root / "scan.lock").open("rb") as f:
                with file_lock(f, wait=False, shared=True):
                    return doctor(store)
        except FileNotFoundError:
            return doctor(store)
        except OSError:
            print("监控正忙或状态不可读，请稍后重试自检。")
            return 2
    if len(argv) != 1 or argv[0] not in ("--status", "--tick", "--enable", "--disable",
                                         "--clear-paused", "--worker"):
        return 64
    cmd = argv[0]
    try:
        if cmd == "--worker":
            worker(store)
            return 0
        for _ in range(5):
            try:
                report = handle(cmd, store)
                break
            except (Stale, BlockingIOError):
                if cmd != "--disable":
                    report = view(store.read(), int(time.time()))
                    report.update(summary="正在复核会话，请稍后重试", alerts=[],
                                  nextCheck=int(time.time()) + 10 if report["enabled"] else None)
                    break
        else:
            raise Stale()
        print(json.dumps(report, ensure_ascii=False))
        return 0
    except Exception as exc:
        if cmd != "--worker":
            try:
                report = view(store.read(), int(time.time()))
                label = str(exc) if isinstance(exc, policy.Unsafe) else "操作未完成，请运行只读自检"
                report.update(summary=label, alerts=[label])
                print(json.dumps(report, ensure_ascii=False))
            except Exception:
                pass  # Never report a corrupt or unreadable state as enabled or disabled.
        return 2


if __name__ == "__main__":
    usage.configure_stdio()
    sys.exit(main(sys.argv[1:]))
