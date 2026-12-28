"""在 Goal 执行期间发布打断策略，核对新操作对原目标及排队输入的实际处理。"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest

from tests.integration.backend.sessions.rollout_context.generation.test_config_validation_control import (
    _wait_for_cancellation,
)
from tests.integration.backend.sessions.rollout_context.generation.test_job_config_reload import (
    _publish,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    RuntimeSourceCase,
    _job,
    _send,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    source_case as source_case,  # noqa: PLC0414 — 独立工作区和模型回放。
)
from tests.support.goal_control import goal_control_payload


@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
@pytest.mark.parametrize("entry", ["settings", "watcher"])
async def test_new_interrupt_uses_published_policy_for_running_goal_and_queued_message(
    source_case: RuntimeSourceCase, entry: str,
) -> None:
    case = source_case
    created = (await case.client.post("/api/v1/sessions", json={})).raise_for_status().json()["data"]
    session, thread = created["session_id"], created["thread_id"]
    params = {"session_id": session, "thread_id": thread}
    control = "/api/v1/jobs/control"
    goal_path = f"/api/v1/sessions/{session}/goal"
    operation = {"action": "interrupt", "operation_id": uuid4().hex}
    call, = await case.plan(session, [{"content": "等待打断"}])
    barrier = (call, "model.response_ready")
    case.control.arm(*barrier)
    async with asyncio.TaskGroup() as tasks:
        try:
            payload = await goal_control_payload(case.client, session, {"objective": "等待用户控制"})
            goal = (await case.client.put(goal_path, json=payload)).raise_for_status().json()["data"]["goal"]
            assert goal["status"] == "active"
            await asyncio.to_thread(case.control.acknowledged, *barrier, 30)
            running = (await case.client.get(control, params=params)).raise_for_status().json()["data"]
            assert running["job_id"] and running["execution_id"]
            queued = await _send(case, session, "打断时应撤回")
            assert queued["disposition"] == "queued" and queued["job_id"] is None
            await _publish(case, entry, "interrupt")
            stopping = tasks.create_task(case.client.post(control, params=params, json=operation))
            await _wait_for_cancellation(case, running["job_id"])
        finally:
            case.control.release(*barrier)
    receipt = stopping.result().raise_for_status().json()["data"]["interrupt_receipt"]
    assert receipt == {"operation_id": operation["operation_id"], "execution_id": running["execution_id"]}
    await _job(case, running["job_id"], "cancelled")
    paused = (await case.client.get(goal_path)).raise_for_status().json()["data"]["goal"]
    assert paused["goal_id"] == goal["goal_id"] and paused["status"] == "paused"
    path = f"/api/v1/sessions/{session}/threads/{thread}/message-submissions/{queued['operation_id']}"
    settled = (await case.client.get(path)).raise_for_status().json()["data"]["accepted"]
    assert settled["message_id"] == queued["message_id"]
    assert (settled["disposition"], settled["job_id"], settled["turn_id"]) == ("withdrawn", None, None)
    assert case.call_count(session, thread) == 1
