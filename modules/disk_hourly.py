"""Opt-in local capacity checks. The hourly path never walks a directory tree."""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import stat
import sys
import time
from datetime import datetime
from pathlib import Path

from modules.alert.queue import enqueue
from modules.disk_mounts import mounts
from modules.common import DoctorError, atomic_write_json, exclusive_lock, runtime_paths

GIB = 1024**3
HOUR = 3600
REPEAT = 20 * HOUR
LABELS = {
    "ok": "正常",
    "warning": "预警",
    "critical": "紧急",
    "full": "已耗尽",
    "error": "检查异常",
}


def parse_mount(value):
    try:
        path, warn, critical = value.rsplit(":", 2)
        warn, critical = int(warn), int(critical)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("需要 路径:预警GiB:紧急GiB") from exc
    if not (
        path.startswith("/")
        and not path.startswith("//")
        and os.path.normpath(path) == path
        and path.isprintable()
        and len(os.fsencode(path)) <= 1024
        and 0 < critical < warn < 2**32
    ):
        raise argparse.ArgumentTypeError("需要规范的绝对路径，且预警值 > 紧急值 > 0")
    return path, warn, critical


def mount_table():
    return {p: (m.device, m.kind) for p, m in mounts().items()}


def sample(path, warn, critical, table):
    # An unmounted directory can report plenty of space on its parent partition.
    if path not in table:
        return "error", "未挂载"
    device, kind = table[path]
    if kind not in {"ext4", "xfs", "btrfs"}:
        return "error", f"跳过非支持的文件系统 {kind}"
    try:
        fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            dev = os.fstat(fd).st_dev
            if f"{os.major(dev)}:{os.minor(dev)}" != device:
                return "error", "挂载设备发生变化"
            fs = os.fstatvfs(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        return "error", f"读取失败 errno={exc.errno}"
    if fs.f_flag & os.ST_RDONLY:
        return "error", "文件系统只读"
    if fs.f_blocks <= 0 or fs.f_frsize <= 0 or fs.f_bavail > fs.f_blocks:
        return "error", "容量读数无效"
    free = max(0, fs.f_bavail) * fs.f_frsize
    detail = f"可用 {free * 10 // GIB / 10:.1f} GiB"
    if fs.f_files and fs.f_favail <= 0:
        return "full", detail + "，inode 已耗尽"
    if not free:
        return "full", detail
    if free < critical * GIB:
        return "critical", detail
    return ("warning" if free < warn * GIB else "ok"), detail


def bounded_json(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as fp:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not a regular file")
        data = fp.read(limit + 1)
    if len(data) > limit:
        raise ValueError("file too large")
    return json.loads(data)


def ranking(path, now, host, paths):
    """Use actual usage only, and only when the snapshot matches the monitored disks."""
    try:
        row = bounded_json(path, 256 * 1024)["current"]
        stamp, users = row["at"], row["users"]
        if (
            row.get("complete") is not True
            or row.get("host") != host
            or row.get("mounts") != sorted(paths)
            or type(stamp) is not int
            or not 0 < stamp <= now
            or not isinstance(users, dict)
            or not users
            or any(
                not re.fullmatch(r"[\w.-]{1,64}", name)
                or type(size) is not int
                or not 0 <= size < 2**64
                for name, size in users.items()
            )
        ):
            raise ValueError
        if now - stamp > 30 * HOUR:
            return "用户快照超过 30 小时，跳过排名", []
        label = f"全部监测盘的用户用量（{datetime.fromtimestamp(stamp):%m-%d %H:%M}）"
        top = sorted(users.items(), key=lambda item: (-item[1], item[0]))[:6]
        return label, [(name, f"{size / GIB:.1f} GiB") for name, size in top]
    except FileNotFoundError:
        return "暂无用户快照", []
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        return "用户快照不可读或不完整", []


def transition(prior, level, now):
    """Suppress repeated incidents per mount, including alternating read errors."""
    if not isinstance(prior, dict):
        prior = {}
    # Do not reset the last successful reading when a mount temporarily disappears.
    last_error = prior.get("last_error")
    errors = {}
    if type(last_error) is int and 0 < last_error <= now < last_error + REPEAT:
        errors["last_error"] = last_error
    old, sent = prior.get("level"), prior.get("last")
    order = ("ok", "warning", "critical", "full")
    if (
        old not in order[1:]
        or type(sent) is not int
        or not 0 < sent <= now < sent + REPEAT
    ):
        old, sent = "ok", 0
    active = {"level": old, "last": sent} if sent else {}
    if level == "error":
        return {**active, "last_error": errors.get("last_error", now)}, not errors
    if order.index(level) > order.index(old):
        return {**errors, "last": now, "level": level}, True
    if level == "ok" and not active and not errors:
        return {}, False
    if level != old or level == "ok":
        if prior.get("lower") == level:
            if level == "ok":
                return {}, False
            return {**errors, "last": sent, "level": level}, False
        return {**errors, **active, "lower": level}, False
    return {**errors, **active}, False


def check(limits, state, now, *, publish=False):
    host = socket.gethostname()
    history = state / "disk-hourly.json"
    last = {}
    if publish:
        try:
            last = bounded_json(history, 64 * 1024)
            if not isinstance(last, dict):
                last = {}
        except FileNotFoundError:
            pass
        except (ValueError, RecursionError):
            print("忽略损坏的历史状态", file=sys.stderr)
    table = mount_table()
    updated, events, rows = {}, [], []
    for path, (warn, critical) in limits.items():
        level, detail = sample(path, warn, critical, table)
        threshold = f"预警 {warn} GiB，紧急 {critical} GiB"
        line = f"{path} {LABELS[level]}，{detail}（{threshold}）"
        print(line)
        updated[path], notify = transition(last.get(path), level, now)
        if notify:
            events.append((level, line))
            rows.append(
                dict(
                    path=path,
                    level=LABELS[level],
                    detail=detail,
                    limits=threshold,
                    low=True,
                )
            )
    if events or not publish:
        label, top = ranking(state / "disk-users.json", now, host, limits)
        users = label + "、".join(f"{name} {size}" for name, size in top)
        print(users)
    if publish:
        if events:
            body = "\n".join([host, *(line for _, line in events), users])
            severity = (
                "critical" if any(s != "warning" for s, _ in events) else "warning"
            )
            enqueue(
                state,
                source="disk",
                severity=severity,
                title=f"{host} 磁盘容量提醒",
                body=body,
                details={
                    "disk_report": dict(
                        mounts=rows,
                        ranking=top,
                        scan=label,
                        coverage="" if top else label,
                        when=datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M"),
                        overview="",
                    )
                },
                dedupe_key="disk-hourly",
                cooldown_seconds=0,
            )
        # Do not consume the cooldown when enqueue failed.
        if updated != last:
            atomic_write_json(history, updated)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pto-system-doctor disk hourly")
    ap.add_argument(
        "--mount",
        type=parse_mount,
        required=True,
        action="append",
        metavar="PATH:WARN_GiB:CRITICAL_GiB",
    )
    ap.add_argument(
        "--enqueue", action="store_true", help="允许写入现有告警队列，默认仅预览"
    )
    args = ap.parse_args(argv)
    limits = {p: (w, c) for p, w, c in args.mount}
    if len(limits) != len(args.mount) or len(limits) > 32:
        ap.error("挂载点不得重复且最多 32 个")
    state = runtime_paths(Path(__file__)).state_dir
    try:
        if args.enqueue:
            with exclusive_lock(state / "disk-hourly.lock", nonblocking=True):
                check(limits, state, int(time.time()), publish=True)
        else:
            check(limits, state, int(time.time()))
    except (OSError, DoctorError, ValueError) as exc:
        print(f"disk hourly: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
