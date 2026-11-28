"""Literature-review evidence consists of source quotations with page locations."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..planning import TOPICS


class Claim(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    source_id: Annotated[str, Field(min_length=1)]
    page: Annotated[int, Field(ge=1)]
    text: Annotated[str, Field(min_length=1)]


class Result(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    claims: list[Claim]
    value: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def check_count(self):
        unique = {(claim.source_id, claim.page, claim.text) for claim in self.claims}
        if len(unique) != len(self.claims) or self.value != len(unique):
            raise ValueError("value must equal the number of distinct cited claims")
        return self


def topic_keywords(brief: dict) -> list[str]:
    topic = brief.get("topic", "").casefold()
    words = [word.strip() for word in brief.get("keywords", []) if word.strip()]
    for label, _, defaults in TOPICS:
        if label.rstrip("s") in topic:
            words.extend(defaults)
    return list(dict.fromkeys(words))


def extract_quotes(pages, source_ids, keywords):
    """Pure stdlib extraction routine also embedded in the Docker program."""
    import re

    keywords = [re.escape(term) for term in keywords if term.strip()]
    if not keywords:
        return {"claims": [], "value": 0}
    pattern = re.compile(r"(?<!\w)(?:" + "|".join(keywords) + r")(?!\w)", re.IGNORECASE)
    claims = []
    seen = set()
    for page in pages:
        if page["source_id"] not in source_ids:
            continue
        # Keep internal whitespace from soft-wrapped PDF paragraphs. A citation
        # must be an exact substring of the original page.
        paragraphs = re.split(r"\r?\n[ \t]*\r?\n|(?m:^[ \t]*#{1,6}[ \t]+[^\r\n]*$)", page["text"])
        for paragraph in paragraphs:
            for part in re.split(r"(?<=[.!?])\s+", paragraph):
                sentence = part.strip()
                key = (page["source_id"], page["page"], sentence)
                if sentence and key not in seen and pattern.search(sentence):
                    claims.append({"source_id": key[0], "page": key[1], "text": sentence})
                    seen.add(key)
    return {"claims": claims, "value": len(claims)}


def template_result(brief: dict, pages: list[dict]) -> Result:
    extraction = extract_quotes(pages, brief["source_ids"], topic_keywords(brief))
    return Result.model_validate(extraction)


def check_sources(result: Result, brief: dict, pages: list[dict]) -> None:
    allowed = set(brief["source_ids"])
    texts = {(p["source_id"], p["page"]): p["text"] for p in pages if p["source_id"] in allowed}
    for claim in result.claims:
        text = texts.get((claim.source_id, claim.page))
        if text is None or not claim.text.strip() or claim.text not in text:
            raise ValueError(f"claim is not present at {claim.source_id}, page {claim.page}")
