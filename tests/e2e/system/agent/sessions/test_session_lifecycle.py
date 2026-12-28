"""Session 生命周期端到端测试。"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from app.core.workspace_identity import read_workspace_id
from tests.support.api_helpers import read_job_trace, with_message_run_operation_id
from tests.support.api_waiters import wait_for_job_done
from tests.support.messages import last_assistant_message
from tests.support.ports import e2e_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.text import normalize_text


@pytest.fixture
async def information_client(
    request: pytest.FixtureRequest,
    e2e_workspace_root_path: str,
) -> AsyncIterator[httpx.AsyncClient]:
    # 信息投影真实读取资源 owner，由 Gateway 生命周期启动工作区及辅助服务。
    port = e2e_ports_for_file(Path(request.node.path)).port(21)
    gateway = await asyncio.to_thread(
        start_gateway_process,
        workspace_root=Path(e2e_workspace_root_path), port=port,
        default_backend_url=None,
    )
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            headers=LOCAL_TOKEN_HEADERS, timeout=30,
        ) as client:
            health = await client.get("/api/gateway/health")
            assert health.status_code == 200, health.text
            owner = {
                "gateway_id": health.json()["data"]["gateway_id"],
                "workspace_id": read_workspace_id(Path(e2e_workspace_root_path)),
            }
            response = await client.get("/api/gateway/workspaces")
            assert response.status_code == 200, response.text
            workspaces = response.json()["data"]
            assert workspaces["active_workspace"] == owner
            targets = [item for item in workspaces["items"] if all(item[key] == value for key, value in owner.items())]
            assert len(targets) == 1 and targets[0]["connection_kind"] == "local"
            client.headers.update({
                "X-Backyard-Target-Gateway-Id": owner["gateway_id"],
                "X-Backyard-Workspace-Id": owner["workspace_id"],
            })
            yield client
    finally:
        await asyncio.to_thread(close_gateway_process, gateway)


@pytest.mark.asyncio
async def test_session_information_uses_backend_identity_without_physical_paths(
    information_client: httpx.AsyncClient,
    e2e_workspace_root_path: str,
):
    client = information_client
    create_response = await client.post(
        "/api/v1/sessions",
        json={"title": "Session Information Test"},
    )
    assert create_response.status_code == 200
    session = create_response.json()["data"]

    response = await client.get(
        f"/api/v1/sessions/{session['session_id']}/information"
    )
    assert response.status_code == 200
    payload = response.json()
    information = payload["data"]

    expected_root = str(Path(e2e_workspace_root_path).resolve())
    assert payload["request_id"] == response.headers["X-Request-ID"]
    assert information["kind"] == "session_diagnostic_snapshot"
    assert information["schema_version"] == 2
    assert information["session"]["session_id"] == session["session_id"]
    assert information["session"]["parent_session_id"] is None
    assert information["workspace"]["workspace_id"] == session["workspace_id"]
    assert "root_path" not in information["workspace"]
    assert "storage_path" not in information
    assert expected_root not in response.text
    assert information["execution"] == {
        "job_id": None,
        "status": "idle",
        "current_tool": None,
        "last_error": None,
        "last_error_truncated": False,
    }
    assert information["trace"] == {
        "observed_event_count": 0,
        "last_event_id": None,
        "last_event_type": None,
        "last_event_at": None,
        "truncated": False,
    }
    assert information["relations"] == {
        "child_count": 0,
        "child_ids": [],
        "child_ids_truncated": False,
    }
    assert information["resources"] == {
        "active": [],
        "recent_closed": [],
        "active_count": 0,
        "recent_closed_count": 0,
        "active_truncated": False,
        "recent_closed_truncated": False,
        "historical_omitted": True,
    }
    assert information["recent_errors"] == []


@pytest.mark.upstream("model", live_only=True)
@pytest.mark.asyncio
async def test_create_session_and_send_message(client: httpx.AsyncClient):
    """创建会话并发送消息，验证后端可正常接受请求。"""
    response = await client.post(
        "/api/v1/sessions",
        json={"title": "Session Lifecycle Test"},
    )
    assert response.status_code == 200
    session_id = response.json()["data"]["session_id"]

    message_response = await client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json=with_message_run_operation_id({
            "message": {"content": "简单回复一句话：你好，我是测试助手"},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }),
    )
    assert message_response.status_code == 200
    job_id = message_response.json()["data"]["job_id"]

    job_data = await wait_for_job_done(client, job_id)
    assert job_data["status"] in {"completed", "succeeded"}


@pytest.mark.upstream("model", live_only=True)
@pytest.mark.asyncio
async def test_full_session_flow(client: httpx.AsyncClient):
    """完整 session 流：创建 → 发送消息 → 等待完成 → 验证消息历史。"""
    create_session_response = await client.post(
        "/api/v1/sessions",
        json={"title": "E2E Test Session"},
    )
    assert create_session_response.status_code == 200
    session_id = create_session_response.json()["data"]["session_id"]

    start_job_response = await client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json=with_message_run_operation_id({
            "message": {"content": "你好，请简单回复一句话。"},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }),
    )
    assert start_job_response.status_code == 200
    job_id = start_job_response.json()["data"]["job_id"]

    job_data = await wait_for_job_done(client, job_id)
    assert job_data["status"] in {"completed", "succeeded"}

    messages_response = await client.get(f"/api/v1/sessions/{session_id}/messages")
    assert messages_response.status_code == 200
    messages = messages_response.json()["data"]["items"]
    assistant_reply = normalize_text(last_assistant_message(messages))

    assert assistant_reply
    assert len(messages) >= 2


@pytest.mark.upstream("model", live_only=True)
@pytest.mark.asyncio
async def test_frontend_response_diagnostic_flow(client: httpx.AsyncClient):
    """诊断型 e2e：排查前端拿不到响应时后端链路状态。"""
    create_session_response = await client.post(
        "/api/v1/sessions",
        json={"title": "Frontend Response Diagnostic Session"},
    )
    assert create_session_response.status_code == 200
    session_id = create_session_response.json()["data"]["session_id"]

    message_content = "请只回复一句简短的中文问候。"
    start_job_response = await client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json=with_message_run_operation_id({
            "message": {"content": message_content},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }),
    )
    assert start_job_response.status_code == 200
    accepted = start_job_response.json()["data"]
    message_id = accepted["message_id"]
    job_id = accepted["job_id"]

    assert accepted["status"] in {"accepted", "queued", "running"}
    assert message_id
    assert job_id

    job_data = await wait_for_job_done(client, job_id, max_attempts=90)
    assert job_data["job_id"] == job_id
    assert job_data["session_id"] == session_id
    assert job_data["status"] in {"completed", "succeeded"}

    events = await read_job_trace(client, session_id, job_id)
    assert events, "job 事件为空，说明后端没有完整发布执行轨迹"

    agent_end_events = [event for event in events if event["type"] == "agent_end"]
    job_completed_events = [event for event in events if event["type"] == "job_completed"]
    assert agent_end_events, "缺少 agent_end 事件"
    assert job_completed_events, "缺少 job_completed 事件"

    agent_end_final_texts = [
        normalize_text(str(event.get("payload", {}).get("final_text", "")))
        for event in agent_end_events
    ]
    assert any(agent_end_final_texts), "agent_end 的 final_text 为空"
    assert len({text for text in agent_end_final_texts if text}) == 1, "多个 agent_end final_text 不一致"

    messages_response = await client.get(f"/api/v1/sessions/{session_id}/messages")
    assert messages_response.status_code == 200
    messages = messages_response.json()["data"]["items"]
    assert len(messages) >= 2, "至少应该有 user 和 assistant 两条消息"

    assistant_reply = normalize_text(last_assistant_message(messages))
    assert assistant_reply, "assistant 回复为空"
    assert assistant_reply != normalize_text(message_content), "assistant 回复不应等于用户输入"
    assert assistant_reply == agent_end_final_texts[-1], "assistant 消息与 agent_end.final_text 不一致"

    created_user_message = next((msg for msg in messages if msg["message_id"] == message_id), None)
    assert created_user_message is not None, "找不到刚创建的用户消息"
    assert created_user_message["role"] == "user"
    assert normalize_text(created_user_message["content"]) == normalize_text(message_content)

    print("Diagnostic flow completed successfully: accepted -> job_done -> events -> assistant reply")
