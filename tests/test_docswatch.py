from pathlib import Path

from bridge.docswatch import DocsWatcher, parse_entries

SAMPLE = """# Changelog

Intro text that is not an entry.

## 2026-12-21T10:00:00Z — Set up project
Created the package.

## 2026-12-21T10:05:00+05:30 - Added parser
Parser body
line two

## 2026-12-21T10:10:00Z -- BLOCKED — needs login
## not a timestamp — ignored heading
still body
"""


def test_parse_entries_accepts_all_separators():
    entries = parse_entries(SAMPLE, "CHANGELOG.md")
    assert [e.timestamp for e in entries] == [
        "2026-12-21T10:00:00Z",
        "2026-12-21T10:05:00+05:30",
        "2026-12-21T10:10:00Z",
    ]
    assert [e.title for e in entries] == ["Set up project", "Added parser", "BLOCKED — needs login"]
    assert entries[0].body == "Created the package."
    assert entries[1].body == "Parser body\nline two"
    assert "ignored heading" in entries[2].body
    assert entries[2].blocked and not entries[0].blocked


def test_parse_entries_date_only_and_en_dash():
    entries = parse_entries("## 2026-12-21 – Date only\n## 2026-12-21 10:00 — Space time\n", "DECISIONS.md")
    assert [(e.timestamp, e.title) for e in entries] == [
        ("2026-12-21", "Date only"),
        ("2026-12-21 10:00", "Space time"),
    ]
    assert not entries[0].blocked  # BLOCKED only counts in CHANGELOG.md


def test_blocked_only_in_changelog():
    (e,) = parse_entries("## 2026-12-21T10:00:00Z — BLOCKED — x\n", "DECISIONS.md")
    assert not e.blocked


def test_watcher_missing_dir_then_incremental(tmp_path: Path):
    docs = tmp_path / "docs"
    w = DocsWatcher(docs)
    assert w.poll() == [] and w.all_entries() == []
    docs.mkdir()
    (docs / "CHANGELOG.md").write_text("## 2026-12-21T10:00:00Z — one\nbody\n")
    assert [e.title for e in w.poll()] == ["one"]
    assert w.poll() == []
    with (docs / "CHANGELOG.md").open("a") as f:
        f.write("## 2026-12-21T10:02:00Z — two\n")
    (docs / "DECISIONS.md").write_text("## 2026-12-21T10:01:00Z — chose X\n")
    new = w.poll()
    assert [(e.file, e.title) for e in new] == [("DECISIONS.md", "chose X"), ("CHANGELOG.md", "two")]
    assert [e.title for e in w.all_entries()] == ["one", "chose X", "two"]


def test_watcher_ignores_partial_last_line(tmp_path: Path):
    f = tmp_path / "CHANGELOG.md"
    f.write_text("## 2026-12-21T10:00:00Z — BLOC")
    w = DocsWatcher(tmp_path)
    assert w.poll() == []
    f.write_text("## 2026-12-21T10:00:00Z — BLOCKED — no access\n")
    (entry,) = w.poll()
    assert entry.title == "BLOCKED — no access" and entry.blocked


def test_watcher_rewrite_does_not_rereport(tmp_path: Path):
    f = tmp_path / "CHANGELOG.md"
    f.write_text("## 2026-12-21T10:00:00Z — a\n## 2026-12-21T10:01:00Z — b\n")
    w = DocsWatcher(tmp_path)
    assert len(w.poll()) == 2
    f.write_text("## 2026-12-21T10:00:00Z — a\n")
    assert w.poll() == []
    f.write_text("## 2026-12-21T10:00:00Z — a\n## 2026-12-21T10:03:00Z — c\n")
    assert [e.title for e in w.poll()] == ["c"]


def test_watcher_tolerates_bad_utf8(tmp_path: Path):
    (tmp_path / "CHANGELOG.md").write_bytes(b"## 2026-12-21T10:00:00Z \xe2\x80\x94 ok\n\xff\xfe junk\n")
    (entry,) = DocsWatcher(tmp_path).poll()
    assert entry.title == "ok"
