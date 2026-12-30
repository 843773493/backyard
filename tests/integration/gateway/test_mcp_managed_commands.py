"""两个真实子进程沿插件路由独立连接，托管流随所属 Backend 一起终止。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from pathlib import Path

import psutil
import pytest

from tests.support.api_helpers import create_session
from tests.support.mcp.approvals import (
    approval_plan as approval_plan,  # noqa: PLC0414
)
from tests.support.mcp.approvals import (
    registration_invoker as registration_invoker,  # noqa: PLC0414
)
from tests.support.mcp.gateway_scope import sibling_mcp_workspace
from tests.support.mcp.plugin_lifecycle import McpPluginCase, _plugin, _publish
from tests.support.plugin_package import install_plugin_async


@pytest.mark.parametrize("mcp_plugin_custom_tools", [["connections.manage"]])
async def test_managed_commands_follow_exact_backend_and_stop_independently(
    mcp_plugin_case: McpPluginCase, prepared_mcp_stdio_package: Path, registration_invoker,
):
    case = mcp_plugin_case
    client = case.client
    artifacts = case.context.artifacts_dir
    binding = {"package_id": "backyard.mcp-stdio", "package_version": case.package_version, "plugin_id": "stdio"}
    definitions = artifacts / "definitions.json"
    definitions.write_text(json.dumps({"probe": {"type": "object"}}))
    base = "/api/v1/mcp/registrations"

    async def change(server_id, *, owner=case, action="register", registration_id=None, missing=False, agent=False):
        target = {"kind": "workspace", "workspace_id": owner.workspace_id, "gateway_id": owner.gateway_id}
        service = {**binding, "workspace_id": owner.workspace_id, "gateway_id": owner.gateway_id, "service_id": "mcp"}
        intent = {"target": target, "action": action, "server_id": server_id, "registration_id": registration_id,
                  "operation_id": f"{action}-{server_id}"}
        if action == "register":
            intent.update(persistent=False, definition={
                "transport": "stdio", "enabled": True, "command": sys.executable, "service": service,
                "cwd": str(owner.workspace_root),
                "args": [str(Path.cwd() / "tests/support/mcp/schema_server.py"), str(definitions),
                         str(artifacts / f"{owner.workspace_id}-{server_id}.jsonl")],
            })
        if agent:
            expected_children = host.children(recursive=True) if action == "stop" else None

            async def check_preview(request):
                assert request.get("registration_id") == registration_id
                if expected_children is None:
                    # Thread 活动会唤醒工作区插件，预览不得创建命令进程。
                    runtime = (await _plugin(case, state="ready"))["instance"]
                    assert not psutil.Process(runtime["process_id"]).children(recursive=True)
                else:
                    assert host.children(recursive=True) == expected_children

            proposal = {"operation": "preview", "server_id": server_id, "action": action}
            if action == "register":
                proposal["definition"] = {k: v for k, v in intent["definition"].items() if k != "enabled"}
            result = await invoke(session, 1 if action == "register" else 4, proposal, submit=True, before_submit=check_preview)
            assert result["registration"]["action"] == action
            return result["registration"]
        preview = await owner.client.post(base + "/preview", json=intent)
        if missing:
            assert preview.status_code == 409 and "目标工作区管理插件" in preview.text, preview.text
            return
        assert preview.status_code == 200, preview.text
        response = await owner.client.post(base, json={**intent, "preview_id": preview.json()["data"]["preview_id"]})
        assert response.status_code == 200, response.text
        return response.json()["data"]

    async def ready(server_id, owner=case):
        async with asyncio.timeout(45):
            while True:
                response = await owner.client.get("/api/v1/mcp/servers?refresh=false")
                response.raise_for_status()
                row = next(item for item in response.json()["data"] if item["server_id"] == server_id)
                if row["status"] == "ready":
                    assert "stop" in row["available_actions"] and row["tools"]
                    return row
                operations = (await owner.client.get("/api/v1/mcp/connection-operations")).json()["data"]
                assert all(item["status"] != "failed" for item in operations), operations
                await asyncio.sleep(0.2)

    await install_plugin_async(
        lambda path, payload: client.post(path, json=payload), gateway_id=case.gateway_id,
        path=str(prepared_mcp_stdio_package), expected_digest=hashlib.sha256(prepared_mcp_stdio_package.read_bytes()).hexdigest(),
    )
    async with asyncio.timeout(60):
        while (await client.get("/api/v1/workspace")).status_code == 503:
            await asyncio.sleep(0.2)
    await change("unbound", missing=True)
    async with sibling_mcp_workspace(case) as sibling:
        for owner in (case, sibling):
            async with asyncio.timeout(60):
                while (await owner.client.get("/api/v1/workspace")).status_code == 503:
                    await asyncio.sleep(0.2)
            await _publish(owner, {"plugins": {"runtime": {"entries": [{**binding, "enabled": True}]}}}, "enable-bridge")
            assert (await _plugin(owner, state="sleeping"))["instance"] is None
        session = await create_session(client, "通过 Agent 管理独立命令")
        invoke = registration_invoker(client, case.replay, model="mcp-plugin-model")
        first = await change("first", agent=True)
        await ready("first")
        host = psutil.Process((await _plugin(case, state="ready"))["instance"]["process_id"])
        assert (await _plugin(sibling))["instance"] is None
        children_a = host.children(recursive=True)
        # 监管进程也在子树中。只按真实命令验启动次数，停止时仍核对整棵子树。
        server = str(Path.cwd() / "tests/support/mcp/schema_server.py")
        assert sum(child.cmdline()[1:] == [server, str(definitions), str(artifacts / f"{case.workspace_id}-first.jsonl")]
                   for child in children_a) == 1
        await change("first", owner=sibling)
        peer = await ready("first", sibling)
        sibling_host = psutil.Process((await _plugin(sibling, state="ready"))["instance"]["process_id"])
        assert host != sibling_host
        peer_children = sibling_host.children(recursive=True)
        assert peer_children
        await change("second")
        second = await ready("second")
        children_b = list(set(host.children(recursive=True)) - set(children_a))
        assert children_b
        await change("first", action="stop", registration_id=first["registration_id"], agent=True)
        _, alive = await asyncio.to_thread(psutil.wait_procs, children_a, timeout=5)
        assert not alive and all(item.is_running() for item in children_b + peer_children)
        assert (await ready("second"))["connection_ref"] == second["connection_ref"]
        assert (await ready("first", sibling))["connection_ref"] == peer["connection_ref"]
        listing = (await client.get("/api/gateway/workspaces")).raise_for_status().json()["data"]
        item = next(row for row in listing["items"] if row["workspace_id"] == case.workspace_id)
        assert set(item["affected_workspace_ids"]) == {case.workspace_id, sibling.workspace_id}
        restart = await client.post(f"/api/gateway/workspaces/{case.workspace_id}/runtime/restart-safe", timeout=150, json={
            "expected_backend_generation": item["backend_generation"], "expected_workspace_ids": item["affected_workspace_ids"]})
        restart.raise_for_status()
        _, alive = await asyncio.to_thread(psutil.wait_procs, [host, sibling_host, *children_b, *peer_children], timeout=10)
        assert not alive
        old_hosts = [host.pid, sibling_host.pid]
        for owner in (case, sibling):
            assert (await _plugin(owner, state="sleeping"))["instance"] is None
            assert (await owner.client.get("/api/v1/mcp/servers?refresh=false")).json()["data"] == []
            await change("third", owner=owner)
            await ready("third", owner)
        host, sibling_host = [psutil.Process((await _plugin(owner, state="ready"))["instance"]["process_id"])
                              for owner in (case, sibling)]
        assert host != sibling_host and {host.pid, sibling_host.pid}.isdisjoint(old_hosts)
        children_c = host.children(recursive=True)
        children_d = sibling_host.children(recursive=True)
        assert children_c and children_d
    health = (await client.get("/api/v1/health")).raise_for_status().json()
    backend = psutil.Process(health["process_id"])
    assert health["workspace_id"] == case.workspace_id
    backend.kill()
    _, alive = await asyncio.to_thread(psutil.wait_procs, children_c + children_d, timeout=15)
    assert not alive and host.is_running() and sibling_host.is_running()
    (artifacts / "managed-processes.json").write_text(json.dumps({
        "before_restart": old_hosts, "plugins": [host.pid, sibling_host.pid], "backend": backend.pid, "exited": [[item.pid for item in group]
        for group in [children_a, children_b, peer_children, children_c, children_d]],
    }))
