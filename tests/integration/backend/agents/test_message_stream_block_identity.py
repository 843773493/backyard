"""真实工具循环的临时块归属与重启后权威历史的模型调用身份一致。"""

from __future__ import annotations

import json

from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.communication.cases import (
    CommunicationCase,
    _completed,
    _tool,
)
from tests.support.communication.cases import (
    communication_case as communication_case,  # noqa: PLC0414 — 复用隔离进程及 model_stream
)


async def test_product_stream_hands_block_model_calls_to_history_after_restart(
    communication_case: CommunicationCase,
) -> None:
    case = communication_case
    (case.workspace / "identity-source.txt").write_text("identity-tool-result", encoding="utf-8")
    session = await create_session(case.client, "消息块模型归属")
    calls = await case.plan(session, [
        {**_tool("read_file", {"path": "identity-source.txt"}, "identity-read"), "content": "identity-before-tool"},
        {"content": "identity-after-tool"},
    ])
    accepted = await case.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "读取 identity-source.txt 后答复"},
        "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert accepted.status_code == 200, accepted.text
    result = accepted.json()["data"]
    await _completed(case.client, result["job_id"])
    tool_result = case.tool_result(session, calls[0] + ":tool-call:identity-read")
    assert tool_result["tool_outcome"] == "success" and tool_result["execution_confirmed"] is True
    content = tool_result["content"]
    assert isinstance(content, str) and "identity-tool-result" in content
    base = f"/api/v1/sessions/{session}/turns/{result['turn_id']}/message-stream"
    response = await case.client.get(base + "/events")
    assert response.status_code == 200, response.text
    events = response.json()["data"]
    block_owners = {event["block_id"]: event["model_call_id"] for event in events if event["type"] == "block.started"}
    assert set(block_owners.values()) == set(calls)
    canonical = case.main_thread_node(session) / "rollout/rollout.jsonl"
    original = canonical.read_bytes()
    snapshots = []
    for cold in (False, True):
        if cold:
            await case.hard_restart()
        response = await case.client.get(base + "/snapshot")
        assert response.status_code == 200, response.text
        snapshot = response.json()["data"]
        assert response.headers["X-Request-ID"] == response.json()["request_id"]
        if cold:
            assert snapshot["blocks"] == []
            assert snapshot["stream_epoch"] != snapshots[0]["stream_epoch"]
            assert snapshot["snapshot_seq"] < snapshots[0]["snapshot_seq"]
            stale = await case.client.get(base + "/events", params={
                "stream_epoch": snapshots[0]["stream_epoch"], "after_seq": snapshots[0]["snapshot_seq"],
            })
            assert stale.status_code == 410 and stale.json()["detail"]["code"] == "message_stream_epoch_gone"
        else:
            assert {block["block_id"]: block["model_call_id"] for block in snapshot["blocks"]} == block_owners
            assert snapshot["current_model_call_id"] == calls[-1]
            assert {block["text"] for block in snapshot["blocks"]} == {"identity-before-tool", "identity-after-tool"}
        assert snapshot["stream_status"] == "completed"
        page = await case.client.post(f"/api/v1/sessions/{session}/history", json={
            "turn_ids": [result["turn_id"]], "include": ["assistant_text", "final_response"],
        })
        assert page.status_code == 200, page.text
        turn, = page.json()["data"]["items"]
        assert [(part["kind"], part["text"], part["source"]["model_call_id"])
                for part in turn["response_items"] if part["kind"] in {"text", "final_text"}] == [
            ("text", "identity-before-tool", calls[0]), ("final_text", "identity-after-tool", calls[1]),
        ]
        traces = await case.client.get(f"/api/v1/sessions/{session}/traces")
        assert traces.status_code == 200, traces.text
        records = traces.json()["data"]["items"]
        assert not any(event["type"] == "text_delta" for event in records)
        assert [event["raw"]["payload"]["text"] for event in records if event["type"] == "text_end"] == [
            "identity-before-tool", "identity-after-tool",
        ]
        completed, = [event for event in records if event["type"] == "job_completed"]
        assert completed["job_id"] == result["job_id"]
        assert completed["raw"]["payload"]["result"] == "identity-after-tool"
        # 已收到全部事件的客户端以高水位重连，服务端返回终态快照控制帧。
        stream = await case.client.get(base, params={"after_seq": snapshot["snapshot_seq"], "stream_epoch": snapshot["stream_epoch"]})
        assert stream.status_code == 200, stream.text
        assert stream.headers["X-Message-Stream-Epoch"] == snapshot["stream_epoch"]
        frames = [frame["data"] for frame in map(json.loads, stream.text.splitlines()) if frame["type"] == "event"]
        control, = [frame for frame in frames if frame["type"] == "stream.snapshot"]
        core = {key: value for key, value in snapshot.items() if key not in {"session_id", "thread_id", "turn_id", "turn_stream_id"}}
        assert control["payload"] == core
        assert canonical.read_bytes() == original
        snapshots.append(snapshot)
    for key in ("turn_stream_id", "turn_id", "terminal_commit_id", "terminal_outcome"):
        assert snapshots[1][key] == snapshots[0][key]
    case.record("block-model-call-publication", {"calls": calls, "events": events, "snapshots": snapshots,
        "requests": [case.request(call) for call in calls], "tool_result": tool_result})
