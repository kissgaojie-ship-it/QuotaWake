"""Quota clock and rollover tests. Every transport, clock and worker is simulated."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_recovery import app, FixtureRPC, limits, NOW, OTHER, policy, TID


class Timing(unittest.TestCase):
    def setUp(self):
        self.rpc = FixtureRPC()
        self.now = NOW
        self.rpc.quota = limits(50)
        self.state = dict(policy.fresh(), enabled=True, since=NOW-1000, cursor=NOW-900,
                          account=policy.quota(self.rpc.quota, NOW)["account"])
        clock = mock.patch.object(policy.time, "time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        for target in ("subprocess.Popen", "socket.socket", "codex_usage.discover_codex_binary"):
            forbidden = mock.patch(target, side_effect=AssertionError("fixture only"))
            guard = forbidden.start()
            self.addCleanup(forbidden.stop)
            self.addCleanup(guard.assert_not_called)

    def step(self, delta=0):
        self.now = NOW + delta
        self.rpc.calls.clear()
        policy.schedule(self.state, self.rpc, self.now)
        self.rpc.start.assert_not_called()
        self.assertNotIn("thread/resume", self.rpc.calls)
        self.assertEqual(self.rpc.calls.count("account/rateLimits/read"), 1)
        return app.view(self.state, self.now)

    def test_healthy_only_queries_quota_and_respects_earlier_reset(self):
        self.rpc.quota = limits(10, at=NOW + 5000)
        self.assertEqual(self.step()["nextCheck"], NOW + policy.NORMAL_INTERVAL)
        self.assertEqual(self.rpc.calls, ["account/rateLimits/read"])
        self.rpc.quota = limits(50)
        self.assertEqual(self.step(99)["nextCheck"], NOW + 100)
        self.assertEqual(self.rpc.calls, ["account/rateLimits/read"])

    def test_hold_stops_scans_and_cancel_prevents_recovery(self):
        self.rpc.quota = limits()
        view = self.step()
        self.assertEqual(view["tasks"][0]["state"], "waiting")
        self.assertEqual(view["nextCheck"], NOW + 100)
        self.assertEqual(self.step(10)["nextCheck"], NOW + 100)
        self.assertEqual(self.rpc.calls, ["account/rateLimits/read"])
        self.rpc.turn.update(id=OTHER, status="interrupted")
        self.rpc.quota = limits(20, at=NOW + 120)
        self.assertEqual(self.step(100)["tasks"], [])
        self.assertIn("thread/turns/list", self.rpc.calls)

    def test_late_failure_during_outage_and_sleep_is_discovered(self):
        self.rpc.turn.update(status="completed")
        self.rpc.quota = limits()
        self.assertEqual(self.step()["tasks"], [])
        self.rpc.turn.update(status="failed", completedAt=NOW + 85)
        self.rpc.row["updatedAt"] = NOW + 85
        self.rpc.quota = limits(10, at=NOW + 200)
        self.assertEqual(self.step(175)["tasks"][0]["state"], "queued")
        self.assertEqual(self.state["jobs"][TID]["reset"], NOW + 100)

    def test_reset_crossed_between_polls_requires_actual_failed_turn(self):
        self.step()
        self.rpc.quota = limits(0, at=NOW + 110)
        self.rpc.turn["completedAt"] = self.rpc.row["updatedAt"] = NOW + 90
        self.assertEqual(self.step(110)["tasks"][0]["state"], "queued")
        self.assertEqual(self.state["jobs"][TID]["reset"], NOW + 100)

    def test_after_reset_or_before_activation_is_not_eligible(self):
        self.step()
        self.rpc.quota = limits(0, at=NOW + 150)
        self.rpc.turn["completedAt"] = self.rpc.row["updatedAt"] = NOW + 101
        self.assertEqual(self.step(110)["tasks"], [])
        self.assertEqual(self.state["attempts"], {})

    def test_second_window_blocks_and_reschedules(self):
        self.rpc.quota = limits()
        self.step()
        self.rpc.quota = limits(5, 100, NOW + 150)
        self.assertEqual(self.step(100)["nextCheck"], NOW + 8150 - 180)
        self.assertNotIn("thread/list", self.rpc.calls)
        self.assertEqual(self.state["jobs"][TID]["state"], "waiting")
        self.rpc.quota = limits(0, 4, NOW + 8150)
        self.assertEqual(self.step(8150)["tasks"][0]["state"], "queued")

    def test_authenticated_reset_and_account_are_required(self):
        self.rpc.quota = limits()
        self.step()
        with self.assertRaises(policy.UsageReadError):
            self.step(101)
        self.rpc.quota = dict(limits(0, at=NOW + 110), accountId="changed")
        with self.assertRaises(policy.Unsafe):
            self.step(110)
        self.assertNotIn("thread/list", self.rpc.calls)
        self.rpc.start.assert_not_called()

    def test_backoff_only_reads_due_target_and_preserves_limits(self):
        self.rpc.quota = limits()
        self.step()
        self.rpc.quota = limits(15, at=NOW + 150)
        self.step(100)
        policy.retry(self.state, TID, self.state["jobs"][TID], self.now, "busy")
        self.assertEqual(self.step(110)["nextCheck"], NOW + 130)
        self.assertEqual(self.rpc.calls, ["account/rateLimits/read"])
        self.assertEqual(self.step(130)["tasks"][0]["state"], "queued")
        self.assertEqual(self.rpc.calls, ["account/rateLimits/read", "thread/turns/list"])

    def test_long_outage_reads_no_sessions_before_single_three_minute_preflight(self):
        self.rpc.quota = limits(100, at=NOW + 3500)
        self.assertEqual(self.step()["nextCheck"], NOW + 3420)
        self.assertEqual(self.rpc.calls, ["account/rateLimits/read"])
        self.assertEqual(self.step(3419)["nextCheck"], NOW + 3420)
        self.assertEqual(self.rpc.calls, ["account/rateLimits/read"])
        self.rpc.turn["completedAt"] = self.rpc.row["updatedAt"] = NOW + 3300
        report = self.step(3420)
        self.assertEqual(report["nextCheck"], NOW + 3600)
        self.assertEqual(report["tasks"][0]["state"], "waiting")
        self.assertEqual(self.rpc.calls.count("thread/list"), 1)
        self.assertEqual(self.step(3550)["nextCheck"], NOW + 3600)
        self.assertEqual(self.rpc.calls, ["account/rateLimits/read"])
        self.assertEqual(self.state["attempts"], {})
        self.rpc.quota = limits(0, at=NOW + 3600)
        self.assertEqual(self.step(3600)["tasks"][0]["state"], "queued")
        self.assertIn("thread/list", self.rpc.calls)
        self.assertIn("thread/turns/list", self.rpc.calls)

    def test_deadline_moves_after_preflight_and_no_early_send(self):
        self.rpc.quota = limits(100)
        self.assertEqual(self.step()["tasks"][0]["state"], "waiting")
        self.rpc.quota = limits(100, at=NOW + 500)
        self.assertEqual(self.step(100)["nextCheck"], NOW + 420)
        self.assertEqual(self.state["jobs"][TID]["reset"], NOW + 600)
        self.assertNotIn("thread/list", self.rpc.calls)
        self.assertEqual(self.step(420)["nextCheck"], NOW + 600)
        self.assertIn("thread/list", self.rpc.calls)
        self.rpc.quota = limits(0, at=NOW + 600)
        self.assertEqual(self.step(550)["tasks"][0]["state"], "waiting")
        self.rpc.turn["status"] = "completed"
        self.assertEqual(self.step(600)["tasks"], [])
        self.rpc.start.assert_not_called()

    def test_preflight_wakeup_when_healthy_never_scans_before_reset(self):
        self.rpc.quota = limits(20, at=NOW + 300)
        self.assertEqual(self.step()["nextCheck"], NOW + 220)
        self.assertEqual(self.step(220)["nextCheck"], NOW + 400)
        self.assertEqual(self.rpc.calls, ["account/rateLimits/read"])
        self.rpc.quota = limits(0, at=NOW + 400)
        self.rpc.turn["status"] = "interrupted"
        self.assertEqual(self.step(400)["tasks"], [])
        self.assertIn("thread/list", self.rpc.calls)

    def test_upgrade_and_restart_preserve_auth_and_deadline_without_private_contents(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = app.Store(Path(tmp) / "store")
            store.save(self.state)  # v1.4 state with no clock fields
            with mock.patch.object(app, "Monitor") as monitor:
                monitor.return_value.__enter__.return_value = self.rpc
                report = app.handle("--tick", store)
            self.assertEqual(report["usage"]["buckets"][0]["windows"][0]["remaining_percent"], 38)
            self.assertNotIn("private-text", repr(report))
            self.assertNotIn("offline-account", repr(report))
            state = app.Store(store.root).read()
            self.assertEqual(state["since"], NOW - 1000)
            self.assertTrue(state["enabled"])
            self.assertNotIn("usage", state)
            self.assertEqual(app.view(state, NOW)["nextCheck"], NOW + 100)
            policy.disable(state)
            self.assertIsNone(app.view(state, NOW)["nextCheck"])
            self.assertNotIn("schedule", state)
