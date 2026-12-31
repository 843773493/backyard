"""双浏览器经真实 Workbench、Gateway 和受控模型验证 Thread 引导及重连。"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

import commentjson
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
from tests.support.ports import integration_ports_for_file
from tests.support.workbench.metadata import (
    metadata_case as metadata_case,  # noqa: PLC0414
)


@pytest.fixture(autouse=True)
def steering_web_assets(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BACKYARD_STEERING_SCENARIO", request.node.callspec.params["scenario"])
    prepared = os.getenv("BACKYARD_SOURCE_WEB_ASSETS")
    assets = source_workbench_assets(request, prepared)
    assert (assets / "version.json").is_file(), assets
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(assets))


_SCENARIOS = [
    "transcript", "steering", "goal-control", "thread-pause", "thread-interrupt", "recoverable-steering", "mixed-queue", "queue-pagination",
    "waiting-attachments", "waiting-attachments-recovery", "task-mailbox", "task-model-edit", "queue-history-short", "queue-history-long",
    "control-natural", "control-crash", "control-pause-tools", "control-pause-overlap", "control-interrupt-overlap",
    *(f"control-{action}-{load}" for action in ("interrupt", "pause")
      for load in ("normal", "stream", "rollout", "diagnostics")),
]


@pytest.mark.parametrize(("scenario", "metadata_case"), [
    pytest.param(scenario, {"responses": scenario.endswith("-overlap"), "gateway_app": (
        "tests.integration.clients.web.control_timing_gateway:app" if scenario.startswith("control-") or scenario == "thread-interrupt"
        else "tests.support.e2e_control.gateway_app:app"
    )}, id=scenario) for scenario in _SCENARIOS
], indirect=["metadata_case"])
async def test_two_clients_observe_thread_steering_and_reconnect(
    request: pytest.FixtureRequest,
    metadata_case: tuple[httpx.AsyncClient, TestRunContext, Path, ModelStreamReplay],
    scenario: str,
) -> None:
    client, context, workspace, provider = metadata_case
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "Thread 引导验收需要 Chromium"
    config = commentjson.loads((workspace / ".bkyd/workspace.jsonc").read_text())
    endpoint = config["profiles"]["provider.primary"]["settings"]["model_options"]["endpoint"]
    command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "150", "--",
               "bun", "tests/integration/clients/web/execution_steering.mjs"]
    result_path = context.artifacts_dir / "execution-steering.json"
    with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
        completed = await asyncio.to_thread(subprocess.run, command, cwd=context.project_root,
            env={**os.environ, **temporary, **provider.environment, "BACKYARD_BROWSER_BASE_URL": str(client.base_url).rstrip("/"),
                 "BACKYARD_BROWSER_RESULT_PATH": str(result_path), "BACKYARD_STEER_MODEL_ENDPOINT": endpoint,
                 "BACKYARD_STEERING_SCENARIO": scenario,
                 "BACKYARD_STEERING_CDP_PORT": str(integration_ports_for_file(Path(request.node.path)).port(22)),
                 "BACKYARD_BROWSER_SCREENSHOT_PATH": str(context.artifacts_dir / "failure.png"),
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
    if scenario in {"thread-pause", "thread-interrupt"}:
        assert result["threadControl"]["selected_execution_id"] != result["threadControl"]["shown_execution_id"]
