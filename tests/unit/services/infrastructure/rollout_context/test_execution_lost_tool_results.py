"""执行丢失的声明必须闭合协议，不能伪造工具 attempt 或覆盖已确认结果。"""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
from contextlib import nullcontext
from dataclasses import replace
from typing import cast

import pytest
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.serde.types import _DeltaSnapshot

from app.abstractions.turn_terminal_status import ToolResultCompletion
from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import execution_admission_scope
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.itemized.identity.tool_call_identity import software_tool_operation_id
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.assembly.seal_preflight import (
    canonical_tool_pairings,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceManager,
)
from app.services.mapping.itemized.canonical_langchain import project_canonical_items
from tests.unit.services.infrastructure.rollout_context.test_tool_result_carrier_reuse import (
    MODEL_CALL_ID,
    SESSION_ID,
    TURN_ID,
)
from tests.unit.services.infrastructure.rollout_context.test_tool_result_carrier_reuse import (
    carrier_saver as carrier_saver,  # noqa: PLC0414 - 同一真实 Saver 装具
)
from tests.unit.services.infrastructure.rollout_context.test_tool_result_carrier_reuse import (
    registered_carrier_model_call as registered_carrier_model_call,  # noqa: PLC0414 - tool_result_owner 依赖原模型派发
)
from tests.unit.services.infrastructure.rollout_context.test_tool_result_carrier_reuse import (
    storage as storage,  # noqa: PLC0414 - 本文件隔离会话 bundle
)
from tests.unit.services.infrastructure.rollout_context.test_tool_result_carrier_reuse import (
    tool_result_owner as tool_result_owner,  # noqa: PLC0414 - 真实 prepare/ModelCall/声明
)


@pytest.mark.parametrize("existing_outcome", [None, "success", "failure", "cancelled", "unknown"])
def test_lost_execution_pairs_declaration_and_preserves_existing_result(
    storage, carrier_saver, tool_result_owner, existing_outcome,
):
    thread, completion = tool_result_owner
    previous = None
    if existing_outcome is not None:
        previous = carrier_saver.commit_tool_result(
            session_id=SESSION_ID, thread_id=thread, job_id="carrier-job",
            completion=replace(completion, tool_outcome=existing_outcome),
        )
    assert carrier_saver.mark_job_terminal_status(
        session_id=SESSION_ID, thread_id=thread, job_id="carrier-job", status="execution_lost",
    )
    results = [item for item in storage.storage.read_items(SESSION_ID, thread) if item.semantic_kind == "tool_result"]
    if previous is not None:
        result, = results
        assert result.to_dict() == previous.to_dict()
    else:
        assert not results
        with storage.storage.read_connection(SESSION_ID, thread) as connection:
            assert connection.execute(
                "SELECT jsonl_record_count FROM storage_commits WHERE commit_kind='terminal_convergence'",
            ).fetchall() == [(0,)]
    before = storage.storage.jsonl_path(SESSION_ID, thread_id=thread).read_bytes()
    assert carrier_saver.mark_job_terminal_status(
        session_id=SESSION_ID, thread_id=thread, job_id="carrier-job", status="execution_lost",
    )
    assert storage.storage.jsonl_path(SESSION_ID, thread_id=thread).read_bytes() == before


def test_explicit_execution_loss_reuses_original_terminal_on_retry(storage, carrier_saver, tool_result_owner):
    thread, _completion = tool_result_owner
    first = carrier_saver.mark_execution_lost(
        SESSION_ID, thread_id=thread, turn_id=TURN_ID, execution_id=MODEL_CALL_ID, reason="process_exit",
    )
    before = storage.storage.jsonl_path(SESSION_ID, thread_id=thread).read_bytes()
    second = carrier_saver.mark_execution_lost(
        SESSION_ID, thread_id=thread, turn_id=TURN_ID, execution_id=MODEL_CALL_ID, reason="process_exit",
    )
    assert second["idempotent"] is True and second["commit_id"] == first["commit_id"]
    assert storage.storage.jsonl_path(SESSION_ID, thread_id=thread).read_bytes() == before


def _crash_on_loss(sessions_dir, thread, boundary):
    from tests.support.session_catalog_owner import fixture_catalog_scope

    with fixture_catalog_scope(), RolloutCheckpointSaver(sessions_dir) as saver, pytest.MonkeyPatch.context() as patch:
        storage = saver._storage.storage
        commit = storage._commit_connection

        def insert(*args, **kwargs):
            os._exit(71)

        def stop(connection):
            if not connection.execute(
                "SELECT 1 FROM executions WHERE execution_id=? AND outcome='execution_lost'", (MODEL_CALL_ID,),
            ).fetchone():
                return commit(connection)
            if boundary == "after_commit":
                commit(connection)
            os._exit(71)

        if boundary == "after_append":
            patch.setattr(storage, "_insert_canonical_item", insert)
        else:
            patch.setattr(storage, "_commit_connection", stop)
        saver.mark_execution_lost(SESSION_ID, thread_id=thread, turn_id=TURN_ID, execution_id=MODEL_CALL_ID)


@pytest.mark.parametrize("boundary", ["after_append", "before_commit", "after_commit"])
def test_execution_loss_crash_commits_reminder_and_terminal_together(storage, tool_result_owner, boundary):
    thread, _ = tool_result_owner
    path = storage.storage.jsonl_path(SESSION_ID, thread_id=thread)
    before = path.read_bytes()
    process = multiprocessing.get_context("spawn").Process(
        target=_crash_on_loss, args=(storage.storage.sessions_dir, thread, boundary),
    )
    process.start()
    process.join(45)
    if process.is_alive():
        process.kill()
        process.join()
    assert process.exitcode == 71
    assert path.read_bytes().startswith(before) and path.stat().st_size > len(before)
    with RolloutCheckpointSaver(storage.storage.sessions_dir) as cold:
        def inspect():
            with cold._storage.storage.read_connection(SESSION_ID, thread) as connection:
                return connection.execute(
                    "SELECT e.outcome,item.item_id,item.turn_scope,item.turn_id,item.commit_id,terminal.commit_id "
                    "FROM executions e LEFT JOIN item_catalog item ON item.execution_id=e.execution_id "
                    "AND item.semantic_kind='runtime_notice' LEFT JOIN storage_commits terminal "
                    "ON terminal.commit_kind='terminal_convergence' WHERE e.execution_id=?", (MODEL_CALL_ID,),
                ).fetchall()

        initial = inspect()
        if boundary != "after_commit":
            assert initial == [("unknown", None, None, None, None, None)]
        for _ in range(2):
            cold.mark_execution_lost(SESSION_ID, thread_id=thread, turn_id=TURN_ID, execution_id=MODEL_CALL_ID)
        rows = inspect()
        if boundary == "after_commit":
            assert rows == initial
        (outcome, item_id, scope, turn_id, notice, terminal), = rows
        assert (outcome, item_id, scope, turn_id) == (
            "execution_lost", f"item-checkpoint:execution_lost:{MODEL_CALL_ID}", "pending_next_turn", None,
        )
        assert notice < terminal
        assert path.read_bytes().count(item_id.encode()) == 1


def test_loss_rollback_and_retry_do_not_create_a_result(storage, carrier_saver, tool_result_owner, monkeypatch):
    thread, _completion = tool_result_owner
    original = storage.storage._commit_connection

    def fail_commit(connection):
        raise OSError("模拟终态提交失败")

    monkeypatch.setattr(storage.storage, "_commit_connection", fail_commit)
    with pytest.raises(OSError, match="模拟终态提交失败"):
        carrier_saver.mark_job_terminal_status(
            session_id=SESSION_ID, thread_id=thread, job_id="carrier-job", status="execution_lost",
        )
    monkeypatch.setattr(storage.storage, "_commit_connection", original)
    with storage.storage.read_connection(SESSION_ID, thread) as connection:
        assert connection.execute("SELECT outcome FROM executions WHERE execution_id=?", (MODEL_CALL_ID,)).fetchone() == ("unknown",)
        assert connection.execute("SELECT count(*) FROM item_catalog WHERE semantic_kind='tool_result'").fetchone() == (0,)
    assert carrier_saver.mark_job_terminal_status(
        session_id=SESSION_ID, thread_id=thread, job_id="carrier-job", status="execution_lost",
    )
    assert not [item for item in storage.storage.read_items(SESSION_ID, thread) if item.semantic_kind == "tool_result"]


def _append_declarations(storage, thread, calls):
    for index, call in enumerate(calls):
        storage.executions.append_items(SESSION_ID, thread, (CanonicalItemRecord.create(
            item_sequence=1, item_id=f"stream-{index}", semantic_kind="tool_call",
            payload_kind="tool_call", status="completed",
            producer_ref={"producer_kind": "provider", "producer_id": MODEL_CALL_ID, "invocation_id": MODEL_CALL_ID},
            payload={"name": call["name"], "args": call["args"], "tool_call_id": f"{MODEL_CALL_ID}:tool-call:{call['id']}"},
            projection_identity=ItemProjectionIdentity(model_call_id=MODEL_CALL_ID, block_id=f"stream-block-{index}", block_index=index),
            turn_id=TURN_ID, turn_scope="turn_member", message_group_id="stream-message", wire_role="assistant",
        ),), execution_id=MODEL_CALL_ID)


@pytest.mark.parametrize("all_arrived", [False, True])
def test_mixed_interruption_only_pairs_missing_members_in_responses(
    storage, carrier_saver, registered_carrier_model_call, frozen_provider_wire, frozen_provider_activation, all_arrived,
):
    thread = registered_carrier_model_call
    calls = [
        {"id": "read", "name": "read_file", "args": {"path": "input.txt"}},
        {"id": "done", "name": "glob", "args": {"pattern": "*.txt"}},
        {"id": "write", "name": "write_file", "args": {"path": "output.txt", "content": "a"}},
    ]
    _append_declarations(storage, thread, calls)

    def complete(saver, call, content):
        key = call["id"]
        return saver.commit_tool_result(
            session_id=SESSION_ID, thread_id=thread, job_id="carrier-job",
            completion=ToolResultCompletion(
                model_call_id=MODEL_CALL_ID, tool_call_id=f"{MODEL_CALL_ID}:tool-call:{key}",
                tool_invocation_id=f"tool-invocation:{MODEL_CALL_ID}:{key}", tool_attempt_id=f"{key}-attempt",
                tool_name=call["name"], content=content, tool_outcome="success",
            ),
        )

    committed = complete(carrier_saver, calls[1], "input.txt")
    carrier_saver.mark_job_terminal_status(
        session_id=SESSION_ID, thread_id=thread, job_id="carrier-job", status="execution_lost",
    )
    storage.executions.accept_turn(
        SESSION_ID, thread_id=thread, accepted_ingress_id="new-ingress",
        acceptance_idempotency_key="new-accept", job_id="new-job", admission_idempotency_key="new-admission",
        payload="仅核对，不重做", turn_id="new-turn", initial_execution_id="new-execution",
    )
    with (
        RolloutCheckpointSaver(storage.storage.sessions_dir) as cold,
        session_thread_owner_scope(MutationIntentOwner(SESSION_ID, thread), langgraph_thread_id=thread),
        execution_admission_scope(cold.execution_admission(
            SESSION_ID, thread_id=thread, execution_id="new-execution",
        ), langgraph_thread_id=thread),
    ):
        provider = frozen_provider_wire("terminal-owner", "responses")

        def prepare(key):
            return cold.prepare_context_for_provider(
                SESSION_ID, thread, turn_id="new-turn", execution_id="new-execution",
                plan_creation_idempotency_key=key, seal_idempotency_key=f"seal:{key}",
                context_source_manager=ContextSourceManager(
                    owner=ContextSourceOwnerKey(SESSION_ID, thread), control_state_port=cold,
                ),
                tool_set_supplier=lambda: ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=()),
                **provider, **frozen_provider_activation(cold, plan_creation_idempotency_key=key),
            )

        prepared = prepare("new-prepare")
        wire = prepared["native_projection"]["request"]["input"]
        (notice,) = [i for i, item in enumerate(wire) if "上一次执行异常中止" in str(item)]
        assert notice < next(i for i, item in enumerate(wire) if "仅核对，不重做" in str(item))
        replies = [item for item in wire if item.get("type") == "function_call_output"]
        assert [item["call_id"] for item in replies] == [call["id"] for call in calls]
        assert "aborted" in replies[0]["output"]
        assert replies[1]["output"] == "input.txt"
        assert "结果未知，可能已执行，先核实" in replies[2]["output"]
        assert wire.index(replies[-1]) < next(i for i, item in enumerate(wire) if "仅核对，不重做" in str(item))
        result, = [item for item in storage.storage.read_items(SESSION_ID, thread) if item.semantic_kind == "tool_result"]
        assert result.to_dict() == committed.to_dict()
        cold.register_model_call(
            SESSION_ID, thread_id=thread, execution_id="new-execution",
            model_call_id=prepared["snapshot"].model_call_id, attempt=1, provider="terminal-owner",
            assembly_id=prepared["assembly_id"], dispatch_state="dispatched",
        )
        complete(cold, calls[2], "已写入原文件")
        if all_arrived:
            complete(cold, calls[0], "原文件的正文")
        frozen = cold.get_context_assembly(SESSION_ID, thread, assembly_id=prepared["assembly_id"])
        projection = cold.project_context_plan_for_dispatch(
            SESSION_ID, thread, frozen.as_sealed_plan(), target_format="responses", wire_profile=provider["wire_profile"],
        )
        assert projection.native["request"]["input"] == wire
        following = prepare("after-real-result")["native_projection"]["request"]["input"]
        updated = [item for item in following if item.get("type") == "function_call_output"]
        assert [(item["call_id"], item["output"]) for item in updated] == [
            ("read", "原文件的正文" if all_arrived else replies[0]["output"]),
            ("done", "input.txt"), ("write", "已写入原文件"),
        ]
        assert following.index(updated[-1]) < next(i for i, item in enumerate(following) if "仅核对，不重做" in str(item))


@pytest.mark.parametrize("revocation", ["cold", "active_toolset", "active_owner"])
async def test_wait_receipt_is_frozen_only_for_authorized_requests(
    storage, carrier_saver, registered_carrier_model_call, frozen_provider_wire, frozen_provider_activation, revocation,
):
    thread = registered_carrier_model_call
    args = {"target_thread_id": thread, "job_id": "target-job"}
    _append_declarations(storage, thread, [{"id": "wait", "name": "wait_for_thread", "args": args}])
    carrier_saver.mark_job_terminal_status(
        session_id=SESSION_ID, thread_id=thread, job_id="carrier-job", status="execution_lost",
    )
    storage.executions.accept_turn(
        SESSION_ID, thread_id=thread, accepted_ingress_id="resume", acceptance_idempotency_key="resume-accept",
        job_id="resume-job", admission_idempotency_key="resume-admit", payload="继续", turn_id="resume-turn",
        initial_execution_id="resume-execution",
    )
    operation = software_tool_operation_id("wait", SESSION_ID, thread, MODEL_CALL_ID, "wait")
    result = '{"status":"completed","observed":[{"selector_id":"target-job"}]}'
    reads = []

    def read_wait(session_id, thread_id, operation_id, arguments):
        reads.append((session_id, thread_id, operation_id, arguments))
        return result if len(reads) == 1 else None

    provider = frozen_provider_wire("terminal-owner", "responses")
    with (
        RolloutCheckpointSaver(storage.storage.sessions_dir) as cold,
        session_thread_owner_scope(MutationIntentOwner(SESSION_ID, thread), langgraph_thread_id=thread),
        execution_admission_scope(cold.execution_admission(
            SESSION_ID, thread_id=thread, execution_id="resume-execution",
        ), langgraph_thread_id=thread),
    ):
        cold.read_wait_result = read_wait

        def prepare(key, tools):
            return cold.prepare_context_for_provider(
                SESSION_ID, thread, turn_id="resume-turn", execution_id="resume-execution",
                plan_creation_idempotency_key=key, seal_idempotency_key=f"seal:{key}",
                context_source_manager=ContextSourceManager(
                    owner=ContextSourceOwnerKey(SESSION_ID, thread), control_state_port=cold,
                ),
                tool_set_supplier=lambda: ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=tools),
                **provider, **frozen_provider_activation(cold, plan_creation_idempotency_key=key),
            )

        tools = ({"type": "function", "function": {
            "name": "wait_for_thread", "parameters": {"type": "object"},
        }},)
        async with cold.execution_connections(SESSION_ID, thread) if revocation != "cold" else nullcontext():
            first = await asyncio.to_thread(prepare, "authorized", tools)
            wire = first["native_projection"]["request"]["input"]
            reply, = [entry for entry in wire if entry.get("type") == "function_call_output"]
            assert reply["call_id"] == "wait"
            assert json.loads(reply["output"]) == {"status": "success", "result": json.loads(result)}
            await asyncio.to_thread(
                cold.register_model_call, SESSION_ID, thread_id=thread, execution_id="resume-execution",
                model_call_id=first["snapshot"].model_call_id, attempt=1, provider="terminal-owner",
                assembly_id=first["assembly_id"], dispatch_state="dispatched",
            )
            second = await asyncio.to_thread(prepare, "revoked", tools if revocation == "active_owner" else ())
        revoked = second["native_projection"]["request"]["input"]
        fallback, = [entry for entry in revoked if entry.get("type") == "function_call_output"]
        assert fallback["call_id"] == "wait" and "结果未知" in fallback["output"]
        assert result not in str(revoked)
        assert reads == [(SESSION_ID, thread, operation, args)] * (2 if revocation == "active_owner" else 1)
        assert not any(item.semantic_kind == "tool_result" for item in storage.storage.read_items(SESSION_ID, thread))
    with RolloutCheckpointSaver(storage.storage.sessions_dir) as reopened:
        frozen = reopened.get_context_assembly(SESSION_ID, thread, assembly_id=first["assembly_id"])
        projection = reopened.project_context_plan_for_dispatch(
            SESSION_ID, thread, frozen.as_sealed_plan(), target_format="responses", wire_profile=provider["wire_profile"],
        )
        assert projection.native["request"]["input"] == wire


async def test_active_toolset_change_keeps_history_gap_without_tool_receipts(
    storage, carrier_saver, registered_carrier_model_call,
    frozen_provider_prepare, frozen_provider_wire, frozen_provider_activation,
):
    session, thread = SESSION_ID, registered_carrier_model_call
    _append_declarations(storage, thread, [{"id": "read", "name": "read_file", "args": {}}])
    carrier_saver.mark_job_terminal_status(
        session_id=session, thread_id=thread, job_id="carrier-job", status="execution_lost",
    )
    # 仅损坏已结束的声明，选集中只有缺口提示，没有任何工具回执。
    path = storage.storage.jsonl_path(session, thread_id=thread)
    lines = path.read_bytes().splitlines(keepends=True)
    declaration, = [i for i, line in enumerate(lines) if b"stream-0" in line]
    lines[declaration] = b"!" + lines[declaration][1:]
    path.write_bytes(b"".join(lines))
    carrier_saver.accept_turn(
        session, thread_id=thread, accepted_ingress_id="next", acceptance_idempotency_key="next-accept",
        job_id="next-job", admission_idempotency_key="next-admit", payload="继续", turn_id="next-turn",
        initial_execution_id="next-execution",
    )
    with (
        session_thread_owner_scope(MutationIntentOwner(session, thread), langgraph_thread_id=thread),
        execution_admission_scope(carrier_saver.execution_admission(
            session, thread_id=thread, execution_id="next-execution",
        ), langgraph_thread_id=thread),
    ):
        async with carrier_saver.execution_connections(session, thread):
            first = await asyncio.to_thread(frozen_provider_prepare, carrier_saver, key="first")
            tools = ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=({"name": "read_file"},))
            second = await asyncio.to_thread(
                carrier_saver.prepare_context_for_provider,
                session, thread, turn_id="next-turn", execution_id="next-execution",
                plan_creation_idempotency_key="next", seal_idempotency_key="seal:next",
                context_source_manager=ContextSourceManager(
                    owner=ContextSourceOwnerKey(session, thread), control_state_port=carrier_saver,
                ),
                tool_set_supplier=lambda: tools, **frozen_provider_wire("history-fixture", "chat_completions"),
                **frozen_provider_activation(carrier_saver, plan_creation_idempotency_key="next"),
            )
    for snapshot in (first, second["snapshot"]):
        assert not any(entry.is_tool_receipt for entry in snapshot.contributions)
        assert any(entry.source_kind == "history_gap" for entry in snapshot.contributions)
    assert "部分历史记录无法读取" in str(second["messages"])
    assert str(second["messages"]).count("上一次执行异常中止") == 1


@pytest.mark.parametrize("call_count,stream", [(1, False), (2, False), (2, True), (3, True)])
def test_cold_followup_removes_entire_unfinished_checkpoint_tool_group(
    storage, carrier_saver, registered_carrier_model_call, call_count, stream,
):
    """冷恢复后不向私有图交付旧工具，原声明仍可在请求中逐项配对。"""
    thread = storage.storage.main_thread_id(SESSION_ID)
    root, = storage.storage.read_items(SESSION_ID, thread)
    codec = storage.storage._codec()
    user = codec.from_dict(codec.project_message((root,)))
    calls = [{"id": f"pending-{index}", "name": "task", "args": {}} for index in range(call_count)]
    if stream:
        _append_declarations(storage, thread, calls)
    owner = MutationIntentOwner(SESSION_ID, thread)
    config = cast(RunnableConfig, build_checkpoint_config(thread))
    checkpoint = empty_checkpoint()
    checkpoint.update(id="pending-checkpoint", channel_values={"messages": [user, AIMessage(
        content="", id="pending-message", tool_calls=calls, response_metadata={"model_call_id": MODEL_CALL_ID},
    )]}, channel_versions={"messages": "1"}, updated_channels=["messages"])
    with (
        session_thread_owner_scope(owner, langgraph_thread_id=thread),
        execution_admission_scope(carrier_saver.execution_admission(
            SESSION_ID, thread_id=thread, execution_id=MODEL_CALL_ID,
        ), langgraph_thread_id=thread),
    ):
        fixed = carrier_saver.put(config, checkpoint, {"source": "loop"}, {"messages": "1"})
        frozen = carrier_saver.get_tuple(fixed).checkpoint
    assert carrier_saver.mark_job_terminal_status(
        session_id=SESSION_ID, thread_id=thread, job_id="carrier-job", status="execution_lost",
    )
    storage.executions.accept_turn(
        SESSION_ID, thread_id=thread, accepted_ingress_id="followup-ingress",
        acceptance_idempotency_key="followup-accept", job_id="followup-job",
        admission_idempotency_key="followup-admission", payload="硬重启后继续",
        turn_id="followup-turn", initial_execution_id="followup-execution",
    )
    with (
        RolloutCheckpointSaver(storage.storage.sessions_dir) as cold,
        session_thread_owner_scope(owner, langgraph_thread_id=thread),
        execution_admission_scope(cold.execution_admission(
            SESSION_ID, thread_id=thread, execution_id="followup-execution",
        ), langgraph_thread_id=thread),
    ):
        latest = cold.get_tuple(config)
        assert latest is not None
        messages = latest.checkpoint["channel_values"]["messages"]
        assert [message.type for message in messages] == ["human", "human"]
        cold.ensure_request_items(
            SESSION_ID, thread, turn_id="followup-turn", execution_id="followup-execution", messages=messages,
        )
        successor = latest.checkpoint.copy()
        successor.update(
            id="followup-checkpoint", channel_values={"messages": _DeltaSnapshot(messages)},
            channel_versions={"messages": "2"}, updated_channels=["messages"],
        )
        cold.put(latest.config, successor, {"source": "loop"}, {"messages": "2"})
        with cold._context_reader.open_snapshot(SESSION_ID, thread) as snapshot:
            selected = cold._storage.checkpoints.committed_context_items(
                snapshot, predecessor=cold._storage.assemblies.latest_context_assembly(snapshot),
            )
            declarations = [item.item_id for item in selected if item.semantic_kind == "tool_call"]
            if stream:
                assert declarations == [f"stream-{index}" for index in range(call_count)]
            else:
                assert len(declarations) == call_count
            receipts = cold._storage.checkpoints.validate_selected_tool_boundary(
                snapshot, item_ids=tuple(item.item_id for item in selected), history_gaps=set(),
            )
            assert list(receipts) == declarations
            assert {receipt["outcome"] for receipt in receipts.values()} == {"interrupted"}
            pairs = canonical_tool_pairings(
                {("canonical_item", item.item_id, thread): item for item in selected},
                tool_receipts={key: f"history-tool-receipt:{key}" for key in receipts},
            )
            assert len(pairs) == call_count
            projected = project_canonical_items(selected, preserve_order=True)
            assert [message.type for message in projected] == ["human", "ai", "human"]
            assert isinstance(projected[1], AIMessage)
            assert [call["id"] for call in projected[1].tool_calls] == [call["id"] for call in calls]
        historical = cold.get_tuple(fixed)
        assert historical is not None and historical.checkpoint == frozen
