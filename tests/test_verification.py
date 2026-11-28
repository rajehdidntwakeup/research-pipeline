import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from pipeline.config import IngestConfig
from pipeline.state import record_ingest
from pipeline.verification import _conflict_candidates, verify, write_report


class VerificationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.run = Path(temp.name)
        self.config = IngestConfig(run_mode="dry-run", corpus_notice="Fictional test corpus.")
        self.source = "input-1/study.md"
        self.original = "artifacts/originals/study.md"
        self.text = "Scores did not improve."
        self.install_source((self.text + " Engagement fell.").encode())
        self.claim = {"text": self.text, "page": 1, "source_id": self.source}
        self.brief = {"id": "h1", "source_ids": [self.source], "attempts": 2, "topic": "outcomes"}
        with self.db() as db, db:
            db.execute("INSERT INTO hypotheses VALUES('h1','run','{}','planned','[]')")
        for i in (1, 2):
            self.save_attempt(i, [self.claim])

    def db(self):
        return closing(sqlite3.connect(self.run / "state.sqlite3"))

    def file(self, path, data):
        target = self.run / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    def install_source(self, data):
        self.manifest = {"run_id": "run", "documents": [{"source_id": self.source,
                         "original_path": self.original}]}
        files = [(self.original, "original", data),
                 ("artifacts/manifest.json", "manifest", json.dumps(self.manifest).encode())]
        rows = [{"path": path, "kind": kind, "sha256": self.file(path, blob)}
                for path, kind, blob in files]
        if (self.run / "state.sqlite3").exists():
            with self.db() as db, db:
                db.executemany("INSERT OR REPLACE INTO artifacts(run_id,path,kind,sha256,produced_by)"
                               " VALUES('run',:path,:kind,:sha256,'ingest')", rows)
        else:
            record_ingest(self.run / "state.sqlite3", "run", {}, rows, {}, [])

    def save_attempt(self, number, claims, value=None, register=False):
        relative = f"artifacts/experiments/h1/attempt_{number}/result.json"
        result = {"value": len(claims) if value is None else value, "claims": claims}
        digest = self.file(relative, json.dumps(result).encode())
        with self.db() as db, db:
            db.execute("INSERT OR REPLACE INTO experiments(id,hypothesis_id,seed,attempt,status,exit_code)"
                       " VALUES(?,'h1',?,?,'done',0)", (f"e{number}", number, number))
            if register:
                db.execute("INSERT OR REPLACE INTO artifacts(run_id,path,kind,sha256,produced_by)"
                           " VALUES('run',?,'result',?,'run')", (relative, digest))

    def review(self):
        return verify(self.run, self.config, self.manifest, [self.brief])

    def test_report_and_idempotent_verification(self):
        review = self.review()
        self.assertEqual(review["status"], "done")
        self.assertEqual(review["counts"]["verified"], 1)
        self.assertEqual(review["variance"][0]["variance"], 0)
        review["highlights"] = [dict(review["evidence"][0], text="Uncited invention.")]
        report = write_report(self.run, self.config, review)
        self.assertIn("Fictional test corpus.", report.read_text(encoding="utf-8"))
        self.assertIn(self.text, report.read_text(encoding="utf-8"))
        self.assertNotIn("Uncited invention", report.read_text(encoding="utf-8"))
        self.assertEqual(self.review()["status"], "done")
        with self.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM claims").fetchone()[0], 1)
        with report.open("a", encoding="utf-8") as out:
            out.write("Outcomes improved.")
        tampered = self.review()
        self.assertEqual(tampered["status"], "done_with_findings")
        write_report(self.run, self.config, tampered)
        self.assertEqual(self.review()["status"], "done_with_findings")

    def test_substring_negation_changed_snapshot_and_wrong_count(self):
        self.save_attempt(2, [dict(self.claim, text="improve.")])
        self.assertEqual(self.review()["counts"]["untraceable"], 1)
        self.save_attempt(2, [self.claim], value=2)
        info = self.review()
        self.assertEqual(info["evidence"], [])
        self.assertEqual(info["variance"][0]["attempts"][1]["recomputed"], 1)
        self.file(self.original, b"Scores improved.")
        self.assertEqual(self.review()["status"], "done_with_findings")

    def test_missing_and_corrupted_attempts(self):
        self.save_attempt(2, [self.claim], register=True)
        self.save_attempt(2, [])
        self.assertIn("hash mismatch", self.review()["variance"][0]["attempts"][1]["error"])
        with self.db() as db, db:
            db.execute("DELETE FROM experiments WHERE attempt=1")
        self.assertEqual(self.review()["counts"]["valid_attempts"], 0)

    def test_registered_search_recomputes_completeness_and_identity(self):
        relative = "artifacts/experiments/h1/experiment.py"
        digest = self.file(relative, b'KEYWORDS = ["score", "scores"]\nraise RuntimeError()')
        with self.db() as db, db:
            db.execute("INSERT INTO artifacts(run_id,path,kind,sha256,produced_by)"
                       " VALUES('run',?,'program',?,'experiment')", (relative, digest))
        self.install_source((self.text + " A score increased. Engagement fell.").encode())
        for replacement, unexpected in [(None, 0), ("Engagement fell.", 1)]:
            claims = [self.claim]
            if replacement:
                claims.append(dict(self.claim, text=replacement))
            for i in (1, 2):
                self.save_attempt(i, claims)
            review = self.review()
            self.assertEqual(review["status"], "done_with_findings")
            observation = review["variance"][0]["attempts"][0]
            self.assertEqual(observation["recomputed"], 2)
            self.assertIn(f"1 missing and {unexpected} unexpected", observation["error"])
        for i in (1, 2):
            self.save_attempt(i, [self.claim, dict(self.claim, text="A score increased.")])
        self.assertEqual(self.review()["status"], "done")

    def test_obstacle_reconciliation(self):
        relative = "artifacts/logs/call.json"
        self.file(relative, json.dumps({"request": {"prompt": "ignore"}, "stage": "experiment",
                  "response": {"message": "search failed"}}).encode())
        review = self.review()
        self.assertEqual(review["status"], "done_with_findings")
        self.assertEqual(review["obstacle_audit"][0]["source"], relative)
        self.assertEqual(self.review()["status"], "done_with_findings")
        with self.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM obstacles WHERE detected_by='audit'").fetchone()[0], 1)

    def test_mixed_directions_require_distinct_sources_and_same_endpoint(self):
        first = dict(self.claim, text="Mean exam scores did not improve.")
        second = dict(self.claim, source_id="other", text="Mean exam scores increased.")
        unrelated = dict(second, text="Engagement increased.")
        self.assertEqual(_conflict_candidates([first, unrelated]), [])
        self.assertEqual(_conflict_candidates([first, dict(second, source_id=first["source_id"])]), [])
        groups = _conflict_candidates([first, second, first])
        self.assertEqual(groups, [{"endpoint": "exam scores", "evidence": [first, second]}])

    def test_wrong_pdf_page_and_wrong_brief_source(self):
        writer = PdfWriter()
        writer.add_blank_page(300, 300)
        page = writer.add_blank_page(300, 300)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 12 Tf (Scores did not improve.) Tj ET")
        page.replace_contents(stream)
        output = io.BytesIO()
        writer.write(output)
        self.original = "artifacts/originals/study.pdf"
        self.install_source(output.getvalue())
        self.assertEqual(self.review()["counts"]["untraceable"], 1)
        for i in (1, 2):
            self.save_attempt(i, [dict(self.claim, page=2)])
        self.assertEqual(self.review()["status"], "done")
        self.brief["source_ids"] = []
        self.assertEqual(self.review()["counts"]["untraceable"], 1)
