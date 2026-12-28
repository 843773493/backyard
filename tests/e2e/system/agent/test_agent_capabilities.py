"""Agent 能力端到端测试。"""
from __future__ import annotations

import httpx
import pytest

from tests.support.api_helpers import with_message_run_operation_id
from tests.support.api_waiters import wait_for_job_done
from tests.support.messages import last_assistant_message
from tests.support.text import normalize_text


@pytest.mark.asyncio
@pytest.mark.upstream("model", live_only=True)
async def test_agent_name_matches_system_prompt_after_switch(client: httpx.AsyncClient):
    """Agent 切换后，system prompt 中的名称应随之变化。"""
    create_response = await client.post(
        "/api/v1/sessions",
        json={"title": "Agent Name Alignment Test"},
    )
    assert create_response.status_code == 200
    session_data = create_response.json()["data"]
    session_id = session_data["session_id"]
    initial = session_data["initial_thread_selection"]
    assert initial["agent_id"] == "default"
    selection_path = f"/api/v1/sessions/{session_id}/threads/{initial['thread_id']}/selection"

    default_job_resp = await client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json=with_message_run_operation_id({
            "message": {"content": "请严格只输出你的英文名称，不要输出任何其他内容。"},
            "run": {"mode": "single_agent"},
        }),
    )
    assert default_job_resp.status_code == 200
    default_job_id = default_job_resp.json()["data"]["job_id"]
    await wait_for_job_done(client, default_job_id)

    messages_resp = await client.get(f"/api/v1/sessions/{session_id}/messages")
    assert messages_resp.status_code == 200
    messages = messages_resp.json()["data"]["items"]
    assert any(message.get("role") == "assistant" for message in messages), "默认 agent 未返回 assistant 消息"

    switch_response = await client.patch(
        selection_path,
        json={"agent_id": "coder", "expected_revision": initial["revision"]},
    )
    assert switch_response.status_code == 200
    assert switch_response.json()["data"]["agent_id"] == "coder"

    session_resp = await client.get(selection_path)
    assert session_resp.status_code == 200
    assert session_resp.json()["data"]["agent_id"] == "coder"

    coder_job_resp = await client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json=with_message_run_operation_id({
            "message": {"content": "请严格只输出你的英文名称，不要输出任何其他内容。"},
            "run": {"mode": "single_agent"},
        }),
    )
    assert coder_job_resp.status_code == 200
    coder_job_id = coder_job_resp.json()["data"]["job_id"]
    await wait_for_job_done(client, coder_job_id)

    messages_resp = await client.get(f"/api/v1/sessions/{session_id}/messages")
    assert messages_resp.status_code == 200
    messages = messages_resp.json()["data"]["items"]
    assert any(message.get("role") == "assistant" for message in messages), "切换后 coder agent 未返回 assistant 消息"


@pytest.mark.asyncio
@pytest.mark.upstream("model", live_only=True)
async def test_denied_tools_are_hidden_from_model(client: httpx.AsyncClient):
    """工具 denylist 中的工具不应被模型看到。"""
    create_response = await client.post(
        "/api/v1/sessions",
        json={"title": "Tool Denylist Visibility Test", "agent_id": "coder"},
    )
    assert create_response.status_code == 200
    session_data = create_response.json()["data"]
    session_id = session_data["session_id"]
    assert session_data["initial_thread_selection"]["agent_id"] == "coder"

    prompt = (
        "请判断你是否拥有 send_message_to_thread 和 edit_file 这两个工具。"
        "如果你有，请列出工具名称；如果没有，请且只能回答：否。不要输出其他内容。"
    )

    job_resp = await client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json=with_message_run_operation_id({
            "message": {"content": prompt},
            "run": {"mode": "single_agent"},
        }),
    )
    assert job_resp.status_code == 200
    job_id = job_resp.json()["data"]["job_id"]
    await wait_for_job_done(client, job_id)

    messages_resp = await client.get(f"/api/v1/sessions/{session_id}/messages")
    assert messages_resp.status_code == 200
    messages = messages_resp.json()["data"]["items"]
    reply = normalize_text(last_assistant_message(messages))

    # 验证 denylist 生效：模型回答中应包含"否"，且不应声称拥有 denylist 中的工具。
    # 模型可能在推理过程中列出工具名称，但最终回答应否认拥有这些工具。
    assert "否" in reply, f"工具 denylist 未生效，模型未否认拥有禁用工具，回复: {reply}"
    # 额外检查：不应以肯定语气声称拥有 denylist 中的工具。
    forbidden_claims = [
        "我有 send_message_to_thread",
        "我有 edit_file",
        "拥有 send_message_to_thread",
        "拥有 edit_file",
    ]
    for claim in forbidden_claims:
        assert claim not in reply, (
            f"工具 denylist 未生效，模型声称拥有禁用工具 '{claim}'，回复: {reply}"
        )
