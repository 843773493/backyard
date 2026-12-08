"""真实创建和准入后的绑定故障，不应把原生位置写入 intent 或汇总错误。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import closing
from threading import Event
from unittest.mock import patch

import pytest

from app.abstractions.state_conflict import SessionArchiveConflictError
from app.agents.graph_binding import compute_capability_profile_hash
from app.container import AppContainer
from app.core.identifier import create_prefixed_id
from app.core.job_context import reset_current_model_plan, set_current_model_plan
from app.core.session_control_store import SessionControlStore, ThreadExecutionIntent
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.core.trace_middleware import (
    reset_current_gateway_id,
    reset_current_navigation_actor,
    set_current_gateway_id,
    set_current_navigation_actor,
)
from app.schemas.internal_v2.session import SessionCreateRequest, ThreadArchiveRequest
from app.services.business import archive_stop
from app.services.orchestration.initial_execution_binding_worker import (
    InitialExecutionBinder,
    InitialExecutionBindingAttempt,
    InitialExecutionBindingError,
    InitialExecutionBindingTarget,
    InitialExecutionBindingWorker,
    InitialExecutionBindOutcome,
)
from app.services.orchestration.session_subagent_service import _derive_delegation_id
from tests.integration.backend.sessions.test_catalog_startup_identity import (
    startup_container as startup_container,  # noqa: PLC0414
)

_PRIVATE = "/private/initial-binding-source"
_WINDOWS = r"C:\private\initial-binding-target"


@pytest.fixture
async def published_intent(startup_container: AppContainer) -> AsyncIterator[tuple[SessionControlStore, ThreadExecutionIntent]]:
    container = startup_container
    session = await container.session_service.create(SessionCreateRequest(title="真实初始绑定故障"))
    with container.thread_initial_execution_service._factory.for_owner_session(session.session_id) as creation:
        profile = {"thread_role": "child", "goal_enabled": False}
        created = await creation.create(
            idempotency_key="initial-binding-error", session_id=session.session_id, thread_id=None,
            delegation_id=None, initial_state="running", artifact_manifest={}, session_metadata={
                "graph_binding": {"graph_id": "deep-agent", "graph_revision": 1,
                    "graph_schema_hash": "sha256:" + "a" * 64,
                    "capability_profile_hash": compute_capability_profile_hash(capability_profile=profile)},
                "capability_profile": profile,
                "task_seed": {"description": "验证绑定故障恢复", "agent_id": session.initial_thread_selection.agent_id,
                    "gateway_id": None, "request_id": None},
                "task_reference": {"parent_session_id": session.session_id,
                    "parent_thread_id": await container.session_service.resolve_main_thread(session.session_id)},
            },
        )
        intent, = creation.control_store.list_pending_initial_execution_intents()
        assert intent.thread_id == created.child_thread_id and intent.state == "pending"
        assert intent.claim_owner is None and intent.last_error is None
        yield creation.control_store, intent


@pytest.fixture(params=["runtime", "os", "sqlite", "identity", "type"])
def binding_failure(request: pytest.FixtureRequest) -> Exception | InitialExecutionBindOutcome | dict[str, str]:
    if request.param == "runtime":
        error = RuntimeError(f"注入绑定错误: {_PRIVATE}")
        error.__cause__ = OSError(5, "底层异常链", _WINDOWS)
        return error
    if request.param == "os":
        return PermissionError(13, "注入绑定错误", _PRIVATE, None, _WINDOWS)
    if request.param == "sqlite":
        with closing(sqlite3.connect(":memory:")) as connection, pytest.raises(sqlite3.OperationalError) as caught:
            connection.execute(f'SELECT * FROM "{_PRIVATE}"')
        return caught.value
    if request.param == "identity":
        return InitialExecutionBindOutcome(execution_binding_id=_PRIVATE, job_id=_WINDOWS)
    return {"execution_binding_id": _PRIVATE, "job_id": _WINDOWS}


@pytest.mark.parametrize("after_admission", [False, True])
async def test_binding_error_preserves_diagnostics_and_recovers_same_execution(
    startup_container: AppContainer,
    published_intent: tuple[SessionControlStore, ThreadExecutionIntent],
    binding_failure: Exception | InitialExecutionBindOutcome | dict[str, str],
    caplog: pytest.LogCaptureFixture, after_admission: bool,
) -> None:
    container = startup_container
    store, original = published_intent
    real_binder = container.thread_initial_execution_service.binder

    def fail(target: InitialExecutionBindingTarget) -> InitialExecutionBindOutcome:
        if after_admission:
            real_binder(target)
        if isinstance(binding_failure, Exception):
            raise binding_failure
        return binding_failure  # type: ignore[return-value] —— 故意验证非法 binder 返回

    def consume(
        control: SessionControlStore, binder: InitialExecutionBinder, generation: int,
    ) -> tuple[InitialExecutionBindingAttempt, ...]:
        worker = InitialExecutionBindingWorker(
            store=control, claim_owner="initial-execution", claim_generation=generation, binder=binder,
        )
        worker.start()
        try:
            return worker.bind_pending_once()
        finally:
            worker.stop()

    async with container.session_service.session_write_admission(original.session_id):
        with pytest.raises(InitialExecutionBindingError) as caught:
            consume(store, fail, 1)
    failed = store.get_initial_execution_intent(original.admission_idempotency_key)
    assert failed.state == "pending" and failed.claim_generation == 1
    assert failed.claim_owner == "initial-execution"
    detail = str(failed.last_error)
    assert detail in str(caught.value)
    for location in (_PRIVATE, _WINDOWS, str(container.workspace_root), str(store.database_path)):
        assert location not in detail and location not in str(caught.value)
    for identity in (original.session_id, original.thread_id, original.execution_binding_id, original.job_id):
        assert identity in detail
    assert "stage=initial_execution_binding" in detail
    with closing(sqlite3.connect(store.database_path)) as connection:
        durable = connection.execute(
            "SELECT last_error FROM thread_execution_intents WHERE admission_idempotency_key=?",
            (original.admission_idempotency_key,),
        ).fetchone()[0]
    assert durable == detail
    diagnostic, = [record for record in caplog.records
                  if record.name.endswith("initial_execution_binding_worker")]
    if isinstance(binding_failure, Exception):
        assert f"error={type(binding_failure).__name__}" in detail
        assert diagnostic.exc_info and diagnostic.exc_info[1] is binding_failure
        assert str(binding_failure) in caplog.text
        if binding_failure.__cause__ is not None:
            assert str(binding_failure.__cause__) in caplog.text
        for name in ("errno", "winerror", "sqlite_errorcode"):
            code = getattr(binding_failure, name, None)
            if isinstance(code, int):
                assert f"{name}={code}" in detail
    else:
        assert diagnostic.exc_info is None and _PRIVATE in diagnostic.getMessage()
        assert repr(_WINDOWS)[1:-1] in diagnostic.getMessage()
        assert ("fields=execution_binding_id,job_id" if isinstance(binding_failure, InitialExecutionBindOutcome)
                else "返回类型非法: dict") in detail

    saver = container.checkpointer
    if not after_admission:
        with pytest.raises(KeyError) as missing:
            saver.execution_admission(original.session_id, thread_id=original.thread_id, execution_id=original.execution_binding_id)
        assert missing.value.args == (
            f"rollout 尚未物化: session_id={original.session_id}, thread_id={original.thread_id}",
        )
    else:
        assert saver.execution_admission(
            original.session_id, thread_id=original.thread_id, execution_id=original.execution_binding_id,
        ).job_id == original.job_id
    # 控制库冷重开后接管原 claim；真实 binder 必须复用已有 admission，不另造执行。
    with closing(SessionControlStore(store.database_path)) as cold:
        persisted = cold.get_initial_execution_intent(original.admission_idempotency_key)
        assert persisted.last_error == detail and persisted.state == "pending"
        async with container.session_service.session_write_admission(original.session_id):
            attempts = consume(cold, real_binder, 2)
            assert consume(cold, real_binder, 2) == ()
        assert len(attempts) == 1 and attempts[0].outcome == "bound"
        recovered = cold.get_initial_execution_intent(original.admission_idempotency_key)
        assert recovered.state == "bound" and recovered.last_error is None
        assert recovered.claim_generation == 2
        assert (recovered.execution_binding_id, recovered.job_id) == (original.execution_binding_id, original.job_id)
        assert len(cold.list_initial_execution_intents()) == 1
    admission = saver.execution_admission(original.session_id, thread_id=original.thread_id, execution_id=original.execution_binding_id)
    assert admission.job_id == original.job_id
    with saver._storage.storage.open_read_snapshot(original.session_id, original.thread_id) as snapshot:
        rows = snapshot.connection.execute(
            "SELECT execution_id,job_id FROM executions WHERE session_id=? AND thread_id=?",
            (original.session_id, original.thread_id),
        ).fetchall()
        assert [tuple(row) for row in rows] == [(original.execution_binding_id, original.job_id)]
        root_item_id, = snapshot.connection.execute(
            "SELECT root_input_item_id FROM turn_records WHERE turn_id=?", (admission.turn_id,),
        ).fetchone()
    seed = saver.get_canonical_item(original.session_id, thread_id=original.thread_id, item_id=root_item_id)
    assert seed is not None and seed.semantic_kind == "task_input"
    assert seed.payload["trigger"] == "seed"
    assert seed.payload["reference"]["creation_idempotency_key"] == original.creation_idempotency_key


@pytest.mark.parametrize("scope", ["session", "thread"])
async def test_temporary_stop_defers_child_binding_until_recovery(
    startup_container: AppContainer,
    published_intent: tuple[SessionControlStore, ThreadExecutionIntent],
    scope: str,
) -> None:
    store, intent = published_intent
    jobs = startup_container.job_service
    initial = startup_container.thread_initial_execution_service
    saver = startup_container.checkpointer
    session_id, thread_id = intent.session_id, intent.thread_id
    await jobs.control_thread_advancement(session_id, thread_id, action="pause", expected_execution_id=None)

    async def while_closed() -> None:
        await initial.start()
        assert store.get_initial_execution_intent(intent.admission_idempotency_key) == intent
        with pytest.raises(KeyError):
            saver.execution_admission(session_id, thread_id=thread_id, execution_id=intent.execution_binding_id)

    await jobs.run_session_control_operation(
        session_id, while_closed, deadline=None, thread_id=thread_id if scope == "thread" else None,
    )
    await initial.start()
    await initial.start()
    recovered = store.get_initial_execution_intent(intent.admission_idempotency_key)
    assert (recovered.state, recovered.execution_binding_id, recovered.job_id) == (
        "bound", intent.execution_binding_id, intent.job_id,
    )
    pending = await jobs.list_pending(session_id, thread_id=thread_id)
    assert [request.job_id for request in pending.requests] == [intent.job_id]


@pytest.mark.parametrize("scope", ["session", "thread"])
async def test_temporary_stop_rejects_first_delegation_publication(
    startup_container: AppContainer,
    published_intent: tuple[SessionControlStore, ThreadExecutionIntent],
    scope: str,
) -> None:
    store, intent = published_intent
    container = startup_container
    session_id, parent_id = intent.session_id, intent.thread_id
    selection = await container.session_service.thread_selection(session_id, parent_id)
    request = {"parent_session_id": session_id, "parent_job_id": "job-parent",
               "parent_tool_call_id": "call-delegate", "subagent_type": "general-purpose"}
    key = _derive_delegation_id(**request)

    async def while_closed() -> None:
        token = set_current_model_plan({"model_plan_id": selection.model_plan_id})
        try:
            # 如果委派越过准入，阻止它继续绑定或触发模型，以便只观察首次发布。
            with patch.object(container.session_subagent_service, "_bind_owner", side_effect=RuntimeError("published")):
                with pytest.raises(SessionDeletionPendingError):
                    await container.session_subagent_service.delegate(
                        **request, parent_thread_id=parent_id, parent_agent_id=selection.agent_id,
                        description="验证停止期间的委派发布",
                    )
        finally:
            reset_current_model_plan(token)
        with pytest.raises(KeyError):
            store.get_thread_creation_record(key)
        assert store.list_initial_execution_intents() == (intent,)

    await container.job_service.run_session_control_operation(
        session_id, while_closed, deadline=None, thread_id=parent_id if scope == "thread" else None,
    )


async def test_archival_settles_unbound_initial_execution_without_replaying_it(
    startup_container: AppContainer,
    published_intent: tuple[SessionControlStore, ThreadExecutionIntent],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, intent = published_intent
    container = startup_container
    sessions = container.session_service
    session_id, thread_id = intent.session_id, intent.thread_id
    entered, release = asyncio.Event(), asyncio.Event()
    stop_for_archive = sessions.stop_for_archive

    async def wait_before_stop(session_id: str, thread_id: str | None) -> None:
        entered.set()
        await release.wait()
        await stop_for_archive(session_id, thread_id)

    monkeypatch.setattr(sessions, "stop_for_archive", wait_before_stop)

    async def request_archival(archived: bool):
        selection = await sessions.thread_selection(session_id, thread_id)
        return await sessions.set_thread_archived(session_id, thread_id, ThreadArchiveRequest(
            archived=archived, operation_id=create_prefixed_id("op"),
            expected_session_node_revision=selection.session_node_revision,
            expected_thread_catalog_revision=selection.thread_catalog_revision,
        ))

    gateway = set_current_gateway_id(create_prefixed_id("gateway"))
    actor = set_current_navigation_actor("user:archive-initial-execution")
    try:
        result = await request_archival(True)
        assert result.operation.state == "running"
        await asyncio.wait_for(entered.wait(), 5)
        await container.thread_initial_execution_service.start()
        assert store.get_initial_execution_intent(intent.admission_idempotency_key).state == "pending"
        release.set()
        async with asyncio.timeout(5):
            while not (await sessions.thread_selection(session_id, thread_id)).archived_at:
                await asyncio.sleep(0.01)
        assert (await request_archival(False)).operation.state == "committed"
        await container.thread_initial_execution_service.start()
        terminal = store.get_initial_execution_intent(intent.admission_idempotency_key)
        assert (terminal.state, terminal.job_id, terminal.execution_binding_id) == (
            "cancelled", intent.job_id, intent.execution_binding_id,
        )
        assert await container.execution_queue_service.records() == ()
    finally:
        release.set()
        await sessions.close_thread_archives()
        reset_current_navigation_actor(actor)
        reset_current_gateway_id(gateway)


@pytest.mark.parametrize("interrupted", [False, True])
async def test_thread_archive_settles_unpublished_delegation(
    startup_container: AppContainer,
    published_intent: tuple[SessionControlStore, ThreadExecutionIntent],
    interrupted: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import thread_creation

    store, intent = published_intent
    container = startup_container
    sessions = container.session_service
    session_id, parent_id = intent.session_id, intent.thread_id
    source = store.get_thread_creation_record(intent.creation_idempotency_key)
    entered, release, stopping = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_stop = sessions.stop_for_archive
    observe = thread_creation.observe_phase
    key = "archive-before-publication"

    async def gate(operation_id, phase, **kwargs):
        if operation_id == key and phase == "thread.creation.prepared":
            entered.set()
            await release.wait()
        await observe(operation_id, phase, **kwargs)

    async def stop(session, thread):
        stopping.set()
        await original_stop(session, thread)

    async def create(creation_key):
        with container.thread_initial_execution_service._factory.for_owner_session(session_id) as owner:
            return await owner.create(
                idempotency_key=creation_key, session_id=session_id, thread_id=None,
                delegation_id=creation_key, initial_state="running", artifact_manifest={},
                collaboration_member={"role": "delegated_subagent", "subagent_type": "general-purpose", "title": "归档竞争"},
                session_metadata={
                    "graph_binding": json.loads(source.graph_binding),
                    "capability_profile": json.loads(source.capability_profile),
                    "task_seed": json.loads(source.task_seed),
                    "task_reference": {"parent_session_id": session_id, "parent_thread_id": parent_id,
                                       "delegation_id": creation_key},
                },
            )

    async def archive(archived):
        selection = await sessions.thread_selection(session_id, parent_id)
        return await sessions.set_thread_archived(session_id, parent_id, ThreadArchiveRequest(
            archived=archived, operation_id=create_prefixed_id("op"),
            expected_session_node_revision=selection.session_node_revision,
            expected_thread_catalog_revision=selection.thread_catalog_revision,
        ))

    monkeypatch.setattr(thread_creation, "observe_phase", gate)
    monkeypatch.setattr(sessions, "stop_for_archive", stop)
    gateway = set_current_gateway_id(create_prefixed_id("gateway"))
    actor = set_current_navigation_actor("user:archive-delegation")
    task = asyncio.create_task(create(key))
    try:
        reached = asyncio.create_task(entered.wait())
        try:
            done, _ = await asyncio.wait((reached, task), timeout=5, return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                task.result()
            assert reached in done
        finally:
            reached.cancel()
            await asyncio.gather(reached, return_exceptions=True)
        if interrupted:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        result = await archive(True)
        assert result.operation.state == "running"
        await asyncio.wait_for(stopping.wait(), 5)
        if not interrupted:
            with pytest.raises(SessionArchiveConflictError, match="正在归档"):
                await create("archive-blocked-delegation")
            with pytest.raises(SessionArchiveConflictError, match="等待 Thread 归档"):
                await sessions.path_resolver.delete_subtree(
                    idempotency_key="delete-during-thread-archive", root_node_id=session_id,
                )
            release.set()
            with pytest.raises(SessionArchiveConflictError, match="正在归档"):
                await task
        async with asyncio.timeout(5):
            while (await sessions.thread_selection(session_id, parent_id)).archived_at is None:
                await asyncio.sleep(0.01)
        original = store.get_thread_creation_record(key)
        assert original.state == "aborted"
        assert {row.thread_id for row in store.list_child_thread_rows()} == {parent_id}
        assert [row.creation_idempotency_key for row in store.list_initial_execution_intents()] == [
            intent.creation_idempotency_key,
        ]
        assert (await archive(False)).operation.state == "committed"
        with pytest.raises(RuntimeError, match="已取消"):
            await create(key)
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await sessions.close_thread_archives()
        reset_current_navigation_actor(actor)
        reset_current_gateway_id(gateway)


@pytest.mark.parametrize("fault", ["stop", "progress_write", "terminal_ack"])
async def test_thread_archival_keeps_original_admission_until_stop_settles(
    startup_container: AppContainer,
    published_intent: tuple[SessionControlStore, ThreadExecutionIntent],
    fault: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, intent = published_intent
    sessions = startup_container.session_service
    session_id, thread_id = intent.session_id, intent.thread_id
    release = asyncio.Event()
    progress = Event()
    update = SessionControlStore.update_thread_archive
    stop_count = 0

    async def blocked_stop(_session_id: str, _thread_id: str | None) -> None:
        nonlocal stop_count
        stop_count += 1
        await release.wait()
        if fault != "terminal_ack":
            raise RuntimeError("注入原停止失败")

    def observe_progress(self, sequence: int, *, state: str, error_detail: str | None = None) -> None:
        if state == "running" and fault == "progress_write":
            progress.set()
            raise sqlite3.OperationalError("注入收尾进度写入失败")
        update(self, sequence, state=state, error_detail=error_detail)
        if state == "running":
            progress.set()
        if state == "committed" and fault == "terminal_ack":
            raise sqlite3.OperationalError("注入归档提交确认丢失")

    monkeypatch.setattr(archive_stop, "STOP_CONFIRMATION_SECONDS", 0)
    monkeypatch.setattr(sessions, "stop_for_archive", blocked_stop)
    monkeypatch.setattr(SessionControlStore, "update_thread_archive", observe_progress)
    selected = await sessions.thread_selection(session_id, thread_id)
    request = ThreadArchiveRequest(
        archived=True, operation_id=create_prefixed_id("op"),
        expected_session_node_revision=selected.session_node_revision,
        expected_thread_catalog_revision=selected.thread_catalog_revision,
    )
    gateway = set_current_gateway_id(create_prefixed_id("gateway"))
    actor = set_current_navigation_actor("user:archive-stop-test")
    try:
        original = await sessions.set_thread_archived(session_id, thread_id, request)
        assert original.operation.state == "running"
        assert await asyncio.to_thread(progress.wait, 5)
        pending = await sessions.thread_selection(session_id, thread_id)
        assert pending.archived_at is None
        assert pending.thread_archive_operation is not None
        assert pending.thread_archive_operation.state == "running"
        if fault != "progress_write":
            assert "停止未完成" in (pending.thread_archive_operation.error_detail or "")
        with pytest.raises(SessionArchiveConflictError):
            sessions.assert_new_work(session_id, thread_id)
        release.set()
        async with asyncio.timeout(5):
            while True:
                settled = await sessions.set_thread_archived(session_id, thread_id, request)
                if settled.operation.state != "running":
                    break
                await asyncio.sleep(0.01)
        replay = await sessions.set_thread_archived(session_id, thread_id, request)
        assert replay.operation == settled.operation
        assert stop_count == 1
        if fault == "terminal_ack":
            assert replay.operation.state == "committed"
            assert replay.selection.archived_at is not None
        else:
            assert replay.operation.state == "rejected"
            assert replay.operation.error_detail == "注入原停止失败"
            assert replay.selection.archived_at is None
            sessions.assert_new_work(session_id, thread_id)
    finally:
        release.set()
        await sessions.close_thread_archives()
        reset_current_navigation_actor(actor)
        reset_current_gateway_id(gateway)
