"""沿正式 Workbench、Gateway 和模型 HTTP 回放验收预测及普通暖读取。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from backyard_process_runtime import bounded_command_args

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_backend as chat_backend,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_backend_backyard_home as chat_backend_backyard_home,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_loop_web_assets as chat_loop_web_assets,  # noqa: PLC0414
)
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import close_gateway_process, start_gateway_process


@pytest.mark.parametrize("chat_backend", [{"composer_predictions": True, "naming_suggestion": True, "idle_compaction": True}], indirect=True)
async def test_composer_predictions_in_workbench(chat_backend, chat_backend_backyard_home, chat_loop_web_assets, request):
    backend_url, workspace, replay = chat_backend
    test_file = Path(request.node.path)
    run = TestRunContext.from_test_file(test_file).prepare()
    ports = integration_ports_for_file(test_file)
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "需要真实 Chromium"
    gateway = start_gateway_process(
        workspace_root=workspace, default_backend_url=backend_url, port=ports.port(20),
        backyard_home=chat_backend_backyard_home, artifacts_dir=run.artifacts_dir / "gateway",
        extra_env={"BACKYARD_WEB_ASSETS": str(chat_loop_web_assets)},
    )
    command = [
        *bounded_command_args(run.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "175", "--",
        "node", "tests/integration/clients/web/composer_predictions.mjs",
    ]
    try:
        with chromium_temporary_environment(run.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
            completed = await asyncio.to_thread(
                subprocess.run, command, cwd=run.project_root, capture_output=True, text=True, timeout=190, check=False,
                env={**os.environ, **temporary, **replay.environment,
                     "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                     "BACKYARD_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}",
                     "BACKYARD_BROWSER_MODEL_ENDPOINT": f"http://127.0.0.1:{ports.port(10)}/v1/chat/completions",
                     "BACKYARD_BROWSER_CDP_PORT": str(ports.port(22)),
                     "BACKYARD_BROWSER_ARTIFACT_ROOT": str(run.artifacts_dir)},
            )
    finally:
        await asyncio.to_thread(close_gateway_process, gateway)
    (run.artifacts_dir / "browser.stdout.raw").write_text(completed.stdout, encoding="utf-8")
    (run.artifacts_dir / "browser.stderr.raw").write_text(completed.stderr, encoding="utf-8")
    (run.artifacts_dir / "browser-process.json").write_text(
        json.dumps({"command": command, "exit_code": completed.returncode}, indent=2), encoding="utf-8",
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    evidence = json.loads((run.artifacts_dir / "browser-result.json").read_text(encoding="utf-8"))
    for policy in evidence["naming"]["policies"]:
        requests = {
            saved["identity"]["model_call_id"]: saved["request"]
            for path in replay.artifacts.glob("*.json")
            if (saved := json.loads(path.read_text(encoding="utf-8")))["identity"]["session_id"] == policy["sessionId"]
        }
        assert set(requests) == set(policy["planned"])
        conversation = requests[policy["planned"][-1]]
        assert conversation["model"] == "browser-chat-tool-loop-stub"
        if policy["automatic"]:
            auto_title = requests[policy["planned"][0]]
            assert auto_title["model"] == "browser-naming-test-stub" and not auto_title.get("tools")
            assert policy["question"] in json.dumps(auto_title["messages"], ensure_ascii=False)
    suggestion_id = evidence["naming"]["modelCallId"]
    suggestion = json.loads((replay.artifacts / f"{suggestion_id}.json").read_text(encoding="utf-8"))["request"]
    assert suggestion["model"] == "browser-naming-test-stub" and not suggestion.get("tools")
