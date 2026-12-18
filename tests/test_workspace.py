"""Offline workspace-credit cases. Never use a real session, binary or network."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from test_recovery import app, FixtureRPC, limits, NOW, OTHER, policy, TID, TURN


CREDIT_ERROR = "Your workspace is out of credits. Add credits to continue."


def depleted(at=NOW, *, owner=False, short=34, week=81):
    raw = limits(short, week, at)
    raw["ordinaryUsageAllowed"] = False
    raw["rateLimitsByLimitId"]["codex"]["rateLimitReachedType"] = (
        "workspace_owner_credits_depleted" if owner else "workspace_member_credits_depleted")
    return raw


class WorkspaceCredits(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        def patch(p):
            self.addCleanup(p.stop)
            return p.start()
        patch(mock.patch.object(policy.time, "time", side_effect=lambda: self.now))
        for target in ("subprocess.Popen", "socket.socket", "codex_usage.discover_codex_binary"):
            guard = patch(mock.patch(target, side_effect=AssertionError("offline fixtures only")))
            self.addCleanup(guard.assert_not_called)
        self.reset()

    def reset(self):
        self.rpc = FixtureRPC()
        self.rpc.turn["error"]["message"] = CREDIT_ERROR
        self.s = dict(policy.fresh(), enabled=True, since=NOW-300, cursor=NOW-300,
                      account=policy.account_key(limits()))
        self.step(-10, limits(32))

    def step(self, offset, raw):
        self.rpc.calls.clear()
        self.rpc.quota = raw
        self.now = NOW + offset
        policy.schedule(self.s, self.rpc, self.now)
        self.assertNotIn("thread/resume", self.rpc.calls)
        self.assertEqual(self.rpc.calls.count("account/rateLimits/read"), 1)
        return app.view(self.s, self.now)

    def dispatch(self):
        return policy.dispatch(self.s, self.rpc, TID, lambda s: None, self.now)

    def ready(self):
        self.step(1, depleted())
        self.step(100, limits(2, at=NOW+100))
        self.assertEqual(self.s["jobs"][TID]["state"], "queued")

    def test_pin_real_time_single_preflight_restart_and_no_early_release(self):
        self.step(-10, limits(35, at=NOW+3500))
        self.assertEqual(self.step(1, depleted(NOW+3500))["nextCheck"], NOW+3420)
        self.assertNotIn("thread/list", self.rpc.calls)
        self.assertEqual(self.step(3420, depleted(NOW+3500))["nextCheck"], NOW+3600)
        self.assertEqual(self.rpc.calls.count("thread/list"), 1)
        self.assertEqual(self.s["jobs"][TID]["state"], "waiting")
        self.assertEqual(self.s["schedule"]["after"], NOW-10)
        with tempfile.TemporaryDirectory() as tmp:
            store = app.Store(Path(tmp)/"monitor")
            store.save(self.s)
            text = store.path.read_text(encoding="utf-8")
            self.assertNotIn(CREDIT_ERROR, text)
            self.assertNotIn("offline-account", text)
            self.s = store.read()
        self.step(3440, depleted(NOW+3500))
        self.assertNotIn("thread/list", self.rpc.calls)
        self.step(3450, limits(10, at=NOW+3500))
        self.assertIsNone(self.dispatch())
        self.rpc.start.assert_not_called()
        self.step(3600, limits(10, at=NOW+3600))
        self.assertEqual(self.dispatch()["id"], OTHER)
        self.rpc.start.assert_called_once_with(TID, TURN)

    def test_past_boundary_does_not_admit_unrelated_ordinary_error(self):
        for workspace in (False, True):
            with self.subTest(workspace=workspace):
                self.reset()
                self.step(-10, limits(35, at=NOW+900))
                self.step(1, depleted(NOW+900))
                self.rpc.turn["completedAt"] = self.rpc.row["updatedAt"] = NOW + 1010
                if not workspace:
                    self.rpc.turn["error"]["message"] = "Usage limit"
                self.step(1020, depleted(NOW+2000))
                self.assertEqual(self.s["schedule"]["blocked"], NOW+1000)
                self.assertEqual(self.s["retry"], NOW+1320)
                self.assertEqual(self.s["attempts"], {})
                self.step(1320, limits(14, at=NOW+2000))
                if workspace:
                    self.assertEqual(self.s["jobs"][TID]["state"], "queued")
                else:
                    self.assertFalse(self.s["jobs"])

    def test_late_failure_after_preflight_and_no_scans_during_extended_hold(self):
        self.rpc.turn["status"] = "completed"
        self.step(1, depleted())
        self.step(100, depleted(NOW+2000))
        self.assertNotIn("thread/list", self.rpc.calls)
        self.rpc.turn.update(status="failed", completedAt=NOW+240)
        self.rpc.row["updatedAt"] = NOW+240
        self.step(400, depleted(NOW+2000))
        self.assertNotIn("thread/list", self.rpc.calls)
        self.assertFalse(self.s["jobs"])
        self.step(700, limits(45, at=NOW+2000))
        self.assertEqual(self.dispatch()["id"], OTHER)
        self.rpc.start.assert_called_once_with(TID, TURN)

    def test_second_full_window_delays_workspace_until_really_usable(self):
        self.step(1, depleted())
        self.step(100, limits(8, 100, NOW+100))
        self.assertEqual(self.s["jobs"][TID]["reset"], NOW+8100)
        self.assertIsNone(self.dispatch())
        self.step(8100, limits(1, 1, NOW+8100))
        self.assertEqual(self.dispatch()["id"], OTHER)
        self.rpc.start.assert_called_once_with(TID, TURN)

    def test_no_deadline_without_valid_server_windows(self):
        self.s.pop("schedule")
        raw = depleted()
        raw["rateLimitsByLimitId"]["codex"]["primary"] = None
        self.step(2, raw)
        self.assertTrue(self.s["enabled"])
        self.assertFalse(self.s.get("schedule", {}).get("blocked"))
        self.step(1000, limits(12, at=NOW+1000))
        self.assertFalse(self.s["jobs"])
        self.rpc.start.assert_not_called()

    def test_clear_requires_positive_permission_clear_flags_matching_snapshots_and_fresh_windows(self):
        self.step(1, depleted())
        for delta, field in enumerate(("spend", "unknown", "missing", "stale", "window",
                                       "conflict", "other", "permission"), 1):
            raw = limits(11, at=NOW+5000)
            b = raw["rateLimitsByLimitId"]["codex"]
            if field == "spend":
                b["spendControlReached"] = True
            elif field == "unknown":
                b.pop("spendControlReached")
            elif field == "missing":
                b.pop("rateLimitReachedType")
            elif field == "stale":
                b["secondary"]["resetsAt"] = NOW
            elif field == "window":
                b["primary"] = None
            elif field == "conflict":
                raw["rateLimits"] = dict(b, spendControlReached=True)
            elif field == "other":
                b["rateLimitReachedType"] = "workspace_owner_usage_limit_reached"
            else:
                raw["ordinaryUsageAllowed"] = None
            self.step(300 * delta, raw)
            self.assertTrue(self.s["enabled"])
            self.assertEqual(self.s["jobs"][TID]["state"], "waiting")
            self.assertNotIn("thread/list", self.rpc.calls)
            self.assertIsNone(self.dispatch())
            self.assertFalse(self.s["attempts"])
        self.step(2700, limits(11, at=NOW+5000))
        self.assertEqual(self.dispatch()["id"], OTHER)
        self.rpc.start.assert_called_once_with(TID, TURN)

    def test_second_check_rejects_workspace_relock_account_change_and_edited_error(self):
        for change in ("relock", "account", "message", "queue", "revision", "missing"):
            with self.subTest(change=change):
                self.reset()
                self.ready()
                def intervene():
                    if change == "relock":
                        self.rpc.quota = depleted(NOW+1500)
                    elif change == "account":
                        self.rpc.quota = dict(depleted(NOW+1500), accountId="other")
                    elif change == "message":
                        self.rpc.turn["error"]["message"] = "Usage limit"
                    elif change == "queue":
                        self.rpc.queue.append("pending")
                    elif change == "revision":
                        self.rpc.revision = "v2"
                    elif change == "missing":
                        self.rpc.quota["rateLimitsByLimitId"]["codex"].pop("rateLimitReachedType")
                self.rpc.on_resume = intervene
                self.assertIsNone(self.dispatch())
                self.rpc.start.assert_not_called()
                if change == "relock":
                    # The previous server snapshot has a nearer checkpoint
                    # (NOW+200) than the five-minute read-only fallback.
                    self.assertEqual(self.s["retry"], NOW+200)
                    self.assertEqual(self.s["jobs"][TID]["state"], "waiting")
                    self.step(200, limits(8, at=NOW+1500))
                    self.assertEqual(self.s["jobs"][TID]["state"], "queued")
                if change == "account":
                    self.assertFalse(self.s["schedule"]["workspace"])
                    self.assertEqual(self.s["jobs"][TID]["state"], "paused")

    def test_only_the_credit_signal_can_lift_the_workspace_veto(self):
        for signal in ("workspace_owner_usage_limit_reached", "workspace_extra", None):
            self.reset()
            raw = depleted()
            raw["rateLimitsByLimitId"]["codex"]["rateLimitReachedType"] = signal
            self.step(1, raw)
            self.step(100, limits(3, at=NOW+100))
            self.assertFalse(self.s["jobs"])
        for reason in ("willRetry", "billing", "older"):
            self.reset()
            if reason == "willRetry":
                self.rpc.turn["error"]["willRetry"] = True
            elif reason == "billing":
                self.rpc.turn["error"]["message"] = "Add credits to continue."
            else:
                self.rpc.turn["completedAt"] = NOW-120
            self.step(1, depleted())
            self.step(100, limits(3, at=NOW+100))
            self.assertFalse(self.s["jobs"])

    def test_disable_clears_outage_and_doctor_cannot_dispatch(self):
        self.step(1, depleted())
        original = json.dumps(self.s, sort_keys=True)
        store = mock.Mock(spec=["read"])
        store.read.return_value = self.s
        self.rpc.quota = limits(4)
        with mock.patch.object(app, "Monitor") as monitor, redirect_stdout(io.StringIO()), \
                mock.patch.object(app.os, "getenv", return_value=TID):
            monitor.return_value.__enter__.return_value = self.rpc
            self.assertEqual(app.doctor(store), 0)
            self.rpc.quota["rateLimitsByLimitId"]["codex"].pop("rateLimitReachedType")
            self.assertEqual(app.doctor(store), 2)
        self.assertEqual(json.dumps(self.s, sort_keys=True), original)
        self.assertNotIn("thread/resume", self.rpc.calls)
        self.rpc.start.assert_not_called()
        policy.disable(self.s)
        self.assertNotIn("schedule", self.s)
        self.assertFalse(self.s["jobs"])
