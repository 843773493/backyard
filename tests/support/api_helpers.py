"""HTTP API 集成测试的共享确定性命中辅助函数。

多个 integration 文件都要经真实 HTTP 边界建会话并构造 LangGraph checkpoint
样板块；这两者与业务语义无关，收敛到唯一实现，避免逐文件复制漂移。
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

import httpx
from langgraph.checkpoint.base import empty_checkpoint

from app.core.identifier import create_prefixed_id
from app.schemas.internal_v2.job import JobDispatchSnapshotDTO


def new_message_operation_id() -> str:
    """为一个逻辑消息请求生成稳定身份。"""
    return create_prefixed_id("op")


def with_message_run_operation_id(payload: dict[str, object]) -> dict[str, object]:
    """给消息请求补上身份；重试时复用同一个 payload 会保留原身份。"""
    if "operation_id" not in payload:
        payload["operation_id"] = new_message_operation_id()
    return payload


async def wait_for_opened_message(
    client: httpx.AsyncClient, receipt: Mapping[str, object], *, timeout: float = 20,
) -> dict:
    """等待原用户队列操作领取 root，不重发，也不把队列行当作 Job。"""
    path = f"/api/v1/sessions/{receipt['session_id']}/threads/{receipt['thread_id']}/message-submissions/{receipt['operation_id']}"
    async with asyncio.timeout(timeout):
        while True:
            response = await client.get(path)
            settled = response.raise_for_status().json()["data"]["accepted"]
            assert settled["message_id"] == receipt["message_id"]
            if settled["disposition"] == "opened":
                assert settled["job_id"] and settled["turn_id"] and settled["execution_id"]
                return settled
            assert settled["disposition"] == "queued", settled
            await asyncio.sleep(0.05)


def running_job_dispatch_snapshot(
    session_id: str,
    thread_id: str,
    job_id: str,
    *,
    queued_job_count: int,
    queue_snapshot_version: int,
) -> JobDispatchSnapshotDTO:
    """构造具有完整队列水位的运行中 JOB_STARTED 测试快照。"""
    return JobDispatchSnapshotDTO(
        session_id=session_id,
        thread_id=thread_id,
        job_id=job_id,
        job_status="running",
        active_job_id=job_id,
        blocked_by_job_id=None,
        queued_jobs_ahead=0,
        queued_job_count=queued_job_count,
        pending_job_count=queued_job_count + 1,
        queue_dispatch_policy=None,
        enqueue_sequence=None,
        queue_snapshot_version=queue_snapshot_version,
    )


async def create_session(client: httpx.AsyncClient, title: str) -> str:
    response = await client.post("/api/v1/sessions", json={"title": title})
    if response.status_code != 200:
        raise AssertionError(
            f"创建会话失败: status={response.status_code}, body={response.text}"
        )
    session_id = response.json()["data"]["session_id"]
    if not isinstance(session_id, str) or not session_id:
        raise AssertionError(f"创建会话成功响应缺少有效 session_id: {response.text}")
    return session_id


async def patch_main_thread_selection(
    client: httpx.AsyncClient, session_id: str, *, agent_id: str | None = None,
    model_plan_id: str | None = None, headers: dict[str, str] | None = None,
) -> httpx.Response:
    main = await client.get(f"/api/v1/sessions/{session_id}/main-thread", headers=headers)
    assert main.status_code == 200, main.text
    thread_id = main.json()["data"]["thread_id"]
    path = f"/api/v1/sessions/{session_id}/threads/{thread_id}/selection"
    current = await client.get(path, headers=headers)
    assert current.status_code == 200, current.text
    return await client.patch(path, headers=headers, json={
        "expected_revision": current.json()["data"]["revision"],
        "agent_id": agent_id, "model_plan_id": model_plan_id,
    })


async def read_job_trace(
    client: httpx.AsyncClient, session_id: str, job_id: str,
    *, headers: dict[str, str] | None = None,
) -> list[dict]:
    """经唯一 Trace HTTP 入口分页读取指定 Job 的原始事件。"""
    events = []
    params: dict[str, str | int] = {"limit": 200}
    while True:
        response = await client.get(f"/api/v1/sessions/{session_id}/traces", params=params, headers=headers)
        assert response.status_code == 200, response.text
        page = response.json()["data"]
        events.extend(item["raw"] for item in page["items"] if item["job_id"] == job_id)
        if page["next_cursor"] is None:
            return events
        params["cursor"] = page["next_cursor"]


def checkpoint_fixture(
    checkpoint_id: str,
    messages: list[object],
    *,
    channel_version: int,
) -> dict[str, object]:
    checkpoint = empty_checkpoint()
    checkpoint["id"] = checkpoint_id
    checkpoint["channel_values"] = {"messages": messages}
    checkpoint["channel_versions"] = {
        "messages": f"{channel_version:032d}.fixture"
    }
    checkpoint["updated_channels"] = ["messages"]
    return checkpoint


async def read_llm_request_logs(client: httpx.AsyncClient, session_id: str) -> list[dict]:
    """审计测试显式读取摘要对应的全部正文，不改变产品的按需读取入口。"""
    url = f"/api/v1/sessions/{session_id}/llm-request-logs"
    records = []
    cursor = None
    while True:
        response = await client.get(url, params={"cursor": cursor} if cursor else None)
        assert response.status_code == 200, response.text
        assert response.json()["request_id"] == response.headers["X-Request-ID"]
        page = response.json()["data"]
        for summary in page["items"]:
            detail = await client.get(f"{url}/{summary['file_name']}")
            assert detail.status_code == 200, detail.text
            assert detail.json()["request_id"] == detail.headers["X-Request-ID"]
            records.append(detail.json()["data"])
        cursor = page["next_cursor"]
        if cursor is None:
            return list(reversed(records))



__all__ = ["checkpoint_fixture", "create_session", "read_llm_request_logs"]
