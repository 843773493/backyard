"""工具协议边界的模型准入、回退与重放验证。"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import execution_admission_scope
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.enums import SemanticKind
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.identity.item_projection import (
    ItemProjectionIdentity,
    ToolResultEvidence,
)
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.records import CanonicalItemRecord, InternalDisplayProvenance
from app.prompting.factory import PromptSection, internal_message_factory
from app.services.business.message_display import project_message_for_display
from app.services.infrastructure.rollout_context.checkpoint.boundary import (
    tool_protocol_boundary,
)
from app.services.infrastructure.rollout_context.checkpoint.boundary.tool_protocol_boundary import (
    CONFLICT_CODE,
    ToolProtocolBoundaryConflict,
)
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceDescriptor,
    ContextSourceManager,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.store import (
    read_members,
    replace_members,
)
from app.services.infrastructure.rollout_context.store import RolloutContextStore
from app.services.mapping.itemized.provider_request import (
    project_runtime_notice_content,
)
from tests.support.rollout.request_snapshots import read_retained_request_snapshots

SESSION_ID = "ses_019c3635a6c278efb831fe265bdcd656"


@pytest.fixture
def protocol_case(
    tmp_path: Path, session_bundle_factory,
) -> Iterator[tuple[RolloutCheckpointSaver, RolloutContextStore, str, dict[str, object]]]:
    sessions_dir = tmp_path / "sessions"
    session_bundle_factory(sessions_dir, SESSION_ID)
    storage = RolloutContextStore(
        sessions_dir, serde=JsonPlusSerializer(), message_codec=LangChainMessageCodec()
    )
    saver = RolloutCheckpointSaver(sessions_dir, storage=storage)
    thread = storage.storage.main_thread_id(SESSION_ID)
    accepted = saver.accept_turn(
        SESSION_ID, thread_id=thread, accepted_ingress_id="user-1",
        acceptance_idempotency_key="protocol-accept", job_id="protocol-job",
        admission_idempotency_key="protocol-admission", payload="读取配置",
        turn_id="rewind-turn", root_item_id="item-user-1",
    )
    admission = saver.execution_admission(
        SESSION_ID, thread_id=thread, execution_id=str(accepted["initial_execution_id"]),
    )
    with (
        session_thread_owner_scope(
            MutationIntentOwner(SESSION_ID, thread), langgraph_thread_id=thread,
        ),
        execution_admission_scope(admission, langgraph_thread_id=thread),
    ):
        yield saver, storage, thread, accepted


def test_generated_session_notice_keeps_provider_prompt_and_safe_display_separate() -> None:
    prompt = internal_message_factory.build(
        kind="generated_session_result",
        control="内部禁止跨会话通信的控制正文。",
        sections=(
            PromptSection("control_context", {"generated_session_id": "branch-session"}),
            PromptSection("generated_session_result", "分支私有结果正文。"),
        ),
        display_provenance=InternalDisplayProvenance(
            source_session_id="branch-session", source_thread_id="branch-thread",
            delegation_id="delegation-branch", source_execution_id="branch-execution",
            source_item_id="branch-item",
        ),
        display_content="生成分支已结束，主会话正在处理返回结果。",
    )
    message = HumanMessage(
        id="internal-report-back",
        content=prompt.content,
        response_metadata=prompt.metadata,
    )
    codec = LangChainMessageCodec()
    (item,) = codec.items_for_message(
        message,
        item_sequence=1,
        message_id="internal-report-back",
        turn_id=None,
        execution_id="execution-report-back",
        timestamp="2026-10-03T00:00:00+00:00",
    )

    assert item.semantic_kind == SemanticKind.RUNTIME_NOTICE
    assert item.turn_id is None
    assert item.turn_scope == "pending_next_turn"
    assert item.payload_kind == "structured_content"
    assert item.producer_ref["invocation_id"] == "execution-report-back"
    assert item.payload == {
        "prompt": prompt.content,
        "display_part": {
            "kind": "generated_session_result",
            "text": "生成分支已结束，主会话正在处理返回结果。",
            "provenance": {
                "source_session_id": "branch-session", "source_thread_id": "branch-thread",
                "delegation_id": "delegation-branch", "source_execution_id": "branch-execution",
                "source_item_id": "branch-item",
            },
        },
    }

    restored = codec.from_dict(codec.project_message((item,)))
    assert isinstance(restored, HumanMessage)
    assert restored.content == prompt.content
    assert restored.response_metadata["display_content"] == (
        "生成分支已结束，主会话正在处理返回结果。"
    )
    assert "turn_id" not in restored.response_metadata
    assert "job_id" not in restored.response_metadata
    display = project_message_for_display(
        restored.content,
        restored.response_metadata,
    )
    assert display.content == "生成分支已结束，主会话正在处理返回结果。"
    assert "source_session_id" not in display.metadata

    provider_content = project_runtime_notice_content(item.payload)
    assert provider_content == prompt.content
    assert "分支私有结果正文。" in provider_content
    assert "生成分支已结束，主会话正在处理返回结果。" not in provider_content
    assert "分支私有结果正文。" not in str(item.extensions)
    assert restored.response_metadata["internal_display_provenance"] == item.payload["display_part"]["provenance"]
    # 完整 payload 的三个部分都属于同一 canonical hash，冷投影不得改写它。
    for path in ("prompt", "text", "source_execution_id"):
        value = item.to_dict()
        payload = {**item.payload, "display_part": {**item.payload["display_part"], "provenance": dict(item.payload["display_part"]["provenance"])}}
        if path == "prompt":
            payload[path] += "改变私有结果"
        elif path == "text":
            payload["display_part"][path] = "改变安全展示"
        else:
            payload["display_part"]["provenance"][path] = "another-execution"
        value["payload"] = payload
        with pytest.raises(ValueError, match="content_hash"):
            CanonicalItemRecord.from_dict(value)


@pytest.mark.parametrize("field", [
    "backyard_generation_run_id", "backyard_generator_id", "backyard_generation_phase",
    "branch_result", "generated_job_id",
    "unregistered_annotation",
])
def test_generated_notice_rejects_control_annotations_on_write_and_cold_projection(field: str) -> None:
    prepared = internal_message_factory.build(
        kind="generated_session_result", control="处理冻结结果。",
        sections=(PromptSection("control_context", {}), PromptSection("generated_session_result", "私有正文")),
        display_content="任务已结束。",
    )
    codec = LangChainMessageCodec()
    message = HumanMessage(id="result-notice", content=prepared.content, response_metadata=prepared.metadata)
    (item,) = codec.items_for_message(
        message, item_sequence=1, message_id="result-notice", turn_id=None,
        execution_id="result-execution", timestamp="2026-10-03T00:00:00+00:00",
    )
    extension = {
        "backyard.checkpoint.annotations": {
            "extension_version": "1", "protection": "public", "value": {field: "禁止的控制或正文"},
        },
    }
    with pytest.raises(ValueError, match="未知或控制字段"):
        CanonicalItemRecord.from_dict({**item.to_dict(), "extensions": extension})
    message.response_metadata["extensions"] = extension
    with pytest.raises(ValueError, match="未知或控制字段"):
        codec.items_for_message(
            message, item_sequence=1, message_id="result-notice", turn_id=None,
            execution_id="result-execution", timestamp="2026-10-03T00:00:00+00:00",
        )


@pytest.mark.parametrize(
    ("message", "message_id", "semantic_kind"),
    [
        (
            AIMessage(id="internal-assistant-output", content="内部模型回复"),
            "internal-assistant-output",
            "assistant_output",
        ),
        (
            AIMessage(
                id="internal-tool-call",
                content="",
                tool_calls=[
                    {"id": "call-internal", "name": "read_file", "args": {}}
                ],
            ),
            "internal-tool-call",
            "tool_call",
        ),
        (
            ToolMessage(
                id="internal-tool-result",
                content="工具结果",
                tool_call_id="call-internal",
                name="read_file",
            ),
            "internal-tool-result",
            "tool_result",
        ),
    ],
)
def test_standalone_execution_outputs_keep_semantic_kind_without_turn(
    message: object,
    message_id: str,
    semantic_kind: str,
) -> None:
    (item,) = LangChainMessageCodec().items_for_message(
        message,
        item_sequence=1,
        message_id=message_id,
        turn_id=None,
        execution_id="execution-standalone",
        timestamp="2026-10-03T00:00:00+00:00",
    )

    assert item.semantic_kind == semantic_kind
    assert item.turn_id is None
    assert item.turn_scope is None
    assert item.producer_ref["invocation_id"] == "execution-standalone"


def test_turnless_message_requires_explicit_execution_id() -> None:
    with pytest.raises(ValueError, match="Turn-less canonical message"):
        LangChainMessageCodec().items_for_message(
            AIMessage(id="unbound-assistant", content="未绑定消息"),
            item_sequence=1,
            message_id="unbound-assistant",
            turn_id=None,
            timestamp="2026-10-03T00:00:00+00:00",
        )


def _checkpoint(
    checkpoint_id: str,
    messages: list[object],
) -> dict[str, object]:
    checkpoint = empty_checkpoint()
    checkpoint["id"] = checkpoint_id
    checkpoint["channel_values"] = {"messages": messages}
    checkpoint["channel_versions"] = {"messages": checkpoint_id}
    checkpoint["updated_channels"] = list(checkpoint["channel_values"])
    return checkpoint


def _put_checkpoint(
    saver: RolloutCheckpointSaver,
    config: object,
    checkpoint_id: str,
    messages: list[object],
    step: int,
) -> object:
    return saver.put(
        config,
        _checkpoint(checkpoint_id, messages),
        {"source": "job", "step": step},
        {"messages": checkpoint_id},
    )


def _seed_closed_tool_group(saver: RolloutCheckpointSaver, thread: str) -> None:
    """checkpoint-1 只有 user；checkpoint-2 追加 call 与 terminal result。"""
    user = HumanMessage(content="读取配置", id="user-1")
    first_config = _put_checkpoint(
        saver,
        build_checkpoint_config(thread),
        "checkpoint-1",
        [user],
        1,
    )
    call = AIMessage(
        content="",
        id="assistant-call-1",
        tool_calls=[
            {"name": "read_file", "args": {"path": "config.json"}, "id": "call-1"}
        ],
    )
    result = ToolMessage(
        content='{"ok":true}',
        id="tool-result-1",
        tool_call_id="call-1",
        name="read_file",
    )
    _put_checkpoint(
        saver,
        first_config,
        "checkpoint-2",
        [user, call, result],
        2,
    )


@pytest.mark.parametrize("group_count", [1, 16])
@pytest.mark.parametrize("closed", [False, True])
def test_model_boundary_validates_each_body_once_and_releases_after_return(
    protocol_case, monkeypatch, group_count: int, closed: bool,
) -> None:
    saver, storage, thread, accepted = protocol_case
    messages = []
    for index in range(group_count):
        messages.append(AIMessage(
            id=f"boundary-call-{index}", content="",
            tool_calls=[{"name": "read_file", "args": {}, "id": f"call-{index}"}],
        ))
        if closed or index < group_count - 1:
            messages.append(ToolMessage(
                id=f"boundary-result-{index}", content="工具正文",
                tool_call_id=f"call-{index}", name="read_file",
            ))
    arguments = {
        "turn_id": accepted["turn_id"], "execution_id": accepted["initial_execution_id"],
        "messages": messages,
    }
    saver.ensure_request_items(SESSION_ID, thread, **arguments)
    decode = CanonicalItemRecord.from_dict
    validations = Counter()

    def observe(value):
        validations[value["item_id"]] += 1
        return decode(value)

    monkeypatch.setattr(CanonicalItemRecord, "from_dict", staticmethod(observe))
    for attempt in range(2):
        validations.clear()
        with patch.object(storage.storage, "_connect", wraps=storage.storage._connect) as opened:
            conflict, predecessor = saver.prepare_model_call_boundary(
                SESSION_ID, thread, **arguments, validated_predecessors={},
            )
        # 先核实 Turn 根和工具组，再用提交后的独立快照检查闭合。
        assert [call.kwargs.get("read_only", False) for call in opened.call_args_list] == [False, True]
        assert (conflict is None) is closed
        assert predecessor is None
        expected_items = 1 + len(messages)
        print({"boundary_groups": group_count, "closed": closed, "attempt": attempt,
               "body_validations": sum(validations.values()), "items": expected_items})
        assert len(validations) == expected_items
        assert set(validations.values()) == {1}
        validations.clear()
        # 正常与预期冲突返回都必须释放正文；后续独立读取不能沿用本次缓存。
        assert len(storage.storage.read_items(SESSION_ID, thread)) == expected_items
        assert set(validations.values()) == {1}


@pytest.mark.parametrize("tool_count", [8, 64, 128])
def test_parallel_tools_boundary_visits_prefix_indices_linearly(
    protocol_case, monkeypatch, tool_count: int,
) -> None:
    saver, _storage, thread, accepted = protocol_case
    messages = [AIMessage(
        id="parallel-tools", content="",
        tool_calls=[{"name": "read_file", "args": {}, "id": f"parallel-{index}"}
                    for index in range(tool_count)],
    ), *[ToolMessage(
        id=f"parallel-result-{index}", content="工具正文",
        tool_call_id=f"parallel-{index}", name="read_file",
    ) for index in range(tool_count)]]
    arguments = {
        "turn_id": accepted["turn_id"], "execution_id": accepted["initial_execution_id"], "messages": messages,
    }
    saver.ensure_request_items(SESSION_ID, thread, **arguments)
    visits = 0

    def observed_range(*arguments):
        nonlocal visits
        for index in range(*arguments):
            visits += 1
            yield index

    monkeypatch.setattr(tool_protocol_boundary, "range", observed_range, raising=False)
    assert saver.prepare_model_call_boundary(
        SESSION_ID, thread, **arguments, validated_predecessors={},
    ) == (None, None)
    print({"parallel_tools": tool_count, "prefix_index_visits": visits})
    assert visits <= 4 * (tool_count + 2)


@pytest.mark.parametrize("completed", [0, 2, 4])
def test_parallel_tools_keep_exact_safe_cutoffs_and_neighbors(protocol_case, completed: int) -> None:
    saver, storage, thread, accepted = protocol_case
    messages = [AIMessage(
        id="cutoff-tools", content="",
        tool_calls=[{"name": "read_file", "args": {}, "id": f"cutoff-{index}"}
                    for index in range(4)],
    ), *[ToolMessage(
        id=f"cutoff-result-{index}", content="工具正文",
        tool_call_id=f"cutoff-{index}", name="read_file",
    ) for index in range(completed)]]
    saver.ensure_request_items(
        SESSION_ID, thread, turn_id=accepted["turn_id"],
        execution_id=accepted["initial_execution_id"], messages=messages,
    )
    with storage.storage.open_read_snapshot(SESSION_ID, thread) as snapshot:
        items = storage.checkpoints.committed_context_items(snapshot, predecessor=None)
        sequences = storage.checkpoints.selected_context_message_sequences(snapshot, items=items)
        assert len(sequences) == completed + 2
        safe = {0, 1, len(sequences)} if completed == 4 else {0, 1}
        for cutoff in range(len(sequences) + 1):
            if cutoff in safe:
                tool_protocol_boundary.ToolProtocolBoundary(snapshot.connection, sequences).validate(cutoff)
                continue
            with pytest.raises(ToolProtocolBoundaryConflict) as error:
                tool_protocol_boundary.ToolProtocolBoundary(snapshot.connection, sequences).validate(cutoff)
            expected = [1, len(sequences)] if completed == 4 else [1]
            assert [(anchor.cutoff_index, anchor.cutoff_message_sequence)
                    for anchor in error.value.safe_anchors] == [(index, sequences[index - 1]) for index in expected]


@pytest.mark.parametrize("damage", ["body", "projection"])
def test_model_boundary_rechecks_changed_bytes_and_projection(
    protocol_case, monkeypatch, damage: str,
) -> None:
    saver, storage, thread, accepted = protocol_case
    arguments = {
        "turn_id": accepted["turn_id"], "execution_id": accepted["initial_execution_id"],
        "messages": (), "validated_predecessors": {},
    }
    assert saver.prepare_model_call_boundary(SESSION_ID, thread, **arguments) == (None, None)
    path = storage.storage.jsonl_path(SESSION_ID, thread_id=thread)
    before = path.read_bytes()
    if damage == "body":
        damaged = before.replace("读取配置".encode(), "篡改配置".encode())
        assert damaged != before and len(damaged) == len(before)
        path.write_bytes(damaged)
        match = "已接受的任务根输入与 Turn/acceptance 不一致"
    else:
        with storage.storage._connect(thread, "", session_id=SESSION_ID) as connection:
            connection.execute("UPDATE item_catalog SET tool_call_id='forged' WHERE item_id='item-user-1'")
            connection.commit()
        match = "tool_call_id 不一致"
    with pytest.raises(RuntimeError, match=match):
        saver.prepare_model_call_boundary(SESSION_ID, thread, **arguments)
    assert path.read_bytes() == (damaged if damage == "body" else before)
    # 测试恢复注入的损坏后，独立读取仍须重新解析，异常作用域不能泄漏正文。
    if damage == "body":
        path.write_bytes(before)
    else:
        with storage.storage._connect(thread, "", session_id=SESSION_ID) as connection:
            assert connection.execute(
                "SELECT tool_call_id FROM item_catalog WHERE item_id='item-user-1'",
            ).fetchone() == ("forged",)
            connection.execute("UPDATE item_catalog SET tool_call_id=NULL WHERE item_id='item-user-1'")
            connection.commit()
    decode = CanonicalItemRecord.from_dict
    validations = []

    def observe(value):
        validations.append(value["item_id"])
        return decode(value)

    monkeypatch.setattr(CanonicalItemRecord, "from_dict", staticmethod(observe))
    for _ in range(2):
        assert len(storage.storage.read_items(SESSION_ID, thread)) == 1
    assert validations == ["item-user-1", "item-user-1"]


def test_history_receipts_keep_unknown_result_scoped_to_original_model_call(protocol_case) -> None:
    saver, storage, thread, accepted = protocol_case
    messages = []
    for model_call, outcome in (("first", "unknown"), ("second", "success")):
        messages.extend((
            AIMessage(
                id=f"call-{model_call}", content="", response_metadata={"model_call_id": model_call},
                tool_calls=[{"id": "same-id", "name": "write_file", "args": {"path": model_call}}],
            ),
            ToolMessage(
                id=f"result-{model_call}", tool_call_id="same-id", name="write_file", content=outcome,
                status="error" if outcome == "unknown" else "success",
                response_metadata={"model_call_id": model_call, "tool_outcome": outcome},
            ),
        ))
    saver.ensure_request_items(
        SESSION_ID, thread, turn_id=accepted["turn_id"], execution_id=accepted["initial_execution_id"],
        messages=messages,
    )
    with storage.storage.open_read_snapshot(SESSION_ID, thread) as snapshot:
        items = storage.storage.read_items(SESSION_ID, thread, snapshot=snapshot)
        _, first, unknown, second, success = items
        validate = storage.checkpoints.validate_selected_tool_boundary
        selected = tuple(item.item_id for item in items if item != unknown)
        assert validate(snapshot, item_ids=selected, history_gaps={unknown.item_id}) == {
            first.item_id: {"call_item_id": first.item_id, "result_item_id": unknown.item_id, "outcome": "unknown"},
        }
        with pytest.raises(ToolProtocolBoundaryConflict):
            validate(snapshot, item_ids=selected, history_gaps={success.item_id})
        assert storage.checkpoints._unpaired_history_results(
            snapshot.connection, {first.item_id}, (unknown, second, success),
        ) == {unknown.item_id}
        assert not validate(snapshot, item_ids=tuple(item.item_id for item in items), history_gaps={unknown.item_id})


def test_history_receipt_checks_confirmed_text_result_evidence(protocol_case) -> None:
    saver, storage, thread, accepted = protocol_case
    saver.ensure_request_items(
        SESSION_ID, thread, turn_id=accepted["turn_id"], execution_id=accepted["initial_execution_id"],
        messages=[AIMessage(
            id="call-text", content="", response_metadata={"model_call_id": "text-model"},
            tool_calls=[{"id": "read", "name": "read_file", "args": {}}],
        )],
    )
    result = CanonicalItemRecord.create(
        item_sequence=1, item_id="text-result", semantic_kind="tool_result", wire_role="tool",
        payload_kind="text", status="completed", payload="原始工具正文",
        producer_ref={"producer_kind": "tool", "producer_id": "text-execution"},
        tool_result_evidence=ToolResultEvidence("text-model:tool-call:read", "text-result", True),
        projection_identity=ItemProjectionIdentity(model_call_id="text-model"),
        turn_id=accepted["turn_id"], turn_scope="turn_member", message_group_id="text-message",
    )
    storage.executions.append_items(SESSION_ID, thread, (result,), execution_id=accepted["initial_execution_id"])
    with storage.storage.open_read_snapshot(SESSION_ID, thread) as snapshot:
        root, call, saved = storage.storage.read_items(SESSION_ID, thread, snapshot=snapshot)
        assert saved.tool_result_evidence == result.tool_result_evidence
        assert storage.checkpoints.validate_selected_tool_boundary(
            snapshot, item_ids=(root.item_id, call.item_id), history_gaps={saved.item_id},
        ) == {call.item_id: {"call_item_id": call.item_id, "result_item_id": saved.item_id, "outcome": "success"}}


def test_rewind_conflict_keeps_old_view_zero_side_effects(protocol_case) -> None:
    saver, storage, thread, _accepted = protocol_case
    _seed_closed_tool_group(saver, thread)
    manifest_before = storage.storage.initialize(SESSION_ID)

    with pytest.raises(ToolProtocolBoundaryConflict) as exc_info:
        storage.checkpoints.rewind_to_checkpoint(
            thread_id=thread,
            checkpoint_id="checkpoint-2",
            source_anchor="assistant-call-1",
            anchor_mode="inclusive",
        )
    error = exc_info.value
    assert error.code == CONFLICT_CODE
    # 安全 anchor 候选：call 之前的完整前缀，以及包含全部 call+result 的 view
    cutoff_indices = [anchor.cutoff_index for anchor in error.safe_anchors]
    assert 1 in cutoff_indices
    assert 3 in cutoff_indices
    for anchor in error.safe_anchors:
        assert (
            anchor.cutoff_message_sequence is None
            or type(anchor.cutoff_message_sequence) is int
        )

    manifest_after = storage.storage.initialize(SESSION_ID)
    assert manifest_after == manifest_before


@pytest.mark.asyncio
async def test_quick_fork_retreat_uses_effective_order_not_display_order(protocol_case) -> None:
    saver, storage, thread, _accepted = protocol_case
    _seed_closed_tool_group(saver, thread)
    source = MutationIntentOwner(SESSION_ID, thread)
    records = storage.storage.read_items(SESSION_ID, thread)
    user, = (item for item in records if item.semantic_kind == SemanticKind.USER_INPUT)
    call, = (item for item in records if item.semantic_kind == SemanticKind.TOOL_CALL)
    result, = (item for item in records if item.semantic_kind == SemanticKind.TOOL_RESULT)
    point, *_ = await saver.forks.source.read_display_point(
        source_session_id=SESSION_ID, source_owner=source, item_id=result.item_id, quick=True,
    )
    with storage.storage._connect(thread, "", session_id=SESSION_ID) as connection:
        members = read_members(connection, point.source_view_id)
        display_order = {member[0]: member[1] for member in members}
        display_order[call.item_id], display_order[user.item_id] = (
            display_order[user.item_id], display_order[call.item_id],
        )
        connection.execute("BEGIN IMMEDIATE")
        replace_members(connection, point.source_view_id, (
            (member[0], display_order[member[0]], *member[2:]) for member in members
        ))
        connection.commit()
    resolved, *_ = await saver.forks.source.read_display_point(
        source_session_id=SESSION_ID, source_owner=source, source_view_id=point.source_view_id,
        upper_bound_item_id=call.item_id, quick=True,
    )
    assert resolved.anchor_item_id == user.item_id
    assert resolved.anchor_mode == "inclusive"


@pytest.mark.asyncio
async def test_quick_fork_retreat_keeps_the_nearest_eligible_tool_anchor(
    protocol_case, frozen_provider_activation, frozen_provider_wire,
) -> None:
    saver, storage, thread, accepted = protocol_case
    source = MutationIntentOwner(SESSION_ID, thread)
    execution = str(accepted["initial_execution_id"])
    model_call = str(uuid4())
    manager = ContextSourceManager(owner=ContextSourceOwnerKey(SESSION_ID, thread), control_state_port=saver)
    tools = ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=())
    prepared = saver.prepare_context_for_provider(
        SESSION_ID, thread, turn_id=accepted["turn_id"], execution_id=execution,
        plan_creation_idempotency_key=model_call, seal_idempotency_key=model_call,
        context_source_manager=manager, tool_set_supplier=lambda: tools,
        **frozen_provider_wire(model_call, "chat_completions"),
        **frozen_provider_activation(saver, plan_creation_idempotency_key=model_call, model_call_id=model_call),
    )
    saver.register_model_call(
        SESSION_ID, thread_id=thread, execution_id=execution, model_call_id=model_call,
        attempt=1, provider="fork-test", assembly_id=prepared["assembly_id"], dispatch_state="dispatched",
    )
    saver.ensure_request_items(
        SESSION_ID, thread, turn_id=accepted["turn_id"], execution_id=execution,
        messages=[AIMessage(
            id="tool-with-no-result", content="", response_metadata={"model_call_id": model_call},
            tool_calls=[{"name": "read_file", "args": {}, "id": "nearest-tool"}],
        )],
    )
    output, = LangChainMessageCodec().items_for_message(
        AIMessage(id="output-after-tool", content="仍在等待工具"), item_sequence=1,
        message_id="output-after-tool", turn_id=accepted["turn_id"], execution_id=execution,
        timestamp="2026-12-16T00:00:00+00:00", model_call_id=model_call,
    )
    storage.executions.append_items(SESSION_ID, thread, (output,), execution_id=execution)
    records = storage.storage.read_items(SESSION_ID, thread)
    call, = (item for item in records if item.semantic_kind == SemanticKind.TOOL_CALL)
    direct, *_ = await saver.forks.source.read_display_point(
        source_session_id=SESSION_ID, source_owner=source, item_id=call.item_id, quick=True,
    )
    with pytest.raises(ToolProtocolBoundaryConflict):
        await saver.forks.source.read_display_point(
            source_session_id=SESSION_ID, source_owner=source, source_view_id=direct.source_view_id,
            item_id=output.item_id, quick=True,
        )
    point, *_ = await saver.forks.source.read_display_point(
        source_session_id=SESSION_ID, source_owner=source, source_view_id=direct.source_view_id,
        upper_bound_item_id=output.item_id, quick=True,
    )
    assert point == direct


@pytest.mark.asyncio
@pytest.mark.parametrize("later_damage", ["missing_pair", "incomplete_declaration", "duplicate_call_id"])
async def test_quick_fork_checks_declaration_before_group_carrier(protocol_case, later_damage: str) -> None:
    saver, storage, thread, accepted = protocol_case
    saver.ensure_request_items(
        SESSION_ID, thread, turn_id=accepted["turn_id"], execution_id=accepted["initial_execution_id"],
        messages=[AIMessage(
            id="fork-parameters", content="先检查配置。", tool_calls=[
                {"name": "read_file", "args": {}, "id": "fork-first"},
                {"name": "read_file", "args": {}, "id": "fork-second"},
            ],
        )],
    )
    records = storage.storage.read_items(SESSION_ID, thread)
    assistant, = (item for item in records if item.semantic_kind == SemanticKind.ASSISTANT_OUTPUT)
    first, second = (item for item in records if item.semantic_kind == SemanticKind.TOOL_CALL)
    assert first.message_group_id == second.message_group_id
    assert assistant.message_group_id == first.message_group_id
    assert first.projection_group.ordinal < second.projection_group.ordinal
    source = MutationIntentOwner(SESSION_ID, thread)
    with storage.storage._connect(thread, "", session_id=SESSION_ID) as connection:
        if later_damage == "missing_pair":
            connection.execute("DELETE FROM tool_calls WHERE tool_call_id='fork-second'")
        elif later_damage == "incomplete_declaration":
            connection.execute("UPDATE item_catalog SET status='incomplete' WHERE item_id=?", (second.item_id,))
        else:
            connection.execute("UPDATE item_catalog SET tool_call_id='fork-first' WHERE item_id=?", (second.item_id,))
        connection.commit()

    point, *_ = await saver.forks.source.read_display_point(
        source_session_id=SESSION_ID, source_owner=source, item_id=assistant.item_id, quick=True,
    )
    nearest, *_ = await saver.forks.source.read_display_point(
        source_session_id=SESSION_ID, source_owner=source, source_view_id=point.source_view_id,
        upper_bound_item_id=first.item_id, quick=True,
    )
    assert nearest.anchor_item_id == assistant.item_id
    assert nearest.anchor_mode == "inclusive"
    with pytest.raises(ToolProtocolBoundaryConflict) as pending:
        await saver.forks.source.read_display_point(
            source_session_id=SESSION_ID, source_owner=source, item_id=first.item_id, quick=True,
        )
    assert not pending.value.integrity_failure
    assert not pending.value.missing_results
    with pytest.raises(ToolProtocolBoundaryConflict) as invalid:
        await saver.forks.source.read_display_point(
            source_session_id=SESSION_ID, source_owner=source, item_id=second.item_id, quick=True,
        )
    assert invalid.value.integrity_failure
    assert not invalid.value.missing_results


@pytest.mark.asyncio
async def test_fork_rejects_result_before_its_declaration_inside_assistant_group(protocol_case) -> None:
    saver, storage, thread, accepted = protocol_case
    saver.ensure_request_items(
        SESSION_ID, thread, turn_id=accepted["turn_id"], execution_id=accepted["initial_execution_id"],
        messages=[
            AIMessage(id="fork-group", content="检查两处", tool_calls=[
                {"name": "read_file", "args": {}, "id": "group-first"},
                {"name": "read_file", "args": {}, "id": "group-second"},
            ]),
            ToolMessage(id="fork-first-result", content="第一处", tool_call_id="group-first"),
            ToolMessage(id="fork-second-result", content="第二处", tool_call_id="group-second"),
        ],
    )
    records = storage.storage.read_items(SESSION_ID, thread)
    first, second = (item for item in records if item.semantic_kind == SemanticKind.TOOL_CALL)
    _, result_second = (item for item in records if item.semantic_kind == SemanticKind.TOOL_RESULT)
    assert first.message_group_id == second.message_group_id
    owner = MutationIntentOwner(SESSION_ID, thread)
    point, *_ = await saver.forks.source.read_display_point(
        source_session_id=SESSION_ID, source_owner=owner, item_id=result_second.item_id, quick=True,
    )
    with storage.storage._connect(thread, "", session_id=SESSION_ID) as connection:
        members = read_members(connection, point.source_view_id)
        coordinates = {item_id: context for item_id, *_, context in members}
        coordinates[second.item_id], coordinates[result_second.item_id] = (
            coordinates[result_second.item_id], coordinates[second.item_id],
        )
        connection.execute("BEGIN IMMEDIATE")
        replace_members(connection, point.source_view_id, (
            (*member[:-1], coordinates[member[0]]) for member in members
        ))
        connection.commit()

    with pytest.raises(ToolProtocolBoundaryConflict, match="身份或顺序不一致") as error:
        await saver.forks.source.read_display_point(
            source_session_id=SESSION_ID, source_owner=owner, item_id=second.item_id,
            source_view_id=point.source_view_id, quick=True,
        )
    assert error.value.integrity_failure


@pytest.mark.asyncio
async def test_fork_cannot_freeze_a_declaration_with_unregistered_model_call(protocol_case) -> None:
    saver, storage, thread, accepted = protocol_case
    saver.ensure_request_items(
        SESSION_ID, thread, turn_id=accepted["turn_id"], execution_id=accepted["initial_execution_id"],
        messages=[AIMessage(
            id="unregistered-model-output", content="",
            response_metadata={"model_call_id": "unregistered-model-call"},
            tool_calls=[{"name": "read_file", "args": {}, "id": "unregistered-call"}],
        )],
    )
    call, = (item for item in storage.storage.read_items(SESSION_ID, thread)
             if item.semantic_kind == SemanticKind.TOOL_CALL)
    with pytest.raises(ToolProtocolBoundaryConflict, match="缺少同归属 ModelCall") as failure:
        await saver.forks.source.read_display_point(
            source_session_id=SESSION_ID, source_owner=MutationIntentOwner(SESSION_ID, thread),
            item_id=call.item_id, quick=True,
        )
    assert failure.value.integrity_failure
    assert not failure.value.missing_results


@pytest.mark.asyncio
async def test_fork_rejects_repeated_declaration_without_model_call_identity(protocol_case) -> None:
    saver, storage, thread, accepted = protocol_case
    saver.ensure_request_items(
        SESSION_ID, thread, turn_id=accepted["turn_id"], execution_id=accepted["initial_execution_id"],
        messages=[
            AIMessage(id=message_id, content="", tool_calls=[
                {"name": "read_file", "args": {}, "id": "reused-call"},
            ])
            for message_id in ("fork-original-call", "fork-repeated-call")
        ],
    )
    first, repeated = (
        item for item in storage.storage.read_items(SESSION_ID, thread)
        if item.semantic_kind == SemanticKind.TOOL_CALL
    )
    assert first.projection_identity.model_call_id is None
    assert repeated.projection_identity.model_call_id is None
    source = MutationIntentOwner(SESSION_ID, thread)

    with pytest.raises(ToolProtocolBoundaryConflict) as pending:
        await saver.forks.source.read_display_point(
            source_session_id=SESSION_ID, source_owner=source, item_id=first.item_id, quick=True,
        )
    assert not pending.value.integrity_failure
    assert not pending.value.missing_results
    with pytest.raises(ToolProtocolBoundaryConflict) as conflict:
        await saver.forks.source.read_display_point(
            source_session_id=SESSION_ID, source_owner=source, item_id=repeated.item_id, quick=True,
        )
    assert conflict.value.integrity_failure
    assert not conflict.value.missing_results


@pytest.mark.asyncio
async def test_quick_fork_does_not_retreat_from_an_uncommitted_tool_declaration(protocol_case) -> None:
    saver, storage, thread, _accepted = protocol_case
    _seed_closed_tool_group(saver, thread)
    source = MutationIntentOwner(SESSION_ID, thread)
    records = storage.storage.read_items(SESSION_ID, thread)
    call, = (item for item in records if item.semantic_kind == SemanticKind.TOOL_CALL)
    result, = (item for item in records if item.semantic_kind == SemanticKind.TOOL_RESULT)
    point, *_ = await saver.forks.source.read_display_point(
        source_session_id=SESSION_ID, source_owner=source, item_id=result.item_id, quick=True,
    )
    with storage.storage._connect(thread, "", session_id=SESSION_ID) as connection:
        connection.execute("UPDATE item_catalog SET status='incomplete' WHERE item_id=?", (call.item_id,))
        connection.commit()

    with pytest.raises(ToolProtocolBoundaryConflict, match="身份或顺序不一致") as error:
        await saver.forks.source.read_display_point(
            source_session_id=SESSION_ID, source_owner=source, upper_bound_item_id=call.item_id,
            source_view_id=point.source_view_id, quick=True,
        )
    assert error.value.integrity_failure
    assert not error.value.safe_anchors


@pytest.mark.asyncio
async def test_quick_fork_does_not_retreat_from_an_orphan_tool_result(protocol_case) -> None:
    saver, storage, thread, _accepted = protocol_case
    _seed_closed_tool_group(saver, thread)
    source = MutationIntentOwner(SESSION_ID, thread)
    result, = (item for item in storage.storage.read_items(SESSION_ID, thread)
               if item.semantic_kind == SemanticKind.TOOL_RESULT)
    known = await saver.forks.source.read_display_point(
        source_session_id=SESSION_ID, source_owner=source, item_id=result.item_id, quick=True,
    )
    assert known[0].anchor_item_id == result.item_id

    with storage.storage._connect(thread, "", session_id=SESSION_ID) as connection:
        connection.execute("UPDATE tool_calls SET result_message_sequence=NULL WHERE tool_call_id='call-1'")
        connection.commit()
    before = storage.storage.initialize(SESSION_ID)
    with pytest.raises(ToolProtocolBoundaryConflict, match="身份或顺序不一致") as error:
        await saver.forks.source.read_display_point(
            source_session_id=SESSION_ID, source_owner=source, upper_bound_item_id=result.item_id,
            source_view_id=known[0].source_view_id, quick=True,
        )
    assert error.value.integrity_failure
    assert not error.value.safe_anchors
    assert storage.storage.initialize(SESSION_ID) == before


@pytest.mark.asyncio
async def test_fork_rejects_a_tool_result_with_a_non_tool_carrier(protocol_case) -> None:
    saver, storage, thread, _accepted = protocol_case
    _seed_closed_tool_group(saver, thread)
    source = MutationIntentOwner(SESSION_ID, thread)
    result, = (item for item in storage.storage.read_items(SESSION_ID, thread)
               if item.semantic_kind == SemanticKind.TOOL_RESULT)
    point, *_ = await saver.forks.source.read_display_point(
        source_session_id=SESSION_ID, source_owner=source, item_id=result.item_id, quick=True,
    )

    with storage.storage._connect(thread, "", session_id=SESSION_ID) as connection:
        connection.execute(
            "UPDATE messages SET role='assistant' WHERE message_sequence="
            "(SELECT result_message_sequence FROM tool_calls WHERE tool_call_id='call-1')",
        )
        connection.execute("UPDATE tool_calls SET result_message_sequence=NULL WHERE tool_call_id='call-1'")
        connection.commit()

    with pytest.raises(ToolProtocolBoundaryConflict) as error:
        await saver.forks.source.read_display_point(
            source_session_id=SESSION_ID, source_owner=source, upper_bound_item_id=result.item_id,
            source_view_id=point.source_view_id, quick=True,
        )
    assert error.value.integrity_failure
    assert not error.value.safe_anchors


def test_rewind_conflict_for_pending_call_has_no_safe_anchor_above(protocol_case) -> None:
    saver, storage, thread, _accepted = protocol_case
    user = HumanMessage(content="读取配置", id="user-1")
    first_config = _put_checkpoint(
        saver,
        build_checkpoint_config(thread),
        "checkpoint-1",
        [user],
        1,
    )
    call = AIMessage(
        content="",
        id="assistant-call-1",
        tool_calls=[
            {"name": "read_file", "args": {"path": "config.json"}, "id": "call-1"}
        ],
    )
    _put_checkpoint(
        saver,
        first_config,
        "checkpoint-2",
        [user, call],
        2,
    )
    manifest_before = storage.storage.initialize(SESSION_ID)

    with pytest.raises(ToolProtocolBoundaryConflict) as exc_info:
        storage.checkpoints.rewind_to_checkpoint(
            thread_id=thread,
            checkpoint_id="checkpoint-2",
            source_anchor="assistant-call-1",
            anchor_mode="inclusive",
        )
    # pending call 没有任何 terminal result：包含 call 的前缀全部未闭合，
    # 因此只有 call 之前的候选，没有更大的安全切点。
    assert [anchor.cutoff_index for anchor in exc_info.value.safe_anchors] == [1]
    assert storage.storage.initialize(SESSION_ID) == manifest_before


def test_fixed_tool_cutoff_does_not_read_appended_result_carrier(protocol_case, monkeypatch) -> None:
    saver, storage, thread, _accepted = protocol_case
    _seed_closed_tool_group(saver, thread)
    with storage.storage.open_read_snapshot(SESSION_ID, thread) as snapshot:
        items = storage.checkpoints.committed_context_items(snapshot, predecessor=None)
        sequences = storage.checkpoints.selected_context_message_sequences(snapshot, items=items)
        assert len(sequences) == 3
        read_carriers = tool_protocol_boundary._tool_carriers
        observed: list[int] = []

        def capture(connection, selected):
            observed.extend(selected)
            return read_carriers(connection, selected)

        monkeypatch.setattr(tool_protocol_boundary, "_tool_carriers", capture)
        prefix = sequences[:-1]
        with pytest.raises(ToolProtocolBoundaryConflict) as error:
            tool_protocol_boundary.ToolProtocolBoundary(snapshot.connection, prefix).validate(len(prefix))
        assert not error.value.integrity_failure
        assert observed == sorted(prefix), "冻结边界外的工具结果不进入配对读取"

        observed.clear()
        tool_protocol_boundary.ToolProtocolBoundary(snapshot.connection, sequences).validate(len(sequences))
        assert observed == sorted(sequences)


def test_rewind_at_closed_boundaries_succeeds(protocol_case) -> None:
    saver, storage, thread, _accepted = protocol_case
    _seed_closed_tool_group(saver, thread)
    manifest_before = storage.storage.initialize(SESSION_ID)

    # 包含完整 call+result 的闭合边界：rewind 成功并推进 view revision。
    manifest = storage.checkpoints.rewind_to_checkpoint(
        thread_id=thread,
        checkpoint_id="checkpoint-2",
        source_anchor="tool-result-1",
        anchor_mode="inclusive",
    )
    assert manifest.history_view_revision == manifest_before.history_view_revision + 1

    # 位于 tool-call group 之前的 user 锚点同样是闭合边界。
    manifest_user = storage.checkpoints.rewind_to_checkpoint(
        thread_id=thread,
        checkpoint_id="checkpoint-1",
        source_anchor="user-1",
        anchor_mode="inclusive",
    )
    assert (
        manifest_user.history_view_revision == manifest.history_view_revision + 1
    )


def test_rewind_keeps_sealed_assembly_bytes_unchanged(frozen_provider_activation, frozen_provider_wire, protocol_case) -> None:
    """rewind 只推进 view/pending epoch：已 seal assembly 的持久字节保持不变。

    OpenSpec add-context-injection-lifecycle 6.3：旧 sealed bytes 不变；
    rewind 提交 view/transition，不改写已封存 assembly 与 detail ref。
    """
    saver, storage, thread, accepted = protocol_case
    # user 消息携带 turn_id，使后续 prepare/seal 有真实 Turn root 可绑定。
    user = HumanMessage(
        content="读取配置",
        id="user-1",
        response_metadata={"turn_id": "rewind-turn"},
    )
    first_config = _put_checkpoint(
        saver,
        build_checkpoint_config(thread),
        "checkpoint-1",
        [user],
        1,
    )
    call = AIMessage(
        content="",
        id="assistant-call-1",
        tool_calls=[
            {"name": "read_file", "args": {"path": "config.json"}, "id": "call-1"}
        ],
    )
    result = ToolMessage(
        content='{"ok":true}',
        id="tool-result-1",
        tool_call_id="call-1",
        name="read_file",
    )
    _put_checkpoint(
        saver,
        first_config,
        "checkpoint-2",
        [user, call, result],
        2,
    )
    manifest_before = storage.storage.initialize(SESSION_ID)

    manager = ContextSourceManager(
        owner=ContextSourceOwnerKey(SESSION_ID, thread), control_state_port=saver,
    )
    manager.register(ContextSourceDescriptor(
        source_id="agents:rewind-policy", source_kind="workspace_agents",
        name="rewind policy", description="边界保护策略",
        internal_locator="backyard://workspace/test/resources/agent-spec/root/AGENTS.md",
    ), tracking_status="tracked")
    manager.observe(
        "agents:rewind-policy", "rewind-guard-prompt", revision="rewind-guard-prompt",
    )
    selected = ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=())
    prepared = saver.prepare_context_for_provider(
        SESSION_ID, thread,
        turn_id=str(accepted["turn_id"]),
        execution_id=str(accepted["initial_execution_id"]),
        context_source_manager=manager, tool_set_supplier=lambda: selected,
        **frozen_provider_wire("rewind-guard-provider", "chat_completions"),

        plan_creation_idempotency_key="rewind-guard:create",
        seal_idempotency_key="rewind-guard:seal",
        **frozen_provider_activation(saver, plan_creation_idempotency_key='rewind-guard:create'),
    )
    assert prepared["losses"] == ()
    sealed_before = read_retained_request_snapshots(saver._storage, SESSION_ID, thread)
    assert len(sealed_before) == 1
    assembly_before = sealed_before[0]
    _, detail_ref_before = storage.assemblies.read_context_assembly(
        SESSION_ID, thread, assembly_id=assembly_before.assembly_id
    )

    # rewind 到闭合边界（user 锚点）并推进 view revision。
    manifest = storage.checkpoints.rewind_to_checkpoint(
        thread_id=thread,
        checkpoint_id="checkpoint-1",
        source_anchor="user-1",
        anchor_mode="inclusive",
    )
    assert manifest.history_view_revision == manifest_before.history_view_revision + 1

    # 已 seal assembly 的持久字节/详情引用逐项不变。
    assert read_retained_request_snapshots(saver._storage, SESSION_ID, thread) == sealed_before
    assert (
        saver.get_context_assembly(SESSION_ID, thread, assembly_id=assembly_before.assembly_id)
        == assembly_before
    )
    assert (
        storage.assemblies.read_context_assembly(
            SESSION_ID, thread, assembly_id=assembly_before.assembly_id
        )[1]
        == detail_ref_before
    )
