"""在真实 Workbench、Gateway 和工作区上验证 Thread 内正文查找。"""

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.harness.python.run_context import TestRunContext
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_backend as chat_backend,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_backend_backyard_home as chat_backend_backyard_home,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_loop_web_assets as chat_loop_web_assets,  # noqa: PLC0414
)
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import close_gateway_process, start_gateway_process


async def test_thread_find_uses_exact_history_and_message_filters(
    request: pytest.FixtureRequest, chat_backend: tuple[str, Path, ModelStreamReplay],
    chat_backend_backyard_home: Path, chat_loop_web_assets: Path,
) -> None:
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "Thread 查找验收需要 Chromium"
    backend_url, workspace, replay = chat_backend
    test_file = Path(request.node.path)
    context = TestRunContext.from_test_file(test_file).prepare()
    ports = integration_ports_for_file(test_file)
    gateway = start_gateway_process(
        workspace_root=workspace, default_backend_url=backend_url, backyard_home=chat_backend_backyard_home,
        port=ports.port(20), artifacts_dir=context.artifacts_dir / "gateway",
        extra_env={"BACKYARD_WEB_ASSETS": str(chat_loop_web_assets)},
    )
    try:
        with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
            completed = await asyncio.to_thread(
                subprocess.run, ["bun", "tests/integration/clients/web/thread_find.mjs"], cwd=context.project_root,
                env={**os.environ, **temporary, **replay.environment,
                     "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                     "BACKYARD_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}",
                     "BACKYARD_BROWSER_MODEL_ENDPOINT": f"http://127.0.0.1:{ports.port(10)}/v1/chat/completions",
                     "BACKYARD_BROWSER_ARTIFACT_ROOT": str(context.artifacts_dir)},
                capture_output=True, text=True, timeout=180, check=False,
            )
        (context.artifacts_dir / "browser.stdout.raw").write_text(completed.stdout, encoding="utf-8")
        (context.artifacts_dir / "browser.stderr.raw").write_text(completed.stderr, encoding="utf-8")
        assert completed.returncode == 0, f"{completed.stderr[:4000]}\n{context.artifacts_dir}"
    finally:
        close_gateway_process(gateway)
