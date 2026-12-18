"""Local, fail-closed recovery policy. No GUI, network clients, credentials or transcript store."""
from __future__ import annotations

import hashlib
import math
import time
import uuid
from datetime import datetime

from codex_usage import UsageReadError


class Unsafe(Exception):
    """Cannot prove eligibility. Only fixed, non-sensitive descriptions go in here."""


class QuotaHold(Unsafe):
    """A temporary account-level block. Continue observing; never authorize input."""
    def __init__(self, reason, ends=(), *, workspace=False, blocked=None):
        self.workspace = workspace
        self.blocked = blocked
        self.ends = tuple(ends)
        super().__init__(reason)


class Expired(Unsafe):
    """A reset boundary passed but the backend snapshot has not rolled over yet."""


class Busy(Exception):
    """An explicit pre-admission rejection that is safe to retry."""


def check(ok, reason):
    if not ok:
        raise Unsafe(reason)


def identifier(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value and uuid.UUID(value).int != 0
    except ValueError:
        return False


def local_time(seconds):
    return datetime.fromtimestamp(seconds).strftime("%m月%d日 %H:%M:%S")


def account_key(raw):
    account = raw.get("accountId")
    check(isinstance(account, str) and account.strip(), "账号标识不可用")
    return hashlib.sha256(account.encode()).hexdigest()


WORKSPACE_CREDITS = ("workspace_owner_credits_depleted", "workspace_member_credits_depleted")


def validated_windows(b, now):
    windows = {}
    for field in ("primary", "secondary"):
        w = b.get(field)
        check(isinstance(w, dict), "额度窗口缺失")
        length, used, reset = (w.get(k) for k in ("windowDurationMins", "usedPercent", "resetsAt"))
        check(type(length) is int and length in (300, 10080), "窗口时长不明")
        check(type(used) in (int, float) and math.isfinite(used) and 0 <= used <= 100,
              "额度数值异常")
        check(type(reset) is int and 0 < reset < 253402300799, "重置时间缺失")
        if reset <= now:
            raise Expired("额度快照未刷新")
        windows[length] = (used, reset)
    check(len(windows) == 2, "需要 5 小时和每周两个窗口")
    blocked = [reset for used, reset in windows.values() if used == 100]
    return windows, max(blocked, default=None)


def quota(raw, now, *, require_clear=False):
    """Return a usable ordinary bucket or raise. A workspace hold is never a permit."""
    account = account_key(raw)
    by_id = raw.get("rateLimitsByLimitId")
    base = raw.get("rateLimits")
    if by_id is None:
        b = base
    else:
        check(isinstance(by_id, dict) and set(by_id) == {"codex"}, "无法唯一确认额度类别")
        b = by_id["codex"]
        if base is not None and base != b:
            raise QuotaHold("额度快照不一致")
    check(isinstance(b, dict) and b.get("limitId") == "codex", "非普通 Codex 额度")
    reached = b.get("rateLimitReachedType")
    spend = b.get("spendControlReached")
    future = [w["resetsAt"] for w in (b.get("primary"), b.get("secondary"))
              if isinstance(w, dict) and type(w.get("resetsAt")) is int
              and now < w["resetsAt"] < 253402300799]
    if reached in WORKSPACE_CREDITS and raw.get("ordinaryUsageAllowed") is not True:
        # Only use validated server times. A stale/missing window can never
        # replace a deadline previously recorded for this same account.
        try:
            windows, blocked = validated_windows(b, now)
            ends = [windows[m][1] for m in (300, 10080)]
        except Unsafe:
            ends, blocked = [], None
        raise QuotaHold("工作区点数已耗尽", ends, workspace=True, blocked=blocked)
    if reached not in (None, "rate_limit_reached"):
        reason = "工作区额度受限" if str(reached).startswith("workspace_") else "额度类别待确认"
        raise QuotaHold(reason, future)
    if require_clear and "rateLimitReachedType" not in b:
        raise QuotaHold("工作区限制状态待确认", future)
    if spend is not False:
        raise QuotaHold("消费上限已达" if spend is True else "消费限制状态待确认", future)
    try:
        windows, blocked = validated_windows(b, now)
    except Unsafe:
        if require_clear:
            raise QuotaHold("等待服务器更新额度窗口", future)
        raise
    allowed = raw.get("ordinaryUsageAllowed")
    if type(allowed) is not bool:
        raise QuotaHold("普通额度权限待确认", future)
    if not ((blocked and not allowed) or (not blocked and allowed and reached is None)):
        raise QuotaHold("额度与后端许可不一致", future)
    return {"account": account, "windows": windows, "reset": blocked}


def read_quota(rpc, expected_account, *, require_clear=False):
    raw = rpc.request("account/rateLimits/read")
    check(account_key(raw) == expected_account, "账号变更，需重新开启")
    try:
        return quota(raw, time.time(), require_clear=require_clear)
    except Expired as exc:
        raise UsageReadError("等待服务器更新额度") from exc


def desktop(row, tid):
    return (identifier(tid) and row.get("id") == tid and row.get("originator") == "Codex Desktop"
            and row.get("source") in ("vscode", "appServer") and row.get("modelProvider") == "openai"
            and row.get("historyMode") == "paginated" and row.get("ephemeral") is False
            and row.get("forkedFromId") is None
            and row.get("parentThreadId") is None and row.get("attachedToThreadId") is None
            and row.get("threadSource") in (None, "user"))


def workspace_error(turn):
    # Text only narrows the scope of a structured error; never a trigger by itself.
    error = turn.get("error")
    message = str(error.get("message", "")).casefold() if isinstance(error, dict) else ""
    return any(text in message for text in ("workspace is out of credits", "工作区点数已用完",
                                             "工作区点数已耗尽", "工作区积分已用完"))


def failure(turn, since, now, *, workspace=False):
    error = turn.get("error")
    end = turn.get("completedAt")
    if workspace_error(turn):
        if not workspace:
            return False
    elif isinstance(error, dict) and "add credits to continue" in str(error.get("message", "")).casefold():
        return False  # Generic billing prompt, not a confirmed workspace failure.
    return (turn.get("status") == "failed" and isinstance(error, dict)
            and error.get("codexErrorInfo") == "usageLimitExceeded"
            and not error.get("willRetry") and not turn.get("willRetry")
            and identifier(turn.get("id")) and type(end) is int and since < end <= now)


def threads(rpc, since=0, tid=None, sample=False):
    """Select indexed, current-account, unarchived Desktop threads. Do not repair rollouts."""
    params = dict(limit=1 if tid else 25, useStateDbOnly=True, currentAccountOnly=True,
                  archived=False, sortKey="updated_at", sortDirection="desc",
                  sourceKinds=["vscode", "appServer"], modelProviders=["openai"])
    if tid:
        params["includedThreadIds"] = [tid]
    for _ in range(40):
        page = rpc.request("thread/list", params)
        for row in page["data"]:
            if row["updatedAt"] < since:
                return
            if desktop(row, tid or row["id"]):
                yield row["id"]
                if sample or tid:
                    return
        if not page.get("nextCursor") or sample or tid:
            return
        params["cursor"] = page["nextCursor"]
    raise Unsafe("待核对会话过多，请重新开启监控")


def last(rpc, tid):
    res = rpc.request("thread/turns/list", dict(threadId=tid, limit=1, sortDirection="desc",
                                               itemsView="notLoaded"))
    turn = res["data"][0] if res["data"] else {}
    check(not turn or (turn.get("itemsView") == "notLoaded" and not turn.get("items")),
          "不能仅获取轮次元数据")
    return turn, res.get("itemsRevision")


def queue_empty(rpc, tid):
    page = rpc.request("thread/queue/list", dict(threadId=tid, limit=1))
    return page.get("data") == [] and not page.get("nextCursor")


def verify(rpc, tid, job, since, owned=False):
    check(next(threads(rpc, tid=tid), None) == tid, "会话已归档或不属于当前账号")
    row = rpc.request("thread/read", dict(threadId=tid, includeTurns=False))["thread"]
    check(desktop(row, tid), "原会话身份不符")
    status = (row.get("status") or {}).get("type")
    if owned:
        check(status == "idle" and row.get("canAcceptDirectInput") is True, "未确认会话空闲可写")
    else:
        check(status == "notLoaded", "会话正在使用或状态异常")
    check(queue_empty(rpc, tid), "会话已有排队消息")
    turn, rev = last(rpc, tid)
    workspace = job.get("workspace", False)
    check(failure(turn, since, time.time(), workspace=workspace)
          and workspace_error(turn) == workspace and turn["id"] == job["turn"]
          and rev and rev == job["rev"], "原轮次已变化或不再是额度故障")
    return row


def fresh():
    return dict(version=1, serial=0, enabled=False, since=0, cursor=0, account=None,
                jobs={}, attempts={}, watermark={}, alerts=[], retry=0, misses=0, reason="")


def pause(state, tid, job, reason):
    job.update(state="paused", detail=reason, next=0)
    state["alerts"].append(tid[-8:] + " · " + reason)


def disable(state, reason=""):
    state.pop("schedule", None)
    # Keep the rolling cap and quarantine, not authorization for old pending jobs.
    state.update(enabled=False, account=None, watermark={}, retry=0, misses=0, reason=reason)
    state["jobs"] = {k: j for k, j in state["jobs"].items() if j["state"] in ("paused", "continued")}
    if reason:
        state["alerts"].append(reason)


def backoff(n):
    return 30 * (2 ** (n - 1))


def expire_history(state, now):
    for tid, attempts in list(state["attempts"].items()):
        recent = [t for t in attempts if t > now - 3600]
        if recent:
            state["attempts"][tid] = recent
        else:
            del state["attempts"][tid]
    for tid, job in list(state["jobs"].items()):
        if job["state"] == "continued" and job["at"] < now - 86400:
            del state["jobs"][tid]


def scan(state, rpc, now, *, snapshot=None, discover=True, after=None, boundary=None,
         workspace=False):
    """Read only recent terminal turns, or just the specific tasks due for revalidation."""
    pending = {t for t, j in state["jobs"].items() if j["state"] in ("waiting", "queued")}
    floor = state["since"] if after is None else max(state["since"], after - 1)
    index_from = max(state["since"], (state["cursor"] if after is None else after) - 90)
    changed = set(threads(rpc, since=index_from)) if discover else set()
    for tid in sorted(changed | pending):
        job = state["jobs"].get(tid)
        if job and job["state"] == "paused":
            continue
        if tid not in changed:
            if job["next"] > now:
                continue
            if discover and next(threads(rpc, tid=tid), None) != tid:
                del state["jobs"][tid]
                continue
        turn, rev = last(rpc, tid)
        same = job is not None and job["turn"] == turn.get("id")
        credit = workspace_error(turn)
        # A previous job is evidence only for that exact failed turn.
        permitted = job.get("workspace", False) if same else workspace
        if (not failure(turn, state["since"], now, workspace=permitted)
                or (same and credit != permitted)):
            if tid in pending:
                del state["jobs"][tid]
            continue
        if not same:
            if tid not in changed or turn["completedAt"] <= floor:
                if tid in pending:
                    del state["jobs"][tid]
                continue
            # An index rollback, expired UI entry or cleared lock must not resurrect
            # an older failure. Equal second-resolution timestamps are ambiguous.
            if turn["completedAt"] <= state["watermark"].get(tid, state["since"]):
                if tid in pending:
                    del state["jobs"][tid]
                continue
            # Only the confirmed workspace outage can extend beyond an
            # ordinary reset while that account is still blocked.
            if boundary is not None and turn["completedAt"] > boundary and not (workspace and credit):
                if tid in pending:
                    del state["jobs"][tid]
                continue
            state["watermark"][tid] = turn["completedAt"]
            job = state["jobs"][tid] = dict(turn=turn["id"], rev=rev, at=now, next=0,
                                            state="waiting", detail="", reset=boundary, failures=0,
                                            workspace=credit)
        elif job["state"] == "continued" or job["next"] > now:
            continue
        if not rev or rev != job["rev"]:
            pause(state, tid, job, "轮次版本缺失或已变化")
            continue
        if snapshot is None:
            snapshot = read_quota(rpc, state["account"], require_clear=credit)
        if snapshot["reset"]:
            until = snapshot["reset"]
            job.update(reset=until, next=until, state="waiting", detail="重置 " + local_time(until))
        elif not job["reset"]:
            pause(state, tid, job, "没有观察到对应额度窗口耗尽")
        elif now >= job["reset"] and job["state"] != "queued":
            # Revalidating an already due job must not move its deadline forward.
            job.update(state="queued", next=now, detail="额度已恢复 · 待复核")
    if discover:
        state["cursor"] = now


NORMAL_INTERVAL = 5 * 60
PREFLIGHT_LEAD = 3 * 60


def next_probe(deadline, now):
    # Inside the lead window the next wake is the deadline, not another preflight.
    early = deadline - PREFLIGHT_LEAD
    return early if now < early else deadline


def hold_for_quota(state, exc, now, rpc=None):
    """Keep the last healthy cursor. No attempt or writer while permission is withheld."""
    plan = state.get("schedule", {})
    future = [t for t in (*exc.ends, *plan.get("ends", [])) if t > now]
    retry_at = min(now + NORMAL_INTERVAL, *future) if future else now + NORMAL_INTERVAL
    reason = str(exc) + " · 仅复查额度，暂不发送"
    if exc.workspace:
        # A workspace has no guaranteed credit refill at a window boundary.
        # Pin the first server checkpoint. After it passes, a newly opened
        # healthy window must NOT postpone rechecks by another five hours.
        known = plan.get("ends", []) if plan.get("checked") else []
        crossed = [t for t in known if plan.get("after", state["cursor"]) < t <= now]
        blocked = (exc.blocked or plan.get("blocked") or max(crossed, default=None)
                   or min(exc.ends or known, default=None))
        if blocked:
            first = not plan.get("workspace") or plan.get("blocked") != blocked
            plan.setdefault("after", state["cursor"])
            plan.update(workspace=True, blocked=blocked, checked=now)
            if exc.ends:
                plan["ends"] = list(exc.ends)
            if first:
                plan["prepared"] = None
            if now < blocked:
                retry_at = next_probe(blocked, now)
                reason = "工作区点数已耗尽 · 等待窗口复核"
            else:
                reason = "已到复核时间 · 工作区点数仍未恢复"
            plan["next"] = retry_at
            state["schedule"] = plan
            if rpc and now >= blocked - PREFLIGHT_LEAD and plan.get("prepared") != blocked:
                # Discovery only. Even a late wake can only register waiting jobs.
                scan(state, rpc, now, snapshot={"reset": blocked}, after=plan["after"],
                     boundary=blocked, workspace=True)
                plan["prepared"] = blocked
            for job in state["jobs"].values():
                if job["state"] in ("waiting", "queued"):
                    job.update(state="waiting", reset=blocked,
                               next=max(blocked, job.get("retryAt", 0)),
                               detail="工作区点数待恢复 · 复核 " + local_time(retry_at))
    elif not plan and future:
        state["schedule"] = dict(ends=future, after=state["cursor"], next=retry_at)
    elif plan.get("workspace") and plan["blocked"] > now:
        retry_at = min(retry_at, next_probe(plan["blocked"], now))
    if state["reason"] != reason:
        state["alerts"].append(reason)
    state.update(retry=retry_at, reason=reason, misses=0)


def schedule(state, rpc, now):
    """One quota read serves both UI and scheduling. A timer never authorizes a send.

    Save only server deadlines / cursor times. An old v1.4 state has no schedule.
    Keep the last healthy timestamp across the whole outage, including a Mac sleep.
    """
    raw = rpc.request("account/rateLimits/read")
    check(account_key(raw) == state["account"], "账号变更，需重新开启")
    now = max(now, int(time.time()))
    expire_history(state, now)
    prev = state.get("schedule", {})
    workspace = bool(prev.get("workspace"))
    require_clear = workspace or any(j.get("workspace") and j["state"] in ("waiting", "queued")
                                     for j in state["jobs"].values())
    try:
        q = quota(raw, time.time(), require_clear=require_clear)
    except QuotaHold as exc:
        hold_for_quota(state, exc, now, rpc)
        return raw
    except Expired as exc:
        raise UsageReadError("等待服务器更新额度") from exc
    ends = [q["windows"][m][1] for m in (300, 10080)]
    waiting = [j["reset"] for j in state["jobs"].values()
               if j["state"] == "waiting" and j["reset"]]
    hold = prev.get("blocked") or max(waiting, default=None)
    after = max(state["since"], prev.get("after", state["cursor"]))
    # Ordinary checks never page session history. At a real boundary only consider
    # failures in the interval since our last healthy sample, not all old errors.
    crossed = [t for t in prev.get("ends", []) if t <= now]
    blocked = q["reset"]
    prepared = None
    if blocked:
        # A frozen or rescheduled outage needs no session polling. Register
        # candidates at most once in the last three minutes of this deadline.
        if now >= blocked - PREFLIGHT_LEAD:
            if prev.get("prepared") != blocked:
                scan(state, rpc, now, snapshot=q, after=after, workspace=workspace)
            prepared = blocked
        for job in state["jobs"].values():
            if job["state"] in ("waiting", "queued"):
                retry_at = job.get("retryAt", job["next"] if job["state"] == "queued" else 0)
                job.update(state="waiting", reset=blocked, next=max(blocked, retry_at),
                           detail="重置 " + local_time(blocked))
        due = next_probe(blocked, now)
    elif hold and now < hold:
        # A manual refresh or wake cannot dispatch ahead of the known deadline.
        blocked, due = hold, next_probe(hold, now)
        prepared = prev.get("prepared")
    else:
        boundary = hold or max(crossed, default=None)
        if boundary:
            scan(state, rpc, now, snapshot=q, after=after, boundary=boundary, workspace=workspace)
        elif any(j["state"] in ("waiting", "queued") and j["next"] <= now
                 for j in state["jobs"].values()):
            scan(state, rpc, now, snapshot=q, discover=False)
        after = now
        workspace = False
        due = min(now + NORMAL_INTERVAL, next_probe(min(ends), now))
    state.update(schedule=dict(ends=ends, after=after, blocked=blocked, prepared=prepared,
                               checked=now, next=due, workspace=workspace),
                 misses=0, retry=0, reason="")
    return raw


def retry(state, tid, job, now, message):
    job["failures"] += 1
    if job["failures"] >= 5 or len(state["attempts"].get(tid, [])) >= 5:
        pause(state, tid, job, "已达 5 次上限，请手动检查")
    else:
        delay = backoff(job["failures"])
        job.update(state="queued", retryAt=now + delay, next=now + delay, detail=f"{message} · {delay} 秒后复核")


def dispatch(state, rpc, tid, save, now):
    """Caller holds the scanner lock. save() performs a generation compare-and-swap.
    Any crash from the write-ahead marker to receipt leaves the turn quarantined.
    """
    job = state["jobs"][tid]
    if not (state["enabled"] and not state["retry"] and job["state"] == "queued" and job["reset"]
            and now >= max(job["next"], job["reset"])):
        return None
    attempts = state["attempts"].setdefault(tid, [])
    attempts[:] = [t for t in attempts if t > now - 3600]
    if len(attempts) >= 5:
        pause(state, tid, job, "该会话 60 分钟内已达 5 次")
        save(state)
        return None

    def available():
        q = read_quota(rpc, state["account"], require_clear=job.get("workspace", False))
        if q["reset"]:
            job.update(state="waiting", next=q["reset"], reset=q["reset"],
                       detail="重置 " + local_time(q["reset"]))
            save(state)
            return False
        return True

    marked = False
    try:
        if not available():
            return None
        before = verify(rpc, tid, job, state["since"])
        attempts.append(now)
        save(state)
        # A separate server cannot infer idle from notLoaded. Acquire the official
        # writer for this paginated thread. No fork, override or writer-lock bypass.
        res = rpc.request("thread/resume", dict(threadId=tid, excludeTurns=True))
        check(desktop(res["thread"], tid) and res.get("itemsRevision") == job["rev"],
              "恢复响应的 ID 或版本不匹配")
        if not available():
            return None
        after = verify(rpc, tid, job, state["since"], owned=True)
        check(before.get("model") and before["model"] == after.get("model") == res.get("model"),
              "会话模型不一致，已停止")
        attempts[-1] = int(time.time())
        job.update(state="paused", next=0, detail="发送结果不确定，禁止重复发送")
        state["alerts"].append(tid[-8:] + " · " + job["detail"])
        save(state)
        marked = True
        result = rpc.start(tid, job["turn"])
        turn = result.get("turn") or {}
        if (identifier(turn.get("id")) and turn["id"] != job["turn"]
                and turn.get("status") in ("inProgress", "completed")
                and not turn.get("error")):
            state["alerts"].pop()
            job.update(state="continued", at=now, detail="已启动 " + local_time(now))
            save(state)
            return turn
        return None
    except Busy:
        if marked:
            # Only a definite server-side refusal (not a timeout) may reach here.
            state["alerts"].pop()
        retry(state, tid, job, now, "服务占用")
    except QuotaHold as exc:
        if marked:
            return None
        if exc.workspace and job.get("workspace"):
            # A restriction returned while acquiring the writer. Retain the
            # original checkpoint unless an ordinary window is now full.
            state.setdefault("schedule", {})["blocked"] = job["reset"]
        hold_for_quota(state, exc, int(time.time()))
        job.update(state="waiting", next=max(job["reset"], job.get("retryAt", 0)),
                   detail=state["reason"])
    except Unsafe as exc:
        if marked:
            return None
        pause(state, tid, job, str(exc))
    except (UsageReadError, OSError, KeyError, TypeError, ValueError):
        if marked:
            return None
        retry(state, tid, job, now, "读取失败")
    save(state)
    return None
