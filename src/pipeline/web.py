"""Serve the research workspace and its local pipeline on a loopback socket."""

import argparse
import base64
import binascii
import hmac
import json
import os
import re
import sqlite3
import threading
from contextlib import closing, nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import yaml
from filelock import FileLock, Timeout

from .config import IngestConfig, load_config
from .ingest import ingest
from .workflow import execute


RUN_ID = r"[0-9a-f]{32}"
MAX_UPLOAD_FILES = 40
MAX_UPLOAD_BYTES = 100 * 1024 * 1024
MAX_REQUEST_BYTES = MAX_UPLOAD_BYTES * 4 // 3 + 65536
ASSETS = Path(__file__).with_name("web_assets")
STATIC = {"/": ("index.html", "text/html"), "/style.css": ("style.css", "text/css"),
          "/app.js": ("app.js", "text/javascript")}
MODEL_STAGES = ("decompose", "extraction", "experiment_code", "synthesis")


class RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def read_db(run):
    file = run / "state.sqlite3"
    if not file.is_file() or file.resolve().parent != run.resolve():
        raise RequestError(404, "Run checkpoint unavailable.")
    return closing(sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True, timeout=3))


def decode_upload(item, names, total):
    """Validate one uploaded file and return its name, bytes and running size total."""
    if not isinstance(item, dict):
        raise RequestError(400, "Invalid source file.")
    name, encoded = item.get("name"), item.get("data")
    if (not isinstance(name, str) or not 1 <= len(name) <= 180 or name != name.strip()
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
            or re.fullmatch(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", name, re.I)
            or Path(name).suffix.lower() not in {".pdf", ".txt", ".md", ".csv"}
            or name.casefold() in names):
        raise RequestError(400, "Use distinct PDF, TXT, MD or CSV filenames without directory components.")
    if not isinstance(encoded, str):
        raise RequestError(400, "Source file content must be base64-encoded.")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise RequestError(400, f"Invalid file data for {name}.") from exc
    total += len(data)
    if total > MAX_UPLOAD_BYTES:
        raise RequestError(413, f"Selected files exceed {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB in total.")
    names.add(name.casefold())
    return name, data, total


def upload_files(files, directory):
    """Write up to the file limit of reference uploads. Returns their paths."""
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_UPLOAD_FILES:
        raise RequestError(400, f"Choose between one and {MAX_UPLOAD_FILES} reference files.")
    paths, names, total = [], set(), 0
    Path(directory).mkdir(parents=True, exist_ok=True)
    for item in files:
        name, data, total = decode_upload(item, names, total)
        path = Path(directory) / name
        path.write_bytes(data)
        paths.append(path)
    return paths


def upload_main(item, references, directory):
    """Write the single main document. It must not repeat a reference filename."""
    names = {path.name.casefold() for path in references}
    if len(references) + 1 > MAX_UPLOAD_FILES:
        raise RequestError(400, f"Choose at most {MAX_UPLOAD_FILES} files in total, including the main document.")
    name, data, _ = decode_upload(item, names, sum(path.stat().st_size for path in references))
    Path(directory).mkdir(parents=True, exist_ok=True)
    path = Path(directory) / name
    path.write_bytes(data)
    return path


def check_local_provider(provider):
    # Local Ollama can forward cloud-tagged models to its hosted service.
    if (urlsplit(provider.base_url).hostname not in {"localhost", "127.0.0.1", "::1"}
            or provider.model.lower().endswith((":cloud", "-cloud"))):
        raise RequestError(400, "Live workspace runs require a loopback server and a locally installed model.")


def writer_active(run):
    path = run / ".writer.lock"
    if path.is_file():
        try:
            with FileLock(path, timeout=0):
                pass
        except Timeout:
            return True
    return False


def run_key(data, provider, mode):
    key = data.get("api_key")
    if provider == "astra" and mode == "live":
        if not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,1024}", key):
            raise RequestError(400, "Enter an OpenAI API key for this run.")
        return key
    if provider != "local" or key is not None or "monthly_token_budget" in data:
        raise RequestError(400, "API keys and token budgets require a live GPT-Astra run.")
    return None


class Workspace:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.output = self.root / ".rp"
        self.runs = self.output / "runs"
        self.workloads = self.root / "workloads"
        self.lock = threading.Lock()
        self.active = None
        self.stopping = False

    def workloads_list(self):
        if not self.workloads.is_dir():
            return {}
        return {p.name: p for p in self.workloads.iterdir()
                if p.suffix.lower() in {".yaml", ".yml"} and p.is_file()
                and p.resolve().parent == self.workloads.resolve()}

    def run_dir(self, run_id):
        run = self.runs / run_id
        if (not re.fullmatch(RUN_ID, run_id) or not run.is_dir()
                or run.resolve().parent != self.runs.resolve()):
            raise RequestError(404, "Run not found.")
        return run

    def describe(self, run, detail=False):
        with read_db(run) as db:
            row = db.execute("SELECT config_json,status,started_at FROM runs WHERE id=?", (run.name,)).fetchone()
            if row is None:
                raise RequestError(404, "Run checkpoint unavailable.")
            config, status, started = json.loads(row[0]), row[1], row[2]
            attempts, unfinished = db.execute(
                "SELECT COUNT(*), COUNT(CASE WHEN status != 'done' THEN 1 END) FROM experiments").fetchone()
            verified_stage = db.execute("SELECT 1 FROM stage_checkpoints WHERE stage='verify' AND run_id=?",
                                        (run.name,)).fetchone()
            docs = db.execute("SELECT source FROM token_ledger WHERE stage='ingest' AND provider='inventory' "
                              "ORDER BY source").fetchall()
            verified = db.execute("SELECT COUNT(*) FROM (SELECT DISTINCT source_ref,text FROM claims "
                                  "WHERE verified=1)").fetchone()[0]
            error_row = db.execute("SELECT description FROM obstacles WHERE stage='ui' AND resolved=0 "
                                   "ORDER BY id DESC LIMIT 1").fetchone()
            obstacle_count = db.execute("SELECT COUNT(*) FROM obstacles WHERE resolved=0").fetchone()[0]
        with self.lock:
            active = self.active == run.name
            busy = bool(self.active or self.stopping)
        active = active or writer_active(run)
        error = error_row[0] if error_row and status == "failed" and not active else None
        report = run / "report.md"
        summary = {"id": run.name, "question": config.get("question", ""), "mode": config.get("run_mode", "live"),
                   "status": "running" if active else ("failed" if error else status),
                   "started_at": started.replace(" ", "T") + "Z", "attempts": attempts,
                   "verified": verified, "documents": len(docs), "has_report": report.is_file()
                   and report.resolve().parent == run.resolve(), "error": error}
        routes = config.get("routing", {})
        provider = config.get("provider", "local")
        summary["provider"] = provider if all(routes.get(s) == [provider] for s in MODEL_STAGES) else None
        reason = None
        if active or busy:
            reason = "The workspace or run is busy. Wait for the current operation to finish."
        elif status in {"done", "done_with_findings"} and not unfinished and verified_stage and summary["has_report"]:
            reason = "This run has finished all its attempts."
        elif config.get("run_mode") != "dry-run":
            cfg = IngestConfig.model_validate(config)
            if cfg.runner != "docker" or (cfg.providers.astra.monthly_token_budget and summary["provider"] != "astra"):
                reason = "Resume this workload from the CLI to keep its provider and runner settings."
            elif summary["provider"] != "astra":
                try:
                    check_local_provider(cfg.providers.local)
                except RequestError as exc:
                    reason = str(exc)
        summary.update(can_resume=reason is None, resume_blocked_reason=reason)
        if detail:
            review_file = run / "run-report.json"
            review = {}
            if review_file.is_file() and review_file.resolve().parent == run.resolve():
                review = json.loads(review_file.read_bytes())
            summary.update(corpus_notice=config.get("corpus_notice", ""),
                           evidence=review.get("evidence", []), variance=review.get("variance", []),
                           limitations=review.get("limitations", []), counts=review.get("counts", {}),
                           degraded_stages=review.get("degraded_stages", []), sources=[r[0] for r in docs],
                           obstacle_count=obstacle_count, budget=review.get("budget", {}),
                           references=review.get("references"))
        return summary

    def snapshot(self):
        runs, workloads, warnings = [], [], []
        for path in self.runs.iterdir() if self.runs.is_dir() else ():
            if re.fullmatch(RUN_ID, path.name):
                try:
                    runs.append(self.describe(self.run_dir(path.name)))
                except (RequestError, OSError, ValueError, sqlite3.Error) as error:
                    warnings.append(f"{path.name}: {error}")
        for name, path in sorted(self.workloads_list().items(), key=lambda item: (item[0] != "literature-review.yaml", item[0])):
            try:
                cfg = load_config(path)
                workloads.append({"name": name, "question": cfg.question,
                                  "astra_cap": cfg.providers.astra.monthly_token_budget})
            except (OSError, ValueError, yaml.YAMLError) as error:
                warnings.append(f"{name}: {error}")
        return {"runs": sorted(runs, key=lambda r: (r["started_at"], r["id"]), reverse=True),
                "workloads": workloads, "warnings": warnings}

    def launch(self, data, run_id=None):
        if run_id:
            run = self.run_dir(run_id)
            summary = self.describe(run)
            if not summary["can_resume"]:
                raise RequestError(409, summary["resume_blocked_reason"])
            provider = summary["provider"] if summary["mode"] == "live" else "local"
            key = run_key(data, provider or "local", summary["mode"])
        else:
            name, mode, question = data.get("workload"), data.get("mode"), data.get("question", "")
            path = self.workloads_list().get(name) if isinstance(name, str) else None
            if path is None or mode not in ("dry-run", "live") or not isinstance(question, str) or len(question) > 8000:
                raise RequestError(400, "Select a workload and run mode. Questions may contain up to 8,000 characters.")
            config = load_config(path)
            config.output_dir = self.output
            config.run_mode = mode
            config.question = question.strip() or config.question
            provider = data.get("provider", "local")
            key = run_key(data, provider, mode)
            astra = config.providers.astra
            if key:
                cap = data.get("monthly_token_budget")
                ceiling = astra.monthly_token_budget or (2**53 - 1)
                if type(cap) is not int or not 1 <= cap <= ceiling:
                    raise RequestError(400, "Enter a positive monthly token limit within the workload cap.")
                astra.monthly_token_budget = cap
                astra.max_output_tokens = min(astra.max_output_tokens, 2000)
            else:
                astra.monthly_token_budget = 0
            config.provider = provider
            config.runner = "docker"
            config.orchestration = "manual"
            config.routing = {stage: [provider] for stage in MODEL_STAGES}
            if mode == "live" and provider == "local":
                check_local_provider(config.providers.local)
        with self.lock:
            if self.active or self.stopping:
                raise RequestError(409, "The workspace is busy. Wait for the current operation to finish.")
            self.active = run_id or "ingesting"
        try:
            if run_id is None:
                main, files = data.get("main_file"), data.get("files")
                if main is not None and not isinstance(main, dict):
                    raise RequestError(400, "Invalid main document.")
                uploaded = main is not None or files is not None
                staging = TemporaryDirectory(prefix=".ui-corpus-", dir=self.root) if uploaded else nullcontext()
                with staging as directory:
                    if directory is not None:
                        references = upload_files(files, Path(directory) / "references") if files else []
                        if not references and main is None:
                            raise RequestError(400, "Choose at least one source file.")
                        config.corpus.paths = references
                        config.corpus.main_path = upload_main(main, references, Path(directory) / "main") if (
                            main is not None) else None
                        config.corpus.dataset_dir = None
                        config.corpus.requirements_file = None
                        config.corpus_notice = ""
                    run = ingest(config)
            with self.lock:
                self.active = run.name
            threading.Thread(target=self._execute, args=(run, key), name="research-run", daemon=False).start()
        except BaseException:
            with self.lock:
                self.active = None
            raise
        return {"id": run.name, "status": "running"}

    def _execute(self, run, key=None):
        try:
            execute(run, "run", astra_api_key=key)
            with closing(sqlite3.connect(run / "state.sqlite3", timeout=5)) as db, db:
                db.execute("UPDATE obstacles SET resolved=1 WHERE stage='ui' AND resolved=0")
        except Exception as exc:
            message = str(exc) or type(exc).__name__
            # A CLI process may already be writing this run's checkpoint.
            if not message.startswith("Another process owns run "):
                with closing(sqlite3.connect(run / "state.sqlite3", timeout=5)) as db, db:
                    db.execute("UPDATE runs SET status='failed' WHERE id=?", (run.name,))
                    db.execute("INSERT INTO obstacles(run_id,stage,description,detected_by) VALUES(?,'ui',?,'ui')",
                               (run.name, message))
        finally:
            with self.lock:
                self.active = None


class WebHandler(BaseHTTPRequestHandler):
    def send_bytes(self, body, content_type, status=200, filename=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; frame-ancestors 'none'; "
                         "base-uri 'none'; style-src 'self' 'unsafe-inline'; img-src 'self' data:")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body)

    def json(self, value, status=200):
        self.send_bytes(json.dumps(value, ensure_ascii=False).encode(), "application/json", status)

    def route(self):
        port = self.server.server_port
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        host = self.headers.get("Host", "").lower()
        if host not in hosts:
            raise RequestError(403, "Use the local workspace address.")
        path = urlsplit(self.path).path
        app = self.server.workspace
        if self.command == "GET":
            if path in STATIC:
                name, content = STATIC[path]
                return self.send_bytes((ASSETS / name).read_bytes(), content)
            if path == "/api/health":
                return self.json({"service": "research-pipeline", "instance": self.server.instance,
                                  "root": str(app.root), "pid": os.getpid()})
            if path == "/api/workspace":
                return self.json(app.snapshot())
            match = re.fullmatch(f"/api/runs/({RUN_ID})(/report)?", path)
            if match:
                run = app.run_dir(match[1])
                if not match[2]:
                    return self.json(app.describe(run, detail=True))
                report = run / "report.md"
                if not report.is_file() or report.resolve().parent != run.resolve():
                    raise RequestError(404, "This run has no published report.")
                return self.send_bytes(report.read_bytes(), "text/markdown", filename=f"report-{run.name[:8]}.md")
        else:
            if (self.headers.get("X-RP-Request") != "1"
                    or self.headers.get("Origin", "http://" + host) != "http://" + host):
                raise RequestError(403, "Only same-origin workspace requests are accepted.")
            if self.headers.get_content_type() != "application/json":
                raise RequestError(415, "Expected a JSON request.")
            size = int(self.headers.get("Content-Length", "0"))
            max_size = MAX_REQUEST_BYTES if path == "/api/runs" else 65536
            if not 0 < size <= max_size:
                raise RequestError(413, "Request size is outside the permitted range.")
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise RequestError(400, "Expected a JSON object.")
            if path == "/api/runs":
                return self.json(app.launch(data), 202)
            match = re.fullmatch(f"/api/runs/({RUN_ID})/resume", path)
            if match:
                return self.json(app.launch(data, match[1]), 202)
            if path == "/api/shutdown":
                expected = self.server.control_token
                auth = self.headers.get("Authorization", "")
                if not expected or not hmac.compare_digest(auth.encode(), ("Bearer " + expected).encode()) or (
                        not self.server.instance or data.get("instance") != self.server.instance):
                    raise RequestError(403, "Invalid shutdown credentials.")
                with app.lock:
                    if app.active is not None:
                        raise RequestError(409, "A run is active. Stop the server after the run finishes.")
                    app.stopping = True
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return self.json({"status": "stopping"}, 202)
        raise RequestError(404, "Resource not found.")

    def dispatch(self):
        try:
            self.route()
        except RequestError as exc:
            self.json({"error": str(exc)}, exc.status)
        except (ValueError, yaml.YAMLError) as exc:
            self.json({"error": str(exc)}, 400)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (OSError, sqlite3.Error) as exc:
            self.json({"error": str(exc)}, 500)

    do_GET = dispatch
    do_POST = dispatch


class WebServer(ThreadingHTTPServer):
    def __init__(self, root, port):
        self.workspace = Workspace(root)
        self.control_token = os.environ.get("RP_UI_CONTROL_TOKEN", "")
        self.instance = os.environ.get("RP_UI_INSTANCE", "")
        super().__init__(("127.0.0.1", port), WebHandler)


def serve(root, port=8765):
    with WebServer(root, port) as server:
        print(f"Research workspace: http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description="Serve the local research workspace")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    serve(args.root, args.port)


if __name__ == "__main__":
    main()
