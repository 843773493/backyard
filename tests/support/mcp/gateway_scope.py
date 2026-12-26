"""构建并在真实 Gateway 上绑定共享 MCP 插件探针。"""

from __future__ import annotations

import json
import zipfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import commentjson
import httpx

from tests.support.mcp.plugin_lifecycle import McpPluginCase, _skill_package
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)


def gateway_mcp_package(path: Path, prepared_package: Path) -> Path:
    prepared = _skill_package(path.with_suffix(".skills.zip"), prepared_package)
    with zipfile.ZipFile(prepared) as source, zipfile.ZipFile(path, "w") as archive:
        manifest = commentjson.loads(source.read("plugin.jsonc").decode())
        plugin, = manifest["plugins"]
        plugin.update(instance_scope="gateway", entrypoint=["shared_http.py"])
        plugin["contributes"]["configuration"] = {"type": "object", "additionalProperties": False,
            "required": ["definitions", "receipts", "calls"],
            "properties": {key: {"type": "string"} for key in ("definitions", "receipts", "calls")}}
        for entry in source.infolist():
            if entry.filename == "bridge.py":
                continue
            archive.writestr(entry, json.dumps(manifest).encode() if entry.filename == "plugin.jsonc" else source.read(entry))
        archive.writestr("shared_http.py", Path("tests/support/mcp/gateway_plugin.py").read_bytes())
    prepared.unlink()
    return path


async def bind_gateway_mcp(case: McpPluginCase, *, enabled: bool = True) -> dict:
    path = "/api/gateway/config/sources/gateway_mutable_override"
    document = (await case.client.get(path)).raise_for_status().json()["data"]
    source = commentjson.loads(document["jsonc"])
    artifacts = case.context.artifacts_dir
    source.setdefault("settings", {}).setdefault("gateway", {}).setdefault("plugins", {}).update({
        "runtime": {"entries": [{"package_id": "backyard.mcp-stdio", "package_version": case.package_version,
            "plugin_id": "stdio", "enabled": enabled}]},
        "configuration": {"values": {"backyard.mcp-stdio": {"stdio": {
            key: str(artifacts / f"shared-{key}.jsonl") for key in ("definitions", "receipts", "calls")}}}},
    })
    response = await case.client.put(path, json={"gateway_id": case.gateway_id,
        "source_key": "gateway_mutable_override", "jsonc": json.dumps(source),
        "base_file_digest": document["file_digest"], "base_layer_revision": document["layer_revision"],
        "base_layer_digest": document["layer_digest"], "expected_active_revision": document["active_revision"],
        "expected_active_digest": document["active_digest"], "idempotency_key": f"shared-mcp-{enabled}"})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["edit"]["state"] == "active", response.text
    status = (await case.client.post("/api/gateway/service-plugins/status",
        json={"gateway_id": case.gateway_id})).raise_for_status().json()["data"]
    slot, = [item for item in status["plugins"] if item["binding"]["package_id"] == "backyard.mcp-stdio"]
    assert slot["binding"].get("workspace_id") is None
    assert slot["state"] == ("ready" if enabled else "stopped"), slot
    return slot


@asynccontextmanager
async def sibling_mcp_workspace(case: McpPluginCase) -> AsyncIterator[McpPluginCase]:
    second = prepare_default_test_workspace(workspace_root=case.workspace_root / "second-project",
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace", fresh_identity=True)
    second_config = install_test_workspace_config(workspace_root=second,
        config_path=Path.cwd() / "configs/tests/workspace/default.jsonc",
        schema_path=Path.cwd() / "configs/workspace_schema.jsonc")
    # 两个工作区使用同一回放提供方，身份与业务存储仍由各自产品入口创建。
    second_config.write_bytes((case.workspace_root / ".bkyd/workspace.jsonc").read_bytes())
    response = await case.client.post("/api/gateway/managed-workspaces", json={
        "root_path": str(second), "name": "Shared MCP second", "create_directory": False})
    response.raise_for_status()
    second_id = next(item["workspace_id"] for item in response.json()["data"]["items"] if item["name"] == "Shared MCP second")
    headers = case.client.headers.copy()
    headers["X-Backyard-Workspace-Id"] = second_id
    async with httpx.AsyncClient(base_url=case.client.base_url, headers=headers, cookies=case.client.cookies,
                                 timeout=90, trust_env=False) as client:
        yield replace(case, client=client, workspace_id=second_id, workspace_root=second)
