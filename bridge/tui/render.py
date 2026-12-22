"""Turning untrusted task data into Rich renderables.

Everything a task carries (description, docs entries, activity, error messages) is written by a
worker or a caller. None of it ever goes through Rich markup: it is cleaned with `clean()` /
`clean_line()` and wrapped in `rich.text.Text`, which does not parse markup.
"""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime
from typing import Any

from rich.text import Text

# Colour only lives in state badges (palette shared with the docs site and the web GUI).
STATE_COLOURS: dict[str, str] = {
    "queued": "#2563eb",
    "running": "#7c3aed",
    "verifying": "#7c3aed",
    "merging": "#7c3aed",
    "succeeded": "#16a34a",
    "failed": "#dc2626",
    "needs_user": "#ca8a04",
    "cancelled": "#475569",
}
TERMINAL = frozenset({"succeeded", "failed", "cancelled", "needs_user"})
BLOCKED_COLOUR = STATE_COLOURS["needs_user"]

# ANSI / VT escape sequences: CSI (ESC [ ... final), OSC (ESC ] ... BEL or ST), DCS/SOS/PM/APC
# (ESC P|X|^|_ ... ST), two-char ESC sequences, and their 8-bit C1 forms.
_ANSI_RE = re.compile(
    r"""
    (?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]              # CSI
    | (?:\x1b\]|\x9d).*?(?:\x07|\x1b\\|\x9c)       # OSC, terminated
    | (?:\x1b[PX^_]|[\x90\x98\x9e\x9f]).*?(?:\x1b\\|\x9c)  # DCS / SOS / PM / APC, terminated
    | \x1b[ -/]*[0-~]                              # other ESC sequences (charset, keypad, ...)
    """,
    re.VERBOSE | re.DOTALL,
)
# C0 controls except \t and \n, DEL, C1 controls, and bidi overrides/isolates ("trojan source").
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f‎‏‪-‮⁦-⁩]")


def clean(value: Any) -> str:
    """Strip ANSI escapes and control characters; keep newlines and tabs (tabs become spaces)."""
    if value is None:
        return ""
    s = str(value).replace("\r\n", "\n").replace("\r", "\n")
    s = _ANSI_RE.sub("", s)
    s = _CONTROL_RE.sub("", s)
    return s.replace("\t", "    ")


def clean_line(value: Any, max_len: int | None = None) -> str:
    """`clean()` folded onto one line, optionally truncated with an ellipsis."""
    s = " ".join(clean(value).split())
    if max_len is not None and len(s) > max_len:
        s = s[: max(0, max_len - 1)] + "…"
    return s


def plain(value: Any, style: str = "", *, one_line: bool = False, max_len: int | None = None) -> Text:
    """Untrusted value -> Text, never parsed as markup."""
    return Text(clean_line(value, max_len) if one_line else clean(value), style=style)


def state_badge(state: Any) -> Text:
    s = clean_line(state) or "unknown"
    colour = STATE_COLOURS.get(s)
    label = f" {s.replace('_', ' ')} "
    if colour is None:
        return Text(label, style="reverse")
    return Text(label, style=f"bold #ffffff on {colour}")


def blocked_badge() -> Text:
    return Text(" BLOCKED ", style=f"bold #ffffff on {BLOCKED_COLOUR}")


def is_terminal(summary: dict[str, Any]) -> bool:
    if "terminal" in summary:
        return bool(summary["terminal"])
    return str(summary.get("state")) in TERMINAL


def format_age(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "—"
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s" if s < 600 else f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    return f"{s // 86400}d{(s % 86400) // 3600}h"


def parse_time(value: Any) -> float | None:
    """ISO-8601 string or epoch number -> epoch seconds."""
    if value is None or value == "":
        return None
    if isinstance(value, int | float):
        return float(value)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def format_time(value: Any) -> str:
    ts = parse_time(value)
    if ts is None:
        return clean_line(value, 40)
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
