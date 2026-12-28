"""正式 Workbench、Gateway、后端与精确模型回放的留言及重排交互。"""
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


@pytest.mark.parametrize("scenario", ["async_user_questions", "composer_status_notices", "composer_stop_session"])
async def test_composer_status_through_real_workbench(chat_backend, chat_backend_backyard_home, chat_loop_web_assets, request, scenario):
    await run_composer_status(chat_backend, chat_backend_backyard_home, chat_loop_web_assets, request, scenario)


async def run_composer_status(chat_backend, chat_backend_backyard_home, chat_loop_web_assets, request, scenario, *, retirement=False, recovery=False):
    backend_url, workspace, replay = chat_backend
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    ports = integration_ports_for_file(Path(request.node.path))
    def launch_gateway(log_dir: str):
        return start_gateway_process(
            workspace_root=workspace, default_backend_url=backend_url,
            port=ports.port(20), backyard_home=chat_backend_backyard_home,
            artifacts_dir=context.artifacts_dir / log_dir, extra_env={"BACKYARD_WEB_ASSETS": str(chat_loop_web_assets)},
        )

    def control_gateway(operation: str) -> dict[str, int]:
        nonlocal gateway
        if operation == "stop" and not gateway.closed:
            close_gateway_process(gateway, force=True)
        elif operation == "start" and gateway.closed:
            gateway = launch_gateway(f"gateway-after-{gateway.process.pid}")
        else:
            raise ValueError(f"Gateway 操作与当前进程状态不符: {operation}, closed={gateway.closed}")
        return {"pid": gateway.process.pid, "port": gateway.port}

    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "需要真实 Chromium"
    result_path = context.artifacts_dir / "browser-result.json"
    timeout_seconds = 320 if scenario == "composer_status_notices" else 150
    script = "async_user_questions" if scenario == "composer_stop_session" else scenario
    scenario_env = {"BACKYARD_BROWSER_STOP_SESSION_CDP_PORT": str(ports.port(21))} if scenario == "composer_stop_session" else {}
    if recovery:
        scenario_env["BACKYARD_STREAM_RECOVERY"] = "1"
    if scenario == "async_user_questions" and not retirement:
        scenario_env["BACKYARD_BROWSER_QUESTIONS_CDP_PORT"] = str(ports.port(21))
    command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", str(timeout_seconds), "--",
               "node", f"tests/integration/clients/web/{script}.mjs"]
    gateway = launch_gateway("gateway")
    try:
        if recovery:
            replay.control.bind_process_control("chat_gateway", control_gateway)
        with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
            result = await asyncio.to_thread(subprocess.run, command, cwd=context.project_root, capture_output=True, text=True, timeout=timeout_seconds + 15, check=False,
                env={**os.environ, **temporary, **replay.environment, **scenario_env, "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                    "BACKYARD_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}", "BACKYARD_BROWSER_RESULT_PATH": str(result_path),
                    "BACKYARD_BROWSER_BACKEND_URL": backend_url,
                    "BACKYARD_MESSAGE_STREAM_RETIREMENT_TEST": str(int(retirement)),
                    "BACKYARD_BROWSER_MODEL_ENDPOINT": f"http://127.0.0.1:{ports.port(10)}/v1/chat/completions",
                    "BACKYARD_BROWSER_ARTIFACT_ROOT": str(context.artifacts_dir)})
    finally:
        if recovery:
            replay.control.unbind_process_control("chat_gateway")
        await asyncio.to_thread(close_gateway_process, gateway)
    (context.artifacts_dir / "browser.stdout.raw").write_text(result.stdout, encoding="utf-8")
    (context.artifacts_dir / "browser.stderr.raw").write_text(result.stderr, encoding="utf-8")
    (context.artifacts_dir / "browser-process.json").write_text(json.dumps({"command": command, "exit_code": result.returncode}, indent=2), encoding="utf-8")
    assert result.returncode == 0, result.stdout + result.stderr
    actual = json.loads(result_path.read_text())
    assert actual["phase"] == "complete" and actual["pageErrors"] == []
    if retirement or recovery:
        return actual
    if scenario == "composer_stop_session":
        assert actual["idleSessionStop"]["requestId"]
        assert actual["preservedPendingStop"]["requestId"] and actual["preservedPendingStop"]["messageId"]
        return actual
    if scenario == "composer_status_notices":
        assert len(actual["warm"]) == 20
        assert actual["idleRequests"] == []
        assert actual["p95"] <= 500 and actual["max"] <= 1500
        assert actual["openMilliseconds"][0] <= 3000
        assert max(actual["openMilliseconds"][1], actual["warmOpenMilliseconds"]) <= 2000
        assert actual["olderPage"]["requestId"]
        assert actual["composerAvailableWhileReadingActivity"]
        assert actual["historicalFailure"]["retainedAcrossConfirmationAndBootstrap"]
        return actual
    assert actual["collapsedBodyReads"] == 0
    assert actual["questionsAfterDelete"] == 2
    assert actual["questionsAfterClear"] == 0
    assert actual["narrowStatus"]["focusRestored"]
    assert actual["order"] == ["B 用户回答", "A 普通消息"]
    assert actual["consumedOrder"] == ["B 用户回答", "A 普通消息", "执行领取与撤回竞争"]
    assert actual["claimedWithdrawal"]["requestId"]
    assert actual["batchWithdrawal"]["requestId"] and actual["batchWithdrawal"]["concurrentMessageId"]
