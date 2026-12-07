"""Structured model calls with per-run provenance and workspace-wide Astra admission."""

import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TypeVar

import httpx
import openai
from pydantic import BaseModel

from ..config import IngestConfig
from .background import JobError, wait_for_batch, wait_for_response


T = TypeVar("T", bound=BaseModel)


class ProviderUnavailable(RuntimeError):
    pass


class InputCount(openai.BaseModel):
    input_tokens: int


class Budget:
    """One SQLite file shared by every run in an output directory."""

    def __init__(self, path: Path, cap: int):
        self.path = path
        self.cap = cap
        with closing(sqlite3.connect(path, timeout=30)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS reservations (
                    id TEXT PRIMARY KEY, month TEXT NOT NULL, run_id TEXT NOT NULL,
                    tokens INTEGER NOT NULL CHECK (tokens >= 0),
                    actual INTEGER CHECK (actual >= 0)
                )
            """)

    @staticmethod
    def month():
        return datetime.now(timezone.utc).strftime("%Y-%m")

    @staticmethod
    def totals(db, month):
        # A job accepted before midnight can still be running next month.
        return db.execute("""
            SELECT COALESCE(SUM(CASE WHEN month=? THEN actual END),0),
                   COALESCE(SUM(CASE WHEN actual IS NULL THEN tokens END),0)
            FROM reservations
        """, (month,)).fetchone()

    def reserve(self, run_id: str, amount: int) -> str:
        if amount < 1:
            raise ValueError("Reservation must be positive")
        month = self.month()
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            used, held = self.totals(db, month)
            if used + held + amount > self.cap:
                raise ProviderUnavailable(
                    f"Astra monthly budget has {max(0, self.cap - used - held)} tokens available; "
                    f"request requires a reservation of {amount}"
                )
            key = uuid.uuid4().hex
            db.execute("INSERT INTO reservations VALUES (?,?,?,?,NULL)", (key, month, run_id, amount))
        return key

    def settle(self, key: str, actual: int):
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            db.execute("UPDATE reservations SET actual=? WHERE id=? AND actual IS NULL", (actual, key))

    def report(self) -> dict:
        month = self.month()
        with closing(sqlite3.connect(self.path, timeout=30)) as db:
            used, held = self.totals(db, month)
        return {"month_utc": month, "monthly_token_budget": self.cap,
                "astra_tokens_used": used, "astra_tokens_reserved": held,
                "astra_tokens_remaining": max(0, self.cap - used - held)}


def _usage(response: dict) -> tuple[int, int, int] | None:
    usage = response.get("usage") or {}
    inputs = usage.get("input_tokens", usage.get("prompt_tokens", response.get("prompt_eval_count")))
    outputs = usage.get("output_tokens", usage.get("completion_tokens", response.get("eval_count")))
    if type(inputs) is not int or type(outputs) is not int or min(inputs, outputs) < 0:
        return None
    details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details") or {}
    cached = details.get("cached_tokens", response.get("prompt_eval_cached_count", 0))
    return inputs, cached if type(cached) is int and 0 <= cached <= inputs else 0, outputs


def _ollama_chat(provider, body):
    # Accept a server root, a reverse-proxy prefix, or an existing /v1 or /api base.
    base = provider.base_url.rstrip("/").removesuffix("/v1").removesuffix("/api")
    key = os.getenv("RP_LOCAL_API_KEY")
    response = httpx.post(base + "/api/chat", json=body,
                          headers={"Authorization": f"Bearer {key}"} if key else {},
                          timeout=getattr(provider, "timeout_seconds", 120))
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError("Ollama returned an invalid chat response")
    return data


def _blockers(value) -> list[str]:
    if isinstance(value, str):
        return [m.group(1).strip() for m in re.finditer(
            r"(?im)^## Obstacles[ \t]*\r?\n([\s\S]*?)(?=\n## |\Z)", value
        ) if m.group(1).strip().lower() not in {"", "none", "none."}]
    if isinstance(value, (list, dict)):
        items = value.values() if isinstance(value, dict) else value
        return [entry for item in items for entry in _blockers(item)]
    return []


def _cost_nanodollars(request, response, tier):
    """2026-11 Astra list prices. Unknown usage/model never implies zero cost."""
    usage = _usage(response)
    if request.get("model") != "gpt-6.2-astra" or usage is None:
        return None
    inputs, cached, outputs = usage
    details = response["usage"].get("input_tokens_details") or {}
    writes = details.get("cache_write_tokens", 0)
    write_detail = details.get("cache_write_tokens_details") or {}
    long_writes = write_detail.get("ttl_12h_tokens", 0)
    if not 0 <= long_writes <= writes <= inputs - cached:
        return None
    # Rate per token in billionths of a US dollar (no binary rounding).
    input_cost = ((inputs - cached - writes) * 8000 + cached * 400
                  + (writes - long_writes) * 10000 + long_writes * 20000)
    if inputs > 272000:
        input_cost *= 2
    output_cost = outputs * (60000 if inputs > 272000 else 40000)
    percentage = {"batch": 50, "2h": 70, "8h": 60, "standard": 100}[tier]
    return (input_cost + output_cost) * percentage // 100


class Runtime:
    def __init__(self, run: Path, config: IngestConfig, dry_run: bool, *, astra_api_key: str | None = None):
        self.run, self.config, self.dry_run = Path(run), config, dry_run
        self._astra_api_key = astra_api_key
        self.db = self.run / "state.sqlite3"
        self.logs = self.run / "artifacts" / "logs"
        self.logs.mkdir(parents=True, exist_ok=True)
        self.budget = Budget(config.output_dir / "budget.sqlite3",
                             getattr(config.providers.astra, "monthly_token_budget", 0))
        with closing(sqlite3.connect(self.db, timeout=30)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS call_costs (
                    source TEXT PRIMARY KEY, stage TEXT NOT NULL, tier TEXT NOT NULL,
                    estimated_usd_nanodollars INTEGER NOT NULL
                )
            """)

    def _record(self, stage, provider, request, response=None, error=None, issues=()):
        response = {} if response is None else response
        issues = list(dict.fromkeys([*issues, *_blockers(response), *([error] if error else [])]))
        data = {"call_id": uuid.uuid4().hex, "stage": stage, "provider": provider,
                "request": request, "response": response, "error": error, "obstacles": issues}
        blob = json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8")
        digest = hashlib.sha256(blob).hexdigest()
        path = self.logs / f"{digest}.json"
        # Publish only complete blobs, so the audit can read concurrently.
        with NamedTemporaryFile(dir=self.logs, delete=False) as handle:
            tmp = Path(handle.name)
            try:
                handle.write(blob)
            except BaseException:
                handle.close()
                tmp.unlink(missing_ok=True)
                raise
        try:
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
        relative = path.relative_to(self.run).as_posix()
        inputs, cached, outputs = _usage(response) or (0, 0, 0)
        tier = request.get("extra_body", {}).get("background_options", {}).get("completion_window", "standard")
        if provider == "astra" and self.config.use_batch and stage == "extraction":
            tier = "batch"
        cost = _cost_nanodollars(request, response, tier) if provider == "astra" else None
        with closing(sqlite3.connect(self.db, timeout=30)) as db, db:
            db.execute("INSERT INTO artifacts(run_id,sha256,path,kind,produced_by) VALUES(?,?,?,?,?)",
                       (self.run.name, digest, relative, "transcript", stage))
            db.execute("""
                INSERT INTO token_ledger(run_id,stage,provider,source,input_tokens,cached_tokens,output_tokens)
                VALUES(?,?,?,?,?,?,?)
            """, (self.run.name, stage, provider, relative, inputs, cached, outputs))
            db.executemany("""
                INSERT INTO obstacles(run_id,stage,source,description,detected_by) VALUES(?,?,?,?,'provider')
            """, [(self.run.name, stage, relative, message) for message in issues])
            if cost is not None:
                db.execute("INSERT INTO call_costs VALUES(?,?,?,?)", (relative, stage, tier, cost))

    def budget_report(self) -> dict:
        with closing(sqlite3.connect(self.db, timeout=30)) as db:
            rows = db.execute("""
                SELECT stage,provider,SUM(input_tokens),SUM(cached_tokens),SUM(output_tokens)
                FROM token_ledger WHERE run_id=? GROUP BY stage,provider ORDER BY stage,provider
            """, (self.run.name,)).fetchall()
            costs = db.execute("""
                SELECT stage,tier,SUM(estimated_usd_nanodollars)
                FROM call_costs GROUP BY stage,tier ORDER BY stage,tier
            """).fetchall()
        keys = ["stage", "provider", "input_tokens", "cached_tokens", "output_tokens"]
        return {**self.budget.report(), "stage_usage": [dict(zip(keys, row)) for row in rows],
                "metered_equivalent_usd": sum(row[2] for row in costs) / 1_000_000_000,
                "estimated_cost_by_stage": [{"stage": stage, "tier": tier, "usd": cost / 1_000_000_000}
                                            for stage, tier, cost in costs],
                "run_astra_tokens": sum(r[2] + r[4] for r in rows if r[1] == "astra"),
                "run_local_tokens": sum(r[2] + r[4] for r in rows if r[1] == "local")}

    def _client(self, name):
        provider = getattr(self.config.providers, name)
        if name == "local":
            return openai.OpenAI(base_url=getattr(provider, "base_url", "http://localhost:11434/v1"),
                                 api_key=os.getenv("RP_LOCAL_API_KEY") or "local",
                                 max_retries=0, timeout=getattr(provider, "timeout_seconds", 120))
        if self.budget.report()["astra_tokens_remaining"] <= 0:
            raise ProviderUnavailable("Astra monthly token budget exhausted")
        key = self._astra_api_key
        if key is None and os.getenv("RP_LIVE") == "1":
            key = os.getenv("OPENAI_API_KEY")
        if not key:
            raise ProviderUnavailable("Astra requires RP_LIVE=1 and OPENAI_API_KEY")
        return openai.OpenAI(base_url="https://api.openai.com/v1", api_key=key,
                             max_retries=0, timeout=getattr(provider, "timeout_seconds", 120))

    def _premium(self, client, stage, body):
        # Count the exact input including the response schema before dispatch.
        count_body = {k: body[k] for k in ("model", "instructions", "input", "text", "reasoning")}
        count = client.post("/responses/input_tokens", cast_to=InputCount, body=count_body).input_tokens
        if type(count) is not int or count < 0:
            raise ProviderUnavailable("Astra returned an invalid input count")
        provider = self.config.providers.astra
        if count > min(922000, self.config.context_budget_tokens, provider.context_window - body["max_output_tokens"]):
            raise ProviderUnavailable("Astra request exceeds the configured input allowance")
        allowance = count + body["max_output_tokens"]
        if stage == "extraction" and self.config.use_batch:
            return self._batch(client, body, allowance)
        bg = self.config.background
        background = bg.enabled and bg.expected_duration_min > bg.threshold_min
        window = bg.completion_window
        if background:
            body.update(background=True, service_tier="default", stream=False,
                        extra_body={"background_options": {"completion_window": window}})
        ticket = None

        def submit():
            nonlocal ticket
            ticket = self.budget.reserve(self.run.name, allowance)
            try:
                return client.responses.create(**body)
            except openai.APIStatusError as exc:
                # 4xx rejection did not start a billable model run.
                if 400 <= exc.status_code < 500 and exc.status_code != 408:
                    self.budget.settle(ticket, 0)
                raise

        def settle(response):
            raw = response.model_dump(mode="json", exclude_none=True)
            usage = _usage(raw)
            if usage is not None:
                self.budget.settle(ticket, usage[0] + usage[2])
            return raw

        def observe(response, message):
            self._record(stage, "astra", body, settle(response), error=message)

        def retrieve(response_id, *, timeout):
            try:
                return client.responses.retrieve(response_id, timeout=timeout)
            except openai.APIError as exc:
                # The accepted job is still potentially live. Never start a new one.
                raise JobError(f"Unable to retrieve accepted background job {response_id}: {exc}") from exc

        def cancel(response_id):
            try:
                return client.responses.cancel(response_id)
            except openai.APIError as exc:
                raise JobError(f"Cancellation unconfirmed for {response_id}: {exc}") from exc

        if background:
            response = wait_for_response(submit, retrieve, cancel,
                                         window=window, observe=observe)
        else:
            response = submit()
        return settle(response)

    def _batch(self, client, body, allowance):
        # Each structured group is one line. A group can contain multiple source records.
        ticket = self.budget.reserve(self.run.name, allowance)
        line = {"custom_id": ticket, "method": "POST", "url": "/v1/responses", "body": body}
        content = (json.dumps(line, ensure_ascii=False) + "\n").encode()
        try:
            uploaded = client.files.create(file=("extraction.jsonl", content, "application/jsonl"),
                                           purpose="batch")
        except openai.APIError:
            self.budget.settle(ticket, 0)  # No model request submitted yet.
            raise
        try:
            job = client.batches.create(input_file_id=uploaded.id, endpoint="/v1/responses",
                                        completion_window="24h", metadata={"run_id": self.run.name})
        except openai.APIStatusError as exc:
            if 400 <= exc.status_code < 500 and exc.status_code != 408:
                self.budget.settle(ticket, 0)
            raise
        try:
            job = wait_for_batch(job, client.batches.retrieve, client.batches.cancel, timeout=24*3600)
            if job.status == "failed":  # Documented input-validation failure.
                self.budget.settle(ticket, 0)
            for file_id in (job.output_file_id, job.error_file_id):
                if not file_id:
                    continue
                for row in client.files.content(file_id).text.splitlines():
                    entry = json.loads(row)
                    if entry.get("custom_id") != ticket:
                        continue
                    reply = entry.get("response") or {}
                    raw = reply.get("body") or {}
                    usage = _usage(raw)
                    if usage is not None:
                        self.budget.settle(ticket, usage[0] + usage[2])
                    if reply.get("status_code") != 200:
                        message = entry.get("error") or raw.get("error") or "unknown batch item failure"
                        raw.update(status="failed", error=message)
                    raw["batch_id"] = job.id
                    raw["batch_request_id"] = ticket
                    return raw
            raise JobError(f"Batch {job.id} ended as {job.status} without a result for request {ticket}: {job.errors}")
        except openai.APIError as exc:
            raise JobError(f"Unable to retrieve accepted batch {job.id}: {exc}") from exc

    def input_allowance(self, name: str) -> int:
        """Largest serialized request, in bytes, that fits the configured input bound."""
        provider = getattr(self.config.providers, name)
        if name == "local":
            cap = max(provider.max_output_tokens, 8192) if provider.is_thinking_model else provider.max_output_tokens
            return min(provider.context_window // 2, provider.context_window - cap,
                       self.config.context_budget_tokens)
        return min(922000, self.config.context_budget_tokens)

    def _request(self, stage, name, system, prompt, schema, validator):
        provider = getattr(self.config.providers, name)
        json_schema = openai.pydantic_function_tool(schema)["function"]["parameters"]
        format_spec = {"name": schema.__name__, "schema": json_schema, "strict": True}
        if name == "local":
            cap = max(provider.max_output_tokens, 8192) if provider.is_thinking_model else provider.max_output_tokens
            body = {"model": provider.model, "messages": [{"role": "system", "content": system},
                                                          {"role": "user", "content": prompt}]}
            if provider.protocol == "ollama":
                body.update(format=json_schema, stream=False,
                            options={"num_ctx": provider.context_window, "num_predict": cap})
            else:
                body.update(max_tokens=cap, response_format={"type": "json_schema", "json_schema": format_spec})
        else:
            body = {"model": getattr(provider, "model", "gpt-6.2-astra"),
                    "instructions": system, "input": prompt,
                    "max_output_tokens": min(provider.max_output_tokens, 128000),
                    "reasoning": {"effort": getattr(self.config, "effort", "high")},
                    "text": {"format": {"type": "json_schema", **format_spec}}}
        raw = {}
        issues = []
        try:
            if name == "local":
                if not provider.supports_json_schema:
                    raise ProviderUnavailable("Local provider does not support schema enforcement")
                if len(json.dumps(body, ensure_ascii=False).encode()) > self.input_allowance(name):
                    raise ProviderUnavailable("Local request exceeds conservative UTF-8 context allowance")
                if provider.protocol == "ollama":
                    raw = _ollama_chat(provider, body)
                    if raw.get("error"):
                        raise ProviderUnavailable(f"Ollama error: {raw['error']}")
                    if raw.get("done") is not True or raw.get("done_reason") not in (None, "stop"):
                        raise ValueError(f"Incomplete Ollama response ({raw.get('done_reason')})")
                    message = raw.get("message")
                    if not isinstance(message, dict) or not isinstance(message.get("content"), str):
                        raise ValueError("Ollama response is missing message.content")
                    content = message["content"]
                else:
                    with self._client(name) as client:
                        result = client.chat.completions.create(**body)
                    raw = result.model_dump(mode="json", exclude_none=True)
                    if not result.choices or result.choices[0].finish_reason != "stop":
                        raise ValueError("Local provider returned an incomplete response")
                    content = result.choices[0].message.content or ""
                content = re.sub(r"^\s*(?:<think>[\s\S]*?</think>\s*)+", "", content)
            else:
                with self._client(name) as client:
                    raw = self._premium(client, stage, body)
                if raw.get("status") != "completed":
                    raise ValueError(f"Astra response ended with status {raw.get('status')}: {raw.get('error')}")
                content = "".join(part["text"] for item in raw.get("output", [])
                                  if item.get("type") == "message" for part in item.get("content", [])
                                  if part.get("type") == "output_text")
            if _usage(raw) is None:
                issues.append(f"{name} returned no token usage")
            value = schema.model_validate_json(content)
            issues.extend(_blockers(value.model_dump(mode="json")))
            if validator and validator(value) is False:
                raise ValueError("Stage validator rejected the response")
        except (openai.APIError, httpx.HTTPError, ValueError, ProviderUnavailable, JobError) as exc:
            # Provider error bodies may echo the credential, including masked fragments.
            status_error = exc if isinstance(exc, openai.APIStatusError) else exc.__cause__
            if name == "astra" and isinstance(status_error, openai.APIStatusError):
                self._record(stage, name, body, {"http_status": status_error.status_code},
                             f"Astra HTTP {status_error.status_code}", issues)
                if isinstance(exc, JobError):
                    raise JobError(f"Astra job update failed (HTTP {status_error.status_code})") from None
                raise
            if isinstance(exc, openai.APIStatusError) and not raw:
                raw = {"http_status": exc.status_code, "body": exc.body}
            elif isinstance(exc, httpx.HTTPStatusError):
                raw = {"http_status": exc.response.status_code, "body": exc.response.text}
            self._record(stage, name, body, raw, str(exc), issues)
            raise
        self._record(stage, name, body, raw, issues=issues)
        return value

    def generate(self, stage: str, system: str, prompt: str, schema: type[T],
                 fallback: Callable[[], T], validator: Callable | None = None) -> T:
        routing = getattr(self.config, "routing", {}) or {}
        chain = routing.get(stage, ["local", "astra"])
        if self.dry_run:
            chain = []
        failures = []
        if not self.dry_run and stage == "decompose" and getattr(self.config, "orchestration", "manual") == "native":
            self._record(stage, "routing", {}, error="Native subagents lack an aggregate input token bound; using manual orchestration")
        for name in chain:
            if name not in {"local", "astra"}:
                continue
            retries = getattr(self.config, "local_retries", 2) if name == "local" else 0
            validation_attempts = transport_attempts = 0
            instruction = system
            while True:
                try:
                    return self._request(stage, name, instruction, prompt, schema, validator)
                except (openai.APIStatusError, httpx.HTTPStatusError) as exc:
                    status = exc.response.status_code
                    if status == 429 or status >= 500:
                        if transport_attempts < 3:
                            time.sleep(2 ** transport_attempts)
                            transport_attempts += 1
                            continue
                    failures.append(f"{name}: HTTP {status}")
                except ValueError as exc:
                    if validation_attempts < retries:
                        instruction = system + "\nPrevious output failed validation. Return a fresh schema-valid result."
                        validation_attempts += 1
                        continue
                    failures.append(f"{name}: validation failed ({exc})")
                except (openai.APIError, httpx.RequestError, ProviderUnavailable, JobError) as exc:
                    failures.append(f"{name}: {exc}")
                break
        value = schema.model_validate(fallback())
        if validator and validator(value) is False:
            raise ValueError(f"{stage}: deterministic fallback failed validation")
        self._record(stage, "mock" if self.dry_run else "template", {"system": system, "input": prompt},
                     value.model_dump(mode="json"), issues=failures)
        return value
