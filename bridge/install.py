"""`bridge setup` / `bridge uninstall`. Idempotent; never clobbers user config.

setup: ~/.bridge (config.toml, token, tasks/, worktrees/, run/) -> launchd agent (restarted only
when the plist changed or the service isn't loaded, so running tasks survive a re-run) -> Claude MCP
entry (claude mcp add-json --scope user ...) -> Cursor ~/.cursor/mcp.json entry (backup, merge)
-> Pi ~/.pi/agent/mcp.json entry (same, only when Pi is installed) -> Codex entry (codex mcp add,
only when Codex is installed) -> skill bundle into ~/.claude/skills (and ~/.pi/agent/skills,
~/.codex/skills) -> doctor. See spec "Installation".

Every MCP entry runs `bridge mcp` (bridge.mcp_relay), which reads the token from ~/.bridge/token
when it connects: no harness config holds the token, so a worker (which reads those configs but
not ~/.bridge/token) never gets it. Setup rotates the token when it replaces an older entry that
held it, or when asked (`--rotate-token`).

All subprocesses go through ``doctor._run`` and executable lookups through ``doctor._which``;
all home-directory paths derive from ``Path.home()`` / ``paths.bridge_home()``.
"""

from __future__ import annotations

import json
import os
import plistlib
import secrets
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import bridge
from bridge import config, doctor, paths
from bridge.doctor import LAUNCHD_LABEL, SKILL_VERSION_FILE

# Literal placeholders: each CLI expands these itself when it starts `bridge mcp`, so a worker's
# relay gets its task token and a person's relay gets an empty value.
CLAUDE_TASK_ENV = "${BRIDGE_TASK_TOKEN:-}"
CURSOR_TASK_ENV = "${env:BRIDGE_TASK_TOKEN}"
_DEFAULT_PATH = ["/usr/local/bin", "/opt/homebrew/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]

_sleep = time.sleep  # tests replace


class _Steps:
    """Prints one line per step and remembers whether any failed."""

    def __init__(self) -> None:
        self.failed = False

    def ok(self, msg: str) -> None:
        print(f"✅ {msg}")

    def skip(self, msg: str) -> None:
        print(f"⏭️  {msg}")

    def fail(self, msg: str) -> None:
        self.failed = True
        print(f"❌ {msg}")


# --- helpers -----------------------------------------------------------------------------------


def _write_private(path: Path, text: str) -> None:
    """Create ``path`` with mode 0600 (fails if it exists)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    tmp.write_text(text)
    if path.exists():
        shutil.copymode(path, tmp)
    os.replace(tmp, path)


def _backup(path: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = path.with_name(f"{path.name}.bak-{stamp}")
    n = 1
    while dest.exists():
        dest = path.with_name(f"{path.name}.bak-{stamp}-{n}")
        n += 1
    shutil.copy2(path, dest)
    return dest


def _gui_domain() -> str:
    return f"gui/{os.getuid()}"


def bridge_executable() -> str:
    found = doctor._which("bridge")
    return found if found else str(Path(sys.argv[0]).resolve())


def launchd_plist_dict(cfg: config.Config) -> dict[str, Any]:
    exe = bridge_executable()
    logs = paths.bridge_home() / "logs"
    path_dirs: list[str] = [str(Path(exe).parent)]
    # node: Pi's CLI is a Node script (`#!/usr/bin/env node`).
    for tool in (cfg.claude_bin, cfg.cursor_bin, cfg.pi_bin, cfg.codex_bin, "node", "git"):
        found = doctor._which(tool)
        if found:
            path_dirs.append(str(Path(found).parent))
    path_dirs += _DEFAULT_PATH
    env_path = ":".join(dict.fromkeys(path_dirs))  # de-dup, keep order
    return {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": [exe, "serve"],
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(logs / "server.out.log"),
        "StandardErrorPath": str(logs / "server.err.log"),
        "EnvironmentVariables": {"PATH": env_path, "BRIDGE_HOME": str(paths.bridge_home())},
    }


def claude_entry(exe: str) -> dict[str, Any]:
    return {"type": "stdio", "command": exe, "args": ["mcp"], "env": {"BRIDGE_TASK_TOKEN": CLAUDE_TASK_ENV}}


def claude_mcp_add_argv(claude: str, exe: str) -> list[str]:
    return [claude, "mcp", "add-json", "--scope", "user", "bridge", json.dumps(claude_entry(exe))]


def cursor_entry(exe: str) -> dict[str, Any]:
    return {"command": exe, "args": ["mcp"], "env": {"BRIDGE_TASK_TOKEN": CURSOR_TASK_ENV}}


def pi_entry(exe: str) -> dict[str, Any]:
    """The caller's entry in ~/.pi/agent/mcp.json. No BRIDGE_TASK_TOKEN: Pi refuses to start a
    server whose config names an unset variable; only workers' own mcp.json passes it
    (harness_config.pi_bridge_mcp_entry). `direct`, because Pi's default exposure hides tools."""
    return {"command": exe, "args": ["mcp"], "exposure": "direct"}



def codex_mcp_add_argv(codex: str, exe: str) -> list[str]:
    """`codex mcp add bridge -- <exe> mcp`. No BRIDGE_TASK_TOKEN: a person's Codex has none, and
    Codex workers get their own entry in Bridge's per-task CODEX_HOME. BRIDGE_HOME is passed only
    when it is set, because Codex starts MCP servers with a short list of environment variables."""
    argv = [codex, "mcp", "add", "bridge"]
    if os.environ.get("BRIDGE_HOME"):
        argv += ["--env", f"BRIDGE_HOME={paths.bridge_home()}"]
    return [*argv, "--", exe, "mcp"]


def _load_mcp_json(path: Path) -> dict[str, Any]:
    """Parsed mcp.json, or {} if missing. Raises ValueError if it isn't a JSON object."""
    if not path.exists():
        return {}
    data = json.loads(path.read_text() or "{}")
    if not isinstance(data, dict):
        raise ValueError("top level is not a JSON object")
    servers = data.get("mcpServers")
    if servers is not None and not isinstance(servers, dict):
        raise ValueError('"mcpServers" is not an object')
    return data


# --- setup steps -------------------------------------------------------------------------------


def rotate_token() -> str:
    """Write a new token to ~/.bridge/token (0600, atomic). The running server re-reads the file
    when it changes, and every `bridge mcp` relay reads it per request."""
    tok_file = paths.token_file()
    token = secrets.token_urlsafe(32)
    tmp = tok_file.with_name(f".{tok_file.name}.tmp-{os.getpid()}")
    tmp.unlink(missing_ok=True)
    _write_private(tmp, token + "\n")
    os.replace(tmp, tok_file)
    return token


def _step_rotate(s: _Steps, exposed: list[Path], forced: bool) -> None:
    if not exposed and not forced:
        return
    try:
        rotate_token()
    except OSError as e:
        s.fail(f"could not rotate the token in {paths.token_file()}: {e}")
        return
    if exposed:
        where = ", ".join(str(f) for f in exposed)
        s.ok(f"rotated the Bridge token: the old one was stored in {where}")
        print("     Restart open Claude Code, Cursor, Pi and Codex sessions so they reconnect through `bridge mcp`.")
    else:
        s.ok("rotated the Bridge token (open sessions pick it up on their next call)")


def _step_home(s: _Steps) -> str | None:
    """Create ~/.bridge; return the token (None on failure)."""
    home = paths.bridge_home()
    try:
        for d in (home, paths.tasks_dir(), paths.worktrees_dir(), paths.run_dir(), home / "logs"):
            d.mkdir(parents=True, exist_ok=True)
        os.chmod(home, 0o700)
        cfg_file = paths.config_file()
        if cfg_file.exists():
            s.skip(f"{cfg_file} exists (kept)")
        else:
            cfg_file.write_text(config.default_config_toml())
            s.ok(f"wrote {cfg_file}")
        tok_file = paths.token_file()
        if tok_file.exists():
            token = tok_file.read_text().strip()
            if not token:
                s.fail(f"{tok_file} is empty; delete it and re-run `bridge setup`")
                return None
            s.skip(f"{tok_file} exists (kept)")
        else:
            token = secrets.token_urlsafe(32)
            _write_private(tok_file, token + "\n")
            s.ok(f"wrote {tok_file} (0600)")
    except OSError as e:
        s.fail(f"could not create {home}: {e}")
        return None
    return token


def _step_launchd(s: _Steps, cfg: config.Config, start_service: bool) -> None:
    """Write the launchd agent; (re)start the server only if its plist changed or it isn't loaded.

    A restart kills the running server and with it every running task, so re-running
    `bridge setup` with nothing changed leaves the server alone.
    """
    plist = doctor.launchd_plist()
    content = plistlib.dumps(launchd_plist_dict(cfg))
    try:
        changed = not plist.is_file() or plist.read_bytes() != content
        if changed:
            plist.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(plist, content.decode())
    except OSError as e:
        s.fail(f"could not write {plist}: {e}")
        return
    if changed:
        s.ok(f"wrote launchd agent {plist}")
    else:
        s.skip(f"launchd agent {plist} unchanged")
    if not start_service:
        s.skip("server not started (--no-start)")
        return
    domain = _gui_domain()
    service = f"{domain}/{LAUNCHD_LABEL}"
    loaded = doctor._run(["launchctl", "print", service]).returncode == 0
    if loaded and not changed:
        s.skip(f"server already running ({LAUNCHD_LABEL}), left running")
        return
    if loaded:
        doctor._run(["launchctl", "bootout", service])
    cp = doctor._run(["launchctl", "bootstrap", domain, str(plist)])
    if cp.returncode != 0:
        _sleep(1.0)  # bootout can still be finishing ("Bootstrap failed: 5")
        cp = doctor._run(["launchctl", "bootstrap", domain, str(plist)])
    if cp.returncode == 0:
        s.ok(f"{'restarted' if loaded else 'started'} server ({LAUNCHD_LABEL})")
    else:
        s.fail(f"launchctl bootstrap failed: {(cp.stderr or cp.stdout).strip()}")


def _step_claude(s: _Steps, cfg: config.Config, exe: str) -> None:
    claude = doctor._which(cfg.claude_bin)
    if not claude:
        s.skip(f"Claude Code: `{cfg.claude_bin}` not installed, MCP entry not added")
        return
    doctor._run([claude, "mcp", "remove", "--scope", "user", "bridge"])  # absent is fine
    cp = doctor._run(claude_mcp_add_argv(claude, exe))
    if cp.returncode == 0:
        s.ok("Claude Code: added `bridge` MCP server (user scope)")
    else:
        s.fail(f"Claude Code: `claude mcp add` failed: {(cp.stderr or cp.stdout).strip()}")


def _merge_mcp_entry(s: _Steps, label: str, f: Path, entry: dict[str, Any]) -> None:
    """Put entry under mcpServers.bridge in f: backup first, other servers kept, 0600 if new."""
    try:
        data = _load_mcp_json(f)
    except (OSError, ValueError) as e:
        s.fail(f"{label}: {f} is not valid JSON ({e}); fix it and re-run `bridge setup`")
        return
    servers = data.setdefault("mcpServers", {})
    if servers.get("bridge") == entry:
        s.skip(f"{label}: `bridge` already in {f}")
        return
    try:
        if f.exists():
            backup = _backup(f)
            print(f"     backup: {backup}")
            servers["bridge"] = entry
            _atomic_write(f, json.dumps(data, indent=2) + "\n")
        else:
            f.parent.mkdir(parents=True, exist_ok=True)
            servers["bridge"] = entry
            _write_private(f, json.dumps(data, indent=2) + "\n")  # may hold other servers' secrets
    except OSError as e:
        s.fail(f"{label}: could not write {f}: {e}")
        return
    s.ok(f"{label}: added `bridge` to {f}")


def _remove_mcp_entry(s: _Steps, label: str, f: Path) -> None:
    try:
        data = _load_mcp_json(f)
    except (OSError, ValueError) as e:
        s.fail(f"{label}: {f} is not valid JSON ({e}); remove the `bridge` entry by hand")
        return
    servers = data.get("mcpServers") or {}
    if "bridge" not in servers:
        s.skip(f"{label}: no `bridge` MCP server")
        return
    try:
        backup = _backup(f)
        print(f"     backup: {backup}")
        del servers["bridge"]
        _atomic_write(f, json.dumps(data, indent=2) + "\n")
    except OSError as e:
        s.fail(f"{label}: could not write {f}: {e}")
        return
    s.ok(f"{label}: removed `bridge` from {f}")


def _step_cursor(s: _Steps, cfg: config.Config, exe: str) -> None:
    if not doctor.cursor_dir().exists() and not doctor._which(cfg.cursor_bin):
        s.skip("Cursor: not installed, MCP entry not added")
        return
    _merge_mcp_entry(s, "Cursor", doctor.cursor_mcp_file(), cursor_entry(exe))


def _step_pi(s: _Steps, cfg: config.Config, exe: str) -> None:
    if not doctor.pi_installed(cfg):
        s.skip("Pi: not installed, MCP entry not added")
        return
    _merge_mcp_entry(s, "Pi", doctor.pi_mcp_file(), pi_entry(exe))


def _step_codex(s: _Steps, cfg: config.Config, exe: str) -> None:
    codex = doctor._which(cfg.codex_bin)
    if not codex:
        s.skip("Codex: not installed, MCP entry not added")
        return
    doctor._run([codex, "mcp", "remove", "bridge"])  # absent is fine
    cp = doctor._run(codex_mcp_add_argv(codex, exe))
    if cp.returncode == 0:
        s.ok(f"Codex: added `bridge` MCP server to {doctor.codex_config_file()}")
    else:
        s.fail(f"Codex: `codex mcp add` failed: {(cp.stderr or cp.stdout).strip()}")


def _step_skills(s: _Steps, dest_root: Path | None = None, label: str = "skills") -> None:
    bundle = doctor.bundled_skills()
    dest_root = dest_root if dest_root is not None else doctor.claude_skills_dir()
    names = {p.name for p in bundle}
    try:
        dest_root.mkdir(parents=True, exist_ok=True)
        # Drop Bridge-owned skills the current bundle no longer ships.
        for old in _installed_bridge_skills(dest_root):
            if old.name not in names:
                shutil.rmtree(old)
        for src in bundle:
            dest = dest_root / src.name
            _remove_path(dest)
            shutil.copytree(src, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            (dest / SKILL_VERSION_FILE).write_text(bridge.__version__ + "\n")
    except OSError as e:
        s.fail(f"{label}: could not install into {dest_root}: {e}")
        return
    if bundle:
        s.ok(f"{label}: {', '.join(sorted(names))} -> {dest_root}")
    else:
        s.skip(f"{label}: none bundled in this package")


def _installed_bridge_skills(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    return sorted(
        p
        for p in root.glob("bridge-*")
        if p.is_dir() and not p.is_symlink() and (p / SKILL_VERSION_FILE).is_file()
    )


def _remove_path(p: Path) -> None:
    if p.is_symlink() or p.is_file():
        p.unlink()
    elif p.is_dir():
        shutil.rmtree(p)


def setup(*, start_service: bool = True, rotate: bool = False) -> int:
    s = _Steps()
    token = _step_home(s)
    if token is None:
        return 1
    exposed = doctor.token_exposures(token)
    try:
        cfg = config.load_config()
    except Exception as e:  # noqa: BLE001 - a broken config.toml stops setup with a clear line
        s.fail(f"could not read {paths.config_file()}: {e}")
        return 1
    _step_launchd(s, cfg, start_service)
    exe = bridge_executable()
    _step_claude(s, cfg, exe)
    _step_cursor(s, cfg, exe)
    _step_pi(s, cfg, exe)
    _step_codex(s, cfg, exe)
    _step_rotate(s, exposed, rotate)
    _step_skills(s)
    if doctor.pi_installed(cfg):
        _step_skills(s, doctor.pi_skills_dir(), "Pi skills")  # Pi doesn't read ~/.claude/skills
    if doctor.codex_installed(cfg):
        _step_skills(s, doctor.codex_skills_dir(), "Codex skills")  # nor does Codex

    print("\nbridge doctor:")
    checks = doctor.run_checks()
    doctor.print_checks(checks)
    failing = doctor.failed(checks)
    if not start_service:
        failing = [c for c in failing if c.name != "Server"]
    return 1 if s.failed or failing else 0


# --- uninstall ---------------------------------------------------------------------------------


def _remove_skills(s: _Steps, root: Path, label: str) -> None:
    """Remove only the skills Bridge installed (they carry its version file)."""
    removed = []
    for skill in _installed_bridge_skills(root):
        try:
            shutil.rmtree(skill)
            removed.append(skill.name)
        except OSError as e:
            s.fail(f"{label}: could not remove {skill}: {e}")
    if removed:
        s.ok(f"{label}: removed {', '.join(removed)}")
    else:
        s.skip(f"{label}: none installed")


def _safe_to_purge(home: Path) -> str | None:
    """Return a reason to refuse deleting ``home``, or None if it's safe."""
    resolved = home.resolve()
    user_home = Path.home().resolve()
    if resolved == Path("/"):
        return "it is /"
    if resolved == user_home:
        return "it is your home folder"
    if not resolved.is_relative_to(user_home):
        return f"it is outside {user_home}"
    return None


def uninstall(*, purge: bool = False) -> int:
    s = _Steps()

    plist = doctor.launchd_plist()
    doctor._run(["launchctl", "bootout", f"{_gui_domain()}/{LAUNCHD_LABEL}"])  # not loaded is fine
    if plist.exists():
        try:
            plist.unlink()
            s.ok(f"stopped server, removed {plist}")
        except OSError as e:
            s.fail(f"could not remove {plist}: {e}")
    else:
        s.skip("launchd agent not installed")

    try:
        cfg = config.load_config()
    except Exception:  # noqa: BLE001 - uninstall must work even with a broken config
        cfg = config.Config()

    claude = doctor._which(cfg.claude_bin)
    if not claude:
        s.skip("Claude Code: not installed")
    else:
        cp = doctor._run([claude, "mcp", "remove", "--scope", "user", "bridge"])
        if cp.returncode == 0:
            s.ok("Claude Code: removed `bridge` MCP server")
        else:
            s.skip("Claude Code: no `bridge` MCP server")

    _remove_mcp_entry(s, "Cursor", doctor.cursor_mcp_file())
    if doctor.pi_mcp_file().exists():
        _remove_mcp_entry(s, "Pi", doctor.pi_mcp_file())
    else:
        s.skip("Pi: no `bridge` MCP server")

    codex = doctor._which(cfg.codex_bin)
    if not codex:
        s.skip("Codex: not installed")
    elif doctor._run([codex, "mcp", "remove", "bridge"]).returncode == 0:
        s.ok("Codex: removed `bridge` MCP server")
    else:
        s.skip("Codex: no `bridge` MCP server")

    _remove_skills(s, doctor.claude_skills_dir(), "skills")
    _remove_skills(s, doctor.pi_skills_dir(), "Pi skills")
    _remove_skills(s, doctor.codex_skills_dir(), "Codex skills")

    home = paths.bridge_home()
    if not purge:
        s.skip(f"kept {home} (tasks, config, token); use --purge to delete it")
    elif (reason := _safe_to_purge(home)) is not None:
        s.fail(f"refusing to delete {home}: {reason}")
    elif home.exists():
        try:
            shutil.rmtree(home)
            s.ok(f"deleted {home}")
        except OSError as e:
            s.fail(f"could not delete {home}: {e}")
    else:
        s.skip(f"{home} does not exist")

    return 1 if s.failed else 0
