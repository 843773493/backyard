"""Provider／Agent 表单经正式 Workbench、Gateway 和原来源 writer 保存。"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.mcp.plugin_lifecycle import McpPluginCase
from tests.support.paths import chromium_temporary_environment
from tests.support.plugin_package import install_plugin_async


@pytest.fixture(autouse=True)
def entity_assets(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    prepared = os.getenv("BACKYARD_ENTITIES_WEB_ASSETS")
    assets = source_workbench_assets(request, prepared)
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(assets))
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))


async def _run_browser(case: McpPluginCase, script: str) -> dict:
    executable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert executable, "管理表单验收需要 Chromium"
    command = ["bun", f"tests/integration/clients/web/{script}"]
    with chromium_temporary_environment(case.context.runtime_root_for_node("browser") / "chromium-tmp") as temporary:
        # 完整流程跨多次保存和重载；单步仍由浏览器超时约束。
        result = await asyncio.to_thread(subprocess.run, command, cwd=case.context.project_root,
            capture_output=True, text=True, check=False, timeout=300,
            env={**os.environ, **temporary, "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": executable,
                 "BACKYARD_BROWSER_ARTIFACTS": str(case.context.artifacts_dir), "BACKYARD_ENTITIES_FIXTURE": json.dumps({
                     "baseUrl": str(case.client.base_url), "gatewayId": case.gateway_id, "workspaceId": case.workspace_id})})
    (case.context.artifacts_dir / "browser.stdout.raw").write_text(result.stdout)
    (case.context.artifacts_dir / "browser.stderr.raw").write_text(result.stderr)
    (case.context.artifacts_dir / "browser-process.json").write_text(json.dumps({"command": command, "exit_code": result.returncode}) + "\n")
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}\n{case.context.artifacts_dir}"
    observed = json.loads((case.context.artifacts_dir / "result.json").read_text())
    assert observed["phase"] == "completed"
    assert observed["pageErrors"] == []
    return observed


@pytest.mark.parametrize("mcp_plugin_case", ["user:workspace_local"], indirect=True, ids=["explicit-user-chain"])
async def test_configuration_entities_use_original_source_model(mcp_plugin_case: McpPluginCase, request: pytest.FixtureRequest) -> None:
    case = mcp_plugin_case
    # 本场景首次请求直接读取工作区，仅等待原目标明确的启动回执。
    async with asyncio.timeout(60):
        while True:
            health = await case.client.get("/api/v1/health")
            detail = health.json().get("detail") if health.status_code == 503 else None
            if not (isinstance(detail, dict) and detail.get("code") == "workspace_starting"
                    and detail.get("workspace_id") == case.workspace_id and detail.get("gateway_id") == case.gateway_id):
                health.raise_for_status()
                break
            await asyncio.sleep(0.2)
    observed = await _run_browser(case, "configuration_entities.mjs")
    secret = observed["namedSecret"]
    home = case.context.backyard_home_for_node(request.node.nodeid)
    vault = home / "state/gateway/credentials/secrets/vault.json"
    assert b"integration-secret-" not in vault.read_bytes()
    # 重启真实 Gateway 和所属后端，再核对同一稳定 ID、修订和可解密性。
    await asyncio.to_thread(case.restart_gateway)
    keys = await case.client.get("/api/gateway/secrets")
    keys.raise_for_status()
    restored = next(item for item in keys.json()["data"]["items"] if item["id"] == secret["id"])
    assert restored == secret
    resolved = await case.client.post("/api/gateway/internal/secrets/resolve", json={
        "gateway_id": case.gateway_id, "uses": [{"id": secret["id"], "binding": secret["bindings"][0]}],
    })
    resolved.raise_for_status()
    value = resolved.json()["data"]["items"][secret["id"]]
    assert value["revision"] == 4 and value["value"].endswith("-rotated")
    (case.context.artifacts_dir / "secret-restart.json").write_text(json.dumps({
        "metadata": restored, "decrypted_after_restart": True, "request_id": resolved.json()["request_id"],
    }, ensure_ascii=False) + "\n")


@pytest.mark.parametrize("mcp_plugin_case", ["user:workspace_local"], indirect=True, ids=["explicit-user-chain"])
async def test_configuration_entities_create_codex_provider(mcp_plugin_case: McpPluginCase) -> None:
    await _run_browser(mcp_plugin_case, "configuration_entities_codex.mjs")


@pytest.mark.parametrize("mcp_plugin_case", ["user:workspace_local"], indirect=True, ids=["management"])
async def test_workbench_management_layout(mcp_plugin_case: McpPluginCase) -> None:
    case = mcp_plugin_case
    if os.getenv("BACKYARD_ENTITIES_CONTRAST") == "1":
        archive = case.context.artifacts_dir / "alpine-lake.zip"
        await asyncio.to_thread(subprocess.run, ["bun", "scripts/plugins/pack-alpine-lake.mjs", "--output", str(archive)],
            cwd=case.context.project_root, check=True, timeout=60)
        await install_plugin_async(lambda path, data: case.client.post(path, json=data),
            gateway_id=case.gateway_id, path=str(archive))
    await _run_browser(case, "management_layout.mjs")


@pytest.mark.parametrize("mcp_plugin_case", ["user:workspace_local"], indirect=True, ids=["credentials"])
async def test_configuration_credentials_two_workbenches(mcp_plugin_case: McpPluginCase) -> None:
    await _run_browser(mcp_plugin_case, "configuration_credentials.mjs")
