"""Domain models and stable output codes for the inventory reconciler."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional


# Version kinds.
KIND_OBJECT = "object"
KIND_DELETE_MARKER = "delete_marker"
KIND_UNKNOWN = "unknown"

# Event operations (normalised from S3-style event names or explicit fields).
OP_CREATE_OBJECT = "create_object"
OP_CREATE_DELETE_MARKER = "create_delete_marker"
OP_DELETE_VERSION = "delete_version"
OP_UNKNOWN = "unknown"

# Stale-entry reasons.  These strings are part of the machine-readable report
# contract and are covered by the unittest suite.
STALE_SUPERSEDED = "superseded_version"
STALE_DELETE_MARKER_CURRENT = "delete_marker_current"
STALE_SUPERSEDED_BY_MARKER = "superseded_by_delete_marker"
STALE_PERMANENTLY_DELETED = "version_permanently_deleted"

# Missing-object reasons.
MISSING_ABSENT_FROM_MANIFEST = "absent_from_manifest"
MISSING_INVENTORY_LAG = "inventory_lag"
MISSING_CURRENT_POINTER_MISMATCH = "current_pointer_mismatch"

# Repair action codes.
ACTION_MARK_KEY_DELETED = "mark_key_deleted"
ACTION_REPOINT_CURRENT = "repoint_current_version"
ACTION_BACKFILL_GAP = "backfill_inventory_gap"
ACTION_PURGE_VERSION = "purge_permanently_deleted_version"
ACTION_FIX_DEDUP_IDENTITY = "fix_dedup_identity"
ACTION_REBUILD_VERIFY = "rebuild_index_and_verify"


class ReconcilerError(ValueError):
    """Base class for input / reconciliation errors."""


@dataclass
class ManifestRecord:
    """One row of a bucket inventory manifest.

    A single daily inventory can contain several rows for the same key because
    versioning keeps every version (and delete marker) as a separate row.
    """

    key: str
    version_id: str
    etag: Optional[str] = None
    is_delete_marker: bool = False
    is_latest: Optional[bool] = None
    inventory_time: Optional[datetime] = None
    bucket: Optional[str] = None
    source: Optional[str] = None
    row_index: Optional[int] = None


@dataclass
class ObjectEvent:
    """One object-storage event (e.g. an S3 event notification)."""

    event_time: Optional[datetime]
    event_name: str
    key: str
    version_id: Optional[str] = None
    etag: Optional[str] = None
    operation: Optional[str] = None
    event_id: Optional[str] = None
    source: Optional[str] = None
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Observation:
    """One inventory observation of a particular ``(key, version_id)``."""

    inventory_time: Optional[datetime]
    etag: Optional[str]
    is_delete_marker: bool
    is_latest: Optional[bool]
    source: Optional[str] = None


@dataclass
class VersionInfo:
    """Aggregated lifecycle information for one version of a key."""

    key: str
    version_id: str
    kind: str = KIND_UNKNOWN
    bucket: Optional[str] = None
    etag: Optional[str] = None
    created_at: Optional[datetime] = None
    first_seen_at: Optional[datetime] = None
    last_seen_at: Optional[datetime] = None
    removed_at: Optional[datetime] = None
    latest_is_latest: Optional[bool] = None
    observations: List[Observation] = field(default_factory=list)
    manifest_row_count: int = 0
    exact_duplicate_copies: int = 1
    event_count: int = 0
    sources: List[str] = field(default_factory=list)

    @property
    def born_at(self) -> Optional[datetime]:
        """Best-known time at which this version came into existence."""
        return self.created_at or self.first_seen_at or self.last_seen_at


@dataclass
class VisibleObject:
    """A key whose effective current version at ``as_of`` is a real object."""

    key: str
    version_id: str
    etag: Optional[str]
    creation_time: Optional[str]
    inventory_time: Optional[str]
    sources: List[str]
    manifest_covered: bool
    manifest_lagged: bool
    bucket: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "version_id": self.version_id,
            "etag": self.etag,
            "creation_time": self.creation_time,
            "inventory_time": self.inventory_time,
            "sources": self.sources,
            "manifest_covered": self.manifest_covered,
            "manifest_lagged": self.manifest_lagged,
            "bucket": self.bucket,
        }


@dataclass
class StaleEntry:
    """A manifest row/version that must not be used as the current object."""

    key: str
    version_id: str
    reason: str
    detail: str
    etag: Optional[str]
    inventory_time: Optional[str]
    is_delete_marker: bool
    record_count: int
    suggested_action: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "version_id": self.version_id,
            "reason": self.reason,
            "detail": self.detail,
            "etag": self.etag,
            "inventory_time": self.inventory_time,
            "is_delete_marker": self.is_delete_marker,
            "record_count": self.record_count,
            "suggested_action": self.suggested_action,
        }


@dataclass
class MissingObject:
    """A visible object that the latest inventory does not represent correctly."""

    key: str
    version_id: str
    etag: Optional[str]
    reason: str
    detail: str
    event_time: Optional[str]
    latest_manifest_time: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "version_id": self.version_id,
            "etag": self.etag,
            "reason": self.reason,
            "detail": self.detail,
            "event_time": self.event_time,
            "latest_manifest_time": self.latest_manifest_time,
        }


@dataclass
class DuplicateGroup:
    """A group of exact duplicate raw manifest rows."""

    key: str
    version_id: str
    copies: int
    inventory_time: Optional[str]
    source: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "version_id": self.version_id,
            "copies": self.copies,
            "inventory_time": self.inventory_time,
            "source": self.source,
        }


@dataclass
class RepairAction:
    """One ordered remediation step."""

    order: int
    code: str
    priority: int
    target_key: Optional[str]
    title: str
    detail: str
    related_versions: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "order": self.order,
            "code": self.code,
            "priority": self.priority,
            "target_key": self.target_key,
            "title": self.title,
            "detail": self.detail,
            "related_versions": list(self.related_versions),
        }


@dataclass
class NaiveError:
    """A misclassification produced by the old key-only dedup logic."""

    key: str
    naive_version_id: Optional[str]
    naive_is_delete_marker: bool
    truth_visible: bool
    truth_version_id: Optional[str]
    error: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "naive_version_id": self.naive_version_id,
            "naive_is_delete_marker": self.naive_is_delete_marker,
            "truth_visible": self.truth_visible,
            "truth_version_id": self.truth_version_id,
            "error": self.error,
        }


@dataclass
class ReconciliationReport:
    """Full result of one reconciliation run."""

    as_of: datetime
    generated_at: datetime
    stats: Dict[str, Any]
    visible_objects: List[VisibleObject]
    stale_entries: List[StaleEntry]
    missing_objects: List[MissingObject]
    repair_plan: List[RepairAction]
    duplicates: List[DuplicateGroup]
    naive_errors: List[NaiveError]
    warnings: List[str]
    hidden_keys: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "as_of": self._iso(self.as_of),
            "generated_at": self._iso(self.generated_at),
            "stats": dict(self.stats),
            "visible_objects": [item.to_dict() for item in self.visible_objects],
            "stale_entries": [item.to_dict() for item in self.stale_entries],
            "missing_objects": [item.to_dict() for item in self.missing_objects],
            "repair_plan": [item.to_dict() for item in self.repair_plan],
            "duplicates": [item.to_dict() for item in self.duplicates],
            "naive_dedup_errors": [item.to_dict() for item in self.naive_errors],
            "hidden_keys": list(self.hidden_keys),
            "warnings": list(self.warnings),
        }

    def to_json(self, indent: Optional[int] = 2) -> str:
        import json

        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent, sort_keys=False)

    @staticmethod
    def _iso(value: Optional[datetime]) -> Optional[str]:
        from .timeutil import format_time

        return format_time(value)
