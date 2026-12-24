"""The Textual app: a task list, a task detail screen and a cancel confirmation.

A thin client: every piece of data comes from the dashboard API through `BridgeApi`. Task text is
untrusted and only ever reaches the screen through `render.plain()` / `rich.text.Text`.
"""

from __future__ import annotations

import asyncio
import time
import webbrowser
from collections.abc import Callable
from functools import partial
from typing import Any
from urllib.parse import urlsplit

from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.reactive import reactive
from textual.screen import ModalScreen, Screen
from textual.theme import Theme
from textual.widgets import Button, DataTable, Footer, Static

from .client import BridgeApi, NotFound, ServerUnavailable, Unauthorized
from .render import (
    blocked_badge,
    clean_line,
    format_age,
    format_time,
    is_terminal,
    parse_time,
    plain,
    state_badge,
)

BRIDGE_THEME = Theme(
    name="bridge",
    primary="#ffffff",
    secondary="#a3a3a3",
    accent="#ffffff",
    foreground="#e5e5e5",
    background="#000000",
    surface="#0a0a0a",
    panel="#1a1a1a",
    warning="#e5e5e5",
    error="#e5e5e5",
    success="#e5e5e5",
    dark=True,
)

COLUMNS: list[tuple[str, str, int | None]] = [
    ("state", "State", 12),
    ("id", "ID", 11),
    ("harness", "Harness", 11),
    ("title", "Title", None),
    ("repo", "Repo", 16),
    ("age", "Age", 7),
    ("last", "Last entry", 34),
    ("entries", "#", 3),
]
LOADING, EMPTY_ACTIVE, EMPTY_ALL = (
    "Loading tasks…",
    "No active tasks. Press a to show all tasks.",
    "No tasks yet. Hand one off from Claude Code, Cursor, Pi or Codex and it shows up here.",
)


def _labelled(rows: list[tuple[str, RenderableType]]) -> Table:
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="dim", no_wrap=True)
    grid.add_column(ratio=1)
    for label, value in rows:
        grid.add_row(Text(label), value)
    return grid


def _section(title: str) -> Text:
    return Text(title.upper(), style="bold underline")


def _bullets(items: Any) -> RenderableType:
    if not items:
        return Text("—", style="dim")
    if isinstance(items, str):
        items = [items]
    out = Text()
    for i, item in enumerate(items):
        if i:
            out.append("\n")
        out.append("• ")
        out.append_text(plain(item))
    return out


# Activity kinds that stand out: a failed tool call, and notices (provider retries, the Pi guard).
_ACTIVITY_STYLES = {"tool_completed": "red", "notice": "yellow"}
_HARNESS_LABELS = {"claude-code": "Claude Code", "cursor": "Cursor", "pi": "Pi", "codex": "Codex"}


def harness_label(harness: Any) -> str:
    """Display name of a harness id ("claude-code" -> "Claude Code"); an unknown id is shown as sent."""
    if harness is None:
        return ""
    return _HARNESS_LABELS.get(harness, str(harness)) if isinstance(harness, str) else str(harness)


class TopBar(Static):
    """🌉 agent-bridge · server URL · connection status (shared by both screens)."""

    def on_mount(self) -> None:
        self._redraw()  # later redraws come from BridgeApp._refresh_main

    def _redraw(self) -> None:
        app = self.app
        if not isinstance(app, BridgeApp):
            return
        line = Text()
        line.append("🌉 agent-bridge", style="bold")
        line.append("  ")
        line.append(clean_line(app.api.base_url), style="dim")
        line.append("   ")
        line.append_text(app.status_text())
        if isinstance(app.screen, MainScreen):
            line.append("   ")
            line.append(" Active ", style="dim" if app.show_all else "bold reverse")
            line.append(" All ", style="bold reverse" if app.show_all else "dim")
        self.update(line)


class TaskTable(DataTable):
    BINDINGS = [Binding("enter", "select_cursor", "Open", show=True)]


class MainScreen(Screen):
    BINDINGS = [
        Binding("c", "cancel", "Cancel task"),
        Binding("a", "toggle_scope", "Active/All"),
        Binding("r", "refresh", "Refresh"),
        Binding("o", "open_web", "Open in browser"),
        Binding("q", "app.quit", "Quit"),
    ]

    def compose(self) -> ComposeResult:
        yield TopBar(id="topbar")
        table = TaskTable(id="tasks", cursor_type="row", zebra_stripes=False)
        for key, label, width in COLUMNS:
            table.add_column(label, key=key, width=width)
        yield table
        yield Static(Text(LOADING), id="empty")
        yield Footer()

    def on_mount(self) -> None:
        self.render_tasks()

    @property
    def table(self) -> DataTable:
        return self.query_one("#tasks", DataTable)

    def selected_id(self) -> str | None:
        table = self.table
        if table.row_count == 0:
            return None
        try:
            return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        except Exception:
            return None

    def render_tasks(self) -> None:
        """Bring the table in line with app.tasks; update in place when the row order is unchanged."""
        app = self.app
        assert isinstance(app, BridgeApp)
        table = self.table
        visible = app.visible_tasks()
        wanted = [t["id"] for t in visible]
        current = [str(k.value) for k in table.rows]
        if wanted == current:
            for t in visible:
                for key, value in zip(table.columns, app.row_cells(t), strict=True):
                    table.update_cell(t["id"], key, value)
        else:
            keep = self.selected_id()
            table.clear()
            for t in visible:
                table.add_row(*app.row_cells(t), key=t["id"])
            if keep in wanted:
                table.move_cursor(row=wanted.index(keep), animate=False)
        empty = self.query_one("#empty", Static)
        if visible:
            table.display, empty.display = True, False
        else:
            table.display, empty.display = False, True
            empty.update(Text(app.empty_text()))

    def tick_ages(self) -> None:
        app = self.app
        assert isinstance(app, BridgeApp)
        for row_key in list(self.table.rows):
            t = app.tasks.get(str(row_key.value))
            if t is not None:
                self.table.update_cell(row_key, "age", Text(format_age(app.age_of(t))))

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "cancel":  # shown dimmed for finished tasks
            app = self.app
            task_id = self.selected_id()
            return bool(task_id and isinstance(app, BridgeApp) and not is_terminal(app.tasks.get(task_id, {}))) or None
        return True

    @on(DataTable.RowHighlighted, "#tasks")
    def _highlighted(self) -> None:
        self.refresh_bindings()

    @on(DataTable.RowSelected, "#tasks")
    def _open_row(self, event: DataTable.RowSelected) -> None:
        if event.row_key.value is not None:
            self.app.push_screen(DetailScreen(str(event.row_key.value)))

    def action_cancel(self) -> None:
        if task_id := self.selected_id():
            self.app.request_cancel(task_id)  # type: ignore[attr-defined]

    def action_toggle_scope(self) -> None:
        self.app.toggle_scope()  # type: ignore[attr-defined]

    def action_refresh(self) -> None:
        self.app.refresh_tasks()  # type: ignore[attr-defined]

    def action_open_web(self) -> None:
        self.app.open_web(self.selected_id())  # type: ignore[attr-defined]


class DetailScreen(Screen):
    BINDINGS = [
        Binding("escape", "app.pop_screen", "Back"),
        Binding("c", "cancel", "Cancel task"),
        Binding("r", "refresh", "Refresh"),
        Binding("o", "open_web", "Open in browser"),
        Binding("q", "app.quit", "Quit"),
    ]

    def __init__(self, task_id: str) -> None:
        super().__init__()
        self.task_id = task_id
        self.detail: dict[str, Any] | None = None
        self.activity_events: list[dict[str, Any]] = []
        self._timer = None

    def compose(self) -> ComposeResult:
        yield TopBar(id="topbar")
        with Horizontal(id="detail-body"):
            with VerticalScroll(id="detail-main"):
                yield Static(id="d-head")
                yield Static(id="d-callout")
                yield Static(id="d-spec")
                yield Static(id="d-entries")
                yield Static(id="d-verify")
                yield Static(id="d-git")
            with Vertical(id="activity-pane"):
                yield Static(Text("ACTIVITY", style="bold underline"), id="activity-title")
                with VerticalScroll(id="activity-scroll"):
                    yield Static(Text("Loading…", style="dim"), id="activity")
        yield Footer()

    def on_mount(self) -> None:
        self._render_head()
        self.query_one("#d-callout").display = False
        self.reload()
        app = self.app
        assert isinstance(app, BridgeApp)
        self._timer = self.set_interval(app.activity_interval, self._tick)

    @property
    def summary(self) -> dict[str, Any]:
        app = self.app
        assert isinstance(app, BridgeApp)
        if self.detail and isinstance(self.detail.get("summary"), dict):
            return {**self.detail["summary"], **app.tasks.get(self.task_id, {})}
        return app.tasks.get(self.task_id, {"id": self.task_id})

    def is_terminal(self) -> bool:
        s = self.summary
        return "state" in s and is_terminal(s)

    def _tick(self) -> None:
        if not self.is_terminal():
            self.reload()

    def reload(self) -> None:
        self.run_worker(self._load, group="detail-load", exclusive=True, exit_on_error=False)

    async def _load(self) -> None:
        app = self.app
        assert isinstance(app, BridgeApp)
        detail_res, activity_res = await asyncio.gather(
            app.api.get_task(self.task_id), app.api.activity(self.task_id, 200), return_exceptions=True
        )
        if isinstance(detail_res, NotFound):
            self.query_one("#d-head", Static).update(Text(f"Task {self.task_id} was not found.", style="bold"))
            return
        if isinstance(detail_res, dict):
            self.detail = detail_res
            self._render_detail()
            self.refresh_bindings()
        elif isinstance(detail_res, Exception):
            app.note_api_error(detail_res)
        if isinstance(activity_res, dict):
            events = activity_res.get("events")
            self.activity_events = [e for e in events if isinstance(e, dict)] if isinstance(events, list) else []
            self._render_activity(bool(activity_res.get("truncated")))
        elif isinstance(activity_res, NotFound):
            self.query_one("#activity", Static).update(Text("No activity log yet.", style="dim"))

    # -- rendering ---------------------------------------------------------------------------

    def _render_head(self) -> None:
        s = self.summary
        app = self.app
        assert isinstance(app, BridgeApp)
        head = Text()
        head.append_text(state_badge(s.get("state", "…")))
        head.append("  ")
        head.append(clean_line(s.get("id", self.task_id)), style="bold")
        for value in (harness_label(s.get("harness")), s.get("repo_name")):
            if value:
                head.append("  ·  ", style="dim")
                head.append(clean_line(value, 40))
        if s.get("age_s") is not None or s.get("created_at"):
            head.append("  ·  ", style="dim")
            head.append(f"{format_age(app.age_of(s))} old")
        title = plain(s.get("title") or "", "bold", one_line=True, max_len=200)
        self.query_one("#d-head", Static).update(Group(head, title))

    def _render_detail(self) -> None:
        assert self.detail is not None
        task = self.detail.get("task") if isinstance(self.detail.get("task"), dict) else {}
        spec = task.get("spec") if isinstance(task.get("spec"), dict) else {}
        self._render_head()
        self._render_callout(task)

        self.query_one("#d-spec", Static).update(
            Group(
                _section("Spec"),
                _labelled(
                    [
                        ("Description", plain(spec.get("description", ""))),
                        ("Success criteria", _bullets(spec.get("success_criteria"))),
                        ("Verification", _bullets(spec.get("verification"))),
                        ("Repo", plain(spec.get("repo_path", ""), one_line=True)),
                        ("Base branch", plain(spec.get("base_branch") or "where you left off", one_line=True)),
                        ("Target branch", plain(spec.get("target_branch") or "main", one_line=True)),
                        ("Model", plain(spec.get("model") or "CLI default", one_line=True)),
                        ("Docs", plain(task.get("docs_path") or spec.get("docs_path") or "—", one_line=True)),
                    ]
                ),
            )
        )
        self.query_one("#d-entries", Static).update(self._entries_renderable())
        self.query_one("#d-verify", Static).update(self._verification_renderable(task))
        merged = task.get("merged_commit")
        self.query_one("#d-git", Static).update(
            Group(
                _section("Git"),
                _labelled(
                    [
                        ("Worktree", plain(task.get("worktree_path") or "—", one_line=True)),
                        ("Branch", plain(task.get("branch") or "—", one_line=True)),
                        ("Base commit", plain((task.get("base_commit") or "—")[:12], one_line=True)),
                        ("Merged commit", plain(merged or "not merged", "bold" if merged else "dim", one_line=True)),
                    ]
                ),
            )
        )

    def _render_callout(self, task: dict[str, Any]) -> None:
        callout = self.query_one("#d-callout", Static)
        error = task.get("error") if isinstance(task.get("error"), dict) else None
        sentence = self.detail.get("needs_user_sentence") if self.detail else None
        warnings = task.get("warnings") if isinstance(task.get("warnings"), list) else []
        state = str(task.get("state") or self.summary.get("state") or "")
        if not error and not sentence and not warnings:
            callout.display = False
            return
        parts: list[RenderableType] = []
        if sentence:
            parts.append(plain(sentence))
        if error:
            if error.get("user_action"):
                action = Text("What to do: ", style="bold")
                action.append_text(plain(error["user_action"], "bold reverse"))
                parts.append(action)
            parts.append(plain(error.get("message") or "", "bold" if not sentence else ""))
            meta = Text(style="dim")
            meta.append(f"kind: {clean_line(error.get('kind'), 40)}")
            if error.get("source"):
                meta.append(f"  ·  source: {clean_line(error.get('source'), 20)}")
            parts.append(meta)
            if error.get("detail"):
                parts.append(plain(clean_line(error["detail"], 600), "dim"))
        for w in warnings:
            parts.append(Text("warning: ", style="bold").append_text(plain(w, one_line=True, max_len=400)))
        title = "Needs you" if state == "needs_user" else ("Error" if error else "Warnings")
        callout.update(Panel(Group(*parts), title=Text(title, style="bold"), title_align="left", border_style="bold"))
        callout.display = True

    def _entries_renderable(self) -> RenderableType:
        assert self.detail is not None
        entries = self.detail.get("entries") if isinstance(self.detail.get("entries"), list) else []
        parts: list[RenderableType] = [_section(f"Progress ({len(entries)} entries)")]
        if not entries:
            parts.append(Text("No DECISIONS.md / CHANGELOG.md entries yet.", style="dim"))
        for e in entries:
            if not isinstance(e, dict):
                continue
            line = Text()
            if e.get("blocked"):
                line.append_text(blocked_badge())
                line.append(" ")
            line.append(format_time(e.get("timestamp")), style="dim")
            line.append("  ")
            line.append(clean_line(e.get("file", ""), 20).removesuffix(".md"), style="reverse")
            line.append("  ")
            line.append_text(plain(e.get("title", ""), "bold", one_line=True, max_len=200))
            parts.append(line)
            body = plain(str(e.get("body") or "").strip()[:4000])
            if body.plain:
                body.pad_left(4)
                parts.append(body)
            parts.append(Text(""))
        return Group(*parts)

    def _verification_renderable(self, task: dict[str, Any]) -> RenderableType:
        report = task.get("verification_report") if isinstance(task.get("verification_report"), list) else []
        parts: list[RenderableType] = [_section("Verification")]
        if not report:
            parts.append(Text("Not run yet.", style="dim"))
        for r in report:
            if not isinstance(r, dict):
                continue
            ok = r.get("exit_code") == 0 and not r.get("timed_out")
            line = Text("✓ " if ok else "✗ ", style="bold")
            line.append_text(plain(r.get("command", ""), "bold", one_line=True, max_len=300))
            meta = []
            if r.get("timed_out"):
                meta.append("timed out")
            else:
                meta.append(f"exit {clean_line(r.get('exit_code'), 6)}")
            if isinstance(r.get("duration_s"), int | float):
                meta.append(f"{r['duration_s']:.1f}s")
            line.append("  " + " · ".join(meta), style="dim")
            parts.append(line)
            output = str(r.get("output") or "").rstrip()
            if output and not ok:
                tail = plain("\n".join(output.splitlines()[-20:]), "dim")
                tail.pad_left(4)
                parts.append(tail)
        return Group(*parts)

    def _render_activity(self, truncated: bool) -> None:
        scroll = self.query_one("#activity-scroll", VerticalScroll)
        at_end = scroll.scroll_y >= scroll.max_scroll_y - 1
        out = Text()
        if truncated:
            out.append("(older events not shown)\n", style="dim")
        if not self.activity_events:
            out.append("No activity yet.", style="dim")
        for e in self.activity_events:
            raw_kind = e.get("kind", "")
            # Only failed tools are listed as completed (successes fold into their start line).
            kind = "tool failed" if raw_kind == "tool_completed" else clean_line(raw_kind, 14)
            style = _ACTIVITY_STYLES.get(raw_kind, "")
            out.append(f"{kind:<14} ", style=style or "dim")
            summary = plain(e.get("summary", ""), one_line=True, max_len=300)
            if style:
                summary.stylize(style)
            out.append_text(summary)
            out.append("\n")
        self.query_one("#activity", Static).update(out)
        if at_end:
            self.call_after_refresh(scroll.scroll_end, animate=False)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "cancel":
            return None if self.is_terminal() else True
        return True

    def on_summary_changed(self) -> None:
        self.refresh_bindings()
        self._render_head()
        self.reload()

    def action_cancel(self) -> None:
        self.app.request_cancel(self.task_id)  # type: ignore[attr-defined]

    def action_refresh(self) -> None:
        self.reload()

    def action_open_web(self) -> None:
        self.app.open_web(self.task_id)  # type: ignore[attr-defined]


class ConfirmCancel(ModalScreen[bool]):
    BINDINGS = [
        Binding("y", "confirm", "Yes, cancel"),
        Binding("n,escape", "dismiss_no", "No"),
    ]

    def __init__(self, task_id: str, title: str) -> None:
        super().__init__()
        self.task_id = task_id
        self.task_title = title

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm"):
            question = Text("Cancel task ", style="bold")
            question.append(clean_line(self.task_id, 40))
            question.append("?")
            yield Static(question)
            yield Static(plain(self.task_title, "dim", one_line=True, max_len=120), id="confirm-title")
            yield Static(Text("The worker is stopped; its branch and docs are kept.", style="dim"))
            with Horizontal(id="confirm-buttons"):
                yield Button("Cancel task (y)", id="yes")
                yield Button("Keep running (n)", id="no")

    def on_mount(self) -> None:
        self.query_one("#no", Button).focus()

    @on(Button.Pressed, "#yes")
    def action_confirm(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#no")
    def action_dismiss_no(self) -> None:
        self.dismiss(False)


class BridgeApp(App[int]):
    CSS_PATH = "app.tcss"
    TITLE = "agent-bridge"
    ENABLE_COMMAND_PALETTE = False

    conn_status: reactive[str] = reactive("connecting")
    show_all: reactive[bool] = reactive(False)

    def __init__(
        self,
        api: BridgeApi,
        *,
        show_all: bool = False,
        open_url: Callable[[str], Any] = webbrowser.open,
        poll_interval: float = 2.0,
        activity_interval: float = 2.0,
        age_interval: float = 1.0,
    ) -> None:
        super().__init__()
        self.api = api
        self.open_url = open_url
        self.poll_interval = poll_interval
        self.activity_interval = activity_interval
        self.age_interval = age_interval
        self.tasks: dict[str, dict[str, Any]] = {}
        self._received: dict[str, float] = {}
        self.loaded = False
        self.sse_status = "connecting"
        self.sse_detail: str | None = None
        self.poll_status: str | None = None  # None | "ok" | "down" | "unauthorized"
        self.set_reactive(BridgeApp.show_all, show_all)

    # -- lifecycle ----------------------------------------------------------------------------

    def on_mount(self) -> None:
        self.register_theme(BRIDGE_THEME)
        self.theme = "bridge"
        self.push_screen(MainScreen())
        self.run_worker(self._sse_loop, group="sse", exit_on_error=False)
        self.set_interval(self.poll_interval, self._poll_tick)
        self.set_interval(self.age_interval, self._tick_ages)
        self.refresh_tasks()

    async def on_unmount(self) -> None:
        try:
            await self.api.aclose()
        except Exception:
            pass

    # -- data ---------------------------------------------------------------------------------

    async def _sse_loop(self) -> None:
        try:
            async for event, data in self.api.events(on_status=self._on_stream_status):
                if event == "snapshot":
                    tasks = data.get("tasks")
                    if isinstance(tasks, list):
                        self.apply_snapshot(tasks)
                elif event == "task":
                    self.apply_task(data)
        except Exception as exc:  # a broken stream must never take the dashboard down
            self._on_stream_status("reconnecting", type(exc).__name__)
        else:
            self._on_stream_status("reconnecting", "event stream ended")

    def _on_stream_status(self, status: str, detail: str | None = None) -> None:
        self.sse_status = status
        self.sse_detail = detail
        if status != "live":
            self.refresh_tasks()  # find out at once whether the server is still there
        self._update_conn()

    def _update_conn(self) -> None:
        if self.sse_status == "live":
            status = "live"
        elif "unauthorized" in (self.sse_status, self.poll_status):
            status = "unauthorized"
        elif self.poll_status == "down":
            status = "down"
        elif self.poll_status == "ok":
            status = "polling"
        else:
            status = "connecting"
        self.conn_status = status

    def watch_conn_status(self, _old: str, _new: str) -> None:
        self._refresh_main()

    def status_text(self) -> Text:
        status = self.conn_status
        if status == "live":
            return Text("● live", style="bold")
        if status == "polling":
            return Text(f"◌ reconnecting (polling every {self.poll_interval:g}s)")
        if status == "down":
            return Text("✕ server down: run `bridge doctor`", style="bold reverse")
        if status == "unauthorized":
            return Text("✕ unauthorized: token mismatch, run `bridge doctor`", style="bold reverse")
        return Text("◌ connecting…", style="dim")

    def _poll_tick(self) -> None:
        if self.sse_status != "live":
            self.refresh_tasks()

    def refresh_tasks(self) -> None:
        self.run_worker(self._fetch_tasks, group="poll", exclusive=True, exit_on_error=False)

    async def _fetch_tasks(self) -> None:
        try:
            tasks = await self.api.list_tasks("all")
        except Unauthorized:
            self.poll_status = "unauthorized"
        except (ServerUnavailable, OSError):
            self.poll_status = "down"
        except Exception:
            self.poll_status = "down"
        else:
            self.poll_status = "ok"
            self.apply_snapshot(tasks)
        self._update_conn()

    def apply_snapshot(self, tasks: list[Any]) -> None:
        now = time.monotonic()
        fresh = {t["id"]: t for t in tasks if isinstance(t, dict) and isinstance(t.get("id"), str)}
        changed = [i for i, t in fresh.items() if self.tasks.get(i) != t]
        self.tasks = fresh
        self._received = {i: (self._received.get(i, now) if i not in changed else now) for i in fresh}
        self.loaded = True
        self._refresh_main()
        for task_id in changed:
            self._notify_detail(task_id)

    def apply_task(self, summary: dict[str, Any]) -> None:
        task_id = summary.get("id")
        if not isinstance(task_id, str):
            return
        if self.tasks.get(task_id) == summary:
            return
        self.tasks[task_id] = summary
        self._received[task_id] = time.monotonic()
        self._refresh_main()
        self._notify_detail(task_id)

    def visible_tasks(self) -> list[dict[str, Any]]:
        rows = [t for t in self.tasks.values() if self.show_all or not is_terminal(t)]
        rows.sort(key=lambda t: parse_time(t.get("created_at")) or 0.0, reverse=True)
        return rows

    def age_of(self, t: dict[str, Any]) -> float | None:
        age = t.get("age_s")
        if isinstance(age, int | float):
            return float(age) + (time.monotonic() - self._received.get(str(t.get("id")), time.monotonic()))
        created = parse_time(t.get("created_at"))
        return time.time() - created if created is not None else None

    def row_cells(self, t: dict[str, Any]) -> list[Text]:
        last = t.get("last_entry") if isinstance(t.get("last_entry"), dict) else None
        last_cell = Text()
        if last:
            if last.get("blocked"):
                last_cell.append_text(blocked_badge())
                last_cell.append(" ")
            last_cell.append_text(plain(last.get("title", ""), one_line=True, max_len=60))
        else:
            last_cell.append("—", style="dim")
        return [
            state_badge(t.get("state")),
            plain(t.get("id", ""), one_line=True, max_len=20),
            plain(harness_label(t.get("harness", "")), one_line=True, max_len=20),
            plain(t.get("title", ""), "bold", one_line=True, max_len=100),
            plain(t.get("repo_name", ""), one_line=True, max_len=30),
            Text(format_age(self.age_of(t))),
            last_cell,
            Text(str(t.get("entries", 0)) if isinstance(t.get("entries"), int) else "0", justify="right"),
        ]

    def empty_text(self) -> str:
        if self.conn_status == "down":
            url = clean_line(self.api.base_url)
            return f"Can't reach the Bridge server at {url}. Is it running? Try `bridge doctor`."
        if self.conn_status == "unauthorized":
            return "The server refused the token in ~/.bridge/token. Run `bridge doctor`."
        if not self.loaded:
            return LOADING
        return EMPTY_ALL if self.show_all else EMPTY_ACTIVE

    def _refresh_main(self) -> None:
        for screen in self.screen_stack:
            if isinstance(screen, MainScreen) and screen.is_mounted:
                screen.render_tasks()
                screen.refresh_bindings()
            for bar in screen.query(TopBar):
                bar._redraw()

    def _notify_detail(self, task_id: str) -> None:
        for screen in self.screen_stack:
            if isinstance(screen, DetailScreen) and screen.task_id == task_id and screen.is_mounted:
                screen.on_summary_changed()

    def _tick_ages(self) -> None:
        for screen in self.screen_stack:
            if isinstance(screen, MainScreen) and screen.is_mounted:
                screen.tick_ages()

    def watch_show_all(self, _old: bool, _new: bool) -> None:
        self._refresh_main()

    def note_api_error(self, exc: Exception) -> None:
        if isinstance(exc, Unauthorized):
            self.poll_status = "unauthorized"
        elif isinstance(exc, ServerUnavailable):
            self.poll_status = "down"
        self._update_conn()

    # -- actions ------------------------------------------------------------------------------

    def toggle_scope(self) -> None:
        self.show_all = not self.show_all

    def request_cancel(self, task_id: str) -> None:
        summary = self.tasks.get(task_id, {})
        if summary and is_terminal(summary):
            self.notify(f"{clean_line(task_id, 20)} has already finished.", markup=False)
            return

        def done(confirmed: bool | None) -> None:
            if confirmed:
                self.run_worker(partial(self._cancel, task_id), group="cancel", exit_on_error=False)

        self.push_screen(ConfirmCancel(task_id, str(summary.get("title", ""))), done)

    async def _cancel(self, task_id: str) -> None:
        try:
            result = await self.api.cancel(task_id)
        except Exception as exc:
            self.note_api_error(exc)
            self.notify(f"Could not cancel {clean_line(task_id, 20)}: {clean_line(exc, 200)}", markup=False)
            return
        task = result.get("task") if isinstance(result.get("task"), dict) else {}
        state = clean_line(task.get("state") or "cancelled", 20)
        self.notify(f"{clean_line(task_id, 20)} is now {state}.", markup=False)
        if task_id in self.tasks and task.get("state"):
            self.apply_task({**self.tasks[task_id], "state": task["state"], "terminal": is_terminal(task)})
        self.refresh_tasks()

    def open_web(self, task_id: str | None) -> None:
        self.run_worker(partial(self._open_web, task_id), group="open", exclusive=True, exit_on_error=False)

    async def _open_web(self, task_id: str | None) -> None:
        try:
            session = await self.api.ui_session()
        except Exception as exc:
            self.note_api_error(exc)
            self.notify(f"Could not open the web dashboard: {clean_line(exc, 200)}", markup=False)
            return
        url = str(session.get("login_url") or "")
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or parts.hostname not in {"127.0.0.1", "localhost", "::1"}:
            self.notify("The server returned an unexpected login URL; not opening it.", markup=False)
            return
        if task_id:
            url += f"#/tasks/{task_id}"
        await asyncio.to_thread(self.open_url, url)
        self.notify("Opened the web dashboard in your browser.", markup=False)
