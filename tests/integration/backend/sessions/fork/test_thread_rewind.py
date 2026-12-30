"""验证回退和摘要只改变目标 Thread 的有效视图。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from time import perf_counter

import pytest

from app.core.path_utils import get_session_path_resolver
from app.schemas.internal_v2.message import ComposerInputAccepted, MessageReplayAccepted
from app.schemas.internal_v2.session import (
    SessionForkResultDTO,
    SessionForkSourcePointDTO,
    ThreadCompactionStatusDTO,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.store import RolloutContextStore
from tests.integration.backend.sessions.attachments.test_thread_isolation import (
    history,
    state,
)
from tests.support.api_helpers import (
    create_session,
    new_message_operation_id,
    with_message_run_operation_id,
)
from tests.support.communication.cases import (
    CommunicationCase,
    _completed,
)
from tests.support.communication.cases import (
    communication_case as communication_case,  # noqa: PLC0414 - 复用真实进程与 model_stream，工作区归当前测试
)
from tests.support.sealed_request_audit import audit_sealed_requests


async def submit(case: CommunicationCase, session: str, thread: str, text: str) -> ComposerInputAccepted:
    response = await case.client.post(f"/api/v1/sessions/{session}/threads/{thread}/messages", json=with_message_run_operation_id({
        "message": {"content": text}, "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert response.status_code == 200, response.text
    accepted = ComposerInputAccepted.model_validate(response.json()["data"])
    assert (accepted.session_id, accepted.thread_id) == (session, thread)
    assert accepted.disposition == "opened" and accepted.job_id and accepted.turn_id
    return accepted


async def _audit_call(case: CommunicationCase, call: str) -> dict[str, object]:
    # 默认按线程和用途各保留最近一份日志。在下次派发前按实际调用定位并核对原封存。
    sessions = case.workspace / ".bkyd/sessions"
    resolver = get_session_path_resolver(sessions)
    identity = case.planned_calls[call]
    session, thread = identity["session_id"], identity["thread_id"]
    capture = json.loads((case.replay.artifacts / f"{call}.json").read_bytes())
    assert capture["identity"] == identity
    match = await case.client.get(f"/api/v1/sessions/{session}/threads/{thread}/llm-request-logs/by-model-call/{call}")
    file_name = match.raise_for_status().json()["data"]["reference"]["file_name"]
    return audit_sealed_requests(
        resolver.resolve_thread_node(session, thread) / "rollout/index.sqlite",
        [resolver.resolve_session_node(session) / "logs/llm_requests" / file_name], {call: capture},
        read_inherited_items=RolloutContextStore(sessions).storage.read_shared_fork_items,
    )


async def complete(
    case: CommunicationCase, session: str, thread: str, text: str, reply: str, *,
    proofs: dict[str, dict[str, object]] | None = None,
) -> ComposerInputAccepted:
    call, = await case.plan(session, [{"content": reply}], thread_id=thread)
    accepted = await submit(case, session, thread, text)
    await _completed(case.client, accepted.job_id)
    if proofs is not None:
        proofs[call] = await _audit_call(case, call)
    return accepted


async def fork_child(case: CommunicationCase, session: str, key: str, *, thread_id: str | None = None) -> SessionForkResultDTO:
    point_response = await case.client.get(f"/api/v1/sessions/{session}/fork-source-point",
                                           params={} if thread_id is None else {"thread_id": thread_id})
    assert point_response.status_code == 200, point_response.text
    point = SessionForkSourcePointDTO.model_validate(point_response.json()["data"])
    response = await case.client.post(f"/api/v1/sessions/{session}/fork-context", json={
        "idempotency_key": key, "source_uri": point.source_uri,
        "source_view_id": point.source_view_id, "source_view_revision": point.source_view_revision,
        "anchor_item_id": point.anchor_item_id, "target_container_uri": point.child_container_uri,
        "mode": "view_prefix_fork", "creation_kind": "new_child_thread",
    })
    assert response.status_code == 200, response.text
    result = SessionForkResultDTO.model_validate(response.json()["data"])
    assert result.session.session_id == session
    return result


@pytest.mark.parametrize("communication_case", [{"resources": True}], indirect=True)
async def test_main_regenerate_preserves_child_storage_request_and_restart(
    communication_case: CommunicationCase,
) -> None:
    await _assert_main_replay_isolated(communication_case, action="regenerate", tail_turns=0)


@pytest.mark.parametrize("communication_case", [{"resources": True}], indirect=True)
async def test_edit_historical_turn_preserves_child_and_drops_later_turns(
    communication_case: CommunicationCase,
) -> None:
    await _assert_main_replay_isolated(communication_case, action="edit_and_continue", tail_turns=6)


async def test_child_replay_reuses_original_operation_without_changing_main(
    communication_case: CommunicationCase,
) -> None:
    case = communication_case
    session = await create_session(case.client, "精确回退 child 的独立 Turn")
    main_response = await case.client.get(f"/api/v1/sessions/{session}/main-thread")
    assert main_response.status_code == 200, main_response.text
    main = main_response.json()["data"]["thread_id"]
    initial = await complete(case, session, main, "共有输入", "共有回答")
    child = (await fork_child(case, session, "child-replay-exact-owner")).thread_id
    target = await complete(case, session, child, "原 child 输入", "旧 child 回答")
    main_before = await history(case, session, main)
    await case.plan(session, [{"content": "新 child 回答"}], thread_id=child)
    operation_id = new_message_operation_id()
    path = f"/api/v1/sessions/{session}/threads/{child}/turns/{target.turn_id}/replay"
    payload = {
        "action": "edit_and_continue", "content": "新 child 输入",
        "acknowledge_context_only": True, "operation_id": operation_id,
    }
    response = await case.client.post(path, json=payload)
    assert response.status_code == 200, response.text
    accepted = MessageReplayAccepted.model_validate(response.json()["data"])
    assert (accepted.thread_id, accepted.operation_id, accepted.replaced_message_id) == (
        child, operation_id, target.message_id,
    )
    assert accepted.job_id and accepted.turn_id != target.turn_id
    await _completed(case.client, accepted.job_id)

    retry = await case.client.post(path, json=payload)
    assert retry.status_code == 200, retry.text
    retried = MessageReplayAccepted.model_validate(retry.json()["data"])
    assert (retried.message_id, retried.job_id, retried.turn_id, retried.replaced_message_id) == (
        accepted.message_id, accepted.job_id, accepted.turn_id, target.message_id,
    )
    child_history = await history(case, session, child)
    assert [turn.turn_id for turn in child_history.items] == [initial.turn_id, accepted.turn_id]
    assert [turn.final_response for turn in child_history.items] == ["共有回答", "新 child 回答"]
    assert await history(case, session, main) == main_before


async def test_fork_of_programmatic_tool_turn_keeps_only_parent_provider_pair(
    communication_case: CommunicationCase,
) -> None:
    case = communication_case
    session = await create_session(case.client, "Fork 保留编排父调用的 Provider 配对")
    main_response = await case.client.get(f"/api/v1/sessions/{session}/main-thread")
    assert main_response.status_code == 200, main_response.text
    main = main_response.json()["data"]["thread_id"]
    await case.plan(session, [
        {"tool_calls": [{
            "index": 0, "id": "ptc-parent", "type": "function", "function": {
                "name": "run_code",
                "arguments": json.dumps({
                    "code": 'return call("search_settings", {"query": "Agent"})',
                }),
            },
        }]},
        {"content": "编排父调用已完成"},
    ], thread_id=main)
    accepted = await submit(case, session, main, "用编排只读搜索 Agent 设置，然后继续")
    await _completed(case.client, accepted.job_id)

    source_history = await history(case, session, main)
    assert source_history.items[-1].final_response == "编排父调用已完成"
    child = (await fork_child(case, session, "programmatic-parent-pair-fork")).thread_id
    child_call, = await case.plan(session, [{"content": "Fork 子 Thread 已收到结果"}], thread_id=child)
    child_accepted = await submit(case, session, child, "核对继承的编排结果")
    await _completed(case.client, child_accepted.job_id)

    wire = case.request(child_call)
    messages = wire["messages"]
    calls = [call for message in messages if message.get("role") == "assistant" for call in message.get("tool_calls", [])]
    replies = [message for message in messages if message.get("role") == "tool"]
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "run_code"
    assert calls[0]["id"] == "ptc-parent"
    assert len(replies) == 1 and replies[0]["tool_call_id"] == "ptc-parent"
    assert "search_settings" in replies[0]["content"]
    case.record("programmatic-parent-pair-fork", {
        "calls": calls, "replies": replies, "child_thread_id": child,
    })


async def _assert_main_replay_isolated(case: CommunicationCase, *, action: str, tail_turns: int) -> None:
    session = await create_session(case.client, "main 回退与 child 独立恢复")
    main_response = await case.client.get(f"/api/v1/sessions/{session}/main-thread")
    assert main_response.status_code == 200, main_response.text
    main = main_response.json()["data"]["thread_id"]
    proofs = {}
    initial = await complete(case, session, main, "共同的冻结输入", "共同的冻结回答", proofs=proofs)
    forked = await fork_child(case, session, "rewind-isolated-child")
    child = forked.thread_id
    assert forked.session.session_id == session and child != main
    resolver = get_session_path_resolver(case.workspace / ".bkyd/sessions")
    roots = {thread: resolver.resolve_thread_node(session, thread) / "rollout" for thread in (main, child)}
    assert roots[main] != roots[child]

    original_input = "main 专有的原始输入"
    replay_input = "main 编辑后的输入" if action == "edit_and_continue" else original_input
    target = await complete(case, session, main, original_input, "main 将被隐藏的旧回答", proofs=proofs)
    target_call = next(reversed(case.planned_calls))
    tail = [
        await complete(case, session, main, f"切点外输入 {index}", f"切点外回答 {index}", proofs=proofs)
        for index in range(tail_turns)
    ]
    if tail_turns:
        log = f"/api/v1/sessions/{session}/threads/{main}/llm-request-logs/by-model-call/{target_call}"
        assert (await case.client.get(log)).status_code == 404
        target_proof, = proofs[target_call]["requests"]
        with RolloutCheckpointSaver(case.workspace / ".bkyd/sessions") as saver:
            saver.retire_settled_request_replays(session, main, now=datetime.now(UTC))
            with pytest.raises(KeyError, match="context-request-expired"):
                saver.get_context_assembly(session, main, assembly_id=target_proof["assembly_id"])
    assert [turn.turn_id for turn in (await history(case, session, main)).items] == [
        initial.turn_id, target.turn_id, *(accepted.turn_id for accepted in tail),
    ]
    main_before_child = state(roots[main])
    child_call, = await case.plan(session, [{"content": "child 专有的独立回答"}], thread_id=child)
    replay_call, = await case.plan(session, [{"content": "main 重生成后的新回答"}], thread_id=main)
    control = case.replay.control
    phase = "model.response_ready"

    async def wait_dispatched(thread: str, call: str) -> None:
        await asyncio.to_thread(control.acknowledged, call, phase, 30)
        # Provider 到达响应屏障时，派发登记可能尚未提交。等本线程写完再比较完整存储。
        index = roots[thread] / "index.sqlite"
        async with asyncio.timeout(20):
            with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True)) as connection:
                while not connection.execute(
                    "SELECT 1 FROM model_calls WHERE model_call_id=? AND dispatch_state='dispatched' AND outcome='unknown'",
                    (call,),
                ).fetchone():
                    await asyncio.sleep(0.02)

    for call in (child_call, replay_call):
        control.arm(call, phase)
    try:
        child_input = await submit(case, session, child, "child 专有的独立输入")
        await wait_dispatched(child, child_call)
        assert state(roots[main]) == main_before_child
        active_child = state(roots[child])
        active_child_history = await history(case, session, child)

        replay_payload = {"action": action, "acknowledge_context_only": True}
        if action == "edit_and_continue":
            replay_payload["content"] = replay_input
        replay_started = perf_counter()
        replay_response = await case.client.post(f"/api/v1/sessions/{session}/turns/{target.turn_id}/replay",
                                                 json=replay_payload)
        replay_seconds = perf_counter() - replay_started
        assert replay_response.status_code == 200, replay_response.text
        receipt = replay_response.json()
        request_id = replay_response.headers["X-Request-ID"]
        assert request_id == receipt["request_id"]
        assert "removed_message_count" not in receipt["data"]
        replayed = MessageReplayAccepted.model_validate(receipt["data"])
        assert replayed.thread_id == main and replayed.replaced_message_id == target.message_id
        assert replayed.turn_id != target.turn_id and replayed.message_id != target.message_id
        await wait_dispatched(main, replay_call)
        assert state(roots[child]) == active_child
        assert await history(case, session, child) == active_child_history

        active_main = state(roots[main])
        rejected = await case.client.post(f"/api/v1/sessions/{session}/turns/{replayed.turn_id}/replay", json={
            "action": "edit_and_continue", "content": "运行中的 main 不得再次回退", "acknowledge_context_only": True,
        })
        assert rejected.status_code == 409, rejected.text
        assert replayed.job_id in rejected.text and child_input.job_id not in rejected.text
        assert state(roots[main]) == active_main
        assert state(roots[child]) == active_child
    finally:
        for call in (child_call, replay_call):
            control.release(call, phase)
    await _completed(case.client, replayed.job_id)
    await _completed(case.client, child_input.job_id)
    child_before = state(roots[child])
    child_history = await history(case, session, child)
    assert [turn.final_response for turn in child_history.items] == ["共同的冻结回答", "child 专有的独立回答"]
    assert [turn.turn_id for turn in child_history.items] == [initial.turn_id, child_input.turn_id]
    assert (roots[main] / "rollout.jsonl").read_bytes().startswith(main_before_child.canonical)
    main_history = await history(case, session, main)
    assert [turn.final_response for turn in main_history.items] == ["共同的冻结回答", "main 重生成后的新回答"]
    assert [turn.turn_id for turn in main_history.items] == [initial.turn_id, replayed.turn_id]
    original_messages = case.request(target_call)["messages"]
    replay_messages = case.request(replay_call)["messages"]
    assert isinstance(original_messages, list) and isinstance(replay_messages, list)
    assert original_messages[-1] == {"role": "user", "content": original_input}
    assert replay_messages == [*original_messages[:-1], {"role": "user", "content": replay_input}]
    replay_text = json.dumps(replay_messages, ensure_ascii=False)
    assert "共同的冻结输入" in replay_text and "共同的冻结回答" in replay_text
    assert replay_text.count(replay_input) == 1
    if action == "edit_and_continue":
        assert original_input not in replay_text
    assert all(text not in replay_text for text in (
        "main 将被隐藏的旧回答", "切点外输入", "切点外回答", "child 专有的独立输入", "child 专有的独立回答",
    ))

    finished = {thread: state(roots[thread]) for thread in (main, child)}
    pages = {main: main_history, child: child_history}
    await case.hard_restart()
    for thread in (main, child):
        assert state(roots[thread]) == finished[thread]
        assert await history(case, session, thread) == pages[thread]

    for call in (replay_call, child_call):
        proofs[call] = await _audit_call(case, call)
    child_call, = await case.plan(session, [{"content": "child 冷恢复后继续完成"}], thread_id=child)
    successor = await submit(case, session, child, "child 冷恢复后的后继输入")
    await _completed(case.client, successor.job_id)
    assert state(roots[main]) == finished[main]
    assert await history(case, session, main) == main_history
    child_messages = json.dumps(case.request(child_call)["messages"], ensure_ascii=False)
    assert all(text in child_messages for text in (
        "共同的冻结输入", "共同的冻结回答", "child 专有的独立输入",
        "child 专有的独立回答", "child 冷恢复后的后继输入",
    ))
    assert all(text not in child_messages for text in (
        original_input, replay_input, "main 将被隐藏的旧回答", "main 重生成后的新回答",
    ))
    assert (roots[child] / "rollout.jsonl").read_bytes().startswith(child_before.canonical)
    proofs[child_call] = await _audit_call(case, child_call)
    assert proofs.keys() == case.planned_calls.keys()
    assert len(case.planned_calls) == 5 + tail_turns
    case.record("thread-rewind-isolation", {
        "session_id": session, "main_thread_id": main, "child_thread_id": child,
        "action": action, "tail_turns": tail_turns, "replay_request_id": request_id,
        "public_replay_seconds": replay_seconds,
        "initial": initial.model_dump(mode="json"), "replaced": target.model_dump(mode="json"),
        "replayed": replayed.model_dump(mode="json"), "child_input": child_input.model_dump(mode="json"),
        "child_successor": successor.model_dump(mode="json"), "request_audit": proofs,
        "active_child_did_not_block_main_replay": True,
        "active_main_replay_rejection": rejected.json(),
        "scope": "真实 Gateway/Backend、消息、Fork 和 main Replay，核对完整 SQLite/JSONL、硬重启及 child 续聊",
    })


@pytest.mark.parametrize("communication_case", [{"resources": True}], indirect=True)
async def test_main_compaction_preserves_child_storage_request_and_restart(
    communication_case: CommunicationCase,
) -> None:
    case = communication_case
    session = await create_session(case.client, "main 摘要与 child 独立恢复")
    main_response = await case.client.get(f"/api/v1/sessions/{session}/main-thread")
    assert main_response.status_code == 200, main_response.text
    main = main_response.json()["data"]["thread_id"]
    # 六轮完整长回答使中段足够长，保留近期消息后仍可真正缩短正文。
    shared = [(f"compaction-shared-question-{index}", f"compaction-shared-answer-{index}:" + "已完成的详细记录。" * 120)
              for index in range(6)]
    proofs = {}
    initial = [await complete(case, session, main, text, reply, proofs=proofs) for text, reply in shared]
    forked = await fork_child(case, session, "compaction-isolated-child")
    child = forked.thread_id
    assert child != main
    resolver = get_session_path_resolver(case.workspace / ".bkyd/sessions")
    roots = {thread: resolver.resolve_thread_node(session, thread) / "rollout" for thread in (main, child)}
    main_before = state(roots[main])
    child_input = await complete(case, session, child, "child 未摘要的独立输入", "child 未摘要的独立回答", proofs=proofs)
    assert state(roots[main]) == main_before
    child_before = state(roots[child])
    child_history = await history(case, session, child)
    assert [turn.turn_id for turn in child_history.items] == [item.turn_id for item in (*initial, child_input)]
    assert state(roots[child]) == child_before

    summary = "main 专有摘要：已经完成中段工作，继续处理保留的近期记录。"
    summary_call, final_call = await case.plan(session, [
        {"content": summary}, {"content": "main 摘要后专有的回答"},
    ], thread_id=main)
    scheduled = await case.client.post(f"/api/v1/sessions/{session}/compact")
    assert scheduled.status_code == 200 and scheduled.json()["data"]["status"] == "scheduled", scheduled.text
    task_id = scheduled.json()["data"]["task_id"]
    assert task_id
    # 后台候选发布 ready 后，下一次真实派发才应采用摘要。
    async with (
        asyncio.timeout(30),
        case.client.stream("GET", f"/api/v1/sessions/{session}/threads/{main}/compaction/events") as stream,
    ):
        assert stream.status_code == 200, await stream.aread()
        async for line in stream.aiter_lines():
            event = json.loads(line)
            if event.get("event") != "compaction_status":
                continue
            progress = ThreadCompactionStatusDTO.model_validate(event["data"])
            assert (progress.session_id, progress.thread_id, progress.task_id) == (session, main, task_id)
            assert progress.status != "failed", progress.error
            if progress.status == "ready":
                break
        else:
            pytest.fail("手动压缩状态流在候选就绪前关闭")
    assert state(roots[child]) == child_before
    compacted = await submit(case, session, main, "main 专有的摘要后输入")
    await _completed(case.client, compacted.job_id)
    with sqlite3.connect((roots[main] / "index.sqlite").as_uri() + "?mode=ro", uri=True) as connection:
        summaries = connection.execute("SELECT item_id FROM item_catalog WHERE semantic_kind='compaction_summary'").fetchall()
    assert len(summaries) == 1
    candidate = json.dumps(case.request(summary_call)["messages"], ensure_ascii=False)
    effective = json.dumps(case.request(final_call)["messages"], ensure_ascii=False)
    assert summary not in candidate and effective.count(summary) == 1
    assert any(reply in candidate and reply not in effective for _, reply in shared)
    assert "main 专有的摘要后输入" in effective
    assert "child 未摘要的独立输入" not in candidate + effective
    assert "child 未摘要的独立回答" not in candidate + effective
    assert state(roots[child]) == child_before
    assert await history(case, session, child) == child_history
    assert (roots[main] / "rollout.jsonl").read_bytes().startswith(main_before.canonical)

    finished = {thread: state(roots[thread]) for thread in (main, child)}
    pages = {thread: await history(case, session, thread) for thread in (main, child)}
    await case.hard_restart()
    for thread in (main, child):
        assert state(roots[thread]) == finished[thread]
        assert await history(case, session, thread) == pages[thread]
    child_call, = await case.plan(session, [{"content": "child 未摘要历史冷恢复后完成"}], thread_id=child)
    successor = await submit(case, session, child, "child 未摘要历史冷恢复后的后继输入")
    await _completed(case.client, successor.job_id)
    assert state(roots[main]) == finished[main]
    assert await history(case, session, main) == pages[main]
    wire = json.dumps(case.request(child_call)["messages"], ensure_ascii=False)
    assert all(text in wire and reply in wire for text, reply in shared)
    assert all(text in wire for text in ("child 未摘要的独立输入", "child 未摘要的独立回答", "child 未摘要历史冷恢复后的后继输入"))
    assert all(text not in wire for text in (summary, "main 专有的摘要后输入", "main 摘要后专有的回答"))
    assert (roots[child] / "rollout.jsonl").read_bytes().startswith(child_before.canonical)
    for call in (summary_call, final_call, child_call):
        proofs[call] = await _audit_call(case, call)
    assert proofs.keys() == case.planned_calls.keys()
    assert len(case.planned_calls) == 10
    case.record("thread-compaction-isolation", {
        "session_id": session, "main_thread_id": main, "child_thread_id": child,
        "initial": [item.model_dump(mode="json") for item in initial],
        "compacted": compacted.model_dump(mode="json"), "summary_item_ids": summaries,
        "child_input": child_input.model_dump(mode="json"), "child_successor": successor.model_dump(mode="json"),
        "request_audit": proofs,
        "scope": "真实 Gateway/Backend、消息/fork/手动摘要、完整 SQLite/JSONL、硬重启及未摘要 child 续聊；不代替 Web、Windows 或全部 8.3",
    })
