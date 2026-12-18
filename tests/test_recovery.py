"""Offline fixtures only: no Codex client, filesystem state or real clock."""
from __future__ import annotations

import io
import sys
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1] / "skills/codex-usage/scripts"))
try:
    import autoresume as app
    import recovery as policy
finally:
    sys.path.pop(0)

NOW = 2_000_000_000
TID, TURN, OTHER = [f"00000000-0000-4000-8000-{i:012d}" for i in (1, 2, 3)]


def limits(short=100, week=62, at=NOW):
    # Reversed order on purpose: only the server's durations identify the windows.
    return dict(accountId="offline-account", ordinaryUsageAllowed=max(short, week) < 100,
                rateLimitsByLimitId={"codex": dict(
                    limitId="codex", spendControlReached=False, rateLimitReachedType=None,
                    primary=dict(windowDurationMins=10080, usedPercent=week, resetsAt=at + 8000),
                    secondary=dict(windowDurationMins=300, usedPercent=short, resetsAt=at + 100))})


class FixtureRPC:
    def __init__(self):
        self.calls = []
        self.quota = limits()
        self.row = dict(id=TID, originator="Codex Desktop", modelProvider="openai",
                        model="fixture", source="appServer", ephemeral=False, updatedAt=NOW,
                        historyMode="paginated", status={"type": "notLoaded"})
        self.turn = dict(id=TURN, status="failed", completedAt=NOW, itemsView="notLoaded",
                         error=dict(codexErrorInfo="usageLimitExceeded", message="private-text"))
        self.revision = "v1"
        self.queue = []
        self.resume_id = TID
        self.on_resume = lambda: None
        self.start = mock.Mock(return_value={"turn": dict(id=OTHER, status="inProgress")})

    def request(self, method, params=None):
        self.calls.append(method)
        if method == "account/rateLimits/read":
            return deepcopy(self.quota)
        if method == "thread/list":
            assert params["currentAccountOnly"] and not params["archived"]
            assert params.get("includedThreadIds", [TID]) == [TID]
            return {"data": [deepcopy(self.row)]}
        assert params["threadId"] == TID
        if method == "thread/turns/list":
            assert params["limit"] == 1 and params["sortDirection"] == "desc"
            assert params["itemsView"] == "notLoaded"
            return {"data": [deepcopy(self.turn)], "itemsRevision": self.revision}
        if method == "thread/queue/list":
            return {"data": self.queue}
        if method == "thread/read":
            assert params["includeTurns"] is False
            return {"thread": deepcopy(self.row)}
        if method == "thread/resume":
            assert params["excludeTurns"] is True
            self.row.update(status={"type": "idle"}, canAcceptDirectInput=True)
            response = dict(thread=dict(self.row, id=self.resume_id),
                            itemsRevision=self.revision, model="fixture")
            self.on_resume()
            return response
        raise AssertionError(f"unexpected RPC: {method}")


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        for target in ("subprocess.Popen", "socket.socket", "codex_usage.discover_codex_binary"):
            guard = mock.patch(target, side_effect=AssertionError("offline test: " + target))
            sentinel = guard.start()
            self.addCleanup(guard.stop)
            self.addCleanup(sentinel.assert_not_called)
        clock = mock.patch.object(policy.time, "time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.reset_fixture()

    def reset_fixture(self):
        self.now = NOW
        self.rpc = FixtureRPC()
        self.saves = []
        self.state = dict(policy.fresh(), enabled=True, since=NOW - 1, cursor=NOW - 1,
                          account=policy.quota(self.rpc.quota, self.now)["account"])

    def scan(self):
        policy.scan(self.state, self.rpc, self.now)

    def ready(self):
        self.scan()
        self.now += 100
        self.rpc.quota = limits(0, at=self.now)
        self.scan()
        self.assertEqual(self.job["state"], "queued")

    @property
    def job(self):
        return self.state["jobs"][TID]

    def dispatch(self):
        return policy.dispatch(self.state, self.rpc, TID,
                               lambda s: self.saves.append(deepcopy(s)), self.now)

    def test_dual_windows_use_real_durations_and_latest_blocking_reset(self):
        for short, week, delta in [(100, 76, 100), (0, 100, 8000), (100, 100, 8000)]:
            q = policy.quota(limits(short, week), NOW)
            self.assertEqual(q["reset"], NOW + delta)
            self.assertEqual(q["windows"][300], (short, NOW + 100))
            self.assertEqual(q["windows"][10080], (week, NOW + 8000))

    def test_missing_ambiguous_expired_or_inconsistent_signals_fail_closed(self):
        for change in ({"secondary": None}, {"primary": limits()["rateLimitsByLimitId"]["codex"]["secondary"]},
                       {"spendControlReached": True}, {"rateLimitReachedType": "workspace_owner_credits_depleted"}):
            raw = limits()
            raw["rateLimitsByLimitId"]["codex"].update(change)
            with self.assertRaises(policy.Unsafe):
                policy.quota(raw, NOW)
        for raw in (limits(at=NOW - 100), dict(limits(), ordinaryUsageAllowed=True),
                    dict(limits(), accountId=None), dict(limits(), rateLimitsByLimitId={"codex": {}, "other": {}})):
            with self.assertRaises(policy.Unsafe):
                policy.quota(raw, NOW)

    def test_ignore_non_quota_and_nonterminal_errors(self):
        for code in ("unauthorized", "contextWindowExceeded", "rateLimitExceeded", "badRequest",
                     {"httpConnectionFailed": {"httpStatusCode": 429}}, None):
            self.rpc.turn["error"] = dict(codexErrorInfo=code, message="usageLimitExceeded")
            self.scan()
        self.rpc.turn["error"] = dict(codexErrorInfo="usageLimitExceeded")
        for status in ("interrupted", "inProgress", "completed"):
            self.rpc.turn.update(status=status)
            self.scan()
        self.rpc.turn.update(status="failed", willRetry=True)
        self.scan()
        self.assertFalse(self.state["jobs"])
        self.assertNotIn("account/rateLimits/read", self.rpc.calls)
        self.rpc.start.assert_not_called()

    def test_activation_watermark_and_no_historical_backfill(self):
        self.state["since"] = NOW
        self.scan()
        self.assertFalse(self.state["jobs"])
        self.now += 1
        self.rpc.turn["completedAt"] = self.now
        self.rpc.quota = limits(20)
        self.scan()
        self.assertEqual(self.job["state"], "paused")  # never saw depletion
        self.rpc.start.assert_not_called()

    def test_only_send_after_recheck_to_exact_thread_and_once(self):
        self.scan()
        self.assertEqual((self.job["state"], self.job["next"]), ("waiting", NOW + 100))
        self.now += 99
        self.assertIsNone(self.dispatch())
        self.now += 1
        self.rpc.quota = limits(0, 100, self.now)
        self.scan()
        self.assertEqual(self.job["next"], self.now + 8000)
        self.now += 8000
        self.rpc.quota = limits(0, 0, self.now)
        self.scan()
        self.assertEqual(self.job["state"], "queued")
        self.assertNotIn("thread/resume", self.rpc.calls)
        self.rpc.start.assert_not_called()
        self.assertEqual(self.dispatch()["id"], OTHER)
        self.assertEqual(self.job["state"], "continued")
        self.scan()
        self.assertIsNone(self.dispatch())
        self.rpc.start.assert_called_once_with(TID, TURN)
        self.assertNotIn("private-text", repr(self.saves))
        self.assertNotIn("offline-account", repr(self.saves))

    def test_manual_followup_cancels_waiting_job(self):
        self.scan()
        self.rpc.turn.update(id=OTHER, status="interrupted")
        self.now += 1
        self.scan()
        self.assertFalse(self.state["jobs"])
        self.rpc.start.assert_not_called()

    def test_mismatch_or_concurrent_activity_between_checks_never_sends(self):
        for change in (lambda: self.rpc.quota.update(accountId="changed"),
                       lambda: self.rpc.turn.update(id=OTHER),
                       lambda: self.rpc.row.update(id=OTHER),
                       lambda: self.rpc.row.update(status={"type": "active"}),
                       lambda: self.rpc.queue.append("pending"),
                       lambda: setattr(self.rpc, "revision", "v2")):
            self.reset_fixture()
            self.ready()
            self.rpc.on_resume = change
            self.assertIsNone(self.dispatch())
            self.assertEqual(self.job["state"], "paused")
            self.rpc.start.assert_not_called()
        self.reset_fixture()
        self.ready()
        self.rpc.resume_id = OTHER
        self.assertIsNone(self.dispatch())
        self.assertEqual(self.job["state"], "paused")
        self.rpc.start.assert_not_called()

    def test_busy_before_acceptance_exponential_backoff_and_five_attempt_cap(self):
        self.ready()
        for delay in (30, 60, 120, 240, None):
            self.rpc = FixtureRPC()  # a new mock writer per retry
            self.rpc.quota = limits(0, at=self.now)
            self.rpc.start.side_effect = policy.Busy()
            self.assertIsNone(self.dispatch())
            self.rpc.start.assert_called_once_with(TID, TURN)
            if delay:
                self.assertEqual(self.job["next"], self.now + delay)
                self.assertIsNone(self.dispatch())
                self.rpc.start.assert_called_once()
                self.now += delay
        self.assertEqual(self.job["state"], "paused")
        self.assertEqual(len(self.state["attempts"][TID]), 5)
        self.assertTrue(self.state["alerts"])

    def test_rolling_hour_is_per_thread_and_includes_recent_history(self):
        self.ready()
        self.state["attempts"] = {TID: [self.now - 50] * 5}
        self.assertIsNone(self.dispatch())
        self.assertEqual(self.job["state"], "paused")
        self.assertNotIn("thread/resume", self.rpc.calls)
        self.reset_fixture()
        self.ready()
        self.state["attempts"] = {TID: [self.now - 3600] * 5, OTHER: [self.now] * 5}
        self.assertEqual(self.dispatch()["id"], OTHER)
        self.assertEqual(self.state["attempts"][TID], [self.now])

    def test_timeout_after_write_quarantines_even_across_restart(self):
        self.ready()
        self.rpc.start.side_effect = TimeoutError()
        self.assertIsNone(self.dispatch())
        self.state = deepcopy(self.saves[-1])
        self.assertEqual(self.job["state"], "paused")
        self.assertTrue(self.state["alerts"])
        self.now += 3601
        self.scan()
        self.assertIsNone(self.dispatch())
        self.rpc.start.assert_called_once_with(TID, TURN)

    def test_disabled_tick_and_mock_doctor_do_not_write_or_start_worker(self):
        store = mock.Mock(spec=["read"])
        store.read.return_value = policy.fresh()
        self.assertFalse(app.handle("--tick", store)["enabled"])
        with mock.patch.object(app, "Monitor") as monitor, redirect_stdout(io.StringIO()), \
                mock.patch.object(app.os, "getenv", return_value=TID):
            monitor.return_value.__enter__.return_value = self.rpc
            self.assertEqual(app.doctor(store), 0)
        self.assertEqual(store.read.return_value, policy.fresh())
        self.assertNotIn("thread/resume", self.rpc.calls)
        self.rpc.start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
