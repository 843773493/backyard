"""tool_result 等价复用不得吞掉 request 侧 carrier 的回归合同。

背景（D1-investigation.md §2.3/§6.1）：委派（task 工具）后的下一次模型请求
装配存在竞态——`ensure_request_items` 想写的 request 侧 tool_result carrier
（带 ``projection_message_id``）曾被 ``append_items`` 的等价复用替换成工具
执行侧 live item（无该身份），且不产生新 commit；随后投影层把 live tool_result
判为 shadow 且没有替代 carrier，provider wire 缺失尾部 ToolMessage。

本文件用真实 ``RolloutContextStore``（tmp_path 会话 bundle）固化四类行为：

1. request 侧 carrier 与等价 live item 任意顺序到达 → 两个 item 都持久化；
2. 双方都无 ``projection_message_id`` 的等价 tool_result → 维持既有复用；
3. 双方都有 ``projection_message_id`` 且等价 → 维持既有复用；
4. 正文冲突的 request carrier → 仍被既有 ``ItemSchemaError`` 防线拒绝。
"""

from __future__ import annotations

import base64
import sqlite3
from collections.abc import Iterator
from contextlib import closing, nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
from langchain.agents.middleware import ModelRequest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from app.abstractions.turn_terminal_status import ToolResultCompletion
from app.agents.model_call_execution import ModelCallExecution
from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import execution_admission_scope
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.enums import (
    CanonicalItemStatus,
    PayloadKind,
    SemanticKind,
    TurnScope,
)
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.identity.item_projection import (
    ItemProjectionIdentity,
    ToolExecutionEvidence,
)
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.records import CanonicalItemRecord
from app.schemas.internal_v2.mcp import McpInvocationReceipt
from app.schemas.internal_v2.turn import TurnHistoryLoadRequest
from app.schemas.internal_v2.turn_search import TurnMessageSearchRequest
from app.services.infrastructure.rollout_context.checkpoint.active_selection import (
    ActiveSelection,
)
from app.services.infrastructure.rollout_context.checkpoint.boundary.tool_protocol_boundary import (
    CONFLICT_CODE,
    ToolProtocolBoundary,
    ToolProtocolBoundaryConflict,
)
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.execution.terminal_helpers import (
    interrupted_tool_receipt,
)
from app.services.infrastructure.rollout_context.fork.prefix_artifact import (
    capture_prefix_artifact,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceManager,
)
from app.services.infrastructure.rollout_context.store import (
    RolloutContextStore,
)
from app.services.mapping.itemized.canonical_langchain import project_tool_result
from app.services.mapping.itemized.provider_request import (
    project_responses_tool_content,
)

SESSION_ID = "ses_019c3c97527e707e8dc56fca3f021b97"
TURN_ID = "turn-delegated-turn2"
MODEL_CALL_ID = "01a0a5cc-a65d-7dd2-acfb-9dad99508516"
PROVIDER_TOOL_CALL_ID = "child-thread-task-call"
SCOPED_TOOL_CALL_ID = f"{MODEL_CALL_ID}:tool-call:{PROVIDER_TOOL_CALL_ID}"
LIVE_EXECUTION_ID = "01a0a5cc-a8a5-77f1-aed0-ecb624dcda2e"
RESULT_CONTENT = '{"child_session_id": "ses_child", "status": "accepted"}'


@pytest.mark.parametrize("metadata", [{}, {"tool_outcome": "unknown", "execution_confirmed": False}])
def test_codec_keeps_mcp_unknown_in_request_carrier(metadata):
    receipt = McpInvocationReceipt(tool_name="mcp__server__write", error_type="McpError")
    message = ToolMessage(content=receipt.model_dump_json(), artifact=receipt.as_artifact(),
                          tool_call_id=PROVIDER_TOOL_CALL_ID, name="invoke_extension_tool", status="error", response_metadata=metadata)
    item, = LangChainMessageCodec().items_for_message(
        message, item_sequence=1, message_id="unknown-carrier", turn_id=TURN_ID,
        timestamp="2026-10-26T00:00:00Z", model_call_id=MODEL_CALL_ID,
    )
    assert item.payload["tool_outcome"] == "unknown" and item.payload["execution_confirmed"] is False
    assert item.payload["content"] == message.content and item.payload["artifact"] == message.artifact


@pytest.mark.parametrize("metadata", [{"tool_outcome": "failure"}, {"execution_confirmed": True}])
def test_codec_rejects_metadata_that_claims_mcp_unknown_is_confirmed(metadata):
    receipt = McpInvocationReceipt(tool_name="mcp__server__write", error_type="McpError")
    message = ToolMessage(content=receipt.model_dump_json(), artifact=receipt.as_artifact(),
                          tool_call_id=PROVIDER_TOOL_CALL_ID, status="error", response_metadata=metadata)
    with pytest.raises(ValueError, match="终态 metadata 冲突"):
        LangChainMessageCodec().items_for_message(
            message, item_sequence=1, message_id="contradictory-carrier", turn_id=TURN_ID,
            timestamp="2026-10-26T00:00:00Z", model_call_id=MODEL_CALL_ID,
        )


def _live_tool_result(sequence: int, *, outcome: str = "success") -> CanonicalItemRecord:
    """工具执行侧 live item：无 projection_message_id（D1 缺陷形态）。"""
    return CanonicalItemRecord.create(
        item_sequence=sequence,
        item_id=f"item-{LIVE_EXECUTION_ID}-result-{SCOPED_TOOL_CALL_ID}",
        semantic_kind=SemanticKind.TOOL_RESULT,
        payload_kind=PayloadKind.TOOL_RESULT,
        status=CanonicalItemStatus.COMPLETED,
        producer_ref={
            "producer_kind": "tool",
            "producer_id": LIVE_EXECUTION_ID,
            "invocation_id": MODEL_CALL_ID,
        },
        payload={
            "tool_call_id": SCOPED_TOOL_CALL_ID,
            "tool_invocation_id": (
                f"tool-invocation:{MODEL_CALL_ID}:{PROVIDER_TOOL_CALL_ID}"
            ),
            "tool_attempt_id": LIVE_EXECUTION_ID,
            "result_id": LIVE_EXECUTION_ID,
            "name": "task",
            "content": RESULT_CONTENT,
            "tool_outcome": outcome,
            "execution_confirmed": outcome != "unknown",
        },
        projection_identity=ItemProjectionIdentity(model_call_id=MODEL_CALL_ID),
        turn_id=TURN_ID,
        turn_scope=TurnScope.TURN_MEMBER,
        message_group_id=f"message-{LIVE_EXECUTION_ID}",
        wire_role="tool",
    )


def _request_carrier(
    sequence: int,
    *,
    message_id: str,
    content: str = RESULT_CONTENT,
) -> CanonicalItemRecord:
    """request 侧 carrier：ensure_request_items / codec 形态（带投影身份）。"""
    return CanonicalItemRecord.create(
        item_sequence=sequence,
        item_id=f"item-{message_id}",
        semantic_kind=SemanticKind.TOOL_RESULT,
        payload_kind=PayloadKind.TOOL_RESULT,
        status=CanonicalItemStatus.COMPLETED,
        producer_ref={
            "producer_kind": "provider",
            "producer_id": message_id,
            "invocation_id": MODEL_CALL_ID,
        },
        payload={
            "tool_call_id": PROVIDER_TOOL_CALL_ID,
            "result_id": message_id,
            "name": "task",
            "content": content,
            "tool_outcome": "success"
        , "execution_confirmed": True},
        projection_identity=ItemProjectionIdentity(projection_message_id=message_id, model_call_id=MODEL_CALL_ID),
        turn_id=TURN_ID,
        turn_scope=TurnScope.TURN_MEMBER,
        message_group_id=f"message-{message_id}",
        wire_role="tool",
    )


@pytest.mark.parametrize("live_first", [False, True])
def test_active_selection_uses_one_graph_result_before_commit(live_first):
    selection = ActiveSelection()
    selection.item_sequence = 12
    call, = LangChainMessageCodec().items_for_message(
        AIMessage(content="", id="request-call", response_metadata={"model_call_id": MODEL_CALL_ID},
                  tool_calls=[{"id": PROVIDER_TOOL_CALL_ID, "name": "task", "args": {}}]),
        item_sequence=1, message_id="request-call", turn_id=TURN_ID,
        execution_id=MODEL_CALL_ID, timestamp="2026-10-26T00:00:00Z",
    )
    selection.append((call,))
    with pytest.raises(ToolProtocolBoundaryConflict):
        selection.selected_items(SESSION_ID)
    live = _live_tool_result(1)
    projected = _request_carrier(1, message_id="result")
    first, last = (live, projected) if live_first else (projected, live)
    accepted, = selection.append((first,))
    with pytest.raises(ItemSchemaError, match="正文发生变化"):
        selection.append((replace(last, payload={**last.payload, "content": "不同正文"}),))
    assert selection.item_sequence == 14
    selection.append((last,))
    original, = selection.append((first,))
    assert original is accepted and selection.item_sequence == 15
    assert [item.item_id for item in selection.selected_items(SESSION_ID)] == [call.item_id, projected.item_id]


@pytest.fixture
def storage(tmp_path: Path, session_bundle_factory) -> RolloutContextStore:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    owner = RolloutContextStore(sessions_dir, serde=JsonPlusSerializer(), message_codec=LangChainMessageCodec())
    owner.executions.accept_turn(
        SESSION_ID, thread_id=owner.storage.main_thread_id(SESSION_ID),
        accepted_ingress_id="carrier-ingress", acceptance_idempotency_key="carrier-accept",
        job_id="carrier-job", admission_idempotency_key="carrier-admission",
        payload="工具结果复用合同", turn_id=TURN_ID, initial_execution_id=MODEL_CALL_ID,
    )
    return owner


def _catalog_tool_result_ids(storage: RolloutContextStore) -> list[str]:
    with sqlite3.connect(storage.storage.index_path(SESSION_ID)) as connection:
        return [
            str(row[0])
            for row in connection.execute(
                "SELECT item_id FROM item_catalog "
                "WHERE semantic_kind = 'tool_result' ORDER BY item_sequence"
            )
        ]


def _view_member_ids(storage: RolloutContextStore) -> set[str]:
    with sqlite3.connect(storage.storage.index_path(SESSION_ID)) as connection:
        return {
            str(row[0])
            for row in connection.execute("SELECT item_id FROM context_view_items")
        }


@pytest.mark.parametrize("live_first", [True, False])
def test_request_carrier_not_reused_into_live_item(storage: RolloutContextStore, carrier_saver, live_first):
    """带投影身份的 request carrier 不得被等价 live item 吞掉。"""
    live = _live_tool_result(sequence=1 if live_first else 2)
    carrier = _request_carrier(sequence=2 if live_first else 1, message_id="1b56a352-tool-msg")
    first, second = (live, carrier) if live_first else (carrier, live)
    first_commits = storage.executions.append_items(SESSION_ID, storage.storage.main_thread_id(SESSION_ID), (first,), execution_id=MODEL_CALL_ID)
    second_commits = storage.executions.append_items(SESSION_ID, storage.storage.main_thread_id(SESSION_ID), (second,), execution_id=MODEL_CALL_ID)
    # 两个 item 都在 catalog：carrier 没有被“等价复用”成 live item。
    ordered = [live.item_id, carrier.item_id] if live_first else [carrier.item_id, live.item_id]
    assert _catalog_tool_result_ids(storage) == ordered
    # carrier 产生独立的新 commit（旧缺陷路径不会产生新 commit）。
    assert second_commits and not set(second_commits) & set(first_commits)
    # carrier 立即进入 active view，下一次装配才能读到它。
    members = _view_member_ids(storage)
    assert live.item_id in members
    assert carrier.item_id in members
    # 两个 item 都能按 catalog locator 完整回读。
    stored = {
        item.item_id: item
        for item in storage.storage.read_items(SESSION_ID, storage.storage.main_thread_id(SESSION_ID))
        if item.semantic_kind == SemanticKind.TOOL_RESULT
    }
    assert set(stored) == {live.item_id, carrier.item_id}
    assert stored[carrier.item_id].projection_identity.projection_message_id == (
        "1b56a352-tool-msg"
    )
    assert stored[live.item_id].projection_identity.projection_message_id is None
    # 搜索只展示最早的原详情身份；续页不能把另一份等价载体重新当成结果。
    request = TurnMessageSearchRequest(query=RESULT_CONTENT, category="tool_result", limit=1)
    page = carrier_saver.search_history_messages(SESSION_ID, storage.storage.main_thread_id(SESSION_ID), request)
    assert [hit.reference.item_id for hit in page.items] == ordered[:1]
    assert page.cursor is not None
    following = carrier_saver.search_history_messages(
        SESSION_ID, storage.storage.main_thread_id(SESSION_ID), request.model_copy(update={"cursor": page.cursor}),
    )
    assert following.complete and following.items == []


@pytest.mark.parametrize("changed", ["media", "artifact"])
def test_same_visible_text_does_not_hide_media_or_artifact_conflict(storage: RolloutContextStore, changed):
    live = _live_tool_result(sequence=1)
    carrier = _request_carrier(sequence=2, message_id="conflicting-media-result")
    content = [{"type": "text", "text": "相同可见文本"}, {"type": "image", "base64": "b3JpZ2luYWw=", "mime_type": "image/png"}]
    artifact = {"structured_content": {"version": 1}}
    live_payload = {**live.payload, "content": content, "artifact": artifact}
    live = replace(live, payload=live_payload)
    carrier_payload = {
        **carrier.payload,
        "content": [content[0], {**content[1], "base64": "Y2hhbmdlZA=="}] if changed == "media" else content,
        "artifact": {"structured_content": {"version": 2}} if changed == "artifact" else artifact,
    }
    carrier = replace(carrier, payload=carrier_payload)
    thread = storage.storage.main_thread_id(SESSION_ID)
    storage.executions.append_items(SESSION_ID, thread, (live,), execution_id=MODEL_CALL_ID)
    original = storage.storage.jsonl_path(SESSION_ID, thread_id=thread).read_bytes()
    with pytest.raises(ItemSchemaError, match="正文发生变化"):
        storage.executions.append_items(SESSION_ID, thread, (carrier,), execution_id=MODEL_CALL_ID)
    assert storage.storage.jsonl_path(SESSION_ID, thread_id=thread).read_bytes() == original


def test_equivalent_live_tool_results_still_reused(storage: RolloutContextStore):
    """双方都无 projection_message_id 时维持既有复用行为。"""
    first = _live_tool_result(sequence=1)
    second = CanonicalItemRecord.create(
        item_sequence=2,
        item_id="item-other-execution-result-" + SCOPED_TOOL_CALL_ID,
        semantic_kind=SemanticKind.TOOL_RESULT,
        payload_kind=PayloadKind.TOOL_RESULT,
        status=CanonicalItemStatus.COMPLETED,
        producer_ref={
            "producer_kind": "tool",
            "producer_id": "other-execution",
            "invocation_id": MODEL_CALL_ID,
        },
        payload={
            "tool_call_id": SCOPED_TOOL_CALL_ID,
            "tool_invocation_id": (
                f"tool-invocation:{MODEL_CALL_ID}:{PROVIDER_TOOL_CALL_ID}"
            ),
            "tool_attempt_id": "other-execution",
            "result_id": "other-execution",
            "name": "task",
            "content": RESULT_CONTENT,
            "tool_outcome": "success"
        , "execution_confirmed": True},
        projection_identity=ItemProjectionIdentity(model_call_id=MODEL_CALL_ID),
        turn_id=TURN_ID,
        turn_scope=TurnScope.TURN_MEMBER,
        message_group_id="message-other-execution",
        wire_role="tool",
    )
    first_commits = storage.executions.append_items(SESSION_ID, storage.storage.main_thread_id(SESSION_ID), (first,), execution_id=MODEL_CALL_ID)
    second_commits = storage.executions.append_items(SESSION_ID, storage.storage.main_thread_id(SESSION_ID), (second,), execution_id=MODEL_CALL_ID)
    # 第二个等价 live item 被复用：catalog 仍只有一个 tool_result。
    assert _catalog_tool_result_ids(storage) == [first.item_id]
    # 复用不产生新 commit：返回的是第一次 append 的 commit id。
    assert second_commits == first_commits


def test_equivalent_request_carriers_still_reused(storage: RolloutContextStore):
    """双方都有 projection_message_id 且等价时维持既有复用行为。

    复刻“固定信封与信封内部目标工具各产生一个 checkpoint shadow”的场景：
    两个 carrier 共享同一次 provider tool call 且正文一致，只有 result_id
    （producer 生命周期身份）不同。
    """
    envelope_carrier = _request_carrier(
        sequence=1, message_id="msg-envelope-shadow"
    )
    target_carrier = _request_carrier(
        sequence=2, message_id="msg-target-shadow"
    )
    first_commits = storage.executions.append_items(SESSION_ID, storage.storage.main_thread_id(SESSION_ID), (envelope_carrier,), execution_id=MODEL_CALL_ID)
    second_commits = storage.executions.append_items(SESSION_ID, storage.storage.main_thread_id(SESSION_ID), (target_carrier,), execution_id=MODEL_CALL_ID)
    assert _catalog_tool_result_ids(storage) == [envelope_carrier.item_id]
    assert second_commits == first_commits


def test_conflicting_request_carrier_still_rejected(storage: RolloutContextStore):
    """同 call_id 正文冲突的 request carrier 仍被等价校验拒绝。

    判别位于正文等价校验之后：修复只改变“等价通过后”的处置，
    不削弱既有的冲突防线。
    """
    live = _live_tool_result(sequence=1)
    conflicting = _request_carrier(
        sequence=2,
        message_id="msg-conflicting",
        content='{"child_session_id": "ses_other", "status": "failed"}',
    )
    storage.executions.append_items(SESSION_ID, storage.storage.main_thread_id(SESSION_ID), (live,), execution_id=MODEL_CALL_ID)
    with pytest.raises(ItemSchemaError, match="tool_result 正文发生变化"):
        storage.executions.append_items(SESSION_ID, storage.storage.main_thread_id(SESSION_ID), (conflicting,), execution_id=MODEL_CALL_ID)
    assert _catalog_tool_result_ids(storage) == [live.item_id]


@pytest.fixture
def carrier_saver(storage: RolloutContextStore) -> Iterator[RolloutCheckpointSaver]:
    with RolloutCheckpointSaver(storage.storage.sessions_dir, storage=storage) as saver:
        yield saver


@pytest.fixture
def tool_declarations(storage: RolloutContextStore) -> str:
    """通过真实提交入口保存同一调用的两个 carrier 声明。"""
    return _persist_tool_declarations(storage)


def _persist_tool_declarations(storage: RolloutContextStore) -> str:
    thread_id = storage.storage.main_thread_id(SESSION_ID)
    stream_call = CanonicalItemRecord.create(
        item_sequence=1, item_id="item-live-call", semantic_kind=SemanticKind.TOOL_CALL,
        payload_kind=PayloadKind.TOOL_CALL, status=CanonicalItemStatus.COMPLETED,
        producer_ref={"producer_kind": "provider", "producer_id": "live-call", "invocation_id": MODEL_CALL_ID},
        payload={"tool_call_id": SCOPED_TOOL_CALL_ID, "name": "task", "args": {}},
        projection_identity=ItemProjectionIdentity(model_call_id=MODEL_CALL_ID),
        turn_id=TURN_ID, turn_scope=TurnScope.TURN_MEMBER, message_group_id="message-live-call",
        wire_role="assistant",
    )
    checkpoint_call, = LangChainMessageCodec().items_for_message(
        AIMessage(content="", id="request-call", response_metadata={"model_call_id": MODEL_CALL_ID},
                  tool_calls=[{"id": PROVIDER_TOOL_CALL_ID, "name": "task", "args": {}}]),
        item_sequence=2, message_id="request-call", turn_id=TURN_ID,
        execution_id=MODEL_CALL_ID, timestamp=stream_call.created_at,
    )
    for call in (stream_call, checkpoint_call):
        storage.executions.append_items(SESSION_ID, thread_id, (call,), execution_id=MODEL_CALL_ID)
    return thread_id


@pytest.mark.asyncio
@pytest.mark.parametrize("checkpoint_ns", ["", "model:summary"])
@pytest.mark.parametrize("stream_result_first", [False, True])
async def test_graph_boundary_commits_original_result_before_stream_completion(
    storage, carrier_saver, tool_declarations, registered_tool_set_producer_factory,
    checkpoint_ns, stream_result_first,
):
    """普通请求以实际输入结算真实工具边界，迟到的 stream 仍保持幂等。"""
    thread_id = tool_declarations
    if stream_result_first:
        storage.executions.append_items(SESSION_ID, thread_id, (_live_tool_result(3),), execution_id=MODEL_CALL_ID)
    original = (
        AIMessage(content="", id="request-call", response_metadata={"model_call_id": MODEL_CALL_ID},
                  tool_calls=[{"id": PROVIDER_TOOL_CALL_ID, "name": "task", "args": {}}]),
        ToolMessage(content=RESULT_CONTENT, id="request-result", name="task", tool_call_id=PROVIDER_TOOL_CALL_ID),
    )
    request = ModelRequest(model=object(), messages=list(original))
    execution = ModelCallExecution(
        checkpointer=carrier_saver, session_id=SESSION_ID, thread_id=thread_id,
        context_source_manager=ContextSourceManager(), tool_set_producer=registered_tool_set_producer_factory(),
        resource_activation=None, context_read_admission=nullcontext,
        context_control_admission=lambda *_args: nullcontext(),
    )
    admission = carrier_saver.execution_admission(SESSION_ID, thread_id=thread_id, execution_id=MODEL_CALL_ID)
    context = SimpleNamespace(admission=admission, checkpoint_ns=checkpoint_ns)
    with (
        session_thread_owner_scope(MutationIntentOwner(SESSION_ID, thread_id), langgraph_thread_id=thread_id),
        execution_admission_scope(admission, langgraph_thread_id=thread_id),
    ):
        conflict, cancelled = await execution._settle_boundary(request, context)
        assert conflict is None and cancelled is None
        committed = storage.storage.read_items(SESSION_ID, thread_id)
        assert "item-request-result" in {item.item_id for item in committed}
        assert request.messages == list(original)
        # request carrier 已闭合；较迟的 stream terminal 只能追加其自己的身份。
        if not stream_result_first:
            storage.executions.append_items(SESSION_ID, thread_id, (_live_tool_result(3),), execution_id=MODEL_CALL_ID)
        with RolloutCheckpointSaver(storage.storage.sessions_dir) as cold:
            execution._checkpointer = cold
            conflict, cancelled = await execution._settle_boundary(request, context)
            assert conflict is None and cancelled is None
        assert set(_catalog_tool_result_ids(storage)) == {"item-request-result", _live_tool_result(3).item_id}


@pytest.fixture
def registered_carrier_model_call(
    storage: RolloutContextStore, carrier_saver: RolloutCheckpointSaver,
    frozen_provider_activation, frozen_provider_wire,
) -> str:
    thread_id = storage.storage.main_thread_id(SESSION_ID)
    admission = carrier_saver.execution_admission(SESSION_ID, thread_id=thread_id, execution_id=MODEL_CALL_ID)
    selected = ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=())
    manager = ContextSourceManager(
        owner=ContextSourceOwnerKey(SESSION_ID, thread_id), control_state_port=carrier_saver,
    )
    with (
        session_thread_owner_scope(MutationIntentOwner(SESSION_ID, thread_id), langgraph_thread_id=thread_id),
        execution_admission_scope(admission, langgraph_thread_id=thread_id),
    ):
        prepared = carrier_saver.prepare_context_for_provider(
            SESSION_ID, thread_id, turn_id=TURN_ID, execution_id=MODEL_CALL_ID,
            plan_creation_idempotency_key="terminal-owner-prepare", seal_idempotency_key="terminal-owner-seal",
            context_source_manager=manager, tool_set_supplier=lambda: selected,
            **frozen_provider_wire("terminal-owner", "chat_completions"),
            **frozen_provider_activation(carrier_saver, plan_creation_idempotency_key="terminal-owner-prepare", model_call_id=MODEL_CALL_ID),
        )
    carrier_saver.register_model_call(
        SESSION_ID, thread_id=thread_id, execution_id=MODEL_CALL_ID,
        model_call_id=MODEL_CALL_ID, attempt=1, provider="terminal-owner",
        assembly_id=prepared["assembly_id"], dispatch_state="dispatched",
    )
    return thread_id


async def test_model_outcome_and_following_registration_roll_back_together(
    storage, carrier_saver, registered_carrier_model_call, monkeypatch,
):
    from app.services.infrastructure.rollout_context.checkpoint import write_queue
    from app.services.orchestration.execution.model_call import (
        ExecutionModelCallAdapter,
    )

    thread = registered_carrier_model_call
    adapter = ExecutionModelCallAdapter(
        checkpointer=carrier_saver, session_id=SESSION_ID, thread_id=thread, job_id="job", checkpoint_ns="",
    )
    # 两项已经一起排队。后继登记失败不得提前提交前项，或向观察者发出登记回执。
    monkeypatch.setattr(write_queue, "_BATCH_INTERVAL_SECONDS", 60)
    with pytest.raises(KeyError, match="sealed assembly 不存在"):
        async with carrier_saver.execution_connections(SESSION_ID, thread):
            await adapter.update_outcome(MODEL_CALL_ID, "completed")
            await adapter._write_call(
                "register_model_call", "following", execution_id=MODEL_CALL_ID, attempt=2,
                provider="terminal-owner", assembly_id="missing", dispatch_state="dispatched",
            )
            await adapter.wait_registration("following")
    with storage.storage.read_connection(SESSION_ID, thread) as connection:
        assert connection.execute(
            "SELECT model_call_id,outcome,dispatch_state FROM model_calls",
        ).fetchall() == [(MODEL_CALL_ID, "unknown", "dispatched")]


@pytest.fixture
def tool_result_owner(storage: RolloutContextStore, registered_carrier_model_call: str) -> tuple[str, ToolResultCompletion]:
    thread_id = registered_carrier_model_call
    assert _persist_tool_declarations(storage) == thread_id
    return thread_id, ToolResultCompletion(
        model_call_id=MODEL_CALL_ID, tool_call_id=SCOPED_TOOL_CALL_ID,
        tool_invocation_id=f"tool-invocation:{MODEL_CALL_ID}:{PROVIDER_TOOL_CALL_ID}",
        tool_attempt_id=LIVE_EXECUTION_ID, tool_name="task",
        content=RESULT_CONTENT, tool_outcome="success",
    )


def test_tool_result_handoff_freezes_media_before_commit(
    storage: RolloutContextStore, carrier_saver: RolloutCheckpointSaver, tool_result_owner,
) -> None:
    thread, original = tool_result_owner
    buffer = bytearray(b"image")
    image = {"type": "image", "base64": base64.b64encode(buffer).decode("ascii"), "mime_type": "image/png"}
    blocks = [{"type": "text", "text": "截图"}, image]
    artifact = {"metadata": {"labels": ["原件"]}}
    completion = replace(original, content=blocks, artifact=artifact)
    buffer[:] = b"other"
    image["base64"] = base64.b64encode(buffer).decode("ascii")
    blocks.clear()
    artifact["metadata"]["labels"].clear()
    result = carrier_saver.commit_tool_result(
        session_id=SESSION_ID, thread_id=thread, job_id="carrier-job", completion=completion,
    )
    with RolloutCheckpointSaver(storage.storage.sessions_dir) as cold:
        saved, = cold._storage.storage.read_items(SESSION_ID, thread, item_ids=(result.item_id,))
        assert saved.payload == result.payload
        message = project_tool_result(saved)
        assert message.artifact == {"metadata": {"labels": ["原件"]}}
        assert project_responses_tool_content(message.content, image_input=True) == [
            {"type": "input_text", "text": "截图"},
            {"type": "input_image", "image_url": "data:image/png;base64,aW1hZ2U="},
        ]


def test_tool_result_owner_retries_only_exact_original_attempt(
    storage: RolloutContextStore, carrier_saver: RolloutCheckpointSaver, tool_result_owner, monkeypatch: pytest.MonkeyPatch,
) -> None:
    thread_id, completion = tool_result_owner
    connections = []
    connect = storage.storage._connect

    def count_open(*args, **kwargs):
        connections.append(kwargs.get("read_only", False))
        return connect(*args, **kwargs)

    monkeypatch.setattr(storage.storage, "_connect", count_open)
    first = carrier_saver.commit_tool_result(
        session_id=SESSION_ID, thread_id=thread_id, job_id="carrier-job", completion=completion,
    )
    assert connections == [True, False]  # 定位原 Job，随后写锁内复核、发布和回读。
    committed_bytes = storage.storage.jsonl_path(SESSION_ID, thread_id=thread_id).read_bytes()
    second = carrier_saver.commit_tool_result(
        session_id=SESSION_ID, thread_id=thread_id, job_id="carrier-job", completion=completion,
    )
    assert second.to_dict() == first.to_dict()
    assert storage.storage.jsonl_path(SESSION_ID, thread_id=thread_id).read_bytes() == committed_bytes
    another = replace(completion, tool_attempt_id="another-real-attempt")
    with pytest.raises(RuntimeError, match="同一 tool_call_id 已绑定其他工具终态 attempt"):
        carrier_saver.commit_tool_result(
            session_id=SESSION_ID, thread_id=thread_id, job_id="carrier-job", completion=another,
        )
    assert _catalog_tool_result_ids(storage) == [first.item_id]
    assert storage.storage.jsonl_path(SESSION_ID, thread_id=thread_id).read_bytes() == committed_bytes


@pytest.mark.parametrize("result_order", ["request_first", "live_first"])
@pytest.mark.parametrize("result_content,artifact,tool_outcome", [
    (RESULT_CONTENT, None, "success"),
    ('{"status":"error","effect":"not_executed","code":"capability_denied"}', None, "failure"),
    ('{"ok":false,"error":{"code":"DEBUG_TOOL_FAILED"}}', None, "failure"),
    ([{"type": "text", "text": "媒体回执"}, {"type": "image", "base64": "aW1hZ2U=", "mime_type": "image/png"}], {"structured_content": {"count": 2}}, "success"),
    ([{"type": "text", "text": "媒体失败"}, {"type": "audio", "base64": "YXVkaW8=", "mime_type": "audio/wav"}], {"structured_content": {"code": "remote_failure"}}, "failure"),
])
def test_tool_result_owner_keeps_request_projection_and_original_attempt(
    storage: RolloutContextStore, carrier_saver: RolloutCheckpointSaver, tool_result_owner,
    result_order: str, result_content, artifact, tool_outcome: str,
) -> None:
    """两个合法到达顺序都保 P/A，后继真实请求复用不引入第三个结果。"""
    thread_id, completion = tool_result_owner
    completion = replace(completion, content=result_content, artifact=artifact, tool_outcome=tool_outcome)
    messages = [
        AIMessage(content="", id="request-call", response_metadata={"model_call_id": MODEL_CALL_ID},
                  tool_calls=[{"id": PROVIDER_TOOL_CALL_ID, "name": "task", "args": {}}]),
        ToolMessage(content=result_content, artifact=artifact, id="request-owner-result", name="task", tool_call_id=PROVIDER_TOOL_CALL_ID,
                    status="success" if tool_outcome == "success" else "error"),
    ]

    def prepare_request() -> None:
        carrier_saver.ensure_request_items(
            SESSION_ID, thread_id, turn_id=TURN_ID, execution_id=MODEL_CALL_ID, messages=messages,
        )

    if result_order == "request_first":
        prepare_request()
    first = carrier_saver.commit_tool_result(
        session_id=SESSION_ID, thread_id=thread_id, job_id="carrier-job", completion=completion,
    )
    prepare_request()
    results = [item for item in storage.storage.read_items(SESSION_ID, thread_id) if item.semantic_kind == "tool_result"]
    assert {item.item_id for item in results} == {completion.item_id, "item-request-owner-result"}
    assert {item.payload["tool_outcome"] for item in results} == {tool_outcome}
    carrier, = [item for item in results if item.item_id != completion.item_id]
    assert carrier.projection_identity == ItemProjectionIdentity(projection_message_id=messages[-1].id, model_call_id=MODEL_CALL_ID)
    assert "tool_attempt_id" not in carrier.payload
    assert first.item_id == completion.item_id
    assert first.payload["tool_attempt_id"] == LIVE_EXECUTION_ID
    with RolloutCheckpointSaver(storage.storage.sessions_dir) as cold:
        persisted = cold._storage.storage.read_items(SESSION_ID, thread_id)
        for item in persisted:
            if item.semantic_kind == "tool_result":
                restored = project_tool_result(item)
                assert restored.content == result_content and restored.artifact == artifact
                assert restored.status == messages[-1].status
    with storage.storage.read_connection(SESSION_ID, thread_id) as connection:
        result_commits = dict(connection.execute(
            "SELECT item_id,commit_id FROM item_catalog WHERE semantic_kind='tool_result'",
        ))
    assert result_commits[first.item_id] != result_commits[carrier.item_id]
    committed_bytes = storage.storage.jsonl_path(SESSION_ID, thread_id=thread_id).read_bytes()
    recovered = carrier_saver.commit_tool_result(
        session_id=SESSION_ID, thread_id=thread_id, job_id="carrier-job",
        completion=replace(completion, content="冷恢复未知通知", tool_outcome="unknown"), recovery="restart",
    )
    assert recovered.to_dict() == first.to_dict()
    prepare_request()
    with pytest.raises(RuntimeError, match="其他工具终态 attempt"):
        carrier_saver.commit_tool_result(
            session_id=SESSION_ID, thread_id=thread_id, job_id="carrier-job",
            completion=replace(completion, tool_attempt_id="another-real-attempt"),
        )
    with pytest.raises(ItemSchemaError, match="正文发生变化"):
        carrier_saver.ensure_request_items(
            SESSION_ID, thread_id, turn_id=TURN_ID, execution_id=MODEL_CALL_ID,
            messages=[messages[0], messages[-1].model_copy(update={"id": "conflicting-request-result", "content": "冲突正文"})],
        )
    assert storage.storage.jsonl_path(SESSION_ID, thread_id=thread_id).read_bytes() == committed_bytes


@pytest.mark.parametrize("history_size", [1, 64])
def test_request_tool_inspection_does_not_serialize_unselected_history(
    storage: RolloutContextStore, carrier_saver: RolloutCheckpointSaver,
    monkeypatch: pytest.MonkeyPatch, history_size: int,
) -> None:
    thread_id = storage.storage.main_thread_id(SESSION_ID)
    messages = [HumanMessage(
        id=f"unselected-{index}",
        content=[{"type": "text", "text": "历史正文" * 64} for _ in range(16)],
    ) for index in range(history_size)]
    serialized_bodies = []
    original = BaseMessage.model_dump

    def observe_serialization(message, *args, **kwargs):
        value = original(message, *args, **kwargs)
        if "content" in value:
            serialized_bodies.append(message.id)
        return value

    monkeypatch.setattr(BaseMessage, "model_dump", observe_serialization)
    jsonl_path = storage.storage.jsonl_path(SESSION_ID, thread_id=thread_id)
    before = jsonl_path.read_bytes()
    assert carrier_saver.ensure_request_items(
        SESSION_ID, thread_id, turn_id=TURN_ID, execution_id=MODEL_CALL_ID,
        messages=messages,
    ) == ()
    assert jsonl_path.read_bytes() == before
    print(f"request history={history_size}, serialized_bodies={len(serialized_bodies)}")
    assert serialized_bodies == []


@pytest.mark.parametrize("changed", ["tool_invocation_id", "content", "artifact", "tool_outcome"])
def test_tool_result_owner_rejects_same_attempt_identity_or_payload_changes(
    storage: RolloutContextStore, carrier_saver: RolloutCheckpointSaver, tool_result_owner,
    changed: str,
) -> None:
    thread_id, completion = tool_result_owner
    first = carrier_saver.commit_tool_result(
        session_id=SESSION_ID, thread_id=thread_id, job_id="carrier-job", completion=completion,
    )
    committed_bytes = storage.storage.jsonl_path(SESSION_ID, thread_id=thread_id).read_bytes()
    changed_completion = replace(completion, **{changed: "failure" if changed == "tool_outcome" else "冲突内容"})
    with pytest.raises((RuntimeError, ItemSchemaError), match="身份冲突|immutable identity/status/payload 冲突"):
        carrier_saver.commit_tool_result(
            session_id=SESSION_ID, thread_id=thread_id, job_id="carrier-job", completion=changed_completion,
        )
    assert _catalog_tool_result_ids(storage) == [first.item_id]
    assert storage.storage.jsonl_path(SESSION_ID, thread_id=thread_id).read_bytes() == committed_bytes


@pytest.mark.parametrize("approval,expected", [
    (None, "interrupted"),
    (("other-model", PROVIDER_TOOL_CALL_ID), "interrupted"),
    ((MODEL_CALL_ID, "other-call"), "interrupted"),
    ((MODEL_CALL_ID, PROVIDER_TOOL_CALL_ID), "not_executed"),
])
def test_late_result_supersedes_only_future_interruption_receipts(
    storage: RolloutContextStore, carrier_saver: RolloutCheckpointSaver, tool_result_owner,
    approval, expected,
) -> None:
    thread_id, completion = tool_result_owner
    call = "item-live-call"
    validate = storage.checkpoints.validate_selected_tool_boundary
    with (
        carrier_saver._context_reader.open_snapshot(SESSION_ID, thread_id) as snapshot,
        pytest.raises(ToolProtocolBoundaryConflict),
    ):
        validate(snapshot, item_ids=(call,), history_gaps=set())
    carrier_saver.mark_job_terminal_status(
        session_id=SESSION_ID, thread_id=thread_id, job_id="carrier-job", status="execution_lost",
        failure=None if approval is None else {
            "code": "execution_lost", "message": "原审批等待失效",
            "details": {"undispatched_approval": {
                "checkpoint_id": "original", "model_call_id": approval[0], "tool_call_ids": [approval[1]],
            }},
        },
    )
    with carrier_saver._context_reader.open_snapshot(SESSION_ID, thread_id) as snapshot:
        receipt = validate(snapshot, item_ids=(call,), history_gaps=set())[call]
        assert receipt["outcome"] == expected
        terminal = int(receipt["terminal_commit_id"])
    assert _catalog_tool_result_ids(storage) == []
    result = carrier_saver.commit_tool_result(
        session_id=SESSION_ID, thread_id=thread_id, job_id="carrier-job", completion=completion,
    )
    with carrier_saver._context_reader.open_snapshot(SESSION_ID, thread_id) as snapshot:
        assert validate(snapshot, item_ids=(call, result.item_id), history_gaps=set()) == {}
        with pytest.raises(ToolProtocolBoundaryConflict):
            validate(snapshot, item_ids=(call,), history_gaps=set())
        assert interrupted_tool_receipt(snapshot.connection, call, through_commit=terminal) == receipt


def test_tool_result_owner_never_reattributes_old_model_to_followup_admission(
    storage: RolloutContextStore, carrier_saver: RolloutCheckpointSaver, tool_result_owner,
) -> None:
    thread_id, completion = tool_result_owner
    first = carrier_saver.commit_tool_result(
        session_id=SESSION_ID, thread_id=thread_id, job_id="carrier-job", completion=completion,
    )
    carrier_saver.mark_job_terminal_status(
        session_id=SESSION_ID, thread_id=thread_id, job_id="carrier-job", status="execution_lost",
    )
    storage.executions.accept_turn(
        SESSION_ID, thread_id=thread_id, accepted_ingress_id="terminal-owner-next-ingress",
        acceptance_idempotency_key="terminal-owner-next-accept", job_id="terminal-owner-next-job",
        admission_idempotency_key="terminal-owner-next-admission", payload="后继准入",
        turn_id="terminal-owner-next-turn", initial_execution_id="terminal-owner-next-execution",
    )
    following = carrier_saver.execution_admission_for_job(
        SESSION_ID, thread_id=thread_id, job_id="terminal-owner-next-job",
    )
    committed_bytes = storage.storage.jsonl_path(SESSION_ID, thread_id=thread_id).read_bytes()
    with (
        session_thread_owner_scope(MutationIntentOwner(SESSION_ID, thread_id), langgraph_thread_id=thread_id),
        execution_admission_scope(following, langgraph_thread_id=thread_id),
    ):
        recovered = carrier_saver.commit_tool_result(
            session_id=SESSION_ID, thread_id=thread_id, job_id="carrier-job",
            completion=replace(completion, tool_outcome="unknown", content="重启未知通知"), recovery="restart",
        )
        assert recovered.to_dict() == first.to_dict()
        with pytest.raises(RuntimeError, match="ModelCall 不属于原 execution"):
            carrier_saver.commit_tool_result(
                session_id=SESSION_ID, thread_id=thread_id, job_id=following.job_id, completion=completion,
            )
    assert storage.storage.jsonl_path(SESSION_ID, thread_id=thread_id).read_bytes() == committed_bytes


def test_restart_does_not_recreate_uncommitted_tool_attempt(
    storage: RolloutContextStore, carrier_saver: RolloutCheckpointSaver,
) -> None:
    thread = storage.storage.main_thread_id(SESSION_ID)
    evidence = ToolExecutionEvidence(
        session_id=SESSION_ID, thread_id=thread, turn_stream_id="stream",
        tool_invocation_id=f"tool-invocation:{MODEL_CALL_ID}:{PROVIDER_TOOL_CALL_ID}",
        tool_execution_id=LIVE_EXECUTION_ID, tool_attempt_id=LIVE_EXECUTION_ID,
        started_seq=4, started_at="2026-12-27T00:00:00Z", status="failed", outcome="outcome_unknown",
    )
    completion = ToolResultCompletion(
        model_call_id=MODEL_CALL_ID, tool_call_id=SCOPED_TOOL_CALL_ID,
        tool_invocation_id=evidence.tool_invocation_id, tool_attempt_id=LIVE_EXECUTION_ID,
        tool_name="read_file", content="未知", tool_outcome="unknown", tool_execution=evidence,
    )
    path = storage.storage.jsonl_path(SESSION_ID, thread_id=thread)
    before = path.read_bytes()
    scope = {"session_id": SESSION_ID, "thread_id": thread, "job_id": "carrier-job"}
    assert carrier_saver.commit_tool_result(**scope, completion=completion, recovery="restart") is None
    with pytest.raises(RuntimeError, match="ModelCall 不属于原 execution"):
        carrier_saver.commit_tool_result(**scope, completion=completion, recovery="observation")
    with pytest.raises(RuntimeError, match="ModelCall 不属于原 execution"):
        carrier_saver.commit_tool_result(
            **scope, completion=replace(completion, tool_execution=replace(evidence, thread_id="other")), recovery="restart",
        )
    assert path.read_bytes() == before
    _persist_tool_declarations(storage)
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="ModelCall 不属于原 execution"):
        carrier_saver.commit_tool_result(**scope, completion=completion, recovery="restart")
    assert path.read_bytes() == before
    assert _catalog_tool_result_ids(storage) == []


def test_tool_result_owner_requires_registered_original_model(
    storage: RolloutContextStore, carrier_saver: RolloutCheckpointSaver, tool_declarations: str,
) -> None:
    completion = ToolResultCompletion(
        model_call_id=MODEL_CALL_ID, tool_call_id=SCOPED_TOOL_CALL_ID,
        tool_invocation_id=f"tool-invocation:{MODEL_CALL_ID}:{PROVIDER_TOOL_CALL_ID}",
        tool_attempt_id=LIVE_EXECUTION_ID, tool_name="task", content=RESULT_CONTENT, tool_outcome="unknown",
    )
    committed_bytes = storage.storage.jsonl_path(SESSION_ID, thread_id=tool_declarations).read_bytes()
    with pytest.raises(RuntimeError, match="ModelCall 不属于原 execution"):
        carrier_saver.commit_tool_result(
            session_id=SESSION_ID, thread_id=tool_declarations, job_id="carrier-job", completion=completion, recovery="restart",
        )
    assert _catalog_tool_result_ids(storage) == []
    assert storage.storage.jsonl_path(SESSION_ID, thread_id=tool_declarations).read_bytes() == committed_bytes


@pytest.mark.parametrize("result_order, expected_stream_result", [
    ("stream_first", f"{LIVE_EXECUTION_ID}-result-{SCOPED_TOOL_CALL_ID}"),
    ("checkpoint_first", f"{LIVE_EXECUTION_ID}-result-{SCOPED_TOOL_CALL_ID}"),
    ("checkpoint_only", "request-result"),
])
def test_tool_pairing_survives_selected_carrier_replacement(
    storage: RolloutContextStore, carrier_saver: RolloutCheckpointSaver, tool_declarations: str,
    result_order: str, expected_stream_result: str,
) -> None:
    """真实结果按任意顺序提交或仅提交 checkpoint 结果，所选工具组均闭合。"""
    thread_id = tool_declarations
    stream_result = _live_tool_result(3)
    checkpoint_result = _request_carrier(4, message_id="request-result")
    ordered_results = {
        "stream_first": (stream_result, checkpoint_result),
        "checkpoint_first": (checkpoint_result, stream_result),
        "checkpoint_only": (checkpoint_result,),
    }[result_order]
    for result in ordered_results:
        storage.executions.append_items(SESSION_ID, thread_id, (result,), execution_id=MODEL_CALL_ID)

    with carrier_saver._context_reader.open_snapshot(SESSION_ID, thread_id) as snapshot:
        items = carrier_saver._storage.checkpoints.committed_context_items(
            snapshot, predecessor=carrier_saver._storage.assemblies.latest_context_assembly(snapshot),
        )
        sequences = carrier_saver._storage.checkpoints.selected_context_message_sequences(snapshot, items=items)
        selected_messages = {
            message_id
            for sequence, message_id in snapshot.connection.execute(
                "SELECT message_sequence, message_id FROM messages"
            )
            if sequence in sequences
        }
        assert "request-call" in selected_messages
        assert "request-result" in selected_messages
        assert "live-call" not in selected_messages
        assert f"{LIVE_EXECUTION_ID}-result-{SCOPED_TOOL_CALL_ID}" not in selected_messages
        ToolProtocolBoundary(snapshot.connection, sequences).validate(len(sequences))
        all_sequences = [row[0] for row in snapshot.connection.execute(
            "SELECT message_sequence FROM messages ORDER BY message_sequence"
        )]
        ToolProtocolBoundary(snapshot.connection, all_sequences).validate(len(all_sequences))
        # selection 可以先移除 stream 声明；其独立结果仍可由同归属、
        # 已选且闭合的 checkpoint 配对替代，不能被误报为新的 orphan。
        live_call_sequence = snapshot.connection.execute(
            "SELECT message_sequence FROM messages WHERE message_id='live-call'",
        ).fetchone()[0]
        without_live_call = [sequence for sequence in all_sequences if sequence != live_call_sequence]
        ToolProtocolBoundary(snapshot.connection, without_live_call).validate(len(without_live_call))
        if result_order != "checkpoint_only":
            messages = dict(snapshot.connection.execute("SELECT message_id,message_sequence FROM messages"))
            reordered = [messages[f"{LIVE_EXECUTION_ID}-result-{SCOPED_TOOL_CALL_ID}"],
                         messages["request-call"], messages["request-result"]]
            boundary = ToolProtocolBoundary(snapshot.connection, reordered)
            assert [index for index in range(4) if boundary.is_safe(index)] == [0, 3]
            # 精确 Fork 只选择 checkpoint 声明和 stream 结果。即使索引后来
            # 指向 checkpoint 结果，前缀也不需要选入该结果或隐藏的声明。
            selected_call_id, = snapshot.connection.execute(
                "SELECT item_id FROM item_catalog WHERE semantic_kind='tool_call' AND "
                "json_extract(projection_manifest_json,'$.projection_identity.projection_message_id')='request-call'",
            ).fetchone()
            for exact_prefix, expected in (([reordered[1], reordered[0]], True), (reordered[:2], False)):
                exact = ToolProtocolBoundary(
                    snapshot.connection, exact_prefix,
                    selected_declarations={messages["request-call"]: {PROVIDER_TOOL_CALL_ID: selected_call_id}},
                )
                assert exact.is_safe(2) is expected
        pairings = dict(snapshot.connection.execute(
            "SELECT call.tool_call_id, result.message_id FROM tool_calls AS call "
            "JOIN messages AS result ON result.message_sequence = call.result_message_sequence"
        ))
    assert pairings == {
            SCOPED_TOOL_CALL_ID: expected_stream_result,
            PROVIDER_TOOL_CALL_ID: "request-result",
        }


@pytest.mark.asyncio
async def test_exact_fork_keeps_stream_result_when_checkpoint_retargets_pairing(
    storage, carrier_saver, registered_carrier_model_call, tmp_path,
):
    thread = registered_carrier_model_call
    stream_result = _live_tool_result(2)
    checkpoint_result = _request_carrier(3, message_id="late-checkpoint-result")
    call, = LangChainMessageCodec().items_for_message(
        AIMessage(content="", id="checkpoint-only-call", response_metadata={"model_call_id": MODEL_CALL_ID},
                  tool_calls=[{"id": PROVIDER_TOOL_CALL_ID, "name": "task", "args": {}}]),
        item_sequence=1, message_id="checkpoint-only-call", turn_id=TURN_ID,
        execution_id=MODEL_CALL_ID, timestamp=stream_result.created_at,
    )
    for item in (call, stream_result):
        storage.executions.append_items(SESSION_ID, thread, (item,), execution_id=MODEL_CALL_ID)

    async def point(view_id=None):
        resolved, *_ = await carrier_saver.forks.source.read_display_point(
            source_session_id=SESSION_ID, source_owner=MutationIntentOwner(SESSION_ID, thread),
            source_view_id=view_id, item_id=stream_result.item_id, quick=True,
        )
        return resolved

    original = await point()
    storage.executions.append_items(SESSION_ID, thread, (checkpoint_result,), execution_id=MODEL_CALL_ID)
    appended = await point(original.source_view_id)
    assert (appended.source_view_id, appended.anchor_item_id) == (original.source_view_id, stream_result.item_id)

    # 后到的索引指向另一条结果，冻结只能取选中的消息和提交时间。
    with closing(sqlite3.connect(storage.storage.index_path(SESSION_ID, thread_id=thread))) as connection, connection:
        assert connection.execute(
            "UPDATE tool_calls SET completed_at=NULL WHERE result_message_sequence="
            "(SELECT message_sequence FROM messages WHERE message_id='late-checkpoint-result')",
        ).rowcount == 1
    source = carrier_saver.forks.source
    with storage.storage.open_read_snapshot(SESSION_ID, thread, "") as snapshot:
        selection = source._resolve_fork_source(
            source_session_id=SESSION_ID, source_thread_id=thread, mode="view_prefix_fork",
            source_view_id=original.source_view_id, source_view_revision=None,
            anchor_item_id=stream_result.item_id, anchor_mode="inclusive", checkpoint_ns="",
            read_connection=snapshot.connection,
        )
        assert len(selection.tool_result_bindings) == 1
        artifact = capture_prefix_artifact(
            storage.storage, snapshot, captured_root=tmp_path / "frozen", snapshot_id="retargeted-result",
            selection=selection,
        )
    with closing(sqlite3.connect(artifact.captured_root / "rollout/index.sqlite")) as frozen:
        assert frozen.execute(
            "SELECT result.message_id, call.completed_at=result.created_at "
            "FROM tool_calls call JOIN messages result ON result.message_sequence=call.result_message_sequence",
        ).fetchall() == [(stream_result.item_id.removeprefix("item-"), 1)]


@pytest.mark.parametrize("source_order", ["hidden_actual_call", "result_before_call", "pending_call"])
def test_shared_result_requires_visible_ordered_actual_declaration(
    storage: RolloutContextStore, carrier_saver: RolloutCheckpointSaver,
    tool_declarations: str, source_order: str,
) -> None:
    """共享结果不能用另一 sink 的声明替代被截去或乱序的实际声明。"""
    thread_id = tool_declarations
    if source_order != "pending_call":
        storage.executions.append_items(
            SESSION_ID, thread_id, (_request_carrier(3, message_id="request-result"),),
            execution_id=MODEL_CALL_ID,
        )
    committed_bytes = storage.storage.jsonl_path(SESSION_ID, thread_id=thread_id).read_bytes()
    with carrier_saver._context_reader.open_snapshot(SESSION_ID, thread_id) as snapshot:
        messages = dict(snapshot.connection.execute("SELECT message_id, message_sequence FROM messages"))
        items = carrier_saver._storage.checkpoints.committed_context_items(
            snapshot, predecessor=carrier_saver._storage.assemblies.latest_context_assembly(snapshot),
        )
        sequences = carrier_saver._storage.checkpoints.selected_context_message_sequences(snapshot, items=items)
        if source_order == "hidden_actual_call":
            sequences = [messages["live-call"] if sequence == messages["request-call"] else sequence
                         for sequence in sequences]
        elif source_order == "result_before_call":
            call_index = sequences.index(messages["request-call"])
            result_index = sequences.index(messages["request-result"])
            sequences[call_index], sequences[result_index] = sequences[result_index], sequences[call_index]
        before = snapshot.connection.total_changes
        with pytest.raises(ToolProtocolBoundaryConflict) as error:
            ToolProtocolBoundary(snapshot.connection, sequences).validate(len(sequences))
        assert error.value.code == CONFLICT_CODE
        assert snapshot.connection.total_changes == before
    assert storage.storage.jsonl_path(SESSION_ID, thread_id=thread_id).read_bytes() == committed_bytes


def test_tool_result_without_any_declaration_is_not_closed(
    storage: RolloutContextStore, carrier_saver: RolloutCheckpointSaver,
) -> None:
    """真实 result 已提交但配对查询没有任何行时，仍必须报 orphan 冲突。"""
    thread_id = storage.storage.main_thread_id(SESSION_ID)
    storage.executions.append_items(
        SESSION_ID, thread_id, (_request_carrier(1, message_id="request-result"),),
        execution_id=MODEL_CALL_ID,
    )
    committed_bytes = storage.storage.jsonl_path(SESSION_ID, thread_id=thread_id).read_bytes()
    with carrier_saver._context_reader.open_snapshot(SESSION_ID, thread_id) as snapshot:
        assert snapshot.connection.execute("SELECT COUNT(*) FROM tool_calls").fetchone() == (0,)
        items = carrier_saver._storage.checkpoints.committed_context_items(
            snapshot, predecessor=carrier_saver._storage.assemblies.latest_context_assembly(snapshot),
        )
        sequences = carrier_saver._storage.checkpoints.selected_context_message_sequences(snapshot, items=items)
        before = snapshot.connection.total_changes
        with pytest.raises(ToolProtocolBoundaryConflict) as error:
            ToolProtocolBoundary(snapshot.connection, sequences).validate(len(sequences))
        assert error.value.code == CONFLICT_CODE
        assert snapshot.connection.total_changes == before
    assert storage.storage.jsonl_path(SESSION_ID, thread_id=thread_id).read_bytes() == committed_bytes


@pytest.mark.parametrize("damaged_field", [
    "model_call_id", "turn_id", "execution_id", "tool_call_id", "projection_message_id",
    "missing_model_call_scope",
])
def test_shared_result_rejects_damaged_hidden_carrier_identity(
    storage: RolloutContextStore, carrier_saver: RolloutCheckpointSaver,
    tool_declarations: str, damaged_field: str,
) -> None:
    """故障注入：同 raw ID 的隐藏镜像有任一身份损坏，都不能得到豁免。"""
    thread_id = tool_declarations
    storage.executions.append_items(
        SESSION_ID, thread_id, (_request_carrier(3, message_id="request-result"),),
        execution_id=MODEL_CALL_ID,
    )
    with carrier_saver._context_reader.open_snapshot(SESSION_ID, thread_id) as snapshot:
        items = carrier_saver._storage.checkpoints.committed_context_items(
            snapshot, predecessor=carrier_saver._storage.assemblies.latest_context_assembly(snapshot),
        )
        sequences = carrier_saver._storage.checkpoints.selected_context_message_sequences(snapshot, items=items)
        live_sequence = snapshot.connection.execute(
            "SELECT message_sequence FROM messages WHERE message_id='live-call'",
        ).fetchone()[0]
    assert live_sequence not in sequences
    committed_bytes = storage.storage.jsonl_path(SESSION_ID, thread_id=thread_id).read_bytes()
    with sqlite3.connect(storage.storage.index_path(SESSION_ID, thread_id=thread_id)) as connection:
        if damaged_field == "missing_model_call_scope":
            connection.execute(
                "UPDATE item_catalog SET projection_manifest_json=json_remove("
                "projection_manifest_json, '$.projection_identity.model_call_id') "
                "WHERE item_id IN ('item-live-call', 'item-request-call', 'item-request-result')",
            )
            connection.execute(
                "UPDATE tool_calls SET tool_call_id=? WHERE assistant_message_sequence=?",
                (PROVIDER_TOOL_CALL_ID, live_sequence),
            )
        elif damaged_field in {"model_call_id", "projection_message_id"}:
            connection.execute(
                "UPDATE item_catalog SET projection_manifest_json=json_set(projection_manifest_json, ?, ?) "
                "WHERE item_id='item-live-call'",
                (f"$.projection_identity.{damaged_field}", f"wrong-{damaged_field}"),
            )
        elif damaged_field == "tool_call_id":
            connection.execute(
                "UPDATE tool_calls SET tool_call_id=? WHERE assistant_message_sequence=?",
                ("different-provider-call", live_sequence),
            )
        else:
            connection.execute(
                f"UPDATE messages SET {damaged_field}=? WHERE message_sequence=?",
                (f"wrong-{damaged_field}", live_sequence),
            )
        connection.commit()
        state_before = connection.execute("SELECT * FROM database_meta").fetchall()
        pairs_before = connection.execute("SELECT * FROM tool_calls").fetchall()
        with pytest.raises(ToolProtocolBoundaryConflict) as error:
            ToolProtocolBoundary(connection, sequences).validate(len(sequences))
        assert error.value.code == CONFLICT_CODE
        assert connection.execute("SELECT * FROM database_meta").fetchall() == state_before
        assert connection.execute("SELECT * FROM tool_calls").fetchall() == pairs_before
    assert storage.storage.jsonl_path(SESSION_ID, thread_id=thread_id).read_bytes() == committed_bytes


@pytest.mark.parametrize("include_live_call", [False, True])
def test_shared_result_requires_unique_actual_carrier_declaration(
    storage: RolloutContextStore, carrier_saver: RolloutCheckpointSaver, tool_declarations: str,
    include_live_call: bool,
) -> None:
    """重复的同一载体声明损坏选集，与另一等价载体是否入选无关。"""
    thread_id = tool_declarations
    declaration, = [item for item in storage.storage.read_items(SESSION_ID, thread_id)
                    if item.item_id == "item-request-call"]
    duplicate, = LangChainMessageCodec().items_for_message(
        AIMessage(content="", id="second-request-call", response_metadata={"model_call_id": MODEL_CALL_ID},
                  tool_calls=[{"id": PROVIDER_TOOL_CALL_ID, "name": "task", "args": {}}]),
        item_sequence=3, message_id="second-request-call", turn_id=TURN_ID,
        execution_id=MODEL_CALL_ID, timestamp=declaration.created_at,
    )
    for item in (duplicate, _request_carrier(4, message_id="request-result")):
        storage.executions.append_items(SESSION_ID, thread_id, (item,), execution_id=MODEL_CALL_ID)
    committed_bytes = storage.storage.jsonl_path(SESSION_ID, thread_id=thread_id).read_bytes()
    with carrier_saver._context_reader.open_snapshot(SESSION_ID, thread_id) as snapshot:
        sequences = [sequence for sequence, message_id in snapshot.connection.execute(
            "SELECT message_sequence, message_id FROM messages ORDER BY message_sequence",
        ) if include_live_call or message_id != "live-call"]
        assert snapshot.connection.execute(
            "SELECT COUNT(*) FROM tool_calls WHERE tool_call_id=? AND result_message_sequence IS NOT NULL",
            (PROVIDER_TOOL_CALL_ID,),
        ).fetchone() == (2,)
        before = snapshot.connection.total_changes
        prefix = sequences[:-1]
        with pytest.raises(ToolProtocolBoundaryConflict) as pending:
            ToolProtocolBoundary(snapshot.connection, prefix).validate(len(prefix))
        assert pending.value.integrity_failure
        with pytest.raises(ToolProtocolBoundaryConflict) as error:
            ToolProtocolBoundary(snapshot.connection, sequences).validate(len(sequences))
        assert error.value.code == CONFLICT_CODE
        assert error.value.integrity_failure
        assert snapshot.connection.total_changes == before
    assert storage.storage.jsonl_path(SESSION_ID, thread_id=thread_id).read_bytes() == committed_bytes


@pytest.mark.parametrize("tool_outcome", ["failure", "unknown"])
def test_new_execution_restores_preceding_terminal_tool_group(
    storage: RolloutContextStore, tool_outcome: str,
) -> None:
    """失败后冷恢复真实结果，后继准入/配对/历史可读，旧 checkpoint 与字节不变。"""
    thread_id = storage.storage.main_thread_id(SESSION_ID)
    owner = MutationIntentOwner(session_id=SESSION_ID, thread_id=thread_id)
    config = build_checkpoint_config(thread_id)
    stream_call = CanonicalItemRecord.create(
        item_sequence=1, item_id="item-live-call", semantic_kind=SemanticKind.TOOL_CALL,
        payload_kind=PayloadKind.TOOL_CALL, status=CanonicalItemStatus.COMPLETED,
        producer_ref={"producer_kind": "provider", "producer_id": "live-call", "invocation_id": MODEL_CALL_ID},
        payload={"tool_call_id": SCOPED_TOOL_CALL_ID, "name": "task", "args": {}},
        projection_identity=ItemProjectionIdentity(model_call_id=MODEL_CALL_ID),
        turn_id=TURN_ID, turn_scope=TurnScope.TURN_MEMBER, message_group_id="message-live-call",
        wire_role="assistant",
    )
    storage.executions.append_items(SESSION_ID, thread_id, (stream_call,), execution_id=MODEL_CALL_ID)
    root = storage.storage.read_items(SESSION_ID, thread_id)[0]
    user = storage.storage._codec().from_dict(storage.storage._codec().project_message((root,)))
    assistant = AIMessage(
        content="", id="request-call",
        tool_calls=[{"id": PROVIDER_TOOL_CALL_ID, "name": "task", "args": {}}],
        response_metadata={"model_call_id": MODEL_CALL_ID},
    )
    checkpoint = empty_checkpoint()
    checkpoint["id"] = "checkpoint-before-fatal-result"
    checkpoint["channel_values"] = {"messages": [user, assistant]}
    checkpoint["channel_versions"] = {"messages": "1"}
    checkpoint["updated_channels"] = ["messages"]
    with RolloutCheckpointSaver(storage.storage.sessions_dir, storage=storage) as first:
        admission = first.execution_admission(SESSION_ID, thread_id=thread_id, execution_id=MODEL_CALL_ID)
        with session_thread_owner_scope(owner, langgraph_thread_id=thread_id):
            with execution_admission_scope(admission, langgraph_thread_id=thread_id):
                fixed = first.put(config, checkpoint, {"source": "unit"}, {"messages": "1"})
            frozen = first.get_tuple(fixed).checkpoint
        storage.executions.append_items(
            SESSION_ID, thread_id, (_live_tool_result(3, outcome=tool_outcome),), execution_id=MODEL_CALL_ID,
        )
        first.converge_execution(
            SESSION_ID, thread_id=thread_id, turn_id=TURN_ID, execution_id=MODEL_CALL_ID,
            outcome="failed", turn_status="failed",
        )
        assert first.bootstrap_history(SESSION_ID, thread_id)[0].turn_id == TURN_ID
    committed_bytes = storage.storage.jsonl_path(SESSION_ID, thread_id=thread_id).read_bytes()
    storage.executions.accept_turn(
        SESSION_ID, thread_id=thread_id, accepted_ingress_id="followup-ingress",
        acceptance_idempotency_key="followup-accept", job_id="followup-job",
        admission_idempotency_key="followup-admission", payload="失败后的合法新输入",
        turn_id="turn-followup", initial_execution_id="execution-followup",
    )
    # 新 Saver 与 ContextStore 均从相同持久事实重建，不消费前一实例的缓存。
    with RolloutCheckpointSaver(storage.storage.sessions_dir) as restored:
        with session_thread_owner_scope(owner, langgraph_thread_id=thread_id):
            admission = restored.execution_admission(SESSION_ID, thread_id=thread_id, execution_id="execution-followup")
            with execution_admission_scope(admission, langgraph_thread_id=thread_id):
                latest = restored.get_tuple(config)
                messages = latest.checkpoint["channel_values"]["messages"]
                assert [message.type for message in messages] == ["human", "ai", "tool", "human"]
                result = messages[2]
                assert result.tool_call_id == PROVIDER_TOOL_CALL_ID
                assert result.id == f"{LIVE_EXECUTION_ID}-result-{SCOPED_TOOL_CALL_ID}"
                assert result.status == "error"
                assert result.content == RESULT_CONTENT
                assert result.response_metadata["tool_outcome"] == tool_outcome
                assert result.response_metadata["execution_confirmed"] is (tool_outcome != "unknown")
                assert PatchToolCallsMiddleware().before_agent({"messages": messages}, None) is None
                restored.ensure_request_items(
                    SESSION_ID, thread_id, turn_id="turn-followup", execution_id="execution-followup",
                    messages=messages,
                )
                with restored._context_reader.open_snapshot(SESSION_ID, thread_id) as snapshot:
                    items = restored._storage.checkpoints.committed_context_items(
                        snapshot, predecessor=restored._storage.assemblies.latest_context_assembly(snapshot),
                    )
                    sequences = restored._storage.checkpoints.selected_context_message_sequences(snapshot, items=items)
                    ToolProtocolBoundary(snapshot.connection, sequences).validate(len(sequences))
                    assert snapshot.connection.execute(
                        "SELECT turn_id, execution_id FROM item_catalog WHERE semantic_kind='tool_result'",
                    ).fetchall() == [(TURN_ID, MODEL_CALL_ID)]
                successor = latest.checkpoint.copy()
                successor["id"] = "checkpoint-followup-with-real-result"
                successor["channel_versions"] = {"messages": "2"}
                restored.put(latest.config, successor, {"source": "unit"}, {"messages": "2"})
                replay = restored.get_tuple(config).checkpoint["channel_values"]["messages"]
                assert [message.type for message in replay] == ["human", "ai", "tool", "human"]
                assert replay[2].content == RESULT_CONTENT
            assert restored.get_tuple(fixed).checkpoint == frozen
        latest_turn, _, _ = restored.bootstrap_history(SESSION_ID, thread_id)
        assert latest_turn.turn_id == "turn-followup"
        original = restored.load_history(
            SESSION_ID, thread_id,
            TurnHistoryLoadRequest(turn_ids=[TURN_ID], include=["user", "tool_call", "tool_result"]),
        ).items[0]
        assert original.status == "failed"
        assert [part.result for part in original.response_items if part.kind == "tool_result"] == [RESULT_CONTENT]
    assert storage.storage.jsonl_path(SESSION_ID, thread_id=thread_id).read_bytes().startswith(committed_bytes)


@pytest.mark.parametrize("stream_result_timing", ["before_checkpoint", "after_checkpoint"])
def test_checkpoint_restore_does_not_mix_uncheckpointed_stream_result(
    storage: RolloutContextStore, carrier_saver: RolloutCheckpointSaver,
    stream_result_timing: str,
) -> None:
    """固定 checkpoint 的工具声明不得与稍后 active view 的唯一 stream 结果混读。"""
    thread_id = storage.storage.main_thread_id(SESSION_ID)
    root = storage.storage.read_items(SESSION_ID, thread_id)[0]
    user = storage.storage._codec().from_dict(storage.storage._codec().project_message((root,)))
    stream_call = CanonicalItemRecord.create(
        item_sequence=1, item_id="item-live-call", semantic_kind=SemanticKind.TOOL_CALL,
        payload_kind=PayloadKind.TOOL_CALL, status=CanonicalItemStatus.COMPLETED,
        producer_ref={"producer_kind": "provider", "producer_id": "live-call", "invocation_id": MODEL_CALL_ID},
        payload={"tool_call_id": SCOPED_TOOL_CALL_ID, "name": "task", "args": {}},
        projection_identity=ItemProjectionIdentity(model_call_id=MODEL_CALL_ID),
        turn_id=TURN_ID, turn_scope=TurnScope.TURN_MEMBER, message_group_id="message-live-call",
        wire_role="assistant",
    )
    storage.executions.append_items(SESSION_ID, thread_id, (stream_call,), execution_id=MODEL_CALL_ID)
    assistant = AIMessage(
        content="", id="request-call",
        tool_calls=[{"id": PROVIDER_TOOL_CALL_ID, "name": "task", "args": {}}],
        response_metadata={"model_call_id": MODEL_CALL_ID},
    )
    admission = carrier_saver.execution_admission(SESSION_ID, thread_id=thread_id, execution_id=MODEL_CALL_ID)
    owner = MutationIntentOwner(session_id=SESSION_ID, thread_id=thread_id)
    config = build_checkpoint_config(thread_id)

    def put(checkpoint_id: str, messages: list[object], parent_config):
        checkpoint = empty_checkpoint()
        checkpoint["id"] = checkpoint_id
        checkpoint["channel_values"] = {"messages": messages}
        checkpoint["channel_versions"] = {"messages": checkpoint_id}
        checkpoint["updated_channels"] = ["messages"]
        with execution_admission_scope(admission, langgraph_thread_id=thread_id):
            return carrier_saver.put(parent_config, checkpoint, {"source": "unit"}, {"messages": checkpoint_id})

    with session_thread_owner_scope(owner, langgraph_thread_id=thread_id):
        if stream_result_timing == "before_checkpoint":
            storage.executions.append_items(SESSION_ID, thread_id, (_live_tool_result(3),), execution_id=MODEL_CALL_ID)
        fixed = put("checkpoint-call-only", [user, assistant], config)
        if stream_result_timing == "after_checkpoint":
            storage.executions.append_items(SESSION_ID, thread_id, (_live_tool_result(3),), execution_id=MODEL_CALL_ID)
        intermediate = put("checkpoint-before-result-carrier", [user, assistant], fixed)
        # 私有 checkpoint 尚未提交结果；读取当前执行 checkpoint 必须等于按 ID 读取。
        explicit = carrier_saver.get_tuple(fixed)
        latest = carrier_saver.get_tuple(config)
        assert explicit is not None and latest is not None
        assert latest.checkpoint["id"] == intermediate["configurable"]["checkpoint_id"]
        assert latest.checkpoint["channel_values"]["messages"] == explicit.checkpoint["channel_values"]["messages"]
        assert [message.type for message in latest.checkpoint["channel_values"]["messages"]] == ["human", "ai"]
        assert _catalog_tool_result_ids(storage) == [_live_tool_result(3).item_id]
        assert carrier_saver.get_tuple(intermediate).checkpoint["channel_values"]["messages"] == explicit.checkpoint["channel_values"]["messages"]

        result = ToolMessage(
            content=RESULT_CONTENT, id="request-result", name="task", tool_call_id=PROVIDER_TOOL_CALL_ID,
            response_metadata={"model_call_id": MODEL_CALL_ID},
        )
        put("checkpoint-with-result", [user, assistant, result], intermediate)
        completed = carrier_saver.get_tuple(config)
        assert completed is not None
        messages = completed.checkpoint["channel_values"]["messages"]
        assert [message.type for message in messages] == ["human", "ai", "tool"]
        assert messages[-1].content == RESULT_CONTENT
        assert messages[-1].tool_call_id == PROVIDER_TOOL_CALL_ID
        assert carrier_saver.get_tuple(fixed).checkpoint == explicit.checkpoint

        fixed_id = fixed["configurable"]["checkpoint_id"]
        with sqlite3.connect(storage.storage.index_path(SESSION_ID)) as connection:
            selections = {
                row[0]: row[1:]
                for row in connection.execute(
                    "SELECT checkpoint.checkpoint_id, history.branch_id, messages.branch_id, "
                    "messages.view_id, messages.view_kind, history.control_sequence, messages.control_sequence, "
                    "messages.block_set_sequence "
                    "FROM checkpoints AS checkpoint "
                    "JOIN context_views AS history ON history.view_id = checkpoint.view_id "
                    "JOIN checkpoint_channels AS channel ON channel.checkpoint_id = checkpoint.checkpoint_id AND channel.channel_name = 'messages' "
                    "JOIN context_views AS messages ON messages.view_id = channel.context_view_id"
                )
            }
            previous = selections[fixed_id]
            unchanged = selections[intermediate["configurable"]["checkpoint_id"]]
            future = selections[completed.checkpoint["id"]]
            assert previous[0] == previous[1] == future[0] == future[1]
            assert previous[3] == future[3] == "checkpoint_messages"
            assert previous[4] == previous[5] < future[4] == future[5]
            assert previous[2] == unchanged[2] != future[2]
            assert previous[6] == unchanged[6] != future[6]
            connection.execute(
                "UPDATE checkpoint_channel_bindings SET view_sequence = "
                "(SELECT creation_sequence FROM context_views WHERE view_id=?) "
                "WHERE checkpoint_sequence=(SELECT control_sequence FROM checkpoints WHERE checkpoint_id=?) "
                "AND channel_name='messages'",
                (future[2], fixed_id),
            )
        # 同 branch 的未来结果 view 也不能成为旧执行快照的 messages channel。
        with pytest.raises(RuntimeError, match="messages selection 与冻结 checkpoint 不一致"):
            carrier_saver.get_tuple(fixed)
        assert carrier_saver.get_tuple(config).checkpoint == completed.checkpoint
        with sqlite3.connect(storage.storage.index_path(SESSION_ID)) as connection:
            assert connection.execute(
                "SELECT context_view_id FROM checkpoint_channels WHERE checkpoint_id = ? AND channel_name = 'messages'",
                (fixed_id,),
            ).fetchone() == (future[2],)
            connection.execute(
                "UPDATE checkpoint_channel_bindings SET view_sequence = "
                "(SELECT creation_sequence FROM context_views WHERE view_id=?) "
                "WHERE checkpoint_sequence=(SELECT control_sequence FROM checkpoints WHERE checkpoint_id=?) "
                "AND channel_name='messages'",
                (previous[2], fixed_id),
            )
        assert carrier_saver.get_tuple(fixed).checkpoint == explicit.checkpoint
