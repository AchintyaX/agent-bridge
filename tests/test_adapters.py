"""Harness adapters: argv, stream parsing, the M5 permission check and M9 exit classification."""

from __future__ import annotations

from pathlib import Path

import pytest

from bridge.adapters.base import LaunchSpec
from bridge.adapters.claude import ClaudeAdapter
from bridge.adapters.cursor import CursorAdapter
from bridge.models import ErrorKind, Harness, WorkerEvent

FIXTURES = Path(__file__).parent / "fixtures"


def parse_file(adapter: ClaudeAdapter | CursorAdapter, name: str) -> list[WorkerEvent]:
    events: list[WorkerEvent] = []
    for line in (FIXTURES / name).read_text().splitlines():
        events.extend(adapter.parse_line(line))
    return events


def of_kind(events: list[WorkerEvent], kind: str) -> list[dict]:
    return [e.data for e in events if e.kind == kind]


def launch(**kw) -> LaunchSpec:
    base = dict(prompt="Do the task", worktree=Path("/wt/t-1"), docs_path=Path("/docs/t-1"))
    base.update(kw)
    return LaunchSpec(**base)


# ---------------------------------------------------------------- argv


def test_claude_argv_minimal():
    argv = ClaudeAdapter().build_argv(launch(settings_path=Path("/cfg/settings.json")))
    assert argv == [
        "claude", "-p", "Do the task",
        "--output-format", "stream-json", "--verbose",
        "--permission-mode", "auto", "--permission-prompts", "none",
        "--add-dir", "/docs/t-1",
        "--settings", "/cfg/settings.json",
    ]  # fmt: skip


def test_claude_argv_model_and_resume():
    argv = ClaudeAdapter(binary="/bin/claude").build_argv(
        launch(settings_path=Path("/cfg/s.json"), model="opus", resume_session="sess-1")
    )
    assert argv[0] == "/bin/claude"
    assert argv[-4:] == ["--model", "opus", "--resume", "sess-1"]
    assert "bypassPermissions" not in argv
    assert "--dangerously-skip-permissions" not in argv


def test_claude_argv_prompt_precedes_variadic_add_dir():
    argv = ClaudeAdapter().build_argv(launch())
    assert argv.index("Do the task") < argv.index("--add-dir")
    assert "--settings" not in argv  # omitted when no settings file is given


def test_cursor_argv_minimal():
    argv = CursorAdapter().build_argv(launch())
    assert argv == [
        "agent", "-p", "Do the task",
        "--output-format", "stream-json",
        "--auto-review", "--trust", "--approve-mcps",
        "--workspace", "/wt/t-1",
    ]  # fmt: skip


def test_cursor_argv_model_and_resume_never_force():
    argv = CursorAdapter(binary="cursor-agent").build_argv(launch(model="gpt-x", resume_session="chat-9"))
    assert argv[0] == "cursor-agent"
    assert argv[-4:] == ["--model", "gpt-x", "--resume", "chat-9"]
    assert not {"--force", "-f", "--yolo"} & set(argv)


# ---------------------------------------------------------------- Claude stream


def test_claude_stream_events():
    events = parse_file(ClaudeAdapter(), "claude_stream.jsonl")

    (init,) = of_kind(events, "init")
    assert init == {
        "session_id": "11111111-2222-3333-4444-555555555555",
        "permission_mode": "auto",
        "model": "claude-test-model",
        "mcp_servers": [
            {"name": "docs-search", "status": "connected"},
            {"name": "tickets", "status": "failed"},
        ],
    }
    assert [t["text"] for t in of_kind(events, "text")] == ["I'll create the file.", "Created hello.txt."]
    assert of_kind(events, "tool_started") == [
        {"id": "toolu_01", "name": "Write", "args": {"file_path": "/work/repo/hello.txt", "content": "hi\n"}},
        {"id": "toolu_02", "name": "Bash", "args": {"command": "false", "description": "Run a failing command"}},
    ]
    assert of_kind(events, "tool_completed") == [
        {"id": "toolu_01", "name": "Write", "ok": True},
        {"id": "toolu_02", "name": "Bash", "ok": False},
    ]
    (result,) = of_kind(events, "result")
    assert result["text"] == "Created hello.txt."
    assert result["is_error"] is False
    assert result["session_id"] == "11111111-2222-3333-4444-555555555555"
    # hook, thinking-only and rate-limit lines survive as "other"
    others = of_kind(events, "other")
    assert {o["type"] for o in others} == {"system", "assistant", "rate_limit_event"}


def test_claude_error_result_uses_errors_list():
    line = '{"type":"result","subtype":"error_during_execution","is_error":true,"errors":["boom"],"session_id":"s"}'
    (event,) = ClaudeAdapter().parse_line(line)
    assert event.kind == "result"
    assert event.data["is_error"] is True
    assert event.data["text"] == "boom"


# ---------------------------------------------------------------- Cursor stream


def test_cursor_stream_events():
    events = parse_file(CursorAdapter(), "cursor_stream.jsonl")

    (init,) = of_kind(events, "init")
    assert init["session_id"] == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    assert init["model"] == "Test Model"
    assert init["permission_mode"] == "default"

    assert of_kind(events, "text") == [{"text": "Created hello.txt."}]

    started = of_kind(events, "tool_started")
    assert [(s["id"], s["name"]) for s in started] == [
        ("0_tool_edit", "editToolCall"),
        ("0_tool_shell", "shellToolCall"),
        ("0_tool_fail", "shellToolCall"),
        ("0_tool_rej", "shellToolCall"),
        ("0_tool_mcp", "mcpToolCall"),
        ("0_tool_review", "shellToolCall"),
    ]
    assert started[1]["args"]["command"] == "git status"
    assert started[4]["args"]["name"] == "docs-search-lookup"

    completed = {c["id"]: c for c in of_kind(events, "tool_completed")}
    assert completed["0_tool_edit"] == {"id": "0_tool_edit", "name": "editToolCall", "ok": True}
    assert completed["0_tool_shell"]["ok"] is True
    assert completed["0_tool_fail"]["ok"] is False  # non-zero exit code
    assert completed["0_tool_rej"]["ok"] is False  # allowlist rejection
    assert completed["0_tool_mcp"]["ok"] is False  # MCP isError
    assert "0_tool_review" not in completed  # auto-review rejection: started, never completed

    (result,) = of_kind(events, "result")
    assert result == {
        "text": "Created hello.txt.",
        "is_error": False,
        "session_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "subtype": "success",
    }
    assert {o["type"] for o in of_kind(events, "other")} == {"user", "thinking"}


def test_cursor_init_chat_id_fallback():
    (event,) = CursorAdapter().parse_line('{"type":"system","subtype":"init","chatId":"chat-1"}')
    assert event.kind == "init"
    assert event.data["session_id"] == "chat-1"


# ---------------------------------------------------------------- bad input


BAD_LINES = [
    "",
    "   ",
    "not json",
    "{truncated",
    "[1, 2]",
    '"a string"',
    "null",
    '{"type":"assistant","message":"oops"}',
    '{"type":"assistant","message":{"content":[null, 3, {"type":"tool_use"}]}}',
    '{"type":"user","message":{"content":"plain text"}}',
    '{"type":"system","subtype":"init","mcp_servers":"bad"}',
    '{"type":"tool_call","subtype":"started","tool_call":null}',
    '{"type":"tool_call","subtype":"completed","tool_call":{"shellToolCall":{"result":"x"}}}',
    '{"type":"result","result":42}',
    "[" * 100000,
]


@pytest.mark.parametrize("adapter", [ClaudeAdapter(), CursorAdapter()], ids=["claude", "cursor"])
@pytest.mark.parametrize("line", BAD_LINES, ids=range(len(BAD_LINES)))
def test_parse_line_never_raises(adapter, line):
    events = adapter.parse_line(line)
    assert isinstance(events, list)
    assert all(isinstance(e, WorkerEvent) for e in events)


@pytest.mark.parametrize("adapter", [ClaudeAdapter(), CursorAdapter()], ids=["claude", "cursor"])
def test_non_object_json_yields_nothing(adapter):
    assert adapter.parse_line("not json") == []
    assert adapter.parse_line("[1]") == []
    assert adapter.parse_line('{"type":"mystery"}') == [WorkerEvent("other", {"type": "mystery"})]


# ---------------------------------------------------------------- check_event (M5)


def test_claude_auto_mode_passes():
    adapter = ClaudeAdapter()
    events = parse_file(adapter, "claude_stream.jsonl")
    assert all(adapter.check_event(e) is None for e in events)


def test_claude_non_auto_mode_fails():
    adapter = ClaudeAdapter()
    (init,) = parse_file(adapter, "claude_init_manual.jsonl")
    err = adapter.check_event(init)
    assert err is not None
    assert err.kind is ErrorKind.PERMISSION_MODE_UNAVAILABLE
    assert err.source == "adapter"
    assert err.harness is Harness.CLAUDE
    assert err.needs_user
    assert "default" in err.message
    assert err.user_action and "auto mode" in err.user_action


def test_claude_init_without_mode_fails():
    assert ClaudeAdapter().check_event(WorkerEvent("init", {"session_id": "s"})) is not None


def test_cursor_check_event_is_noop():
    adapter = CursorAdapter()
    assert all(adapter.check_event(e) is None for e in parse_file(adapter, "cursor_stream.jsonl"))


# ---------------------------------------------------------------- classify_exit (M9)


CURSOR_AUTH = "Error: Authentication required. Please run 'agent login' first, or set CURSOR_API_KEY."
EXIT_TABLE = [
    # adapter, returncode, saw_result, stderr, expected kind (None = clean)
    ("claude", 0, True, "", None),
    ("cursor", 0, True, "some warning", None),
    ("claude", 0, False, "", ErrorKind.CRASHED),
    ("cursor", 1, True, "", ErrorKind.CRASHED),
    ("claude", 1, False, "Invalid API key · Please run /login", ErrorKind.HARNESS_AUTH),
    ("claude", 1, False, "Not logged in", ErrorKind.HARNESS_AUTH),
    ("claude", 1, False, "OAuth token has expired", ErrorKind.HARNESS_AUTH),
    ("cursor", 1, False, CURSOR_AUTH, ErrorKind.HARNESS_AUTH),
    ("claude", 1, False, "Claude usage limit reached. Resets at 5pm", ErrorKind.QUOTA),
    ("claude", 1, False, "API Error: 429 Too Many Requests", ErrorKind.QUOTA),
    ("claude", 1, False, "You've hit your weekly limit", ErrorKind.QUOTA),
    ("cursor", 1, False, "Error: You have reached your usage limit", ErrorKind.QUOTA),
    ("cursor", 1, False, "Rate limit exceeded, try later", ErrorKind.QUOTA),
    ("cursor", 1, False, "quota exceeded", ErrorKind.QUOTA),
    ("cursor", 2, False, "TypeError: cannot read properties of undefined", ErrorKind.CRASHED),
    ("claude", -9, False, "", ErrorKind.CRASHED),
    ("claude", 1, False, "listening on port 4290", ErrorKind.CRASHED),  # 429 must be a whole number
]


@pytest.mark.parametrize(("name", "rc", "saw_result", "stderr", "kind"), EXIT_TABLE)
def test_classify_exit(name, rc, saw_result, stderr, kind):
    adapter = ClaudeAdapter() if name == "claude" else CursorAdapter()
    err = adapter.classify_exit(rc, saw_result, stderr)
    if kind is None:
        assert err is None
        return
    assert err is not None
    assert err.kind is kind
    assert err.source == "adapter"
    assert err.harness is adapter.harness
    assert err.detail == stderr
    assert err.message
    if kind in (ErrorKind.HARNESS_AUTH, ErrorKind.QUOTA):
        assert err.needs_user and err.retryable_after_user_action and err.user_action
    else:
        assert not err.needs_user and not err.retryable_after_user_action


def test_auth_user_actions_name_the_login_command():
    cursor = CursorAdapter().classify_exit(1, False, CURSOR_AUTH)
    claude = ClaudeAdapter().classify_exit(1, False, "Not logged in")
    assert cursor is not None and cursor.user_action and "agent login" in cursor.user_action
    assert claude is not None and claude.user_action and "/login" in claude.user_action


def test_crash_message_mentions_signal_and_missing_result():
    killed = ClaudeAdapter().classify_exit(-15, False, "")
    no_result = CursorAdapter().classify_exit(0, False, "")
    assert killed is not None and "signal 15" in killed.message
    assert no_result is not None and "result" in no_result.message



ERROR_RESULT_TABLE = [
    ("claude", "Claude usage limit reached. Resets at 5pm", ErrorKind.QUOTA),
    ("cursor", "You have reached your usage limit", ErrorKind.QUOTA),
    ("claude", "Not logged in · Please run /login", ErrorKind.HARNESS_AUTH),
    ("cursor", CURSOR_AUTH, ErrorKind.HARNESS_AUTH),
    ("claude", "API Error: 500 internal server error", ErrorKind.CRASHED),
    ("cursor", "", ErrorKind.CRASHED),
]


@pytest.mark.parametrize(("name", "text", "kind"), ERROR_RESULT_TABLE)
def test_exit_zero_with_error_result_is_not_clean(name, text, kind):
    adapter = ClaudeAdapter() if name == "claude" else CursorAdapter()
    assert adapter.classify_exit(0, True, text) is None  # without the flag, exit 0 + result is clean
    err = adapter.classify_exit(0, True, text, result_is_error=True)
    assert err is not None and err.kind is kind and err.detail == text
    if kind is ErrorKind.CRASHED:
        assert "error result" in err.message
