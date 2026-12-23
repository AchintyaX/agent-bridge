"""Per-task harness configuration (M3, M13).

Claude: a --settings JSON with autoMode.hard_deny and permissions.deny (when protection is on) and
attribution off.
Cursor: a Bridge-owned CURSOR_CONFIG_DIR = modified copy of cli-config.json (approvalMode
"allowlist", attribution off, permissions.deny) + symlinks to everything else in ~/.cursor;
per-path MCP OAuth link (W4); optional extra worktree MCP servers (W3).
Pi: a Bridge-owned --agent-dir built from ~/.pi/agent (build_pi_agent_dir) and, with protection on,
the guard extension's policy file (write_pi_policy).
Never modify the user's own ~/.cursor or ~/.pi files.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from bridge.protection import DEFAULT_CLAUDE_PERMISSION_DENY, compile_pi_policy

CLI_CONFIG = "cli-config.json"
MCP_AUTH = "mcp-auth.json"


def _write_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


def write_claude_settings(
    path: Path,
    *,
    protection: bool,
    hard_deny: list[str],
    permission_deny: Sequence[str] = DEFAULT_CLAUDE_PERMISSION_DENY,
) -> Path:
    """Write the file passed to `claude --settings`. hard_deny keeps Claude's built-in rules
    ("$defaults" first). Protection on with no rules is an error (M13: don't start the worker).

    With protection on, permission_deny goes in as `permissions.deny`: deterministic rules
    (https://code.claude.com/docs/en/permissions) checked before the auto-mode classifier.
    Claude merges permission rules across settings levels, so the user's own permissions.deny
    rules still apply as well; nothing here replaces them."""
    settings: dict[str, Any] = {"attribution": {"commit": "", "pr": ""}}
    if protection:
        if not [r for r in hard_deny if r != "$defaults"]:
            raise ValueError("prod protection is on but the Claude hard_deny list is empty")
        rules = list(hard_deny) if "$defaults" in hard_deny else ["$defaults", *hard_deny]
        settings["autoMode"] = {"hard_deny": rules}
        deny = list(dict.fromkeys(permission_deny))
        if deny:
            settings["permissions"] = {"deny": deny}
    return _write_json(path, settings)


def _symlink(link: Path, target: Path) -> None:
    """Point link at target, replacing an old symlink. Never deletes a real file or dir."""
    if link.is_symlink():
        link.unlink()
    elif link.exists():
        return
    link.symlink_to(target)


def build_cursor_config_dir(
    dest: Path, *, protection: bool, deny: list[str], user_cursor_dir: Path | None = None
) -> Path:
    """Fill dest (the worker's CURSOR_CONFIG_DIR): symlinks to every entry of the user's ~/.cursor
    except cli-config.json, plus a modified copy of cli-config.json. Returns dest."""
    if protection and not deny:
        raise ValueError("prod protection is on but the Cursor deny list is empty")
    src = Path(user_cursor_dir) if user_cursor_dir is not None else Path.home() / ".cursor"
    dest.mkdir(parents=True, exist_ok=True)

    config: dict[str, Any] = {}
    if src.is_dir():
        for entry in sorted(src.iterdir()):
            if entry.name != CLI_CONFIG:
                _symlink(dest / entry.name, entry)
        user_cfg = src / CLI_CONFIG
        if user_cfg.is_file():
            try:
                loaded = json.loads(user_cfg.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                loaded = None
            if isinstance(loaded, dict):
                config = loaded
    config.setdefault("version", 1)

    config["approvalMode"] = "allowlist"
    attribution = config.get("attribution")
    config["attribution"] = {
        **(attribution if isinstance(attribution, dict) else {}),
        "attributeCommitsToAgent": False,
        "attributePRsToAgent": False,
    }
    perms = config.get("permissions")
    perms = dict(perms) if isinstance(perms, dict) else {}
    allow = perms.get("allow")
    user_deny = perms.get("deny")
    perms["allow"] = list(allow) if isinstance(allow, list) else []
    merged = list(user_deny) if isinstance(user_deny, list) else []
    if protection:
        merged += [d for d in deny if d not in merged]
    perms["deny"] = merged
    config["permissions"] = perms

    cfg_path = dest / CLI_CONFIG
    if cfg_path.is_symlink():  # never write through a link into the user's folder
        cfg_path.unlink()
    _write_json(cfg_path, config)
    return dest


# ---------------------------------------------------------------- Pi

PI_SETTINGS = "settings.json"
PI_MCP = "mcp.json"
# Files of the per-task Pi config folder the worker must never write (sandbox protected_files).
PI_PROTECTED = (PI_SETTINGS, PI_MCP)
# Shared with the user's ~/.pi/agent through symlinks: one login, the user's skills and fd/rg.
_PI_LINKS = ("auth.json", "mcp-auth.json", "skills", "bin")
# Copied, never linked: Pi takes a lock next to models-store.json, and through a link that lock
# would land in the real ~/.pi/agent, where the sandbox denies it and Pi crashes.
_PI_COPIES = ("models-store.json", "models.json")
# Settings a worker must not inherit: they load code or move sessions out of the task folder.
_PI_DROPPED_SETTINGS = ("packages", "extensions", "sessionDir")


def build_pi_agent_dir(dest: Path, *, bridge_mcp: dict[str, Any] | None, user_pi_dir: Path | None = None) -> Path:
    """(Re)build dest, the Pi worker's --agent-dir, from the user's ~/.pi/agent. Never writes there.

    * settings.json: a copy without packages/extensions/sessionDir, with project trust "never".
    * mcp.json: the user's servers plus Bridge's own entry (bridge_mcp) under "bridge".
    * auth.json, mcp-auth.json, skills/, bin/: symlinks; models-store.json, models.json: copies.

    Everything else Pi writes at runtime (trust.json, mcp.log, ...) is created inside dest. A dest
    the worker swapped for a link or a file is removed without following it."""
    src = Path(user_pi_dir) if user_pi_dir is not None else Path.home() / ".pi" / "agent"
    if dest.is_symlink() or (dest.exists() and not dest.is_dir()):
        dest.unlink()
    elif dest.is_dir():
        shutil.rmtree(dest)  # rmtree removes links inside without following them
    dest.mkdir(parents=True)

    for name in _PI_LINKS:
        if (src / name).exists():
            (dest / name).symlink_to(src / name)
    for name in _PI_COPIES:
        if (src / name).is_file():
            shutil.copyfile(src / name, dest / name)

    settings = _load_json_object(src / PI_SETTINGS)
    for key in _PI_DROPPED_SETTINGS:
        settings.pop(key, None)
    settings["defaultProjectTrust"] = "never"
    settings["quietStartup"] = True
    _write_json(dest / PI_SETTINGS, settings)

    mcp = _load_json_object(src / PI_MCP)
    servers = mcp.get("mcpServers")
    servers = dict(servers) if isinstance(servers, dict) else {}
    if bridge_mcp is not None:
        servers["bridge"] = bridge_mcp
    else:
        servers.pop("bridge", None)
    mcp["mcpServers"] = servers
    _write_private_json(dest / PI_MCP, mcp)  # may hold the user's MCP credentials
    return dest


def pi_bridge_mcp_entry(bridge_exe: str) -> dict[str, Any]:
    """Bridge's entry in a Pi worker's mcp.json: the `bridge mcp` relay, with the worker token
    passed through (worker_env always sets it). No bearer token: the relay can't read it inside
    the sandbox, so the worker reaches Bridge with its own task's token only.
    `direct` exposure, because Pi's default (codemode) hides the tools from the model."""
    return {
        "command": bridge_exe,
        "args": ["mcp"],
        "env": {"BRIDGE_TASK_TOKEN": "${BRIDGE_TASK_TOKEN}"},
        "exposure": "direct",
    }


def write_pi_policy(
    path: Path,
    *,
    deny: Sequence[str],
    write_roots: Sequence[Path | str],
    protected: Sequence[Path | str] = (),
) -> Path:
    """Write the Pi guard's policy file (format: protection.py, "Pi") from Bridge's deny rules.

    deny: the same deterministic rules the other harnesses get (Claude's permissions.deny plus the
    configured cursor_deny). write_roots: where Pi's write/edit tools may write. protected: files
    they may never write. Paths are stored resolved (sandbox-exec and the guard both compare real
    paths); a protected file is stored under its literal and its real path. The bytes are
    deterministic, so the SHA-256 the adapter checks only changes when the policy does. A link
    planted at path is replaced, never followed."""
    policy = compile_pi_policy(
        deny,
        write_roots=[_real(p) for p in write_roots],
        protected=list(dict.fromkeys(q for p in protected for q in (_absolute(p), _real(p)))),
    )
    if path.is_symlink():
        path.unlink()
    return _write_json(path, policy)


def _absolute(path: Path | str) -> str:
    return os.path.abspath(os.path.expanduser(os.fspath(path)))


def _real(path: Path | str) -> str:
    return os.path.realpath(os.path.expanduser(os.fspath(path)))


def _load_json_object(path: Path) -> dict[str, Any]:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return dict(loaded) if isinstance(loaded, dict) else {}


def _write_private_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(data, indent=2) + "\n")
    return path


def cursor_project_slug(path: Path) -> str:
    """Cursor's per-workspace folder name under ~/.cursor/projects (e.g. /Users/a.b/x -> Users-a-b-x).

    Same rule as the CLI: every non-alphanumeric character becomes "-", runs collapse to one,
    and leading/trailing "-" are dropped."""
    return re.sub(r"-+", "-", re.sub(r"[^a-zA-Z0-9]", "-", str(path))).strip("-")


def _projects(cursor_home: Path | None) -> Path:
    return (Path(cursor_home) if cursor_home is not None else Path.home() / ".cursor") / "projects"


def _slug_candidates(path: Path) -> list[str]:
    return list(dict.fromkeys(cursor_project_slug(p) for p in (path, os.path.realpath(path))))


def link_cursor_mcp_auth(*, source_repo: Path, worktree: Path, cursor_home: Path | None = None) -> Path | None:
    """W4: symlink projects/<worktree-slug>/mcp-auth.json -> projects/<source-slug>/mcp-auth.json.
    A symlink, not a copy. None if the source has no mcp-auth.json."""
    projects = _projects(cursor_home)
    target = next(
        (projects / s / MCP_AUTH for s in _slug_candidates(source_repo) if (projects / s / MCP_AUTH).is_file()),
        None,
    )
    if target is None:
        return None
    slug = cursor_project_slug(Path(os.path.realpath(worktree)))
    if not slug:
        raise ValueError(f"empty Cursor project slug for {worktree}")
    link = projects / slug / MCP_AUTH
    link.parent.mkdir(parents=True, exist_ok=True)
    _symlink(link, target)
    return link if link.is_symlink() else None


def unlink_cursor_mcp_auth(*, worktree: Path, cursor_home: Path | None = None) -> None:
    """Remove the worktree's slug dir under ~/.cursor/projects.

    The worktree path is unique per task, so that dir is Bridge's by construction: it goes even
    when Cursor replaced the mcp-auth.json link with a real file. Links are removed themselves,
    never followed: a symlinked slug dir or mcp-auth.json is unlinked, and rmtree does not follow
    symlinks inside the dir, so the source repo's mcp-auth.json is never touched."""
    projects = _projects(cursor_home)
    for slug in _slug_candidates(worktree):
        if not slug:
            continue
        d = projects / slug
        if d.is_symlink():
            d.unlink()
            continue
        if not d.is_dir():
            continue
        auth = d / MCP_AUTH
        if auth.is_symlink():
            auth.unlink()
        shutil.rmtree(d)


def cursor_mcp_auth_link_ok(*, worktree: Path, cursor_home: Path | None = None) -> bool:
    """False if Cursor replaced the worktree's mcp-auth.json link with a real file (its token
    rotation would then split from the user's session in the source repo). True if no link was
    expected (no slug dir / no mcp-auth.json) or the file is still a symlink."""
    projects = _projects(cursor_home)
    for slug in _slug_candidates(worktree):
        if not slug:
            continue
        auth = projects / slug / MCP_AUTH
        if not auth.is_symlink() and auth.exists():
            return False
    return True


def _is_tracked(repo: Path, rel: str) -> bool:
    r = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "--error-unmatch", "--", rel],
        capture_output=True,
    )
    return r.returncode == 0


def write_cursor_worktree_mcp(worktree: Path, servers: dict[str, Any]) -> Path | None:
    """W3: write <wt>/.cursor/mcp.json with these servers (url only, no "type"). None if empty.
    Skip (return None) if .cursor/mcp.json is tracked in git.

    Runs before launch, outside the sandbox (the worker can't write <wt>/.cursor)."""
    if not servers or _is_tracked(worktree, ".cursor/mcp.json"):
        return None
    path = worktree / ".cursor" / "mcp.json"
    existing: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("mcpServers"), dict):
                existing = loaded["mcpServers"]
        except (OSError, ValueError):
            pass
    clean = {
        name: ({k: v for k, v in spec.items() if k != "type"} if isinstance(spec, dict) else spec)
        for name, spec in servers.items()
    }
    return _write_json(path, {"mcpServers": {**existing, **clean}})
