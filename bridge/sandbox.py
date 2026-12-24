"""macOS sandbox-exec profile + worker environment (M3).

Profile: read anything except Bridge's secrets (the bearer token file and the task database, which
holds every worker token), write only the listed paths; lock <wt>/.cursor and <wt>/.claude with
carve-outs (hooks events/state/logs, plans); git writes limited to the task's own branch.
See spec "Sandbox spike results", "Git flow" and the W10 finding.

sandbox-exec matches the *real* path of a write (``/tmp`` is ``/private/tmp``, symlinks are
followed), so every path in the profile is resolved with ``os.path.realpath`` first. In SBPL the
last matching rule wins: the lock on ``.cursor``/``.claude`` comes after the general allow, the
carve-outs come after the lock, and the ``protected_files`` denies (the profile itself, Claude's
--settings file) come last so no allow rule can reopen them.
"""

from __future__ import annotations

import functools
import os
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from bridge.models import Harness

_LOCKED_DIRS = (".cursor", ".claude")
_CARVE_OUTS = (
    ".cursor/hooks/events",
    ".cursor/hooks/state",
    ".cursor/plans",
    ".claude/hooks/events",
    ".claude/hooks/state",
    ".claude/hooks/logs",
    ".claude/plans",
)
_REGEX_SPECIAL = set(".^$*+?()[]{}|\\")


@functools.cache
def _getconf(name: str) -> str | None:
    """`getconf <name>` (macOS per-user dirs), or None where it isn't available."""
    try:
        out = subprocess.run(["getconf", name], capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    value = out.stdout.strip()
    return value or None


def user_temp_dir() -> str:
    """Real path of the per-user temp dir (DARWIN_USER_TEMP_DIR; the system temp dir elsewhere)."""
    return _real(_getconf("DARWIN_USER_TEMP_DIR") or tempfile.gettempdir())


def _user_cache_dir() -> str | None:
    value = _getconf("DARWIN_USER_CACHE_DIR")
    return _real(value) if value else None


def _real(path: str | os.PathLike[str]) -> str:
    return os.path.realpath(os.path.expanduser(os.fspath(path)))


def _sb_string(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _re_escape(s: str) -> str:
    return "".join("\\" + c if c in _REGEX_SPECIAL else c for c in s)


def _subpath(path: str) -> str:
    return f"(subpath {_sb_string(path)})"


def _regex(pattern: str) -> str:
    return f"(regex {_sb_string(pattern)})"


def _contents_only(path: str | os.PathLike[str]) -> str:
    """Write access to everything INSIDE a Bridge-owned runtime dir, but not to the dir entry itself.

    The dir is never resolved through a symlink: a worker that swapped it for a link would otherwise
    widen the next launch's profile to the link target. The parent is resolved (/tmp -> /private/tmp),
    the last component is taken literally, and a symlink or non-directory is refused. Granting only
    `<dir>/...` means the worker can't rename, delete or replace the dir itself.
    """
    p = Path(path)
    if p.is_symlink() or not p.is_dir():
        raise ValueError(f"runtime write path must be a real directory, not a link: {p}")
    real = f"{_real(p.parent)}/{p.name}"
    if _real(p) != real:
        raise ValueError(f"runtime write path resolves elsewhere: {p} -> {_real(p)}")
    return _regex(f"^{_re_escape(real)}/")


def _literal(path: str) -> str:
    return f"(literal {_sb_string(path)})"


def build_profile(
    *,
    worktree: Path,
    docs_path: Path,
    repo_common_dir: Path,
    task_id: str,
    harness: Harness,
    runtime_write_paths: Sequence[Path] = (),
    protected_files: Sequence[Path] = (),
    unreadable_files: Sequence[Path] = (),
    extra_write_paths: list[str] | None = None,
) -> str:
    """Return the SBPL profile text.

    ``runtime_write_paths``: Bridge-generated paths the worker must be able to write (Cursor's
    config dir, which the CLI rewrites). Never the folder that holds the profile itself or
    Claude's --settings file. ``protected_files``: files the worker must never write (the profile,
    the --settings file, logs), denied after every allow rule, so even an ``extra_write_paths``
    entry or a docs folder that contains them can't reopen them. ``unreadable_files``: files the
    worker may neither read nor write (Bridge's bearer token and task database), denied last,
    along with the `.<name>.tmp-*` files Bridge writes them through before an atomic rename.
    """
    if not task_id or "/" in task_id:
        raise ValueError(f"invalid task id: {task_id!r}")
    home = _real(Path.home())
    wt = _real(worktree)
    common = _real(repo_common_dir)
    tid = _re_escape(task_id)

    rules: list[str] = [
        _subpath(wt),
        _subpath(_real(docs_path)),
        *(_contents_only(p) for p in runtime_write_paths),
        _subpath(f"{common}/worktrees/{task_id}"),
        _subpath(f"{common}/objects"),
        _regex(f"^{_re_escape(common)}/refs/heads/bridge/{tid}(\\.lock)?$"),
        _regex(f"^{_re_escape(common)}/logs/refs/heads/bridge/{tid}$"),
        _subpath(user_temp_dir()),
    ]
    if cache := _user_cache_dir():
        rules.append(_subpath(cache))
    rules += [
        _subpath("/dev"),
        _subpath(f"{home}/Library/Keychains"),
        _subpath(_real(f"{home}/.cache/uv")),
        _subpath(_real(f"{home}/.npm")),
    ]
    if harness == Harness.CURSOR:
        rules += [
            _subpath(_real(f"{home}/.cursor")),
            # Cursor's persistent-session state, at a fixed /tmp path (TMPDIR is ignored). The CLI
            # creates it on every --resume, so without it a rebase retry crashes with EPERM.
            _subpath(f"/private/tmp/cursor-agent-persist-{os.getuid()}"),
        ]
    elif harness == Harness.CLAUDE:
        rules += [
            _subpath(_real(f"{home}/.claude")),
            _regex(f"^{_re_escape(home)}/\\.claude\\.json.*"),
            _subpath(f"/private/tmp/claude-{os.getuid()}"),
            _regex("^/private/tmp/claude-[0-9a-f]+-cwd$"),
        ]
    elif harness == Harness.PI:
        # Pi's own folders are per-task (runtime_write_paths). Only the shared login files are
        # written in ~/.pi/agent: through the per-task symlinks, with proper-lockfile's
        # `<file>.lock` folder next to them. Nothing else there, so a worker can't install an
        # extension or skill into the user's own Pi.
        pi_agent = _re_escape(_real(f"{home}/.pi/agent"))
        rules.append(_regex(f"^{pi_agent}/(auth|mcp-auth)\\.json(\\.lock)?$"))
    elif harness == Harness.CODEX:
        # CODEX_HOME is per-task (runtime_write_paths). Only the shared login is written in the
        # user's Codex folder, when Codex refreshes it through the per-task auth.json link.
        codex = _re_escape(_real(os.environ.get("CODEX_HOME") or f"{home}/.codex"))
        rules.append(_regex(f"^{codex}/auth\\.json$"))
    rules += [_subpath(_real(p)) for p in extra_write_paths or []]

    locked: list[str] = []
    for name in _LOCKED_DIRS:
        for p in (f"{wt}/{name}", _real(Path(wt) / name)):  # also where a symlinked dir points
            if p not in locked:
                locked.append(p)
    carve = list(dict.fromkeys(_real(Path(wt) / sub) for sub in _CARVE_OUTS))

    def block(action: str, items: list[str]) -> str:
        body = "\n".join(f"  {i}" for i in dict.fromkeys(items))
        return f"({action} file-write*\n{body})"

    parts = [
        "(version 1)",
        "(allow default)",
        "(deny file-write*)",
        block("allow", rules),
        ";; Lock the workspace's agent config (last matching rule wins).",
        block("deny", [_subpath(p) for p in locked]),
        ";; Carve-outs hooks and plans need inside the lock.",
        block("allow", [_subpath(p) for p in carve]),
    ]
    protected: list[str] = []
    for f in protected_files:
        for p in (os.path.abspath(os.path.expanduser(os.fspath(f))), _real(f)):
            if p not in protected:
                protected.append(p)
    if protected:
        parts += [
            ";; Bridge's own files for this task: never worker-writable.",
            block("deny", [_literal(p) for p in protected]),
        ]
    secret: list[str] = []
    for f in unreadable_files:
        for p in (os.path.abspath(os.path.expanduser(os.fspath(f))), _real(f)):
            if p not in secret:
                secret.append(p)
    if secret:
        temps = dict.fromkeys(
            f"^{_re_escape(os.path.dirname(p))}/\\.{_re_escape(os.path.basename(p))}\\.tmp-" for p in secret
        )
        body = "\n".join([*(f"  {_literal(p)}" for p in secret), *(f"  {_regex(r)}" for r in temps)])
        parts += [
            ";; Bridge's secrets: the worker may not even read them.",
            f"(deny file-read* file-write*\n{body})",
        ]
    return "\n".join(parts) + "\n"


def write_profile(path: Path, profile: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(profile, encoding="utf-8")
    return path


def wrap_argv(argv: list[str], profile_path: Path) -> list[str]:
    """["sandbox-exec", "-f", profile, *argv]"""
    return ["sandbox-exec", "-f", str(profile_path), *argv]


def worker_env(
    *,
    base_env: Mapping[str, str],
    harness: Harness,
    worker_token: str,
    cursor_config_dir: Path | None = None,
    codex_home: Path | None = None,
    excludes_file: Path | None = None,
) -> dict[str, str]:
    """Copy of base_env with: ANTHROPIC_API_KEY removed (kept for Pi, whose Anthropic provider
    may use it); BRIDGE_TASK_TOKEN set; git gc.auto=0 (and
    core.excludesFile=<excludes_file> when given) via GIT_CONFIG_COUNT/KEY/VALUE; TMPPREFIX under
    the per-user temp dir; CURSOR_CONFIG_DIR for Cursor; PI_OFFLINE=1 for Pi (no startup calls to
    pi.dev, no model-catalog writes), with Pi's own folder overrides removed (Bridge passes flags);
    CODEX_HOME=<codex_home> for Codex (Bridge's per-task folder)."""
    env = dict(base_env)
    if harness != Harness.PI:
        env.pop("ANTHROPIC_API_KEY", None)
    env["BRIDGE_TASK_TOKEN"] = worker_token

    try:
        n = max(int(env.get("GIT_CONFIG_COUNT", "0")), 0)
    except ValueError:
        n = 0
    git_config = [("gc.auto", "0")]
    if excludes_file is not None:
        git_config.append(("core.excludesFile", str(excludes_file)))
    for key, value in git_config:
        env[f"GIT_CONFIG_KEY_{n}"] = key
        env[f"GIT_CONFIG_VALUE_{n}"] = value
        n += 1
    env["GIT_CONFIG_COUNT"] = str(n)

    env["TMPPREFIX"] = f"{user_temp_dir()}/zsh"

    if harness == Harness.CURSOR:
        if cursor_config_dir is None:
            raise ValueError("Cursor workers need a Bridge-owned CURSOR_CONFIG_DIR")
        env["CURSOR_CONFIG_DIR"] = str(cursor_config_dir)
    else:
        env.pop("CURSOR_CONFIG_DIR", None)
    if harness == Harness.CODEX:
        if codex_home is None:
            raise ValueError("Codex workers need a Bridge-owned CODEX_HOME")
        env["CODEX_HOME"] = str(codex_home)
    if harness == Harness.PI:
        env["PI_OFFLINE"] = "1"
        for name in ("PI_CODING_AGENT_DIR", "PI_CODING_AGENT_SESSION_DIR"):
            env.pop(name, None)
    return env
