"""真实文件树、公开引用、联邦候选及原热退出恢复共用规范文件身份。"""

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
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import close_gateway_process, start_gateway_process
from tests.support.workbench.file_identity import assert_canonical_result
from tests.support.workbench.file_identity import (
    canonical_workspaces as canonical_workspaces,  # noqa: PLC0414
)
from tests.support.workbench.file_identity import (
    file_search_web_assets as file_search_web_assets,  # noqa: PLC0414
)


async def test_file_identity_and_dirty_backup_recovery_through_real_gateway(
    request: pytest.FixtureRequest, canonical_workspaces: tuple[TestRunContext, list[Path]],
    search_gateway_port: int, file_search_web_assets: Path,
) -> None:
    context, workspaces = canonical_workspaces
    result_path = context.artifacts_dir / "file-canonical.json"
    gateway = await asyncio.to_thread(start_gateway_process,
        workspace_root=workspaces[0], default_backend_url=None, port=search_gateway_port,
        backyard_home=context.backyard_home_for_node(request.node.nodeid), artifacts_dir=context.artifacts_dir / "gateway",
        extra_env={"BACKYARD_WEB_ASSETS": str(file_search_web_assets), "LITELLM_LOCAL_MODEL_COST_MAP": "true"})
    # Playwright 使用 Node 执行，正式构建仍由 Bun 执行。
    command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "180", "--",
               "node", "tests/integration/clients/web/quick_access/file_canonical.mjs"]
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    browser_environment = {"PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium} if chromium else {}
    try:
        with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
            completed = await asyncio.to_thread(subprocess.run, command, cwd=context.project_root,
                env={**os.environ, **temporary, **browser_environment,
                     "BACKYARD_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}",
                     "BACKYARD_BROWSER_RESULT_PATH": str(result_path),
                     "BACKYARD_BROWSER_CDP_PORT": str(integration_ports_for_file(context.test_file).port("drop-cdp")),
                     "BACKYARD_BROWSER_SCREENSHOT_PATH": str(context.artifacts_dir / "file-canonical-failure.png"),
                     "BACKYARD_CANONICAL_WORKSPACE": str(workspaces[0]), "BACKYARD_CANONICAL_OTHER": str(workspaces[1])},
                capture_output=True, timeout=195, check=False)
        (context.artifacts_dir / "browser.stdout.raw").write_bytes(completed.stdout)
        (context.artifacts_dir / "browser.stderr.raw").write_bytes(completed.stderr)
        (context.artifacts_dir / "browser-process.json").write_text(json.dumps({
            "command": command, "exit_code": completed.returncode,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        assert completed.returncode == 0, (
            f"{completed.stdout.decode('utf-8', errors='backslashreplace')}\n"
            f"{completed.stderr.decode('utf-8', errors='backslashreplace')}\n{result_path}"
        )
        assert_canonical_result(result_path, workspaces)
    finally:
        await asyncio.to_thread(close_gateway_process, gateway)
