"""The Textual dashboard against a fake BridgeApi (no server, no network)."""

from __future__ import annotations

import asyncio
import io
from collections.abc import Callable
from typing import Any

from rich.console import Console
from textual.widgets import DataTable, Static

from bridge.tui.app import BridgeApp, ConfirmCancel, DetailScreen, MainScreen, harness_label
from bridge.tui.client import NotFound, ServerUnavailable
from bridge.tui.render import STATE_COLOURS

TERMINAL = {"succeeded", "failed", "cancelled", "needs_user"}


def summary(task_id: str, state: str = "running", title: str = "Do a thing", **extra: Any) -> dict[str, Any]:
    d = {
        "id": task_id,
        "state": state,
        "terminal": state in TERMINAL,
        "harness": "cursor",
        "title": title,
        "repo_path": "/abs/repo",
        "repo_name": "repo",
        "target_branch": "main",
        "model": None,
        "created_at": f"2026-12-22T10:00:{int(task_id[-1]):02d}+00:00",
        "updated_at": "2026-12-22T10:01:00+00:00",
        "age_s": 30.0,
        "entries": 1,
        "last_entry": {"file": "CHANGELOG.md", "timestamp": "2026-12-22T10:00:30Z", "title": "Started"},
        "error": None,
        "merged_commit": None,
    }
    d.update(extra)
    return d


class FakeApi:
    base_url = "http://127.0.0.1:7878"

    def __init__(self, tasks: list[dict[str, Any]], *, sse: bool = True) -> None:
        self.tasks = tasks
        self.sse = sse
        self.queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()
        self.details: dict[str, dict[str, Any]] = {}
        self.activity_events: dict[str, list[dict[str, Any]]] = {}
        self.cancelled: list[str] = []
        self.list_calls = 0
        self.activity_calls = 0
        self.list_error: Exception | None = None
        self.closed = False

    async def list_tasks(self, scope: str = "all") -> list[dict[str, Any]]:
        self.list_calls += 1
        if self.list_error:
            raise self.list_error
        return list(self.tasks)

    async def get_task(self, task_id: str) -> dict[str, Any]:
        if task_id not in self.details:
            raise NotFound("not found", 404)
        return self.details[task_id]

    async def activity(self, task_id: str, limit: int = 200) -> dict[str, Any]:
        self.activity_calls += 1
        return {"events": self.activity_events.get(task_id, []), "truncated": False}

    async def cancel(self, task_id: str) -> dict[str, Any]:
        self.cancelled.append(task_id)
        self.tasks = [{**t, "state": "cancelled", "terminal": True} if t["id"] == task_id else t for t in self.tasks]
        return {"task": {"id": task_id, "state": "cancelled"}}

    async def ui_session(self) -> dict[str, Any]:
        return {"code": "abc", "expires_in": 60, "login_url": f"{self.base_url}/ui/login?code=abc"}

    async def events(self, on_status=None):
        if not self.sse:
            if on_status:
                on_status("reconnecting", "connection refused")
            await asyncio.Event().wait()  # never connects
        if on_status:
            on_status("live", None)
        yield "snapshot", {"tasks": list(self.tasks)}
        while True:
            yield await self.queue.get()

    async def aclose(self) -> None:
        self.closed = True


def text_of(renderable: Any) -> str:
    console = Console(width=200, record=True, file=io.StringIO(), color_system=None)
    console.print(renderable)
    return console.export_text()


def content_of(app: BridgeApp, selector: str) -> str:
    """Rendered text of a Static on the current screen ("" while it is still mounting)."""
    found = app.screen.query(selector)
    return text_of(found.first(Static).content) if found else ""


async def wait_for(pilot, cond: Callable[[], bool], timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not cond():
            await pilot.pause(0.02)


def table(app: BridgeApp) -> DataTable:
    return app.screen.query_one("#tasks", DataTable)


def row_ids(app: BridgeApp) -> list[str]:
    return [str(k.value) for k in table(app).rows]


def cell(app: BridgeApp, task_id: str, column: str):
    return table(app).get_cell(task_id, column)


def make_app(api: FakeApi, **kwargs) -> BridgeApp:
    kwargs.setdefault("open_url", lambda url: None)
    return BridgeApp(api, **kwargs)


async def test_rows_render_with_state_badges():
    api = FakeApi([summary("t-1", "running"), summary("t-2", "queued"), summary("t-3", "needs_user")])
    app = make_app(api, show_all=True)
    async with asyncio.timeout(20), app.run_test(size=(180, 40)) as pilot:
        await wait_for(pilot, lambda: len(row_ids(app)) == 3)
        assert row_ids(app) == ["t-3", "t-2", "t-1"]  # newest first
        for task_id, state in (("t-1", "running"), ("t-2", "queued"), ("t-3", "needs_user")):
            badge = cell(app, task_id, "state")
            assert badge.plain.strip() == state.replace("_", " ")
            assert STATE_COLOURS[state] in str(badge.style)
        assert cell(app, "t-1", "title").plain == "Do a thing"
        assert cell(app, "t-1", "harness").plain == "Cursor"
        assert cell(app, "t-1", "repo").plain == "repo"
        assert cell(app, "t-1", "last").plain == "Started"
        assert cell(app, "t-1", "entries").plain == "1"
        assert app.conn_status == "live"
    assert api.closed


async def test_sse_task_event_updates_row():
    api = FakeApi([summary("t-1", "running")])
    app = make_app(api)
    async with asyncio.timeout(20), app.run_test(size=(180, 40)) as pilot:
        await wait_for(pilot, lambda: row_ids(app) == ["t-1"])
        update = summary(
            "t-1",
            "verifying",
            entries=4,
            last_entry={"file": "CHANGELOG.md", "timestamp": "x", "title": "BLOCKED — need login", "blocked": True},
        )
        await api.queue.put(("task", update))
        await wait_for(pilot, lambda: cell(app, "t-1", "state").plain.strip() == "verifying")
        assert cell(app, "t-1", "entries").plain == "4"
        assert "BLOCKED" in cell(app, "t-1", "last").plain
        # a new task arrives via SSE
        await api.queue.put(("task", summary("t-2", "queued")))
        await wait_for(pilot, lambda: row_ids(app) == ["t-2", "t-1"])
        # a task finishing drops out of the Active view
        await api.queue.put(("task", summary("t-1", "succeeded")))
        await wait_for(pilot, lambda: row_ids(app) == ["t-2"])


async def test_active_all_toggle_and_empty_state():
    api = FakeApi([summary("t-1", "succeeded"), summary("t-2", "failed")])
    app = make_app(api)
    async with asyncio.timeout(20), app.run_test(size=(180, 40)) as pilot:
        await wait_for(pilot, lambda: app.loaded)
        await pilot.pause()
        empty = app.screen.query_one("#empty", Static)
        assert row_ids(app) == []
        assert empty.display and not table(app).display
        assert "No active tasks" in text_of(empty.content)
        await pilot.press("a")
        await wait_for(pilot, lambda: row_ids(app) == ["t-2", "t-1"])
        assert table(app).display and not empty.display
        await pilot.press("a")
        await wait_for(pilot, lambda: row_ids(app) == [])


async def test_enter_opens_detail_with_entries_and_user_action():
    task = summary("t-1", "needs_user", error={"kind": "harness_auth", "message": "Cursor CLI is not logged in"})
    api = FakeApi([task])
    api.details["t-1"] = {
        "task": {
            "id": "t-1",
            "state": "needs_user",
            "spec": {
                "harness": "cursor",
                "description": "Do a thing\nin detail",
                "success_criteria": ["tests pass"],
                "verification": ["uv run pytest -q"],
                "repo_path": "/abs/repo",
                "base_branch": None,
                "target_branch": "main",
                "model": "gpt-x",
            },
            "error": {
                "kind": "harness_auth",
                "source": "preflight",
                "message": "Cursor CLI is not logged in",
                "user_action": "Run `agent login` in a terminal",
            },
            "verification_report": [
                {"command": "uv run pytest -q", "exit_code": 1, "output": "1 failed", "duration_s": 2.0}
            ],
            "warnings": [],
            "worktree_path": "/wt/t-1",
            "branch": "bridge/t-1",
            "merged_commit": None,
        },
        "summary": task,
        "entries": [
            {"file": "DECISIONS.md", "timestamp": "2026-12-22T10:00:10Z", "title": "Use X", "body": "Because Y."},
            {
                "file": "CHANGELOG.md",
                "timestamp": "2026-12-22T10:00:20Z",
                "title": "BLOCKED — not logged in",
                "body": "Need a login.",
                "blocked": True,
            },
        ],
        "needs_user_sentence": "Task t-1 needs the user: Cursor CLI is not logged in.",
    }
    api.activity_events["t-1"] = [{"kind": "tool_started", "summary": "Shell ls"}]
    app = make_app(api)
    async with asyncio.timeout(20), app.run_test(size=(180, 50)) as pilot:
        await wait_for(pilot, lambda: row_ids(app) == [])  # needs_user is terminal
        await pilot.press("a")
        await wait_for(pilot, lambda: row_ids(app) == ["t-1"])
        table(app).focus()
        await pilot.press("enter")
        await wait_for(pilot, lambda: isinstance(app.screen, DetailScreen) and app.screen.detail is not None)
        screen = app.screen
        await pilot.pause()
        callout = text_of(screen.query_one("#d-callout", Static).content)
        assert "Needs you" in callout
        assert "Run `agent login` in a terminal" in callout
        assert "Task t-1 needs the user" in callout
        entries = text_of(screen.query_one("#d-entries", Static).content)
        assert "BLOCKED" in entries and "Use X" in entries and "Because Y." in entries and "Need a login." in entries
        spec = text_of(screen.query_one("#d-spec", Static).content)
        assert "tests pass" in spec and "gpt-x" in spec and "where you left off" in spec
        verify = text_of(screen.query_one("#d-verify", Static).content)
        assert "✗" in verify and "1 failed" in verify
        assert "bridge/t-1" in text_of(screen.query_one("#d-git", Static).content)
        await wait_for(pilot, lambda: "Shell ls" in text_of(screen.query_one("#activity", Static).content))
        await pilot.press("escape")
        await wait_for(pilot, lambda: isinstance(app.screen, MainScreen))


async def test_detail_activity_refreshes_while_running():
    api = FakeApi([summary("t-1", "running")])
    task = {"id": "t-1", "state": "running", "spec": {}}
    api.details["t-1"] = {"task": task, "summary": summary("t-1"), "entries": []}
    app = make_app(api, activity_interval=0.05)
    async with asyncio.timeout(20), app.run_test(size=(180, 40)) as pilot:
        await wait_for(pilot, lambda: row_ids(app) == ["t-1"])
        app.push_screen(DetailScreen("t-1"))
        await wait_for(pilot, lambda: isinstance(app.screen, DetailScreen) and app.screen.detail is not None)
        api.activity_events["t-1"] = [{"kind": "text", "summary": "Working on it"}]
        await wait_for(pilot, lambda: "Working on it" in content_of(app, "#activity"))
        assert api.activity_calls >= 2


async def test_detail_for_missing_task_says_not_found():
    api = FakeApi([])
    app = make_app(api)
    async with asyncio.timeout(20), app.run_test(size=(180, 40)) as pilot:
        app.push_screen(DetailScreen("t-9"))
        await wait_for(pilot, lambda: "not found" in content_of(app, "#d-head"))


async def test_cancel_asks_for_confirmation_then_calls_client():
    api = FakeApi([summary("t-1", "running")])
    app = make_app(api)
    async with asyncio.timeout(20), app.run_test(size=(180, 40)) as pilot:
        await wait_for(pilot, lambda: row_ids(app) == ["t-1"])
        await pilot.press("c")
        await wait_for(pilot, lambda: isinstance(app.screen, ConfirmCancel))
        await pilot.press("n")
        await wait_for(pilot, lambda: isinstance(app.screen, MainScreen))
        assert api.cancelled == []
        await pilot.press("c")
        await wait_for(pilot, lambda: isinstance(app.screen, ConfirmCancel))
        await pilot.press("y")
        await wait_for(pilot, lambda: api.cancelled == ["t-1"])
        await wait_for(pilot, lambda: isinstance(app.screen, MainScreen) and row_ids(app) == [])


async def test_cancel_is_refused_for_terminal_tasks():
    api = FakeApi([summary("t-1", "succeeded")])
    app = make_app(api, show_all=True)
    async with asyncio.timeout(20), app.run_test(size=(180, 40)) as pilot:
        await wait_for(pilot, lambda: row_ids(app) == ["t-1"])
        await pilot.press("c")
        await pilot.pause(0.1)
        assert isinstance(app.screen, MainScreen)
        assert api.cancelled == []


async def test_open_web_uses_one_time_login_url_with_task_fragment():
    opened: list[str] = []
    api = FakeApi([summary("t-1", "running")])
    app = make_app(api, open_url=opened.append)
    async with asyncio.timeout(20), app.run_test(size=(180, 40)) as pilot:
        await wait_for(pilot, lambda: row_ids(app) == ["t-1"])
        await pilot.press("o")
        await wait_for(pilot, lambda: bool(opened))
    assert opened == ["http://127.0.0.1:7878/ui/login?code=abc#/tasks/t-1"]


async def test_open_web_refuses_non_loopback_login_url():
    opened: list[str] = []
    api = FakeApi([summary("t-1", "running")])

    async def evil_session():
        return {"login_url": "https://evil.example/ui/login?code=abc"}

    api.ui_session = evil_session  # type: ignore[method-assign]
    app = make_app(api, open_url=opened.append)
    async with asyncio.timeout(20), app.run_test(size=(180, 40)) as pilot:
        await wait_for(pilot, lambda: row_ids(app) == ["t-1"])
        await pilot.press("o")
        await pilot.pause(0.2)
    assert opened == []


async def test_markup_and_ansi_in_task_text_are_shown_literally():
    nasty = "[bold red]x[/] \x1b[31mred\x1b[0m [link=file:///etc/passwd]y"
    task = summary(
        "t-1",
        "running",
        title=nasty,
        repo_name="[/]",
        last_entry={"file": "CHANGELOG.md", "timestamp": "x", "title": nasty, "blocked": False},
    )
    api = FakeApi([task])
    api.details["t-1"] = {
        "task": {
            "id": "t-1",
            "state": "running",
            "spec": {"description": nasty, "success_criteria": [nasty], "verification": ["[/b]"]},
            "error": {"kind": "[x]", "message": nasty, "user_action": "[blink]" + nasty},
            "warnings": [nasty],
        },
        "summary": task,
        "entries": [
            {"file": "[CHANGELOG.md]", "timestamp": "[t]", "title": nasty, "body": nasty + "\x07\x1b]0;pwn\x07"}
        ],
        "needs_user_sentence": None,
    }
    api.activity_events["t-1"] = [{"kind": "[text]", "summary": nasty}]
    expected = "[bold red]x[/] red [link=file:///etc/passwd]y"
    app = make_app(api)
    async with asyncio.timeout(20), app.run_test(size=(220, 60)) as pilot:
        await wait_for(pilot, lambda: row_ids(app) == ["t-1"])
        title = cell(app, "t-1", "title")
        assert title.plain == expected
        assert all("red" not in str(span.style) for span in title.spans)
        assert cell(app, "t-1", "last").plain == expected
        assert cell(app, "t-1", "repo").plain == "[/]"
        await pilot.press("enter")
        await wait_for(pilot, lambda: isinstance(app.screen, DetailScreen) and app.screen.detail is not None)
        screen = app.screen
        await wait_for(pilot, lambda: expected in text_of(screen.query_one("#activity", Static).content))
        for widget_id in ("#d-head", "#d-callout", "#d-spec", "#d-entries"):
            rendered = text_of(screen.query_one(widget_id, Static).content)
            assert expected in rendered, widget_id
            assert "\x1b" not in rendered and "\x07" not in rendered
        await pilot.pause(0.1)  # a real paint pass must not raise MarkupError
        assert app.is_running


async def test_polling_fallback_when_sse_fails():
    api = FakeApi([summary("t-1", "running")], sse=False)
    app = make_app(api, poll_interval=0.05)
    async with asyncio.timeout(20), app.run_test(size=(180, 40)) as pilot:
        await wait_for(pilot, lambda: row_ids(app) == ["t-1"])
        assert app.conn_status == "polling"
        assert "reconnecting" in app.status_text().plain
        api.tasks = [summary("t-2", "queued"), summary("t-1", "verifying")]
        await wait_for(pilot, lambda: row_ids(app) == ["t-2", "t-1"])
        await wait_for(pilot, lambda: cell(app, "t-1", "state").plain.strip() == "verifying")
        calls = api.list_calls
        await wait_for(pilot, lambda: api.list_calls >= calls + 2)
        # the server goes away
        api.list_error = ServerUnavailable("down")
        await wait_for(pilot, lambda: app.conn_status == "down")
        assert "bridge doctor" in app.status_text().plain


async def test_no_polling_while_sse_is_live():
    api = FakeApi([summary("t-1", "running")])
    app = make_app(api, poll_interval=0.05)
    async with asyncio.timeout(20), app.run_test(size=(180, 40)) as pilot:
        await wait_for(pilot, lambda: app.conn_status == "live" and row_ids(app) == ["t-1"])
        calls = api.list_calls
        await pilot.pause(0.3)
        assert api.list_calls == calls


async def test_server_down_empty_state_suggests_doctor():
    api = FakeApi([], sse=False)
    api.list_error = ServerUnavailable("down")
    app = make_app(api, poll_interval=0.05)
    async with asyncio.timeout(20), app.run_test(size=(180, 40)) as pilot:
        await wait_for(pilot, lambda: app.conn_status == "down")
        await pilot.pause()
        assert "bridge doctor" in text_of(app.screen.query_one("#empty", Static).content)


async def test_run_entry_point_builds_app(monkeypatch):
    import bridge.tui as tui
    from bridge.tui import app as app_module

    seen: dict[str, Any] = {}

    def fake_run(self):
        seen["base_url"] = self.api.base_url
        seen["show_all"] = self.show_all
        return None

    monkeypatch.setattr(app_module.BridgeApp, "run", fake_run)
    assert tui.run(base_url="http://127.0.0.1:7878/", token="tok", show_all=True) == 0
    assert seen == {"base_url": "http://127.0.0.1:7878", "show_all": True}


def test_harness_labels():
    assert [harness_label(h) for h in ("claude-code", "cursor", "pi")] == ["Claude Code", "Cursor", "Pi"]
    assert harness_label("future-cli") == "future-cli"
    assert harness_label(None) == ""
