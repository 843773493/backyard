"""手写 Live 协议帧与合成 SDP；真实 Gateway、Workspace、Thread 和工具，编程模型沿用 SSE 回放。"""

import asyncio
import json
from hashlib import sha256
from uuid import uuid4

import pytest
from aiohttp import web

from tests.support.api_helpers import create_session
from tests.support.communication.cases import _completed, _tool
from tests.support.communication.cases import (
    communication_case as communication_case,  # noqa: PLC0414
)
from tests.support.communication.workspace import prepare_communication_workspace
from tests.support.voice_exchange import append_confirmation


@pytest.fixture(autouse=True)
def voice_credentials(monkeypatch):
    monkeypatch.setenv("VOICE_FIXTURE_KEY", "synthetic")


def _workspace(context, model_port, gateway_port):
    workspace = prepare_communication_workspace(context, model_port, gateway_port)
    path = workspace / ".bkyd/workspace.jsonc"
    config = json.loads(path.read_text(encoding="utf-8"))
    settings = config["settings"]["workspace"]
    settings["agents"]["default"]["tools"]["confirmation_required"] = ["write_file"]
    settings["voice"] = {"realtime": {"model": {"provider_id": "voice", "model_id": "live"}}}
    settings["llm"]["providers"]["voice"] = {
        "name": "Live", "config_ref": "#/profiles/provider.voice",
        "models": {"live": {"model": "gpt-live-1.2", "config_ref": "#/profiles/model.voice.live"}},
    }
    config["profiles"]["provider.voice"] = {
        "extends": "context:workspace", "settings": {"model_options": {
            "endpoint": f"http://127.0.0.1:{model_port}/v1", "custom_llm_provider": "openai", "api_key": "${VOICE_FIXTURE_KEY}",
        }},
    }
    config["profiles"]["model.voice.live"] = {
        "extends": "context:provider/voice",
        "settings": {"model_options": {"mode": "realtime", "supported_endpoints": ["/v1/live/sessions"]}},
    }
    path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    return workspace


@pytest.fixture
async def live(communication_case):
    case = communication_case
    config = json.loads((case.workspace / ".bkyd/workspace.jsonc").read_text(encoding="utf-8"))
    endpoint = config["profiles"]["provider.voice"]["settings"]["model_options"]["endpoint"]
    app = web.Application()
    sessions = {}
    attached = asyncio.Queue()
    received = asyncio.Queue()

    async def create(request):
        assert request.headers["Authorization"] == "Bearer synthetic"
        sid = "live_" + uuid4().hex
        sessions[sid] = await request.json()
        return web.json_response({"session": {"id": sid}, "transport": {"type": "webrtc", "sdp": "test-answer"}})

    async def attach(request):
        assert request.headers["Authorization"] == "Bearer synthetic"
        sid = request.match_info["sid"]
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        await attached.put((socket, sessions[sid]))
        await socket.send_json({"type": "session.started", "session": {"id": sid}})
        async for message in socket:
            event = message.json()
            await received.put(event)
            if event["type"] == "session.close":
                break
            await socket.send_json(append_confirmation(event))
        return socket

    app.router.add_post("/v1/live/sessions", create)
    app.router.add_get("/v1/live/sessions/{sid}/attach", attach)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(endpoint.split(":")[-1].split("/")[0])
    await web.TCPSite(runner, "127.0.0.1", port).start()
    try:
        yield case, attached, received
    finally:
        await runner.cleanup()


@pytest.mark.parametrize("communication_case", [{"prepare_workspace": _workspace}], indirect=True)
async def test_voice_runs_original_thread_tool_once(communication_case, live):
    case, attached, received = live
    session = await create_session(case.client, "语音委派")
    main = await case.client.get(f"/api/v1/sessions/{session}/main-thread")
    thread = main.raise_for_status().json()["data"]["thread_id"]
    marker = uuid4().hex
    (case.workspace / "voice.txt").write_text(marker, encoding="utf-8")
    first, second = await case.plan(session, [
        _tool("read_file", {"path": "voice.txt"}, "read-voice"), {"content": marker},
    ])
    path = "/api/v1/voice/calls"
    response = await case.client.post(path, json={
        "session_id": session, "thread_id": thread, "sdp": "test-offer", "voice": "marin",
    })
    assert response.status_code == 200, response.text
    answer = response.json()["data"]
    assert answer == {"call_id": answer["call_id"], "sdp": "test-answer"}
    async with asyncio.timeout(45):
        socket, offer = await attached.get()
        assert offer["transport"] == {"type": "webrtc", "sdp": "test-offer"}
        assert offer["session"]["delegation"] == {"type": "client"}
        assert offer["session"]["audio"]["output"]["voice"] == "marin"
        assert "session.thinking.append" not in offer["session"]["client"]["data_channel"]["allowed_client_events"]
        for index, delta in enumerate(("请读取", "voice.txt")):
            frame = {"type": "session.input_transcript.delta", "event_id": str(index),
                     "delta": delta, "start_ms": index * 50, "end_ms": (index + 1) * 50}
            await socket.send_json(frame)
            await socket.send_json(frame)
        delegation = {"type": "session.delegation.created", "offset_ms": 100, "delegation": {"id": "d1"}}
        await socket.send_json(delegation)
        await socket.send_json(delegation)
        for expected in ("session.thinking.append", "session.thinking.append", "session.commentary.append"):
            event = await received.get()
            assert event["delegation_id"] == "d1" and event["type"] == expected, event
        assert marker in event["content"]
        assert "请读取voice.txt" in json.dumps(case.request(first)["messages"], ensure_ascii=False)
        assert marker in json.dumps(case.tool_result(session, first + ":tool-call:read-voice"))
        assert marker in json.dumps(case.request(second)["messages"])
        result = await case.client.delete(path + "/" + answer["call_id"])
        assert result.raise_for_status().json()["data"]["closed"]
        assert await received.get() == {"type": "session.close"}
        assert received.empty()


@pytest.mark.parametrize("communication_case", [{"prepare_workspace": _workspace}], indirect=True)
async def test_voice_steer_approval_pause_and_hangup(communication_case, live):
    case, attached, received = live
    client = case.client
    session = await create_session(client, "通话中的引导、审批和暂停")
    root = f"/api/v1/sessions/{session}"
    thread = (await client.get(f"{root}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    control = f"/api/v1/jobs/control?session_id={session}&thread_id={thread}"
    path = "/api/v1/voice/calls"
    target = {"session_id": session, "thread_id": thread}
    first, steered, write, rejected, resumed = await case.plan(session, [
        {"content": "被引导取代的回答"}, {"content": "共同执行的公开结果"},
        _tool("write_file", {"file_path": "forbidden.txt", "content": "禁止写入"}, "write-voice"),
        {"content": "已拒绝写入"}, {"content": "挂断后完成"},
    ])
    replay = case.replay.control
    response = await client.post(path, json={**target, "sdp": "test-offer"})
    call_id = response.raise_for_status().json()["data"]["call_id"]
    socket, _ = await attached.get()

    async def receipt(did):
        operation = "voice:" + sha256(f"{call_id}:{did}".encode()).hexdigest()
        result = await client.get(f"{root}/threads/{thread}/message-submissions/{operation}")
        return result.raise_for_status().json()["data"]["accepted"]

    async def delegate(index, text):
        did = str(index)
        await socket.send_json({"type": "session.input_transcript.delta", "event_id": f"delta-{index}",
                                "delta": text, "start_ms": index * 100, "end_ms": index * 100 + 50})
        await socket.send_json({"type": "session.delegation.created", "offset_ms": index * 100 + 50,
                                "delegation": {"id": did}})
        async with asyncio.timeout(25):
            for _ in range(2):
                ack = await received.get()
                assert ack["type"] == "session.thinking.append" and ack["delegation_id"] == did, ack
            assert "已接收" in ack["content"]
            return await receipt(did)

    phase = "model.response_ready"
    replay.arm(first, phase)
    replay.arm(steered, phase)
    replay.arm(resumed, phase)
    try:
        running = await delegate(1, "检查 README")
        assert running["disposition"] == "opened"
        await asyncio.to_thread(replay.acknowledged, first, phase, 45)
        await delegate(2, "仅检查标题")
        await asyncio.to_thread(replay.acknowledged, steered, phase, 45)
        applied = await receipt("2")
        assert applied["disposition"] == "applied"
        assert all(applied[key] == running[key] for key in ("turn_id", "job_id", "execution_id"))
        wire = json.dumps(case.request(steered)["messages"], ensure_ascii=False)
        assert "检查 README" in wire and "仅检查标题" in wire and "被引导取代的回答" not in wire
        replay.release(steered, phase)
        await _completed(client, running["job_id"])
        async with asyncio.timeout(15):
            result, shared = await received.get(), await received.get()
        assert result["type"] == "session.commentary.append" and result["content"] == "共同执行的公开结果"
        assert shared["type"] == "session.thinking.append" and shared["delegation_id"] == "2"

        pending = await delegate(3, "写入 forbidden.txt")
        job = pending["job_id"]
        async with asyncio.timeout(35):
            while True:
                approvals = (await client.get(f"/api/v1/jobs/{job}/approvals")).raise_for_status().json()["data"]
                if approvals:
                    break
                await asyncio.sleep(0.1)
        approval, = approvals
        action, = approval["actions"]
        assert action["name"] == "write_file" and not (case.workspace / "forbidden.txt").exists()
        response = await client.post(f"/api/v1/jobs/{job}/approvals", json={
            "command_id": "reject-voice-write", "checkpoint_id": approval["checkpoint_id"],
            "responses": [{"approval_id": approval["approval_id"], "decisions": [
                {"tool_call_id": action["tool_call_id"], "type": "reject", "message": "本次不允许写入"},
            ]}],
        })
        assert response.raise_for_status().json()["data"]["status"] in {"accepted", "consumed"}
        await _completed(client, job)
        async with asyncio.timeout(15):
            result = await received.get()
        assert result["delegation_id"] == "3" and result["content"] == "已拒绝写入"
        assert "本次不允许写入" in json.dumps(case.request(rejected)["messages"], ensure_ascii=False)
        assert not (case.workspace / "forbidden.txt").exists()

        pause = await client.post(control, json={"action": "pause", "operation_id": uuid4().hex})
        assert pause.raise_for_status().json()["data"]["state"] == "paused"
        queued = await delegate(4, "继续检查内容")
        assert queued["job_id"] is None and queued["disposition"] == "pending_steering"
        (await client.post(control, json={"action": "resume", "expected_execution_id": None, "expected_pause_id": pause.json()["data"]["pause_id"]})).raise_for_status()
        await asyncio.to_thread(replay.acknowledged, resumed, phase, 45)
        running = await receipt("4")
        assert running["job_id"] and "继续检查内容" in json.dumps(case.request(resumed)["messages"], ensure_ascii=False)
        (await client.delete(f"{path}/{call_id}")).raise_for_status()
        async with asyncio.timeout(5):
            assert await received.get() == {"type": "session.close"}
        next_call = await client.post(path, json={**target, "sdp": "next-offer"})
        next_id = next_call.raise_for_status().json()["data"]["call_id"]
        assert next_id != call_id
        await attached.get()
        replay.release(resumed, phase)
        await _completed(client, running["job_id"])
        assert (await receipt("4"))["execution_outcome"] == "completed"
        (await client.delete(f"{path}/{next_id}")).raise_for_status()
        async with asyncio.timeout(5):
            assert await received.get() == {"type": "session.close"}
        assert received.empty()
        assert [e["operation_id"] for e in replay.events if e["phase"] == "model.request_received"] == [
            first, steered, write, rejected, resumed,
        ]
    finally:
        for call in (first, steered, resumed):
            replay.release(call, phase)
        await client.delete(f"{path}/{call_id}")
