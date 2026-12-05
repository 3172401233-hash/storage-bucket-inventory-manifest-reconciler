"""Loader format tests and CLI end-to-end tests (stdlib unittest only)."""

from __future__ import annotations

import csv
import gzip
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from inventory_reconciler.loaders import load_events, load_manifest  # noqa: E402
from inventory_reconciler.cli import main as cli_main  # noqa: E402


class TestLoaders(unittest.TestCase):
    def test_csv_with_s3_style_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "inventory.csv")
            with open(path, "w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(
                    handle,
                    fieldnames=[
                        "Bucket", "Key", "VersionId", "ETag",
                        "IsDeleteMarker", "IsLatest", "InventoryTimestamp",
                    ],
                )
                writer.writeheader()
                writer.writerow({
                    "Bucket": "b", "Key": "k-csv", "VersionId": "v1",
                    "ETag": "e1", "IsDeleteMarker": "FALSE",
                    "IsLatest": "TRUE", "InventoryTimestamp": "2026-12-01T02:00:00Z",
                })
                writer.writerow({
                    "Bucket": "b", "Key": "k-csv", "VersionId": "dm1",
                    "ETag": "", "IsDeleteMarker": "TRUE",
                    "IsLatest": "TRUE", "InventoryTimestamp": "2026-12-02T02:00:00Z",
                })
            records = load_manifest(path)
            self.assertEqual(len(records), 2)
            self.assertEqual(records[0].key, "k-csv")
            self.assertEqual(records[0].version_id, "v1")
            self.assertEqual(records[0].etag, "e1")
            self.assertFalse(records[0].is_delete_marker)
            self.assertTrue(records[0].is_latest)
            self.assertEqual(records[0].inventory_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                             "2026-12-01T02:00:00Z")
            self.assertTrue(records[1].is_delete_marker)
            self.assertIsNone(records[1].etag)

    def test_gzipped_csv_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "inventory.csv.gz")
            with gzip.open(path, "wt", encoding="utf-8", newline="") as handle:
                handle.write("key,version_id,etag,delete_marker,inventory_time\n")
                handle.write("k-gz,v1,e-gz,false,2026-12-01\n")
            records = load_manifest(path)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0].key, "k-gz")
            self.assertEqual(records[0].etag, "e-gz")
            self.assertEqual(records[0].inventory_time.day, 1)

    def test_jsonl_events_with_camel_case(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "events.jsonl")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "eventTime": "2026-12-04T03:00:00Z",
                    "eventName": "ObjectRemoved:DeleteMarkerCreated",
                    "key": "k", "versionId": "dm1",
                }) + "\n")
                handle.write(json.dumps({
                    "event_time": "2026-12-05T07:00:00Z",
                    "event_name": "ObjectRemoved:Delete",
                    "key": "k", "version_id": "dm1",
                }) + "\n")
            events = load_events(path)
            self.assertEqual(len(events), 2)
            self.assertEqual(events[0].version_id, "dm1")
            self.assertIsNotNone(events[0].event_time)
            self.assertEqual(events[1].event_name, "ObjectRemoved:Delete")

    def test_json_object_with_records_wrapper(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "manifest.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"bucket": "b", "records": [
                    {"key": "k", "version": "v1", "etag": "e", "inventory_time": "2026-12-01"},
                ]}, handle)
            records = load_manifest(path)
            self.assertEqual(records[0].version_id, "v1")

    def test_missing_file_raises(self):
        with self.assertRaises(Exception):
            load_manifest(os.path.join(tempfile.gettempdir(), "does-not-exist-inventory.json"))


class TestCLI(unittest.TestCase):
    def test_demo_command_json_matches_canonical_scenario(self):
        proc = subprocess.run(
            [sys.executable, "-m", "inventory_reconciler", "demo", "--format", "json"],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr.decode("utf-8", "replace"))
        report = json.loads(proc.stdout.decode("utf-8"))
        stats = report["stats"]
        self.assertEqual(stats["keys_visible"], 5)
        self.assertEqual(stats["keys_hidden_by_delete_marker"], 1)
        self.assertEqual(stats["stale_entries"], 4)
        self.assertEqual(stats["missing_objects"], 2)
        self.assertEqual(stats["exact_duplicate_rows_extra"], 1)
        self.assertEqual(len(report["repair_plan"]), 7)
        codes = [step["code"] for step in report["repair_plan"]]
        self.assertEqual(codes[0], "mark_key_deleted")
        self.assertEqual(codes[-1], "rebuild_index_and_verify")

    def test_reconcile_command_with_explicit_files_and_output(self):
        manifest_args = []
        for name in ("inventory-2026-12-01.json", "inventory-2026-12-02.json",
                     "inventory-2026-12-03.json"):
            manifest_args.extend(["--manifest", os.path.join(ROOT, "examples", name)])
        events_path = os.path.join(ROOT, "examples", "events.json")
        with tempfile.TemporaryDirectory() as tmp:
            output = os.path.join(tmp, "report.json")
            argv = [
                "reconcile", *manifest_args,
                "--events", events_path,
                "--as-of", "2026-12-05T08:00:00Z",
                "--format", "json",
                "--output", output,
            ]
            exit_code = cli_main(argv)
            self.assertEqual(exit_code, 0)
            with open(output, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            self.assertEqual(payload["stats"]["keys_visible"], 5)

    def test_text_output_contains_required_sections(self):
        manifest_args = []
        for name in ("inventory-2026-12-01.json", "inventory-2026-12-02.json",
                     "inventory-2026-12-03.json"):
            manifest_args.extend(["--manifest", os.path.join(ROOT, "examples", name)])
        argv = [
            "reconcile", *manifest_args,
            "--events", os.path.join(ROOT, "examples", "events.json"),
            "--as-of", "2026-12-05T08:00:00Z",
        ]
        import io
        import contextlib
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            exit_code = cli_main(argv)
        self.assertEqual(exit_code, 0)
        text = buffer.getvalue()
        for section in ("实际可见对象", "陈旧条目", "缺失对象", "修复顺序", "delete marker"):
            self.assertIn(section, text)
        self.assertIn("未访问任何真实 bucket", text)

    def test_cli_missing_manifest_returns_error(self):
        exit_code = cli_main(["reconcile", "--events", os.path.join(ROOT, "examples", "events.json")])
        self.assertEqual(exit_code, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
