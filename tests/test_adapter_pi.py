"""Pi adapter: argv, stream parsing from real (sanitised) Pi 1.11 recordings, the guard check and
exit classification.

Fixtures: pi_guard_block.jsonl (a guarded run through Bridge, as Bridge logs it) and
pi_guard_failed.jsonl (the guard with pi_bad_policy.json) were recorded with bridge/pi/bridge-guard.ts;
pi_policy.json is the policy the first one loaded, paths scrubbed. The other streams come from
real Pi 1.11.0 runs on 2026-12-22; their guard marker was updated to the current guard's (version 1, pi_policy.json's
SHA-256), the only line the guard wrote in them."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from bridge.adapters import get_adapter
from bridge.adapters.base import LaunchSpec
from bridge.adapters.pi import GUARD_PATH, PiAdapter
from bridge.models import ErrorKind, Harness, WorkerEvent

FIXTURES = Path(__file__).parent / "fixtures"
SESSION = "bdcebf7e-9882-42ae-8a8c-6a06083625e0"


def launch(tmp_path: Path, **kw) -> LaunchSpec:
    base = dict(
        prompt="Do the task",
        worktree=Path("/wt/t-1"),
        docs_path=Path("/docs/t-1"),
        config_dir=tmp_path / "pi-agent",
        session_dir=tmp_path / "pi-sessions",
    )
    base.update(kw)
    return LaunchSpec(**base)


def policy(tmp_path: Path, name: str = "pi_policy.json") -> Path:
    dest = tmp_path / "pi-policy.json"
    shutil.copyfile(FIXTURES / name, dest)
    return dest


def run(adapter: PiAdapter, name: str) -> tuple[list[WorkerEvent], list]:
    """Parse a fixture as the runner does: every event goes through check_event."""
    events, errors = [], []
    for line in (FIXTURES / name).read_text().splitlines():
        for event in adapter.parse_line(line):
            events.append(event)
            err = adapter.check_event(event)
            if err is not None:
                errors.append(err)
    return events, errors


def ev(type_: str, **fields) -> str:
    """One Pi stream line."""
    return json.dumps({"type": type_, **fields}, ensure_ascii=False)


def assistant(text: str | None, stop: str, error: str = "") -> str:
    content = [{"type": "text", "text": text}] if text is not None else []
    message = {"role": "assistant", "content": content, "stopReason": stop, "errorMessage": error}
    return ev("message_end", message=message)


def of_kind(events: list[WorkerEvent], kind: str) -> list[dict]:
    return [e.data for e in events if e.kind == kind]


def guarded(tmp_path: Path, name: str = "pi_policy.json") -> PiAdapter:
    adapter = PiAdapter().for_run()
    adapter.build_argv(launch(tmp_path, policy_path=policy(tmp_path, name)))
    return adapter


def unguarded(tmp_path: Path) -> PiAdapter:
    adapter = PiAdapter().for_run()
    adapter.build_argv(launch(tmp_path))
    return adapter


# ---------------------------------------------------------------- argv


def test_argv_unguarded(tmp_path):
    argv = PiAdapter().build_argv(launch(tmp_path))
    session = argv[argv.index("--session-id") + 1]
    assert argv == [
        "pi", "--mode", "json",
        "--agent-dir", str(tmp_path / "pi-agent"),
        "--session-dir", str(tmp_path / "pi-sessions"),
        "--session-id", session,
        "--no-approve", "-ne", "-e", "builtin:mcp",
        "--", "Do the task",
    ]  # fmt: skip
    assert len(session) == 36  # a fresh UUID


def test_argv_guard_is_the_last_extension_and_prompt_comes_after_double_dash(tmp_path):
    pol = policy(tmp_path)
    argv = PiAdapter(binary="/bin/pi").build_argv(
        launch(
            tmp_path,
            prompt="-starts with a dash",
            policy_path=pol,
            skill_dirs=(Path("/wt/t-1/.agents/skills"), Path("/wt/t-1/.pi/skills")),
            model="openrouter/qwen/qwen4-35b-a3b",
        )
    )
    assert argv[0] == "/bin/pi"
    extensions = [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]
    assert extensions == ["builtin:mcp", str(GUARD_PATH)]
    assert argv[argv.index("--bridge-policy") + 1] == str(pol)
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "--skill"] == [
        "/wt/t-1/.agents/skills",
        "/wt/t-1/.pi/skills",
    ]
    assert argv[argv.index("--model") + 1] == "openrouter/qwen/qwen4-35b-a3b"
    assert argv[-2:] == ["--", "-starts with a dash"]
    for never in ("--approve", "-a", "--api-key", "--continue", "--resume", "-c", "-r"):
        assert never not in argv


def test_argv_resume_reuses_the_session_id(tmp_path):
    argv = PiAdapter().build_argv(launch(tmp_path, resume_session=SESSION))
    assert argv[argv.index("--session-id") + 1] == SESSION


def test_argv_needs_bridge_owned_folders():
    with pytest.raises(ValueError, match="config folder"):
        PiAdapter().build_argv(LaunchSpec(prompt="p", worktree=Path("/wt"), docs_path=Path("/d")))


def test_registry_returns_pi_adapter():
    adapter = get_adapter(Harness.PI, binary="/opt/pi")
    assert isinstance(adapter, PiAdapter) and adapter.binary == "/opt/pi" and adapter.harness is Harness.PI


def test_for_run_gives_independent_state(tmp_path):
    shared = PiAdapter(binary="/bin/pi")
    first = shared.for_run()
    run(first, "pi_auth_error.jsonl")
    second = shared.for_run()
    assert second.binary == "/bin/pi"
    assert first.provider_status == 401
    assert second.provider_status is None and second.session_id is None and not second.settled
    assert shared.provider_status is None


# ---------------------------------------------------------------- stream


def test_successful_run(tmp_path):
    adapter = guarded(tmp_path)
    events, errors = run(adapter, "pi_stream.jsonl")
    assert errors == []
    (init,) = of_kind(events, "init")
    assert init == {"session_id": SESSION, "permission_mode": "bridge-guard", "model": None, "mcp_servers": []}
    (start,) = of_kind(events, "tool_started")
    assert start["name"] == "bash" and "git commit" in start["args"]["command"] and start["id"]
    (done,) = of_kind(events, "tool_completed")
    assert done == {"id": start["id"], "name": "bash", "ok": True}
    assert of_kind(events, "text")[-1] == {"text": "DONE"}
    (result,) = of_kind(events, "result")
    assert result == {"text": "DONE", "is_error": False, "session_id": SESSION}
    assert events[-1].kind == "result"  # agent_settled is the last line
    assert adapter.classify_exit(0, True, "") is None
    assert (adapter.provider, adapter.model) == ("openrouter", "qwen/qwen4-35b-a3b")


def test_blocked_tool_call_is_a_failed_tool_not_a_failed_run(tmp_path):
    adapter = guarded(tmp_path)
    events, errors = run(adapter, "pi_guard_block.jsonl")
    assert errors == []
    starts = {e["id"]: e for e in of_kind(events, "tool_started")}
    blocked = [d for d in of_kind(events, "tool_completed") if not d["ok"]]
    commands = [starts[d["id"]]["args"].get("command", "") for d in blocked]
    assert any("git push" in c for c in commands)
    assert any("kubectl scale" in c for c in commands) and any("gh pr merge" in c for c in commands)
    names = {d["name"] for d in blocked}
    assert {"mcp__k8s_stub__scale_deployment", "write"} <= names  # a prod-mutating MCP tool; a write outside
    allowed = {d["name"] for d in of_kind(events, "tool_completed") if d["ok"]}
    assert "mcp__k8s_stub__list_pods" in allowed  # read-only MCP calls pass
    (result,) = of_kind(events, "result")
    assert result["is_error"] is False


def test_resume_run_keeps_the_session(tmp_path):
    adapter = guarded(tmp_path)
    events, errors = run(adapter, "pi_resume.jsonl")
    assert errors == []
    assert of_kind(events, "init")[0]["session_id"] == SESSION
    assert of_kind(events, "result") == [{"text": "Giraffe", "is_error": False, "session_id": SESSION}]


def test_unguarded_run_reports_protection_off(tmp_path):
    adapter = unguarded(tmp_path)
    events, errors = run(adapter, "pi_no_guard.jsonl")
    assert errors == []
    assert of_kind(events, "init")[0]["permission_mode"] == "none (prod protection off)"
    assert of_kind(events, "result")[0] == {"text": "OK", "is_error": False, "session_id": events[0].data["session_id"]}


def test_other_events_pass_through_raw():
    adapter = PiAdapter()
    assert adapter.parse_line('{"type":"turn_start"}') == [WorkerEvent("other", {"type": "turn_start"})]
    update = '{"type":"message_update","assistantMessageEvent":{"type":"text_delta","delta":"x"}}'
    assert adapter.parse_line(update)[0].kind == "other"
    assert adapter.parse_line('{"type":"message_end","message":{"role":"user","content":"hi"}}')[0].kind == "other"


def test_unicode_line_separator_inside_text_is_not_a_record_break():
    adapter = PiAdapter()
    text = "first second third"
    assert adapter.parse_line(assistant(text, "stop")) == [WorkerEvent("text", {"text": text})]


BAD_LINES = [
    "",
    "   ",
    "{not json",
    "[1, 2]",
    '"a string"',
    "null",
    '{"type":"session","id":42}',
    '{"type":"message_end","message":"oops"}',
    '{"type":"message_end","message":{"role":"assistant","content":[null, 3, {"type":"text","text":7}]}}',
    '{"type":"entry_appended","entry":"x"}',
    '{"type":"entry_appended","entry":{"type":"custom","customType":"bridge-guard","data":"x"}}',
    '{"type":"entry_appended","entry":{"type":"custom","customType":"bridge-provider-status","data":{"status":true}}}',
    '{"type":"tool_execution_start","args":"x"}',
    '{"type":"tool_execution_end"}',
    '{"type":"auto_retry_end","success":false}',
    '{"type":"compaction_end","errorMessage":5}',
    '{"type":"agent_settled","aborted":"yes"}',
    "[" * 100000,
]


@pytest.mark.parametrize("line", BAD_LINES, ids=range(len(BAD_LINES)))
def test_parse_line_never_raises(line):
    adapter = PiAdapter().for_run()
    events = adapter.parse_line(line)
    assert isinstance(events, list) and all(isinstance(e, WorkerEvent) for e in events)
    for e in events:
        adapter.check_event(e)


def test_non_object_json_yields_nothing():
    adapter = PiAdapter()
    assert adapter.parse_line("not json") == []
    assert adapter.parse_line("[1]") == []
    assert adapter.parse_line('{"type":"mystery"}') == [WorkerEvent("other", {"type": "mystery"})]


# ---------------------------------------------------------------- guard check


def test_missing_guard_stops_the_worker_at_agent_start(tmp_path):
    adapter = guarded(tmp_path)  # Bridge asked for the guard, but the stream never shows it
    events, errors = run(adapter, "pi_no_guard.jsonl")
    assert errors, "a guarded run without the marker must be stopped"
    err = errors[0]
    assert err.kind is ErrorKind.PERMISSION_MODE_UNAVAILABLE and err.needs_user
    assert err.harness is Harness.PI and "did not load" in err.message
    first_error_at = next(i for i, e in enumerate(events) if adapter.check_event(e) is not None)
    assert events[first_error_at].data.get("type") == "agent_start"


def test_guard_without_policy_stops_the_worker(tmp_path):
    adapter = guarded(tmp_path, "pi_bad_policy.json")
    _, errors = run(adapter, "pi_guard_failed.jsonl")
    assert errors and "unsupported policy version 2" in errors[0].message


def test_guard_with_a_different_policy_stops_the_worker(tmp_path):
    adapter = PiAdapter().for_run()
    other = tmp_path / "pi-policy.json"
    other.write_text('{"version": 1, "rules": []}\n')
    adapter.build_argv(launch(tmp_path, policy_path=other))
    _, errors = run(adapter, "pi_stream.jsonl")
    assert errors and "different policy" in errors[0].message


def test_unguarded_run_ignores_the_marker_rules(tmp_path):
    _, errors = run(unguarded(tmp_path), "pi_guard_failed.jsonl")
    assert errors == []


def _guard_load_failure_stderr() -> str:
    # What Pi 1.11 printed (exit 1, no stream) when the guard threw while loading.
    return (
        "Error: Unknown option: --bridge-policy\n"
        f'Error: Failed to load extension "{GUARD_PATH}": Failed to load extension: deliberately broken guard\n'
        'Hint: Start without extensions using "pi -ne".\n'
    )


def test_guard_that_fails_to_load_needs_the_user(tmp_path):
    """Pi exits at startup when the guard can't load: the same guard error as a missing marker."""
    err = guarded(tmp_path).classify_exit(1, False, _guard_load_failure_stderr())
    assert err.kind is ErrorKind.PERMISSION_MODE_UNAVAILABLE and err.needs_user
    assert "failed to load" in err.message and "deliberately broken guard" in err.message
    assert "Unknown option" in err.detail
    only_flag = guarded(tmp_path).classify_exit(1, False, "Error: Unknown option: --bridge-policy\n")
    assert only_flag.kind is ErrorKind.PERMISSION_MODE_UNAVAILABLE


def test_startup_failure_without_the_guard_is_a_crash(tmp_path):
    assert unguarded(tmp_path).classify_exit(1, False, _guard_load_failure_stderr()).kind is ErrorKind.CRASHED
    other = 'Error: Failed to load extension "/x/other.ts": boom\n'
    assert guarded(tmp_path).classify_exit(1, False, other).kind is ErrorKind.CRASHED


# ---------------------------------------------------------------- errors


def test_invalid_key_is_harness_auth_even_though_pi_exits_zero(tmp_path):
    adapter = guarded(tmp_path)
    events, errors = run(adapter, "pi_auth_error.jsonl")
    assert errors == []
    (result,) = of_kind(events, "result")
    assert result["is_error"] and result["text"].startswith("401:")
    err = adapter.classify_exit(0, True, result["text"], result_is_error=True)
    assert err is not None and err.kind is ErrorKind.HARNESS_AUTH
    assert "HTTP 401" in err.message and "pi auth login openrouter" in err.user_action
    assert err.needs_user and err.retryable_after_user_action


def test_rate_limit_after_retries_is_quota(tmp_path):
    adapter = guarded(tmp_path)
    events, _ = run(adapter, "pi_rate_limit.jsonl")
    (result,) = of_kind(events, "result")
    assert result["is_error"] and "Rate limit exceeded" in result["text"]
    err = adapter.classify_exit(0, True, result["text"], result_is_error=True)
    assert err is not None and err.kind is ErrorKind.QUOTA
    assert "HTTP 429" in err.message and "retry after 1s" in err.message


def test_out_of_credit_is_quota(tmp_path):
    adapter = guarded(tmp_path)
    events, _ = run(adapter, "pi_no_credit.jsonl")
    (result,) = of_kind(events, "result")
    err = adapter.classify_exit(0, True, result["text"], result_is_error=True)
    assert err is not None and err.kind is ErrorKind.QUOTA and "HTTP 402" in err.message


def test_status_from_error_text_when_the_guard_reported_none():
    adapter = PiAdapter().for_run()
    def kind(text: str) -> ErrorKind:
        return adapter.classify_exit(0, True, text, result_is_error=True).kind

    assert kind('403: {"error":"forbidden"}') is ErrorKind.HARNESS_AUTH
    assert kind("429: slow down") is ErrorKind.QUOTA
    assert kind("500: upstream exploded") is ErrorKind.CRASHED


STARTUP_CRASH = (
    "CredentialSynchronizationError: Credential setRuntimeApiKey committed for openrouter, but local "
    "synchronization failed\n  [cause]: [Error: EPERM: operation not permitted, mkdir "
    "'/Users/me/.pi/agent/models-store.json.lock']"
)
EXIT_TABLE = [
    # returncode, saw_result, result_is_error, stderr, expected kind (None = clean)
    (0, True, False, "", None),
    (0, False, False, "", ErrorKind.CRASHED),  # stream ended without agent_settled
    (1, False, False, STARTUP_CRASH, ErrorKind.CRASHED),  # exit 1, no stream
    (1, False, False, "Error: No API key found for openrouter. Run pi auth login", ErrorKind.HARNESS_AUTH),
    (0, True, True, "the model hit its output token limit: Pi stopped with stopReason 'length'", ErrorKind.CRASHED),
    (-15, False, False, "", ErrorKind.CRASHED),
    (1, False, False, "listening on port 4290", ErrorKind.CRASHED),  # 429 must be a whole number
]


@pytest.mark.parametrize(("rc", "saw", "is_error", "stderr", "kind"), EXIT_TABLE)
def test_classify_exit(rc, saw, is_error, stderr, kind):
    err = PiAdapter().for_run().classify_exit(rc, saw, stderr, result_is_error=is_error)
    if kind is None:
        assert err is None
        return
    assert err is not None and err.kind is kind
    assert err.source == "adapter" and err.harness is Harness.PI and err.detail == stderr and err.message


def test_crash_messages():
    adapter = PiAdapter().for_run()
    assert "signal 15" in adapter.classify_exit(-15, False, "").message
    assert "agent_settled" in adapter.classify_exit(0, False, "").message
    assert "ended in an error" in adapter.classify_exit(0, True, "boom", result_is_error=True).message


def test_aborted_and_length_results():
    adapter = PiAdapter().for_run()
    adapter.parse_line(assistant("partial", "length"))
    (length,) = adapter.parse_line('{"type":"agent_settled","aborted":false}')
    assert length.data["is_error"] and "output token limit" in length.data["text"]
    aborted = PiAdapter().for_run()
    (result,) = aborted.parse_line('{"type":"agent_settled","aborted":true}')
    assert result.data == {"text": "Pi aborted the run", "is_error": True, "session_id": None}


def test_failed_compaction_counts_only_if_the_run_did_not_recover():
    adapter = PiAdapter().for_run()
    adapter.parse_line(ev("compaction_end", reason="overflow", aborted=False, errorMessage="context too large"))
    (failed,) = adapter.parse_line('{"type":"agent_settled","aborted":false}')
    assert failed.data["is_error"] and "compaction failed" in failed.data["text"]

    recovered = PiAdapter().for_run()
    recovered.parse_line(ev("compaction_end", reason="threshold", aborted=False, errorMessage="hiccup"))
    recovered.parse_line(assistant("done", "stop"))
    (ok,) = recovered.parse_line('{"type":"agent_settled","aborted":false}')
    assert ok.data["is_error"] is False and ok.data["text"] == "done"


def test_successful_retry_clears_the_failure():
    adapter = PiAdapter().for_run()
    adapter.parse_line(assistant(None, "error", "529: overloaded"))
    adapter.parse_line(ev("auto_retry_start", attempt=1, maxAttempts=3, delayMs=2000, errorMessage="529: overloaded"))
    adapter.parse_line(assistant("fine", "stop"))
    adapter.parse_line(ev("auto_retry_end", success=True, attempt=2))
    (result,) = adapter.parse_line('{"type":"agent_settled","aborted":false}')
    assert result.data == {"text": "fine", "is_error": False, "session_id": None}


# ---------------------------------------------------------------- log trimming and notices


def test_log_line_keeps_what_matters_only():
    adapter = PiAdapter()
    kept, dropped = [], 0
    raw = (FIXTURES / "pi_stream.jsonl").read_text().splitlines()
    for line in raw:
        out = adapter.log_line(line)
        if out is None:
            dropped += 1
        else:
            kept.append(json.loads(out))
    types = [k["type"] for k in kept]
    for gone in ("message_update", "tool_execution_update", "message_start", "turn_end"):
        assert gone not in types
    assert types[0] == "session" and types[-1] == "agent_settled"
    assert {"entry_appended", "agent_start", "message_end", "tool_execution_start", "tool_execution_end"} <= set(types)
    assert {"type": "agent_end", "willRetry": False} in kept  # slimmed: no repeated messages
    assert all(k["message"]["role"] != "system" for k in kept if k["type"] == "message_end")
    assert dropped > 0


def test_trimmed_log_parses_to_the_same_outcome(tmp_path):
    """The dashboard re-parses worker.jsonl: the trimmed log must give the same events that matter."""
    full, trimmed = guarded(tmp_path), guarded(tmp_path)
    lines = (FIXTURES / "pi_guard_block.jsonl").read_text().splitlines()
    keep = PiAdapter().log_line
    a = [e for line in lines for e in full.parse_line(line) if e.kind != "other"]
    b = [e for line in lines if (k := keep(line)) is not None for e in trimmed.parse_line(k) if e.kind != "other"]
    assert a == b


def test_log_line_keeps_unknown_and_unparseable_lines():
    adapter = PiAdapter()
    for line in ('{"type":"new_event_kind","x":1}', "not json", '{ "type" : "message_update" }'):
        assert adapter.log_line(line) == line
    assert adapter.log_line('{"type":"agent_end"') == '{"type":"agent_end"'  # broken JSON is kept as is


def test_guard_and_blocked_call_notices(tmp_path):
    events, _ = run(guarded(tmp_path), "pi_guard_block.jsonl")
    notices = of_kind(events, "notice")
    assert notices[0]["text"] == "Bridge guard active (policy 385fd1b0a5ab)"
    failed = [d for d in of_kind(events, "tool_completed") if not d["ok"]]
    assert any(d.get("error", "").startswith("Bridge: git push is not allowed") for d in failed)
    assert all("error" not in d for d in of_kind(events, "tool_completed") if d["ok"])


def test_guard_failure_notice(tmp_path):
    events, _ = run(guarded(tmp_path, "pi_bad_policy.json"), "pi_guard_failed.jsonl")
    notice = of_kind(events, "notice")[0]["text"]
    assert notice == "Bridge guard could not load its policy: unsupported policy version 2"


def test_retry_notices(tmp_path):
    events, _ = run(guarded(tmp_path), "pi_rate_limit.jsonl")
    texts = [d["text"] for d in of_kind(events, "notice")]
    assert texts[1].startswith("retrying in 2s (attempt 1/3) after: 429:")
    assert texts[3].startswith("retrying in 8s (attempt 3/3)")
    assert texts[-1].startswith("gave up retrying: 429:")
    assert of_kind(events, "notice") and of_kind(events, "result")[0]["is_error"]


def test_retry_success_and_compaction_notices():
    adapter = PiAdapter().for_run()
    assert adapter.parse_line(ev("auto_retry_end", success=True, attempt=2)) == [
        WorkerEvent("notice", {"text": "retry succeeded"})
    ]
    assert adapter.parse_line(ev("compaction_start", reason="threshold")) == [
        WorkerEvent("notice", {"text": "compacting the context (threshold)"})
    ]
    (failed,) = adapter.parse_line(ev("compaction_end", aborted=False, errorMessage="too big\nmore"))
    assert failed == WorkerEvent("notice", {"text": "compaction failed: too big"})
