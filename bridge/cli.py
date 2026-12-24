"""`bridge` command: setup, update, doctor, uninstall, serve, mcp, wait, status, state-update, tui, open,
version."""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
import webbrowser
from collections.abc import Sequence


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bridge",
        description="Let Claude Code, Cursor, Pi and Codex delegate tasks to each other's headless CLIs.",
    )
    sub = p.add_subparsers(dest="command", required=True, metavar="command")

    sp = sub.add_parser("setup", help="install the server, MCP entries and skills (safe to re-run)")
    sp.add_argument("--no-start", action="store_true", help="write the launchd agent but don't start it")
    sp.add_argument("--rotate-token", action="store_true", help="replace the Bridge token with a new one")
    sub.add_parser("doctor", help="check that everything Bridge needs is in place (no model calls)")
    up = sub.add_parser("uninstall", help="remove the launchd agent, MCP entries and skills")
    up.add_argument("--purge", action="store_true", help="also delete the Bridge home folder (~/.bridge)")
    sub.add_parser("serve", help="run the server in the foreground (launchd runs this)")
    mp = sub.add_parser("mcp", help="MCP over stdio, relayed to the server (harnesses run this)")
    mp.add_argument("--url", help=argparse.SUPPRESS)  # tests: relay to another server
    wp = sub.add_parser(
        "wait",
        help="wait for a task, then print one line (run it in the background after delegating)",
        description=(
            "Block until a delegated task finishes or needs you, print one line, and exit with a code: "
            "0 succeeded, 1 failed, 2 usage error, 3 needs the user, 4 cancelled, 5 milestone (--until "
            "milestone), 6 timed out waiting, 7 can't reach Bridge or token refused, 8 unknown task."
        ),
    )
    wp.add_argument("task_id")
    wp.add_argument(
        "--until",
        choices=("terminal", "milestone"),
        default="terminal",
        help="terminal (default): until it finishes or needs you; milestone: also on each new docs entry",
    )
    wp.add_argument("--after", type=int, help="docs entries already seen (with --until milestone)")
    wp.add_argument(
        "--timeout", type=float, default=7200.0, help="give up after this many seconds (default 7200; 0 = never)"
    )
    wp.add_argument("--json", action="store_true", help="print a JSON object instead of a line")
    up = sub.add_parser(
        "update",
        help="install the newest agent-bridge, re-run setup, restart the server when idle",
        description=(
            "Upgrade the uv tool install of agent-bridge, re-run `bridge setup` with it (which ends with "
            "`bridge doctor`), and restart the server onto the new build if no task is unfinished."
        ),
    )
    up.add_argument("--force", action="store_true", help="restart the server even if tasks are running (fails them)")
    su = sub.add_parser(
        "state-update",
        help="finish a task whose worker is stuck: verify and merge its work, or end it",
        description=(
            "Stop a task's stuck worker and finish the task by hand. Default: verify the worker's committed "
            "work (rebasing it onto the target first if needed) and merge it only if every verification "
            "command passes. Prints one line; exit codes as for `bridge wait`, plus 2 when refused."
        ),
    )
    su.add_argument("task_id")
    su.add_argument(
        "--to",
        choices=("done", "failed", "cancelled"),
        default="done",
        help="done (default): verify and merge; failed: end it as failed (needs --reason); cancelled",
    )
    su.add_argument("--reason", help="why it failed (with --to failed); recorded as the task's error")
    su.add_argument("--commit", action="store_true", help="commit work the worker left uncommitted, then verify")
    su.add_argument("--json", action="store_true", help="print a JSON object instead of a line")
    st = sub.add_parser(
        "status",
        help="what's running, what just finished, and which task looks stuck",
        description=(
            "Running tasks with their latest activity, plus tasks that finished recently. A running "
            "task with no worker output or progress entry for 10 minutes is flagged as possibly stuck."
        ),
    )
    st.add_argument("--all", action="store_true", help="list every finished task, not just recent ones")
    st.add_argument("--since", help="how far back 'recently finished' goes: 90s, 10m (default), 2h, 1d")
    st.add_argument("--json", action="store_true", help="print JSON (for scripts and agents)")
    tp = sub.add_parser("tui", help="open the terminal dashboard (needs the server running)")
    tp.add_argument("--all", action="store_true", help="include finished tasks")
    op = sub.add_parser("open", help="open the web dashboard in your browser, signed in")
    op.add_argument("task_id", nargs="?", help="go straight to this task")
    sub.add_parser("version", help="print the version")
    return p


def local_opener() -> urllib.request.OpenerDirector:
    """urllib opener for the local Bridge server: no proxies and no redirects (the requests carry
    the bearer token)."""
    from bridge import config

    return config.local_opener()


def _local_api() -> tuple[str, str | None]:
    """(base URL of the local server from the config, bridge token or None)."""
    from bridge import config, paths

    cfg = config.load_config()
    base_url = config.local_base_url(cfg.host, cfg.port)
    try:
        token = paths.token_file().read_text().strip()
    except OSError:  # missing, or unreadable (e.g. from a sandboxed shell)
        token = ""
    return base_url, token or None


_NO_TOKEN = "No Bridge token found. Run `bridge setup` first."


def _tui(show_all: bool) -> int:
    try:
        from bridge.tui import run
    except ImportError as e:
        print(
            f"The terminal dashboard isn't available ({e}). Reinstall agent-bridge with its dependencies "
            "(it needs the `textual` package), or use `bridge open` for the web dashboard.",
            file=sys.stderr,
        )
        return 1
    base_url, token = _local_api()
    if token is None:
        print(_NO_TOKEN, file=sys.stderr)
        return 1
    return run(base_url=base_url, token=token, show_all=show_all)


def _open(task_id: str | None) -> int:
    """Ask the server for a one-time sign-in link and open it in the browser."""
    from urllib.parse import quote

    base_url, token = _local_api()
    if token is None:
        print(_NO_TOKEN, file=sys.stderr)
        return 1
    request = urllib.request.Request(
        f"{base_url}/api/ui-session", data=b"", method="POST", headers={"Authorization": f"Bearer {token}"}
    )
    try:
        with local_opener().open(request, timeout=10) as response:
            body = json.loads(response.read())
    except urllib.error.HTTPError as e:
        hint = " The token in ~/.bridge/token doesn't match the server's; restart it." if e.code == 401 else ""
        print(f"Bridge server at {base_url} refused the sign-in request (HTTP {e.code}).{hint}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as e:
        print(
            f"Can't reach the Bridge server at {base_url} ({getattr(e, 'reason', e)}). Is it running? "
            "Run `bridge doctor` to check.",
            file=sys.stderr,
        )
        return 1
    url = str(body["login_url"])
    if task_id:
        url += f"#/tasks/{quote(task_id, safe='')}"
    print(url)
    print("This sign-in link works once, within 60 seconds.")
    webbrowser.open(url)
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

            return install.setup(start_service=not args.no_start, rotate=args.rotate_token)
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
        case "mcp":
            from bridge import config, doctor, mcp_relay

            return mcp_relay.main(args.url or doctor.mcp_url(config.load_config()))
        case "wait":
            from bridge import waiting

            return waiting.main(
                args.task_id, until=args.until, after=args.after, timeout_s=args.timeout, as_json=args.json
            )
        case "update":
            from bridge import update

            return update.main(force=args.force)
        case "state-update":
            from bridge import state_update

            return state_update.main(
                args.task_id, to=args.to, reason=args.reason, commit=args.commit, as_json=args.json
            )
        case "status":
            from bridge import status

            return status.main(show_all=args.all, since=args.since, as_json=args.json)
        case "tui":
            return _tui(args.all)
        case "open":
            return _open(args.task_id)
        case "version":
            from bridge import version

            print(f"agent-bridge {version.current().label}")
            return 0
    parser.print_help()
    return 2
