"""`bridge` command: setup, doctor, uninstall, serve, status, version."""

from __future__ import annotations

import argparse
import time
from collections.abc import Sequence

import bridge


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bridge",
        description="Let Claude Code and Cursor delegate tasks to each other's headless CLIs.",
    )
    sub = p.add_subparsers(dest="command", required=True, metavar="command")

    sp = sub.add_parser("setup", help="install the server, MCP entries and skills (safe to re-run)")
    sp.add_argument("--no-start", action="store_true", help="write the launchd agent but don't start it")
    sub.add_parser("doctor", help="check that everything Bridge needs is in place (no model calls)")
    up = sub.add_parser("uninstall", help="remove the launchd agent, MCP entries and skills")
    up.add_argument("--purge", action="store_true", help="also delete the Bridge home folder (~/.bridge)")
    sub.add_parser("serve", help="run the server in the foreground (launchd runs this)")
    st = sub.add_parser("status", help="list tasks")
    st.add_argument("--all", action="store_true", help="include finished tasks")
    sub.add_parser("version", help="print the version")
    return p


def _age(seconds: float) -> str:
    s = max(0, int(seconds))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= size:
            return f"{s // size}{unit}"
    return f"{s}s"


def _short(text: str, width: int = 60) -> str:
    line = " ".join(text.split())
    return line if len(line) <= width else line[: width - 1] + "…"


def _status(show_all: bool) -> int:
    from bridge import paths
    from bridge.store import TaskStore

    db = paths.db_file()
    if not db.exists():
        print("no tasks yet")
        return 0
    tasks = TaskStore(db).list()
    if not show_all:
        tasks = [t for t in tasks if not t.state.terminal]
    if not tasks:
        print("no active tasks" + ("" if show_all else " (use --all to include finished ones)"))
        return 0
    now = time.time()
    rows = [
        (t.id, str(t.spec.harness), str(t.state), _age(now - t.created_at), _short(t.spec.description))
        for t in tasks
    ]
    header = ("ID", "HARNESS", "STATE", "AGE", "DESCRIPTION")
    widths = [max(len(r[i]) for r in [header, *rows]) for i in range(4)]
    for r in [header, *rows]:
        print("  ".join(c.ljust(w) for c, w in zip(r[:4], widths, strict=True)) + "  " + r[4])
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:  # --help / usage errors
        return e.code if isinstance(e.code, int) else (0 if e.code is None else 2)

    match args.command:
        case "setup":
            from bridge import install

            return install.setup(start_service=not args.no_start)
        case "doctor":
            from bridge import doctor

            return doctor.main()
        case "uninstall":
            from bridge import install

            return install.uninstall(purge=args.purge)
        case "serve":
            from bridge import config, server

            server.serve(config.load_config())
            return 0
        case "status":
            return _status(args.all)
        case "version":
            print(f"agent-bridge {bridge.__version__}")
            return 0
    parser.print_help()
    return 2
