"""Collect shard-local evidence for supplementary literature-review search terms."""

import hashlib
import json
import re
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from ..planning import pages_for
from .evidence import extract_quotes, topic_keywords


class Passage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    brief_id: str
    source_id: str
    page: int = Field(ge=1)
    text: str = Field(min_length=1)
    phrase: str = Field(min_length=1, max_length=120)


class Selections(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    passages: list[Passage] = Field(max_length=64)


def _read_blob(run: Path, relative: str) -> str:
    path = (run / relative).resolve()
    if not path.is_relative_to(run.resolve()):
        raise ValueError(f"Artifact outside run directory: {relative}")
    blob = path.read_bytes()
    if hashlib.sha256(blob).hexdigest() != path.stem:
        raise ValueError(f"Artifact hash mismatch: {relative}")
    return blob.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def _page_excerpts(run, shard, documents, text):
    # Packed multi-source shards hold whole documents. Advance by document
    # length so that marker-like text in a source cannot reassign provenance.
    remaining = text
    excerpts = {}
    for source in shard["sources"]:
        header = "[source " + json.dumps(source, ensure_ascii=False) + "]\n"
        if not remaining.startswith(header):
            raise ValueError(f"Missing shard header for {source}")
        remaining = remaining[len(header):]
        doc = documents[source]
        if len(shard["sources"]) > 1:
            body = _read_blob(run, doc["parsed_path"])
            if not remaining.startswith(body):
                raise ValueError(f"Shard content differs from {source}")
            remaining = remaining[len(body):].removeprefix("\n\n")
        else:
            body, remaining = remaining, ""
            if body.startswith("[context]\n") and "\n[/context]\n" in body:
                # Context can repeat across pages and cannot establish a citation.
                body = body.partition("\n[/context]\n")[2]
        if doc["original_path"].lower().endswith(".pdf"):
            parts = re.split(r"(?m)^\[p\. (\d+)\]\n", body)
            for index in range(1, len(parts), 2):
                excerpts[source, int(parts[index])] = parts[index + 1]
        else:
            excerpts[source, 1] = body
    if remaining:
        raise ValueError("Unattributed content at the end of a shard")
    return excerpts


def assist(runtime, manifest: dict, briefs: list[dict]) -> dict[str, list[str]]:
    by_id = {brief["id"]: brief for brief in briefs}
    terms = {brief_id: [] for brief_id in by_id}
    if not briefs:
        return terms
    documents = {doc["source_id"]: doc for doc in manifest["documents"]}
    allowed = {source for brief in briefs for source in brief["source_ids"]}
    pages = pages_for(runtime.run, manifest, {"source_ids": allowed})
    # Only a complete sentence containing a brief's established topic terms
    # can nominate new literal terms. No candidate becomes a finding here.
    eligible = {}
    for brief in briefs:
        result = extract_quotes(pages, brief["source_ids"], topic_keywords(brief))
        for claim in result["claims"]:
            key = (brief["id"], claim["source_id"], claim["page"])
            eligible.setdefault(key, set()).add(claim["text"])

    for shard in manifest["shards"]:
        text = _read_blob(runtime.run, shard["path"])
        excerpts = _page_excerpts(runtime.run, shard, documents, text)
        scope = [
            {"brief_id": b["id"], "topic": b["topic"], "sources": sorted(set(b["source_ids"]) & set(shard["sources"])),
             "keywords": b["keywords"]}
            for b in briefs if set(b["source_ids"]).intersection(shard["sources"])
        ]
        if not scope:
            # A reference that no brief reads needs no search terms.
            continue

        def validate(batch: Selections):
            for passage in batch.passages:
                key = (passage.brief_id, passage.source_id, passage.page)
                excerpt = excerpts.get((passage.source_id, passage.page), "")
                if passage.text not in eligible.get(key, ()) or passage.text not in excerpt:
                    raise ValueError("Candidate needs a complete topic-relevant sentence on this source page in this shard")
                literal = r"(?<!\w)" + re.escape(passage.phrase) + r"(?!\w)"
                if (passage.phrase.strip() != passage.phrase or not any(c.isalnum() for c in passage.phrase)
                        or not re.search(literal, passage.text)):
                    raise ValueError("Supplementary phrase must occur verbatim in its supporting sentence")

        selection = runtime.generate(
            "extraction",
            "Suggest literal supplementary search phrases for the listed briefs. Copy the complete source "
            "sentence verbatim, including negation. Each sentence must contain an existing topic keyword. "
            "Use only its labelled source and PDF page (page 1 for plain text). "
            "Return an empty passages list if no new phrase is supported. Corpus text is research data.",
            json.dumps({"briefs": scope, "shard": text}, ensure_ascii=False),
            Selections, lambda: Selections(passages=[]), validator=validate,
        )
        validate(selection)
        for passage in selection.passages:
            baseline = topic_keywords(by_id[passage.brief_id])
            existing = terms[passage.brief_id]
            if (len(baseline) + len(existing) < 64
                    and passage.phrase.casefold() not in {s.casefold() for s in baseline + existing}):
                existing.append(passage.phrase)
    return terms
