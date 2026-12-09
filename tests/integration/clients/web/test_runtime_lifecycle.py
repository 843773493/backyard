"""两个独立 Workbench 上下文共享真实 Browser owner 策略，不共享页面状态。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import source_workbench_assets
from tests.support.developer_tools import (
    prepare_developer_tools_configuration,
    seed_developer_tools_package,
    wait_for_workspace_plugin_handoff,
)
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_test_workspace,
)


@pytest.fixture
async def lifecycle_gateway(
    request: pytest.FixtureRequest, prepared_developer_tools_package: Path,
) -> AsyncIterator[tuple[httpx.AsyncClient, TestRunContext]]:
    assets = source_workbench_assets(request, os.getenv("BOXTEAM_SOURCE_WEB_ASSETS"))
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    port = integration_ports_for_file(Path(request.node.path)).port(20)
    base = f"http://127.0.0.1:{port}"
    workspace = prepare_test_workspace(
        workspace_root=context.workspace_root,
        template_root=context.project_root / "tests/fixtures/workspaces/default_test_workspace",
        template_items=(),
    )
    install_test_workspace_config(
        workspace_root=workspace, config_path=context.project_root / "configs/tests/workspace/default.jsonc",
        schema_path=context.project_root / "configs/workspace_schema.jsonc",
    )
    prepare_developer_tools_configuration(workspace, base, package_version=prepared_developer_tools_package.name,
                                          plugin_ids=frozenset({"browser"}))
    home = context.boxteam_home_for_node(request.node.nodeid)
    seed_developer_tools_package(prepared_developer_tools_package, home)
    gateway = await asyncio.to_thread(
        start_gateway_process, workspace_root=workspace, default_backend_url=None, port=port,
        boxteam_home=home, artifacts_dir=context.artifacts_dir / "gateway",
        extra_env={"BOXTEAM_WEB_ASSETS": str(assets)},
    )
    try:
        async with httpx.AsyncClient(base_url=base, headers=LOCAL_TOKEN_HEADERS, timeout=30) as client:
            yield client, context
    finally:
        await asyncio.to_thread(close_gateway_process, gateway)


async def test_browser_policy_sync_and_disconnected_runtime(
    request: pytest.FixtureRequest,
    lifecycle_gateway: tuple[httpx.AsyncClient, TestRunContext],
) -> None:
    client, context = lifecycle_gateway
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "浏览器生命周期验收需要 Chromium"
    gateway = str(client.base_url).rstrip("/")
    owner_id = (await client.get("/api/gateway/health")).raise_for_status().json()["data"]["gateway_id"]
    # 装具已登记默认工作区；健康接口就绪时其受管 Backend 可能仍在启动。
    async with asyncio.timeout(45):
        while True:
            response = await client.get("/api/v1/workspace")
            if response.status_code not in {502, 503}:
                assert response.status_code == 200, response.text
                target = response.json()["data"]["workspace_id"]
                break
            await asyncio.sleep(0.25)
    await wait_for_workspace_plugin_handoff(client, gateway_id=owner_id, workspace_id=target)
    result = context.artifacts_dir / "runtime-lifecycle.json"
    supervisor = context.project_root / "app/runtime" / ("windows_job.py" if sys.platform == "win32" else "posix_job.py")
    command = [sys.executable, str(supervisor), "--memory-limit-kb", "4194304", "--timeout-seconds", "150", "--",
               "node", "tests/integration/clients/web/runtime_lifecycle.mjs"]
    with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
        completed = await asyncio.to_thread(subprocess.run, command, cwd=context.project_root,
            env={**os.environ, **temporary, "BOXTEAM_BROWSER_BASE_URL": gateway,
                 "BOXTEAM_BROWSER_RESULT_PATH": str(result), "BOXTEAM_BROWSER_GATEWAY_ID": owner_id,
                 "BOXTEAM_BROWSER_WORKSPACE_ID": target, "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium},
            capture_output=True, text=True, timeout=165, check=False)
    (context.artifacts_dir / "browser.stdout.raw").write_text(completed.stdout, encoding="utf-8")
    (context.artifacts_dir / "browser.stderr.raw").write_text(completed.stderr, encoding="utf-8")
    (context.artifacts_dir / "browser-process.json").write_text(json.dumps({
        "command": command, "exit_code": completed.returncode,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    assert completed.returncode == 0, completed.stdout + completed.stderr
    evidence = json.loads(result.read_text())
    assert evidence["phase"] == "complete", evidence
    assert evidence["pageErrors"] == []
    assert evidence["policy"]["p95"] <= 500 and evidence["policy"]["max"] <= 1500
    assert evidence["reopenMs"] <= 2000
