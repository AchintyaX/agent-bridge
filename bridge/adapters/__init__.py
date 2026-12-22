"""Harness adapters. See base.Adapter."""

from bridge.models import Harness


def get_adapter(harness: Harness, *, binary: str | None = None):
    """Return the adapter instance for a harness. `binary` overrides the CLI path."""
    if harness is Harness.CLAUDE:
        from bridge.adapters.claude import ClaudeAdapter

        return ClaudeAdapter(binary=binary or "claude")
    if harness is Harness.CURSOR:
        from bridge.adapters.cursor import CursorAdapter

        return CursorAdapter(binary=binary or "agent")
    if harness is Harness.PI:
        from bridge.adapters.pi import PiAdapter

        return PiAdapter(binary=binary or "pi")
    raise ValueError(f"unknown harness {harness!r}")
