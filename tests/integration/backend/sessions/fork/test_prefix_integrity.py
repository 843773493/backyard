"""真实工具历史及冻结副本损坏不能触发前缀回退。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import traceback
from contextlib import closing
from dataclasses import asdict
from functools import partial
from threading import Event

import httpx
import pytest

from app.agents import agent_factory
from app.agents.model_call_execution import ModelCallExecution
from app.agents.providers.chat_history_projection import finalize_chat_messages
from app.agents.tools.testing import LARGE_TEST_OUTPUT, LARGE_TEST_TARGET_VALUE
from app.core.identifier import create_prefixed_id
from app.domain.itemized.identity.tool_call_identity import provider_tool_call_id
from app.services.infrastructure.rollout_context.assembly.content_store import (
    _manifest_end,
)
from app.services.infrastructure.rollout_context.checkpoint.boundary.tool_protocol_boundary import (
    ToolProtocolBoundaryConflict,
)
from app.services.infrastructure.rollout_context.fork.prefix_artifact import (
    capture_prefix_artifact,
)
from app.services.infrastructure.rollout_context.fork.source_capture import (
    capture_directory,
    read_captured_snapshot,
)
from app.services.infrastructure.rollout_context.operations.history_schedule import (
    history_schedule_path,
)
from app.services.mapping.itemized.carrier_dedup import normalized_tool_call_ids
from tests.integration.backend.sessions.fork.test_task_context import (
    _completed_parent,
    _first_response_item,
    _send_thread,
)
from tests.integration.backend.sessions.fork.test_task_context import (
    deadlines as deadlines,  # noqa: PLC0414 - 保留正式60秒fork监督器
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    RuntimeSourceCase,
    _job,
    _send,
    _tool_reply,
    _wait_until,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    source_case as source_case,  # noqa: PLC0414 - 复用真实服务及model_stream
)
from tests.support.api_helpers import create_session
from tests.support.fork_deadline import ForkDeadlineRegistry
from tests.support.goal_control import goal_control_payload
from tests.support.session_navigation.http_operations import submit_navigation_operation

_GATEWAY_TOOLS = {"managed_gateway": True, "terminal": True, "browser": True}
_HEAD_MEMBERS_SQL = (
    "SELECT member.item_id,branch.head_view_id FROM checkpoint_namespace_state namespace JOIN branches branch "
    "ON branch.branch_id=namespace.active_branch_id JOIN context_view_items member ON member.view_id=branch.head_view_id "
    "WHERE namespace.checkpoint_ns='' AND member.visible=1 AND member.context_selected=1 "
    "ORDER BY member.context_ordinal"
)


async def _committed_tool_snapshot(
    client: httpx.AsyncClient, session: str, thread: str, turn: str, operation: str, *, is_result: bool,
) -> dict:
    """按原调用的真实提交定位等待，首次观察时早期事件可能已越过短重播窗口。"""
    url = f"/api/v1/sessions/{session}/turns/{turn}/message-stream/snapshot"
    anchor = "result_anchor" if is_result else "arguments_anchor"
    async with asyncio.timeout(15):
        while True:
            snapshot = (await client.get(url, params={"thread_id": thread})).raise_for_status().json()["data"]
            assert (snapshot["session_id"], snapshot["thread_id"], snapshot["turn_id"]) == (session, thread, turn)
            if any(call["tool_call_id"] == operation and call.get(anchor) for call in snapshot["tool_calls"]):
                return snapshot
            await asyncio.sleep(0.05)


def _wire_tool_exchange(
    request: dict[str, object],
) -> tuple[list[dict], list[str], list[tuple[int, str, str]]]:
    if "input" in request:
        entries = request["input"]
        calls = [entry["call_id"] for entry in entries if entry.get("type") == "function_call"]
        replies = [(position, entry["call_id"], entry["output"])
                   for position, entry in enumerate(entries) if entry.get("type") == "function_call_output"]
    else:
        entries = request["messages"]
        calls = [call["id"] for entry in entries for call in entry.get("tool_calls", ())]
        replies = [(position, entry["tool_call_id"], entry["content"])
                   for position, entry in enumerate(entries) if entry["role"] == "tool"]
    return entries, calls, replies


async def _fork_exact_tool(
    case: RuntimeSourceCase, deadlines: ForkDeadlineRegistry, session: str, thread: str,
    view_id: str, item_id: str, key: str, *, independent_copy: bool = False,
) -> str:
    quick = await case.client.get(f"/api/v1/sessions/{session}/fork-source-point", params={
        "thread_id": thread, "source_view_id": view_id, "item_id": item_id, "quick": True,
    })
    assert quick.status_code == 200, quick.text
    point = quick.json()["data"]
    assert point["anchor_item_id"] == item_id
    deadline = deadlines.for_operation(target=point["child_container_uri"], operation_key=key)
    created = await deadline.wait(case.client.post(f"/api/v1/sessions/{session}/fork-context", json={
        "idempotency_key": key, "mode": "view_prefix_fork", "source_uri": point["source_uri"],
        "target_container_uri": point["child_container_uri"], "source_view_id": view_id, "anchor_item_id": item_id,
        **({"relationship": "detached"} if independent_copy else {}),
    }), "提交精确工具 Item")
    deadline.complete()
    assert created.status_code == 200, created.text
    return created.json()["data"]["thread_id"]


@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_goal_turn_fork_keeps_task_root_without_resuming_goal(
    source_case: RuntimeSourceCase, deadlines: ForkDeadlineRegistry,
) -> None:
    case = source_case
    session = await create_session(case.client, "Goal 历史分支")
    thread = await case.container.session_service.resolve_main_thread(session)
    await case.plan(session, [
        _tool_reply("manage_task", {"kind": "goal", "action": "complete"}, "goal-history-complete"),
        {"content": "原 Goal 执行完成"},
    ])
    goal_path = f"/api/v1/sessions/{session}/goal"
    response = await case.client.put(goal_path, json=await goal_control_payload(
        case.client, session, {"objective": "完成 Goal 历史验收"},
    ))
    assert response.status_code == 200, response.text
    execution_query = "SELECT job_id, turn_id FROM executions"

    def executions() -> list[tuple]:
        index = case.container.checkpointer._storage.storage.root(session, thread_id=thread) / "index.sqlite"
        return case.sql(session, thread, execution_query) if index.is_file() else []

    await _wait_until(lambda: bool(executions()))
    (job_id, turn_id), = executions()
    await _job(case, job_id)
    (root_id,), = case.sql(session, thread, "SELECT root_input_item_id FROM turn_records WHERE turn_id=?", (turn_id,))
    (root,) = case.container.checkpointer._storage.storage.read_items(session, thread, item_ids=(root_id,))
    assert root.semantic_kind == "task_input" and root.turn_id == turn_id
    settled_goal = (await case.client.get(goal_path)).json()["data"]
    assert settled_goal["goal"]["status"] == "complete"
    provider_requests = case.requests()

    history = await case.client.post(f"/api/v1/sessions/{session}/threads/{thread}/history", json={"turn_ids": [turn_id]})
    assert history.status_code == 200, history.text
    page = history.json()["data"]
    (turn,) = page["items"]
    assert turn["turn_id"] == turn_id and not turn["user_messages"]
    point_response = await case.client.get(f"/api/v1/sessions/{session}/fork-source-point", params={
        "thread_id": thread, "turn_id": turn_id, "quick": True,
        "source_view_id": page["source_view_id"], "source_view_revision": page["source_view_revision"],
    })
    assert point_response.status_code == 200, point_response.text
    point = point_response.json()["data"]
    assert point["anchor_item_id"] == root_id
    key = "goal-history-root"
    deadline = deadlines.for_operation(target=point["child_container_uri"], operation_key=key)
    created = await deadline.wait(case.client.post(f"/api/v1/sessions/{session}/fork-context", json={
        "idempotency_key": key, "source_uri": point["source_uri"], "target_container_uri": point["child_container_uri"],
        "source_view_id": point["source_view_id"], "anchor_item_id": point["anchor_item_id"],
    }), "从 Goal Turn 的任务根创建分支")
    deadline.complete()
    assert created.status_code == 200, created.text
    child = created.json()["data"]["thread_id"]
    assert child != thread
    storage = case.container.checkpointer._storage.storage
    inherited, _ = storage.read_shared_fork_items(session, child, (root_id,))[root_id]
    assert inherited == root
    assert not storage.root(session, thread_id=child).exists()

    replay = await case.client.post(f"/api/v1/sessions/{session}/turns/{turn_id}/replay", json={
        "action": "edit_and_continue", "content": "不可替换的任务根", "acknowledge_context_only": True,
    })
    assert replay.status_code == 409, replay.text
    assert executions() == [(job_id, turn_id)]
    assert (await case.client.get(goal_path)).json()["data"] == settled_goal
    assert case.requests() == provider_requests
    assert {job.job_id for job in await case.container.job_service.list(session_id=session)} == {job_id}
    case.write_actual("goal-turn-history-fork", {
        "source": point_response.json(), "creation": created.json(), "replay": replay.json(),
    })


@pytest.mark.parametrize("source_case", [
    {**_GATEWAY_TOOLS, "fallback_protocol": "responses"},
    {**_GATEWAY_TOOLS, "model_protocol": "responses", "fallback_protocol": "chat_completions"},
],
                         ids=["chat-completions", "responses"], indirect=True)
async def test_public_prefix_continues_at_exact_tool_items(
    source_case: RuntimeSourceCase, deadlines: ForkDeadlineRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session = await create_session(case.client, "真实工具组前缀")
    first_parallel = _tool_reply("exec_command", {"cmd": "printf parallel-a"}, "prefix-parallel-a")["tool_calls"][0]
    second_parallel = _tool_reply("exec_command", {"cmd": "printf parallel-b"}, "prefix-parallel-b")["tool_calls"][0]
    await case.plan(session, [
        _tool_reply("exec_command", {"cmd": "printf prefix-protocol-result", "yield_time_ms": 1000}, "prefix-protocol-call"),
        {"content": "先并行检查两处。", "tool_calls": [first_parallel, {**second_parallel, "index": 1}]},
        {"content": "prefix-protocol-completed"},
    ])
    accepted = await _send(case, session, "执行工具后验证安全截止点")
    thread = (await _job(case, accepted["job_id"]))["thread_id"]
    items = case.container.checkpointer._storage.storage.read_items(session, thread)
    rows = case.sql(session, thread, _HEAD_MEMBERS_SQL)
    selected = [item_id for item_id, _ in rows]
    view_id = rows[0][1]
    items_by_id = {item.item_id: item for item in items}
    ordered = [items_by_id[item_id] for item_id in selected]
    # Checkpoint 结果的提交可能晚于同批另一个调用的 stream 结果。
    # 只用每个调用在此 view 中的第一个真实结果来构造未闭合切点。
    earliest_results = {}
    for item in ordered:
        if item.semantic_kind == "tool_result":
            evidence = item.tool_result_evidence
            raw_id = evidence.tool_call_id if evidence is not None else item.payload["tool_call_id"]
            earliest_results.setdefault(provider_tool_call_id(item.projection_identity, raw_id), item)
    assert next(iter(earliest_results)) == "prefix-protocol-call"
    assert set(earliest_results) == {"prefix-protocol-call", "prefix-parallel-a", "prefix-parallel-b"}
    result, first_result, last_result = earliest_results.values()
    assert "prefix-protocol-result" in result.payload["content"]
    source_path = f"/api/v1/sessions/{session}/fork-source-point"
    source = {"thread_id": thread, "source_view_id": view_id}
    (final_item_id,), = case.sql(session, thread, "SELECT final_item_id FROM turn_records WHERE turn_id=?",
                                (accepted["turn_id"],))
    source_turn_id = accepted["turn_id"]
    safe = await case.client.get(source_path, params={**source, "item_id": result.item_id})
    if safe.status_code != 200:
        case.write_actual("prefix-boundary-index", {
            "response": safe.json(),
            "carriers": case.sql(session, thread,
                "SELECT member.context_ordinal, item.item_id, item.semantic_kind, item.tool_call_id, "
                "message.message_sequence, item.projection_manifest_json "
                "FROM context_view_items member JOIN item_catalog item USING(item_id) "
                "LEFT JOIN messages message ON message.jsonl_offset=item.jsonl_offset "
                "AND message.jsonl_length=item.jsonl_length WHERE member.view_id=? "
                "AND member.visible=1 AND member.context_selected=1 ORDER BY member.context_ordinal", (view_id,)),
            "pairs": case.sql(session, thread,
                "SELECT tool_call_id,assistant_message_sequence,result_message_sequence FROM tool_calls"),
        })
    assert safe.status_code == 200, safe.text
    fork_source = case.container.checkpointer.forks.source
    storage = case.container.checkpointer._storage.storage
    snapshot_id = "fork-tool-result-cut"
    with storage.open_read_snapshot(session, thread, "") as snapshot:
        selector = {
            "source_session_id": session, "source_thread_id": thread, "mode": "view_prefix_fork",
            "source_view_id": view_id, "source_view_revision": None, "anchor_item_id": first_result.item_id,
            "anchor_mode": "inclusive", "checkpoint_ns": "", "read_connection": snapshot.connection,
        }
        with pytest.raises(ToolProtocolBoundaryConflict, match="目标前缀未包含完整"):
            fork_source._resolve_fork_source(**selector)
        selection = fork_source._resolve_fork_source(**selector, allow_tool_item_fork=True)
        exact = selection.point
        omissions = selection.missing_tool_results
        assert exact.anchor_item_id == first_result.item_id
        missing = [items_by_id[omission.call_item_id] for omission in omissions]
        assert missing and all(item.projection_identity.model_call_id for item in missing)
        assert set().union(*(normalized_tool_call_ids(item) for item in missing)) == {next(reversed(earliest_results))}
        artifact = capture_prefix_artifact(
            storage, snapshot, captured_root=case.artifacts_dir / snapshot_id, snapshot_id=snapshot_id,
            selection=selection,
        )
    # 同一个 Turn 有三个模型请求。工具处切点仍属于第二个请求。
    source_requests = case.sql(session, thread, "SELECT assembly_id FROM context_assemblies ORDER BY rowid")
    assert len(source_requests) == 3
    expected_replay = source_requests[1]
    with closing(sqlite3.connect(artifact.captured_root / "rollout/index.sqlite")) as frozen:
        assert frozen.execute(
            "SELECT assembly_id FROM context_assemblies WHERE replay_retired_at IS NULL",
        ).fetchall() == [expected_replay]
        assert frozen.execute(
            "SELECT assembly_id FROM context_assemblies WHERE replay_retired_at IS NOT NULL",
        ).fetchall() == source_requests[:1]
        # 两种载体可同时记录同一调用，冻结索引必须清除每份载体的后到结果。
        assert set(frozen.execute(
            "SELECT assistant_message_sequence,tool_call_id,fork_missing_result_item_id,"
            "result_message_sequence,status,completed_at FROM tool_calls "
            "WHERE fork_missing_result_item_id IS NOT NULL",
        )) == {
            (omission.assistant_sequence, omission.stored_call_id, omission.call_item_id, None, "pending", None)
            for omission in omissions
        }
        visible = {row[0] for row in frozen.execute(
            "SELECT item_id FROM fork_selected_items WHERE visible_ordinal IS NOT NULL",
        )}
        assert {first_result.item_id, *(omission.call_item_id for omission in omissions)} <= visible
        assert last_result.item_id not in visible
        assert frozen.execute("SELECT item_id FROM item_catalog WHERE item_id=?", (final_item_id,)).fetchone() is None
        assert frozen.execute(
            "SELECT 1 FROM context_view_items member JOIN context_views view USING(view_id) "
            "JOIN fork_selected_items selected USING(item_id) WHERE view.view_kind<>'checkpoint_messages' "
            "AND selected.visible_ordinal IS NULL AND (member.visible=1 OR member.context_selected=1)",
        ).fetchall() == []
        assert frozen.execute(
            "SELECT 1 FROM context_view_turns turn JOIN context_views view USING(view_id) "
            "WHERE view.view_kind<>'checkpoint_messages' AND turn.final_message_sequence NOT IN "
            "(SELECT message_sequence FROM fork_visible_messages)",
        ).fetchall() == []
        assert frozen.execute(
            "SELECT call.tool_call_id FROM tool_calls call LEFT JOIN messages result "
            "ON result.message_sequence=call.result_message_sequence "
            "WHERE call.result_message_sequence IS NOT NULL AND result.message_sequence IS NULL",
        ).fetchall() == []
        assert frozen.execute("PRAGMA foreign_key_check").fetchall() == []
    assert case.sql(
        session, thread, "SELECT 1 FROM tool_calls WHERE fork_missing_result_item_id IS NOT NULL",
    ) == []
    upper_bound = {"upper_bound_item_id": first_result.item_id, "quick": True}
    nearest = await case.client.get(source_path, params={**source, **upper_bound})
    assert nearest.status_code == 200, nearest.text
    assert nearest.json()["data"]["anchor_item_id"] == first_result.item_id
    assert (await case.client.get(source_path, params={"thread_id": thread, **upper_bound})).status_code == 400
    assert (await case.client.get(source_path, params={"source_view_id": view_id, **upper_bound})).status_code == 400
    assert (await case.client.get(source_path, params={
        **source, **upper_bound, "item_id": result.item_id,
    })).status_code == 400
    assert (await case.client.get(source_path, params={
        **source, **upper_bound, "upper_bound_item_id": "item-unavailable",
    })).status_code == 400
    first_finished_id, last_finished_id = list(earliest_results)[1:]
    first_declared_id = first_parallel["id"]
    second_declared_id = second_parallel["id"]
    parameter = next(item for item in ordered if item.semantic_kind == "tool_call"
                     and normalized_tool_call_ids(item) == {first_declared_id})
    group_tail = next(item for item in ordered if item.semantic_kind == "tool_call"
                      and item.message_group_id == parameter.message_group_id
                      and normalized_tool_call_ids(item) == {second_declared_id})
    group_preview = await case.client.get(source_path, params={
        **source, "group_item_id": [group_tail.item_id, parameter.item_id], "quick": True,
    })
    assert group_preview.status_code == 200, group_preview.text
    assert group_preview.json()["data"]["anchor_item_id"] == group_tail.item_id
    for invalid in ([parameter.item_id, parameter.item_id], [parameter.item_id, first_result.item_id],
                    [parameter.item_id, "item-unavailable"]):
        assert (await case.client.get(source_path, params={**source, "group_item_id": invalid})).status_code == 400
    for anchor, real, missing in (
        (parameter, False, {first_declared_id}),
        (group_tail, False, {first_declared_id, second_declared_id}),
        (first_result, True, {last_finished_id}),
    ):
        key = "protocol-exact-tool-group" if anchor == group_tail else f"protocol-exact-{anchor.semantic_kind}"
        child_thread = await _fork_exact_tool(case, deadlines, session, thread, view_id, anchor.item_id, key, independent_copy=True)
        copied = dict(case.sql(session, child_thread, _HEAD_MEMBERS_SQL))
        assert anchor.item_id in copied and last_result.item_id not in copied
        assert case.sql(
            session, child_thread, "SELECT assembly_id FROM context_assemblies WHERE replay_retired_at IS NULL",
        ) == [expected_replay]
        assert (first_result.item_id in copied) == real
        if real:
            history = await case.client.post(f"/api/v1/sessions/{session}/threads/{child_thread}/history", json={
                "turn_ids": [source_turn_id],
            })
            assert history.status_code == 200, history.text
            inherited, = history.json()["data"]["items"]
            assert inherited["status"] == "truncated"
            assert inherited["completed_at"] is None
            assert inherited["activity_stats"]["duration_ms"] is None
            assert not inherited["final_response"]
            # 后到回复未进入该前缀，显式指定来源 view 也不能在子 Thread 重新选择它。
            for selector in ({}, {"source_view_id": view_id}):
                outside = await case.client.get(source_path, params={
                    "thread_id": child_thread, "item_id": final_item_id, "quick": True, **selector,
                })
                assert outside.status_code == 400, outside.text
                assert "source-mismatch" in outside.json()["detail"], outside.text
            grandchild = await _fork_exact_tool(
                case, deadlines, session, child_thread, copied[anchor.item_id], anchor.item_id, "refork-tool-result",
                independent_copy=True,
            )
            assert anchor.item_id in dict(case.sql(session, grandchild, _HEAD_MEMBERS_SQL))
        result_items_sql = "SELECT item_id FROM item_catalog WHERE semantic_kind='tool_result' ORDER BY item_id"
        original_result_items = case.sql(session, child_thread, result_items_sql)
        for index in range(2):
            previous_seals = case.sql(
                session, child_thread, "SELECT assembly_id,request_hash FROM context_assemblies ORDER BY rowid",
            )
            # 从已有真实结果与缺失回执的同一冻结前缀跨协议重投影。
            fallback = 503 if real and index == 1 else None
            planned = await case.plan(
                session, [{"content": "fork-tool-continued"}], thread_id=child_thread, first_attempt_failure=fallback,
            )
            retained_requests = []
            with monkeypatch.context() as guard:
                if real and index == 0:
                    freeze = case.container.checkpointer.freeze_context_for_provider

                    def observe_retained_projection(*args, prepare=freeze, target=child_thread,
                                                    requests=retained_requests, **kwargs):
                        prepared = prepare(*args, **kwargs)
                        if args[:2] == (session, target) and prepared.project_retained_input is not None:
                            requests.append(prepared.project_retained_input().wire_request)
                        return prepared

                    guard.setattr(case.container.checkpointer, "freeze_context_for_provider", observe_retained_projection)
                accepted = await _send_thread(case, session, child_thread, f"继续检查 {index}")
                await _job(case, accepted["job_id"])
            if real and index == 0:
                retained, = retained_requests
                _, remaining_calls, remaining_replies = _wire_tool_exchange(retained)
                # 预算预览移除前一个闭合工具交换后，截点内的一真一缺仍完整配对。
                assert set(remaining_calls) == {first_finished_id, last_finished_id}
                assert {call: value for _, call, value in remaining_replies} == {
                    call: value for _, call, value in _wire_tool_exchange(case.request(planned[0]))[2]
                    if call != "prefix-protocol-call"
                }
                case.write_actual("tool-fork-retained-budget-projection", retained)
            if fallback is not None:
                assert len(planned) == 2
                assert ("input" in case.request(planned[0])) != ("input" in case.request(planned[1]))
                after = case.sql(
                    session, child_thread, "SELECT assembly_id,request_hash FROM context_assemblies ORDER BY rowid",
                )
                assert after[:len(previous_seals)] == previous_seals
                first, second = after[len(previous_seals):]
                assert first[0] != second[0] and first[1] is second[1] is None
            for attempt, call in enumerate(planned):
                request = case.request(call)
                entries, calls, replies = _wire_tool_exchange(request)
                user_position = max(position for position, entry in enumerate(entries) if entry.get("role") == "user")
                assert all(position < user_position for position, _, _ in replies)
                by_call = {call_id: content for _, call_id, content in replies}
                assert len(replies) == len(by_call)
                assert {call_id for call_id, value in by_call.items() if value == "分支截点尚无结果"} == missing
                if real:
                    assert "分支截点尚无结果" not in by_call[first_finished_id]
                elif anchor == parameter:
                    assert second_declared_id not in calls
                assert set(by_call) == set(calls)
                case.write_actual(f"{key}-{index}-{attempt}", request)
        # 冻结制品可以带不可见的原审计载体。真实模型交付不得新增 canonical 结果。
        assert case.sql(session, child_thread, result_items_sql) == original_result_items
        assert last_result.item_id not in dict(case.sql(session, child_thread, _HEAD_MEMBERS_SQL))


@pytest.mark.parametrize("source_case", [
    {"managed_gateway": True},
    {"managed_gateway": True, "model_protocol": "responses"},
], ids=["chat-completions", "responses"], indirect=True)
async def test_running_tool_forks_continue_before_source_settles(
    source_case: RuntimeSourceCase, deadlines: ForkDeadlineRegistry, frozen_provider_wire, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session = await create_session(case.client, "运行中工具分支")
    thread = await case.container.session_service.resolve_main_thread(session)
    first = _tool_reply("read_file", {"path": "README.md"}, "running-b")["tool_calls"][0]
    second = _tool_reply("read_file", {"path": "README.md"}, "running-c")["tool_calls"][0]
    model, followup = await case.plan(session, [
        {"content": "检查文件", "tool_calls": [first, {**second, "index": 1}]},
        {"content": "原线程已完成"},
    ])
    first_op, second_op = (f"{model}:tool-call:{call['id']}" for call in (first, second))
    saver = case.container.checkpointer
    append = saver.append_items
    writing = {op: Event() for op in (first_op, second_op)}
    release = {op: Event() for op in writing}

    def hold_result(session_id, items, **kwargs):
        # 在取写锁前拦住原写入者，避免把锁竞争当作等待指定位置。
        if (session_id, kwargs["thread_id"]) == (session, thread):
            for item in items:
                if item.semantic_kind == "tool_result":
                    writing[item.tool_call_id].set()
                    assert release[item.tool_call_id].wait(35)
        return append(session_id, items, **kwargs)

    monkeypatch.setattr(saver, "append_items", hold_result)
    before = "canonical.tool_result.before_commit"
    second_before_invoke = "agent.tool.before_invoke"
    # sink 返回时队列已经接纳，真正可分支的锚点由 tool.items_committed 发布。
    queued = "test.tool_result.accepted"
    case.control.arm(first_op, before)
    case.control.arm(second_op, second_before_invoke)
    case.control.arm(first_op, queued)
    case.control.arm(second_op, queued)
    copies = []
    try:
        accepted = await _send(case, session, "并发读两次")
        # 第二个工具在实际执行入口等待，避免它先结束并堵住串行结果消费者。
        await asyncio.to_thread(case.control.acknowledged, second_op, second_before_invoke, 35)
        await asyncio.to_thread(case.control.acknowledged, first_op, before, 35)
        snapshot = await _committed_tool_snapshot(
            case.client, session, thread, accepted["turn_id"], first_op, is_result=False,
        )
        storage = case.container.checkpointer._storage.storage
        parameter = next(item for item in storage.read_items(session, thread) if item.semantic_kind == "tool_call"
                         and normalized_tool_call_ids(item) == {first["id"]})
        arguments = {call["tool_call_id"]: call["arguments_anchor"] for call in snapshot["tool_calls"]}
        assert all("result_anchor" not in call for call in snapshot["tool_calls"])
        argument = arguments[first_op]
        assert argument["item_id"] == parameter.item_id
        # 一次提交已越过第一项，分支仍须精确停在第一项，不能带入同批第二项。
        assert case.sql(session, thread,
            "SELECT item_id FROM item_catalog WHERE semantic_kind='tool_call' AND commit_id="
            "(SELECT commit_id FROM item_catalog WHERE item_id=?) ORDER BY item_sequence", (parameter.item_id,),
        ) == [(parameter.item_id,), (arguments[second_op]["item_id"],)]
        parameter_branch = await _fork_exact_tool(
            case, deadlines, session, thread, argument["view_id"], argument["item_id"], "running-tool-parameter",
        )
        call, = await case.plan(session, [{"content": "参数分支已回复"}], thread_id=parameter_branch)
        branch_job = await _send_thread(case, session, parameter_branch, "继续")
        await _job(case, branch_job["job_id"])
        request = case.request(call)
        _, calls, replies = _wire_tool_exchange(request)
        assert calls == [first["id"]]
        assert [(call_id, output) for _, call_id, output in replies] == [(first["id"], "分支截点尚无结果")]
        case.write_actual("running-tool-parameter", request)

        case.control.release(first_op, before)
        await asyncio.to_thread(case.control.acknowledged, first_op, queued, 20)
        case.control.release(first_op, queued)
        case.control.release(second_op, second_before_invoke)
        await asyncio.to_thread(case.control.acknowledged, second_op, queued, 20)
        assert await asyncio.to_thread(writing[first_op].wait, 5)
        pending = (await case.client.get(
            f"/api/v1/sessions/{session}/turns/{accepted['turn_id']}/message-stream/snapshot",
            params={"thread_id": thread},
        )).raise_for_status().json()["data"]["tool_calls"]
        assert {call["tool_call_id"] for call in pending} == {first_op, second_op}
        assert all("result_anchor" not in call for call in pending)
        assert not case.sql(session, thread, "SELECT 1 FROM item_catalog WHERE semantic_kind='tool_result'")
        release[first_op].set()
        assert await asyncio.to_thread(writing[second_op].wait, 5)
        snapshot = await _committed_tool_snapshot(
            case.client, session, thread, accepted["turn_id"], first_op, is_result=True,
        )
        members = dict(case.sql(session, thread, _HEAD_MEMBERS_SQL))
        result = next(item for item in storage.read_items(session, thread)
                      if item.semantic_kind == "tool_result" and item.item_id in members)
        first_call, second_call = (next(call for call in snapshot["tool_calls"] if call["tool_call_id"] == key)
                                   for key in (first_op, second_op))
        assert "result_anchor" not in second_call
        result_anchor = first_call["result_anchor"]
        assert result_anchor["item_id"] == result.item_id
        result_branch = await _fork_exact_tool(
            case, deadlines, session, thread, result_anchor["view_id"], result_anchor["item_id"], "running-tool-result",
        )
        release[second_op].set()
        result_root = storage.root(session, thread_id=result_branch)
        assert not result_root.exists()
        preview = await case.client.get(f"/api/v1/sessions/{session}/fork-source-point", params={
            "thread_id": result_branch, "item_id": result.item_id, "quick": True,
        })
        assert preview.status_code == 200, preview.text
        point = preview.json()["data"]
        key = "copy-cold-inherited-tool-result"
        deadline = deadlines.for_operation(target=point["main_container_uri"], operation_key=key)
        response = await deadline.wait(case.client.post(f"/api/v1/sessions/{session}/fork-context", json={
            "idempotency_key": key, "source_uri": point["source_uri"],
            "target_container_uri": point["main_container_uri"], "creation_kind": "new_session_main",
            "mode": "view_prefix_fork", "relationship": "detached", "source_view_id": point["source_view_id"],
            "source_view_revision": point["source_view_revision"], "anchor_item_id": point["anchor_item_id"],
        }), "冷分支的继承工具结果独立复制")
        deadline.complete()
        assert response.status_code == 200, response.text
        assert not result_root.exists()
        copy = response.json()["data"]
        copies.append(("view_prefix_fork", copy["session"]["session_id"], copy["thread_id"]))
        result_call, = await case.plan(session, [{"content": "结果分支已回复"}], thread_id=result_branch)
        branch_job = await _send_thread(case, session, result_branch, "继续")
        await _job(case, branch_job["job_id"])
        request = case.request(result_call)
        entries, calls, replies = _wire_tool_exchange(request)
        assert calls == [first["id"], second["id"]]
        assert [call_id for _, call_id, _ in replies] == calls
        assert replies[0][2] != "分支截点尚无结果"
        assert replies[1][2] == "分支截点尚无结果"
        user_position = max(position for position, entry in enumerate(entries) if entry.get("role") == "user")
        assert all(position < user_position for position, _, _ in replies)
        assert not any(event["operation_id"] == followup for event in case.control.events)
        case.write_actual("running-tool-result", request)
    finally:
        for gate in release.values():
            gate.set()
        case.control.release(first_op, before)
        case.control.release(first_op, queued)
        case.control.release(second_op, queued)
        case.control.release(second_op, second_before_invoke)
    await _job(case, accepted["job_id"])
    source_members = dict(case.sql(session, thread, _HEAD_MEMBERS_SQL))
    later_results = {item.item_id for item in storage.read_items(session, thread)
                     if item.semantic_kind == "tool_result" and item.item_id in source_members} - {result.item_id}
    assert later_results
    for child in (parameter_branch, result_branch):
        assert later_results.isdisjoint(dict(case.sql(session, child, _HEAD_MEMBERS_SQL)))

    (assembly_id,), = case.sql(
        session, result_branch,
        """SELECT assembly_id FROM context_assemblies
        WHERE turn_id = ? AND status IN ('sealed', 'terminal') AND replay_retired_at IS NULL""",
        (branch_job["turn_id"],),
    )
    def check_request(owner_session, owner_thread):
        snapshot = saver.get_context_assembly(owner_session, owner_thread, assembly_id=assembly_id)
        assert (snapshot.session_id, snapshot.thread_id, snapshot.model_call_id) == (session, result_branch, result_call)
        assert snapshot.plan_hash is snapshot.request_hash is snapshot.request_hash_preimage is None
        projection = saver.project_context_plan_for_dispatch(
            owner_session, owner_thread, snapshot.as_sealed_plan(), target_format=snapshot.target_format,
        )
        if snapshot.target_format == "responses":
            assert projection.native["request"]["input"] == request["input"]
        else:
            profile = frozen_provider_wire(request["model"], snapshot.target_format)["wire_profile"]
            assert finalize_chat_messages(projection.messages, profile=profile) == request["messages"]
        assert projection.tools == request["tools"]
        return snapshot

    original_assembly = check_request(session, result_branch)
    for mode in ("full_rollout_copy", "last_completed_turn_fork"):
        source_point = await case.client.get(f"/api/v1/sessions/{session}/fork-source-point", params={
            "thread_id": result_branch, "mode": mode,
        })
        assert source_point.status_code == 200, source_point.text
        point = source_point.json()["data"]
        key = f"copy-frozen-tool-{mode}"
        deadline = deadlines.for_operation(target=point["main_container_uri"], operation_key=key)
        response = await deadline.wait(case.client.post(f"/api/v1/sessions/{session}/fork-context", json={
            "idempotency_key": key, "source_uri": point["source_uri"],
            "target_container_uri": point["main_container_uri"], "creation_kind": "new_session_main",
            "mode": mode, "relationship": "detached", "source_view_id": point["source_view_id"],
            "source_view_revision": point["source_view_revision"], "anchor_item_id": point["anchor_item_id"],
        }), "从工具分支创建独立副本")
        deadline.complete()
        assert response.status_code == 200, response.text
        copy = response.json()["data"]
        copies.append((mode, copy["session"]["session_id"], copy["thread_id"]))

    source_node = case.container.session_service.path_resolver.resolve_session_node(session)
    case.client.headers["X-Backyard-Navigation-Actor"] = "user:fork-test"
    deletion = await submit_navigation_operation(case.client, "delete_session", target_node_id=session,
                                                 wait_for_settlement=True)
    assert deletion["state"] == "committed" and deletion["settlement"] == "settled", deletion
    assert not source_node.exists()
    for mode, target, target_thread in copies:
        history = await case.client.get(f"/api/v1/sessions/{target}/messages")
        assert history.status_code == 200, history.text
        assert "原线程已完成" not in history.text
        assert ("结果分支已回复" in history.text) == (mode != "view_prefix_fork")
        if mode != "view_prefix_fork":
            copied_assembly = check_request(target, target_thread)
            assert copied_assembly.to_dict() == original_assembly.to_dict()
        call, = await case.plan(target, [{"content": "独立副本继续回复"}], thread_id=target_thread)
        accepted = await _send_thread(case, target, target_thread, "来源删除后继续")
        await _job(case, accepted["job_id"])
        wire = case.request(call)
        _, calls, replies = _wire_tool_exchange(wire)
        assert calls == [first["id"], second["id"]]
        assert [call_id for _, call_id, _ in replies] == calls
        assert replies[0][2] != "分支截点尚无结果"
        assert replies[1][2] == "分支截点尚无结果"
        case.write_actual(mode + "-after-source-delete", wire)


@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_detached_copies_keep_full_tool_output_after_source_deletion(
    source_case: RuntimeSourceCase, deadlines: ForkDeadlineRegistry,
) -> None:
    case = source_case
    session = await create_session(case.client, "完整工具输出")
    thread = await case.container.session_service.resolve_main_thread(session)
    await case.plan(session, [
        _tool_reply("invoke_extension_tool", {"tool_name": "large_test_output", "arguments": {}}, "large-output"),
        _tool_reply("run_code", {"code": (
            'for i in range(2):\n'
            '    await call("invoke_extension_tool", {"tool_name": "large_test_output", "arguments": {}})\n'
            '"parent-output" * 5100'
        )}, "program-outputs"),
        {"content": "原工具执行完成"},
    ])
    accepted = await _send(case, session, "运行大输出工具")
    await _job(case, accepted["job_id"])
    payload = {"query": LARGE_TEST_TARGET_VALUE, "category": "tool_result"}
    source_path = f"/api/v1/sessions/{session}/threads/{thread}"
    source = await case.client.post(f"{source_path}/history/search", json=payload)
    assert source.status_code == 200, source.text
    (original,) = source.json()["data"]["items"]

    async def check_program(path: str, uri: str | None = None) -> str:
        if uri is None:
            response = await case.client.post(f"{path}/history/evidence", json={
                "mode": "recent", "include_tool_results": True,
            })
            assert response.status_code == 200, response.text
            results = [item for item in response.json()["data"]["items"] if item["role"] == "tool"]
            assert len(results) == 2
            uri = results[-1]["item_uri"]
        refs = []
        for sequence in range(2):
            response = await case.client.post(f"{path}/history/evidence", json={
                "mode": "program_calls", "item_uri": uri, "sequence": sequence,
            })
            assert response.status_code == 200, response.text
            data = response.json()["data"]
            assert data["detail_state"] == "available", data.get("detail_reason")
            (record,) = data["program_calls"]
            assert record["full_output"] == LARGE_TEST_OUTPUT
            refs.append(record["result_ref"]["read_path"])
        assert refs[0] != refs[1]
        return uri

    result_uri = await check_program(source_path)
    storage = case.container.checkpointer._storage.storage
    members = dict(case.sql(session, thread, _HEAD_MEMBERS_SQL))
    items = storage.read_items(session, thread)
    call = next(item for item in items if item.semantic_kind == "tool_call" and
                item.item_id in members and normalized_tool_call_ids(item) == {"program-outputs"})
    result = next(item for item in items if item.semantic_kind == "tool_result" and
                  item.item_id in members and item.payload.get("name") == "run_code")
    assert "tool_output" in result.payload["artifact"]
    actual, = (item for item in items if item.semantic_kind == "tool_result" and
               item.producer_ref["producer_kind"] == "tool" and item.payload.get("name") == "run_code")
    calls = actual.payload["artifact"]["calls"]
    assert "key" in calls and len(calls["outputs"]) == 2
    runtime = case.container.rollout_checkpoint_runtime
    tasks = case.container.background_task_registry
    session_node = case.container.session_service.path_resolver.resolve_session_node(session)
    outputs = session_node / "tool-results"
    before = set(outputs.iterdir())
    assert len(before) == 4, before
    legacy = outputs / ("tool_" + "0" * 24 + ".txt")
    legacy.write_bytes(b"unregistered")
    tail = (await case.client.post(f"{source_path}/history", json={"direction": "tail"})).raise_for_status().json()["data"]
    binding = {key: tail[key] for key in ("source_view_id", "source_view_revision")}
    query = {"turn_ids": [original["turn_id"]], **binding}
    outline = (await case.client.post(f"{source_path}/history", json={**query, "include": ["activity_outline"]})).raise_for_status()
    normal = next(part for part in outline.json()["data"]["items"][0]["response_items"]
                  if part["kind"] == "tool_result" and part["tool_name"] != "run_code")
    selected = {**query, "item_ids": [normal["id"]], "include": ["tool_result"]}
    original_result = next(item for item in items if item.item_id == normal["id"])
    uri = original_result.payload["artifact"]["tool_output"]["read_path"]
    output = outputs / uri.rsplit("/", 1)[1]
    original_bytes = output.read_bytes()
    try:
        output.write_bytes(b"changed")
        stale = (await case.client.post(f"{source_path}/history", json=selected)).raise_for_status()
        detail = stale.json()["data"]["items"][0]["response_items"][0]
        assert detail["tool_detail_state"] == "expired" and detail["status"] == normal["status"]
    finally:
        output.write_bytes(original_bytes)
    admission = runtime.saver.execution_admission_for_job(session, thread_id=thread, job_id=accepted["job_id"])
    # 复用真实执行身份，在独立进程分别模拟暂存后、原子发布后退出，以及发布失败和并发重入。
    publisher = """
import hashlib, json, os, sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.services.infrastructure.tool_output_store import _publish_output

admission = ExecutionAdmission(**json.loads(sys.argv[1]))
stage = sys.argv[4]
output = Path(sys.argv[2]) / ("tool_" + stage * 24 + ".txt")
data = b"x" * 65536
link = os.link
def publish():
    _publish_output(output, data, output.name, hashlib.sha256(data).hexdigest(), "result", (Path(sys.argv[3]), admission))
def stop(source, target):
    if stage == "c":
        raise OSError("write failed")
    if stage == "b":
        link(source, target)
    os._exit(73)
if stage == "d":
    with ThreadPoolExecutor(4) as pool:
        for future in [pool.submit(publish) for _ in range(4)]:
            future.result()
else:
    os.link = stop
    try:
        publish()
    except OSError as error:
        assert str(error) == "write failed"
        sys.exit(74)
"""
    for stage, expected in zip("abcd", (73, 73, 74, 0), strict=True):
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", publisher, json.dumps(asdict(admission)), str(outputs), str(runtime.sessions_dir), stage,
        )
        assert await asyncio.wait_for(process.wait(), timeout=30) == expected
    extra = set(outputs.iterdir()) - before - {legacy}
    assert len(extra) == 4 and sum(path.name.endswith(".tmp") for path in extra) == 2
    unique = {path.stat().st_ino: path.stat().st_size for path in extra}
    assert sum(unique.values()) == 3 * 65536
    case.write_actual("program-output-usage", {"written": 4 * 65536, "peak_unique": sum(unique.values())})
    await runtime.prune_rollout_history_storage(background_tasks=tasks)
    assert set(outputs.iterdir()) == before | {legacy}
    await check_program(source_path)
    for detached in (False, True):
        for anchor in (call, result):
            target_thread = await _fork_exact_tool(
                case, deadlines, session, thread, members[anchor.item_id], anchor.item_id,
                f"program-{anchor.semantic_kind}-{detached}", independent_copy=detached,
            )
            target_path = f"/api/v1/sessions/{session}/threads/{target_thread}"
            if anchor is result:
                await check_program(target_path, result_uri.replace(thread, target_thread))
                if not detached:
                    await case.plan(session, [
                        _tool_reply("invoke_extension_tool", {"tool_name": "large_test_output", "arguments": {}}, "large-output"),
                        {"content": "分支工具结束"},
                    ], thread_id=target_thread)
                    child_job = await _send_thread(case, session, target_thread, "分支重复相同工具 ID")
                    await _job(case, child_job["job_id"])
                    child_output, = set(outputs.iterdir()) - before - {legacy}
                    assert child_output.read_text() == LARGE_TEST_OUTPUT
                    await runtime.prune_rollout_history_storage(background_tasks=tasks)
                    assert child_output.exists()
                    selection = await case.container.session_service.thread_selection(session, target_thread)
                    child = case.container.session_service.path_resolver.resolve_thread_node(session, target_thread)
                    deletion = await case.client.put(f"{target_path}/deletion", headers={
                        "X-Backyard-Navigation-Actor": "user:fork-test",
                    }, json={
                        "operation_id": create_prefixed_id("op"),
                        "expected_session_node_revision": selection.session_node_revision,
                        "expected_thread_catalog_revision": selection.thread_catalog_revision,
                    })
                    assert deletion.raise_for_status().json()["data"]["state"] == "deleting", deletion.text
                    await _wait_until(lambda directory=child: not directory.exists())
                    await runtime.prune_rollout_history_storage(background_tasks=tasks)
                    await runtime.prune_rollout_history_storage(background_tasks=tasks)
                    assert set(outputs.iterdir()) == before | {legacy}
                    await check_program(source_path)
            else:
                blocked = await case.client.post(f"{target_path}/history/evidence", json={
                    "mode": "program_calls", "item_uri": result_uri.replace(thread, target_thread),
                })
                assert blocked.status_code == 404, blocked.text
                assert not (storage.root(session, thread_id=target_thread) / "program-details" / calls["key"]).exists()

    async def copy_response(source_session: str, source_thread: str, mode: str, key: str) -> httpx.Response:
        response = await case.client.get(f"/api/v1/sessions/{source_session}/fork-source-point", params={
            "thread_id": source_thread, "mode": mode,
        })
        assert response.status_code == 200, response.text
        point = response.json()["data"]
        deadline = deadlines.for_operation(target=point["main_container_uri"], operation_key=key)
        response = await deadline.wait(case.client.post(f"/api/v1/sessions/{source_session}/fork-context", json={
            "idempotency_key": key, "source_uri": point["source_uri"],
            "target_container_uri": point["main_container_uri"], "creation_kind": "new_session_main",
            "mode": mode, "relationship": "detached", "source_view_id": point["source_view_id"],
            "source_view_revision": point["source_view_revision"], "anchor_item_id": point["anchor_item_id"],
        }), "复制含完整工具输出的前缀")
        deadline.complete()
        return response

    async def copy(source_session: str, source_thread: str, mode: str, key: str) -> tuple[str, str]:
        response = await copy_response(source_session, source_thread, mode, key)
        assert response.status_code == 200, response.text
        target = response.json()["data"]
        return target["session"]["session_id"], target["thread_id"]

    targets = [await copy(session, thread, mode, f"copy-large-tool-{mode}")
               for mode in ("full_rollout_copy", "last_completed_turn_fork")]

    details = storage.root(session, thread_id=thread) / "program-details" / calls["key"]
    intact = details.read_bytes()
    details.write_bytes(bytes(len(intact)))
    corrupted = await case.client.post(f"{source_path}/history/evidence", json={
        "mode": "program_calls", "item_uri": result_uri, "sequence": 0,
    })
    damaged = corrupted.raise_for_status().json()["data"]
    assert damaged["detail_state"] == "expired" and not damaged.get("program_calls")
    details.unlink()
    expired = await case.client.post(f"{source_path}/history/evidence", json={
        "mode": "program_calls", "item_uri": result_uri,
    })
    assert expired.json()["data"]["detail_state"] == "expired"
    rejection = await copy_response(session, thread, "last_completed_turn_fork", "copy-lost-program")
    assert rejection.is_error and "source-mismatch" in rejection.text, rejection.text
    source_node = case.container.session_service.path_resolver.resolve_session_node(session)
    case.client.headers["X-Backyard-Navigation-Actor"] = "user:fork-test"
    deletion = await submit_navigation_operation(case.client, "delete_session", target_node_id=session,
                                                 wait_for_settlement=True)
    assert deletion["state"] == "committed" and deletion["settlement"] == "settled", deletion
    assert not source_node.exists()
    with closing(sqlite3.connect(history_schedule_path(runtime.sessions_dir))) as registry:
        assert not registry.execute("SELECT 1 FROM output_publications WHERE session_id=?", (session,)).fetchone()
    parent, parent_thread = targets[0]
    targets.append(await copy(parent, parent_thread, "last_completed_turn_fork", "recopy-large-tool"))
    for target, target_thread in targets:
        path = f"/api/v1/sessions/{target}/threads/{target_thread}"
        await check_program(path)
        result = await case.client.post(f"{path}/history/search", json=payload)
        assert result.status_code == 200, result.text
        assert result.json()["data"]["items"] == [original]
        located = await case.client.post(f"{path}/history", json={
            "direction": "around", "anchor_turn_id": original["turn_id"],
            "anchor_message": original["reference"], "before_turns": 0, "after_turns": 0,
        })
        assert located.status_code == 200, located.text
        assert located.json()["data"]["located_message"]["content"] == LARGE_TEST_OUTPUT
        detail = await case.client.post(f"{path}/items/inspect", json={
            "operation": "raw_content", "item_id": original["reference"]["item_id"],
        })
        assert detail.status_code == 200, detail.text
        assert any(content["content"] == LARGE_TEST_OUTPUT for content in detail.json()["data"]["contents"])


@pytest.mark.parametrize("fault", ["revision", "manifest", "body_length"])
@pytest.mark.parametrize("source_case", [_GATEWAY_TOOLS], indirect=True)
async def test_public_prefix_retry_rejects_corrupted_frozen_facts(
    source_case: RuntimeSourceCase, deadlines: ForkDeadlineRegistry,
    monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    case = source_case
    session, thread, _ = await _completed_parent(case)
    item = _first_response_item(case, session, thread)
    point_response = await case.client.get(f"/api/v1/sessions/{session}/fork-source-point", params={
        "thread_id": thread, "item_id": item,
    })
    assert point_response.status_code == 200, point_response.text
    point = point_response.json()["data"]
    key = "frozen-prefix-corruption-" + fault
    creation_key = case.container.session_context_fork_service._creation_key(key)
    body = {"idempotency_key": key, "mode": "view_prefix_fork", "source_uri": point["source_uri"],
            "target_container_uri": point["child_container_uri"], "anchor_item_id": item, "relationship": "detached"}
    phase = "copy.source.captured"
    case.control.arm(creation_key, phase)
    deadline = deadlines.for_operation(target=point["child_container_uri"], operation_key=key)
    operation = asyncio.create_task(case.client.post(f"/api/v1/sessions/{session}/fork-context", json=body))
    try:
        await deadline.wait(asyncio.to_thread(case.control.acknowledged, creation_key, phase), "原前缀已冻结")
        operation.cancel("模拟冻结后调用中断")
        with pytest.raises(asyncio.CancelledError, match="冻结后调用中断"):
            await deadline.wait(operation, "退出原创建调用")
    finally:
        case.control.release(creation_key, phase)
        if not operation.done():
            operation.cancel()
        await asyncio.gather(operation, return_exceptions=True)
    resolver = case.container.session_service.path_resolver
    catalog = resolver.catalog_store
    capture = catalog.get_fork_source_capture(creation_key=creation_key)
    assert capture.state == "source_captured"
    snapshot, marker_hash = read_captured_snapshot(resolver.sessions_root, capture)
    original_point = capture.captured_point
    root = capture_directory(resolver.sessions_root, capture)
    # 只破坏产品已经冻结的原件，不手工构造业务历史或修补binding。
    if fault == "revision":
        envelope = json.loads(capture.source_point_json)
        envelope["point"]["source_view_revision"] += 1
        corrupted = json.dumps(envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with closing(sqlite3.connect(resolver.sessions_root.parent / "navigation/session-catalog.sqlite")) as connection:
            connection.execute("UPDATE fork_source_captures SET source_point_json=? WHERE creation_key=?", (corrupted, creation_key))
            connection.commit()
        expected = "journal 绑定 hash 冲突"
    elif fault == "manifest":
        manifest = snapshot.captured_root / "snapshot-manifest.json"
        manifest.write_bytes(manifest.read_bytes() + b" ")
        expected = "manifest/owner 不一致"
    else:
        jsonl = snapshot.captured_root / "rollout/rollout.jsonl"
        original = jsonl.read_bytes()
        assert b"task-history-answer-unique" in original
        jsonl.write_bytes(original[:-1])
        expected = "files hash/length 不一致"

    async def forbid_recapture(**_kwargs):
        pytest.fail("冻结原件损坏后不得回源捕获另一个前缀")

    monkeypatch.setattr(case.container.checkpointer.forks.source, "_capture_fork_source_snapshot", forbid_recapture)
    try:
        response = await deadline.wait(case.client.post(f"/api/v1/sessions/{session}/fork-context", json=body), "拒绝损坏的原冻结事实")
        deadline.complete()
        case.write_actual("prefix-corruption-response-" + fault, {"status": response.status_code, "body": response.text})
        assert response.status_code == 500, response.text
        assert response.json()["code"] == 500 and response.json()["data"] is None
        message = response.json()["message"]
        assert message.startswith("请求处理失败: stage=http_request, error=RuntimeError") and expected in message
        assert response.headers["X-Request-ID"] == response.json()["request_id"]
    except BaseException:
        # 原watchdog继续监督未确认结束的操作，先保留不会被teardown遮蔽的测试错误。
        case.write_actual("prefix-corruption-failure-" + fault, {"traceback": traceback.format_exc()})
        raise
    children = await case.client.get(f"/api/v1/sessions/{session}/child-threads")
    assert children.status_code == 200 and children.json()["data"]["items"] == [], children.text
    with case.container.thread_initial_execution_service._factory.for_owner_session(session) as owner:
        record = owner.control_store.get_thread_creation_record(creation_key)
        assert record.state != "published" and record.child_thread_id == capture.target_thread_id
        assert not owner.control_store.list_child_thread_rows()
        assert not owner.control_store.list_initial_execution_intents()
    case.write_actual("prefix-corruption-" + fault, {
        "original_point": original_point.model_dump(), "snapshot_id": capture.snapshot_id,
        "marker_hash": marker_hash, "rejection": response.json(), "capture_root_exists": root.exists(),
    })


@pytest.mark.parametrize("source_case", [_GATEWAY_TOOLS], indirect=True)
async def test_prefix_rejects_damaged_request_after_successful_fork(
    source_case: RuntimeSourceCase, deadlines: ForkDeadlineRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    # 普通采用不存请求正文。通过真实精确重放入口产生待破坏的封存。
    monkeypatch.setattr(agent_factory, "ModelCallExecution", partial(ModelCallExecution, exact_replay=True))
    session, thread, _ = await _completed_parent(case)
    anchor = _first_response_item(case, session, thread)
    point = await case.client.get(f"/api/v1/sessions/{session}/fork-source-point", params={
        "thread_id": thread, "item_id": anchor, "quick": True,
    })
    assert point.status_code == 200, point.text
    source = point.json()["data"]
    body = {
        "mode": "view_prefix_fork", "source_uri": source["source_uri"],
        "target_container_uri": source["child_container_uri"], "source_view_id": source["source_view_id"],
        "anchor_item_id": anchor, "creation_kind": "new_session_main",
    }
    path = f"/api/v1/sessions/{session}/fork-context"
    key = "request-check-before-corruption"
    deadline = deadlines.for_operation(target=source["child_container_uri"], operation_key=key)
    created = await deadline.wait(case.client.post(path, json={**body, "idempotency_key": key}), "发布原正文")
    assert created.status_code == 200, created.text
    deadline.complete()
    target = created.json()["data"]
    storage = case.container.checkpointer._storage.storage
    copied_index = storage.index_path(target["session"]["session_id"], thread_id=target["thread_id"])
    source_index = storage.index_path(session, thread_id=thread)
    # 从实际已复制的封存选择取原件。只破坏精确请求，不改变同一行的清单、ID 或请求 hash。
    with closing(sqlite3.connect(copied_index)) as copied:
        assembly_id, original = copied.execute(
            "SELECT assembly_id,snapshot_json FROM context_assemblies WHERE replay_retired_at IS NULL LIMIT 1",
        ).fetchone()
    boundary = _manifest_end(original)
    assert len(original) > boundary
    with closing(sqlite3.connect(source_index)) as writer, writer:
        changed = writer.execute(
            "UPDATE context_assemblies SET snapshot_json=? WHERE assembly_id=? AND snapshot_json=?",
            (original[:boundary] + b"corrupt replay", assembly_id, original),
        )
        assert changed.rowcount == 1
    key = "request-check-after-corruption"
    deadline = deadlines.for_operation(target=source["child_container_uri"], operation_key=key)
    rejected = await deadline.wait(case.client.post(path, json={**body, "idempotency_key": key}), "拒绝损坏精确请求")
    assert rejected.status_code == 400, rejected.text
    assert "精确正文损坏" in rejected.text
    deadline.complete()
    with closing(sqlite3.connect(copied_index)) as copied:
        assert copied.execute(
            "SELECT snapshot_json FROM context_assemblies WHERE assembly_id=?", (assembly_id,),
        ).fetchone() == (original,)
