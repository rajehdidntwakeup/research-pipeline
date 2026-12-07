"""Parse immutable source snapshots and publish a checkpointed corpus."""

import hashlib
import io
import json
import os
import tempfile
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import DependencyError, PyPdfError

from .config import IngestConfig
from .sharding import build_shards
from .state import record_ingest


TEXT_TYPES = {".md", ".txt", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml",
              ".py", ".r", ".sql", ".js", ".ts", ".c", ".cpp", ".h", ".java",
              ".rs", ".go", ".jl", ".sh"}


def token_counter(method: str) -> Callable[[str], int]:
    if method == "utf8_bytes":
        return lambda value: len(value.encode("utf-8"))
    import tiktoken

    try:
        encoding = tiktoken.get_encoding(method)
    except Exception as exc:
        raise ValueError(f"Cannot load {method} tokenizer. Populate the tiktoken cache "
                         "or select utf8_bytes in the workload.") from exc
    return lambda value: len(encoding.encode_ordinary(value))


def source_files(config: IngestConfig) -> Iterator[tuple[str, Path, str]]:
    roots = [(root, "reference") for root in config.corpus.paths]
    if config.corpus.dataset_dir:
        roots.append((config.corpus.dataset_dir, "reference"))
    if config.corpus.main_path:
        # The main document sorts first, so it anchors the earliest shards.
        roots.insert(0, (config.corpus.main_path, "main"))
    seen = set()

    def raise_walk_error(error: OSError):
        raise error

    for index, (root, role) in enumerate(roots, start=1):
        if not root.exists():
            raise ValueError(f"Missing corpus input: {root}")
        if root.is_relative_to(config.output_dir):
            raise ValueError(f"Input is inside the output directory: {root}")
        if root.is_dir():
            candidates = []
            for base, dirs, files in root.walk(on_error=raise_walk_error):
                dirs[:] = [d for d in dirs if (base / d).resolve() != config.output_dir
                           and d not in {".git", ".venv", "__pycache__"}
                           and not (base / d).is_junction()]
                candidates.extend(base / name for name in files)
        else:
            candidates = [root]
        for path in sorted(candidates):
            if path == config.corpus.requirements_file:
                continue
            if path.suffix.lower() not in TEXT_TYPES | {".pdf"}:
                continue
            if path.is_symlink() or not path.is_file() or path in seen:
                continue
            seen.add(path)
            name = path.relative_to(root).as_posix() if root.is_dir() else path.name
            yield f"input-{index}/{name}", path, role


def extract(raw: bytes, suffix: str) -> tuple[str, list[str]]:
    if suffix != ".pdf":
        try:
            value = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return "", ["Text file could not be decoded as UTF-8"]
        return (value, []) if value.strip() else ("", ["Empty text file"])

    pdf_errors = (PyPdfError, DependencyError, ValueError, KeyError, OSError, IndexError,
                  NotImplementedError)
    try:
        reader = PdfReader(io.BytesIO(raw))
        page_count = len(reader.pages)
    except pdf_errors as exc:
        return "", [f"PDF extraction failed: {exc}"]
    if not page_count:
        return "", ["PDF has no pages"]

    pages, missing, issues = [], [], []
    has_text = False
    for index in range(page_count):
        number = index + 1
        try:
            value = reader.pages[index].extract_text() or ""
        except pdf_errors as exc:
            issues.append(f"PDF extraction failed for page {number}: {exc}")
            value = ""
        else:
            if value.strip():
                has_text = True
            else:
                missing.append(str(number))
        pages.append(f"[p. {number}]\n{value}")
    if missing:
        issues.append("OCR required for pages: " + ", ".join(missing))
    return ("\n\n".join(pages) if has_text else ""), issues


def build_corpus(config: IngestConfig, stage: Path, run_id: str) -> dict:
    count = token_counter(config.counting)
    artifacts = {}
    documents, entries, obstacles = {}, {}, []
    total = 0

    def store(data: bytes, folder: str, extension: str, kind: str) -> str:
        digest = hashlib.sha256(data).hexdigest()
        relative = f"artifacts/{folder}/{digest}{extension}"
        if relative not in artifacts:
            path = stage / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            artifacts[relative] = {"path": relative, "sha256": digest, "kind": kind}
        return relative

    for source_id, path, role in source_files(config):
        raw = path.read_bytes()
        original = store(raw, "originals", path.suffix.lower(), "original")
        value, issues = extract(raw, path.suffix.lower())
        obstacles.extend({"source": source_id, "description": issue} for issue in issues)
        tokens = count(value)
        total += tokens
        parsed = None
        if value:
            documents[source_id] = value
            parsed = store(value.encode("utf-8"), "corpus", ".txt", "parsed")
        entries[source_id] = {"source_id": source_id, "original_path": original,
                              "role": role, "parsed_path": parsed, "tokens": tokens, "cumulative_tokens": total,
                              "shards": [], "issues": issues}
    if not entries:
        raise ValueError("No supported corpus files found in the configured inputs")

    shards, warnings = [], []
    for number, (value, sources) in enumerate(build_shards(documents, config.shard_budget, count), 1):
        path = store(value.encode("utf-8"), "shards", ".txt", "shard")
        tokens = count(value)
        shards.append({"id": number, "path": path, "tokens": tokens, "sources": sources})
        if config.provider == "astra" and tokens + config.prompt_reserve_tokens > 272000:
            warnings.append(f"Shard {number} plus prompt reserve exceeds the 272000 input threshold")
        for source in sources:
            entries[source]["shards"].append(number)
    manifest = {"run_id": run_id, "counting": config.counting, "shard_budget": config.shard_budget,
                "total_corpus_tokens": total, "documents": list(entries.values()), "shards": shards,
                "obstacles": obstacles, "warnings": warnings}
    relative = "artifacts/manifest.json"
    data = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    (stage / relative).write_bytes(data)
    artifacts[relative] = {"path": relative, "sha256": hashlib.sha256(data).hexdigest(), "kind": "manifest"}
    record_ingest(stage / "state.sqlite3", run_id, config.model_dump(mode="json"),
                  list(artifacts.values()), {key: row["tokens"] for key, row in entries.items()}, obstacles)
    return manifest


def ingest(config: IngestConfig) -> Path:
    runs = config.output_dir.resolve() / "runs"
    run_id = uuid.uuid4().hex
    # Hash-named artifacts may cross the legacy Win32 limit under deep roots.
    longest = runs / run_id / "artifacts/originals" / ("0" * 64 + ".jsonl")
    if os.name == "nt" and len(str(longest)) >= 260:
        path = str(runs)
        if not path.startswith("\\\\?\\"):
            runs = Path("\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path)
    runs.mkdir(parents=True, exist_ok=True)
    final = runs / run_id
    with tempfile.TemporaryDirectory(dir=runs, prefix=".ingest-") as temp:
        stage = Path(temp) / "stage"
        stage.mkdir()
        build_corpus(config, stage, run_id)
        stage.rename(final)
    return final
