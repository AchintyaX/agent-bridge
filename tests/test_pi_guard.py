"""Pi guard: the policy compiler (protection.py), write_pi_policy, and the guard extension itself
(bridge/pi/bridge-guard.ts) through `node --test`.

tests/pi/cases.json is shared with the node tests: here it checks the compiled rules with Python's
`re` and a copy of the guard's matching steps; there it checks the guard on the same policy."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from bridge import harness_config
from bridge.adapters.pi import GUARD_PATH
from bridge.config import Config
from bridge.protection import (
    DEFAULT_CLAUDE_PERMISSION_DENY,
    DEFAULT_CURSOR_DENY,
    PI_POLICY_VERSION,
    compile_pi_policy,
    pi_rule,
)

TESTS = Path(__file__).parent
CASES = json.loads((TESTS / "pi" / "cases.json").read_text())["cases"]
NODE_TESTS = TESTS / "pi" / "bridge-guard.test.mjs"
DEFAULT_DENY = [*DEFAULT_CLAUDE_PERMISSION_DENY, *Config().cursor_deny]


def default_policy(**kw: Any) -> dict[str, Any]:
    return compile_pi_policy(DEFAULT_DENY, write_roots=kw.get("roots", ["/Users/me/wt"]), protected=())


def simulate(policy: dict[str, Any], tool: str, args: dict[str, Any]) -> str | None:
    """The guard's matching steps for tool names and shell commands (bridge-guard.ts `decide`):
    the reason key a call is blocked with, or None."""
    for rule in policy["tools"]["rules"]:
        if re.search(rule["regex"], tool, re.IGNORECASE):
            return rule["reason"]
    shell = policy["shell"]
    if tool not in shell["tools"]:
        return None
    command = re.sub(shell["continuation"], " ", args["command"])
    for split in shell["splits"]:
        for piece in re.split(split, command):
            seg = re.sub(r"\s+", " ", piece).strip()
            for _ in range(32):
                before = seg
                for strip in shell["strip"]:
                    seg = re.sub(strip, "", seg, count=1, flags=re.IGNORECASE).strip()
                if seg == before:
                    break
            for rule in shell["rules"]:
                if seg and re.search(rule["regex"], seg, re.IGNORECASE):
                    return rule["reason"]
    return None


# ---------------------------------------------------------------- compiler


@pytest.mark.parametrize(
    ("rule", "kind", "regex"),
    [
        ("Bash(git push *)", "shell", r"^git\s+push(?:\s.*)?$"),
        ("Bash(git -* push)", "shell", r"^git\s+-.*\s+push$"),
        ("Bash(gh pr review *--approve*)", "shell", r"^gh\s+pr\s+review\s+.*--approve.*$"),
        ("Bash(npm run deploy:*)", "shell", r"^npm\s+run\s+deploy(?:\s.*)?$"),
        ("Shell(git push)", "shell", r"^git\s+push(?:\s.*)?$"),
        ("Shell(git:-* push *)", "shell", r"^git\s+-.*\s+push(?:\s.*)?$"),
        ("Shell(gh:pr review * -a*)", "shell", r"^gh\s+pr\s+review\s+.*\s+-a.*$"),
        ("Shell(terraform:*)", "shell", r"^terraform(?:\s.*)?$"),
        ("Shell(kubectl.exe apply)", "shell", r"^kubectl\.exe\s+apply(?:\s.*)?$"),
        ("mcp__*__*merge_pr*", "tools", r"^mcp__.*__.*merge_pr.*$"),
        ("mcp__prod-ops", "tools", r"^mcp__prod_ops__.*$"),
        ("Mcp(*k8s*:*scale*)", "tools", r"^mcp__.*k8s.*__.*scale.*$"),
        ("Mcp(acme-ops:delete.thing)", "tools", r"^mcp__acme_ops__delete_thing$"),
        ("Mcp(acme)", "tools", r"^mcp__acme__.*$"),
    ],
)
def test_rule_translation(rule, kind, regex):
    assert pi_rule(rule) == (kind, regex)


@pytest.mark.parametrize("rule", ["Read(**/.env)", "WebFetch", "Bash()", "Shell(:x)", "git push"])
def test_rules_the_guard_cant_enforce_are_errors(rule):
    with pytest.raises(ValueError):
        pi_rule(rule)


def test_every_default_rule_compiles_to_a_valid_regex():
    policy = default_policy()
    assert policy["version"] == PI_POLICY_VERSION == 1
    rules = policy["shell"]["rules"] + policy["tools"]["rules"]
    sources = {r["source"] for r in rules}
    # Every default rule is enforced (rules with the same regex are kept once, first source wins).
    assert {pi_rule(r)[1] for r in DEFAULT_DENY} == {r["regex"] for r in rules}
    assert set(DEFAULT_CLAUDE_PERMISSION_DENY) <= sources
    for r in rules:
        re.compile(r["regex"])
        assert r["reason"] in policy["reasons"]
        assert "(?" not in r["regex"].replace("(?:", "")  # no named groups or lookarounds (JS-safe)
    assert all(m.startswith("Bridge: ") for m in policy["reasons"].values())


def test_rules_from_the_configured_lists():
    """The Pi policy follows cursor_deny: an added rule shows up, a narrowed list still keeps Claude's."""
    policy = compile_pi_policy(
        [*DEFAULT_CLAUDE_PERMISSION_DENY, "Shell(terraform apply)"], write_roots=["/Users/me/wt"]
    )
    assert simulate(policy, "bash", {"command": "cd infra && terraform apply -auto-approve"}) == "deny_rule"
    assert simulate(policy, "bash", {"command": "git push"}) == "git_push"


def test_empty_rule_lists_fail_closed():
    with pytest.raises(ValueError):
        compile_pi_policy([], write_roots=["/Users/me/wt"])
    with pytest.raises(ValueError):
        compile_pi_policy(["Bash(git push *)"], write_roots=["/Users/me/wt"])  # no MCP rules
    with pytest.raises(ValueError):
        compile_pi_policy(DEFAULT_DENY, write_roots=[])


@pytest.mark.parametrize("case", CASES, ids=lambda c: f"{c['tool']}:{c['input'].get('command', '')}"[:80])
def test_shared_cases_against_the_compiled_rules(case):
    assert simulate(default_policy(), case["tool"], case["input"]) == case["reason"]


def test_cursor_default_list_alone_covers_the_shared_cases():
    """Each source list is enough on its own: the two harness lists describe the same intent."""
    for deny in (DEFAULT_CLAUDE_PERMISSION_DENY, DEFAULT_CURSOR_DENY):
        policy = compile_pi_policy(deny, write_roots=["/Users/me/wt"])
        blocked = [c for c in CASES if c["reason"] and simulate(policy, c["tool"], c["input"]) is None]
        allowed = [c for c in CASES if not c["reason"] and simulate(policy, c["tool"], c["input"])]
        # `GIT PUSH` etc. rely on the case-insensitive match, which both lists get.
        assert (blocked, allowed) == ([], [])


# ---------------------------------------------------------------- write_pi_policy


def test_write_pi_policy_resolves_paths_and_is_deterministic(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    out = tmp_path / "run" / "pi-policy.json"
    kw = dict(deny=DEFAULT_DENY, write_roots=[tmp_path / "link"], protected=[tmp_path / "link" / "p.json"])
    harness_config.write_pi_policy(out, **kw)
    first = out.read_bytes()
    harness_config.write_pi_policy(out, **kw)
    assert out.read_bytes() == first
    policy = json.loads(first)
    assert policy["writes"]["roots"] == [os.path.realpath(real)]
    assert policy["writes"]["protected"] == [str(tmp_path / "link" / "p.json"), os.path.realpath(real / "p.json")]


def test_write_pi_policy_replaces_a_planted_link(tmp_path):
    target = tmp_path / "elsewhere.json"
    target.write_text("keep")
    out = tmp_path / "pi-policy.json"
    out.symlink_to(target)
    harness_config.write_pi_policy(out, deny=DEFAULT_DENY, write_roots=[tmp_path])
    assert not out.is_symlink() and target.read_text() == "keep"
    assert json.loads(out.read_text())["version"] == 1


def test_guard_ships_inside_the_package():
    """GUARD_PATH sits in the `bridge` package, which the wheel includes whole."""
    import bridge

    assert GUARD_PATH.is_file()
    assert GUARD_PATH.parent.parent == Path(bridge.__file__).parent
    assert GUARD_PATH.read_text().count("\nexport default function") == 1


# ---------------------------------------------------------------- node --test


def _node() -> str | None:
    node = shutil.which("node")
    if node is None:
        return None
    out = subprocess.run([node, "--version"], capture_output=True, text=True)
    m = re.match(r"v(\d+)\.(\d+)", out.stdout.strip())
    # Node strips TypeScript types by default from 23.6 (22.18 on the 22 line).
    if not m or (int(m.group(1)), int(m.group(2))) < (22, 18) or (int(m.group(1)), int(m.group(2))) == (23, 0):
        return None
    return node


def test_guard_with_node(tmp_path):
    node = _node()
    if node is None:
        pytest.skip("node >= 22.18 is not installed")
    policy = tmp_path / "pi-policy.json"
    harness_config.write_pi_policy(policy, deny=DEFAULT_DENY, write_roots=[tmp_path])
    env = {**os.environ, "BRIDGE_PI_TEST_POLICY": str(policy), "NODE_NO_WARNINGS": "1"}
    proc = subprocess.run(
        [node, "--test", "--test-reporter=tap", str(NODE_TESTS)],
        capture_output=True, text=True, env=env, timeout=120, cwd=TESTS.parent,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stdout[-6000:] + proc.stderr[-2000:]
    assert re.search(r"^# fail 0$", proc.stdout, re.M) and re.search(r"^# skipped 0$", proc.stdout, re.M)
    assert int(re.search(r"^# pass (\d+)$", proc.stdout, re.M).group(1)) >= 20


def test_policy_fixture_matches_the_recorded_marker():
    """The adapter fixtures carry the SHA-256 of tests/fixtures/pi_policy.json in their guard marker."""
    sha = hashlib.sha256((TESTS / "fixtures" / "pi_policy.json").read_bytes()).hexdigest()
    for name in ("pi_stream.jsonl", "pi_guard_block.jsonl"):
        assert f'"policy_sha256":"{sha}"' in (TESTS / "fixtures" / name).read_text()
