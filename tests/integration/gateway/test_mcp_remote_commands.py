"""同一工作区 UUID 下，托管命令只在目标 Gateway 的工作区运行。"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path

import commentjson
import psutil

from tests.support.plugin_package import install_plugin
from tests.support.target_gateway_network import TargetGatewayNetwork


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
