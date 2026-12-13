"""录制并逐帧验证真实 Workbench 的首条普通消息交接。"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_backend as chat_backend,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_backend_boxteam_home as chat_backend_boxteam_home,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_loop_web_assets as chat_loop_web_assets,  # noqa: PLC0414
)
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import close_gateway_process, start_gateway_process


async def test_first_message_stays_visible_across_acceptance(
    chat_backend, chat_backend_boxteam_home, chat_loop_web_assets, request,
):
    backend_url, workspace, replay = chat_backend
    test_file = Path(request.node.path)
    context = TestRunContext.from_test_file(test_file).prepare()
    ports = integration_ports_for_file(test_file)
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "需要真实 Chromium"
    gateway = start_gateway_process(
        workspace_root=workspace, default_backend_url=backend_url,
        port=ports.port(20), boxteam_home=chat_backend_boxteam_home,
        artifacts_dir=context.artifacts_dir / "gateway",
        extra_env={"BOXTEAM_WEB_ASSETS": str(chat_loop_web_assets)},
    )
    supervisor = context.project_root / "app/runtime" / ("windows_job.py" if sys.platform == "win32" else "posix_job.py")
    command = [sys.executable, str(supervisor), "--memory-limit-kb", "4194304", "--timeout-seconds", "150", "--",
               "node", "tests/integration/clients/web/optimistic_transcript.mjs"]
    try:
        with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
            completed = await asyncio.to_thread(
                subprocess.run, command, cwd=context.project_root, capture_output=True, text=True, timeout=165, check=False,
                env={**os.environ, **temporary, **replay.environment,
                     "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                     "BOXTEAM_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}",
                     "BOXTEAM_BROWSER_MODEL_ENDPOINT": f"http://127.0.0.1:{ports.port(10)}/v1/chat/completions",
                     "BOXTEAM_BROWSER_CDP_PORT": str(ports.port(22)),
                     "BOXTEAM_BROWSER_ARTIFACT_ROOT": str(context.artifacts_dir)},
            )
    finally:
        await asyncio.to_thread(close_gateway_process, gateway)
    (context.artifacts_dir / "browser.stdout.raw").write_text(completed.stdout, encoding="utf-8")
    (context.artifacts_dir / "browser.stderr.raw").write_text(completed.stderr, encoding="utf-8")
    (context.artifacts_dir / "browser-process.json").write_text(
        json.dumps({"command": command, "exit_code": completed.returncode}, indent=2), encoding="utf-8",
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
