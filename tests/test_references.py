import json
import tempfile
import unittest
from pathlib import Path

from pipeline.config import load_config
from pipeline.planning import create_briefs
from pipeline.references import build_reference_map


class FakeRuntime:
    def __init__(self, plan, config, dry_run=True):
        self.plan, self.config, self.dry_run = plan, config, dry_run
        self.request = None

    def generate(self, stage, system, prompt, schema, fallback, validator=None):
        self.request = json.loads(prompt)
        validator(self.plan)
        return self.plan


class ReferenceMapTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temp.cleanup)
        self.run = Path(temp.name)
        (self.run / "parsed").mkdir()

    def source(self, name, text, role="reference", pdf=False):
        parsed = self.run / "parsed" / (name + ".txt")
        parsed.write_text(text, encoding="utf-8")
        return {"source_id": ("input-1/" if role == "main" else "input-2/") + name + (".pdf" if pdf else ".md"),
                "role": role, "parsed_path": "parsed/" + parsed.name,
                "original_path": "x/" + name + (".pdf" if pdf else ".md")}

    def build(self, documents):
        return build_reference_map(self.run, {"documents": documents})

    def test_numbered_bibliography_matches_uploads_and_reports_missing(self):
        main = self.source("main.md", "\n\n".join([
            "# Classroom review", "Flipped classrooms raised exam scores [1].",
            "Engagement fell in one trial [2, 4]. Retention was not measured [3-5].", "## References",
            "[1] Smith, J. (2020). Flipped classrooms and exam scores in nursing education. Example Journal.",
            "[2] Lee, K. (2019). Student engagement after classroom redesign. Teaching Notes.",
            "[3] Doe, A. (2021). Retention gaps in online courses. Distance Learning."]), role="main")
        smith = self.source("smith.md", "Flipped Classrooms and Exam Scores in Nursing Education\n"
                                        "Journal of Example Studies, 5(2), 10-20.\n")
        other = self.source("other.md", "A cost analysis of cafeteria menus and school lunch pricing.\n")
        result = self.build([main, smith, other])
        self.assertEqual((result["bibliography_found"], result["bibliography_page"]), (True, 1))
        self.assertEqual((result["entries"], result["matched"]), (3, 1))
        self.assertEqual([row["key"] for row in result["missing"]], ["[2]", "[3]"])
        self.assertEqual(result["unmatched_uploads"], [other["source_id"]])
        reference, = result["references"]
        self.assertEqual((reference["key"], reference["source_id"]), ("[1]", smith["source_id"]))
        self.assertEqual(reference["text"], "Smith, J. (2020). Flipped classrooms and exam scores in nursing education. Example Journal.")
        self.assertEqual(reference["citing_context"], [{"page": 1, "text": "Flipped classrooms raised exam scores [1]."}])

    def test_shared_identifier_matches_without_title_overlap(self):
        main = self.source("main.md", "References\n[1] Park and Diaz. doi:10.1234/abcd-ef9", role="main")
        paper = self.source("park.md", "Downloaded from https://doi.org/10.1234/ABCD-EF9.\nUnrelated title words here.\n")
        self.assertEqual(self.build([main, paper])["matched"], 1)

    def test_missing_heading_skips_the_check(self):
        main = self.source("main.md", "No list of sources here.", role="main")
        paper = self.source("paper.md", "Some uploaded paper.")
        result = self.build([main, paper])
        self.assertEqual((result["bibliography_found"], result["entries"], result["missing"]), (False, 0, []))
        self.assertEqual(result["unmatched_uploads"], [paper["source_id"]])
        self.assertIsNone(self.build([self.source("a.md", "Only references.")]))

    def test_pdf_pages_and_repeated_heading(self):
        pages = ["[p. 1]\nIntro text. Scores improved [1].", "[p. 2]\nMore body text.",
                 "[p. 3]\n2. References\n[1] Abel, B. (2018). Exam score gains in large cohorts. Example Journal.",
                 "[p. 4]\nReferences\n[2] Chen, C. (2017). Attendance patterns in evening classes. Example Notes."]
        main = self.source("main.pdf", "\n\n".join(pages), role="main", pdf=True)
        abel = self.source("abel.md", "Exam Score Gains in Large Cohorts\nAbel 2018\n")
        chen = self.source("chen.md", "Attendance Patterns in Evening Classes\nChen 2017\n")
        result = self.build([main, abel, chen])
        self.assertEqual((result["bibliography_page"], result["entries"], result["matched"]), (3, 2, 2))
        self.assertEqual(result["references"][0]["citing_context"], [{"page": 1, "text": "Scores improved [1]."}])
        self.assertEqual(result["unmatched_uploads"], [])

    def test_author_year_entries_without_blank_lines(self):
        main = self.source("main.md", "\n".join([
            "Exam scores rose (Smith, 2020) in two cohorts.", "References",
            "Smith, J. (2020). Flipped classrooms and exam scores. Journal of Example Studies.",
            "Lee, K. (2019). Student engagement after classroom redesign. Teaching Notes, 4, 12-19."]), role="main")
        lee = self.source("lee.md", "Student Engagement After Classroom Redesign\nLee 2019\n")
        result = self.build([main, lee])
        self.assertEqual([row["key"] for row in result["missing"]], ["Smith, 2020"])
        self.assertEqual((result["references"][0]["key"], result["references"][0]["cited_on_pages"]),
                         ("Lee, 2019", []))
        self.assertEqual(result["references"][0]["title"], "Student Engagement After Classroom Redesign Lee 2019")


class AnchorPlanningTests(unittest.TestCase):
    def setUp(self):
        self.config = load_config(Path(__file__).resolve().parents[1] / "workloads/literature-review.yaml")
        self.manifest = {"documents": [
            {"source_id": "input-1/main.md", "role": "main", "parsed_path": "a"},
            {"source_id": "input-2/ref.md", "role": "reference", "parsed_path": "b"}]}
        self.context = {"references": [{"source_id": "input-2/ref.md", "title": "A study",
                                        "cited_on_pages": [2], "citing_context": [{"page": 2, "text": "x" * 200}]}]}

    def plan(self, sources):
        from pipeline.planning import Plan, Slot
        return Plan(briefs=[Slot(topic="outcomes", question="Did scores change?", keywords=["exam"],
                                 source_ids=sources)])

    def test_main_document_anchors_every_brief(self):
        runtime = FakeRuntime(self.plan(["input-1/main.md"]), self.config)
        briefs = create_briefs(runtime, self.manifest, self.context)
        self.assertEqual(briefs[0]["source_ids"], ["input-1/main.md"])
        self.assertEqual(runtime.request["main_document"], "input-1/main.md")
        self.assertEqual(runtime.request["references"], self.context["references"])
        self.assertIn("main_document", runtime.request["instructions"])
        for bad in (self.plan(["input-2/ref.md"]), self.plan(["input-1/other.md", "input-1/main.md"])):
            with self.subTest(sources=bad.briefs[0].source_ids), self.assertRaises(ValueError):
                create_briefs(FakeRuntime(bad, self.config), self.manifest, self.context)

    def test_context_is_trimmed_to_the_request_budget(self):
        runtime = FakeRuntime(self.plan(["input-1/main.md"]), self.config)
        create_briefs(runtime, self.manifest, self.context)
        self.assertEqual(len(runtime.request["references"][0]["citing_context"]), 1)
        trimmed = FakeRuntime(self.plan(["input-1/main.md"]), self.config)
        create_briefs(trimmed, self.manifest, {**self.context, "references": self.context["references"] * 90})
        size = len(json.dumps(trimmed.request["references"]).encode())
        self.assertLessEqual(size, 20000)
        self.assertGreater(size, 20000 - 400)
        smallest = FakeRuntime(self.plan(["input-1/main.md"]), self.config)
        smallest.config = smallest.config.model_copy(deep=True)
        smallest.dry_run = False
        smallest.input_allowance = lambda name: 9000
        create_briefs(smallest, self.manifest, {**self.context, "references": self.context["references"] * 90})
        self.assertTrue(all(not row["citing_context"] for row in smallest.request["references"]))

    def test_runs_without_main_document_keep_the_flat_request(self):
        manifest = {"documents": [self.manifest["documents"][1]]}
        runtime = FakeRuntime(self.plan(["input-2/ref.md"]), self.config)
        create_briefs(runtime, manifest, None)
        self.assertNotIn("main_document", runtime.request)
