"""Control-to-dispatch regression tests with a simulated clock and an in-memory JSON-RPC pipe."""
import json
import queue
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_recovery import app, policy, FixtureRPC, NOW, OTHER, TID, TURN, limits


class ResumePath(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = app.Store(Path(directory.name) / 'monitor')
        self.now = NOW
        self.source = FixtureRPC()
        self.sent = []
        self.lag = 2
        self.source.quota = limits(42)
        state = dict(policy.fresh(), enabled=True, since=NOW - 1000, cursor=NOW - 900,
                     account=policy.quota(self.source.quota, NOW)["account"])
        self.store.save(state)

        def setup_fake_process(client, *args, **kwargs):
            client._stdout_queue = queue.Queue()
            client._stderr_tail = []
            client.timeout_seconds = 0.1
            client._next_id = 1

        def pipe(client, payload):
            method, params = payload["method"], payload["params"]
            if method == "initialized":
                return
            if method == "initialize":
                result = {}
            elif method == "turn/start":
                self.assertEqual(self.store.read()['jobs'][TID]['state'], 'paused')
                self.sent.append(params)
                result = {"turn": {"id": OTHER, "status": "inProgress"}}
                if self.drop_reply:
                    client._stdout_queue.put(None)
                    return
            else:
                if method == 'account/rateLimits/read':
                    self.now += self.lag
                result = self.source.request(method, params)
            client._stdout_queue.put(json.dumps({"id": payload["id"], "result": result}))
            if method == "turn/start":
                client._stdout_queue.put(json.dumps({"method": "turn/completed", "params": {
                    "threadId": TID, "turn": {"id": OTHER, "status": "completed"}}}))

        def mock_launch(args, **kwargs):
            self.assertEqual(args[-1], "--worker")
            self.assertEqual(Path(args[-2]).name, "autoresume.py")
            app.worker(self.store)

        self.drop_reply = False
        self.launch = mock.Mock(side_effect=mock_launch)
        for patch in [
            mock.patch("subprocess.Popen", self.launch),
            mock.patch("socket.socket", side_effect=AssertionError("no network")),
            mock.patch.object(app.usage, "discover_codex_binary", return_value="offline-fixture"),
            mock.patch.object(app.usage.CodexRPCClient, "__init__", setup_fake_process),
            mock.patch.object(app.usage.CodexRPCClient, "_send", pipe),
            mock.patch.object(app.usage.CodexRPCClient, "close", lambda c: None),
            mock.patch.object(app.time, "time", side_effect=lambda: self.now),
        ]:
            patch.start()
            self.addCleanup(patch.stop)

    def tick(self, delta):
        self.now = NOW + delta
        return app.handle("--tick", self.store)

    def prepare(self):
        self.tick(-30)
        self.source.quota = limits()
        self.assertEqual(self.tick(1)["tasks"][0]["state"], "waiting")
        self.assertFalse(self.sent)
        self.source.quota = limits(0, at=NOW + 100)

    def test_delayed_rpc_must_start_original_worker_exactly_once(self):
        self.prepare()
        self.tick(100)
        self.tick(111)
        self.tick(130)
        self.assertEqual(self.launch.call_count, 1)
        self.assertEqual(self.source.calls.count("thread/resume"), 1)
        self.assertEqual(self.sent, [{"threadId": TID, "input": [
            {"type": "text", "text": "继续", "text_elements": []}]}])
        self.assertEqual(self.store.read()["jobs"][TID]["state"], "continued")

    def test_lost_receipt_stops_automatic_resend(self):
        self.prepare()
        self.drop_reply = True
        self.tick(100)
        self.tick(115)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.store.read()["jobs"][TID]["state"], "paused")

    def test_intermittent_workspace_signal_preserves_watch_and_rechecks(self):
        self.tick(-30)
        baseline = self.store.read()
        for change in [dict(spendControlReached=None),
                       dict(rateLimitReachedType="workspace_owner_credits_depleted"),
                       dict(spendControlReached=True)]:
            baseline["serial"] = self.store.read()["serial"]
            self.store.save(baseline)
            self.source.quota = limits(0)
            self.source.quota["rateLimitsByLimitId"]["codex"].update(change)
            report = self.tick(1)
            self.assertTrue(report["enabled"])
            self.assertEqual(report["nextCheck"], NOW + 100)
            self.assertNotIn("thread/list", self.source.calls)
        self.source.quota = limits(0, at=NOW + 100)
        self.tick(100)
        self.assertEqual(self.launch.call_count, 1)
        self.assertEqual(self.sent[0]["threadId"], TID)

    def test_held_account_cannot_switch(self):
        self.tick(-10)
        self.source.quota.update(accountId="other-account")
        self.source.quota["rateLimitsByLimitId"]["codex"]["spendControlReached"] = None
        self.assertFalse(self.tick(1)["enabled"])
        self.assertEqual(len(self.sent), 0)

    def test_workspace_credits_error_not_equivalent_to_window(self):
        self.lag = 0
        self.source.turn["error"]["message"] = "Your workspace is out of credits. Add credits to continue."
        self.tick(-30)
        self.source.quota = limits(0, at=NOW + 100)
        self.tick(100)
        self.assertFalse(self.sent)
        self.launch.assert_not_called()

    def test_no_dispatch_after_user_input_even_if_quota_restored(self):
        self.prepare()
        self.source.turn.update(id=OTHER, status="interrupted")
        self.tick(100)
        self.assertFalse(self.sent)
        self.launch.assert_not_called()
