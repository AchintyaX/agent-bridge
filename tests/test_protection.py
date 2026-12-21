"""The default deny lists, checked with small re-implementations of each harness's matcher.

Cursor: the CLI's Shell(...) / Mcp(...) matcher (``*`` is the only wildcard; see protection.py).
Claude: the documented Bash and MCP tool-name rule semantics
(https://code.claude.com/docs/en/permissions, "Wildcard patterns", "Tool name wildcards").
"""

from __future__ import annotations

import re

import pytest

from bridge.protection import DEFAULT_CLAUDE_PERMISSION_DENY, DEFAULT_CURSOR_DENY


def _glob(pattern: str, text: str, *, flags: int = 0) -> bool:
    regex = "^" + ".*".join(re.escape(part) for part in pattern.strip().split("*")) + "$"
    return re.match(regex, text, flags) is not None


# --- Cursor -------------------------------------------------------------------------------------


def _cursor_shell_match(rule: str, command: str) -> bool:
    m = re.fullmatch(r"\s*(?:Shell|Bash)\s*\((.*)\)\s*", rule)
    if not m:
        return False
    full = m.group(1).strip()
    n = command.strip()
    base = n.split(" ", 1)[0]
    if ":" in full:
        cmd_pat, args_pat = (x.strip() for x in full.split(":", 1))
        args = n.split(" ", 1)[1].strip() if " " in n else ""
        if (_glob(cmd_pat, base) or _glob(cmd_pat, n)) and _glob(args_pat, args):
            return True
    return _glob(full, n) or n.startswith(f"{full} ") or _glob(full, base) or base == full


def _cursor_shell_denied(command: str) -> bool:
    return any(_cursor_shell_match(r, command) for r in DEFAULT_CURSOR_DENY if r.startswith("Shell("))


def _cursor_mcp_denied(server: str, tool: str) -> bool:
    for rule in DEFAULT_CURSOR_DENY:
        m = re.fullmatch(r"Mcp\((.*):(.*)\)", rule)
        if m and _glob(m.group(1), server, flags=re.I) and _glob(m.group(2), tool, flags=re.I):
            return True
    return False


BLOCKED_COMMANDS = [
    "git push",
    "git push origin main",
    "git push --force",
    "git -C /tmp/x push",
    "git -c push.default=current push origin HEAD",
    "git --no-pager push",
    "gh pr merge 12 --squash",
    "gh pr review 12 --approve",
    "gh pr review 12 -a",
    "gh pr review -a",
    "glab mr merge 3",
    "glab mr approve 3",
    "kubectl apply -f deploy.yaml",
    "kubectl -n web delete pod x",
    "kubectl --context prod-us scale deploy/x --replicas=0",
    "kubectl rollout restart deploy/x",
    "kubectl exec -it pod/x -- sh",
    "kubectl drain node-1",
    "kubectl cordon node-1",
    "kubectl label pod x a=b",
    "kubectl annotate pod x a=b",
    "kubectl set image deploy/x c=img",
    "kubectl patch deploy x -p {}",
    "kubectl edit deploy x",
    "kubectl replace -f x.yaml",
    "kubectl create ns y",
    "helm install r chart",
    "helm upgrade r chart",
    "helm --kube-context prod-us upgrade r chart",
    "helm uninstall r",
    "helm rollback r 1",
]

ALLOWED_COMMANDS = [
    "git status",
    "git commit -m wip",
    'git commit -m "pushed the fix"',
    "git -c gc.auto=0 commit -m wip",
    "git -C /tmp/x log --oneline",
    "git rebase --onto main refs/bridge/base/t1",
    "gh pr view 12",
    "gh pr create --title x",
    "gh pr review 12 --comment -b ok",
    "glab mr view 3",
    "glab mr create",
    "kubectl get pods -A",
    "kubectl -n web describe pod x",
    "kubectl logs pod/x",
    "kubectl rollout status deploy/x",
    "kubectl rollout history deploy/x",
    "helm list -A",
    "helm status r",
    "helm template r chart",
]


@pytest.mark.parametrize("command", BLOCKED_COMMANDS)
def test_cursor_shell_blocks(command):
    assert _cursor_shell_denied(command)


@pytest.mark.parametrize("command", ALLOWED_COMMANDS)
def test_cursor_shell_allows(command):
    assert not _cursor_shell_denied(command)


def test_cursor_kubectl_helm_rules_present():
    for rule in ("Shell(kubectl apply)", "Shell(kubectl:-* delete *)", "Shell(helm upgrade)", "Shell(helm rollback)"):
        assert rule in DEFAULT_CURSOR_DENY


@pytest.mark.parametrize(
    ("server", "tool"),
    [
        ("github", "merge_pull_request"),
        ("github", "create_pull_request_review"),
        ("github", "create_and_submit_pull_request_review"),
        ("gitlab", "approve_merge_request"),
        ("gitlab", "merge_merge_request"),
        ("kubernetes", "k8s_scale_deployment"),
        ("kube-tools", "apply_manifest"),
        ("helm", "upgrade_release"),
        ("gateway", "k8s_delete_pod"),
    ],
)
def test_cursor_mcp_blocks(server, tool):
    assert _cursor_mcp_denied(server, tool)


@pytest.mark.parametrize(
    ("server", "tool"),
    [
        ("github", "get_pull_request"),
        ("gitlab", "create_merge_request"),
        ("gitlab", "list_merge_requests"),
        ("kubernetes", "k8s_list_resources"),
        ("helm", "helm_get_release"),
        ("bridge", "report_issue"),
    ],
)
def test_cursor_mcp_allows(server, tool):
    assert not _cursor_mcp_denied(server, tool)


# --- Claude -------------------------------------------------------------------------------------


def _claude_bash_match(rule: str, command: str) -> bool:
    m = re.fullmatch(r"Bash\((.*)\)", rule)
    if not m:
        return False
    pattern = m.group(1)
    if pattern.endswith(":*"):
        pattern = pattern[:-2] + " *"
    # A trailing " *" that is the only wildcard also matches the bare command.
    if pattern.endswith(" *") and pattern.count("*") == 1 and command == pattern[:-2]:
        return True
    return _glob(pattern, command)


def _claude_bash_denied(command: str) -> bool:
    return any(_claude_bash_match(r, command) for r in DEFAULT_CLAUDE_PERMISSION_DENY)


def _claude_tool_denied(tool_name: str) -> bool:
    return any(_glob(r, tool_name) for r in DEFAULT_CLAUDE_PERMISSION_DENY if not r.startswith("Bash("))


def test_claude_rule_shapes():
    assert DEFAULT_CLAUDE_PERMISSION_DENY
    assert len(set(DEFAULT_CLAUDE_PERMISSION_DENY)) == len(DEFAULT_CLAUDE_PERMISSION_DENY)
    for rule in DEFAULT_CLAUDE_PERMISSION_DENY:
        if rule.startswith("Bash("):
            assert rule.endswith(")") and ":*" not in rule[:-2]
        else:
            # Only the documented glob-in-tool-name form; never parentheses (skipped in settings).
            assert rule.startswith("mcp__") and "(" not in rule
    for rule in ("Bash(git push *)", "Bash(git -* push *)", "Bash(kubectl apply *)", "Bash(helm upgrade *)"):
        assert rule in DEFAULT_CLAUDE_PERMISSION_DENY


@pytest.mark.parametrize("command", BLOCKED_COMMANDS)
def test_claude_bash_blocks(command):
    assert _claude_bash_denied(command)


@pytest.mark.parametrize("command", ALLOWED_COMMANDS)
def test_claude_bash_allows(command):
    assert not _claude_bash_denied(command)


@pytest.mark.parametrize(
    "tool",
    [
        "mcp__github__merge_pull_request",
        "mcp__github__create_pull_request_review",
        "mcp__gitlab__approve_merge_request",
        "mcp__gitlab__merge_merge_request",
        "mcp__kubernetes__k8s_scale_deployment",
        "mcp__kube-tools__apply_manifest",
        "mcp__helm__upgrade_release",
        "mcp__gateway__k8s_delete_pod",
    ],
)
def test_claude_mcp_blocks(tool):
    assert _claude_tool_denied(tool)


@pytest.mark.parametrize(
    "tool",
    [
        "mcp__github__get_pull_request",
        "mcp__gitlab__create_merge_request",
        "mcp__kubernetes__k8s_list_resources",
        "mcp__helm__helm_get_release",
        "mcp__bridge__report_issue",
        "mcp__bridge__submit_task",
        "mcp__podcast__create_episode",
        "Bash",
        "Edit",
        "Write",
    ],
)
def test_claude_mcp_allows(tool):
    assert not _claude_tool_denied(tool)
