import hashlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path

import yaml
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from pipeline.cli import main


def write_mixed_pdf(path: Path) -> None:
    writer = PdfWriter()
    text_page = writer.add_blank_page(300, 300)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    text_page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})
    })
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 20 200 Td (Study findings) Tj ET")
    text_page.replace_contents(stream)
    writer.add_blank_page(300, 300)
    writer.write(path)


class IngestCommandTests(unittest.TestCase):
    def setUp(self):
        # Let tempfile's cleanup reach deep hash-named artifacts on Windows.
        temp_parent = tempfile.gettempdir()
        if os.name == "nt" and not temp_parent.startswith("\\\\?\\"):
            temp_parent = ("\\\\?\\UNC\\" + temp_parent[2:] if temp_parent.startswith("\\\\")
                           else "\\\\?\\" + temp_parent)
        temp = tempfile.TemporaryDirectory(dir=temp_parent)
        self.addCleanup(temp.cleanup)
        # Exercise normal caller paths even when cleanup needs the extended form.
        self.root = Path(tempfile.gettempdir()) / Path(temp.name).name
        self.corpus = self.root / "corpus"
        self.corpus.mkdir()
        self.config = self.root / "workload.yaml"

    def configure(self, paths=None):
        self.config.write_text(yaml.safe_dump({
            "corpus": {"paths": ["corpus"] if paths is None else paths},
            "output_dir": "corpus/out",
            "counting": "utf8_bytes",
        }), encoding="utf-8")

    def invoke(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = main(["ingest", "--config", str(self.config)])
        return status, out.getvalue().strip(), err.getvalue().strip()

    def successful_run(self):
        status, out, err = self.invoke()
        self.assertEqual(status, 0, err)
        manifest = Path(out)
        return manifest.parent.parent, json.loads(manifest.read_bytes())

    def test_pdf_pages_and_ocr_obstacle_persist_in_checkpoint(self):
        self.configure()
        write_mixed_pdf(self.corpus / "study.pdf")
        run, manifest = self.successful_run()
        doc, = manifest["documents"]
        parsed = (run / doc["parsed_path"]).read_text(encoding="utf-8")
        self.assertIn("[p. 1]\nStudy findings", parsed)
        self.assertIn("[p. 2]", parsed)
        self.assertTrue(doc["shards"])
        self.assertEqual(len(manifest["obstacles"]), 1)
        issue, = manifest["obstacles"]
        self.assertEqual(issue["source"], doc["source_id"])
        self.assertIn("OCR", issue["description"])
        self.assertIn("2", issue["description"])
        with closing(sqlite3.connect(run / "state.sqlite3")) as conn:
            self.assertEqual(conn.execute(
                "SELECT id, status FROM runs"
            ).fetchone(), (manifest["run_id"], "ingested"))
            self.assertEqual(conn.execute(
                "SELECT source, description FROM obstacles"
            ).fetchall(), [(doc["source_id"], issue["description"])])
            self.assertEqual(conn.execute(
                "SELECT provider, input_tokens FROM token_ledger"
            ).fetchall(), [("inventory", doc["tokens"])])
            for path, digest in conn.execute("SELECT path, sha256 FROM artifacts"):
                self.assertEqual(hashlib.sha256((run / path).read_bytes()).hexdigest(), digest)

    def test_nested_duplicate_sources_and_output_exclusion_on_rerun(self):
        self.configure()
        nested = self.corpus / "papers" / "study"
        nested.mkdir(parents=True)
        source = "café Δ 🧪\n".encode("utf-8")
        (nested / "notes.md").write_bytes(source)
        (self.corpus / "copy.md").write_bytes(source)
        first_run, first = self.successful_run()
        second_run, second = self.successful_run()
        self.assertNotEqual(first_run, second_run)
        self.assertEqual(first["documents"], second["documents"])
        self.assertEqual(first["shards"], second["shards"])
        documents = second["documents"]
        self.assertEqual(
            {d["source_id"] for d in documents},
            {"input-1/papers/study/notes.md", "input-1/copy.md"},
        )
        self.assertEqual(len({d["original_path"] for d in documents}), 1)
        self.assertEqual(len({d["parsed_path"] for d in documents}), 1)
        self.assertEqual([d["tokens"] for d in documents], [len(source)] * 2)
        self.assertEqual([d["cumulative_tokens"] for d in documents], [len(source), 2 * len(source)])
        self.assertEqual(second["total_corpus_tokens"], 2 * len(source))
        for shard in second["shards"]:
            self.assertEqual(shard["tokens"], len((second_run / shard["path"]).read_bytes()))
            self.assertLessEqual(shard["tokens"], second["shard_budget"])

    def test_failure_after_first_source_leaves_no_published_or_staged_run(self):
        (self.corpus / "readable.txt").write_text("already parsed", encoding="utf-8")
        self.configure(["corpus", "missing"])
        status, out, err = self.invoke()
        self.assertNotEqual(status, 0)
        self.assertEqual(out, "")
        self.assertIn("missing", err.lower())
        self.assertEqual(list((self.corpus / "out" / "runs").iterdir()), [])
