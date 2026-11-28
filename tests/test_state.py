import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from pipeline.state import record_ingest


class IngestStateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "state" / "pipeline.sqlite3"
        self.artifact = {"path": "manifest.json", "sha256": "a" * 64, "kind": "manifest"}
        self.issue = {"source": "scan.pdf", "description": "OCR required for page 1"}

    def record(self, run_id="run", artifacts=None):
        record_ingest(
            self.db, run_id, {"profile": "example"},
            [self.artifact] if artifacts is None else artifacts,
            {"doc.md": 9, "scan.pdf": 0}, [self.issue],
        )

    def rows(self, query):
        with closing(sqlite3.connect(self.db)) as conn:
            return conn.execute(query).fetchall()

    def test_checkpoint_records_inventory_and_obstacles(self):
        self.record()
        self.assertEqual(self.rows("SELECT status FROM runs"), [("ingested",)])
        self.assertEqual(self.rows("SELECT stage FROM stage_checkpoints"), [("ingest",)])
        self.assertEqual(self.rows("SELECT path, produced_by FROM artifacts"), [("manifest.json", "ingest")])
        self.assertEqual(
            self.rows("SELECT provider, source, input_tokens FROM token_ledger ORDER BY source"),
            [("inventory", "doc.md", 9), ("inventory", "scan.pdf", 0)],
        )
        self.assertEqual(
            self.rows("SELECT source, description, resolved FROM obstacles"),
            [("scan.pdf", self.issue["description"], 0)],
        )

    def test_overlapping_identical_retries_do_not_duplicate_rows(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(self.record, ["run", "run"]))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM token_ledger"), [(2,)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM obstacles"), [(1,)])

    def test_conflicting_retry_preserves_previous_artifacts(self):
        self.record()
        with self.assertRaisesRegex(ValueError, "different data"):
            self.record(artifacts=[{**self.artifact, "sha256": "b" * 64}])
        self.assertEqual(self.rows("SELECT sha256 FROM artifacts"), [("a" * 64,)])

    def test_partial_checkpoint_is_rolled_back(self):
        self.record("existing")
        with self.assertRaises(sqlite3.IntegrityError):
            self.record("new", [self.artifact, self.artifact])
        self.assertEqual(self.rows("SELECT id FROM runs"), [("existing",)])
        self.assertEqual(self.rows("SELECT run_id FROM artifacts"), [("existing",)])
        self.record("new")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM stage_checkpoints"), [(2,)])
