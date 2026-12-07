"""Independently trace reported evidence to the snapshotted source bytes."""

import hashlib
import html
import io
import json
import re
import sqlite3
import statistics
import tempfile
from collections import Counter
from contextlib import closing
from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import DependencyError, PyPdfError

from .config import IngestConfig


_PDF_ERRORS = (PyPdfError, DependencyError, ValueError, KeyError, OSError, IndexError,
               NotImplementedError)
_BLOCKER = re.compile(r"file not found|search failed|tool error|tool failed|timed out", re.I)


def _local_path(run, relative):
    path = (run / relative).resolve()
    if not path.is_relative_to(run.resolve()):
        raise ValueError(f"Artifact path escapes run directory: {relative}")
    return path


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _sentences(text):
    # Page boundaries are handled before this call. Keep soft line wraps inside a
    # sentence so a continuation cannot be quoted without an earlier negation.
    body = text.replace("\r\n", "\n").replace("\r", "\n")
    body = re.sub(r"(?m)^[ \t]*#{1,6}[ \t]+[^\n]*", "\n\n", body)
    parts = re.split(r"\r?\n[ \t]*\r?\n|(?<=[.!?])\s+", body)
    return {part.strip() for part in parts if part.strip()}


def _read_sources(run, docs, hashes, issues):
    pages = {}
    for doc in docs:
        source = doc["source_id"]
        relative = doc["original_path"]
        try:
            path = _local_path(run, relative)
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != hashes.get(relative):
                raise ValueError("original snapshot has no matching registered hash")
            if path.suffix.lower() != ".pdf":
                pages[source, 1] = _sentences(raw.decode("utf-8-sig"))
                continue
            reader = PdfReader(io.BytesIO(raw))
            for i in range(len(reader.pages)):
                try:
                    pages[source, i + 1] = _sentences(reader.pages[i].extract_text() or "")
                except _PDF_ERRORS as exc:
                    issues.append(f"{source}, page {i + 1}: {exc}")
        except _PDF_ERRORS as exc:
            issues.append(f"{source}: {exc}")
    return pages


def _audit_logs(run, hashes, ledger, record):
    logs = {path.relative_to(run).as_posix() for path in (run / "artifacts/logs").glob("*.json")}
    logs.update(name for name in hashes if name.startswith("artifacts/logs/") and name.endswith(".json"))
    for source in sorted(logs):
        try:
            path = _local_path(run, source)
            raw = path.read_bytes()
            expected = hashes.get(source)
            if expected is None and re.fullmatch(r"[a-f0-9]{64}", path.stem):
                expected = path.stem
            if expected and hashlib.sha256(raw).hexdigest() != expected:
                raise ValueError("transcript content hash mismatch")
            log = json.loads(raw)
            if not isinstance(log, dict):
                raise ValueError("transcript must be a JSON object")
        except (OSError, ValueError) as exc:
            record(source, str(exc), "audit")
            continue
        reported = log.get("obstacles") or []
        messages = [s for s in reported if isinstance(s, str)] if isinstance(reported, list) else []
        if log.get("error"):
            messages.append(str(log["error"]))
        pending = [log.get("response")]
        while pending:
            item = pending.pop()
            if isinstance(item, dict):
                pending.extend(item.values())
            elif isinstance(item, list):
                pending.extend(item)
            elif isinstance(item, str):
                messages.extend(m.group() for m in _BLOCKER.finditer(item))
                for block in re.findall(r"(?im)^## Obstacles[ \t]*\r?\n([\s\S]*?)(?=\n## |\Z)", item):
                    if block.strip().casefold() not in {"", "none", "none."}:
                        messages.append(block.strip())
        for message in dict.fromkeys(messages):
            if not any(message.casefold() in old.casefold() for old in ledger.get(source, [])):
                record(source, message, "audit")


def _expected_matches(run, brief, hashes, pages):
    relative = f"artifacts/experiments/{brief['id']}/experiment.py"
    path = _local_path(run, relative)
    if relative not in hashes and not path.exists():
        return None
    program = path.read_bytes()
    if hashlib.sha256(program).hexdigest() != hashes.get(relative):
        raise ValueError("Extraction program does not match its registered hash")
    first_line = program.decode("utf-8").partition("\n")[0]
    if not first_line.startswith("KEYWORDS = "):
        raise ValueError("Extraction program does not declare its literal keywords")
    keywords = json.loads(first_line.removeprefix("KEYWORDS = "))
    if not isinstance(keywords, list) or not 1 <= len(keywords) <= 64 or not all(
        isinstance(keyword, str) and 0 < len(keyword.strip()) <= 120 for keyword in keywords
    ):
        raise ValueError("Invalid extraction keywords in registered program")
    expressions = [re.compile(r"(?<!\w)" + re.escape(word) + r"(?!\w)", re.I) for word in keywords]
    return {(source, page, sentence) for (source, page), sentences in pages.items()
            if source in brief["source_ids"] for sentence in sentences
            if any(rule.search(sentence) for rule in expressions)}


def _review_brief(run, brief, attempts, hashes, pages, integrity_faults, tolerance, record):
    ident, n = brief["id"], brief["attempts"]
    allowed = set(brief["source_ids"])
    observations, issues, values = [], [], []
    seen, unsupported = Counter(), Counter()
    program_error = None
    try:
        expected = _expected_matches(run, brief, hashes, pages)
    except (OSError, ValueError) as exc:
        expected = None
        program_error = str(exc)
    for index in range(1, n + 1):
        relative = f"artifacts/experiments/{ident}/attempt_{index}/result.json"
        row = attempts.get((ident, index))
        observation = {"attempt": index, "reported": None, "recomputed": None, "valid": False}
        observations.append(observation)
        try:
            if row is None:
                raise ValueError("missing experiment checkpoint")
            if row["status"] != "done" or row["exit_code"] not in (0, None):
                raise ValueError(f"experiment {row['status']} (exit {row['exit_code']})")
            if program_error:
                raise ValueError(program_error)
            raw = _local_path(run, relative).read_bytes()
            if relative in hashes and hashlib.sha256(raw).hexdigest() != hashes[relative]:
                raise ValueError("result hash mismatch")
            data = json.loads(raw)
            if not isinstance(data, dict) or not isinstance(data.get("claims"), list) or type(data.get("value")) is not int:
                raise ValueError("invalid result schema")
            valid, untraceable = set(), set()
            for claim in data["claims"]:
                if not isinstance(claim, dict) or not isinstance(claim.get("source_id"), str) or type(claim.get("page")) is not int or not isinstance(claim.get("text"), str):
                    raise ValueError("invalid citation schema")
                source, page, text = claim["source_id"], claim["page"], claim["text"]
                key = source, page, text
                if source in allowed and text in pages.get((source, page), ()):
                    valid.add(key)
                else:
                    untraceable.add(key)
            unsupported.update(untraceable)
            observation.update(reported=data["value"], recomputed=len(valid) if expected is None else len(expected))
            if untraceable:
                raise ValueError(f"{len(untraceable)} untraceable or out-of-scope citation(s)")
            if expected is not None and valid != expected:
                raise ValueError(f"Independent extraction found {len(expected - valid)} missing and "
                                 f"{len(valid - expected)} unexpected citation(s)")
            if data["value"] != len(valid):
                raise ValueError(f"reported {data['value']}, independently counted {len(valid)} distinct cited sentences")
            if len(data["claims"]) != len(valid):
                raise ValueError("duplicate citations")
            if integrity_faults:
                raise ValueError("manifest integrity check failed")
            seen.update(valid)
            values.append(len(valid))
            observation["valid"] = True
        except (ValueError, OSError) as exc:
            message = str(exc)
            observation["error"] = message
            issues.append(f"{ident}, attempt {index}: {message}")
            record(relative, message, "verifier")

    verdicts = []
    for (source, page, text) in sorted(seen.keys() | unsupported.keys()):
        key = source, page, text
        frequency = seen[key]
        verdict = "verified" if frequency == n else ("flaky" if frequency else "untraceable")
        verdicts.append({"brief_id": ident, "source_id": source, "page": page, "text": text,
                         "attempts": frequency, "expected_attempts": n, "verdict": verdict})
    if any(row["verdict"] == "flaky" for row in verdicts):
        issues.append(f"{ident}: cited sentences differed across expected attempts")
    mean = statistics.mean(values) if values else None
    return verdicts, {
        "brief_id": ident, "topic": brief.get("topic", ident), "expected_attempts": n,
        "valid_attempts": len(values), "attempts": observations, "min": min(values, default=None),
        "max": max(values, default=None), "mean": mean,
        "variance": statistics.pvariance(values) if values else None,
        "numeric_tolerance_rel": tolerance,
        "count_basis": "registered keyword search over original pages" if expected is not None else "traced citations only",
        "within_tolerance": len(values) == n and all(abs(v - mean) <= abs(mean) * tolerance for v in values),
    }, issues


_ENDPOINTS = {
    "exam scores": r"\bexam(?:ination)? scores?\b",
    "skill checklist scores": r"\bskill(?:s)? checklist scores?\b",
    "engagement": r"\bengagement\b",
    "retention": r"\bretention\b",
    "attendance": r"\battendance\b",
}
_DIRECTIONS = {
    "no reported improvement": r"(?:did not|didn't|failed to)\s+(?:significantly\s+)?(?:rise|increase|improve)\b|"
                               r"\b(?:unchanged|no (?:significant )?(?:change|increase|improvement))\b",
    "increase": r"\b(?:increased|improved|rose)\b",
    "decrease": r"\b(?:declined|decreased|fell|dropped)\b",
}


def _conflict_candidates(evidence):
    groups = {}
    for row in evidence:
        for clause in re.split(r"[;:!?]|\b(?:but|whereas|while)\b", row["text"].casefold()):
            endpoints = [name for name, pattern in _ENDPOINTS.items() if re.search(pattern, clause)]
            if len(endpoints) != 1:
                continue
            directions = [name for name, pattern in _DIRECTIONS.items() if re.search(pattern, clause)]
            if len(directions) == 1:
                key = row["source_id"], row["page"], row["text"]
                groups.setdefault(endpoints[0], {})[key] = (directions[0], row)
    conflicts = []
    for endpoint, entries in groups.items():
        by_source = {(row["source_id"], direction) for direction, row in entries.values()}
        if any(s != t and d != e for s, d in by_source for t, e in by_source):
            conflicts.append({"endpoint": endpoint, "evidence": [row for _, row in entries.values()]})
    return conflicts


def verify(run: Path, config: IngestConfig, manifest: dict, briefs: list[dict]) -> dict:
    run_id = manifest["run_id"]
    findings, verdicts, variance = [], [], []
    with closing(sqlite3.connect(run / "state.sqlite3")) as db, db:
        db.row_factory = sqlite3.Row
        if not db.execute("SELECT 1 FROM runs WHERE id=?", (run_id,)).fetchone():
            raise ValueError("Run ID in the manifest does not match the checkpoint")
        hashes = {Path(r["path"]).as_posix(): r["sha256"] for r in db.execute(
            "SELECT path,sha256 FROM artifacts WHERE run_id=?", (run_id,))}
        previous = list(db.execute("SELECT * FROM obstacles WHERE run_id=?", (run_id,)))
        ledger = {}
        for row in previous:
            ledger.setdefault(row["source"], []).append(row["description"])

        def record(source, detail, detector):
            if detail in ledger.get(source, []):
                return
            db.execute("INSERT INTO obstacles(run_id,stage,source,description,detected_by) VALUES(?,'verify',?,?,?)",
                       (run_id, source, detail, detector))
            ledger.setdefault(source, []).append(detail)

        manifest_path = "artifacts/manifest.json"
        integrity_faults = False
        try:
            snapshot = _local_path(run, manifest_path).read_bytes()
            if hashlib.sha256(snapshot).hexdigest() != hashes.get(manifest_path) or json.loads(snapshot) != manifest:
                raise ValueError("Manifest does not match the ingest checkpoint")
        except (OSError, ValueError) as exc:
            integrity_faults = True
            findings.append(str(exc))
            record(manifest_path, str(exc), "verifier")

        if "report.md" in hashes or (run / "report.md").exists():
            try:
                if _digest(_local_path(run, "report.md")) != hashes.get("report.md"):
                    raise ValueError("Published report changed outside verified synthesis")
            except (OSError, ValueError) as exc:
                findings.append(str(exc))
                record("report.md", str(exc), "verifier")

        pages = _read_sources(run, manifest["documents"], hashes, findings) if not integrity_faults else {}
        attempts = {(r["hypothesis_id"], r["attempt"]): r for r in db.execute(
            "SELECT e.* FROM experiments e JOIN hypotheses h ON h.id=e.hypothesis_id WHERE h.run_id=?", (run_id,))}
        for row in attempts.values():
            if row["status"] == "failed" or row["exit_code"] not in (0, None):
                key = f"{row['hypothesis_id']}/attempt_{row['attempt']}"
                if not any(key in (source or "") or source == row["id"] for source in ledger):
                    detail = f"Experiment {row['id']} failed with exit code {row['exit_code']}"
                    record(key, detail, "audit")
        _audit_logs(run, hashes, ledger, record)
        for brief in briefs:
            rows, summary, issues = _review_brief(run, brief, attempts, hashes, pages,
                integrity_faults, getattr(config, "numeric_tolerance_rel", 0.05), record)
            verdicts.extend(rows)
            variance.append(summary)
            findings.extend(issues)
        if not briefs:
            findings.append("No experiment briefs were available to verify")
        obstacles = [dict(r) for r in db.execute("SELECT * FROM obstacles WHERE run_id=? ORDER BY id", (run_id,))]
        findings.extend(row["description"] for row in obstacles if row["source"] == "report.md"
                        and row["detected_by"] == "verifier" and not row["resolved"])
        audit = [{"source": r["source"], "detail": r["description"]} for r in obstacles
                 if r["detected_by"] == "audit" and not r["resolved"]]
        if audit:
            findings.append("The obstacle audit has unresolved findings")
        status = "done_with_findings" if findings else "done"
        db.execute("DELETE FROM claims WHERE run_id=?", (run_id,))
        db.executemany("INSERT INTO claims(run_id,text,source_ref,verified,recompute_result) VALUES(?,?,?,?,?)", [
            (run_id, row["text"], f"[{row['source_id']}, p. {row['page']}]", int(row["verdict"] == "verified"),
             json.dumps(row, ensure_ascii=False)) for row in verdicts])
        db.execute("UPDATE runs SET status=?, finished_at=CURRENT_TIMESTAMP WHERE id=?", (status, run_id))
        tokens = [dict(r) for r in db.execute("SELECT stage,provider,SUM(input_tokens) AS input_tokens,"
            "SUM(cached_tokens) AS cached_tokens,SUM(output_tokens) AS output_tokens FROM token_ledger "
            "WHERE run_id=? GROUP BY stage,provider ORDER BY stage,provider", (run_id,))]
    evidence = [row for row in verdicts if row["verdict"] == "verified"]
    limitations = list(dict.fromkeys(findings))
    limitations.extend(f"{item['source']}: {item['description']}" for item in manifest.get("obstacles", []))
    if not evidence:
        limitations.append("No cited sentence met the repeatability and trace checks. Source coverage is unknown.")
    limitations.append("Study statistics in quotations are source-traced. Reanalysis of trial data, study validity "
                       "and causal interpretation require further review.")
    gaps = [row for row in evidence if re.search(r"\b(?:did not (?:measure|assess|evaluate)|"
             r"(?:not|never) (?:measured|assessed|evaluated)|unreported)\b", row["text"], re.I)]
    gaps = list({(row["source_id"], row["page"], row["text"]): row for row in gaps}.values())
    return {"run_id": run_id, "status": status, "mode": getattr(config, "run_mode", "live"),
            "evidence": evidence, "verdicts": verdicts, "variance": variance, "obstacles": obstacles,
            "obstacle_audit": audit, "token_ledger": tokens, "limitations": limitations,
            "conflict_candidates": _conflict_candidates(evidence), "reported_gaps": gaps,
            "degraded_stages": sorted({row["stage"] for row in tokens if row["provider"] == "template"}),
            "counts": {"verified": len(evidence), "flaky": sum(row["verdict"] == "flaky" for row in verdicts),
                       "untraceable": sum(row["verdict"] == "untraceable" for row in verdicts),
                       "distinct_verified_citations": len({(row["source_id"], row["page"], row["text"])
                                                           for row in evidence}),
                       "expected_attempts": sum(row["expected_attempts"] for row in variance),
                       "valid_attempts": sum(row["valid_attempts"] for row in variance)}}


def _atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        scratch = Path(stream.name)
        try:
            stream.write(data)
        except BaseException:
            stream.close()
            scratch.unlink(missing_ok=True)
            raise
    try:
        scratch.replace(path)
    finally:
        scratch.unlink(missing_ok=True)


def _markdown(value):
    return re.sub(r"([\\`*_\[\]|~])", r"\\\1", html.escape(" ".join(str(value).split())))


def write_report(run: Path, config: IngestConfig, review: dict) -> Path:
    def quote(row):
        return f"> {_markdown(row['text'])} [{_markdown(row['source_id'])}, p. {row['page']}]"

    lines = ["# Research report", "", f"Run status: `{review['status']}`", ""]
    if getattr(config, "corpus_notice", None):
        lines.extend([_markdown(config.corpus_notice), ""])
    if review["status"] == "done_with_findings":
        lines.extend(["## Verification findings", ""] + ["- " + _markdown(v) for v in review["limitations"]] + [""])
    lines.extend(["## Executive summary", ""])
    highlights = [row for row in review.get("highlights", []) if row in review["evidence"]]
    for row in highlights or review["evidence"][:1]:
        lines.extend([quote(row), ""])
    if not review["evidence"]:
        lines.extend(["No quotations passed all expected attempts.", ""])
    lines.extend(["## Methods", "", f"Research question: {_markdown(config.question)}", "",
                  "Citations were checked against the original snapshot and cited page. Where the extraction "
                  "program was registered, its literal keywords were independently applied to the scoped "
                  "source pages. Historical attempts without a program received a traced-citation count.", ""])
    if review["mode"] == "dry-run":
        lines.extend(["This workload used the deterministic mock provider.", ""])
    references = review.get("references")
    if references:
        count = references["entries"]
        lines.extend(["## Reference coverage", "",
                      f"Main document: `{_markdown(references['main_document'])}`. "
                      + (f"Its bibliography starts on page {references['bibliography_page']} and has "
                         f"{count} entries. {references['matched']} matched an uploaded file."
                         if references["bibliography_found"] else
                         "No reference-list heading was found, so cited works were not checked.")
                      + " Matching compares titles, web addresses and document identifiers; review the "
                        "lists below before relying on them.", ""])
        missing = references["missing"]
        if missing:
            lines.extend([f"Cited but not uploaded ({len(missing)}):", ""])
            lines.extend(f"- {_markdown(row['key'])} {_markdown(row['text'])}" for row in missing)
            lines.append("")
        unmatched = references["unmatched_uploads"]
        if unmatched:
            lines.extend([f"Uploaded but not matched to a bibliography entry ({len(unmatched)}): "
                          + ", ".join(f"`{_markdown(source)}`" for source in unmatched) + ".", ""])
    lines.extend(["## Evidence by hypothesis", ""])
    for summary in review["variance"]:
        lines.extend([f"### {_markdown(summary['topic'])}", ""])
        for row in review["evidence"]:
            if row["brief_id"] == summary["brief_id"]:
                lines.extend([quote(row), ""])
    lines.extend(["## Potential conflicts", ""])
    for group in review["conflict_candidates"]:
        lines.extend([f"Sources use different directional wording for {_markdown(group['endpoint'])}. "
                      "Study populations, measures and timing require comparison.", ""])
        for row in group["evidence"]:
            lines.extend([quote(row), ""])
    if not review["conflict_candidates"]:
        lines.extend(["The directional wording check found no candidate across different sources.", ""])
    lines.extend(["## Reported measurement gaps", ""])
    for row in review["reported_gaps"]:
        lines.extend([quote(row), ""])
    if not review["reported_gaps"]:
        lines.extend(["No verified quotation explicitly identified an unmeasured outcome.", ""])
    lines.extend(["## Replication variance", "", "| Brief | Valid / expected | Minimum | Maximum | Variance |",
                  "|---|---:|---:|---:|---:|"])
    for row in review["variance"]:
        cells = [row["min"], row["max"], row["variance"]]
        lines.append(f"| {_markdown(row['brief_id'])} | {row['valid_attempts']} / {row['expected_attempts']} | "
                     + " | ".join("—" if v is None else str(v) for v in cells) + " |")
    if "budget" in review:
        usage = review["budget"]
        lines.extend(["", "## Provider usage", "",
                      f"Astra tokens used this run: {usage['run_astra_tokens']}. Local tokens: {usage['run_local_tokens']}. "
                      f"Monthly Astra usage: {usage['astra_tokens_used']} of {usage['monthly_token_budget']}.", ""])
    if review["degraded_stages"]:
        lines.append("Stages using deterministic fallback: " + ", ".join(map(_markdown, review["degraded_stages"])) + ".")
    lines.extend(["", "## Limitations", ""])
    if review["status"] == "done":
        lines.extend("- " + _markdown(v) for v in review["limitations"])
    else:
        lines.append("See the verification findings above.")
    lines.extend(["", "The run report contains each attempt’s count, source verdicts, token ledger and obstacle audit.", ""])
    outputs = {"report.md": "\n".join(lines).encode("utf-8")}
    for relative, obj in [("run-report.json", review), ("artifacts/variance.json", review["variance"]),
                          ("artifacts/obstacle-audit.json", {"detected": review["obstacle_audit"], "obstacles": review["obstacles"]})]:
        outputs[relative] = (json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    with closing(sqlite3.connect(run / "state.sqlite3")) as db, db:
        for relative, data in outputs.items():
            _atomic_write(run / relative, data)
            db.execute("INSERT INTO artifacts(run_id,sha256,path,kind,produced_by) VALUES(?,?,?,'report','verify') "
                       "ON CONFLICT(run_id,path) DO UPDATE SET sha256=excluded.sha256",
                       (review["run_id"], hashlib.sha256(data).hexdigest(), relative))
    return run / "report.md"
