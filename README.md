# Research pipeline

`rp` runs a local-first literature review. It snapshots a corpus, plans bounded questions, runs replicated extraction experiments, and publishes a report with page citations. The supplied example uses two fictional nursing-education studies. It exercises conflicting findings, missing measurements, and PDF citations.

## Run the web workspace

On Windows, double-click **Start-UI.exe** in the project root to start the dashboard and open it in your default browser. Double-click **Stop-UI.exe** to shut it down. Keep both executables in the project folder. The existing Python 3.12+ setup is shared by the executables and scripts.

For terminal use, run the scripts below from the repository root. The default dashboard address is [http://127.0.0.1:8765](http://127.0.0.1:8765).

| Platform | Start | Stop |
| --- | --- | --- |
| Windows PowerShell | `.\scripts\start-ui.ps1` | `.\scripts\stop-ui.ps1` |
| Linux | `bash scripts/start-ui.sh` | `bash scripts/stop-ui.sh` |

The launcher uses Python 3.12+ and prepares a project virtual environment on first start. To select another port, use `.\scripts\start-ui.ps1 -Port 9000` or `bash scripts/start-ui.sh 9000`. Server logs are in `.rp/ui/server.log`. During an active review, the stop script reports that the workspace is busy. Run it again after the review finishes.

To rebuild both Windows executables from their C# source, run `.\scripts\build-windows-launchers.ps1` on Windows.

Choose **New run** to select a workload and optionally enter a question or upload sources. **Dry run** uses the deterministic extractor. For a live run, choose **Live → Model provider**. Both choices use Docker for experiments.

A run can take a **main document** plus the **referenced documents** it cites (40 files and 100 MB in total). The research question stays a separate field and is unchanged. When a main document is present:

- Every review brief reads the main document. In a live run the orchestrator also receives each uploaded reference's title and the sentences in the main document that cite it, and adds a reference to a brief only where that evidence supports the brief's question. Without a model, each brief reads every source.
- The pipeline locates the reference list (`References`, `Bibliography`, or `Works cited`), splits it into entries, and matches each entry to an uploaded file by title similarity, web address, DOI, or arXiv identifier. The run report and the run details list works that are **cited but not uploaded** and files that are **uploaded but not matched** to any entry.

The matching is a heuristic. Extracted PDFs, abbreviated author lists, and unusual citation styles can leave an entry or a file unmatched, so check both lists before relying on them. If no reference-list heading is found, the check is skipped and the report says so.

- **Local LLM** uses the workload’s local model, including Ollama, with a zero Astra budget.
- **GPT-Astra (OpenAI)** sends corpus excerpts to OpenAI using the key you enter. Set a monthly token limit before starting. The limit counts Astra usage across this workspace, and a positive workload cap sets the maximum you can choose. The dashboard keeps the key in memory for this run. Enter it again to resume.

Open a history entry to inspect citations, resume an unfinished run, or download its Markdown report. The dashboard reads existing runs from `.rp/runs`.

## Run the CLI example

Use a Python 3.12+ virtual environment. The deterministic example needs no model server, API key, or Docker daemon.

```sh
python -m pip install -e ".[test]"
rp run --config workloads/literature-review.yaml --dry-run
python -m pytest
```

The CLI prints the run directory before planning and the report path on completion. Each new run gets its own directory under `.rp/runs/`. The example produces four briefs and five attempts per brief. Open `report.md` for cited findings, `run-report.json` for per-attempt verdicts and usage, and `artifacts/obstacle-audit.json` for detected failures. Raw snapshots, parsed text, shards, programs, transcripts, and experiment results are retained with hashes.

## Run individual stages

```sh
rp ingest --config workloads/ingest.yaml
rp plan --config workloads/literature-review.yaml --dry-run
rp run --resume RUN_ID
rp verify --resume RUN_ID
rp report --resume RUN_ID
```

`--resume` accepts a run directory or an ID under the configured output directory. Pass `--config` to locate an ID when the workload uses a custom output directory. The checkpoint supplies the original settings and execution mode. An interrupted attempt can run again. Completed attempts retain their artifacts. Only one process can write a run at a time. `verify` returns exit code 2 for `done_with_findings` and 1 for an execution error.

## Configure a workload

Start from `workloads/literature-review.yaml`.

| Setting | Effect |
| --- | --- |
| `question`, `hypothesis_hints`, `max_subagents` | Guide and bound decomposition within the literature-review profile. |
| `corpus.paths`, `corpus.dataset_dir` | Select files and folders. Relative paths resolve from the YAML file. `corpus_notice` labels fixture or restricted data in the report. |
| `corpus.main_path` | Optional main document (file or folder) whose bibliography names the other sources. It is labelled `main` in the manifest and anchors every brief. |
| `providers.local` | Set the protocol (`ollama` or `openai`), base URL, model, context window, output cap, JSON-schema capability, and thinking-model flag. Existing workloads default to `openai`. |
| `providers.astra.monthly_token_budget` | Set the premium token cap shared by all runs under the same output directory. Default is zero. |
| `routing` | Choose ordered provider lists for `decompose`, `extraction`, `experiment_code`, and `synthesis`. The default tries local, then budgeted Astra, then a deterministic profile template. |
| `context_budget_tokens`, `prompt_reserve_tokens`, `counting` | Bound serialized shards and reserve space for instructions. Local input uses at most half its context window. `utf8_bytes` is a conservative estimate for byte tokenizers. `o200k_base` and `cl100k_base` count BPE tokens and require tiktoken encoding data. |
| `replication_n`, `replication_n_local` | Set attempts per brief. A zero premium budget selects the local count. The general defaults are five and eight, respectively. |
| `runner`, `docker_image`, `subagent_timeout_min` | Select the execution backend, prepared container image, and per-attempt deadline. |
| `numeric_tolerance_rel` | Set relative tolerance for the replication summary. Counts of distinct citations must match their independent recomputation exactly. |
| `background`, `use_batch` | Enable budgeted background Responses jobs or stateless premium extraction through Batch. Background options include expected duration, threshold, and completion window. |

PDF extraction preserves page numbers and flags unreadable or scanned pages. UTF-8 Markdown, plain text, CSV, TSV, JSON, YAML, and common source-code files are also supported. Text inputs use page 1. Slices from the same source can serve different questions. Overlapping slices for the same topic merge before dispatch.

## Live providers and execution

The example workload uses Ollama's native chat API. Start Ollama and download the example model with `ollama pull qwen2.5:0.5b`. Local Ollama requires no API key. To use another installed model, change the workload settings:

```yaml
providers:
  local:
    protocol: ollama
    base_url: http://localhost:11434
    model: qwen2.5:0.5b
```

The adapter sends a JSON schema to `/api/chat`, validates the completed response, and records Ollama's prompt and generation token counts. The pipeline requires server-side structured output, which Ollama currently supports on its local server. [Ollama chat API](https://docs.ollama.com/api/chat) · [Structured outputs](https://docs.ollama.com/capabilities/structured-outputs)

For local execution, run a schema-capable model server, set its installed model name under `providers.local.model`, start Docker, and provision the configured image (default `python:3.12-slim`). Then run `rp run --config workloads/literature-review.yaml`. The Docker runner executes the registered literature extractor with read-only input, CPU and memory caps, a wall-clock limit, and networking disabled. The profile compiles validated model-selected terms into a fixed Python program. External packages must already exist in the selected image.

CLI Astra dispatch requires `RP_LIVE=1`, `OPENAI_API_KEY`, and a positive workload budget. Build-time model access is separate from deployed API billing. Corpus excerpts reach the configured remote provider when a route escalates. SQLite reserves measured input and capped output before dispatch. Unconfirmed usage keeps its reservation. The run report records actual use, outstanding reservations, estimated model-token cost, and degraded stages. `make test` runs offline tests. `make live WORKLOAD=path/to/workload.yaml` runs the selected live configuration.

Manual orchestration controls each request. Selecting `orchestration: native` records a fallback to manual mode because the native API allows unbounded total subagents. The hosted `runner: api` reports an unavailable attempt when it cannot enforce the hard budget. Docker is the functioning live experiment backend. [Multi-agent API](https://developers.openai.com/api/docs/guides/responses-multi-agent)

## Interpreting verification

The verifier rereads original bytes, checks page-level quotations, and independently recomputes the expected set of matching sentences for registered extraction programs. It checks artifact hashes and reconciles recorded errors with the obstacle ledger. Five seeds measure repeatability. An excerpt can pass every check while the study design remains weak or a keyword search misses relevant material. Reported trial statistics remain attributed to their sources. A changed published report produces a verification finding.
