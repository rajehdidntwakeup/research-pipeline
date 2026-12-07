import base64
import http.client
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from filelock import FileLock

from pipeline.config import load_config
from pipeline.ingest import ingest
from pipeline.web import RequestError, WebServer, Workspace, upload_files


class WebTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        workloads = self.root / "workloads"
        workloads.mkdir()
        (workloads / "study.txt").write_text("The control group measured exam scores.", encoding="utf-8")
        (workloads / "review.yaml").write_text(
            "corpus:\n  paths: [study.txt]\nquestion: How did scores change?\n"
            "replication_n_local: 1\nproviders:\n  astra:\n    monthly_token_budget: 200\n",
            encoding="utf-8")
        self.server = WebServer(self.root, 0)
        self.server.control_token = "test-secret"
        self.server.instance = "test-server"
        self.port = self.server.server_port
        self.worker = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.worker.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.worker.join(timeout=3)
        self.server.server_close()

    def request(self, method, path, payload=None, headers=None):
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as conn:
            default = {"Content-Type": "application/json", "X-RP-Request": "1",
                       "Origin": f"http://127.0.0.1:{self.port}"}
            conn.request(method, path, body=json.dumps(payload) if payload is not None else None,
                         headers=default | (headers or {}))
            response = conn.getresponse()
            raw = response.read()
            body = json.loads(raw) if response.headers.get_content_type() == "application/json" else raw.decode()
            return response.status, body

    def completed(self, identifier):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            code, result = self.request("GET", "/api/runs/" + identifier)
            self.assertEqual(code, 200)
            if result["status"] != "running":
                return result
            time.sleep(0.02)
        self.fail("UI job did not finish")

    def test_uploaded_corpus_dry_run_download_and_resume(self):
        code, initial = self.request("GET", "/api/workspace")
        self.assertEqual((code, initial["runs"]), (200, []))
        self.assertEqual(initial["workloads"][0]["name"], "review.yaml")
        question = "Which outcomes improved?"
        content = b"Mean exam scores improved. The study did not measure retention."
        code, job = self.request("POST", "/api/runs", {"workload": "review.yaml", "mode": "dry-run",
            "question": question, "files": [{"name": "actual.md", "data": base64.b64encode(content).decode()}]})
        self.assertEqual(code, 202, job)
        detail = self.completed(job["id"])
        self.assertEqual(detail["status"], "done", detail)
        self.assertEqual((detail["question"], detail["attempts"], detail["documents"]), (question, 4, 1))
        self.assertGreater(detail["verified"], 0)
        self.assertTrue(detail["has_report"])
        self.assertTrue(all("actual.md" in row["source_id"] for row in detail["evidence"]))
        self.assertEqual(list(self.root.glob(".ui-corpus-*")), [])
        with closing(sqlite3.connect(self.root / ".rp/runs" / job["id"] / "state.sqlite3")) as db:
            config = json.loads(db.execute("SELECT config_json FROM runs").fetchone()[0])
        self.assertEqual(config["providers"]["astra"]["monthly_token_budget"], 0)
        path = "/api/runs/" + job["id"]
        code, report = self.request("GET", path + "/report")
        self.assertEqual(code, 200)
        self.assertIn("exam scores improved", report)
        self.assertFalse(detail["can_resume"])
        self.assertEqual(self.request("POST", path + "/resume", {})[0], 409)
        # A completed verification report may still contain a failed experiment.
        with closing(sqlite3.connect(self.root / ".rp/runs" / job["id"] / "state.sqlite3")) as db, db:
            db.execute("UPDATE experiments SET status='failed' WHERE rowid=(SELECT MIN(rowid) FROM experiments)")
            db.execute("UPDATE runs SET status='done_with_findings'")
        self.assertTrue(self.request("GET", path)[1]["can_resume"])
        self.assertEqual(self.request("POST", path + "/resume", {})[0], 202)
        resumed = self.completed(job["id"])
        self.assertEqual(resumed["attempts"], 4)
        self.assertFalse(resumed["can_resume"])

    def test_main_document_and_references_upload(self):
        main = b"# Review\n\nScores improved [1].\n\n## References\n\n[1] Smith, J. (2020). Exam score gains.\n[2] Lee, K. (2019). Attendance."
        reference = b"Exam Score Gains\nSmith 2020\n"
        def upload(name, content):
            return {"name": name, "data": base64.b64encode(content).decode()}
        code, job = self.request("POST", "/api/runs", {"workload": "review.yaml", "mode": "dry-run",
            "main_file": upload("main.md", main), "files": [upload("smith.md", reference)]})
        self.assertEqual(code, 202, job)
        detail = self.completed(job["id"])
        self.assertEqual(detail["status"], "done", detail)
        manifest = json.loads((self.root / ".rp/runs" / job["id"] / "artifacts/manifest.json").read_bytes())
        self.assertEqual([(d["source_id"], d["role"]) for d in manifest["documents"]],
                         [("input-1/main.md", "main"), ("input-2/smith.md", "reference")])
        coverage = detail["references"]
        self.assertEqual((coverage["entries"], coverage["matched"]), (2, 1))
        self.assertEqual([row["key"] for row in coverage["missing"]], ["[2]"])
        report = self.request("GET", "/api/runs/" + job["id"] + "/report")[1]
        self.assertIn("## Reference coverage", report)
        self.assertIn("Lee, K. (2019). Attendance.", report)
        self.assertEqual(list(self.root.glob(".ui-corpus-*")), [])
        # Neither an empty list nor a main file alone may shadow the workload sources.
        self.assertEqual(self.request("POST", "/api/runs", {"workload": "review.yaml", "mode": "dry-run",
            "files": []})[0], 400)
        self.assertEqual(self.request("POST", "/api/runs", {"workload": "review.yaml", "mode": "dry-run",
            "main_file": upload("smith.md", reference), "files": [upload("SMITH.md", reference)]})[0], 400)

    def test_resume_tracks_external_lock_and_checkpoint_constraints(self):
        config = load_config(self.root / "workloads/review.yaml")
        config.output_dir = self.root / ".rp"
        config.run_mode = "dry-run"
        run = ingest(config)
        path = "/api/runs/" + run.name
        with FileLock(run / ".writer.lock"):
            locked = self.request("GET", path)[1]
            self.assertEqual(locked["status"], "running")
            self.assertFalse(locked["can_resume"])
            self.assertEqual(self.request("POST", path + "/resume", {})[0], 409)
        # Exercise the race where the CLI acquires the lock after POST admission.
        with patch("pipeline.web.execute", side_effect=ValueError("Another process owns run " + run.name)):
            self.server.workspace._execute(run)
        ready = self.request("GET", path)[1]
        self.assertEqual(ready["status"], "ingested")
        self.assertIsNone(ready["error"])
        self.assertTrue(ready["can_resume"])
        config.run_mode = "live"
        for cap, base in [(200, "http://127.0.0.1:11434"), (0, "https://remote.invalid")]:
            with self.subTest(cap=cap, base=base):
                config.providers.astra.monthly_token_budget = cap
                config.providers.local.base_url = base
                with closing(sqlite3.connect(run / "state.sqlite3")) as db, db:
                    db.execute("UPDATE runs SET config_json=?", (config.model_dump_json(),))
                self.assertFalse(self.request("GET", path)[1]["can_resume"])
                self.assertEqual(self.request("POST", path + "/resume", {})[0], 409)

    def test_request_boundaries_and_upload_validation(self):
        args = {"workload": "review.yaml", "mode": "dry-run"}
        self.assertEqual(self.request("GET", "/api/health", headers={"Host": "outside.invalid"})[0], 403)
        self.assertEqual(self.request("POST", "/api/runs", args, {"Origin": "https://outside.invalid"})[0], 403)
        self.assertEqual(self.request("POST", "/api/runs", args, {"X-RP-Request": "0"})[0], 403)
        self.assertEqual(self.request("POST", "/api/runs", {**args, "workload": "../review.yaml"})[0], 400)
        for name in ("../evil.txt", r"..\evil.txt", "a:evil.txt", "test.py", "CON.txt"):
            with self.subTest(name=name):
                files = [{"name": name, "data": "YQ=="}]
                self.assertEqual(self.request("POST", "/api/runs", {**args, "files": files})[0], 400)
        self.assertEqual(self.request("POST", "/api/runs", {**args, "files": [{"name": "x.txt", "data": "@@@"}]})[0], 400)
        self.assertEqual(self.request("GET", "/api/runs/" + "a" * 32)[0], 404)
        with self.assertRaises(RequestError):
            upload_files([{"name": "X.txt", "data": "YQ=="}, {"name": "x.TXT", "data": "YQ=="}], self.root)
        self.assertEqual(list(self.root.glob(".ui-corpus-*")), [])

    def test_failure_survives_restart_and_stop_waits_for_active_run(self):
        started, release = threading.Event(), threading.Event()

        def fail(*args, **kwargs):
            started.set()
            release.wait(5)
            raise ValueError("fixture execution failure")

        payload = {"instance": self.server.instance}
        headers = {"Authorization": "Bearer test-secret"}
        with patch("pipeline.web.execute", side_effect=fail):
            status, job = self.request("POST", "/api/runs", {"workload": "review.yaml", "mode": "dry-run"})
            self.assertEqual(status, 202, job)
            try:
                self.assertTrue(started.wait(2))
                self.assertEqual(self.request("POST", "/api/shutdown", payload, headers)[0], 409)
                self.assertEqual(self.request("POST", "/api/runs/" + job["id"] + "/resume", {})[0], 409)
            finally:
                release.set()
            detail = self.completed(job["id"])
        self.assertEqual(detail["status"], "failed")
        self.assertTrue(detail["can_resume"])
        self.server.workspace = Workspace(self.root)
        self.assertEqual(self.request("GET", "/api/runs/" + job["id"])[1]["error"], "fixture execution failure")
        self.assertEqual(self.request("POST", "/api/shutdown", payload)[0], 403)
        self.assertEqual(self.request("POST", "/api/shutdown", {"instance": "stale"}, headers)[0], 403)
        self.assertEqual(self.request("POST", "/api/shutdown", payload, headers)[0], 202)

    def test_live_provider_selection_and_resume(self):
        payload = {"workload": "review.yaml", "mode": "live"}
        astra = dict(payload, provider="astra", monthly_token_budget=200)
        key = "fixture-key-only-for-this-run"
        for invalid in [astra, dict(astra, api_key=key, monthly_token_budget=201),
                        dict(astra, api_key=key, monthly_token_budget=True),
                        dict(astra, api_key=key, mode="dry-run"), dict(payload, api_key=key),
                        dict(payload, provider="unknown")]:
            self.assertEqual(self.request("POST", "/api/runs", invalid)[0], 400)
        self.assertEqual(self.request("GET", "/api/workspace")[1]["runs"], [])
        for provider in ("astra", "local"):
            body = dict(astra, api_key=key) if provider == "astra" else dict(payload, provider="local")
            with patch("pipeline.web.execute") as worker:
                status, job = self.request("POST", "/api/runs", body)
                self.assertEqual(status, 202, job)
                detail = self.completed(job["id"])
                run = self.root / ".rp/runs" / job["id"]
                worker.assert_called_once_with(run, "run", astra_api_key=body.get("api_key"))
                self.assertEqual(detail["provider"], provider)
                with closing(sqlite3.connect(run / "state.sqlite3")) as db:
                    config = json.loads(db.execute("SELECT config_json FROM runs").fetchone()[0])
                self.assertEqual(config["provider"], provider)
                self.assertEqual(config["routing"], {stage: [provider] for stage in
                                 ("decompose", "extraction", "experiment_code", "synthesis")})
                self.assertEqual(config["providers"]["astra"]["monthly_token_budget"], body.get("monthly_token_budget", 0))
                if provider == "astra":
                    path = "/api/runs/" + job["id"] + "/resume"
                    self.assertEqual(self.request("POST", path, {})[0], 400)
                    self.assertEqual(self.request("POST", path, {"api_key": "fresh-key"})[0], 202)
                    self.completed(job["id"])
                    worker.assert_called_with(run, "run", astra_api_key="fresh-key")
                    self.assertNotIn(key, json.dumps(detail))
                    for file in run.rglob("*"):
                        if file.is_file():
                            self.assertNotIn(key.encode(), file.read_bytes())
