"""On-demand, bounded inventory of cleanup candidates. No delete operation."""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import stat
import sys
import time

from modules.common import (
    DoctorError,
    exclusive_lock,
    format_size,
    parse_data_config,
    runtime_paths,
)
from modules.disk_mounts import mounts

DAY = 86400
MIB = 1024**2
ENTRIES_PER_SECOND = 2000
RULES = {
    "cmake": (5, "CMake 中间文件"),
    "ascend-log": (3, "Ascend 日志"),
    "pip": (7, "pip HTTP 缓存"),
    "npm": (7, "npm 缓存"),
    "cann": (0, "CANN 安装包"),
    "build-output": (14, "测试构建产物"),
    "venv": (30, "虚拟环境"),
    "duplicate": (14, "重复测试输入"),
}
LOW = {"cmake", "ascend-log", "pip", "npm"}
PROTECTED = {
    ".git",
    ".svn",
    ".ssh",
    ".gnupg",
    ".codex",
    ".claude",
    ".config",
    "docker",
    "containerd",
    "models",
    "model",
    "checkpoints",
    "weights",
    "datasets",
    "shared-models",
    "huggingface",
    "modelscope",
    "evidence",
    "proof",
    "install",
    "driver",
    "firmware",
    "node_modules",
}
CANN = re.compile(
    r"Ascend-cann(?P<kind>-toolkit|-950-ops)?_(?P<version>\d+\.\d+\.\d+)"
    r"(?:~weekly\.(?P<date>\d{8})\.\d+)?_linux-(?:aarch64|x86_64)\.run"
)
LOG = re.compile(r"[^/]+\.log(?:\.\d+)?(?:\.gz)?$")
DATA = (".bin", ".pt", ".npy", ".npz", ".pkl")
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
LOCAL_FS = {"ext4", "xfs", "btrfs", "tmpfs", "overlay"}


def absolute(s):
    if (
        not os.path.isabs(s)
        or os.path.normpath(s) != s
        or s.startswith("//")
        or s == "/"
        or not s.isprintable()
    ):
        raise DoctorError(f"请指定具体目录的规范绝对路径 {s!r}")
    return Path(s)


def directory(path, excluded):
    # Never resolve a symlink in a scan root or in a file reopened for verification.
    fd = os.open("/", DIR_FLAGS)
    try:
        for part in path.parts[1:]:
            child = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            if os.fstat(fd).st_uid in excluded:
                raise PermissionError("豁免用户的目录")
        return fd
    except BaseException:
        os.close(fd)
        raise


def protected(name):
    value = name.lower()
    return (
        value in PROTECTED
        or "torchair" in value.replace("-", "").replace("_", "")
        or value.startswith("cann-")
        and value[5:6].isdigit()
        or not name.isprintable()
    )


def modified(s):
    return max(s.st_atime, s.st_mtime, s.st_ctime)


def classify(path):
    """Return rule and display group. Only matching files count toward a group."""
    name = path.name
    parts = path.parts
    if CANN.fullmatch(name):
        return "cann", path
    if name.endswith((".o", ".pch", ".gch")) and "CMakeFiles" in parts:
        return "cmake", Path(*parts[: parts.index("CMakeFiles") + 1])
    if LOG.fullmatch(name):
        for d in path.parents:
            if (
                d.name in ("run", "debug")
                and d.parent.name == "log"
                and d.parent.parent.name.lower() == "ascend"
            ):
                return "ascend-log", d
    if "pip" in parts or ".npm" in parts:
        for d in path.parents:
            if (
                d.name in ("http", "http-v2")
                and d.parent.name == "pip"
                and d.parent.parent.name == ".cache"
                and re.fullmatch(r"[0-9a-f]{56}(?:\.body)?", name)
            ):
                return "pip", d
            if d.name == "_cacache" and d.parent.name == ".npm":
                return "npm", d
    if "build_output" in parts and name.endswith(DATA + (".o", ".gch", ".pch", ".log")):
        i = parts.index("build_output")
        return "build-output", Path(*parts[: i + 2])
    return None


@dataclass
class Group:
    count: int = 0
    size: int = 0
    latest: float = 0

    def add(self, s):
        self.count += 1
        self.size += s.st_blocks * 512
        self.latest = max(self.latest, modified(s))


class StopScan(Exception):
    pass


class Scan:
    def __init__(self, args, table):
        self.args = args
        self.table = table
        self.now = time.time()
        self.started = time.monotonic()
        self.cpu_start = time.process_time()
        self.deadline = self.started + args.timeout
        self.excluded_names = set(args.exclude_user)
        self.excluded_uids = set()
        self.unresolved = []
        for user in args.exclude_user:
            try:
                uid = int(user) if user.isdecimal() else pwd.getpwnam(user).pw_uid
                self.excluded_uids.add(uid)
            except KeyError:
                self.unresolved.append(user)
        self.groups = {}
        self.skip = Counter()
        self.errors = []
        self.seen = 0
        self.candidates = {}
        self.matches = {}
        self.hash_left = args.hash_mib * MIB
        self.hashed = 0
        self.stop = None

    def error(self, path, reason):
        self.skip["errors"] += 1
        if len(self.errors) < 5:
            self.errors.append(f"{path} ({reason})")

    def check(self):
        # Limit metadata bursts even when all entries are hot in the page cache.
        # Idle I/O priority alone is not a bandwidth limit.
        now = time.monotonic()
        if now >= self.deadline:
            raise StopScan("时间上限")
        if self.seen % 128 == 0 or self.hashed:
            elapsed = max(
                (time.process_time() - self.cpu_start) * 10,
                self.seen / ENTRIES_PER_SECOND,
                self.hashed / (8 * MIB),
            )
            wait = self.started + elapsed - now
            if wait > 0.002:
                time.sleep(min(wait, self.deadline - now))
                if time.monotonic() >= self.deadline:
                    raise StopScan("时间上限")

    def allowed(self, path):
        return not any(
            protected(p) or p in self.excluded_names for p in path.parts
        ) and not any(path == d or d in path.parents for d in self.args.exclude_path)

    def add(self, kind, path, s, note=""):
        days = RULES[kind][0]
        if kind in self.args.exclude_type or (
            days and modified(s) >= self.now - days * DAY
        ):
            return
        key = (kind, str(path), s.st_uid, note)
        if key not in self.groups and len(self.groups) >= 5000:
            raise StopScan("候选分组上限")
        self.groups.setdefault(key, Group()).add(s)

    def digest(self, path, s):
        if s.st_size > self.hash_left:
            self.skip["hash_budget"] += 1
            return None
        self.hash_left -= s.st_size
        d = directory(path.parent, self.excluded_uids)
        try:
            fd = os.open(
                path.name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOATIME,
                dir_fd=d,
            )
        finally:
            os.close(d)
        try:

            def unchanged():
                current = os.fstat(fd)
                if (
                    current.st_dev,
                    current.st_ino,
                    current.st_size,
                    current.st_mtime_ns,
                    current.st_ctime_ns,
                    current.st_nlink,
                ) != (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns, 1):
                    raise OSError("文件发生变化")

            unchanged()
            digest = hashlib.sha256()
            left = s.st_size
            while left:
                self.check()
                chunk = os.read(fd, min(MIB, left))
                if not chunk:
                    raise OSError("文件长度发生变化")
                self.hashed += len(chunk)
                digest.update(chunk)
                left -= len(chunk)
            unchanged()
            return digest.digest()
        finally:
            os.close(fd)

    def duplicate(self, path, s):
        # Do not read any data until two old inputs of identical size are seen.
        # Keep one reference per digest. Never charge a file to two rules.
        key = (s.st_uid, s.st_dev, s.st_size)
        if key not in self.candidates:
            if len(self.candidates) >= 2048:
                self.skip["hash_index"] += 1
                return
            self.candidates[key] = (path, s)
            return
        first = self.candidates[key]
        if first:
            self.candidates[key] = None
            self.remember(key, *first)
        self.remember(key, path, s)

    def remember(self, key, path, s):
        digest = self.digest(path, s)
        if digest is None:
            return
        if (key, digest) in self.matches:
            self.add("duplicate", path, s, "保留参考文件 " + self.matches[key, digest])
        elif len(self.matches) < 2048:
            self.matches[key, digest] = str(path)
        else:
            self.skip["hash_index"] += 1

    def visit(self, path, s, root):
        if not s.st_blocks or s.st_nlink != 1 or s.st_size <= 0:
            return
        rule = classify(path)
        if rule:
            kind, group = rule
            # A scoped scan may start below CMakeFiles or another group marker.
            if group in root.parents:
                group = root
            note = "先核对已安装版本和离线重装来源" if kind == "cann" else ""
            if kind == "cann" and modified(s) >= self.now:
                note = "时间戳不早于扫描开始，可能正在使用，请暂时保留"
            self.add(kind, path if self.args.files else group, s, note)
        elif (
            self.args.hash_mib
            and "duplicate" not in self.args.exclude_type
            and path.name.endswith(DATA)
            and "/frozen/data/in/" in str(path)
            and modified(s) < self.now - RULES["duplicate"][0] * DAY
        ):
            self.duplicate(path, s)

    def walk(self, path, fd, device, root, depth=0, env=None):
        if depth > 48:
            self.error(path, "目录层数超过 48")
            return
        folder = os.fstat(fd)
        if folder.st_dev != device or folder.st_uid in self.excluded_uids:
            self.skip["protected"] += 1
            return
        candidate = None
        if env is None and path.name in (".venv", "venv"):
            if "venv" in self.args.exclude_type:
                return
            try:
                marker = os.stat("pyvenv.cfg", dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return
            if not stat.S_ISREG(marker.st_mode) or marker.st_uid != folder.st_uid:
                return
            candidate = Group(latest=max(folder.st_mtime, folder.st_ctime))
            env = (folder.st_uid, candidate)
        omitted = sum(self.skip.values()) if candidate else 0
        with os.scandir(fd) as stream:
            for item in stream:
                self.check()
                if self.seen >= self.args.max_entries:
                    raise StopScan("条目上限")
                self.seen += 1
                sub = path / item.name
                if (
                    protected(item.name)
                    or item.name in self.excluded_names
                    or sub in self.args.exclude_path
                    or str(sub) in self.table
                ):
                    self.skip["protected"] += 1
                    continue
                try:
                    s = item.stat(follow_symlinks=False)
                    if (
                        s.st_dev != device
                        or s.st_uid in self.excluded_uids
                        or (env and s.st_uid != env[0])
                    ):
                        self.skip["protected"] += 1
                        continue
                    if stat.S_ISDIR(s.st_mode):
                        if env:
                            env[1].latest = max(env[1].latest, s.st_mtime, s.st_ctime)
                        child = os.open(item.name, DIR_FLAGS, dir_fd=fd)
                        try:
                            self.walk(sub, child, device, root, depth + 1, env)
                        finally:
                            os.close(child)
                    elif stat.S_ISREG(s.st_mode):
                        if env:
                            env[1].latest = max(env[1].latest, modified(s))
                            if s.st_nlink == 1:
                                env[1].add(s)
                        else:
                            self.visit(sub, s, root)
                except OSError as exc:
                    self.error(sub, exc)
        if (
            candidate
            and candidate.size
            and "venv" not in self.args.exclude_type
            and candidate.latest < self.now - RULES["venv"][0] * DAY
            and omitted == sum(self.skip.values())
        ):
            if len(self.groups) >= 5000:
                raise StopScan("候选分组上限")
            self.groups[
                "venv", str(path), folder.st_uid, "请核对项目和运行中的任务"
            ] = candidate

    def run(self):
        try:
            for root in self.args.root:
                self.check()
                if not self.allowed(root):
                    self.skip["protected"] += 1
                    continue
                if any(
                    str(p) not in self.table and (root == p or p in root.parents)
                    for p in self.args.require_mount
                ):
                    self.error(root, "所需挂载点不可用")
                    continue
                mount = next(
                    (
                        self.table[str(p)]
                        for p in (root, *root.parents)
                        if str(p) in self.table
                    ),
                    None,
                )
                if not mount or mount.kind not in LOCAL_FS:
                    self.error(root, "跳过不支持的文件系统")
                    continue
                try:
                    fd = directory(root, self.excluded_uids)
                    try:
                        dev = os.fstat(fd).st_dev
                        if f"{os.major(dev)}:{os.minor(dev)}" != mount.device:
                            self.error(root, "挂载点发生变化")
                            continue
                        self.walk(root, fd, dev, root)
                    finally:
                        os.close(fd)
                except OSError as exc:
                    self.error(root, exc)
        except StopScan as e:
            self.stop = str(e)
        return self.report()

    def report(self):
        totals = Counter()
        files = Counter()
        rows = []
        names = {}
        for (kind, path, uid, note), g in sorted(
            self.groups.items(), key=lambda item: -item[1].size
        ):
            totals[kind] += g.size
            files[kind] += g.count
            if len(rows) >= self.args.limit:
                continue
            if uid not in names:
                try:
                    names[uid] = pwd.getpwuid(uid).pw_name
                except KeyError:
                    names[uid] = str(uid)
            rows.append(
                dict(
                    category=kind,
                    risk="low" if kind in LOW else "review",
                    path=path,
                    user=names[uid],
                    uid=uid,
                    files=g.count,
                    allocated_bytes=g.size,
                    last_activity=int(g.latest),
                    note=note,
                )
            )
        return dict(
            preview=True,
            complete=not (
                self.stop
                or self.errors
                or self.skip["hash_budget"]
                or self.skip["hash_index"]
            ),
            stopped=self.stop,
            visited=self.seen,
            hashed_bytes=self.hashed,
            skipped=dict(self.skip),
            unresolved_users=self.unresolved,
            errors=self.errors,
            low_risk_bytes=sum(totals[k] for k in LOW),
            review_bytes=sum(v for k, v in totals.items() if k not in LOW),
            category_bytes=dict(totals),
            category_files=dict(files),
            groups=len(self.groups),
            rows=rows,
        )


def render(result):
    print("只读预览 · 按实际磁盘块统计 · 不删除任何文件")
    if result["unresolved_users"]:
        print(
            "以下账号无法解析 UID，仅按路径名排除",
            ", ".join(result["unresolved_users"]),
        )
    if result["skipped"].get("protected"):
        print(f"已跳过 {result['skipped']['protected']} 个受保护或排除的条目")
    print(
        f"已检查 {result['visited']} 个条目，显示 {len(result['rows'])}/{result['groups']} 组"
    )
    print(
        f"低风险候选 {format_size(result['low_risk_bytes'])}，"
        f"需人工确认 {format_size(result['review_bytes'])}"
    )
    for kind, size in result["category_bytes"].items():
        print(
            f"  {RULES[kind][1]}  {result['category_files'][kind]} 个文件  {format_size(size)}"
        )
    print("风险  属主  占用  最近活动  分类  目录或文件")
    for row in result["rows"]:
        k = row["category"]
        last = datetime.fromtimestamp(row["last_activity"]).strftime("%Y-%m-%d %H:%M")
        print(
            "低风险" if k in LOW else "需确认",
            row["user"],
            format_size(row["allocated_bytes"]),
            last,
            RULES[k][1],
            row["path"],
            row["note"],
            sep="  ",
        )
    if not result["complete"]:
        print(
            "扫描未完成，未扫描部分不计入估算",
            result["stopped"] or "",
            result["skipped"],
        )
        for message in result["errors"]:
            print(message)
    print("目录只用于分组。候选文件可能仍在使用，处理前请核对占用和用途。")


def options(argv):
    ap = argparse.ArgumentParser(
        prog="pto-system-doctor disk cleanup",
        allow_abbrev=False,
        description="仅分析可清理文件。默认不读取测试数据内容，不删除文件。",
    )
    ap.add_argument("--preview", action="store_true", help="只读预览（默认且唯一模式）")
    ap.add_argument("--root", action="append", help="扫描目录，需使用绝对路径，可重复")
    ap.add_argument(
        "--require-mount",
        action="append",
        default=[],
        help="指定依赖的挂载点，未挂载时跳过其下的目录",
    )
    ap.add_argument(
        "--files", action="store_true", help="展示单个文件路径，虚拟环境仍按目录列出"
    )
    ap.add_argument(
        "--exclude-user", action="append", default=[], help="排除用户名或 UID，可重复"
    )
    ap.add_argument(
        "--exclude-path", action="append", default=[], help="排除目录或文件，可重复"
    )
    ap.add_argument(
        "--exclude-type", action="append", choices=sorted(RULES), default=[]
    )
    ap.add_argument("--limit", type=int, default=30, help="最多显示的分组数，默认 30")
    ap.add_argument("--timeout", type=int, default=30, help="扫描秒数上限，默认 30")
    ap.add_argument(
        "--max-entries", type=int, default=50000, help="遍历条目上限，默认 50000"
    )
    ap.add_argument(
        "--hash-mib", type=int, default=0, help="可选的重复测试输入校验读预算，默认 0"
    )
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if (
        not 1 <= a.limit <= 5000
        or not 1 <= a.timeout <= 120
        or not 1 <= a.max_entries <= 500000
        or not 0 <= a.hash_mib <= 1024
    ):
        ap.error("limit 1–5000，timeout 1–120，max-entries 1–500000，hash-mib 0–1024")
    paths = runtime_paths(Path(__file__))
    conf = parse_data_config(
        paths.config_dir / "disk-cleanup.conf",
        allowed={
            "ROOTS",
            "REQUIRE_MOUNTS",
            "EXCLUDE_USERS",
            "EXCLUDE_PATHS",
            "EXCLUDE_TYPES",
        },
    )
    a.root = [absolute(path) for path in a.root or conf.get("ROOTS", "").split()]
    if not a.root:
        ap.error("请用 --root 指定目录或在 config/disk-cleanup.conf 配置 ROOTS")
    if any(parent in a.root for p in a.root for parent in p.parents) or len(
        set(a.root)
    ) != len(a.root):
        ap.error("扫描目录不能重复或互相包含")
    a.exclude_user.extend(conf.get("EXCLUDE_USERS", "").split())
    a.require_mount = {
        absolute(p) for p in a.require_mount + conf.get("REQUIRE_MOUNTS", "").split()
    }
    a.exclude_path = {
        absolute(p) for p in a.exclude_path + conf.get("EXCLUDE_PATHS", "").split()
    }
    a.exclude_type = set(a.exclude_type + conf.get("EXCLUDE_TYPES", "").split())
    if not a.exclude_type <= RULES.keys():
        ap.error("配置包含未知排除类型")
    return a, paths


def main(argv=None):
    try:
        args, paths = options(argv)
        with exclusive_lock(paths.state_dir / "disk-cleanup.lock", nonblocking=True):
            result = Scan(args, mounts()).run()
        if args.json:
            print(json.dumps(result, ensure_ascii=True))
        else:
            render(result)
        return 0 if result["complete"] else 3
    except (OSError, DoctorError, ValueError) as exc:
        print(f"disk cleanup: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
