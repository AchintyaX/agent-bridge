"""Reads progress from docs_path (DECISIONS.md, CHANGELOG.md). M8: BLOCKED entries."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

from bridge.models import DocsEntry

DOCS_FILES = ("DECISIONS.md", "CHANGELOG.md")

# `## <ISO-8601> — <title>`. The separator is an em dash (also en dash, " - " and " -- "),
# always surrounded by whitespace so a timezone offset like "+05:30" isn't mistaken for it.
_HEADING = re.compile(
    r"^##[ \t]+"
    r"(?P<ts>\d{4}-\d{2}-\d{2}"
    r"(?:[T ]\d{2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?)?"
    r"(?:Z|[+-]\d{2}(?::?\d{2})?)?)"
    r"[ \t]+(?:—|–|--|-)[ \t]+"
    r"(?P<title>\S.*?)[ \t]*$"
)


def parse_entries(text: str, file: str) -> list[DocsEntry]:
    """Split on headings `## <ISO-8601 timestamp> — <title>` (em dash; also accept ' - ' and ' -- ').

    Text before the first heading is ignored. Lines that look like headings but don't match the
    format are kept as part of the previous entry's body.
    """
    entries: list[DocsEntry] = []
    current: tuple[str, str] | None = None
    body: list[str] = []

    def flush() -> None:
        if current is not None:
            entries.append(DocsEntry(file=file, timestamp=current[0], title=current[1], body="\n".join(body).strip()))

    for line in text.splitlines():
        m = _HEADING.match(line)
        if m:
            flush()
            current = (m.group("ts"), m.group("title"))
            body = []
        elif current is not None:
            body.append(line)
    flush()
    return entries


def _sort_key(entry: DocsEntry) -> float:
    """Epoch seconds for ordering across files; naive timestamps are taken as UTC."""
    try:
        dt = datetime.fromisoformat(entry.timestamp.replace(",", "."))
    except ValueError:
        return float("inf")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _sorted(entries: list[DocsEntry]) -> list[DocsEntry]:
    # Stable: entries of one file keep their file order when timestamps tie or don't parse.
    return sorted(entries, key=_sort_key)


class DocsWatcher:
    """Tracks, per file, how many entries it has already returned.

    Only complete lines are parsed (text after the last newline may be a write in progress), so a
    heading is reported once it's fully written. An entry's body may still grow after it was
    returned; poll() reports each heading once. If a file shrinks (rewritten, against the worker
    contract), the counter is reset to the new count and nothing old is re-reported.
    """

    def __init__(self, docs_path: Path) -> None:
        self.docs_path = Path(docs_path)
        self._seen: dict[str, int] = {name: 0 for name in DOCS_FILES}

    def _read(self, name: str) -> list[DocsEntry]:
        try:
            raw = (self.docs_path / name).read_bytes()
        except OSError:
            return []
        cut = raw.rfind(b"\n")
        if cut < 0:
            return []
        return parse_entries(raw[: cut + 1].decode("utf-8", errors="replace"), name)

    def counts(self) -> dict[str, int]:
        """How many entries each file has now (complete headings only)."""
        return {name: len(self._read(name)) for name in DOCS_FILES}

    def since(self, seen: dict[str, int]) -> tuple[list[DocsEntry], dict[str, int]]:
        """Stateless poll: entries past `seen` (per file), oldest first, and the new counts. A
        file that shrank (rewritten, against the worker contract) reports nothing old again."""
        new: list[DocsEntry] = []
        counts: dict[str, int] = {}
        for name in DOCS_FILES:
            entries = self._read(name)
            before = max(0, seen.get(name, 0))
            if len(entries) > before:
                new.extend(entries[before:])
            counts[name] = len(entries)
        return _sorted(new), counts

    def seen(self) -> dict[str, int]:
        """Entries per file that poll() has returned so far."""
        return dict(self._seen)

    def poll(self) -> list[DocsEntry]:
        """Entries added since the last poll (both files), oldest first."""
        new: list[DocsEntry] = []
        for name in DOCS_FILES:
            entries = self._read(name)
            seen = self._seen[name]
            if len(entries) > seen:
                new.extend(entries[seen:])
            self._seen[name] = len(entries)
        return _sorted(new)

    def all_entries(self) -> list[DocsEntry]:
        out: list[DocsEntry] = []
        for name in DOCS_FILES:
            out.extend(self._read(name))
        return _sorted(out)
