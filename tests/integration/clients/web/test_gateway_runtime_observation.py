"""Gateway 遥测设置、实际回执和安全诊断复制经正式 Workbench 验收。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from backyard_plugin_sdk.logging_contract import load_runtime_log_contract
from backyard_process_runtime import bounded_command_args

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.workbench.metadata import (
    metadata_case as metadata_case,  # noqa: PLC0414
)


@pytest.fixture(autouse=True)
def observation_assets(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    prepared = os.getenv("BACKYARD_GATEWAY_MANAGEMENT_WEB_ASSETS")
    assets = source_workbench_assets(request, prepared)
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(assets))


async def test_gateway_runtime_settings_and_diagnostic_summary(
    request: pytest.FixtureRequest,
    metadata_case: tuple[object, TestRunContext, Path, object],
) -> None:
    client, context, workspace, _provider = metadata_case
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "Gateway 诊断验收需要真实 Chromium"
    gateway_id = (await client.get("/api/gateway/health")).json()["data"]["gateway_id"]
    workspace_id = (await client.get("/api/v1/workspace")).json()["data"]["workspace_id"]
    assets = Path(os.environ["BACKYARD_WEB_ASSETS"])
    product = json.loads((assets / "version.json").read_text())["product"]
    home = context.backyard_home_for_node(request.node.nodeid)
    log_contract = load_runtime_log_contract()
    log_root = log_contract.root_for(home)
    # 此装具直启 Gateway，没有 Launcher；在原受管日志位置提供可读样本。
    launcher_log = log_contract.path_for(log_root, "launcher")
    launcher_log.parent.mkdir(parents=True, exist_ok=True)
    launcher_log.write_text("scope-probe: gateway launcher log\n", encoding="utf-8")
    (context.artifacts_dir / "assets.json").write_text(json.dumps({
        "path": str(assets), "main_sha256": hashlib.sha256((assets / "out/main.js").read_bytes()).hexdigest(),
    }) + "\n")
    command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "180", "--",
        "node", "tests/integration/clients/web/gateway_runtime_observation.mjs"]
    with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
        completed = await asyncio.to_thread(subprocess.run, command, cwd=context.project_root,
            capture_output=True, text=True, timeout=195, check=False,
            env={**os.environ, **temporary, "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                "BACKYARD_BROWSER_ARTIFACTS": str(context.artifacts_dir), "BACKYARD_GATEWAY_OBSERVATION_FIXTURE": json.dumps({
                    "baseUrl": str(client.base_url).rstrip("/"), "gatewayId": gateway_id, "workspaceId": workspace_id,
                    "workspaceData": str(workspace / ".bkyd"), "gatewayControl": str(home / "state/gateway"),
                    "gatewayLogs": str(log_root), "cdpPort": integration_ports_for_file(context.test_file).port(22),
                    "product": product})})
    (context.artifacts_dir / "browser-process.json").write_text(json.dumps({"command": command, "exit_code": completed.returncode}) + "\n")
    (context.artifacts_dir / "browser.stdout.raw").write_text(completed.stdout, encoding="utf-8")
    (context.artifacts_dir / "browser.stderr.raw").write_text(completed.stderr, encoding="utf-8")
    assert completed.returncode == 0, completed.stdout + completed.stderr
    result = json.loads((context.artifacts_dir / "result.json").read_text())
    assert result["phase"] == "completed" and result["pageErrors"] == []
    assert result["unexpectedCalls"] == []
    assert result["summarySafe"] and result["appliedSettings"]
    assert result["navigationFailureKeptManagement"] is True
    assert result["gatewayDiagnosticsWithoutWorkspaceDirectory"] is True
    assert result["storageLocations"] and result["retentionOwner"] == gateway_id


def test_history_browser_target_isolation_and_revocation(target_gateway_network) -> None:
    """真实双 Gateway 和两份客户端上下文；SSH 配对和隧道沿公共 loopback 装具。"""
    from tests.integration.gateway.config.test_source_edit import SourceGateway
    from tests.integration.gateway.test_diagnostic_history import _configure

    network = target_gateway_network
    context = network.context
    entry, remote = network.clients
    topology = json.loads((context.artifacts_dir / "topology.json").read_text())
    registration = entry.post("/api/gateway/remote-gateways", json={
        "name": "运行历史测试端", "host": "127.0.0.1", "port": 22, "username": "history",
        "private_key_path": topology["private_key"], "remote_gateway_port": topology["ports"][3],
    })
    registration.raise_for_status()
    targets = entry.get("/api/gateway/management/gateways").raise_for_status().json()["data"]["items"]
    peer = next(item for item in targets if item["gateway_id"] == network.gateway_ids[1])
    observed = _configure(SourceGateway(remote, network.gateway_homes[1] / "config", context.artifacts_dir),
                          telemetry=False, statistics=True, interval=1000, key="shared-history")
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium
    command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "120",
               "--", "bun", "tests/integration/clients/web/gateway_history_targets.mjs"]
    with chromium_temporary_environment(context.runtime_root_for_node("browser") / "chromium-tmp") as temporary:
        completed = subprocess.run(command, cwd=context.project_root, capture_output=True, text=True,
            timeout=135, check=False, env={**os.environ, **temporary, "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                "BACKYARD_BROWSER_ARTIFACTS": str(context.artifacts_dir),
                "BACKYARD_HISTORY_FIXTURE": json.dumps({
                    "url": str(entry.base_url), "local": network.gateway_ids[0], "peer": peer,
                    "instance": observed["instance_id"], "interval": observed["statistics"]["collection_interval_ms"],
                })})
    (context.artifacts_dir / "history-browser.log").write_text(completed.stdout + completed.stderr, encoding="utf-8")
    assert completed.returncode == 0, completed.stdout + completed.stderr
