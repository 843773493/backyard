import asyncio
import threading
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import pytest

from app.abstractions.execution_queue import QueuedModelWait
from app.agents.model_retry_policy import ModelCooldowns
from app.core.job_event_bus import JobEventBus
from app.domain.itemized.execution_admission import TurnExecutionIdentity
from app.domain.itemized.execution_queue import ExecutionQueueInput
from app.runtime.provider_errors import ProviderFailure
from app.schemas.internal_v2.common import JobStatus, MessageRole
from app.schemas.internal_v2.message import MessageDTO
from app.schemas.internal_v2.pending_request import (
    PendingRequestControl,
    PendingRequestDTO,
)
from app.services.business.job.service import (
    JobAdmissionClosedError,
    JobService,
)
from app.services.business.message_service import MessageService
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.orchestration.execution_queue import ExecutionQueueService
from tests.support.message_service import build_message_service


@pytest.fixture
def pending_input_owner(tmp_path) -> MessageService:
    sessions_dir = tmp_path / "sessions"
    return build_message_service(sessions_dir, checkpointer=RolloutCheckpointSaver(sessions_dir=sessions_dir), workspace_root=tmp_path)


@pytest.fixture
def request_factory(pending_input_owner):
    return partial(_request, input_owner=pending_input_owner)


@pytest.fixture
def store_factory(pending_input_owner):
    def make(sessions_dir):
        return ExecutionQueueService(sessions_dir=sessions_dir, owner=pending_input_owner._checkpointer, input_reader=lambda reference: pending_input_owner.accepted_job_message(reference))
    return make


class _UnusedExecutor:
    async def run(self, job):
        raise AssertionError(f"恢复待处理消息不应执行 Job: {job.job_id}")


class _PendingTask:
    def done(self) -> bool:
        return False

    def add_done_callback(self, _callback) -> None:
        return None


def _service(sessions_dir: Path, session_lifecycle_guard, input_owner: MessageService) -> JobService:
    return JobService(
        job_event_bus=JobEventBus(),
        job_executor=_UnusedExecutor(),
        execution_queue_service=ExecutionQueueService(sessions_dir=sessions_dir, owner=input_owner._checkpointer, input_reader=lambda reference: input_owner.accepted_job_message(reference)),
        session_lifecycle_guard=session_lifecycle_guard,
        input_owner=input_owner,
        terminal_status_writer=input_owner._checkpointer,
    )


def _prevent_background_execution(
    service: JobService,
    monkeypatch: pytest.MonkeyPatch,
    started_jobs: list[str] | None = None,
) -> None:
    def fake_start(job) -> None:
        if started_jobs is not None:
            started_jobs.append(job.job_id)
        job.task = _PendingTask()

    monkeypatch.setattr(service, "_start_job_task", fake_start)


async def _assert_delete_waits_for_preparation(service: JobService, session_id: str) -> None:
    """取消中的恢复仍保护原存储窗口；删除可排队，不能提前触碰存储。"""
    entered = asyncio.Event()

    async def delete_storage() -> None:
        entered.set()

    deletion = asyncio.create_task(service.run_session_control_operation(session_id, delete_storage, deadline=asyncio.get_running_loop().time() + 30))
    try:
        async def closed() -> None:
            while (session_id, None) not in service._closed_scopes:
                if deletion.done():
                    await deletion
                await asyncio.sleep(0)

        await asyncio.wait_for(closed(), timeout=3)
        assert not deletion.done()
        assert not entered.is_set()
        assert service.has_session_preparation(session_id)
    finally:
        deletion.cancel()
        await asyncio.gather(deletion, return_exceptions=True)
    assert (session_id, None) not in service._closed_scopes


def _request(
    session_id: str,
    *,
    input_owner: MessageService,
    job_id: str,
    message_id: str,
    sequence: int,
    gateway_id: str | None = "gateway_test",
    request_id: str | None = "request_test",
) -> PendingRequestDTO:
    now = datetime.now(UTC)
    execution_binding = TurnExecutionIdentity(
        job_id=job_id,
        turn_id=f"turn_{job_id}",
        admission_idempotency_key=f"admission_{job_id}",
    )
    request = PendingRequestDTO(
        job_id=job_id,
        execution_binding=execution_binding,
        message_id=message_id,
        session_id=session_id,
        thread_id=input_owner._resolve_main_thread_id(session_id),
        turn_id=execution_binding.turn_id,
        content=message_id,
        queue_dispatch_policy="after_execution",
        enqueue_sequence=sequence,
        position=sequence - 1,
        agent_id="default",
        message_created_at=now.isoformat(),
        created_at=now,
        updated_at=now,
        snapshot_version=1,
        gateway_id=gateway_id,
        request_id=request_id,
    )
    input_owner.accept_user_message(MessageDTO(
        message_id=message_id, session_id=session_id, thread_id=request.thread_id,
        role=MessageRole.user, content=message_id, created_at=now, updated_at=now,
    ), execution_identity=execution_binding, queue_input=ExecutionQueueInput(
        execution_binding=execution_binding, message_id=message_id, agent_id="default", model_plan_id="default",
        queue_dispatch_policy="after_execution", gateway_id=gateway_id, request_id=request_id, created_at=now.isoformat(),
    ))
    reference = PendingRequestControl.model_validate(
        request.model_dump(include=set(PendingRequestControl.model_fields))
    )
    message = input_owner.accepted_job_message(reference)
    return request.model_copy(update={"message_created_at": message.created_at.isoformat(), "message_metadata": {**message.metadata, "backyard_model_plan_id": "default"}})


@pytest.mark.asyncio
@pytest.mark.parametrize("conflicting_identity", [False, True])
async def test_loaded_queue_reuses_input_and_still_checks_job_identity(
    conflicting_identity, tmp_path, monkeypatch, session_bundle_factory,
    request_factory, pending_input_owner, session_lifecycle_guard,
) -> None:
    session_id = "ses_019c018e721e70b38f769ca61010e13a"
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, session_id)
    requests = [request_factory(
        session_id, job_id=f"job_{index}", message_id=f"msg_{index}", sequence=index,
    ) for index in (1, 2)]
    service = _service(sessions_dir, session_lifecycle_guard, pending_input_owner)
    _prevent_background_execution(service, monkeypatch)
    store = service._pending_requests.execution_queue
    reader = store._input_reader
    reads = []
    thread_id = requests[0].thread_id

    def read(reference):
        reads.append(reference.message_id)
        return reader(reference)

    monkeypatch.setattr(store, "_input_reader", read)
    try:
        await service.start_restored_executions(session_id, thread_id)
        assert reads == [request.message_id for request in requests]
        reads.clear()
        initial = await service.list_pending(session_id)
        assert reads == ["msg_2"]
        jobs = dict(service._jobs)
        queued = jobs[requests[1].job_id]
        reads.clear()
        if conflicting_identity:
            queued.message_id = "different-message"
            with pytest.raises(RuntimeError, match="identity 冲突"):
                await service._refresh_pending(session_id)
        else:
            await service._refresh_pending(session_id)
            assert reads == []
            refreshed = await service.list_pending(session_id)
            assert refreshed.active_job_id == initial.active_job_id == requests[0].job_id
            assert [request.message_id for request in refreshed.requests] == [requests[1].message_id]
            assert all(service._jobs[key] is job for key, job in jobs.items())
            assert reads == ["msg_2"]
    finally:
        for job in service._jobs.values():
            if job.queue_claim is not None:
                await job.queue_claim.close()


@pytest.mark.asyncio
async def test_job_service_restores_only_messages_still_in_queue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_bundle_factory,
    request_factory, store_factory, pending_input_owner,
    session_lifecycle_guard,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, "ses_019c018e721e70b38f769ca61010e13a")
    _ = [
            request_factory(
                "ses_019c018e721e70b38f769ca61010e13a",
                job_id="job_first",
                message_id="msg_first",
                sequence=1,
            ),
            request_factory(
                "ses_019c018e721e70b38f769ca61010e13a",
                job_id="job_second",
                message_id="msg_second",
                sequence=2,
            ),
        ]

    service = _service(sessions_dir, session_lifecycle_guard=session_lifecycle_guard, input_owner=pending_input_owner)
    started_jobs: list[str] = []
    _prevent_background_execution(service, monkeypatch, started_jobs)
    thread_id = pending_input_owner._resolve_main_thread_id("ses_019c018e721e70b38f769ca61010e13a")

    await service.start_restored_executions("ses_019c018e721e70b38f769ca61010e13a", thread_id)
    restored = await service.list_pending("ses_019c018e721e70b38f769ca61010e13a")

    assert restored.active_job_id == "job_first"
    assert [item.message_id for item in restored.requests] == ["msg_second"]
    assert restored.requests[0].status == "queued"
    assert started_jobs == ["job_first"]


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["refresh_pending", "start_restored_executions", "notify_execution_boundary"])
async def test_cancelled_pending_restore_settles_worker_before_session_delete(
    entrypoint: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_bundle_factory,
    request_factory,
    store_factory,
    pending_input_owner,
    session_lifecycle_guard,
) -> None:
    session_id = "ses_019c018e721e70b38f769ca61010e13a"
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, session_id)
    record = request_factory(session_id, job_id="job_restore", message_id="msg_restore", sequence=1)
    thread_id = record.thread_id
    service = _service(sessions_dir, session_lifecycle_guard, pending_input_owner)
    async def do_nothing(*_args, **_kwargs):
        return None

    monkeypatch.setattr(service, "_dispatch_next_queued_execution", do_nothing)
    started = threading.Event()
    release = threading.Event()
    original = pending_input_owner.accepted_job_message

    def blocked_snapshot(*args, **kwargs):
        started.set()
        if not release.wait(timeout=10):
            raise TimeoutError("测试未释放 pending restore worker")
        return original(*args, **kwargs)

    monkeypatch.setattr(pending_input_owner, "accepted_job_message", blocked_snapshot)
    if entrypoint == "refresh_pending":
        operation = service._refresh_pending(session_id)
    elif entrypoint == "start_restored_executions":
        operation = service.start_restored_executions(session_id, thread_id)
    else:
        operation = service.notify_execution_boundary(
            session_id,
            "execution_finished",
            thread_id=record.thread_id,
            execution_id=pending_input_owner.execution_admission_for_job(session_id, thread_id=record.thread_id, job_id="job_restore").execution_id,
        )
    restore = asyncio.create_task(operation)
    assert await asyncio.to_thread(started.wait, 5)
    restore.cancel()

    try:
        await _assert_delete_waits_for_preparation(service, session_id)
        assert not restore.done()
    finally:
        release.set()

    with pytest.raises(asyncio.CancelledError):
        await restore
    restored = await service.list_pending(session_id)
    assert [item.job_id for item in restored.requests] == ["job_restore"]
    assert [item.job_id for item in (await service.list_pending(session_id)).requests] == ["job_restore"]
    assert await service.run_session_control_operation(session_id, lambda: asyncio.sleep(0, result="deleted"), deadline=asyncio.get_running_loop().time() + 30) == "deleted"


@pytest.mark.asyncio
@pytest.mark.parametrize("persist_stage", ["load_projection", "before_dispatch"])
async def test_cancelled_restore_finishes_queue_persistence_and_launch(
    persist_stage: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_bundle_factory,
    request_factory,
    store_factory,
    pending_input_owner,
    session_lifecycle_guard,
) -> None:
    session_id = "ses_019c018e721e70b38f769ca61010e13a"
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, session_id)
    store = store_factory(sessions_dir)
    _ = [request_factory(
        session_id, job_id="job_restore", message_id="msg_restore", sequence=1,
    )]
    service = _service(sessions_dir, session_lifecycle_guard, pending_input_owner)
    started_jobs: list[str] = []
    _prevent_background_execution(service, monkeypatch, started_jobs)
    reached = asyncio.Event()
    release = asyncio.Event()
    original_load = service._load_pending_records
    original_dispatch = service._dispatch_next_queued_execution

    async def blocked_dispatch(*args, **kwargs):
        if persist_stage == "before_dispatch":
            reached.set()
            await release.wait()
        return await original_dispatch(*args, **kwargs)

    async def blocked_load(*args, **kwargs):
        if persist_stage == "load_projection":
            reached.set()
            await release.wait()
        return await original_load(*args, **kwargs)

    monkeypatch.setattr(service, "_dispatch_next_queued_execution", blocked_dispatch)
    monkeypatch.setattr(service, "_load_pending_records", blocked_load)
    thread_id = pending_input_owner._resolve_main_thread_id(session_id)
    restore = asyncio.create_task(service.start_restored_executions(session_id, thread_id))
    try:
        await asyncio.wait_for(reached.wait(), timeout=5)
        restore.cancel()
        await asyncio.sleep(0)
        restore.cancel()
        await _assert_delete_waits_for_preparation(service, session_id)
        assert not restore.done()
        assert started_jobs == []
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await restore
    snapshot = await service.list_pending(session_id)
    assert snapshot.active_job_id == "job_restore"
    assert snapshot.requests == []
    assert started_jobs == ["job_restore"]
    assert (await store.load(session_id, thread_id=pending_input_owner._resolve_main_thread_id(session_id))).records == ()


@pytest.mark.asyncio
async def test_failed_canonical_restore_keeps_pending_available_for_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_bundle_factory,
    request_factory,
    store_factory,
    pending_input_owner,
    session_lifecycle_guard,
) -> None:
    session_id = "ses_019c018e721e70b38f769ca61010e13a"
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, session_id)
    store = store_factory(sessions_dir)
    _ = [request_factory(
        session_id, job_id="job_restore", message_id="msg_restore", sequence=1,
    )]
    service = _service(sessions_dir, session_lifecycle_guard, pending_input_owner)
    started_jobs: list[str] = []
    _prevent_background_execution(service, monkeypatch, started_jobs)
    original = pending_input_owner._checkpointer.execution_queue_snapshot
    fail = True

    def fail_once(*args, **kwargs):
        nonlocal fail
        if fail:
            fail = False
            raise OSError("canonical queue 读取失败")
        return original(*args, **kwargs)

    monkeypatch.setattr(pending_input_owner._checkpointer, "execution_queue_snapshot", fail_once)
    with pytest.raises(OSError, match="artifact=execution_queue") as captured:
        await service.list_pending(session_id)
    assert str(captured.value.__cause__) == "canonical queue 读取失败"
    assert started_jobs == []
    assert [item.cursor.admission.job_id for item in (await store.load(session_id, thread_id=pending_input_owner._resolve_main_thread_id(session_id))).records] == ["job_restore"]
    await service.start_restored_executions(session_id, pending_input_owner._resolve_main_thread_id(session_id))
    restored = await service.list_pending(session_id)
    assert restored.active_job_id == "job_restore"
    assert restored.requests == []
    assert started_jobs == ["job_restore"]


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["start_restored_executions", "notify_execution_boundary"])
async def test_closed_admission_allows_existing_pending_restore_but_rejects_new_requests(
    entrypoint: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_bundle_factory,
    request_factory,
    store_factory,
    pending_input_owner,
    session_lifecycle_guard,
) -> None:
    session_id = "ses_019c018e721e70b38f769ca61010e13a"
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, session_id)
    request_factory(session_id, job_id="job_restore", message_id="msg_restore", sequence=1)
    service = _service(sessions_dir, session_lifecycle_guard, pending_input_owner)
    thread_id = pending_input_owner._resolve_main_thread_id(session_id)

    async def do_nothing(*_args, **_kwargs):
        return None

    monkeypatch.setattr(service, "_dispatch_next_queued_execution", do_nothing)
    service.close_admission()

    if entrypoint == "start_restored_executions":
        assert await service.start_restored_executions(session_id, thread_id) == 0
        assert service._jobs["job_restore"].status == JobStatus.queued
    else:
        snapshot = await service.notify_execution_boundary(
            session_id,
            "execution_finished",
            thread_id=thread_id,
            execution_id=pending_input_owner.execution_admission_for_job(session_id, thread_id=thread_id, job_id="job_restore").execution_id,
        )
        assert [item.job_id for item in snapshot.requests] == ["job_restore"]

    assert [item.job_id for item in (await service.list_pending(session_id)).requests] == ["job_restore"]
    with pytest.raises(JobAdmissionClosedError):
        await service.start_job(
            session_id,
            "new message",
            thread_id=thread_id,
            message_id="msg_new",
            message_created_at="2026-07-17T00:00:01+00:00",
        )


@pytest.mark.asyncio
async def test_queue_cooldown_expiring_during_drain_resumes_original_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_bundle_factory,
    request_factory, store_factory, pending_input_owner, session_lifecycle_guard,
) -> None:
    session_id = "ses_019c018e721e70b38f769ca61010e13a"
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, session_id)
    request_factory(session_id, job_id="job_restore", message_id="msg_restore", sequence=1)
    service = _service(sessions_dir, session_lifecycle_guard, pending_input_owner)
    started_jobs: list[str] = []
    _prevent_background_execution(service, monkeypatch, started_jobs)
    attempts: list[str] = []

    async def retry_delay(queued: ExecutionQueueInput) -> QueuedModelWait | None:
        attempts.append(queued.message_id)
        return QueuedModelWait(0.15) if len(attempts) == 1 else None

    monkeypatch.setattr(service, "_model_queue_wait", retry_delay)
    await service.start_restored_executions(session_id, pending_input_owner._resolve_main_thread_id(session_id))
    pending = await service.list_pending(session_id)
    assert pending.active_job_id is None
    assert [request.waiting_reason for request in pending.requests] == ["等待模型恢复"]

    service.close_admission()
    await asyncio.sleep(0.2)
    assert started_jobs == []
    assert [record.cursor.admission.job_id for record in (await store_factory(sessions_dir).load(session_id, thread_id=pending_input_owner._resolve_main_thread_id(session_id))).records] == ["job_restore"]

    service.open_admission()
    async with asyncio.timeout(3):
        while not started_jobs:
            await asyncio.sleep(0.01)
    assert started_jobs == ["job_restore"]
    assert attempts == ["msg_restore", "msg_restore"]


@pytest.mark.asyncio
async def test_shared_model_recovery_wakes_only_waiting_queue_heads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_bundle_factory,
    request_factory, pending_input_owner, session_lifecycle_guard,
) -> None:
    session_id = "ses_019c018e721e70b38f769ca61010e13a"
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, session_id)
    request_factory(session_id, job_id="job_wait", message_id="msg_wait", sequence=1)
    service = _service(sessions_dir, session_lifecycle_guard, pending_input_owner)
    started: list[str] = []
    _prevent_background_execution(service, monkeypatch, started)
    now = 100.0
    cooldowns = ModelCooldowns(lambda: now)
    model = cooldowns.for_identity("primary")
    model.settle(model.admit(), accepted=False, started_at=now, failure=ProviderFailure("transient"))
    before_probe = cooldowns.plan_queue_wait(["primary"])
    assert before_probe and before_probe.retry_at is not None
    now += before_probe.delay
    probe = model.admit()
    unrelated = cooldowns.for_identity("unrelated")
    unrelated.settle(unrelated.admit(), accepted=False, started_at=now, failure=ProviderFailure("transient"))
    async def wait(_input):
        return cooldowns.plan_queue_wait(["primary"])

    monkeypatch.setattr(service, "_model_queue_wait", wait)
    await service.start_restored_executions(session_id, pending_input_owner._resolve_main_thread_id(session_id))
    waiting, = (await service.list_pending(session_id)).requests
    assert waiting.model_wait is not None and waiting.model_wait.retry_at is None
    assert started == []
    model.settle(probe, accepted=True, started_at=now, failure=ProviderFailure("default"))
    async with asyncio.timeout(0.7):
        while not started:
            await asyncio.sleep(0.01)
    assert started == ["job_wait"]
    assert unrelated.deferred() is not None


@pytest.mark.asyncio
async def test_removing_head_during_model_cooldown_check_rechecks_next_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_bundle_factory,
    request_factory, pending_input_owner, session_lifecycle_guard, empty_workspace_scope,
) -> None:
    session_id = "ses_019c018e721e70b38f769ca61010e13a"
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, session_id)
    request_factory(session_id, job_id="job_first", message_id="msg_first", sequence=1)
    request_factory(session_id, job_id="job_next", message_id="msg_next", sequence=2)
    service = _service(sessions_dir, session_lifecycle_guard, pending_input_owner)
    started_jobs: list[str] = []
    _prevent_background_execution(service, monkeypatch, started_jobs)
    checking_first = asyncio.Event()
    finish_check = asyncio.Event()

    async def retry_delay(queued: ExecutionQueueInput) -> QueuedModelWait | None:
        if queued.message_id == "msg_first":
            checking_first.set()
            await finish_check.wait()
            return None
        return QueuedModelWait(30)

    monkeypatch.setattr(service, "_model_queue_wait", retry_delay)
    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        tasks.create_task(service.start_restored_executions(session_id, pending_input_owner._resolve_main_thread_id(session_id)))
        await checking_first.wait()
        removed = tasks.create_task(service.remove_pending(session_id, "msg_first"))
        while any(item.job_id == "job_first" for item in (await service.list_pending(session_id)).requests):
            await asyncio.sleep(0.01)
        finish_check.set()
    snapshot = removed.result()
    assert started_jobs == []
    assert snapshot.active_job_id is None
    assert [(item.job_id, item.waiting_reason) for item in snapshot.requests] == [("job_next", "等待模型恢复")]
    await service.shutdown()


@pytest.mark.asyncio
async def test_shutdown_preserves_unstarted_fifo_for_next_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_bundle_factory,
    request_factory, store_factory, pending_input_owner, session_lifecycle_guard, empty_workspace_scope,
) -> None:
    session_id = "ses_019c018e721e70b38f769ca61010e13a"
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, session_id)
    for sequence in range(1, 4):
        request_factory(session_id, job_id=f"job_{sequence}", message_id=f"msg_{sequence}", sequence=sequence)
    service = _service(sessions_dir, session_lifecycle_guard, pending_input_owner)
    started = asyncio.Event()

    async def hold_active_job(_job):
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(service._job_executor, "run", hold_active_job)
    await service.start_restored_executions(session_id, pending_input_owner._resolve_main_thread_id(session_id))
    await asyncio.wait_for(started.wait(), timeout=3)
    await service.shutdown()
    assert (await service.get("job_1")).status == JobStatus.cancelled
    remaining = await store_factory(sessions_dir).load(session_id, thread_id=pending_input_owner._resolve_main_thread_id(session_id))
    assert [(record.cursor.admission.job_id, record.phase) for record in remaining.records] == [
        ("job_2", "queued"), ("job_3", "queued"),
    ]

    restored = _service(sessions_dir, session_lifecycle_guard, pending_input_owner)
    started_jobs: list[str] = []
    _prevent_background_execution(restored, monkeypatch, started_jobs)
    await restored.start_restored_executions(session_id, pending_input_owner._resolve_main_thread_id(session_id))
    snapshot = await restored.list_pending(session_id)
    assert started_jobs == ["job_2"]
    assert snapshot.active_job_id == "job_2"
    assert [request.job_id for request in snapshot.requests] == ["job_3"]
    await restored._jobs["job_2"].queue_claim.close()


@pytest.mark.asyncio
async def test_restore_and_new_send_keep_one_session_fifo_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_bundle_factory,
    request_factory, store_factory, pending_input_owner,
    session_lifecycle_guard,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, "ses_019b8605a35b7fd6829e9dfec660d38c")
    _ = [
            request_factory(
                "ses_019b8605a35b7fd6829e9dfec660d38c",
                job_id="job_restored_first",
                message_id="msg_restored_first",
                sequence=1,
            )
        ]
    service = _service(sessions_dir, session_lifecycle_guard=session_lifecycle_guard, input_owner=pending_input_owner)
    started_jobs: list[str] = []
    _prevent_background_execution(service, monkeypatch, started_jobs)

    new_binding = service.reserve_user_execution_identity()
    new_created = datetime.now(UTC)
    new_thread = pending_input_owner._resolve_main_thread_id("ses_019b8605a35b7fd6829e9dfec660d38c")
    pending_input_owner.accept_user_message(MessageDTO(
        message_id="msg_new", session_id="ses_019b8605a35b7fd6829e9dfec660d38c", thread_id=new_thread,
        role=MessageRole.user, content="后发送", created_at=new_created, updated_at=new_created,
    ), execution_identity=new_binding, queue_input=ExecutionQueueInput(
        execution_binding=new_binding, message_id="msg_new", agent_id="default", model_plan_id="default",
        queue_dispatch_policy="after_execution", gateway_id=None, request_id=None, created_at=new_created.isoformat(),
    ))
    _snapshot, new_dispatch = await asyncio.gather(
        service.start_restored_executions("ses_019b8605a35b7fd6829e9dfec660d38c", new_thread),
        service.start_job(
            "ses_019b8605a35b7fd6829e9dfec660d38c",
            "后发送",
            thread_id=pending_input_owner._resolve_main_thread_id("ses_019b8605a35b7fd6829e9dfec660d38c"),
            message_id="msg_new",
            message_created_at=new_created.isoformat(),
            message_metadata={"backyard_model_plan_id": "default"},
            execution_binding=new_binding,
        ),
    )

    assert started_jobs == ["job_restored_first"]
    assert new_dispatch.job_status == "queued"
    assert (
        service._thread_current_job[("ses_019b8605a35b7fd6829e9dfec660d38c", pending_input_owner._resolve_main_thread_id("ses_019b8605a35b7fd6829e9dfec660d38c"))]
        == "job_restored_first"
    )
    assert service._pending_queue.queued_job_ids("ses_019b8605a35b7fd6829e9dfec660d38c") == (
        new_dispatch.job_id,
    )


@pytest.mark.asyncio
async def test_dispatch_removes_started_head_from_persistent_queue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_bundle_factory,
    request_factory, store_factory, pending_input_owner,
    session_lifecycle_guard,
) -> None:
    sessions_dir = tmp_path / "sessions"
    session_id = "ses_019c5edf70037e1791483733a8865f97"
    session_bundle_factory(sessions_dir, session_id)
    store = store_factory(sessions_dir)
    _ = [
            request_factory(
                session_id,
                job_id="job_started",
                message_id="msg_started",
                sequence=1,
            ),
        ]

    service = _service(sessions_dir, session_lifecycle_guard=session_lifecycle_guard, input_owner=pending_input_owner)
    started_jobs: list[str] = []
    _prevent_background_execution(service, monkeypatch, started_jobs)

    await service.start_restored_executions(session_id, pending_input_owner._resolve_main_thread_id(session_id))
    pending = await service.list_pending(session_id)

    assert pending.active_job_id == "job_started"
    assert pending.requests == []
    assert started_jobs == ["job_started"]
    assert (await store.load(session_id, thread_id=pending_input_owner._resolve_main_thread_id(session_id))).records == ()


@pytest.mark.asyncio
async def test_restored_pending_job_carries_persisted_gateway_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_bundle_factory,
    request_factory, store_factory, pending_input_owner,
    session_lifecycle_guard,
) -> None:
    """磁盘恢复的待处理 Job 必须沿用创建时持久化的真实 gateway_id。"""
    sessions_dir = tmp_path / "sessions"
    session_id = "ses_019b990a9cce734bbccc60ec5321f320"
    session_bundle_factory(sessions_dir, session_id)
    _ = [
            request_factory(
                session_id,
                job_id="job_head",
                message_id="msg_head",
                sequence=1,
                gateway_id="gateway_restored1234",
            ),
            request_factory(
                session_id,
                job_id="job_tail",
                message_id="msg_tail",
                sequence=2,
                gateway_id="gateway_restored1234",
            ),
        ]

    service = _service(sessions_dir, session_lifecycle_guard=session_lifecycle_guard, input_owner=pending_input_owner)
    _prevent_background_execution(service, monkeypatch)

    await service.start_restored_executions(session_id, pending_input_owner._resolve_main_thread_id(session_id))
    restored = await service.list_pending(session_id)

    assert restored.active_job_id == "job_head"
    assert service._jobs["job_head"].gateway_id == "gateway_restored1234"
    assert service._jobs["job_tail"].gateway_id == "gateway_restored1234"


@pytest.mark.asyncio
async def test_restored_pending_job_carries_persisted_request_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_bundle_factory,
    request_factory, store_factory, pending_input_owner,
    session_lifecycle_guard,
) -> None:
    """磁盘恢复的待处理 Job 必须沿用创建请求的权威 request_id，不补造第二个。"""
    sessions_dir = tmp_path / "sessions"
    session_id = "ses_00000000f00070008000000000a1b2c3"
    session_bundle_factory(sessions_dir, session_id)
    _ = [
            request_factory(
                session_id,
                job_id="job_head",
                message_id="msg_head",
                sequence=1,
                request_id="request_restored1234",
            ),
        ]

    service = _service(sessions_dir, session_lifecycle_guard=session_lifecycle_guard, input_owner=pending_input_owner)
    _prevent_background_execution(service, monkeypatch)

    await service.start_restored_executions(session_id, pending_input_owner._resolve_main_thread_id(session_id))
    restored = await service.list_pending(session_id)

    assert restored.active_job_id == "job_head"
    assert service._jobs["job_head"].request_id == "request_restored1234"


@pytest.mark.asyncio
async def test_restore_discards_reference_after_canonical_cancel_before_queue_save(
    tmp_path, monkeypatch, session_bundle_factory, session_lifecycle_guard,
    request_factory, store_factory, pending_input_owner,
):
    """模拟终态先落盘、调度文件尚未删除引用时进程退出。"""
    sessions_dir = tmp_path / "sessions"
    session_id = "ses_019b990a9cce734bbccc60ec5321f320"
    session_bundle_factory(sessions_dir, session_id)
    cancelled = request_factory(session_id, job_id="job_cancelled", message_id="msg_cancelled", sequence=1)
    successor = request_factory(session_id, job_id="job_successor", message_id="msg_successor", sequence=2)
    store = store_factory(sessions_dir)
    _ = [cancelled, successor]
    assert pending_input_owner._checkpointer.mark_job_terminal_status(
        session_id=session_id, thread_id=cancelled.thread_id, job_id=cancelled.job_id, status="cancelled",
    )
    restarted_owner = build_message_service(sessions_dir, checkpointer=RolloutCheckpointSaver(sessions_dir=sessions_dir), workspace_root=tmp_path)
    service = _service(sessions_dir, session_lifecycle_guard, restarted_owner)
    started = []
    _prevent_background_execution(service, monkeypatch, started)
    await service.start_restored_executions(session_id, pending_input_owner._resolve_main_thread_id(session_id))
    snapshot = await service.list_pending(session_id)
    assert started == [successor.job_id]
    assert service._jobs[successor.job_id].message == successor.content
    assert snapshot.active_job_id == successor.job_id and snapshot.requests == []
    assert (await store.load(session_id, thread_id=cancelled.thread_id)).records == ()
    assert restarted_owner._checkpointer.accepted_user_message(
        session_id, thread_id=cancelled.thread_id, job_id=cancelled.job_id, message_id=cancelled.message_id,
    )[1].content == cancelled.content


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["load_projection", "dispatch_projection", "task_start"])
async def test_restore_retries_hard_error_without_reloading_fifo(
    failure, tmp_path, monkeypatch, session_bundle_factory,
    request_factory, store_factory, pending_input_owner, session_lifecycle_guard,
) -> None:
    session_id = "ses_019c018e721e70b38f769ca61010e13a"
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, session_id)
    store = store_factory(sessions_dir)
    records = [request_factory(
        session_id, job_id=f"job_{index}", message_id=f"msg_{index}", sequence=index,
    ) for index in (1, 2)]
    _ = records
    service = _service(sessions_dir, session_lifecycle_guard, pending_input_owner)
    started: list[str] = []
    _prevent_background_execution(service, monkeypatch, started)
    original_snapshot = service._existing_dispatch_snapshot
    original_load = service._load_pending_records
    original_start = service._start_job_task
    snapshot_calls = 0

    async def dispatch_snapshot(job, *, version):
        nonlocal snapshot_calls
        snapshot_calls += 1
        if failure == "dispatch_projection" and snapshot_calls == 1:
            raise OSError("injected pending snapshot failure")
        return await original_snapshot(job, version=version)

    async def fail_load_once(*args, **kwargs):
        monkeypatch.setattr(service, "_load_pending_records", original_load)
        raise OSError("injected pending load failure")

    def fail_start_once(job):
        monkeypatch.setattr(service, "_start_job_task", original_start)
        raise OSError("injected pending task failure")

    monkeypatch.setattr(service, "_existing_dispatch_snapshot", dispatch_snapshot)
    if failure == "load_projection":
        monkeypatch.setattr(service, "_load_pending_records", fail_load_once)
    if failure == "task_start":
        monkeypatch.setattr(service, "_start_job_task", fail_start_once)
    with pytest.raises(OSError, match="injected pending"):
        await service.start_restored_executions(session_id, pending_input_owner._resolve_main_thread_id(session_id))
    original_jobs = dict(service._jobs)
    assert started == []
    await service.start_restored_executions(session_id, pending_input_owner._resolve_main_thread_id(session_id))
    restored = await service.list_pending(session_id)
    assert restored.active_job_id == records[0].job_id
    assert [item.job_id for item in restored.requests] == [records[1].job_id]
    assert started == [records[0].job_id]
    assert all(service._jobs[key] is job for key, job in original_jobs.items())
    assert service._jobs[records[0].job_id].execution_binding == records[0].execution_binding
    assert [item.input.message_id for item in (await store.load(session_id, thread_id=records[0].thread_id)).records] == [records[1].message_id]
    snapshot_count = snapshot_calls
    assert (await service.list_pending(session_id)).active_job_id == records[0].job_id
    assert started == [records[0].job_id]
    assert snapshot_calls == snapshot_count
    assert service._jobs[records[0].job_id].queue_record.claim_generation == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["dispatch_projection", "task_start"])
async def test_loaded_dispatch_retries_original_active_slot_once(
    failure, tmp_path, monkeypatch, session_bundle_factory,
    request_factory, store_factory, pending_input_owner, session_lifecycle_guard,
) -> None:
    from app.services.business.job.lifecycle import transition_job_status

    session_id = "ses_019c018e721e70b38f769ca61010e13a"
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, session_id)
    store = store_factory(sessions_dir)
    records = [request_factory(
        session_id, job_id=f"job_{index}", message_id=f"msg_{index}", sequence=index,
    ) for index in (1, 2, 3)]
    _ = records
    service = _service(sessions_dir, session_lifecycle_guard, pending_input_owner)
    started: list[str] = []
    _prevent_background_execution(service, monkeypatch, started)
    await service.start_restored_executions(session_id, pending_input_owner._resolve_main_thread_id(session_id))
    original_jobs = dict(service._jobs)
    first_job = service._jobs[records[0].job_id]
    assert pending_input_owner._checkpointer.mark_job_terminal_status(
        session_id=session_id, thread_id=first_job.thread_id, job_id=first_job.job_id, status="cancelled")
    transition_job_status(first_job, JobStatus.cancelled)
    original_snapshot = service._existing_dispatch_snapshot
    original_start = service._start_job_task

    async def fail_snapshot_once(job, *, version):
        monkeypatch.setattr(service, "_existing_dispatch_snapshot", original_snapshot)
        raise OSError("injected pending snapshot failure")

    def fail_start_once(job):
        monkeypatch.setattr(service, "_start_job_task", original_start)
        raise OSError("injected pending task failure")

    if failure == "dispatch_projection":
        monkeypatch.setattr(service, "_existing_dispatch_snapshot", fail_snapshot_once)
    else:
        monkeypatch.setattr(service, "_start_job_task", fail_start_once)
    with pytest.raises(OSError, match="injected pending"):
        await service._dispatch_after_execution(first_job)
    assert started == [records[0].job_id]
    results = await asyncio.gather(*(
        service.notify_execution_boundary(session_id, "execution_finished", thread_id=records[0].thread_id,
            execution_id=first_job.queue_record.cursor.admission.execution_id)
        for _ in range(3)
    ))
    assert all(result.active_job_id == records[1].job_id for result in results)
    assert all([item.job_id for item in result.requests] == [records[2].job_id] for result in results)
    assert started == [records[0].job_id, records[1].job_id]
    assert all(service._jobs[key] is job for key, job in original_jobs.items())
    assert [item.input.message_id for item in (await store.load(session_id, thread_id=records[0].thread_id)).records] == [records[2].message_id]
