"""Codex adapter: argv, `codex exec --json` parsing and exit classification."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bridge.adapters import get_adapter
from bridge.adapters.base import LaunchSpec
from bridge.adapters.codex import CodexAdapter
from bridge.models import ErrorKind, Harness

FIXTURES = Path(__file__).parent / "fixtures"


def launch(**kw) -> LaunchSpec:
    base = dict(prompt="Do the task", worktree=Path("/wt/t-1"), docs_path=Path("/docs/t-1"))
    base.update(kw)
    return LaunchSpec(**base)


def parse(adapter: CodexAdapter, lines: list[str]) -> list:
    return [e for line in lines for e in adapter.parse_line(line)]


def test_get_adapter():
    adapter = get_adapter(Harness.CODEX, binary="/x/codex")
    assert isinstance(adapter, CodexAdapter) and adapter.binary == "/x/codex"


def test_argv_minimal():
    assert CodexAdapter().build_argv(launch()) == [
        "codex", "exec", "--json",
        "--sandbox", "danger-full-access", "-c", 'approval_policy="never"',
        "--skip-git-repo-check", "--cd", "/wt/t-1",
        "--", "Do the task",
    ]  # fmt: skip


def test_argv_model_and_resume():
    argv = CodexAdapter().build_argv(launch(model="gpt-5-codex", resume_session="th-1", prompt="-rebase"))
    assert argv[-6:] == ["--model", "gpt-5-codex", "resume", "th-1", "--", "-rebase"]
    assert "--dangerously-bypass-approvals-and-sandbox" not in argv


def test_stream_events():
    adapter = CodexAdapter().for_run()
    events = parse(adapter, (FIXTURES / "codex_stream.jsonl").read_text().splitlines())
    kinds = [e.kind for e in events if e.kind != "other"]
    assert kinds == [
        "init",
        "tool_started", "tool_completed",
        "tool_started", "tool_completed",
        "tool_started", "tool_completed",
        "tool_started", "tool_completed",
        "notice", "text", "result",
    ]  # fmt: skip
    by = {e.kind: [x.data for x in events if x.kind == e.kind] for e in events}
    assert by["init"][0]["session_id"] == "0199a213-81c0-7800-8aa1-bbab2a035a53"
    started = by["tool_started"]
    assert [s["name"] for s in started] == ["shell", "shell", "apply_patch", "mcp__bridge__report_issue"]
    assert started[0]["args"] == {"command": "bash -lc ls"}
    assert started[2]["args"] == {"path": "/wt/src/app.py"}
    done = by["tool_completed"]
    assert [d["ok"] for d in done] == [True, False, True, True]
    assert done[1]["error"].startswith("exit code 1") and "1 failed" in done[1]["error"]
    assert by["notice"][0]["text"] == "Reconnecting... 1/5"
    result = by["result"][0]
    assert result == {
        "text": "Done: fixed the bug.",
        "is_error": False,
        "session_id": "0199a213-81c0-7800-8aa1-bbab2a035a53",
        "subtype": "success",
    }


def test_turn_failed_is_an_error_result():
    adapter = CodexAdapter().for_run()
    events = parse(
        adapter,
        [
            json.dumps({"type": "thread.started", "thread_id": "th"}),
            json.dumps({"type": "turn.failed", "error": {"message": "You've hit your usage limit."}}),
        ],
    )
    result = events[-1]
    assert result.kind == "result" and result.data["is_error"] and "usage limit" in result.data["text"]


def test_mcp_error_and_failed_status():
    adapter = CodexAdapter().for_run()
    item = {"id": "i", "type": "mcp_tool_call", "server": "s", "tool": "t", "status": "failed",
            "error": {"message": "server down"}}  # fmt: skip
    (started, done) = adapter.parse_line(json.dumps({"type": "item.completed", "item": item}))
    assert started.kind == "tool_started" and done.data == {"id": "i", "name": "mcp__s__t", "ok": False,
                                                             "error": "server down"}  # fmt: skip


def test_for_run_resets_state():
    adapter = CodexAdapter()
    run1 = adapter.for_run()
    run1.parse_line(json.dumps({"type": "item.completed", "item": {"id": "a", "type": "agent_message", "text": "x"}}))
    run2 = adapter.for_run()
    (result,) = run2.parse_line(json.dumps({"type": "turn.completed"}))
    assert result.data["text"] == ""


@pytest.mark.parametrize("line", ["", "not json", "[1,2]", '{"type":"item.completed","item":"x"}',
                                  '{"type":"item.started","item":{"type":"command_execution","command":5}}'])
def test_parse_line_never_raises(line):
    CodexAdapter().parse_line(line)


def test_log_line_drops_updates():
    adapter = CodexAdapter()
    assert adapter.log_line('{"type":"item.updated","item":{}}') is None
    assert adapter.log_line('{"type":"turn.completed"}') == '{"type":"turn.completed"}'


def test_check_event_is_noop():
    assert CodexAdapter().check_event(CodexAdapter().parse_line('{"type":"thread.started"}')[0]) is None


@pytest.mark.parametrize(
    ("rc", "saw_result", "stderr", "is_error", "kind"),
    [
        (0, True, "", False, None),
        (1, False, "Error: Not logged in. Run `codex login`.", False, ErrorKind.HARNESS_AUTH),
        (1, True, "unexpected status 401 Unauthorized", True, ErrorKind.HARNESS_AUTH),
        (1, True, "You've hit your usage limit. Try again later.", True, ErrorKind.QUOTA),
        (1, False, "429 Too Many Requests", False, ErrorKind.QUOTA),
        (0, False, "", False, ErrorKind.CRASHED),
        (-9, False, "", False, ErrorKind.CRASHED),
        (0, True, "model failed", True, ErrorKind.CRASHED),
    ],
)
def test_classify_exit(rc, saw_result, stderr, is_error, kind):
    error = CodexAdapter().classify_exit(rc, saw_result, stderr, result_is_error=is_error)
    assert (error.kind if error else None) == kind
    if error is not None:
        assert error.harness is Harness.CODEX


def test_classify_exit_uses_stream_errors():
    adapter = CodexAdapter().for_run()
    adapter.parse_line(json.dumps({"type": "error", "message": "stream error: 401 Unauthorized"}))
    error = adapter.classify_exit(1, False, "")
    assert error.kind is ErrorKind.HARNESS_AUTH and "codex login" in error.user_action
