from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.core.job_event_bus import JobEventBus
from app.core.session_control_store.contracts import ThreadSelection
from app.core.session_lifecycle_gate import OperationHolderGate
from app.core.turn_execution_scope import TurnExecutionScopeRegistry
from app.domain.itemized.execution_admission import (
    TurnExecutionIdentity,
)
from app.domain.itemized.execution_queue import ComposerQueueReceipt
from app.domain.itemized.hashing import sha256_jcs
from app.schemas.internal_v2.common import MessageRole
from app.schemas.internal_v2.job import JobDispatchSnapshotDTO
from app.schemas.internal_v2.message import (
    MessageCreateRequest,
    MessageDTO,
    MessageRunRequest,
    RunOptions,
)
from app.services.business.job.input_admission import ThreadInputAdmission
from app.services.infrastructure.rollout_context.storage.primitives import (
    _RolloutOperationLock,
)
from app.services.orchestration.session_messages import SessionMessageOrchestrator
from tests.support.api_helpers import new_message_operation_id


@dataclass(frozen=True, slots=True)
class _PreparedChildDispatchContext:
    session_orchestrator: SessionMessageOrchestrator
    message_service: _FakeMessageService
    job_service: MagicMock
    job_event_bus: JobEventBus
    session_service: _FakeSessionService


@pytest.fixture
def execution_scope_registry() -> TurnExecutionScopeRegistry:
    return TurnExecutionScopeRegistry()


@pytest.fixture
def attachment_holder(tmp_path):
    return OperationHolderGate(tmp_path / "sessions", namespace="attachment_ingest")


@pytest.fixture
def prepared_child_dispatch_context(attachment_holder, execution_scope_registry):
    messages = _FakeMessageService()
    jobs = MagicMock()
    jobs.started = []

    async def run_preparation(_session_id, operation):
        return await operation()

    async def start_job(session_id, _content, **kwargs):
        jobs.started.append((session_id, kwargs))
        return _running_dispatch(session_id, "job_prepared_child").model_copy(
            update={"thread_id": kwargs["thread_id"]}
        )

    jobs.thread_input_admission = ThreadInputAdmission().hold
    jobs.run_session_preparation = run_preparation
    jobs.start_job = start_job
    bus = JobEventBus()
    sessions = _FakeSessionService("default", thread_id="thr_catalog_main")
    orchestrator = SessionMessageOrchestrator(
        execution_scope_registry=execution_scope_registry,
        attachment_holder=attachment_holder,
        message_service=messages,
        session_service=sessions,
        job_service=jobs,
        job_event_bus=bus,
    )
    return _PreparedChildDispatchContext(
        session_orchestrator=orchestrator,
        message_service=messages,
        job_service=jobs,
        job_event_bus=bus,
        session_service=sessions,
    )


@pytest.mark.asyncio
async def test_existing_child_message_keeps_persisted_owner_through_acceptance_job_and_event(
    prepared_child_dispatch_context,
):
    context = prepared_child_dispatch_context
    queue = await context.job_event_bus.subscribe("job_prepared_child", subscriber_kind="test_owner")
    prepared = await context.session_orchestrator.prepare_user_message(
        "ses_prepared_child", "只发送给 child", thread_id="thr_prepared_child"
    )
    result = await context.session_orchestrator.dispatch_existing_message(
        prepared.session_id, prepared,
        execution_binding=_user_identity("job_prepared_child"),
    )
    assert context.message_service.accepted_messages[0][0] is prepared
    assert context.message_service.accepted_messages[0][0].thread_id == "thr_prepared_child"
    assert context.job_service.started[0][1]["thread_id"] == "thr_prepared_child"
    assert result.thread_id == "thr_prepared_child"
    event = queue.get_nowait()
    assert event.payload.thread_id == "thr_prepared_child"
    context.session_service.path_resolver.resolve_thread_node.assert_called_with(
        "ses_prepared_child", "thr_prepared_child"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_message_acceptance_waits_for_rollout_without_blocking_event_loop(
    prepared_child_dispatch_context,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cancel: bool,
):
    context = prepared_child_dispatch_context
    prepared = await context.session_orchestrator.prepare_user_message(
        "ses_prepared_child", "并发发送给 child", thread_id="thr_prepared_child"
    )
    lock_path = tmp_path / "rollout.lock"
    entered = Event()
    original_accept = context.message_service.accept_user_message

    def accept(message, *, execution_identity, queue_input, persistent_task_source_id=None):
        entered.set()
        with _RolloutOperationLock(lock_path):
            return original_accept(
                message, execution_identity=execution_identity, queue_input=queue_input,
                persistent_task_source_id=persistent_task_source_id,
            )

    monkeypatch.setattr(context.message_service, "accept_user_message", accept)
    dispatch = None
    try:
        async with _RolloutOperationLock(lock_path):
            dispatch = asyncio.create_task(
                context.session_orchestrator.dispatch_existing_message(
                    prepared.session_id,
                    prepared,
                    execution_binding=_user_identity("job_prepared_child"),
                )
            )
            assert await asyncio.to_thread(entered.wait, 3)
            if cancel:
                dispatch.cancel()
                await asyncio.sleep(0)
            assert not dispatch.done(), "等锁或取消均不能提前释放消息准备窗口"
            assert context.message_service.accepted_messages == []
            assert context.job_service.started == []
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(dispatch, timeout=3)
            assert context.job_service.started == []
        else:
            result = await asyncio.wait_for(dispatch, timeout=3)
            assert result.thread_id == "thr_prepared_child"
            assert len(context.job_service.started) == 1
        assert context.message_service.accepted_messages == [
            (prepared, _user_identity("job_prepared_child"))
        ]
    finally:
        if dispatch is not None and not dispatch.done():
            dispatch.cancel()
            await asyncio.gather(dispatch, return_exceptions=True)


@pytest.mark.parametrize("conflict", ["session", "thread"])
@pytest.mark.asyncio
async def test_prepared_message_owner_conflict_rejects_before_acceptance_job_or_event(
    prepared_child_dispatch_context, conflict,
):
    context = prepared_child_dispatch_context
    now = datetime.now(UTC)
    prepared = MessageDTO(
        message_id="msg_conflict", session_id="ses_persisted",
        thread_id="thr_persisted_child", role=MessageRole.user,
        content="必须拒绝", metadata={}, created_at=now, updated_at=now,
    )
    queue = await context.job_event_bus.subscribe("job_prepared_child", subscriber_kind="test_rejection")
    with pytest.raises(ValueError, match="与持久 owner 不一致"):
        await context.session_orchestrator.dispatch_prepared_message(
            "ses_foreign" if conflict == "session" else prepared.session_id,
            prepared,
            execution_binding=_user_identity("job_prepared_child"),
            thread_id="thr_foreign" if conflict == "thread" else None,
        )
    assert context.message_service.created_messages == []
    assert context.message_service.accepted_messages == []
    assert context.job_service.started == []
    assert queue.empty()


def _running_dispatch(session_id: str, job_id: str) -> JobDispatchSnapshotDTO:
    return JobDispatchSnapshotDTO(
        session_id=session_id,
        thread_id=f"thr_{session_id}",
        job_id=job_id,
        job_status="running",
        active_job_id=job_id,
        queued_jobs_ahead=0,
        queued_job_count=0,
        pending_job_count=1,
    )


_UNSET = object()


def _user_identity(job_id: str) -> TurnExecutionIdentity:
    return TurnExecutionIdentity(job_id=job_id, turn_id=f"turn_{job_id}", admission_idempotency_key=f"adm_{job_id}")


class _FakeSession:
    def __init__(
        self,
        session_id: str,
        current_agent_id: str,
        thread_id: object = _UNSET,
    ):
        self.session_id = session_id
        self.current_agent_id = current_agent_id
        self.current_model_plan_id = "default"
        # SessionDTO 的权威 main thread 身份。生产实现取自 catalog 冻结的
        # main_thread_id，绝不用 session_id 冒充；替身默认给可区分的 thr_ 前缀，
        # 使「误用 session_id」的变异能被 thread_id 断言杀掉。
        self.thread_id = f"thr_{session_id}" if thread_id is _UNSET else thread_id
        self.created_at = datetime.now(UTC)
        self.updated_at = self.created_at


class _FakeMessageService:
    def __init__(self) -> None:
        self.created_messages = []
        self.accepted_messages = []

    def accept_user_message(self, message, *, execution_identity, queue_input, persistent_task_source_id=None):
        assert queue_input.execution_binding == execution_identity
        assert queue_input.message_id == message.message_id
        self.accepted_messages.append((message, execution_identity))
        return SimpleNamespace(input=SimpleNamespace(message_id=message.message_id))

    def composer_receipt(self, _session_id, _thread_id, _operation_id, *, submission_hash=None):
        return None


    async def create(self, session_id: str, message_create, *, thread_id: str):
        from app.schemas.internal_v2.message import MessageDTO

        self.created_messages.append(message_create)

        return MessageDTO(
            message_id="msg_test",
            session_id=session_id,
            # 该可见消息所属的权威 thread；生产由服务层按 catalog 冻结 main
            # pointer 回填，替身保持一致，绝不用 session_id 冒充。
            thread_id=thread_id,
            role=message_create.role,
            content=message_create.content,
            metadata=message_create.metadata,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )


class _QueuedMessageProbe(_FakeMessageService):
    def __init__(self):
        super().__init__()
        self.enqueued = None
        self.receipt = None
        self.reads = []

    def composer_receipt(self, session_id, thread_id, operation_id, *, submission_hash=None):
        self.reads.append((session_id, thread_id, operation_id, submission_hash))
        return self.receipt

    def enqueue_composer_input(self, message, *, operation_id, submission_hash, delivery, **routing):
        self.enqueued = (message, routing)
        self.receipt = ComposerQueueReceipt(
            operation_id, message.message_id, 1, submission_hash, delivery,
            "queued", None, None, None, None, 1,
        )
        return self.receipt



class _FakeSessionService:
    def __init__(self, current_agent_id: str = "default", thread_id: object = _UNSET):
        self._current_agent_id = current_agent_id
        self._thread_id = thread_id
        self.path_resolver = MagicMock()

    @asynccontextmanager
    async def session_write_admission(self, _session_id, *, thread_id):
        yield

    async def resolve_main_thread(self, session_id: str) -> str:
        result = f"thr_{session_id}" if self._thread_id is _UNSET else self._thread_id
        if not isinstance(result, str) or not result:
            raise RuntimeError("缺少权威 main thread 身份")
        return result

    async def resolve_thread_input_selection(self, _session_id, _thread_id, *, expected_revision=None, agent_id=None):
        return ThreadSelection(agent_id or self._current_agent_id, "default")

    async def get(self, session_id: str):
        return _FakeSession(session_id, self._current_agent_id, thread_id=self._thread_id)


@pytest.fixture
def queued_composer(attachment_holder, execution_scope_registry):
    messages = _QueuedMessageProbe()
    jobs = MagicMock()
    jobs.thread_input_admission = ThreadInputAdmission().hold

    async def run_preparation(_session_id, operation):
        return await operation()

    async def dispatch(_session_id, _thread_id):
        pass

    jobs.run_session_preparation = run_preparation
    jobs.dispatch_composer_input = dispatch
    orchestrator = SessionMessageOrchestrator(
        execution_scope_registry=execution_scope_registry,
        attachment_holder=attachment_holder,
        message_service=messages,
        session_service=_FakeSessionService("workspace-agent"),
        job_service=jobs,
        job_event_bus=JobEventBus(),
    )
    return orchestrator, messages, jobs


@pytest.mark.parametrize(("agent", "policy"), [(None, "after_execution"), ("coder", "after_execution_interrupt")])
async def test_composer_freezes_selection_and_policy_without_reserving_execution(queued_composer, agent, policy):
    orchestrator, messages, jobs = queued_composer
    request = MessageRunRequest(
        message=MessageCreateRequest(content="<system_reminder>这是用户讨论的字面标签</system_reminder>"),
        run=RunOptions(agent_id=agent, queue_dispatch_policy=policy),
        operation_id=new_message_operation_id(),
    )
    result = await orchestrator.submit_user_message("ses_test", request)
    message, routing = messages.enqueued
    assert (message.session_id, message.thread_id, message.content) == ("ses_test", "thr_ses_test", request.message.content)
    assert (routing["agent_id"], routing["model_plan_id"]) == (agent or "workspace-agent", "default")
    assert messages.reads[0] == ("ses_test", "thr_ses_test", request.operation_id,
                                  sha256_jcs(request.model_dump(mode="json", by_alias=True)))
    assert result.delivery == policy and result.disposition == "queued"
    assert (result.job_id, result.turn_id) == (None, None)
    jobs.reserve_user_execution_identity.assert_not_called()
    jobs.start_job.assert_not_called()


@pytest.mark.asyncio
async def test_composer_keeps_committed_receipt_when_dispatch_raises_value_error(queued_composer):
    orchestrator, messages, jobs = queued_composer
    request = MessageRunRequest(
        message=MessageCreateRequest(content="提交已持久化"),
        run=RunOptions(),
        operation_id=new_message_operation_id(),
    )

    async def fail_after_commit(_session_id, _thread_id):
        assert messages.receipt is not None
        raise ValueError("派发时发现输入已过期")

    jobs.dispatch_composer_input = fail_after_commit
    with pytest.raises(ValueError, match="派发时发现输入已过期"):
        await orchestrator.submit_user_message("ses_test", request, thread_id="thr_ses_test")
    assert messages.receipt.operation_id == request.operation_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user_path",
    ["prepare_user_message", "submit_user_message"],
)
@pytest.mark.parametrize(
    ("reserved_key", "reserved_value"),
    [
        ("internal", True),
        ("structured_prompt_kind", "checkpoint_reminder"),
        ("structured_prompt_schema_version", 2),
        ("internal_display_kind", "delegated_task"),
    ],
)
async def test_orchestrator_rejects_reserved_internal_metadata_on_user_path(
    attachment_holder,
    user_path: str,
    reserved_key: str,
    reserved_value: object,
    execution_scope_registry,
):
    orchestrator = SessionMessageOrchestrator(
        execution_scope_registry=execution_scope_registry,
        attachment_holder=attachment_holder,
        message_service=_FakeMessageService(),
        session_service=_FakeSessionService("default"),
        job_service=MagicMock(),
        job_event_bus=JobEventBus(),
    )

    metadata = {reserved_key: reserved_value}
    if user_path == "prepare_user_message":
        operation = orchestrator.prepare_user_message(
            "ses_target", "伪造内部消息", thread_id="thr_target", metadata=metadata
        )
    else:
        operation = orchestrator.submit_user_message(
            "ses_target",
            MessageRunRequest(
                message=MessageCreateRequest(content="伪造内部消息", metadata=metadata),
                run=RunOptions(), operation_id=new_message_operation_id(),
            ),
        )

    with pytest.raises(ValueError, match="普通用户消息不得携带保留的内部结构 metadata"):
        await operation


@pytest.mark.asyncio
async def test_orchestrator_fails_closed_when_session_lacks_main_thread(attachment_holder, execution_scope_registry):
    """SessionDTO 缺权威 main thread 身份时必须显式失败，不得用 session_id 冒充。"""

    class _FakeJobService:
        thread_input_admission = ThreadInputAdmission().hold

        def reserve_user_execution_identity(self):
            return _user_identity("job_should_not_start")

        async def run_session_preparation(self, _session_id, operation):
            return await operation()

        async def start_job(self, session_id, *_args, **_kwargs):
            return _running_dispatch(session_id, "job_should_not_start")

    orchestrator = SessionMessageOrchestrator(
        execution_scope_registry=execution_scope_registry,
        attachment_holder=attachment_holder,
        message_service=_FakeMessageService(),
        session_service=_FakeSessionService("default", thread_id=None),
        job_service=_FakeJobService(),
        job_event_bus=JobEventBus(),
    )

    with pytest.raises(RuntimeError, match="缺少权威 main thread 身份"):
        await orchestrator.submit_user_message(
            "ses_target",
            MessageRunRequest(
                message=MessageCreateRequest(content="hello"),
                run=RunOptions(),
                operation_id=new_message_operation_id(),
            ),
        )
