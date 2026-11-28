import json
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import openai
from pydantic import BaseModel

from pipeline.config import IngestConfig
from pipeline.runtime.background import JobError, wait_for_batch, wait_for_response
from pipeline.runtime.providers import Budget, ProviderUnavailable, Runtime
from pipeline.state import record_ingest


class Answer(BaseModel):
    label: str


def fallback():
    return Answer(label="template")


class ProviderTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.run = self.root / "runs" / "example"
        self.run.mkdir(parents=True)
        record_ingest(self.run / "state.sqlite3", self.run.name, {}, [], {}, [])

    def runtime(self, chain, budget=100, *, dry=False, **extra):
        config = IngestConfig.model_validate({
            "output_dir": self.root, "routing": {"synthesis": chain},
            "providers": {"astra": {"max_output_tokens": 50, "monthly_token_budget": budget}},
            **extra,
        })
        return Runtime(self.run, config, dry)

    def generate(self, runtime):
        return runtime.generate("synthesis", "classify", "corpus", Answer, fallback)

    def transport(self, handle):
        real_client = openai.OpenAI

        def create(**options):
            return real_client(**options, http_client=httpx.Client(transport=httpx.MockTransport(handle)))

        return patch("pipeline.runtime.providers.openai.OpenAI", side_effect=create)

    def test_dry_run_never_connects_and_records_transcript(self):
        rt = self.runtime(["local", "astra"], dry=True)
        with patch("pipeline.runtime.providers.openai.OpenAI", side_effect=AssertionError):
            self.assertEqual(self.generate(rt), fallback())
        log, = (self.run / "artifacts" / "logs").glob("*.json")
        self.assertEqual(json.loads(log.read_bytes())["provider"], "mock")
        self.assertEqual(rt.budget_report()["astra_tokens_used"], 0)

    def test_local_structured_retry_and_uncredentialed_success(self):
        requests = []

        def handle(request):
            payload = json.loads(request.content)
            self.assertEqual(request.url.path, "/v1/chat/completions")
            self.assertTrue(payload["response_format"]["json_schema"]["strict"])
            requests.append(payload)
            answer = "incorrect" if len(requests) == 1 else '<think>abc</think>{"label":"local"}'
            return httpx.Response(200, json={
                "id": "a", "created": 1, "object": "chat.completion", "model": "test",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": answer}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 7, "total_tokens": 19},
            })

        rt = self.runtime(["local"], budget=0, local_retries=1)
        with patch.dict(os.environ, {}, clear=True), self.transport(handle):
            self.assertEqual(self.generate(rt).label, "local")
        self.assertEqual(len(requests), 2)
        self.assertEqual(rt.budget_report()["run_local_tokens"], 38)
        self.assertEqual(rt.budget_report()["run_astra_tokens"], 0)

    def test_premium_cap_and_live_gates(self):
        rt = self.runtime(["astra"], budget=0)
        with patch.dict(os.environ, {"RP_LIVE": "1", "OPENAI_API_KEY": "test"}), self.transport(
                lambda request: self.fail("zero budget dispatched a request")):
            self.assertEqual(self.generate(rt), fallback())
        rt = self.runtime(["astra"])
        with patch.dict(os.environ, {}, clear=True), self.transport(
                lambda request: self.fail("missing credential dispatched a request")):
            self.assertEqual(self.generate(rt), fallback())
        with closing(sqlite3.connect(rt.db)) as db:
            text = " ".join(row[0] for row in db.execute("SELECT description FROM obstacles"))
        self.assertIn("token budget exhausted", text)
        self.assertIn("RP_LIVE", text)

    def test_run_key_is_isolated_and_auth_errors_are_safe_to_store(self):
        original = self.runtime(["astra"])
        key = "ui-only-test-credential"
        scoped = Runtime(self.run, original.config, False, astra_api_key=key)
        requests = []

        def reject(request):
            requests.append(request.url.host)
            self.assertEqual(request.headers["Authorization"], "Bearer " + key)
            return httpx.Response(401, json={"error": {"message": f"Incorrect API key: {key}"}})

        with patch.dict(os.environ, {}, clear=True), self.transport(reject):
            self.assertEqual(self.generate(scoped), fallback())
            self.assertEqual(self.generate(original), fallback())
            self.assertNotIn("OPENAI_API_KEY", os.environ)
        self.assertEqual(requests, ["api.openai.com"])
        for file in self.run.rglob("*"):
            if file.is_file():
                self.assertNotIn(key.encode(), file.read_bytes())
        with closing(sqlite3.connect(scoped.db)) as db:
            messages = str(db.execute("SELECT description FROM obstacles").fetchall())
        self.assertIn("HTTP 401", messages)

    def test_native_ollama_schema_and_usage_across_retries(self):
        bodies = []

        def handle(request):
            self.assertEqual(request.url.path, "/inference/api/chat")
            self.assertNotIn("Authorization", request.headers)
            body = json.loads(request.content)
            bodies.append(body)
            if len(bodies) == 1:
                return httpx.Response(503, json={"error": "busy"})
            return httpx.Response(200, json={
                "done": True, "done_reason": "length" if len(bodies) == 2 else "stop",
                "message": {"content": '{"label":"native"}', "thinking": "separate field"},
                "prompt_eval_count": 10, "eval_count": 4, "prompt_eval_cached_count": 2,
            })

        rt = self.runtime(["local"], budget=0, local_retries=1)
        rt.config.providers.local.protocol = "ollama"
        rt.config.providers.local.base_url = "http://localhost:11434/inference/api/"
        with (patch.dict(os.environ, {}, clear=True),
              httpx.Client(transport=httpx.MockTransport(handle)) as client,
              patch("pipeline.runtime.providers.httpx.post", side_effect=client.post),
              patch("pipeline.runtime.providers.time.sleep") as sleep):
            self.assertEqual(self.generate(rt).label, "native")
        self.assertEqual(len(bodies), 3)
        self.assertIs(bodies[0]["stream"], False)
        self.assertEqual(bodies[0]["format"]["required"], ["label"])
        self.assertEqual(bodies[0]["options"], {"num_ctx": 32768, "num_predict": 4096})
        sleep.assert_called_once_with(1)
        report = rt.budget_report()
        self.assertEqual(report["run_local_tokens"], 28)
        self.assertEqual(report["run_astra_tokens"], 0)
        self.assertEqual(report["stage_usage"][0]["cached_tokens"], 4)

    def test_missing_ollama_model_records_error_then_falls_back(self):
        def handle(request):
            self.assertEqual(str(request.url), "http://localhost:11434/api/chat")
            return httpx.Response(404, json={"error": "model missing"})

        rt = self.runtime(["local"], budget=0)
        rt.config.providers.local.protocol = "ollama"
        with (httpx.Client(transport=httpx.MockTransport(handle)) as client,
              patch("pipeline.runtime.providers.httpx.post", side_effect=client.post) as post):
            self.assertEqual(self.generate(rt), fallback())
        post.assert_called_once()
        records = [json.loads(p.read_bytes()) for p in rt.logs.glob("*.json")]
        failed, = (r for r in records if r["provider"] == "local")
        self.assertEqual(failed["response"]["http_status"], 404)
        self.assertIn("model missing", failed["response"]["body"])

    def test_count_reserve_and_settle_before_next_request(self):
        requests = []

        def handle(request):
            requests.append(request.url.path)
            data = json.loads(request.content)
            self.assertIn("text", data)
            if request.url.path.endswith("/input_tokens"):
                return httpx.Response(200, json={"input_tokens": 45})
            self.assertEqual(data["max_output_tokens"], 50)
            return httpx.Response(200, json={
                "id": "resp_test", "object": "response", "status": "completed", "created_at": 1,
                "model": "test", "output": [{"id": "msg_test", "type": "message", "status": "completed",
                "role": "assistant", "content": [{"type": "output_text", "annotations": [],
                                                 "text": '{"label":"premium"}'}]}],
                "usage": {"input_tokens": 45, "input_tokens_details": {"cached_tokens": 3},
                          "output_tokens": 2, "total_tokens": 47},
            })

        rt = self.runtime(["astra"], budget=100)
        with patch.dict(os.environ, {"RP_LIVE": "1", "OPENAI_API_KEY": "test"}), self.transport(handle):
            self.assertEqual(self.generate(rt).label, "premium")
            self.assertEqual(self.generate(rt), fallback())
        self.assertEqual(requests, ["/v1/responses/input_tokens", "/v1/responses", "/v1/responses/input_tokens"])
        self.assertEqual(rt.budget_report()["astra_tokens_reserved"], 0)
        self.assertEqual(rt.budget_report()["astra_tokens_used"], 47)

    def test_ambiguous_response_keeps_allowance_reserved(self):
        posts = []

        def handle(request):
            if request.url.path.endswith("/input_tokens"):
                return httpx.Response(200, json={"input_tokens": 10})
            posts.append(request.url.path)
            raise httpx.ReadTimeout("unknown outcome")

        rt = self.runtime(["astra"])
        with patch.dict(os.environ, {"RP_LIVE": "1", "OPENAI_API_KEY": "test"}), self.transport(handle):
            self.assertEqual(self.generate(rt), fallback())
            self.assertEqual(self.generate(rt), fallback())
        self.assertEqual(posts, ["/v1/responses"])
        self.assertEqual(rt.budget_report()["astra_tokens_reserved"], 60)

    def test_batch_extraction_matches_custom_id_and_applies_discount(self):
        batch_id = []
        routes = []

        def handle(request):
            route = request.url.path
            routes.append(route)
            if route.endswith("/input_tokens"):
                return httpx.Response(200, json={"input_tokens": 14})
            if route == "/v1/files":
                request_line = next(line for line in request.content.splitlines() if line.startswith(b"{"))
                payload = json.loads(request_line)
                self.assertEqual(payload["method"], "POST")
                self.assertEqual(payload["url"], "/v1/responses")
                self.assertTrue(payload["body"]["text"]["format"]["strict"])
                batch_id.append(payload["custom_id"])
                return httpx.Response(200, json={"id": "file-in", "object": "file"})
            if route == "/v1/batches":
                self.assertEqual(json.loads(request.content)["completion_window"], "24h")
                return httpx.Response(200, json={"id": "b1", "status": "completed", "output_file_id": "file-out"})
            if route == "/v1/files/file-out/content":
                raw = {"status": "completed", "model": "gpt-6.2-astra",
                       "output": [{"type": "message", "content": [{"type": "output_text",
                                                                   "text": '{"label":"group-result"}'}]}],
                       "usage": {"input_tokens": 14, "output_tokens": 5,
                                 "input_tokens_details": {"cached_tokens": 4, "cache_write_tokens": 4,
                                                          "cache_write_tokens_details": {"ttl_12h_tokens": 1,
                                                                                         "ttl_30m_tokens": 3}}}}
                wrong = {"custom_id": "other", "error": "unrelated response"}
                correct = {"custom_id": batch_id[0], "response": {"status_code": 200, "body": raw}}
                return httpx.Response(200, text=json.dumps(wrong) + "\n" + json.dumps(correct))
            self.fail(route)

        rt = self.runtime(["astra"], use_batch=True)
        rt.config.routing["extraction"] = ["astra"]
        with patch.dict(os.environ, {"RP_LIVE": "1", "OPENAI_API_KEY": "test"}), self.transport(handle):
            answer = rt.generate("extraction", "read pages", "page one, page two", Answer, fallback)
        self.assertEqual(answer.label, "group-result")
        self.assertEqual(rt.budget_report()["run_astra_tokens"], 19)
        self.assertEqual(rt.budget_report()["estimated_cost_by_stage"],
                         [{"stage": "extraction", "tier": "batch", "usd": 0.0001498}])
        self.assertEqual(routes, ["/v1/responses/input_tokens", "/v1/files", "/v1/batches",
                                  "/v1/files/file-out/content"])

    def test_thinking_model_increases_output_cap(self):
        def handle(request):
            self.assertEqual(json.loads(request.content)["max_tokens"], 8192)
            return httpx.Response(200, json={
                "choices": [{"finish_reason": "stop", "message": {"content": '{"label":"thinking"}'}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            })

        rt = self.runtime(["local"])
        rt.config.providers.local.is_thinking_model = True
        with self.transport(handle):
            self.assertEqual(self.generate(rt).label, "thinking")

    def test_rate_limit_releases_rejected_ticket_before_bounded_retry(self):
        generation_calls = []

        def handle(request):
            if request.url.path.endswith("/input_tokens"):
                return httpx.Response(200, json={"input_tokens": 40})
            generation_calls.append(request.url.path)
            if len(generation_calls) == 1:
                return httpx.Response(429, json={"error": {"message": "rate limited"}})
            return httpx.Response(200, json={
                "status": "completed", "output": [{"type": "message", "content": [
                    {"type": "output_text", "text": '{"label":"retried"}'}]}],
                "usage": {"input_tokens": 40, "output_tokens": 3},
            })

        rt = self.runtime(["astra"])
        with (patch.dict(os.environ, {"RP_LIVE": "1", "OPENAI_API_KEY": "test"}),
              self.transport(handle), patch("pipeline.runtime.providers.time.sleep") as sleep):
            self.assertEqual(self.generate(rt).label, "retried")
        self.assertEqual(len(generation_calls), 2)
        sleep.assert_called_once_with(1)
        self.assertEqual(rt.budget_report()["astra_tokens_used"], 43)
        self.assertEqual(rt.budget_report()["astra_tokens_reserved"], 0)
        with closing(sqlite3.connect(rt.db)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM obstacles").fetchone()[0], 1)

    def test_only_one_concurrent_run_can_reserve_last_allowance(self):
        path = self.root / "budget.sqlite3"

        def reserve(run):
            try:
                return Budget(path, 100).reserve(run, 80)
            except ProviderUnavailable:
                return None

        with ThreadPoolExecutor(2) as workers:
            tickets = list(workers.map(reserve, ["one", "two"]))
        self.assertEqual(sum(bool(t) for t in tickets), 1)
        self.assertEqual(Budget(path, 100).report()["astra_tokens_remaining"], 20)


class BackgroundTests(unittest.TestCase):
    def test_batch_cancels_at_deadline(self):
        ticks, cancelled = [0], []
        job = SimpleNamespace(id="b1", status="in_progress")

        def cancel(key):
            cancelled.append(key)
            return SimpleNamespace(id=key, status="cancelling")

        with self.assertRaisesRegex(JobError, "deadline"):
            wait_for_batch(job, lambda key, **kwargs: job, cancel, timeout=12,
                           clock=lambda: ticks[0], sleep=lambda n: ticks.__setitem__(0, ticks[0] + n))
        self.assertEqual(cancelled, ["b1"])
        self.assertEqual(ticks[0], 12)

    def test_stuck_response_cancel_and_single_resubmit(self):
        ticks, submitted, cancelled, observed = [0], [], [], []

        def submit():
            job = SimpleNamespace(id=str(len(submitted)), status="queued")
            submitted.append(job)
            return job

        def cancel(key):
            cancelled.append(key)
            return SimpleNamespace(id=key, status="cancelled")

        with self.assertRaisesRegex(JobError, "both submissions"):
            wait_for_response(submit, lambda key: submitted[-1], cancel, window="2h",
                              observe=lambda job, msg: observed.append(msg), clock=lambda: ticks[0],
                              sleep=lambda seconds: ticks.__setitem__(0, ticks[0] + seconds),
                              poll_seconds=86400)
        self.assertEqual(cancelled, ["0", "1"])
        self.assertEqual(len(observed), 2)
        self.assertEqual(ticks[0], 21600)
