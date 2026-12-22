import hashlib
from asyncio import Lock
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.identifier import uuid7_datetime_from_hex
from app.core.job_event_bus import JobEventBus
from app.core.session_control_store import SessionControlStore
from app.domain.itemized.execution_admission import (
    InternalExecutionIntent,
    TurnExecutionIdentity,
)
from app.domain.itemized.execution_queue import ExecutionQueueInput
from app.prompting import PromptSection, internal_message_factory
from app.schemas.internal_v2.common import JobStatus, MessageRole
from app.schemas.internal_v2.message import AttachmentRef, MessageDTO
from app.schemas.internal_v2.turn import TurnHistoryLoadRequest
from app.services.business.job.pending_queue import JobPendingQueue
from app.services.business.job.pending_request_controller import (
    JobPendingRequestController,
)
from app.services.business.job.service import JobService
from app.services.infrastructure.rollout_context.checkpoint.reader import (
    RolloutContextReader,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_history.reader import RolloutHistoryReader
from tests.support.graph_binding import TEST_THREAD_GRAPH_BINDING_JSON
from tests.support.message_service import build_message_service
from tests.unit.services.business.job.test_pending_persistence import (
    pending_input_owner as pending_input_owner,  # noqa: PLC0414
)
from tests.unit.services.business.job.test_pending_persistence import (
    store_factory as store_factory,  # noqa: PLC0414
)

_MODEL_PLAN_METADATA = {"backyard_model_plan_id": "default"}


class _DummyJobExecutor:
    async def run(self, job):
        return "ok"


class _DummyTask:
    def done(self) -> bool:
        return False

    def cancel(self) -> None:
        return None


def _service(monkeypatch: pytest.MonkeyPatch, session_lifecycle_guard, *, job_service_factory) -> JobService:
    service = job_service_factory(
        job_event_bus=JobEventBus(),
        job_executor=_DummyJobExecutor(),
        session_lifecycle_guard=session_lifecycle_guard,
    )
    monkeypatch.setattr(
        service,
        "_start_job_task",
        lambda job: setattr(job, "task", _DummyTask()),
    )
    return service


@pytest.mark.asyncio
async def test_thread_pending_reads_keep_exact_active_slot_and_session_controls(job_service_factory,
    monkeypatch: pytest.MonkeyPatch, session_lifecycle_guard,
) -> None:
    service = _service(monkeypatch, session_lifecycle_guard, job_service_factory=job_service_factory)
    session_id = "session_scoped_pending"
    main_thread = "thr_main_pending"
    child_thread = "thr_child_pending"
    jobs = {}
    # child 先入槽；Session 首 slot 不能被 main 读取误用。
    for thread_id, label in [(child_thread, "child"), (main_thread, "main")]:
        for suffix in ["active", "queued"]:
            message_id = f"msg_{label}_{suffix}"
            jobs[message_id] = await service.start_job(
                session_id, message_id, thread_id=thread_id, message_id=message_id,
                message_created_at="2026-07-17T00:00:00+00:00",
                message_metadata=_MODEL_PLAN_METADATA,
            )

    aggregate = await service.list_pending(session_id)
    assert aggregate.thread_id is None
    assert aggregate.active_job_id == jobs["msg_child_active"].job_id
    assert [item.message_id for item in aggregate.requests] == ["msg_child_queued", "msg_main_queued"]

    main = await service.list_pending(session_id, thread_id=main_thread)
    assert main.thread_id == main_thread
    assert main.active_job_id == jobs["msg_main_active"].job_id
    assert [(item.message_id, item.position) for item in main.requests] == [("msg_main_queued", 0)]
    # 策略修改只返回目标 Thread；聚合读取不成为它的 CAS 依据。
    child = await service.list_pending(session_id, thread_id=child_thread)
    with pytest.raises(ValueError, match="不属于目标 Thread"):
        await service.update_pending_policy(session_id, "msg_child_queued", queue_dispatch_policy="after_execution_interrupt",
            thread_id=main_thread, expected_thread_revision=main.thread_revision)
    changed = await service.update_pending_policy(
        session_id, "msg_child_queued", queue_dispatch_policy="after_execution_interrupt",
        thread_id=child_thread, expected_thread_revision=child.thread_revision,
    )
    assert changed.thread_id == child_thread
    assert [(item.message_id, item.queue_dispatch_policy) for item in changed.requests] == [
        ("msg_child_queued", "after_execution_interrupt"),
    ]


@pytest.mark.asyncio
async def test_pending_controls_policy_remove_without_reordering(job_service_factory,
    monkeypatch, session_lifecycle_guard, tmp_path, session_bundle_factory,
    pending_input_owner, store_factory,
):
    sessions_dir = tmp_path / "sessions"
    session_id = "ses_019b990a9cce734bbccc60ec5321f320"
    session_bundle_factory(sessions_dir, session_id)
    saver = pending_input_owner._checkpointer
    thread_id = pending_input_owner._resolve_main_thread_id(session_id)
    store = store_factory(sessions_dir)
    service = job_service_factory(
        job_event_bus=JobEventBus(), job_executor=_DummyJobExecutor(),
        session_lifecycle_guard=session_lifecycle_guard, execution_queue_service=store,
        input_owner=pending_input_owner, terminal_status_writer=saver,
    )
    monkeypatch.setattr(service, "_start_job_task", lambda job: setattr(job, "task", _DummyTask()))

    async def accepted(content, message_id, queue_dispatch_policy="after_execution"):
        binding = service.reserve_user_execution_identity()
        now = datetime.now(UTC)
        pending_input_owner.accept_user_message(MessageDTO(
            message_id=message_id, session_id=session_id, thread_id=thread_id, role=MessageRole.user,
            content=content, created_at=now, updated_at=now,
        ), execution_identity=binding, queue_input=ExecutionQueueInput(
            execution_binding=binding, message_id=message_id, agent_id="default", model_plan_id="default",
            queue_dispatch_policy=queue_dispatch_policy, gateway_id=None, request_id=None, created_at=now.isoformat(),
        ))
        return await service.start_job(
            session_id, content, thread_id=thread_id, message_id=message_id,
            message_created_at=now.isoformat(), execution_binding=binding, queue_dispatch_policy=queue_dispatch_policy,
            message_metadata=_MODEL_PLAN_METADATA,
        )

    active = await accepted("active", "msg_active")
    queued = await accepted("queued", "msg_queued")
    tail = await accepted("tail", "msg_tail", "after_execution_interrupt")
    snapshot = await service.list_pending(session_id, thread_id=thread_id)
    assert [item.message_id for item in snapshot.requests] == ["msg_queued", "msg_tail"]
    assert [item.enqueue_sequence for item in snapshot.requests] == [2, 3]
    assert all(item.status == "queued" for item in snapshot.requests)
    summaries = await service.list_pending_summaries(session_id, thread_id=thread_id, limit=1)
    assert summaries.thread_id == thread_id
    assert summaries.active_job_id == active.job_id
    assert summaries.request_count == 2 and summaries.truncated is True
    assert [(item.message_id, item.thread_id) for item in summaries.requests] == [("msg_queued", thread_id)]
    changed = await service.update_pending_policy(
        session_id, "msg_tail", queue_dispatch_policy="after_execution_interrupt",
        thread_id=thread_id, expected_thread_revision=snapshot.thread_revision,
    )
    assert [(item.message_id, item.content, item.queue_dispatch_policy) for item in changed.requests] == [
        ("msg_queued", "queued", "after_execution"), ("msg_tail", "tail", "after_execution_interrupt"),
    ]
    exact = await service.list_pending(session_id, thread_id=thread_id)
    reordered = await service.reorder_pending(session_id, thread_id,
        message_ids=("msg_tail", "msg_queued"), expected_thread_revision=exact.thread_revision)
    assert [item.message_id for item in reordered.requests] == ["msg_tail", "msg_queued"]
    assert [item.enqueue_sequence for item in reordered.requests] == [3, 2]
    assert [item.queue_dispatch_policy for item in reordered.requests] == ["after_execution_interrupt", "after_execution"]
    with saver._storage.storage.read_connection(session_id, thread_id, "") as connection:
        original = connection.execute("SELECT turn_id,turn_ordinal,root_input_item_id FROM turn_records ORDER BY turn_ordinal").fetchall()
    removed = await service.remove_pending(session_id, "msg_queued")
    assert [item.message_id for item in removed.requests] == ["msg_tail"]
    assert [item.input.message_id for item in (await store.load(session_id)).records] == ["msg_tail"]
    extra = await accepted("also queued", "msg_extra")
    assert len((await service.list_pending(session_id)).requests) == 2
    withdrawn = await service.withdraw_pending(session_id, thread_id, message_ids=("msg_tail", "msg_extra"))
    assert withdrawn.outcomes == {"msg_tail": "withdrawn", "msg_extra": "withdrawn"}
    assert withdrawn.snapshot.requests == [] and withdrawn.snapshot.active_job_id == active.job_id
    assert (await store.load(session_id)).records == ()
    cancelled_jobs = {queued.job_id, tail.job_id, extra.job_id}
    with saver._storage.storage.read_connection(session_id, thread_id, "") as connection:
        assert connection.execute("SELECT turn_id,turn_ordinal,root_input_item_id FROM turn_records ORDER BY turn_ordinal").fetchall()[:3] == original
        assert {row[0] for row in connection.execute("SELECT job_id FROM executions WHERE outcome='cancelled'")} == cancelled_jobs
        assert connection.execute("SELECT COUNT(*) FROM model_calls").fetchone() == (0,)
    # 冷 owner 读取同一 cancelled 历史，重启队列不会再次派发已撤回输入。
    with RolloutCheckpointSaver(sessions_dir=sessions_dir) as restarted:
        owner = build_message_service(sessions_dir, checkpointer=restarted, workspace_root=tmp_path)
        restored = job_service_factory(
            job_event_bus=JobEventBus(), job_executor=_DummyJobExecutor(),
            session_lifecycle_guard=session_lifecycle_guard, execution_queue_service=store,
            input_owner=owner, terminal_status_writer=restarted,
        )
        assert (await restored.list_pending(session_id)).requests == [] and restored._jobs == {}
        history = RolloutHistoryReader(RolloutContextReader(restarted._storage)).load(
            session_id, thread_id, TurnHistoryLoadRequest(direction="tail", turns=4),
        )
        cancelled = [turn for turn in history.items if turn.status == "cancelled"]
        assert [turn.user_messages[0].content for turn in cancelled] == ["queued", "tail", "also queued"]


@pytest.mark.asyncio
async def test_job_service_selects_interruptible_execution_by_exact_active_slot(
    job_service_factory, monkeypatch, session_lifecycle_guard,
):
    service = _service(monkeypatch, session_lifecycle_guard=session_lifecycle_guard, job_service_factory=job_service_factory)
    session_id = "session_execution_binding"
    main = "thr_main_binding"
    sibling = "thr_sibling_binding"
    jobs = []
    for thread_id in (main, main, sibling):
        index = len(jobs)
        jobs.append(await service.start_job(
            session_id, f"input {index}", thread_id=thread_id, message_id=f"msg_binding_{index}",
            message_created_at="2026-07-17T00:00:00+00:00", message_metadata=_MODEL_PLAN_METADATA,
        ))
    original, successor, neighbor = jobs
    assert service.interruptible_execution(session_id, main).job_id == original.job_id
    assert service.interruptible_execution(session_id, sibling).job_id == neighbor.job_id
    assert service.interruptible_execution("other_session", main) is None

    service._jobs[original.job_id].status = JobStatus.interrupt_pending
    assert service.interruptible_execution(session_id, main) is None
    assert service.interruptible_execution(session_id, sibling).job_id == neighbor.job_id
    assert service._jobs[successor.job_id].status == JobStatus.queued


@pytest.mark.asyncio
async def test_internal_job_allocates_one_id_when_reservation_is_absent(job_service_factory,
    monkeypatch, session_lifecycle_guard
):
    service = _service(monkeypatch, session_lifecycle_guard=session_lifecycle_guard, job_service_factory=job_service_factory)
    reservations: list[str] = []
    monkeypatch.setattr(
        service,
        "reserve_internal_job_id",
        lambda: reservations.append("allocated") or "job_allocated_once",
    )
    execution_binding = InternalExecutionIntent(
        message_id="msg_internal_allocation",
        execution_id="intr_internal_allocation",
        admission_idempotency_key="adm_internal_allocation",
    )

    dispatch = await service.start_job(
        "session_internal_allocation",
        "internal message",
        thread_id="thr_session_internal_allocation",
        execution_binding=execution_binding,
        message_id=execution_binding.message_id,
        message_created_at="2026-07-17T00:00:00+00:00",
        message_metadata=_MODEL_PLAN_METADATA,
    )

    assert dispatch.job_id == "job_allocated_once"
    assert reservations == ["allocated"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reserved_job_id", ["", " \t\n"])
async def test_blank_reserved_internal_job_id_fails_before_preparation(job_service_factory,
    reserved_job_id: str,
    monkeypatch: pytest.MonkeyPatch,
    session_lifecycle_guard,
) -> None:
    service = _service(monkeypatch, session_lifecycle_guard=session_lifecycle_guard, job_service_factory=job_service_factory)
    session_id = "session_blank_reserved_internal_job_id"
    reservations: list[str] = []
    starts: list[str] = []
    preparations: list[str] = []
    monkeypatch.setattr(
        service,
        "reserve_internal_job_id",
        lambda: reservations.append("allocated") or "job_unexpected",
    )
    monkeypatch.setattr(service, "_start_job_task", lambda job: starts.append(job.job_id))
    original_start_job_prepared = service._start_job_prepared

    async def tracked_start_job_prepared(*args, **kwargs):
        preparations.append("called")
        return await original_start_job_prepared(*args, **kwargs)

    monkeypatch.setattr(service, "_start_job_prepared", tracked_start_job_prepared)
    execution_binding = InternalExecutionIntent(
        message_id="msg_blank_reserved_internal_job_id",
        execution_id="intr_blank_reserved_internal_job_id",
        admission_idempotency_key="adm_blank_reserved_internal_job_id",
    )

    with pytest.raises(ValueError, match="预留 Job ID 必须是非空字符串"):
        await service.start_job(
            session_id,
            "internal message",
            thread_id=f"thr_{session_id}",
            execution_binding=execution_binding,
            reserved_job_id=reserved_job_id,
            message_id=execution_binding.message_id,
            message_created_at="2026-07-17T00:00:00+00:00",
        )

    assert reservations == []
    assert preparations == []
    assert starts == []
    assert service._jobs == {}
    assert service._pending_queue.queued_job_ids(session_id) == ()


@pytest.mark.asyncio
async def test_pending_request_projects_nullable_turn_id_from_execution_binding(job_service_factory,
    monkeypatch, session_lifecycle_guard
):
    service = _service(monkeypatch, session_lifecycle_guard=session_lifecycle_guard, job_service_factory=job_service_factory)
    session_id = "session_pending_turn_projection"
    await service.start_job(
        session_id,
        "active",
        thread_id=f"thr_{session_id}",
        message_id="msg_active_turn_projection",
        message_created_at="2026-07-17T00:00:00+00:00",
        message_metadata=_MODEL_PLAN_METADATA,
    )
    user_binding = service.reserve_user_execution_identity()
    user_job = await service.start_job(
        session_id,
        "queued user message",
        thread_id=f"thr_{session_id}",
        execution_binding=user_binding,
        message_id="msg_user_turn_projection",
        message_created_at="2026-07-17T00:00:01+00:00",
        message_metadata=_MODEL_PLAN_METADATA,
    )
    internal_binding = InternalExecutionIntent(
        message_id="msg_internal_turn_projection",
        execution_id="intr_turn_projection",
        admission_idempotency_key="adm_turn_projection",
    )
    internal_job = await service.start_job(
        session_id,
        "queued internal message",
        thread_id=f"thr_{session_id}",
        message_id=internal_binding.message_id,
        message_created_at="2026-07-17T00:00:02+00:00",
        execution_binding=internal_binding,
        message_metadata=_MODEL_PLAN_METADATA,
    )

    snapshot = await service.list_pending(session_id)
    user_request = next(
        item for item in snapshot.requests if item.job_id == user_job.job_id
    )
    internal_request = next(
        item for item in snapshot.requests if item.job_id == internal_job.job_id
    )
    assert user_request.turn_id == user_binding.turn_id
    assert user_request.turn_id != user_job.job_id
    assert internal_request.turn_id is None


def test_execution_bindings_reject_reused_identity_values():
    with pytest.raises(ValueError, match="彼此独立"):
        TurnExecutionIdentity(
            job_id="job_same",
            turn_id="job_same",
            admission_idempotency_key="adm_other",
        )

    with pytest.raises(ValueError, match="彼此独立"):
        InternalExecutionIntent(
            message_id="msg_same",
            execution_id="intr_same",
            admission_idempotency_key="intr_same",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("thread_scope", [False, True])
async def test_pending_request_uses_safe_display_content(job_service_factory,
    monkeypatch, session_lifecycle_guard, thread_scope,
):
    service = _service(monkeypatch, session_lifecycle_guard=session_lifecycle_guard, job_service_factory=job_service_factory)
    session_id = "session_internal_display"
    await service.start_job(
        session_id,
        "active",
        thread_id=f"thr_{session_id}",
        message_id="msg_active",
        message_created_at="2026-07-17T00:00:00+00:00",
        message_metadata=_MODEL_PLAN_METADATA,
    )
    prepared = internal_message_factory.build(
        kind="generated_session_result",
        control="处理生成结果。",
        sections=(
            PromptSection("control_context", {"secret_route": "ses_private"}),
            PromptSection("generated_session_result", "内部结果"),
        ),
        display_content="生成分支已结束，主会话正在处理返回结果。",
    )
    await service.start_job(
        session_id,
        prepared.content,
        thread_id=f"thr_{session_id}",
        message_id="msg_internal",
        message_created_at="2026-07-17T00:00:01+00:00",
        message_metadata={**prepared.metadata, **_MODEL_PLAN_METADATA},
    )

    snapshot = await service.list_pending(session_id, thread_id=f"thr_{session_id}" if thread_scope else None)

    internal = next(
        item for item in snapshot.requests if item.message_id == "msg_internal"
    )
    assert internal.content == "生成分支已结束，主会话正在处理返回结果。"
    assert "generated_session_result" not in internal.content
    assert "secret_route" not in internal.message_metadata
    assert "backyard_model_plan_id" not in internal.message_metadata


@pytest.mark.asyncio
async def test_stale_policy_update_is_rejected(job_service_factory, monkeypatch, session_lifecycle_guard):
    service = _service(monkeypatch, session_lifecycle_guard=session_lifecycle_guard, job_service_factory=job_service_factory)
    session_id = "session_stale_policy"
    await service.start_job(
        session_id,
        "active",
        thread_id=f"thr_{session_id}",
        message_id="msg_active",
        message_created_at="2026-07-17T00:00:00+00:00",
        message_metadata=_MODEL_PLAN_METADATA,
    )
    queued = await service.start_job(
        session_id,
        "queued",
        thread_id=f"thr_{session_id}",
        message_id="msg_queued",
        message_created_at="2026-07-17T00:00:01+00:00",
        message_metadata=_MODEL_PLAN_METADATA,
    )

    with pytest.raises(RuntimeError, match="快照已过期"):
        await service.update_pending_policy(
            session_id,
            "msg_queued",
            queue_dispatch_policy="after_execution_interrupt",
            thread_id=f"thr_{session_id}", expected_thread_revision=(queued.queue_snapshot_version or 0) - 1,
        )


@pytest.mark.asyncio
async def test_promoted_pending_head_exposes_no_waiting_reason(job_service_factory,
    monkeypatch, session_lifecycle_guard
):
    """待处理 DTO 不得把「等待队首」暴露给已升为队首的条目。

    改前 ``_bump`` 用「已有理由 or 新理由」计算位置理由，写过的「等待队首」
    永不失效：撤回原队首后，接替者在其 DTO.waiting_reason 里仍对外宣称
    「等待队首」，前端 PendingQueueDetails 会把它渲染成 hover 提示，而此时它恰恰
    就是可立即投递的队首。
    """
    service = _service(monkeypatch, session_lifecycle_guard=session_lifecycle_guard, job_service_factory=job_service_factory)
    session_id = "session_promoted_head"
    await service.start_job(
        session_id,
        "active",
        thread_id=f"thr_{session_id}",
        message_id="msg_active",
        message_created_at="2026-07-17T00:00:00+00:00",
        message_metadata=_MODEL_PLAN_METADATA,
    )
    await service.start_job(
        session_id,
        "queued",
        thread_id=f"thr_{session_id}",
        message_id="msg_queued",
        message_created_at="2026-07-17T00:00:01+00:00",
        queue_dispatch_policy="after_execution",
        message_metadata=_MODEL_PLAN_METADATA,
    )
    await service.start_job(
        session_id,
        "tail",
        thread_id=f"thr_{session_id}",
        message_id="msg_tail",
        message_created_at="2026-07-17T00:00:02+00:00",
        queue_dispatch_policy="after_execution",
        message_metadata=_MODEL_PLAN_METADATA,
    )

    wait_reason_before = {
        item.message_id: item.waiting_reason
        for item in (await service.list_pending(session_id)).requests
    }
    assert wait_reason_before == {"msg_queued": None, "msg_tail": "等待队首"}

    after_remove = await service.remove_pending(session_id, "msg_queued")

    promoted = next(
        item for item in after_remove.requests if item.message_id == "msg_tail"
    )
    assert promoted.waiting_reason is None


@pytest.mark.asyncio
async def test_clear_thread_pending_preserves_sibling_fifo_active_jobs_and_durable_inputs(
    job_service_factory, monkeypatch, session_lifecycle_guard, tmp_path,
    session_bundle_factory, pending_input_owner, store_factory,
):
    sessions_dir = tmp_path / "sessions"
    session_id = "ses_019b990a9cce734bbccc60ec5321f320"
    session_dir = session_bundle_factory(sessions_dir, session_id)
    main = pending_input_owner._resolve_main_thread_id(session_id)
    child = "thr_019b990a9cce734bbccc60ec5321f321"
    control = SessionControlStore(session_dir / "session-control.sqlite")
    try:
        key = "pending-sibling"
        control.create_or_get_thread_creation_record(
            idempotency_key=key, initial_state="idle", preimage_hash="a" * 64,
            graph_binding=TEST_THREAD_GRAPH_BINDING_JSON, capability_profile="{}",
            created_at=uuid7_datetime_from_hex(child[4:]), thread_id=child,
        )
        control.freeze_thread_creation_artifact_manifest(
            key, artifact_manifest="{}",
            artifact_manifest_hash=hashlib.sha256(b"{}").hexdigest(),
        )
        published = control.publish_thread_creation_record(key, session_id=session_id)
        (session_dir / published.final_relative_locator).mkdir(parents=True)
    finally:
        control.close()
    saver = pending_input_owner._checkpointer
    store = store_factory(sessions_dir)
    service = job_service_factory(
        job_event_bus=JobEventBus(), job_executor=_DummyJobExecutor(),
        session_lifecycle_guard=session_lifecycle_guard, execution_queue_service=store,
        input_owner=pending_input_owner, terminal_status_writer=saver,
    )
    monkeypatch.setattr(service, "_start_job_task", lambda job: setattr(job, "task", _DummyTask()))
    jobs = {}
    for thread, label in [(main, "main"), (child, "child")]:
        for suffix in ["active", "queued", "tail"]:
            message_id = f"msg_{label}_{suffix}"
            binding = service.reserve_user_execution_identity()
            now = datetime.now(UTC)
            pending_input_owner.accept_user_message(MessageDTO(
                message_id=message_id, session_id=session_id, thread_id=thread,
                role=MessageRole.user, content=message_id, created_at=now, updated_at=now,
            ), execution_identity=binding, queue_input=ExecutionQueueInput(
                execution_binding=binding, message_id=message_id, agent_id="default", model_plan_id="default",
                queue_dispatch_policy="after_execution", gateway_id=None, request_id=None, created_at=now.isoformat(),
            ))
            jobs[message_id] = await service.start_job(
                session_id, message_id, thread_id=thread, message_id=message_id,
                message_created_at=now.isoformat(), execution_binding=binding,
                message_metadata=_MODEL_PLAN_METADATA,
            )
    before = await service.list_pending(session_id, thread_id=main)
    sibling = await service.list_pending(session_id, thread_id=child)
    withdrawn = await service.withdraw_pending(
        session_id, main, message_ids=("msg_main_queued", "msg_main_tail", "msg_child_queued"),
    )
    assert withdrawn.outcomes == {"msg_main_queued": "withdrawn", "msg_main_tail": "withdrawn", "msg_child_queued": "not_pending"}
    cleared = withdrawn.snapshot
    assert cleared.thread_id == main and cleared.requests == []
    assert cleared.active_job_id == jobs["msg_main_active"].job_id
    assert cleared.snapshot_version > before.snapshot_version
    assert service._jobs[jobs["msg_main_active"].job_id].status == "running"
    assert service._jobs[jobs["msg_child_active"].job_id].status == "running"
    assert service._jobs[jobs["msg_main_queued"].job_id].status == "cancelled"
    assert service._jobs[jobs["msg_main_tail"].job_id].status == "cancelled"
    child_snapshot = await service.list_pending(session_id, thread_id=child)
    assert [(item.message_id, item.enqueue_sequence, item.position, item.queue_dispatch_policy) for item in child_snapshot.requests] == [
        (item.message_id, item.enqueue_sequence, item.position, item.queue_dispatch_policy) for item in sibling.requests
    ]
    assert child_snapshot.active_job_id == sibling.active_job_id
    assert [item.input.message_id for item in (await store.load(session_id)).records] == ["msg_child_queued", "msg_child_tail"]
    with saver._storage.storage.read_connection(session_id, main, "") as connection:
        assert {row[0] for row in connection.execute("SELECT job_id FROM executions WHERE outcome='cancelled'")} == {
            jobs["msg_main_queued"].job_id, jobs["msg_main_tail"].job_id,
        }
    child_withdrawn = await service.withdraw_pending(session_id, child, message_ids=("msg_child_queued", "msg_child_tail"))
    assert child_withdrawn.snapshot.thread_id == child and child_withdrawn.snapshot.requests == []
    assert (await store.load(session_id)).records == ()
    assert service._jobs[jobs["msg_child_active"].job_id].status == "running"


@pytest.mark.asyncio
async def test_take_pending_rejects_missing_attachment_before_queue_mutation():
    reference = AttachmentRef(file_id="backyard://gateway/attachment/original/missing.txt")
    pending = SimpleNamespace(message_id="message", operation_id="operation", job_id=None,
                              task_trigger=None, attachments=[reference])
    withdraw = AsyncMock(return_value={"message": "withdrawn"})
    queue = SimpleNamespace(
        snapshot=AsyncMock(return_value=SimpleNamespace(requests=[pending])),
        withdraw_composer_inputs=withdraw,
    )

    def verify(attachments):
        assert attachments == [reference]
        raise FileNotFoundError("附件文件不存在")

    service = JobPendingRequestController(
        pending_queue=JobPendingQueue(), lock=Lock(), get_jobs=dict, get_current_jobs=dict,
        persist_terminal_status=AsyncMock(), input_owner=SimpleNamespace(verify_attachment_references=verify),
        execution_queue=queue, guard=None,
    )
    with pytest.raises(RuntimeError, match="附件无法取回，消息留在原队列"):
        await service.withdraw("session", "thread", ("message",), for_edit=True)
    withdraw.assert_not_awaited()
    assert await service.withdraw("session", "thread", ("message",)) == {"message": "withdrawn"}
