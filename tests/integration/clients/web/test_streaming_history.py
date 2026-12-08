"""在真实 Gateway 与独立 Chromium 上验收原生输出中的实时日志和历史。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import close_gateway_process, start_gateway_process


def test_streaming_history(
    request: pytest.FixtureRequest, integration_workspace_root_path: str,
) -> None:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    prepared = os.getenv("BOXTEAM_STREAMING_HISTORY_UI_ASSETS")
    assets = source_workbench_assets(request, prepared)
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "运行日志的真实浏览器验收需要 Chromium"
    logs = context.artifacts_dir / "gateway"
    logs.mkdir(parents=True, exist_ok=True)
    log_file = logs / "launcher-fixture.log"
    log_file.touch()
    gateway = start_gateway_process(
        workspace_root=Path(integration_workspace_root_path), default_backend_url=None,
        port=integration_ports_for_file(Path(request.node.path)).port(20),
        boxteam_home=context.boxteam_home_for_node(request.node.nodeid), artifacts_dir=logs,
        extra_env={"BOXTEAM_WEB_ASSETS": str(assets), "BOXTEAM_SERVICE_LOG_PATH": str(log_file),
                   "LITELLM_LOCAL_MODEL_COST_MAP": "true"},
    )
    supervisor = context.project_root / "app/runtime" / ("windows_job.py" if os.name == "nt" else "posix_job.py")
    command = [sys.executable, str(supervisor), "--memory-limit-kb", "4194304", "--timeout-seconds", "115",
               "--", "node", "tests/integration/clients/web/streaming_history.mjs"]
    try:
        with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temp:
            completed = subprocess.run(command, cwd=context.project_root, timeout=132, check=False,
                capture_output=True, text=True, env=os.environ | temp | {
                    "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                    "BOXTEAM_STREAMING_HISTORY_TEST": json.dumps({
                        "base": f"http://127.0.0.1:{gateway.port}", "logFile": str(log_file),
                        "artifacts": str(context.artifacts_dir),
                    }),
                })
        (context.artifacts_dir / "browser.stdout.raw").write_text(completed.stdout, encoding="utf-8")
        (context.artifacts_dir / "browser.stderr.raw").write_text(completed.stderr, encoding="utf-8")
        with (assets / "out/main.js").open("rb") as main:
            assets_sha = hashlib.file_digest(main, "sha256").hexdigest()
        (context.artifacts_dir / "browser-process.json").write_text(json.dumps({
            "command": command, "exit_code": completed.returncode, "assets": str(assets), "assets_sha256": assets_sha,
        }) + "\n", encoding="utf-8")
        receipt = context.artifacts_dir / "streaming-history.json"
        assert completed.returncode == 0, f"{completed.stdout}\n{completed.stderr}\n{receipt}"
        body = json.loads(receipt.read_text(encoding="utf-8"))
        assert body["phase"] == "complete" and body["clearAndReconnect"] and body["rotation"]
    finally:
        close_gateway_process(gateway)
