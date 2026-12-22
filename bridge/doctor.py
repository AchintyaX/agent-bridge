"""`bridge doctor`: free checks (no model calls), each with a fix command. See spec "Installation".

Every subprocess goes through :func:`_run` and every executable lookup through :func:`_which`, so
tests (and ``bridge setup``, which reuses them) can replace both and never touch the real system.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import bridge
from bridge import config, paths

LAUNCHD_LABEL = "io.github.achintyax.agent-bridge"
SKILL_VERSION_FILE = ".bridge-version"
_TIMEOUT_S = 15.0
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""
    fix: str = ""
    warning: bool = False  # shown, but doesn't fail doctor


# --- system seams (tests replace these) -------------------------------------------------------


def _run(argv: list[str], timeout: float = _TIMEOUT_S) -> subprocess.CompletedProcess[str]:
    """Run argv (never through a shell). A missing binary or timeout becomes a non-zero result."""
    try:
        return subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL
        )
    except FileNotFoundError as e:
        return subprocess.CompletedProcess(argv, 127, "", str(e))
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", f"timed out after {timeout:g}s")
    except OSError as e:
        return subprocess.CompletedProcess(argv, 126, "", str(e))


def _which(name: str) -> str | None:
    return shutil.which(name)


def _http_get(url: str, headers: dict[str, str], timeout: float = 3.0) -> int:
    """Return the HTTP status code; raises OSError if nothing answers."""
    req = urllib.request.Request(url, headers=headers)
    # No proxies: the request carries the bridge token and must go straight to the local server.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:  # noqa: S310 (localhost only)
            return int(resp.status)
    except urllib.error.HTTPError as e:
        return int(e.code)


# --- shared locations (also used by install) ---------------------------------------------------


def launchd_plist() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"


def claude_skills_dir() -> Path:
    return Path.home() / ".claude" / "skills"


def cursor_dir() -> Path:
    return Path.home() / ".cursor"


def cursor_mcp_file() -> Path:
    return cursor_dir() / "mcp.json"


def skills_source() -> Path:
    """The skill bundle shipped inside the package."""
    return Path(__file__).parent / "skills"


def bundled_skills() -> list[Path]:
    src = skills_source()
    if not src.is_dir():
        return []
    return sorted(p for p in src.iterdir() if p.is_dir() and p.name.startswith("bridge-"))


def mcp_url(cfg: config.Config) -> str:
    return f"http://{cfg.host}:{cfg.port}/mcp"


def read_token() -> str | None:
    try:
        return paths.token_file().read_text().strip() or None
    except OSError:
        return None


def _out(cp: subprocess.CompletedProcess[str]) -> str:
    return _ANSI.sub("", (cp.stdout or "") + (cp.stderr or "")).strip()


def _first_line(text: str) -> str:
    return text.splitlines()[0].strip() if text.strip() else ""


# --- checks ------------------------------------------------------------------------------------


def _harness_claude(cfg: config.Config) -> Check:
    exe = _which(cfg.claude_bin)
    if not exe:
        return Check(
            "Claude Code CLI",
            False,
            f"`{cfg.claude_bin}` not found on PATH",
            fix="install Claude Code: https://docs.claude.com/en/docs/claude-code",
        )
    version = _first_line(_out(_run([exe, "--version"])))
    auth = _run([exe, "auth", "status"])
    if auth.returncode != 0:
        return Check(
            "Claude Code CLI",
            False,
            f"{version or 'installed'}; not logged in",
            fix="run `claude` and use /login",
        )
    return Check("Claude Code CLI", True, f"{version or 'installed'}; logged in")


def _harness_cursor(cfg: config.Config) -> Check:
    exe = _which(cfg.cursor_bin)
    if not exe:
        return Check(
            "Cursor Agent CLI",
            False,
            f"`{cfg.cursor_bin}` not found on PATH",
            fix="install the Cursor Agent CLI: curl https://cursor.com/install -fsS | bash",
        )
    version = _first_line(_out(_run([exe, "--version"])))
    status = _run([exe, "status"])
    text = _out(status).lower()
    logged_in = status.returncode == 0 and "logged in" in text and "not logged in" not in text
    if not logged_in:
        return Check(
            "Cursor Agent CLI",
            False,
            f"{version or 'installed'}; not logged in",
            fix="agent login",
        )
    return Check("Cursor Agent CLI", True, f"{version or 'installed'}; logged in")


def _server_check(cfg: config.Config) -> Check:
    url = f"http://{cfg.host}:{cfg.port}/health"
    token = read_token()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    fix = (
        f"run `bridge setup`, or `launchctl kickstart -k gui/{os.getuid()}/{LAUNCHD_LABEL}`; "
        f"logs: {paths.bridge_home() / 'logs'}"
    )
    try:
        status = _http_get(url, headers)
    except (OSError, ValueError) as e:
        return Check("Server", False, f"nothing answers on {url} ({e})", fix=fix)
    if 200 <= status < 300:
        return Check("Server", True, f"{url} answers")
    if status in (401, 403):
        return Check("Server", False, f"{url} rejected the token (HTTP {status})", fix="bridge setup")
    return Check("Server", False, f"{url} returned HTTP {status}", fix=fix)


def _claude_mcp_check(cfg: config.Config, installed: bool) -> Check:
    if not installed:
        return Check("Claude MCP entry", False, "skipped: Claude Code CLI not installed", warning=True)
    exe = _which(cfg.claude_bin) or cfg.claude_bin
    cp = _run([exe, "mcp", "get", "bridge"])
    if cp.returncode != 0:
        return Check("Claude MCP entry", False, "`bridge` MCP server not configured", fix="bridge setup")
    return Check("Claude MCP entry", True, "`bridge` configured (user scope)")


def _cursor_mcp_check(cfg: config.Config, installed: bool) -> Check:
    f = cursor_mcp_file()
    if not installed and not cursor_dir().exists():
        return Check("Cursor MCP entry", False, "skipped: Cursor not installed", warning=True)
    try:
        data = json.loads(f.read_text())
    except FileNotFoundError:
        return Check("Cursor MCP entry", False, f"{f} missing", fix="bridge setup")
    except (OSError, ValueError) as e:
        return Check("Cursor MCP entry", False, f"{f} unreadable: {e}", fix=f"fix {f}, then `bridge setup`")
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    entry = servers.get("bridge") if isinstance(servers, dict) else None
    if not isinstance(entry, dict):
        return Check("Cursor MCP entry", False, f"no `bridge` server in {f}", fix="bridge setup")
    if entry.get("url") != mcp_url(cfg):
        return Check(
            "Cursor MCP entry",
            False,
            f"`bridge` points at {entry.get('url')!r}, expected {mcp_url(cfg)}",
            fix="bridge setup",
        )
    return Check("Cursor MCP entry", True, f"`bridge` in {f}")


def _skills_check() -> Check:
    bundle = bundled_skills()
    if not bundle:
        return Check("Skills", True, "this package ships no skills")
    dest = claude_skills_dir()
    bad: list[str] = []
    for skill in bundle:
        try:
            v = (dest / skill.name / SKILL_VERSION_FILE).read_text().strip()
        except OSError:
            bad.append(f"{skill.name} missing")
            continue
        if v != bridge.__version__:
            bad.append(f"{skill.name} is {v}")
    if bad:
        return Check(
            "Skills",
            False,
            f"{', '.join(bad)} (want {bridge.__version__})",
            fix="bridge setup",
        )
    return Check("Skills", True, f"{len(bundle)} installed in {dest} ({bridge.__version__})")


def run_checks() -> list[Check]:
    checks: list[Check] = []
    try:
        cfg = config.load_config()
    except Exception as e:  # noqa: BLE001 - report any config problem as a check
        cfg = config.Config()
        checks.append(
            Check(
                "Config",
                False,
                f"{paths.config_file()}: {e}",
                fix=f"fix or delete {paths.config_file()}, then `bridge setup`",
            )
        )

    checks.append(Check("macOS", sys.platform == "darwin", sys.platform, fix="Bridge runs on macOS only"))
    for tool in ("git", "sandbox-exec"):
        exe = _which(tool)
        checks.append(Check(tool, exe is not None, exe or "not found on PATH", fix="" if exe else f"install {tool}"))

    claude = _harness_claude(cfg)
    cursor = _harness_cursor(cfg)
    # One working harness is enough: a broken one is only a warning while the other works.
    claude.warning = not claude.ok and cursor.ok
    cursor.warning = not cursor.ok and claude.ok
    checks += [claude, cursor]
    checks.append(
        Check(
            "At least one harness usable",
            claude.ok or cursor.ok,
            ", ".join(c.name for c in (claude, cursor) if c.ok) or "none",
            fix="" if claude.ok or cursor.ok else "install and log in to Claude Code or Cursor Agent",
        )
    )

    api_key = bool(os.environ.get("ANTHROPIC_API_KEY"))
    checks.append(
        Check(
            "ANTHROPIC_API_KEY",
            not api_key,
            "set in this shell (Bridge strips it from workers)" if api_key else "not set",
            fix="unset ANTHROPIC_API_KEY to keep interactive sessions on your plan" if api_key else "",
            warning=api_key,
        )
    )

    checks.append(_server_check(cfg))
    checks.append(_claude_mcp_check(cfg, _which(cfg.claude_bin) is not None))
    checks.append(_cursor_mcp_check(cfg, _which(cfg.cursor_bin) is not None))
    checks.append(_skills_check())
    return checks


def failed(checks: list[Check]) -> list[Check]:
    return [c for c in checks if not c.ok and not c.warning]


def print_checks(checks: list[Check]) -> None:
    for c in checks:
        icon = "✅" if c.ok else ("⚠️ " if c.warning else "❌")
        line = f"{icon} {c.name}"
        if c.detail:
            line += f": {c.detail}"
        print(line)
        if not c.ok and c.fix:
            print(f"     fix: {c.fix}")


def main() -> int:
    """Print checks; exit 0 if no failing (non-warning) checks."""
    checks = run_checks()
    print_checks(checks)
    return 1 if failed(checks) else 0
