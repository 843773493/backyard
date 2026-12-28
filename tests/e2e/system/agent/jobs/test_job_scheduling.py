"""Job 调度端到端测试。"""
from __future__ import annotations

import asyncio

import httpx
import pytest

from tests.support.api_helpers import read_job_trace, with_message_run_operation_id
from tests.support.api_waiters import wait_for_job_done, wait_for_jobs_done_concurrently
from tests.support.trace import trace_events


@pytest.mark.upstream("model", live_only=True)
@pytest.mark.asyncio
async def test_multiple_same_session_jobs_are_queued(client: httpx.AsyncClient):
    """同一 session 的多个 Job 串行排队执行。"""
    create_session_response = await client.post(
        "/api/v1/sessions",
        json={"title": "Same Session Queue Test"},
    )
    assert create_session_response.status_code == 200
    session_id = create_session_response.json()["data"]["session_id"]

    job_ids: list[str] = []
    dispatches: list[dict[str, object]] = []
    for i in range(3):
        response = await client.post(
            f"/api/v1/sessions/{session_id}/messages",
            json=with_message_run_operation_id({
                "message": {"content": f"Hello from job {i}"},
                "run": {"mode": "single_agent", "agent_id": "default"},
            }),
        )
        assert response.status_code == 200
        response_data = response.json()["data"]
        job_ids.append(response_data["job_id"])
        dispatch = response_data["dispatch"]
        dispatches.append(dispatch)
        assert response_data["status"] == dispatch["job_status"]
        assert dispatch["session_id"] == session_id
        assert dispatch["job_id"] == response_data["job_id"]
        assert dispatch["pending_job_count"] == dispatch["queued_job_count"] + 1
        print(f"Started queued job {i}: {job_ids[i]}")

    assert [dispatch["job_status"] for dispatch in dispatches] == [
        "running",
        "queued",
        "queued",
    ]
    assert dispatches[0]["active_job_id"] == job_ids[0]
    assert dispatches[1]["blocked_by_job_id"] == job_ids[0]
    assert dispatches[1]["queued_jobs_ahead"] == 0
    assert dispatches[2]["blocked_by_job_id"] == job_ids[0]
    assert dispatches[2]["queued_jobs_ahead"] == 1
    assert dispatches[2]["pending_job_count"] == 3

    for job_id in job_ids:
        result = await wait_for_job_done(client, job_id, max_attempts=90)
        assert result["status"] in {"completed", "succeeded"}

    print(f"All {len(job_ids)} queued jobs completed successfully!")


@pytest.mark.asyncio
async def test_pending_request_legacy_controls_are_removed(
    client: httpx.AsyncClient,
):
    create_response = await client.post("/api/v1/sessions", json={"title": "FIFO API"})
    assert create_response.status_code == 200
    session_id = create_response.json()["data"]["session_id"]

    invalid_policy_response = await client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json=with_message_run_operation_id({
            "message": {"content": "无效策略不应入队"},
            "run": {
                "mode": "single_agent",
                "agent_id": "default",
                "queue_dispatch_policy": "immediate",
            },
        }),
    )
    assert invalid_policy_response.status_code == 422

    reorder_response = await client.put(
        f"/api/v1/sessions/{session_id}/pending-requests/order",
        json={"requests": []},
    )
    assert reorder_response.status_code in {404, 405}

    immediate_response = await client.post(
        f"/api/v1/sessions/{session_id}/pending-requests/nonexistent/send-immediately"
    )
    assert immediate_response.status_code in {404, 405}


@pytest.mark.upstream("model", live_only=True)
@pytest.mark.asyncio
async def test_multiple_different_session_jobs_can_run_in_parallel(client: httpx.AsyncClient):
    """不同 session 的 Job 可以并发完成。"""
    session_ids: list[str] = []
    for i in range(2):
        create_session_response = await client.post(
            "/api/v1/sessions",
            json={"title": f"Cross Session Parallel Test {i}"},
        )
        assert create_session_response.status_code == 200
        session_id = create_session_response.json()["data"]["session_id"]
        session_ids.append(session_id)

        session_detail_response = await client.get(f"/api/v1/sessions/{session_id}")
        assert session_detail_response.status_code == 200
        assert session_detail_response.json()["data"]["session_id"] == session_id

    job_ids: list[str] = []
    for index, session_id in enumerate(session_ids):
        response = await client.post(
            f"/api/v1/sessions/{session_id}/messages",
            json=with_message_run_operation_id({
                "message": {
                    "content": f"不要调用任何工具，只回复一句简短中文问候。session={index}"
                },
                "run": {"mode": "single_agent", "agent_id": "default"},
            }),
        )
        assert response.status_code == 200
        job_id = response.json()["data"]["job_id"]
        job_ids.append(job_id)
        print(f"Started cross-session job {index}: {job_id}")

    assert len(job_ids) == len(session_ids)

    results = await wait_for_jobs_done_concurrently(client, job_ids, max_attempts=90)
    assert set(results.keys()) == set(job_ids)
    for job_id, job_data in results.items():
        assert job_data["status"] in {"completed", "succeeded"}, f"job 完成状态异常: {job_id} -> {job_data}"
        assert job_data["session_id"] in session_ids

    for session_id in session_ids:
        session_response = await client.get(f"/api/v1/sessions/{session_id}")
        assert session_response.status_code == 200, f"session 不可读: {session_id}"
        messages_response = await client.get(f"/api/v1/sessions/{session_id}/messages")
        assert messages_response.status_code == 200
        messages = messages_response.json()["data"]["items"]
        assert any(message["role"] == "assistant" for message in messages), f"session 没有助手消息: {session_id}"


@pytest.mark.upstream("model", live_only=True)
@pytest.mark.asyncio
async def test_job_event_history_is_available(client: httpx.AsyncClient):
    """Job 完成后可以查询其事件历史。"""
    create_session_response = await client.post(
        "/api/v1/sessions",
        json={"title": "Job Event History Test"},
    )
    assert create_session_response.status_code == 200
    session_id = create_session_response.json()["data"]["session_id"]

    start_job_response = await client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json=with_message_run_operation_id({
            "message": {"content": "Hello, please respond with a simple greeting."},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }),
    )
    assert start_job_response.status_code == 200
    job_id = start_job_response.json()["data"]["job_id"]

    async with client.stream(
        "GET",
        f"/api/v1/sessions/{session_id}/traces/stream",
        timeout=30,
    ) as stream_response:
        assert stream_response.status_code == 200
        async with asyncio.timeout(30):
            async for event in trace_events(stream_response):
                if event["job_id"] == job_id:
                    break
            else:
                pytest.fail("Trace 流结束前未收到目标 Job 事件")

    job_status = await wait_for_job_done(client, job_id, max_attempts=30)
    assert job_status["status"] in {"completed", "succeeded"}

    events = await read_job_trace(client, session_id, job_id)
    assert len(events) > 0, "Trace 中缺少目标 Job 历史"
