"""经真实 Gateway、Workspace 与 Workbench 验证静态详情和精确 Skill 草稿。"""

import json
import os
import shutil
import subprocess
import zipfile

import commentjson
from backyard_process_runtime import bounded_command_args

from tests.harness.python.web_workbench import source_workbench_assets
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.paths import chromium_temporary_environment
from tests.support.plugin_package import install_plugin, write_guide_plugin
from tests.support.workspace_plugin_probe import (
    workspace_plugin_case as workspace_plugin_case,  # noqa: PLC0414
)


def test_plugin_presentation(request, monkeypatch, unused_tcp_port_factory, prepared_channel_provider_package):
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(source_workbench_assets(request, os.getenv("BACKYARD_SOURCE_WEB_ASSETS"))))
    client, context, roots = request.getfixturevalue("workspace_plugin_case")
    result = client.post("/api/gateway/managed-workspaces",
        json={"root_path": str(roots[0]), "name": "Guide workspace"}, timeout=100).raise_for_status()
    target = next(row for row in result.json()["data"]["items"] if row["name"] == "Guide workspace")
    gateway_id, workspace_id = target["gateway_id"], target["workspace_id"]
    prefix = f"/api/v1/workspaces/{workspace_id}/sessions"
    session_id = client.post(prefix, json={"title": "Draft recipient"}).raise_for_status().json()["data"]["session_id"]
    thread_id = client.get(f"{prefix}/{session_id}/main-thread").raise_for_status().json()["data"]["thread_id"]
    archive = context.artifacts_dir / "guide.zip"
    write_guide_plugin(archive)
    install_plugin(lambda path, data: client.post(path, json=data), gateway_id=gateway_id, path=str(archive))
    channel = context.artifacts_dir / "channel-guide.zip"
    with zipfile.ZipFile(prepared_channel_provider_package) as source_zip, zipfile.ZipFile(channel, "w") as package:
        for item in source_zip.infolist():
            data = source_zip.read(item)
            if item.filename == "plugin.jsonc":
                channel_manifest = json.loads(data)
                plugin, = channel_manifest["plugins"]
                plugin["requires"].append({"extension_point": "presentation", "version": 1})
                plugin["contributes"]["presentation"] = {
                    "channel_ids": ["fixture.mock"], "setup_skill_id": "channel-communication",
                }
                data = json.dumps(channel_manifest).encode()
            package.writestr(item, data)
    install_plugin(lambda path, data: client.post(path, json=data), gateway_id=gateway_id, path=str(channel))
    source = "/api/gateway/config/sources/gateway_mutable_override"
    current = client.get(source).raise_for_status().json()["data"]
    config = commentjson.loads(current["jsonc"])
    config["settings"]["gateway"].setdefault("plugins", {})["runtime"] = {"entries": [{
        "package_id": "guide.example", "plugin_id": "gateway", "package_version": "1.0.0", "enabled": True,
    }, {
        "package_id": "proof.channel-fixture", "plugin_id": "fixture", "package_version": "1.0.0", "enabled": True,
    }]}
    saved = client.put(source, json={"gateway_id": gateway_id, "source_key": "gateway_mutable_override",
        "jsonc": json.dumps(config), "base_file_digest": current["file_digest"],
        "base_layer_revision": current["layer_revision"], "base_layer_digest": current["layer_digest"],
        "expected_active_revision": current["active_revision"], "expected_active_digest": current["active_digest"],
        "idempotency_key": "guide-enable"}).raise_for_status().json()["data"]
    assert saved["edit"]["state"] == "active", saved
    payload = {"baseUrl": str(client.base_url), "artifacts": str(context.artifacts_dir),
        "cdpPort": unused_tcp_port_factory(), "workspaceId": workspace_id, "gatewayId": gateway_id,
        "sessionUri": f"backyard://{gateway_id}/workspace/{workspace_id}/resources/session/{session_id}/threads/{thread_id}"}
    command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "125",
               "--", "node", str(context.test_file.with_name("plugin_presentation.mjs"))]
    with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
        browser = subprocess.run(command, cwd=context.project_root, timeout=140, check=False, capture_output=True,
            env={**os.environ, **temporary,
                 "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium"),
                 "BACKYARD_PRESENTATION_INPUT": json.dumps(payload)})
    (context.artifacts_dir / "browser-process.json").write_text(json.dumps({"command": command, "exit_code": browser.returncode,
        "stdout": browser.stdout.decode(), "stderr": browser.stderr.decode()}, ensure_ascii=False))
    assert browser.returncode == 0, browser.stderr.decode()
    snapshot = client.post("/api/gateway/channels/snapshot",
        json={"target": {"gateway_id": gateway_id}}).raise_for_status().json()["data"]
    assert snapshot["accounts"] == [] and snapshot["bindings"] == []
