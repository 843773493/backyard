"""普通交互的总延迟门；进程 timeout 只防挂死，不能当作性能预算。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from backyard_process_runtime import bounded_command_args

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import source_workbench_assets
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import e2e_ports_for_file
from tests.support.processes.gateway import close_gateway_process, start_gateway_process
from tests.support.workspaces import prepare_test_workspace


@pytest.fixture
def latency_assets(request: pytest.FixtureRequest) -> Path:
    prepared = os.getenv('BACKYARD_LOCALIZATION_WEB_ASSETS')
    assets = source_workbench_assets(request, prepared)
    assert (assets / 'out/main.js').is_file() and (assets / 'version.json').is_file(), assets
    return assets


@pytest.fixture(scope='module', params=['zh-cn', 'en'])
def display_locale(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture(scope="module")
def e2e_workspace_root_path(request: pytest.FixtureRequest, display_locale: str) -> str:
    scope = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    workspace = prepare_test_workspace(
        workspace_root=scope.output_root / 'workspace' / display_locale,
        template_root=scope.project_root / "tests/fixtures/workspaces/default_test_workspace",
        template_items=(".bkyd/workspace-identity.json",),
    )
    for index in range(128):
        (workspace / f"latency-{index:03d}.txt").write_text(
            f"LATENCY FILE {index:03d}\n" + ("x" * 120 + "\n") * 1084, encoding="utf-8",
        )
    return str(workspace)


@pytest.fixture
def latency_gateway_port(request: pytest.FixtureRequest) -> Iterator[int]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    port = e2e_ports_for_file(Path(request.node.path)).port(20)
    (context.artifacts_dir / "port-allocation.json").write_text(
        json.dumps({"gateway": port}) + "\n", encoding="utf-8",
    )
    yield port


async def test_navigation_session_and_file_have_total_latency_budgets(
    request: pytest.FixtureRequest,
    e2e_workspace_root_path: str,
    e2e_workspace_config_path: str,
    latency_gateway_port: int,
    latency_assets: Path,
    display_locale: str,
) -> None:
    """无模型、无响应替身；真实正文可用才停表，不测占位加载框。"""
    assert Path(e2e_workspace_config_path).is_file()
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "交互延迟 E2E 需要真实 Chromium"
    scope = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    result_path = scope.artifacts_dir / "latency.json"
    # 证据记录放在测量前，不能让源码指纹计算混入普通交互热路径。
    source_files = [
        str(Path(request.node.path).relative_to(scope.project_root)),
        "tests/e2e/clients/web/interactive_latency.mjs",
        "src/clients/workbench/src/sessions/navigation/navigationView.tsx",
        "src/clients/workbench/src/sessions/threadEditorView.tsx",
        "src/clients/workbench/src/workspace/agentApi.ts",
        "src/clients/workbench/src/workspace/workspaceFiles.ts",
    ]
    head = await asyncio.to_thread(subprocess.check_output, ["git", "rev-parse", "HEAD"], cwd=scope.project_root, text=True)
    (scope.artifacts_dir / "source.json").write_text(json.dumps({
        "head": head.strip(),
        "sha256": {path: hashlib.sha256((scope.project_root / path).read_bytes()).hexdigest() for path in source_files},
        'assets': str(latency_assets),
        'version': json.loads((latency_assets / 'version.json').read_text(encoding='utf-8')),
        'main_sha256': hashlib.sha256((latency_assets / 'out/main.js').read_bytes()).hexdigest(),
    }, indent=2) + "\n", encoding="utf-8")
    gateway = await asyncio.to_thread(
        start_gateway_process,
        workspace_root=Path(e2e_workspace_root_path), default_backend_url=None,
        port=latency_gateway_port,
        backyard_home=scope.backyard_home_for_node(request.node.nodeid),
        artifacts_dir=scope.artifacts_dir / "gateway",
        extra_env={"BACKYARD_WEB_ASSETS": str(latency_assets)},
    )
    command = [*bounded_command_args(scope.project_root),
        '--memory-limit-kb', '4194304', '--timeout-seconds', '120', '--',
        "node", "tests/e2e/clients/web/interactive_latency.mjs"]
    try:
        with chromium_temporary_environment(scope.runtime_root_for_node(request.node.nodeid) / "chromium") as temporary:
            process = await asyncio.to_thread(
                subprocess.run, command, cwd=scope.project_root,
                env={**os.environ, **temporary,
                     'BACKYARD_TEST_DISPLAY_LOCALE': display_locale,
                     "BACKYARD_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}",
                     "BACKYARD_BROWSER_RESULT_PATH": str(result_path),
                     "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium},
                capture_output=True, text=True, timeout=135, check=False,
            )
        (scope.artifacts_dir / "browser.stdout.raw").write_text(process.stdout, encoding="utf-8")
        (scope.artifacts_dir / "browser.stderr.raw").write_text(process.stderr, encoding="utf-8")
        (scope.artifacts_dir / "browser-process.json").write_text(json.dumps({
            "command": command, "exit_code": process.returncode,
        }) + "\n", encoding="utf-8")
        assert process.returncode == 0, f"{process.stdout}\n{process.stderr}\n原样本: {result_path}"
        result = json.loads(result_path.read_text(encoding="utf-8"))
        assert result["phase"] == "passed"
        assert result["pageErrors"] == []
        assert result["forbiddenExecutions"] == []
        assert len(result["navigationMs"]) == 20
        assert len(result["sessionOpenMs"]) == 6
        assert len(result["fileOpenMs"]) == 6
        assert result['locale'] == display_locale and result['externalTranslationRequests'] == []
    finally:
        await asyncio.to_thread(close_gateway_process, gateway)
