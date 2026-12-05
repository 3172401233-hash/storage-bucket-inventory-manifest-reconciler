"""Unit tests for the version-aware inventory reconciler.

Run with the project's Python 3.8 (or any 3.8+ interpreter):

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from inventory_reconciler import reconcile_dicts  # noqa: E402
from inventory_reconciler.models import (  # noqa: E402
    MISSING_ABSENT_FROM_MANIFEST,
    MISSING_INVENTORY_LAG,
    STALE_DELETE_MARKER_CURRENT,
    STALE_PERMANENTLY_DELETED,
    STALE_SUPERSEDED,
    STALE_SUPERSEDED_BY_MARKER,
    ACTION_MARK_KEY_DELETED,
    ACTION_REPOINT_CURRENT,
    ACTION_PURGE_VERSION,
    ACTION_BACKFILL_GAP,
    ACTION_FIX_DEDUP_IDENTITY,
    ACTION_REBUILD_VERIFY,
)


def manifest_row(key, version, inventory_time="2026-12-01T02:00:00Z", **extra):
    row = {
        "key": key,
        "version_id": version,
        "etag": "etag-" + version,
        "is_delete_marker": False,
        "is_latest": False,
        "inventory_time": inventory_time,
        "bucket": "test-bucket",
    }
    row.update(extra)
    return row


def event(event_name, key, version_id=None, event_time=None, **extra):
    row = {"event_name": event_name, "key": key}
    if version_id is not None:
        row["version_id"] = version_id
    if event_time is not None:
        row["event_time"] = event_time
    row.update(extra)
    return row


def by_key(items):
    return {item.key: item for item in items}


def stale_map(report):
    return {(entry.key, entry.version_id): entry for entry in report.stale_entries}


class TestVersionHandling(unittest.TestCase):
    """Same key with multiple versions across days must resolve the newest."""

    def test_cross_day_versions_pick_latest_object(self):
        manifest = [
            manifest_row("k", "v1", "2026-12-01T02:00:00Z", is_latest=True),
            manifest_row("k", "v1", "2026-12-02T02:00:00Z", is_latest=False),
            manifest_row("k", "v2", "2026-12-02T02:00:00Z", is_latest=True, etag="etag-v2"),
            manifest_row("k", "v2", "2026-12-03T02:00:00Z", is_latest=True, etag="etag-v2"),
        ]
        report = reconcile_dicts(manifest, as_of="2026-12-03T12:00:00Z")

        self.assertEqual(report.stats["keys_visible"], 1)
        visible = by_key(report.visible_objects)
        self.assertEqual(visible["k"].version_id, "v2")
        self.assertEqual(visible["k"].etag, "etag-v2")
        self.assertTrue(visible["k"].manifest_covered)

        stale = stale_map(report)
        self.assertIn(("k", "v1"), stale)
        self.assertEqual(stale[("k", "v1")].reason, STALE_SUPERSEDED)
        self.assertNotIn(("k", "v2"), stale)

        naive_error = next(e for e in report.naive_errors if e.key == "k")
        self.assertEqual(naive_error.naive_version_id, "v1")
        self.assertEqual(naive_error.error, "stale_version_chosen")

    def test_result_is_independent_of_row_order(self):
        base = [
            manifest_row("k", "v1", "2026-12-01T02:00:00Z", is_latest=True),
            manifest_row("k", "v2", "2026-12-02T02:00:00Z", is_latest=True, etag="e2"),
        ]
        forward = reconcile_dicts(base, as_of="2026-12-03T00:00:00Z")
        backward = reconcile_dicts(list(reversed(base)), as_of="2026-12-03T00:00:00Z")

        self.assertEqual(
            forward.visible_objects[0].version_id,
            backward.visible_objects[0].version_id,
            "v2",
        )
        self.assertEqual(
            sorted((e.key, e.version_id, e.reason) for e in forward.stale_entries),
            sorted((e.key, e.version_id, e.reason) for e in backward.stale_entries),
        )

    def test_timezone_offsets_are_normalised_to_utc(self):
        # 10:00 +08:00 == 02:00 UTC; the new version is created at 11:00 +08.
        manifest = [
            manifest_row("k", "v1", "2026-12-01T10:00:00+08:00", is_latest=True),
        ]
        events = [
            event("ObjectCreated:Put", "k", "v2", "2026-12-01T11:00:00+08:00", etag="e2"),
        ]
        report = reconcile_dicts(manifest, events, as_of="2026-12-01T12:00:00+08:00")
        self.assertEqual(report.visible_objects[0].version_id, "v2")
        self.assertEqual(report.visible_objects[0].creation_time, "2026-12-01T03:00:00Z")


class TestDeleteMarker(unittest.TestCase):
    """A current delete marker hides the key instead of being served as object."""

    def test_delete_marker_current_hides_key_and_flags_rows(self):
        manifest = [
            manifest_row("k", "v1", "2026-12-01T02:00:00Z", is_latest=False, etag="e1"),
            manifest_row(
                "k", "dm1", "2026-12-01T02:00:00Z",
                is_delete_marker=True, is_latest=True, etag=None,
            ),
        ]
        report = reconcile_dicts(manifest, as_of="2026-12-01T12:00:00Z")

        self.assertEqual(report.visible_objects, [])
        self.assertEqual(report.stats["keys_hidden_by_delete_marker"], 1)
        hidden = report.hidden_keys[0]
        self.assertEqual(hidden["key"], "k")
        self.assertEqual(hidden["current_version_id"], "dm1")

        stale = stale_map(report)
        self.assertEqual(stale[("k", "dm1")].reason, STALE_DELETE_MARKER_CURRENT)
        self.assertTrue(stale[("k", "dm1")].is_delete_marker)
        self.assertEqual(stale[("k", "v1")].reason, STALE_SUPERSEDED_BY_MARKER)

        # The old key-only dedup keeps the first row (the object v1) and
        # would report a deleted key as a live object.
        naive_error = report.naive_errors[0]
        self.assertEqual(naive_error.error, "deleted_key_reported_as_object")
        self.assertFalse(naive_error.truth_visible)
        self.assertEqual(naive_error.truth_version_id, "dm1")

        first_action = report.repair_plan[0]
        self.assertEqual(first_action.code, ACTION_MARK_KEY_DELETED)
        self.assertEqual(first_action.target_key, "k")
        self.assertEqual(first_action.priority, 0)

    def test_naive_picking_marker_row_is_also_caught(self):
        manifest = [
            manifest_row(
                "k", "dm1", "2026-12-01T02:00:00Z",
                is_delete_marker=True, is_latest=True, etag=None,
            ),
            manifest_row("k", "v1", "2026-12-01T02:00:00Z", is_latest=False),
        ]
        report = reconcile_dicts(manifest, as_of="2026-12-01T12:00:00Z")
        naive_error = report.naive_errors[0]
        self.assertEqual(naive_error.naive_version_id, "dm1")
        self.assertTrue(naive_error.naive_is_delete_marker)
        self.assertEqual(naive_error.error, "delete_marker_row_selected_as_object")

    def test_delete_marker_created_by_event_after_snapshot(self):
        # The 12-03 inventory still shows the object; the marker arrives via
        # a 12-04 event, so the reconciled truth must hide the key.
        manifest = [
            manifest_row("docs", "v-d1", "2026-12-03T02:00:00Z", is_latest=True),
        ]
        events = [
            event(
                "ObjectRemoved:DeleteMarkerCreated", "docs", "dm-d2",
                "2026-12-04T03:00:00Z",
            ),
        ]
        report = reconcile_dicts(manifest, events, as_of="2026-12-05T08:00:00Z")
        self.assertEqual(report.visible_objects, [])
        self.assertEqual(report.hidden_keys[0]["current_version_id"], "dm-d2")
        stale = stale_map(report)
        self.assertEqual(stale[("docs", "v-d1")].reason, STALE_SUPERSEDED_BY_MARKER)
        self.assertIn(ACTION_MARK_KEY_DELETED, [a.code for a in report.repair_plan])

    def test_point_in_time_as_of_before_marker(self):
        manifest = [manifest_row("k", "v1", "2026-12-01T02:00:00Z", is_latest=True)]
        events = [
            event("ObjectRemoved:DeleteMarkerCreated", "k", "dm1", "2026-12-05T00:00:00Z"),
        ]
        report = reconcile_dicts(manifest, events, as_of="2026-12-02T00:00:00Z")
        self.assertEqual(len(report.visible_objects), 1)
        self.assertEqual(report.visible_objects[0].version_id, "v1")
        self.assertEqual(report.hidden_keys, [])

    def test_new_object_after_marker_becomes_visible(self):
        # v1 -> delete marker dm1 -> new object v2: the newest object wins
        # and the marker row is stale (is_delete_marker=True).
        manifest = [
            manifest_row("k", "v1", "2026-12-01T02:00:00Z", is_latest=True),
            manifest_row("k", "dm1", "2026-12-02T02:00:00Z",
                         is_delete_marker=True, is_latest=True, etag=None),
        ]
        events = [
            event("ObjectRemoved:DeleteMarkerCreated", "k", "dm1", "2026-12-02T01:00:00Z"),
            event("ObjectCreated:Put", "k", "v2", "2026-12-03T01:00:00Z", etag="etag-v2"),
        ]
        report = reconcile_dicts(manifest, events, as_of="2026-12-04T00:00:00Z")
        self.assertEqual(report.visible_objects[0].version_id, "v2")
        self.assertEqual(report.hidden_keys, [])
        stale = stale_map(report)
        self.assertEqual(stale[("k", "dm1")].reason, STALE_SUPERSEDED)
        self.assertTrue(stale[("k", "dm1")].is_delete_marker)
        self.assertEqual(stale[("k", "v1")].reason, STALE_SUPERSEDED)


class TestDelayedManifest(unittest.TestCase):
    """A stale/delayed inventory must be projected forward with events."""

    def test_new_version_after_last_inventory_is_reconciled(self):
        manifest = [
            manifest_row("logs/app.log", "v-l1", "2026-12-01T02:00:00Z", is_latest=True),
        ]
        events = [
            event("ObjectCreated:Put", "logs/app.log", "v-l2", "2026-12-04T01:10:00Z", etag="etag-l2"),
        ]
        report = reconcile_dicts(manifest, events, as_of="2026-12-05T08:00:00Z")

        visible = by_key(report.visible_objects)["logs/app.log"]
        self.assertEqual(visible.version_id, "v-l2")
        self.assertFalse(visible.manifest_covered)
        self.assertTrue(visible.manifest_lagged)
        self.assertEqual(visible.sources, ["events"])

        self.assertEqual(len(report.missing_objects), 1)
        missing = report.missing_objects[0]
        self.assertEqual(missing.version_id, "v-l2")
        self.assertEqual(missing.reason, MISSING_INVENTORY_LAG)
        self.assertEqual(missing.latest_manifest_time, "2026-12-01T02:00:00Z")

        stale = stale_map(report)
        self.assertEqual(stale[("logs/app.log", "v-l1")].reason, STALE_SUPERSEDED)

        backfill = [a for a in report.repair_plan if a.code == ACTION_BACKFILL_GAP]
        self.assertEqual(len(backfill), 1)
        self.assertEqual(backfill[0].target_key, "logs/app.log")
        self.assertIn("v-l2", backfill[0].related_versions)

    def test_key_absent_from_manifest_is_missing(self):
        events = [
            event("ObjectCreated:Put", "brand/new.txt", "v-n1", "2026-12-05T06:00:00Z", etag="etag-n1"),
        ]
        report = reconcile_dicts([], events, as_of="2026-12-05T08:00:00Z")
        self.assertEqual(report.stats["manifest_keys"], 0)
        self.assertEqual(report.visible_objects[0].key, "brand/new.txt")
        missing = report.missing_objects[0]
        self.assertEqual(missing.reason, MISSING_ABSENT_FROM_MANIFEST)
        self.assertIsNone(missing.latest_manifest_time)

    def test_default_as_of_uses_latest_input_time(self):
        manifest = [manifest_row("k", "v1", "2026-12-01T02:00:00Z", is_latest=True)]
        events = [
            event("ObjectCreated:Put", "k", "v2", "2026-12-04T01:10:00Z", etag="e2"),
        ]
        report = reconcile_dicts(manifest, events)  # no explicit as_of
        self.assertEqual(report.as_of.strftime("%Y-%m-%dT%H:%M:%SZ"), "2026-12-04T01:10:00Z")
        self.assertEqual(report.visible_objects[0].version_id, "v2")

    def test_date_only_inventory_time(self):
        manifest = [manifest_row("k", "v1", "2026-12-01", is_latest=True)]
        report = reconcile_dicts(manifest, as_of="2026-12-02")
        self.assertEqual(report.visible_objects[0].version_id, "v1")
        self.assertEqual(report.visible_objects[0].inventory_time, "2026-12-01T00:00:00Z")


class TestDuplicateAndCrossDay(unittest.TestCase):
    def test_exact_duplicate_rows_collapsed_but_daily_repeats_kept(self):
        row = manifest_row("dup/demo.bin", "v-dup1", "2026-12-01T02:00:00Z", is_latest=True)
        manifest = [
            row,
            dict(row),  # exact redelivery / duplicated row in the same file
            manifest_row("dup/demo.bin", "v-dup1", "2026-12-02T02:00:00Z", is_latest=True),
            manifest_row("dup/demo.bin", "v-dup1", "2026-12-03T02:00:00Z", is_latest=True),
        ]
        report = reconcile_dicts(manifest, as_of="2026-12-03T12:00:00Z")

        self.assertEqual(report.stats["manifest_rows_raw"], 4)
        self.assertEqual(report.stats["manifest_unique_rows"], 3)
        self.assertEqual(report.stats["exact_duplicate_rows_extra"], 1)
        self.assertEqual(report.stats["duplicate_record_groups"], 1)
        self.assertEqual(report.duplicates[0].copies, 2)
        # The version is still resolved once and is visible.
        self.assertEqual(report.stats["keys_visible"], 1)
        self.assertEqual(report.visible_objects[0].version_id, "v-dup1")
        self.assertEqual(report.stale_entries, [])
        self.assertTrue(
            any(a.code == ACTION_FIX_DEDUP_IDENTITY for a in report.repair_plan)
        )

    def test_redelivered_events_are_idempotent(self):
        events = [
            event("ObjectCreated:Put", "k", "v2", "2026-12-04T01:10:00Z",
                  event_id="evt-1", etag="e2"),
            event("ObjectCreated:Put", "k", "v2", "2026-12-04T01:10:00Z",
                  event_id="evt-1", etag="e2"),
        ]
        manifest = [manifest_row("k", "v1", "2026-12-01T02:00:00Z", is_latest=True)]
        report = reconcile_dicts(manifest, events, as_of="2026-12-05T00:00:00Z")
        self.assertEqual(report.stats["event_rows_raw"], 2)
        self.assertEqual(report.stats["events_unique"], 1)
        self.assertEqual(report.stats["duplicate_events_extra"], 1)
        self.assertEqual(report.visible_objects[0].version_id, "v2")

    def test_marker_deleted_restores_previous_object(self):
        # Cross-day reversal: marker dm1 is later permanently deleted, so the
        # older object v1 becomes current again.
        manifest = [
            manifest_row("tmp/scratch.log", "v-t1", "2026-12-01T02:00:00Z", is_latest=True),
            manifest_row("tmp/scratch.log", "v-t1", "2026-12-02T02:00:00Z", is_latest=False),
            manifest_row("tmp/scratch.log", "dm-t1", "2026-12-02T02:00:00Z",
                         is_delete_marker=True, is_latest=True, etag=None),
            manifest_row("tmp/scratch.log", "v-t1", "2026-12-03T02:00:00Z", is_latest=False),
            manifest_row("tmp/scratch.log", "dm-t1", "2026-12-03T02:00:00Z",
                         is_delete_marker=True, is_latest=True, etag=None),
        ]
        events = [
            event("ObjectRemoved:DeleteMarkerCreated", "tmp/scratch.log", "dm-t1",
                  "2026-12-02T01:00:00Z"),
            event("ObjectRemoved:Delete", "tmp/scratch.log", "dm-t1",
                  "2026-12-05T07:00:00Z"),
        ]
        report = reconcile_dicts(manifest, events, as_of="2026-12-05T08:00:00Z")

        visible = by_key(report.visible_objects)["tmp/scratch.log"]
        self.assertEqual(visible.version_id, "v-t1")
        self.assertEqual(report.hidden_keys, [])

        stale = stale_map(report)
        self.assertEqual(stale[("tmp/scratch.log", "dm-t1")].reason, STALE_PERMANENTLY_DELETED)
        self.assertNotIn(("tmp/scratch.log", "v-t1"), stale)

        codes = [a.code for a in report.repair_plan]
        self.assertIn(ACTION_REPOINT_CURRENT, codes)
        self.assertIn(ACTION_PURGE_VERSION, codes)
        self.assertNotIn(ACTION_MARK_KEY_DELETED, codes)

        repoint = next(a for a in report.repair_plan if a.code == ACTION_REPOINT_CURRENT)
        self.assertEqual(repoint.target_key, "tmp/scratch.log")
        self.assertIn("dm-t1", repoint.related_versions)
        self.assertIn("v-t1", repoint.related_versions)

        # Before the marker removal the key was still hidden.
        earlier = reconcile_dicts(manifest, events, as_of="2026-12-04T00:00:00Z")
        self.assertEqual(earlier.visible_objects, [])
        self.assertEqual(earlier.hidden_keys[0]["current_version_id"], "dm-t1")


class TestRepairPlanAndReport(unittest.TestCase):
    def _full_scenario(self):
        manifest = [
            manifest_row("photos/a.jpg", "v1", "2026-12-01T02:00:00Z", is_latest=True),
            manifest_row("photos/a.jpg", "v2", "2026-12-02T02:00:00Z", is_latest=True, etag="e2"),
            manifest_row("docs/readme", "v-d1", "2026-12-03T02:00:00Z", is_latest=True),
            manifest_row("dup/bin", "v-d", "2026-12-01T02:00:00Z", is_latest=True),
            manifest_row("dup/bin", "v-d", "2026-12-01T02:00:00Z", is_latest=True),
        ]
        events = [
            event("ObjectRemoved:DeleteMarkerCreated", "docs/readme", "dm-d", "2026-12-04T03:00:00Z"),
            event("ObjectCreated:Put", "new/key", "v-n", "2026-12-05T06:00:00Z", etag="en"),
        ]
        return reconcile_dicts(manifest, events, as_of="2026-12-05T08:00:00Z")

    def test_plan_orders_steps_and_is_deterministic(self):
        report = self._full_scenario()
        plan = report.repair_plan
        self.assertEqual([action.order for action in plan], list(range(1, len(plan) + 1)))
        priorities = [action.priority for action in plan]
        self.assertEqual(priorities, sorted(priorities))
        self.assertEqual(plan[-1].code, ACTION_REBUILD_VERIFY)

        again = self._full_scenario()
        self.assertEqual(
            [(a.order, a.code, a.target_key) for a in plan],
            [(a.order, a.code, a.target_key) for a in again.repair_plan],
        )

    def test_report_is_json_serializable(self):
        report = self._full_scenario()
        text = report.to_json(indent=2)
        payload = json.loads(text)
        for section in (
            "stats", "visible_objects", "stale_entries", "missing_objects",
            "repair_plan", "duplicates", "naive_dedup_errors", "warnings",
        ):
            self.assertIn(section, payload)
        self.assertEqual(payload["stats"]["keys_visible"], 3)  # photos v2, dup v-d, new/key
        self.assertEqual(payload["stats"]["keys_hidden_by_delete_marker"], 1)

    def test_invalid_manifest_row_raises(self):
        with self.assertRaises(Exception):
            reconcile_dicts([{"key": "k"}], as_of="2026-12-01")
        with self.assertRaises(Exception):
            reconcile_dicts([{"version_id": "v1"}], as_of="2026-12-01")

    def test_empty_inputs_still_produce_report(self):
        report = reconcile_dicts([], [], as_of="2026-12-05T00:00:00Z")
        self.assertEqual(report.visible_objects, [])
        self.assertEqual(report.stale_entries, [])
        self.assertEqual(len(report.repair_plan), 1)
        self.assertEqual(report.repair_plan[0].code, ACTION_REBUILD_VERIFY)
        json.loads(report.to_json())


if __name__ == "__main__":
    unittest.main(verbosity=2)
