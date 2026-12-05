"""Command line interface for the offline inventory reconciler.

Examples
--------

Run the bundled sample dataset::

    python -m inventory_reconciler demo

Reconcile local manifest/event files::

    python -m inventory_reconciler reconcile \
        --manifest examples/inventory-2026-12-01.json \
        --manifest examples/inventory-2026-12-02.json \
        --manifest examples/inventory-2026-12-03.json \
        --events examples/events.json \
        --as-of 2026-12-05T08:00:00Z \
        --format text

Only local files are read; no bucket or cloud API is ever accessed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import List, Optional, Sequence

from . import __version__
from .loaders import load_events, load_manifest
from .models import ReconcilerError
from .reconciler import reconcile
from .repair import render_plan_text
from .timeutil import parse_time


def _examples_dir() -> str:
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "examples")


def render_text_report(report) -> str:
    """Render a human-readable Chinese summary of a :class:`ReconciliationReport`."""
    lines: List[str] = []
    stats = report.stats
    lines.append("=" * 72)
    lines.append("Bucket Inventory 版本感知对账报告 (inventory_reconciler %s)" % __version__)
    lines.append("=" * 72)
    lines.append("对账时点 as_of : %s" % stats.get("as_of"))
    lines.append("生成时间       : %s" % report.to_dict()["generated_at"])
    lines.append("")
    lines.append("【输入与统计】")
    lines.append(
        "  清单原始行 %d / 去指纹后 %d；key 数 %d；(key,version) 数 %d；"
        "完全重复额外行 %d（重复组 %d）"
        % (
            stats["manifest_rows_raw"],
            stats["manifest_unique_rows"],
            stats["manifest_keys"],
            stats["manifest_version_groups"],
            stats["exact_duplicate_rows_extra"],
            stats["duplicate_record_groups"],
        )
    )
    lines.append(
        "  事件原始行 %d / 去重后 %d（重复事件 %d）"
        % (stats["event_rows_raw"], stats["events_unique"], stats["duplicate_events_extra"])
    )
    lines.append(
        "  key 总数 %d；实际可见对象 %d；delete marker 隐藏 key %d；无活跃版本 key %d"
        % (
            stats["keys_total"],
            stats["keys_visible"],
            stats["keys_hidden_by_delete_marker"],
            stats["keys_with_no_active_version"],
        )
    )
    lines.append(
        "  陈旧条目 %d；缺失对象 %d；旧 key-only 去重误判 %d；修复步骤 %d；警告 %d"
        % (
            stats["stale_entries"],
            stats["missing_objects"],
            stats["naive_dedup_errors"],
            stats["repair_actions"],
            stats["warnings"],
        )
    )
    lines.append("")

    lines.append("【实际可见对象】(当前版本为真实对象，delete marker 不计入)")
    if report.visible_objects:
        for obj in report.visible_objects:
            flags = []
            if not obj.manifest_covered:
                flags.append("清单未覆盖")
            if obj.manifest_lagged:
                flags.append("清单延迟")
            flag_text = ("  [%s]" % ",".join(flags)) if flags else ""
            lines.append(
                "  - %s\n      version=%s etag=%s 创建=%s 清单观测=%s 来源=%s%s"
                % (
                    obj.key,
                    obj.version_id,
                    obj.etag or "-",
                    obj.creation_time or "-",
                    obj.inventory_time or "-",
                    "+".join(obj.sources),
                    flag_text,
                )
            )
    else:
        lines.append("  （无）")
    lines.append("")

    lines.append("【被 delete marker 隐藏 / 无活跃版本的 key】")
    if report.hidden_keys:
        for item in report.hidden_keys:
            if item["state"] == "delete_marker_current":
                lines.append(
                    "  - %s  当前 delete marker=%s（marker 时间 %s）"
                    % (item["key"], item.get("current_version_id"), item.get("marker_time"))
                )
            else:
                lines.append("  - %s  无活跃版本" % item["key"])
    else:
        lines.append("  （无）")
    lines.append("")

    lines.append("【陈旧条目】(不能作为 key 的当前对象)")
    if report.stale_entries:
        for entry in report.stale_entries:
            lines.append(
                "  - [%s] %s  version=%s marker=%s 清单时间=%s 行数=%d"
                % (
                    entry.reason,
                    entry.key,
                    entry.version_id,
                    entry.is_delete_marker,
                    entry.inventory_time or "-",
                    entry.record_count,
                )
            )
            lines.append("      %s" % entry.detail)
    else:
        lines.append("  （无）")
    lines.append("")

    lines.append("【缺失对象 / 清单缺口】")
    if report.missing_objects:
        for missing in report.missing_objects:
            lines.append(
                "  - [%s] %s  version=%s etag=%s"
                % (missing.reason, missing.key, missing.version_id, missing.etag or "-")
            )
            lines.append("      %s" % missing.detail)
    else:
        lines.append("  （无）")
    lines.append("")

    if report.duplicates:
        lines.append("【完全重复记录组】")
        for group in report.duplicates:
            lines.append(
                "  - %s %s 出现 %d 次（inventory_time=%s source=%s）"
                % (group.key, group.version_id, group.copies, group.inventory_time or "-", group.source or "-")
            )
        lines.append("")

    if report.naive_errors:
        lines.append("【旧逻辑（仅按 key 去重）误判对照】")
        for error in report.naive_errors:
            lines.append(
                "  - %s  旧选择 version=%s marker=%s => 真实当前 version=%s visible=%s 错误=%s"
                % (
                    error.key,
                    error.naive_version_id,
                    error.naive_is_delete_marker,
                    error.truth_version_id,
                    error.truth_visible,
                    error.error,
                )
            )
        lines.append("")

    lines.append("【修复顺序】")
    lines.append(render_plan_text(report.repair_plan))
    lines.append("")

    if report.warnings:
        lines.append("【警告】")
        for warning in report.warnings:
            lines.append("  ! %s" % warning)
        lines.append("")

    lines.append("说明：本报告仅基于本地清单/事件文件计算，未访问任何真实 bucket 或云 API。")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="inventory_reconciler",
        description="版本感知的 bucket inventory 对账器（离线，不访问真实 bucket）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    reconcile_parser = sub.add_parser("reconcile", help="对账本地 manifest 与事件文件")
    reconcile_parser.add_argument(
        "--manifest",
        action="append",
        default=[],
        help="inventory manifest 文件路径（.json/.jsonl/.csv[.gz]），可重复传入",
    )
    reconcile_parser.add_argument(
        "--events",
        action="append",
        default=[],
        help="对象事件文件路径（.json/.jsonl/.csv[.gz]），可重复传入",
    )
    reconcile_parser.add_argument(
        "--as-of",
        dest="as_of",
        default=None,
        help="对账时点（ISO-8601，如 2026-12-05T08:00:00Z）；默认为输入中的最大时间",
    )
    reconcile_parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="stdout 输出格式（默认 text）",
    )
    reconcile_parser.add_argument("--output", default=None, help="将 JSON 报告写入该文件")

    demo_parser = sub.add_parser("demo", help="使用仓库内置 examples 数据运行一次完整对账")
    demo_parser.add_argument("--as-of", dest="as_of", default="2026-12-05T08:00:00Z")
    demo_parser.add_argument("--format", choices=("text", "json"), default="text")
    demo_parser.add_argument("--output", default=None)
    return parser


def _run_reconcile(manifest_paths: Sequence[str], event_paths: Sequence[str], as_of_text: Optional[str]):
    if not manifest_paths:
        raise ValueError("至少需要一个 --manifest 文件")
    records = load_manifest(list(manifest_paths))
    events = load_events(list(event_paths)) if event_paths else []
    as_of = parse_time(as_of_text, "as_of") if as_of_text else None
    return reconcile(records, events, as_of=as_of)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "demo":
            examples = _examples_dir()
            manifest_paths = [
                os.path.join(examples, "inventory-2026-12-01.json"),
                os.path.join(examples, "inventory-2026-12-02.json"),
                os.path.join(examples, "inventory-2026-12-03.json"),
            ]
            event_paths = [os.path.join(examples, "events.json")]
            report = _run_reconcile(manifest_paths, event_paths, args.as_of)
        else:
            report = _run_reconcile(args.manifest, args.events, args.as_of)
    except (OSError, ValueError, json.JSONDecodeError, ReconcilerError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2

    json_text = report.to_json(indent=2)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as handle:
            handle.write(json_text)
        print("report written to %s" % args.output)
        if args.format == "json":
            print(json_text)
        else:
            print(render_text_report(report))
    elif args.format == "json":
        print(json_text)
    else:
        print(render_text_report(report))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
