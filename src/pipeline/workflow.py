"""Execute and resume a literature review using committed per-attempt checkpoints."""

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from filelock import FileLock, Timeout
from pydantic import BaseModel, ConfigDict

from .config import IngestConfig
from .planning import create_briefs, pages_for, prompt_file
from .references import build_reference_map
from .runtime.extraction import assist
from .runtime.providers import Runtime
from .runtime.runner import generate_program, run_attempt
from .verification import verify, write_report


class Highlights(BaseModel):
    model_config = ConfigDict(extra="forbid")
    indices: list[int]


def atomic_write(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".writing-", delete=False) as output:
        temp = Path(output.name)
        try:
            output.write(data)
        except BaseException:
            output.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def register(conn, run: Path, path: Path, kind: str, stage: str):
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    conn.execute(
        "INSERT INTO artifacts(run_id,sha256,path,kind,produced_by) VALUES(?,?,?,?,?) "
        "ON CONFLICT(run_id,path) DO UPDATE SET sha256=excluded.sha256,kind=excluded.kind,produced_by=excluded.produced_by",
        (run.name, digest, path.relative_to(run).as_posix(), kind, stage))
    return digest


def checkpoint(conn, run: Path, stage: str, digest: str):
    conn.execute("INSERT OR REPLACE INTO stage_checkpoints(run_id,stage,fingerprint) VALUES(?,?,?)",
                 (run.name, stage, digest))


def checked_file(conn, run: Path, relative: str) -> Path:
    path = run / relative
    saved = conn.execute("SELECT sha256 FROM artifacts WHERE run_id=? AND path=?",
                         (run.name, relative)).fetchone()
    if not saved or hashlib.sha256(path.read_bytes()).hexdigest() != saved[0]:
        raise ValueError(f"Artifact integrity check failed: {relative}")
    return path


def saved_briefs(conn, run: Path) -> list[dict]:
    return [json.loads(row[0]) for row in conn.execute(
        "SELECT brief FROM hypotheses WHERE run_id=? ORDER BY id", (run.name,))]


def reference_coverage(conn, run: Path) -> dict | None:
    relative = "artifacts/reference-map.json"
    if not conn.execute("SELECT 1 FROM artifacts WHERE run_id=? AND path=?", (run.name, relative)).fetchone():
        return None
    return json.loads(checked_file(conn, run, relative).read_text(encoding="utf-8"))


def plan_stage(conn, run: Path, runtime, manifest: dict):
    if conn.execute("SELECT 1 FROM stage_checkpoints WHERE run_id=? AND stage='plan'", (run.name,)).fetchone():
        return saved_briefs(conn, run)
    references = build_reference_map(run, manifest)
    if references is not None:
        path = run / "artifacts" / "reference-map.json"
        atomic_write(path, json.dumps(references, ensure_ascii=False, indent=2).encode("utf-8"))
        with conn:
            register(conn, run, path, "reference_map", "plan")
    briefs = create_briefs(runtime, manifest, references)
    if briefs:
        supplementary = assist(runtime, manifest, briefs)
        for brief in briefs:
            brief["keywords"] = list(dict.fromkeys([*brief["keywords"], *supplementary.get(brief["id"], [])]))
    with conn:
        for brief in briefs:
            path = run / "artifacts" / "briefs" / (brief["id"] + ".json")
            encoded = json.dumps(brief, ensure_ascii=False, indent=2)
            atomic_write(path, encoded.encode("utf-8"))
            register(conn, run, path, "brief", "plan")
            conn.execute("INSERT INTO hypotheses VALUES(?,?,?,?,?)",
                         (brief["id"], run.name, encoded, "planned", json.dumps(brief["overlap_keys"])))
        checkpoint(conn, run, "plan", hashlib.sha256(json.dumps(briefs).encode()).hexdigest())
        conn.execute("UPDATE runs SET status='planned' WHERE id=?", (run.name,))
    return briefs


def experiment_stage(conn, run: Path, runtime, manifest: dict, briefs: list[dict]):
    for brief in briefs:
        hid = brief["id"]
        folder = run / "artifacts" / "experiments" / hid
        program_path = folder / "experiment.py"
        pages = pages_for(run, manifest, brief)
        program_ref = program_path.relative_to(run).as_posix()
        if conn.execute("SELECT 1 FROM artifacts WHERE run_id=? AND path=?", (run.name, program_ref)).fetchone():
            program = checked_file(conn, run, program_ref).read_text(encoding="utf-8")
        else:
            program = generate_program(runtime, brief, pages)
            atomic_write(program_path, program.encode("utf-8"))
            with conn:
                register(conn, run, program_path, "program", "experiment")
        for attempt in range(1, brief["attempts"] + 1):
            exp_id = f"{hid}-{attempt}"
            prior = conn.execute("SELECT status FROM experiments WHERE id=?", (exp_id,)).fetchone()
            if prior and prior[0] == "done":
                continue
            output_dir = folder / f"attempt_{attempt}"
            output_dir.mkdir(parents=True, exist_ok=True)
            seed = attempt - 1
            with conn:
                conn.execute("INSERT OR IGNORE INTO experiments(id,hypothesis_id,seed,attempt,status) "
                             "VALUES(?,?,?,?,'running')", (exp_id, hid, seed, attempt))
                conn.execute("UPDATE experiments SET status='running',exit_code=NULL WHERE id=?", (exp_id,))
            result, code = run_attempt(runtime, brief, pages, output_dir, seed, program, runtime.dry_run)
            status = "done" if result is not None and code == 0 else "failed"
            with conn:
                registered = []
                for name, kind in [("result.json", "result"), ("stdout.log", "stdout"),
                                   ("stderr.log", "stderr"), ("seed.json", "seed")]:
                    path = output_dir / name
                    if path.is_file():
                        registered.append(register(conn, run, path, kind, "experiment"))
                if status == "failed":
                    stderr = output_dir / "stderr.log"
                    reason = stderr.read_text(encoding="utf-8", errors="replace")[-2000:] if stderr.exists() else ""
                    conn.execute("INSERT INTO obstacles(run_id,stage,source,description,detected_by) "
                                 "VALUES(?,'experiment',?,?,'runner')",
                                 (run.name, exp_id, f"Attempt failed (exit {code}): {reason}"))
                elif prior:
                    conn.execute("UPDATE obstacles SET resolved=1 WHERE run_id=? AND source=? "
                                 "AND detected_by='runner'", (run.name, exp_id))
                conn.execute("UPDATE experiments SET status=?, exit_code=?,artifact_ids=? WHERE id=?",
                             (status, code, json.dumps(registered), exp_id))
        with conn:
            conn.execute("UPDATE hypotheses SET status='executed' WHERE id=?", (hid,))
    with conn:
        checkpoint(conn, run, "experiment", str(sum(b["attempts"] for b in briefs)))


def highlights(runtime, review):
    rows = review["evidence"][:30]
    if not rows:
        return []

    def validate(selection):
        if len(selection.indices) > 3 or any(i < 0 or i >= len(rows) for i in selection.indices):
            raise ValueError("Select up to three cited evidence rows by index")

    question = json.dumps({"evidence": rows, "question": runtime.config.question}, ensure_ascii=False)
    selection = runtime.generate("synthesis", prompt_file("ORCHESTRATOR.md") +
                                 "\nSelect up to three supported evidence rows for the executive summary.",
                                 question, Highlights, lambda: Highlights(indices=list(range(min(3, len(rows))))),
                                 validator=validate)
    return [rows[i] for i in dict.fromkeys(selection.indices)]


def execute(run: Path, command: str, dry_run: bool | None = None, *, astra_api_key: str | None = None) -> Path:
    db = run / "state.sqlite3"
    if not db.is_file():
        raise ValueError(f"Run checkpoint missing: {db}")
    try:
        lock = FileLock(str(run / ".writer.lock")).acquire(timeout=0)
    except Timeout as exc:
        raise ValueError(f"Another process owns run {run.name}") from exc
    with lock, closing(sqlite3.connect(db, timeout=30)) as conn:
        record = conn.execute("SELECT config_json FROM runs WHERE id=?", (run.name,)).fetchone()
        if not record:
            raise ValueError(f"No run record for {run.name}")
        config = IngestConfig.model_validate_json(record[0])
        if dry_run is not None and dry_run != (config.run_mode == "dry-run"):
            planned = conn.execute("SELECT 1 FROM stage_checkpoints WHERE stage='plan'").fetchone()
            if planned:
                raise ValueError("Resume must use the original run mode")
            config.run_mode = "dry-run" if dry_run else "live"
            with conn:
                conn.execute("UPDATE runs SET config_json=? WHERE id=?", (config.model_dump_json(), run.name))
        runtime = Runtime(run, config, config.run_mode == "dry-run", astra_api_key=astra_api_key)
        manifest = json.loads(checked_file(conn, run, "artifacts/manifest.json").read_text(encoding="utf-8"))
        if command in {"plan", "run"}:
            for document in manifest["documents"]:
                if document["parsed_path"]:
                    checked_file(conn, run, document["parsed_path"])
            briefs = plan_stage(conn, run, runtime, manifest)
            if command == "plan":
                return run
            experiment_stage(conn, run, runtime, manifest, briefs)
        else:
            if not conn.execute("SELECT 1 FROM stage_checkpoints WHERE stage='experiment'").fetchone():
                raise ValueError("Experiment stage incomplete; resume the run before verification")
            briefs = saved_briefs(conn, run)
        review = verify(run, config, manifest, briefs)
        summary_path = run / "artifacts" / "summary.json"
        if conn.execute("SELECT 1 FROM artifacts WHERE run_id=? AND path='artifacts/summary.json'",
                        (run.name,)).fetchone():
            indices = json.loads(checked_file(conn, run, "artifacts/summary.json").read_text(encoding="utf-8"))
            review["highlights"] = [row for row in indices if row in review["evidence"]]
        elif command == "run":
            selected = highlights(runtime, review)
            atomic_write(summary_path, json.dumps(selected, ensure_ascii=False).encode("utf-8"))
            with conn:
                register(conn, run, summary_path, "summary", "synthesis")
            # Include the synthesis call and its obstacles in the final audit.
            review = verify(run, config, manifest, briefs)
            review["highlights"] = selected
        review["budget"] = runtime.budget_report()
        review["references"] = reference_coverage(conn, run)
        path = write_report(run, config, review)
        with conn:
            checkpoint(conn, run, "verify", hashlib.sha256((run / "run-report.json").read_bytes()).hexdigest())
        return path if command != "verify" else run / "run-report.json"
