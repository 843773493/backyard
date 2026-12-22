from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - pytest 显式导入共享构建装具
)
from tests.support.ports import e2e_ports_for_file
from tests.support.processes.gateway import (
    close_gateway_process,
    reset_gateway_persistent_state,
    start_gateway_process,
)
from tests.support.workspaces import prepare_test_workspace


@pytest.fixture
def goal_sidebar_gateway(request: pytest.FixtureRequest):
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    artifacts = context.artifacts_dir / datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    artifacts.mkdir()
    prepared = os.getenv("BACKYARD_GOAL_SIDEBAR_WEB_ASSETS")
    assets = source_workbench_assets(request, prepared)
    reset_gateway_persistent_state(workspace_root=context.workspace_root)
    prepare_test_workspace(
        workspace_root=context.workspace_root,
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
        template_items=(".bkyd/workspace-identity.json",),
    )
    gateway = start_gateway_process(
        workspace_root=context.workspace_root,
        default_backend_url=None,
        port=e2e_ports_for_file(Path(request.node.path)).port(21),
        extra_env={"BACKYARD_WEB_ASSETS": str(assets)},
    )
    try:
        yield gateway, artifacts
    finally:
        close_gateway_process(gateway)


def test_goal_sidebar_through_real_workbench(goal_sidebar_gateway):
    gateway, artifacts = goal_sidebar_gateway
    environment = {
        **os.environ,
        "BACKYARD_E2E_BASE_URL": f"http://127.0.0.1:{gateway.port}",
        "BACKYARD_E2E_ARTIFACTS": str(artifacts),
    }
    result = subprocess.run(
        ["node", "tests/e2e/clients/web/goal_sidebar.mjs"],
        # 该用户流程包括真实工作台冷启动、重载和 46 秒空闲观察。
        env=environment, capture_output=True, text=True, timeout=120, check=False,
    )
    (artifacts / "browser.log").write_text(result.stdout + result.stderr)
    (artifacts / "browser-process.json").write_text(json.dumps({
        "command": ["node", "tests/e2e/clients/web/goal_sidebar.mjs"], "exit_code": result.returncode,
    }, indent=2) + "\n", encoding="utf-8")
    assert result.returncode == 0, result.stdout + result.stderr
