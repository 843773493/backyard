from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from app.core.workspace_identity import read_workspace_id
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - pytest 显式导入共享构建装具
)
from tests.support.paths import output_root_for_test
from tests.support.ports import e2e_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    reset_gateway_persistent_state,
    start_gateway_process,
)
from tests.support.workspaces import prepare_test_workspace


@pytest.fixture(scope="module")
def e2e_workspace_root_path(request: pytest.FixtureRequest) -> str:
    """只复制稳定工作区身份，诊断面板不读取示例项目文件或 Skill。"""
    project_root = Path.cwd().resolve()
    output_root = output_root_for_test(
        Path(request.node.fspath),
        test_layer="e2e",
        project_root=project_root,
    )
    workspace_root = output_root / "workspace"
    reset_gateway_persistent_state(workspace_root=workspace_root)
    workspace = prepare_test_workspace(
        workspace_root=workspace_root,
        template_root=project_root
        / "tests"
        / "fixtures"
        / "workspaces"
        / "default_test_workspace",
        template_items=(".bkyd/workspace-identity.json",),
    )
    return str(workspace)


@pytest.mark.asyncio
async def test_copy_session_information_uses_bounded_protocol_projection(
    request: pytest.FixtureRequest,
    e2e_workspace_root_path: str,
    web_workbench_assets: Path,
) -> None:
    project_root = Path.cwd().resolve()
    workspace_root = Path(e2e_workspace_root_path).resolve()
    artifacts = TestRunContext.from_test_file(Path(request.node.path)).prepare().artifacts_dir
    result_path = artifacts / "session-information-result.json"
    screenshot_path = artifacts / "session-information-failure.png"
    result_path.unlink(missing_ok=True)
    screenshot_path.unlink(missing_ok=True)

    chromium_path = (
        os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
        or shutil.which("chromium")
        or shutil.which("chromium-browser")
        or shutil.which("google-chrome")
    )
    if chromium_path is None:
        pytest.fail("会话信息 Web E2E 需要 Chromium")

    port = e2e_ports_for_file(Path(request.node.fspath)).port(21)
    gateway = start_gateway_process(
        workspace_root=workspace_root,
        default_backend_url=None,
        port=port,
        extra_env={
            "BACKYARD_WEB_ASSETS": str(web_workbench_assets)
        },
    )
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=30,
        ) as client:
            health_response = await client.get("/api/gateway/health")
            assert health_response.status_code == 200, health_response.text
            owner = {
                "gateway_id": health_response.json()["data"]["gateway_id"],
                "workspace_id": read_workspace_id(workspace_root),
            }
            workspaces_response = await client.get("/api/gateway/workspaces")
            assert workspaces_response.status_code == 200, workspaces_response.text
            workspaces = workspaces_response.json()["data"]
            assert workspaces["active_workspace"] == owner
            targets = [item for item in workspaces["items"] if all(item[key] == value for key, value in owner.items())]
            assert len(targets) == 1 and targets[0]["connection_kind"] == "local"
            client.headers.update({
                "X-Backyard-Target-Gateway-Id": owner["gateway_id"],
                "X-Backyard-Workspace-Id": owner["workspace_id"],
            })
            create_response = await client.post(
                "/api/v1/sessions",
                json={"title": "超长诊断标题" * 300},
            )
            assert create_response.status_code == 200, create_response.text
            session_id = create_response.json()["data"]["session_id"]

        environment = os.environ.copy()
        environment.update(
            {
                "BACKYARD_E2E_BASE_URL": f"http://127.0.0.1:{port}",
                "BACKYARD_E2E_FIXTURE": json.dumps(
                    {"sessionId": session_id, "workspacePath": str(workspace_root), "owner": owner},
                    ensure_ascii=False,
                ),
                "BACKYARD_E2E_RESULT_PATH": str(result_path),
                "BACKYARD_E2E_SCREENSHOT_PATH": str(screenshot_path),
                "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium_path,
            }
        )
        result = await asyncio.to_thread(
            subprocess.run,
            ["node", "tests/e2e/clients/web/session_information.mjs"],
            cwd=project_root,
            env=environment,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        (artifacts / "browser.log").write_text(result.stdout + result.stderr, encoding="utf-8")
        (artifacts / "browser-process.json").write_text(json.dumps({
            "command": ["node", "tests/e2e/clients/web/session_information.mjs"], "exit_code": result.returncode,
        }, indent=2) + "\n", encoding="utf-8")
        assert result.returncode == 0, (
            f"浏览器会话信息 E2E 失败:\nstdout:\n{result.stdout}\n"
            f"stderr:\n{result.stderr}\n截图: {screenshot_path}"
        )
        browser_result = json.loads(result_path.read_text(encoding="utf-8"))
        assert browser_result["kind"] == "session_diagnostic_snapshot"
        assert browser_result["schemaVersion"] == 2
        assert browser_result["noPhysicalLocator"] is True
        assert browser_result["apiOwner"] == browser_result["clipboardOwner"] == owner
        assert browser_result["titleTruncated"] is True
        assert browser_result["titleLength"] == 512
        assert browser_result["activeResourceCount"] <= 32
        assert browser_result["recentClosedResourceCount"] <= 16
        assert browser_result["recentErrorCount"] <= 5
        assert browser_result["apiPayloadBytes"] < 50_000
        assert browser_result["clipboardBytes"] < 50_000
    finally:
        close_gateway_process(gateway)
