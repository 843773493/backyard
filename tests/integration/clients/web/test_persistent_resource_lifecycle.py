"""真实资源卸载、重启与删除链路；模型调用使用显式精确回放。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from contextlib import ExitStack
from pathlib import Path

import commentjson
import httpx
import pytest
from backyard_process_runtime import bounded_command_args

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import source_workbench_assets
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - 正式 Workbench 构建装具
)
from tests.support.developer_tools import (
    enable_developer_tools_plugins,
    seed_developer_tools_package,
)
from tests.support.model_stream.config import model_stream_replay
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "phases",
    [("before-unload", "after-unload"), ("workspace-browser",), ("management-open",), ("shell-retention",), ("terminal-drag",), ("persistent-profile",), ("browser-handoff",), ("resource-menus",), ("clipboard-handoff",)],
    ids=["unload-restart", "workspace-browser", "management-open", "shell-retention", "terminal-drag", "persistent-profile", "browser-handoff", "resource-menus", "clipboard-handoff"],
)
async def test_persistent_resources_through_real_workbench(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    prepared_developer_tools_package: Path,
    phases: tuple[str, ...],
) -> None:
    scope = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    project = scope.project_root
    artifacts = scope.artifacts_dir
    runtime = scope.runtime_root_for_node(request.node.nodeid)
    # 每个 Home 单独持有浏览器检查点密钥，测试节点不能跨 Home 复用工作区。
    workspace = runtime / "workspace"
    shutil.copytree(integration_workspace_root_path, workspace)
    prepared_assets = os.getenv("BACKYARD_RESOURCE_WEB_ASSETS")
    assets = source_workbench_assets(request, prepared_assets)
    assert (assets / "out/main.js").is_file() and (assets / "version.json").is_file(), assets
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    if chromium is None:
        pytest.fail("持久资源 Web Integration 需要真实 Chromium")
    ports = integration_ports_for_file(Path(request.node.path))
    workspace_config_path = workspace / ".bkyd" / "workspace.jsonc"
    workspace_config = commentjson.loads(workspace_config_path.read_text(encoding="utf-8"))
    workspace_config["settings"]["workspace"].setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})[
        "url"
    ] = f"http://127.0.0.1:{ports.port(21)}"
    workspace_config_path.write_text(
        json.dumps(workspace_config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    with ExitStack() as lifetime:
        temporary_environment = lifetime.enter_context(chromium_temporary_environment(runtime / "chromium-tmp"))
        replay = lifetime.enter_context(model_stream_replay(
            artifacts, runtime_root=runtime, business_assertion="persistent-resource-lifecycle",
        ))
        gateway_home = scope.backyard_home_for_node(request.node.nodeid)
        seed_developer_tools_package(prepared_developer_tools_package, gateway_home)
        gateway = start_gateway_process(
            workspace_root=workspace, default_backend_url=None, port=ports.port(21),
            backyard_home=gateway_home, artifacts_dir=artifacts / "gateway",
            extra_env=temporary_environment | replay.environment | {
                "TEST_REPLAY_API_KEY": "model-stream-replay-test-key",
                "BACKYARD_WEB_ASSETS": str(assets),
                "BACKYARD_DEFAULT_BACKEND_PORT": str(ports.port(10)),
            },
            asgi_app="tests.support.e2e_control.gateway_app:app",
        )
        lifetime.callback(close_gateway_process, gateway)
        base_url = f"http://127.0.0.1:{gateway.port}"
        panel_workspace_id = None
        async with httpx.AsyncClient(base_url=base_url, headers=LOCAL_TOKEN_HEADERS, timeout=60) as client:
            reply = await client.get("/api/gateway/workspaces")
            assert reply.status_code == 200, reply.text
            owner = reply.json()["data"]["active_workspace"]
            workspace_id = owner["workspace_id"]
            gateway_id = owner["gateway_id"]
            await enable_developer_tools_plugins(
                client, gateway_id=gateway_id, workspace_id=workspace_id,
                package_version=prepared_developer_tools_package.name, plugin_ids=("terminal", "browser"),
            )
            if phases == ("management-open",):
                panel_workspace = prepare_default_test_workspace(
                    workspace_root=workspace / "terminal-panel-workspace",
                    template_root=project / "tests/fixtures/workspaces/default_test_workspace",
                    fresh_identity=True,
                )
                install_test_workspace_config(
                    workspace_root=panel_workspace, config_path=workspace_config_path,
                    schema_path=project / "configs/workspace_schema.jsonc",
                )
                added = await client.post("/api/gateway/workspaces/local", json={
                    "root_path": str(panel_workspace), "name": "终端面板工作区",
                })
                assert added.status_code == 200, added.text
                panel_workspace_id, = [row["workspace_id"] for row in added.json()["data"]["items"]
                                       if row["name"] == "终端面板工作区"]
                await enable_developer_tools_plugins(
                    client, gateway_id=gateway_id, workspace_id=panel_workspace_id,
                    package_version=prepared_developer_tools_package.name, plugin_ids=("terminal",),
                )
        environment = os.environ | temporary_environment | replay.environment | {
            "BACKYARD_BROWSER_BASE_URL": base_url, "BACKYARD_BROWSER_WORKSPACE_ID": workspace_id,
            "BACKYARD_BROWSER_GATEWAY_ID": gateway_id,
            "BACKYARD_BROWSER_ARTIFACT_ROOT": str(artifacts), "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
        }
        if panel_workspace_id:
            environment["BACKYARD_BROWSER_PANEL_WORKSPACE_ID"] = panel_workspace_id
        if phases in (("terminal-drag",), ("management-open",), ("resource-menus",)):
            environment["BACKYARD_BROWSER_CONTRAST_PORT"] = str(ports.port(22))
        for phase in phases:
            command = ["bun", "tests/integration/clients/web/persistent_resource_lifecycle.mjs", phase]
            supervised_command = [*bounded_command_args(project), "--memory-limit-kb", "4194304",
                                  "--timeout-seconds", "240", "--", *command]
            result = await asyncio.to_thread(
                subprocess.run,
                supervised_command,
                cwd=project, env=environment, capture_output=True, text=True, timeout=255, check=False,
            )
            (artifacts / f"{phase}.log").write_text(result.stdout + result.stderr, encoding="utf-8")
            (artifacts / f"{phase}-process.json").write_text(json.dumps({
                "command": command, "supervised_command": supervised_command, "cwd": str(project),
                "exit_code": result.returncode, "timeout_seconds": 240, "memory_limit_kb": 4194304,
                "assets": str(assets),
            }) + "\n", encoding="utf-8")
            phase_result = artifacts / f"{phase}.json"
            details = phase_result.read_text() if phase_result.is_file() else "阶段报告未生成"
            assert result.returncode == 0, f"{phase}: {result.stdout}\n{result.stderr}\n{details}"
            if phase == "before-unload":
                async with httpx.AsyncClient(base_url=base_url, headers=LOCAL_TOKEN_HEADERS, timeout=120) as client:
                    client.headers.update({"X-Backyard-Target-Gateway-Id": gateway_id,
                                           "X-Backyard-Workspace-Id": workspace_id})
                    # 浏览器进程已退出，直接核验关闭最后一个查看端没有停止实际资源。
                    before = json.loads(details)
                    for rid in (before["terminal_id"], before["browser_id"]):
                        resource = (await client.get(f"/api/v1/resources/{rid}")).raise_for_status().json()["data"]
                        assert resource["resource_id"] == rid and resource["status"] == "running"
                        assert resource["source_thread"] == before["source"]
                        assert "thread_associations" not in resource
                        if rid == before["terminal_id"]:
                            assert "PERSIST_READY_BEFORE" in resource["metadata"]["display_buffer"]
                        else:
                            assert resource["metadata"]["url"] == f"{base_url}/api/gateway/health"
                    health_before = await client.get("/api/v1/health")
                    assert health_before.status_code == 200, health_before.text
                    restarted = await client.post(f"/api/gateway/workspaces/{workspace_id}/runtime/restart-safe")
                    assert restarted.status_code == 200, restarted.text
                    assert restarted.json()["data"]["status"] == "restarted", restarted.text
                    assert restarted.json()["data"]["blockers"] == [], restarted.text
                    health_after = await client.get("/api/v1/health")
                    assert health_after.status_code == 200, health_after.text
                    assert health_before.json()["process_id"] != health_after.json()["process_id"]
                    (artifacts / "backend-restart.json").write_text(json.dumps({
                        "before": health_before.json(), "after": health_after.json(), "restart": restarted.json(),
                    }, ensure_ascii=False, indent=2), encoding="utf-8")
        facts = json.loads((artifacts / f"{phases[-1]}.json").read_text())
        assert facts["passed"] is True
        if phases == ("clipboard-handoff",):
            shared = facts["clipboard"]
            record = json.loads((replay.artifacts / f"{shared['planned'][-1]}.json").read_text())
            messages = record["request"]["messages"]
            outputs = {item["tool_call_id"]: item["content"] for item in messages if item["role"] == "tool"}
            assert list(outputs) == ["discover", "snapshot", "input", "page", "stop"]
            assert f"BACKYARD_SHARE_{shared['pid']}" in outputs["snapshot"]
            assert "SHARED_SHELL_719" in outputs["input"]
            assert "SHARED_PAGE_719" in outputs["page"]
            assert shared["uri"] in outputs["stop"] and "terminated" in outputs["stop"]
            return
        if phases == ("terminal-drag",):
            assert facts["terminal_drag"]["pty_pid"] > 0
            return
        if phases == ("resource-menus",):
            assert len(facts["menus"]["themes"]) == 3
            return
        if phases == ("browser-handoff",):
            assert len(facts["handoff"]["samples"]) == 20
            return
        if phases == ("persistent-profile",):
            assert len(facts["profile"]["deletes"]) == 2
            return
        if phases == ("shell-retention",):
            assert facts["shell_terminal_retained"].startswith("term_")
            return
        if phases == ("workspace-browser",):
            assert facts["workspace_browser_created_and_deleted"] is True
            return
        if phases == ("management-open",):
            assert facts["terminal_management"]["selected_output_visible"] is True
            assert facts["browser_management"]["attached"] is True
            assert facts["workspace_browser_created_and_deleted"] is True
            return
        assert facts["kinds"] == ["terminal", "browser"]
        assert facts["real_model_job_completed"] is True
        assert facts["unload_source_preserved"] is True
        assert facts["other_thread_direct_access"] is True
        assert facts["session_deleted_resources_accessible"] is True
        assert facts["retained_browser_editor"] is True
        assert facts["restored_browser_editor"] == {"movedToGroup": 2, "resource_id": facts["browser_id"]}
        assert facts["no_browser_replacement"] is True
        assert facts["conflict_shown_and_owner_refetched"] is True
