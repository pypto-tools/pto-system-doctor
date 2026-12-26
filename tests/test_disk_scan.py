"""Disk report checks use small temporary directories and a private alert spool."""

import contextlib
import fcntl
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from modules import disk_scan
from modules.alert.disk_report import disk_card

REPO = Path(__file__).resolve().parents[1]


class ScanTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.disk2 = self.data / "disk2"
        self.disk2.mkdir()
        self.record = self.root / "scan"

    def test_expansion_mount_boundary_and_names(self):
        for path in (
            "pyptouser/alice",
            "users/bob",
            "x\ny\tz",
            "disk2/other",
            ".hidden",
        ):
            (self.data / path).mkdir(parents=True)
        (self.data / "link").symlink_to(self.disk2, target_is_directory=True)
        with (
            patch.object(disk_scan, "mounts", return_value={str(self.disk2): None}),
            self.record.open("w") as stream,
            contextlib.redirect_stdout(stream),
        ):
            disk_scan.scan([str(self.data)], 2)
        top, coverage = disk_scan.results(self.record, 10, 0, 5)
        self.assertEqual({name for name, _ in top}, {"alice", "bob", "x?y?z"})
        self.assertIn("3/3", coverage)

    def test_interrupted_or_failed_records(self):
        self.record.write_text(
            '[["fast", "slow"], [], false, [0, 0]]\n[0, 4096]\n[1, 4'
        )
        for status, label in [(124, "超时"), (0, "读取失败")]:
            top, coverage = disk_scan.results(self.record, 10, status, 1)
            self.assertEqual(top, [("fast", "4.0 KiB")])
            self.assertIn(label, coverage)
            self.assertIn("未扫：slow", coverage)
        self.record.write_text("[")
        top, coverage = disk_scan.results(self.record, 10, 124, 1)
        self.assertFalse(top)
        self.assertIn("未完成", coverage)

    def test_interleaving_and_separate_top_limits(self):
        other = self.root / "other"
        (other / "small").mkdir(parents=True)
        for name in ("large", "larger"):
            (self.data / name).mkdir()
        roots = [str(self.data), str(other)]
        items, _, _ = disk_scan.targets(roots)
        self.assertEqual([group for _, group in items[:2]], [0, 1])

        def size(path):
            return {"small": 1, "large": 200, "larger": 300}.get(Path(path).name, 0)

        with (
            patch.object(disk_scan, "measure", side_effect=size),
            self.record.open("w") as stream,
            contextlib.redirect_stdout(stream),
        ):
            disk_scan.scan(roots, 2)
        top, _ = disk_scan.results(self.record, 1, 0, 5)
        self.assertEqual(
            [name for name, _ in top], [str(self.data / "larger"), str(other / "small")]
        )

    def test_partial_directory_list_and_duplicate_mounts(self):
        self.disk2.rmdir()
        (self.data / "users/alice").mkdir(parents=True)
        with (
            patch.object(disk_scan, "MAX_TARGETS", 1),
            self.record.open("w") as stream,
            contextlib.redirect_stdout(stream),
        ):
            self.assertFalse(disk_scan.targets([str(self.data)] * 2)[2])
            (self.data / "users/bob").mkdir()
            disk_scan.scan([str(self.data)] * 2, 1)
            top, coverage = disk_scan.results(self.record, 5, 0, 2)
        self.assertEqual(len(top), 1)
        self.assertIn("上限", coverage)

    def alert(self, available, workers=2, ok=True):
        conf = self.root / "test.conf"
        conf.write_text(f'''MOUNT_POINT="{self.data}"
SCAN_DIR="{self.data}"
DISK_ALERT_SSH_ADDRESS="test-host"
THRESHOLD_GIB=100
EXTRA_ALERT_MOUNTS="{self.disk2}:400GiB {self.disk2}:5"
SCAN_WORKERS={workers}
DU_TIMEOUT=5
TOP_N=10
ALERT_COOLDOWN_HOURS=20
ALERT_DELIVERY=queue
''')
        # Capacity and mountpoint checks are stubbed. du sees only the fixture.
        shell = r"""
mountpoint() { return 0; }
curl() { touch "$PTO_TOOL_ROOT/network"; return 99; }
df() {
  echo 'Filesystem Size Used Avail Use% Mounted'
  local value=107374182400
  if [[ "${!#}" == */disk2 ]]; then value="$FREE_BYTES"; fi
  echo "/dev/test 1T 0 $value 75% ${!#}"
}
export -f mountpoint curl df
exec ./pto-system-doctor disk alert
"""
        result = subprocess.run(
            ["bash", "-c", shell],
            cwd=REPO,
            env=dict(
                os.environ,
                PTO_TOOL_ROOT=str(self.root),
                PTO_CONFIG_FILE=str(conf),
                FREE_BYTES=str(available),
                STATE_DIR=str(self.root / "state"),
                LOG_DIR=str(self.root / "logs"),
            ),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        self.assertFalse((self.root / "network").exists())
        return result.stderr

    def test_exact_gib_limits_scope_and_queued_cooldown(self):
        (self.data / "healthy").mkdir()
        (self.disk2 / "users/bob").mkdir(parents=True)
        threshold = 400 * 1024**3
        self.assertNotIn("scanning", self.alert(threshold))
        self.assertIn("scanning", self.alert(threshold - 1))
        self.assertNotIn("scanning", self.alert(threshold - 1))
        (event_path,) = (self.root / "state/alerts/pending").glob("*.json")
        event = json.loads(event_path.read_text())
        self.assertEqual(event["severity"], "critical")
        report = event["details"]["disk_report"]
        self.assertEqual(report["mounts"][0]["available"], "399.9 GiB")
        self.assertEqual(report["mounts"][0]["threshold"], "400GiB")
        self.assertEqual([name for name, _ in report["ranking"]], ["bob"])
        self.assertIn("SSH test-host", event["body"])
        self.assertIn(
            "低于 400GiB",
            json.dumps(
                disk_card(event["title"], event["severity"], report, []),
                ensure_ascii=False,
            ),
        )

    def test_exclusion_and_limits_before_any_work(self):
        state = self.root / "state"
        state.mkdir()
        for workers in [0, 5]:
            self.assertIn("invalid SCAN_WORKERS", self.alert(0, workers, ok=False))
        with (state / "disk-monitor.lock").open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            self.assertIn("already in progress", self.alert(0, ok=False))
        self.assertFalse((state / "last_alert").exists())
        self.assertFalse((state / "alerts").exists())
