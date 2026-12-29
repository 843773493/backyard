from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from threading import Event
from unittest.mock import MagicMock

import pytest

from app.core.session_control_store.contracts import ThreadSelection
from app.core.session_lifecycle_gate import OperationHolderGate
from app.domain.itemized.execution_queue import ComposerQueueReceipt
from app.domain.itemized.hashing import sha256_jcs
from app.schemas.internal_v2.message import (
    MessageCreateRequest,
    MessageRunRequest,
    RunOptions,
)
from app.services.business.job.input_admission import ThreadInputAdmission
from app.services.infrastructure.rollout_context.storage.primitives import (
    _RolloutOperationLock,
)
from app.services.orchestration.session_messages import SessionMessageOrchestrator
from tests.support.api_helpers import new_message_operation_id


@pytest.fixture
def attachment_holder(tmp_path):
    return OperationHolderGate(tmp_path / "sessions", namespace="attachment_ingest")


_UNSET = object()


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

    def composer_receipt(self, _session_id, _thread_id, _operation_id, *, submission_hash=None):
        return None


    async def prepare_user_input(self, session_id: str, message_create, *, thread_id: str):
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
            operation_id, message.message_id, 1, submission_hash,
            delivery,
            "pending_steering" if delivery == "start_or_steer_turn" else "queued", None, None, None, None, 1,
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
def wake_model_for_steering():
    return MagicMock()


@pytest.fixture
def queued_composer(attachment_holder, wake_model_for_steering):
    messages = _QueuedMessageProbe()
    jobs = MagicMock()
    jobs.thread_input_admission = ThreadInputAdmission().hold

    async def run_preparation(_session_id, operation, *, thread_id):
        return await operation()

    async def dispatch(_session_id, _thread_id):
        pass

    jobs.run_session_preparation = run_preparation
    jobs.dispatch_composer_input = dispatch
    orchestrator = SessionMessageOrchestrator(
        preparation_connections=lambda _session, _thread: nullcontext(),
        attachment_holder=attachment_holder,
        message_service=messages,
        session_service=_FakeSessionService("workspace-agent"),
        job_service=jobs,
        wake_model_for_steering=wake_model_for_steering,
    )
    return orchestrator, messages, jobs


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_composer_acceptance_waits_for_rollout_in_exact_child(queued_composer, tmp_path, monkeypatch, cancel):
    orchestrator, messages, jobs = queued_composer
    entered = Event()
    dispatched = []
    enqueue = messages.enqueue_composer_input
    lock_path = tmp_path / "rollout.lock"

    def waiting_enqueue(message, **kwargs):
        entered.set()
        with _RolloutOperationLock(lock_path):
            return enqueue(message, **kwargs)

    async def dispatch(session_id, thread_id):
        dispatched.append((session_id, thread_id))

    monkeypatch.setattr(messages, "enqueue_composer_input", waiting_enqueue)
    jobs.dispatch_composer_input = dispatch
    request = MessageRunRequest(
        message=MessageCreateRequest(content="并发发送给 child"),
        run=RunOptions(), operation_id=new_message_operation_id(),
    )
    async with _RolloutOperationLock(lock_path):
        task = asyncio.create_task(orchestrator.submit_user_message("ses_test", request, thread_id="thr_child"))
        assert await asyncio.to_thread(entered.wait, 3)
        if cancel:
            task.cancel()
            await asyncio.sleep(0)
        assert not task.done() and messages.receipt is None and not dispatched
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        assert (await task).thread_id == "thr_child"
    assert messages.enqueued[0].thread_id == "thr_child"
    assert dispatched == [("ses_test", "thr_child")]


@pytest.mark.parametrize(("agent", "delivery"), [(None, "after_execution"), ("coder", "start_or_steer_turn")])
async def test_composer_freezes_selection_and_delivery_without_reserving_execution(
    queued_composer, wake_model_for_steering, agent, delivery,
):
    orchestrator, messages, jobs = queued_composer
    request = MessageRunRequest(
        message=MessageCreateRequest(content="<system_reminder>这是用户讨论的字面标签</system_reminder>"),
        run=RunOptions(agent_id=agent, delivery=delivery),
        operation_id=new_message_operation_id(),
    )
    result = await orchestrator.submit_user_message("ses_test", request)
    message, routing = messages.enqueued
    assert (message.session_id, message.thread_id, message.content) == ("ses_test", "thr_ses_test", request.message.content)
    assert (routing["agent_id"], routing["model_plan_id"]) == (agent or "workspace-agent", "default")
    frozen_request = request.model_dump(mode="json", by_alias=True)
    if delivery == "after_execution":
        frozen_run = {key: value for key, value in frozen_request["run"].items() if key != "delivery"}
        frozen_request["run"] = {**frozen_run, "queue_dispatch_policy": "after_execution"}
    assert messages.reads[0] == ("ses_test", "thr_ses_test", request.operation_id,
                                  sha256_jcs(frozen_request))
    assert result.delivery == delivery
    assert result.disposition == ("pending_steering" if delivery == "start_or_steer_turn" else "queued")
    assert (result.job_id, result.turn_id) == (None, None)
    if delivery == "start_or_steer_turn":
        wake_model_for_steering.assert_called_once_with("ses_test", "thr_ses_test")
    else:
        wake_model_for_steering.assert_not_called()
    jobs.reserve_user_execution_identity.assert_not_called()
    jobs.start_job.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("match", ["same", "other_operation", "other_hash"])
async def test_composer_uses_only_its_own_started_receipt(queued_composer, match):
    orchestrator, messages, jobs = queued_composer
    request = MessageRunRequest(
        operation_id=new_message_operation_id(), message=MessageCreateRequest(content="本次输入"), run=RunOptions(),
    )

    async def dispatch(_session_id, _thread_id):
        return replace(
            messages.receipt, disposition="opened", job_id="job_new", execution_id="exec_new", turn_id="turn_new",
            revision=3, operation_id=new_message_operation_id() if match == "other_operation" else request.operation_id,
            submission_hash="different" if match == "other_hash" else messages.receipt.submission_hash,
        )

    jobs.dispatch_composer_input = dispatch
    result = await orchestrator.submit_user_message("ses_test", request)
    assert result.operation_id == request.operation_id
    if match == "same":
        assert (result.job_id, result.revision, len(messages.reads)) == ("job_new", 3, 1)
    else:
        assert (result.job_id, result.revision, len(messages.reads)) == (None, 1, 2)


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
    wake_model_for_steering,
    reserved_key: str,
    reserved_value: object,
):
    orchestrator = SessionMessageOrchestrator(
        preparation_connections=lambda _session, _thread: nullcontext(),
        attachment_holder=attachment_holder,
        message_service=_FakeMessageService(),
        session_service=_FakeSessionService("default"),
        job_service=MagicMock(),
        wake_model_for_steering=wake_model_for_steering,
    )

    metadata = {reserved_key: reserved_value}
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
async def test_orchestrator_fails_closed_when_session_lacks_main_thread(attachment_holder, wake_model_for_steering):
    """SessionDTO 缺权威 main thread 身份时必须显式失败，不得用 session_id 冒充。"""

    orchestrator = SessionMessageOrchestrator(
        preparation_connections=lambda _session, _thread: nullcontext(),
        attachment_holder=attachment_holder,
        message_service=_FakeMessageService(),
        session_service=_FakeSessionService("default", thread_id=None),
        job_service=MagicMock(),
        wake_model_for_steering=wake_model_for_steering,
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


@pytest.fixture
def client_action_scope(queued_composer):
    from app.core.execution_admission_context import execution_admission_scope
    from app.core.execution_identity import (
        reset_current_gateway_id,
        set_current_gateway_id,
    )
    from app.core.session_thread_context import session_thread_owner_scope
    from app.domain.itemized.execution_admission import ExecutionAdmission
    from app.domain.itemized.mutation_intents import MutationIntentOwner

    token = set_current_gateway_id("gateway_" + "a" * 32)
    owner = MutationIntentOwner("session", "thread")
    admission = ExecutionAdmission("session", "thread", "execution", "job", "id", "turn", "turn-id")
    try:
        with session_thread_owner_scope(owner, langgraph_thread_id="thread"), execution_admission_scope(
            admission, langgraph_thread_id="thread",
        ):
            yield queued_composer[0]
    finally:
        reset_current_gateway_id(token)


@pytest.mark.parametrize("outcome", ["cancelled", "offline", "lost", "timeout", "late", "interrupt"])
async def test_workbench_action_stays_with_first_submission(client_action_scope, outcome, monkeypatch):
    import json
    from contextlib import aclosing

    from app.schemas.internal_v2.message import ClientActionReplyDTO
    from app.services.infrastructure.client_actions import request_client_action
    from app.services.orchestration.session_messages import ComposerInputNotReceived

    orchestrator = client_action_scope
    actions = orchestrator.client_actions
    request = MessageRunRequest(message=MessageCreateRequest(content="关闭声音"),
                                run=RunOptions(delivery="after_execution"), operation_id=new_message_operation_id())
    payload = {"action": "set", "setting": "sound", "value": False}
    assert await request_client_action("workbench_settings", payload) == {"state": "unavailable"}
    for kind in ("execute_command", "workspace_management", "model.credential"):
        with pytest.raises(ValueError):
            await request_client_action(kind, {})
    if outcome in ("timeout", "late"):
        monkeypatch.setattr("app.services.infrastructure.client_actions.MACHINE_REPLY_TIMEOUT_SECONDS", 0.1)
    async with aclosing(actions.subscribe()) as first, aclosing(actions.subscribe()) as second:
        original, observer = [json.loads(await anext(stream))["data"]["channel"] for stream in (first, second)]

        async def send(channel):
            return await orchestrator.submit_user_message("session", request, thread_id="thread", client_channel=channel)

        forged = await send("0" * 64)
        assert isinstance(forged, ComposerInputNotReceived) and isinstance(forged.error, PermissionError)
        accepted = await send(original)
        assert accepted == await send(observer)
        assert original not in accepted.model_dump_json()
        with actions.execution("session", "thread", accepted.message_id, "job"):
            task = asyncio.create_task(request_client_action("workbench_settings", payload))
            action = json.loads(await asyncio.wait_for(anext(first), 2))["data"]
            assert action["payload"] == payload and action["operation_id"] == request.operation_id
            reply = ClientActionReplyDTO(channel=original, action_id=action["action_id"], phase="begin", result={})
            with pytest.raises(PermissionError):
                actions.reply(reply.model_copy(update={"channel": observer}))
            with pytest.raises(PermissionError):
                actions.reply(reply.model_copy(update={"phase": "finish", "result": {"state": "applied"}}))
            if outcome in ("lost", "late"):
                actions.reply(reply)
                with pytest.raises(PermissionError):
                    actions.reply(reply)
            if outcome == "cancelled":
                actions.reply(reply.model_copy(update={"phase": "finish", "result": {"state": "cancelled"}}))
            if outcome in ("offline", "lost"):
                await first.aclose()
            if outcome == "interrupt":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                expected = {"offline": "unavailable", "lost": "unknown", "cancelled": "cancelled",
                            "timeout": "unavailable", "late": "unknown"}
                assert await asyncio.wait_for(task, 2) == {"state": expected[outcome]}
            with pytest.raises(PermissionError):
                actions.reply(reply)
            with pytest.raises(PermissionError):
                actions.reply(reply.model_copy(update={"phase": "finish", "result": {"state": "applied"}}))
        with actions.execution("session", "thread", accepted.message_id, "job"):
            assert await request_client_action("workbench_settings", payload) == {"state": "unavailable"}
