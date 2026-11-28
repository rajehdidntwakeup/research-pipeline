"""Pack extracted corpus text into self-identifying, token-bounded shards."""

import json
import re
from bisect import bisect_right
from collections.abc import Callable, Iterator


_PAGE = re.compile(r"(?m)^\[p\. \d+\](?:\r?\n|$)")
_SUMMARY = re.compile(
    r"(?im)^[ \t]*(?:#{1,6}[ \t]+)?(?:abstract|table of contents|contents)"
    r"[ \t]*(?::[ \t]*|[ \t]*\r?$)"
)
_SECTION_END = re.compile(
    r"(?im)(?:\n[ \t]*\r?\n|\n(?=\[p\. \d+\]|#{1,6} |"
    r"(?:\d+\.?\s+)?(?:introduction|background|methods|keywords)\b))"
)


def _summary_overlap(body: str) -> str:
    """Repeat the opening paragraph of each explicitly labelled summary."""
    excerpts = []
    for heading in _SUMMARY.finditer(body):
        text_start = heading.end()
        while text_start < len(body) and body[text_start].isspace():
            text_start += 1
        boundary = _SECTION_END.search(body, text_start)
        end = boundary.start() if boundary else len(body)
        excerpts.append(body[heading.start():end].strip())
    return "\n\n".join(excerpts)


def _split_document(
    source: str, header: str, body: str, budget: int, count: Callable[[str], int]
) -> Iterator[str]:
    pages = list(_PAGE.finditer(body))
    starts = [page.start() for page in pages]
    overlap = _summary_overlap(body)
    prefix = header + ("[context]\n" + overlap + "\n[/context]\n" if overlap else "")
    if count(prefix) > budget:
        raise ValueError(f"{source}: source header and required context exceed shard budget {budget}")
    if not body:
        raise ValueError(f"{source}: source header exceeds shard budget {budget}")

    offset = 0
    while offset < len(body):
        page = bisect_right(starts, offset) - 1
        lead = prefix
        if page >= 0 and offset >= pages[page].end():
            lead += pages[page].group().rstrip() + "\n"

        # Probe progressively so a small budget never causes us to tokenize the
        # entire remaining document on every iteration. Only measured fits ship.
        low = offset
        high = min(len(body), offset + max(1, budget))
        while count(lead + body[offset:high]) <= budget:
            low = high
            if high == len(body):
                break
            high = min(len(body), offset + 2 * (high - offset))
        while high - low > 1:
            mid = (low + high) // 2
            if count(lead + body[offset:mid]) <= budget:
                low = mid
            else:
                high = mid

        # Keep a page marker together, including its terminating newline.
        marker = bisect_right(starts, low) - 1
        if marker >= 0 and starts[marker] < low < pages[marker].end():
            low = starts[marker]
        # BPE token counts can increase after truncating a string.
        while low > offset and count(lead + body[offset:low]) > budget:
            low -= 1
            marker = bisect_right(starts, low) - 1
            if marker >= 0 and starts[marker] < low < pages[marker].end():
                low = starts[marker]
        if low == offset:
            raise ValueError(f"{source}: shard budget {budget} cannot fit context and source text")
        yield lead + body[offset:low]
        offset = low


def build_shards(
    documents: dict[str, str], budget: int, count: Callable[[str], int]
) -> list[tuple[str, list[str]]]:
    """Return serialized text and source IDs. The budget includes all markers."""
    if budget <= 0:
        raise ValueError("shard budget must be positive")
    shards: list[tuple[str, list[str]]] = []
    pending = ""
    source_ids: list[str] = []
    for source, body in sorted(documents.items()):
        header = "[source " + json.dumps(source, ensure_ascii=False) + "]\n"
        document = header + body
        candidate = pending + "\n\n" + document if source_ids else document
        if count(candidate) <= budget:
            pending = candidate
            source_ids.append(source)
            continue
        if source_ids:
            shards.append((pending, source_ids))
            pending, source_ids = "", []
        if count(document) <= budget:
            pending, source_ids = document, [source]
        else:
            shards.extend((chunk, [source]) for chunk in
                          _split_document(source, header, body, budget, count))
    if source_ids:
        shards.append((pending, source_ids))
    return shards
