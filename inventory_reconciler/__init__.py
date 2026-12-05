"""Version-aware bucket inventory manifest reconciler (offline, stdlib only).

Public entry points:

>>> from inventory_reconciler import reconcile_dicts
>>> report = reconcile_dicts(
...     [{"key": "k", "version": "v1", "etag": "e1", "inventory_time": "2026-12-01"}],
...     [{"event_name": "ObjectRemoved:DeleteMarkerCreated", "key": "k",
...       "version_id": "dm1", "event_time": "2026-12-02"}],
...     as_of="2026-12-02T12:00:00Z",
... )
>>> report.stats["keys_visible"]
0
"""

from .loaders import load_events, load_manifest
from .models import (
    DuplicateGroup,
    ManifestRecord,
    MissingObject,
    ObjectEvent,
    ReconciliationReport,
    RepairAction,
    StaleEntry,
    VisibleObject,
)
from .reconciler import reconcile, reconcile_dicts

__version__ = "1.0.0"

__all__ = [
    "reconcile",
    "reconcile_dicts",
    "load_manifest",
    "load_events",
    "ManifestRecord",
    "ObjectEvent",
    "ReconciliationReport",
    "VisibleObject",
    "StaleEntry",
    "MissingObject",
    "RepairAction",
    "DuplicateGroup",
    "__version__",
]
