import contextlib
import errno
import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from modules import disk_quota as dq
from modules.disk_mounts import Mount


class QuotaTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.dict(os.environ, PTO_TOOL_ROOT=temp.name))
        self.dev = self.stack.enter_context(
            patch.object(dq, "device_for", return_value=("/dev/mock", 12))
        )
        self.account = self.stack.enter_context(
            patch.object(dq, "account", return_value=2001)
        )
        self.stack.enter_context(
            patch.object(
                dq.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="alice")
            )
        )
        self.stub = self.stack.enter_context(
            patch.object(dq, "kernel", side_effect=self.kernel)
        )
        self.on = True
        self.flags = dq.ACCOUNTING | dq.ENFORCEMENT
        self.saved = dq.Record(
            uid=2001, used=1024**3, soft=300, hard=500, ihard=12, isoft=9, inodes=4
        )
        self.changes = []
        self.args = ["--mount", "/data", "--user", "alice"]
        self.plan = ["set", *self.args, "--soft", "2GiB", "--hard", "3GiB"]

    def kernel(self, dev, op, uid=0, record=None):
        if op == dq.GETFMT:
            if not self.on:
                raise OSError(errno.ESRCH, "not active")
            return record
        if op == dq.GET_STATE:
            if self.flags is None:
                raise OSError(errno.ENOSYS, "unsupported")
            return dq.QuotaState(version=1, flags=self.flags)
        if op == dq.GET:
            return self.saved
        if op == dq.NEXT:
            if uid <= 2001:
                return self.saved
            raise OSError(errno.ESRCH, "no more")
        self.assertEqual((op, uid), (dq.SET, 2001))
        self.assertEqual(record.valid, 1)
        self.changes.append((record.soft, record.hard))
        self.saved.soft, self.saved.hard = record.soft, record.hard

    def invoke(self, args, expect=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(dq.main([*args, "--json"]), expect)
        return json.loads(out.getvalue())[0]

    def test_disabled_never_activates(self):
        self.on = False
        self.assertFalse(self.invoke(["--mount", "/data"])["enabled"])
        self.assertIn("未启用", self.invoke(self.plan, 1)["error"])
        self.assertTrue(all(c.args[1] == dq.GETFMT for c in self.stub.call_args_list))

    def test_list_and_preview_are_read_only(self):
        row = self.invoke(["list", "--mount", "/data"])["rows"][0]
        self.assertEqual(row["hard_bytes"], 500 * 1024)
        self.assertEqual(row["used_bytes"], 1024**3)
        self.assertFalse(self.invoke(self.plan)["applied"])
        self.assertFalse(self.invoke(["clear", *self.args])["applied"])
        self.assertEqual(self.changes, [])

    def test_explicit_changes_only_block_limits(self):
        with patch.object(dq, "require_root") as guard:
            self.assertTrue(self.invoke([*self.plan, "--apply"])["applied"])
            self.assertEqual(self.saved.ihard, 12)
            self.assertTrue(self.invoke(["clear", *self.args, "--apply"])["applied"])
        self.assertEqual(guard.call_count, 2)
        self.assertEqual(self.changes, [(2 * 1024**2, 3 * 1024**2), (0, 0)])

    def test_root_required(self):
        with patch("os.geteuid", return_value=2001):
            self.assertIn("root", self.invoke([*self.plan, "--apply"], 1)["error"])
            self.stub.assert_not_called()

    def test_protect_system_and_current_usage(self):
        self.saved.used = 4 * 1024**3
        self.invoke(self.plan, 1)
        self.account.return_value = 0
        self.invoke(["clear", *self.args], 1)
        self.assertEqual(self.changes, [])

    def test_mount_changed(self):
        self.dev.side_effect = [("/dev/x", 2), ("/dev/y", 3)]
        with patch.object(dq, "require_root"):
            self.invoke([*self.plan, "--apply"], 1)
        self.assertEqual(self.changes, [])

    def test_readback_mismatch(self):
        def ignore_write(device, op, *args, **kw):
            if op != dq.SET:
                return self.kernel(device, op, *args, **kw)

        self.stub.side_effect = ignore_write
        with patch.object(dq, "require_root"):
            self.assertIn("不一致", self.invoke([*self.plan, "--apply"], 1)["error"])

    def test_accounting_only_or_unknown_never_writes(self):
        for flags, expected in [(dq.ACCOUNTING, False), (None, None)]:
            with self.subTest(flags=flags), patch.object(dq, "require_root"):
                self.flags = flags
                status = self.invoke(["status", "--mount", "/data"])
                self.assertTrue(status["enabled"])
                self.assertIs(status["enforced"], expected)
                self.assertEqual(
                    self.invoke(["list", *self.args])["rows"][0]["used_bytes"], 1024**3
                )
                self.assertIn(
                    "拒绝写入", self.invoke([*self.plan, "--apply"], 1)["error"]
                )
                self.assertFalse(self.changes)

    def test_recheck_enforcement_and_usage_before_writing(self):
        for change in ("enforcement", "usage", "limits"):

            def concurrent_update(*args):
                if self.dev.call_count == 2:
                    if change == "enforcement":
                        self.flags = dq.ACCOUNTING
                    elif change == "usage":
                        self.saved = dq.Record(used=4 * 1024**3, soft=300, hard=500)
                    else:
                        self.saved = dq.Record(used=0, soft=300, hard=400)
                return "/dev/mock", 12

            self.dev.reset_mock()
            self.dev.side_effect = concurrent_update
            self.flags = dq.ACCOUNTING | dq.ENFORCEMENT
            self.saved = dq.Record(used=0, soft=300, hard=500)
            with self.subTest(change=change), patch.object(dq, "require_root"):
                self.assertIn(
                    "已中止", self.invoke([*self.plan, "--apply"], 1)["error"]
                )
                self.assertFalse(self.changes)

    def test_reject_ambiguous_or_unsafe_parameters(self):
        for args in [
            ["set", *self.args],
            ["clear", "--mount", "/data", "--apply"],
            [*self.plan, "--ap"],
            [*self.plan, "--mount", "/data/disk2"],
            [*self.plan, "--user", "bob", "--apply"],
            [*self.plan, "--soft", "1GiB", "--apply"],
            [*self.plan, "--hard", "4GiB", "--apply"],
            ["set", *self.args, "--soft", "1.0000001KiB", "--hard", "2GiB"],
            ["list", *self.args, "--apply"],
            [*self.plan[:-1], "0GiB"],
            [*self.plan[:-1], "1GiB"],
            [*self.plan[:-1], "100"],
        ]:
            with (
                self.subTest(args=args),
                self.assertRaises(SystemExit),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                dq.main(args)
        self.stub.assert_not_called()

    def test_fractional_units_are_exact(self):
        self.assertEqual(dq.size("1.5TiB"), 1536 * 1024**3)

    def test_kernel_error_is_not_disabled(self):
        self.stub.side_effect = PermissionError(errno.EPERM, "access denied")
        self.assertIn("error", self.invoke(["--mount", "/data"], 1))


class MountTest(unittest.TestCase):
    def test_exact_local_device_required(self):
        with patch.object(
            dq, "mounts", return_value={"/d": Mount("8:1", "ext4", "/", "/dev/test")}
        ):
            for path in ("/", "/d/sub", "/data"):
                with self.assertRaises(dq.DoctorError):
                    dq.device_for(path)
            with patch.object(
                dq.os, "stat", return_value=SimpleNamespace(st_mode=0, st_dev=12)
            ):
                with self.assertRaises(dq.DoctorError):
                    dq.device_for("/d")
