"""Build a disk notification once for both Feishu delivery paths."""

from __future__ import annotations

import argparse
import json
import socket
import sys
from pathlib import Path

from modules.alert.advice import recommendations
from modules.alert.queue import enqueue
from modules.disk_scan import results

VISIBLE_RANKS = 6
# Leave room for the webhook envelope and the app bot's JSON-in-JSON encoding.
MAX_CARD_BYTES = 17_500


def _plain(value):
    return {"tag": "plain_text", "content": value}


def _text(value):
    return {"tag": "div", "text": _plain(value)}


def _columns(values, *, shaded=False):
    if len(values) == 1:
        return _text(values[0])
    return {
        "tag": "column_set",
        "flex_mode": "bisect",
        "background_style": "grey" if shaded else "default",
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "vertical_align": "top",
                "elements": [_text(value)],
            }
            for value in values
        ],
    }


def _short(value, limit):
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _rank(index, name, size, *, compact=False):
    if compact and len(name) > 16:
        # Multi-disk paths usually share the same prefix. Keep the account visible.
        name = "…" + name[-15:] if name.startswith("/") else _short(name, 16)
    return f"{index}. {name}  {size}"


def _mounts(rows):
    # Preserve the exact byte-level decision made before starting the scan.
    by_path = {}
    for path, total, used, available, free, threshold, low in rows:
        if path not in by_path or low == "1":
            by_path[path] = dict(
                path=path,
                total=total,
                used=used,
                available=available,
                free=int(free),
                threshold=threshold,
                low=low == "1",
            )
    return sorted(by_path.values(), key=lambda m: not m["low"])


def _summary(mount):
    path = _short(mount["path"], 24)
    if "level" in mount:
        return f"{path} · {mount['level']}\n{mount['detail']}"
    state = f"⚠ {path}" if mount["low"] else path
    detail = (
        f"低于 {mount['threshold']} 告警线" if mount["low"] else f"共 {mount['total']}"
    )
    return f"{state} · 剩余 {mount['available']}\n可用 {mount['free']}% · {detail}"


def _full_mount(mount):
    if "level" in mount:
        return (
            f"{mount['path']}  {mount['level']}  {mount['detail']}  {mount['limits']}"
        )
    return (
        f"{mount['path']}  总量 {mount['total']}  已用 {mount['used']}  "
        f"剩余 {mount['available']} ({mount['free']}%)  告警线 {mount['threshold']}"
    )


def _address(report):
    if report.get("ssh"):
        return f"SSH {report['ssh']} · {report['when']}"
    if report.get("ip"):
        return f"服务器公网 IP：{report['ip']} · {report['when']}"
    return report["when"]


def _card_size(card):
    content = json.dumps(card, ensure_ascii=False)
    return len(json.dumps(content, ensure_ascii=False).encode("utf-8"))


def disk_card(title, severity, report, advice):
    """Render only structured disk reports. Keep all dynamic text literal."""
    mounts, ranking = report["mounts"], report["ranking"]
    coverage = report["coverage"]
    elements = []
    for i in range(0, min(4, len(mounts)), 2):
        elements.append(_columns([_summary(m) for m in mounts[i : i + 2]], shaded=True))
    if len(mounts) > 4:
        extra = sum(m["low"] for m in mounts[4:])
        elements.append(
            _text(f"另有 {len(mounts) - 4} 个挂载点，含 {extra} 个告警，见明细")
        )
    if coverage and not coverage.startswith("扫描覆盖"):
        elements.append(_text(_short(coverage, 100)))
    visible = ranking[:VISIBLE_RANKS]
    if visible:
        label = f"{_short(report['scan'], 40)} 占用前 {len(visible)} 名"
        elements.append(_text(label))
        lines = [
            _rank(i, name, size, compact=True)
            for i, (name, size) in enumerate(visible, 1)
        ]
        for index in range(0, len(lines), 2):
            elements.append(_columns(lines[index : index + 2]))
    elif not coverage:
        elements.append(_text("本次没有可用的目录统计"))
    meta = _short(_address(report), 160)
    if coverage.startswith("扫描覆盖"):
        meta = f"{_short(coverage, 90)}\n{meta}"
    elements.append(_text(meta))

    more = len(ranking) - len(visible)
    sections = []
    if len(coverage) > 90:
        sections.append(coverage)
    if more or any(len(name) > 16 for name, _ in visible):
        sections.append(
            f"{report['scan']} 目录占用\n"
            + "\n".join(
                _rank(i, name, size)
                for i, (name, size) in enumerate(ranking, 1)
                if i > VISIBLE_RANKS or len(name) > 16
            )
        )
    sections.append("\n".join(_full_mount(m) for m in mounts))
    if advice:
        sections.append("\n".join(advice))
    sections.append(report["overview"])
    label = (f"其余 {more} 项 · " if more else "") + "磁盘明细与处理建议"
    panel = {
        "tag": "collapsible_panel",
        "expanded": False,
        "header": {
            "title": _plain(label),
            "icon": {"tag": "standard_icon", "token": "down-small-ccm_outlined"},
            "icon_position": "right",
            "icon_expanded_angle": -180,
        },
        "elements": [],
    }
    elements.append(panel)
    card = {
        "schema": "2.0",
        "header": {
            "template": {"critical": "red", "warning": "orange"}.get(severity, "blue"),
            "title": _plain(_short(title, 180)),
        },
        "body": {"elements": elements},
    }
    # Large hosts can have hundreds of tmpfs rows. Keep the summary and bound
    # the detail size without splitting the notification into more messages.
    for section in sections:
        if not section:
            continue
        block = _text(section)
        panel["elements"].append(block)
        if _card_size(card) > MAX_CARD_BYTES - 100:
            # Keep complete rows only. Avoid dropping an entire large df table.
            low, high = 0, min(len(section), MAX_CARD_BYTES)
            while low < high:
                middle = (low + high + 1) // 2
                block["text"]["content"] = section[:middle]
                if _card_size(card) <= MAX_CARD_BYTES - 100:
                    low = middle
                else:
                    high = middle - 1
            prefix = section[:low].rpartition("\n")[0]
            block["text"]["content"] = (
                prefix + "\n" if prefix else ""
            ) + "明细过长，部分内容已省略。"
            break
    return card


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mount", action="append", nargs=7, required=True)
    for key in ("when", "ip", "scan", "keyword", "mode"):
        parser.add_argument("--" + key, required=True)
    parser.add_argument("--ssh", default="")
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--status", type=int, required=True)
    parser.add_argument("--timeout", type=int, required=True)
    parser.add_argument("--top", type=int, required=True)
    parser.add_argument("--queue", type=Path)
    parser.add_argument("--cooldown", type=int, default=0)
    args = parser.parse_args()
    overview = sys.stdin.buffer.read().decode("utf-8", "replace")
    ranking, coverage = results(args.results, args.top, args.status, args.timeout)
    print(coverage, file=sys.stderr)
    mounts = _mounts(args.mount)
    critical = any(m["low"] for m in mounts)
    severity = "critical" if critical else "info"
    title = f"{'磁盘空间告警' if critical else '磁盘周报'} · {socket.gethostname()}"
    report = dict(
        mounts=mounts,
        ranking=ranking,
        scan=args.scan,
        coverage=coverage,
        ssh=args.ssh,
        ip=args.ip,
        when=args.when,
        overview=overview,
    )
    body = "\n".join(
        filter(
            None,
            [
                _address(report),
                *(_full_mount(m) for m in mounts),
                coverage,
                f"{args.scan} 目录占用" if ranking else "本次没有可用的目录统计",
                *(_rank(i, name, size) for i, (name, size) in enumerate(ranking, 1)),
                overview,
            ],
        )
    )
    if args.queue:
        enqueue(
            args.queue,
            source="disk",
            severity=severity,
            title=title,
            body=body,
            details={"disk_report": report},
            dedupe_key=f"disk-{args.mode}",
            cooldown_seconds=args.cooldown,
        )
    else:
        header = f"{args.keyword} {title}" if args.keyword else title
        advice = recommendations({"source": "disk"})
        card = disk_card(header, severity, report, advice)
        print(json.dumps({"msg_type": "interactive", "card": card}, ensure_ascii=False))


if __name__ == "__main__":
    main()
