"""真实 Workbench 通道管理、树节点绑定和来源回复，平台边界使用正式 SDK 测试插件。"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from backyard_process_runtime import bounded_command_args

from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.channel_gateway import (
    ChannelGatewayCase,
)
from tests.support.paths import chromium_temporary_environment
from tests.support.plugin_package import install_plugin_async
from tests.support.ports import integration_ports_for_file
from tests.support.target_gateway_network import read_http_observations


@pytest.fixture(autouse=True)
def channel_workbench_assets(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    prepared = os.getenv("BACKYARD_SOURCE_WEB_ASSETS")
    assets = source_workbench_assets(request, prepared)
    assert (assets / "version.json").is_file()
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(assets))


# 通道 Gateway 装具归 tests/support/channel_gateway.py，页面与 HTTP 验收共用同一业务入口。
@pytest.mark.asyncio
async def test_channel_management_binding_and_reply_in_real_workbench(
    channel_gateway_case: ChannelGatewayCase, prepared_channel_provider_package: Path,
) -> None:
    case = channel_gateway_case
    theme = case.context.artifacts_dir / "alpine-lake.zip"
    await asyncio.to_thread(subprocess.run, ["bun", "scripts/plugins/pack-alpine-lake.mjs", "--output", str(theme)],
                            cwd=case.context.project_root, check=True, timeout=60)
    await install_plugin_async(lambda path, data: case.client.post(path, json=data),
                               gateway_id=case.gateway_id, path=str(theme))
    await install_plugin_async(
        lambda path, payload: case.client.post(path, json=payload),
        gateway_id=case.gateway_id,
        path=str(prepared_channel_provider_package.with_name("channel-provider-telegram.zip")),
    )
    executable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert executable, "通道工作台验收需要 Chromium"
    context = case.context
    cdp_port = integration_ports_for_file(Path(__file__)).port("channel-theme-contrast")
    command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "240",
               "--", "bun", "tests/integration/clients/web/gateway_channels.mjs"]
    with chromium_temporary_environment(context.runtime_root_for_node("browser") / "chromium-tmp") as temporary:
        completed = await asyncio.to_thread(subprocess.run, command, cwd=context.project_root,
            capture_output=True, text=True, check=False, timeout=255,
            env={**os.environ, **temporary, **case.replay.environment,
                 "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": executable,
                 "BACKYARD_CHANNEL_BROWSER_INPUT": json.dumps({
                     "baseUrl": str(case.client.base_url), "gatewayId": case.gateway_id, "workspaceId": case.workspace_id,
                     "pluginPort": case.plugin_port, "pluginToken": case.plugin_token, "providerId": case.provider_id,
                     "modelInteractions": case.model_interactions, "expectedReply": case.expected_reply,
                     "artifacts": str(context.artifacts_dir), "cdpPort": cdp_port,
                 })})
    (context.artifacts_dir / "browser.stdout.raw").write_text(completed.stdout, encoding="utf-8")
    (context.artifacts_dir / "browser.stderr.raw").write_text(completed.stderr, encoding="utf-8")
    (context.artifacts_dir / "browser-process.json").write_text(json.dumps({
        "command": command, "exit_code": completed.returncode,
    }) + "\n", encoding="utf-8")
    assert completed.returncode == 0, f"{completed.stdout}\n{completed.stderr}\n{context.artifacts_dir}"
    result = json.loads((context.artifacts_dir / "browser-result.json").read_text(encoding="utf-8"))
    assert result["phase"] == "complete"
    assert result["pageErrors"] == []
    assert len(result["samples"]) == 20
    assert result["telegram"]["field"] == "bot_token"
    assert result["connections"]["active"] == result["connections"]["event_stream_active"] == 1


def test_channel_targets_are_independent(target_gateway_network) -> None:
    """两台真实 Gateway，配对和隧道沿 loopback 装具；仅在浏览器端延迟与拒绝库存订阅。"""
    network = target_gateway_network
    context = network.context
    entry, _remote = network.clients
    topology = json.loads((context.artifacts_dir / "topology.json").read_text())
    entry.post("/api/gateway/remote-gateways", json={
        "name": "通道管理测试端", "host": "127.0.0.1", "port": 22, "username": "channel",
        "private_key_path": topology["private_key"], "remote_gateway_port": topology["ports"][3],
    }).raise_for_status()
    targets = entry.get("/api/gateway/management/gateways").raise_for_status().json()["data"]["items"]
    peer = next(item for item in targets if item["gateway_id"] == network.gateway_ids[1])
    local = {"gateway_id": network.gateway_ids[0], "name": "本地", "connection_kind": "local"}
    executable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert executable
    command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "120",
               "--", "bun", "tests/integration/clients/web/channel_targets.mjs"]
    with chromium_temporary_environment(context.runtime_root_for_node("browser") / "chromium-tmp") as temporary:
        completed = subprocess.run(command, cwd=context.project_root, capture_output=True, text=True, timeout=135,
            check=False, env={**os.environ, **temporary, "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": executable,
                "BACKYARD_CHANNEL_TARGETS": json.dumps({"url": str(entry.base_url), "peer": peer, "local": local,
                                                    "artifacts": str(context.artifacts_dir)})})
    (context.artifacts_dir / "targets.log").write_text(completed.stdout + completed.stderr, encoding="utf-8")
    assert completed.returncode == 0, completed.stdout + completed.stderr
    result = json.loads((context.artifacts_dir / "jump.json").read_text(encoding="utf-8"))
    assert result["phase"] == "complete"
    for phase in ("unique", "explicit-second"):
        observation, = read_http_observations(network.observation_paths["gateway-b"], result[phase]["requestId"])
        assert observation["path"] == "/api/gateway/service-plugins/inventory"
        assert observation["status"] == 200 and observation["workspace_id"] is None
        assert observation["target_gateway_id"] == peer["gateway_id"]
        assert observation["sender_gateway_id"] == local["gateway_id"]
    assert not read_http_observations(network.observation_paths["gateway-b"], result["local"]["requestId"])
