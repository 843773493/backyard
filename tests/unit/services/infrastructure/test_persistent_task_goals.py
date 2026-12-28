"""Goal 使用唯一任务 owner，旧文件只允许显式一次性导入。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.api.persistent_tasks import open_persistent_task_events
from app.schemas.internal_v2.goal import (
    GoalStatus,
    SessionGoalStateDTO,
)
from app.schemas.internal_v2.persistent_task import TaskRuntimeStatusDTO
from app.schemas.internal_v2.task_usage import TaskJobAccountingDTO
from app.services.business.persistent_task_service import PersistentTaskService
from app.services.infrastructure.events.event_channel_service import (
    EventChannel,
    EventChannelService,
)
from app.services.infrastructure.persistent_tasks.events import TaskObservation
from app.services.infrastructure.persistent_tasks.goal_import import (
    import_legacy_goals,
    preview_legacy_goals,
    require_current_goals,
)
from app.services.infrastructure.persistent_tasks.store import PersistentTaskStore
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from tests.support.graph_binding import TEST_THREAD_GRAPH_BINDING
from tests.unit.core.catalog_workspace_helper import (
    build_catalog_workspace,
    make_session_metadata,
)


@pytest.fixture
async def goal_case(empty_workspace_scope: tuple[str, Path]):
    with build_catalog_workspace(empty_workspace_scope[1].parent) as workspace:
        session_id = await workspace.create_session("迁移目标")
        with WorkspaceStateStore(workspace_root=workspace.workspace_root) as state:
            store = PersistentTaskStore(state, workspace_id=workspace.workspace_id, paths=workspace.resolver)
            now = datetime(2026, 10, 27, tzinfo=UTC)
            goal = SessionGoalStateDTO(goal_id="goal_legacy", session_id=session_id,
                                  thread_id=workspace.resolver.main_thread_id(session_id), objective="原目标",
                                  status=GoalStatus.active, token_budget=100, tokens_used=7, time_used_seconds=3,
                                  revision=9, created_at=now, updated_at=now, last_accounted_job_id="job_a",
                                  last_continued_job_id="idle:original", accounted_jobs={
                                      "job_a": TaskJobAccountingDTO(tokens=7, elapsed_seconds=3, time_closed=True),
                                  })
            yield workspace, state, store, goal


def _legacy(workspace, goal: SessionGoalStateDTO) -> Path:
    path = workspace.session_dir(goal.session_id) / "goal.json"
    path.write_text(goal.model_dump_json(exclude={"thread_id"}), encoding="utf-8")
    return path


async def test_goal_uses_task_row_and_reuses_unchanged_definition(goal_case):
    workspace, state, store, goal = goal_case
    store.goal_write(goal)
    assert store.goal_read(goal.session_id) == goal
    assert store.goal_list() == [goal]
    assert not (workspace.session_dir(goal.session_id) / "goal.json").exists()
    accounted = goal.model_copy(update={"tokens_used": 9})
    store.goal_write(accounted)
    with closing(state.connection()) as connection:
        row = connection.execute("SELECT application_json,definition_revision FROM persistent_tasks WHERE task_id=?", (goal.goal_id,)).fetchone()
        assert "thread_id" not in json.loads(row[0]) and row[1] == 1
        assert connection.execute("SELECT COUNT(*) FROM persistent_task_definitions WHERE task_id=?", (goal.goal_id,)).fetchone()[0] == 1
    changed = accounted.model_copy(update={"objective": "新目标", "revision": 10})
    store.goal_write(changed)
    assert store.goal_read(goal.session_id) == changed
    with pytest.raises(ValueError, match="权威 main"):
        store.goal_write(changed.model_copy(update={"thread_id": "thr_child"}))
    assert store.goal_read(goal.session_id) == changed


async def test_import_preserves_exact_state_and_does_not_overwrite_after_unlink_failure(goal_case, monkeypatch):
    workspace, state, store, goal = goal_case
    path = _legacy(workspace, goal)
    original = path.read_bytes()
    archive = path.with_name("goal.json.migrated.bak")
    with pytest.raises(RuntimeError, match="有旧 Goal 数据"):
        require_current_goals(workspace.resolver)
    assert preview_legacy_goals(workspace.resolver, state.path) == 1
    assert not archive.exists() and path.read_bytes() == original
    assert store.goal_read(goal.session_id) is None
    unlink = Path.unlink

    def fail_unlink(candidate, *args, **kwargs):
        if candidate == path:
            raise PermissionError("migration-unlink-fault")
        return unlink(candidate, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_unlink)
        with pytest.raises(PermissionError, match="migration-unlink-fault"):
            import_legacy_goals(store)
    assert store.goal_read(goal.session_id) == goal
    edited = goal.model_copy(update={"objective": "提交后用户修改", "revision": 10, "status": GoalStatus.paused})
    store.goal_write(edited)
    cold = PersistentTaskStore(state, workspace_id=workspace.workspace_id, paths=workspace.resolver)
    assert import_legacy_goals(cold) == 1
    assert not path.exists()
    assert archive.read_bytes() == original
    require_current_goals(workspace.resolver)
    assert cold.goal_read(goal.session_id) == edited
    assert import_legacy_goals(cold) == 0


@pytest.mark.parametrize("operation", ["clear", "replace"])
async def test_old_import_retry_never_resurrects_retired_goal(goal_case, operation):
    workspace, _, store, goal = goal_case
    path = _legacy(workspace, goal)
    payload = path.read_bytes()
    assert import_legacy_goals(store) == 1
    if operation == "clear":
        assert store.goal_clear(goal.session_id)
        expected = None
    else:
        expected = goal.model_copy(update={"goal_id": "goal_new", "objective": "独立的新目标", "revision": 0})
        store.goal_write(expected)
    path.write_bytes(payload)
    assert import_legacy_goals(store) == 1
    assert store.goal_read(goal.session_id) == expected


async def test_import_rejects_conflict_without_deleting_original(goal_case):
    workspace, state, store, goal = goal_case
    path = _legacy(workspace, goal)
    store.goal_write(goal.model_copy(update={"objective": "统一 owner 已有不同事实"}))
    with pytest.raises(RuntimeError, match="owner 冲突"):
        preview_legacy_goals(workspace.resolver, state.path)
    with pytest.raises(RuntimeError, match="owner 冲突"):
        import_legacy_goals(store)
    assert path.exists()
    assert not path.with_name("goal.json.migrated.bak").exists()
    with closing(state.connection()) as connection:
        assert connection.execute("SELECT COUNT(*) FROM persistent_task_imports").fetchone()[0] == 0


async def test_import_fingerprint_conflict_is_explicit(goal_case):
    workspace, _, store, goal = goal_case
    _legacy(workspace, goal)
    assert import_legacy_goals(store) == 1
    path = _legacy(workspace, goal.model_copy(update={"objective": "外部篡改旧输入"}))
    with pytest.raises(RuntimeError, match="指纹冲突"):
        import_legacy_goals(store)
    assert path.exists() and store.goal_read(goal.session_id) == goal


async def test_import_and_receipt_roll_back_in_one_transaction(goal_case):
    workspace, state, store, goal = goal_case
    path = _legacy(workspace, goal)
    with closing(state.connection()) as connection:
        connection.execute("CREATE TRIGGER reject_import BEFORE INSERT ON persistent_task_imports BEGIN SELECT RAISE(ABORT,'import-fault'); END")
    with pytest.raises(sqlite3.IntegrityError, match="import-fault"):
        import_legacy_goals(store)
    assert path.exists() and store.goal_read(goal.session_id) is None
    with closing(state.connection()) as connection:
        assert connection.execute("SELECT COUNT(*) FROM persistent_tasks").fetchone()[0] == 0
        connection.execute("DROP TRIGGER reject_import")
    assert import_legacy_goals(store) == 1 and store.goal_read(goal.session_id) == goal


async def test_preparing_goal_is_hidden_and_abort_uses_exact_journal(goal_case):
    workspace, _, store, goal = goal_case
    record = await workspace.creation_service.prepare(
        idempotency_key="goal-fork", title="准备中的 fork", title_source="auto", purpose="context_fork",
        parent_node_id=None, graph_binding=TEST_THREAD_GRAPH_BINDING,
        session_metadata=make_session_metadata(kind="context_fork", context_source_session_id=goal.session_id),
        request_intent={"goal_snapshot": {"goal_id": "goal_fork", "objective": "冻结目标", "token_budget": None}},
    )
    fork_goal = goal.model_copy(update={"goal_id": "goal_fork", "session_id": record.session_id,
                                       "thread_id": record.main_thread_id, "objective": "冻结目标"})
    directory = workspace.resolver.resolve_prepared_session_node(record)
    (directory / "goal.json").write_text(fork_goal.model_dump_json(exclude={"thread_id"}), encoding="utf-8")
    assert import_legacy_goals(store) == 1
    assert store.goal_read(record.session_id, creation=record) == fork_goal
    assert store.goal_list() == []
    assert store.list() == []
    with pytest.raises(KeyError, match=f"会话目录节点不存在: {record.session_id}"):
        store.get(fork_goal.goal_id)
    store.goal_abort_fork(record)
    assert store.goal_read(record.session_id, creation=record) is None


async def test_goal_missing_definition_never_becomes_an_empty_goal(goal_case):
    _, state, store, goal = goal_case
    store.goal_write(goal)
    with closing(state.connection()) as connection, connection:
        connection.execute("DELETE FROM persistent_task_definitions WHERE task_id=?", (goal.goal_id,))
    with pytest.raises(RuntimeError, match="缺少不可变定义"):
        store.goal_read(goal.session_id)
    with pytest.raises(RuntimeError, match="缺少不可变定义"):
        store.goal_model_state(goal.session_id)


async def test_management_view_is_the_same_goal_identity_and_retires_old_identity(goal_case):
    _, _, store, goal = goal_case
    store.goal_write(goal)
    task = store.get(goal.goal_id)
    assert task.application_type == "goal" and task.application_version == "1"
    assert task.task_id == goal.goal_id
    assert task.goal.goal_id == goal.goal_id and task.goal.objective == goal.objective
    assert not hasattr(task.goal, "accounted_jobs")
    assert task.configuration is None and task.lifecycle == task.phase == "active"
    assert store.list() == [task] and store.list_persistent_tasks() == []
    with pytest.raises(ValueError, match="会话 Goal 入口"):
        store.get_persistent_task(goal.goal_id)
    edited = goal.model_copy(update={"status": GoalStatus.blocked, "objective": "明确阻塞", "revision": 10})
    store.goal_write(edited)
    updated = store.get(goal.goal_id)
    assert updated.goal.objective == edited.objective and updated.lifecycle == "needs_attention" and updated.phase == "blocked"
    assert updated.revision == task.revision + 1 and updated.definition_revision == task.definition_revision + 1
    store.goal_write(edited.model_copy(update={"goal_id": "goal_replacement"}))
    with pytest.raises(KeyError, match="不存在"):
        store.get(goal.goal_id)
    assert [view.task_id for view in store.list()] == ["goal_replacement"]
    store.goal_clear(goal.session_id)
    assert store.list() == []


async def test_management_view_rejects_missing_goal_definition(goal_case):
    _, state, store, goal = goal_case
    store.goal_write(goal)
    with closing(state.connection()) as connection, connection:
        connection.execute("DELETE FROM persistent_task_definitions WHERE task_id=?", (goal.goal_id,))
    with pytest.raises(RuntimeError, match="缺少不可变定义"):
        store.get(goal.goal_id)
    with pytest.raises(RuntimeError, match="缺少不可变定义"):
        store.list()


@pytest.fixture
def goal_service(goal_case):
    from types import SimpleNamespace

    from app.services.business.session_goal_service import SessionGoalService

    workspace, _, store, _ = goal_case
    async def main(session_id):
        return workspace.resolver.main_thread_id(session_id)
    async def publish(**event):
        return event
    return SessionGoalService(store=store, session_service=SimpleNamespace(resolve_main_thread=main),
                              job_event_bus=SimpleNamespace(publish=publish))


@pytest.mark.parametrize("action", ["replace", "clear"])
async def test_control_commit_freezes_old_goal_and_replay_precedes_newer_slot_version(goal_case, goal_service, action):
    from app.abstractions.state_conflict import ClientStateConflictError
    from app.services.business.persistent_tasks.goal import GoalProgressSample
    from app.services.infrastructure.persistent_tasks.goals import (
        GoalOperationReplayError,
    )

    _, state, _, seed = goal_case
    old = await goal_service.set(seed.session_id, objective="正在执行")
    progress = (GoalProgressSample(old.goal_id, "running", 12),)
    if action == "replace":
        applied = await goal_service.set(seed.session_id, objective="替换", replace=True,
            expected_control_revision=old.control_revision, operation_id="control-1", progress=progress)
    else:
        applied = await goal_service.clear(seed.session_id, expected_control_revision=old.control_revision,
            operation_id="control-1", progress=progress)
    with closing(state.connection()) as connection:
        retired = json.loads(connection.execute("SELECT application_json FROM persistent_tasks WHERE task_id=?", (old.goal_id,)).fetchone()[0])
    assert retired["time_used_seconds"] == 12 and retired["accounted_jobs"]["running"]["time_closed"]
    newer = await goal_service.set(seed.session_id, objective="随后修改", replace=True)
    if action == "replace":
        with pytest.raises(GoalOperationReplayError) as replay:
            await goal_service.set(seed.session_id, objective="替换", replace=True,
                expected_control_revision=old.control_revision, operation_id="control-1", progress=progress)
        assert replay.value.result["goal"]["goal_id"] == applied.goal_id
        with pytest.raises(ClientStateConflictError, match="不同载荷"):
            await goal_service.set(seed.session_id, objective="不同输入", replace=True,
                expected_control_revision=old.control_revision, operation_id="control-1")
    else:
        assert await goal_service.clear(seed.session_id, expected_control_revision=old.control_revision, operation_id="control-1") == applied
        with pytest.raises(ClientStateConflictError, match="不同载荷"):
            await goal_service.clear(seed.session_id, expected_control_revision=newer.control_revision, operation_id="control-1")
    assert await goal_service.get(seed.session_id) == newer


async def test_model_goal_slot_follows_control_changes_and_recovery(goal_case, goal_service, monkeypatch):
    workspace, database, store, seed = goal_case
    session = seed.session_id
    other = await workspace.create_session("独立会话")
    connect = Mock(wraps=database.connection)
    monkeypatch.setattr(database, "connection", connect)

    def stable(expected):
        connect.reset_mock()
        first = store.goal_model_state(session)
        assert (first.status if first else None) == expected
        for _ in range(20):
            assert store.goal_model_state(session) == first
            assert store.goal_model_state(other) is None
        assert connect.call_count == 1
        return first

    assert store.goal_model_state(other) is None
    stable(None)
    created = await goal_service.set(session, objective="执行中创建", token_budget=100)
    active = stable(GoalStatus.active)
    assert active.goal_id == created.goal_id and active.token_budget == 100
    active.objective = "调用方不能修改缓存"
    assert store.goal_model_state(session).objective == created.objective
    await goal_service.set(session, status=GoalStatus.paused)
    stable(GoalStatus.paused)
    await goal_service.set(session, status=GoalStatus.active, token_budget=7)
    resumed = stable(GoalStatus.active)
    assert resumed.token_budget == 7
    assert store.confirm_goal_publication(session, seed.thread_id, resumed)
    assert await store.goal_model_input(session, "another-thread") == (resumed, False)
    await goal_service.account_job(session, job_id="job", tokens=3, elapsed_seconds=1)
    connect.reset_mock()
    assert await store.goal_model_input(session, seed.thread_id) == (resumed, True)
    connect.assert_not_called()
    await goal_service.account_job(session, job_id="job", tokens=7, elapsed_seconds=1)
    limited = stable(GoalStatus.budget_limited)
    assert not store.confirm_goal_publication(session, seed.thread_id, resumed)
    assert await store.goal_model_input(session, seed.thread_id) == (limited, False)
    await goal_service.clear(session, expected_control_revision=limited.control_revision)
    cleared = stable("cleared")
    assert cleared.control_revision == limited.control_revision + 1 and cleared.objective is None
    assert store.confirm_goal_publication(session, seed.thread_id, cleared)
    assert goal_service.list_existing() == []
    assert await store.goal_model_input(session, seed.thread_id) == (cleared, False)

    # 停机期间由另一存储实例写入，原 worker 重新恢复时须撤销包括空槽位在内的旧结论。
    offline = PersistentTaskStore(database, workspace_id=workspace.workspace_id, paths=workspace.resolver)
    offline.goal_write(seed.model_copy(update={
        "goal_id": "replacement", "control_revision": cleared.control_revision + 1,
    }))
    assert goal_service.list_existing()[0].goal_id == "replacement"
    assert store.goal_model_state(other) is None
    assert stable(GoalStatus.active).goal_id == "replacement"


async def test_goal_snapshot_preserves_empty_and_retired_slot_versions(goal_case):
    workspace, state, store, goal = goal_case
    empty = store.goal_snapshot(goal.session_id)
    assert empty.session_id == goal.session_id
    assert empty.thread_id == goal.thread_id
    assert empty.goal is None and empty.control_revision == empty.sync_version == 0
    written = goal.model_copy(update={"control_revision": 2, "sync_version": 7})
    store.goal_write(written)
    snapshot = store.goal_snapshot(goal.session_id)
    assert snapshot.goal is not None
    assert snapshot.goal.goal_id == written.goal_id
    assert snapshot.control_revision == 2 and snapshot.sync_version == 7
    assert "accounted_jobs" not in snapshot.model_dump()["goal"]
    assert store.goal_clear(goal.session_id, expected_control_revision=2)
    restored = PersistentTaskStore(state, workspace_id=workspace.workspace_id, paths=workspace.resolver)
    cleared = restored.goal_snapshot(goal.session_id)
    assert cleared.goal is None and cleared.thread_id == goal.thread_id
    assert cleared.control_revision == 3 and cleared.sync_version == 8


async def test_goal_observer_recovers_failed_commit_notification_in_scope(goal_case, monkeypatch):
    workspace, _, store, goal = goal_case
    other_session = await workspace.create_session("另一个会话")
    observer = TaskObservation(EventChannelService(), workspace.workspace_id)
    store.observations = observer
    reads: list[str | None] = []

    class Runtime:
        events = observer

        def __init__(self):
            self.store = store

        def status(self):
            return TaskRuntimeStatusDTO(state="running", recovering_tasks=0)

        def recovering(self, _task_id):
            return False

    service = PersistentTaskService(runtime=Runtime(), sessions=SimpleNamespace(workspace_id=workspace.workspace_id), history=Mock())
    snapshot = service.snapshot

    def record_read(session, *, view):
        reads.append(session)
        return snapshot(session, view=view)

    monkeypatch.setattr(service, "snapshot", record_read)
    first = open_persistent_task_events(service, goal.session_id)
    sibling = open_persistent_task_events(service, other_session)
    try:
        assert json.loads(await anext(first))["data"]["session_goal"]["goal"] is None
        assert json.loads(await anext(sibling))["data"]["session_goal"]["goal"] is None
        with monkeypatch.context() as fault:
            def fail_publish(_channel, _event):
                raise RuntimeError("goal handoff injected failure")

            fault.setattr(EventChannel, "publish", fail_publish)
            store.goal_write(goal)
        recovered = json.loads(await asyncio.wait_for(anext(first), timeout=3))["data"]
        assert recovered["session_goal"]["goal"]["objective"] == goal.objective
        assert recovered["history_invalidated"] is True
        assert reads == [goal.session_id, other_session, goal.session_id]
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(anext(sibling), timeout=0.05)
        assert reads == [goal.session_id, other_session, goal.session_id]
    finally:
        await first.aclose()
        await sibling.aclose()
