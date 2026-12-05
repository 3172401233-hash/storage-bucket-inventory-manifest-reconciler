"""Deterministic remediation-plan construction.

The plan turns reconciliation findings into an ordered list of actions.
Ordering follows data-correctness risk first:

1. hide/delete keys whose current version is a delete marker;
2. repoint key-only indexes to the correct current version;
3. backfill versions missing from a delayed/incomplete inventory;
4. purge permanently deleted versions from derived indexes/caches;
5. fix the ingestion dedup identity (never collapse by ``key`` alone);
6. rebuild the derived index and re-run reconciliation to verify.

The actions are recommendations for offline repair.  This package never calls
any bucket API, so no action is executed against real storage.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .models import (
    ACTION_BACKFILL_GAP,
    ACTION_FIX_DEDUP_IDENTITY,
    ACTION_MARK_KEY_DELETED,
    ACTION_PURGE_VERSION,
    ACTION_REBUILD_VERIFY,
    ACTION_REPOINT_CURRENT,
    KIND_DELETE_MARKER,
    MissingObject,
    RepairAction,
    StaleEntry,
)
from .timeutil import format_time


PRIORITY_MARK_DELETED = 0
PRIORITY_REPOINT = 1
PRIORITY_BACKFILL = 2
PRIORITY_PURGE = 3
PRIORITY_DEDUP = 4
PRIORITY_REBUILD = 5


def build_repair_plan(
    analyses: List[Any],
    stale_entries: List[StaleEntry],
    missing_objects: List[MissingObject],
    duplicate_group_count: int,
    extra_duplicate_rows: int,
) -> List[RepairAction]:
    """Build a stable, numbered repair plan from key analyses and findings."""
    actions: Dict[tuple, RepairAction] = {}

    def add(
        code: str,
        priority: int,
        target_key: Optional[str],
        title: str,
        detail: str,
        related_versions: Optional[List[str]] = None,
    ) -> None:
        key = (code, target_key or "")
        if key in actions:
            return
        actions[key] = RepairAction(
            order=0,
            code=code,
            priority=priority,
            target_key=target_key,
            title=title,
            detail=detail,
            related_versions=list(related_versions or []),
        )

    # 1. Keys whose effective current state is a delete marker (or has no
    #    active version at all) must be treated as absent by downstream
    #    key-only indexes.
    for analysis in analyses:
        current = analysis.current
        if current is not None and current.kind == KIND_DELETE_MARKER and current.removed_at is None:
            add(
                ACTION_MARK_KEY_DELETED,
                PRIORITY_MARK_DELETED,
                analysis.key,
                "将 key 标记为已删除（当前版本是 delete marker）",
                "当前有效版本 %s 是 delete marker（库存时间 %s，事件时间 %s）；"
                "任何按 key 去重的索引都不得把旧对象版本当作当前对象返回。"
                % (
                    current.version_id,
                    format_time(current.last_seen_at) or "-",
                    format_time(current.created_at) or "-",
                ),
                related_versions=[current.version_id],
            )
        elif current is None:
            add(
                ACTION_MARK_KEY_DELETED,
                PRIORITY_MARK_DELETED,
                analysis.key,
                "从索引中移除 key（as-of 时刻无活跃版本）",
                "该 key 的所有版本在对账时点均已永久删除或尚未生效；"
                "派生索引应删除该 key 的当前指针。",
                related_versions=sorted(analysis.versions.keys()),
            )

    # 2. Visible objects whose current version exists in the manifest but the
    #    manifest's own latest IsLatest pointer differs need a pointer fix.
    for analysis in analyses:
        current = analysis.current
        if current is None or current.kind == KIND_DELETE_MARKER:
            continue
        designated = analysis.manifest_current_vid
        if designated is not None and designated != current.version_id and current.observations:
            add(
                ACTION_REPOINT_CURRENT,
                PRIORITY_REPOINT,
                analysis.key,
                "把当前版本指针改到 %s" % current.version_id,
                "库存最新快照把 %s 标记为 IsLatest，但合并事件与跨天版本后实际当前对象是 "
                "version=%s etag=%s；旧版本仍保留在 bucket 版本历史中，无需删除。"
                % (designated, current.version_id, current.etag or "-"),
                related_versions=[designated, current.version_id],
            )

    # 3. Visible objects absent from the latest inventory snapshot are gaps
    #    caused by manifest delay or missing inventory coverage.
    for missing in missing_objects:
        if missing.reason == "absent_from_manifest":
            title = "补齐清单缺失的对象 %s" % missing.version_id
            detail = (
                "事件显示 key=%s 在 %s 创建了对象 version=%s etag=%s，"
                "但库存清单中完全没有该 key；应重新生成 inventory 或对该 key 执行 "
                "ListObjectVersions 回填。"
                % (missing.key, missing.event_time or "-", missing.version_id, missing.etag or "-")
            )
        else:
            title = "刷新延迟清单并补齐 %s" % missing.version_id
            detail = (
                "最新库存时间为 %s，早于对象版本产生时间 %s；清单延迟导致 version=%s "
                "etag=%s 未进入快照。应等待/触发下一次 inventory 或按 key 拉取版本列表。"
                % (
                    missing.latest_manifest_time or "-",
                    missing.event_time or "-",
                    missing.version_id,
                    missing.etag or "-",
                )
            )
        add(
            ACTION_BACKFILL_GAP,
            PRIORITY_BACKFILL,
            missing.key,
            title,
            detail,
            related_versions=[missing.version_id],
        )

    # 4. Versions with a permanent-delete event that are still present in
    #    manifest-derived indexes/caches should be purged.
    for stale in stale_entries:
        if stale.reason != "version_permanently_deleted":
            continue
        add(
            ACTION_PURGE_VERSION,
            PRIORITY_PURGE,
            stale.key,
            "清理已永久删除的版本 %s" % stale.version_id,
            "事件记录该版本已被 ObjectRemoved:Delete 永久删除（库存最后观测 %s）；"
            "应从派生索引/缓存中移除该 version 指针。"
            % (stale.inventory_time or "-"),
            related_versions=[stale.version_id],
        )

    # 5. Duplicate raw rows must be collapsed at ingestion and the dedup key
    #    must include the version dimension.
    if duplicate_group_count or extra_duplicate_rows:
        add(
            ACTION_FIX_DEDUP_IDENTITY,
            PRIORITY_DEDUP,
            None,
            "修复入库去重键并折叠 %d 条重复记录" % extra_duplicate_rows,
            "发现 %d 组完全重复的清单行（额外 %d 行）。入库去重应基于行指纹或 "
            "(bucket, key, version_id, inventory_time)；版本化桶中同一 key 的多个 "
            "version/delete marker 必须全部保留，严禁仅按 key 去重。"
            % (duplicate_group_count, extra_duplicate_rows),
            related_versions=[],
        )

    # 6. Always finish with a rebuild + verification step.
    add(
        ACTION_REBUILD_VERIFY,
        PRIORITY_REBUILD,
        None,
        "重建版本化对象索引并复跑对账校验",
        "以 visible_objects（key -> 当前 version/etag，delete marker 视为不可见）重建下游"
        " key 索引，然后重新运行 inventory_reconciler 对账，确认 stale/missing 归零或"
        "仅剩已确认的外部延迟。",
        related_versions=[],
    )

    ordered = sorted(
        actions.values(),
        key=lambda action: (action.priority, action.target_key is None, action.target_key or "", action.code),
    )
    for index, action in enumerate(ordered, start=1):
        action.order = index
    return ordered


def render_plan_text(plan: List[RepairAction]) -> str:
    """Render the repair plan as numbered plain-text lines."""
    lines: List[str] = []
    for action in plan:
        target = action.target_key or "*（全局）*"
        versions = (" [" + ", ".join(action.related_versions) + "]") if action.related_versions else ""
        lines.append(
            "%d. [%s] %s -> %s%s\n   %s"
            % (action.order, action.code, action.title, target, versions, action.detail)
        )
    return "\n".join(lines)


__all__ = ["build_repair_plan", "render_plan_text"]
