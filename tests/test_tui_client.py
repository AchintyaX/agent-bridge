"""HttpBridgeApi over a fake httpx2 transport: requests, errors, SSE parsing, reconnect backoff."""

from __future__ import annotations

import asyncio
import json

import httpx2
import pytest

from bridge.tui.client import ApiError, Backoff, HttpBridgeApi, NotFound, ServerUnavailable, Unauthorized

BASE = "http://127.0.0.1:7878"


def sse(*events: tuple[str, object]) -> bytes:
    return b"".join(f"event: {e}\ndata: {json.dumps(d)}\n\n".encode() for e, d in events)


def stream_response(body: bytes) -> httpx2.Response:
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body)


def make(handler, **kwargs) -> HttpBridgeApi:
    return HttpBridgeApi(BASE, "secret-token", transport=httpx2.MockTransport(handler), **kwargs)


async def test_requests_carry_bearer_and_parse_json():
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        if request.url.path == "/api/tasks":
            return httpx2.Response(200, json={"tasks": [{"id": "t-1"}, "junk"], "server_time": "x"})
        if request.url.path == "/api/tasks/t-1":
            return httpx2.Response(200, json={"task": {"id": "t-1"}, "entries": []})
        if request.url.path == "/api/tasks/t-1/activity":
            return httpx2.Response(200, json={"events": [], "truncated": False})
        if request.url.path == "/api/tasks/t-1/cancel":
            return httpx2.Response(200, json={"task": {"id": "t-1", "state": "cancelled"}})
        if request.url.path == "/api/ui-session":
            return httpx2.Response(200, json={"code": "c", "login_url": f"{BASE}/ui/login?code=c"})
        return httpx2.Response(404, json={"error": "not_found"})

    api = make(handler)
    try:
        assert await api.list_tasks("active") == [{"id": "t-1"}]
        assert (await api.get_task("t-1"))["task"]["id"] == "t-1"
        assert (await api.activity("t-1", 50))["events"] == []
        assert (await api.cancel("t-1"))["task"]["state"] == "cancelled"
        assert (await api.ui_session())["code"] == "c"
    finally:
        await api.aclose()
    assert all(r.headers["authorization"] == "Bearer secret-token" for r in seen)
    assert seen[0].url.params["scope"] == "active"
    assert seen[2].url.params["limit"] == "50"
    assert [r.method for r in seen[3:]] == ["POST", "POST"]


@pytest.mark.parametrize(
    ("status", "exc"),
    [(401, Unauthorized), (404, NotFound), (500, ApiError)],
)
async def test_http_errors_map_to_exceptions(status, exc):
    api = make(lambda r: httpx2.Response(status, json={"error": "x"}))
    with pytest.raises(exc):
        await api.get_task("t-1")
    await api.aclose()


async def test_connection_refused_is_server_unavailable_and_hides_token():
    def handler(request):
        raise httpx2.ConnectError("refused", request=request)

    api = make(handler)
    with pytest.raises(ServerUnavailable) as info:
        await api.list_tasks()
    assert "secret-token" not in str(info.value)
    assert "bridge" in str(info.value).lower()
    await api.aclose()


async def test_task_id_cannot_change_the_path():
    called = []
    api = make(lambda r: called.append(r) or httpx2.Response(200, json={}))
    for bad in ("../tasks", "t-1/cancel", "t-1?x=1", "", ".."):
        with pytest.raises(NotFound):
            await api.get_task(bad)
    assert called == []
    await api.aclose()


def test_backoff_doubles_caps_and_resets():
    b = Backoff(initial=0.5, factor=2, maximum=3)
    assert [b.next() for _ in range(5)] == [0.5, 1.0, 2.0, 3, 3]
    b.reset()
    assert b.next() == 0.5


async def test_events_reconnects_with_backoff_and_resets_after_snapshot():
    attempts = 0
    snapshot = {"tasks": [{"id": "t-1", "state": "running"}]}

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        assert request.url.path == "/api/events"
        assert request.headers["authorization"] == "Bearer secret-token"
        assert request.headers["accept"] == "text/event-stream"
        if attempts == 1:
            raise httpx2.ConnectError("refused", request=request)
        if attempts == 2:
            return httpx2.Response(503, text="busy")
        if attempts == 3:
            return httpx2.Response(401, json={"error": "unauthorized"})
        if attempts == 4:  # good stream, then the server drops it
            body = sse(("snapshot", snapshot), ("ping", {}), ("task", {"id": "t-1", "state": "verifying"}))
            return stream_response(body + b"event: task\ndata: not json\n\n")
        if attempts == 5:  # wrong content type
            return httpx2.Response(200, headers={"content-type": "text/html"}, content=b"<html>")
        return stream_response(sse(("snapshot", {"tasks": []})))

    sleeps: list[float] = []
    statuses: list[tuple[str, str | None]] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    api = make(handler, sleep=fake_sleep, backoff=Backoff(initial=0.5, factor=2, maximum=10))
    got: list[tuple[str, dict]] = []
    gen = api.events(on_status=lambda s, d: statuses.append((s, d)))
    async with asyncio.timeout(5):
        async for event in gen:
            got.append(event)
            if len(got) == 4:
                break
    await gen.aclose()
    await api.aclose()

    assert got == [
        ("snapshot", snapshot),
        ("ping", {}),
        ("task", {"id": "t-1", "state": "verifying"}),
        ("snapshot", {"tasks": []}),
    ]
    # three failures back off 0.5, 1, 2; the snapshot resets it, so the drop and bad stream wait 0.5, 1
    assert sleeps == [0.5, 1.0, 2.0, 0.5, 1.0]
    names = [s for s, _ in statuses]
    assert names[0] == "connecting"
    assert names.count("live") == 2
    assert "unauthorized" in names
    assert names[names.index("live") + 1] == "reconnecting"
    assert all("secret-token" not in (d or "") for _, d in statuses)


async def test_events_ignores_non_object_data_and_handles_split_chunks():
    async def chunks():
        payload = sse(("snapshot", {"tasks": []}), ("task", [1, 2]), ("task", {"id": "t-9"}))
        for i in range(0, len(payload), 7):
            yield payload[i : i + 7]

    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=chunks())

    async def no_sleep(_):
        await asyncio.sleep(0)

    api = make(handler, sleep=no_sleep)
    got = []
    gen = api.events()
    async with asyncio.timeout(5):
        async for event in gen:
            got.append(event)
            if len(got) == 2:
                break
    await gen.aclose()
    await api.aclose()
    assert got == [("snapshot", {"tasks": []}), ("task", {"id": "t-9"})]
