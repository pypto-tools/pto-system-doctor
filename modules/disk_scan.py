"""Bounded parallel du for disk reports. The hourly check never imports this module."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from itertools import zip_longest
from pathlib import Path

from modules.common import format_size
from modules.disk_mounts import mounts

MAX_TARGETS = 8192


def _discover(root, mounted):
    """Yield a path and whether it can be measured. Expand home containers once."""

    def visit(directory, device, expand):
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.name.startswith(".") or entry.path in mounted:
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        yield entry.path, False
                        continue
                    if info.st_dev != device or not stat.S_ISDIR(info.st_mode):
                        continue
                    if expand and entry.name in ("pyptouser", "users"):
                        yield from visit(entry.path, device, False)
                    else:
                        yield entry.path, True
        except OSError:
            yield directory, False

    try:
        info = os.stat(root, follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError(root)
        yield from visit(root, info.st_dev, True)
    except OSError:
        yield root, False


def targets(roots):
    """Share the scan budget across disks, even if the first disk has many users."""
    mounted = mounts()
    directories = dict.fromkeys(os.path.normpath(root) for root in roots)
    paths, errors = [], []
    streams = [_discover(root, mounted) for root in directories]
    for row in zip_longest(*streams):
        for group, item in enumerate(row):
            if item is None:
                continue
            if len(paths) + len(errors) == MAX_TARGETS:
                return paths, errors, True
            path, readable = item
            if readable:
                paths.append((path, group))
            else:
                errors.append(path)
    return paths, errors, False


def measure(path):
    try:
        # No trailing slash: do not dereference a symlink substituted after enumeration.
        result = subprocess.check_output(
            ["du", "-sx", "-B1", "--null", "--", path], stderr=subprocess.DEVNULL
        )
        return int(result.partition(b"\t")[0])
    except (OSError, ValueError, subprocess.CalledProcessError):
        return None


def scan(roots, workers):
    # Only the coordinator writes. A timeout can interrupt at most the last row.
    items, errors, truncated = targets(roots)
    paths = [path for path, _ in items]
    groups = [group for _, group in items]
    counts = Counter(os.path.basename(p) for p in paths)
    labels = [
        p if len(roots) > 1 or counts[os.path.basename(p)] > 1 else os.path.basename(p)
        for p in paths
    ]
    print(json.dumps([labels, errors, truncated, groups]), flush=True)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = {pool.submit(measure, p): i for i, p in enumerate(paths)}
        for job in as_completed(jobs):
            size = job.result()
            if size is not None:
                print(json.dumps([jobs[job], size]), flush=True)


def _literal(name):
    return "".join(c if c.isprintable() else "?" for c in name)


def results(file: Path, top, status, timeout):
    with file.open(encoding="ascii") as stream:
        try:
            names, errors, truncated, groups = json.loads(next(stream))
        except (ValueError, StopIteration):
            return [], "扫描未完成，未能取得目录列表"
        sizes = {}
        for line in stream:
            if line.endswith("\n"):
                index, size = json.loads(line)
                sizes[index] = size

    total = len(names) + len(errors)
    missing = errors + [name for i, name in enumerate(names) if i not in sizes]
    summary = f"{len(sizes)}/{total} 个目录，合计 {format_size(sum(sizes.values()))}"
    if truncated:
        summary = "扫描未完成（达到目录上限），已枚举 " + summary
    elif status or missing:
        reason = f"超时 {timeout}s" if status in (124, 137) else "目录读取失败"
        summary = f"扫描未完成（{reason}）：{summary}"
    elif total:
        summary = "扫描覆盖：" + summary
    else:
        summary = "扫描覆盖：没有可扫描目录"
    if missing:
        summary += "，未扫：" + "、".join(map(_literal, missing[:10]))
        if len(missing) > 10:
            summary += f" 等 {len(missing)} 项"
    order = sorted(sizes, key=lambda i: (-sizes[i], names[i]))
    # Keep the top consumers on every affected disk. One busy mount must not
    # displace all entries from a smaller mount that is also running out of space.
    taken = Counter()
    ranking = []
    for i in order:
        group = groups[i]
        if taken[group] < top:
            ranking.append((_literal(names[i]), format_size(sizes[i])))
            taken[group] += 1
    return ranking, summary


if __name__ == "__main__":
    scan(sys.argv[2:], int(sys.argv[1]))
