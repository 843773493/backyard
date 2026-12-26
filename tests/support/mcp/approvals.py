"""通过真实 Agent 审批入口验证工具调用的装具。"""

from __future__ import annotations

import asyncio
import json

import pytest

from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.support.api_helpers import with_message_run_operation_id
from tests.support.api_waiters import wait_for_job_done
from tests.support.model_stream.debug_tool_calls import _tool_call


@pytest.fixture
def approval_plan():
    def plan(replay, session, thread, *, direct_calls=None, complete=True, call_offset=0):
        calls = direct_calls if direct_calls is not None else [_tool_call(
            call_index=index, name="invoke_extension_tool",
            arguments={"tool_name": "mcp__schema__probe", "arguments": {"proof": f"approval-{index}"}},
        ) for index in (call_offset + 1, call_offset + 2)]
        deltas: list[dict[str, object]] = [] if direct_calls is not None else [{"tool_calls": [_tool_call(
            call_index=call_offset, name="search_tools", arguments={"tool_ids": ["mcp__schema__probe"]},
        )]}]
        deltas.append({"tool_calls": calls})
        if complete:
            deltas.append({"content": "工具审批已按原调用逐一结算。"})
        interactions = []
        for index, delta in enumerate(deltas):
            entries = build_cassette(
                asset_id=f"mcp-approval-{index}", model="control-replay-model",
                url="https://opencode.ai/zen/v1/chat/completions",
                frames=chat_completion_frames(
                    response_id=f"chatcmpl-mcp-approval-{index}", model="control-replay-model",
                    deltas=({"role": "assistant", **delta},), finish_reason="tool_calls" if "tool_calls" in delta else "stop",
                ),
            ).raw["interactions"]
            assert isinstance(entries, list) and isinstance(entries[0], dict)
            interactions.append(entries[0])
        return replay.control.plan_model_calls(session, thread, interactions), calls
    return plan


@pytest.fixture
def read_approvals():
    async def read(client, job):
        for _ in range(400):
            response = await client.get(f"/api/v1/jobs/{job}/approvals")
            assert response.status_code == 200, response.text
            requests = response.json()["data"]
            if requests:
                return requests
            state = (await client.get(f"/api/v1/jobs/{job}")).json()["data"]
            assert state["status"] not in {"failed", "completed", "cancelled"}, state
            await asyncio.sleep(0.1)
        raise TimeoutError("真实 Agent 尚未进入工具审批")
    return read


@pytest.fixture
def registration_invoker(approval_plan, read_approvals):
    def bind(client, replay, endpoint, requests):
        async def invoke(session, index, request, decision=None):
            thread = (await client.get(f"/api/v1/sessions/{session}/main-thread")).json()["data"]["thread_id"]
            call = _tool_call(call_index=index, name="invoke_extension_tool",
                              arguments={"tool_name": "connections.manage", "arguments": {"request": request}})
            calls, _ = approval_plan(replay, session, thread, direct_calls=[call])
            accepted = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
                "message": {"content": f"管理 MCP 测试服务，步骤 {index}"},
                "run": {"mode": "single_agent", "agent_id": "default"},
            }))
            job = accepted.raise_for_status().json()["data"]["job_id"]
            if decision:
                approval, = await read_approvals(client, job)
                action, = approval["actions"]
                assert set(action["allowed_decisions"]) == {"approve", "reject"}
                assert action["args"]["request"]["definition"]["url"] == endpoint.url
                assert not requests
                response = await client.post(f"/api/v1/jobs/{job}/approvals", json={
                    "command_id": f"register-{index}", "checkpoint_id": approval["checkpoint_id"],
                    "responses": [{"approval_id": approval["approval_id"], "decisions": [
                        {"tool_call_id": call["id"], "type": decision},
                    ]}],
                })
                response.raise_for_status()
            await wait_for_job_done(client, job, max_attempts=160)
            if decision == "reject":
                return
            record = json.loads((replay.artifacts / f"{calls[-1]}.json").read_text())
            reply, = [item for item in record["request"]["messages"] if item.get("tool_call_id") == call["id"]]
            return json.loads(reply["content"])

        return invoke
    return bind
