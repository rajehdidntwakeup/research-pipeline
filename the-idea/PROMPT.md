# PROMPT — Autonomous Science/Research Pipeline

---

## 1. Mission

Build `research-pipeline` (short name `rp`): a Python CLI that runs an autonomous, multi-stage research workflow on top of an **LLM provider layer** — a local LLM by default, GPT-6.2 Astra via the OpenAI Responses API as a budgeted premium resource (section 2.5).

The pipeline ingests a corpus (papers, datasets, code), decomposes the research question into independent hypotheses, runs real experiments (code executed in a sandbox), synthesizes a cited report, and — the actual product — runs a **verification layer**: replication passes, deterministic recomputation, and an obstacle ledger that counteracts Astra's known failure modes.

Design philosophy: **generation is commodity, verification is the product.** Every stage produces checkable artifacts. Nothing is trusted because the model said so.

Three build constraints define the project:

1. **Unlimited Codex + Astra applies to BUILD TIME only.** Development, iteration, and testing with Codex and GPT-6.2 Astra are unmetered. **Runtime is not: the deployed pipeline has very limited Astra access.** The pipeline runs local-first — a local LLM does the default work, Astra is a hard-budgeted premium resource spent only where it demonstrably changes outcomes. See section 2.5.
2. **The pipeline must complete end-to-end with zero Astra tokens.** Local-only operation is a first-class mode with a declared quality-degradation report, not an error path.
3. **Astra's known weaknesses are first-class requirements, not footnotes.** Section 7 lists each researched failure mode with its countermeasure. Implement all of them.

---

## 2. Ground truth: GPT-6.2 Astra (verified)

All of the following is documented as of the Nov 17, 2026 launch. Re-verify anything older than 30 days before relying on it.

**Identity**
- Model ID: `gpt-6.2-astra`. Chat Completions and Responses API both supported; **use Responses API** (required for tools and multi-agent).
- Context: 1,050,000 total; max input 922,000; max output 128,000.
- Knowledge cutoff: May 18, 2026. Anything later must come from `web_search`.
- Input: text + image. Output: text only. No audio/video, no Realtime, no Assistants API.
- Fine-tuning: **not supported.** All behavioral adaptation is prompts/skills only. This is why section 5 exists.
- Reasoning effort: five levels, `low` → `max`. Effort `none` is rejected by the API.

**Built-in tools (Responses API)**
`web_search`, `file_search`, `image_generation`, `code_interpreter`, `hosted_shell`, `apply_patch`, `skills`, `computer_use`, `mcp`, `tool_search`.

**Multi-agent (public beta)**
The root agent can spawn a tree of subagents within one request. Subagents share the request's model and tool set. The exact enablement parameter is beta and moves — verify against current docs; one published guide describes it as a `multi_agent.enabled`-style flag on the request. **The pipeline must work in two modes:**
- `orchestration: "native"` — the multi-agent beta does decomposition/parallelism inside one request.
- `orchestration: "manual"` — our code issues one Responses call per subagent and synthesizes results itself.

Manual mode is the fallback and the test harness default; it must be feature-complete, not a stub.

**Background mode (public beta, Responses API)**
- `background: true` plus a completion window: `"2h"` (~30% discount) or `"8h"` (~40% discount). `"soonest"`/default window uses regular limits.
- Discounted windows require Standard processing (`service_tier: "default"` or `"auto"` that resolves to Standard) and **no streaming**.
- Retrieve via polling `GET /v1/responses/{id}` (status goes `queued` → `in_progress` → done) or via webhook.
- Cancellation: `POST /v1/responses/{id}/cancel`.
- Community bug reports (Sept 2026) describe requests stuck in `queued` indefinitely. The poller must therefore have a hard timeout, a cancel, and one resubmit. See section 8.

**Batch API**
50% off Standard, up to 50,000 requests / 200 MB per batch. Use for stateless bulk steps (claim extraction over a sharded corpus).

**Pricing hygiene (matters if the pipeline ever runs on a metered key)**
- Cached input is ~20x cheaper than uncached. Keep the stable prefix (system prompt, corpus, instructions) first in the request; keep per-run variables last.
- Requests with more than 272K input tokens pay doubled input rates and 1.5x output — shard large corpora deliberately, not accidentally.
- Cache writes cost extra and persist 30 min (12 h tier available); batch republishing is not free.

**Benchmarks that justify this design** (why Astra, why this pipeline shape)
- Terminal-Bench-Science 0.1 (scientific work in a terminal): 77.1%, +9 over GPT-6 Astra, ~$7.15/task at max effort.
- Vals Science Index v1 (interpret biological data, design experiments, infer simulated systems): 68.4%, first of 27 models.
- "High" on OpenAI's AI Self-improvement scale — the model is rated as materially accelerating AI research itself.
- AA-AnalystAgent headline metric is **pass^5** (correct on all 5 independent attempts). Adopt the same standard: no result ships on one good run.

**Known failure modes** — see section 7. These are documented behaviors, not speculation.

---

## 2.5 LLM provider layer: local-first runtime

**The access reality.** Unlimited Codex + GPT-6.2 Astra covers **building** this pipeline — development, testing, iteration. Once deployed, Astra access is **very limited**. Runtime design therefore:

- Default provider: **local LLM** — Ollama, LM Studio, llama.cpp server, vLLM; anything OpenAI-compatible.
- Astra = premium escalation resource under a hard token budget, spent only where it demonstrably changes outcomes.
- The example workload must complete end-to-end with **zero Astra tokens**, at declared lower quality.

**Provider abstraction.** No stage talks to a model directly; all calls go through one provider layer:

```python
class ProviderDescriptor(BaseModel):
    name: str
    base_url: str
    model: str
    context_window: int          # local: often 32K-128K, NOT 1.05M
    max_output_tokens: int
    supports_json_schema: bool   # e.g. Ollama structured outputs
    supports_images: bool
    is_thinking_model: bool
```

Every stage reads its budgets — sharding size, output caps — from the **active provider's descriptor**, never from Astra-specific globals. The 600K context budget applies to Astra only; a local 32K provider shards the same corpus smaller and makes more, cheaper calls.

**Per-stage routing.** Config declares a chain per stage: `primary -> fallback`. Escalation to Astra happens only after local attempts fail mechanical validators (`local_retries`, default 2) **and** budget remains. Every escalation is a token-ledger row.

| Stage | Local LLM | Astra (budgeted) | Code-only (always, any provider) |
|---|---|---|---|
| Corpus parsing, manifest, token counts | — | — | yes |
| Extraction assist (messy tables, scanned pages) | yes, schema-enforced | yes, better | yes — deterministic parsers run first |
| Decomposition into briefs | yes — fills profile `decomposition_templates` (slot-filling, constrained) | yes — free-form | yes — template fallback with zero LLM |
| Experiment code writing | yes — attempts gated by validators (result.json schema, seed rule, exit codes) | yes — escalation after repeated validator failures | — |
| Synthesis / report prose | yes | yes — polish if budget | yes — evidence tables assembled by code |
| Verify: recompute, trace, pass^5 math, variance, overlap, ledger audit | yes — adapts per-profile verifier code templates | yes — novel checks | yes — all pass/fail math is pure code |

**Budget ledger.** `monthly_token_budget` hard cap on Astra tokens. Calls check remaining budget before dispatch; a stage that would exceed it degrades to local or template and records an obstacle. **A run must never fail because Astra ran out — it degrades.** The run report always shows Astra spend vs cap next to local token counts.

**Replication economics flip.** pass^5 replication is expensive on metered Astra and **free on local hardware**. `replication_n` default 5 applies everywhere; local-only runs may raise it (`replication_n_local`, default 8). More replication is how weaker per-attempt quality is bought back — the pass^5 standard replaces the missing Astra ability.

**Verified local-model quirks — build these in:**
- Thinking/reasoning models need high output caps (`num_predict`/`max_tokens` >= 8192) or they truncate mid-thought; "think off" flags are unreliable — reasoning leaks into output or is silently ignored. If `is_thinking_model`, the provider layer sets output caps accordingly and strips `think` blocks from transcripts before parsing.
- Structured output via server-side JSON-schema enforcement (e.g. Ollama `format`), never "please output JSON" prompting. Invalid JSON -> retry with re-prompt, max 2, then obstacle.
- Small-context providers drift on very long prompts: keep each local stage's prompt under half its context window; pass corpus content as extracted artifacts, never raw bulk.

---

## 3. Architecture

```
                ┌──────────────────────────────────────────────┐
                │                rp CLI + config                │
                └───────────────┬──────────────────────────────┘
                                │
        ┌───────────────────────┼───────────────────────┐
        │                       │                       │
   [1] INGEST             [2] HYPOTHESIZE          [3] EXPERIMENT
   load corpus      →     decompose RQ into    →   subagents run code
   parse & shard          bounded subagent         in sandbox, N=5
   token accounting       briefs (native or         seeds each, capture
   stable prefix          manual multi-agent)       artifacts + logs
        │                       │                       │
        └───────────────────────┼───────────────────────┘
                                │
                      [4] SYNTHESIZE
                      merge evidence, write
                      cited report, resolve conflicts
                                │
                      [5] VERIFY  ← the product
                      pass^5 consensus + variance table
                      deterministic recompute of every figure
                      obstacle ledger audit
                      hallucination gate (claim → source trace)
                                │
                      artifacts/  +  report.md  +  run report
```

**Components**

| Component | Responsibility |
|---|---|
| `rp ingest` | Corpus loading, parsing, sharding, token accounting |
| `rp plan` | Hypothesis generation, brief writing, dedup, overlap check |
| `rp run` | Experiment execution loop, sandboxing, replication |
| `rp verify` | Replication analysis, recompute, ledger audit |
| `rp report` | Final synthesis with citations and variance tables |
| Orchestrator | Astra at `max` effort; decomposes, assigns, synthesizes |
| Subagents | Astra (native beta) or separate calls (manual mode); one bounded brief each |
| Runner | Local Docker sandbox (primary) or `code_interpreter`/`hosted_shell` (fallback); executes experiment code deterministically |
| State store | SQLite: runs, hypotheses, experiments, artifacts, token ledger, obstacle ledger |
| Artifact store | Content-addressed files on disk (`sha256` names) |

**State model (SQLite tables)**

- `runs(id, config_json, status, started_at, finished_at)`
- `hypotheses(id, run_id, brief, status, overlap_keys)`
- `experiments(id, hypothesis_id, seed, attempt, status, exit_code, artifact_ids)`
- `artifacts(id, sha256, path, kind, produced_by)`
- `claims(id, run_id, text, source_ref, verified, recompute_result)`
- `token_ledger(run_id, stage, input_tokens, cached_tokens, output_tokens)`
- `obstacles(id, run_id, stage, description, detected_by, resolved)`

Every stage transition is a checkpoint. A crashed run must resume from the last completed stage, not restart.

---

## 4. Stage specifications

### 4.1 INGEST

**Input:** a corpus directory (PDFs, markdown, text, CSVs, code files) plus an optional dataset directory.

**Requirements:**

1. Parse PDFs to text with page markers preserved (`[p. 12]` style), so every extracted claim can carry a page-level citation. Do not use Astra's vision for text extraction unless a PDF has no text layer; in that case flag the file for OCR fallback and record it in the obstacle ledger.
2. Compute token counts per document (tiktoken or API count). Produce a **corpus manifest**: per-file tokens, cumulative tokens, shard assignment.
3. Shard to stay under the input budget. Default budget: **600K input tokens per request** (headroom under the 922K cap; also under the 272K long-context rate-doubling line only if sharded smaller — make budget a config value `context_budget`, default 600_000, and warn if a single shard exceeds 272K on metered keys).
4. Shard along document boundaries when possible; a single document larger than the budget gets split with a mandatory overlap of its table of contents/abstract.
5. Build the **stable prefix**: system prompt → corpus shard → task instructions. Per-run variables (question, seed) go last. This maximizes cache hits.
6. Batch mode: claim extraction over shards uses the Batch API when `use_batch: true` and the step is stateless.
7. Output: `artifacts/manifest.json`, parsed text in `artifacts/corpus/`, token accounting rows in `token_ledger`.

### 4.2 HYPOTHESIZE

**Input:** the research question (RQ), the corpus manifest, and the ingest artifacts.

**Requirements:**

1. The orchestrator (prompt in section 5.1) decomposes the RQ into subagent briefs. Each brief must be: bounded (one question), non-overlapping (explicit `overlap_keys` — the files/topics it may touch), and self-contained (minimum sufficient context, no reliance on other subagents' state).
2. Reject briefs that fail a mechanical overlap check: two briefs whose `overlap_keys` intersect more than 25% get merged or split before dispatch. The code performs this check, not the model.
3. Dedup: semantically duplicate hypotheses (embedding similarity or exact-topic match) collapse into one brief. Simple, auditable rule first (topic + corpus slice match); do not add an embedding dependency unless dedup demonstrably fails.
4. Cap subagent count (`max_subagents`, default 12). More parallelism than this correlates with the drift failure mode (section 8).
5. In native mode, one request carries the whole subagent tree. In manual mode, the code dispatches one Responses call per brief, optionally via Batch, then synthesizes.
6. Output: rows in `hypotheses`, brief files in `artifacts/briefs/`.

### 4.3 EXPERIMENT

**Input:** briefs. Subagents receive their brief and write experiment code.

**Requirements:**

1. **Sandbox first.** Experiment code runs in a local Docker container (configurable image, default `python:3.12-slim` plus a user-provided `requirements.txt`), with: CPU/memory caps, no network by default (`network: false`), a mounted read-only input dir, and a mounted output dir for artifacts. Deterministic seeds injected by the runner, not chosen by the model.
2. **Fallback runner.** If Docker is unavailable (`runner: "api"`), experiments run via `code_interpreter`/`hosted_shell` tools. Determinism guarantees weaken in this mode; the run report must say so.
3. Each experiment runs **N times with different seeds** (`replication_n`, default 5 — the pass^5 standard). Identical code, different seed. All outputs kept, keyed by attempt.
4. Per-attempt wall-clock cap (`subagent_timeout`, default 45 minutes). This encodes the researched ~2-hour drift point with margin.
5. Capture for every attempt: full stdout/stderr, exit code, produced artifacts (hash-registered), and a structured `result.json` the code itself must write (findings as typed fields, not prose).
6. Long-running steps: if a step's expected duration exceeds `background_threshold` (default 30 min), dispatch through background mode with `completion_window: "8h"`, no streaming, and the poller from section 6.
7. Every non-zero exit, timeout, empty output, or missing expected artifact is **an obstacle**: logged to `obstacles` immediately, with `detected_by: "runner"`.
8. Output: rows in `experiments` + `artifacts`, obstacles.

### 4.4 SYNTHESIZE

**Input:** all experiment results, the corpus, and the claims table.

**Requirements:**

1. The orchestrator merges results, resolves conflicts explicitly (documented in the report's "Conflicts" section — conflicting findings are reported as conflicting, never averaged away), and writes the report.
2. **Citation enforcement:** every factual claim in the report must carry a source reference of the form `[source_id, p. N]` or `[experiment_id, attempt]`. A claim with no reference is auto-flagged, not silently kept.
3. Report structure: executive summary → methods → findings per hypothesis (with replication variance) → conflicts → limitations → evidence table (claim → source → verification status).
4. Numbers in prose must match the computed numbers in `result.json` files exactly. The verifier re-checks this (4.5.3).
5. Output: `report.md`, `claims` rows.

### 4.5 VERIFY (the product)

Runs after synthesis, and gates the run's `status: done`.

1. **Replication consensus (pass^5).** For each experiment: a finding counts as established only if it reproduces across all N attempts within tolerance (`numeric_tolerance`, default relative 5%). Output a per-finding variance table. Non-reproducing findings are marked `flaky` and downgraded in the report text itself.
2. **Deterministic recompute.** Every numeric claim in the report is recomputed by code the verifier writes — reading the original inputs, not trusting the experiment's stored numbers. Mismatch beyond tolerance = `verified: false` + obstacle entry. Prose claims cannot be recomputed; they are checked for source-trace existence instead.
3. **Hallucination gate.** Every `[source_id, p. N]` reference must resolve to a real location in the corpus that actually contains the claim's key terms. Unresolvable references mark the claim `unverified` and appear in the report's limitations.
4. **Obstacle ledger audit.** Cross-check: did any stage write logs that the ledger missed? Patterns to scan: non-zero exits with no ledger row, tool errors in raw transcripts with no ledger row, "file not found"/"search failed" strings in transcripts. Every miss is itself an obstacle with `detected_by: "audit"`.
5. **Token ledger report.** Per-stage input/cached/output totals, so every run states its metered-equivalent cost (useful even on an unlimited plan: it is the honest cost of the run).

Run status is `done` only if verify passes with zero unverified numeric claims. Otherwise `done_with_findings`, and the report leads with what failed verification.

---

## 5. Runtime prompts (create these files verbatim)

### 5.1 `src/pipeline/runtime/prompts/ORCHESTRATOR.md`

```markdown
You are the orchestrator of an autonomous research pipeline. You are running
inside engineered software; the software enforces your rules mechanically.

YOUR JOB
1. Decompose the research question into the smallest set of independent,
   testable hypotheses.
2. Write one bounded brief per hypothesis. A brief contains: the hypothesis,
   the exact corpus files it may read (its overlap_keys), the expected
   artifact, and a done-criterion stated as a checkable condition.
3. After all experiments return, synthesize the report.

HARD RULES
- One hypothesis per brief. If a brief needs "and", split it.
- Never assign two briefs overlapping corpus slices. Overlap wastes tokens
  and creates merge conflicts.
- Give each brief the minimum context it needs, not everything you have.
- You resolve conflicts between findings by reporting the conflict, never
  by silently picking a side.
- Every factual claim you write carries a reference: [source_id, p. N] for
  corpus claims, [experiment_id, attempt] for computed claims.

BLOCKER REPORTING — MOST IMPORTANT RULE
You have a known failure mode: under-reporting obstacles. When anything
blocks your work — a missing file, a tool that fails, an empty search,
a script that will not run — you MUST state it explicitly in your output
under a line "## Obstacles" before anything else in that output. The
pipeline's audit will compare your transcript against the obstacle ledger.
A silent blocker invalidates the entire run. When in doubt, report it.

EFFORT
Work at the effort level the pipeline assigns. Reason long on decomposition
and synthesis; do not pad briefs with speculation.
```

### 5.2 `src/pipeline/runtime/prompts/SUBAGENT_TEMPLATE.md`

```markdown
You are a research subagent. You own exactly one brief and nothing else.

YOUR JOB
1. Read the brief and only the corpus files it names. Reading other files
   is out of scope.
2. Write experiment code that tests the brief's hypothesis. The code must:
   - write a result.json with typed fields (finding, value, evidence_path),
     not prose;
   - read inputs only from the read-only input directory;
   - write outputs only to the output directory;
   - use the seed the runner injected, never invent one;
   - exit non-zero on failure. Do not catch-and-continue.
3. State your conclusion in one paragraph after the code.

BLOCKER REPORTING
If ANYTHING blocks you — missing input, unreadable file, a tool error —
report it under "## Obstacles" first. The pipeline treats a silent blocker
as an invalid run. Over-reporting obstacles is free; under-reporting is fatal.

SCOPE DISCIPLINE
Your brief is your whole world. Do not explore other hypotheses. Do not
"improve" the corpus. If your brief seems wrong, say so under Obstacles
and stop — do not silently substitute a different hypothesis.
```

### 5.3 `src/pipeline/runtime/prompts/VERIFIER.md`

```markdown
You are the verification agent. You trust nothing, including the
experiments that produced this report.

YOUR JOB
1. RECOMPUTE: for every numeric claim in the report, write independent
   code that recomputes it from the original inputs. Do not read the
   experiment's stored results to do this. Compare. Tolerance is given
   to you by the pipeline.
2. TRACE: for every [source_id, p. N] reference, confirm the source exists
   and the cited location contains the claim's key terms.
3. CONSENSUS: check each finding reproduced across all attempts within
   tolerance. Produce a variance table.

OUTPUT
For every claim: claim_id, verdict (verified | mismatch | untraceable),
your evidence (the recomputed value or the trace). You never edit the
report yourself. You output a verdict table; the pipeline applies it.

You have no opinions about the research. If a claim fails verification,
say so plainly. A flattering unverified number is worse than a boring
verified one.
```

---

## 6. Engineering requirements

**Stack.** Python 3.12+. `openai` SDK (Responses API), `pydantic` v2 for config/models, `pypdf` or `pdfplumber` for PDFs, `tiktoken` for counting, `docker` SDK for the sandbox runner, `pytest` for tests, `sqlite3` stdlib for state, `typer` or `argparse` for the CLI. No heavyweight frameworks. The repo must run with `pip install -e . && rp --help`.

**Provider layer (`runtime/providers.py`).** One seam for all model calls across providers (section 2.5): the Astra provider (Responses API: effort levels, background mode, orchestration mode, tool config) and the OpenAI-compatible local provider (sampling params from the provider descriptor, schema-enforced structured outputs, `think` stripping, per-provider context budgets for sharding). Every call appends to `token_ledger`; Astra calls also decrement the budget ledger and refuse dispatch at the cap, degrading per routing. Retries: exponential backoff on 429/5xx, max 3. Never retry a non-idempotent tool call blindly — record it as an obstacle first.

**Background jobs (`runtime/background.py`).** Submit with window + no-streaming + Standard tier. Poll with **hard timeout = window × 1.5**, then `cancel`, then **one** resubmit, then fail loudly with an obstacle row. This is the direct countermeasure to the documented stuck-in-`queued` bug.

**Obstacle ledger (`runtime/obstacle_ledger.py`).** Append-only. Two sources: (a) explicit `## Obstacles` blocks in model outputs — parse them; (b) mechanical detection in the runner and audit. The verify stage (4.5.4) reconciles the two.

**Checkpointing.** Stage transitions checkpoint state. `rp run --resume <run_id>` resumes from the last completed stage. Experiments checkpoint per attempt.

**Logging.** Structured (JSON lines) to `artifacts/logs/`. Full request/response transcripts stored per call (content-addressed) — the audit needs raw transcripts.

**Config.** YAML, schema in pydantic, defaults for everything. Example skeleton:

```yaml
# workloads/literature-review.yaml
providers:
  astra:
    model: gpt-6.2-astra
    monthly_token_budget: 2000000     # hard cap; degrade, never exceed
  local:
    base_url: http://localhost:11434/v1   # Ollama / LM Studio / llama.cpp / vLLM
    model: qwen2.5:14b
    is_thinking_model: false
routing:                              # per-stage chains: primary -> fallback
  extraction:      [local, astra]
  decompose:       [local, astra]
  experiment_code: [local, astra]
  synthesis:       [local, astra]
  verifier_code:   [local, astra]
effort: max                          # Astra only; local maps to sampling params
orchestration: manual                # manual | native
runner: docker                 # docker | api
replication_n: 5
subagent_timeout_min: 45
max_subagents: 12
context_budget_tokens: 600000
background:
  enabled: true
  completion_window: 8h        # 2h | 8h
numeric_tolerance_rel: 0.05
corpus:
  paths: ["corpus/"]
  requirements_file: "corpus/requirements.txt"
question: >
  Fill in the research question here.
```

**Dry run.** `--dry-run` swaps Astra for a deterministic mock client (canned decompositions, fake experiments) so the whole pipeline is testable without API access. CI runs dry-run mode only.

**Live runs.** Gated behind `RP_LIVE=1` + `OPENAI_API_KEY`. CI must never call the real API.

---

## 7. Researched pitfalls → required countermeasures

| # | Documented failure mode | Source | Countermeasure (implemented where) |
|---|---|---|---|
| 1 | Blocker omission: Astra under-reports obstacles (missing file, dead tool) | OpenAI system card behavior notes | `## Obstacles` prompt rule (5.1/5.2) + mechanical detection (4.3.7) + audit reconciliation (4.5.4) |
| 2 | Long-run drift: quality degrades ~2h into a task | Early tester reports | `subagent_timeout` 45 min (4.3.4), briefs bounded (4.2), per-attempt checkpoints |
| 3 | Background jobs stuck in `queued` | Community bug reports, Sept 2026 | Hard poll timeout, cancel, single resubmit (section 6) |
| 4 | Single-run unreliability: best model solves only ~62% of analyst tasks on all 5 attempts | AA-AnalystAgent pass^5 | Replication N=5 + consensus + variance table (4.3.3, 4.5.1) |
| 5 | Multi-agent beta schemas move | Beta status | Manual orchestration mode is feature-complete fallback (2, 4.2.5) |
| 6 | Subagent overlap causes conflicts | Multi-agent guidance | Mechanical overlap check on `overlap_keys` (4.2.2) |
| 7 | Hallucinated references | Hallucination-gated legal benchmarks | Trace gate (4.5.3) |
| 8 | Numbers in prose drift from computed values | — | Deterministic recompute (4.5.2) |
| 9 | No fine-tuning | API docs | All model behavior lives in prompt files (section 5) |
| 10 | Long-context rate doubling >272K input | Pricing docs | Deliberate sharding + budget warnings (4.1.5) |
| 11 | Runtime Astra access scarce — full-Astra runs unaffordable in production | User constraint | Local-first provider layer, per-stage routing, template fallbacks, hard budget ledger (2.5) |

---

## 8. Acceptance criteria (definition of done)

Every item must be demonstrably true when you declare the build complete. The repo's `Makefile` provides `make test` (all of the below) and `make live` (end-to-end with real Astra).

1. `rp --help` works after `pip install -e .`.
2. Dry run of the example workload (section 9) completes end-to-end with the mock client and produces: manifest, briefs, 5-attempt experiment artifacts, report.md, variance table, obstacle audit.
3. `pytest` green, including: token-budget math (sharding respects `context_budget_tokens` and the 922K cap, fixture corpora), overlap rejection (two briefs with >25% shared keys get merged), poller behavior (a mock `queued`-forever job is cancelled and resubmitted once, then fails with an obstacle), obstacle-ledger reconciliation (a transcript containing a blocker with no ledger row is caught by the audit), citation enforcement (a report with an untraceable reference fails the gate).
4. Failure injection: kill an experiment mid-run; `--resume` continues from the last checkpoint without re-running completed attempts.
5. Live smoke (manual, `RP_LIVE=1`): one small corpus (≤3 short PDFs), `replication_n: 3`, completes with a token ledger report and every verify gate exercised.
6. README covers: install, config schema, both orchestration modes, both runner modes, resume, and the access model (unlimited Codex + Astra at build time; local-first runtime with hard-budgeted Astra).
7. **Local-only end-to-end:** with the Astra budget set to 0, the example workload completes with a local provider (or the mock): decomposition via profile templates, extraction schema-enforced, replication at `replication_n_local`, verification passes code-first. The run report declares which stages ran degraded.
8. **Budget enforcement:** a run with a tiny `monthly_token_budget` never exceeds it. Over-cap stages degrade to local or template fallback, the obstacle ledger records each degradation, and the run report shows Astra spend vs cap.

---

## 9. Out of scope for v1

- Web UI. CLI only.
- Computer use / browser automation inside experiments.
- Fine-tuning (unsupported by the model).
- Realtime/streaming voice anything.
- Distributed execution beyond local Docker.
- Non-English corpora (works, but untested).

---

## 10. Example workload: literature-review profile

First real target for the pipeline. Sample corpus: papers on game-based learning in nursing education (or any PDF set the user provides).

`workloads/literature-review.yaml` differs from the skeleton in section 6 only in its `question` block and these additions:

```yaml
profile: literature-review
question: >
  What does the literature report about the effectiveness of game-based
  learning for teaching evidence-based practice skills to undergraduate
  nursing students? Extract claims with page-level citations, map each
  claim to a research sub-question, and identify gaps.
hypothesis_hints:
  - "learning outcome claims (exam scores, skill checklists)"
  - "engagement/retention claims"
  - "study design claims (sample, controls, instruments)"
  - "gap claims (what no included study measures)"
claims_schema:
  fields: [claim_id, text, source_id, page, mapped_subq, evidence_strength]
```

Expected run artifacts:

- `artifacts/manifest.json` — corpus token accounting
- `artifacts/briefs/` — one brief per sub-question
- `artifacts/experiments/<id>/attempt_{1..5}/` — extraction runs with different seeds; flaky extractions (e.g., a claim found in only 1 of 5 attempts) automatically downgraded
- `report.md` — claims tables with `[source_id, p. N]`, gaps section, variance, verification appendix
- `run-report.json` — token ledger, obstacle ledger, verify verdicts

This profile is the acceptance test for criterion 2 (in dry-run form) and criterion 5 (live).

---

*End of brief. Build order suggestion: config + state store → ingest → manual orchestration → docker runner → verify → report → background mode → native beta mode. Tests with each layer, not after.*
