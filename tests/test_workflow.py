import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from pipeline.cli import main
from pipeline.config import load_config
from pipeline.ingest import ingest
from pipeline.planning import Slot, deduplicate
from pipeline.workflow import execute


ROOT = Path(__file__).resolve().parents[1]


class WorkflowTests(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(temp.cleanup)
        self.config = load_config(ROOT / "workloads/literature-review.yaml")
        self.config.output_dir = Path(temp.name) / "output"
        self.config.run_mode = "dry-run"
        self.run_dir = ingest(self.config)

    def test_dry_run_publishes_verified_evidence_and_detects_changed_report(self):
        report = execute(self.run_dir, "run")
        review = json.loads((self.run_dir / "run-report.json").read_bytes())
        self.assertEqual(review["status"], "done")
        self.assertEqual(review["counts"]["valid_attempts"], 20)
        self.assertEqual(review["budget"]["run_astra_tokens"], 0)
        self.assertTrue(any(r["page"] == 2 and "did not improve" in r["text"] for r in review["evidence"]))
        self.assertTrue(any(r["page"] == 2 and "increased" in r["text"] for r in review["evidence"]))
        report.write_text("Exam scores tripled in all studies. [missing, p. 99]", encoding="utf-8")
        self.assertEqual(main(["verify", "--resume", str(self.run_dir)]), 2)

    def test_killed_process_resumes_without_repeating_completed_attempt(self):
        code = """
import os, sys
from pathlib import Path
from pipeline import workflow
original = workflow.run_attempt
def interrupted(runtime, brief, pages, attempt_dir, seed, program, dry_run):
    if seed == 1:
        os._exit(37)
    return original(runtime, brief, pages, attempt_dir, seed, program, dry_run)
workflow.run_attempt = interrupted
workflow.execute(Path(sys.argv[1]), 'run')
"""
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run([sys.executable, "-c", code, str(self.run_dir)], env=env, timeout=60)
        self.assertEqual(result.returncode, 37)
        path = self.run_dir / "artifacts/experiments/h001/attempt_1/result.json"
        timestamp = path.stat().st_mtime_ns
        with closing(sqlite3.connect(self.run_dir / "state.sqlite3")) as db:
            self.assertEqual(dict(db.execute("SELECT attempt,status FROM experiments")), {1:"done", 2:"running"})
        self.assertEqual(main(["run", "--resume", str(self.run_dir)]), 0)
        self.assertEqual(path.stat().st_mtime_ns, timestamp)
        with patch("pipeline.workflow.run_attempt", side_effect=AssertionError("Repeated completed attempt")):
            execute(self.run_dir, "run")
        self.assertEqual(json.loads((self.run_dir / "run-report.json").read_bytes())["status"], "done")

    def test_overlap_and_independent_topics(self):
        a = Slot(topic="design", question="Sample?", keywords=["sample"], source_ids=["a", "b", "c"])
        b = a.model_copy(update={"source_ids": ["b", "d"]})
        c = b.model_copy(update={"topic": "engagement"})
        slots = deduplicate([a, b, c])
        self.assertEqual(len(slots), 2)
        self.assertEqual(set(slots[0].source_ids), {"a","b","c","d"})
