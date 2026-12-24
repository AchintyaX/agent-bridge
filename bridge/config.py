"""Bridge's own config: ~/.bridge/config.toml (written by `bridge setup`)."""

from __future__ import annotations

import json
import tomllib
import urllib.request
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from bridge import paths
from bridge.protection import DEFAULT_CLAUDE_HARD_DENY, DEFAULT_CURSOR_DENY


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = 7878
    default_timeout_s: int = 1800  # M7: 30 min
    verify_timeout_s: int = 600  # per verification command
    claude_bin: str = "claude"
    cursor_bin: str = "agent"
    pi_bin: str = "pi"
    codex_bin: str = "codex"
    claude_model: str | None = None  # None = CLI default
    cursor_model: str | None = None
    pi_model: str | None = None  # None = the model in your Pi settings
    codex_model: str | None = None  # None = the model in your Codex config.toml
    prod_protection: bool = True  # D2: the only opt-out for M13
    claude_hard_deny: list[str] = field(default_factory=lambda: list(DEFAULT_CLAUDE_HARD_DENY))
    cursor_deny: list[str] = field(default_factory=lambda: list(DEFAULT_CURSOR_DENY))
    extra_write_paths: list[str] = field(default_factory=list)  # added to every sandbox profile
    # Codex can't deny MCP tools by pattern: while prod_protection is on, a Codex worker gets only
    # the MCP servers named here from your ~/.codex/config.toml (plus Bridge's own).
    codex_allowed_mcp_servers: list[str] = field(default_factory=list)
    # Extra MCP servers written into a Cursor worktree's .cursor/mcp.json (W3, generic).
    # Values may reference env vars as ${env:NAME}; never store secrets here.
    cursor_worktree_mcp_servers: dict[str, Any] = field(default_factory=dict)


# One-line explanation per field, used by default_config_toml().
_COMMENTS: dict[str, str] = {
    "host": "Address the server binds to. Keep it on loopback (127.0.0.1).",
    "port": "Local port for the MCP/HTTP API and the web dashboard.",
    "default_timeout_s": "Wall-clock limit per task in seconds when the spec gives none (1800 = 30 min).",
    "verify_timeout_s": "Time limit in seconds for each verification command.",
    "claude_bin": "Claude Code CLI binary (name on PATH or absolute path).",
    "cursor_bin": "Cursor Agent CLI binary (`agent` or `cursor-agent`, or an absolute path).",
    "pi_bin": "Pi coding agent CLI binary (name on PATH or absolute path).",
    "codex_bin": "OpenAI Codex CLI binary (name on PATH or absolute path).",
    "claude_model": "Default --model for Claude Code workers. Leave unset to use the CLI's own default.",
    "cursor_model": "Default --model for Cursor workers. Leave unset to use the CLI's own default.",
    "pi_model": "Default --model for Pi workers (provider/id). Leave unset to use the default in your Pi settings.",
    "codex_model": "Default --model for Codex workers. Leave unset to use the model in your Codex config.toml.",
    "prod_protection": "Block prod-mutating actions in workers. Setting false is the only way to opt out.",
    "claude_hard_deny": "Rules passed to Claude's autoMode.hard_deny (used while prod_protection is on).",
    "cursor_deny": (
        "Patterns passed to Cursor's permissions.deny (used while prod_protection is on). "
        "Pi workers' guard enforces them too, with Claude's built-in deny rules."
    ),
    "extra_write_paths": "Extra absolute paths every worker sandbox may write to.",
    "codex_allowed_mcp_servers": (
        "MCP servers from ~/.codex/config.toml a Codex worker may use while prod_protection is on. "
        "Codex can't deny MCP tools by pattern, so every other server is disabled for Codex workers."
    ),
    "cursor_worktree_mcp_servers": (
        "Extra MCP servers written into each Cursor worktree's .cursor/mcp.json. "
        "Values may use ${env:NAME}; never store secrets here."
    ),
}

_OPTIONAL_STR = {"str | None", "Optional[str]"}


def _check(name: str, type_str: str, value: Any) -> Any:
    """Light type check; returns the (possibly normalized) value or raises ValueError."""

    def bad(expected: str) -> ValueError:
        return ValueError(
            f"config: {name} must be {expected}, got {type(value).__name__} ({value!r})"
        )

    if type_str == "bool":
        if not isinstance(value, bool):
            raise bad("a boolean (true/false)")
    elif type_str == "int":
        if not isinstance(value, int) or isinstance(value, bool):
            raise bad("an integer")
    elif type_str == "str":
        if not isinstance(value, str):
            raise bad("a string")
    elif type_str in _OPTIONAL_STR:
        if not isinstance(value, str):
            raise bad("a string")
        return value or None  # "" means the CLI default, same as leaving it out
    elif type_str == "list[str]":
        if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
            raise bad("a list of strings")
        return list(value)
    elif type_str.startswith("dict"):
        if not isinstance(value, dict):
            raise bad("a table")
    return value


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None  # urllib then raises HTTPError with the 3xx status


def local_opener() -> urllib.request.OpenerDirector:
    """urllib opener for the local Bridge server: no proxies (HTTP(S)_PROXY or system ones) and no
    redirects, so a request carrying the bearer token goes to that server and nowhere else."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def local_base_url(host: str, port: int) -> str:
    """http://<host>:<port> for a loopback host from the config (IPv6 in brackets)."""
    h = host.strip().removeprefix("[").removesuffix("]")
    return f"http://[{h}]:{port}" if ":" in h else f"http://{h}:{port}"


def load_config(path: Path | None = None) -> Config:
    """Read config.toml (tomllib). Missing file or keys -> defaults. Unknown keys are ignored."""
    path = Path(path) if path is not None else paths.config_file()
    if not path.is_file():
        return Config()
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"config: {path} is not valid TOML: {e}") from e
    kwargs = {
        f.name: _check(f.name, str(f.type), data[f.name]) for f in fields(Config) if f.name in data
    }
    return Config(**kwargs)


def _toml_value(value: Any) -> str:
    # JSON string escapes are a subset of TOML basic-string escapes.
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        if not value:
            return "[]"
        return "[\n" + "".join(f"    {_toml_value(v)},\n" for v in value) + "]"
    if isinstance(value, dict):
        items = ", ".join(f"{json.dumps(k)} = {_toml_value(v)}" for k, v in value.items())
        return "{ " + items + " }" if items else "{}"
    raise TypeError(f"cannot render {type(value).__name__} as TOML")


def default_config_toml() -> str:
    """The commented config.toml that `bridge setup` writes (all defaults, explained)."""
    defaults = Config()
    lines = [
        "# Bridge configuration. Every key is optional; removing a key restores its default.",
        "# The values below are the defaults.",
        "",
    ]
    tables: list[str] = []
    for f in fields(Config):
        value = getattr(defaults, f.name)
        comment = f"# {_COMMENTS[f.name]}"
        if isinstance(value, dict):
            tables += [comment, f"[{f.name}]"]
            tables += [f"{json.dumps(k)} = {_toml_value(v)}" for k, v in value.items()]
            if not value:
                tables += [
                    "# Example:",
                    '# [cursor_worktree_mcp_servers.example]',
                    '# url = "http://127.0.0.1:9000/mcp"',
                    '# headers = { Authorization = "Bearer ${env:EXAMPLE_TOKEN}" }',
                ]
            continue
        lines.append(comment)
        if value is None:
            lines.append(f'# {f.name} = "model-name"')
        else:
            lines.append(f"{f.name} = {_toml_value(value)}")
        lines.append("")
    return "\n".join(lines + tables) + "\n"
