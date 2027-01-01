"""真实工作台断线与后端崩溃交接。仅模型上游使用手写 SSE。"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import psutil
import pytest

from app.core.workspace_identity import read_workspace_id
from app.gateway.runtime.process_lifecycle import ManagedProcess
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.integration.clients.web.itemized_context.test_fork_prefix_recovery import (
    prefix_runtime as prefix_runtime,  # noqa: PLC0414
)
from tests.support.api_waiters import wait_for_workspace_ready
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import LOCAL_TOKEN_HEADERS
from tests.support.processes.scope import capture_test_processes, register_test_process


@pytest.mark.asyncio
async def test_transcript_recovery_with_controlled_sse(
    request: pytest.FixtureRequest,
    prefix_runtime: tuple[str, Path, ModelStreamReplay, int, Path],
) -> None:
    url, workspace, replay, gateway_pid, token_file = prefix_runtime
    async with httpx.AsyncClient(base_url=url, headers=LOCAL_TOKEN_HEADERS, trust_env=False) as client:
        await wait_for_workspace_ready(client, read_workspace_id(workspace))
    path = Path(request.node.path)
    run = TestRunContext.from_test_file(path).prepare()
    artifacts = run.artifacts_dir
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium
    env = os.environ | replay.environment | {
        "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
        "BACKYARD_BROWSER_BASE_URL": url,
        "BACKYARD_BROWSER_ARTIFACT_ROOT": str(artifacts),
        "BACKYARD_BROWSER_MODEL_ENDPOINT": f"http://127.0.0.1:{integration_ports_for_file(path).port(10)}/v1/chat/completions",
        "BACKYARD_RECOVERY_CDP_PORT": str(integration_ports_for_file(path).port(30)),
        "BACKYARD_TEST_GATEWAY": json.dumps([gateway_pid, psutil.Process(gateway_pid).create_time()]),
        "BACKYARD_TEST_TOKEN_FILE": str(token_file),
        "BACKYARD_TEST_PYTHON": sys.executable,
    }
    command = ["node", str(path.with_name("transcript_recovery.mjs"))]
    with (
        chromium_temporary_environment(run.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temp,
        (artifacts / "browser.log").open("x", encoding="utf-8") as output,
        capture_test_processes(),
    ):
        process = await asyncio.to_thread(
            subprocess.Popen, command, env=env | temp, stdout=output, stderr=subprocess.STDOUT,
            text=True, start_new_session=True,
        )
        managed = ManagedProcess(process=process, log_file=output)
        register_test_process(managed, managed.close)
        code = await asyncio.to_thread(process.wait, timeout=300)
    assert code == 0, (artifacts / "browser.log").read_text()
    result = json.loads((artifacts / "recovery.json").read_text())
    assert result["phase"] == "complete" and not result["errors"]
    events = replay.control.events
    received = [event["operation_id"] for event in events if event["phase"] == "model.request_received"]
    invoked = [event["operation_id"] for event in events if event["phase"] == "agent.tool.before_invoke"]
    (artifacts / "invocations.json").write_text(json.dumps({"models": received, "tools": invoked}))
    assert received == result["calls"]
    assert sorted(invoked) == sorted([
        received[0] + ":tool-call:prefix-read",
        received[3] + ":tool-call:retry-read",
        received[5] + ":tool-call:adopt-read",
        *(received[1] + f":tool-call:offline-read-{index}" for index in range(6)),
    ])
