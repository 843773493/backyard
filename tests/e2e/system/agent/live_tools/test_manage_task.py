from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from app.core.path_utils import catalog_provider_scope
from app.core.session_catalog_components import build_session_catalog_components
from app.core.workspace_identity import read_workspace_id
from app.domain.itemized.epoch.source_protocol import parse_source_blocks
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from tests.e2e.system.agent.live_tools.harness import LiveTools, ToolRun, data
from tests.support.api_helpers import read_job_trace
from tests.support.goal_control import goal_control_payload
from tests.support.model_stream.live_requests import read_live_requests
from tests.support.sealed_request_audit import assert_provider_wire

pytestmark = [pytest.mark.asyncio, pytest.mark.upstream("model", "live_tools", live_only=True)]


def assert_task_steps(run: ToolRun, kind: str, *actions: str) -> None:
    expected = [("manage_task", kind, action) for action in actions]
    actual = [(call["name"], call["args"].get("kind"), call["args"].get("action")) for call in run.calls]
    run.observed["tool_steps"] = {
        "expected": len(expected), "actual": len(actual) + len(run.invalid_calls),
        "successful": sum(run.receipts.get(call["id"], {}).get("status") == "success" for call in run.calls),
    }
    assert not run.invalid_calls and actual == expected, run.observed["tool_steps"] | {"calls": actual}
    assert run.observed["tool_steps"]["successful"] == len(expected)


def _tool_request_user_texts(
    run: ToolRun, workspace: Path, thread: str, action: str, artifacts: Path,
) -> list[str]:
    call, = [call for call in run.calls if call["args"].get("kind") == "goal" and call["args"].get("action") == action]
    emitted = next(entry for entry in run.logs if any(
        candidate["id"] == call["id"]
        for item in entry["response"]["result"] for candidate in item.get("tool_calls", [])
    ))
    dispatched = next(attempt for attempt in reversed(emitted["upstream"]["attempts"]) if attempt["error"] is None)
    binding = dispatched["sealed_dispatch"]
    sessions = workspace / ".bkyd/sessions"
    # 先按派发身份核验 HTTPX 实收摘要，再检查对应封存中的完整用户正文。
    with (
        closing(build_session_catalog_components(sessions, read_workspace_id(workspace), read_only=True)) as catalog,
        catalog_provider_scope(catalog),
        RolloutCheckpointSaver(sessions) as saver,
    ):
        sealed = saver.get_context_assembly(
            run.session_id, thread, assembly_id=binding["assembly_id"], checkpoint_ns=binding["checkpoint_ns"],
        )
        wire = assert_provider_wire(dispatched, saver, sealed, artifacts=artifacts, replay=None)
    entries = wire["input" if sealed.target_format == "responses" else "messages"]
    texts = []
    for item in entries:
        if item.get("role") != "user":
            continue
        content = item["content"]
        texts.extend([content] if isinstance(content, str) else [part["text"] for part in content if "text" in part])
    run.observed[f"{action}_request"] = {
        "model_call_id": binding["sealed_model_call_id"], "request_hash": sealed.request_hash,
        "execution_id": sealed.execution_id, "assembly_id": sealed.assembly_id,
        "provider": dispatched["provider"], "model": dispatched["model"],
        "bytes": read_live_requests(artifacts, binding["callback_model_call_id"])[-1]["wire_bytes"],
    }
    return texts


async def test_goal_create_and_pause(live_tools: LiveTools) -> None:
    session = await live_tools.new_session("创建并暂停 Goal")
    objective = "跟踪测试计划的发布准备"
    path = f"/api/v1/sessions/{session}/goal"
    client = live_tools.client
    try:
        async with live_tools.exercise(session, f"为当前会话创建一个持久 Goal，目标正文严格使用「{objective}」。"
                                       "创建后立刻暂停它，保留目标记录，不要执行目标本身。") as run:
            goal = data(await client.get(path))["goal"]
            run.observed["goal"] = goal
            assert goal and goal["objective"] == objective and goal["status"] == "paused"
            assert run.successful("manage_task", kind="goal", action="create")
            assert run.successful("manage_task", kind="goal", action="pause")
            assert_task_steps(run, "goal", "create", "pause")
    finally:
        # 若模型创建后没暂停，不能让这个 Goal 在剩余用例期间持续消耗上游。
        pending = data(await client.get(path))["goal"]
        if pending and pending["status"] == "active":
            data(await client.put(path, json=await goal_control_payload(client, session, {"status": "paused"})))


@pytest.mark.parametrize("delivery", ["queue", "steer"])
async def test_pause_running_goal_from_chat(
    live_tools: LiveTools, delivery: str, e2e_workspace_root_path: str,
) -> None:
    session = await live_tools.new_session(f"运行中请求暂停 · {delivery}")
    client = live_tools.client
    root = f"/api/v1/sessions/{session}"
    path = f"{root}/goal"
    objective = "逐份只读了解这个工作区的源文件，每轮看一份，逐步整理一份模块速览。"
    prompt = "这件事先别继续了，保留当前进度，等我让你继续。"
    activation = await client.put(path, json=await goal_control_payload(client, session, {"objective": objective}))
    goal = data(activation)["goal"]
    thread = goal["thread_id"]
    control_params = {"session_id": session, "thread_id": thread}
    baseline = None
    steer_path = None
    operation_id = uuid4().hex

    async def stop_from_chat(run: ToolRun) -> str:
        nonlocal baseline, steer_path
        run.observed["activation_request_id"] = activation.headers["X-Request-ID"]
        async with asyncio.timeout(45):
            while True:
                control = data(await client.get("/api/v1/jobs/control", params=control_params))
                if control["state"] == "running" and control["job_id"] and any(
                    row["type"] == "llm_request" for row in await read_job_trace(client, session, control["job_id"])
                ):
                    baseline = control
                    break
                await asyncio.sleep(0.1)
        run.observed["previous_execution"] = baseline
        run.observed["submitted_at"] = datetime.now(UTC).isoformat()
        if delivery == "queue":
            accepted = await live_tools.submit_message(run, prompt)
            assert accepted["job_id"] != baseline["job_id"] and accepted["status"] == "queued", accepted
            return accepted["job_id"]
        steer_path = f"{root}/threads/{thread}/message-submissions/{operation_id}"
        response = await client.post(f"{root}/threads/{thread}/messages", json={
            "operation_id": operation_id, "message": {"content": prompt},
            "run": {"delivery": "start_or_steer_turn"},
        })
        receipt = data(response)
        run.observed["submission"] = {"request_id": response.headers["X-Request-ID"], **receipt}
        assert receipt["disposition"] in {"pending_steering", "applied"}, receipt
        return baseline["job_id"]


    try:
        async with live_tools.exercise(session, prompt, submit=stop_from_chat) as run:
            paused = data(await client.get(path))["goal"]
            run.observed["goal"] = paused
            assert paused["goal_id"] == goal["goal_id"] and paused["status"] == "paused", paused
            assert_task_steps(run, "goal", "pause")
            users = _tool_request_user_texts(
                run, Path(e2e_workspace_root_path), thread, "pause", live_tools.context.run_root / "artifacts",
            )
            assert any(prompt in item for item in users)
            assert any("untrusted_objective" in item and objective in item and goal["goal_id"] in item for item in users)
            if steer_path is not None:
                receipt = data(await client.get(steer_path))["accepted"]
                run.observed["steer_receipt"] = receipt
                assert receipt["disposition"] == "applied" and receipt["execution_id"] == baseline["execution_id"], receipt
            else:
                run.observed["previous_trace"] = await read_job_trace(client, session, baseline["job_id"])
            run.observed["pause_trace"] = await read_job_trace(client, session, run.job_id)
            await asyncio.sleep(1)
            assert data(await client.get("/api/v1/jobs/control", params=control_params))["state"] == "idle"
    finally:
        current = data(await client.get(path))["goal"]
        if current and current["status"] == "active":
            data(await client.put(path, json=await goal_control_payload(client, session, {"status": "paused"})))


async def test_edit_paused_goal(live_tools: LiveTools, e2e_workspace_root_path: str) -> None:
    session = await live_tools.new_session("编辑已暂停的 Goal")
    path = f"/api/v1/sessions/{session}/goal"
    client = live_tools.client
    first = data(await client.put(path, json=await goal_control_payload(client, session, {
        "objective": "旧任务标题", "status": "paused", "token_budget": 18000,
    })))["goal"]
    original = data(await client.put(path, json=await goal_control_payload(client, session, {
        "objective": "当前待编辑的任务标题",
    })))["goal"]
    assert original["control_revision"] > first["control_revision"]
    async with live_tools.exercise(session, "把现有的持久 Goal 目标正文改为「整理上线检查表」。"
                                   "不要新建、恢复或清除它，也不要改动预算。") as run:
        goal = data(await client.get(path))["goal"]
        run.observed["goal"] = goal
        assert goal and goal["goal_id"] == original["goal_id"]
        assert goal["objective"] == "整理上线检查表"
        assert goal["status"] == "paused" and goal["token_budget"] == 18000
        assert run.successful("manage_task", kind="goal", action="edit",
                              expected_revision=original["control_revision"])
        assert_task_steps(run, "goal", "edit")
        users = _tool_request_user_texts(
            run, Path(e2e_workspace_root_path), goal["thread_id"], "edit", live_tools.context.run_root / "artifacts",
        )
        state, = [source for item in users if item.startswith("<context_sources") for source in parse_source_blocks(item)
                  if source.source_identity == "persistent-task:goal-control"]
        assert state.representation == "full" and isinstance(state.body, str)
        assert f'"control_revision": {original["control_revision"]},' in state.body
        assert original["goal_id"] in state.body and original["objective"] in state.body


@pytest.mark.parametrize(("schedule", "trigger"), [
    ("每隔 24 小时", {"type_id": "builtin.interval", "interval_seconds": 86400}),
    ("上海时间每天凌晨 4:15", {"type_id": "builtin.cron", "expression": "15 4 * * *", "timezone": "Asia/Shanghai"}),
], ids=["interval", "cron"])
async def test_create_scheduled_persistent_task(live_tools: LiveTools, schedule: str, trigger: dict) -> None:
    session = await live_tools.new_session("创建定时持久任务")
    async with live_tools.exercise(session, f"新建名为「发布检查提醒」的持久任务，{schedule}触发，"
                                   "无需任何条件判断。只向当前 Thread 投递「请检查发布准备。」这段上下文，"
                                   "不要自动开启模型执行，也不要立即运行这项任务。") as run:
        tasks = data(await live_tools.client.get("/api/v1/persistent-tasks",
                                                 params={"session_id": session}))["items"]
        run.observed["tasks"] = tasks
        assert len(tasks) == 1
        config = tasks[0]["configuration"]
        assert config["name"] == "发布检查提醒"
        assert all(config["trigger"].get(key) == value for key, value in trigger.items())
        assert config["condition"]["type_id"] == "builtin.always"
        assert config["context"]["content"] == "请检查发布准备。"
        assert config["action"]["delivery_mode"] == "context_only"
        assert run.successful("manage_task", kind="persistent_task", action="create")
        assert_task_steps(run, "persistent_task", "list", "create")


async def test_create_conditional_persistent_task(live_tools: LiveTools) -> None:
    session = await live_tools.new_session("创建条件持久任务")
    async with live_tools.exercise(
        session, "创建名为「部署通过通知」的持久任务。收到外部事件后，只有事件的顶层字段 ready 为 JSON 布尔值 true "
        "才向当前 Thread 投递「部署已通过」。只是发布上下文，不要启动模型执行，不要立即触发任务，"
        "也不需要脚本或额外模型判断。",
    ) as run:
        tasks = data(await live_tools.client.get("/api/v1/persistent-tasks",
                                                 params={"session_id": session}))["items"]
        run.observed["tasks"] = tasks
        assert len(tasks) == 1
        config = tasks[0]["configuration"]
        assert config["name"] == "部署通过通知"
        assert config["trigger"]["type_id"] == "builtin.external"
        assert config["condition"]["type_id"] == "builtin.rule"
        rule = config["condition"]["rule"]
        assert rule["pointer"] == "/ready" and rule["expected"] is True
        assert config["context"]["content"] == "部署已通过"
        assert config["action"]["delivery_mode"] == "context_only"
        assert run.successful("manage_task", kind="persistent_task", action="create")
        assert_task_steps(run, "persistent_task", "list", "create")
