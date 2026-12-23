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
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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
    # No proxies or redirects: the request carries the bridge token and must go straight to the
    # local server. A 3xx comes back as its status, which the callers treat as a failure.
    opener = config.local_opener()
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


def pi_dir() -> Path:
    """The user's Pi config folder. Bridge writes only mcp.json and its own skills there (setup)."""
    return Path.home() / ".pi" / "agent"


def pi_mcp_file() -> Path:
    return pi_dir() / "mcp.json"


def pi_skills_dir() -> Path:
    return pi_dir() / "skills"


def pi_installed(cfg: config.Config) -> bool:
    """Pi is optional: Bridge configures it only when its CLI or config folder exists."""
    return _which(cfg.pi_bin) is not None or pi_dir().is_dir()


def codex_dir() -> Path:
    """The user's Codex folder ($CODEX_HOME, else ~/.codex). Setup writes only its own skills
    there; the MCP entry goes in through `codex mcp add`."""
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()


def codex_config_file() -> Path:
    return codex_dir() / "config.toml"


def codex_skills_dir() -> Path:
    return codex_dir() / "skills"


def codex_installed(cfg: config.Config) -> bool:
    """Codex is optional: Bridge configures it only when its CLI is on PATH."""
    return _which(cfg.codex_bin) is not None


def skills_source() -> Path:
    """The skill bundle shipped inside the package."""
    return Path(__file__).parent / "skills"


def bundled_skills() -> list[Path]:
    src = skills_source()
    if not src.is_dir():
        return []
    return sorted(p for p in src.iterdir() if p.is_dir() and p.name.startswith("bridge-"))


def mcp_url(cfg: config.Config) -> str:
    return f"{config.local_base_url(cfg.host, cfg.port)}/mcp"


def read_token() -> str | None:
    try:
        return paths.token_file().read_text().strip() or None
    except OSError:
        return None


def claude_config_file() -> Path:
    return Path.home() / ".claude.json"


def _harness_config_files() -> list[Path]:
    """Files a worker can read that may hold an MCP entry: the live configs, setup's own
    `.bak-*` copies of them, and Claude Code's backups of ~/.claude.json."""
    home = Path.home()
    files = [claude_config_file(), cursor_mcp_file(), pi_mcp_file(), codex_config_file()]
    for f in (cursor_mcp_file(), pi_mcp_file()):
        files += sorted(f.parent.glob(f"{f.name}.bak-*"))
    files += sorted(home.glob(".claude.json.backup*"))
    files += sorted((home / ".claude" / "backups").glob(".claude.json.backup*"))
    return files


def token_exposures(token: str) -> list[Path]:
    """Harness config files (and their backups) that contain the token. Older setups wrote it
    into the MCP entries; workers read those files, so a token there is a token every worker has."""
    found = []
    for f in _harness_config_files():
        try:
            if token in f.read_text(errors="replace"):
                found.append(f)
        except OSError:
            continue
    return found


def _relay_entry_problem(entry: dict[str, Any]) -> str | None:
    """Why an mcp.json `bridge` entry isn't the `bridge mcp` relay, or None if it is."""
    if "url" in entry:
        return "`bridge` is an older URL entry that holds the token"
    if entry.get("args") != ["mcp"] or Path(str(entry.get("command", ""))).name != "bridge":
        return f"`bridge` runs {entry.get('command')!r} {entry.get('args')!r}, expected `bridge mcp`"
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


PI_TESTED = ((1, 11), (2, 0))  # Bridge is tested with Pi >=1.11,<2 (its extension API moves fast)
PI_MIN_NODE = (22, 19)
_VERSION = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")


def _version(text: str) -> tuple[int, ...] | None:
    m = _VERSION.search(text)
    return tuple(int(g) for g in m.groups() if g is not None) if m else None


def _pi_node() -> str | None:
    """The node Pi runs on: its launcher prefers a Pi-installed node over the one on PATH."""
    data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    own = data_home / "pi-node" / "current" / "bin" / "node"
    return str(own) if os.access(own, os.X_OK) else _which("node")


def _pi_provider(cfg: config.Config) -> tuple[str, str] | None:
    """("--model", m) when pi_model is set, else ("--provider", p) from Pi's settings.json."""
    if cfg.pi_model:
        return ("--model", cfg.pi_model)
    try:
        settings = json.loads((pi_dir() / "settings.json").read_text())
    except (OSError, ValueError):
        return None
    provider = settings.get("defaultProvider") if isinstance(settings, dict) else None
    return ("--provider", provider) if isinstance(provider, str) and provider else None


def _harness_pi(cfg: config.Config) -> Check:
    """Optional harness: missing is only a warning. Version, Node and provider login.

    `pi auth check --no-refresh` reads the login without refreshing it, so doctor never writes
    to ~/.pi/agent."""
    name = "Pi coding agent"
    exe = _which(cfg.pi_bin)
    if not exe:
        return Check(
            name,
            False,
            f"`{cfg.pi_bin}` not found on PATH (optional)",
            fix="install Pi: curl -fsSL https://pi.dev/install.sh | sh",
            warning=True,
        )
    version = _version(_first_line(_out(_run([exe, "--version"]))))
    label = f"pi {'.'.join(map(str, version))}" if version else "installed"
    node = _pi_node()
    node_version = _version(_out(_run([node, "--version"]))) if node else None
    if node_version is None or node_version[:2] < PI_MIN_NODE:
        found = ".".join(map(str, node_version)) if node_version else "not found"
        return Check(name, False, f"{label}; Node {found}, needs >=22.19", fix="install Node 22.19 or newer")
    target = _pi_provider(cfg)
    if target is None:
        return Check(
            name,
            False,
            f"{label}; no default model",
            fix="pick a model in Pi (/model), or set pi_model in ~/.bridge/config.toml",
        )
    flag, value = target
    cp = _run([exe, "auth", "check", flag, value, "--json", "--no-refresh"])
    try:
        result = json.loads(cp.stdout or "{}")
    except ValueError:
        result = {}
    if not isinstance(result, dict):
        result = {}
    status = result.get("status")
    provider = result.get("provider") or value
    if cp.returncode != 0 or status != "ready":
        reason = result.get("reason")
        why = f"{status or 'not ready'}{f' ({reason})' if reason else ''}"
        return Check(name, False, f"{label}; {provider}: {why}", fix=f"pi auth login {provider}")
    return Check(name, True, f"{label}; {provider} ready")


def _harness_codex(cfg: config.Config) -> Check:
    """Optional harness: missing is only a warning. `codex login status` exits 0 when logged in
    (ChatGPT sign-in or an API key) and changes nothing."""
    name = "Codex CLI"
    exe = _which(cfg.codex_bin)
    if not exe:
        return Check(
            name,
            False,
            f"`{cfg.codex_bin}` not found on PATH (optional)",
            fix="install Codex: npm install -g @openai/codex (or brew install codex)",
            warning=True,
        )
    version = _first_line(_out(_run([exe, "--version"])))
    if _run([exe, "login", "status"]).returncode != 0:
        return Check(name, False, f"{version or 'installed'}; not logged in", fix="codex login")
    return Check(name, True, f"{version or 'installed'}; logged in")


def _pi_version_check(cfg: config.Config) -> Check | None:
    """A warning when the installed Pi is outside the range Bridge is tested with; else None."""
    exe = _which(cfg.pi_bin)
    if not exe:
        return None
    version = _version(_first_line(_out(_run([exe, "--version"]))))
    if version is not None and PI_TESTED[0] <= version[:2] < PI_TESTED[1]:
        return None
    found = ".".join(map(str, version)) if version else "unknown"
    return Check(
        "Pi version",
        False,
        f"{found} is untested; Bridge is tested with >=1.11,<2",
        fix="install Pi 1.11 or a newer 1.x",
        warning=True,
    )


def _server_check(cfg: config.Config) -> Check:
    base = config.local_base_url(cfg.host, cfg.port)
    url = f"{base}/health"
    restart = f"launchctl kickstart -k gui/{os.getuid()}/{LAUNCHD_LABEL}"
    fix = f"run `bridge setup`, or `{restart}`; logs: {paths.bridge_home() / 'logs'}"
    try:
        status = _http_get(url, {})
    except (OSError, ValueError) as e:
        return Check("Server", False, f"nothing answers on {url} ({e})", fix=fix)
    if not 200 <= status < 300:
        return Check("Server", False, f"{url} returned HTTP {status}", fix=fix)
    token = read_token()
    if token is None:
        return Check("Server", False, f"{url} answers, but {paths.token_file()} is missing", fix="bridge setup")
    try:
        status = _http_get(f"{base}/api/tasks?scope=active", {"Authorization": f"Bearer {token}"})
    except (OSError, ValueError) as e:
        return Check("Server", False, f"{base}/api/tasks failed ({e})", fix=fix)
    if status in (401, 403):
        return Check(
            "Server",
            False,
            f"{base} doesn't accept the token in {paths.token_file()} (HTTP {status}): it was started "
            "with an older token",
            fix=f"restart it (this fails running tasks): `{restart}`",
        )
    if not 200 <= status < 300:
        return Check("Server", False, f"{base}/api/tasks returned HTTP {status}", fix=fix)
    return Check("Server", True, f"{url} answers and accepts the token")


def _claude_mcp_check(cfg: config.Config, installed: bool) -> Check:
    if not installed:
        return Check("Claude MCP entry", False, "skipped: Claude Code CLI not installed", warning=True)
    exe = _which(cfg.claude_bin) or cfg.claude_bin
    cp = _run([exe, "mcp", "get", "bridge"])
    if cp.returncode != 0:
        return Check("Claude MCP entry", False, "`bridge` MCP server not configured", fix="bridge setup")
    out = _ANSI.sub("", cp.stdout or "")
    kind = next((ln.split(":", 1)[1].strip() for ln in out.splitlines() if ln.strip().startswith("Type:")), "")
    if kind and kind != "stdio":
        return Check(
            "Claude MCP entry", False, f"`bridge` is an older {kind} entry that holds the token", fix="bridge setup"
        )
    return Check("Claude MCP entry", True, "`bridge` runs `bridge mcp` (user scope)")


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
    if (problem := _relay_entry_problem(entry)) is not None:
        return Check("Cursor MCP entry", False, problem, fix="bridge setup")
    return Check("Cursor MCP entry", True, f"`bridge` in {f} runs `bridge mcp`")


def _pi_mcp_check(cfg: config.Config, installed: bool) -> Check:
    name = "Pi MCP entry"
    if not installed:
        return Check(name, False, "skipped: Pi not installed", warning=True)
    f = pi_mcp_file()
    try:
        data = json.loads(f.read_text())
    except FileNotFoundError:
        return Check(name, False, f"{f} missing", fix="bridge setup")
    except (OSError, ValueError) as e:
        return Check(name, False, f"{f} unreadable: {e}", fix=f"fix {f}, then `bridge setup`")
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    entry = servers.get("bridge") if isinstance(servers, dict) else None
    if not isinstance(entry, dict):
        return Check(name, False, f"no `bridge` server in {f}", fix="bridge setup")
    if (problem := _relay_entry_problem(entry)) is not None:
        return Check(name, False, problem, fix="bridge setup")
    if entry.get("exposure") != "direct":
        return Check(name, False, "`bridge` is not `exposure: direct`, so Pi hides its tools", fix="bridge setup")
    env = entry.get("env") if isinstance(entry.get("env"), dict) else {}
    if "BRIDGE_TASK_TOKEN" in env:
        # Pi refuses to start a server whose config names an unset variable.
        return Check(name, False, "`bridge` passes BRIDGE_TASK_TOKEN, so Pi can't start it", fix="bridge setup")
    return Check(name, True, f"`bridge` in {f} runs `bridge mcp`")


def _codex_mcp_check(cfg: config.Config, installed: bool) -> Check:
    name = "Codex MCP entry"
    if not installed:
        return Check(name, False, "skipped: Codex CLI not installed", warning=True)
    f = codex_config_file()
    try:
        with f.open("rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError:
        return Check(name, False, f"{f} missing", fix="bridge setup")
    except (OSError, tomllib.TOMLDecodeError) as e:
        return Check(name, False, f"{f} unreadable: {e}", fix=f"fix {f}, then `bridge setup`")
    servers = data.get("mcp_servers")
    entry = servers.get("bridge") if isinstance(servers, dict) else None
    if not isinstance(entry, dict):
        return Check(name, False, f"no `bridge` server in {f}", fix="bridge setup")
    if (problem := _relay_entry_problem(entry)) is not None:
        return Check(name, False, problem, fix="bridge setup")
    if entry.get("enabled") is False:
        return Check(name, False, f"`bridge` is disabled in {f}", fix="set `enabled = true`, or run `bridge setup`")
    return Check(name, True, f"`bridge` in {f} runs `bridge mcp`")


def _token_check() -> Check:
    token = read_token()
    if token is None:
        return Check("Token", False, f"{paths.token_file()} missing", fix="bridge setup")
    exposed = token_exposures(token)
    if exposed:
        where = ", ".join(str(f) for f in exposed)
        return Check(
            "Token", False, f"the Bridge token is written in {where}, which workers can read",
            fix="bridge setup (it replaces the entries and rotates the token)",
        )
    return Check("Token", True, "only in ~/.bridge/token (workers can't read it)")


def _skills_check(name: str = "Skills", dest: Path | None = None) -> Check:
    bundle = bundled_skills()
    if not bundle:
        return Check(name, True, "this package ships no skills")
    dest = dest if dest is not None else claude_skills_dir()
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
            name,
            False,
            f"{', '.join(bad)} (want {bridge.__version__})",
            fix="bridge setup",
        )
    return Check(name, True, f"{len(bundle)} installed in {dest} ({bridge.__version__})")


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
    pi = _harness_pi(cfg)
    codex = _harness_codex(cfg)
    harnesses = (claude, cursor, pi, codex)
    usable = [c.name for c in harnesses if c.ok]
    # One working harness is enough: a broken one is only a warning while another works.
    # Pi and Codex are optional, so a missing one is a warning either way.
    for c in harnesses:
        c.warning = c.warning or (not c.ok and bool(usable))
    checks += harnesses
    if pi.ok and (pi_version := _pi_version_check(cfg)) is not None:
        checks.append(pi_version)
    checks.append(
        Check(
            "At least one harness usable",
            bool(usable),
            ", ".join(usable) or "none",
            fix="" if usable else "install and log in to Claude Code, Cursor Agent, Pi or Codex",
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
    checks.append(_token_check())
    checks.append(_claude_mcp_check(cfg, _which(cfg.claude_bin) is not None))
    checks.append(_cursor_mcp_check(cfg, _which(cfg.cursor_bin) is not None))
    pi_here = pi_installed(cfg)
    checks.append(_pi_mcp_check(cfg, pi_here))
    codex_here = codex_installed(cfg)
    checks.append(_codex_mcp_check(cfg, codex_here))
    checks.append(_skills_check())
    if pi_here:
        checks.append(_skills_check("Pi skills", pi_skills_dir()))
    if codex_here:
        checks.append(_skills_check("Codex skills", codex_skills_dir()))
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
