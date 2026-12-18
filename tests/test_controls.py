"""End-to-end controls against in-memory protocol fixtures and a disposable state directory."""
from __future__ import annotations

import io
import json
import os
import queue
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from test_recovery import FixtureRPC, NOW, TID, TURN, OTHER, app, limits, policy


class Controls(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.store = app.Store(Path(d.name) / "store")
        self.rpc = FixtureRPC()
        self.now = NOW
        for target in ("subprocess.Popen", "socket.socket", "codex_usage.discover_codex_binary"):
            forbidden = mock.patch(target, side_effect=AssertionError("only offline fixtures"))
            sentinel = forbidden.start()
            self.addCleanup(forbidden.stop)
            self.addCleanup(sentinel.assert_not_called)
        clock = mock.patch.object(app.time, "time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def seed(self):
        state = policy.fresh()
        state.update(enabled=True, since=NOW - 2, cursor=NOW - 2,
                     account=policy.quota(limits(), NOW)["account"])
        policy.scan(state, self.rpc, self.now)
        self.store.save(state)
        return state

    def test_doctor_gate_and_read_only_when_off(self):
        monitor = app.Monitor.__new__(app.Monitor)
        with mock.patch.object(app.usage.CodexRPCClient, "_send") as pipe:
            for method in ("thread/resume", "turn/start", "thread/start", "thread/fork",
                           "thread/queue/add", "thread/queue/start"):
                with self.assertRaises(policy.Unsafe):
                    monitor._send({"method": method})
            pipe.assert_not_called()
        app.worker(self.store)
        self.assertFalse(app.handle("--tick", self.store)["enabled"])
        self.assertFalse(app.handle("--status", self.store)["enabled"])
        self.assertFalse(self.store.root.exists())

    def test_doctor_fails_closed_during_dispatch(self):
        with self.store.lock("scan"), mock.patch.object(app, "ROOT", self.store.root), \
                mock.patch.object(app, "doctor") as doctor, redirect_stdout(io.StringIO()):
            self.assertEqual(app.main(["--doctor"]), 2)
            doctor.assert_not_called()
        self.assertFalse(self.store.path.exists())

    def test_switch_off_preempts_stale_worker_at_pipe(self):
        state = self.seed()
        state["attempts"][TID] = [NOW]
        self.store.save(state)
        self.assertFalse(app.handle("--disable", self.store)["enabled"])
        self.assertEqual(self.store.read()["attempts"][TID], [NOW])
        self.assertEqual(self.store.read()["jobs"], {})
        w = app.Writer.__new__(app.Writer)
        w.store, w.state, w.tid = self.store, state, TID
        with mock.patch.object(app.usage.CodexRPCClient, "_send") as pipe:
            for method in ("thread/resume", "turn/start"):
                with self.assertRaises(app.Stale):
                    w._send({"method": method, "params": {"threadId": TID}})
            pipe.assert_not_called()
        with self.assertRaises(app.Stale):
            self.store.save(state)

    def test_disk_restart_and_unknown_receipt_never_resend(self):
        self.seed()
        self.now += 100
        self.rpc.quota = limits(0, at=self.now)
        state = self.store.read()
        policy.scan(state, self.rpc, self.now)
        self.rpc.start.side_effect = TimeoutError()
        policy.dispatch(state, self.rpc, TID, self.store.save, self.now)
        restored = app.Store(self.store.root)
        if os.name == "posix":
            self.assertEqual(restored.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(restored.read()["jobs"][TID]["state"], "paused")
        self.assertNotIn("private-text", restored.path.read_text(encoding="utf-8"))
        self.assertNotIn("offline-account", restored.path.read_text(encoding="utf-8"))
        self.assertTrue(app.handle("--clear-paused", restored)["enabled"])
        latest = restored.read()
        self.assertEqual(latest["attempts"][TID], [self.now])
        self.now += 100000
        self.rpc.row["updatedAt"] = self.now
        self.rpc.quota = limits(100, at=self.now)
        policy.scan(latest, self.rpc, self.now)
        self.assertFalse(latest["jobs"])
        self.rpc.start.assert_called_once_with(TID, TURN)

    def test_forked_and_non_desktop_threads_ignored(self):
        for attrs in ({"forkedFromId": OTHER}, {"parentThreadId": OTHER},
                      {"attachedToThreadId": OTHER}, {"originator": "cli"}, {"ephemeral": True}):
            self.rpc = FixtureRPC()
            self.rpc.row.update(attrs)
            self.assertEqual(list(policy.threads(self.rpc)), [])
            self.assertEqual(self.rpc.calls, ["thread/list"])

    def test_writer_conflict_does_not_force_a_send(self):
        state = self.seed()
        self.now += 100
        self.rpc.quota = limits(0, at=self.now)
        policy.scan(state, self.rpc, self.now)
        self.rpc.on_resume = mock.Mock(side_effect=policy.Busy())
        policy.dispatch(state, self.rpc, TID, self.store.save, self.now)
        self.assertEqual(state["jobs"][TID]["next"], self.now + 30)
        self.rpc.start.assert_not_called()

    def test_worker_requires_terminal_id_and_stops_on_other_errors(self):
        for status, error, expected in (("completed", None, True), ("interrupted", None, False),
                                        ("failed", "unauthorized", False), ("failed", "usageLimitExceeded", True)):
            w = app.Writer.__new__(app.Writer)
            w.tid, w.completed, w.denied = TID, {}, False
            w._stdout_queue = queue.Queue()
            for tid in (OTHER, TID):
                turn = dict(id=TURN, status=status if tid == TID else "completed",
                            error={"codexErrorInfo": error} if error else None)
                w._stdout_queue.put(json.dumps(dict(method="turn/completed", params=dict(threadId=tid, turn=turn))))
            w._stdout_queue.put(None)
            self.assertEqual(w.follow(dict(id=TURN, status="inProgress")), expected)

    def test_old_snapshot_is_never_a_permission_to_dispatch(self):
        self.seed()
        self.now += 100
        with mock.patch.object(app, "Monitor") as monitor:
            monitor.return_value.__enter__.return_value = self.rpc
            report = app.handle("--tick", self.store)
        self.assertEqual(report["nextCheck"], self.now + 30)
        self.assertEqual(report["tasks"][0]["state"], "waiting")
        self.rpc.start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
