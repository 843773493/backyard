"""两个真实子进程沿插件路由独立连接，托管流随所属 Backend 一起终止。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import time
from pathlib import Path

import commentjson
import psutil

from tests.support.mcp.gateway_scope import sibling_mcp_workspace
from tests.support.mcp.plugin_lifecycle import McpPluginCase, _plugin, _publish
from tests.support.plugin_package import install_plugin, install_plugin_async
from tests.support.target_gateway_network import TargetGatewayNetwork


async def test_managed_commands_follow_exact_backend_and_stop_independently(
    mcp_plugin_case: McpPluginCase, prepared_mcp_stdio_package: Path,
):
    case = mcp_plugin_case
    client = case.client
    artifacts = case.context.artifacts_dir
    binding = {"package_id": "backyard.mcp-stdio", "package_version": case.package_version, "plugin_id": "stdio"}
    definitions = artifacts / "definitions.json"
    definitions.write_text(json.dumps({"probe": {"type": "object"}}))
    base = "/api/v1/mcp/registrations"

    async def change(server_id, *, owner=case, action="register", registration_id=None, missing=False):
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
        plugin = await _plugin(case, state="ready")
        host = psutil.Process(plugin["instance"]["process_id"])
        sibling_host = psutil.Process((await _plugin(sibling, state="ready"))["instance"]["process_id"])
        assert host != sibling_host and not host.children(recursive=True)
        first = await change("first")
        await ready("first")
        children_a = host.children(recursive=True)
        assert children_a
        await change("first", owner=sibling)
        peer = await ready("first", sibling)
        peer_children = sibling_host.children(recursive=True)
        assert peer_children
        await change("second")
        second = await ready("second")
        children_b = list(set(host.children(recursive=True)) - set(children_a))
        assert children_b
        await change("first", action="stop", registration_id=first["registration_id"])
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
        _, alive = await asyncio.to_thread(psutil.wait_procs, children_b + peer_children, timeout=10)
        assert not alive and host.is_running() and sibling_host.is_running()
        for owner in (case, sibling):
            assert (await owner.client.get("/api/v1/mcp/servers?refresh=false")).json()["data"] == []
            await change("third", owner=owner)
            await ready("third", owner)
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
        "plugins": [host.pid, sibling_host.pid], "backend": backend.pid, "exited": [[item.pid for item in group]
        for group in [children_a, children_b, peer_children, children_c, children_d]],
    }))


def test_command_runs_on_native_gateway_with_identical_workspace_id(
    target_gateway_network: TargetGatewayNetwork, prepared_mcp_stdio_package: Path, prepared_mcp_stdio_version: str,
):
    network = target_gateway_network
    relay, native = network.clients
    local_id, remote_id = network.gateway_ids
    artifacts = network.context.artifacts_dir
    topology = json.loads((artifacts / "topology.json").read_text())
    install_plugin(lambda path, payload: native.post(path, json=payload), gateway_id=remote_id,
                   path=str(prepared_mcp_stdio_package), expected_digest=hashlib.sha256(prepared_mcp_stdio_package.read_bytes()).hexdigest())
    binding = {"package_id": "backyard.mcp-stdio", "package_version": prepared_mcp_stdio_version, "plugin_id": "stdio"}
    target = {"kind": "workspace", "workspace_id": network.workspace_id, "gateway_id": remote_id}
    source = "/api/v1/config/sources/workspace_root_mutable_override"
    document = native.get(source).raise_for_status().json()["data"]
    config = commentjson.loads(document["jsonc"])
    config["settings"]["workspace"].setdefault("plugins", {})["runtime"] = {"entries": [{**binding, "enabled": True}]}
    edited = native.put(source, json={
        "gateway_id": remote_id, "workspace_id": network.workspace_id,
        "source_key": "workspace_root_mutable_override", "jsonc": json.dumps(config),
        "base_file_digest": document["file_digest"], "base_layer_revision": document["layer_revision"],
        "base_layer_digest": document["layer_digest"], "expected_active_revision": document["active_revision"],
        "expected_active_digest": document["active_digest"], "idempotency_key": "remote-mcp-bind",
    })
    assert edited.status_code == 200 and edited.json()["data"]["edit"]["state"] == "active", edited.text
    registered = relay.post("/api/gateway/remote-gateways", json={
        "name": "MCP 目标 B", "host": "127.0.0.1", "port": 22, "username": "mcp-integration",
        "private_key_path": topology["private_key"], "remote_gateway_port": topology["ports"][3],
    }).raise_for_status().json()["data"]
    peer, = [row for row in registered["items"] if row["gateway_id"] == remote_id]
    headers = {"X-Backyard-Target-Gateway-Id": remote_id, "X-Backyard-Workspace-Id": network.workspace_id,
               "X-Backyard-Gateway-Connection-Id": peer["remote_gateways"][0]["gateway_connection_id"]}
    status = "/api/gateway/service-plugins/status"
    deadline = time.monotonic() + 60
    while True:
        remote, = [row for row in native.post(status, json={"gateway_id": remote_id}).raise_for_status().json()["data"]["plugins"]
                   if row["binding"]["package_id"] == "backyard.mcp-stdio"]
        if remote["state"] == "ready":
            break
        assert remote["state"] != "failed" and time.monotonic() < deadline, remote
        time.sleep(0.2)
    host = psutil.Process(remote["instance"]["process_id"])
    assert not host.children(recursive=True)
    definitions = artifacts / "remote-definitions.json"
    definitions.write_text(json.dumps({"probe": {"type": "object"}}))
    base = "/api/v1/mcp/registrations"

    def change(action, **fields):
        intent = {"target": target, "operation_id": "relay-" + action, "action": action, "server_id": "remote", **fields}
        preview = relay.post(base + "/preview", headers=headers, json=intent)
        assert preview.status_code == 200 and preview.json()["target"] == target, preview.text
        response = relay.post(base, headers=headers, json={**intent, "preview_id": preview.json()["data"]["preview_id"]})
        assert response.status_code == 200 and response.json()["target"] == target, response.text
        return response.json()["data"]

    receipt = change("register", persistent=False, definition={
        "transport": "stdio", "enabled": True, "command": sys.executable, "cwd": str(network.workspace_roots[1]),
        "service": {**binding, "workspace_id": network.workspace_id, "gateway_id": remote_id, "service_id": "mcp"},
        "args": [str(Path.cwd() / "tests/support/mcp/schema_server.py"), str(definitions), str(artifacts / "remote.jsonl")],
    })
    deadline = time.monotonic() + 45
    while True:
        rows = native.get("/api/v1/mcp/servers?refresh=false").raise_for_status().json()["data"]
        row = next(row for row in rows if row["server_id"] == "remote")
        if row["status"] == "ready":
            break
        assert time.monotonic() < deadline, row
        time.sleep(0.2)
    children = host.children(recursive=True)
    assert any(Path(process.cwd()) == network.workspace_roots[1] for process in children)
    assert all(row["binding"]["package_id"] != "backyard.mcp-stdio"
               for row in relay.post(status, json={"gateway_id": local_id}).raise_for_status().json()["data"]["plugins"])
    change("stop", registration_id=receipt["registration_id"])
    _, alive = psutil.wait_procs(children, timeout=10)
    assert not alive and host.is_running()
    (artifacts / "remote-processes.json").write_text(json.dumps({
        "target": target, "plugin": host.pid, "exited": [item.pid for item in children],
    }))
