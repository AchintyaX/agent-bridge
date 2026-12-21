"""The prompt Bridge gives a worker: task spec + worker contract + git instructions."""

from __future__ import annotations

from bridge.models import Task


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {i.strip()}" for i in items if i.strip()) or "- (none given)"


def _branch(task: Task) -> str:
    return task.branch or f"bridge/{task.id}"


def _base_ref(task: Task) -> str:
    return task.base_ref or f"refs/bridge/base/{task.id}"


def _rebase_cmd(task: Task) -> str:
    return f"git rebase --onto {task.spec.target_branch} {_base_ref(task)}"


def build_worker_prompt(task: Task, instruction_text: str = "") -> str:
    """Includes: description, success criteria, verification commands, docs_path, the worker
    contract (AGENTS.md "Worker contract": DECISIONS.md/CHANGELOG.md format, BLOCKED entry, commit
    on the current branch with no AI attribution, never push, don't create branches, don't
    delegate), the rebase command `git rebase --onto <target> refs/bridge/base/<id>`, and the
    source repo's uncommitted instruction files (instruction_text) when given."""
    spec = task.spec
    docs = task.docs_path
    branch = _branch(task)
    verification = "\n".join(f"    {c.strip()}" for c in spec.verification if c.strip())
    parts = [
        (
            f"You are a headless worker started by Bridge for task {task.id}. "
            "Nobody will answer questions while you work: do the task end to end, then stop."
        ),
        "## Task\n\n" + spec.description.strip(),
        "## Success criteria\n\n" + _bullets(spec.success_criteria),
        "## Verification\n\nRun these commands from the worktree root; all must exit 0:\n\n" + verification,
        (
            "## Rules\n\n"
            f"1. Write only inside your worktree (the current directory) and the docs folder `{docs}`.\n"
            f"2. Commit your work on the current branch `{branch}` with the repo's own git identity. "
            "Add no AI attribution lines (no Co-authored-by or Generated-with trailers). "
            "Never push. Don't create other branches. Don't delegate this task to another agent or harness.\n"
            f"3. In `{docs}`, append to `DECISIONS.md` (one entry per key decision: what you chose, the "
            "alternatives, and why) and `CHANGELOG.md` (one entry per meaningful change or milestone, oldest "
            "first). Never rewrite earlier entries. Start every entry with a heading in exactly this form:\n\n"
            "    ## <ISO-8601 timestamp> — <short title>\n\n"
            "   for example `## 2026-01-31T14:05:00Z — Added input validation`.\n"
            "4. If you are blocked by something only the user can fix (a login, missing access, a "
            "contradiction in the spec): call the Bridge MCP tool `report_issue` with `blocking: true`, a "
            "short `message` and the exact `user_action`; also append a `CHANGELOG.md` entry titled "
            "`BLOCKED — <reason>`; then stop. For problems that aren't blocking, call `report_issue` with "
            "`blocking: false` and carry on. Don't guess at requirements outside the spec."
        ),
        (
            "## Before you stop\n\n"
            f"1. Rebase your own commits onto the target branch, leaving the starting snapshot out:\n\n"
            f"    {_rebase_cmd(task)}\n\n"
            "   Resolve any conflicts yourself.\n"
            "2. Run the verification commands above on the rebased tree.\n"
            "3. Append a final `CHANGELOG.md` entry with the verification results, saying plainly whether each "
            "success criterion is met. Bridge will verify again on its own."
        ),
    ]
    if instruction_text.strip():
        parts.append(
            "## Repository instructions (uncommitted CLAUDE.md / AGENTS.md from the source repo)\n\n"
            "These files are not in your worktree. Follow them, but don't copy them into the worktree "
            "or commit them.\n\n" + instruction_text.strip()
        )
    return "\n\n".join(parts) + "\n"


def build_rebase_prompt(task: Task, reason: str) -> str:
    """Prompt for resuming the worker once to rebase again (M11/M12 retry)."""
    spec = task.spec
    verification = "\n".join(f"    {c.strip()}" for c in spec.verification if c.strip())
    return (
        f"Bridge could not merge task {task.id}: {reason.strip() or 'the branch is not rebased onto the target'}\n\n"
        f"Rebase your commits on `{_branch(task)}` onto `{spec.target_branch}` again, leaving the starting "
        "snapshot out:\n\n"
        f"    {_rebase_cmd(task)}\n\n"
        "Resolve any conflicts yourself and commit on the current branch (no AI attribution lines, never "
        "push, no new branches). Then run the verification commands on the rebased tree:\n\n"
        f"{verification}\n\n"
        f"Append a `CHANGELOG.md` entry in `{task.docs_path}` with the result, then stop. If only the user "
        "can resolve this, call `report_issue` with `blocking: true` and write a `BLOCKED — <reason>` "
        "entry instead.\n"
    )
