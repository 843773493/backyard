"""区分冷读的冻结历史与后继请求有资格继承的内部通知。"""

from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.base import empty_checkpoint

from app.services.business.message_service import MessageService
from tests.integration.backend.sessions.rollout_context.test_admission_prefix_continuity import (
    admission_case as admission_case,  # noqa: PLC0414 - 工作区按当前正式测试文件隔离
)


def test_internal_notice_is_read_once_for_each_admission_or_cursor(admission_case):
    case = admission_case
    admission, intent = case.internal("one-read")
    storage = case.saver._storage.storage
    with (
        patch.object(storage._maintenance_owner, "open_read_snapshot", wraps=storage._maintenance_owner.open_read_snapshot) as snapshots,
        patch.object(storage, "_read_canonical_item_from_catalog", wraps=storage._read_canonical_item_from_catalog) as bodies,
        patch.object(storage, "read_items", wraps=storage.read_items) as batches,
    ):
        accepted, notice = case.saver.accepted_internal_message(
            case.session, thread_id=case.thread, job_id=admission.job_id, message_id=intent.message_id, intent=intent,
        )
        assert accepted == admission and notice.id == intent.message_id
        assert (snapshots.call_count, bodies.call_count + batches.call_count) == (1, 1)
        with storage.open_read_snapshot(case.session, case.thread) as snapshot:
            cursor = case.saver._storage.executions.execution_admission_cursor(admission, connection=snapshot.connection)
            assert cursor.admission == admission
        assert (snapshots.call_count, bodies.call_count + batches.call_count) == (2, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("received", [False, None, True], ids=["unsent", "unknown", "received"])
async def test_cold_history_preserves_notice_but_only_confirmed_prefix_is_inherited(admission_case, received):
    case = admission_case
    internal, intent = case.internal("cold-history")
    prepared = case.prepare(internal, "cold-history-internal")
    case.saver.update_model_call_outcome(
        case.session, thread_id=case.thread, model_call_id=prepared.model_call_id,
        outcome="failed" if received is False else "unknown",
        dispatch_state="failed" if received is False else "dispatched",
        provider_received=received,
    )
    notice = case.saver.accepted_internal_message(
        case.session, thread_id=case.thread, job_id="job-cold-history",
        message_id=intent.message_id, intent=intent,
    )[1]
    response = AIMessage(content="已完成的内部回复", id="cold-internal-response",
                         response_metadata={"model_call_id": prepared.model_call_id})
    checkpoint = empty_checkpoint()
    checkpoint["id"] = "checkpoint-cold-internal-history"
    checkpoint["channel_values"] = {"messages": [notice, response]}
    checkpoint["channel_versions"] = {"messages": checkpoint["id"]}
    with case.scope(internal):
        case.saver.put(
            {"configurable": {"thread_id": case.thread, "checkpoint_ns": ""}},
            checkpoint, {"source": "loop", "step": 1}, checkpoint["channel_versions"],
        )
    case.restart()
    service = MessageService(main_thread_resolver=lambda _: case.thread, checkpointer=case.saver)
    path = case.saver._storage.storage.jsonl_path(case.session, thread_id=case.thread)
    before = path.read_bytes()
    state = await service.get_agent_context_state(case.session, case.thread)
    assert state["checkpoint_id"] == checkpoint["id"]
    assert state["raw_message_count"] == 2
    assert [record["content"] for record in state["records"]] == [notice.content, response.content]
    assert path.read_bytes() == before
    assert case.rows() == []

    accepted, user = case.user("cold-history-user")
    frozen = case.metadata(accepted)
    with case.scope(user):
        executing = await service.get_agent_context_state(case.session, case.thread)
    expected = [notice.content] if received else []
    assert [record["content"] for record in executing["records"]] == [*expected, "真正的用户输入"]
    assert case.rows() == []
    assert case.metadata(accepted) == frozen
    after_acceptance = path.read_bytes()
    case.restart()
    cold = MessageService(main_thread_resolver=lambda _: case.thread, checkpointer=case.saver)
    reread = await cold.get_agent_context_state(case.session, case.thread)
    assert [record["content"] for record in reread["records"]][:2] == [notice.content, response.content]
    assert reread["records"][-1]["content"] == "真正的用户输入"
    assert path.read_bytes() == after_acceptance
    assert case.metadata(accepted) == frozen
    assert case.rows() == []
    next_request = case.prepare(user, "cold-history-next-request")
    selected = [entry.ref.ref_id for entry in next_request.selection if entry.included]
    assert selected.count(intent.notice_item_id) == int(received is True)
    assert selected.count(accepted["root_input_item_id"]) == 1
