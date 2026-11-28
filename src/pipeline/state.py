"""Persist stage checkpoints and their provenance in SQLite."""

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path


SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    config_json TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS stage_checkpoints (
    run_id TEXT NOT NULL REFERENCES runs(id),
    stage TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    completed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (run_id, stage)
);
CREATE TABLE IF NOT EXISTS hypotheses (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    brief TEXT NOT NULL,
    status TEXT NOT NULL,
    overlap_keys TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS experiments (
    id TEXT PRIMARY KEY,
    hypothesis_id TEXT NOT NULL REFERENCES hypotheses(id),
    seed INTEGER NOT NULL,
    attempt INTEGER NOT NULL CHECK (attempt > 0),
    status TEXT NOT NULL,
    exit_code INTEGER,
    artifact_ids TEXT,
    UNIQUE (hypothesis_id, attempt)
);
CREATE TABLE IF NOT EXISTS artifacts (
    id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    sha256 TEXT NOT NULL,
    path TEXT NOT NULL,
    kind TEXT NOT NULL,
    produced_by TEXT NOT NULL,
    UNIQUE (run_id, path)
);
CREATE TABLE IF NOT EXISTS claims (
    id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    text TEXT NOT NULL,
    source_ref TEXT,
    verified INTEGER CHECK (verified IN (0, 1)),
    recompute_result TEXT
);
CREATE TABLE IF NOT EXISTS token_ledger (
    id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    stage TEXT NOT NULL,
    provider TEXT NOT NULL,
    source TEXT,
    input_tokens INTEGER NOT NULL CHECK (input_tokens >= 0),
    cached_tokens INTEGER NOT NULL DEFAULT 0 CHECK (cached_tokens >= 0),
    output_tokens INTEGER NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS obstacles (
    id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    stage TEXT NOT NULL,
    source TEXT,
    description TEXT NOT NULL,
    detected_by TEXT NOT NULL,
    resolved INTEGER NOT NULL DEFAULT 0 CHECK (resolved IN (0, 1))
);
"""


def record_ingest(
    db_path: Path,
    run_id: str,
    config: dict,
    artifacts: list[dict],
    token_counts: dict[str, int],
    obstacles: list[dict],
) -> None:
    """Checkpoint an already published run. An identical retry is harmless."""
    if not run_id.strip():
        raise ValueError("run_id must be nonempty")
    if any(type(n) is not int or n < 0 for n in token_counts.values()):
        raise ValueError("corpus token counts must be nonnegative integers")

    config_json = json.dumps(config, sort_keys=True, allow_nan=False)
    artifact_rows = sorted(
        (run_id, item["sha256"], str(item["path"]), item["kind"]) for item in artifacts
    )
    ledger_rows = sorted((run_id, source, count) for source, count in token_counts.items())
    obstacle_rows = sorted(
        (run_id, item["source"], item["description"]) for item in obstacles
    )
    payload = json.dumps([config_json, artifact_rows, ledger_rows, obstacle_rows])
    fingerprint = hashlib.sha256(payload.encode("utf-8")).hexdigest()

    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path, timeout=30)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
        existing = conn.execute(
            "SELECT fingerprint FROM stage_checkpoints WHERE run_id=? AND stage='ingest'",
            (run_id,),
        ).fetchone()
        if existing:
            if existing[0] != fingerprint:
                raise ValueError(f"Ingest checkpoint already exists with different data: {run_id}")
            return

        conn.execute(
            "INSERT INTO runs (id, config_json, status) VALUES (?, ?, 'ingested')",
            (run_id, config_json),
        )
        conn.executemany(
            "INSERT INTO artifacts (run_id, sha256, path, kind, produced_by) "
            "VALUES (?, ?, ?, ?, 'ingest')",
            artifact_rows,
        )
        conn.executemany(
            "INSERT INTO token_ledger (run_id, source, input_tokens, stage, provider) "
            "VALUES (?, ?, ?, 'ingest', 'inventory')",
            ledger_rows,
        )
        conn.executemany(
            "INSERT INTO obstacles (run_id, source, description, stage, detected_by) "
            "VALUES (?, ?, ?, 'ingest', 'parser')",
            obstacle_rows,
        )
        conn.execute(
            "INSERT INTO stage_checkpoints (run_id, stage, fingerprint) VALUES (?, 'ingest', ?)",
            (run_id, fingerprint),
        )
