import re
import threading

import pytest

from bridge import paths
from bridge.models import ErrorInfo, ErrorKind, Harness, Task, TaskSpec, TaskState
from bridge.store import TaskStore, new_task_id, new_worker_token


def make_task(task_id: str | None = None, **kw) -> Task:
    spec = TaskSpec(
        harness=Harness.CURSOR,
        description="do the thing",
        success_criteria=["it works", "tests pass"],
        verification=["pytest -q"],
        repo_path="/tmp/repo",
    )
    return Task(id=task_id or new_task_id(), spec=spec, worker_token=new_worker_token(), **kw)


@pytest.fixture
def store(bridge_home):
    return TaskStore(paths.db_file())


def test_ids_and_tokens():
    ids = {new_task_id() for _ in range(200)}
    assert len(ids) == 200
    assert all(re.fullmatch(r"t-[0-9a-f]{8}", i) for i in ids)
    tok = new_worker_token()
    assert len(tok) >= 40 and tok != new_worker_token()


def test_creates_parent_dirs(tmp_path):
    db = tmp_path / "a" / "b" / "bridge.db"
    TaskStore(db)
    assert db.exists()


def test_round_trip_every_field(store):
    spec = TaskSpec(
        harness=Harness.CLAUDE,
        description="desc ünïcode",
        success_criteria=["a", "b"],
        verification=["make test", "ls out"],
        repo_path="/r",
        base_branch="",  # kept exactly, not normalized
        target_branch="dev",
        docs_path="/d",
        model="m1",
        timeout_s=0,
    )
    task = Task(
        id="t-00000001",
        spec=spec,
        state=TaskState.NEEDS_USER,
        worker_token="secret",
        created_at=1700000000.123456,
        updated_at=1700000001.5,
        docs_path="/d",
        worktree_path="/w",
        branch="bridge/t-00000001",
        base_ref="refs/bridge/base/t-00000001",
        base_commit="abc123",
        session_id="sess",
        pid=4242,
        resumes=2,
        error=ErrorInfo(
            kind=ErrorKind.HARNESS_AUTH,
            message="not logged in",
            source="preflight",
            harness=Harness.CLAUDE,
            user_action="run claude login",
            detail="stderr...",
            retryable_after_user_action=True,
        ),
        verification_report=[{"cmd": "make test", "exit": 0, "nested": {"x": [1, 2]}}],
        warnings=["w1", "w2"],
        merged_commit="def456",
    )
    store.create(task)
    got = store.get(task.id)
    assert got == task
    assert isinstance(got.state, TaskState) and isinstance(got.spec.harness, Harness)
    assert isinstance(got.error.kind, ErrorKind)


def test_round_trip_defaults(store):
    task = make_task()
    store.create(task)
    assert store.get(task.id) == task


def test_get_missing(store):
    assert store.get("t-nope") is None


def test_create_duplicate_raises(store):
    task = make_task()
    store.create(task)
    with pytest.raises(ValueError):
        store.create(task)


def test_update_persists_and_bumps_updated_at(store):
    task = make_task(updated_at=1000.0)
    store.create(task)
    task.state = TaskState.RUNNING
    task.pid = 99
    task.warnings.append("careful")
    store.update(task)
    assert task.updated_at > 1000.0
    got = store.get(task.id)
    assert got == task
    assert store.list(TaskState.RUNNING) == [got]
    assert store.list(TaskState.QUEUED) == []


def test_update_missing_raises(store):
    with pytest.raises(KeyError):
        store.update(make_task())


def test_list_newest_first_and_filter(store):
    a = make_task("t-aaaaaaaa", created_at=100.0)
    b = make_task("t-bbbbbbbb", created_at=300.0, state=TaskState.FAILED)
    c = make_task("t-cccccccc", created_at=200.0)
    for t in (a, b, c):
        store.create(t)
    assert [t.id for t in store.list()] == ["t-bbbbbbbb", "t-cccccccc", "t-aaaaaaaa"]
    assert [t.id for t in store.list(TaskState.QUEUED)] == ["t-cccccccc", "t-aaaaaaaa"]
    assert [t.id for t in store.list(TaskState.FAILED)] == ["t-bbbbbbbb"]


def test_find_by_worker_token(store):
    a, b = make_task(), make_task()
    store.create(a)
    store.create(b)
    assert store.find_by_worker_token(b.worker_token).id == b.id
    assert store.find_by_worker_token("nope") is None
    assert store.find_by_worker_token("") is None


def test_persists_across_instances(bridge_home):
    task = make_task()
    TaskStore(paths.db_file()).create(task)
    assert TaskStore(paths.db_file()).get(task.id) == task


def test_concurrent_threads(store):
    errors: list[BaseException] = []

    def work():
        try:
            for _ in range(20):
                t = make_task()
                store.create(t)
                t.state = TaskState.RUNNING
                store.update(t)
                assert store.get(t.id).state == TaskState.RUNNING
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(store.list(TaskState.RUNNING)) == 160
