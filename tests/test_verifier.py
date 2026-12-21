import time
from pathlib import Path

from bridge.verifier import OUTPUT_TAIL_BYTES, run_verification


async def test_all_pass(tmp_path: Path):
    ok, report = await run_verification(["echo hi", "test -d ."], tmp_path, timeout_s=10)
    assert ok
    assert [r["exit_code"] for r in report] == [0, 0]
    assert report[0]["output"].strip() == "hi"
    assert set(report[0]) == {"command", "exit_code", "output", "duration_s", "timed_out"}


async def test_runs_all_after_failure_and_captures_stderr(tmp_path: Path):
    ok, report = await run_verification(["echo bad >&2; exit 3", "echo after"], tmp_path, timeout_s=10)
    assert not ok
    assert report[0]["exit_code"] == 3 and "bad" in report[0]["output"]
    assert report[1]["exit_code"] == 0


async def test_cwd_and_env(tmp_path: Path):
    (tmp_path / "marker").write_text("x")
    ok, report = await run_verification(
        ['test -f marker && test "$FOO" = bar'], tmp_path, timeout_s=10, env={"FOO": "bar", "PATH": "/usr/bin:/bin"}
    )
    assert ok, report


async def test_timeout_kills_process_group(tmp_path: Path):
    start = time.monotonic()
    ok, report = await run_verification(["sleep 30 & sleep 30"], tmp_path, timeout_s=1)
    assert not ok
    assert report[0]["timed_out"] is True
    assert time.monotonic() - start < 10


async def test_output_tail(tmp_path: Path):
    ok, report = await run_verification(["yes abcdefgh | head -c 100000; echo END"], tmp_path, timeout_s=10)
    assert ok
    out = report[0]["output"]
    assert len(out.encode()) <= OUTPUT_TAIL_BYTES and out.rstrip().endswith("END")


async def test_wrap_is_applied(tmp_path: Path):
    seen = []

    def wrap(argv):
        seen.append(argv)
        return ["/usr/bin/env", "WRAPPED=1", *argv]

    ok, report = await run_verification(['test "$WRAPPED" = 1'], tmp_path, timeout_s=10, wrap=wrap)
    assert ok, report
    assert seen == [["/bin/sh", "-c", 'test "$WRAPPED" = 1']]


async def test_unstartable_command(tmp_path: Path):
    ok, report = await run_verification(["true"], tmp_path, timeout_s=5, wrap=lambda a: ["/nonexistent/bin", *a])
    assert not ok and report[0]["exit_code"] is None
