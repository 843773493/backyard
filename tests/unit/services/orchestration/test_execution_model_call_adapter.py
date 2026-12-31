"""执行终态只引用 Saver 已提交的 final item，不生成第二份正文。"""

from __future__ import annotations

import asyncio
from threading import Event
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage

from app.core.execution_admission_context import (
    execution_admission_scope,
    require_current_execution_admission,
)
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.dispatch_ref import SealedContextDispatchRef
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)
from app.services.infrastructure.rollout_context.checkpoint.write_queue import (
    ExecutionWrites,
)
from app.services.orchestration.execution.model_call import ExecutionModelCallAdapter


@pytest.fixture(autouse=True)
def admission_context(request: pytest.FixtureRequest):
    origin = getattr(request, "param", "turn")
    admission = ExecutionAdmission(
        session_id="session_1",
        thread_id="thread_1",
        execution_id="execution_1",
        job_id="job_1",
        admission_idempotency_key="admission_1",
        execution_origin=origin,
        turn_id="turn_1" if origin == "turn" else None,
    )
    owner = MutationIntentOwner(session_id="session_1", thread_id="thread_1")
    with (
        session_thread_owner_scope(owner, langgraph_thread_id="thread_1"),
        execution_admission_scope(admission, langgraph_thread_id="thread_1"),
    ):
        yield admission


@pytest.fixture
def saver() -> MagicMock:
    port = MagicMock(
        spec=[
            "converge_execution", "append_items",
            "register_model_call", "consume_pending_sealed_dispatch",
            "update_model_call_outcome",
            "read_canonical_items",
        ]
    )
    port.consume_pending_sealed_dispatch.return_value = {
        "assembly_id": "assembly_1", "execution_id": "execution_1",
    }
    default_prepared = port.consume_pending_sealed_dispatch.return_value

    def consume_prepared(session_id, thread_id, *, execution_id, model_call_id, checkpoint_ns):
        prepared = port.consume_pending_sealed_dispatch.return_value
        if prepared is not default_prepared:
            return prepared
        admission = require_current_execution_admission(langgraph_thread_id=thread_id)
        return {**prepared, "dispatch_ref": MagicMock(
            spec=SealedContextDispatchRef, session_id=session_id, thread_id=thread_id,
            execution_id=execution_id, turn_id=admission.turn_id,
            assembly_id=prepared["assembly_id"], callback_model_call_id=model_call_id,
        )}

    port.consume_pending_sealed_dispatch.side_effect = consume_prepared

    return port


@pytest.fixture
def adapter(saver: MagicMock) -> ExecutionModelCallAdapter:
    return ExecutionModelCallAdapter(
        checkpointer=saver,
        session_id="session_1",
        thread_id="thread_1",
        job_id="job_1",
        checkpoint_ns="agent",
    )


@pytest.mark.asyncio
async def test_final_message_converges_atomically_before_checkpoint(
    adapter: ExecutionModelCallAdapter, saver: MagicMock
) -> None:
    adapter.converge_final_message(AIMessage(id="msg_final", content="最终回答"))
    final_item = saver.converge_execution.call_args.kwargs["items"][0]
    assert final_item.item_id == "item-msg_final"
    assert final_item.semantic_kind == "assistant_output"
    assert final_item.status == "completed"
    assert final_item.turn_id == "turn_1"
    assert final_item.turn_scope == "turn_member"
    assert final_item.producer_ref["invocation_id"] == "execution_1"
    saver.converge_execution.assert_called_once_with(
        "session_1",
        turn_id="turn_1",
        thread_id="thread_1",
        execution_id="execution_1",
        outcome="completed",
        turn_status="completed",
        items=(final_item,),
        final_item_id="item-msg_final",
        assembly_id=None,
        checkpoint_ns="agent",
    )
    await adapter.converge_final_checkpoint("msg_final")
    saver.converge_execution.assert_called_once()


@pytest.mark.asyncio
async def test_final_checkpoint_requires_pre_persist_atomic_convergence(
    adapter: ExecutionModelCallAdapter,
    saver: MagicMock,
) -> None:
    with pytest.raises(RuntimeError, match="checkpoint 写入前与 execution 原子收敛"):
        await adapter.converge_final_checkpoint("msg_final")

    saver.converge_execution.assert_not_called()
    saver.append_items.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("admission_context", ["turn", "internal"], indirect=True)
@pytest.mark.parametrize("content", [
    [{"type": "text", "text": "第一段"},
     {"type": "image_url", "image_url": {"url": "https://example.invalid/image.png"}},
     {"type": "text", "text": "第二段"},
     {"type": "thinking", "thinking": "末尾思考", "signature": "signed"}],
    [{"type": "image_url", "image_url": {"url": "https://example.invalid/image.png"}}],
])
async def test_final_group_keeps_all_items_and_points_to_last_output(
    adapter: ExecutionModelCallAdapter, saver: MagicMock, admission_context, content,
) -> None:
    message = AIMessage(id="msg_mixed_final", content=content,
                        response_metadata={"phase": "final_answer", "model_call_id": "model_final"})
    adapter.converge_final_message(message)
    await adapter.converge_final_checkpoint(message.id)
    saver.converge_execution.assert_called_once()
    kwargs = saver.converge_execution.call_args.kwargs
    items = kwargs["items"]
    assert len(items) == len(content)
    assert [item.semantic_kind for item in items] == [
        "reasoning" if block["type"] == "thinking" else "assistant_output" for block in content
    ]
    expected_final = items[-2] if content[-1]["type"] == "thinking" else items[-1]
    assert kwargs["final_item_id"] == (expected_final.item_id if admission_context.turn_id else None)
    assert kwargs["outcome"] == "completed"
    assert all(item.turn_id == admission_context.turn_id for item in items)
    codec = LangChainMessageCodec()
    restored = codec.from_dict(codec.project_message(items))
    assert restored.content == content
    assert restored.id == message.id
    assert restored.response_metadata["phase"] == "final_answer"


@pytest.mark.asyncio
async def test_empty_output_only_converges_control_state(
    adapter: ExecutionModelCallAdapter, saver: MagicMock
) -> None:
    await adapter.converge_final_checkpoint(None)

    saver.append_items.assert_not_called()
    saver.converge_execution.assert_called_once_with(
        "session_1",
        turn_id="turn_1",
        thread_id="thread_1",
        execution_id="execution_1",
        outcome="completed_empty",
        turn_status="completed_empty",
        final_item_id=None,
        checkpoint_ns="agent",
    )


@pytest.mark.parametrize("name", [
    "register_model_call", "consume_pending_sealed_dispatch",
    "update_model_call_outcome", "converge_execution",
])
@pytest.mark.parametrize("missing", [True, False])
def test_missing_owner_port_fails_before_dispatch(
    saver: MagicMock, name: str, missing: bool,
) -> None:
    if missing:
        delattr(saver, name)
    else:
        setattr(saver, name, "不可调用的端口")
    with pytest.raises(TypeError, match=f"缺少可调用端口: {name}"):
        ExecutionModelCallAdapter(
            checkpointer=saver,
            session_id="session_1",
            thread_id="thread_1",
            job_id="job_1",
            checkpoint_ns="",
        )
    assert saver.mock_calls == []


@pytest.mark.asyncio
async def test_registration_observer_does_not_drain_later_calls(
    adapter: ExecutionModelCallAdapter, saver: MagicMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = ExecutionWrites(saver, "session_1", "thread_1")
    monkeypatch.setattr("app.services.orchestration.execution.model_call.current_execution_writes", lambda: queue)
    release_first, release_second = Event(), Event()

    def register(*args, model_call_id, **kwargs):
        assert (release_first if model_call_id == "first" else release_second).wait(5)
        return model_call_id == "second"

    saver.register_model_call.side_effect = register
    try:
        async with asyncio.timeout(3):
            await adapter.register("first", 1, "provider")
            await adapter.register("second", 2, "provider")
            first = asyncio.create_task(adapter.wait_registration("first"))
            await asyncio.sleep(0)
            assert not first.done()
            release_first.set()
            assert await first is False
            assert not release_second.is_set()
            release_second.set()
            assert await adapter.wait_registration("second") is True
            # 只复用最近的明确空回执。落后订阅者仍由原投影读取。
            assert await adapter.wait_registration("first") is True
    finally:
        release_first.set()
        release_second.set()
        await queue.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("admission_context", ["turn", "internal"], indirect=True)
async def test_registration_only_binds_prepared_assembly(
    adapter: ExecutionModelCallAdapter, saver: MagicMock,
) -> None:
    await adapter.register("model_1", 1, "provider_1")
    saver.register_model_call.assert_called_once_with(
        "session_1", thread_id="thread_1", execution_id="execution_1", model_call_id="model_1", attempt=1,
        provider="provider_1", previous_model_call_id=None, assembly_id="assembly_1",
        dispatch_state="dispatched", checkpoint_ns="agent",
    )
    saver.consume_pending_sealed_dispatch.assert_called_once_with(
        "session_1",
        "thread_1",
        execution_id="execution_1",
        model_call_id="model_1",
        checkpoint_ns="agent",
    )
    saver.append_items.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("admission_context", ["turn", "internal"], indirect=True)
@pytest.mark.parametrize("prepared", [
    None, {}, {"assembly_id": "assembly_1"},
    {"assembly_id": "", "execution_id": "execution_1"},
    {"assembly_id": "assembly_1", "execution_id": " "},
    {"assembly_id": 1, "execution_id": "execution_1"},
])
async def test_unsealed_dispatch_cannot_be_rebuilt(
    adapter: ExecutionModelCallAdapter, saver: MagicMock, prepared: object,
) -> None:
    saver.consume_pending_sealed_dispatch.return_value = prepared
    with pytest.raises(RuntimeError, match="prepared context|assembly_id/execution_id"):
        await adapter.register("model_1", 1, "provider_1")
    saver.register_model_call.assert_not_called()
    saver.append_items.assert_not_called()
    saver.converge_execution.assert_not_called()


@pytest.mark.asyncio
async def test_prepared_handle_requires_object(
    adapter: ExecutionModelCallAdapter, saver: MagicMock,
) -> None:
    saver.consume_pending_sealed_dispatch.return_value = []
    with pytest.raises(TypeError, match="handle 必须是 object"):
        await adapter.register("model_1", 1, "provider_1")
    saver.register_model_call.assert_not_called()


@pytest.mark.asyncio
async def test_failed_registration_does_not_advance_retry_lineage(
    adapter: ExecutionModelCallAdapter, saver: MagicMock,
) -> None:
    saver.register_model_call.side_effect = [None, RuntimeError("提交失败"), None]
    await adapter.register("model_1", 1, "provider_1")
    with pytest.raises(RuntimeError, match="提交失败"):
        await adapter.register("model_2", 2, "provider_1")
    await adapter.register("model_3", 3, "provider_1")
    assert [
        call.kwargs["previous_model_call_id"]
        for call in saver.register_model_call.call_args_list
    ] == [None, "model_1", "model_1"]


@pytest.mark.asyncio
async def test_failed_provider_attempt_reuses_sealed_binding_for_fallback(
    adapter: ExecutionModelCallAdapter, saver: MagicMock,
) -> None:
    await adapter.register("model_1", 1, "provider_primary")
    await adapter.update_outcome("model_1", "failed")
    saver.consume_pending_sealed_dispatch.return_value = None

    await adapter.register("model_2", 2, "provider_fallback")

    second_registration = saver.register_model_call.call_args_list[1]
    assert second_registration.kwargs == {
        "execution_id": "execution_1",
        "thread_id": "thread_1",
        "model_call_id": "model_2",
        "attempt": 2,
        "provider": "provider_fallback",
        "previous_model_call_id": "model_1",
        "assembly_id": "assembly_1",
        "dispatch_state": "dispatched",
        "checkpoint_ns": "agent",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["completed", "completed_empty", "cancelled", "interrupted", "unknown"])
async def test_non_failed_outcome_cannot_reuse_previous_dispatch_binding(
    adapter: ExecutionModelCallAdapter, saver: MagicMock, outcome: str,
) -> None:
    await adapter.register("model_1", 1, "provider_primary")
    await adapter.update_outcome("model_1", outcome)
    saver.consume_pending_sealed_dispatch.return_value = None

    with pytest.raises(RuntimeError, match="prepared context"):
        await adapter.register("model_2", 2, "provider_fallback")

    assert saver.register_model_call.call_count == 1


@pytest.mark.asyncio
async def test_failed_outcome_for_stale_call_cannot_open_retry_binding(
    adapter: ExecutionModelCallAdapter, saver: MagicMock,
) -> None:
    await adapter.register("model_1", 1, "provider_primary")
    await adapter.update_outcome("another_model_call", "failed")
    saver.consume_pending_sealed_dispatch.return_value = None

    with pytest.raises(RuntimeError, match="prepared context"):
        await adapter.register("model_2", 2, "provider_fallback")

    assert saver.register_model_call.call_count == 1


@pytest.mark.asyncio
async def test_failed_outcome_commit_must_succeed_before_retry_binding_opens(
    adapter: ExecutionModelCallAdapter, saver: MagicMock,
) -> None:
    await adapter.register("model_1", 1, "provider_primary")
    saver.update_model_call_outcome.side_effect = RuntimeError("终态提交失败")

    with pytest.raises(RuntimeError, match="终态提交失败"):
        await adapter.update_outcome("model_1", "failed")

    saver.update_model_call_outcome.side_effect = None
    saver.consume_pending_sealed_dispatch.return_value = None
    with pytest.raises(RuntimeError, match="prepared context"):
        await adapter.register("model_2", 2, "provider_fallback")


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome, dispatch_state", [
    ("completed", "completed"), ("completed_empty", "completed"),
    ("failed", "failed"), ("cancelled", "failed"), ("unknown", "unknown"),
])
async def test_outcome_uses_required_owner_port(
    adapter: ExecutionModelCallAdapter, saver: MagicMock, outcome: str, dispatch_state: str,
) -> None:
    await adapter.update_outcome("model_1", outcome)
    saver.update_model_call_outcome.assert_called_once_with(
        "session_1", model_call_id="model_1", outcome=outcome,
        thread_id="thread_1", dispatch_state=dispatch_state, checkpoint_ns="agent", provider_received=None,
    )


@pytest.mark.asyncio
async def test_outcome_commit_error_is_not_swallowed(
    adapter: ExecutionModelCallAdapter, saver: MagicMock,
) -> None:
    saver.update_model_call_outcome.side_effect = RuntimeError("终态提交失败")
    with pytest.raises(RuntimeError, match="终态提交失败"):
        await adapter.update_outcome("model_1", "completed")


@pytest.mark.asyncio
async def test_internal_final_item_and_terminal_convergence_remain_turnless(
    adapter: ExecutionModelCallAdapter,
    saver: MagicMock,
) -> None:
    admission = ExecutionAdmission(
        session_id="session_1",
        thread_id="thread_1",
        execution_id="execution_1",
        job_id="job_1",
        admission_idempotency_key="admission_internal_1",
        execution_origin="internal",
        turn_id=None,
    )
    with execution_admission_scope(admission, langgraph_thread_id="thread_1"):
        await adapter.register("model_1", 1, "provider_1")
        adapter.converge_final_message(
            AIMessage(id="msg_internal_final", content="内部执行结果")
        )
        await adapter.converge_final_checkpoint("msg_internal_final")

    item = saver.converge_execution.call_args.kwargs["items"][0]
    assert item.item_id == "item-msg_internal_final"
    assert item.turn_id is None
    assert item.turn_scope is None
    assert item.producer_ref["invocation_id"] == "execution_1"
    saver.converge_execution.assert_called_once_with(
        "session_1",
        turn_id=None,
        thread_id="thread_1",
        execution_id="execution_1",
        outcome="completed",
        turn_status=None,
        items=(item,),
        final_item_id=None,
        assembly_id="assembly_1",
        checkpoint_ns="agent",
    )


@pytest.mark.parametrize(
    "message_id, scope_metadata",
    [
        ("msg_final_model", {"model_call_id": "model_current"}),
        (
            "msg_final_model",
            {"message_metadata": {"model_call_id": "model_current"}},
        ),
        ("lc_run--model_current", {}),
    ],
)
def test_final_convergence_matches_checkpoint_typed_identity_and_extensions(
    adapter: ExecutionModelCallAdapter,
    saver: MagicMock,
    message_id: str,
    scope_metadata: dict[str, object],
) -> None:
    provenance = {
        "relation": "derived_from",
        "target_kind": "projection_message",
        "target_id": "msg_original",
        "target_model_call_id": "model_current",
    }
    extension = {
        "extension_version": "1",
        "protection": "public",
        "value": {"provider_fact": "必须原样保留"},
    }
    message = AIMessage(
        id=message_id,
        content=[{"type": "text", "text": "最终回答"}],
        response_metadata={
            **scope_metadata,
            "phase": "final_answer",
            "completion_reason": "upstream_completed",
            "context_revision": "context_revision_1",
            "content_part_refs": [{"id": "part_answer", "index": 0, "type": "text"}],
            "provenance_relations": [provenance],
            "token_usage": {"total_tokens": 17},
            "extensions": {"example.provider_fact": extension},
        },
    )

    adapter.converge_final_message(message)

    item = saver.converge_execution.call_args.kwargs["items"][0]
    assert item.projection_identity.model_call_id == "model_current"
    assert item.projection_identity.phase == "final_answer"
    assert item.projection_identity.completion_reason == "upstream_completed"
    assert item.projection_identity.content_part_refs[0].id == "part_answer"
    assert item.source_manifest.source_revision == "context_revision_1"
    assert [relation.to_dict() for relation in item.provenance_relations] == [provenance]
    assert item.extensions["example.provider_fact"] == extension
    assert item.extensions["backyard.checkpoint.annotations"]["value"]["token_usage"] == {
        "total_tokens": 17
    }
    assert item.producer_ref["invocation_id"] == "execution_1"
    codec = LangChainMessageCodec()
    checkpoint_items = codec.items_for_message(
        message,
        item_sequence=1,
        message_id=message_id,
        turn_id="turn_1",
        execution_id="execution_1",
        timestamp=item.created_at,
        model_call_id=codec.model_call_id(message),
    )
    assert [candidate.to_dict() for candidate in checkpoint_items] == [item.to_dict()]
    replay = codec.from_dict(codec.project_message(checkpoint_items))
    replayed_items = codec.items_for_message(
        replay,
        item_sequence=1,
        message_id=message_id,
        turn_id="turn_1",
        execution_id="execution_1",
        timestamp=item.created_at,
    )
    assert [candidate.to_dict() for candidate in replayed_items] == [item.to_dict()]


def test_conflicting_message_model_call_identity_fails_before_convergence(
    adapter: ExecutionModelCallAdapter,
    saver: MagicMock,
) -> None:
    message = AIMessage(
        id="msg_conflicting_model",
        content="最终回答",
        response_metadata={
            "model_call_id": "model_current",
            "message_metadata": {"model_call_id": "model_previous"},
        },
    )

    with pytest.raises(ValueError, match="model_call_id 身份不一致"):
        adapter.converge_final_message(message)

    saver.converge_execution.assert_not_called()
    saver.append_items.assert_not_called()


@pytest.mark.asyncio
async def test_retry_final_item_keeps_current_model_call_and_shared_execution(
    adapter: ExecutionModelCallAdapter,
    saver: MagicMock,
) -> None:
    await adapter.register("model_previous", 1, "provider_primary")
    await adapter.update_outcome("model_previous", "failed")
    saver.consume_pending_sealed_dispatch.return_value = None
    await adapter.register("model_current", 2, "provider_fallback")

    adapter.converge_final_message(
        AIMessage(
            id="msg_retry_final",
            content="重试成功",
            response_metadata={"model_call_id": "model_current"},
        )
    )
    await adapter.converge_final_checkpoint("msg_retry_final")

    item = saver.converge_execution.call_args.kwargs["items"][0]
    assert item.projection_identity.model_call_id == "model_current"
    assert item.producer_ref["invocation_id"] == "execution_1"
    assert saver.register_model_call.call_args.kwargs["previous_model_call_id"] == (
        "model_previous"
    )
    saver.converge_execution.assert_called_once()
