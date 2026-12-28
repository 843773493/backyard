"""验证 model stream replay 从子进程配置到业务结果的完整链路。"""
from __future__ import annotations

from collections.abc import Awaitable, Callable

import httpx
import pytest

from tests.support.api_waiters import wait_for_job_done
from tests.support.messages import last_assistant_message
from tests.support.trace import get_trace_payload

MODEL_STREAM_CONFIG_NAME = "model_stream.jsonc"


@pytest.mark.asyncio
async def test_replay_config_runs_full_business_chain(
    gateway_client: httpx.AsyncClient,
    chat_tool_run: Callable[[str], Awaitable[tuple[str, list[dict]]]],
) -> None:
    client = gateway_client
    create_response = await client.post(
        "/api/v1/sessions",
        json={"title": "Model stream replay E2E"},
    )
    assert create_response.status_code == 200, create_response.text
    session_id = create_response.json()["data"]["session_id"]

    job_id, events = await chat_tool_run(session_id)
    job = await wait_for_job_done(client, job_id)
    assert job["status"] in {"completed", "succeeded"}
    event_types = [event.get("type") for event in events]
    assert "agent_end" in event_types
    assert "text_delta" not in event_types
    assert "text_end" in event_types
    tool_start = next(event for event in events if event.get("type") == "tool_call_start")
    tool_end = next(event for event in events if event.get("type") == "tool_call_end")
    assert get_trace_payload(tool_start)["tool_name"] == "read_file"
    assert get_trace_payload(tool_start)["args"] == {"path": "README.md"}
    assert get_trace_payload(tool_end)["status"] == "success"
    assert "# 统一测试工作区" in str(get_trace_payload(tool_end)["result"])
    reasoning_text = "".join(
        str(get_trace_payload(event).get("text", ""))
        for event in events
        if event.get("type") == "text_end"
        and get_trace_payload(event).get("kind") == "reasoning"
    )
    assert reasoning_text == (
        "Chat Completions 先确认要读取的文件，再检查工具返回的证据，"
        "确认内容和当前问题一致后，再发起一次明确的 Chat Completions 工具调用。"
        "Chat Completions 工具已经返回，我先核对文件内容，确认结果和请求目标相符，"
        "再整理一份 Chat Completions 可复查的最终答复。"
    )

    messages_response = await client.get(f"/api/v1/sessions/{session_id}/messages")
    assert messages_response.status_code == 200, messages_response.text
    assert last_assistant_message(messages_response.json()["data"]["items"]) == (
        "Chat Completions 会说明检查结果，再给出 Chat Completions 可复查结论。"
    )
