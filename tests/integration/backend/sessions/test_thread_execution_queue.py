"""通过真实消息准入/Job 入口验证持久 FIFO 与任务启动崩溃窗口。"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from langchain_core.messages import HumanMessage

from app.core.identifier import create_prefixed_id
from app.core.job_event_bus import EventType, JobEventBus
from app.core.path_utils import workspace_context
from app.core.workspace_identity import load_or_create_workspace_id
from app.domain.itemized.execution_admission import InternalExecutionIntent
from app.domain.itemized.execution_queue import ExecutionQueueInput
from app.prompting import PromptSection, internal_message_factory
from app.schemas.internal_v2.common import JobStatus, MessageRole
from app.schemas.internal_v2.job import JobControlRequest
from app.schemas.internal_v2.message import AttachmentRef, MessageDTO
from app.schemas.internal_v2.message_stream import (
    TranscriptHistoryVersionDTO,
    TranscriptSettledDTO,
)
from app.services.business.job.service import JobService
from app.services.business.message_service import MessageService
from app.services.infrastructure.message_stream_store import MessageStreamStore
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.session_trace.store import TraceEventStore
from app.services.orchestration.execution_queue import ExecutionQueueService
from app.services.orchestration.workspace_runtime_lifecycle import (
    WorkspaceRuntimeLifecycleService,
)
from tests.harness.python.run_context import TestRunContext
from tests.support.background_work import build_background_registry
from tests.support.workspaces import prepare_test_workspace
from tests.unit.core.catalog_workspace_helper import (
    CatalogWorkspaceContext,
    build_catalog_workspace,
)


class HeldExecutor:
    def __init__(self) -> None:
        self.started: asyncio.Queue[str] = asyncio.Queue()

    async def run(self, job) -> str:
        job.progress_reporter("agent_loop_ready")
        self.started.put_nowait(job.job_id)
        await asyncio.Future()
        raise AssertionError("执行屏障只能由测试取消")


@dataclass
class QueueCase:
    workspace: CatalogWorkspaceContext
    session_id: str
    thread_id: str
    saver: RolloutCheckpointSaver
    messages: MessageService
    store: ExecutionQueueService
    jobs: JobService
    executor: HeldExecutor

    def accept(self, text: str, policy="after_execution", *, background: bool = False):
        identity = self.jobs.reserve_user_execution_identity()
        now = datetime.now(UTC)
        message = MessageDTO(
            message_id=create_prefixed_id("msg"), session_id=self.session_id,
            thread_id=self.thread_id, role=MessageRole.user, content=text, created_at=now, updated_at=now,
            metadata={"backyard_model_plan_id": "default"},
        )
        frozen = ExecutionQueueInput(
            execution_binding=identity, message_id=message.message_id, agent_id="default",
            model_plan_id=message.metadata["backyard_model_plan_id"], queue_dispatch_policy=policy,
            gateway_id=None, request_id=None, created_at=now.isoformat(),
            background=background,
        )
        self.messages.accept_user_message(message, execution_identity=identity, queue_input=frozen)
        return message, identity

    async def start(self, message, identity, policy="after_execution"):
        return await self.jobs.start_job(
            self.session_id, message.content, thread_id=self.thread_id,
            execution_binding=identity, agent_id="default", message_id=message.message_id,
            message_created_at=message.created_at.isoformat(), queue_dispatch_policy=policy,
            message_metadata=message.metadata,
        )

    def accept_internal(self, text: str, *, background: bool = False, kind: str = "checkpoint_reminder"):
        now = datetime.now(UTC).isoformat()
        intent = InternalExecutionIntent(create_prefixed_id("msg"), create_prefixed_id("exec"), create_prefixed_id("admission"))
        job_id = self.jobs.reserve_internal_job_id()
        prepared = internal_message_factory.build(kind=kind, control=text)
        self.saver.admit_internal_execution(
            self.session_id, thread_id=self.thread_id, job_id=job_id, intent=intent,
            queue_input=ExecutionQueueInput(intent, intent.message_id, "default", "default", "after_execution", None, None, now,
                                            background=background),
            message=HumanMessage(id=intent.message_id, content=prepared.content,
                response_metadata={"message_id": intent.message_id, "created_at": now, "message_metadata": prepared.metadata}),
        )
        return self.saver.execution_queue_record(self.session_id, self.thread_id, job_id)


@pytest.fixture
async def queue_case(request: pytest.FixtureRequest) -> AsyncIterator[QueueCase]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    prepare_test_workspace(
        workspace_root=context.workspace_root,
        template_root=(
            Path.cwd() / "tests" / "fixtures" / "workspaces" / "default_test_workspace"
        ),
        template_items=(),
    )
    workspace = build_catalog_workspace(context.output_root, workspace_id=load_or_create_workspace_id(context.workspace_root))
    session_id = await workspace.create_session("事务 FIFO 验证")
    thread_id = workspace.resolver.main_thread_id(session_id)
    saver = RolloutCheckpointSaver(sessions_dir=workspace.sessions_root)
    messages = MessageService(main_thread_resolver=workspace.resolver.main_thread_id, checkpointer=saver,
                              workspace_root=workspace.workspace_root)
    store = ExecutionQueueService(sessions_dir=workspace.sessions_root, owner=saver,
                                input_reader=lambda reference: messages.accepted_job_message(reference))
    executor = HeldExecutor()
    jobs = JobService(job_event_bus=JobEventBus(), job_executor=executor, input_owner=messages,
                      execution_queue_service=store, terminal_status_writer=saver,
                      session_lifecycle_guard=workspace.resolver.resolve_session_node_for_runtime)
    case = QueueCase(workspace, session_id, thread_id, saver, messages, store, jobs, executor)
    try:
        yield case
    finally:
        jobs.close_admission()
        with workspace_context(workspace.workspace_id, workspace.workspace_root):
            await jobs.force_interrupt_active(reason="test_queue_teardown")
        await jobs.drain_finalizations()
        workspace.close()


@pytest.mark.asyncio
async def test_user_job_without_acceptance_preserves_missing_input_error(queue_case: QueueCase) -> None:
    case = queue_case
    now = datetime.now(UTC)
    message = MessageDTO(
        message_id=create_prefixed_id("msg"), session_id=case.session_id, thread_id=case.thread_id,
        role=MessageRole.user, content="尚未接受的用户输入", created_at=now, updated_at=now,
        metadata={"backyard_model_plan_id": "default"},
    )
    identity = case.jobs.reserve_user_execution_identity()
    # 原单次 reader 对合法但尚未物化的 owner 保持精确缺 Job 错误。
    with pytest.raises(KeyError, match="Job execution admission 不存在") as original:
        case.saver.accepted_user_message(
            case.session_id, thread_id=case.thread_id, job_id=identity.job_id, message_id=message.message_id,
        )
    with pytest.raises(KeyError) as rejected:
        await case.start(message, identity)
    assert rejected.value.args == original.value.args
    assert case.executor.started.empty() and not case.jobs._jobs


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["content", "message_id", "turn_id", "admission_key", "attachments"])
async def test_user_job_rejects_drift_from_accepted_input(queue_case: QueueCase, drift: str) -> None:
    case = queue_case
    message, identity = case.accept("只消费已接受的正文")
    original = case.saver.execution_queue_record(case.session_id, case.thread_id, identity.job_id)
    path = case.saver._storage.storage.jsonl_path(case.session_id, thread_id=case.thread_id)
    canonical = path.read_bytes()
    if drift == "content":
        message = message.model_copy(update={"content": message.content + "漂移"})
    elif drift == "message_id":
        message = message.model_copy(update={"message_id": create_prefixed_id("msg")})
    elif drift == "turn_id":
        identity = replace(identity, turn_id=create_prefixed_id("turn"))
    elif drift == "admission_key":
        identity = replace(identity, admission_idempotency_key=create_prefixed_id("adm"))
    else:
        message = message.model_copy(update={"attachments": [AttachmentRef(file_id="different.txt")]})
    with pytest.raises(ValueError, match="不一致"):
        await case.jobs.start_job(
            case.session_id, message.content, thread_id=case.thread_id, execution_binding=identity,
            agent_id="default", message_id=message.message_id, attachments=message.attachments,
            message_created_at=message.created_at.isoformat(), message_metadata=message.metadata,
        )
    assert case.saver.execution_queue_record(case.session_id, case.thread_id, identity.job_id) == original
    assert path.read_bytes() == canonical
    assert case.executor.started.empty() and not case.jobs._jobs


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "hash"])
async def test_user_job_rejects_damaged_frozen_queue(queue_case: QueueCase, damage: str) -> None:
    case = queue_case
    message, identity = case.accept("队列损坏不能绕过冻结校验")
    storage = case.saver._storage.storage
    path = storage.jsonl_path(case.session_id, thread_id=case.thread_id)
    canonical = path.read_bytes()
    with storage._connect(case.thread_id, session_id=case.session_id) as connection:
        original = connection.execute("SELECT * FROM execution_queue WHERE job_id=?", (identity.job_id,)).fetchone()
        assert original is not None
        if damage == "missing":
            connection.execute("DELETE FROM execution_queue WHERE job_id=?", (identity.job_id,))
        else:
            connection.execute("UPDATE execution_queue SET input_hash='damaged' WHERE job_id=?", (identity.job_id,))
        connection.commit()
    error, message_match = (KeyError, "执行队列引用不存在") if damage == "missing" else (RuntimeError, "hash 不一致")
    try:
        with pytest.raises(error, match=message_match):
            await case.start(message, identity)
        assert path.read_bytes() == canonical
        assert case.executor.started.empty() and not case.jobs._jobs
    finally:
        # 装具按正常队列关闭，故障注入只覆盖本次受理。
        with storage._connect(case.thread_id, session_id=case.session_id) as connection:
            placeholders = ", ".join("?" for _ in original)
            connection.execute(f"INSERT OR REPLACE INTO execution_queue VALUES ({placeholders})", tuple(original))
            connection.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["message", "queue"])
@pytest.mark.parametrize("fault", ["owner", "closed"])
async def test_user_input_readers_reject_invalid_borrowed_snapshot(
    queue_case: QueueCase, reader: str, fault: str,
) -> None:
    case = queue_case
    message, identity = case.accept("只借用同 owner 的存活快照")
    owner_session, owner_thread = case.session_id, case.thread_id
    if fault == "owner":
        owner_session = await case.workspace.create_session("另一快照 owner")
        owner_thread = case.workspace.resolver.main_thread_id(owner_session)
        case.saver._storage.storage.initialize(owner_session, thread_id=owner_thread)
    with case.saver._context_reader.open_snapshot(owner_session, owner_thread) as snapshot:
        if fault == "closed":
            snapshot.close()
        error, message_match = (ValueError, "read snapshot 与目标 rollout 不一致") if fault == "owner" else (RuntimeError, "snapshot 已关闭")
        with pytest.raises(error, match=message_match):
            if reader == "message":
                case.saver.accepted_user_message(
                    case.session_id, thread_id=case.thread_id, job_id=identity.job_id,
                    message_id=message.message_id, snapshot=snapshot,
                )
            else:
                case.saver.execution_queue_record(case.session_id, case.thread_id, identity.job_id, snapshot=snapshot)
    assert snapshot.closed
    assert case.saver.execution_queue_record(case.session_id, case.thread_id, identity.job_id).phase == "queued"


@pytest.mark.asyncio
@pytest.mark.parametrize("prior_execution", [False, True])
async def test_acceptance_commit_is_already_a_cold_runnable_queue(queue_case: QueueCase, prior_execution: bool) -> None:
    case = queue_case
    if prior_execution:
        previous = case.accept("此前已经结束的执行")
        await case.start(*previous)
        assert await asyncio.wait_for(case.executor.started.get(), 5) == previous[1].job_id
        await case.jobs.control(previous[1].job_id, JobControlRequest(action="cancel"))
        await case.jobs.settle_jobs([previous[1].job_id])
    message, identity = case.accept("提交后尚未调用 start_job", "after_execution_interrupt")
    restarted = RolloutCheckpointSaver(sessions_dir=case.workspace.sessions_root)
    snapshot = restarted.execution_queue_snapshot(case.session_id, case.thread_id)
    assert len(snapshot.records) == 1
    record = snapshot.records[0]
    assert record.phase == "queued" and record.cursor.admission.job_id == identity.job_id
    assert record.idle_eligible
    async with asyncio.timeout(5), case.jobs.thread_input_admission(case.session_id, case.thread_id):
        pending = await asyncio.create_task(case.jobs.list_pending(case.session_id, thread_id=case.thread_id))
    request, = pending.requests
    assert (request.job_id, request.status) == (identity.job_id, "queued")
    assert pending.active_job_id is None
    assert case.executor.started.empty()
    with restarted._storage.storage.read_connection(case.session_id, case.thread_id) as connection:
        assert connection.execute("SELECT commit_kind FROM storage_commits WHERE commit_id=?", (record.cursor.commit_id,)).fetchone() == ("acceptance",)
        assert connection.execute("SELECT COUNT(*) FROM executions").fetchone() == (1 + int(prior_execution),)
    assert not (case.workspace.session_dir(case.session_id) / "pending_requests.json").exists()
    await case.jobs.start_restored_executions()
    assert await asyncio.wait_for(case.executor.started.get(), 5) == identity.job_id
    assert case.jobs._jobs[identity.job_id].message_id == message.message_id


async def test_user_completion_and_persistent_requests_share_one_non_preemptive_queue(
    queue_case: QueueCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = queue_case
    active = case.accept("正在执行的持续任务", background=True)
    await case.start(*active)
    active_id = await asyncio.wait_for(case.executor.started.get(), 5)
    active_task = case.jobs._jobs[active_id].task
    persistent = case.accept_internal("下一轮持续任务", background=True)
    completion = case.accept_internal("终端完成通知")
    user1, identity1 = case.accept("用户消息一")
    user2, identity2 = case.accept("用户消息二")
    await case.jobs.list_pending(case.session_id)
    snapshot = await case.store.snapshot(case.session_id, case.thread_id)
    loaded, release = asyncio.Event(), asyncio.Event()
    original_load = case.store.load

    async def hold_queue_read(session_id):
        result = await original_load(session_id)
        loaded.set()
        await release.wait()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(case.store, "load", hold_queue_read)
        refreshing = asyncio.create_task(case.jobs._refresh_pending(case.session_id))
        try:
            await asyncio.wait_for(loaded.wait(), 5)
            async with asyncio.timeout(5), case.jobs.thread_input_admission(case.session_id, case.thread_id):
                await asyncio.create_task(case.jobs.reorder_pending(case.session_id, case.thread_id,
                    message_ids=(user2.message_id, user1.message_id), expected_thread_revision=snapshot.thread_revision))
        finally:
            release.set()
            await asyncio.wait_for(refreshing, 5)
    pending = await case.jobs.list_pending(case.session_id, thread_id=case.thread_id)
    assert pending.requests[0].job_id == identity2.job_id
    expected = [identity2.job_id, identity1.job_id, completion.cursor.admission.job_id, persistent.cursor.admission.job_id]
    with RolloutCheckpointSaver(sessions_dir=case.workspace.sessions_root) as cold:
        assert [r.cursor.admission.job_id for r in cold.execution_queue_snapshot(case.session_id, case.thread_id).records
                if r.phase == "queued"] == expected
    assert case.jobs._jobs[active_id].task is active_task and not active_task.done()
    assert case.executor.started.empty()
    # 真实领取必须服从与查询相同的优先级；不能只改 UI 顺序。
    previous = active_id
    for job_id in expected:
        await case.jobs.control(previous, JobControlRequest(action="cancel"))
        assert await asyncio.wait_for(case.executor.started.get(), 5) == job_id
        previous = job_id


async def test_stopped_background_request_is_cancelled_before_executor_and_queue_continues(
    queue_case: QueueCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = queue_case
    await case.jobs.control_thread_advancement(case.session_id, case.thread_id, action="pause", expected_execution_id=None)
    obsolete = case.accept_internal("已经关闭的持续任务", background=True)
    following = case.accept_internal("另一个有效任务", background=True)
    obsolete_id = obsolete.cursor.admission.job_id
    following_id = following.cursor.admission.job_id
    async def dispatch_guard(job, _record):
        return "持续任务已关闭" if job.job_id == obsolete_id else None

    monkeypatch.setattr(case.jobs, "_dispatch_guard", dispatch_guard)
    await case.jobs.list_pending(case.session_id)
    assert case.executor.started.empty()
    await case.jobs.control_thread_advancement(case.session_id, case.thread_id, action="resume", expected_execution_id=None)
    assert await asyncio.wait_for(case.executor.started.get(), 5) == following_id
    frozen = case.saver.execution_queue_record(case.session_id, case.thread_id, obsolete_id)
    assert (frozen.phase, frozen.outcome) == ("terminal", "cancelled")
    assert case.jobs._jobs[obsolete_id].error_message == "持续任务已关闭"
    assert case.executor.started.empty()


async def test_failed_user_execution_keeps_terminal_notification_after_queued_user(
    queue_case: QueueCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = queue_case
    active = case.accept("会失败的用户请求")
    active_id = active[1].job_id
    fail = asyncio.Event()
    original_run = case.executor.run

    async def fail_first(job):
        if job.job_id != active_id:
            return await original_run(job)
        job.progress_reporter("agent_loop_ready")
        case.executor.started.put_nowait(job.job_id)
        await fail.wait()
        # 执行器已提交终态时 Job 复用原结果。
        case.saver.mark_turn_terminal_status(
            session_id=case.session_id, thread_id=case.thread_id, turn_id=active[1].turn_id, status="failed",
        )
        raise ValueError("测试用户请求失败，终端通知仍有效")

    monkeypatch.setattr(case.executor, "run", fail_first)
    await case.start(*active)
    assert await asyncio.wait_for(case.executor.started.get(), 5) == active_id
    notification = case.accept_internal("后台命令已完成", kind="terminal_execution_completed")
    notification_id = notification.cursor.admission.job_id
    pending = case.accept("优先处理的用户消息")
    await case.start(*pending)
    active_task = case.jobs._jobs[active_id].task
    fail.set()
    await asyncio.wait_for(asyncio.shield(active_task), 5)
    assert case.jobs._jobs[active_id].status == JobStatus.failed
    finished = case.saver.execution_queue_record(case.session_id, case.thread_id, active_id)
    assert finished.phase == "terminal" and finished.outcome == "failed"
    assert case.jobs._thread_current_job.get((case.session_id, case.thread_id)) == pending[1].job_id, (
        case.jobs._pending_queue.queued_job_ids(case.session_id),
        case.saver.execution_queue_snapshot(case.session_id, case.thread_id),
    )
    assert await asyncio.wait_for(case.executor.started.get(), 5) == pending[1].job_id
    assert case.saver.execution_queue_record(case.session_id, case.thread_id, notification_id).phase == "queued"
    await case.jobs.control(pending[1].job_id, JobControlRequest(action="cancel"))
    assert await asyncio.wait_for(case.executor.started.get(), 5) == notification_id
    assert case.jobs._jobs[notification_id].status == JobStatus.running


async def test_started_event_failure_commits_terminal_before_next_job(queue_case: QueueCase) -> None:
    case = queue_case
    active = case.accept("启动事件将失败")
    job_id = active[1].job_id

    async def fail_started(event) -> None:
        if event.type == "job_started" and event.job_id == job_id:
            raise OSError("启动事件持久化失败")

    await case.jobs._bus.register_durable_listener(fail_started)
    await case.start(*active)
    job = case.jobs._jobs[job_id]
    await asyncio.wait_for(asyncio.shield(job.task), 5)
    assert job.status == JobStatus.failed and case.executor.started.empty()
    record = case.saver.execution_queue_record(case.session_id, case.thread_id, job_id)
    assert (record.phase, record.outcome) == ("terminal", "failed")
    terminal = case.saver.execution_terminal_result(record.cursor.admission)
    assert "启动事件持久化失败" in terminal.failure["message"]

    next_message = case.accept("启动失败后的下一条")
    await case.start(*next_message)
    assert await asyncio.wait_for(case.executor.started.get(), 5) == next_message[1].job_id


async def test_shutdown_during_started_event_does_not_enter_executor(
    queue_case: QueueCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = queue_case
    active = case.accept("启动通知期间停止")
    job_id = active[1].job_id
    started = asyncio.Event()
    interrupting = asyncio.Event()
    release_started = asyncio.Event()
    release_interrupt = asyncio.Event()
    publish = case.jobs._bus.publish

    async def hold_publish(*, event_type, **kwargs):
        if kwargs["job_id"] == job_id and event_type == EventType.JOB_STARTED:
            started.set()
            await release_started.wait()
        if kwargs["job_id"] == job_id and event_type == EventType.SESSION_INTERRUPTED:
            interrupting.set()
            await release_interrupt.wait()
        return await publish(event_type=event_type, **kwargs)

    monkeypatch.setattr(case.jobs._bus, "publish", hold_publish)
    await case.start(*active)
    async with asyncio.timeout(5):
        await started.wait()
        case.jobs.close_admission()
        with workspace_context(case.workspace.workspace_id, case.workspace.workspace_root):
            draining = asyncio.create_task(case.jobs.force_interrupt_active(reason="测试停机"))
        try:
            await interrupting.wait()
            release_started.set()
            job = case.jobs._jobs[job_id]
            await asyncio.shield(job.task)
        finally:
            release_started.set()
            release_interrupt.set()
            await draining
    assert job.status == JobStatus.cancelled and case.executor.started.empty()
    record = case.saver.execution_queue_record(case.session_id, case.thread_id, job_id)
    assert (record.phase, record.outcome) == ("terminal", "cancelled")


async def test_explicit_resume_still_precedes_preserved_user_input(queue_case: QueueCase) -> None:
    case = queue_case
    _message, user = case.accept("暂停前保留的用户消息")
    continuation = case.accept_internal("显式继续原任务")
    pause = await case.store.pause(case.session_id, case.thread_id, execution_id=None)
    await case.store.resume(case.session_id, case.thread_id, pause_id=pause.pause_id,
                            continuation_job_id=continuation.cursor.admission.job_id)
    snapshot = await case.store.snapshot(case.session_id, case.thread_id)
    assert [row.job_id for row in snapshot.requests] == [continuation.cursor.admission.job_id, user.job_id]
    await case.jobs.start_restored_executions()
    assert await asyncio.wait_for(case.executor.started.get(), 5) == continuation.cursor.admission.job_id


async def test_loaded_runtime_discovers_acceptance_without_start_job(queue_case: QueueCase) -> None:
    case = queue_case
    first = case.accept("原执行")
    await case.start(*first)
    assert await asyncio.wait_for(case.executor.started.get(), 5) == first[1].job_id
    running = case.jobs._jobs[first[1].job_id]
    task = running.task
    second = case.accept("模拟准入提交后请求断开")
    snapshot = await case.jobs.list_pending(case.session_id)
    assert [item.job_id for item in snapshot.requests] == [second[1].job_id]
    assert case.jobs._jobs[first[1].job_id] is running and running.task is task
    assert case.executor.started.empty()


async def test_startup_does_not_resume_interrupted_execution_before_first_model(queue_case: QueueCase) -> None:
    case = queue_case
    _, identity = case.accept("中断后、确认停止前退出")
    record = await case.store.record(case.session_id, case.thread_id, identity.job_id)
    admission = record.cursor.admission
    claim = await case.store.claim(record)
    assert claim is not None
    await claim.start()
    assert await case.store.before_dispatch(claim.record)
    streams = MessageStreamStore(path_resolver=case.workspace.resolver)
    stream = await streams.open(
        session_id=case.session_id, thread_id=case.thread_id, turn_id=identity.turn_id,
        job_id=identity.job_id, execution_id=admission.execution_id, started_at=record.turn_started_at,
    )
    interrupt_id = create_prefixed_id("intr")
    await stream.commit(
        "interrupt.requested", {"interrupt_request_id": interrupt_id, "reason": "user_requested"},
        event_id=interrupt_id,
    )
    await claim.close()

    async def inspect_checkpoint(_job):
        pytest.fail("已接受中断的执行不能再选择 checkpoint")

    cold_streams = MessageStreamStore(path_resolver=case.workspace.resolver)
    lifecycle = WorkspaceRuntimeLifecycleService(
        workspace_id=case.workspace.workspace_id, job_service=case.jobs,
        background_task_registry=build_background_registry(case.workspace.sessions_root),
        trace_event_store=TraceEventStore(sessions_dir=case.workspace.sessions_root),
        message_stream_store=cold_streams, terminal_status_writer=case.saver,
        pending_tool_checkpoint_id=inspect_checkpoint, execution_queue_service=case.store,
    )
    with workspace_context(case.workspace.workspace_id, case.workspace.workspace_root):
        await lifecycle.reconcile_stale_executions()
        await case.jobs.start_restored_executions()

    assert case.executor.started.empty() and case.jobs._thread_current_job == {}
    assert case.saver.execution_terminal_result(admission).outcome == "cancelled"
    events = await cold_streams.list_events(session_id=case.session_id, turn_stream_id=stream.turn_stream_id)
    terminal, = (event for event in events if event["type"] in {"stream.failed", "stream.interrupted"})
    assert terminal["type"] == "stream.interrupted"
    assert terminal["payload"]["interrupt_request_id"] == interrupt_id
    assert terminal["payload"]["terminal_outcome"] == "cancelled"


@pytest.mark.parametrize("prior_interrupt", [False, True])
async def test_queries_and_restart_do_not_dispatch_interrupt_only_head(
    queue_case: QueueCase, monkeypatch: pytest.MonkeyPatch, prior_interrupt: bool,
) -> None:
    case = queue_case
    if prior_interrupt:
        previous = case.accept("更早已经完成的显式打断")
        await case.start(*previous)
        assert await case.executor.started.get() == previous[1].job_id
        record = await case.store.record(case.session_id, case.thread_id, previous[1].job_id)
        interrupt_id = create_prefixed_id("intr")
        case.jobs.accept_user_interrupt(record.cursor.admission, interrupt_id)
        await case.jobs.control(previous[1].job_id, JobControlRequest(action="cancel"),
                                interrupt_request_id=interrupt_id)
        await case.jobs.settle_jobs([previous[1].job_id])
    first = case.accept("结束后不能把 idle 传给下一项")
    finish = asyncio.Event()
    original = case.executor.run

    async def fail(job):
        if job.job_id != first[1].job_id:
            return await original(job)
        case.executor.started.put_nowait(job.job_id)
        await finish.wait()
        case.saver.mark_turn_terminal_status(session_id=case.session_id, thread_id=case.thread_id,
                                             turn_id=first[1].turn_id, status="failed")
        raise ValueError("无用户 interrupt 的执行失败")

    monkeypatch.setattr(case.executor, "run", fail)
    await case.start(*first)
    assert await case.executor.started.get() == first[1].job_id
    pending = case.accept("只在打断后执行", "after_execution_interrupt")
    await case.start(*pending, policy="after_execution_interrupt")
    loaded = await case.jobs._refresh_pending(case.session_id)
    task = case.jobs._jobs[first[1].job_id].task
    finish.set()
    await task
    revision = await case.store.snapshot_version(case.session_id)
    assert not case.jobs._thread_current_job
    for _ in range(2):
        await case.jobs.list(case.session_id)
        assert [item.job_id for item in (await case.jobs.list_pending(case.session_id)).requests] == [pending[1].job_id]
        await case.jobs.list_pending_summaries(case.session_id, limit=1)
    await case.jobs.start_restored_executions()
    await case.jobs._dispatch_loaded_pending(case.session_id, loaded)
    await case.jobs.notify_execution_boundary(case.session_id, "execution_interrupted", thread_id=case.thread_id, execution_id=case.saver.execution_admission_for_job(case.session_id, thread_id=case.thread_id, job_id=first[1].job_id).execution_id)
    assert case.executor.started.empty()
    assert await case.store.snapshot_version(case.session_id) == revision
    snapshot = await case.jobs.list_pending(case.session_id, thread_id=case.thread_id)
    changed = await case.jobs.update_pending_policy(case.session_id, pending[0].message_id,
        queue_dispatch_policy="after_execution", thread_id=case.thread_id, expected_thread_revision=snapshot.thread_revision)
    assert changed.active_job_id == pending[1].job_id and changed.requests == []


async def test_user_interrupt_boundary_survives_deferred_queue_dispatch(queue_case: QueueCase) -> None:
    case = queue_case
    first = case.accept("等待用户打断")
    await case.start(*first)
    assert await case.executor.started.get() == first[1].job_id
    pending = case.accept("打断后执行", "after_execution_interrupt")
    await case.start(*pending, policy="after_execution_interrupt")

    async def stop() -> None:
        record = await case.store.record(case.session_id, case.thread_id, first[1].job_id)
        interrupt_id = create_prefixed_id("intr")
        case.jobs.accept_user_interrupt(record.cursor.admission, interrupt_id)
        await case.jobs.control(first[1].job_id, JobControlRequest(action="cancel"),
                                interrupt_request_id=interrupt_id)
        await case.jobs.settle_jobs([first[1].job_id])
        assert case.executor.started.empty()

    await case.jobs.run_session_control_operation(case.session_id,
        stop,
        deadline=asyncio.get_running_loop().time() + 30)
    assert case.executor.started.empty()
    await case.jobs.start_restored_executions()
    assert await asyncio.wait_for(case.executor.started.get(), 5) == pending[1].job_id


@pytest.mark.asyncio
async def test_fifo_policy_and_cancel_use_original_admission_cursor(queue_case: QueueCase) -> None:
    case = queue_case
    first = case.accept("active")
    dispatch = await case.start(*first)
    assert await asyncio.wait_for(case.executor.started.get(), 5) == dispatch.job_id
    second = case.accept("queued")
    third = case.accept("tail", "after_execution_interrupt")
    await case.start(*second)
    await case.start(*third, policy="after_execution_interrupt")
    snapshot = await case.jobs.list_pending(case.session_id, thread_id=case.thread_id)
    assert [item.job_id for item in snapshot.requests] == [second[1].job_id, third[1].job_id]
    records = case.saver.execution_queue_snapshot(case.session_id, case.thread_id).records
    assert [item.enqueue_sequence for item in snapshot.requests] == [item.cursor.commit_id for item in records if item.phase == "queued"]
    changed = await case.jobs.update_pending_policy(case.session_id, third[0].message_id,
        queue_dispatch_policy="after_execution_interrupt", thread_id=case.thread_id, expected_thread_revision=snapshot.thread_revision)
    assert changed.snapshot_version > snapshot.snapshot_version
    with pytest.raises(RuntimeError, match="过期"):
        await case.jobs.update_pending_policy(case.session_id, third[0].message_id,
            queue_dispatch_policy="after_execution", thread_id=case.thread_id, expected_thread_revision=snapshot.thread_revision)
    removed = await case.jobs.remove_pending(case.session_id, second[0].message_id)
    assert [item.job_id for item in removed.requests] == [third[1].job_id]
    assert case.saver.execution_queue_record(case.session_id, case.thread_id, second[1].job_id).outcome == "cancelled"


@pytest.mark.asyncio
async def test_task_creation_failure_retains_claim_and_retries_original_job(queue_case: QueueCase, monkeypatch: pytest.MonkeyPatch) -> None:
    case = queue_case
    message, identity = case.accept("task window")
    original = case.jobs._start_job_task
    failed = False

    def fail_once(job):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("injected create_task failure")
        original(job)

    monkeypatch.setattr(case.jobs, "_start_job_task", fail_once)
    with pytest.raises(OSError, match="injected"):
        await case.start(message, identity)
    job = case.jobs._jobs[identity.job_id]
    frozen = case.saver.execution_queue_record(case.session_id, case.thread_id, job.job_id)
    assert frozen.phase == "started" and frozen.claim_generation == 1
    assert await case.store.claim(frozen) is None
    await case.jobs.start_restored_executions()
    assert case.jobs._jobs[job.job_id] is job
    assert await asyncio.wait_for(case.executor.started.get(), 5) == job.job_id
    assert case.executor.started.empty()


@pytest.mark.asyncio
async def test_queue_publication_error_rolls_back_acceptance(queue_case: QueueCase, monkeypatch: pytest.MonkeyPatch) -> None:
    case = queue_case
    def reject(*args, **kwargs):
        raise OSError("injected queue publication failure")
    monkeypatch.setattr(case.saver._storage.executions, "publish_execution_queue_input", reject)
    with pytest.raises(OSError, match="injected"):
        case.accept("不得留下接受一半的请求")
    with case.saver._storage.storage.read_connection(case.session_id, case.thread_id) as connection:
        assert connection.execute("SELECT COUNT(*) FROM turn_acceptances").fetchone() == (0,)
        assert connection.execute("SELECT COUNT(*) FROM executions").fetchone() == (0,)
        assert connection.execute("SELECT COUNT(*) FROM execution_queue").fetchone() == (0,)


@pytest.mark.parametrize("loaded", [False, True])
async def test_delete_cancels_durable_entries_before_discarding_jobs(queue_case: QueueCase, loaded: bool) -> None:
    case = queue_case
    first = case.accept("删除前已接受")
    if loaded:
        await case.start(*first)
        assert await asyncio.wait_for(case.executor.started.get(), 5) == first[1].job_id
    second = case.accept("尚未调用 start_job")
    deleted = await case.jobs.run_session_control_operation(
        case.session_id, lambda: case.jobs.stop_session_jobs(case.session_id),
        deadline=asyncio.get_running_loop().time() + 30,
    )
    assert deleted == 2
    assert case.saver.execution_queue_snapshot(case.session_id, case.thread_id).records == ()
    for _, identity in [first, second]:
        record = case.saver.execution_queue_record(case.session_id, case.thread_id, identity.job_id)
        assert record.phase == "terminal" and record.outcome == "cancelled"
        assert identity.job_id not in case.jobs._jobs
    assert case.executor.started.empty()
    assert not case.jobs._thread_current_job


async def test_stop_keeps_user_input_but_cancels_accepted_internal_continuation(queue_case: QueueCase) -> None:
    case = queue_case
    original = case.accept("退出前的原用户任务")
    record = case.saver.execution_queue_record(case.session_id, case.thread_id, original[1].job_id)
    claim = await case.store.claim(record)
    assert claim is not None
    await claim.start()
    await claim.close()
    admission = record.cursor.admission
    pause = await case.store.pause(case.session_id, case.thread_id, execution_id=admission.execution_id)
    case.saver.mark_execution_lost(case.session_id, thread_id=case.thread_id, turn_id=admission.turn_id,
                                   execution_id=admission.execution_id)
    case.jobs.restore_paused_threads((pause,))
    resumed_job_id = case.jobs.reserve_internal_job_id()
    case.saver.resume_turn(case.session_id, thread_id=case.thread_id, turn_id=admission.turn_id,
                          job_id=resumed_job_id, pause_id=pause.pause_id, expected_execution_id=admission.execution_id)
    intent = InternalExecutionIntent(create_prefixed_id("msg"), create_prefixed_id("exec"), create_prefixed_id("admission"))
    job_id = case.jobs.reserve_internal_job_id()
    now = datetime.now(UTC).isoformat()
    prepared = internal_message_factory.build(kind="execution_resume", control="已接受但尚未释放暂停门的旧继续任务",
        sections=(PromptSection("control_context", {"previous_execution_id": "exec_lost"}),))
    case.saver.admit_internal_execution(
        case.session_id, thread_id=case.thread_id, job_id=job_id, intent=intent,
        queue_input=ExecutionQueueInput(intent, intent.message_id, "default", "default", "after_execution", None, None, now),
        message=HumanMessage(id=intent.message_id, content=prepared.content,
            response_metadata={"message_id": intent.message_id, "created_at": now, "message_metadata": prepared.metadata}),
    )
    _, user = case.accept("完全打断仍须保留的用户输入")
    await case.jobs.run_session_control_operation(case.session_id, lambda: case.jobs.stop_session_jobs(
        case.session_id, delete_records=False, discard_pending=False, pause_pending=True,
    ), deadline=asyncio.get_running_loop().time() + 5)
    # 冷读原 owner，确认取消真正落盘，而非仅移除内存队列。
    cold = RolloutCheckpointSaver(sessions_dir=case.workspace.sessions_root)
    for cancelled_id in (job_id, resumed_job_id):
        cancelled = cold.execution_queue_record(case.session_id, case.thread_id, cancelled_id)
        assert (cancelled.phase, cancelled.outcome) == ("terminal", "cancelled")
    pending = cold.execution_queue_snapshot(case.session_id, case.thread_id)
    assert [row.cursor.admission.job_id for row in pending.records] == [user.job_id]
    assert pending.pause is not None and pending.pause.execution_id is None
    await case.jobs.control_thread_advancement(case.session_id, case.thread_id, action="resume", expected_execution_id=None)
    assert await asyncio.wait_for(case.executor.started.get(), 5) == user.job_id
    assert case.executor.started.empty()


async def test_failed_successor_dispatch_keeps_terminal_and_settles_on_reconnect(
    queue_case: QueueCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = queue_case
    streams = MessageStreamStore(path_resolver=case.workspace.resolver)
    case.jobs.bind_thread_settlement(wake_continuations=lambda: False, publish=streams.publish_thread_settled)
    first = case.accept("当前执行")
    await case.start(*first)
    assert await asyncio.wait_for(case.executor.started.get(), 5) == first[1].job_id
    pending = case.accept("等待后的输入")
    await case.start(*pending)

    async def fail_claim(*args, **kwargs):
        raise OSError("队首领取失败")

    with monkeypatch.context() as failing:
        failing.setattr(case.store, "claim", fail_claim)
        await case.jobs.control(first[1].job_id, JobControlRequest(action="cancel"))
        with pytest.raises(OSError, match="队首领取失败"):
            await case.jobs.settle_jobs([first[1].job_id])
    with pytest.RaisesGroup(OSError, match="Job 后台终态收尾失败"):
        await case.jobs.drain_finalizations()
    finished = await case.store.record(case.session_id, case.thread_id, first[1].job_id)
    still_queued = await case.store.record(case.session_id, case.thread_id, pending[1].job_id)
    assert (finished.phase, finished.outcome) == ("terminal", "cancelled")
    assert still_queued.phase == "queued"

    async def history_version():
        return TranscriptHistoryVersionDTO(projection_epoch=1, history_view_revision=0)

    for _ in range(2):
        async with aclosing(streams.thread_records(
            session_id=case.session_id, thread_id=case.thread_id, turn_stream_id=None,
            after_seq=0, read_history_version=history_version,
        )) as records:
            async with asyncio.timeout(5):
                await anext(records)
                assert await anext(records) == TranscriptSettledDTO(job_id=first[1].job_id)
    await case.jobs.dispatch_composer_input(case.session_id, case.thread_id)
    assert await asyncio.wait_for(case.executor.started.get(), 5) == pending[1].job_id


async def test_delete_queue_write_failure_keeps_active_task_and_remaining_fifo(
    queue_case: QueueCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = queue_case
    first = case.accept("保持原执行")
    await case.start(*first)
    assert await asyncio.wait_for(case.executor.started.get(), 5) == first[1].job_id
    active = case.jobs._jobs[first[1].job_id]
    task = active.task
    original_status = active.status
    second = case.accept("先提交取消")
    third = case.accept("取消落盘失败")
    await case.start(*second)
    await case.start(*third)
    original_writer = case.saver.mark_job_terminal_status

    def fail_tail(**kwargs):
        if kwargs["job_id"] == third[1].job_id:
            raise OSError("injected delete queue terminal failure")
        return original_writer(**kwargs)

    monkeypatch.setattr(case.saver, "mark_job_terminal_status", fail_tail)
    with pytest.raises(OSError, match="injected delete queue terminal failure"):
        await case.jobs.run_session_control_operation(
            case.session_id, lambda: case.jobs.stop_session_jobs(case.session_id),
            deadline=asyncio.get_running_loop().time() + 30,
        )
    assert (case.session_id, None) not in case.jobs._closed_scopes
    assert active.status == original_status and active.cancellation_reason is None
    assert active.task is task and task is not None and not task.done()
    assert case.jobs._thread_current_job[(case.session_id, case.thread_id)] == first[1].job_id
    assert case.jobs._jobs[second[1].job_id].status == JobStatus.cancelled
    with pytest.raises(ValueError, match="队列中不存在"):
        case.jobs._pending_queue.entry(second[1].job_id)
    assert case.jobs._pending_queue.entry(third[1].job_id).job_id == third[1].job_id
    snapshot = await case.jobs.list_pending(case.session_id)
    assert [entry.job_id for entry in snapshot.requests] == [third[1].job_id]
    assert case.jobs._jobs[first[1].job_id] is active and active.task is task
    assert case.executor.started.empty()

    monkeypatch.setattr(case.saver, "mark_job_terminal_status", original_writer)
    assert await case.jobs.run_session_control_operation(
        case.session_id, lambda: case.jobs.stop_session_jobs(case.session_id),
        deadline=asyncio.get_running_loop().time() + 30,
    ) == 3
    assert case.saver.execution_queue_snapshot(case.session_id, case.thread_id).records == ()
    for _, identity in [first, second, third]:
        record = case.saver.execution_queue_record(case.session_id, case.thread_id, identity.job_id)
        assert record.phase == "terminal" and record.outcome == "cancelled"
    assert case.executor.started.empty() and not case.jobs._thread_current_job
