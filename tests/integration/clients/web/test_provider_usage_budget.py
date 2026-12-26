"""真实年度编辑器从切换日期到完整、可操作结果的耗时。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from app.gateway.credentials import load_or_create_gateway_id
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.integration.clients.web.test_model_connection_probe import (
    probe_web_assets as probe_web_assets,  # noqa: PLC0414
)
from tests.integration.gateway.test_provider_usage import _seed_annual
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import close_gateway_process, start_gateway_process


def test_provider_usage_interactive_budget(request: pytest.FixtureRequest, probe_web_assets: Path) -> None:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    home = context.backyard_home_for_node(request.node.nodeid)
    gateway_id = load_or_create_gateway_id(home / "state/gateway/identity.json")
    _, rows = _seed_annual(home / "state/provider-usage.sqlite", gateway_id)
    port = integration_ports_for_file(Path(request.node.path)).port(20)
    executable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert executable
    gateway = start_gateway_process(
        workspace_root=context.workspace_root, default_backend_url=None, port=port, backyard_home=home,
        artifacts_dir=context.artifacts_dir / "gateway", bootstrap_workspace=False,
        extra_env={"BACKYARD_WEB_ASSETS": str(probe_web_assets)},
    )
    try:
        command = ["bun", "tests/integration/clients/web/provider_usage_budget.mjs"]
        with chromium_temporary_environment(context.runtime_root_for_node("browser") / "chromium-tmp") as temporary:
            result = subprocess.run(
                command, cwd=Path.cwd(), capture_output=True, text=True, check=False, timeout=200,
                env=os.environ | temporary | {"PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": executable,
                    "BACKYARD_BROWSER_FIXTURE": json.dumps({
                        "base": f"http://127.0.0.1:{port}", "artifacts": str(context.artifacts_dir),
                        "rows": rows, "gateway": gateway_id,
                    })},
            )
        (context.artifacts_dir / "browser.stderr.raw").write_text(result.stderr, encoding="utf-8")
        (context.artifacts_dir / "browser-process.json").write_text(json.dumps({
            "command": command, "exit_code": result.returncode,
        }), encoding="utf-8")
        assert result.returncode == 0, f"{result.stderr}\n{context.artifacts_dir}"
    finally:
        close_gateway_process(gateway)
