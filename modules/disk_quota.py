"""Linux ext4 user quotas. No filesystem activation, no bulk limit changes."""

from __future__ import annotations

import argparse
import ctypes as ct
import errno
import json
import os
import pwd
import re
import stat
import sys
from decimal import Decimal
from pathlib import Path

from modules.common import (
    DoctorError,
    exclusive_lock,
    format_size,
    require_root,
    runtime_paths,
)
from modules.disk_mounts import mounts

# linux/quota.h QCMD(cmd, USRQUOTA). Space is bytes, limits are KiB.
GETFMT, GET, SET, NEXT = (n << 8 for n in (0x800004, 0x800007, 0x800008, 0x800009))
BLOCK_LIMITS = 1  # QIF_BLIMITS, never overwrite inode limits or grace timers.
# linux/dqblk_xfs.h. The kernel exposes the flags through generic quotactl.
GET_STATE = 0x5805 << 8  # QCMD(Q_XGETQSTAT, USRQUOTA)
ACCOUNTING, ENFORCEMENT = 1, 2
KIB = 1024


class QuotaState(ct.Structure):
    # fs_quota_stat v1. We only consume the header, reserve room for the
    # unused file stats and time limits (80 bytes total on 64-bit Linux).
    _fields_ = [
        ("version", ct.c_int8),
        ("flags", ct.c_uint16),
        ("unused", ct.c_byte * 76),
    ]


class Record(ct.Structure):
    # if_nextdqblk has the same prefix as if_dqblk.
    _fields_ = [
        (key, ct.c_uint64)
        for key in (
            "hard",
            "soft",
            "used",
            "ihard",
            "isoft",
            "inodes",
            "btime",
            "itime",
        )
    ] + [("valid", ct.c_uint32), ("uid", ct.c_uint32)]


def kernel(device, command, uid=0, record=None):
    target = record if record is not None else Record()
    ctl = ct.CDLL(None, use_errno=True).quotactl
    ctl.argtypes = (ct.c_int, ct.c_char_p, ct.c_int, ct.c_void_p)
    ctl.restype = ct.c_int
    if ctl(command, os.fsencode(device), uid, ct.byref(target)) != 0:
        number = ct.get_errno()
        raise OSError(number, os.strerror(number))
    return target


def device_for(path):
    entry = mounts().get(path)
    if not entry or entry.kind != "ext4" or entry.root != "/":
        raise DoctorError(f"{path} 不是独立的 ext4 文件系统挂载点")
    dev = os.stat(path, follow_symlinks=False).st_dev
    node = os.stat(entry.source)
    if (
        not stat.S_ISBLK(node.st_mode)
        or node.st_rdev != dev
        or entry.device != f"{os.major(dev)}:{os.minor(dev)}"
    ):
        raise DoctorError(f"{path} 挂载设备不匹配")
    return entry.source, dev


def enabled(device):
    try:
        kernel(device, GETFMT, record=ct.c_uint32())
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False
        raise
    return True


def enforcement(device):
    # Q_GETFMT alone also succeeds on filesystems that only track usage.
    try:
        state = kernel(device, GET_STATE, record=QuotaState())
    except OSError as exc:
        if exc.errno in (
            errno.ENOSYS,
            errno.EOPNOTSUPP,
            errno.EPERM,
            errno.EACCES,
            errno.EINVAL,
        ):
            return None
        raise
    if state.version != 1 or not state.flags & ACCOUNTING:
        return None
    return bool(state.flags & ENFORCEMENT)


def account(name):
    try:
        return pwd.getpwnam(name).pw_uid
    except KeyError as exc:
        raise DoctorError(f"找不到账号 {name}") from exc


def describe(uid, rec):
    try:
        name = pwd.getpwuid(uid).pw_name
    except KeyError:
        name = str(uid)
    return dict(
        uid=uid,
        user=name,
        used_bytes=rec.used,
        soft_bytes=rec.soft * KIB,
        hard_bytes=rec.hard * KIB,
        grace_until=rec.btime,
        inodes=rec.inodes,
    )


def records(device, limit):
    # Bound the kernel walk even on machines with very many local accounts.
    rows = []
    uid = 0
    while uid < 2**32 - 1:
        try:
            rec = kernel(device, NEXT, uid)
        except OSError as exc:
            if exc.errno not in (errno.ESRCH, errno.ENOENT):
                raise
            if not enabled(device):
                raise DoctorError("查询中配额已关闭")
            break
        if rec.uid < uid:
            raise DoctorError("内核返回无序的配额记录")
        if len(rows) == limit:
            return rows, True
        rows.append(describe(rec.uid, rec))
        uid = rec.uid + 1
    return rows, False


def size(text):
    match = re.fullmatch(
        r"([0-9]{1,18}(?:\.[0-9]{1,8})?)([KMGTPE])(?:i?B)?", text, re.I
    )
    if not match:
        raise argparse.ArgumentTypeError("请用带单位的正数，例如 300GiB")
    value = Decimal(match[1]) * 1024 ** ("KMGTPE".index(match[2].upper()) + 1)
    if not 0 < value < 2**63 or value % KIB:
        raise argparse.ArgumentTypeError("配额必须为正的整 KiB，且小于 8 EiB")
    return int(value)


def inspect(args, path):
    device, dev = device_for(path)
    result = dict(
        mount=path, device=device, enabled=enabled(device), action=args.action
    )
    result["enforced"] = enforcement(device) if result["enabled"] else False
    if args.action == "status":
        return result
    if not result["enabled"]:
        raise DoctorError(f"{path} 未启用用户配额，未执行任何配额更改")
    if args.action == "list" and not args.user:
        result["rows"], result["truncated"] = records(device, args.limit)
        return result
    uid = account(args.user)
    before = kernel(device, GET, uid)
    result["rows"] = [describe(uid, before)]
    if args.action == "list":
        return result
    if uid < 1000 or uid == 65534:
        raise DoctorError("不修改系统账号或匿名账号")
    soft, hard = (args.soft, args.hard) if args.action == "set" else (0, 0)
    if hard and before.used > hard:
        raise DoctorError("硬限额低于当前实际用量，请先释放空间")
    result.update(soft_bytes=soft, hard_bytes=hard, applied=False)
    if not args.apply:
        return result
    if result["enforced"] is not True:
        raise DoctorError("未确认用户限额强制执行，拒绝写入")
    # Recheck the target inside the exclusive lock. Only a single named
    # account and the two block-limit fields can ever be changed.
    if (
        device_for(path) != (device, dev)
        or account(args.user) != uid
        or not enabled(device)
        or enforcement(device) is not True
    ):
        raise DoctorError("挂载、账号或配额状态已变，已中止")
    latest = kernel(device, GET, uid)
    if (latest.soft, latest.hard) != (before.soft, before.hard) or (
        hard and latest.used > hard
    ):
        raise DoctorError("原限额已变化或当前用量已超过目标上限，已中止")
    target = Record(soft=soft // KIB, hard=hard // KIB, valid=BLOCK_LIMITS)
    kernel(device, SET, uid, target)
    try:
        after = kernel(device, GET, uid)
    except OSError as exc:
        raise DoctorError("配额已写入，回读失败，请查询确认") from exc
    if (after.soft, after.hard) != (target.soft, target.hard):
        raise DoctorError("写入后回读不一致，请查询实际配额")
    result["applied"] = True
    return result


def render(result):
    state = "未启用"
    if result["enabled"]:
        state = {
            True: "已记账并执行限额",
            False: "仅记账，未执行限额",
            None: "已记账，限额执行状态未知",
        }[result["enforced"]]
    print(f"{result['mount']} ({result['device']}) 用户配额{state}")
    for row in result.get("rows", []):

        def limit(key):
            return format_size(row[key]) if row[key] else "不限"

        prefix = "变更前 " if result.get("applied") else ""
        print(
            f"{prefix}{row['user']} (UID {row['uid']}) 已用 {format_size(row['used_bytes'])}  "
            f"软限额 {limit('soft_bytes')}  硬限额 {limit('hard_bytes')}"
        )
    if result.get("truncated"):
        print("只显示部分记录，可通过 --user 按账号查询")
    if "applied" in result:
        note = "已写入并复核" if result["applied"] else "预览，未写入"
        if result["action"] == "clear":
            print(f"{note}，解除该账号的空间限额")
        else:
            print(
                f"{note}，目标软限额 {format_size(result['soft_bytes'])} "
                f"硬限额 {format_size(result['hard_bytes'])}"
            )


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="pto-system-doctor disk quota", allow_abbrev=False
    )
    ap.add_argument(
        "action",
        nargs="?",
        choices=["status", "list", "set", "clear"],
        default="status",
    )
    ap.add_argument(
        "--mount",
        action="append",
        required=True,
        help="独立 ext4 挂载点，status 可重复",
    )
    ap.add_argument("--user", action="append", help="单个本地账号名")
    ap.add_argument("--soft", action="append", type=size)
    ap.add_argument("--hard", action="append", type=size)
    ap.add_argument(
        "--apply", action="store_true", help="仅 set/clear 可用，未指定时只预览"
    )
    ap.add_argument("--limit", type=int, default=100)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    for option in ("user", "soft", "hard"):
        values = getattr(args, option)
        if values:
            if len(values) > 1:
                ap.error(f"--{option} 只能指定一次")
            setattr(args, option, values[0])
    change = args.action in ("set", "clear")
    if len(set(args.mount)) != len(args.mount) or (
        len(args.mount) > 1 and args.action != "status"
    ):
        ap.error("仅 status 可查询多个不同挂载点")
    if change and not args.user:
        ap.error("必须指定 --user")
    if (not change and args.apply) or (args.action == "status" and args.user):
        ap.error("此操作不接受账号或写入参数")
    if not 1 <= args.limit <= 4096:
        ap.error("--limit 范围 1 到 4096")
    if args.action == "set":
        if not args.soft or not args.hard or args.soft > args.hard:
            ap.error("需要同时指定 --soft 和 --hard，软限额不能大于硬限额")
    elif args.soft is not None or args.hard is not None:
        ap.error("仅 set 支持 --soft 和 --hard")
    results = []
    for path in args.mount:
        try:
            if args.apply:
                require_root("修改磁盘空间限额")
                with exclusive_lock(
                    runtime_paths(Path(__file__)).state_dir / "disk-quota.lock",
                    nonblocking=True,
                ):
                    result = inspect(args, path)
            else:
                result = inspect(args, path)
            if not args.json:
                render(result)
        except (OSError, DoctorError) as exc:
            result = dict(mount=path, error=str(exc))
            if not args.json:
                print(f"{path} 检查失败，{exc}", file=sys.stderr)
        results.append(result)
    if args.json:
        print(json.dumps(results, ensure_ascii=False))
    return int(any("error" in r for r in results))


if __name__ == "__main__":
    sys.exit(main())
