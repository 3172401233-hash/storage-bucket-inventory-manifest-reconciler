"""Load inventory manifests and object events from local files or dicts.

The loader is intentionally offline: it only reads files on disk (or in-memory
objects).  It never contacts a bucket or any cloud service.

Supported shapes:

* ``.json``   - a list of records, or an object with a ``records``/``objects``
                /``entries``/``events``/``manifest`` list field.
* ``.jsonl``  - one JSON object per line (``.ndjson`` also works).
* ``.csv``    - header row, parsed with :mod:`csv`.
* ``.gz``     - gzip-compressed variants of any of the above
                (e.g. ``inventory.csv.gz`` as produced by S3 Inventory).

Column/key names are matched case-insensitively against common S3 Inventory
and event-notification spellings.
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import os
from typing import Any, Dict, Iterable, List, Optional, Sequence

from .models import ManifestRecord, ObjectEvent, ReconcilerError
from .timeutil import parse_time


KEY_ALIASES = ("key", "object_key", "objectkey", "object", "objectname", "name")
VERSION_ALIASES = (
    "version_id",
    "versionid",
    "version",
    "versionnumber",
    "version_no",
)
ETAG_ALIASES = ("etag", "e_tag", "etagvalue", "entitytag")
DELETE_MARKER_ALIASES = (
    "is_delete_marker",
    "isdeletemarker",
    "delete_marker",
    "deletemarker",
    "delete_marker_flag",
    "ismarker",
)
LATEST_ALIASES = ("is_latest", "islatest", "latest", "iscurrent", "is_current")
INVENTORY_TIME_ALIASES = (
    "inventory_time",
    "inventory_timestamp",
    "inventorytime",
    "inventory_date",
    "inventorydate",
    "snapshot_time",
    "snapshot_at",
    "snapshotdate",
    "generated_at",
    "report_time",
    "inventory_datetime",
)
BUCKET_ALIASES = ("bucket", "bucket_name", "bucketname")
EVENT_TIME_ALIASES = (
    "event_time",
    "eventtime",
    "timestamp",
    "time",
    "event_timestamp",
    "occurred_at",
    "event_date",
)
EVENT_NAME_ALIASES = (
    "event_name",
    "eventname",
    "event_type",
    "eventtype",
    "type",
    "name",
    "event",
)
OPERATION_ALIASES = ("operation", "op", "action", "change_type")
EVENT_ID_ALIASES = ("event_id", "eventid", "id", "notification_id", "record_id")


def _normalise_name(name: Any) -> str:
    return "".join(ch for ch in str(name).lower() if ch not in " -_")


def _pick(row: Dict[str, Any], aliases: Sequence[str]) -> Any:
    """Return the first value found under any alias (case/separator tolerant)."""
    if not isinstance(row, dict):
        return None
    lowered = {_normalise_name(k): v for k, v in row.items()}
    for alias in aliases:
        normalised = _normalise_name(alias)
        if normalised in lowered and lowered[normalised] not in (None, ""):
            return lowered[normalised]
    return None


def parse_bool(value: Any, default: bool = False) -> bool:
    """Parse common boolean encodings (``true``/``1``/``yes``/``TRUE``)."""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in ("true", "1", "yes", "y", "t", "is", "delete", "marker"):
        return True
    if text in ("false", "0", "no", "n", "f", ""):
        return False
    return default


def _as_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def manifest_record_from_dict(
    row: Dict[str, Any], source: Optional[str] = None, row_index: Optional[int] = None
) -> ManifestRecord:
    key = _as_text(_pick(row, KEY_ALIASES))
    version_id = _as_text(_pick(row, VERSION_ALIASES))
    if not key:
        raise ReconcilerError(
            "manifest row %s is missing object key: %r" % (row_index, row)
        )
    if not version_id:
        raise ReconcilerError(
            "manifest row %s for key %r is missing version id" % (row_index, key)
        )
    inventory_raw = _pick(row, INVENTORY_TIME_ALIASES)
    try:
        inventory_time = parse_time(inventory_raw, "inventory_time")
    except ValueError as exc:
        raise ReconcilerError("manifest row %s: %s" % (row_index, exc)) from exc
    latest_raw = _pick(row, LATEST_ALIASES)
    is_latest = None if latest_raw is None else parse_bool(latest_raw)
    return ManifestRecord(
        key=key,
        version_id=version_id,
        etag=_as_text(_pick(row, ETAG_ALIASES)),
        is_delete_marker=parse_bool(_pick(row, DELETE_MARKER_ALIASES), default=False),
        is_latest=is_latest,
        inventory_time=inventory_time,
        bucket=_as_text(_pick(row, BUCKET_ALIASES)),
        source=source,
        row_index=row_index,
    )


def event_from_dict(
    row: Dict[str, Any], source: Optional[str] = None, row_index: Optional[int] = None
) -> ObjectEvent:
    key = _as_text(_pick(row, KEY_ALIASES))
    if not key:
        raise ReconcilerError("event row %s is missing object key: %r" % (row_index, row))
    event_name = _as_text(_pick(row, EVENT_NAME_ALIASES)) or "unknown"
    time_raw = _pick(row, EVENT_TIME_ALIASES)
    try:
        event_time = parse_time(time_raw, "event_time")
    except ValueError as exc:
        raise ReconcilerError("event row %s: %s" % (row_index, exc)) from exc
    operation_raw = _as_text(_pick(row, OPERATION_ALIASES))
    return ObjectEvent(
        event_time=event_time,
        event_name=event_name,
        key=key,
        version_id=_as_text(_pick(row, VERSION_ALIASES)),
        etag=_as_text(_pick(row, ETAG_ALIASES)),
        operation=operation_raw,
        event_id=_as_text(_pick(row, EVENT_ID_ALIASES)),
        source=source,
        raw=dict(row),
    )


def _open_text(path: str) -> io.TextIOBase:
    if str(path).endswith(".gz"):
        return io.TextIOWrapper(gzip.open(path, "rb"), encoding="utf-8")
    return open(path, "r", encoding="utf-8")


def _read_rows(path: str) -> List[Dict[str, Any]]:
    """Read a JSON / JSONL / CSV file (optionally gzipped) into dicts."""
    if not os.path.exists(path):
        raise ReconcilerError("input file does not exist: %s" % path)
    lower = path.lower()
    compressed = lower.endswith(".gz")
    bare = lower[:-3] if compressed else lower

    if bare.endswith(".csv"):
        with _open_text(path) as handle:
            reader = csv.DictReader(handle)
            return [dict(row) for row in reader if any((v or "").strip() for v in row.values())]

    text: str
    with _open_text(path) as handle:
        text = handle.read()

    if bare.endswith((".jsonl", ".ndjson")):
        rows: List[Dict[str, Any]] = []
        for line_number, line in enumerate(text.splitlines(), start=1):
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ReconcilerError(
                    "%s line %d is not valid JSON: %s" % (path, line_number, exc)
                ) from exc
            if not isinstance(parsed, dict):
                raise ReconcilerError(
                    "%s line %d is not a JSON object" % (path, line_number)
                )
            rows.append(parsed)
        return rows

    if bare.endswith(".json"):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ReconcilerError("%s is not valid JSON: %s" % (path, exc)) from exc
        return _extract_record_list(payload, path)

    # Unknown extension: try JSONL, then JSON, then CSV.
    stripped = text.strip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            return _extract_record_list(json.loads(stripped), path)
        except ReconcilerError:
            raise
        except json.JSONDecodeError:
            pass
    try:
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    except json.JSONDecodeError:
        pass
    raise ReconcilerError(
        "unsupported manifest/event format for %s (use .json, .jsonl or .csv)" % path
    )


_LIST_KEYS = ("records", "objects", "entries", "items", "rows", "events", "manifest", "data")


def _extract_record_list(payload: Any, path: str) -> List[Dict[str, Any]]:
    if isinstance(payload, list):
        if not all(isinstance(item, dict) for item in payload):
            raise ReconcilerError("%s contains a non-object record" % path)
        return list(payload)
    if isinstance(payload, dict):
        for key in _LIST_KEYS:
            value = payload.get(key)
            if isinstance(value, list):
                if not all(isinstance(item, dict) for item in value):
                    raise ReconcilerError("%s.%s contains a non-object record" % (path, key))
                return list(value)
        raise ReconcilerError(
            "%s is a JSON object but no record list was found under keys %s"
            % (path, ", ".join(_LIST_KEYS))
        )
    raise ReconcilerError("%s has an unsupported top-level JSON type" % path)


def load_manifest(paths: Any) -> List[ManifestRecord]:
    """Load one or more manifest files and normalise their rows."""
    path_list = _as_path_list(paths)
    records: List[ManifestRecord] = []
    for path in path_list:
        for index, row in enumerate(_read_rows(path), start=1):
            records.append(manifest_record_from_dict(row, source=path, row_index=index))
    return records


def load_events(paths: Any) -> List[ObjectEvent]:
    """Load one or more event files and normalise their rows."""
    path_list = _as_path_list(paths)
    events: List[ObjectEvent] = []
    for path in path_list:
        for index, row in enumerate(_read_rows(path), start=1):
            events.append(event_from_dict(row, source=path, row_index=index))
    return events


def _as_path_list(paths: Any) -> List[str]:
    if paths is None:
        return []
    if isinstance(paths, (str, os.PathLike)):
        return [os.fspath(paths)]
    return [os.fspath(path) for path in paths]


def records_from_dicts(rows: Iterable[Dict[str, Any]]) -> List[ManifestRecord]:
    """Normalise in-memory manifest dicts (convenience API for tests)."""
    return [
        manifest_record_from_dict(row, source=row.get("source"), row_index=index)
        for index, row in enumerate(rows, start=1)
    ]


def events_from_dicts(rows: Iterable[Dict[str, Any]]) -> List[ObjectEvent]:
    """Normalise in-memory event dicts (convenience API for tests)."""
    return [
        event_from_dict(row, source=row.get("source"), row_index=index)
        for index, row in enumerate(rows, start=1)
    ]


def iter_manifest_dicts(path: str) -> Iterable[Dict[str, Any]]:
    """Yield raw manifest dicts (useful for custom ingestion)."""
    return _read_rows(path)
