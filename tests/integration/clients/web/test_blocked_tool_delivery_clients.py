"""两个独立 Workbench 观察同一展示屏障，沿真实 Gateway 和工作区接收精确模型回放。"""

import asyncio
import json
import os
import subprocess
from pathlib import Path

import pytest
from backyard_process_runtime import bounded_command_args

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import source_workbench_assets
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.integration.backend.sessions.rollout_context.test_blocked_tool_delivery import (
    _BACKEND,
    _DISPLAY,
    _READY,
)
from tests.integration.backend.sessions.rollout_context.test_paused_tool_recovery import (
    _CONTROL,
    _approval_workspace,
    _pause,
    _paused,
    _received,
)
from tests.integration.backend.sessions.test_communication_observation_recovery import (
    _tool_results,
)
from tests.support.api_helpers import create_session
from tests.support.communication.cases import CommunicationCase, _tool
from tests.support.communication.cases import (
    communication_case as communication_case,  # noqa: PLC0414
)
from tests.support.mcp.approvals import (
    read_approvals as read_approvals,  # noqa: PLC0414
)
from tests.support.paths import chromium_temporary_environment


@pytest.fixture(autouse=True)
def workbench(request, monkeypatch):
    assets = source_workbench_assets(request, os.getenv("BACKYARD_SOURCE_WEB_ASSETS"))
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(assets))


@pytest.mark.parametrize("communication_case", [{"backend_asgi_app": _BACKEND, "prepare_workspace": _approval_workspace}], indirect=True)
@pytest.mark.parametrize("scenario", ["replace", "finish-batch", "revoked", "missing-result"])
async def test_blocked_tool_delivery_clients(request, communication_case: CommunicationCase, scenario, read_approvals):
    case = communication_case
    control = case.replay.control
    session = await create_session(case.client, "展示阻塞中的双端控制")
    steering = scenario in {"replace", "finish-batch"}
    path = case.workspace / "blocked-write.txt"
    if steering:
        (case.workspace / "proof.txt").write_text("只读一次", encoding="utf-8")
        responses = [_tool("read_file", {"path": "proof.txt"}, key) for key in ("prior", "current")]
    else:
        responses = [_tool("write_file", {"file_path": path.name, "content": "不得写入"}, "pending-write")]
    reply = "已按引导完成" if steering else "原调用已结算"
    calls = await case.plan(session, [*responses, {"content": reply}])
    first, last = calls[0], calls[-1]
    thread = case.planned_calls[first]["thread_id"]
    query = {"session_id": session, "thread_id": thread}
    # 进程控制回调来自独立线程，趁当前测试仍绑定 catalog owner 时解析原 Thread。
    if scenario == "missing-result":
        database = case.main_thread_node(session) / "rollout/index.sqlite"
    barriers = [(first, _DISPLAY), (last, _READY)]
    if steering:
        barriers.append((calls[1], _READY) if scenario == "replace" else (
            calls[1] + ":tool-call:current", "canonical.tool_result.before_commit",
        ))

    async def pause_for_approval(job):
        approval, = await read_approvals(case.client, job)
        return {"pause": await _pause(case, query), "checkpoint_id": approval["checkpoint_id"],
                "approval_id": approval["approval_id"]}

    async def revoke(pause):
        await _paused(case, query, pause)
        revoked = await case.client.patch("/api/v1/tools/selection", json={"agent_id": "default", "changes": [{
            "tool_id": "write_file", "execution_enabled": False, "model_visible": False,
        }]})
        changed, = revoked.raise_for_status().json()["data"]
        assert changed["tool_id"] == "write_file" and not changed["execution_enabled"]
        assert _received(case) == [first] and not path.exists()
        if scenario == "missing-result":
            await case.hard_restart()
            recovered = await _paused(case, query, pause)
            assert recovered["can_resume"] and recovered["job_id"] is None
            assert not _tool_results(database, first + ":tool-call:pending-write")
        resumed = await case.client.post(_CONTROL, params=query, json={
            "action": "resume", "expected_execution_id": pause["execution_id"], "expected_pause_id": pause["pause_id"],
        })
        assert not resumed.raise_for_status().json()["data"]["advancement_paused"]

    loop = asyncio.get_running_loop()

    def command(operation):
        action = pause_for_approval(operation) if operation.startswith("job_") else revoke(json.loads(operation))
        return asyncio.run_coroutine_threadsafe(action, loop).result(timeout=80)

    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    plan = {"scenario": scenario, "gatewayId": case.gateway_id, "workspaceId": case.backend.workspace_id,
            "sessionId": session, "threadId": thread, "reply": reply, "barriers": barriers, "calls": calls}
    args = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "180",
            "--", "bun", "tests/integration/clients/web/blocked_tool_delivery_clients.mjs"]
    control.bind_process_control("blocked-approval", command)
    for barrier in barriers:
        control.arm(*barrier)
    try:
        with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
            result = await asyncio.to_thread(subprocess.run, args, capture_output=True, text=True, timeout=195, env={
                **os.environ, **temporary, **case.replay.environment,
                "BACKYARD_BROWSER_BASE_URL": str(case.client.base_url), "BACKYARD_BROWSER_PLAN": json.dumps(plan),
            })
        case.record("driver", {"command": args, "exit": result.returncode, "stdout": result.stdout, "stderr": result.stderr})
        assert result.returncode == 0, result.stdout + result.stderr
    finally:
        for barrier in barriers:
            control.release(*barrier)
        control.unbind_process_control("blocked-approval")
        case.record("events", control.events)
    assert _received(case) == calls and not path.exists()
    wire = case.request(last)["messages"]
    results = [entry for entry in wire if entry["role"] == "tool"]
    invoked = [e["operation_id"] for e in control.events if e["phase"] == "agent.tool.before_invoke"]
    if steering:
        ids = ["prior", "current"] if scenario == "finish-batch" else ["prior"]
        assert [entry["tool_call_id"] for entry in results] == ids
        expected = [calls[index] + ":tool-call:" + key for index, key in enumerate(ids)]
        assert invoked == expected
        assert [e["operation_id"] for e in control.events if e["phase"] == "test.tool.business"] == expected
        guidance, = [entry for entry in wire if entry["role"] == "user" and entry["content"] == "请直接答复"]
        assert wire.index(results[-1]) < wire.index(guidance)
    else:
        result, = results
        assert result["tool_call_id"] == "pending-write"
        assert ("结果未知，可能已执行" if scenario == "missing-result" else "禁用") in result["content"]
        assert invoked == ([] if scenario == "missing-result" else [first + ":tool-call:pending-write"])
