"""真实 Workbench 插件详情通过共享实时入口观察当前服务实例。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.service_plugin_stream_probe import install_stream_plugin


def test_plugin_observation_shares_same_page_and_tracks_replacement(
    request: pytest.FixtureRequest, integration_workspace_root_path: str, web_workbench_assets: Path,
) -> None:
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "插件观察验收需要 Chromium"
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    port = integration_ports_for_file(context.test_file).port("plugin-observation-gateway")
    gateway = start_gateway_process(
        workspace_root=Path(integration_workspace_root_path), default_backend_url=None, port=port,
        boxteam_home=context.boxteam_home_for_node(request.node.nodeid), artifacts_dir=context.artifacts_dir,
        extra_env={"BOXTEAM_WEB_ASSETS": str(web_workbench_assets), "LITELLM_LOCAL_MODEL_COST_MAP": "true"},
    )
    base_url = f"http://127.0.0.1:{port}"
    result = context.artifacts_dir / "plugin-observation-browser.json"
    timeout = 240
    try:
        with httpx.Client(base_url=base_url, headers=LOCAL_TOKEN_HEADERS, trust_env=False, timeout=30) as client:
            slot = install_stream_plugin(client, context)
            assert slot.instance is not None
        supervisor = "windows_job.py" if sys.platform == "win32" else "posix_job.py"
        command = [
            sys.executable, str(context.project_root / "app/runtime" / supervisor),
            "--memory-limit-kb", "4194304", "--timeout-seconds", str(timeout), "--", "bun",
            str(context.test_file.with_name("plugin_realtime_observation.mjs")),
        ]
        inputs = {"baseUrl": base_url, "gatewayId": slot.gateway_id,
            "revision": slot.revision, "instanceId": slot.instance.instance_id, "result": str(result)}
        with chromium_temporary_environment(
            context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp",
        ) as temporary:
            completed = subprocess.run(command, cwd=context.project_root, text=True, capture_output=True,
                timeout=timeout + 10, check=False, env={**os.environ, **temporary,
                    "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                    "BOXTEAM_PLUGIN_OBSERVATION_INPUT": json.dumps(inputs),
                })
        (context.artifacts_dir / "browser-process.json").write_text(json.dumps({
            "command": command, "exit_code": completed.returncode, "stdout": completed.stdout,
            "stderr": completed.stderr, "assets": str(web_workbench_assets),
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        assert completed.returncode == 0, f"{completed.stdout}\n{completed.stderr}"
        assert json.loads(result.read_text(encoding="utf-8"))["phase"] == "complete"
    finally:
        close_gateway_process(gateway)
