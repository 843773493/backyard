"""真实 Workspace、Responses HTTP 与 LiteLLM，逐项核对读取和正式交付。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta
from itertools import pairwise
from threading import Event
from time import monotonic
from uuid import uuid4

import pytest

from app.agents.tool_node_adapter import AgentToolNode
from app.services.infrastructure.resource_platform.sources.resource_navigation import (
    ResourceNavigation,
)
from app.testing.model_stream import responses_frames
from tests.integration.backend.agents.test_provider_fallback_boundary import (
    fallback_backend as fallback_backend,  # noqa: PLC0414 - 复用带本地模型服务的工作区
)
from tests.integration.backend.sessions import itemized_dispatch_helpers as upstream
from tests.integration.backend.sessions.itemized_dispatch_helpers import (
    native_http_server as native_http_server,  # noqa: PLC0414 - 复用原生 HTTP 接收端
)
from tests.support.api_helpers import (
    create_session,
    wait_for_opened_message,
    with_message_run_operation_id,
)
from tests.support.api_waiters import wait_for_job_done
from tests.support.communication.cases import (
    communication_case as communication_case,  # noqa: PLC0414 - 独立 Gateway 与可强退的工作区进程
)
from tests.support.communication.workspace import prepare_communication_workspace
from tests.support.mcp.approvals import (
    read_approvals as read_approvals,  # noqa: PLC0414 - 共用审批查询装具
)


def _frames(ordinal, *, mixed=False, first_timeout_ms=None):
    output = [
        {"type": "function_call", "id": f"fc-{ordinal}-{name}", "call_id": f"call-{ordinal}-{name}",
         "status": "completed", "name": "read_file", "arguments": json.dumps({"path": f"{name}.txt"})}
        for name in ("first", "second")
    ]
    if first_timeout_ms is not None:
        output[0]["arguments"] = json.dumps({"path": "first.txt", "timeout_ms": first_timeout_ms})
    if mixed:
        output[1].update(name="edit_file", arguments=json.dumps({
            "file_path": "first.txt", "old_string": "first-contents", "new_string": "fresh-contents",
        }))
    return responses_frames(response_id=f"resp-{ordinal}", model="gpt-4.1", output=output)


async def _start(client):
    session = await create_session(client, "逐项确认与整组交付")
    sent = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "读取这两个文件。"}, "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    return session, await wait_for_opened_message(client, sent.raise_for_status().json()["data"])


def _verify(body, ordinal, first, *, mixed=False):
    expected = [f"call-{ordinal}-{suffix}" for suffix in ("first", "second")]
    for kind in ("function_call", "function_call_output"):
        items = [item for item in body["input"] if item.get("type") == kind]
        assert [item["call_id"] for item in items[-2:]] == expected
        assert not any(item["call_id"] in expected for item in items[:-2])
    assert first in items[-2]["output"]
    if not mixed:
        assert "second-contents" in items[-1]["output"]


def _approval_tail(config):
    config["settings"]["workspace"]["agents"]["default"]["tools"]["confirmation_required"] = ["edit_file"]


def _approval(config):
    config["settings"]["workspace"]["agents"]["default"]["tools"]["confirmation_required"] = ["read_file"]


@pytest.mark.parametrize(("mode", "fallback_backend"), [
    ("complete", None), ("inflight", None), ("changed", None), ("mixed", None), ("approval_tail", _approval_tail),
    ("no_item", None), ("approval", _approval), ("pause", None), ("revoked", None),
    ("reordered", None), ("read_error", None), ("expired", None),
], indirect=["fallback_backend"])
async def test_tool_node_uses_the_confirmed_read(fallback_backend, monkeypatch, mode, read_approvals):
    client, workspace, context, state, _ = fallback_backend
    for name in ("first", "second"):
        (workspace / f"{name}.txt").write_text(f"{name}-contents", encoding="utf-8")
    reply = upstream.responses_reply_frames
    read = ResourceNavigation._read_bytes
    execute = AgentToolNode._execute_tool_async
    blocked, release, started, finish, admitted = (Event() for _ in range(5))
    events = []
    completed = Event()
    held_frame = None
    mixed = mode in {"mixed", "approval_tail"}
    first_timeout_ms = 1000 if mode == "expired" else None

    def frames(ordinal, **kwargs):
        nonlocal held_frame
        if ordinal != 1:
            return reply(ordinal, **kwargs)
        group = _frames(ordinal, mixed=mixed, first_timeout_ms=first_timeout_ms)
        if mode == "reordered":
            # A 参数已齐但尚未确认。B 先完成，空末增量和重复完成都不得多读一次。
            created, a, da, args_a, done_a, b, db, args_b, done_b, end = group
            empty = replace(db, payload={**db.payload, "delta": ""})
            sequence = (created, a, da, args_a, b, db, empty, args_b, done_b, done_b, done_a, end)
            group = tuple(replace(frame, payload={**frame.payload, "sequence_number": i})
                          for i, frame in enumerate(sequence))
            held_frame = group[-3]
        else:
            held_frame = next(frame for frame in group if frame.event == "response.output_item.added"
                              and frame.payload["output_index"] == 1)
        return tuple(frame for frame in group if mode != "no_item" or frame.event != "response.output_item.done")

    def gate(ordinal, frame):
        if frame is held_frame:
            events.append(("waiting_for_group", monotonic()))
            blocked.set()
            if not release.wait(20):
                raise TimeoutError("未收到继续发送工具组的通知")

    def observe(owner, path, *args, **kwargs):
        if path.name in {"first.txt", "second.txt"}:
            events.append((path.name, monotonic()))
            if path.name == "first.txt" and mode == "read_error":
                started.set()
                raise PermissionError("真实读取入口拒绝")
            if path.name == "first.txt" and mode == "inflight":
                started.set()
                if not finish.wait(10):
                    raise TimeoutError("未收到结束在途读取的通知")
        result = read(owner, path, *args, **kwargs)
        if path.name == ("second.txt" if mode == "reordered" else "first.txt"):
            events.append(("read_done", monotonic()))
            started.set()
        return result

    async def tool(node, request, *args, **kwargs):
        events.append(("invoke-" + request.tool_call["id"], monotonic()))
        if request.tool_call["id"] == "call-1-first":
            admitted.set()
        message = await execute(node, request, *args, **kwargs)
        if request.tool_call["name"] == "edit_file":
            assert message.status == "success"
        if request.tool_call["id"] == "call-1-first":
            completed.set()
        events.append(("result-" + request.tool_call["id"], monotonic()))
        return message

    monkeypatch.setattr(upstream, "responses_reply_frames", frames)
    monkeypatch.setattr(ResourceNavigation, "_read_bytes", observe)
    monkeypatch.setattr(AgentToolNode, "_execute_tool_async", tool)
    state.after_frame = gate
    session, opened = await _start(client)
    job = opened["job_id"]
    try:
        assert await asyncio.to_thread(blocked.wait, 25)
        early = mode not in {"no_item", "approval", "reordered"}
        assert await asyncio.to_thread(started.wait, 4 if early else 0.35) == early, events
        if early and mode != "inflight":
            assert await asyncio.to_thread(completed.wait, 5), events
        if mode == "reordered":
            assert not any(name.endswith(".txt") for name, _ in events)
        assert len(state.requests) == 1 and admitted.is_set() == early, events
        if mixed:
            assert (workspace / "first.txt").read_text(encoding="utf-8") == "first-contents"
        if mode == "revoked":
            response = await client.patch("/api/v1/tools/selection", json={"agent_id": "default", "changes": [{
                "tool_id": "read_file", "execution_enabled": False, "model_visible": False,
            }]})
            changed, = response.raise_for_status().json()["data"]
            assert changed["tool_id"] == "read_file" and not changed["execution_enabled"]
        if mode == "changed":
            (workspace / "first.txt").write_text("fresh-contents", encoding="utf-8")
        if first_timeout_ms is not None:
            # A 已读完，B 仍在生成，整组采用不能重新计算 A 的期限。
            await asyncio.sleep(first_timeout_ms / 1000)
            assert len(state.requests) == 1 and completed.is_set()
        if mode == "pause":
            query = {"session_id": session, "thread_id": opened["thread_id"]}
            pause = (await client.post("/api/v1/jobs/control", params=query, json={
                "action": "pause", "operation_id": uuid4().hex,
            })).raise_for_status().json()["data"]
            assert pause["advancement_paused"] and pause["execution_id"] == opened["execution_id"]
        events.append(("release_group", monotonic()))
        release.set()
        if mode == "pause":
            async with asyncio.timeout(20):
                while True:
                    snapshot = (await client.get("/api/v1/jobs/control", params=query)).raise_for_status().json()["data"]
                    if snapshot["state"] == "paused":
                        break
                    assert snapshot["state"] == "pausing"
                    await asyncio.sleep(0.05)
            assert len(state.requests) == 1 and completed.is_set() and not any(n == "second.txt" for n, _ in events)
            resume = await client.post("/api/v1/jobs/control", params=query, json={
                "action": "resume", "expected_execution_id": pause["execution_id"], "expected_pause_id": pause["pause_id"],
            })
            assert not resume.raise_for_status().json()["data"]["advancement_paused"]
        if mode in {"approval", "approval_tail"}:
            approval, = await read_approvals(client, job)
            if mixed:
                assert completed.is_set() and (workspace / "first.txt").read_bytes() == b"first-contents"
                assert len(approval["actions"]) == 1
            else:
                assert not started.is_set() and not admitted.is_set()
            approved = await client.post(f"/api/v1/jobs/{job}/approvals", json={
                "command_id": "approve-read", "checkpoint_id": approval["checkpoint_id"], "responses": [{
                    "approval_id": approval["approval_id"], "decisions": [
                        {"tool_call_id": action["tool_call_id"], "type": "approve"} for action in approval["actions"]
                    ],
                }],
            })
            approved.raise_for_status()
        if mode == "inflight":
            assert await asyncio.to_thread(admitted.wait, 5)
            assert len(state.requests) == 1
            finish.set()
        await wait_for_job_done(client, job, max_attempts=20)
        assert len(state.requests) == 2
        body = state.requests[1]["body"]
        if mode == "revoked":
            outputs = [item for item in body["input"] if item.get("type") == "function_call_output"]
            assert [item["call_id"] for item in outputs] == ["call-1-first", "call-1-second"]
            assert "first-contents" in outputs[0]["output"] and "禁用" in outputs[1]["output"]
            assert "second-contents" not in json.dumps(body)
        else:
            _verify(body, 1, "PermissionError" if mode == "read_error" else "first-contents", mixed=mixed)
        names = [name for name, _ in events]
        if mixed:
            assert (workspace / "first.txt").read_text(encoding="utf-8") == "fresh-contents"
            assert names.index("result-call-1-first") < names.index("invoke-call-1-second")
        assert names.count("first.txt") == 1
        assert names.count("second.txt") == (0 if mixed or mode == "revoked" else 1)
        assert names.count("result-call-1-first") == names.count("result-call-1-second") == 1
    finally:
        finish.set()
        release.set()
        (context.artifacts_dir / "read-events.json").write_text(json.dumps(events), encoding="utf-8")


@pytest.mark.parametrize("mode", ["disconnect", "interrupt", "steer"])
async def test_adopted_tool_survives_stream_closure(fallback_backend, monkeypatch, mode):
    client, workspace, _context, state, _ = fallback_backend
    (workspace / "first.txt").write_text("adopted-read-contents", encoding="utf-8")
    release, started = Event(), Event()
    reply = upstream.responses_reply_frames
    read = ResourceNavigation._read_bytes
    received = []

    def gate(ordinal, frame):
        if ordinal == 1 and frame.event == "response.output_item.done" and frame.payload["output_index"] == 0:
            if not release.wait(20):
                raise TimeoutError("等待断流或替换旧请求超时")
            return False
        return True

    def observe(owner, path, *args, **kwargs):
        data = read(owner, path, *args, **kwargs)
        if path.name == "first.txt":
            received.append(data)
            started.set()
        return data

    monkeypatch.setattr(upstream, "responses_reply_frames",
                        lambda ordinal, **kwargs: _frames(ordinal) if ordinal == 1 else reply(ordinal, **kwargs))
    monkeypatch.setattr(ResourceNavigation, "_read_bytes", observe)
    state.after_frame = gate
    session, opened = await _start(client)
    job = opened["job_id"]
    thread = opened["thread_id"]
    owner = f"/api/v1/sessions/{session}/threads/{thread}"
    try:
        assert await asyncio.to_thread(started.wait, 15)
        assert len(state.requests) == 1
        if mode == "interrupt":
            response = await client.post("/api/v1/jobs/control", params={"session_id": session, "thread_id": thread},
                                         json={"action": "interrupt", "operation_id": uuid4().hex})
            assert response.raise_for_status().json()["data"]["interrupt_receipt"]["execution_id"] == opened["execution_id"]
        elif mode == "steer":
            response = await client.post(f"{owner}/messages", json={
                "operation_id": "steer-read", "message": {"content": "无需读取，直接回答。"},
                "run": {"delivery": "start_or_steer_turn"},
            })
            assert response.raise_for_status().json()["data"]["disposition"] == "pending_steering"
            async with asyncio.timeout(10):
                while len(state.requests) == 1:
                    await asyncio.sleep(0.05)
    finally:
        release.set()
    if mode != "steer":
        async with asyncio.timeout(15):
            while True:
                job_state = (await client.get(f"/api/v1/jobs/{job}")).raise_for_status().json()["data"]
                if job_state["status"] in {"cancelled", "failed", "completed", "timed_out"}:
                    break
                await asyncio.sleep(0.05)
        assert job_state["status"] == ("cancelled" if mode == "interrupt" else "failed")
        assert len(state.requests) == 1
    else:
        await wait_for_job_done(client, job, max_attempts=20)
        assert len(state.requests) == 2
        assert state.requests[1]["path"] == "/v1/responses"
        payload = state.requests[1]["body"]["input"]
        for kind in ("function_call", "function_call_output"):
            assert [item["call_id"] for item in payload if item.get("type") == kind] == ["call-1-first"]
        assert "adopted-read-contents" in json.dumps(payload)
        assert "无需读取" in json.dumps(payload, ensure_ascii=False)
    events = (await client.get(
        f"/api/v1/sessions/{session}/turns/{opened['turn_id']}/message-stream/events",
        params={"thread_id": thread},
    )).raise_for_status().json()["data"]
    assert sum(event["type"] == "tool.started" for event in events) == 1
    assert sum(event["type"] == "tool.completed" for event in events) == 1
    assert received == [b"adopted-read-contents"]


def _responses_backup(config):
    options = config["profiles"]["provider.backup_1"]["settings"]["model_options"]
    options["api_mode"] = config["profiles"]["provider.primary"]["settings"]["model_options"]["api_mode"]


@pytest.mark.parametrize("fallback_backend", [_responses_backup], indirect=True)
async def test_unconfirmed_call_can_fallback_and_retry_before_adoption(fallback_backend, monkeypatch):
    """首个声明没有完成证明，备用模型重试后才有权执行同名调用。"""
    client, workspace, context, state, _ = fallback_backend
    (workspace / "first.txt").write_bytes(b"fresh-contents")
    (workspace / "second.txt").write_bytes(b"second-contents")
    record, read, reply = state.record, ResourceNavigation._read_bytes, upstream.responses_reply_frames
    reads = []

    def receive(path, authorization, body):
        ordinal = record(path, authorization, body)
        state.responses_failure = "partial_tool" if ordinal == 1 else None
        state.response_status = 503 if ordinal == 2 else 200
        return ordinal

    def observe(owner, path, *args, **kwargs):
        data = read(owner, path, *args, **kwargs)
        if path.name in {"first.txt", "second.txt"}:
            reads.append((len(state.requests), data))
        return data

    monkeypatch.setattr(upstream, "responses_reply_frames",
                        lambda ordinal, **kwargs: _frames(1) if ordinal in {1, 3} else reply(ordinal, **kwargs))
    monkeypatch.setattr(state, "record", receive)
    monkeypatch.setattr(ResourceNavigation, "_read_bytes", observe)
    session, opened = await _start(client)
    await wait_for_job_done(client, opened["job_id"], max_attempts=20)
    assert sorted(reads) == [(3, b"fresh-contents"), (3, b"second-contents")]
    assert [entry["path"] for entry in state.requests] == ["/v1/responses"] * 4
    bodies = [entry["body"] for entry in state.requests]
    assert [body["max_output_tokens"] for body in bodies] == [47, 89, 89, 47]
    assert bodies[1] == bodies[2]
    assert "call-1-first" not in json.dumps(bodies[:3])
    _verify(bodies[-1], 1, "fresh-contents")
    events = (await client.get(
        f"/api/v1/sessions/{session}/turns/{opened['turn_id']}/message-stream/events",
        params={"thread_id": opened["thread_id"]},
    )).raise_for_status().json()["data"]
    failed, = [event for event in events if event["type"] == "model.failed"]
    started = [event for event in events if event["type"] == "tool.started"]
    current, = {event["model_call_id"] for event in started}
    assert current != failed["model_call_id"]
    expected = [f"{current}:tool-call:call-1-{name}" for name in ("first", "second")]
    for kind in ("tool.started", "tool.completed"):
        assert sorted(event["tool_call_id"] for event in events if event["type"] == kind) == expected
    (context.artifacts_dir / "attempts.json").write_text(json.dumps(events), encoding="utf-8")


def _responses_workspace(context, model_port, gateway_port):
    workspace = prepare_communication_workspace(context, model_port, gateway_port)
    path = workspace / ".bkyd/workspace.jsonc"
    config = json.loads(path.read_text(encoding="utf-8"))
    config["settings"]["workspace"]["llm"]["providers"]["primary"]["models"]["default"]["model"] = "fixture-responses"
    options = config["profiles"]["provider.primary"]["settings"]["model_options"]
    options.update(endpoint="https://provider.invalid/v1", api_mode={
        "protocol": "responses", "model_info": {"supports_function_calling": True, "supports_reasoning": True},
        "supports_reasoning": {"reasoning_items": {"summary": True, "encrypted_content": True}},
    })
    path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    return workspace


@pytest.mark.parametrize("communication_case", [{
    "prepare_workspace": _responses_workspace, "backend_asgi_app": "tests.integration.backend.agents._itemized_tool_app:app",
}], indirect=True)
async def test_started_read_is_not_reexecuted_or_transferred_to_fork(communication_case, fork_deadlines):
    from tests.integration.backend.sessions.rollout_context.test_execution_history_storage import (
        _fork,
    )

    case = communication_case
    client = case.client
    control = case.replay.control
    session = await create_session(client, "强退后不重放已启动的工具")
    root = f"/api/v1/sessions/{session}"
    thread = (await client.get(root + "/main-thread")).raise_for_status().json()["data"]["thread_id"]
    first = case.workspace / "first.txt"
    first.write_bytes(b"not-delivered-marker")
    frames = _frames(1)
    output = frames[-1].payload["response"]["output"]
    call, = case.replay.plan_responses(session, thread, [output])
    second = next(index for index, frame in enumerate(frames)
                  if frame.event == "response.output_item.added" and frame.payload["output_index"] == 1)
    phase = f"model.response_frame/{second}"
    control.arm(call, phase)
    control.arm(call, "test.file_read.returned")
    try:
        sent = await client.post(root + "/messages", json=with_message_run_operation_id({
            "message": {"content": "读取工作区文件"}, "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        opened = await wait_for_opened_message(client, sent.raise_for_status().json()["data"])
        await asyncio.to_thread(control.acknowledged, call, phase, 30)
        await asyncio.to_thread(control.acknowledged, call, "test.file_read.returned", 10)
        case.record("before-kill", control.events)
        await case.hard_restart()
    finally:
        control.release(call, "test.file_read.returned")
        control.release(call, phase)
    async with asyncio.timeout(15):
        while True:
            stream = (await client.get(root + f"/turns/{opened['turn_id']}/message-stream/snapshot",
                                       params={"thread_id": thread})).raise_for_status().json()["data"]
            case.record("after-restart", stream)
            if stream.get("terminal_outcome") or stream["stream_status"] in {"completed", "failed", "interrupted"}:
                break
            await asyncio.sleep(0.1)
    assert stream["terminal_outcome"] == "execution_lost"
    point = (await client.get(root + "/fork-source-point", params={
        "mode": "full_rollout_copy", "thread_id": thread,
    })).raise_for_status().json()["data"]
    fork = await _fork(client, session, point, fork_deadlines, mode="full_rollout_copy", key="copy-after-file-read-loss")
    for source in (session, fork["session"]["session_id"]):
        rollout = (case.main_thread_node(source) / "rollout/rollout.jsonl").read_bytes()
        assert b"not-delivered-marker" not in rollout and b"call-1-second" not in rollout
        history = await client.post(f"/api/v1/sessions/{source}/history", json={"direction": "head", "turns": 10})
        assert history.raise_for_status().json()["data"]["items"]
        assert "not-delivered-marker" not in history.text
    assert [event["operation_id"] for event in control.events if event["phase"] == "model.request_received"] == [call]
    assert not any(event["phase"] == "test.tool_result.accepted" for event in control.events)
    case.record("after-kill", {"events": control.events, "stream": stream, "point": point, "fork": fork})


def _with_settings(config):
    config["settings"]["workspace"]["agents"]["default"]["tools"]["custom"].append({"tool_id": "search_settings"})


@pytest.mark.parametrize("fallback_backend", [_with_settings], indirect=True)
@pytest.mark.parametrize("kind", ["extension", "program", "write_disconnect", "write_conflict"])
async def test_confirmed_side_effect_or_extension_before_tail(fallback_backend, monkeypatch, kind):
    """真实工具和接收端。A 结算后仍扣住 B，断流和终帧冲突均不得重放。"""
    client, workspace, context, state, _ = fallback_backend
    marker = workspace / "once.txt"
    marker.write_text("once", encoding="utf-8")
    (workspace / "second.txt").write_bytes(b"second-contents")
    name, arguments = {
        "extension": ("invoke_extension_tool", {"tool_name": "search_settings", "arguments": {"query": "自动命名"}}),
        "program": ("run_code", {"code": 'await call("read_file", {"path": "second.txt"})'}),
    }.get(kind, ("edit_file", {"file_path": "once.txt", "old_string": "once", "new_string": "once!"}))
    reply = upstream.responses_reply_frames
    release, held, done = (Event() for _ in range(3))
    actual = []
    invoke = AgentToolNode._invoke_one

    def frames(ordinal, **kwargs):
        if ordinal != 1:
            return reply(ordinal, **kwargs)
        output = _frames(ordinal)[-1].payload["response"]["output"]
        output[0].update(name=name, arguments=json.dumps(arguments))
        group = responses_frames(response_id="resp-side-effect", model="gpt-4.1", output=output)
        if kind == "write_conflict":
            terminal = group[-1]
            response = {**terminal.payload["response"], "output": [{**output[0], "arguments": "{}"}, output[1]]}
            group = (*group[:-1], replace(terminal, payload={**terminal.payload, "response": response}))
        return group

    def gate(ordinal, frame):
        if ordinal == 1 and frame.event == "response.output_item.done" and frame.payload["output_index"] == 0:
            held.set()
            if not release.wait(25):
                raise TimeoutError("后续声明未释放")
            return kind != "write_disconnect"
        return True

    async def observe(node, call, *args, **kwargs):
        message = await invoke(node, call, *args, **kwargs)
        actual.append((call["id"], message.status, str(message.content)))
        if call["id"] == "call-1-first":
            done.set()
        return message

    monkeypatch.setattr(upstream, "responses_reply_frames", frames)
    monkeypatch.setattr(AgentToolNode, "_invoke_one", observe)
    state.after_frame = gate
    session, opened = await _start(client)
    root = f"/api/v1/sessions/{session}/turns/{opened['turn_id']}/message-stream"
    params = {"thread_id": opened["thread_id"]}
    try:
        assert await asyncio.to_thread(held.wait, 15)
        assert await asyncio.to_thread(done.wait, 12), actual
        assert len(state.requests) == 1
        assert actual[0][:2] == ("call-1-first", "success"), actual
        if name == "edit_file":
            assert marker.read_text() == "once!"
        if kind == "program":
            assert "second-contents" in actual[0][2]
        if kind == "extension":
            assert "automatic" in actual[0][2]
        # 先核实真实结算，再读取零订阅快照。结果可能已经交给历史，此时不能要求活动列表保留副本。
        async with asyncio.timeout(5):
            while True:
                early = (await client.get(root + "/events", params=params)).raise_for_status().json()["data"]
                if any(e["type"] == "tool.completed" for e in early):
                    break
                await asyncio.sleep(0.05)
        snapshot = (await client.get(root + "/snapshot", params=params)).raise_for_status().json()["data"]
        assert snapshot["stream_status"] == "open" and len(state.requests) == 1
        key = f"{snapshot['current_model_call_id']}:tool-call:call-1-first"
        adopted, = [e for e in early if e["payload"].get("adopted")]
        started, = [e for e in early if e["type"] == "tool.started"]
        completed, = [e for e in early if e["type"] == "tool.completed"]
        assert adopted["tool_call_id"] == started["tool_call_id"] == completed["tool_call_id"] == key
        assert adopted["event_seq"] < started["event_seq"] < completed["event_seq"] <= snapshot["snapshot_seq"]
        assert completed["payload"]["outcome"] == "success"
        if snapshot["tool_executions"]:
            execution, = snapshot["tool_executions"]
            assert execution["tool_call_id"] == key and execution["completed_seq"] == completed["event_seq"]
        else:
            early = (await client.get(root + "/events", params=params)).raise_for_status().json()["data"]
            assert any(e["type"] == "tool.items_committed" and e["event_seq"] <= snapshot["snapshot_seq"]
                       and any(i["tool_call_id"] == key and i["is_result"] for i in e["payload"]["items"])
                       for e in early)
        (context.artifacts_dir / "early.json").write_text(json.dumps({
            "snapshot": snapshot, "actual": actual, "events": early,
        }))
    finally:
        release.set()
    if kind in {"write_disconnect", "write_conflict"}:
        async with asyncio.timeout(15):
            while True:
                job = (await client.get("/api/v1/jobs/" + opened["job_id"])).raise_for_status().json()["data"]
                if job["status"] in {"failed", "completed", "cancelled"}:
                    break
                await asyncio.sleep(0.05)
        assert job["status"] == "failed" and len(state.requests) == 1
    else:
        await wait_for_job_done(client, opened["job_id"], max_attempts=25)
        assert len(state.requests) == 2
        _verify(state.requests[1]["body"], 1, "")
    events = (await client.get(root + "/events", params=params)).raise_for_status().json()["data"]
    for event_type in ("tool.started", "tool.completed"):
        assert sum(e["type"] == event_type and e["tool_call_id"].endswith(":call-1-first") for e in events) == 1
    assert sum(row[0] == "call-1-first" for row in actual) == 1
    if name == "edit_file":
        assert marker.read_text() == "once!"


@pytest.mark.parametrize("communication_case", [{
    "resources": True, "prepare_workspace": _responses_workspace,
    "backend_asgi_app": "tests.integration.backend.agents._itemized_tool_app:app",
}], indirect=True)
@pytest.mark.parametrize("crash", [None, "before_handoff", "accepted"])
async def test_shell_writes_only_once_before_second_declaration(communication_case, crash):
    case = communication_case
    control = case.replay.control
    session = await create_session(case.client, "Shell 单项采用")
    root = f"/api/v1/sessions/{session}"
    thread = (await case.client.get(root + "/main-thread")).raise_for_status().json()["data"]["thread_id"]
    output = _frames(1)[-1].payload["response"]["output"]
    output[0].update(name="exec_command", arguments=json.dumps({"cmd": "echo once >> once.txt", "workdir": "."}))
    marker = case.workspace / "once.txt"
    (case.workspace / "second.txt").write_bytes(b"second-contents")
    calls = case.replay.plan_responses(session, thread, [output] if crash else [output, "操作完成。"])
    tail = "model.response_frame/5"
    accepted = calls[0] + ":tool-call:call-1-first"
    control.arm(calls[0], tail)
    handoff = "test.tool_result." + (crash or "accepted")
    control.arm(accepted, handoff)
    try:
        response = await case.client.post(root + "/messages", json=with_message_run_operation_id({
            "message": {"content": "运行命令并读取文件"}, "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        opened = await wait_for_opened_message(case.client, response.raise_for_status().json()["data"])
        await asyncio.to_thread(control.acknowledged, calls[0], tail, 25)
        await asyncio.to_thread(control.acknowledged, accepted, handoff, 25)
        assert marker.read_text().splitlines() == ["once"]
        assert [e["operation_id"] for e in control.events if e["phase"] == "model.request_received"] == calls[:1]
        case.record("shell-before-tail", control.events)
        if crash:
            await case.hard_restart()
    finally:
        control.release(accepted, handoff)
        control.release(calls[0], tail)
    if crash:
        async with asyncio.timeout(15):
            while True:
                snap = (await case.client.get(root + f"/turns/{opened['turn_id']}/message-stream/snapshot",
                                              params={"thread_id": thread})).raise_for_status().json()["data"]
                if snap.get("terminal_outcome"):
                    break
                await asyncio.sleep(0.1)
        assert snap["terminal_outcome"] == "execution_lost"
        if crash == "before_handoff":
            assert not any(e["phase"] == "test.tool_result.accepted" for e in control.events)
        case.record("shell-restart", snap)
    else:
        await wait_for_job_done(case.client, opened["job_id"], max_attempts=30)
        captured = json.loads((case.replay.artifacts / (calls[1] + ".json")).read_text())
        assert captured["identity"]["session_id"] == session and captured["identity"]["thread_id"] == thread
        _verify(captured["request"], 1, "success")
        # 首项在第二项声明前完成。完整响应再次携带声明，冷读仍须沿原调用归并。
        async def history(*, cold=False):
            url = f"{root}/threads/{thread}/history"
            summary = await case.client.post(url, json={"direction": "tail", "turns": 1})
            assert summary.status_code == 200, summary.text
            view = summary.json()["data"]
            response = await case.client.post(url, json={
                "direction": "tail", "turn_ids": [opened["turn_id"]], "include": ["activity_outline"],
                "source_view_id": view["source_view_id"], "source_view_revision": view["source_view_revision"],
            })
            assert response.status_code == 200, response.text
            pages = [response.json()["data"]]
            while cursor := pages[0]["before_cursor"]:
                assert len(pages) < 4
                older = await case.client.post(url, json={"direction": "before", "cursor": cursor})
                assert older.status_code == 200, older.text
                pages.insert(0, older.json()["data"])
            # 重启后使用原生后端的默认页长。
            assert len(pages) == (1 if cold else 3)
            for previous, current in pairwise(pages):
                newer = await case.client.post(url, json={"direction": "after", "cursor": previous["after_cursor"]})
                assert newer.status_code == 200, newer.text
                assert newer.json()["data"]["items"][0]["response_items"] == current["items"][0]["response_items"]
            tools = []
            for page in pages:
                turn, = page["items"]
                assert turn["activity_stats"]["counts"]["tool_count"] == 2
                tools.extend(part for part in turn["response_items"] if part["kind"] in {"tool_call", "tool_result"})
            assert len(tools) == 4
            first, result, second, _ = [part["source"] for part in tools]
            assert datetime.fromisoformat(result["created_at"]) - datetime.fromisoformat(first["created_at"]) == timedelta(microseconds=8325)
            assert second["elapsed_ms"] == 0
            detail = await case.client.post(url, json={
                "turn_ids": [opened["turn_id"]], "include": ["tool_call", "tool_result"],
                "source_view_id": view["source_view_id"], "source_view_revision": view["source_view_revision"],
                "item_ids": [part["source"]["item_id"] for part in tools],
            })
            assert detail.status_code == 200, detail.text
            assert [item["source"] for item in detail.json()["data"]["items"][0]["response_items"]] == [
                part["source"] for part in tools
            ]
            for suffix in ("first", "second"):
                pair = [part for part in tools if part["tool_call_id"].endswith(f"call-1-{suffix}")]
                assert [part["kind"] for part in pair] == ["tool_call", "tool_result"]
            return [(part["id"], part["source"]["logical_item_ordinal"], part["source"]["elapsed_ms"]) for part in tools]

        baseline = await history()
        assert await history() == baseline
        await case.hard_restart()
        assert await history(cold=True) == baseline
        case.record("shell-history", baseline)
    assert marker.read_text().splitlines() == ["once"]
    assert [e["operation_id"] for e in control.events if e["phase"] == "model.request_received"] == calls
    case.record("shell-finished", control.events)


def _messages(config, *, chat=False, streaming=True):
    options = config["profiles"]["provider.primary"]["settings"]["model_options"]
    options["api_mode"] = {
        "protocol": "chat_completions" if chat else "anthropic_messages", "streaming": streaming,
        "model_info": {"supports_function_calling": True}, "supports_reasoning": {},
    }
    workspace = config["settings"]["workspace"]
    plan = workspace["llm"]["model_plans"]["default"]
    plan["primary"].pop("request_options")
    plan["fallbacks"] = []
    if not chat:
        options.update(custom_llm_provider="anthropic", endpoint=options["endpoint"].removesuffix("/v1"))
        workspace["llm"]["providers"]["primary"]["models"]["default"]["model"] = "anthropic/claude-3-5-sonnet-20241022"


@pytest.mark.parametrize(("protocol", "fallback_backend"), [
    ("chat", lambda config: _messages(config, chat=True)),
    ("anthropic", _messages),
    ("nonstream", lambda config: _messages(config, streaming=False)),
], indirect=["fallback_backend"])
async def test_adapter_without_item_proof_waits_for_complete_response(fallback_backend, monkeypatch, protocol):
    client, workspace, context, state, _ = fallback_backend
    (workspace / "README.md").write_text("native-tool-marker", encoding="utf-8")
    # 使用 SDK 随包的 beta 头配置，避免首请求依赖 GitHub。协议和 HTTP 仍走原入口。
    monkeypatch.setenv("LITELLM_LOCAL_ANTHROPIC_BETA_HEADERS", "true")
    record, invoke = state.record, AgentToolNode._invoke_one
    held, release, started = Event(), Event(), Event()
    executions = []

    def receive(path, authorization, body):
        ordinal = record(path, authorization, body)
        state.call_tool = ordinal == 1
        state.output_tool_name = "read_file" if ordinal == 1 else None
        return ordinal

    def gate(ordinal, frame):
        if ordinal == 1 and not held.is_set() and (protocol == "chat" or frame.event == "content_block_stop"):
            held.set()
            if not release.wait(15):
                raise TimeoutError("等待完整响应超时")

    async def observe(node, call, *args, **kwargs):
        executions.append(call["id"])
        started.set()
        return await invoke(node, call, *args, **kwargs)

    monkeypatch.setattr(state, "record", receive)
    monkeypatch.setattr(AgentToolNode, "_invoke_one", observe)
    state.after_frame = gate
    _, opened = await _start(client)
    try:
        if protocol != "nonstream":
            assert await asyncio.to_thread(held.wait, 12)
            assert not await asyncio.to_thread(started.wait, 0.4)
            assert len(state.requests) == 1
    finally:
        release.set()
    await wait_for_job_done(client, opened["job_id"], max_attempts=20)
    assert len(state.requests) == 2 and len(executions) == 1
    request = state.requests[1]["body"]
    assert "native-tool-marker" in json.dumps(request["messages"])
    assert bool(request.get("stream")) == (protocol != "nonstream")
    (context.artifacts_dir / "adapter.json").write_text(json.dumps({"calls": executions, "requests": state.requests}))


async def test_steer_keeps_accepted_write_behind_running_read(fallback_backend, monkeypatch):
    """A 在途、B 已采用而等待冲突锁、C 参数未完成。引导只能截去 C。"""
    from datetime import UTC, datetime, timedelta

    from app import main
    from app.core.workspace_identity import load_or_create_workspace_id

    client, workspace, context, state, _ = fallback_backend
    first = workspace / "first.txt"
    first.write_bytes(b"first-contents")
    started, finish, blocked, release = (Event() for _ in range(4))
    read, reply = ResourceNavigation._read_bytes, upstream.responses_reply_frames

    def frames(ordinal, **kwargs):
        if ordinal != 1:
            return reply(ordinal, **kwargs)
        output = _frames(1, mixed=True)[-1].payload["response"]["output"]
        output.append({**output[-1], "id": "fc-tail", "call_id": "excluded-tail",
                       "arguments": json.dumps({"file_path": first.name, "old_string": "fresh-contents",
                                                "new_string": "wrong"})})
        return responses_frames(response_id="steered", model="gpt-4.1", output=output,
                                usage={"input_tokens": 10, "output_tokens": 1, "total_tokens": 11})

    def gate(ordinal, frame):
        if ordinal == 1 and frame.event == "response.function_call_arguments.delta" and frame.payload["output_index"] == 2:
            blocked.set()
            if not release.wait(25):
                raise TimeoutError("引导未截断 C")

    def observe(owner, path, *args, **kwargs):
        if path == first and not started.is_set():
            started.set()
            if not finish.wait(25):
                raise TimeoutError("A 未释放")
        return read(owner, path, *args, **kwargs)

    state.after_frame = gate
    monkeypatch.setattr(upstream, "responses_reply_frames", frames)
    monkeypatch.setattr(ResourceNavigation, "_read_bytes", observe)
    session, opened = await _start(client)
    thread = opened["thread_id"]
    owner = f"/api/v1/sessions/{session}/threads/{thread}"
    url = f"/api/v1/sessions/{session}/turns/{opened['turn_id']}/message-stream/events"

    async def events():
        return (await client.get(url, params={"thread_id": thread})).raise_for_status().json()["data"]

    try:
        assert await asyncio.to_thread(blocked.wait, 15)
        assert await asyncio.to_thread(started.wait, 5)
        async with asyncio.timeout(6):
            while True:
                before = await events()
                if sum(bool(e["payload"].get("adopted")) for e in before) == 2:
                    break
                await asyncio.sleep(0.05)
        assert sum(e["type"] == "tool.started" for e in before) == 1
        payload = {"operation_id": "steer-between", "message": {"content": "停止后续编辑。"},
                   "run": {"delivery": "start_or_steer_turn"}}
        for _ in range(2):
            steering = await client.post(owner + "/messages", json=payload)
            assert steering.raise_for_status().json()["data"]["disposition"] == "pending_steering"
        async with asyncio.timeout(8):
            while not any(e["payload"].get("completion_reason") == "steer" for e in await events()):
                await asyncio.sleep(0.05)
        assert len(state.requests) == 1 and first.read_bytes() == b"first-contents"
        finish.set()
        await wait_for_job_done(client, opened["job_id"], max_attempts=25)
    finally:
        finish.set()
        release.set()
    accepted = (await client.get(owner + "/message-submissions/steer-between")).raise_for_status().json()["data"]["accepted"]
    assert accepted["disposition"] == "applied" and accepted["execution_id"] == opened["execution_id"]
    assert first.read_bytes() == b"fresh-contents"
    assert len(state.requests) == 2
    body = state.requests[-1]["body"]
    _verify(body, 1, "first-contents", mixed=True)
    wire = json.dumps(body["input"], ensure_ascii=False)
    assert wire.count("停止后续编辑。") == 1 and "excluded-tail" not in wire
    after = await events()
    for event in ("tool.started", "tool.completed"):
        assert [e["tool_call_id"].split(":")[-1] for e in after if e["type"] == event] == ["call-1-first", "call-1-second"]
    meter = main.app.state.workspace_container_registry.get(load_or_create_workspace_id(workspace)).provider_usage.store
    now = datetime.now(UTC)
    async with asyncio.timeout(10):
        while True:
            rows = [r for r in meter.details(start_day=(now - timedelta(days=1)).date().isoformat(),
                                             end_day=now.date().isoformat()) if r.session_id == session]
            if len(rows) >= 2:
                break
            await asyncio.sleep(0.05)
    assert sorted(r.status for r in rows) == ["cancelled", "succeeded"]
    assert len({r.attempt_id for r in rows}) == 2
    assert [(r.quantities["input_tokens"], r.quantities["output_tokens"]) for r in rows] == [(10, 1)] * 2
    (context.artifacts_dir / "steer-between.json").write_text(json.dumps({
        "receipt": accepted, "before": before, "after": after, "usage": [r.model_dump(mode="json") for r in rows],
    }))
