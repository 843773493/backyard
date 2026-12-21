"""真实 Electron 管理来源保存、正常关窗及同 Home 重启恢复。"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path

import httpx
import pytest
from backyard_process_runtime import bounded_command_args

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.paths import chromium_temporary_environment
from tests.support.workbench.electron_package import (
    electron_service_ports as electron_service_ports,  # noqa: PLC0414
)
from tests.support.workbench.electron_package import (
    packaged_electron as packaged_electron,  # noqa: PLC0414
)
from tests.support.workbench.electron_package import run_electron_process
from tests.support.workbench.metadata import (
    metadata_case as metadata_case,  # noqa: PLC0414
)


@pytest.fixture(autouse=True)
def management_assets(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    prepared = os.getenv("BACKYARD_NATIVE_MANAGEMENT_WEB_ASSETS")
    assets = source_workbench_assets(request, prepared)
    assert (assets / "version.json").is_file(), assets
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(assets))


async def test_packaged_electron_management_save_and_restart(
    request: pytest.FixtureRequest,
    packaged_electron: Path,
    metadata_case: tuple[httpx.AsyncClient, TestRunContext, Path, ModelStreamReplay],
) -> None:
    client, context, workspace, _replay = metadata_case
    node = shutil.which("node")
    assert node, "原生 Electron inspector 需要目标 Node"
    response = await client.get("/api/gateway/workspaces")
    response.raise_for_status()
    envelope = response.json()
    assert envelope["request_id"] == response.headers["X-Request-ID"]
    owner = envelope["data"]["active_workspace"]
    credential = await client.get("/api/gateway/auth/local-credential")
    credential.raise_for_status()
    runtime, artifacts = context.runtime_root_for_node(request.node.nodeid), context.artifacts_dir
    command = [*bounded_command_args(context.project_root),
        "--memory-limit-kb", "4194304", "--timeout-seconds", "240", "--", "xvfb-run", "-a",
        node, "tests/integration/clients/electron/native_management_closure.mjs"]
    with chromium_temporary_environment(runtime / "native-tmp") as temporary:
        status = await asyncio.to_thread(run_electron_process, command, cwd=context.project_root,
            log=artifacts / "native-management-driver.log", timeout=255, environment={**os.environ, **temporary,
                "BACKYARD_ELECTRON_EXECUTABLE": str(packaged_electron),
                "BACKYARD_ELECTRON_GATEWAY": str(client.base_url).rstrip("/"),
                "BACKYARD_ELECTRON_OWNER": json.dumps(owner),
                "BACKYARD_ELECTRON_TOKEN": credential.json()["data"]["token"],
                "BACKYARD_ELECTRON_RUNTIME": str(runtime), "BACKYARD_ELECTRON_ARTIFACTS": str(artifacts),
                "BACKYARD_NATIVE_MANAGEMENT_WORKSPACE": str(workspace),
            })
    assert status == 0, f"原生管理保存／重启失败：{artifacts}"
    result = json.loads((artifacts / "native-management.json").read_text())
    assert result["phase"] == "complete" and result["recoveredOwner"] == owner
    native = result["native"]
    assert len(native["launches"]) == len(native["exits"]) == 2
    assert all(exit_status["code"] == 0 and exit_status["signal"] is None for exit_status in native["exits"])
    assert native["launches"][0]["location"] == native["launches"][1]["location"]
    assert all(value["requestId"] for value in result["backendValues"])
    # 常驻订阅已走 WS；HTTP 请求失败没有旧 SSE 的中断豁免。
    assert result["pageErrors"] == []
