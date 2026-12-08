"""通过真实 Agent 审批入口验证工具调用的装具。"""

from __future__ import annotations

import asyncio

import pytest

from app.testing.model_stream import build_cassette, chat_completion_frames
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
