from bridge.models import Harness, Task, TaskSpec
from bridge.prompt import build_rebase_prompt, build_worker_prompt


def make_task() -> Task:
    spec = TaskSpec(
        harness=Harness.CURSOR,
        description="Add a --version flag",
        success_criteria=["bridge --version prints the version"],
        verification=["uv run pytest -q", "bridge --version"],
        repo_path="/tmp/repo",
        target_branch="develop",
    )
    return Task(id="t-1234", spec=spec, docs_path="/tmp/docs/t-1234")


def test_worker_prompt_contents():
    p = build_worker_prompt(make_task())
    for needle in (
        "Add a --version flag",
        "bridge --version prints the version",
        "uv run pytest -q",
        "/tmp/docs/t-1234",
        "DECISIONS.md",
        "CHANGELOG.md",
        "## <ISO-8601 timestamp> — <short title>",
        "BLOCKED — <reason>",
        "report_issue",
        "blocking: true",
        "bridge/t-1234",
        "git identity",
        "no AI attribution",
        "Never push",
        "Don't create other branches",
        "delegate",
        "git rebase --onto develop refs/bridge/base/t-1234",
        "rebased tree",
    ):
        assert needle in p, needle
    assert "Repository instructions" not in p


def test_worker_prompt_includes_instruction_text():
    p = build_worker_prompt(make_task(), "Always use tabs.\n")
    assert "Repository instructions" in p and "Always use tabs." in p
    assert "Repository instructions" not in build_worker_prompt(make_task(), "   \n")


def test_rebase_prompt():
    p = build_rebase_prompt(make_task(), "develop moved")
    assert "develop moved" in p
    assert "git rebase --onto develop refs/bridge/base/t-1234" in p
    assert "uv run pytest -q" in p
