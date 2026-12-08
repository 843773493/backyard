"""真实 Web/Gateway/Backend 元数据初始化；共享回放拒绝非预期模型调用。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from app.gateway.runtime.process_lifecycle import ManagedProcess
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - 正式模块产物
)
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
)
from tests.support.processes.scope import capture_test_processes, register_test_process
from tests.support.processes.workspace import (
    wait_for_http_ok,
)
from tests.support.workbench.metadata import (
    metadata_case as metadata_case,  # noqa: PLC0414
)
from tests.support.workbench.metadata import (
    metadata_data,
)
from tests.support.workbench.metadata import (
    metadata_web_assets as metadata_web_assets,  # noqa: PLC0414
)


@pytest.fixture(params=["static", "vite"])
async def metadata_frontend(
    request: pytest.FixtureRequest,
    metadata_case: tuple[httpx.AsyncClient, TestRunContext, Path, ModelStreamReplay],
) -> AsyncIterator[str]:
    client, context, _workspace, _provider = metadata_case
    if request.param == "static":
        yield str(client.base_url).rstrip("/")
        return
    runtime = context.runtime_root_for_node(request.node.nodeid)
    ports = integration_ports_for_file(Path(request.node.path))
    port = ports.port("vite")
    allocation_path = context.artifacts_dir / "port-allocation.json"
    allocation = json.loads(allocation_path.read_text())
    allocation["frontend"] = {"port": port, "transport": "vite"}
    allocation_path.write_text(json.dumps(allocation, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    base_url = f"http://127.0.0.1:{port}"
    node = shutil.which("node")
    assert node is not None, "Workbench 源码开发入口需要 Node"
    # 与产品 dev 命令一致，直接持有实际监听的 Node，不把包管理器包装进程交给 PID 探针。
    command = [node, "scripts/dev.mjs", "--port", str(port), "--gateway", str(client.base_url).rstrip("/"),
               "--outdir", str(runtime / "vite-assets" / "dist"), "--cache", str(runtime / "vite-cache")]
    log_path = context.artifacts_dir / "vite.log"
    with log_path.open("x", encoding="utf-8") as log, capture_test_processes():
        process = await asyncio.to_thread(
            subprocess.Popen, command, cwd=Path.cwd() / "src/clients/workbench",
            stdout=log, stderr=subprocess.STDOUT, text=True, start_new_session=True,
        )
        managed = ManagedProcess(process=process, log_file=log)
        register_test_process(managed, managed.close)
        await asyncio.to_thread(wait_for_http_ok, f"{base_url}/health", process, timeout_seconds=180)
        async with httpx.AsyncClient(base_url=base_url, headers=LOCAL_TOKEN_HEADERS, timeout=90) as frontend:
            health = await frontend.get("/health")
            assert health.status_code == 200
            assert health.json() == {"status": "ok", "service": "frontend"}
            initialization = {path: await metadata_data(frontend, path) for path in (
                "/api/gateway/health", "/api/gateway/workspaces", "/api/v1/workspace",
            )}
            html = await frontend.get("/")
            assert html.status_code == 200
            assert 'src="/@vite/client"' in html.text
            assert 'src="/src/bootstrap.ts"' in html.text
            assert 'src="/out/main.js"' not in html.text
        (context.artifacts_dir / "vite-initialization.json").write_text(json.dumps({
            "command": command, "pid": process.pid, "base_url": base_url,
            "health": health.json(), "initialization": initialization,
        }, ensure_ascii=False, indent=2) + "\n")
        yield base_url


@pytest.mark.asyncio
async def test_workspace_metadata_without_root_initializes_real_web(
    request: pytest.FixtureRequest,
    metadata_case: tuple[httpx.AsyncClient, TestRunContext, Path, ModelStreamReplay],
    metadata_frontend: str,
) -> None:
    client, context, workspace, provider = metadata_case
    health = await metadata_data(client, "/api/gateway/health")
    workspaces = await metadata_data(client, "/api/gateway/workspaces")
    owner = workspaces["active_workspace"]
    active = next(item for item in workspaces["items"]
                  if item["gateway_id"] == owner["gateway_id"] and item["workspace_id"] == owner["workspace_id"])
    assert owner["gateway_id"] == health["gateway_id"]
    client.headers.update({"X-BoxTeam-Target-Gateway-Id": owner["gateway_id"],
                           "X-BoxTeam-Workspace-Id": owner["workspace_id"]})
    external = workspace.with_name("未注册目录 Ω")
    external.mkdir()
    external_file = external / "未注册 %.txt"
    external_file.write_text("未注册目录原正文\n", encoding="utf-8")
    created = await client.post("/api/v1/sessions", json={"title": "原生目录浏览编辑"})
    assert created.status_code == 200, created.text
    session_id = created.json()["data"]["session_id"]
    thread_id = created.json()["data"]["thread_id"]
    assert isinstance(thread_id, str) and thread_id
    shortcut = await client.post(f"/api/v1/sessions/{session_id}/file-tree-shortcuts",
                                 json={"path": str(external), "label": "未注册目录"})
    assert shortcut.status_code == 200, shortcut.text
    root_uri = shortcut.json()["data"]["effective_shortcuts"][0]["path"]
    assert root_uri.startswith("boxteam://gateway/")
    assert str(external) not in shortcut.text
    responses = {}
    for endpoint in ("/api/v1/workspace", "/api/v1/workspace/context"):
        data = await metadata_data(client, endpoint)
        assert data["workspace_id"] == active["workspace_id"]
        assert "root_path" not in data and "root" not in data["git"]
        locations_removed = dict(data)
        if endpoint == "/api/v1/workspace":
            assert locations_removed.pop("data_directory") == str(workspace / ".boxteam")
        assert str(workspace) not in json.dumps(locations_removed, ensure_ascii=False)
        responses[endpoint] = data
    (context.artifacts_dir / "metadata-http.json").write_text(json.dumps(responses, ensure_ascii=False, indent=2) + "\n")
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium") or shutil.which("chromium-browser")
    assert chromium is not None, "元数据 Web Integration 需要 Chromium"
    result_path = context.artifacts_dir / "workspace-metadata-browser.json"
    environment = {
        **os.environ,
        "BOXTEAM_BROWSER_BASE_URL": metadata_frontend,
        "BOXTEAM_BROWSER_FIXTURE": json.dumps({"workspaceId": active["workspace_id"], "gatewayId": active["gateway_id"],
            "workspaceName": active["name"],
            "nativeDirectory": {"sessionId": session_id, "threadId": thread_id, "rootUri": root_uri, "fileName": external_file.name,
                                "content": "未注册目录原正文\n", "edited": "浏览器修改后的未注册目录正文 Ω\n"}}),
        "BOXTEAM_BROWSER_RESULT_PATH": str(result_path),
        "BOXTEAM_BROWSER_SCREENSHOT_PATH": str(context.artifacts_dir / "workspace-metadata-browser.png"),
        "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
    }
    temporary = context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp"
    with chromium_temporary_environment(temporary) as temporary_environment:
        environment.update(temporary_environment)
        process = await asyncio.to_thread(
            subprocess.run, ["bun", "tests/integration/clients/web/workspace_metadata_bootstrap.mjs"],
            cwd=Path.cwd(), env=environment, capture_output=True, text=True, timeout=90, check=False,
        )
    (context.artifacts_dir / "playwright.log").write_text(process.stdout + process.stderr)
    assert process.returncode == 0, process.stdout + process.stderr
    result = json.loads(result_path.read_text())
    assert result["metadata"]["data"]["session"]["workspace_id"] == active["workspace_id"]
    assert result["page_errors"] == []
    assert result["route_stubs"] == []
    assert result["workspace_navigation_visible"] is True
    assert result["native_directory_reopened"] is True
    theme_warning = result["theme_background_warning"]
    assert theme_warning["http_status"] == 404
    assert theme_warning["request_id"]
    assert theme_warning["asset_id"] == "0" * 64
    assert theme_warning["url"].endswith("/api/gateway/ui-assets/" + "0" * 64)
    assert theme_warning["notification"] == (
        "背景图加载失败，已清除展示图片，配置仍保留：背景图片加载失败: " + theme_warning["url"]
    )
    assert theme_warning["hosts"] >= 2
    assert result["settings_reload_rounds"] == [
        {"fontSize": size, "phase": "restored", "restoredFontSize": f"{size}px"}
        for size in (16, 19, 17)
    ]
    assert result["controlled_shutdown"]["after"] > result["controlled_shutdown"]["before"]
    assert result["controlled_shutdown"]["keys"]
    assert external_file.read_text(encoding="utf-8") == "浏览器修改后的未注册目录正文 Ω\n"
    assert not (external / ".boxteam").exists()
    after = await metadata_data(client, "/api/gateway/workspaces")
    assert [(item["gateway_id"], item["workspace_id"]) for item in after["items"]] == [
        (item["gateway_id"], item["workspace_id"]) for item in workspaces["items"]]
    # 在 transport 匹配前核真实 ModelCall 分配，失败的意外调用也不能伪装成零请求。
    with provider.control._condition:
        calls = {namespace: count for namespace, count in provider.control._counters.items()
                 if namespace.startswith("model_call/")}
    (context.artifacts_dir / "provider-call-counts.json").write_text(json.dumps(calls) + "\n")
    assert calls == {}, "元数据初始化与原生目录编辑不应发送模型请求"

