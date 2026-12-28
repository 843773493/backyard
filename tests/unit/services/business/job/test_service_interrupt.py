from __future__ import annotations

import asyncio
import contextvars
import sqlite3
from contextlib import AsyncExitStack, aclosing, nullcontext
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, call

import pytest
from backyard_plugin_sdk.request_context import (
    get_current_request_id,
    reset_current_request_id,
    set_current_request_id,
)
from langchain_core.runnables import RunnableLambda

from app.core.execution_identity import (
    get_current_gateway_id,
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.core.job_event_bus import JobEventBus
from app.core.path_utils import get_session_path_resolver
from app.domain.itemized.execution_queue import ExecutionQueueInput
from app.schemas.internal_v2.common import ControlAction, JobStatus, MessageRole
from app.schemas.internal_v2.job import JobControlRequest
from app.schemas.internal_v2.message import MessageDTO
from app.schemas.internal_v2.turn import TurnHistoryLoadRequest
from app.services.business.job.lifecycle import transition_job_status
from app.services.business.job.service import JobDrainBlocker, JobService, JobState
from app.services.infrastructure.rollout_context.checkpoint.reader import (
    RolloutContextReader,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_history.reader import RolloutHistoryReader
from app.services.orchestration.execution_queue import ExecutionQueueService
from tests.support.job_thread_fixture import (
    job_fixture_execution_binding,
    job_fixture_thread_id,
)
from tests.support.message_service import build_message_service


class _DummyJobExecutor:
    async def run(self, job):
        return "ok"


def create_job_service(session_lifecycle_guard, *, job_service_factory) -> JobService:
    return job_service_factory(
        job_event_bus=JobEventBus(),
        job_executor=_DummyJobExecutor(),
        session_lifecycle_guard=session_lifecycle_guard,
    )


async def test_thread_pause_waits_for_inflight_input_admission(job_service_factory, session_lifecycle_guard) -> None:
    service = create_job_service(session_lifecycle_guard, job_service_factory=job_service_factory)
    session_id = "session_pause_admission"
    thread_id = job_fixture_thread_id(session_id)
    entering = asyncio.Event()

    async def pause() -> None:
        entering.set()
        result = await service.control_thread_advancement(
            session_id, thread_id, action="pause", operation_id="c" * 32,
        )
        assert result.advancement_paused

    async with (
        asyncio.timeout(3), asyncio.TaskGroup() as tasks,
        service.thread_input_admission(session_id, thread_id),
    ):
        request = tasks.create_task(pause())
        await entering.wait()
        assert not request.done()
        assert not service.advancement_paused(session_id, thread_id)
    assert service.advancement_paused(session_id, thread_id)


class DummyTask:
    def __init__(self, done: bool = False):
        self._done = done
        self.cancel_called = False

    def done(self) -> bool:
        return self._done

    def cancel(self) -> None:
        self.cancel_called = True
        self._done = True


async def test_execution_observation_shares_one_projection_per_affected_thread(
    job_service_factory, session_lifecycle_guard, monkeypatch,
) -> None:
    service = create_job_service(session_lifecycle_guard, job_service_factory=job_service_factory)
    session = "session_observation"
    main, sibling = job_fixture_thread_id(session), job_fixture_thread_id("observation_sibling")
    pending = AsyncMock(wraps=service._pending_requests.list)
    monkeypatch.setattr(service._pending_requests, "list", pending)
    async with AsyncExitStack() as stack, asyncio.timeout(3):
        observers = [await stack.enter_async_context(aclosing(service.stream_thread_control(
            session, thread, admit=nullcontext,
        ))) for thread in (main, main, sibling)]
        left, right, _ = observers
        initial = await asyncio.gather(*(anext(source) for source in observers))
        for value, thread in zip(initial, (main, main, sibling), strict=True):
            assert value.thread_id == thread and value.state == "idle"
        await asyncio.gather(*(anext(source) for source in observers))
        assert pending.await_count == 2
        pending.assert_has_awaits([call(session, thread_id=main), call(session, thread_id=sibling)], any_order=True)
        pending.reset_mock()

        paused = await service.control_thread_advancement(session, main, action="pause")
        assert [value.state for value in await asyncio.gather(anext(left), anext(right))] == ["paused", "paused"]
        assert pending.await_args_list == [call(session, thread_id=main)]
        await left.aclose()

        pending.reset_mock()
        await service.control_thread_advancement(session, main, action="resume", expected_pause_id=paused.pause_id)
        assert (await anext(right)).state == "idle"
        assert pending.await_args_list == [call(session, thread_id=main)]
    assert not service._control_service._observations


@pytest.mark.asyncio
async def test_thread_idle_operation_is_atomic_with_job_admission(job_service_factory,
    session_lifecycle_guard,
) -> None:
    release_job = asyncio.Event()

    class HeldExecutor:
        async def run(self, job):
            await release_job.wait()
            return "done"

    service = job_service_factory(
        job_event_bus=JobEventBus(), job_executor=HeldExecutor(),
        session_lifecycle_guard=session_lifecycle_guard,
    )
    session_id = "session_compaction_lock"
    thread_id = job_fixture_thread_id(session_id)
    operation_started = asyncio.Event()
    release_operation = asyncio.Event()

    async def checkpoint_operation() -> str:
        operation_started.set()
        await release_operation.wait()
        return "scheduled"

    compact_task = asyncio.create_task(
        service.run_thread_idle_operation(session_id, thread_id, checkpoint_operation)
    )
    await operation_started.wait()
    admission_task = asyncio.create_task(service.start_job(
        session_id, "与摘要竞争的输入", thread_id=thread_id,
        message_id="msg_after_compaction",
        message_metadata={"backyard_model_plan_id": "default"},
        message_created_at=datetime.now(UTC).isoformat(),
    ))
    try:
        sibling = await asyncio.wait_for(service.run_thread_idle_operation(
            session_id, "thr_sibling", lambda: asyncio.sleep(0, result="sibling"),
        ), timeout=2)
        assert sibling == "sibling"
        assert not admission_task.done()
        release_operation.set()
        assert await compact_task == "scheduled"
        admitted = await admission_task
        with pytest.raises(RuntimeError, match="不能修改 checkpoint"):
            await service.run_thread_idle_operation(session_id, thread_id, checkpoint_operation)
    finally:
        release_operation.set()
        release_job.set()
        await asyncio.gather(compact_task, admission_task, return_exceptions=True)
        await asyncio.gather(*(job.task for job in service._jobs.values() if job.task is not None))
    assert admitted.thread_id == thread_id


@pytest.mark.asyncio
async def test_delete_tombstone_blocks_new_session_writes(job_service_factory,
    session_lifecycle_guard,
) -> None:
    service = create_job_service(session_lifecycle_guard=session_lifecycle_guard, job_service_factory=job_service_factory)
    delete_started = asyncio.Event()
    release_delete = asyncio.Event()

    async def delete_storage() -> str:
        delete_started.set()
        await release_delete.wait()
        return "deleted"

    delete_task = asyncio.create_task(
        service.run_session_control_operation("ses_delete", delete_storage, deadline=asyncio.get_running_loop().time() + 30)
    )
    await delete_started.wait()

    with pytest.raises(RuntimeError, match="正在删除"):
        await service.run_session_preparation(
            "ses_delete",
            lambda: asyncio.sleep(0),
        )

    release_delete.set()
    assert await delete_task == "deleted"


@pytest.mark.asyncio
async def test_pause_resume_preserves_current_job_and_execution(
    job_service_factory, session_lifecycle_guard, boundary_executor, monkeypatch,
):
    service = job_service_factory(
        job_event_bus=JobEventBus(), job_executor=boundary_executor,
        session_lifecycle_guard=session_lifecycle_guard,
        job_idle_timeout_seconds=0.1, job_startup_timeout_seconds=0.1,
    )
    session_id = "session_pause_resume"
    thread_id = job_fixture_thread_id(session_id)
    dispatch = await service.start_job(
        session_id, "暂停后继续同一执行", thread_id=thread_id,
        message_id="msg_pause_resume",
        message_metadata={"backyard_model_plan_id": "default"},
        message_created_at=datetime.now(UTC).isoformat(),
    )
    job = service._jobs[dispatch.job_id]
    await boundary_executor.started.wait()
    original_task, original_execution = job.task, job.execution_task
    execution_id = job.queue_record.cursor.admission.execution_id
    pause_state = service._pending_requests.execution_queue.pause_state
    reads = pause_state.await_count
    try:
        # 工具循环里的模型进度仍刷新 Job，但不触发 Thread 队列重读。
        with monkeypatch.context() as patch:
            notify = Mock(wraps=service._control_service.notify_changed)
            patch.setattr(service._control_service, "notify_changed", notify)
            for _ in range(3):
                boundary_executor.runtimes[0].progress_reporter("model_request_started")
            assert job.current_step == "model_request_started"
            notify.assert_not_called()
        result = await service.control_thread_advancement(
            session_id, thread_id, action="pause", operation_id="a" * 32,
        )
        assert job.status == JobStatus.running
        assert result.state == "pausing" and result.execution_id == execution_id
        assert not original_task.done() and not original_execution.done()
        boundary_executor.finish_first.set()
        await boundary_executor.first_finished.wait()
        snapshot = await service.thread_control_snapshot(session_id, thread_id)
        assert snapshot.state == "paused"
        assert snapshot.job_id == job.job_id
        assert snapshot.execution_id == execution_id
        assert snapshot.advancement_paused and snapshot.can_resume
        assert snapshot.pause_id == result.pause_id and snapshot.pause_id
        assert pause_state.await_count == reads
        assert not boundary_executor.continued.is_set()
        assert boundary_executor.runtimes[0].execution_pause is job.execution_pause
        await asyncio.sleep(0.15)
        assert not original_task.done() and not original_execution.done()

        result = await service.control_thread_advancement(
            session_id, thread_id, action="resume", expected_execution_id=execution_id, expected_pause_id=snapshot.pause_id,
        )
        await boundary_executor.continued.wait()
        assert result.state == "running"
        assert job.task is original_task and job.execution_task is original_execution
        assert len(boundary_executor.runtimes) == 1
        assert job.queue_record.cursor.admission.execution_id == execution_id
        boundary_executor.finish_job.set()
        await original_task
        assert job.status == JobStatus.completed
    finally:
        if not original_task.done():
            await service.control(job.job_id, JobControlRequest(action=ControlAction.cancel))
            await original_task


@pytest.mark.asyncio
async def test_idle_thread_pause_blocks_new_job_dispatch_until_resume(
    job_service_factory, session_lifecycle_guard,
):
    service = create_job_service(
        session_lifecycle_guard=session_lifecycle_guard, job_service_factory=job_service_factory,
    )
    session_id = "session_idle_pause"
    thread_id = job_fixture_thread_id(session_id)
    snapshot = await service.control_thread_advancement(
        session_id, thread_id, action="pause", expected_execution_id=None,
    )
    assert snapshot.state == "paused" and snapshot.job_id is None
    dispatch = await service.start_job(
        session_id, "暂停时入队", thread_id=thread_id,
        message_id="msg_idle_pause",
        message_metadata={"backyard_model_plan_id": "default"},
        message_created_at=datetime.now(UTC).isoformat(),
    )
    job = service._jobs[dispatch.job_id]
    assert job.status == JobStatus.queued and job.task is None
    assert not await service._dispatch_next_queued_execution(session_id, thread_id=thread_id)
    snapshot = await service.control_thread_advancement(
        session_id, thread_id, action="resume", expected_pause_id=snapshot.pause_id,
    )
    await job.task
    assert job.status == JobStatus.completed
    assert not snapshot.advancement_paused and not snapshot.can_resume


@pytest.mark.asyncio
async def test_job_task_starts_in_fresh_context(job_service_factory, session_lifecycle_guard):
    inherited_value: contextvars.ContextVar[str | None] = contextvars.ContextVar(
        "inherited_value",
        default=None,
    )
    observed_values: list[str | None] = []
    wakeups = []

    def wake(_session_id, _thread_id, job_id):
        wakeups.append((job_id, get_current_gateway_id(), get_current_request_id(), inherited_value.get()))
        return False

    class _ContextRecordingJobExecutor:
        async def run(self, job):
            del job
            observed_values.append(inherited_value.get())
            return "ok"

    service = job_service_factory(
        job_event_bus=JobEventBus(),
        job_executor=_ContextRecordingJobExecutor(),
        session_lifecycle_guard=session_lifecycle_guard,
    )
    service.bind_thread_settlement(wake_continuations=wake, publish=lambda *_: None)
    gateway_id = "gateway_9c65b6f74b8dc349e3f5b7c61da3e622"
    gateway_token = set_current_gateway_id(gateway_id)
    request_token = set_current_request_id("queued-input-request")
    context_token = inherited_value.set("sender_context")
    try:
        dispatch = await service.start_job(
            "session_context_isolation",
            "run independently", thread_id=job_fixture_thread_id("session_context_isolation"),
            message_id="msg_context_isolation",
            message_metadata={"backyard_model_plan_id": "default"},
            message_created_at="2026-07-17T00:00:00+00:00",
        )
        job_id = dispatch.job_id
        job_task = service._jobs[job_id].task
        assert job_task is not None
        await job_task
    finally:
        inherited_value.reset(context_token)
        reset_current_request_id(request_token)
        reset_current_gateway_id(gateway_token)

    assert observed_values == [None]
    assert wakeups == [(job_id, gateway_id, "queued-input-request", None)]


@pytest.mark.asyncio
async def test_cross_session_job_does_not_leak_langchain_events_to_sender(job_service_factory,
    session_lifecycle_guard,
):
    async def target_runnable_function(value: str) -> str:
        return value

    target_runnable = RunnableLambda(target_runnable_function).with_config(
        run_name="target_session_job"
    )

    class _TargetJobExecutor:
        async def run(self, job):
            del job
            async for _event in target_runnable.astream_events(
                "target",
                version="v2",
            ):
                pass
            return "ok"

    service = job_service_factory(
        job_event_bus=JobEventBus(),
        job_executor=_TargetJobExecutor(),
        session_lifecycle_guard=session_lifecycle_guard,
    )
    service._jobs = {}

    async def sender_runnable_function(value: str) -> str:
        dispatch = await service.start_job(
            "session_target",
            "target message", thread_id=job_fixture_thread_id("session_target"),
            message_id="msg_target",
            message_metadata={"backyard_model_plan_id": "default"},
            message_created_at="2026-07-17T00:00:00+00:00",
        )
        job_id = dispatch.job_id
        target_task = service._jobs[job_id].task
        assert target_task is not None
        await target_task
        return value

    sender_runnable = RunnableLambda(sender_runnable_function).with_config(
        run_name="sender_session_job"
    )
    observed_names: list[str] = []
    async for event in sender_runnable.astream_events("sender", version="v2"):
        observed_names.append(event["name"])

    assert "sender_session_job" in observed_names
    assert "target_session_job" not in observed_names


@pytest.mark.asyncio
async def test_job_control_cancel_requests_task_cancel(job_service_factory,
    monkeypatch, session_lifecycle_guard
):
    service = create_job_service(session_lifecycle_guard=session_lifecycle_guard, job_service_factory=job_service_factory)
    service._jobs = {}

    task = DummyTask()
    job = JobState(
        job_id="job_test_cancel",
        session_id="session_test",
        message="cancel me",
        message_id="msg_cancel",
        message_created_at="2026-07-14T00:00:00+00:00",
        agent_id="default",
        status=JobStatus.running,
        task=task, execution_binding=job_fixture_execution_binding("job_test_cancel"), thread_id=job_fixture_thread_id("session_test"),
    )
    service._jobs[job.job_id] = job

    result = await service.control(
        job.job_id,
        JobControlRequest(action=ControlAction.cancel),
    )

    assert job.status == JobStatus.cancelling
    assert result.status == JobStatus.cancelling
    assert task.cancel_called is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action",
    [ControlAction.pause, ControlAction.resume, ControlAction.cancel],
)
async def test_job_control_rejects_terminal_job(job_service_factory,
    action: ControlAction, session_lifecycle_guard
) -> None:
    service = create_job_service(session_lifecycle_guard=session_lifecycle_guard, job_service_factory=job_service_factory)
    job = JobState(
        job_id="job_terminal_control",
        session_id="session_test",
        message="terminal",
        message_id="msg_terminal",
        message_created_at="2026-08-09T00:00:00+00:00",
        agent_id="default",
        status=JobStatus.completed,
        task=DummyTask(done=True), execution_binding=job_fixture_execution_binding("job_terminal_control"), thread_id=job_fixture_thread_id("session_test"),
    )
    service._jobs[job.job_id] = job

    with pytest.raises(ValueError):
        await service.control(job.job_id, JobControlRequest(action=action))

    assert job.status == JobStatus.completed


@pytest.mark.asyncio
async def test_job_control_rejects_unimplemented_action(job_service_factory,
    session_lifecycle_guard,
) -> None:
    service = create_job_service(session_lifecycle_guard=session_lifecycle_guard, job_service_factory=job_service_factory)
    job = JobState(
        job_id="job_unimplemented_control",
        session_id="session_test",
        message="unsupported",
        message_id="msg_unsupported",
        message_created_at="2026-08-09T00:00:00+00:00",
        agent_id="default",
        status=JobStatus.running,
        task=DummyTask(), execution_binding=job_fixture_execution_binding("job_unimplemented_control"), thread_id=job_fixture_thread_id("session_test"),
    )
    service._jobs[job.job_id] = job

    with pytest.raises(ValueError, match="尚未实现"):
        await service.control(
            job.job_id,
            JobControlRequest(action=ControlAction.skip),
        )

    assert job.status == JobStatus.running


@pytest.mark.asyncio
async def test_job_control_rejects_pause_for_interrupt_pending_job(job_service_factory,
    session_lifecycle_guard,
) -> None:
    service = create_job_service(session_lifecycle_guard=session_lifecycle_guard, job_service_factory=job_service_factory)
    job = JobState(
        job_id="job_interrupt_pending_pause",
        session_id="session_test",
        message="interrupt pending",
        message_id="msg_interrupt_pending_pause",
        message_created_at="2026-08-09T00:00:00+00:00",
        agent_id="default",
        status=JobStatus.interrupt_pending,
        task=DummyTask(), execution_binding=job_fixture_execution_binding("job_interrupt_pending_pause"), thread_id=job_fixture_thread_id("session_test"),
    )
    service._jobs[job.job_id] = job

    service._thread_current_job[(job.session_id, job.thread_id)] = job.job_id

    with pytest.raises(ValueError, match="当前 Job 状态不能暂停: interrupt_pending"):
        await service.control(
            job.job_id,
            JobControlRequest(action=ControlAction.pause),
        )

    assert job.status == JobStatus.interrupt_pending


@pytest.mark.asyncio
async def test_force_interrupt_skips_job_finished_after_blocker_snapshot(job_service_factory,
    monkeypatch, session_lifecycle_guard
):
    service = create_job_service(session_lifecycle_guard=session_lifecycle_guard, job_service_factory=job_service_factory)
    job = JobState(
        job_id="job_finished_after_snapshot",
        session_id="session_test",
        message="finished",
        message_id="msg_finished_after_snapshot",
        message_created_at="2026-08-09T00:00:00+00:00",
        agent_id="default",
        status=JobStatus.completed,
        task=DummyTask(done=True), execution_binding=job_fixture_execution_binding("job_finished_after_snapshot"), thread_id=job_fixture_thread_id("session_test"),
    )
    service._jobs[job.job_id] = job

    async def stale_blockers() -> list[JobDrainBlocker]:
        return [
            JobDrainBlocker(
                job_id=job.job_id,
                session_id=job.session_id,
                thread_id=job.thread_id,
                status=JobStatus.running,
                phase="text",
                tool_names=(),
            )
        ]

    monkeypatch.setattr(service, "drain_blockers", stale_blockers)

    assert await service.force_interrupt_active(reason="runtime restart") == 0
    assert job.status == JobStatus.completed


@pytest.mark.asyncio
async def test_job_control_cancel_queued_job_removes_it_from_queue(job_service_factory,
    monkeypatch, session_lifecycle_guard, tmp_path, session_bundle_factory,
):
    sessions_dir = tmp_path / "sessions"
    session_id = "ses_019b990a9cce734bbccc60ec5321f320"
    session_bundle_factory(sessions_dir, session_id)
    thread_id = get_session_path_resolver(sessions_dir).main_thread_id(session_id)
    saver = RolloutCheckpointSaver(sessions_dir=sessions_dir)
    owner = build_message_service(sessions_dir, checkpointer=saver, workspace_root=tmp_path)
    service = job_service_factory(job_event_bus=JobEventBus(), job_executor=_DummyJobExecutor(),
                         session_lifecycle_guard=session_lifecycle_guard, input_owner=owner, terminal_status_writer=saver,
                         execution_queue_service=ExecutionQueueService(sessions_dir=sessions_dir, owner=saver,
                             input_reader=lambda ref: owner.accepted_job_message(ref)))

    def fake_start_job_task(job):
        job.task = DummyTask()

    monkeypatch.setattr(service, "_start_job_task", fake_start_job_task)
    async def accepted(content, message_id):
        binding = service.reserve_user_execution_identity()
        now = datetime.now(UTC)
        owner.accept_user_message(MessageDTO(message_id=message_id, session_id=session_id, thread_id=thread_id,
                                            role=MessageRole.user, content=content, created_at=now, updated_at=now), execution_identity=binding,
            queue_input=ExecutionQueueInput(execution_binding=binding, message_id=message_id, agent_id="default", model_plan_id="default",
                queue_dispatch_policy="after_execution", gateway_id=None, request_id=None, created_at=now.isoformat()))
        return await service.start_job(session_id, content, thread_id=thread_id, message_id=message_id,
                                       message_metadata={"backyard_model_plan_id": "default"},
                                       message_created_at=now.isoformat(), execution_binding=binding)
    await accepted("active", "msg_active")
    queued = await accepted("queued", "msg_queued")
    turn_id = service._jobs[queued.job_id].execution_binding.turn_id
    database = saver._storage.storage.index_path(session_id, thread_id=thread_id)
    with sqlite3.connect(database) as connection:
        original = connection.execute("SELECT turn_id, turn_ordinal, root_input_item_id FROM turn_records WHERE turn_id=?", (turn_id,)).fetchone()

    result = await service.control(
        queued.job_id,
        JobControlRequest(action=ControlAction.cancel),
    )

    assert result.status == JobStatus.cancelled
    assert service._jobs[queued.job_id].status == JobStatus.cancelled
    assert service._pending_queue.queued_job_ids(session_id) == ()
    successor = await accepted("successor", "msg_successor")
    assert service._pending_queue.queued_job_ids(session_id) == (successor.job_id,)
    assert saver.accepted_user_message(session_id, thread_id=thread_id, job_id=queued.job_id, message_id="msg_queued")[1].content == "queued"
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT turn_id,turn_ordinal,root_input_item_id FROM turn_records WHERE turn_id=?", (turn_id,)).fetchone() == original
        assert connection.execute("SELECT outcome FROM executions WHERE job_id=?", (queued.job_id,)).fetchone() == ("cancelled",)
    history = RolloutHistoryReader(RolloutContextReader(saver._storage)).load(session_id, thread_id, TurnHistoryLoadRequest(direction="tail", turns=3))
    cancelled = next(turn for turn in history.items if turn.turn_id == turn_id)
    assert cancelled.status == "cancelled" and cancelled.user_messages[0].content == "queued"


@pytest.mark.asyncio
async def test_start_job_queues_same_session_until_previous_finishes(job_service_factory,
    monkeypatch, session_lifecycle_guard
):
    service = create_job_service(session_lifecycle_guard=session_lifecycle_guard, job_service_factory=job_service_factory)
    service._jobs = {}
    service._thread_current_job = {}
    started_jobs: list[str] = []

    def fake_start_job_task(job):
        started_jobs.append(job.job_id)
        job.task = DummyTask(done=False)

    monkeypatch.setattr(service, "_start_job_task", fake_start_job_task)

    session_id = "session_queue_test"
    first_dispatch = await service.start_job(
        session_id,
        "first", thread_id=job_fixture_thread_id(session_id),
        message_id="msg_first",
        message_metadata={"backyard_model_plan_id": "default"},
        message_created_at="2026-07-14T00:00:00+00:00",
    )
    second_dispatch = await service.start_job(
        session_id,
        "second", thread_id=job_fixture_thread_id(session_id),
        message_id="msg_second",
        message_metadata={"backyard_model_plan_id": "default"},
        message_created_at="2026-07-14T00:00:01+00:00",
    )
    third_dispatch = await service.start_job(
        session_id,
        "third", thread_id=job_fixture_thread_id(session_id),
        message_id="msg_third",
        message_metadata={"backyard_model_plan_id": "default"},
        message_created_at="2026-07-14T00:00:02+00:00",
    )
    first_job_id = first_dispatch.job_id
    second_job_id = second_dispatch.job_id
    third_job_id = third_dispatch.job_id

    assert started_jobs == [first_job_id]
    assert first_dispatch.job_status == "running"
    assert first_dispatch.active_job_id == first_job_id
    assert first_dispatch.blocked_by_job_id is None
    assert first_dispatch.queued_jobs_ahead == 0
    assert first_dispatch.queued_job_count == 0
    assert first_dispatch.pending_job_count == 1
    assert second_dispatch.job_status == "queued"
    assert second_dispatch.active_job_id == first_job_id
    assert second_dispatch.blocked_by_job_id == first_job_id
    assert second_dispatch.queued_jobs_ahead == 0
    assert second_dispatch.queued_job_count == 1
    assert second_dispatch.pending_job_count == 2
    assert third_dispatch.job_status == "queued"
    assert third_dispatch.active_job_id == first_job_id
    assert third_dispatch.blocked_by_job_id == first_job_id
    assert third_dispatch.queued_jobs_ahead == 1
    assert third_dispatch.queued_job_count == 2
    assert third_dispatch.pending_job_count == 3
    assert service._thread_current_job[(session_id, job_fixture_thread_id(session_id))] == first_job_id
    assert list(service._pending_queue.queued_job_ids(session_id)) == [
        second_job_id,
        third_job_id,
    ]
    assert service._jobs[second_job_id].status == JobStatus.queued
    assert service._jobs[third_job_id].status == JobStatus.queued

    first_job = service._jobs[first_job_id]
    first_job.status = JobStatus.completed
    await service._dispatch_after_execution(first_job)

    assert started_jobs == [first_job_id, second_job_id]
    assert service._thread_current_job[(session_id, job_fixture_thread_id(session_id))] == second_job_id
    assert list(service._pending_queue.queued_job_ids(session_id)) == [third_job_id]
    assert service._jobs[second_job_id].status == JobStatus.running


@pytest.mark.asyncio
async def test_execution_notification_does_not_manufacture_terminal_boundary(job_service_factory,
    monkeypatch,
    session_lifecycle_guard,
):
    service = create_job_service(session_lifecycle_guard=session_lifecycle_guard, job_service_factory=job_service_factory)
    monkeypatch.setattr(
        service,
        "_start_job_task",
        lambda job: setattr(job, "task", DummyTask(done=False)),
    )
    session_id = "session_boundary_dispatch"
    await service.start_job(
        session_id,
        "active", thread_id=job_fixture_thread_id(session_id),
        message_id="msg_active",
        message_metadata={"backyard_model_plan_id": "default"},
        message_created_at="2026-07-27T00:00:00+00:00",
    )
    queued = await service.start_job(
        session_id,
        "等待原执行终态", thread_id=job_fixture_thread_id(session_id),
        message_id="msg_queued",
        message_metadata={"backyard_model_plan_id": "default"},
        message_created_at="2026-07-27T00:00:01+00:00",
    )

    snapshot = await service.notify_execution_boundary(
        session_id,
        "execution_finished", thread_id=job_fixture_thread_id(session_id),
        execution_id=service._jobs[queued.active_job_id].queue_record.cursor.admission.execution_id,
    )

    request = next(
        item for item in snapshot.requests if item.message_id == "msg_queued"
    )
    assert request.status == "queued"
    assert request.waiting_reason is None
    assert service._pending_queue.queued_job_ids(session_id) == (queued.job_id,)


@pytest.mark.asyncio
async def test_interrupt_releases_after_execution_head_instead_of_stalling_fifo(job_service_factory,
    monkeypatch,
    session_lifecycle_guard,
):
    """用户中断当前 turn 后，after_execution 队首必须被投递，不能永久停留在队列中。"""
    service = create_job_service(session_lifecycle_guard=session_lifecycle_guard, job_service_factory=job_service_factory)
    started: list[str] = []

    def fake_start_job_task(job):
        started.append(job.job_id)
        job.task = DummyTask(done=False)

    monkeypatch.setattr(service, "_start_job_task", fake_start_job_task)
    session_id = "session_interrupt_releases_after_execution"
    active = await service.start_job(
        session_id,
        "active", thread_id=job_fixture_thread_id(session_id),
        message_id="msg_active",
        message_metadata={"backyard_model_plan_id": "default"},
        message_created_at="2026-07-28T00:00:00+00:00",
    )
    queued = await service.start_job(
        session_id,
        "queued", thread_id=job_fixture_thread_id(session_id),
        message_id="msg_queued",
        message_metadata={"backyard_model_plan_id": "default"},
        message_created_at="2026-07-28T00:00:01+00:00",
        queue_dispatch_policy="after_execution",
    )

    await service.control(
        active.job_id,
        JobControlRequest(action=ControlAction.cancel),
    )
    await service.notify_execution_boundary(
        session_id,
        "execution_interrupted", thread_id=job_fixture_thread_id(session_id),
        execution_id=service._jobs[active.job_id].queue_record.cursor.admission.execution_id,
    )
    active_job = service._jobs[active.job_id]
    active_job.task = DummyTask(done=True)
    transition_job_status(
        active_job,
        JobStatus.cancelled,
        error_message="任务被用户取消",
    )
    await service._dispatch_after_execution(active_job)

    assert started == [active.job_id, queued.job_id]
    assert service._jobs[queued.job_id].status == JobStatus.running
    assert service._thread_current_job[(session_id, job_fixture_thread_id(session_id))] == queued.job_id
    assert service._pending_queue.queued_job_ids(session_id) == ()


@pytest.mark.asyncio
async def test_direct_cancel_releases_after_execution_head_without_interrupt_boundary(job_service_factory,
    monkeypatch,
    session_lifecycle_guard,
):
    """直接取消提交终态后应归还执行槽，让原 FIFO 队首继续。"""
    service = create_job_service(session_lifecycle_guard=session_lifecycle_guard, job_service_factory=job_service_factory)
    started: list[str] = []

    def fake_start_job_task(job):
        started.append(job.job_id)
        job.task = DummyTask(done=False)

    monkeypatch.setattr(service, "_start_job_task", fake_start_job_task)
    session_id = "session_direct_cancel_idle_boundary"
    active = await service.start_job(
        session_id,
        "active", thread_id=job_fixture_thread_id(session_id),
        message_id="msg_active",
        message_metadata={"backyard_model_plan_id": "default"},
        message_created_at="2026-07-28T00:00:00+00:00",
    )
    queued = await service.start_job(
        session_id,
        "queued", thread_id=job_fixture_thread_id(session_id),
        message_id="msg_queued",
        message_metadata={"backyard_model_plan_id": "default"},
        message_created_at="2026-07-28T00:00:01+00:00",
        queue_dispatch_policy="after_execution",
    )

    await service.control(
        active.job_id,
        JobControlRequest(action=ControlAction.cancel),
    )
    # 启动时的 idle 不能成为当前执行的结束边界。
    active_job = service._jobs[active.job_id]
    assert active_job.queue_dispatch_boundary is None

    active_job.task = DummyTask(done=True)
    transition_job_status(
        active_job,
        JobStatus.cancelled,
        error_message="任务被用户取消",
    )
    await service._dispatch_after_execution(active_job)

    assert started == [active.job_id, queued.job_id]
    assert service._jobs[queued.job_id].status == JobStatus.running
    assert service._thread_current_job[(session_id, job_fixture_thread_id(session_id))] == queued.job_id
    assert service._pending_queue.queued_job_ids(session_id) == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("observer_fails", [False, True])
async def test_pause_resume_and_duplicate_interrupt_notify_only_accepted_execution(
    job_service_factory, session_lifecycle_guard, boundary_executor, observer_fails, caplog,
):
    observed = []

    def observe(*fact):
        observed.append(fact)
        if observer_fails:
            raise RuntimeError("插件观察不可用")

    service = job_service_factory(
        job_event_bus=JobEventBus(), job_executor=boundary_executor, session_lifecycle_guard=session_lifecycle_guard,
        on_interrupt_accepted=observe,
    )
    session_id = "session_interrupt_hook"
    thread_id = job_fixture_thread_id(session_id)
    dispatch = await service.start_job(session_id, "待打断", thread_id=thread_id, message_id="msg-hook",
        message_metadata={"backyard_model_plan_id": "default"}, message_created_at=datetime.now(UTC).isoformat())
    job = service._jobs[dispatch.job_id]
    admission = job.queue_record.cursor.admission
    try:
        await boundary_executor.started.wait()
        pause = await service.control_thread_advancement(session_id, thread_id, action="pause", operation_id="a" * 32)
        boundary_executor.finish_first.set()
        await boundary_executor.first_finished.wait()
        await service.control_thread_advancement(session_id, thread_id, action="resume",
                                                 expected_execution_id=admission.execution_id, expected_pause_id=pause.pause_id)
        await boundary_executor.continued.wait()
        assert not observed
        service.accept_user_interrupt(admission, "interrupt")
        service.accept_user_interrupt(admission, "interrupt")
        with pytest.raises(ValueError, match="另一条打断"):
            service.accept_user_interrupt(admission, "another")
        assert service.resident_interrupt_id(job.job_id) == "interrupt"
        assert ("打断已受理，插件观察通知失败" in caplog.text) == observer_fails
        assert observed == [(session_id, thread_id, admission.execution_id)]
    finally:
        boundary_executor.finish_job.set()
        await job.task
