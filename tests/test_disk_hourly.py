import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from modules import disk_hourly as dh
from modules.alert.disk_report import disk_card
from modules.alert.queue import load_event

LIMITS = {"/data": (200, 100), "/data/disk2": (400, 200)}
NOW = 1800000000


class HourlyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.history = self.state / "disk-hourly.json"
        self.cache = self.state / "disk-users.json"

    def run_sample(self, *, gb=200, **kwargs):
        fields = dict(
            f_blocks=1000 * dh.GIB,
            f_frsize=1,
            f_flag=0,
            f_bavail=gb * dh.GIB,
            f_files=100,
            f_favail=1,
        )
        fields.update(kwargs)
        path = str(self.state)
        dev = os.stat(path).st_dev
        table = {path: (f"{os.major(dev)}:{os.minor(dev)}", "ext4")}
        with patch.object(os, "fstatvfs", return_value=SimpleNamespace(**fields)):
            return dh.sample(path, 200, 100, table)[0]

    def test_limits(self):
        for arg in (
            "relative:2:1",
            "/tmp/../data:2:1",
            "/data:0:0",
            "/data:4:4",
            "/a:1:3",
            "/b:3:-1",
            "/c:3:x",
        ):
            with self.assertRaises(argparse.ArgumentTypeError):
                dh.parse_mount(arg)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            dh.main(["--mount", "/data:2:1", "--mount", "/data:3:2"])

    def test_boundaries(self):
        self.assertEqual(self.run_sample(gb=200), "ok")
        self.assertEqual(self.run_sample(f_bavail=200 * dh.GIB - 1), "warning")
        self.assertEqual(self.run_sample(gb=100), "warning")
        self.assertEqual(self.run_sample(f_bavail=100 * dh.GIB - 1), "critical")
        self.assertEqual(self.run_sample(gb=0), "full")
        self.assertEqual(self.run_sample(f_favail=0), "full")
        self.assertEqual(self.run_sample(f_files=0, f_favail=0), "ok")
        self.assertEqual(self.run_sample(f_flag=os.ST_RDONLY), "error")
        self.assertEqual(self.run_sample(f_frsize=0), "error")
        self.assertEqual(self.run_sample(f_bavail=1, f_blocks=0), "error")

    def test_unmounted_unsupported_or_changed(self):
        path = str(self.state)
        for table in ({}, {path: ("1:2", "nfs")}, {path: ("0:0", "ext4")}):
            with patch.object(
                os, "fstatvfs", side_effect=AssertionError("wrong mount")
            ):
                self.assertEqual(dh.sample(path, 2, 1, table)[0], "error")
        with patch.object(os, "open", side_effect=PermissionError()):
            self.assertEqual(dh.sample(path, 2, 1, {path: ("1:2", "ext4")})[0], "error")

    def test_quick_drop_then_flicker_and_recovery(self):
        for levels, expected in [
            (["ok", "critical", "critical", "full", "warning", "full"], [1, 3]),
            (
                ["warning", "critical", "ok", "critical", "ok", "ok", "critical"],
                [0, 1, 6],
            ),
            (["warning", "error", "error", "critical"], [0, 1, 3]),
            (["critical", "warning", "warning", "critical"], [0, 3]),
            (["critical", "warning", "critical"], [0]),
            (["warning"] * 21, [0, 20]),
            (["critical", "error"] * 5, [0, 1]),
            (["error", "ok", "ok", "error"], [0, 3]),
        ]:
            actual = []
            state = {}
            for h, s in enumerate(levels):
                state, notify = dh.transition(state, s, NOW + h * 3600)
                if notify:
                    actual.append(h)
            self.assertEqual(actual, expected)

    def test_invalid_state_or_clock_reversal(self):
        for last in [
            None,
            {"level": [], "last": NOW},
            {"level": "warning", "last": NOW + 50},
        ]:
            self.assertTrue(dh.transition(last, "warning", NOW)[1])

    def test_no_collection_or_side_effect_in_preview(self):
        with (
            patch.object(dh, "enqueue", side_effect=AssertionError("delivery")),
            patch.object(os, "scandir", side_effect=AssertionError("walk")),
            patch.object(dh, "mount_table", return_value={}),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            dh.check(LIMITS, self.state, NOW)
        self.assertEqual(list(self.state.iterdir()), [])

    def test_combined_events_independent_cooldown(self):
        notices = []

        def tick(hour, levels):
            states = [(level, "sample") for level in levels]
            with (
                patch.object(dh, "sample", side_effect=states),
                patch.object(
                    dh, "enqueue", side_effect=lambda *a, **kw: notices.append(kw)
                ),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                dh.check(LIMITS, self.state, NOW + hour * 3600, publish=True)

        self.history.write_text("{")
        self.cache.write_text("broken")
        tick(0, ["warning", "warning"])
        self.assertIn("/data/disk2", notices[0]["body"])
        tick(1, ["warning", "warning"])
        tick(2, ["critical", "warning"])
        self.assertNotIn("/data/disk2", notices[-1]["body"])
        tick(3, ["critical", "error"])
        self.assertIn("/data/disk2", notices[-1]["body"])
        self.assertEqual(
            [n["severity"] for n in notices], ["warning", "critical", "critical"]
        )

    def test_busy_lock(self):
        with (
            dh.exclusive_lock(self.state / "disk-hourly.lock"),
            patch.object(
                dh, "runtime_paths", return_value=SimpleNamespace(state_dir=self.state)
            ),
            patch.object(dh, "check", side_effect=AssertionError("duplicate")),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(dh.main(["--mount", "/data:2:1", "--enqueue"]), 1)

    def test_two_disks_use_one_queued_card_and_no_scan(self):
        self.cache.write_text(
            json.dumps(
                {
                    "current": dict(
                        host=dh.socket.gethostname(),
                        at=NOW,
                        mounts=sorted(LIMITS),
                        complete=True,
                        users={"alice": 3 * dh.GIB},
                    )
                }
            )
        )
        with (
            patch.object(dh, "mount_table", return_value={}),
            patch.object(os, "scandir", side_effect=AssertionError("walk")),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            dh.check(LIMITS, self.state, NOW, publish=True)
            dh.check(LIMITS, self.state, NOW + dh.HOUR, publish=True)
        (path,) = (self.state / "alerts/pending").glob("*.json")
        event = load_event(path)
        self.assertEqual(event["severity"], "critical")
        report = event["details"]["disk_report"]
        card = disk_card(event["title"], event["severity"], report, event["advice"])
        elements = card["body"]["elements"]
        self.assertEqual(len(elements[0]["columns"]), 2)
        visible = json.dumps(elements[:-1], ensure_ascii=False)
        self.assertEqual(visible.count("未挂载"), 2)
        for term in ("全部监测盘", "alice", "3.0 GiB"):
            self.assertIn(term, visible)
        self.assertNotIn("暂无用户快照", visible)

    def test_failed_enqueue_does_not_consume_cooldown(self):
        with (
            patch.object(dh, "mount_table", return_value={}),
            patch.object(dh, "enqueue", side_effect=OSError("full")),
            self.assertRaises(OSError),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            dh.check(LIMITS, self.state, NOW, publish=True)
        self.assertFalse(self.history.exists())

    def ranking(self):
        return dh.ranking(self.cache, NOW, "local", LIMITS)

    def test_missing_or_bad_cache(self):
        self.assertIn("暂无", self.ranking()[0])
        for raw in [b"{}", b"x" * 270000, b"[]", b"\xff"]:
            self.cache.write_bytes(raw)
            self.assertEqual(self.ranking()[1], [])
        self.cache.unlink()
        os.mkfifo(self.cache)
        self.assertIn("不可读", self.ranking()[0])

    def test_actual_usage_only_from_fresh_complete_snapshot(self):
        curr = dict(
            complete=True,
            host="local",
            mounts=sorted(LIMITS),
            at=NOW,
            users={"alice": 4 * dh.GIB, "bob": 7 * dh.GIB, "new": 100 * dh.GIB},
        )
        self.cache.write_text(json.dumps({"current": curr}))
        self.assertEqual(
            self.ranking()[1],
            [("new", "100.0 GiB"), ("bob", "7.0 GiB"), ("alice", "4.0 GiB")],
        )
        for changes in (
            dict(complete=False),
            dict(at=NOW + 1),
            dict(at=NOW - 32 * 3600),
            dict(mounts=["/data"]),
            dict(host="other"),
            dict(users={"alice": -1}),
        ):
            self.cache.write_text(json.dumps({"current": dict(curr, **changes)}))
            self.assertEqual(self.ranking()[1], [])
