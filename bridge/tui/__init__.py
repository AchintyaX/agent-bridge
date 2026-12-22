"""Terminal dashboard (`bridge tui`): a thin Textual client of the dashboard API.

Imports stay lazy so `import bridge.tui` is cheap and `bridge` commands that don't use the TUI
never load Textual.
"""

from __future__ import annotations


def run(*, base_url: str, token: str, show_all: bool = False) -> int:
    """Run the dashboard against the Bridge server at `base_url` until the user quits."""
    from .app import BridgeApp
    from .client import HttpBridgeApi

    api = HttpBridgeApi(base_url, token)
    app = BridgeApp(api, show_all=show_all)
    result = app.run()
    return result if isinstance(result, int) else 0


__all__ = ["run"]
