"""2.3-B4 append 分支生产接线：saver.append_items 经 typed intent 的 focused 测试。"""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path

import pytest

from app.abstractions.turn_terminal_status import ToolResultCompletion
from app.core.execution_admission_context import (
    execution_admission_scope,
    require_current_execution_admission,
)
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.enums import CanonicalItemStatus, TurnScope
from app.domain.itemized.identity.item_projection import (
    ItemProjectionIdentity,
    ToolResultEvidence,
)
from app.domain.itemized.mutation_intents import (
    AppendCanonicalItemIntent,
    MutationIntentOwner,
)
from app.domain.itemized.records import CanonicalItemRecord
from app.prompting import internal_message_factory
from app.services.infrastructure.rollout_context.checkpoint.mutation.mutation_intents import (
    MutationIntentConsumptionRejected,
    MutationIntentDuplicateConsumption,
    MutationIntentOwnerMismatch,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.execution.item_commits import (
    TranscriptCommit,
    freeze_tool_result,
)

SESSION_ID = "ses_019be3a6514379e7a28a7ad83396e698"


@pytest.fixture
def saver(tmp_path: Path, session_bundle_factory) -> Iterator[RolloutCheckpointSaver]:
    session_bundle_factory(tmp_path, SESSION_ID)
    with RolloutCheckpointSaver(sessions_dir=tmp_path) as owner:
        thread = owner._storage.storage.main_thread_id(SESSION_ID)
        accepted = owner.accept_turn(
            SESSION_ID, thread_id=thread, accepted_ingress_id="append-ingress",
            acceptance_idempotency_key="append-accept", job_id="append-job",
            admission_idempotency_key="append-admission", payload="追加合同",
            turn_id="turn-1", root_item_id="item-ingress-1",
        )
        admission = owner.execution_admission(
            SESSION_ID, thread_id=thread, execution_id=accepted["initial_execution_id"],
        )
        with (
            session_thread_owner_scope(MutationIntentOwner(SESSION_ID, thread), langgraph_thread_id=thread),
            execution_admission_scope(admission, langgraph_thread_id=thread),
        ):
            yield owner


def _tool_call_item(item_id: str, *, name: str = "get_goal") -> CanonicalItemRecord:
    return CanonicalItemRecord.create(
        item_sequence=1,
        item_id=item_id,
        semantic_kind="tool_call",
        wire_role="assistant",
        payload_kind="tool_call",
        status=CanonicalItemStatus.COMPLETED,
        producer_ref={"producer_kind": "provider", "producer_id": "model-call-1"},
        payload={
            "tool_call_id": "model-call-1:tool-call:call-1",
            "name": name,
            "args": {"path": "goal.json"},
        },
        turn_id="turn-1",
        turn_scope=TurnScope.TURN_MEMBER,
    )


def _tool_result_item(item_id: str) -> CanonicalItemRecord:
    return CanonicalItemRecord.create(
        item_sequence=2,
        item_id=item_id,
        semantic_kind="tool_result",
        wire_role="tool",
        payload_kind="tool_result",
        status=CanonicalItemStatus.COMPLETED,
        producer_ref={"producer_kind": "tool", "producer_id": "tool-exec-1"},
        payload={
            "tool_call_id": "model-call-1:tool-call:call-1",
            "result_id": "result-1",
            "name": "get_goal",
            "content": "{}",
            "tool_outcome": "success"
        , "execution_confirmed": True},
        extensions={},
        turn_id="turn-1",
        turn_scope=TurnScope.TURN_MEMBER,
    )


def test_append_commit_does_not_wait_for_request_assembly(saver: RolloutCheckpointSaver) -> None:
    thread = saver._storage.storage.main_thread_id(SESSION_ID)
    items = _tool_call_item("item-call-1"), _tool_result_item("item-result-1")
    with ThreadPoolExecutor(max_workers=1) as pool, saver._lock:
        write = pool.submit(copy_context().run, saver.append_items, SESSION_ID, items, thread_id=thread)
        assert len(write.result(timeout=5)) == 1
    with pytest.raises(MutationIntentDuplicateConsumption):
        saver.append_items(SESSION_ID, items, thread_id=thread)


def test_append_items_consumes_intents_and_commits_batch(
    saver: RolloutCheckpointSaver,
) -> None:
    call = _tool_call_item("item-call-1")
    result = _tool_result_item("item-result-1")
    commit_ids = saver.append_items(SESSION_ID, (call, result), thread_id=saver._storage.storage.main_thread_id(SESSION_ID))
    # 整批落在同一个 item-bearing commit，保持 storage 批提交语义。
    assert len(commit_ids) == 1
    assert isinstance(commit_ids[0], int)
    stored = saver.read_canonical_items(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID))
    assert [item.item_id for item in stored] == ["item-ingress-1", "item-call-1", "item-result-1"]


@pytest.mark.parametrize("status", [CanonicalItemStatus.PARTIAL, CanonicalItemStatus.FAILED])
def test_replaced_output_handoff_requires_unique_readable_identity(saver: RolloutCheckpointSaver, status) -> None:
    thread = saver._storage.storage.main_thread_id(SESSION_ID)

    def output(key, state):
        return CanonicalItemRecord.create(
            item_sequence=1, item_id=key, semantic_kind="assistant_output", wire_role="assistant",
            payload_kind="text", status=state, payload="已被替换的可见内容",
            producer_ref={"producer_kind": "provider", "producer_id": "model-call-1"},
            projection_identity=ItemProjectionIdentity(model_call_id="model-call-1"),
            turn_id="turn-1", turn_scope=TurnScope.TURN_MEMBER,
        )

    replaced = output("replaced", status)
    blocks = [("model-call-1", "block-a", 0, "text")]
    candidates = TranscriptCommit.anchor_candidates((replaced,), blocks)
    assert candidates["replaced"][1]["block_id"] == "block-a"
    assert not TranscriptCommit.anchor_candidates((replaced,), [*blocks, ("model-call-1", "block-b", 1, "text")])
    assert not TranscriptCommit.anchor_candidates((replaced, output("another", status)), blocks)
    # 正常完成的独立输出仍可能成为最终回答，不能提前转交。
    assert not TranscriptCommit.anchor_candidates((output("final", CanonicalItemStatus.COMPLETED),), blocks)
    transcript = TranscriptCommit()
    saver.append_items(SESSION_ID, (replaced,), thread_id=thread, context_selected=False, transcript=transcript)
    committed = saver.transcript_item_anchors(SESSION_ID, thread, candidates, checkpoint_ns="", transcript=transcript)
    assert committed["block.items_committed"]["items"] == [candidates["replaced"][1]]


def test_pre_start_refusal_handoff_keeps_the_result_identity_without_timing(saver: RolloutCheckpointSaver) -> None:
    thread = saver._storage.storage.main_thread_id(SESSION_ID)
    admission = require_current_execution_admission()
    completion = ToolResultCompletion("model-call-1", "model-call-1:tool-call:call-1", "invocation", "refusal",
                                      "get_goal", "拒绝执行", "failure")
    result = freeze_tool_result(admission, completion, "get_goal")
    assert result.tool_execution is None
    candidates = TranscriptCommit.anchor_candidates((result,))
    assert candidates[result.item_id][1]["tool_attempt_id"] == "refusal"
    saver.append_items(SESSION_ID, (_tool_call_item("declared"), result), thread_id=thread)
    pending = {"models": ["model-call-1"], "execution_id": admission.execution_id, "turn_id": "turn-1", "blocks": []}
    recovered = saver.transcript_item_anchors(SESSION_ID, thread, {}, checkpoint_ns="", pending=pending)
    assert candidates[result.item_id][1] in recovered["tool.items_committed"]["items"]


def test_request_carrier_cannot_replace_the_original_tool_result_anchor() -> None:
    original = _tool_result_item("result")
    raw = _tool_result_item("carrier").to_dict()
    raw["projection_identity"] = {"model_call_id": "model-call-1", "projection_message_id": "request-copy"}
    carrier = CanonicalItemRecord.from_dict(raw)
    expected = TranscriptCommit.anchor_candidates((original,))
    assert list(expected) == ["result"]
    assert TranscriptCommit.anchor_candidates((original, carrier)) == expected
    assert TranscriptCommit.anchor_candidates((carrier, original)) == expected


def test_large_image_delivery_retains_only_the_tool_anchor(saver: RolloutCheckpointSaver) -> None:
    thread = saver._storage.storage.main_thread_id(SESSION_ID)
    raw = _tool_result_item("item-image").to_dict()
    raw["payload"] = {
        **raw["payload"], "name": "read_file",
        "content": [{"type": "image", "base64": "YWJj" * 262144, "mime_type": "image/png"}],
    }
    items = _tool_call_item("item-call-1", name="read_file"), CanonicalItemRecord.from_dict(raw)
    candidates = TranscriptCommit.anchor_candidates(items)
    expected = {
        "item_id": "item-image", "tool_call_id": "model-call-1:tool-call:call-1",
        "is_result": True, "carrier_type": "image",
    }
    assert candidates["item-image"] == ("tool.items_committed", expected)
    transcript = TranscriptCommit()
    with pytest.raises(RuntimeError, match="缺少原提交水位"):
        saver.transcript_item_anchors(SESSION_ID, thread, candidates, checkpoint_ns="", transcript=transcript)
    saver.append_items(SESSION_ID, items, thread_id=thread, transcript=transcript)
    anchors = saver.transcript_item_anchors(SESSION_ID, thread, candidates, checkpoint_ns="", transcript=transcript)
    assert anchors["tool.items_committed"]["items"][-1] == expected


@pytest.mark.parametrize("selected", [True, False])
def test_transcript_commit_matches_its_view_without_reopening_history(
    saver: RolloutCheckpointSaver, selected: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    thread = saver._storage.storage.main_thread_id(SESSION_ID)
    items = _tool_call_item("item-call-1"), _tool_result_item("item-result-1")
    transcript = TranscriptCommit()
    saver.append_items(SESSION_ID, items, thread_id=thread, context_selected=selected, transcript=transcript)
    assert transcript.version == saver.transcript_history_version(SESSION_ID, thread)
    candidates = TranscriptCommit.anchor_candidates(items)
    expected = saver.transcript_item_anchors(SESSION_ID, thread, candidates, checkpoint_ns="")
    # 上下文排除不改变这两项在历史中的可见性。
    assert [item["item_id"] for item in expected["tool.items_committed"]["items"]] == [
        "item-call-1", "item-result-1",
    ]
    monkeypatch.setattr(saver._context_reader, "open_snapshot", lambda *_: pytest.fail("重复打开历史"))
    assert saver.transcript_item_anchors(SESSION_ID, thread, candidates, checkpoint_ns="", transcript=transcript) == expected


async def test_failed_execution_notice_does_not_invalidate_selection(saver: RolloutCheckpointSaver) -> None:
    admission = require_current_execution_admission()
    async with saver.execution_connections(SESSION_ID, admission.thread_id):
        selection = saver.active_writes().selection
        selection.origin = ("original", 1)
        with pytest.raises(RuntimeError, match="source item identity/content 冲突"):
            saver.register_execution_source(
                admission, source_id="conflicting-source", message_id="ingress-1",
                message=internal_message_factory.build(kind="checkpoint_reminder", control="不得覆盖用户输入"),
            )
        assert saver.active_writes().selection is selection
        assert selection.origin == ("original", 1)


def test_consume_mutation_intent_rejects_owner_without_active_batch(
    saver: RolloutCheckpointSaver,
) -> None:
    before = saver.read_canonical_items(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID))
    other = MutationIntentOwner(session_id=SESSION_ID, thread_id="thr_01a100c4a1897a2d8d40b568d23fcbe6")
    intent = AppendCanonicalItemIntent(
        owner=other,
        item_id="item-x",
        item_kind="assistant_message",
        execution_id=require_current_execution_admission().execution_id,
        origin_turn_id="turn-1",
    )
    with pytest.raises(MutationIntentOwnerMismatch) as exc_info:
        saver.consume_mutation_intent(intent)
    assert exc_info.value.code == "mutation-intent-owner-mismatch"
    assert saver.read_canonical_items(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID)) == before


def test_append_items_duplicate_replay_fails_loudly(
    saver: RolloutCheckpointSaver,
) -> None:
    call = _tool_call_item("item-call-1")
    saver.append_items(SESSION_ID, (call,), thread_id=saver._storage.storage.main_thread_id(SESSION_ID))
    with pytest.raises(MutationIntentDuplicateConsumption) as exc_info:
        saver.append_items(SESSION_ID, (call,), thread_id=saver._storage.storage.main_thread_id(SESSION_ID))
    assert exc_info.value.code == "mutation-intent-duplicate"
    assert exc_info.value.idempotency_key == (
        f"append:{SESSION_ID}:{saver._storage.storage.main_thread_id(SESSION_ID)}:item-call-1"
    )
    stored = saver.read_canonical_items(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID))
    assert [item.item_id for item in stored] == ["item-ingress-1", "item-call-1"]


def _committed_state(saver: RolloutCheckpointSaver) -> tuple[bytes, tuple[str, ...]]:
    storage = saver._storage.storage
    thread = storage.main_thread_id(SESSION_ID)
    with storage.read_connection(SESSION_ID, thread) as connection:
        rows = tuple(connection.iterdump())
    return storage.jsonl_path(SESSION_ID, thread_id=thread).read_bytes(), rows


@pytest.mark.parametrize("duplicate_first", (False, True), ids=("new-before-duplicate", "duplicate-before-new"))
def test_append_batch_with_consumed_member_rejects_before_any_commit(
    saver: RolloutCheckpointSaver, duplicate_first: bool,
) -> None:
    thread = saver._storage.storage.main_thread_id(SESSION_ID)
    call, result = _tool_call_item("item-call-1"), _tool_result_item("item-result-1")
    saver.append_items(SESSION_ID, (call,), thread_id=thread)
    before = _committed_state(saver)
    batch = (call, result) if duplicate_first else (result, call)
    with pytest.raises(MutationIntentDuplicateConsumption) as error:
        saver.append_items(SESSION_ID, batch, thread_id=thread)
    assert error.value.idempotency_key == f"append:{SESSION_ID}:{thread}:item-call-1"
    assert _committed_state(saver) == before
    with RolloutCheckpointSaver(sessions_dir=saver._storage.storage.sessions_dir) as cold:
        assert [item.item_id for item in cold.read_canonical_items(SESSION_ID, thread)] == [
            "item-ingress-1", "item-call-1",
        ]
    # 拒绝不能污染消费记录；移除重复项后同一 owner 可以提交尚未消费的结果。
    assert len(saver.append_items(SESSION_ID, (result,), thread_id=thread)) == 1
    assert [item.item_id for item in saver.read_canonical_items(SESSION_ID, thread)] == [
        "item-ingress-1", "item-call-1", "item-result-1",
    ]


@pytest.mark.parametrize("conflicting_payload", (False, True), ids=("same-record", "different-record"))
def test_append_batch_repeated_identity_rejects_before_consuming_prefix(
    saver: RolloutCheckpointSaver, conflicting_payload: bool,
) -> None:
    thread = saver._storage.storage.main_thread_id(SESSION_ID)
    call, result = _tool_call_item("item-call-1"), _tool_result_item("item-result-1")
    duplicate = _tool_call_item(call.item_id, name="read") if conflicting_payload else call
    before = _committed_state(saver)
    with pytest.raises(MutationIntentDuplicateConsumption) as error:
        saver.append_items(SESSION_ID, (call, result, duplicate), thread_id=thread)
    assert error.value.idempotency_key == f"append:{SESSION_ID}:{thread}:item-call-1"
    assert _committed_state(saver) == before
    assert len(saver.append_items(SESSION_ID, (call, result), thread_id=thread)) == 1
    assert [item.item_id for item in saver.read_canonical_items(SESSION_ID, thread)] == [
        "item-ingress-1", "item-call-1", "item-result-1",
    ]


def test_append_items_port_failure_keeps_zero_half_state_and_retry(
    saver: RolloutCheckpointSaver,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = saver.read_canonical_items(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID))
    call = _tool_call_item("item-call-1")

    def _fail(*args: object, **kwargs: object) -> None:
        raise OSError("owner 事务失败")

    monkeypatch.setattr(saver._storage.executions, "append_items", _fail)
    with pytest.raises(MutationIntentConsumptionRejected) as exc_info:
        saver.append_items(SESSION_ID, (call,), thread_id=saver._storage.storage.main_thread_id(SESSION_ID))
    assert exc_info.value.code == "mutation-intent-rejected"
    assert exc_info.value.failure_outcome == "reject_atomic"
    monkeypatch.undo()
    # 失败零半状态：存储未被触碰。
    assert saver.read_canonical_items(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID)) == before
    commit_ids = saver.append_items(SESSION_ID, (call,), thread_id=saver._storage.storage.main_thread_id(SESSION_ID))
    assert len(commit_ids) == 1
    stored = saver.read_canonical_items(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID))
    assert [item.item_id for item in stored] == ["item-ingress-1", "item-call-1"]


def test_append_items_rejects_kind_outside_intent_closure(
    saver: RolloutCheckpointSaver,
) -> None:
    before = saver.read_canonical_items(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID))
    notice = CanonicalItemRecord.create(
        item_sequence=1,
        item_id="item-notice-1",
        semantic_kind="runtime_notice",
        payload_kind="text",
        status=CanonicalItemStatus.COMPLETED,
        producer_ref={"producer_kind": "runtime", "producer_id": "runtime-1"},
        payload="ambient notice",
        turn_scope=TurnScope.AMBIENT,
    )
    with pytest.raises(ValueError, match="append intent 闭合集"):
        _append_intent_for(
            MutationIntentOwner(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID)),
            notice, execution_id=require_current_execution_admission().execution_id,
        )
    with pytest.raises(RuntimeError, match="Turn attribution 与 execution admission 不一致"):
        saver.append_items(SESSION_ID, (notice,), thread_id=saver._storage.storage.main_thread_id(SESSION_ID))
    assert saver.read_canonical_items(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID)) == before


def test_append_items_supports_shadow_tool_call_single_call_list(
    saver: RolloutCheckpointSaver,
) -> None:
    shadow = CanonicalItemRecord.create(
        item_sequence=1,
        item_id="item-shadow-call-1",
        semantic_kind="tool_call",
        wire_role="assistant",
        payload_kind="tool_call",
        status=CanonicalItemStatus.COMPLETED,
        producer_ref={"producer_kind": "provider", "producer_id": "lc_run-1"},
        payload={"tool_calls": [{"id": "call-1", "name": "get_goal", "args": {}}]},
        turn_id="turn-1",
        turn_scope=TurnScope.TURN_MEMBER,
    )
    commit_ids = saver.append_items(SESSION_ID, (shadow,), thread_id=saver._storage.storage.main_thread_id(SESSION_ID))
    assert len(commit_ids) == 1
    stored = saver.read_canonical_items(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID))
    assert [item.item_id for item in stored] == ["item-ingress-1", "item-shadow-call-1"]


@pytest.mark.parametrize("payload_kind", ["tool_call", "structured_content"])
@pytest.mark.parametrize("calls", [[], None, {}, [
    {"id": "call-1", "name": "get_goal", "args": {}},
    {"id": "call-2", "name": "get_goal", "args": {}},
]])
def test_canonical_rejects_non_single_tool_call_before_append(
    saver: RolloutCheckpointSaver,
    payload_kind: str,
    calls: object,
) -> None:
    before = saver.read_canonical_items(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID))
    with pytest.raises(ValueError, match="tool_calls 必须恰含一次调用"):
        CanonicalItemRecord.create(
            item_sequence=1,
            item_id="item-multi-call-1",
            semantic_kind="tool_call",
            wire_role="assistant",
            payload_kind=payload_kind,
            status=CanonicalItemStatus.COMPLETED,
            producer_ref={"producer_kind": "provider", "producer_id": "model-call-1"},
            # 即使混入合法 singular 字段，也不能借它绕过非法数组。
            payload={"tool_calls": calls, "tool_call_id": "call-1", "name": "get_goal", "args": {}},
            turn_id="turn-1",
            turn_scope=TurnScope.TURN_MEMBER,
        )
    assert saver.read_canonical_items(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID)) == before


def test_append_items_rejects_item_without_origin_turn(
    saver: RolloutCheckpointSaver,
) -> None:
    before = saver.read_canonical_items(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID))
    output = CanonicalItemRecord.create(
        item_sequence=1,
        item_id="item-ambient-1",
        semantic_kind="assistant_output",
        wire_role="assistant",
        payload_kind="text",
        status=CanonicalItemStatus.COMPLETED,
        producer_ref={"producer_kind": "provider", "producer_id": "model-call-1"},
        payload="ambient 输出",
    )
    with pytest.raises(RuntimeError, match="Turn attribution 与 execution admission 不一致"):
        saver.append_items(SESSION_ID, (output,), thread_id=saver._storage.storage.main_thread_id(SESSION_ID))
    assert saver.read_canonical_items(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID)) == before


def test_append_items_supports_text_tool_result_identity_from_metadata(
    saver: RolloutCheckpointSaver,
) -> None:
    result = CanonicalItemRecord.create(
        item_sequence=1,
        item_id="item-text-result-1",
        semantic_kind="tool_result",
        wire_role="tool",
        payload_kind="text",
        status=CanonicalItemStatus.COMPLETED,
        producer_ref={"producer_kind": "tool", "producer_id": "tool-exec-1"},
        payload="{}",
        tool_result_evidence=ToolResultEvidence(tool_call_id="model-call-1:tool-call:call-1", result_id="result-1", execution_confirmed=True),
        turn_id="turn-1",
        turn_scope=TurnScope.TURN_MEMBER,
    )
    commit_ids = saver.append_items(SESSION_ID, (result,), thread_id=saver._storage.storage.main_thread_id(SESSION_ID))
    assert len(commit_ids) == 1
    stored = saver.read_canonical_items(SESSION_ID, saver._storage.storage.main_thread_id(SESSION_ID))
    assert [item.item_id for item in stored] == ["item-ingress-1", "item-text-result-1"]

from app.services.infrastructure.rollout_context.checkpoint.mutation.saver_mutation_intents import (
    _append_intent_for,
)
