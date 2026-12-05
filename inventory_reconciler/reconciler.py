"""Version-aware bucket inventory reconciliation engine.

The old logic described in the issue dedupes manifest rows by ``key`` only and
therefore keeps an arbitrary version (often an old object or a delete marker)
as "the current object".  This module instead:

* keeps every ``(key, version_id)`` separately;
* collapses only exact duplicate raw rows;
* merges daily inventory snapshots with ordered object events;
* understands delete markers and permanent ``ObjectRemoved:Delete`` events;
* projects the state at an explicit ``as_of`` time so delayed inventories and
  cross-day version changes are handled correctly;
* emits visible objects, stale entries, missing objects and an ordered repair
  plan.

Everything runs offline on in-memory data or local files.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .loaders import events_from_dicts, records_from_dicts
from .models import (
    KIND_DELETE_MARKER,
    KIND_OBJECT,
    KIND_UNKNOWN,
    MISSING_ABSENT_FROM_MANIFEST,
    MISSING_INVENTORY_LAG,
    OP_CREATE_DELETE_MARKER,
    OP_CREATE_OBJECT,
    OP_DELETE_VERSION,
    OP_UNKNOWN,
    ManifestRecord,
    MissingObject,
    NaiveError,
    ObjectEvent,
    ReconciliationReport,
    StaleEntry,
    STALE_DELETE_MARKER_CURRENT,
    STALE_PERMANENTLY_DELETED,
    STALE_SUPERSEDED,
    STALE_SUPERSEDED_BY_MARKER,
    VersionInfo,
    VisibleObject,
    DuplicateGroup,
)
from .repair import build_repair_plan
from .timeutil import UTC, EPOCH, format_time, parse_time


@dataclass
class KeyAnalysis:
    """Per-key resolved state used while building the report."""

    key: str
    versions: "OrderedDict[str, VersionInfo]"
    current: Optional[VersionInfo]
    visible: bool
    latest_manifest_time: Optional[datetime]
    latest_event_time: Optional[datetime]
    manifest_current_vid: Optional[str]
    manifest_current_is_marker: Optional[bool]
    naive_record: Optional[ManifestRecord] = None


def reconcile_dicts(
    manifest_rows: Sequence[Dict[str, Any]],
    event_rows: Optional[Sequence[Dict[str, Any]]] = None,
    as_of: Any = None,
) -> ReconciliationReport:
    """Reconcile raw dict rows (the easiest API for tests and notebooks)."""
    records = records_from_dicts(manifest_rows)
    events = events_from_dicts(event_rows or [])
    as_of_dt = parse_time(as_of, "as_of") if as_of is not None else None
    return reconcile(records, events, as_of=as_of_dt)


def reconcile(
    manifest_records: Sequence[ManifestRecord],
    event_records: Optional[Sequence[ObjectEvent]] = None,
    as_of: Optional[datetime] = None,
    generated_at: Optional[datetime] = None,
) -> ReconciliationReport:
    """Run the reconciliation and return a :class:`ReconciliationReport`."""
    records = list(manifest_records)
    events = list(event_records or [])
    _validate_inputs(records, events)
    if isinstance(as_of, str):
        as_of = parse_time(as_of, "as_of")

    generated_at = generated_at or datetime.now(UTC)
    if generated_at.tzinfo is None:
        generated_at = generated_at.replace(tzinfo=UTC)
    else:
        generated_at = generated_at.astimezone(UTC)

    as_of = _resolve_as_of(as_of, records, events)
    warnings: List[str] = []

    # ------------------------------------------------------------------
    # 1. Collapse exact duplicate manifest rows, but never collapse the
    #    version dimension.  Same (key, version) observed on different days
    #    are legitimate repeated inventory observations.
    # ------------------------------------------------------------------
    raw_identity_groups: "OrderedDict[Tuple[str, str], List[ManifestRecord]]" = OrderedDict()
    for record in records:
        identity = (record.key, record.version_id)
        raw_identity_groups.setdefault(identity, []).append(record)

    fingerprint_groups: "OrderedDict[Tuple[Any, ...], List[ManifestRecord]]" = OrderedDict()
    for record in records:
        fingerprint = _record_fingerprint(record)
        fingerprint_groups.setdefault(fingerprint, []).append(record)

    duplicates: List[DuplicateGroup] = []
    unique_records: List[ManifestRecord] = []
    extra_duplicate_rows = 0
    for fingerprint, rows in fingerprint_groups.items():
        unique_records.append(rows[0])
        if len(rows) > 1:
            extra_duplicate_rows += len(rows) - 1
            duplicates.append(
                DuplicateGroup(
                    key=rows[0].key,
                    version_id=rows[0].version_id,
                    copies=len(rows),
                    inventory_time=format_time(rows[0].inventory_time),
                    source=rows[0].source,
                )
            )
    duplicates.sort(key=lambda item: (item.key, item.version_id, item.inventory_time or ""))

    # ------------------------------------------------------------------
    # 2. Aggregate inventory observations per (key, version_id).
    # ------------------------------------------------------------------
    version_map: "OrderedDict[str, OrderedDict[str, VersionInfo]]" = OrderedDict()
    for identity, raw_rows in raw_identity_groups.items():
        key, version_id = identity
        key_versions = version_map.setdefault(key, OrderedDict())
        info = VersionInfo(
            key=key,
            version_id=version_id,
            kind=KIND_DELETE_MARKER if raw_rows[-1].is_delete_marker else KIND_OBJECT,
            manifest_row_count=len(raw_rows),
        )
        ordered_rows = sorted(
            raw_rows,
            key=lambda row: (row.inventory_time is None, row.inventory_time or EPOCH, row.row_index or 0),
        )
        for row in ordered_rows:
            info.observations.append(
                _observation_from_record(row)
            )
            if row.etag and not info.etag:
                info.etag = row.etag
            if row.bucket and not info.bucket:
                info.bucket = row.bucket
            # Later snapshots are authoritative for the marker flag/kind.
            info.kind = KIND_DELETE_MARKER if row.is_delete_marker else KIND_OBJECT
            if row.is_latest is not None:
                info.latest_is_latest = row.is_latest
            if row.inventory_time is not None:
                if info.first_seen_at is None or row.inventory_time < info.first_seen_at:
                    info.first_seen_at = row.inventory_time
                if info.last_seen_at is None or row.inventory_time > info.last_seen_at:
                    info.last_seen_at = row.inventory_time
            source_label = row.source or "manifest"
            if source_label not in info.sources:
                info.sources.append(source_label)
        key_versions[version_id] = info

    # ------------------------------------------------------------------
    # 3. Deduplicate and replay object events.  Event redelivery is common.
    # ------------------------------------------------------------------
    event_groups: "OrderedDict[Tuple[str, str], List[ObjectEvent]]" = OrderedDict()
    for event in events:
        dedup_key = ("id", event.event_id) if event.event_id else ("fp", _event_fingerprint(event))
        event_groups.setdefault(dedup_key, []).append(event)
    unique_events = [group[0] for group in event_groups.values()]
    duplicate_events_extra = sum(len(group) - 1 for group in event_groups.values() if len(group) > 1)

    ordered_events = sorted(
        unique_events,
        key=lambda event: (event.event_time is None, event.event_time or EPOCH),
    )
    for event in ordered_events:
        operation = _resolve_operation(event)
        if not event.version_id:
            warnings.append(
                "event %r for key %s has no version id and was not applied to a version"
                % (event.event_name, event.key)
            )
            continue
        key_versions = version_map.setdefault(event.key, OrderedDict())
        info = key_versions.get(event.version_id)
        if info is None:
            info = VersionInfo(key=event.key, version_id=event.version_id, kind=KIND_UNKNOWN)
            key_versions[event.version_id] = info
        info.event_count += 1
        source_label = event.source or "events"
        if source_label not in info.sources:
            info.sources.append(source_label)
        if operation == OP_CREATE_OBJECT:
            info.kind = KIND_OBJECT
            if event.etag:
                info.etag = event.etag
            if event.event_time is not None:
                info.created_at = event.event_time
        elif operation == OP_CREATE_DELETE_MARKER:
            info.kind = KIND_DELETE_MARKER
            if event.event_time is not None:
                info.created_at = event.event_time
        elif operation == OP_DELETE_VERSION:
            if event.event_time is not None:
                info.removed_at = event.event_time
        else:
            warnings.append(
                "unrecognised event name %r for key %s version %s"
                % (event.event_name, event.key, event.version_id)
            )

    # ------------------------------------------------------------------
    # 4. Resolve the effective current version per key at ``as_of``.
    # ------------------------------------------------------------------
    analyses: List[KeyAnalysis] = []
    visible_objects: List[VisibleObject] = []
    stale_entries: List[StaleEntry] = []
    missing_objects: List[MissingObject] = []
    hidden_keys: List[Dict[str, Any]] = []

    naive_chosen: "OrderedDict[str, ManifestRecord]" = OrderedDict()
    for record in records:
        naive_chosen.setdefault(record.key, record)

    for key in sorted(version_map.keys()):
        versions = version_map[key]
        manifest_times = [
            obs.inventory_time
            for info in versions.values()
            for obs in info.observations
            if obs.inventory_time is not None
        ]
        event_times = [
            event.event_time
            for event in unique_events
            if event.key == key and event.event_time is not None
        ]
        latest_manifest_time = max(manifest_times) if manifest_times else None
        latest_event_time = max(event_times) if event_times else None
        manifest_current_vid, manifest_current_marker = _manifest_designated_current(
            versions, latest_manifest_time
        )

        candidates = [
            info
            for info in versions.values()
            if not _is_after_as_of(info.born_at, as_of)
            and not _removed_at_or_before(info.removed_at, as_of)
        ]
        current = _pick_current(candidates)
        is_visible = current is not None and current.kind == KIND_OBJECT

        analysis = KeyAnalysis(
            key=key,
            versions=versions,
            current=current,
            visible=is_visible,
            latest_manifest_time=latest_manifest_time,
            latest_event_time=latest_event_time,
            manifest_current_vid=manifest_current_vid,
            manifest_current_is_marker=manifest_current_marker,
            naive_record=naive_chosen.get(key),
        )
        analyses.append(analysis)

        if current is None:
            hidden_keys.append(
                {
                    "key": key,
                    "state": "no_active_version",
                    "as_of": format_time(as_of),
                }
            )
        elif current.kind == KIND_DELETE_MARKER:
            hidden_keys.append(
                {
                    "key": key,
                    "state": "delete_marker_current",
                    "current_version_id": current.version_id,
                    "marker_time": format_time(current.created_at or current.last_seen_at),
                    "as_of": format_time(as_of),
                }
            )
        else:
            manifest_covered = bool(current.observations)
            manifest_lagged = bool(
                latest_manifest_time is not None
                and latest_event_time is not None
                and latest_manifest_time < latest_event_time
            )
            visible_objects.append(
                VisibleObject(
                    key=key,
                    version_id=current.version_id,
                    etag=current.etag,
                    creation_time=format_time(current.born_at),
                    inventory_time=format_time(current.last_seen_at),
                    sources=list(current.sources) or ["manifest"],
                    manifest_covered=manifest_covered,
                    manifest_lagged=manifest_lagged,
                    bucket=_first_bucket(versions),
                )
            )
            if not manifest_covered:
                if latest_manifest_time is None:
                    reason = MISSING_ABSENT_FROM_MANIFEST
                    detail = (
                        "事件/版本记录显示 key=%s 当前可见 version=%s（etag=%s），"
                        "但所有清单文件中都没有该 key 的任何记录。"
                        % (key, current.version_id, current.etag or "-")
                    )
                else:
                    reason = MISSING_INVENTORY_LAG
                    detail = (
                        "最新清单快照时间 %s 早于当前版本产生时间 %s，"
                        "延迟的清单未包含当前 version=%s（etag=%s）。"
                        % (
                            format_time(latest_manifest_time),
                            format_time(current.born_at),
                            current.version_id,
                            current.etag or "-",
                        )
                    )
                missing_objects.append(
                    MissingObject(
                        key=key,
                        version_id=current.version_id,
                        etag=current.etag,
                        reason=reason,
                        detail=detail,
                        event_time=format_time(current.created_at),
                        latest_manifest_time=format_time(latest_manifest_time),
                    )
                )

        # --------------------------------------------------------------
        # Stale entries: every manifest-derived version that is not the
        # reconciled current visible object gets an explicit reason.
        # --------------------------------------------------------------
        for info in versions.values():
            if not info.observations:
                continue  # event-only versions are not manifest rows
            entry = _classify_stale(info, current, is_visible, as_of)
            if entry is not None:
                stale_entries.append(entry)

    stale_entries.sort(key=lambda item: (item.key, _stale_reason_rank(item.reason), item.version_id))
    missing_objects.sort(key=lambda item: (item.key, item.version_id))
    visible_objects.sort(key=lambda item: item.key)

    # ------------------------------------------------------------------
    # 5. Diagnose the old key-only dedup behaviour on the same raw input.
    # ------------------------------------------------------------------
    analyses_by_key = {analysis.key: analysis for analysis in analyses}
    naive_errors: List[NaiveError] = []
    for key, naive_record in naive_chosen.items():
        analysis = analyses_by_key.get(key)
        if analysis is None or analysis.current is None:
            naive_errors.append(
                NaiveError(
                    key=key,
                    naive_version_id=naive_record.version_id,
                    naive_is_delete_marker=naive_record.is_delete_marker,
                    truth_visible=False,
                    truth_version_id=None,
                    error="key_absent_at_as_of",
                )
            )
            continue
        truth = analysis.current
        if not analysis.visible:
            if naive_record.is_delete_marker:
                error = "delete_marker_row_selected_as_object"
            else:
                error = "deleted_key_reported_as_object"
            naive_errors.append(
                NaiveError(
                    key=key,
                    naive_version_id=naive_record.version_id,
                    naive_is_delete_marker=naive_record.is_delete_marker,
                    truth_visible=False,
                    truth_version_id=truth.version_id,
                    error=error,
                )
            )
        elif naive_record.version_id != truth.version_id:
            naive_errors.append(
                NaiveError(
                    key=key,
                    naive_version_id=naive_record.version_id,
                    naive_is_delete_marker=naive_record.is_delete_marker,
                    truth_visible=True,
                    truth_version_id=truth.version_id,
                    error="stale_version_chosen",
                )
            )

    # ------------------------------------------------------------------
    # 6. Repair plan + stats + report.
    # ------------------------------------------------------------------
    repair_plan = build_repair_plan(
        analyses=analyses,
        stale_entries=stale_entries,
        missing_objects=missing_objects,
        duplicate_group_count=len(duplicates),
        extra_duplicate_rows=extra_duplicate_rows,
    )

    distinct_version_count = sum(len(versions) for versions in version_map.values())
    manifest_key_count = len({key for key, _version_id in raw_identity_groups})
    stats = {
        "as_of": format_time(as_of),
        "manifest_rows_raw": len(records),
        "manifest_unique_rows": len(unique_records),
        "manifest_keys": manifest_key_count,
        "manifest_version_groups": len(raw_identity_groups),
        "version_records_total": distinct_version_count,
        "exact_duplicate_rows_extra": extra_duplicate_rows,
        "duplicate_record_groups": len(duplicates),
        "event_rows_raw": len(events),
        "events_unique": len(unique_events),
        "duplicate_events_extra": duplicate_events_extra,
        "keys_total": len(version_map),
        "keys_visible": len(visible_objects),
        "keys_hidden_by_delete_marker": sum(
            1 for item in hidden_keys if item["state"] == "delete_marker_current"
        ),
        "keys_with_no_active_version": sum(
            1 for item in hidden_keys if item["state"] == "no_active_version"
        ),
        "stale_entries": len(stale_entries),
        "missing_objects": len(missing_objects),
        "naive_dedup_errors": len(naive_errors),
        "repair_actions": len(repair_plan),
        "warnings": len(warnings),
    }

    return ReconciliationReport(
        as_of=as_of,
        generated_at=generated_at,
        stats=stats,
        visible_objects=visible_objects,
        stale_entries=stale_entries,
        missing_objects=missing_objects,
        repair_plan=repair_plan,
        duplicates=duplicates,
        naive_errors=naive_errors,
        warnings=warnings,
        hidden_keys=hidden_keys,
    )


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------


def _validate_inputs(records: Sequence[ManifestRecord], events: Sequence[ObjectEvent]) -> None:
    for index, record in enumerate(records, start=1):
        if not isinstance(record, ManifestRecord):
            raise TypeError("manifest record %d is not a ManifestRecord" % index)
        if not record.key or not record.version_id:
            raise ValueError("manifest record %d is missing key/version" % index)
    for index, event in enumerate(events, start=1):
        if not isinstance(event, ObjectEvent):
            raise TypeError("event %d is not an ObjectEvent" % index)
        if not event.key:
            raise ValueError("event %d is missing key" % index)


def _resolve_as_of(
    as_of: Optional[datetime],
    records: Sequence[ManifestRecord],
    events: Sequence[ObjectEvent],
) -> datetime:
    if as_of is not None:
        if as_of.tzinfo is None:
            return as_of.replace(tzinfo=UTC)
        return as_of.astimezone(UTC)
    timestamps: List[datetime] = []
    for record in records:
        if record.inventory_time is not None:
            timestamps.append(record.inventory_time)
    for event in events:
        if event.event_time is not None:
            timestamps.append(event.event_time)
    if timestamps:
        return max(timestamps)
    return datetime.now(UTC)


def _record_fingerprint(record: ManifestRecord) -> Tuple[Any, ...]:
    return (
        record.bucket,
        record.key,
        record.version_id,
        record.etag,
        bool(record.is_delete_marker),
        record.is_latest,
        format_time(record.inventory_time),
    )


def _event_fingerprint(event: ObjectEvent) -> Tuple[Any, ...]:
    return (
        event.event_name,
        event.key,
        event.version_id,
        event.etag,
        format_time(event.event_time),
    )


def _observation_from_record(record: ManifestRecord):
    from .models import Observation

    return Observation(
        inventory_time=record.inventory_time,
        etag=record.etag,
        is_delete_marker=record.is_delete_marker,
        is_latest=record.is_latest,
        source=record.source,
    )


def _resolve_operation(event: ObjectEvent) -> str:
    if event.operation:
        normalized = event.operation.strip().lower().replace("-", "_").replace(" ", "_")
        mapping = {
            "create_object": OP_CREATE_OBJECT,
            "created": OP_CREATE_OBJECT,
            "create": OP_CREATE_OBJECT,
            "put": OP_CREATE_OBJECT,
            "post": OP_CREATE_OBJECT,
            "copy": OP_CREATE_OBJECT,
            "complete_multipart_upload": OP_CREATE_OBJECT,
            "object_created": OP_CREATE_OBJECT,
            "create_delete_marker": OP_CREATE_DELETE_MARKER,
            "delete_marker_created": OP_CREATE_DELETE_MARKER,
            "marker_created": OP_CREATE_DELETE_MARKER,
            "delete_version": OP_DELETE_VERSION,
            "delete": OP_DELETE_VERSION,
            "remove": OP_DELETE_VERSION,
            "removed": OP_DELETE_VERSION,
            "object_removed": OP_DELETE_VERSION,
        }
        if normalized in mapping:
            return mapping[normalized]

    compact = "".join(ch for ch in event.event_name.lower() if ch.isalnum())
    if "deletemarkercreated" in compact:
        return OP_CREATE_DELETE_MARKER
    if compact.startswith("objectcreated") or "objectcreated" in compact:
        return OP_CREATE_OBJECT
    if "objectremoved" in compact and "deletemarker" not in compact:
        return OP_DELETE_VERSION
    if "marker" in compact and ("create" in compact or "put" in compact):
        return OP_CREATE_DELETE_MARKER
    if "delete" in compact or "remove" in compact:
        return OP_DELETE_VERSION
    if "create" in compact or "put" in compact or "post" in compact or "copy" in compact:
        return OP_CREATE_OBJECT
    return OP_UNKNOWN


def _manifest_designated_current(
    versions: "OrderedDict[str, VersionInfo]",
    latest_time: Optional[datetime],
) -> Tuple[Optional[str], Optional[bool]]:
    """Return the version the newest inventory snapshot marks as IsLatest."""
    if latest_time is None:
        return None, None
    best_rank: Optional[Tuple[Any, ...]] = None
    best_vid: Optional[str] = None
    best_marker: Optional[bool] = None
    for info in versions.values():
        for obs in info.observations:
            if obs.inventory_time != latest_time:
                continue
            flag_rank = 1 if obs.is_latest is True else (0 if obs.is_latest is False else -1)
            rank = (obs.inventory_time or EPOCH, flag_rank, info.version_id)
            if best_rank is None or rank > best_rank:
                best_rank = rank
                best_vid = info.version_id
                best_marker = obs.is_delete_marker
    return best_vid, best_marker


def _pick_current(candidates: Sequence[VersionInfo]) -> Optional[VersionInfo]:
    if not candidates:
        return None

    def rank(info: VersionInfo) -> Tuple[Any, ...]:
        born = info.born_at or EPOCH
        latest_flag = 1 if info.latest_is_latest is True else (0 if info.latest_is_latest is False else -1)
        return (born, latest_flag, info.version_id)

    return max(candidates, key=rank)


def _is_after_as_of(born_at: Optional[datetime], as_of: datetime) -> bool:
    return born_at is not None and born_at > as_of


def _removed_at_or_before(removed_at: Optional[datetime], as_of: datetime) -> bool:
    return removed_at is not None and removed_at <= as_of


def _first_bucket(versions: "OrderedDict[str, VersionInfo]") -> Optional[str]:
    for info in versions.values():
        if info.bucket:
            return info.bucket
    return None


def _classify_stale(
    info: VersionInfo,
    current: Optional[VersionInfo],
    key_visible: bool,
    as_of: datetime,
) -> Optional[StaleEntry]:
    inventory_time = format_time(info.last_seen_at)
    common = dict(
        key=info.key,
        version_id=info.version_id,
        etag=info.etag,
        inventory_time=inventory_time,
        is_delete_marker=(info.kind == KIND_DELETE_MARKER),
        record_count=info.manifest_row_count,
    )

    if info.removed_at is not None and info.removed_at <= as_of:
        return StaleEntry(
            reason=STALE_PERMANENTLY_DELETED,
            detail=(
                "版本 %s 已在 %s 被永久删除（ObjectRemoved:Delete），清单中的该行只能作为历史记录；"
                "派生索引必须移除该 version 指针。"
                % (info.version_id, format_time(info.removed_at))
            ),
            suggested_action="purge_permanently_deleted_version",
            **common,
        )

    if current is not None and current.version_id == info.version_id:
        if current.kind == KIND_DELETE_MARKER:
            return StaleEntry(
                reason=STALE_DELETE_MARKER_CURRENT,
                detail=(
                    "该版本是 key 的当前 delete marker（%s），表示 key 当前不可读；"
                    "按 key 去重时若把该行或旧对象行当作当前对象都会返回已删除数据。"
                    % info.version_id
                ),
                suggested_action="mark_key_deleted",
                **common,
            )
        return None  # the reconciled current visible object is correct

    if current is not None and current.kind == KIND_DELETE_MARKER:
        return StaleEntry(
            reason=STALE_SUPERSEDED_BY_MARKER,
            detail=(
                "当前有效版本是 delete marker %s，旧对象版本 %s（etag=%s）不再可见；"
                "它仍保留在版本历史中，但不能作为 key 的当前对象。"
                % (current.version_id, info.version_id, info.etag or "-")
            ),
            suggested_action="mark_key_deleted",
            **common,
        )

    if key_visible and current is not None:
        kind_label = "delete marker" if info.kind == KIND_DELETE_MARKER else "对象"
        return StaleEntry(
            reason=STALE_SUPERSEDED,
            detail=(
                "key 的当前可见版本是 %s（etag=%s）；本行%s版本 %s（etag=%s）已被更新版本取代，"
                "仅按 key 去重保留该行会返回陈旧或已删除状态。"
                % (
                    current.version_id,
                    current.etag or "-",
                    kind_label,
                    info.version_id,
                    info.etag or "-",
                )
            ),
            suggested_action="repoint_current_version",
            **common,
        )

    return StaleEntry(
        reason=STALE_SUPERSEDED,
        detail="该版本在对账时点不是 key 的当前有效版本，不应作为当前对象返回。",
        suggested_action="repoint_current_version",
        **common,
    )


def _stale_reason_rank(reason: str) -> int:
    order = {
        STALE_PERMANENTLY_DELETED: 0,
        STALE_DELETE_MARKER_CURRENT: 1,
        STALE_SUPERSEDED_BY_MARKER: 2,
        STALE_SUPERSEDED: 3,
    }
    return order.get(reason, 9)
