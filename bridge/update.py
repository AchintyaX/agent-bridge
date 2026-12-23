"""`bridge update`: install the newest agent-bridge, refresh what `bridge setup` installs, and restart
the server onto it when no task is running.

It works on the `uv tool install` of agent-bridge, whichever `bridge` runs it, and never imports
code after the upgrade: uv rewrites the tool's files under this process, so the new build is run
as a separate `bridge` process and read from its metadata on disk.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from bridge import config, paths, version
from bridge.doctor import LAUNCHD_LABEL
from bridge.models import Task
from bridge.store import TaskStore

DIST = version.DIST
HEALTH_WAIT_S = 30.0
INSTALL_HINT = "uv tool install git+https://github.com/AchintyaX/agent-bridge.git"


@dataclass
class Tool:
    uv: str
    tool_dir: Path  # `uv tool dir`
    bin_dir: Path  # `uv tool dir --bin`

    @property
    def bridge(self) -> Path:
        return self.bin_dir / "bridge"

    def build(self) -> version.Build | None:
        """The build of the tool install, read from its metadata on disk (None: not installed)."""
        found = sorted((self.tool_dir / DIST).glob("lib/python*/site-packages/agent_bridge-*.dist-info"))
        return version.at(found[-1]) if found else None


def _run(argv: list[str], **kw) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, **kw)


def find_tool() -> Tool | str:
    """The uv tool install, or why it can't be updated."""
    uv = shutil.which("uv")
    if uv is None:
        return f"`uv` isn't on PATH. Bridge updates through the uv tool install ({INSTALL_HINT})."
    dirs = [_run([uv, "tool", "dir"]), _run([uv, "tool", "dir", "--bin"])]
    if any(p.returncode != 0 or not p.stdout.strip() for p in dirs):
        return f"`uv tool dir` failed: {(dirs[0].stderr or dirs[1].stderr).strip()}"
    return Tool(uv, Path(dirs[0].stdout.strip()), Path(dirs[1].stdout.strip()))


def setup_env(tool: Tool) -> dict[str, str]:
    """The environment for the tool's `bridge setup`: setup writes the path of whichever `bridge`
    is first on PATH into the launchd agent and every MCP entry, so that must be the tool's, not
    the one running this (e.g. a checkout's .venv under `uv run`)."""
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    drop = {str(tool.bin_dir), str(Path(sys.prefix) / "bin"), str(Path(sys.executable).parent)}
    keep = [p for p in env.get("PATH", "").split(os.pathsep) if p and p not in drop]
    env["PATH"] = os.pathsep.join([str(tool.bin_dir), *keep])
    return env


def server_health(cfg: config.Config, timeout: float = 3.0) -> dict | None:
    """/health's JSON, or None if nothing answers."""
    url = f"{config.local_base_url(cfg.host, cfg.port)}/health"
    try:
        with config.local_opener().open(urllib.request.Request(url), timeout=timeout) as resp:  # noqa: S310
            body = json.loads(resp.read() or b"{}")
    except (OSError, ValueError, urllib.error.HTTPError):
        return None
    return body if isinstance(body, dict) and body.get("ok") else None


def active_tasks() -> list[Task]:
    if not paths.db_file().exists():
        return []
    return TaskStore(paths.db_file()).list(terminal=False)


def restart_server(cfg: config.Config, want: str) -> str | None:
    """kickstart -k the launchd agent and wait until /health reports build `want`. None if it
    does, else what went wrong."""
    service = f"gui/{os.getuid()}/{LAUNCHD_LABEL}"
    p = _run(["launchctl", "kickstart", "-k", service])
    if p.returncode != 0:
        return f"`launchctl kickstart -k {service}` failed: {(p.stderr or p.stdout).strip()}"
    deadline = time.monotonic() + HEALTH_WAIT_S
    health = None
    while time.monotonic() < deadline:
        health = server_health(cfg, timeout=1.0)
        if health and (health.get("build") == want or "build" not in health):
            return None  # no "build": a version from before /health reported it, so it can't say
        time.sleep(0.5)
    if health is None:
        return f"the server didn't answer within {HEALTH_WAIT_S:.0f}s; logs: {paths.bridge_home() / 'logs'}"
    return f"the server came back on build {health.get('build') or health.get('version')}, not {want}"


def main(*, force: bool) -> int:
    if os.environ.get("BRIDGE_TASK_TOKEN", "").strip():
        print("bridge update: Bridge workers can't update Bridge.", file=sys.stderr)
        return 2
    tool = find_tool()
    if isinstance(tool, str):
        print(f"bridge update: {tool}", file=sys.stderr)
        return 1
    before = tool.build()
    if before is None:
        print(
            f"bridge update: agent-bridge isn't installed with `uv tool install` (nothing in {tool.tool_dir}). "
            f"Install it with `{INSTALL_HINT}`, then run `bridge setup`.",
            file=sys.stderr,
        )
        return 1

    print(f"Upgrading agent-bridge (installed: {before.label})...", flush=True)
    p = _run([tool.uv, "tool", "upgrade", DIST])
    if p.returncode != 0:
        print(f"bridge update: `uv tool upgrade {DIST}` failed:\n{(p.stderr or p.stdout).strip()}", file=sys.stderr)
        return 1
    after = tool.build() or before
    changed = after.id != before.id
    print(f"agent-bridge {before.label} -> {after.label}" if changed else f"Already up to date: {after.label}")

    print(f"\nRunning `{tool.bridge} setup`:", flush=True)
    setup_rc = subprocess.run([str(tool.bridge), "setup"], stdin=subprocess.DEVNULL, env=setup_env(tool)).returncode

    cfg = config.load_config()
    problems = 1 if setup_rc != 0 else 0
    health = server_health(cfg)
    running_build = (health or {}).get("build") or (health or {}).get("version")
    print()
    if health is None:
        print("Server: not answering, so nothing to restart. `bridge doctor` above says why.")
        problems = 1
    elif health.get("build") == after.id:
        print(f"Server: runs {after.label}.")
    else:
        busy = active_tasks()
        if busy and not force:
            ids = ", ".join(t.id for t in busy[:5]) + (", ..." if len(busy) > 5 else "")
            print(
                f"Server: still runs the old build ({running_build}): {len(busy)} task(s) unfinished ({ids}), and a "
                "restart would fail them. Run `bridge update` again once `bridge status` shows none running "
                "(it only restarts the server then), or `bridge update --force` to restart now."
            )
        else:
            if busy:
                print(f"Restarting the server with {len(busy)} task(s) unfinished: they end as failed.", flush=True)
            err = restart_server(cfg, after.id)
            if err:
                print(f"Server: restart failed: {err}")
                problems = 1
            else:
                print(f"Server: restarted; it runs {after.label}.")
    if changed:
        print("Restart open Claude Code, Cursor, Pi and Codex sessions to pick up the refreshed skills.")
    return problems
