"""Bound the literature review to independently checkable extraction questions."""

import json
import re
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class Slot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    topic: str
    question: str
    keywords: list[str]
    source_ids: list[str]


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    briefs: list[Slot] = Field(min_length=1)


TOPICS = [
    ("outcomes", "What changes in learning outcomes did the studies report?",
     ["exam", "score", "scores", "skill", "skills", "outcome", "outcomes"]),
    ("engagement", "What did the studies report about engagement or retention?",
     ["engagement", "retention", "participation"]),
    ("design", "How did the studies measure the effects?",
     ["group", "groups", "control", "sample", "randomized", "participants", "instrument"]),
    ("gaps", "Which measurements did the authors explicitly identify as missing?",
     ["did not measure", "did not assess", "not assessed", "not measured", "did not evaluate"]),
]


def prompt_file(name: str) -> str:
    return (Path(__file__).parent / "runtime" / "prompts" / name).read_text(encoding="utf-8")


def deduplicate(slots: list[Slot]) -> list[Slot]:
    """Merge overlapping investigations. Shared read-only sources can serve distinct topics."""
    merged: list[Slot] = []
    for slot in slots:
        current = slot.model_copy(deep=True)
        current.topic = " ".join(current.topic.casefold().split())
        # Enlarging a merged slice can make an earlier pair overlap.
        index = 0
        while index < len(merged):
            other = merged[index]
            left, right = set(other.source_ids), set(current.source_ids)
            overlap = len(left & right) / max(1, min(len(left), len(right)))
            if other.topic == current.topic and overlap > 0.25:
                current.source_ids = sorted(left | right)
                current.keywords = sorted(set(other.keywords + current.keywords))
                merged.pop(index)
                index = 0
            else:
                index += 1
        merged.append(current)
    return merged


def create_briefs(runtime, manifest: dict) -> list[dict]:
    config = runtime.config
    sources = [row["source_id"] for row in manifest["documents"] if row["parsed_path"]]
    if not sources:
        return []
    templates = [Slot(topic=topic, question=question, keywords=keywords, source_ids=sources)
                 for topic, question, keywords in TOPICS[:config.max_subagents]]
    allowed_topics = {slot.topic for slot in templates}

    def validate(plan: Plan):
        if len(plan.briefs) > config.max_subagents:
            raise ValueError("Plan exceeds max_subagents")
        for slot in plan.briefs:
            if slot.topic not in allowed_topics or not slot.question.strip():
                raise ValueError("Brief must identify a profile topic and research question")
            if not slot.source_ids or set(slot.source_ids) - set(sources):
                raise ValueError("Brief named a missing source")
            if not slot.keywords or any(not word.strip() for word in slot.keywords):
                raise ValueError("Each brief needs a nonempty search expression")

    request = json.dumps({"source_ids": sources, "profile_topics": list(TOPICS),
                          "instructions": "Fill one slot per relevant topic. Use exact source IDs.",
                          "question": config.question, "hints": config.hypothesis_hints},
                         ensure_ascii=False)
    plan = runtime.generate("decompose", prompt_file("ORCHESTRATOR.md"), request, Plan,
                            lambda: Plan(briefs=templates), validator=validate)
    validate(plan)
    use_local_repeats = config.providers.astra.monthly_token_budget == 0
    n = config.replication_n_local if use_local_repeats else config.replication_n
    return [dict(slot.model_dump(), id=f"h{index:03}", attempts=n,
                 overlap_keys=[f"{slot.topic}/{s}" for s in slot.source_ids],
                 expected_artifact="result.json",
                 done_criterion="Every extracted sentence has a source ID and a page.")
            for index, slot in enumerate(deduplicate(plan.briefs), 1)]


def pages_for(run: Path, manifest: dict, brief: dict) -> list[dict]:
    pages = []
    for doc in manifest["documents"]:
        if doc["source_id"] not in brief["source_ids"] or not doc["parsed_path"]:
            continue
        text = (run / doc["parsed_path"]).read_text(encoding="utf-8")
        if doc["original_path"].lower().endswith(".pdf"):
            fields = re.split(r"(?m)^\[p\. (\d+)\]\r?\n", text)
            numbered = zip(map(int, fields[1::2]), fields[2::2])
        else:
            numbered = [(1, text)]
        pages.extend({"source_id": doc["source_id"], "page": number, "text": content}
                     for number, content in numbered if content.strip())
    return pages
