"""Match the main document's bibliography against the uploaded reference files.

Every step is deterministic and heuristic. It reports what it could and could not
match; an unmatched entry is never treated as proof about the work itself.
"""

import re
from bisect import bisect_right
from collections import Counter
from pathlib import Path

from .planning import pages_for


_HEADING = re.compile(
    r"(?im)^[ \t]*(?:#{1,6}[ \t]+)?(?:\d{1,2}[.)]?[ \t]+)?"
    r"(?:references|bibliography|works cited|reference list|literature cited|cited literature)"
    r"[ \t]*:?[ \t]*\r?$")
_NUMBERED = re.compile(r"\s*(?:\[(\d{1,4})\]|(\d{1,3})[.)])\s*(?=\S)")
_YEAR = re.compile(r"(?<![\d.])((?:1[89]|20)\d{2})[a-z]?(?![\d.])")
_DOI = re.compile(r"\b10\.\d{4,9}/[^\s\"'<>\[\]]+", re.I)
_ARXIV = re.compile(r"(?<![\d.])\d{4}\.\d{4,5}(?:v\d+)?(?![\d.])")
_URL = re.compile(r"https?://[^\s\"'<>\[\]]+", re.I)
_BRACKET = re.compile(r"\[(\d{1,3}(?:\s*[,;–-]\s*\d{1,3})*)\]")
_SURNAME = re.compile(r"\s*[\"'\[]*([A-Z][A-Za-z'\-]{2,})")
_HEAD_CHARS = 2500
_STOP = set("""
    a an and are as at be been being by for from in into is it its of on or our that the their
    them then there these they this those to was were when which while who with within without
    can could has have had may might must shall should will would also more most much new not no
    nor only other over some such than very both each every all any
    journal journals proceedings association american international european national world
    society review reviews volume vol edition press university college conference paper papers
    study studies article research analysis results conclusions introduction abstract methods
    department school institute published publication transactions letters bulletin springer
    elsevier wiley oxford cambridge routledge sage frontiers plos bmc mdpi ieee acm
""".split())
_TOKEN = re.compile(r"[^\W_]+")


def _tokens(text: str) -> list[str]:
    return [word for word in _TOKEN.findall(text.casefold())
            if len(word) >= 3 and not word.isdigit() and word not in _STOP]


def _starts_entry(line: str) -> bool:
    """An author-year entry begins with authors, then a year set off by punctuation."""
    match = _YEAR.search(line)
    return bool(match and line[:match.start()].count(" ") <= 12 and re.match(r"\s*[A-Z0-9\"'\[]", line)
                and line[match.start() - 1:match.start()] in (" ", "(")
                and line[match.end():match.end() + 1] in (".", ",", ")"))


def _split_entries(section: str) -> list[dict]:
    """Return bibliography entries with a display key. Numbered lists split on their markers."""
    lines = section.splitlines()
    numbered = [(index, int(match.group(1) or match.group(2)), match.end())
                for index, line in enumerate(lines) if (match := _NUMBERED.match(line))]
    if len(numbered) >= 2 and all(b[1] > a[1] for a, b in zip(numbered, numbered[1:])):
        groups = [(number, "\n".join([lines[start][cut:]] + lines[start + 1:end]))
                 for (_, number, cut), start, end in zip(numbered, [n[0] for n in numbered],
                                                       [n[0] for n in numbered[1:]] + [len(lines)])]
    else:
        groups = []
        for block in re.split(r"\n\s*\n", section):
            current = []
            for line in block.splitlines():
                # Extracted PDFs rarely keep blank lines between entries.
                if current and len("\n".join(current)) >= 60 and _starts_entry(line):
                    groups.append((None, "\n".join(current)))
                    current = []
                current.append(line)
            if current:
                groups.append((None, "\n".join(current)))
    entries = []
    for order, (number, text) in enumerate(groups, 1):
        text = " ".join(text.split())
        if len(text) < 20:
            continue
        year, surname = _YEAR.search(text), _SURNAME.match(text)
        entries.append({
            "key": f"[{number}]" if number is not None else (
                f"{surname.group(1)}, {year.group(1)}" if year and surname else f"entry {order}"),
            "number": number, "year": year.group(1) if year else None,
            "surname": surname.group(1) if surname else None, "text": text})
    return entries


def _identifiers(text: str) -> set[str]:
    found = {value.casefold().rstrip(".,;:)") for value in _DOI.findall(text)}
    found.update("arxiv:" + value for value in _ARXIV.findall(text))
    found.update(value.casefold().rstrip(".,;:)") for value in _URL.findall(text))
    return found


def _sentences(text: str) -> list[str]:
    found = []
    for paragraph in re.split(r"\n\s*\n", text):
        found.extend(part.strip() for part in re.split(r"(?<=[.!?])\s+(?=[A-Z\[(\"“])", paragraph))
    return [part for part in found if part]


def _expand(group: str) -> list[int]:
    numbers = []
    for part in re.split(r"[,;]", group):
        bounds = re.split(r"\s*[–-]\s*", part)
        if len(bounds) == 2 and 0 < int(bounds[1]) - int(bounds[0]) <= 30:
            numbers.extend(range(int(bounds[0]), int(bounds[1]) + 1))
        elif bounds[0].isdigit():
            numbers.append(int(bounds[0]))
    return numbers


def _citing_contexts(body_pages: list[tuple[int, str]], entries: list[dict]) -> dict[int, list[dict]]:
    """Sentences outside the bibliography that cite each entry, keyed by entry index."""
    numbered = {entry["number"]: index for index, entry in enumerate(entries) if entry["number"] is not None}
    named = [(index, re.compile(r"\b" + re.escape(entry["surname"]) + r"\b[^.\n]{0,80}?" + entry["year"]))
             for index, entry in enumerate(entries)
             if entry["number"] is None and entry["surname"] and entry["year"]]
    contexts = {}
    for page, text in body_pages:
        for sentence in _sentences(text):
            cited = {numbered[number] for group in _BRACKET.findall(sentence)
                     for number in _expand(group) if number in numbered}
            cited.update(index for index, pattern in named if pattern.search(sentence))
            for index in sorted(cited):
                listing = contexts.setdefault(index, [])
                if len(listing) < 2 and all(row["text"] != sentence[:240] for row in listing):
                    listing.append({"page": page, "text": sentence[:240]})
    return contexts


def _match(entries: list[dict], references: list[dict]) -> list[int | None]:
    """Return the matched reference index for each entry. A reference matches one entry at most."""
    if not references:
        return [None] * len(entries)
    frequency = Counter(token for reference in references for token in reference["vocabulary"])
    weight = {token: 1 / frequency[token] for token in frequency}
    ranked_all = []
    for entry in entries:
        tokens = entry["tokens"]
        ranked = []
        for index, reference in enumerate(references):
            if entry["identifiers"] & reference["identifiers"]:
                ranked.append((2.0, index))
                continue
            if len(tokens) < 3:
                continue
            total = sum(weight.get(token, 1) for token in tokens)
            shared = sum(weight.get(token, 1) for token in tokens if token in reference["vocabulary"])
            phrase = next((size for size in range(min(8, len(tokens)), 3, -1)
                           if any(tuple(tokens[i:i + size]) in reference["phrases"]
                                  for i in range(len(tokens) - size + 1))), 0)
            ranked.append((shared / total + phrase / 100 + (0.5 if phrase >= 5 else 0.25 if phrase else 0),
                           index))
        ranked.sort(reverse=True)
        if ranked:
            best, index = ranked[0]
            # A weak or nearly tied resemblance is not evidence of a match.
            clear = best >= 2 or (best >= 0.85 and (len(ranked) == 1 or best - ranked[1][0] >= 0.1))
            ranked_all.append((best if clear else 0.0, index if clear else None))
        else:
            ranked_all.append((0.0, None))
    assigned, taken = [None] * len(entries), set()
    for entry_index, (score, index) in sorted(enumerate(ranked_all), key=lambda item: (-item[1][0], item[0])):
        if index is not None and index not in taken:
            assigned[entry_index] = index
            taken.add(index)
    return assigned


def _title(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("[p. ")]
    return " ".join(lines[:2])[:200]


def build_reference_map(run: Path, manifest: dict) -> dict | None:
    """Compare the main document's bibliography with the other parsed sources."""
    main = next((doc for doc in manifest["documents"] if doc.get("role") == "main" and doc["parsed_path"]), None)
    if main is None:
        return None
    pages = pages_for(run, manifest, {"source_ids": [main["source_id"]]})
    full, starts = "", []
    for page in pages:
        starts.append(len(full))
        full += "\n" + page["text"]
    headings = list(_HEADING.finditer(full))
    heading, entries = None, []
    if headings:
        # A running head can repeat the heading on later pages, and a table of contents
        # can mention it early. Keep the split that holds the most entries, provided the
        # text after it mostly consists of dated entries rather than body paragraphs.
        candidates = []
        for match in headings[-12:]:
            found = _split_entries(full[match.end():])
            dated = sum(entry["year"] is not None for entry in found)
            candidates.append((len(found) if dated >= 0.6 * len(found) else 0, match, found))
        heading, entries = max(candidates, key=lambda row: (row[0], row[1].start()))[1:]
    cut = heading.start() if heading else len(full)

    def page_at(offset):
        return pages[max(0, bisect_right(starts, offset) - 1)]["page"]

    body_pages = [(page["page"], text) for page, start in zip(pages, starts)
                  if (text := full[start + 1:min(start + 1 + len(page["text"]), cut)]).strip()]
    references = []
    for doc in manifest["documents"]:
        if doc["parsed_path"] and doc["source_id"] != main["source_id"]:
            head = (run / doc["parsed_path"]).read_text(encoding="utf-8")[:_HEAD_CHARS]
            tokens = _tokens(head)
            references.append({
                "source_id": doc["source_id"], "title": _title(head), "identifiers": _identifiers(head),
                "vocabulary": set(tokens),
                "phrases": {tuple(tokens[i:i + size]) for size in range(4, 9)
                            for i in range(len(tokens) - size + 1)}})
    for entry in entries:
        entry["tokens"], entry["identifiers"] = _tokens(entry["text"]), _identifiers(entry["text"])
    assigned = _match(entries, references)
    contexts = _citing_contexts(body_pages, entries)
    rows = []
    for index, reference_index in enumerate(assigned):
        reference = references[reference_index] if reference_index is not None else None
        rows.append({"key": entries[index]["key"], "text": entries[index]["text"][:300],
                     "source_id": reference["source_id"] if reference else None,
                     "title": reference["title"] if reference else None,
                     "cited_on_pages": sorted({row["page"] for row in contexts.get(index, [])}),
                     "citing_context": contexts.get(index, [])})
    used = {index for index in assigned if index is not None}
    return {"main_document": main["source_id"], "bibliography_page": page_at(cut) if heading else None,
            "bibliography_found": heading is not None, "entries": len(entries),
            "matched": len(used), "missing": [row for row in rows if row["source_id"] is None],
            "unmatched_uploads": [reference["source_id"] for index, reference in enumerate(references)
                                  if index not in used],
            "references": [row for row in rows if row["source_id"]]}
