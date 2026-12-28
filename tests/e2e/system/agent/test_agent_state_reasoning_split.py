from __future__ import annotations

import json

import httpx
import pytest

from tests.support.api_helpers import (
    read_job_trace,
    read_llm_request_logs,
    with_message_run_operation_id,
)
from tests.support.api_waiters import wait_for_job_done
from tests.support.model_stream.config import (
    gateway_client as gateway_client,  # noqa: PLC0414
)
from tests.support.model_stream.config import (
    live_workspace_config as live_workspace_config,  # noqa: PLC0414
)


async def _send_message(client: httpx.AsyncClient, session_id: str, content: str) -> str:
    response = await client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json=with_message_run_operation_id({
            "message": {"content": content},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }),
    )
    assert response.status_code == 200
    return response.json()["data"]["job_id"]


async def _load_assistant_state_records(
    client: httpx.AsyncClient,
    session_id: str,
) -> list[dict]:
    state_response = await client.get(f"/api/v1/sessions/{session_id}/agent-state/messages")
    assert state_response.status_code == 200
    snapshot = state_response.json()["data"]
    records = [
        json.loads(line)
        for line in snapshot["jsonl"].splitlines()
        if line.strip()
    ]
    return [
        record for record in records if record.get("role") == "assistant"
    ]


@pytest.mark.asyncio
@pytest.mark.upstream("model", live_only=True)
async def test_agent_state_keeps_reasoning_and_final_text_separate(
    gateway_client: httpx.AsyncClient,
):
    """真实后端闭环：Agent State 中不应把模型思考和最终回复混成同一个字符串。"""
    client = gateway_client
    create_response = await client.post(
        "/api/v1/sessions",
        json={"title": "Agent State Reasoning Split E2E"},
    )
    assert create_response.status_code == 200
    session_id = create_response.json()["data"]["session_id"]

    # 简单复述可能直接得到零推理 token，使用两道有唯一答案的连续计算题。
    prompts = (
        ("请心算 137 × 249 - 86，不使用工具，只回复十进制整数。", str(137 * 249 - 86)),
        ("把上一轮的最终答案乘以 17 再加 53，不使用工具，只回复十进制整数。", str((137 * 249 - 86) * 17 + 53)),
    )
    call_ids = []
    for turn, (prompt, expected) in enumerate(prompts, start=1):
        job_id = await _send_message(client, session_id, prompt)
        job = await wait_for_job_done(client, job_id)
        assert job["status"] in {"completed", "succeeded"}

        records = await _load_assistant_state_records(client, session_id)
        assert len(records) == turn
        content = records[-1]["content"]
        assert isinstance(content, list)
        assert [block["type"] for block in content] == ["reasoning_content", "text"]
        assert content[0]["reasoning_content"].strip()
        assert content[1]["text"].strip() == expected

        # 原生正文和流式块坐标分开保存，Trace 按模型调用限定块身份。
        metadata = records[-1]["response_metadata"]
        assert metadata["phase"] == "final_answer"
        call_ids.append(metadata["model_call_id"])
        refs = metadata["content_part_refs"]
        assert [ref["index"] for ref in refs] == [0, 1]
        assert [ref["type"] for ref in refs] == [block["type"] for block in content]
        assert all(ref["id"].startswith("part_") for ref in refs)
        assert refs[0]["id"] != refs[1]["id"]
        events = await read_job_trace(client, session_id, job_id)
        starts = {
            event["part_id"]: event["payload"]["content_block_index"]
            for event in events if event["type"] == "text_start"
        }
        assert starts == {f"{call_ids[-1]}:block:{ref['id']}": ref["index"] for ref in refs}

    logs = await read_llm_request_logs(client, session_id)
    responses = [log["response"]["result"][0]["response_metadata"] for log in logs]
    assert [response["model_call_id"] for response in responses] == call_ids
    assert all(response["provider_id"] == "hyf_newapi" for response in responses)
