"""构建并在真实 Gateway 上绑定共享 MCP 插件探针。"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import commentjson

from tests.support.mcp.plugin_lifecycle import McpPluginCase, _skill_package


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
