import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from pipeline.runtime.extraction import assist


class ExtractionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.run = Path(temp.name)
        self.first = "Exam scores did not improve on the OSCE."
        self.second = "Exam scores tracked clinical reasoning."
        self.body = "[p. 1]\n" + self.first + "\n\n[p. 2]\n" + self.second
        self.other = self.first
        self.docs = [
            {"source_id": "A", "original_path": "paper.pdf", "parsed_path": self.blob(self.body)},
            {"source_id": "B", "original_path": "another.md", "parsed_path": self.blob(self.other)},
        ]
        self.briefs = [{"id": "h1", "topic": "outcomes", "keywords": ["scores"], "source_ids": ["A"]}]
        self.proposal = {"brief_id": "h1", "source_id": "A", "page": 1,
                         "text": self.first, "phrase": "OSCE"}

    def blob(self, text):
        blob = text.encode()
        filename = hashlib.sha256(blob).hexdigest() + ".txt"
        (self.run / filename).write_bytes(blob)
        return filename

    def run_assist(self, shards, outputs):
        calls = []
        def generate(stage, system, prompt, schema, fallback, validator):
            self.assertEqual(stage, "extraction")
            scope = json.loads(prompt)
            calls.append(scope["shard"])
            passages = outputs[len(calls) - 1]
            batch = schema(passages=passages) if passages is not None else fallback()
            validator(batch)
            return batch
        manifest = {"documents": self.docs, "shards": [
            {"id": i + 1, "sources": sources, "path": self.blob(text)}
            for i, (sources, text) in enumerate(shards)
        ]}
        runtime = SimpleNamespace(run=self.run, generate=generate)
        result = assist(runtime, manifest, self.briefs)
        self.assertEqual(len(calls), len(shards))
        return result

    def test_grounded_phrases_added_once_across_shards(self):
        shards = [(["A"], '[source "A"]\n[p. 1]\n' + self.first),
                  (["A"], '[source "A"]\n[p. 2]\n' + self.second)]
        results = self.run_assist(shards, [[self.proposal, self.proposal],
                                           [{**self.proposal, "page": 2, "text": self.second,
                                             "phrase": "clinical reasoning"}]])
        self.assertEqual(results, {"h1": ["OSCE", "clinical reasoning"]})
        self.assertEqual(self.briefs[0]["keywords"], ["scores"])

    def test_wrong_shard_page_brief_or_source_rejected(self):
        shard = [(["A"], '[source "A"]\n[p. 2]\n' + self.second)]
        attempts = [
            self.proposal,
            {**self.proposal, "page": 2},
            {**self.proposal, "brief_id": "other"},
            {**self.proposal, "source_id": "B"},
        ]
        for proposal in attempts:
            with self.subTest(proposal=proposal), self.assertRaises(ValueError):
                self.run_assist(shard, [[proposal]])

    def test_negation_truncation_and_ungrounded_terms_rejected(self):
        shard = [(["A"], '[source "A"]\n' + self.body)]
        for edit in [{"text": "improve on the OSCE."}, {"phrase": "OSCE improved"},
                     {"text": "Exam scores improved on the OSCE."}, {"phrase": "OSC"}]:
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                self.run_assist(shard, [[{**self.proposal, **edit}]])

    def test_repeated_sentence_stays_with_allowed_document(self):
        packed = '[source "A"]\n' + self.body + '\n\n[source "B"]\n' + self.other
        with self.assertRaises(ValueError):
            self.run_assist([(["A", "B"], packed)], [[{**self.proposal, "source_id": "B"}]])
        self.assertEqual(self.run_assist([(["A", "B"], packed)], [[self.proposal]]), {"h1": ["OSCE"]})

    def test_repeated_context_cannot_create_a_false_page_citation(self):
        chunk = '[source "A"]\n[context]\n' + self.first + '\n[/context]\n[p. 2]\n' + self.second
        with self.assertRaises(ValueError):
            self.run_assist([(["A"], chunk)], [[self.proposal]])
        self.assertEqual(self.run_assist([(["A"], chunk)], [None]), {"h1": []})
