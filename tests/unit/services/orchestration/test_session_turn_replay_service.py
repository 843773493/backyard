from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.abstractions.job_service import ThreadNotIdleError
from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import execution_admission_scope
from app.core.session_control_store.contracts import (
    ThreadSelection,
    ThreadSelectionChangedError,
)
from app.core.session_lifecycle_gate import OperationHolderGate
from app.core.session_thread_context import session_thread_owner_scope
from app.core.workspace_identity import load_or_create_workspace_id
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.execution_queue import ComposerPendingRecord
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.schemas.internal_v2.common import JobStatus, RunMode
from app.schemas.internal_v2.job import JobDTO
from app.schemas.internal_v2.message import MessageReplayRequest
from app.services.business.job.input_admission import ThreadInputAdmission
from app.services.business.job.lifecycle import TERMINAL_JOB_STATUSES
from app.services.infrastructure.rollout_context.checkpoint.codec.message_channel import (
    checkpoint_messages,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.orchestration.session_turn_replay_service import (
    SessionTurnReplayService,
)
from tests.support.message_service import build_message_service
from tests.support.rollout.fixture_output import commit_fixture_output

NOW = datetime(2026, 7, 16, tzinfo=UTC)


def _metadata(message_id: str) -> dict[str, object]:
    timestamp = NOW.isoformat()
    metadata = {
        "message_id": message_id,
        "created_at": timestamp,
        "updated_at": timestamp,
    }
    if message_id == "msg_1":
        metadata["turn_id"] = "turn-1"
    if message_id == "msg_2":
        metadata["turn_id"] = "turn-2"
    return metadata


def _job(message_id: str, status: JobStatus, *, job_id: str = "job_target") -> dict[str, object]:
    return {
        "job_id": job_id,
        "message_id": message_id,
        "session_id": "ses_019c205391bb7a4b81b6728df70f63e6",
        "mode": RunMode.single_agent,
        "status": status,
        "entry_agent": "default",
        "created_at": NOW,
        "updated_at": NOW,
    }


class FakeJobService:
    def __init__(self, jobs: list[JobDTO]) -> None:
        self.jobs = jobs
        self.admission = ThreadInputAdmission()

    async def run_thread_idle_operation(self, session_id, thread_id, operation):
        async with self.admission.hold(session_id, thread_id):
            if any(
                (job.session_id, job.thread_id) == (session_id, thread_id)
                and job.status not in TERMINAL_JOB_STATUSES for job in self.jobs
            ):
                raise ThreadNotIdleError("线程仍有执行")
            return await operation()


class RecordingDispatcher:
    def __init__(self, saver: RolloutCheckpointSaver) -> None:
        self.saver = saver
        self.pre_dispatch_message_ids: list[str] = []
        self.dispatched_message_id = ""

    async def dispatch_composer_input(self, session_id: str, thread_id: str) -> None:
        head = self.saver.execution_queue_head(session_id, thread_id)
        if head is None:
            return
        assert isinstance(head, ComposerPendingRecord)
        owner = MutationIntentOwner(session_id=session_id, thread_id=thread_id)
        with session_thread_owner_scope(owner, langgraph_thread_id=thread_id):
            checkpoint_tuple = await self.saver.aget_tuple(
                build_checkpoint_config(owner.thread_id)
            )
            assert checkpoint_tuple is not None
            messages = checkpoint_messages(self.saver, checkpoint_tuple)
            self.pre_dispatch_message_ids = [
                item.response_metadata.get("message_id", "") for item in messages
            ]
            self.dispatched_message_id = head.message_id
            record = self.saver.claim_composer_root(
                session_id, thread_id, operation_id=head.operation_id, claim_owner="replay-test",
                completed_execution_id=None,
            )
            assert (record.input.agent_id, record.input.model_plan_id, record.input.reasoning_effort) == (
                "reviewer", "review", "high",
            )
            admission, message = self.saver.accepted_user_message(
                session_id, thread_id=thread_id, job_id=record.input.execution_binding.job_id, message_id=head.message_id,
            )
            checkpoint = deepcopy(checkpoint_tuple.checkpoint)
            values = dict(checkpoint["channel_values"])
            values["messages"] = [
                *messages,
                message,
            ]
            versions = dict(checkpoint["channel_versions"])
            next_version = self.saver.get_next_version(versions.get("messages"), None)
            versions["messages"] = next_version
            checkpoint.update(
                id=str(uuid4()),
                channel_values=values,
                channel_versions=versions,
                updated_channels=["messages"],
            )
            with execution_admission_scope(admission, langgraph_thread_id=owner.thread_id):
                await self.saver.aput(
                    checkpoint_tuple.config,
                    checkpoint,
                    {"source": "test_dispatch", "step": -1, "writes": {}},
                    {"messages": next_version},
                )


async def _put_checkpoint(
    saver: RolloutCheckpointSaver,
    config: dict,
    *,
    owner: MutationIntentOwner,
    admission: ExecutionAdmission,
    messages: list[object],
    todos: list[str],
) -> dict:
    with (
        session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id),
        execution_admission_scope(admission, langgraph_thread_id=owner.thread_id),
    ):
        previous = await saver.aget_tuple(config)
        previous_versions = (
            dict(previous.checkpoint["channel_versions"]) if previous is not None else {}
        )
        messages_version = saver.get_next_version(previous_versions.get("messages"), None)
        todos_version = saver.get_next_version(previous_versions.get("todos"), None)
        values: dict[str, object] = {"messages": messages, "todos": todos}
        versions: dict[str, object] = {
            "messages": messages_version,
            "todos": todos_version,
        }
        new_versions: dict[str, object] = dict(versions)
        checkpoint = {
            "v": 1,
            "ts": NOW.isoformat(),
            "id": str(uuid4()),
            "channel_values": values,
            "channel_versions": versions,
            "versions_seen": {},
            "updated_channels": list(new_versions),
        }
        return await saver.aput(
            config,
            checkpoint,
            {"source": "test", "step": 1, "writes": {}},
            new_versions,
        )


async def _build_service(
    prepare_execution,
    tmp_path,
    session_bundle_factory,
    jobs: list[dict[str, object]],
    *,
    second_reply_content: str | list[str | dict[str, object]] = "第二答",
    include_tool_history: bool = True,
):
    session_bundle_factory(tmp_path, "ses_019c205391bb7a4b81b6728df70f63e6")
    saver = RolloutCheckpointSaver(sessions_dir=tmp_path)
    owner = saver.forks.source.resolve_main_thread_owner("ses_019c205391bb7a4b81b6728df70f63e6")
    config = build_checkpoint_config(owner.thread_id)
    saver.accept_turn(
        owner.session_id, thread_id=owner.thread_id, accepted_ingress_id="msg_1",
        acceptance_idempotency_key="acceptance:msg_1", job_id="job_1",
        admission_idempotency_key="admission:msg_1", payload="第一问",
        turn_id="turn-1", root_item_id="item-msg_1", initial_execution_id="execution-turn-1",
    )
    first_admission = saver.execution_admission(
        owner.session_id, thread_id=owner.thread_id, execution_id="execution-turn-1",
    )
    with (
        session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id),
        execution_admission_scope(first_admission, langgraph_thread_id=owner.thread_id),
    ):
        prepare_execution(saver, key="replay-source-create")
    first_messages = [
        HumanMessage(id="msg_1", content="第一问", response_metadata=_metadata("msg_1")),
        AIMessage(id="assistant_1", content="第一答", response_metadata=_metadata("assistant_1")),
    ]
    with (session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id),
          execution_admission_scope(first_admission, langgraph_thread_id=owner.thread_id)):
        commit_fixture_output(saver, messages=first_messages)
    config = await _put_checkpoint(
        saver,
        config,
        owner=owner, admission=first_admission,
        messages=first_messages,
        todos=["after_first"],
    )
    saver.accept_turn(
        owner.session_id, thread_id=owner.thread_id, accepted_ingress_id="msg_2",
        acceptance_idempotency_key="acceptance:msg_2", job_id="job_target",
        admission_idempotency_key="admission:msg_2", payload="第二问",
        turn_id="turn-2", root_item_id="item-msg_2", initial_execution_id="execution-turn-2",
    )
    second_admission = saver.execution_admission(
        owner.session_id, thread_id=owner.thread_id, execution_id="execution-turn-2",
    )
    tool_history = [
        AIMessage(
            id="assistant-call-1",
            content="",
            tool_calls=[{"id": "call_1", "name": "read_file", "args": {}}],
        ),
        ToolMessage(id="tool-result-1", content="partial", tool_call_id="call_1"),
    ] if include_tool_history else []
    second_messages = [
        *first_messages,
        HumanMessage(id="msg_2", content="第二问", response_metadata=_metadata("msg_2")),
        *tool_history,
        AIMessage(id="assistant_2", content=second_reply_content, response_metadata=_metadata("assistant_2")),
    ]
    await _put_checkpoint(
        saver,
        config,
        owner=owner, admission=second_admission,
        messages=second_messages,
        todos=["after_second"],
    )
    load_or_create_workspace_id(tmp_path)
    dispatcher = RecordingDispatcher(saver)
    async def resolve_main_thread(session_id: str) -> str:
        return saver.forks.source.resolve_main_thread_owner(session_id).thread_id

    async def resolve_thread_input_selection(session_id: str, thread_id: str, *, expected_revision: int | None):
        assert (session_id, thread_id) == (owner.session_id, owner.thread_id)
        if expected_revision not in (None, 4):
            raise ThreadSelectionChangedError("Thread 选择已变更")
        return ThreadSelection("reviewer", "review", 4, "high")

    @asynccontextmanager
    async def history_rewrite(session_id: str, thread_id: str):
        assert (session_id, thread_id) == (owner.session_id, owner.thread_id)
        yield

    async def resolve_thread_input_selection_for_read(session_id: str, thread_id: str):
        return await resolve_thread_input_selection(session_id, thread_id, expected_revision=None)

    jobs = FakeJobService([JobDTO(thread_id=owner.thread_id, **job) for job in jobs])
    jobs.dispatch_composer_input = dispatcher.dispatch_composer_input
    service = SessionTurnReplayService(
        attachment_holder=OperationHolderGate(tmp_path, namespace="attachment_ingest"),
        checkpointer=saver,
        message_service=build_message_service(tmp_path, checkpointer=saver, workspace_root=tmp_path),
        session_service=SimpleNamespace(resolve_main_thread=resolve_main_thread,
            resolve_thread_input_selection=resolve_thread_input_selection,
            session_read_admission=lambda session_id: history_rewrite(session_id, owner.thread_id),
            session_write_admission=history_rewrite,
            resolve_thread=resolve_thread_input_selection_for_read),
        job_service=jobs,
        publish_history_changed=lambda *_: None,
        history_rewrite=history_rewrite,
    )
    return service, saver, dispatcher


async def _read_latest(saver: RolloutCheckpointSaver):
    owner = saver.forks.source.resolve_main_thread_owner("ses_019c205391bb7a4b81b6728df70f63e6")
    with session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id):
        return await saver.aget_tuple(build_checkpoint_config(owner.thread_id))


@pytest.mark.asyncio
@pytest.mark.parametrize(("content", "visible"), [
    pytest.param([{"type": "custom_output", "text": "仅显示在历史中的回复"}], True, id="structured"),
    pytest.param(" " * (64 * 1024) + "截断后可见的回复", True, id="truncated"),
    pytest.param([{"type": "reasoning", "reasoning": "仅有思考"}], False, id="reasoning"),
    pytest.param([], False, id="empty-list"),
])
async def test_regenerate_uses_public_visibility_of_the_frozen_reply(
    tmp_path, session_bundle_factory, frozen_provider_prepare, content, visible,
) -> None:
    service, saver, dispatcher = await _build_service(
        frozen_provider_prepare, tmp_path, session_bundle_factory, [], second_reply_content=content,
    )
    owner = saver.forks.source.resolve_main_thread_owner("ses_019c205391bb7a4b81b6728df70f63e6")
    latest = await _read_latest(saver)
    assert latest is not None
    messages = service._message_service.visible_messages_from_checkpoint(owner.session_id, owner.thread_id, latest)
    assert any(message.message_id == "assistant_2" for message in messages) is visible
    request = MessageReplayRequest(action="regenerate", acknowledge_context_only=True)
    if visible:
        result = await service.replay_turn(owner.session_id, "turn-2", request)
        assert result.message_id == dispatcher.dispatched_message_id
        assert result.replaced_message_id == "msg_2"
        assert dispatcher.pre_dispatch_message_ids == ["msg_1", "assistant_1"]
    else:
        with pytest.raises(ValueError, match="没有可重新生成的 Assistant 回复"):
            await service.replay_turn(owner.session_id, "turn-2", request)
        assert dispatcher.dispatched_message_id == ""


@pytest.mark.asyncio
async def test_replay_rollback_and_retry_share_one_replacement(
    tmp_path, session_bundle_factory, frozen_provider_prepare, monkeypatch,
):
    service, saver, dispatcher = await _build_service(
        frozen_provider_prepare, tmp_path, session_bundle_factory, [],
    )
    owner = saver.forks.source.resolve_main_thread_owner("ses_019c205391bb7a4b81b6728df70f63e6")
    request = MessageReplayRequest(
        action="edit_and_continue", content="替换输入", acknowledge_context_only=True, operation_id="replay-atomic",
    )
    original = await _read_latest(saver)
    write_replacement = saver.write_turn_replacement

    def fail_after_checkpoint(*args):
        write_replacement(*args)
        raise RuntimeError("回退写入后队列受理前失败")

    with monkeypatch.context() as fault:
        fault.setattr(saver, "write_turn_replacement", fail_after_checkpoint)
        with pytest.raises(RuntimeError, match="回退写入后队列受理前失败"):
            await service.replay_turn(owner.session_id, "turn-2", request, thread_id=owner.thread_id)
    assert (await _read_latest(saver)).config == original.config
    assert saver.composer_queue_receipt(owner.session_id, owner.thread_id, request.operation_id) is None
    assert not dispatcher.dispatched_message_id

    result = await service.replay_turn(owner.session_id, "turn-2", request, thread_id=owner.thread_id)
    latest = await _read_latest(saver)
    assert result.disposition == "opened" and result.replaced_message_id == "msg_2"
    assert await service.replay_turn(owner.session_id, "turn-2", request, thread_id=owner.thread_id) == result
    assert (await _read_latest(saver)).config == latest.config


@pytest.mark.asyncio
async def test_replay_rejects_stale_selection_before_mutating_checkpoint(
    tmp_path, session_bundle_factory, frozen_provider_prepare,
) -> None:
    service, saver, dispatcher = await _build_service(
        frozen_provider_prepare, tmp_path, session_bundle_factory, [],
    )
    before = await _read_latest(saver)
    assert before is not None
    with pytest.raises(ThreadSelectionChangedError):
        await service.replay_message(
            "ses_019c205391bb7a4b81b6728df70f63e6", "msg_2",
            MessageReplayRequest(action="edit_and_continue", content="旧版本的草稿",
                                 acknowledge_context_only=True, selection_revision=3),
        )
    after = await _read_latest(saver)
    assert after is not None and after.checkpoint == before.checkpoint
    assert dispatcher.dispatched_message_id == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_replay_holds_attachments_after_replacement_creation_until_dispatch(
    tmp_path, session_bundle_factory, frozen_provider_prepare, monkeypatch, cancel,
):
    # 历史 fixture 只提供 replay 的局部前置；本用例验证准备窗口，不代替执行验收。
    service, _saver, dispatcher = await _build_service(
        frozen_provider_prepare, tmp_path, session_bundle_factory,
        [_job("msg_1", JobStatus.completed, job_id="job_1")],
    )
    session_id = "ses_019c205391bb7a4b81b6728df70f63e6"
    paused = asyncio.Event()
    release = asyncio.Event()
    create = service._message_service.prepare_user_input

    async def paused_create(*args, **kwargs):
        replacement = await create(*args, **kwargs)
        paused.set()
        await release.wait()
        return replacement

    monkeypatch.setattr(service._message_service, "prepare_user_input", paused_create)
    replay = asyncio.create_task(service.replay_message(
        session_id, "msg_1",
        MessageReplayRequest(
            action="edit_and_continue", content="持锁重放", acknowledge_context_only=True,
        ),
    ))
    try:
        await asyncio.wait_for(paused.wait(), timeout=3)
        async with service._attachment_holder.lock_for(session_id, wait=False) as holder:
            assert not holder.acquired, "创建替换消息后不得提前释放附件 holder"
        if cancel:
            replay.cancel()
            with pytest.raises(asyncio.CancelledError):
                await replay
            assert dispatcher.dispatched_message_id == ""
        else:
            release.set()
            result = await replay
            assert result.message_id == dispatcher.dispatched_message_id
        async with service._attachment_holder.lock_for(session_id, wait=False) as holder:
            assert holder.acquired, "重放完成或取消后必须释放 holder"
    finally:
        release.set()
        await asyncio.gather(replay, return_exceptions=True)


@pytest.mark.asyncio
async def test_edit_first_turn_removes_all_following_turns(
    tmp_path,
    session_bundle_factory,
    frozen_provider_prepare,
) -> None:
    service, saver, dispatcher = await _build_service(frozen_provider_prepare,
        tmp_path,
        session_bundle_factory,
        [
            _job("msg_1", JobStatus.completed, job_id="job_1"),
            _job("msg_2", JobStatus.completed),
        ],
    )

    result = await service.replay_message(
        "ses_019c205391bb7a4b81b6728df70f63e6",
        "msg_1",
        MessageReplayRequest(
            action="edit_and_continue",
            content="修改后的第一问",
            acknowledge_context_only=True,
        ),
    )

    assert result.workspace_changes_reverted is False
    assert result.replaced_message_id == "msg_1"
    assert dispatcher.pre_dispatch_message_ids == []
    assert dispatcher.dispatched_message_id not in dispatcher.pre_dispatch_message_ids
    latest = await _read_latest(saver)
    assert latest is not None
    final_messages = checkpoint_messages(saver, latest)
    replacement_count = sum(
        item.response_metadata.get("message_id") == dispatcher.dispatched_message_id
        for item in final_messages
    )
    assert replacement_count == 1
    assert latest.checkpoint["channel_values"]["todos"] == ["after_first"]


@pytest.mark.asyncio
async def test_replay_turn_uses_turn_anchor_resolver(
    tmp_path,
    session_bundle_factory,
    frozen_provider_prepare,
) -> None:
    service, saver, dispatcher = await _build_service(frozen_provider_prepare,
        tmp_path,
        session_bundle_factory,
        [_job("msg_1", JobStatus.completed, job_id="job_1")],
    )

    result = await service.replay_turn(
        "ses_019c205391bb7a4b81b6728df70f63e6",
        "turn-1",
        MessageReplayRequest(
            action="edit_and_continue",
            content="按 Turn 重放第一问",
            acknowledge_context_only=True,
        ),
    )

    assert result.replaced_message_id == "msg_1"
    assert dispatcher.pre_dispatch_message_ids == []
    assert dispatcher.dispatched_message_id
    latest = await _read_latest(saver)
    assert latest is not None
    messages = checkpoint_messages(saver, latest)
    assert [message.content for message in messages] == ["按 Turn 重放第一问"]


@pytest.mark.asyncio
async def test_replay_rejects_a_changed_frozen_range_before_branch_or_admission(
    tmp_path, session_bundle_factory, frozen_provider_prepare, monkeypatch,
) -> None:
    service, saver, dispatcher = await _build_service(
        frozen_provider_prepare, tmp_path, session_bundle_factory, [],
    )
    owner = saver.forks.source.resolve_main_thread_owner("ses_019c205391bb7a4b81b6728df70f63e6")
    assert saver.mark_turn_terminal_status(
        session_id=owner.session_id, thread_id=owner.thread_id, turn_id="turn-2", status="failed",
    )
    storage = saver._storage.storage

    def read_boundary_state():
        with storage.read_connection(owner.session_id, owner.thread_id) as connection:
            return (
                connection.execute("SELECT * FROM branches ORDER BY branch_id").fetchall(),
                connection.execute("SELECT * FROM context_epoch_transitions ORDER BY transition_id").fetchall(),
                connection.execute("SELECT * FROM turn_acceptances ORDER BY turn_id").fetchall(),
                connection.execute("SELECT * FROM executions ORDER BY execution_id").fetchall(),
            )

    original = service._prepare_replacement

    async def advance_history_before_write(**kwargs):
        replacement = await original(**kwargs)
        with session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id):
            history = saver.history_replay(build_checkpoint_config(owner.thread_id), turn_id="turn-1")
        assert history["configurable"]["history_view_id"] != replacement.anchor.active_view_id
        return replacement

    monkeypatch.setattr(service, "_prepare_replacement", advance_history_before_write)
    before = read_boundary_state()
    with pytest.raises(ValueError, match="replay-source-conflict"):
        await service.replay_turn(
            owner.session_id, "turn-2",
            MessageReplayRequest(action="retry_failed", acknowledge_context_only=True),
        )
    assert read_boundary_state() == before
    assert dispatcher.dispatched_message_id == ""


@pytest.mark.asyncio
async def test_regenerate_last_reply_reuses_original_prompt(
    tmp_path,
    session_bundle_factory,
    frozen_provider_prepare,
) -> None:
    service, _, dispatcher = await _build_service(frozen_provider_prepare,
        tmp_path,
        session_bundle_factory,
        [_job("msg_2", JobStatus.completed)],
    )

    result = await service.replay_message(
        "ses_019c205391bb7a4b81b6728df70f63e6",
        "msg_2",
        MessageReplayRequest(
            action="regenerate",
            acknowledge_context_only=True,
        ),
    )

    assert result.action == "regenerate"
    assert dispatcher.pre_dispatch_message_ids == ["msg_1", "assistant_1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_status", ["failed", "timed_out", "execution_lost"])
async def test_retry_failed_clears_partial_tool_messages(
    tmp_path,
    session_bundle_factory,
    failure_status: str,
    frozen_provider_prepare,
) -> None:
    service, saver, dispatcher = await _build_service(frozen_provider_prepare,
        tmp_path,
        session_bundle_factory,
        [], include_tool_history=failure_status != "execution_lost",
    )
    owner = saver.forks.source.resolve_main_thread_owner("ses_019c205391bb7a4b81b6728df70f63e6")
    assert saver.mark_turn_terminal_status(
        session_id=owner.session_id, thread_id=owner.thread_id, turn_id="turn-2", status=failure_status,
    )

    result = await service.replay_message(
        "ses_019c205391bb7a4b81b6728df70f63e6",
        "msg_2",
        MessageReplayRequest(
            action="retry_failed",
            acknowledge_context_only=True,
        ),
    )

    assert result.action == "retry_failed"
    assert dispatcher.pre_dispatch_message_ids == ["msg_1", "assistant_1"]
    latest = await _read_latest(saver)
    assert latest is not None
    final_messages = checkpoint_messages(saver, latest)
    assert not any(isinstance(message, ToolMessage) for message in final_messages)
    assert not any(
        isinstance(message, AIMessage) and bool(message.tool_calls)
        for message in final_messages
    )
    assert (
        sum(
            message.response_metadata.get("message_id")
            == dispatcher.dispatched_message_id
            for message in final_messages
        )
        == 1
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("latest_outcome", "reason"), [
    (None, "没有已提交终态"),
    ("completed_empty", "不是失败轮次"),
    ("cancelled", "不是失败轮次"),
])
async def test_retry_uses_latest_execution_even_when_an_earlier_attempt_timed_out(
    tmp_path, session_bundle_factory, frozen_provider_prepare, latest_outcome, reason,
) -> None:
    service, saver, dispatcher = await _build_service(
        frozen_provider_prepare, tmp_path, session_bundle_factory, [],
    )
    owner = saver.forks.source.resolve_main_thread_owner("ses_019c205391bb7a4b81b6728df70f63e6")
    assert saver.mark_turn_terminal_status(
        session_id=owner.session_id, thread_id=owner.thread_id, turn_id="turn-2", status="timed_out",
    )
    resumed = saver.resume_turn(owner.session_id, thread_id=owner.thread_id, turn_id="turn-2", job_id="job_resumed")
    if latest_outcome is not None:
        saver.converge_execution(
            owner.session_id, thread_id=owner.thread_id, turn_id="turn-2",
            execution_id=resumed["execution_id"], outcome=latest_outcome, turn_status=latest_outcome,
        )
    before = await _read_latest(saver)
    request = MessageReplayRequest(action="retry_failed", acknowledge_context_only=True)
    with pytest.raises(ValueError, match=reason):
        await service.replay_turn(owner.session_id, "turn-2", request)
    assert await _read_latest(saver) == before
    assert dispatcher.dispatched_message_id == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [
    JobStatus.accepted, JobStatus.queued, JobStatus.running, JobStatus.streaming,
    JobStatus.waiting_input, JobStatus.paused, JobStatus.interrupt_pending, JobStatus.cancelling,
])
async def test_replay_rejects_running_job_before_mutating_checkpoint(
    tmp_path,
    session_bundle_factory,
    frozen_provider_prepare,
    status: JobStatus,
) -> None:
    service, saver, dispatcher = await _build_service(frozen_provider_prepare,
        tmp_path,
        session_bundle_factory,
        [_job("msg_2", status)],
    )
    before = await _read_latest(saver)
    assert before is not None

    with pytest.raises(ValueError, match="仍有未结任务"):
        await service.replay_message(
            "ses_019c205391bb7a4b81b6728df70f63e6",
            "msg_2",
            MessageReplayRequest(
                action="edit_and_continue",
                content="不能提交",
                acknowledge_context_only=True,
            ),
        )

    after = await _read_latest(saver)
    assert after is not None
    assert after.checkpoint["id"] == before.checkpoint["id"]
    assert dispatcher.dispatched_message_id == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [JobStatus.queued, JobStatus.running, JobStatus.waiting_input, JobStatus.cancelling])
async def test_replay_does_not_treat_child_jobs_as_main_activity(
    tmp_path, session_bundle_factory, frozen_provider_prepare, status: JobStatus,
) -> None:
    service, _saver, dispatcher = await _build_service(
        frozen_provider_prepare, tmp_path, session_bundle_factory,
        [_job("msg_2", JobStatus.completed)],
    )
    # 这里只核 Job owner 筛选；真实 child 由 Gateway/fork 集成用例创建。
    service._job_service.jobs = [
        JobDTO(thread_id=f"thr_{uuid4().hex}", **_job("child-input", status, job_id="child-job")),
    ]
    result = await service.replay_message(
        "ses_019c205391bb7a4b81b6728df70f63e6", "msg_2",
        MessageReplayRequest(action="regenerate", acknowledge_context_only=True),
    )
    assert result.action == "regenerate"
    assert dispatcher.pre_dispatch_message_ids == ["msg_1", "assistant_1"]


@pytest.mark.asyncio
async def test_replay_requires_explicit_context_only_acknowledgement(
    tmp_path,
    session_bundle_factory,
    frozen_provider_prepare,
) -> None:
    service, _, _ = await _build_service(frozen_provider_prepare,
        tmp_path,
        session_bundle_factory,
        [_job("msg_2", JobStatus.completed)],
    )

    with pytest.raises(ValueError, match="不会撤销工作区文件修改"):
        await service.replay_message(
            "ses_019c205391bb7a4b81b6728df70f63e6",
            "msg_2",
            MessageReplayRequest(action="regenerate"),
        )
