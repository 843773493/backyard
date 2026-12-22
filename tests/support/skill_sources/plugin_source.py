"""Plugin Skill 制品、工作区绑定和已发布来源的统一观察。"""

from __future__ import annotations

import asyncio
import json
import zipfile
from pathlib import Path

import commentjson
import httpx

PACKAGE = "proof.skill-package"
PLUGIN = "instructions"
NAME = "plugin-skill-proof"
BODIES = {"1.0.0": "PLUGIN_SKILL_FROZEN_V1 Ω\r\n", "2.0.0": "PLUGIN_SKILL_FROZEN_V2 Ω\r\n"}


def _archive(path: Path, version: str) -> str:
    manifest = {"package_id": PACKAGE, "version": version, "name": "Plugin Skill proof", "plugins": [{
        "id": PLUGIN, "name": "Plugin Skill proof", "instance_scope": "workspace",
        "requires": [{"extension_point": "skills", "version": 1}],
        "contributes": {"skills": [{"id": "guide", "path": "guides/arbitrary-layout"}]},
    }]}
    content = f"---\r\nname: {NAME}\r\ndescription: Plugin source description\r\n---\r\n{BODIES[version]}"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("plugin.jsonc", json.dumps(manifest))
        archive.writestr("guides/arbitrary-layout/SKILL.md", content)
        archive.writestr("guides/arbitrary-layout/reference.txt", f"REFERENCE_{version}\n")
    return content


async def _data(response: httpx.Response) -> dict:
    response.raise_for_status()
    assert response.headers["X-Request-ID"] == response.json()["request_id"]
    return response.json()["data"]


async def _bind(client: httpx.AsyncClient, gateway_id: str, workspace_id: str,
                version: str | None, *, enabled: bool = True) -> None:
    headers = {"X-Backyard-Workspace-Id": workspace_id}
    path = f"/api/v1/workspaces/{workspace_id}/config/sources/workspace_root_mutable_override"
    document = await _data(await client.get(path, headers=headers))
    source = commentjson.loads(document["jsonc"])
    source["settings"]["workspace"].setdefault("plugins", {})["runtime"] = {"entries": [] if version is None else [{
        "package_id": PACKAGE, "package_version": version, "plugin_id": PLUGIN, "enabled": enabled,
    }]}
    result = await _data(await client.put(path, headers=headers, json={
        "gateway_id": gateway_id, "workspace_id": workspace_id, "source_key": "workspace_root_mutable_override",
        "jsonc": json.dumps(source), "base_file_digest": document["file_digest"],
        "base_layer_revision": document["layer_revision"], "base_layer_digest": document["layer_digest"],
        "expected_active_revision": document["active_revision"], "expected_active_digest": document["active_digest"],
        "idempotency_key": f"skill-{workspace_id}-{version}-{enabled}",
    }))
    assert result["edit"]["state"] == "active", result


async def _published(client: httpx.AsyncClient, gateway_id: str, workspace_id: str,
                     version: str | None) -> dict:
    path = f"/api/gateway/skill-sources/{gateway_id}/workspaces/{workspace_id}"
    async with asyncio.timeout(15):
        while True:
            source = await _data(await client.get(path))
            entries = [entry for entry in source["entries"] if entry.get("plugin")]
            if (version is None and not entries) or (len(entries) == 1 and entries[0]["plugin"]["package_version"] == version):
                metadata = await _data(await client.get("/api/v1/resources/gateway-skills", headers={
                    "X-Backyard-Target-Gateway-Id": gateway_id, "X-Backyard-Workspace-Id": workspace_id,
                }))
                assert (metadata["gateway_id"], metadata["workspace_id"], metadata["revision"]) == (
                    gateway_id, workspace_id, source["revision"],
                )
                assert metadata["entries"] == [{key: entry[key] for key in (
                    "name", "display_uri", "available", "error_code", "layer", "priority", "plugin",
                )} for entry in source["entries"]]
                return source
            await asyncio.sleep(0.05)
