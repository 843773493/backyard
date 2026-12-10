"""双浏览器经真实 Workbench、Gateway 和受控 HTTP 回放补充原执行。"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import commentjson
import httpx
import pytest

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.workbench.metadata import (
    metadata_case as metadata_case,  # noqa: PLC0414
)


@pytest.fixture(autouse=True)
def steering_web_assets(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    prepared = os.getenv("BOXTEAM_SOURCE_WEB_ASSETS")
    assets = source_workbench_assets(request, prepared)
    assert (assets / "version.json").is_file(), assets
    monkeypatch.setenv("BOXTEAM_WEB_ASSETS", str(assets))


@pytest.mark.parametrize("metadata_case", ["tests.support.e2e_control.gateway_app:app"], indirect=True)
@pytest.mark.parametrize("scenario", ["transcript", "steering", "goal-control"])
async def test_two_clients_steer_same_execution_and_reconnect(
    request: pytest.FixtureRequest,
    metadata_case: tuple[httpx.AsyncClient, TestRunContext, Path, ModelStreamReplay],
    scenario: str,
) -> None:
    client, context, workspace, provider = metadata_case
    # 两个浏览器同时进入产品页前，先等本次隔离工作区的冷启动完成。
    (await client.get("/api/v1/workspace")).raise_for_status()
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "补充执行验收需要 Chromium"
    config = commentjson.loads((workspace / ".boxteam/workspace.jsonc").read_text())
    endpoint = config["profiles"]["provider.primary"]["settings"]["model_options"]["endpoint"]
    supervisor = context.project_root / "app/runtime" / ("windows_job.py" if sys.platform == "win32" else "posix_job.py")
    command = [sys.executable, str(supervisor), "--memory-limit-kb", "4194304", "--timeout-seconds", "150", "--",
               "bun", "tests/integration/clients/web/execution_steering.mjs"]
    result_path = context.artifacts_dir / "execution-steering.json"
    with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
        completed = await asyncio.to_thread(subprocess.run, command, cwd=context.project_root,
            env={**os.environ, **temporary, **provider.environment, "BOXTEAM_BROWSER_BASE_URL": str(client.base_url).rstrip("/"),
                 "BOXTEAM_BROWSER_RESULT_PATH": str(result_path), "BOXTEAM_STEER_MODEL_ENDPOINT": endpoint,
                 "BOXTEAM_STEERING_SCENARIO": scenario,
                 "BOXTEAM_STEERING_CDP_PORT": str(integration_ports_for_file(Path(request.node.path)).port(22)),
                 "BOXTEAM_BROWSER_SCREENSHOT_PATH": str(context.artifacts_dir / "failure.png"),
                 "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium},
            capture_output=True, text=True, timeout=165, check=False)
    (context.artifacts_dir / "browser.stdout.raw").write_text(completed.stdout)
    (context.artifacts_dir / "browser.stderr.raw").write_text(completed.stderr)
    (context.artifacts_dir / "browser-process.json").write_text(json.dumps({"command": command,
        "exit_code": completed.returncode}, ensure_ascii=False, indent=2))
    assert completed.returncode == 0, completed.stdout + completed.stderr
    result = json.loads(result_path.read_text())
    assert result["phase"] == "complete" and result["pageErrors"] == []
    if scenario == "goal-control":
        assert result["goalExplicitControl"]["cleared"]["status"] == "applied"
