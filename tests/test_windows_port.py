"""Portability tests. Fake data only; real OS locks run on the host platform."""
import errno
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from test_recovery import app, policy, limits, FixtureRPC, NOW, TID

SCRIPTS = Path(app.__file__).resolve().parent
spec = importlib.util.spec_from_file_location("preview", SCRIPTS.parents[2] / "windows" / "preview.py")
preview = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preview)


class WindowsPort(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / "测试 profile"
        self.root.mkdir()
        self.store = app.Store(self.root / "store")

    def test_native_exe_lookup_no_script_or_implicit_cwd(self):
        find = app.usage.windows_binary
        shim = self.root / "codex.cmd"
        shim.touch()
        with self.assertRaises(app.usage.UsageReadError):
            find(None, str(self.root))
        exe = self.root / "codex.exe"
        exe.touch()
        self.assertEqual(find(None, ';.;"' + str(self.root) + '"'), str(exe))
        self.assertEqual(find(str(exe), ""), str(exe))
        for bad in (str(shim), "codex.exe", str(self.root / "missing.exe")):
            with self.assertRaises(app.usage.UsageReadError):
                find(bad, str(self.root))

    def test_localappdata_must_be_absolute(self):
        with mock.patch.object(sys, "platform", "win32"), mock.patch.dict(
                os.environ, LOCALAPPDATA=str(self.root)):
            self.assertEqual(app.recovery_root(), self.root / "QuotaWake" / "Recovery")
            self.assertFalse((self.root / "QuotaWake").exists())
            for value in ("", "relative"):
                os.environ["LOCALAPPDATA"] = value
                with self.assertRaises(RuntimeError):
                    app.recovery_root()

    def test_worker_process_options(self):
        with mock.patch.object(sys, "platform", "win32"), \
                mock.patch.object(subprocess, "CREATE_NEW_PROCESS_GROUP", 512, create=True), \
                mock.patch.object(subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True):
            self.assertEqual(app.usage.process_options(), {"creationflags": 0x08000000})
            self.assertEqual(app.usage.process_options(worker=True), {"creationflags": 0x08000200})

    def test_windows_lock_offset_contention_and_unlock(self):
        crt = mock.Mock(LK_NBLCK=2, LK_NBRLCK=4, LK_UNLCK=0)
        lock = self.root / "sample.lock"
        lock.touch()
        with mock.patch.object(sys, "platform", "win32"), mock.patch.dict(sys.modules, msvcrt=crt), \
                lock.open("rb") as f:
            f.seek(6)
            with self.assertRaises(ValueError):
                with app.file_lock(f, wait=False, shared=True):
                    self.assertEqual(f.tell(), 0)
                    raise ValueError("test unwind")
            self.assertEqual(crt.locking.call_args_list, [
                mock.call(f.fileno(), 4, 1), mock.call(f.fileno(), 0, 1)])
            crt.locking.side_effect = PermissionError(errno.EACCES, "busy")
            with self.assertRaises(BlockingIOError):
                with app.file_lock(f, wait=False):
                    self.fail("accepted lock collision")
        self.assertEqual(lock.read_bytes(), b"")

    def test_real_process_lock_contention_on_host(self):
        # This child imports no CLI command handler and uses a temporary lock only.
        probe = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from autoresume import file_lock
try:
    with Path(sys.argv[2]).open('rb') as f:
        with file_lock(f, wait=False, shared=True):
            pass
except BlockingIOError:
    sys.exit(73)
"""
        def attempt():
            return subprocess.run([sys.executable, "-B", "-c", probe, str(SCRIPTS),
                                   str(self.store.root / "scan.lock")], timeout=10).returncode
        with self.store.lock("scan"):
            self.assertEqual(attempt(), 73)
        self.assertEqual(attempt(), 0)
        self.assertFalse(self.store.path.exists())

    def test_replace_failure_preserves_original_serial_and_contents(self):
        state = policy.fresh()
        self.store.save(state)
        before = self.store.path.read_bytes()
        state["reason"] = "新的内容"
        with mock.patch.object(os, "replace", side_effect=PermissionError("denied")):
            with self.assertRaises(PermissionError):
                self.store.save(state)
        self.assertEqual(state["serial"], 1)
        self.assertEqual(before, self.store.path.read_bytes())
        self.assertEqual(set(x.name for x in self.store.root.iterdir()), {"control.lock", "state.json"})

    def test_retry_closed_temp_only_once_after_sharing_violation(self):
        state = policy.fresh()
        original = os.replace
        times = []
        def replace(src, dst):
            times.append(src)
            if len(times) == 1:
                exc = PermissionError("sharing violation")
                exc.winerror = 32
                raise exc
            original(src, dst)
        with mock.patch.object(os, "replace", side_effect=replace):
            self.store.save(state)
        self.assertEqual(times, [times[0]] * 2)
        self.assertEqual(self.store.read()["serial"], 1)

    def test_preview_redacts_held_tasks_for_personal_account(self):
        state = dict(policy.fresh(), enabled=True, account=policy.account_key(limits()))
        state["jobs"][TID] = dict(state="waiting")
        raw = dict(limits(12), accountId="personal-id")
        report = preview.report(preview.snapshot(raw, state, NOW))
        self.assertIn("不接管", report)
        for protected in ("personal-id", "等待中 1", TID, state["account"]):
            self.assertNotIn(protected, report)
        self.assertTrue(state["enabled"])
        self.assertIn(TID, state["jobs"])

    def test_supplementary_bucket_can_display_but_cannot_authorize(self):
        raw = limits(30)
        raw["rateLimitsByLimitId"]["codex"]["planType"] = "plus"
        raw["rateLimitsByLimitId"]["codex-spark"] = {"limitId": "codex-spark"}
        rows, note, _ = preview.snapshot(raw, policy.fresh(), NOW)
        self.assertEqual(rows[300][0], 70)
        self.assertIn("Plus", note)
        self.assertIn("不可确认恢复", note)
        with self.assertRaises(policy.Unsafe):
            policy.quota(raw, NOW)

    def test_doctor_never_falls_back_when_target_is_outside_current_scope(self):
        rpc = FixtureRPC()
        rpc.row["id"] = "00000000-0000-4000-8000-000000000009"
        with mock.patch.object(app, "ROOT", self.store.root), \
                mock.patch.object(app, "Monitor") as monitor, \
                mock.patch.object(app.time, "time", return_value=NOW), \
                mock.patch.object(app.os, "getenv", return_value=TID):
            monitor.return_value.__enter__.return_value = rpc
            code, message = preview.doctor()
        self.assertEqual(code, 2)
        self.assertIn("不会改查其他会话", message)
        self.assertEqual(rpc.calls, ["account/rateLimits/read", "thread/list"])
        self.assertFalse(self.store.root.exists())

    def test_preview_only_reads_quota_and_doctor_uses_read_only_monitor(self):
        rpc = FixtureRPC()
        with mock.patch.object(app, "ROOT", self.store.root), \
                mock.patch.object(app, "Monitor") as monitor, \
                mock.patch.object(app, "Writer", side_effect=AssertionError("no writer")), \
                mock.patch.object(app.time, "time", return_value=NOW), \
                mock.patch.object(app.os, "getenv", return_value=TID):
            monitor.return_value.__enter__.return_value = rpc
            text = preview.report(preview.read_quota())
            self.assertEqual(rpc.calls, ["account/rateLimits/read"])
            self.assertIn("5 小时：剩余 0%", text)
            self.assertIn("每周：剩余 38%", text)
            code, message = preview.doctor()
            self.assertEqual(code, 0)
            self.assertIn("恢复请求 0 · 发送请求 0", message)
            self.assertFalse(set(rpc.calls) - app.READ)
            self.assertFalse(self.store.root.exists())
