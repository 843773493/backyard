"""真实 Workbench 通道管理、树节点绑定和来源回复，平台边界使用正式 SDK 测试插件。"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.channel_gateway import (
    ChannelGatewayCase,
    _set_channel_plugin_enabled,
    _wait_for_channel_plugin,
)
from tests.support.paths import chromium_temporary_environment
from tests.support.plugin_package import install_plugin_async
from tests.support.ports import integration_ports_for_file


@pytest.fixture(autouse=True)
def channel_workbench_assets(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    prepared = os.getenv("BOXTEAM_SOURCE_WEB_ASSETS")
    assets = source_workbench_assets(request, prepared)
    assert (assets / "version.json").is_file()
    monkeypatch.setenv("BOXTEAM_WEB_ASSETS", str(assets))


# 通道 Gateway 装具归 tests/support/channel_gateway.py，页面与 HTTP 验收共用同一业务入口。
@pytest.mark.asyncio
async def test_channel_management_binding_and_reply_in_real_workbench(
    channel_gateway_case: ChannelGatewayCase, prepared_channel_provider_package: Path,
) -> None:
    case = channel_gateway_case
    await install_plugin_async(
        lambda path, payload: case.client.post(path, json=payload),
        gateway_id=case.gateway_id,
        path=str(prepared_channel_provider_package.with_name("channel-provider-telegram.zip")),
    )
    await _set_channel_plugin_enabled(
        case.client, case.gateway_id, package_id="proof.channel-telegram", plugin_id="telegram", enabled=True,
    )
    await _wait_for_channel_plugin(
        case.client, case.gateway_id, package_id="proof.channel-telegram", plugin_id="telegram",
    )
    executable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert executable, "通道工作台验收需要 Chromium"
    context = case.context
    cdp_port = integration_ports_for_file(Path(__file__)).port("channel-theme-contrast")
    supervisor = context.project_root / "app/runtime" / ("windows_job.py" if os.name == "nt" else "posix_job.py")
    command = [sys.executable, str(supervisor), "--memory-limit-kb", "4194304", "--timeout-seconds", "240",
               "--", "bun", "tests/integration/clients/web/gateway_channels.mjs"]
    with chromium_temporary_environment(context.runtime_root_for_node("browser") / "chromium-tmp") as temporary:
        completed = await asyncio.to_thread(subprocess.run, command, cwd=context.project_root,
            capture_output=True, text=True, check=False, timeout=255,
            env={**os.environ, **temporary, **case.replay.environment,
                 "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": executable,
                 "BOXTEAM_CHANNEL_BROWSER_INPUT": json.dumps({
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
