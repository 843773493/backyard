from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest
from backyard_process_runtime import bounded_command_args

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 — 未提供预构建资产时复用正式构建。
)
from tests.support.e2e_control.harness import E2ETestControlHarness
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import close_gateway_process, start_gateway_process

BROWSER_MEMORY_LIMIT_KB = 4 * 1024 * 1024
BROWSER_TIMEOUT_SECONDS = 170


@pytest.fixture
def realtime_recovery_assets(request: pytest.FixtureRequest) -> Path:
    prepared = os.getenv("BACKYARD_SOURCE_WEB_ASSETS")
    assets = source_workbench_assets(request, prepared)
    main = assets / "out/main.js"
    assert (assets / "version.json").is_file() and main.is_file(), assets
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    with main.open("rb") as source:
        main_sha256 = hashlib.file_digest(source, "sha256").hexdigest()
    (context.artifacts_dir / "assets.json").write_text(
        json.dumps({
            "path": str(assets),
            "prepared": bool(prepared),
            "main_sha256": main_sha256,
        }, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return assets


@pytest.fixture
def realtime_recovery_gateway_port(request: pytest.FixtureRequest) -> Iterator[int]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    port = integration_ports_for_file(Path(request.node.path)).port("gateway")
    (context.artifacts_dir / "port-allocation.json").write_text(
        json.dumps({"gateway": port}) + "\n",
        encoding="utf-8",
    )
    yield port


@pytest.mark.asyncio
async def test_realtime_subscription_recovery_through_shared_websocket(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
    realtime_recovery_assets: Path,
    realtime_recovery_gateway_port: int,
) -> None:
    del integration_workspace_config_path  # fixture 在 Gateway 启动前安装隔离工作区配置。
    chromium = (
        os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
        or shutil.which("chromium")
        or shutil.which("chromium-browser")
        or shutil.which("google-chrome")
    )
    assert chromium, "实时订阅恢复验收需要真实 Chromium"

    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    result_path = context.artifacts_dir / "realtime-subscription-recovery.json"
    control = E2ETestControlHarness(context.artifacts_dir / "startup-control")
    control.start()
    request.addfinalizer(control.close)
    (Path(integration_workspace_root_path) / "startup-readiness.txt").write_text("STARTUP_FILE_READY\n", encoding="utf-8")
    (Path(integration_workspace_root_path) / "startup-write.txt").write_text("STARTUP_WRITE_ORIGINAL\n", encoding="utf-8")
    cdp_port = integration_ports_for_file(Path(request.node.path)).port("chromium-cdp")
    gateway = start_gateway_process(
        workspace_root=Path(integration_workspace_root_path),
        default_backend_url=None,
        port=realtime_recovery_gateway_port,
        backyard_home=context.backyard_home_for_node(request.node.nodeid),
        artifacts_dir=context.artifacts_dir / "gateway",
        asgi_app="tests.support.e2e_control.gateway_app:app",
        extra_env={
            **control.environment,
            "BACKYARD_E2E_WORKSPACE_STARTUP_PHASE": "1",
            "BACKYARD_WEB_ASSETS": str(realtime_recovery_assets),
            "LITELLM_LOCAL_MODEL_COST_MAP": "true",
        },
    )
    try:
        browser_command = ["bun", "tests/integration/clients/web/realtime_subscription_recovery.mjs"]
        supervised_command = [
            *bounded_command_args(context.project_root),
            "--memory-limit-kb",
            str(BROWSER_MEMORY_LIMIT_KB),
            "--timeout-seconds",
            str(BROWSER_TIMEOUT_SECONDS),
            "--",
            *browser_command,
        ]
        fixture = {
            "baseUrl": f"http://127.0.0.1:{gateway.port}",
            "resultPath": str(result_path),
            "artifacts": str(context.artifacts_dir),
            "chromium": chromium,
            "cdpPort": cdp_port,
        }
        with chromium_temporary_environment(
            context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp",
        ) as temporary:
            completed = await asyncio.to_thread(
                subprocess.run,
                supervised_command,
                cwd=context.project_root,
                env={
                    **os.environ,
                    **temporary,
                    **control.environment,
                    "BACKYARD_REALTIME_RECOVERY_INPUT": json.dumps(fixture, ensure_ascii=False),
                    "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                },
                capture_output=True,
                text=True,
                timeout=BROWSER_TIMEOUT_SECONDS + 15,
                check=False,
            )
        (context.artifacts_dir / "browser.stdout.raw").write_text(completed.stdout, encoding="utf-8")
        (context.artifacts_dir / "browser.stderr.raw").write_text(completed.stderr, encoding="utf-8")
        (context.artifacts_dir / "browser-process.json").write_text(
            json.dumps({
                "command": browser_command,
                "supervised_command": supervised_command,
                "cwd": str(context.project_root),
                "exit_code": completed.returncode,
                "timeout_seconds": BROWSER_TIMEOUT_SECONDS,
                "memory_limit_kb": BROWSER_MEMORY_LIMIT_KB,
                "assets": str(realtime_recovery_assets),
            }, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    finally:
        close_gateway_process(gateway)

    details = result_path.read_text(encoding="utf-8") if result_path.is_file() else "浏览器结果未生成"
    assert completed.returncode == 0, f"{completed.stdout}\n{completed.stderr}\n{details}"

    receipt = json.loads(details)
    assert receipt["status"] == "passed"
    assert receipt["phase"] == "complete"
    assert receipt["pageErrors"] == []
    assert receipt["physicalConnections"] == {"A": 1, "B": 1}
    assert receipt["logicalAttemptAccounting"] == {
        "cancellation": 1,
        "permanentError": 1,
        "exhaustion": 7,
    }
    assert receipt["permanent"]["requestId"] == "req_realtime_recovery_permanent"
    assert receipt["recovery"]["cursor"] >= 0
    assert receipt["recovery"]["recoveredMs"] <= 2_000
    assert receipt["activity"]["visibleMs"] <= 2_000
    assert receipt["workspaceDirectory"]["clients"] == ["A", "B"]
    assert receipt["workspaceDirectory"]["directoryReads"] == []
    assert receipt["requestAccounting"]["idle"] == []
    assert receipt["idle"]["businessHttpRequests"] == []
    assert receipt["idle"]["logicalSubscriptions"] == []

    gateway_log = (context.artifacts_dir / "gateway/gateway.stderr.log").read_text(encoding="utf-8")
    backend_health_probes = Counter(re.findall(
        r"HTTP Request: GET http://127\.0\.0\.1:(\d+)/api/v1/health \"HTTP/1\.1 200 OK\"",
        gateway_log,
    ))
    source_observation = {
        "browser_contexts": 2,
        "backend_health_probes": backend_health_probes,
        "physical_realtime_connections": receipt["physicalConnections"],
    }
    (context.artifacts_dir / "source-observation.json").write_text(
        json.dumps(source_observation, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    # 本场景显式替换 Backend，两个代次各做一次健康证明。两个客户端不增发探测。
    assert sorted(backend_health_probes.values()) == [1, 1], source_observation
    assert receipt["workspaceStartup"]["reconnected"]["socketIndex"] == 1
