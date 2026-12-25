"""真实页面创建任务，再核对唯一 owner、试运行与并发冲突。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from backyard_process_runtime import bounded_command_args

from app.core.resource_uri import parse_session_thread_uri, thread_resource_uri
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - pytest 显式导入共享构建装具
)
from tests.support.api_helpers import create_session
from tests.support.goal_control import goal_control_payload
from tests.support.mcp.http_endpoint import (
    http_schema_endpoint_factory as http_schema_endpoint_factory,  # noqa: PLC0414 - 原产品装具依赖
)
from tests.support.mcp.oauth_server import (
    oauth_endpoint_factory as oauth_endpoint_factory,  # noqa: PLC0414 - 原产品装具依赖
)
from tests.support.mcp.product_control import (
    product_case as product_case,  # noqa: PLC0414 - 真实Gateway与工作区Backend
)
from tests.support.mcp.product_control import (
    product_workspace as product_workspace,  # noqa: PLC0414 - 当前文件正式隔离目录
)
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file


@pytest.fixture
def browser_runner():
    executable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert executable, "持久任务Web验收需要Chromium"

    async def run(case, client, *, target_uri, title, other_target_uri, script="management", environment=None):
        artifacts = case.context.artifacts_dir / "browser"
        artifacts.mkdir()
        response = await client.get("/api/gateway/workspaces")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["request_id"] == response.headers["x-request-id"]
        health = await client.get("/api/gateway/health")
        assert health.status_code == 200, health.text
        gateway_id = health.json()["data"]["gateway_id"]
        owners = []
        for uri in (target_uri, other_target_uri):
            parsed, session_id, thread_id = parse_session_thread_uri(uri)
            assert thread_id, "浏览器操作必须指定精确 Thread URI"
            owner, = [row for row in body["data"]["items"] if (
                row["gateway_id"], row["workspace_id"]
            ) == (parsed.gateway_authority or gateway_id, parsed.scope_id)]
            owners.append({"gatewayId": owner["gateway_id"], "workspaceId": parsed.scope_id,
                           "sessionId": session_id, "threadId": thread_id})
        command = [*bounded_command_args(case.context.project_root), "--memory-limit-kb", "4194304",
                   "--timeout-seconds", "135", "--", "node", f"tests/integration/clients/web/persistent_tasks/{script}.mjs"]
        with chromium_temporary_environment(case.context.runtime_root_for_node("task-browser") / "chromium-tmp") as temporary:
            result = await asyncio.to_thread(subprocess.run, command, cwd=case.context.project_root,
                timeout=150, check=False, capture_output=True, text=True,
                env={**os.environ, **temporary, **(environment or {}), "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": executable,
                     "BACKYARD_BROWSER_ARTIFACTS": str(artifacts), "BACKYARD_BROWSER_FIXTURE": json.dumps({
                         "baseUrl": str(client.base_url), "workspaceId": case.mount.workspace_id,
                         "targetUri": target_uri, "sessionTitle": title, "owner": owners[0], "otherOwner": owners[1],
                     })})
        (artifacts / "browser.raw").write_text(result.stdout + result.stderr, encoding="utf-8")
        (artifacts / "receipt.json").write_text(json.dumps({"command": command, "exit_code": result.returncode}))
        assert result.returncode == 0, (artifacts / "browser.raw").read_text()
        return json.loads((artifacts / "actual.json").read_text())
    return run


async def test_workspace_task_form_controls_trial_delivery_and_conflict_readback(
    product_case, oauth_endpoint_factory, http_schema_endpoint_factory, browser_runner, web_workbench_assets,
):
    async with (
        oauth_endpoint_factory() as secure, http_schema_endpoint_factory("sibling") as sibling,
        product_case(secure, sibling, web=True, gateway_environment={"BACKYARD_WEB_ASSETS": str(web_workbench_assets)}) as (client, replay, case),
    ):
        title = "持久任务Web目标"
        session = await create_session(client, title)
        response = await client.get(f"/api/v1/sessions/{session}/main-thread")
        assert response.status_code == 200, response.text
        thread = response.json()["data"]["thread_id"]
        response = await client.put(f"/api/v1/sessions/{session}/goal", json=await goal_control_payload(client, session, {"objective": "同一owner的暂停目标", "status": "paused"}))
        assert response.status_code == 200, response.text
        goal = response.json()["data"]["goal"]
        other_session = await create_session(client, "无关联任务的另一个会话")
        response = await client.get(f"/api/v1/sessions/{other_session}/main-thread")
        assert response.status_code == 200, response.text
        other_thread = response.json()["data"]["thread_id"]
        before_management = await client.get("/api/v1/session-catalog/export")
        assert before_management.status_code == 200, before_management.text
        result = await browser_runner(case, client, target_uri=thread_resource_uri(case.mount.workspace_id, session, thread), title=title,
            other_target_uri=thread_resource_uri(case.mount.workspace_id, other_session, other_thread))
        assert result["splitOwners"]["primary"]["threadId"] == thread
        assert result["splitOwners"]["other"]["threadId"] == other_thread
        assert result["splitOwners"]["primary"]["workspaceId"] == result["splitOwners"]["other"]["workspaceId"] == case.mount.workspace_id
        after_management = await client.get("/api/v1/session-catalog/export")
        assert after_management.status_code == 200, after_management.text
        before_catalog = before_management.json()["data"]
        after_catalog = after_management.json()["data"]
        # 导出会刷新权威确认时间，任务管理不改变目录数据或同步归属。
        before_catalog["sync"].pop("authoritative_confirmed_at")
        after_catalog["sync"].pop("authoritative_confirmed_at")
        assert after_catalog == before_catalog
        task_id = result["taskId"]
        response = await client.get(f"/api/v1/persistent-tasks/{task_id}")
        assert response.status_code == 200, response.text
        task = response.json()["data"]
        assert task["lifecycle"] == "terminated" and task["configuration"]["name"] == "另一客户端修改的任务"
        assert task["definition_revision"] == 3
        assert task["configuration"]["condition"] == {"type_id": "builtin.rule", "version": "1", "script": None, "model": None, "rule": {"pointer": "/trigger/type", "expected": "manual"}}
        assert task["configuration"]["context"]["content"] == "浏览器编辑后的提示正文"
        response = await client.get(f"/api/v1/persistent-tasks/{task_id}/runs")
        assert response.status_code == 200, response.text
        runs = response.json()["data"]["items"]
        assert len(runs) == 2
        trial, = [run for run in runs if run["check_only"]]
        delivered, = [run for run in runs if not run["check_only"]]
        assert trial["phase"] == "checked" and trial["decision"]["decision"] == "proceed" and trial["delivery"] is None
        assert delivered["phase"] == "delivered" and delivered["decision"]["decision"] == "proceed"
        assert delivered["delivery"]["state"] == "saved" and delivered["delivery"]["execution_id"] is None
        updated_goal = (await client.get(f"/api/v1/sessions/{session}/goal")).json()["data"]["goal"]
        assert updated_goal["goal_id"] == goal["goal_id"] and updated_goal["revision"] == goal["revision"] + 1
        assert updated_goal["objective"] == "同一owner的编辑目标" and updated_goal["status"] == "paused"
        # 本次只有上下文发布与纯规则判断，不应出现模型调用或伪用户消息。
        assert list(replay.artifacts.glob("*.json")) == []
        (case.context.artifacts_dir / "actual-owner.json").write_text(json.dumps({"task": task, "runs": runs, "goal": goal}, ensure_ascii=False, indent=2))


async def test_task_history_converges_in_all_surfaces(
    product_case, oauth_endpoint_factory, http_schema_endpoint_factory, browser_runner, web_workbench_assets,
):
    async with (
        oauth_endpoint_factory() as secure, http_schema_endpoint_factory("sibling") as sibling,
        product_case(secure, sibling, web=True, gateway_environment={"BACKYARD_WEB_ASSETS": str(web_workbench_assets)}) as (client, replay, case),
    ):
        root = "/api/v1/persistent-tasks"
        title = "发布准备"
        session = await create_session(client, title)
        other_session = await create_session(client, "持续集成")

        async def target(session_id):
            response = await client.get(f"/api/v1/sessions/{session_id}/main-thread")
            assert response.status_code == 200, response.text
            return thread_resource_uri(case.mount.workspace_id, session_id, response.json()["data"]["thread_id"])

        uri, other_uri = await target(session), await target(other_session)

        async def create(name, *, uri=uri, once=False, enabled=True):
            response = await client.post(root, json={"idempotency_key": name, "enabled": enabled, "configuration": {
                "name": name,
                "trigger": ({"type_id": "builtin.manual", "version": "1"} if once else
                            {"type_id": "builtin.interval", "version": "1", "interval_seconds": 3600}),
                "condition": {"type_id": "builtin.always", "version": "1"},
                "context": {"type_id": "builtin.literal", "version": "1", "mode": "event", "content": "构建产物已就绪。"},
                "action": {"type_id": "builtin.runtime_source", "version": "1", "target_uri": uri, "delivery_mode": "context_only"},
                "policies": {"completion": "after_delivery" if once else "continuous", "misfire": "skip", "match_mode": "each_match"},
            }})
            assert response.status_code == 200, response.text
            return response.json()["data"]

        active = await create("检查发布构建")
        await create("生成发布摘要", enabled=False)
        await create("同步持续集成状态", uri=other_uri)
        complete = await create("构建完成提醒", once=True)
        terminated = await create("一分钟后报时")
        response = await client.post(f"{root}/{terminated['task_id']}/control",
                                     json={"action": "terminate", "expected_revision": terminated["revision"]})
        assert response.status_code == 200, response.text
        response = await client.post(f"{root}/{complete['task_id']}/checks", json={
            "idempotency_key": "finish", "expected_revision": complete["revision"], "check_only": False,
        })
        assert response.status_code == 200, response.text
        for _ in range(100):
            response = await client.get(f"{root}/{complete['task_id']}")
            if response.json()["data"]["lifecycle"] == "complete":
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("测试任务未结清")
        response = await client.post(f"{root}/{active['task_id']}/control",
                                     json={"action": "archive", "expected_revision": active["revision"],
                                           "expected_sync_version": active["sync_version"]})
        assert response.status_code == 409, response.text
        response = await client.get(root, params={"view": "history", "session_id": session, "kind": "task"})
        assert response.status_code == 200, response.text
        assert {item["task_id"] for item in response.json()["data"]["items"]} == {complete["task_id"], terminated["task_id"]}
        ports = integration_ports_for_file(Path(__file__))
        result = await browser_runner(case, client, target_uri=uri, title=title, other_target_uri=other_uri,
            script="task_history", environment={"BACKYARD_TASK_HISTORY_CDP": str(ports.port("task-history-chromium"))})
        assert result["crossClient"] == "confirmed"
        response = await client.get(f"{root}/{complete['task_id']}")
        settled = response.json()["data"]
        assert settled["keep_visible"] is False
        assert settled["lifecycle"] == "complete" and settled["revision"] == complete["revision"] + 1
        assert list(replay.artifacts.glob("*.json")) == []
