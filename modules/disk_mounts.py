"""Read mount identity without entering a directory that might not be mounted."""

from __future__ import annotations

import re
from typing import NamedTuple


class Mount(NamedTuple):
    device: str
    kind: str
    root: str
    source: str


def _decode(field):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), field)


def mounts():
    result = {}
    with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as fp:
        for line in fp:
            head, tail = line.split(" - ", 1)
            fields = head.split()
            kind, source, _ = tail.split(maxsplit=2)
            result[_decode(fields[4])] = Mount(
                fields[2], kind, _decode(fields[3]), _decode(source)
            )
    return result
