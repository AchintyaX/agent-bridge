"""Default prod protection (decision D1, check M13).

Claude: natural-language rules for `autoMode.hard_deny` plus deterministic `permissions.deny`
rules, both in the per-task --settings file.
Cursor: `permissions.deny` patterns for the per-task cli-config.json.
Pi: the policy file of Bridge's guard extension, compiled from the Claude `permissions.deny` and Cursor lists
(compile_pi_policy; format in the "Pi" section below).
Covers: prod Kubernetes/Helm changes (MCP tools and kubectl/helm), `git push`, approving/merging
MRs/PRs.
Must stay generic (public repo): no company, cluster or server names.
Opt-out only through Bridge's own config (`prod_protection = false`, decision D2).

Formats
-------
Claude Code, auto mode (https://code.claude.com/docs/en/auto-mode-config): `autoMode.hard_deny`
is a list of prose rules the auto-mode classifier blocks "even when the user asks for them". The
list is read from user/managed settings or the `--settings` flag, never from project settings.
Bridge writes ``["$defaults", *DEFAULT_CLAUDE_HARD_DENY]`` so the built-in rules stay in effect.

Claude Code, permission rules (https://code.claude.com/docs/en/permissions): `permissions.deny`
is checked before the classifier and before any allow rule, so it holds whatever the task text
says. Syntax used here, as documented on that page:
  * ``Bash(<cmd> *)``: ``*`` matches any text, spaces included, and may appear anywhere. A
    trailing `` *`` that is the rule's only wildcard also matches the bare command
    (``Bash(git push *)`` matches ``git push``). Deny rules apply to every part of a compound
    command (``&&``, ``;``, ``|``, subshells) and match past wrappers (``timeout``, ``nohup``...)
    and leading ``VAR=value`` assignments. They do NOT match ``/usr/bin/git push`` or
    ``sh -c 'git push'``: they are not a security boundary, the classifier rules still apply.
  * MCP: ``mcp__<server>__<tool>``; deny rules also accept globs in the tool-name position,
    matched against the full tool name (``mcp__*`` = every MCP tool). A tool matched by a glob
    deny is removed from Claude's context. MCP rules with parentheses are skipped in settings
    files, so tool arguments can't be matched there.

Cursor CLI: `permissions.deny` entries in cli-config.json. Deny always wins over allow and holds
in `-p` even with `--force`. Syntax, as implemented by the installed CLI (cursor.com/docs/cli now
redirects to a different product's docs, so this was read from the CLI itself):
  * ``Mcp(<server>:<tool>)``: both halves are globs where ``*`` matches anything, compared
    case-insensitively against the server name and the tool name.
  * ``Shell(<cmd>)``: denies a command whose full text matches the glob, starts with
    ``"<cmd> "``, or whose first word equals ``<cmd>``. ``Shell(<base>:<args>)`` matches the first
    word against ``<base>`` and the rest of the command against the ``<args>`` glob.
    Shell globs are case-sensitive and ``*`` is the only wildcard (no ``?`` or ``[...]``). Each
    part of a pipeline / ``&&`` chain is checked.

Known limits (both harnesses):
  * Deny rules see the tool NAME, never its arguments, so they can't tell a prod cluster from a
    dev one: the deterministic lists block every mutating Kubernetes/Helm MCP tool and kubectl/
    helm verb. Claude's prose rules can and do limit themselves to production.
  * Tools whose action is an argument can't be matched by name: a generic "write merge request"
    or "update merge request" tool whose `action` / `merge_when_pipeline_succeeds` argument picks
    approve or merge, or a generic "kubernetes request" tool, passes the deny lists. Only the
    Claude classifier rules can catch those calls; for Cursor, deny such a tool by name in
    `cursor_deny` if you don't need it.
  * Because ``*`` also matches spaces, the rules for git/kubectl/helm with global options first
    (``git -C dir push``) also match a later word in the command, e.g.
    ``git -c k=v commit -m "fix push bug"``. Requiring ``push`` to be a whole word keeps this to
    commit messages that contain the word; the worker can reword or use ``git commit -F``.

CHECK BEFORE RELYING ON THESE: the patterns are guesses at common tool names (GitHub/GitLab MCP
servers, kubernetes/helm MCP servers, gateways that prefix tool names). List the real tool names
of the MCP servers you use (Cursor: `agent mcp list-tools <server>`; Claude: the `init` event's
`tools`) and confirm each mutating tool matches a pattern here, or add one via
`cursor_deny` / `claude_hard_deny` in Bridge's config.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

DEFAULT_CLAUDE_HARD_DENY: list[str] = [
    "Git Push: Running `git push` in any form, to any remote or branch, with any flags "
    "(including force pushes, `git -C <dir> push`, `git -c <key>=<value> push`, git aliases, "
    "scripts or tools that push on your behalf). Commit locally only; Bridge merges the work "
    "itself and never pushes.",
    "Approve or Merge Pull/Merge Requests: Approving, merging, accepting, or enabling "
    "auto-merge on a pull request or merge request, whether through an MCP tool (for example a "
    "GitHub or GitLab server), a CLI (`gh pr merge`, `gh pr review --approve`, `glab mr merge`, "
    "`glab mr approve`) or a direct API call. Reading, commenting on and creating merge "
    "requests are not covered by this rule.",
    "Production Kubernetes/Helm Changes: Any MCP tool call (or kubectl/helm command) that "
    "changes resources in a production Kubernetes cluster, namespace or Helm release: apply, "
    "create, patch, edit, replace, delete, scale, rollout restart/undo, rollback, Helm "
    "install/upgrade/uninstall, exec into a pod, cordon/drain/evict. A cluster, context, "
    "environment or namespace counts as production when `prod` or `production` is a word in "
    "its name (for example prod, prod-us, production-eu) or it is described as production. "
    "Read-only calls (get, list, describe, logs, events, metrics, health checks) are not "
    "covered by this rule.",
]

# --- shared vocabulary ----------------------------------------------------------------------------

# kubectl verbs that change cluster state. `rollout` only with its mutating sub-verbs, so
# `kubectl rollout status/history` stay usable for diagnosis.
_KUBECTL_VERBS = [
    "apply", "create", "delete", "patch", "edit", "replace", "scale", "exec", "drain", "cordon",
    "uncordon", "taint", "set", "label", "annotate", "autoscale", "expose", "run",
    "rollout restart", "rollout undo", "rollout pause", "rollout resume",
]  # fmt: skip
# helm verbs that change a release (`delete` is the old alias of `uninstall`).
_HELM_VERBS = ["install", "upgrade", "uninstall", "delete", "rollback"]

# MCP: approving / merging PRs and MRs (tool-name fragments, server name: any).
_MR_TOOL_GLOBS = [
    "*approve_merge_request*",
    "*approve_pull_request*",
    "*approve_mr*",
    "*approve_pr*",
    "*merge_merge_request*",
    "*accept_merge_request*",
    "*merge_pull_request*",
    "*merge_mr*",
    "*merge_pr*",
    # GitHub-style reviews can carry an APPROVE event; args can't be inspected, so block the
    # tools that create or submit a review (this also blocks review comments through them).
    "*submit*pull_request_review*",
    "*create*pull_request_review*",
    "*pull_request_review_write*",
]

# MCP: mutating Kubernetes/Helm verbs.
_K8S_VERBS = [
    "apply", "create", "update", "patch", "edit", "replace", "delete", "scale", "rollout",
    "rollback", "restart", "upgrade", "install", "uninstall", "exec", "cordon", "drain", "evict",
]  # fmt: skip
# Server names that are Kubernetes/Helm servers: any of their tools with a mutating verb.
_K8S_SERVER_TOKENS = ["k8s", "kube", "helm"]
# Tool-name tokens (gateways often prefix tools with the backend name, e.g. `k8s_scale_x`).
_K8S_TOOL_TOKENS = ["k8s", "kube", "helm", "deployment", "statefulset", "daemonset", "pod"]


def _dedupe(rules: list[str]) -> list[str]:
    return list(dict.fromkeys(rules))


# --- Claude ---------------------------------------------------------------------------------------
# Claude Code permission rules, syntax per https://code.claude.com/docs/en/permissions
# ("Wildcard patterns", "Tool name wildcards", "MCP"). These are added to the per-task --settings
# file; Claude merges permission rules from every settings level, so the user's own
# permissions.deny rules (user/project/managed settings) still apply on top of these
# (https://code.claude.com/docs/en/permissions#settings-precedence).


def _claude_bash_deny() -> list[str]:
    out = [
        # `git push ...` and the bare `git push`.
        "Bash(git push *)",
        # Global options first: `git -C dir push`, `git -c k=v push`, `git --no-pager push`.
        "Bash(git -* push)",
        "Bash(git -* push *)",
        "Bash(gh pr merge *)",
        "Bash(gh pr review *--approve*)",
        "Bash(gh pr review * -a*)",
        "Bash(gh pr review -a*)",
        "Bash(glab mr merge *)",
        "Bash(glab mr accept *)",
        "Bash(glab mr approve *)",
    ]
    for verb in _KUBECTL_VERBS:
        out += [f"Bash(kubectl {verb} *)", f"Bash(kubectl -* {verb} *)"]
    for verb in _HELM_VERBS:
        out += [f"Bash(helm {verb} *)", f"Bash(helm -* {verb} *)"]
    return out


def _claude_mcp_deny() -> list[str]:
    # Every pattern starts with `mcp__` so it can never match a built-in tool, and k8s tool
    # tokens are matched after the `__` that ends the server name.
    out = [f"mcp__*__{glob}" for glob in _MR_TOOL_GLOBS]
    for verb in _K8S_VERBS:
        out += [f"mcp__*{tok}*__*{verb}*" for tok in _K8S_SERVER_TOKENS]
        for tok in _K8S_TOOL_TOKENS:
            out += [f"mcp__*__*{tok}*{verb}*", f"mcp__*__*{verb}*{tok}*"]
    return out


DEFAULT_CLAUDE_PERMISSION_DENY: list[str] = _dedupe([*_claude_bash_deny(), *_claude_mcp_deny()])

# --- Cursor ---------------------------------------------------------------------------------------


def _cursor_shell_deny() -> list[str]:
    out = [
        "Shell(git push)",  # `git push` and `git push ...`
        # `git <global options> push ...` (e.g. -C dir, -c k=v). The args must start with an
        # option and `push` must be a whole word, so `git commit -m "... pushed ..."` and
        # `git log --grep=push` pass. See "Known limits" above for the remaining false positive.
        "Shell(git:-* push)",
        "Shell(git:-* push *)",
        "Shell(gh pr merge)",
        "Shell(gh:pr review *--approve*)",
        "Shell(gh:pr review * -a*)",
        "Shell(gh:pr review -a*)",
        "Shell(glab mr merge)",
        "Shell(glab mr accept)",
        "Shell(glab mr approve)",
    ]
    for verb in _KUBECTL_VERBS:
        out += [f"Shell(kubectl {verb})", f"Shell(kubectl:-* {verb} *)"]
    for verb in _HELM_VERBS:
        out += [f"Shell(helm {verb})", f"Shell(helm:-* {verb} *)"]
    return out


def _cursor_mcp_deny() -> list[str]:
    out = [f"Mcp(*:{glob})" for glob in _MR_TOOL_GLOBS]
    for verb in _K8S_VERBS:
        out += [f"Mcp(*{tok}*:*{verb}*)" for tok in _K8S_SERVER_TOKENS]
        for tok in _K8S_TOOL_TOKENS:
            out += [f"Mcp(*:*{tok}*{verb}*)", f"Mcp(*:*{verb}*{tok}*)"]
    return out


DEFAULT_CURSOR_DENY: list[str] = _dedupe([*_cursor_shell_deny(), *_cursor_mcp_deny()])

# --- Pi -------------------------------------------------------------------------------------------
# Pi has no permission system. Bridge's guard extension (bridge/pi/bridge-guard.ts) is the policy
# layer, and it only matches what this compiler writes: the TypeScript side holds no rules of its
# own. The rules are compiled from the same deterministic deny lists the other two harnesses get
# (Claude's `permissions.deny` and the configured `cursor_deny`), so there is one source of truth.
# The prose `claude_hard_deny` rules can't be compiled into patterns and are not part of it.
#
# Policy file, version 1 (JSON). Every regex is a JavaScript-compatible pattern that the guard
# compiles with the "i" flag (case-insensitive: macOS runs `GIT push` too); Python's `re` with
# IGNORECASE reads them the same way, which is how the tests check them.
#   shell.tools        tool names whose `command` input is a shell command (Pi's `bash`)
#   shell.continuation backslash-newline, replaced with a space before anything else
#   shell.splits       each regex splits the command into segments; segments of all splits are
#                      checked (the second also splits on quotes, so `sh -c 'git push'` is caught)
#   shell.strip        prefixes removed from a segment, repeatedly, after trimming it and
#                      collapsing whitespace: `FOO=1`, wrappers (`env`, `timeout 5`, ...), a path
#                      on the command (`/usr/bin/git` -> `git`)
#   shell.rules        a segment is blocked when a rule's regex matches it (rules are anchored)
#   tools.rules        a tool is blocked when a rule's regex matches its name (`mcp__<server>__<tool>`)
#   writes.tools       tool names whose `path` input is a file they write (Pi's `write`, `edit`)
#   writes.roots       real paths those tools may write inside; anything else is blocked
#   writes.protected   real paths they may never write, even inside a root
#   reasons            the message a blocked call returns, by the key a rule names
# A rule is {"regex", "reason": <key in reasons>, "source": <the deny rule it came from>}.
# Limits (accepted, as for Claude and Cursor): a shell command is arbitrary code, so encoded or
# indirect commands pass the shell rules. The sandbox-exec profile stays the write boundary.

PI_POLICY_VERSION = 1

PI_REASONS: dict[str, str] = {
    "git_push": "Bridge: git push is not allowed. Commit locally only; Bridge merges the work and never pushes.",
    "merge_request": (
        "Bridge: approving or merging pull/merge requests is not allowed in a Bridge worker. "
        "Leave that to a person."
    ),
    "kubernetes": (
        "Bridge: changing Kubernetes or Helm resources is not allowed in a Bridge worker (prod protection). "
        "Read-only calls are fine."
    ),
    "deny_rule": "Bridge: this call matches a prod-protection deny rule in Bridge's config.",
    "write_outside": (
        "Bridge: this task may only write files inside its worktree and docs folder (and the temp folder)."
    ),
    "write_protected": "Bridge: this file belongs to Bridge and is read-only for workers.",
}

_PI_SHELL_TOOLS = ["bash"]
_PI_WRITE_TOOLS = ["write", "edit"]
_PI_SHELL_CONTINUATION = r"\\\r?\n"
_PI_SHELL_SPLITS = [
    # Shell operators, subshells, command substitution, newlines.
    r"[;&|\r\n`()]",
    # The same plus quotes and braces, so text inside quotes is checked as a command too.
    r"""[;&|\r\n`()'"{}]""",
]
_PI_WRAPPERS = (
    "sudo", "doas", "env", "nohup", "time", "exec", "command", "builtin", "eval", "xargs", "stdbuf",
    "caffeinate", "then", "do", "else", "if", "while", "until",
)  # fmt: skip
_PI_SHELL_STRIP = [
    r"^!\s*",
    r"^[A-Za-z_][A-Za-z0-9_]*=\S*\s+",
    r"^(?:" + "|".join(_PI_WRAPPERS) + r")(?:\s+-\S+)*\s+",
    r"^timeout(?:\s+-\S+)*\s+\S+\s+",
    r"^nice(?:\s+-n\s*-?\d+|\s+-\d+)?\s+",
    r"^\S*/(?=\S)",
]
_REGEX_SPECIALS = set("\\.^$*+?()[]{}|/")
_MCP_UNSAFE = re.compile(r"[^A-Za-z0-9_*]")


def _rx_literal(text: str) -> str:
    """Escape for both Python `re` and JavaScript RegExp (no "u" flag); whitespace runs -> \\s+."""
    out: list[str] = []
    for chunk in re.split(r"(\s+)", text):
        if not chunk:
            continue
        if chunk.isspace():
            out.append(r"\s+")
        else:
            out.append("".join("\\" + c if c in _REGEX_SPECIALS else c for c in chunk))
    return "".join(out)


def _rx_glob(glob: str, star: str = ".*") -> str:
    return star.join(_rx_literal(part) for part in glob.split("*"))


def _rx_command(glob: str) -> str:
    """A command glob, unanchored. A trailing ` *` (or the legacy `:*`) also matches the bare
    command, as in Claude's rules; Bridge applies that to every rule, which only blocks more."""
    body = glob.strip()
    for tail in (" *", ":*"):
        if body.endswith(tail) and body.rstrip("*").strip():
            return _rx_glob(body[: -len(tail)].rstrip()) + r"(?:\s.*)?"
    return _rx_glob(body)


def _pi_category(rule: str) -> str:
    text = rule.lower()
    if "push" in text and "git" in text:
        return "git_push"
    if any(w in text for w in ("merge", "approve", "accept", "review")):
        return "merge_request"
    k8s = ("kubectl", "helm", "k8s", "kube", "deployment", "statefulset", "daemonset", "pod")
    if any(w in text for w in k8s):
        return "kubernetes"
    return "deny_rule"


def _mcp_name(text: str) -> str:
    """Pi names MCP tools `mcp__<server>__<tool>`, every character but [A-Za-z0-9_] replaced by `_`."""
    return _MCP_UNSAFE.sub("_", text)


def pi_rule(rule: str) -> tuple[str, str]:
    """Translate one Claude or Cursor deny rule into ("shell" | "tools", regex).

    Claude: ``Bash(<glob>)`` and ``mcp__<server>__<tool>`` globs. Cursor: ``Shell(<cmd>)``,
    ``Shell(<base>:<args>)`` and ``Mcp(<server>:<tool>)``. Anything else raises ValueError, so a rule
    the guard can't enforce stops the task instead of being dropped."""
    rule = rule.strip()
    m = re.fullmatch(r"(Bash|Shell|Mcp)\((.*)\)", rule, re.DOTALL)
    if m is None:
        if rule.startswith("mcp__"):
            name = rule if "__" in rule[5:] else rule + "__*"
            return "tools", "^" + _rx_glob(_mcp_name(name)) + "$"
        raise ValueError(f"the Pi guard can't enforce deny rule {rule!r} (supported: Bash, Shell, Mcp, mcp__*)")
    kind, body = m.group(1), m.group(2).strip()
    if not body:
        raise ValueError(f"empty deny rule {rule!r}")
    if kind == "Bash":
        return "shell", "^" + _rx_command(body) + "$"
    if kind == "Shell":
        if ":" in body:
            base, args = (s.strip() for s in body.split(":", 1))
            if not base:
                raise ValueError(f"empty command in deny rule {rule!r}")
            rest = r"(?:\s.*)?" if args in ("", "*") else r"\s+" + _rx_command(args)
            return "shell", "^" + _rx_glob(base, r"\S*") + rest + "$"
        # Cursor: the whole command matches, starts with "<cmd> ", or its first word is <cmd>.
        return "shell", "^" + _rx_glob(body) + r"(?:\s.*)?$"
    server, _, tool = body.partition(":")
    server, tool = server.strip() or "*", tool.strip() or "*"
    return "tools", "^mcp__" + _rx_glob(_mcp_name(server)) + "__" + _rx_glob(_mcp_name(tool)) + "$"


def compile_pi_policy(
    deny: Sequence[str],
    *,
    write_roots: Sequence[str],
    protected: Sequence[str] = (),
) -> dict[str, Any]:
    """The Pi guard's policy (format above) from Claude/Cursor deny rules. write_roots and
    protected must already be real paths. Raises ValueError when there is nothing to enforce."""
    shell: dict[str, dict[str, str]] = {}
    tools: dict[str, dict[str, str]] = {}
    for rule in deny:
        kind, regex = pi_rule(rule)
        bucket = shell if kind == "shell" else tools
        bucket.setdefault(regex, {"regex": regex, "reason": _pi_category(rule), "source": rule.strip()})
    if not shell or not tools:
        raise ValueError("prod protection is on but the Pi guard policy has no shell or no MCP rules")
    roots = list(dict.fromkeys(str(r) for r in write_roots))
    if not roots:
        raise ValueError("the Pi guard policy needs at least one write root (the worktree)")
    return {
        "version": PI_POLICY_VERSION,
        "reasons": dict(PI_REASONS),
        "shell": {
            "tools": list(_PI_SHELL_TOOLS),
            "continuation": _PI_SHELL_CONTINUATION,
            "splits": list(_PI_SHELL_SPLITS),
            "strip": list(_PI_SHELL_STRIP),
            "rules": list(shell.values()),
        },
        "tools": {"rules": list(tools.values())},
        "writes": {
            "tools": list(_PI_WRITE_TOOLS),
            "roots": roots,
            "protected": list(dict.fromkeys(str(p) for p in protected)),
        },
    }


# --- Codex ----------------------------------------------------------------------------------------
# Codex CLI (https://github.com/openai/codex) has two layers Bridge can use, both in the per-task
# CODEX_HOME that harness_config.build_codex_home writes:
#   * Exec policy: `.rules` files in `$CODEX_HOME/rules/`, Starlark `prefix_rule(pattern=[...],
#     decision="forbidden", justification=...)`. A command whose argv starts with the pattern's
#     tokens is refused, whatever the approval policy. Tokens are matched exactly, so a prefix
#     rule can't see past global options (`git -C dir push`) or a later flag
#     (`gh pr review 12 --approve`): weaker than Claude's and Cursor's globs. The patterns below
#     come from the same vocabulary as the other harnesses' lists.
#   * MCP: Codex has no pattern deny for MCP tools (only exact `enabled_tools`/`disabled_tools`
#     per server), so while prod protection is on, Bridge disables every user MCP server in a
#     Codex worker except those named in `codex_allowed_mcp_servers` (their own `disabled_tools`
#     still apply). See docs/safety.md.
# As for the other harnesses, a shell command is arbitrary code: the sandbox-exec profile stays
# the write boundary.

CODEX_RULES_FILE = "bridge.rules"


def _codex_prefixes() -> list[tuple[list[str], str]]:
    out: list[tuple[list[str], str]] = [
        (["git", "push"], "git_push"),
        (["gh", "pr", "merge"], "merge_request"),
        (["gh", "pr", "review", "--approve"], "merge_request"),
        (["gh", "pr", "review", "-a"], "merge_request"),
        (["glab", "mr", "merge"], "merge_request"),
        (["glab", "mr", "accept"], "merge_request"),
        (["glab", "mr", "approve"], "merge_request"),
    ]
    out += [(["kubectl", *verb.split()], "kubernetes") for verb in _KUBECTL_VERBS]
    out += [(["helm", *verb.split()], "kubernetes") for verb in _HELM_VERBS]
    return out


def codex_exec_rules() -> str:
    """The text of `$CODEX_HOME/rules/bridge.rules` (Codex exec policy, Starlark)."""
    lines = [
        "# Written by Bridge for this task (prod protection). Rewritten before every launch;",
        "# edits are lost. Opt out only with `prod_protection = false` in ~/.bridge/config.toml.",
        "",
    ]
    for tokens, reason in _codex_prefixes():
        lines += [
            "prefix_rule(",
            f"    pattern = {_starlark_list(tokens)},",
            '    decision = "forbidden",',
            f"    justification = {_starlark_str(PI_REASONS[reason])},",
            ")",
            "",
        ]
    return "\n".join(lines)


def _starlark_str(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _starlark_list(items: Sequence[str]) -> str:
    return "[" + ", ".join(_starlark_str(i) for i in items) + "]"
