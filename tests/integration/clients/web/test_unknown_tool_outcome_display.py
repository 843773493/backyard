from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from collections.abc import AsyncIterator, Generator
from pathlib import Path

import httpx
import pytest

from app.core.workspace_identity import read_workspace_id
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - 正式 Workbench 产物
)
from tests.support.model_stream.config import ModelStreamReplay, model_stream_replay
from tests.support.paths import chromium_temporary_environment, output_root_for_test
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    reset_gateway_persistent_state,
    start_gateway_process,
)
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
)
from tests.support.rollout.web_boundary_seeding import prepare_boundary_test_workspace

UNKNOWN_TOOL_SESSION_ID = "ses_019bc1148cec71b78b1aaa3b19b60363"
UNKNOWN_TOOL_TURN_ID = "boundary-turn-0003"


@pytest.fixture(scope="module")
def integration_workspace_root_path(request: pytest.FixtureRequest) -> str:
    project_root = Path.cwd().resolve()
    output_root = output_root_for_test(
        Path(request.node.fspath),
        test_layer="integration",
        project_root=project_root,
    )
    reset_gateway_persistent_state(workspace_root=output_root / "workspace")
    workspace_root = prepare_boundary_test_workspace(
        workspace_root=output_root / "workspace",
        template_root=project_root / "tests" / "fixtures" / "workspaces" / "custom_tool_test_workspace",
        session_ids=(UNKNOWN_TOOL_SESSION_ID,),
    )
    return str(workspace_root)


@pytest.fixture(scope="module")
def browser_backend(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
) -> Generator[tuple[str, Path, ModelStreamReplay], None, None]:
    port_block = integration_ports_for_file(Path(request.node.fspath))
    workspace_root = Path(integration_workspace_root_path).resolve()
    assert Path(integration_workspace_config_path).is_file()
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    with model_stream_replay(
        context.run_root / "artifacts", runtime_root=context.runtime_root_for_node(request.node.nodeid),
        business_assertion="read-only-unknown-tool-outcome-display",
    ) as replay:
        backend = start_backend_process(
            workspace_root=str(workspace_root),
            port=port_block.port(0),
            log_name="unknown-tool-outcome-browser-backend",
            asgi_app="tests.support.e2e_control.backend_app:app",
            env_overrides={
                **replay.environment,
                "BACKYARD_GATEWAY_URL": f"http://127.0.0.1:{port_block.port(20)}",
            },
        )
        try:
            yield f"http://127.0.0.1:{backend.port}", workspace_root, replay
        finally:
            close_backend_process(backend)
        assert list(replay.artifacts.glob("*.json")) == [], "只读历史展示不得调用模型"
        assert not any(event["phase"] == "agent.graph.compiled" for event in replay.control.events), "只读历史展示不得物化 graph"


@pytest.fixture
async def browser_backend_client(
    browser_backend: tuple[str, Path, ModelStreamReplay],
) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=browser_backend[0],
        headers={
            "X-Local-Token": "local-dev-token",
            "X-Backyard-Workspace-Id": read_workspace_id(browser_backend[1]),
        },
        timeout=60,
    ) as client:
        yield client


@pytest.mark.asyncio
async def test_unknown_tool_outcome_is_explicit_in_real_web_chain(
    request: pytest.FixtureRequest,
    browser_backend: tuple[str, Path, ModelStreamReplay],
    browser_backend_client: httpx.AsyncClient,
    web_workbench_assets: Path,
) -> None:
    project_root = Path.cwd().resolve()
    chromium_path = (
        os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
        or shutil.which("chromium")
        or shutil.which("chromium-browser")
        or shutil.which("google-chrome")
    )
    if chromium_path is None:
        pytest.fail("未知工具结果浏览器集成需要 Chromium")

    history_response = await browser_backend_client.post(
        f"/api/v1/sessions/{UNKNOWN_TOOL_SESSION_ID}/history",
        json={
            "turn_ids": [UNKNOWN_TOOL_TURN_ID],
            "include": ["user", "text", "reasoning_detail", "tool_summary", "final_response"],
        },
    )
    assert history_response.status_code == 200, history_response.text
    history_item = history_response.json()["data"]["items"][0]
    assert history_item["status"] == "failed"
    unknown_tool = next(
        part
        for part in history_item["response_items"]
        if part.get("kind") == "tool_call"
    )
    assert unknown_tool["tool_name"] == "large_test_output"
    assert unknown_tool["outcome_unknown"] is True

    port_block = integration_ports_for_file(Path(request.node.fspath))
    gateway = start_gateway_process(
        workspace_root=Path(browser_backend[1]),
        default_backend_url=browser_backend[0],
        port=port_block.port(20),
        extra_env={
            "BACKYARD_WEB_ASSETS": str(web_workbench_assets),
        },
    )
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    artifacts = context.artifacts_dir
    result_path = artifacts / "unknown-tool-outcome-display-result.json"
    screenshot_path = artifacts / "unknown-tool-outcome-display-failure.png"
    result_path.unlink(missing_ok=True)
    screenshot_path.unlink(missing_ok=True)
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=60,
        ) as client:
            workspaces = await client.get("/api/gateway/workspaces")
            assert workspaces.status_code == 200, workspaces.text
            owner = workspaces.json()["data"]["active_workspace"]
            assert owner["workspace_id"] == read_workspace_id(browser_backend[1])
            health = await client.get("/api/gateway/health")
            assert health.status_code == 200, health.text
            assert owner["gateway_id"] == health.json()["data"]["gateway_id"]

        environment = os.environ.copy()
        environment.update(
            {
                "BACKYARD_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}",
                "BACKYARD_BROWSER_WORKSPACE_ID": owner["workspace_id"],
                "BACKYARD_BROWSER_GATEWAY_ID": owner["gateway_id"],
                "BACKYARD_BROWSER_SESSION_ID": UNKNOWN_TOOL_SESSION_ID,
                "BACKYARD_BROWSER_TURN_ID": UNKNOWN_TOOL_TURN_ID,
                "BACKYARD_BROWSER_RESULT_PATH": str(result_path),
                "BACKYARD_BROWSER_SCREENSHOT_PATH": str(screenshot_path),
                "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium_path,
            }
        )
        with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary_environment:
            environment.update(temporary_environment)
            browser_result = await asyncio.to_thread(
                subprocess.run,
                [
                    "node",
                    "tests/integration/clients/web/unknown_tool_outcome_display.mjs",
                ],
                cwd=project_root,
                env=environment,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        (artifacts / "browser.log").write_text(browser_result.stdout + browser_result.stderr)
        (artifacts / "browser-process.json").write_text(json.dumps({"exit_code": browser_result.returncode}) + "\n")
        assert browser_result.returncode == 0, (
            "未知工具结果浏览器集成失败:\n"
            f"stdout:\n{browser_result.stdout}\n"
            f"stderr:\n{browser_result.stderr}\n"
            f"结果: {result_path}\n截图: {screenshot_path}"
        )
        result = json.loads(result_path.read_text(encoding="utf-8"))
        assert result["apiFailed"] is True
        assert result["apiUnknownTool"] is True
        assert result["turnFailureVisible"] is True
        assert result["processHiddenWhenCollapsed"] is True
        assert result["processVisibleWhenExpanded"] is True
        assert result["expandedToolStatusVisible"] is True
        assert result["expandedUnknownDetailVisible"] is True
        assert result["noPageErrors"] is True
    finally:
        close_gateway_process(gateway)
