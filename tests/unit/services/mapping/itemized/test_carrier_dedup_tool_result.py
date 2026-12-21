"""carrier_dedup 的 tool_result shadow 与真实 terminal 保留合同。

背景（D1-investigation.md §2.4/§6.2）：``superseded_tool_group_item_ids``
把 live tool_result 判为 shadow 时，注释假定 checkpoint 的完整 result carrier
会被保留；若 selection 里根本没有该 carrier（D1 缺陷：request 侧 carrier 被
等价复用吞掉），旧实现会静默产出缺失尾部 ToolMessage 的投影。修复后的合同：

1. 无替代 result carrier 时保留唯一真实 tool_result，不补造结果；
2. 存在带投影身份的替代 carrier → 照常过滤 live shadow，carrier 保留；
3. 无 checkpoint 组（确认 carrier 未进入 view）→ 不触发任何过滤。
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from app.domain.itemized.enums import (
    CanonicalItemStatus,
    PayloadKind,
    SemanticKind,
    TurnScope,
)
from app.domain.itemized.hashing import content_hash
from app.domain.itemized.identity.item_projection import (
    ItemProjectionIdentity,
    ItemProvenanceRelation,
    ProjectionGroup,
    ReasoningCarrier,
)
from app.domain.itemized.records import CanonicalItemRecord
from app.services.mapping.itemized.canonical_langchain import project_canonical_items
from app.services.mapping.itemized.carrier_dedup import (
    superseded_item_ids,
    superseded_tool_group_item_ids,
)

TURN = "job_parent_turn2"
EXECUTION = "execution-parent-turn2"
MODEL_CALL = "01a0a5cc-a65d-7dd2-acfb-9dad99508516"
TOOL_CALL_ID = "child-thread-task-call"
SCOPED_TOOL_CALL_ID = f"{MODEL_CALL}:tool-call:{TOOL_CALL_ID}"
RESULT_CONTENT = '{"child_session_id": "ses_child", "status": "accepted"}'
LIVE_EXECUTION_ID = "01a0a5cc-a8a5-77f1-aed0-ecb624dcda2e"


def _item(
    sequence: int,
    item_id: str,
    semantic_kind: SemanticKind,
    payload_kind: PayloadKind,
    payload: object,
    *,
    wire_role: str,
    projection_identity: ItemProjectionIdentity,
    projection_group: ProjectionGroup | None = None,
    message_group_id: str | None = None,
) -> CanonicalItemRecord:
    return CanonicalItemRecord.create(
        item_sequence=sequence,
        item_id=item_id,
        semantic_kind=semantic_kind,
        payload_kind=payload_kind,
        status=CanonicalItemStatus.COMPLETED,
        turn_id=TURN,
        turn_scope=TurnScope.TURN_MEMBER,
        wire_role=wire_role,
        message_group_id=message_group_id,
        producer_ref={
            "producer_kind": "provider",
            "producer_id": MODEL_CALL,
            "invocation_id": TURN,
        },
        projection_identity=projection_identity,
        projection_group=projection_group,
        payload=payload,
    )


def _stream_reasoning(sequence: int = 1) -> CanonicalItemRecord:
    return _item(
        sequence,
        f"item-{EXECUTION}-model-{MODEL_CALL}-block-{MODEL_CALL}:block:part_reasoning",
        SemanticKind.REASONING,
        PayloadKind.TEXT,
        "用户要求委派子代理。",
        wire_role="assistant",
        message_group_id=f"message-{MODEL_CALL}",
        projection_identity=ItemProjectionIdentity(
            model_call_id=MODEL_CALL,
            block_id=f"{MODEL_CALL}:block:part_reasoning",
            block_index=0,
        ),
    )


def _stream_tool_call(sequence: int = 2) -> CanonicalItemRecord:
    return _item(
        sequence,
        f"item-{EXECUTION}-model-{MODEL_CALL}-block-{SCOPED_TOOL_CALL_ID}",
        SemanticKind.TOOL_CALL,
        PayloadKind.TOOL_CALL,
        {
            "args": {"description": "完成示例任务并输出结果"},
            "name": "task",
            "tool_call_id": SCOPED_TOOL_CALL_ID,
            "tool_invocation_id": f"tool-invocation:{MODEL_CALL}:{TOOL_CALL_ID}",
        },
        wire_role="assistant",
        message_group_id=f"message-{MODEL_CALL}",
        projection_identity=ItemProjectionIdentity(
            model_call_id=MODEL_CALL, block_id=SCOPED_TOOL_CALL_ID, block_index=0
        ),
    )


def _live_tool_result(sequence: int = 3) -> CanonicalItemRecord:
    return _item(
        sequence,
        f"item-{LIVE_EXECUTION_ID}-result-{SCOPED_TOOL_CALL_ID}",
        SemanticKind.TOOL_RESULT,
        PayloadKind.TOOL_RESULT,
        {
            "content": RESULT_CONTENT,
            "name": "task",
            "result_id": LIVE_EXECUTION_ID,
            "tool_call_id": SCOPED_TOOL_CALL_ID,
            "tool_invocation_id": f"tool-invocation:{MODEL_CALL}:{TOOL_CALL_ID}",
            "tool_outcome": "success",
            "execution_confirmed": True,
        },
        wire_role="tool",
        message_group_id=f"message-{LIVE_EXECUTION_ID}",
        projection_identity=ItemProjectionIdentity(model_call_id=MODEL_CALL),
    )


def _confirmed_reasoning(sequence: int = 4) -> CanonicalItemRecord:
    return _item(
        sequence,
        f"item-lc_run--{MODEL_CALL}-content-0",
        SemanticKind.REASONING,
        PayloadKind.TEXT,
        "用户要求委派子代理。",
        wire_role="assistant",
        message_group_id=f"message-lc_run--{MODEL_CALL}",
        projection_identity=ItemProjectionIdentity(
            model_call_id=MODEL_CALL,
            reasoning_carrier=ReasoningCarrier.from_dict(
                {
                    "text_key": "reasoning_content",
                    "type": "reasoning_content",
                }
            ),
        ),
        projection_group=ProjectionGroup.from_dict(
            {"content_form": "list", "ordinal": 0, "size": 2}
        ),
    )


def _confirmed_tool_call(sequence: int = 5) -> CanonicalItemRecord:
    return _item(
        sequence,
        f"item-lc_run--{MODEL_CALL}",
        SemanticKind.TOOL_CALL,
        PayloadKind.TOOL_CALL,
        {
            "tool_calls": [
                {
                    "args": {"description": "完成示例任务并输出结果"},
                    "id": TOOL_CALL_ID,
                    "name": "task",
                    "type": "tool_call",
                }
            ]
        },
        wire_role="assistant",
        message_group_id=f"message-lc_run--{MODEL_CALL}",
        projection_identity=ItemProjectionIdentity(
            projection_message_id=f"lc_run--{MODEL_CALL}", model_call_id=MODEL_CALL
        ),
        projection_group=ProjectionGroup.from_dict(
            {"content_form": "list", "ordinal": 1, "size": 2}
        ),
    )


def _request_tool_result(sequence: int = 6) -> CanonicalItemRecord:
    return _item(
        sequence,
        "item-1b56a352-af40-4db3-adc2-0a77994e039e",
        SemanticKind.TOOL_RESULT,
        PayloadKind.TOOL_RESULT,
        {
            "content": RESULT_CONTENT,
            "name": "task",
            "result_id": "1b56a352-af40-4db3-adc2-0a77994e039e",
            "tool_call_id": TOOL_CALL_ID,
            "tool_outcome": "success",
            "execution_confirmed": True,
        },
        wire_role="tool",
        message_group_id="message-1b56a352-af40-4db3-adc2-0a77994e039e",
        projection_identity=ItemProjectionIdentity(
            projection_message_id="1b56a352-af40-4db3-adc2-0a77994e039e",
            model_call_id=MODEL_CALL,
        ),
    )


def _with_outcome(item: CanonicalItemRecord, outcome: str) -> CanonicalItemRecord:
    payload = {**item.payload, "tool_outcome": outcome, "execution_confirmed": outcome != "unknown"}
    return replace(item, payload=payload, content_hash=content_hash(item.payload_kind, payload))


@pytest.mark.parametrize("outcome", ["success", "failure", "unknown"])
def test_unique_tool_result_kept_without_replacement(outcome: str):
    """checkpoint call 已提交、结果未入 channel 时保留真实 live terminal。"""
    live = _with_outcome(_live_tool_result(), outcome)
    items = (
        _stream_reasoning(),
        _stream_tool_call(),
        live,
        _confirmed_reasoning(),
        _confirmed_tool_call(),
    )
    assert live.item_id not in superseded_tool_group_item_ids(items)
    assert live.item_id not in superseded_item_ids(items)
    assistant, result = project_canonical_items(items, preserve_order=True)
    assert [call["id"] for call in assistant.tool_calls] == [result.tool_call_id] == [TOOL_CALL_ID]
    assert result.content == RESULT_CONTENT
    assert result.status == ("success" if outcome == "success" else "error")
    assert result.response_metadata["tool_outcome"] == outcome


@pytest.mark.parametrize("outcome", ["success", "failure", "unknown"])
def test_live_result_filtered_only_with_replacement_carrier(outcome: str):
    """存在带投影身份的替代 carrier 时照常过滤 live shadow。"""
    items = (
        _stream_reasoning(),
        _stream_tool_call(),
        _with_outcome(_live_tool_result(), outcome),
        _confirmed_reasoning(),
        _confirmed_tool_call(),
        _with_outcome(_request_tool_result(), outcome),
    )
    superseded = superseded_item_ids(items)
    live = _live_tool_result()
    carrier = _request_tool_result()
    # stream assistant 组与 live result 被 shadow，替代 carrier 保留。
    assert live.item_id in superseded
    assert carrier.item_id not in superseded
    messages = project_canonical_items(
        tuple(sorted(items, key=lambda item: item.item_sequence)),
        preserve_order=True,
    )
    assert any(type(message).__name__ == "ToolMessage" for message in messages)


@pytest.mark.parametrize("outcome", ["success", "failure", "unknown"])
@pytest.mark.parametrize("late_result_first", [False, True])
def test_late_result_filtered_after_stream_declaration_leaves_selection(
    outcome: str, late_result_first: bool,
):
    """已选 checkpoint 工具组后晚到 stream 结果，不恢复已退出选集的声明。"""
    live = _with_outcome(_live_tool_result(7), outcome)
    confirmed = (_confirmed_reasoning(), _confirmed_tool_call(),
                 _with_outcome(_request_tool_result(), outcome))
    items = (live, *confirmed) if late_result_first else (*confirmed, live)
    assert superseded_item_ids(items) == {live.item_id}
    assistant, result = project_canonical_items(items, preserve_order=True)
    assert isinstance(assistant, AIMessage) and isinstance(result, ToolMessage)
    assert [call["id"] for call in assistant.tool_calls] == [result.tool_call_id] == [TOOL_CALL_ID]
    assert result.id == "1b56a352-af40-4db3-adc2-0a77994e039e"
    assert result.content == RESULT_CONTENT
    assert result.response_metadata["tool_outcome"] == outcome


@pytest.mark.parametrize("missing", ["declaration", "result", "ordered_result", "turn", "model_call"])
def test_late_result_requires_complete_selected_checkpoint_group(missing: str):
    """没有完整同归属 checkpoint 工具组时，不能吞掉唯一真实结果。"""
    call, result, live = _confirmed_tool_call(), _request_tool_result(), _live_tool_result(7)
    if missing == "turn":
        result = replace(result, turn_id="other-turn")
    elif missing == "model_call":
        assert result.projection_identity is not None
        result = replace(result, projection_identity=replace(result.projection_identity, model_call_id="other-model-call"))
    confirmed = {"declaration": (result,), "result": (call,),
                 "ordered_result": (result, call)}.get(missing, (call, result))
    assert live.item_id not in superseded_item_ids((*confirmed, live))


@pytest.fixture
def parallel_checkpoint_carriers():
    first = _confirmed_tool_call()
    second_id = "parallel-tool-call"
    payload = {"tool_calls": [{**first.payload["tool_calls"][0], "id": second_id}]}
    checkpoint_first = replace(first, item_id=f"{first.item_id}-call-0",
        projection_group=ProjectionGroup(1, 3, "list"),
        projection_identity=ItemProjectionIdentity(model_call_id=MODEL_CALL))
    checkpoint = replace(first, item_sequence=6, payload=payload,
        projection_group=ProjectionGroup(2, 3, "list"), content_hash=content_hash(first.payload_kind, payload))
    stream = _stream_tool_call()
    second_payload = {**stream.payload, "tool_call_id": f"{MODEL_CALL}:tool-call:{second_id}",
                      "tool_invocation_id": f"tool-invocation:{MODEL_CALL}:{second_id}"}
    second = replace(stream, item_sequence=3, item_id="parallel-stream-call",
                     payload=second_payload, content_hash=content_hash(stream.payload_kind, second_payload))
    result = _request_tool_result(7)
    result_payload = {**result.payload, "tool_call_id": second_id, "result_id": "parallel-result"}
    second_result = replace(result, item_sequence=8, item_id="parallel-result", payload=result_payload,
                            content_hash=content_hash(result.payload_kind, result_payload),
                            message_group_id="parallel-result", projection_identity=ItemProjectionIdentity(
                                projection_message_id="parallel-result", model_call_id=MODEL_CALL,
                            ))
    reasoning = replace(_confirmed_reasoning(), projection_group=ProjectionGroup(0, 3, "list"))
    return stream, second, (reasoning, checkpoint_first, checkpoint, result, second_result)


@pytest.mark.parametrize("remaining", [0, 1])
def test_closed_checkpoint_replaces_remaining_parallel_stream_call(parallel_checkpoint_carriers, remaining: int):
    """选集先移除一个 stream 调用后，完整闭合组仍替代剩余重复声明。"""
    *stream, confirmed = parallel_checkpoint_carriers
    items = (stream[remaining], *confirmed)
    assert superseded_item_ids(items) == {stream[remaining].item_id}
    assistant, first, second = project_canonical_items(items, preserve_order=True)
    assert [message.type for message in (assistant, first, second)] == ["ai", "tool", "tool"]
    assert [call["id"] for call in assistant.tool_calls] == [first.tool_call_id, second.tool_call_id]


@pytest.mark.parametrize("boundary", ["missing_result", "foreign_turn", "foreign_model_call", "extra_call"])
def test_parallel_stream_subset_requires_closed_matching_checkpoint(parallel_checkpoint_carriers, boundary: str):
    """子集匹配不能吞掉缺结果、不同归属或未被完整声明覆盖的调用。"""
    stream, _second, confirmed = parallel_checkpoint_carriers
    if boundary == "missing_result":
        confirmed = confirmed[:-1]
    elif boundary == "foreign_turn":
        stream = replace(stream, turn_id="another-turn")
    elif boundary == "foreign_model_call":
        stream = replace(stream, projection_identity=replace(stream.projection_identity, model_call_id="another-call"))
    else:
        payload = {**stream.payload, "tool_call_id": f"{MODEL_CALL}:tool-call:unknown-call"}
        stream = replace(stream, payload=payload, content_hash=content_hash(stream.payload_kind, payload))
    assert stream.item_id not in superseded_item_ids((stream, *confirmed))


def test_other_turn_result_cannot_replace_original_terminal():
    """相同 model-call 的错误跨 Turn carrier 不得遮蔽原始真实结果。"""
    live = _with_outcome(_live_tool_result(), "unknown")
    foreign = replace(_request_tool_result(), turn_id="other-turn")
    items = (_stream_tool_call(), _confirmed_tool_call(), live, foreign)
    assert live.item_id not in superseded_item_ids(items)


def test_no_checkpoint_group_keeps_live_result():
    """确认 carrier 未进入 view（正常形态）→ 不触发过滤。"""
    items = (_stream_reasoning(), _stream_tool_call(), _live_tool_result())
    assert superseded_item_ids(items) == set()
    messages = project_canonical_items(items, preserve_order=True)
    assert any(type(message).__name__ == "ToolMessage" for message in messages)


@pytest.fixture
def protected_reasoning_carrier():
    block = {
        "type": "reasoning_items",
        "reasoning_items": [{
            "type": "reasoning", "id": "rs-vendor",
            "summary": [{"index": 0, "type": "summary_text", "text": ""}],
            "content": [{"type": "reasoning_text", "text": "用户要求委派子代理。"}],
            "encrypted_content": "encrypted-reasoning-fixture",
            "provider_extension": {"trace_group": "vendor-group"},
        }],
    }
    item = _item(
        4, "item-resp-vendor-content-0", SemanticKind.REASONING, PayloadKind.EXTENSION,
        {
            "extension_schema": "backyard.checkpoint.reasoning-carrier",
            "extension_version": "1", "encoding": "json", "wire_type": "reasoning_items",
            "schema_version": "1", "value": block,
            "protection": {"visibility": "protected"},
        },
        wire_role="assistant", message_group_id=f"message-lc_run--{MODEL_CALL}",
        projection_identity=ItemProjectionIdentity(model_call_id=MODEL_CALL),
        projection_group=ProjectionGroup(0, 2, "list"),
    )
    return block, item


def test_protected_reasoning_replays_with_one_emitting_call_and_result(
    protected_reasoning_carrier,
):
    block, reasoning = protected_reasoning_carrier
    items = (
        _stream_reasoning(), _stream_tool_call(), _live_tool_result(),
        reasoning, _confirmed_tool_call(), _request_tool_result(),
    )
    losses: list[str] = []
    messages = project_canonical_items(items, capability_losses=losses, preserve_order=True)
    assert losses == []
    assert len(messages) == 2
    assistant, result = messages
    assert assistant.content == [block]
    assert [call["id"] for call in assistant.tool_calls] == [TOOL_CALL_ID]
    assert result.tool_call_id == TOOL_CALL_ID
    assert result.content == RESULT_CONTENT
    assert assistant.response_metadata["model_call_id"] == result.response_metadata["model_call_id"] == MODEL_CALL
    identity = _confirmed_tool_call().projection_identity
    assert identity is not None
    assert assistant.id == identity.projection_message_id


@pytest.mark.parametrize("content_kind", ["reasoning", "text", "calls_only"])
def test_split_tool_message_uses_its_declared_anchor_identity(content_kind):
    anchor = _confirmed_tool_call()
    companion = _confirmed_reasoning()
    if content_kind == "text":
        companion = replace(companion, semantic_kind=SemanticKind.ASSISTANT_OUTPUT,
                            projection_identity=ItemProjectionIdentity(model_call_id=MODEL_CALL))
    elif content_kind == "calls_only":
        payload = {"tool_calls": [{"id": "first-parallel-call", "name": "task", "args": {}}]}
        companion = replace(anchor, item_id="first-parallel-item", item_sequence=4,
                            projection_group=ProjectionGroup(0, 2, "list"),
                            projection_identity=ItemProjectionIdentity(model_call_id=MODEL_CALL),
                            payload=payload, content_hash=content_hash(anchor.payload_kind, payload))
    messages = project_canonical_items((companion, anchor), preserve_order=True)
    assert len(messages) == 1
    message, = messages
    identity = anchor.projection_identity
    assert identity is not None
    assert isinstance(message, AIMessage)
    assert message.id == identity.projection_message_id
    assert message.response_metadata["model_call_id"] == MODEL_CALL
    assert [call["id"] for call in message.tool_calls] == (
        ["first-parallel-call", TOOL_CALL_ID] if content_kind == "calls_only" else [TOOL_CALL_ID]
    )


def test_unanchored_live_tool_message_keeps_its_original_identity():
    reasoning = _stream_reasoning()
    message, = project_canonical_items((reasoning, _stream_tool_call()), preserve_order=True)
    assert message.id == reasoning.item_id


def test_split_final_message_uses_text_anchor_identity(protected_reasoning_carrier):
    _block, reasoning = protected_reasoning_carrier
    anchor = replace(
        _confirmed_tool_call(), semantic_kind=SemanticKind.ASSISTANT_OUTPUT,
        payload_kind=PayloadKind.TEXT, payload="最终回答",
        content_hash=content_hash(PayloadKind.TEXT, "最终回答"),
    )
    message, = project_canonical_items((reasoning, anchor), preserve_order=True)
    identity = anchor.projection_identity
    assert identity is not None
    assert message.id == identity.projection_message_id


@pytest.mark.parametrize("field,value", [
    ("extension_schema", "unknown.reasoning-carrier"),
    ("extension_version", "unsupported-version"),
])
def test_unknown_reasoning_extension_stays_unsupported(
    protected_reasoning_carrier, field, value,
):
    _block, reasoning = protected_reasoning_carrier
    body = reasoning.to_dict()
    body["payload"][field] = value
    body["content_hash"] = content_hash(body["payload_kind"], body["payload"])
    unknown = CanonicalItemRecord.from_dict(body)
    losses: list[str] = []
    messages = project_canonical_items((unknown,), capability_losses=losses)
    assert messages == []
    assert losses == [f"{unknown.item_id}:reasoning/extension"]


@pytest.fixture
def revised_tool_group():
    old = _confirmed_tool_call(5)
    assert old.projection_identity.projection_message_id is not None
    revised = replace(
        old, item_id="revised-anchor", item_sequence=8, message_group_id="revised-group",
        provenance_relations=(ItemProvenanceRelation(
            relation="replaces", target_kind="canonical_item", target_id=old.item_id,
            target_session_id="source-session", target_thread_id="source-thread",
            target_turn_id=TURN, target_model_call_id=MODEL_CALL,
        ),),
    )
    return old, revised


def test_canonical_message_revision_precedes_checkpoint_carrier_dedup(revised_tool_group):
    old, revised = revised_tool_group
    assert superseded_item_ids((old, revised)) == {old.item_id}
    assert superseded_item_ids((old,)) == set()
    assert superseded_item_ids((revised,)) == set()


def test_canonical_revision_replaces_whole_message_group(revised_tool_group):
    old, revised = revised_tool_group
    reasoning = replace(_confirmed_reasoning(4), message_group_id=old.message_group_id)
    assert superseded_item_ids((reasoning, old, revised)) == {reasoning.item_id, old.item_id}


def test_canonical_revision_chain_preserves_only_selected_head(revised_tool_group):
    old, revised = revised_tool_group
    newest = replace(revised, item_id="newest-anchor", item_sequence=10, message_group_id="newest-group",
        provenance_relations=(replace(revised.provenance_relations[0], target_id=revised.item_id),))
    assert superseded_item_ids((old, revised, newest)) == {old.item_id, revised.item_id}
    with pytest.raises(ValueError, match="分叉"):
        superseded_item_ids((old, revised, replace(newest, provenance_relations=revised.provenance_relations)))
    with pytest.raises(ValueError, match="身份/顺序"):
        superseded_item_ids((old, replace(revised, item_sequence=old.item_sequence)))
    with pytest.raises(ValueError, match="身份/顺序"):
        superseded_item_ids((old, replace(revised, projection_identity=replace(revised.projection_identity, projection_message_id="another"))))
