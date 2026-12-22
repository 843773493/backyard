"""两个独立的 Workbench 浏览器上下文观察团队热启停和原地恢复。"""

import json
import os
import shutil
import subprocess
import time

import pytest
from backyard_process_runtime import bounded_command_args

from app.gateway.plugins.packages import PluginPackageStore
from tests.harness.python.web_workbench import source_workbench_assets
from tests.support.paths import chromium_temporary_environment
from tests.support.workspace_plugin_probe import (
    workspace_plugin_case as workspace_plugin_case,  # noqa: PLC0414
)


@pytest.mark.usefixtures("bundled_workspace_team")
@pytest.mark.parametrize("damaged_artifact", [False, True], ids=["scope-sync", "artifact-recovery"])
def test_workbench_workspace_team_scope_and_sync(
    request, monkeypatch, unused_tcp_port_factory, team_bundled_package, damaged_artifact,
):
    assets = source_workbench_assets(request, os.getenv("BACKYARD_SOURCE_WEB_ASSETS"))
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(assets))
    client, context, roots = request.getfixturevalue("workspace_plugin_case")
    names = ["Team A"] if damaged_artifact else ["Team A", "Team B"]
    targets = {}
    for root, name in zip(roots[:len(names)], names, strict=True):
        response = client.post("/api/gateway/managed-workspaces", json={"root_path": str(root), "name": name}, timeout=100)
        assert response.is_success, response.text
        targets[name] = next(item for item in response.json()["data"]["items"] if item["name"] == name)
    target = targets[names[0]]
    prefix = f"/api/v1/workspaces/{target['workspace_id']}/sessions"
    response = client.post(prefix, json={"title": "团队停用后重开", "agent_id": "default"})
    assert response.is_success, response.text
    session_id = response.json()["data"]["session_id"]
    response = client.get(f"{prefix}/{session_id}/main-thread")
    assert response.is_success, response.text
    thread_id = response.json()["data"]["thread_id"]
    failed_generation = None
    if damaged_artifact:
        listed = client.get("/api/gateway/workspaces").raise_for_status().json()["data"]["items"]
        current = next(item for item in listed if item["workspace_id"] == target["workspace_id"])
        home = context.backyard_home_for_node(request.node.nodeid)
        store = PluginPackageStore(home / "plugins/packages")
        entrypoint = store.package_root("backyard.team", team_bundled_package["package_version"]) / "entrypoint.py"
        original = entrypoint.read_bytes()
        entrypoint.write_bytes(original + b"\n# fixture drift\n")
        try:
            response = client.post(f"/api/gateway/workspaces/{target['workspace_id']}/runtime/restart-safe", json={
                "expected_backend_generation": current["backend_generation"],
                "expected_workspace_ids": current["affected_workspace_ids"],
            }, timeout=100)
            receipt = response.raise_for_status().json()["data"]
            assert receipt["status"] == "restarted", receipt
            failed_generation = receipt["backend_generation"]
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                slots = client.post("/api/gateway/service-plugins/status", json={
                    "gateway_id": target["gateway_id"],
                }).raise_for_status().json()["data"]["plugins"]
                if any(slot["binding"]["workspace_id"] == target["workspace_id"]
                       and slot["binding"]["package_id"] == "backyard.team"
                       and slot["state"] == "failed" for slot in slots):
                    break
                time.sleep(0.1)
            else:
                pytest.fail("Gateway 未观察到指定 Workspace 的制品启动失败")
        finally:
            # 恢复制品原件后，原失败尝试保留到用户明确重试。
            entrypoint.write_bytes(original)

    def generations():
        items = client.get("/api/gateway/workspaces").raise_for_status().json()["data"]["items"]
        return {item["name"]: item["backend_generation"] for item in items if item["name"] in targets}

    before = generations()
    if damaged_artifact:
        assert before[names[0]] == failed_generation
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "团队协作 Workbench 验收需要 Chromium"
    command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "260",
               "--", "node", "tests/integration/clients/web/plugin_management/workspace_team_plugin.mjs"]
    payload = {
        "baseUrl": str(client.base_url), "artifacts": str(context.artifacts_dir), "names": names,
        "failedBackendGeneration": failed_generation,
        "cdpPort": unused_tcp_port_factory(), "sessionId": session_id, "threadId": thread_id,
        "sessionUri": (f"backyard://{target['gateway_id']}/workspace/{target['workspace_id']}"
                       f"/resources/session/{session_id}/threads/{thread_id}"),
    }
    with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
        result = subprocess.run(command, cwd=context.project_root, timeout=275, check=False, capture_output=True,
            env={**os.environ, **temporary, "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                 "BACKYARD_TEAM_WORKBENCH_INPUT": json.dumps(payload)})
    (context.artifacts_dir / "browser.stdout.raw").write_bytes(result.stdout)
    (context.artifacts_dir / "browser.stderr.raw").write_bytes(result.stderr)
    (context.artifacts_dir / "browser-process.json").write_text(json.dumps({"command": command, "exit_code": result.returncode}))
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    after = generations()
    (context.artifacts_dir / "team-backend-generations.json").write_text(json.dumps({"before": before, "after": after}))
    assert before == after
