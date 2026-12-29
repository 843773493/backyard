"""真实消息/回退 API 在可控业务边界竞争，历史由 Agent/model_stream 生成。"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    RuntimeSourceCase,
    _job,
    _send,
    _wait_until,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    source_case as source_case,  # noqa: PLC0414 - 复用生产装配与 model_stream
)
from tests.support.api_helpers import create_session, with_message_run_operation_id


async def _replay(case: RuntimeSourceCase, session: str, message: str):
    return await case.client.post(f"/api/v1/sessions/{session}/messages/{message}/replay", json={
        "action": "regenerate", "acknowledge_context_only": True,
    })


async def test_message_waits_until_rewind_and_replacement_are_admitted(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session = await create_session(case.client, "回退与新输入的原子准入")
    await case.plan(session, [{"content": "将被重生成的回答"}])
    initial = await _send(case, session, "原始输入")
    await _job(case, str(initial["job_id"]))
    replay_call, successor_call = await case.plan(session, [
        {"content": "重生成后的回答"}, {"content": "后继输入的回答"},
    ])
    idle_checked = asyncio.Event()
    release = asyncio.Event()
    message_arrived = asyncio.Event()
    jobs = case.container.job_service
    replay_service = case.container.session_turn_replay_service
    replay_when_idle = replay_service._replay_when_idle
    original_admission = jobs.thread_input_admission
    send = None

    async def pause_replay(*args):
        idle_checked.set()
        await release.wait()
        return await replay_when_idle(*args)

    @asynccontextmanager
    async def admission(*args, **kwargs):
        if asyncio.current_task() is send:
            message_arrived.set()
        async with original_admission(*args, **kwargs):
            yield

    monkeypatch.setattr(replay_service, "_replay_when_idle", pause_replay)
    monkeypatch.setattr(jobs, "thread_input_admission", admission)
    replay = asyncio.create_task(_replay(case, session, str(initial["message_id"])))
    try:
        await asyncio.wait_for(idle_checked.wait(), 10)
        send = asyncio.create_task(_send(case, session, "并发后继输入"))
        await asyncio.wait_for(message_arrived.wait(), 10)
        done, _ = await asyncio.wait({send}, timeout=0.3)
        assert not done, "回退持有准入时，新输入不得提交 acceptance 或登记 Job"
        assert case.call_count(session, str(initial["thread_id"])) == 1
    finally:
        release.set()
        results = await asyncio.gather(replay, *([send] if send is not None else []), return_exceptions=True)
    replay_response = results[0]
    assert not isinstance(replay_response, BaseException), replay_response
    assert replay_response.status_code == 200, replay_response.text
    accepted = replay_response.json()["data"]
    successor = results[1]
    assert isinstance(successor, dict), successor
    await _job(case, accepted["job_id"])
    submission_path = (
        f"/api/v1/sessions/{session}/threads/{successor['thread_id']}"
        f"/message-submissions/{successor['operation_id']}"
    )
    async with asyncio.timeout(20):
        while successor["job_id"] is None:
            response = await case.client.get(submission_path)
            assert response.status_code == 200, response.text
            successor = response.json()["data"]["accepted"]
            assert successor["operation_id"] == results[1]["operation_id"]
            await asyncio.sleep(0.05)
    await _job(case, str(successor["job_id"]))
    replay_wire = json.dumps(case.request(replay_call)["messages"], ensure_ascii=False)
    successor_wire = json.dumps(case.request(successor_call)["messages"], ensure_ascii=False)
    assert "并发后继输入" not in replay_wire
    assert replay_wire.count("原始输入") == 1
    assert all(text in successor_wire for text in ("原始输入", "重生成后的回答", "并发后继输入"))
    assert "将被重生成的回答" not in successor_wire
    case.write_actual("replay-first", {"initial": initial, "replayed": accepted, "successor": successor})


async def test_replay_waits_for_composer_receipt_then_rejects_pending_input(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session = await create_session(case.client, "Composer 收件与队首晋升的临界区")
    await case.plan(session, [{"content": "保留的原回答"}])
    initial = await _send(case, session, "保留的原输入")
    await _job(case, str(initial["job_id"]))
    call, = await case.plan(session, [{"content": "并发输入完成"}])
    receiving = asyncio.Event()
    release_receive = asyncio.Event()
    release_dispatch = asyncio.Event()
    replay_arrived = asyncio.Event()
    jobs = case.container.job_service
    replay_service = case.container.session_turn_replay_service
    original_prepare = case.container.message_service.prepare_user_input
    original_dispatch = jobs.dispatch_composer_input
    original_resolve = case.container.session_service.resolve_main_thread
    replay = None

    async def prepare(*args, **kwargs):
        message = await original_prepare(*args, **kwargs)
        if message.content == "先接受的并发输入":
            receiving.set()
            await release_receive.wait()
        return message

    async def dispatch(session_id, thread_id):
        await release_dispatch.wait()
        await original_dispatch(session_id, thread_id)

    async def resolve(session_id):
        result = await original_resolve(session_id)
        if asyncio.current_task() is replay:
            replay_arrived.set()
        return result

    async def unexpected_replay(*_args):
        pytest.fail("活跃线程不得开始回退")

    monkeypatch.setattr(case.container.message_service, "prepare_user_input", prepare)
    monkeypatch.setattr(jobs, "dispatch_composer_input", dispatch)
    monkeypatch.setattr(case.container.session_service, "resolve_main_thread", resolve)
    monkeypatch.setattr(replay_service, "_replay_when_idle", unexpected_replay)
    send = asyncio.create_task(_send(case, session, "先接受的并发输入"))
    try:
        await asyncio.wait_for(receiving.wait(), 10)
        replay = asyncio.create_task(_replay(case, session, str(initial["message_id"])))
        await asyncio.wait_for(replay_arrived.wait(), 10)
        done, _ = await asyncio.wait({replay}, timeout=0.3)
        assert not done, "Composer 持有接收准入时，回退必须等待收件结算"
        release_receive.set()
        response = await asyncio.wait_for(replay, 10)
        assert response.status_code == 409, response.text
        assert "已接收的排队输入" in response.text
        assert case.call_count(session, str(initial["thread_id"])) == 1
        release_dispatch.set()
        successor = await send
        assert str(successor["operation_id"]) in response.text
    finally:
        release_receive.set()
        release_dispatch.set()
        await asyncio.gather(send, *([replay] if replay is not None else []), return_exceptions=True)
    await _job(case, str(successor["job_id"]))
    wire = json.dumps(case.request(call)["messages"], ensure_ascii=False)
    assert all(text in wire for text in ("保留的原输入", "保留的原回答", "先接受的并发输入"))
    assert case.call_count(session, str(initial["thread_id"])) == 2
    case.write_actual("acceptance-first", {"initial": initial, "successor": successor, "rejection": response.json()})


@pytest.mark.parametrize("source_case", [{"terminal": True, "browser": True, "managed_gateway": True}], indirect=True)
async def test_main_manual_compaction_allows_child_input_while_main_input_waits(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session = await create_session(case.client, "main 摘要期间 child 仍可发送消息")
    await case.plan(session, [{"content": "双方共享的原回答"}, {"content": "最新输入的回答"}])
    initial = await _send(case, session, "双方共享的原输入")
    await _job(case, str(initial["job_id"]))
    recent = await _send(case, session, "最近输入保留在摘要之外")
    await _job(case, str(recent["job_id"]))
    main = str(initial["thread_id"])
    response = await case.client.get(f"/api/v1/sessions/{session}/fork-source-point")
    assert response.status_code == 200, response.text
    point = response.json()["data"]
    response = await case.client.post(f"/api/v1/sessions/{session}/fork-context", json={
        "idempotency_key": "manual-compaction-child", "source_uri": point["source_uri"],
        "source_view_id": point["source_view_id"], "source_view_revision": point["source_view_revision"],
        "anchor_item_id": point["anchor_item_id"], "target_container_uri": point["child_container_uri"],
        "mode": "view_prefix_fork", "creation_kind": "new_child_thread",
    })
    assert response.status_code == 200, response.text
    child = response.json()["data"]["thread_id"]
    child_call, = await case.plan(session, [{"content": "child 在 main 摘要期间完成"}], thread_id=child)
    # 手工摘要确认调度后即可释放准入。两个请求可交换顺序，按实收正文区分。
    main_calls = await case.plan(session, [{"content": "共享问答"}] * 2, thread_id=main)
    loading = asyncio.Event()
    release = asyncio.Event()
    main_arrived = asyncio.Event()
    adapter = case.container.context_compaction_service._checkpoint_adapter
    original_load = adapter.load_snapshot
    jobs = case.container.job_service
    original_admission = jobs.thread_input_admission

    async def load_snapshot(owner):
        checkpoint = await original_load(owner)
        loading.set()
        await release.wait()
        return checkpoint

    @asynccontextmanager
    async def admission(*args, **kwargs):
        if asyncio.current_task() is send:
            main_arrived.set()
        async with original_admission(*args, **kwargs):
            yield

    monkeypatch.setattr(adapter, "load_snapshot", load_snapshot)
    monkeypatch.setattr(jobs, "thread_input_admission", admission)
    compact = asyncio.create_task(case.client.post(f"/api/v1/sessions/{session}/compact"))
    send = None
    try:
        await asyncio.wait_for(loading.wait(), 10)
        child_response = await asyncio.wait_for(case.client.post(
            f"/api/v1/sessions/{session}/threads/{child}/messages", json=with_message_run_operation_id({
                "message": {"content": "child 无需等待 main 摘要"},
                "run": {"mode": "single_agent", "agent_id": "default"},
            }),
        ), 10)
        assert child_response.status_code == 200, child_response.text
        child_accepted = child_response.json()["data"]
        await _job(case, child_accepted["job_id"])
        send = asyncio.create_task(_send(case, session, "main 等待摘要的输入"))
        await asyncio.wait_for(main_arrived.wait(), 10)
        done, _ = await asyncio.wait({send}, timeout=0.3)
        assert not done and not compact.done()
        assert case.call_count(session, main) == 2
    finally:
        release.set()
        results = await asyncio.gather(compact, *([send] if send is not None else []), return_exceptions=True)
    compact_response = results[0]
    assert not isinstance(compact_response, BaseException), compact_response
    assert compact_response.status_code == 200, compact_response.text
    assert compact_response.json()["data"]["status"] == "scheduled", compact_response.text
    successor = results[1]
    assert isinstance(successor, dict), successor
    await _job(case, str(successor["job_id"]))
    child_wire = json.dumps(case.request(child_call)["messages"], ensure_ascii=False)
    await _wait_until(lambda: set(main_calls) <= {
        event["operation_id"] for event in case.control.events if event["phase"] == "model.response_ready"
    }, seconds=15)
    wires = [json.dumps(case.request(call)["messages"], ensure_ascii=False) for call in main_calls]
    summary_wire, = [wire for wire in wires if "Summarize only the explicitly provided frozen historical material." in wire]
    main_wire, = [wire for wire in wires if wire != summary_wire]
    assert "child 无需等待 main 摘要" in child_wire and "main 等待摘要的输入" not in child_wire
    assert "main 等待摘要的输入" in main_wire and "child 无需等待 main 摘要" not in main_wire
    assert "main 等待摘要的输入" not in summary_wire
    assert "child 无需等待 main 摘要" not in summary_wire
    assert "双方共享的原输入" in summary_wire and "最近输入保留在摘要之外" not in summary_wire
    assert case.call_count(session, main) == 4 and case.call_count(session, child) == 1
    case.write_actual("manual-compaction", {
        "initial": initial, "child": child_accepted, "main": successor,
        "compaction": compact_response.json(),
    })
