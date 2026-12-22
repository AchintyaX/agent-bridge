"""Sanitising untrusted task text for the TUI."""

from __future__ import annotations

from bridge.tui.render import (
    STATE_COLOURS,
    clean,
    clean_line,
    format_age,
    is_terminal,
    parse_time,
    plain,
    state_badge,
)


def test_clean_strips_ansi_and_control_characters():
    s = "\x1b[31mred\x1b[0m \x1b]8;;http://evil\x07link\x1b]8;;\x07 \x07bell\x00 \x9b2Jc1 a‮b\rc"
    assert clean(s) == "red link bell c1 ab\nc"


def test_clean_keeps_newlines_and_expands_tabs():
    assert clean("a\n\tb") == "a\n    b"
    assert clean(None) == ""


def test_clean_line_folds_and_truncates():
    assert clean_line("a\n b   c") == "a b c"
    assert clean_line("abcdefghij", 5) == "abcd…"


def test_plain_never_parses_markup():
    t = plain("[bold red]x[/] [link=file:///etc/passwd]y[/link]")
    assert t.plain == "[bold red]x[/] [link=file:///etc/passwd]y[/link]"
    assert t.spans == []


def test_state_badges_use_the_palette():
    for state, colour in STATE_COLOURS.items():
        badge = state_badge(state)
        assert colour in str(badge.style)
    assert state_badge("needs_user").plain.strip() == "needs user"
    assert "reverse" in str(state_badge("[weird]").style)
    assert state_badge("[weird]").plain.strip() == "[weird]"


def test_terminal_and_time_helpers():
    assert is_terminal({"terminal": True, "state": "running"})
    assert is_terminal({"state": "needs_user"})
    assert not is_terminal({"state": "merging"})
    assert format_age(5) == "5s"
    assert format_age(125) == "2m05s"
    assert format_age(7200) == "2h00m"
    assert format_age(None) == "—"
    assert parse_time("1970-01-01T00:01:00Z") == 60.0
    assert parse_time(12.5) == 12.5
    assert parse_time("not a time") is None
