import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from pydantic import ValidationError

from pipeline.runtime.evidence import Result, check_sources, template_result
from pipeline.runtime.runner import generate_program, run_attempt


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.brief = {"id": "h1", "question": "What outcomes were reported?", "topic": "outcome",
                      "source_ids": ["study"], "keywords": ["exam"]}
        self.pages = [
            {"source_id": "study", "page": 1, "text": "# Exam scores\n\nScores did not improve."},
            {"source_id": "excluded", "page": 1, "text": "Scores improved."},
        ]
        self.runtime = SimpleNamespace(
            config=SimpleNamespace(runner="docker", docker_image="python:3.12-slim",
                                   subagent_timeout_min=45),
            generate=lambda stage, system, prompt, schema, fallback: fallback(),
        )
        self.expected = template_result(self.brief, self.pages)
        self.program = generate_program(self.runtime, self.brief, self.pages)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.attempt = Path(self.temp.name) / "attempt_1"

    def run_program(self, program, dry_run=False):
        return run_attempt(self.runtime, self.brief, self.pages, self.attempt,
                           123, program, dry_run)

    def test_quotations_preserve_direction_and_scope(self):
        self.assertEqual(self.expected.value, 1)
        self.assertEqual(self.expected.claims[0].text, "Scores did not improve.")
        self.assertEqual(self.expected.claims[0].source_id, "study")
        self.assertEqual(self.expected.claims[0].page, 1)
        claim = {"source_id": "study", "page": 1, "text": "Scores improved."}
        with self.assertRaisesRegex(ValueError, "not present"):
            check_sources(Result(claims=[claim], value=1), self.brief, self.pages)
        with self.assertRaises(ValidationError):
            Result(claims=[claim, claim], value=2)
        with self.assertRaises(ValidationError):
            Result(claims=[claim], value=2)

    def test_dry_run_never_executes_supplied_program(self):
        with patch("pipeline.runtime.runner._docker_attempt") as docker_attempt:
            result, code = self.run_program("raise SystemExit()", dry_run=True)
        docker_attempt.assert_not_called()
        self.assertIsNone(result)
        self.assertNotEqual(code, 0)
        self.assertEqual(self.run_program(self.program, dry_run=True), (self.expected, 0))
        self.assertEqual(json.loads((self.attempt / "seed.json").read_text()), {"seed": 123})
        self.assertEqual(Result.model_validate_json((self.attempt / "result.json").read_bytes()), self.expected)

    def test_model_terms_supplement_baseline_in_compiled_and_mock_extractors(self):
        self.runtime.generate = lambda stage, system, prompt, schema, fallback: schema(keywords=["OSCE"])
        self.pages[0]["text"] += " OSCE outcomes were recorded. OSCE was completed."
        program = generate_program(self.runtime, self.brief, self.pages)
        keywords = json.loads(program.splitlines()[0].removeprefix("KEYWORDS = "))
        self.assertIn("scores", keywords)
        self.assertIn("OSCE", keywords)
        result, code = self.run_program(program, dry_run=True)
        self.assertEqual(code, 0)
        self.assertEqual(result.value, 3)

    def test_resume_rejects_modified_program_and_removes_old_result(self):
        self.run_program(self.program, dry_run=True)
        with patch("pipeline.runtime.runner._docker_attempt") as execute:
            result, code = self.run_program(self.program + "\npass\n")
        execute.assert_not_called()
        self.assertIsNone(result)
        self.assertNotEqual(code, 0)
        self.assertFalse((self.attempt / "result.json").exists())
        self.assertIn("differs", (self.attempt / "stderr.log").read_text())

    def test_hosted_runner_records_unavailable_capability(self):
        self.runtime.config.runner = "api"
        self.assertEqual(self.run_program(self.program), (None, 69))
        self.assertIn("token budget", (self.attempt / "stderr.log").read_text())

    def test_docker_resource_limits_inputs_and_result_capture(self):
        container = MagicMock()
        container.wait.return_value = {"StatusCode": 0}
        container.logs.side_effect = lambda stdout, stderr: (
            self.expected.model_dump_json().encode() if stdout else b""
        )

        def create(image, **options):
            self.assertEqual(image, "python:3.12-slim")
            self.assertEqual(options["network_mode"], "none")
            self.assertEqual(options["cap_drop"], ["ALL"])
            self.assertEqual(options["pids_limit"], 64)
            self.assertTrue(options["read_only"])
            directory, mount = next(iter(options["volumes"].items()))
            self.assertEqual(mount["mode"], "ro")
            payload = json.loads((Path(directory) / "input.json").read_bytes())
            self.assertEqual(payload["pages"], [self.pages[0]])
            self.assertEqual(options["environment"]["RP_SEED"], "123")
            return container

        client = MagicMock()
        client.containers.create.side_effect = create
        with patch("docker.from_env", return_value=client):
            self.assertEqual(self.run_program(self.program), (self.expected, 0))
        container.wait.assert_called_once_with(timeout=2700)
        container.remove.assert_called_once_with(force=True)
        client.close.assert_called_once()

    def test_timeout_preserves_logs_and_removes_container(self):
        from requests.exceptions import ReadTimeout

        client = MagicMock()
        container = client.containers.create.return_value
        container.wait.side_effect = ReadTimeout("timed out")
        container.logs.side_effect = lambda stdout, stderr: b"partial" if stdout else b"diagnostic"
        with patch("docker.from_env", return_value=client):
            self.assertEqual(self.run_program(self.program), (None, 124))
        container.kill.assert_called_once()
        container.remove.assert_called_once_with(force=True)
        self.assertEqual((self.attempt / "stdout.log").read_bytes(), b"partial")
        self.assertIn("diagnostic", (self.attempt / "stderr.log").read_text())
        self.assertIn("deadline", (self.attempt / "stderr.log").read_text())
