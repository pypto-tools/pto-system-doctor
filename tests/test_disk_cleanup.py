import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from modules import disk_cleanup as dc
from modules.disk_mounts import mounts


class PreviewTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "files"
        self.root.mkdir()
        self.config = self.base / "config"
        self.config.mkdir()
        env = patch.dict(os.environ, PTO_TOOL_ROOT=str(self.base))
        env.start()
        self.addCleanup(env.stop)

    def make(self, name, content=b"test"):
        f = self.root / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(content)
        return f

    def scan(self, *args, days=40):
        options, _ = dc.options(["--root", str(self.root), *args])
        scan = dc.Scan(options, mounts())
        scan.now += days * dc.DAY
        return scan.run()

    def test_categories_and_files(self):
        data = [
            self.make("x/CMakeFiles/demo.dir/f.cpp.o"),
            self.make("x/CMakeFiles/demo.dir/f.hpp.gch"),
            self.make("a/ascend/log/debug/a.log.2.gz"),
            self.make(".cache/pip/http-v2/a/" + "a" * 56 + ".body"),
            self.make(".npm/_cacache/content-v2/hash"),
        ]
        package = self.make(
            "installers/Ascend-cann-toolkit_9.3.0~weekly.20261223.01_linux-aarch64.run"
        )
        result = self.scan()
        self.assertTrue(result["complete"])
        self.assertEqual(result["groups"], 5)
        self.assertEqual(
            result["low_risk_bytes"], sum(f.stat().st_blocks * 512 for f in data)
        )
        self.assertEqual(result["review_bytes"], package.stat().st_blocks * 512)
        self.assertEqual(result["category_files"]["cmake"], 2)
        result = self.scan("--files")
        self.assertEqual(
            {r["path"] for r in result["rows"]}, {str(p) for p in [*data, package]}
        )
        self.assertTrue(all(f.read_bytes() == b"test" for f in [*data, package]))

    def test_recent_access_never_counted_as_old(self):
        f = self.make("build/CMakeFiles/test.o")
        os.utime(f, (1, 1))
        self.assertFalse(self.scan(days=0)["rows"])
        self.assertEqual(self.scan(days=6)["groups"], 1)

    def test_groups_stay_within_the_requested_scope(self):
        first = self.make("CMakeFiles/one.dir/f.o")
        second = self.make("CMakeFiles/two.dir/f.o")
        args, _ = dc.options(
            ["--root", str(first.parent), "--root", str(second.parent)]
        )
        scanner = dc.Scan(args, mounts())
        scanner.now += 10 * dc.DAY
        rows = scanner.run()["rows"]
        self.assertEqual(
            {row["path"] for row in rows}, {str(first.parent), str(second.parent)}
        )
        self.assertTrue(all(row["files"] == 1 for row in rows))

    def test_new_installer_is_flagged_for_manual_review(self):
        args, _ = dc.options(["--root", str(self.root)])
        scanner = dc.Scan(args, mounts())
        package = self.make("Ascend-cann_9.2.0_linux-aarch64.run")
        os.utime(package, (scanner.now + 1, scanner.now + 1))
        result = scanner.run()
        self.assertEqual(result["low_risk_bytes"], 0)
        self.assertEqual(result["category_files"], {"cann": 1})
        self.assertEqual(result["rows"][0]["risk"], "review")
        self.assertIn("保留", result["rows"][0]["note"])

    def test_protected_areas_links_and_unknown_files(self):
        for name in (
            "torchair_wrapper_pch_cache",
            "torch-air",
            "docker",
            "install",
            "models",
            ".git",
            "checkpoints",
        ):
            self.make(f"{name}/CMakeFiles/a.o")
        for f in (
            "d/CMakeFiles/source.cpp",
            "a.log",
            "not-ascend/log/run/debug.log",
            "other.run",
            "d/aaa.o",
            "Ascend-hdk-950-npu-driver_12_linux-aarch64.run",
            "build_output/branch/a.safetensors",
            "cann-9.3.0/CMakeFiles/a.o",
        ):
            self.make(f)
        hard = self.make("h/CMakeFiles/f.o")
        os.link(hard, self.root / "t.o")
        (hard.parent / "linked.o").symlink_to(hard)
        os.mkfifo(hard.parent / "fifo.o")
        (self.root / "loop").symlink_to(self.root)
        self.assertEqual(self.scan()["groups"], 0)

    def test_exclusions(self):
        self.make("alice/a/CMakeFiles/a.o")
        self.make("bob/ascend/log/run/test.log")
        self.make("c/CMakeFiles/abc.o")
        self.assertEqual(self.scan("--exclude-user", str(os.getuid()))["groups"], 0)
        self.assertEqual(
            self.scan(
                "--exclude-user",
                "alice",
                "--exclude-path",
                str(self.root / "c"),
                "--exclude-type",
                "ascend-log",
            )["groups"],
            0,
        )
        (self.config / "disk-cleanup.conf").write_text(
            'ROOTS="'
            + str(self.root)
            + '"\nEXCLUDE_USERS="alice"\nEXCLUDE_TYPES="ascend-log"\n'
        )
        args, _ = dc.options(["--preview"])
        scan = dc.Scan(args, mounts())
        scan.now += 40 * dc.DAY
        self.assertEqual(scan.run()["category_files"], {"cmake": 1})

    def test_unresolved_exemption_is_visible(self):
        self.make("reserved/CMakeFiles/f.o")
        self.make("demo/CMakeFiles/f.o")
        with patch.object(dc.pwd, "getpwnam", side_effect=KeyError):
            result = self.scan("--exclude-user", "reserved")
        self.assertEqual(result["unresolved_users"], ["reserved"])
        self.assertEqual(result["groups"], 1)
        self.assertIn("/demo/", result["rows"][0]["path"])
        self.assertEqual(result["rows"][0]["risk"], "low")

    def test_fast_metadata_lookups_are_paced(self):
        args, _ = dc.options(["--root", str(self.root)])
        scanner = dc.Scan(args, mounts())
        scanner.seen = 128
        with (
            patch.object(dc.time, "monotonic", return_value=scanner.started),
            patch.object(dc.time, "process_time", return_value=scanner.cpu_start),
            patch.object(dc.time, "sleep") as sleep,
        ):
            scanner.check()
        self.assertAlmostEqual(sleep.call_args.args[0], 128 / dc.ENTRIES_PER_SECOND)

    def test_venv_and_build_output_are_manual(self):
        self.make("venv/pyvenv.cfg")
        self.make("venv/abc")
        self.make("project/.venv/other")
        self.make("repo/build_output/test/weights.bin")
        self.assertEqual(self.scan(days=15)["category_files"], {"build-output": 1})
        results = self.scan()
        self.assertEqual(results["category_files"], {"build-output": 1, "venv": 2})
        self.assertEqual(results["low_risk_bytes"], 0)

    def test_hash_requires_budget_and_equal_content(self):
        root = "tests/frozen/data/in/"
        contents = [b"1234", b"abcd", b"abcd"]
        files = [
            self.make(root + str(i) + ".pt", value) for i, value in enumerate(contents)
        ]
        self.assertEqual(self.scan()["hashed_bytes"], 0)
        self.assertEqual(self.scan("--hash-mib", "1", days=4)["hashed_bytes"], 0)
        result = self.scan("--hash-mib", "1")
        self.assertEqual(result["category_files"], {"duplicate": 1})
        self.assertEqual(result["hashed_bytes"], 12)
        self.assertEqual(result["review_bytes"], files[1].stat().st_blocks * 512)
        self.assertTrue(result["rows"][0]["note"])

    def test_budget_does_not_guess_duplicates(self):
        for name in ("a", "b"):
            self.make(f"frozen/data/in/{name}.bin", b"A" * (dc.MIB + 1))
        result = self.scan("--hash-mib", "1")
        self.assertEqual(result["groups"], 0)
        self.assertEqual(result["hashed_bytes"], 0)
        self.assertFalse(result["complete"])

    def test_truncated_vs_display_limit(self):
        for i in range(3):
            self.make(f"{i}/CMakeFiles/f.o")
        result = self.scan("--max-entries", "2")
        self.assertEqual(result["visited"], 2)
        self.assertFalse(result["complete"])
        result = self.scan("--limit", "1")
        self.assertEqual(len(result["rows"]), 1)
        self.assertEqual(result["groups"], 3)
        self.assertTrue(result["complete"])

    def test_symlink_root_missing_mount_and_submount(self):
        self.make("sub/CMakeFiles/a.o")
        link = self.base / "link"
        link.symlink_to(self.root)
        args, _ = dc.options(["--root", str(link)])
        self.assertFalse(dc.Scan(args, mounts()).run()["complete"])
        missing = self.scan("--require-mount", str(self.root))
        self.assertFalse(missing["complete"])
        self.assertEqual(missing["visited"], 0)
        table = mounts()
        table[str(self.root / "sub")] = None
        args, _ = dc.options(["--root", str(self.root)])
        scanner = dc.Scan(args, table)
        scanner.now += 40 * dc.DAY
        self.assertEqual(scanner.run()["groups"], 0)

    def test_lock_timeout_and_scope(self):
        args = ["--root", str(self.root)]
        with (
            dc.exclusive_lock(self.base / "state" / "disk-cleanup.lock"),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(dc.main(args), 1)
        with patch.object(dc.time, "monotonic", side_effect=[1, 60]):
            self.assertEqual(self.scan()["stopped"], "时间上限")
        for extra in (
            ["--apply"],
            ["--delete"],
            ["--timeout", "3600"],
            ["--root", str(self.root / "sub")],
        ):
            with (
                contextlib.redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                dc.options(args + extra)
        with self.assertRaises(dc.DoctorError):
            dc.options(["--root", "/"])

    def test_json_partial_exit(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(
                dc.main(["--preview", "--root", str(self.root / "missing"), "--json"]),
                3,
            )
        self.assertFalse(json.loads(out.getvalue())["complete"])
