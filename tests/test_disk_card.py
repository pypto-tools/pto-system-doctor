import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
import sys
import unittest
from unittest.mock import patch

from modules.alert.disk_report import (
    MAX_CARD_BYTES,
    _card_size,
    _mounts,
    disk_card,
)
from modules.alert.feishu import FeishuClient, FeishuConfig, event_blocks
from modules.alert.queue import load_event


def strings(data):
    return json.dumps(data, ensure_ascii=False)


class DiskCardTest(unittest.TestCase):
    def setUp(self):
        self.mounts = [
            ["/data", "4T", "3T", "1T", "25", "10%", "0"],
            ["/data/disk2", "8T", "7.8T", "200G", "3", "10%", "1"],
        ]
        self.report = dict(
            mounts=_mounts(self.mounts),
            ranking=[(f"user{i:02d}", f"{101 - i}G") for i in range(1, 21)],
            ip="192.0.2.7",
            when="2026-12-25 10:00",
            scan="/data",
            coverage="扫描覆盖：20/20 个目录",
            overview="Filesystem Summary\ntmpfs /run",
        )

    def card(self):
        return disk_card("磁盘空间告警", "critical", self.report, ["核对目录归属"])

    def test_two_columns_and_folded_details(self):
        card = self.card()
        self.assertEqual(card["schema"], "2.0")
        self.assertEqual(card["header"]["template"], "red")
        first, *body, panel = card["body"]["elements"]
        self.assertEqual(first["flex_mode"], "bisect")
        self.assertEqual(len(first["columns"]), 2)
        self.assertIn("/data/disk2 · 剩余 200G", strings(first["columns"][0]))
        self.assertIn("低于 10%", strings(first))
        ranks = [b for b in body if b["tag"] == "column_set"]
        self.assertEqual(len(ranks), 3)
        self.assertTrue(all(len(r["columns"]) == 2 for r in ranks))
        self.assertIn("服务器公网 IP：192.0.2.7", strings(body))
        self.assertIn("扫描覆盖", strings(body))
        self.assertEqual(panel["tag"], "collapsible_panel")
        self.assertFalse(panel["expanded"])
        for i in range(1, 21):
            key = f"user{i:02d}"
            self.assertEqual(strings(card).count(key), 1)
            self.assertIn(key, strings(body if i <= 6 else panel))
        for key in ["tmpfs", "核对目录归属", "其余 14 项"]:
            self.assertIn(key, strings(panel))
            self.assertNotIn(key, strings(body))

    def test_empty_and_partial_results(self):
        self.report.update(ranking=[], coverage="")
        self.assertIn("没有可用", strings(self.card()["body"]["elements"][:-1]))
        self.report["coverage"] = "⚠️ 扫描未完成（超时 2s） 1/2 个目录，未扫：slow"
        self.report["ranking"] = [("fast", "1G")]
        visible = strings(self.card()["body"]["elements"][:-1])
        for part in ("扫描未完成", "超时", "slow", "fast"):
            self.assertIn(part, visible)

    def test_literal_and_long_names(self):
        name = "very_long_name_**_tag_<at id=all></at>"
        self.report["ranking"] = [(name, "3T"), ("空 格", "1G"), ("other", "7M")]
        visible, panel = (
            self.card()["body"]["elements"][:-1],
            self.card()["body"]["elements"][-1],
        )
        self.assertIn("…  3T", strings(visible))
        self.assertIn("空 格", strings(visible))
        self.assertIn(name, strings(panel))
        self.assertNotIn("lark_md", strings(self.card()))

    def test_duplicate_mount_and_multiple_alerts(self):
        self.assertEqual(len(_mounts(self.mounts + [self.mounts[0]])), 2)
        rows = [[f"/disk{i}", "5T", "4T", "1T", "20", "30%", "1"] for i in range(6)]
        self.report["mounts"] = _mounts(rows)
        self.assertIn("含 2 个告警", strings(self.card()["body"]["elements"][:-1]))
        self.assertIn("/disk5", strings(self.card()["body"]["elements"][-1]))

    def test_paths_keep_account_names_in_compact_rows(self):
        path = "/data/disk2/pyptouser/alice"
        self.report["ranking"] = [(path, "2T")]
        elements = self.card()["body"]["elements"]
        self.assertIn("alice  2T", strings(elements[:-1]))
        self.assertIn(path, strings(elements[-1]))

    def test_extra_large_overview_is_bounded(self):
        self.report["overview"] = "tmpfs 中文 /run\n" * 5000
        card = self.card()
        self.assertLessEqual(_card_size(card), MAX_CARD_BYTES)
        self.assertIn("部分内容已省略", strings(card))
        self.assertIn("user20", strings(card))
        self.assertIn("剩余 200G", strings(card["body"]["elements"][:-1]))

    def test_extra_mount_alert_and_cooldown(self):
        # Exercise the public shell entrypoint with synthetic disk stats and a local sink.
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            scan = root / "users"
            scan.mkdir()
            (scan / "example name").mkdir()
            config = root / "sample.conf"
            config.write_text(f'''MOUNT_POINT="/data"
SCAN_DIR="{scan}"
THRESHOLD_PCT=10
EXTRA_ALERT_MOUNTS="/data/disk2:10 /data:5"
TOP_N=20
SERVER_PUBLIC_IP="8.8.8.8"
FEISHU_KEYWORD="sample"
FEISHU_WEBHOOK="https://example.invalid/webhook"
FEISHU_MAX_ATTEMPTS=1
ALERT_COOLDOWN_HOURS=20
DU_TIMEOUT=5
ALERT_DELIVERY="direct"
''')
            script = r"""
df() {
    echo "Filesystem Size Used Available Use% Mounted"
    if [[ "${!#}" == /data/disk2 ]]; then
        echo "/dev/mock2 8T 7.8T 200G 97% /data/disk2"
    else
        echo "/dev/mock1 4T 3T 1T 75% /data"
    fi
}
curl() {
    printf '%s\n' "${!#}" >> "$PTO_TOOL_ROOT/messages"
    echo '{"code":0}'
}
export -f df curl
./pto-system-doctor disk alert
./pto-system-doctor disk alert
"""
            subprocess.run(
                ["bash", "-ec", script],
                cwd=Path(__file__).resolve().parents[1],
                env=dict(
                    os.environ,
                    PTO_TOOL_ROOT=tmp,
                    PTO_CONFIG_FILE=str(config),
                    STATE_DIR=str(root / "state"),
                    LOG_DIR=str(root / "logs"),
                ),
                check=True,
                capture_output=True,
                timeout=15,
            )
            (payload,) = (root / "messages").read_text().splitlines()
            card = json.loads(payload)["card"]
            self.assertEqual(card["header"]["template"], "red")
            first, second = card["body"]["elements"][0]["columns"]
            self.assertIn("/data/disk2 · 剩余 200G", strings(first))
            self.assertIn("/data · 剩余 1T", strings(second))
            self.assertIn("example name", strings(card))
            self.assertEqual(strings(card["header"]).count("sample"), 1)

    def test_both_transports_render_the_same_card(self):
        cmd = [
            sys.executable,
            "-B",
            "-m",
            "modules.alert.disk_report",
            "--when",
            self.report["when"],
            "--ip",
            self.report["ip"],
            "--keyword",
            "test-key",
            "--mode",
            "alert",
            "--scan",
            "/data",
            "--status",
            "0",
            "--timeout",
            "5",
            "--top",
            "20",
        ]
        for mount in self.mounts:
            cmd.extend(["--mount", *mount])
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        data = Path(temp.name) / "results"
        data.write_text(
            json.dumps([[f"user{i:02d}" for i in range(1, 21)], [], False, [0] * 20])
            + "\n"
            + "".join(json.dumps([i, 100 - i]) + "\n" for i in range(20))
        )
        cmd.extend(["--results", str(data)])
        payload = self.report["overview"]

        def run(extra):
            return subprocess.run(
                cmd + extra,
                text=True,
                input=payload,
                check=True,
                capture_output=True,
                cwd=Path(__file__).resolve().parents[1],
            ).stdout

        message = json.loads(run([]))
        self.assertEqual(message["msg_type"], "interactive")
        with TemporaryDirectory() as state:
            run(["--queue", state, "--cooldown", "72000"])
            (path,) = (Path(state) / "alerts/pending").glob("*.json")
            event = load_event(path)
        self.assertEqual(event["severity"], "critical")
        self.assertEqual(event["dedupe_key"], "disk-alert")
        self.assertEqual(event["cooldown_seconds"], 72000)
        self.assertIn("user20", strings(event_blocks(event)))
        self.assertIn("tmpfs", strings(event_blocks(event)))
        self.assertNotIn("test-key", strings(event))
        card = self.private_card(event)
        self.assertEqual(card, message["card"])
        self.assertEqual(strings(card).count("test-key"), 1)

    def private_card(self, event):
        client = FeishuClient(FeishuConfig(receive_id="mock", keyword="test-key"))
        with (
            patch.object(client, "token", return_value="mock"),
            patch.object(client, "_api") as api,
        ):
            client.send_private(event)
        api.assert_called_once()
        return json.loads(api.call_args.kwargs["body"]["content"])

    def test_normal_weekly_report(self):
        self.report["mounts"] = _mounts(self.mounts[:1])
        card = disk_card("磁盘周报", "info", self.report, [])
        self.assertEqual(card["header"]["template"], "blue")
        self.assertNotIn("⚠", strings(card))
        self.assertIn("可用 25%", strings(card))

    def test_incomplete_layout_keeps_plain_body(self):
        event = dict(
            source="disk",
            severity="critical",
            title="Alert",
            body="Legacy body",
            details={"disk_report": {"mounts": []}},
        )
        self.assertIn("Legacy body", strings(self.private_card(event)))

    def test_old_disk_event_uses_original_format(self):
        card = self.private_card(
            dict(source="disk", title="Old", severity="critical", body="Legacy body")
        )
        self.assertIn("Legacy body", strings(card))
        self.assertNotIn("collapsible_panel", strings(card))
