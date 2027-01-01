from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from shutil import copytree
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

import httpx
import pytest
import websockets
from deepagents.middleware.filesystem import FilesystemMiddleware
from fastapi import Depends, FastAPI, HTTPException
from langchain_core.messages import ToolMessage
from langchain_core.tools import ToolException
from langgraph.prebuilt import ToolNode

from app.abstractions.browser_resources import BrowserRequestError
from app.agents.custom_tools import CustomToolFactoryContext, build_custom_tools
from app.agents.policy.custom_tool_spec import parse_custom_tool_specs
from app.agents.tool_node_adapter import adapt_agent_tool_node
from app.agents.tools.browser import (
    create_click_element_tool,
    create_close_browser_tool,
    create_drag_element_tool,
    create_handle_dialog_tool,
    create_hover_element_tool,
    create_list_browser_page_tool,
    create_navigate_page_tool,
    create_open_browser_page_tool,
    create_read_page_tool,
    create_run_playwright_code_tool,
    create_screenshot_page_tool,
    create_type_in_page_tool,
)
from app.agents.workspace_backend import build_workspace_backend
from app.agents.workspace_filesystem_tools import configure_workspace_filesystem_tools
from app.api.deps import workspace_container_scope
from app.container import AppContainer
from app.core.execution_admission_context import require_current_execution_admission
from app.core.execution_identity import (
    require_current_gateway_id,
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.core.mounted_workspaces import MountedWorkspace
from app.core.resource_uri import parse_resource_uri, resource_display_uri
from app.core.trace_middleware import TraceMiddleware
from app.core.workspace_identity import load_or_create_workspace_id
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.main import workspace_http_exception_handler, workspace_routers
from app.services.business.browser_resources.operations import BrowserOperations
from app.services.infrastructure.browser_plugin_client import BrowserPluginClient
from app.services.infrastructure.gateway_client_common import GatewayCall
from app.services.infrastructure.tool_output_store import ToolOutputStore
from tests.harness.python.developer_tools_gateway import (
    DeveloperToolsGateway,
    developer_tools_gateway_for_workspace,
)
from tests.harness.python.run_context import TestRunContext
from tests.support.browser_plugin_runtime import browser_process_health
from tests.support.ports import TestFilePorts
from tests.support.workspace_tool_runtime import (
    WorkspaceToolRuntime,
    workspace_tool_runtime,
    workspace_tool_session,
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_test_workspace,
)

CUSTOM_TOOL_WORKSPACE_TEMPLATE_ITEMS = (
    "AGENTS.md",
    ".bkyd/skills",
)
BROWSER_CONTROL_SKILL_NAME = "browser-control"


def _instance_id(opened: dict) -> str:
    instance = parse_resource_uri(opened["browser"]["uri"])
    tab = parse_resource_uri(opened["uri"])
    assert instance.kind == tab.kind == "browser" and len(instance.tail_segments) == 1
    assert tab.tail_segments[:2] == (*instance.tail_segments, "tabs") and len(tab.tail_segments) == 3
    assert opened["uri"].startswith(opened["browser"]["uri"] + "/tabs/")
    return instance.logical_name


def _tab_uri(resource: dict) -> str:
    return resource_display_uri(
        scope="workspace", scope_id=resource["workspace_id"], kind="browser",
        tail_segments=(resource["resource_id"], "tabs", resource["metadata"]["active_page_id"]),
        gateway_authority=require_current_gateway_id("测试页面"),
    )


def _json_tool_result(raw: object) -> dict[str, object]:
    if not isinstance(raw, str):
        raise TypeError(f"浏览器扩展工具应返回 JSON 字符串，实际: {type(raw).__name__}")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise TypeError(f"浏览器扩展工具返回值不是对象: {raw}")
    return parsed


def _screenshot_http_parts(result: dict[str, object], browser_id: str) -> tuple[str, str]:
    filename = str(result["screenshot_uri"]).rsplit("/", 1)[1]
    screenshot_id = filename.removeprefix(browser_id + "-").removesuffix(".png")
    assert screenshot_id.startswith("screenshot_")
    return screenshot_id, f"/api/browsers/{browser_id}/screenshots/{screenshot_id}"


def _browser_client(container: AppContainer, gateway: DeveloperToolsGateway) -> BrowserPluginClient:
    return BrowserPluginClient(
        workspace_id=container.workspace_id,
        config_service=container.config_service,
        gateway_url=gateway.gateway_url,
        binding=gateway.binding,
    )


def _browser_http_request(gateway: DeveloperToolsGateway, path: str) -> Request:
    return Request(gateway.http_service_url(path), headers=gateway.workspace_headers)


async def _browser_http_get(gateway: DeveloperToolsGateway, path: str) -> httpx.Response:
    target = urlsplit(gateway.http_service_url(path))
    return await gateway.client.get(
        f"{target.path}?{target.query}", headers=gateway.workspace_headers,
    )


def _browser_websocket_url(gateway: DeveloperToolsGateway) -> str:
    return (
        f"{gateway.websocket_url}&target_gateway_id={gateway.gateway_id}"
        f"&token={gateway.client.headers['X-Local-Token']}"
    )


def _browser_plugin_log(gateway: DeveloperToolsGateway) -> str:
    slot = gateway.runtime.slots[(gateway.binding.package_id, gateway.binding.plugin_id, gateway.workspace_id)]
    if slot.receipt is None or slot.receipt.log_sink is None:
        raise RuntimeError("Browser 插件缺少真实进程日志")
    return Path(str(slot.receipt.log_sink["path"])).read_text(encoding="utf-8")


def _read_http(target: str | Request) -> tuple[int, bytes]:
    with urlopen(target, timeout=5) as response:
        return response.status, response.read()


def _read_http_error_status_and_body(target: str | Request) -> tuple[int, bytes]:
    try:
        _read_http(target)
    except HTTPError as error:
        return error.code, error.read()
    raise AssertionError(f"预期 HTTP 错误但请求成功: {target}")


def _browser_test_data_url() -> str:
    html = """
<!doctype html>
<html lang="zh-CN">
  <head>
    <meta charset="utf-8" />
    <title>Backyard Browser Tool Test</title>
    <style>
      body { font-family: sans-serif; padding: 24px; }
      #drag-source, #drop-target {
        display: inline-flex;
        width: 120px;
        height: 48px;
        align-items: center;
        justify-content: center;
        border: 1px solid #777;
        margin-right: 16px;
      }
      #drop-target { background: #f2f2f2; }
      #hover-area { margin-top: 16px; padding: 12px; border: 1px dashed #999; }
    </style>
  </head>
  <body>
    <h1>Backyard Browser Tool Test</h1>
    <input id="name" aria-label="name input" value="" />
    <button id="apply">Apply</button>
    <button id="alert-button">Alert</button>
    <p id="result">empty</p>
    <div id="hover-area">hover me</div>
    <div id="drag-source" draggable="true">drag source</div>
    <div id="drop-target">drop target</div>
    <script>
      document.querySelector("#apply").addEventListener("click", () => {
        document.querySelector("#result").textContent =
          "Hello " + document.querySelector("#name").value;
      });
      document.querySelector("#alert-button").addEventListener("click", () => {
        alert("BACKYARD_DIALOG_CLICK");
      });
      document.querySelector("#hover-area").addEventListener("mouseenter", () => {
        document.body.dataset.hovered = "yes";
      });
      document.querySelector("#drag-source").addEventListener("dragstart", (event) => {
        event.dataTransfer.setData("text/plain", "BACKYARD_DRAG_OK");
      });
      document.querySelector("#drop-target").addEventListener("dragover", (event) => {
        event.preventDefault();
      });
      document.querySelector("#drop-target").addEventListener("drop", (event) => {
        event.preventDefault();
        event.currentTarget.textContent = event.dataTransfer.getData("text/plain");
      });
    </script>
  </body>
</html>
"""
    return "data:text/html;charset=utf-8," + quote(html)


async def _recv_ws_type(websocket, expected_type: str) -> dict[str, object]:
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        raw = await asyncio.wait_for(websocket.recv(), timeout=max(deadline - time.monotonic(), 0.1))
        if not isinstance(raw, str):
            continue
        message = json.loads(raw)
        if message.get("type") == expected_type:
            return message
        if message.get("type") == "error":
            raise AssertionError(f"等待 {expected_type} 时 Browser 拒绝消息: {message}")
    raise TimeoutError(f"未收到浏览器 WebSocket 消息: {expected_type}")


@pytest.fixture
def integration_workspace_root_path(request: pytest.FixtureRequest) -> str:
    project_root = Path.cwd().resolve()
    tests_root = project_root / "tests" / "integration"
    test_file_path = Path(request.node.fspath).resolve()
    relative_test_path = test_file_path.relative_to(tests_root).with_suffix("")
    workspace_root = (
        project_root / "out" / "tests" / "integration" / relative_test_path / "workspace"
    )
    template_root = project_root / "tests" / "fixtures" / "workspaces" / "custom_tool_test_workspace"
    workspace_root = prepare_test_workspace(
        workspace_root=workspace_root,
        template_root=template_root,
        template_items=CUSTOM_TOOL_WORKSPACE_TEMPLATE_ITEMS,
    )
    copytree(
        project_root / "plugins" / "developer-tools" / "skills" / BROWSER_CONTROL_SKILL_NAME,
        workspace_root / ".bkyd" / "skills" / BROWSER_CONTROL_SKILL_NAME,
        dirs_exist_ok=True,
    )
    return str(workspace_root)


@pytest.fixture(autouse=True)
def integration_workspace_config_path(integration_workspace_root_path: str, integration_config_path: str) -> str:
    return str(install_test_workspace_config(
        workspace_root=Path(integration_workspace_root_path), config_path=Path(integration_config_path),
        schema_path=Path.cwd() / "configs/workspace_schema.jsonc",
    ))


@pytest.fixture
def integration_startup_mount(integration_workspace_root_path: str) -> MountedWorkspace:
    root = Path(integration_workspace_root_path).resolve()
    return MountedWorkspace(load_or_create_workspace_id(root), root)


@pytest.fixture(scope="module")
def browser_plugin_artifacts() -> Path:
    return TestRunContext.from_test_file(Path(__file__)).run_root / "artifacts"


@pytest.fixture
async def browser_plugin_gateway(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    browser_plugin_artifacts: Path,
    integration_backend_port: int, integration_service_ports: TestFilePorts,
    prepared_developer_tools_package: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[DeveloperToolsGateway]:
    run = TestRunContext.from_test_file(Path(__file__))
    workspace = Path(integration_workspace_root_path).resolve()
    home = run.backyard_home_for_node(request.node.nodeid)
    if getattr(request, "param", None) == "low-memory":
        runtime = run.runtime_root_for_node(request.node.nodeid)
        runtime.mkdir(parents=True, exist_ok=True)
        preload = runtime / "low-browser-memory.mjs"
        preload.write_text("""
import path from 'node:path';
import { pathToFileURL } from 'node:url';

if (path.basename(process.argv[1] || '') === 'entry.js') {
  const server = path.dirname(process.argv[1]);
  const { BrowserMemoryPressureMonitor } = await import(
    pathToFileURL(path.join(server, 'resources/memoryPressure.js'))
  );
  BrowserMemoryPressureMonitor.prototype.availableMemoryBytes = async () => 256 * 1024 ** 2;
}
""", encoding="utf-8")
        previous = os.environ.get("NODE_OPTIONS", "")
        monkeypatch.setenv("NODE_OPTIONS", f"{previous} --import={preload.as_uri()}".strip())
    async with developer_tools_gateway_for_workspace(
        workspace, browser_plugin_artifacts, integration_service_ports.port(60), home,
        plugin_id="browser", prepared_package_root=prepared_developer_tools_package,
    ) as gateway:
        yield gateway


@pytest.fixture
def browser_application() -> FastAPI:
    application = FastAPI()
    application.add_middleware(TraceMiddleware)
    application.add_exception_handler(HTTPException, workspace_http_exception_handler)
    for router in workspace_routers:
        application.include_router(router, prefix="/api/v1", dependencies=[Depends(workspace_container_scope)])
    return application


@pytest.fixture
async def browser_runtime(
    browser_plugin_gateway: DeveloperToolsGateway,
    integration_workspace_root_path: str,
    integration_startup_mount: MountedWorkspace,
    browser_application: FastAPI,
) -> AsyncIterator[WorkspaceToolRuntime]:
    TestRunContext.from_test_file(Path(__file__)).prepare().artifacts_dir.mkdir(parents=True, exist_ok=True)
    async with workspace_tool_runtime(
        Path(integration_workspace_root_path), application=browser_application,
        startup_mount=integration_startup_mount, gateway_id=browser_plugin_gateway.gateway_id,
    ) as runtime:
        yield runtime


@pytest.fixture
def browser_context(browser_runtime: WorkspaceToolRuntime) -> CustomToolFactoryContext:
    container, _session_id, invocation = browser_runtime
    return CustomToolFactoryContext(
        agent_id="default", sender_agent_id="default",
        workspace_root=container.workspace_root,
        background_task_registry=container.background_task_registry,
        background_message_bus=container.background_mailbox, job_event_bus=container.job_event_bus,
        job_service=container.job_service, session_context_query_service=container.session_context_query_service,
        workspace_session_context_client=container.agent_execution_service._dependency_provider.get_workspace_session_context_client(),
        config_service=container.config_service,
        terminal_resource_owner=container.terminal_resource_owner,
        browser_resource_owner=container.browser_resource_owner, invocation_context=invocation,
    )


@pytest.fixture
async def integration_client(
    browser_runtime: WorkspaceToolRuntime, browser_application: FastAPI,
) -> AsyncIterator[httpx.AsyncClient]:
    container, _session, _context = browser_runtime
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=browser_application), base_url="http://workspace.test",
        headers={"X-Local-Token": "local-dev-token", "X-Backyard-Workspace-Id": container.workspace_id},
    ) as client:
        yield client


async def _grant(client: httpx.AsyncClient, resource_id: str) -> dict[str, object]:
    detail = await client.get(f"/api/v1/resources/{resource_id}")
    assert detail.status_code == 200, detail.text
    resource = detail.json()["data"]
    granted = await client.post(f"/api/v1/resources/{resource_id}/transport-grant", json={
        "expected_revision": resource["owner_revision"],
    })
    assert granted.status_code == 200, granted.text
    return granted.json()["data"]


async def _delete(client: httpx.AsyncClient, resource_id: str) -> httpx.Response:
    detail = (await client.get(f"/api/v1/resources/{resource_id}")).json()["data"]
    return await client.post(f"/api/v1/resources/{resource_id}/delete", json={"expected_revision": detail["owner_revision"]})


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["stop", "delete"])
async def test_stop_checkpoint_failure_keeps_unknown_until_explicit_retry_is_persisted(
    action: str, integration_client: httpx.AsyncClient, browser_context: CustomToolFactoryContext,
    browser_runtime: WorkspaceToolRuntime, browser_plugin_gateway: DeveloperToolsGateway,
) -> None:
    container, _session, _invocation = browser_runtime
    created = await integration_client.post("/api/v1/resources/browsers", json={
        "session_id": browser_context.invocation_context.thread_binding.session_id,
        "thread_id": browser_context.invocation_context.thread_binding.thread_id,
        "url": "about:blank",
    })
    assert created.status_code == 200, created.text
    resource = created.json()["data"]
    browser_id = resource["resource_id"]
    transport = _browser_client(container, browser_plugin_gateway)
    marker = f"browser-stop-page-closed-{browser_id}"
    await transport.perform(browser_id, "run", {"tab_id": resource["metadata"]["active_page_id"], "code":
        f"page.once('close', () => console.error({json.dumps(marker)}));"}, actor="agent")
    root = Path(container.workspace_root)
    checkpoint = root / ".bkyd/browser-manager/checkpoints" / f"{browser_id}.json"
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    # 只在原生文件边界制造失败；创建、真实 context 关闭和终态落盘仍执行产品代码。
    checkpoint.mkdir()
    try:
        response = await integration_client.post(f"/api/v1/resources/{browser_id}/{action}", json={
            "expected_revision": resource["owner_revision"],
        })
        assert response.status_code == 500, response.text
        assert response.headers["X-Request-ID"]
        assert str(root) not in response.text
        stopped = await transport.get_resource(browser_id)
        expected_status = "deleted" if action == "delete" else "closed"
        assert stopped["status"] == expected_status
        assert stopped["reconciliation_status"] == "unknown"
        records = json.loads((root / ".bkyd/browser-manager/browsers.json").read_text())
        saved, = [item for item in records["browsers"] if item["browser_id"] == browser_id]
        assert saved["status"] == expected_status and saved["reconciliation_status"] == "unknown"
        owner = container.browser_resource_owner
        pending, = owner._leases.leases_for_resource(browser_id)
        assert pending.status == "reconcile_required"
        record = owner._store.get(browser_id)
        assert record.reconciliation_status == "unknown"
        rejected = await integration_client.post(f"/api/v1/resources/{browser_id}/{action}", json={
            "expected_revision": record.owner_revision,
        })
        assert rejected.status_code == 500, rejected.text
        retained = owner._leases.leases_for_resource(browser_id)
        assert len(retained) == 2
        assert all(lease.status == "reconcile_required" for lease in retained)
        assert pending in retained
        assert len({lease.operation_id for lease in retained}) == 2
    finally:
        checkpoint.rmdir()
    # 修复文件故障后，经产品管理入口取得新的停止身份，原占用只按正式终态结清。
    record = owner._store.get(browser_id)
    reconciled = await integration_client.post(f"/api/v1/resources/{browser_id}/{action}", json={
        "expected_revision": record.owner_revision,
    })
    assert reconciled.status_code == 200, reconciled.text
    for lease in retained:
        assert owner._leases.get_lease(lease.lease_id).status == "settled"
    records = json.loads((root / ".bkyd/browser-manager/browsers.json").read_text())
    saved, = [item for item in records["browsers"] if item["browser_id"] == browser_id]
    assert saved["status"] == expected_status and saved["reconciliation_status"] == "verified"
    diagnostics = _browser_plugin_log(browser_plugin_gateway)
    assert diagnostics.count(marker) == 1
    assert "检查点" in response.text
    if action == "stop":
        deleted = await _delete(integration_client, browser_id)
        assert deleted.status_code == 200, deleted.text


@pytest.mark.asyncio
async def test_checkpoint_failure_reports_stage_without_publishing_native_path(
    integration_client: httpx.AsyncClient, browser_context: CustomToolFactoryContext,
    browser_plugin_gateway: DeveloperToolsGateway, browser_runtime: WorkspaceToolRuntime,
) -> None:
    container, _session, _invocation = browser_runtime
    response = await integration_client.post("/api/v1/resources/browsers", json={
        "session_id": browser_context.invocation_context.thread_binding.session_id,
        "thread_id": browser_context.invocation_context.thread_binding.thread_id,
        "url": "about:blank",
    })
    assert response.status_code == 200, response.text
    resource = response.json()["data"]
    browser_id = resource["resource_id"]
    root = Path(container.workspace_root)
    checkpoint = root / ".bkyd/browser-manager/checkpoints" / f"{browser_id}.json"
    checkpoint.mkdir(parents=True)
    transport = _browser_client(container, browser_plugin_gateway)
    failures: list[BrowserRequestError] = []
    with pytest.raises(BrowserRequestError) as caught:
        await transport._json_request(GatewayCall.POST, f"/api/browsers/{browser_id}/freeze", {})
    failure = caught.value
    assert failure.status == 500
    assert failure.code in {"EISDIR", "EPERM", "EEXIST"}
    assert failure.payload["error"] == f"写入浏览器检查点失败: browser_id={browser_id}, stage=文件发布, code={failure.code}"
    assert failure.payload["operation_outcome"] == "failed"
    assert str(root) not in json.dumps(failure.payload)
    failures.append(failure)
    command = {"action": "freeze", "expected_revision": resource["owner_revision"]}
    failed = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json=command)
    assert failed.status_code == 500, failed.text
    assert failed.json()["detail"] == str(f"BrowserRequestError: {failures[0]}")
    assert failed.headers["X-Request-ID"]
    assert list(checkpoint.iterdir()) == []
    assert sorted(item.name for item in checkpoint.parent.iterdir()) == [checkpoint.name]
    observed = (await integration_client.get(f"/api/v1/resources/{browser_id}")).json()["data"]
    assert observed["reconciliation_status"] == "verified"
    assert observed["metadata"]["resource_transition_error"] == failures[0].payload["error"]
    assert container.browser_resource_owner._leases.leases_for_resource(browser_id) == []
    records = json.loads((root / ".bkyd/browser-manager/browsers.json").read_text())
    record, = [item for item in records["browsers"] if item["browser_id"] == browser_id]
    assert record["resource_transition_error"] == failures[0].payload["error"]
    assert str(root) not in json.dumps(record)
    artifacts = TestRunContext.from_test_file(Path(__file__)).prepare().artifacts_dir
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / f"checkpoint-failure-{time.time_ns()}.json").write_text(json.dumps({
        "transport_payloads": [failure.payload for failure in failures],
        "api_status": failed.status_code, "api_body": failed.json(),
        "request_id": failed.headers["X-Request-ID"],
        "owner_projection": observed, "node_record": record,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    checkpoint.rmdir()
    frozen = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json=command)
    assert frozen.status_code == 200, frozen.text
    assert frozen.json()["data"]["browser"]["metadata"]["resource_state"] == "frozen"
    assert checkpoint.is_file()
    diagnostics = _browser_plugin_log(browser_plugin_gateway)
    assert "[browser-state-store] 写入浏览器检查点失败" in diagnostics
    assert str(checkpoint) in diagnostics
    assert "文件发布" in diagnostics
    assert failures[0].code in diagnostics
    awake = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json={**command, "action": "wake"})
    assert awake.status_code == 200, awake.text
    assert awake.json()["data"]["browser"]["metadata"]["resource_transition_error"] is None


@pytest.mark.asyncio
async def test_download_failure_publishes_stage_without_native_storage(
    integration_client: httpx.AsyncClient, browser_context: CustomToolFactoryContext,
    browser_plugin_gateway: DeveloperToolsGateway, browser_runtime: WorkspaceToolRuntime,
) -> None:
    container, _session, _invocation = browser_runtime
    created = await integration_client.post("/api/v1/resources/browsers", json={
        "session_id": browser_context.invocation_context.thread_binding.session_id,
        "thread_id": browser_context.invocation_context.thread_binding.thread_id,
        "url": "about:blank",
    })
    assert created.status_code == 200, created.text
    resource = created.json()["data"]
    browser_id = resource["resource_id"]
    root = Path(container.workspace_root)
    destination = root / ".bkyd/browser-manager/downloads" / browser_id
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(b"existing-directory-conflict")
    transport = _browser_client(container, browser_plugin_gateway)
    code = """
const started = page.waitForEvent('download');
await page.evaluate(() => {
  const anchor = document.createElement('a');
  anchor.href = URL.createObjectURL(new Blob(['download-body'], {type: 'text/plain'}));
  anchor.download = 'report.txt';
  anchor.click();
});
await started;
return 'download-started';
"""
    try:
        await transport.perform(browser_id, "run", {"tab_id": resource["metadata"]["active_page_id"], "code": code}, actor="agent")
        deadline = time.monotonic() + 10
        while True:
            raw = await transport._json_request(GatewayCall.GET, f"/api/browsers/{browser_id}")
            failure = raw["data"].get("download_error")
            if failure:
                break
            assert time.monotonic() < deadline, "真实下载事件未发布失败状态"
            await asyncio.sleep(0.05)
        assert f"保存浏览器下载失败: browser_id={browser_id}, download_id=download_" in failure
        assert "stage=目录创建" in failure
        assert any(f"code={code}" in failure for code in ("EEXIST", "ENOTDIR", "EPERM"))
        assert str(root) not in json.dumps(raw)
        assert raw["data"].get("downloads", []) == []
        assert destination.read_bytes() == b"existing-directory-conflict"
        observed = await integration_client.get(f"/api/v1/resources/{browser_id}")
        assert observed.status_code == 200, observed.text
        assert observed.json()["data"]["metadata"]["download_error"] == failure
        assert observed.headers["X-Request-ID"] == observed.json()["request_id"]
        records = json.loads((root / ".bkyd/browser-manager/browsers.json").read_text())
        record, = [item for item in records["browsers"] if item["browser_id"] == browser_id]
        assert record["download_error"] == failure
        assert str(root) not in json.dumps(record)
        artifacts = TestRunContext.from_test_file(Path(__file__)).prepare().artifacts_dir
        diagnostics = _browser_plugin_log(browser_plugin_gateway)
        assert "[browser-state-store] 保存浏览器下载失败" in diagnostics
        assert str(destination) in diagnostics
        (artifacts / f"download-failure-{time.time_ns()}.json").write_text(json.dumps({
            "raw_node_response": raw, "resource_response": observed.json(), "node_record": record,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        destination.unlink()
        await transport.perform(browser_id, "run", {"tab_id": resource["metadata"]["active_page_id"], "code": code}, actor="agent")
        deadline = time.monotonic() + 10
        while True:
            recovered = (await transport._json_request(GatewayCall.GET, f"/api/browsers/{browser_id}"))["data"]
            if recovered.get("downloads"):
                break
            assert time.monotonic() < deadline, "目录修复后真实下载未完成"
            await asyncio.sleep(0.05)
        saved, = recovered["downloads"]
        assert saved["status"] == "completed" and saved["filename"] == "report.txt"
        assert (destination / f"{saved['download_id']}-{saved['filename']}").read_bytes() == b"download-body"
    finally:
        if destination.is_file():
            destination.unlink()
        deleted = await _delete(integration_client, browser_id)
        assert deleted.status_code == 200, deleted.text


@pytest.mark.asyncio
async def test_browser_custom_tools_are_invokable_and_exposed_as_resource(
    browser_plugin_gateway: DeveloperToolsGateway,
    browser_runtime: WorkspaceToolRuntime,
    integration_client: httpx.AsyncClient,
    browser_context: CustomToolFactoryContext,
    integration_workspace_root_path: str,
):
    session_id = browser_context.invocation_context.thread_binding.session_id
    context = browser_context

    list_pages = create_list_browser_page_tool(context)
    open_page = create_open_browser_page_tool(context)
    read_page = create_read_page_tool(context)
    type_in_page = create_type_in_page_tool(context)
    click_element = create_click_element_tool(context)
    hover_element = create_hover_element_tool(context)
    drag_element = create_drag_element_tool(context)
    handle_dialog = create_handle_dialog_tool(context)
    navigate_page = create_navigate_page_tool(context)
    screenshot_page = create_screenshot_page_tool(context)
    run_playwright_code = create_run_playwright_code_tool(context)

    opened = _json_tool_result(
        await open_page.ainvoke({"url": _browser_test_data_url(), "forceNew": False})
    )
    page_id = _instance_id(opened)
    assert page_id.startswith("browser_")
    assert "attach_url" not in opened
    assert "summary" not in opened

    listed = _json_tool_result(await list_pages.ainvoke({}))
    listed_page = next(
        page for item in listed["browsers"] for page in item["tabs"] if page["uri"] == opened["uri"]
    )
    assert listed_page["urlTruncated"] is True
    assert listed_page["url"] == _browser_test_data_url()[:512] + "…[已截断]"
    assert listed["browsers"][0]["status"] == "running"
    assert "attach_url" not in listed_page
    assert "checkpoint" not in listed_page

    summary = _json_tool_result(await read_page.ainvoke({"uri": opened["uri"]}))
    assert "Backyard Browser Tool Test" in str(summary["summary"])
    assert "Apply" in str(summary["summary"])
    assert summary["title"] == "Backyard Browser Tool Test"
    assert summary["browser"] == opened["browser"]
    assert "refs" not in summary

    await run_playwright_code.ainvoke(
        {
            "uri": opened["uri"],
            "code": (
                "const popup = await context.newPage();"
                "await popup.setContent('<title>Popup Tab</title><p>popup</p>');"
                "return popup.url();"
            ),
            "timeoutMs": 5000,
        }
    )
    instance = opened["browser"]["uri"]
    popup_state = _json_tool_result(await list_pages.ainvoke({"uri": instance}))["browsers"][0]
    assert len(popup_state["tabs"]) == 2
    popup, = [tab for tab in popup_state["tabs"] if tab["uri"] != opened["uri"]]
    assert popup["title"] == "Popup Tab"
    activated = _json_tool_result(await navigate_page.ainvoke({"uri": opened["uri"], "type": "activate_tab"}))
    assert activated["uri"] == opened["uri"] and activated["title"] == "Backyard Browser Tool Test"
    assert "summary" not in activated
    closed = _json_tool_result(await navigate_page.ainvoke({"uri": popup["uri"], "type": "close_tab"}))
    assert closed["uri"] == popup["uri"] and closed["status"] == "closed"
    new_tab = _json_tool_result(await navigate_page.ainvoke({"uri": instance, "type": "new_tab"}))
    assert _instance_id(new_tab) == page_id and new_tab["uri"] not in {opened["uri"], popup["uri"]}
    await navigate_page.ainvoke({"uri": new_tab["uri"], "type": "close_tab"})
    await navigate_page.ainvoke({"uri": opened["uri"], "type": "activate_tab"})

    await type_in_page.ainvoke(
        {
            "uri": opened["uri"],
            "selector": "#name",
            "text": "Box Browser",
        }
    )
    await click_element.ainvoke({"uri": opened["uri"], "selector": "#apply"})
    result_text = _json_tool_result(
        await run_playwright_code.ainvoke(
            {
                "uri": opened["uri"],
                "code": "return await page.locator('#result').innerText();",
                "timeoutMs": 5000,
            }
        )
    )
    assert result_text["result"] == "Hello Box Browser"
    assert result_text["browser"] == opened["browser"] and result_text["uri"] == opened["uri"]

    await hover_element.ainvoke({"uri": opened["uri"], "selector": "#hover-area"})
    hovered = _json_tool_result(
        await run_playwright_code.ainvoke(
            {
                "uri": opened["uri"],
                "code": "return await page.evaluate(() => document.body.dataset.hovered);",
                "timeoutMs": 5000,
            }
        )
    )
    assert hovered["result"] == "yes"

    await drag_element.ainvoke(
        {
            "uri": opened["uri"],
            "fromSelector": "#drag-source",
            "toSelector": "#drop-target",
        }
    )
    dropped = _json_tool_result(
        await run_playwright_code.ainvoke(
            {
                "uri": opened["uri"],
                "code": "return await page.locator('#drop-target').innerText();",
                "timeoutMs": 5000,
            }
        )
    )
    assert dropped["result"] == "BACKYARD_DRAG_OK"

    click_dialog_state = _json_tool_result(
        await click_element.ainvoke({"uri": opened["uri"], "selector": "#alert-button"})
    )
    pending_dialog = click_dialog_state.get("pending_dialog")
    assert isinstance(pending_dialog, dict)
    assert pending_dialog["message"] == "BACKYARD_DIALOG_CLICK"
    assert click_dialog_state["browser"] == opened["browser"] and click_dialog_state["uri"] == opened["uri"]
    assert "pages" not in click_dialog_state
    dialog_click_result = _json_tool_result(
        await handle_dialog.ainvoke({"uri": opened["uri"], "acceptModal": True})
    )
    assert "BACKYARD_DIALOG_CLICK" in str(dialog_click_result["summary"])
    assert "state" not in dialog_click_result

    await run_playwright_code.ainvoke(
        {
            "uri": opened["uri"],
            "code": "await page.evaluate(() => setTimeout(() => alert('BACKYARD_DIALOG_OK'), 100)); return 'scheduled';",
            "timeoutMs": 5000,
        }
    )
    await asyncio.sleep(0.2)
    dialog_result = _json_tool_result(
        await handle_dialog.ainvoke({"uri": opened["uri"], "acceptModal": True})
    )
    assert "BACKYARD_DIALOG_OK" in str(dialog_result["summary"])

    gateway_token = set_current_gateway_id(browser_plugin_gateway.gateway_id)
    try:
        screenshot = _json_tool_result(
            await screenshot_page.ainvoke({"uri": opened["uri"], "selector": "#result"})
        )
        container, _, _ = browser_runtime
        middleware = FilesystemMiddleware(backend=build_workspace_backend(container.workspace_root))
        configure_workspace_filesystem_tools(
            middleware, workspace_root=container.workspace_root,
            resource_navigation=container.resource_navigation, text_mutations=container.text_mutations,
        )
        read_file = next(tool for tool in middleware.tools if tool.name == "read_file")

        async def read_screenshot(call_id: str) -> ToolMessage:
            return await read_file.ainvoke({
                "type": "tool_call", "name": "read_file", "id": call_id,
                "args": {"path": screenshot["screenshot_uri"], "runtime": SimpleNamespace(tool_call_id=call_id)},
            })

        read_message = await read_screenshot("call_screenshot")
        assert read_message.status == "success", read_message.content
        reference, block = read_message.content_blocks
        assert reference["type"] == "text" and screenshot["screenshot_uri"].split("/resources/")[-1] in reference["text"]
        assert block["type"] == "image" and block["mime_type"] == "image/webp" and base64.b64decode(block["base64"])
    finally:
        reset_current_gateway_id(gateway_token)
    # 负向断言（6.3）：模型可见载荷 MUST NOT 出现文件系统路径。
    assert {"image_path", "screenshot_url"}.isdisjoint(screenshot)
    _, screenshot_url = _screenshot_http_parts(screenshot, page_id)
    screenshot_uri = str(screenshot["screenshot_uri"])
    assert screenshot_uri.startswith(f"backyard://{browser_plugin_gateway.gateway_id}/")
    assert "/resources/browser-captures/" in screenshot_uri
    assert str(integration_workspace_root_path) not in screenshot_uri

    # 截图通过目标 Gateway 的精确 Browser HTTP 服务实例读取。
    shot_status, shot_body = await asyncio.to_thread(
        _read_http,
        _browser_http_request(browser_plugin_gateway, screenshot_url),
    )
    assert shot_status == 200
    assert shot_body[:8] == b"\x89PNG\r\n\x1a\n"
    read = await integration_client.post(
        "/api/v1/resources/navigation", json={"uri": screenshot_uri, "operation": "read", "read_format": "auto"},
        headers={"X-Backyard-Gateway-Id": browser_plugin_gateway.gateway_id},
    )
    assert read.status_code == 200, read.text
    image = read.json()["data"]
    assert (image["media_type"], image["mime_type"]) == ("image", "image/png")
    assert base64.b64decode(image["content"]) == shot_body
    preview = await integration_client.get(
        "/api/v1/resources/browser-captures/download", params={"uri": screenshot_uri},
        headers={"X-Backyard-Gateway-Id": browser_plugin_gateway.gateway_id},
    )
    assert preview.status_code == 200 and preview.headers["content-type"] == "image/png"
    assert preview.content == shot_body

    # 原件过期后沿同一 URI 读取和预览都应失败，不能用新截图顶替。
    directory = Path(integration_workspace_root_path) / ".bkyd/browser-manager/screenshots"
    original = directory / screenshot_uri.rsplit("/", 1)[1]
    assert original.read_bytes() == shot_body and original.stat().st_size == screenshot["byte_length"]
    expired = time.time() - 31 * 86400
    os.utime(original, (expired, expired))
    gateway_token = set_current_gateway_id(browser_plugin_gateway.gateway_id)
    try:
        unavailable = await read_screenshot("call_expired")
    finally:
        reset_current_gateway_id(gateway_token)
    assert unavailable.status == "error" and _json_tool_result(unavailable.content)["code"] == "unknown_resource"
    preview = await integration_client.get(
        "/api/v1/resources/browser-captures/download", params={"uri": screenshot_uri},
        headers={"X-Backyard-Gateway-Id": browser_plugin_gateway.gateway_id},
    )
    assert preview.status_code == 404, preview.text
    assert list(directory.glob(f"{page_id}-*.png")) == [original] and original.read_bytes() == shot_body

    # 截图端点负向断言：id 不存在、browser 不存在、文件缺失都必须回稳定结构化
    # 错误（明确 code），且响应体 MUST NOT 泄漏真实路径（6.3）。
    missing_shot_status, missing_shot_body = await asyncio.to_thread(
        _read_http_error_status_and_body,
        _browser_http_request(
            browser_plugin_gateway,
            f"/api/browsers/{page_id}/screenshots/screenshot_doesnotexist",
        ),
    )
    assert missing_shot_status == 404
    missing_shot_payload = json.loads(missing_shot_body)
    assert missing_shot_payload["code"] == "browser_artifact_not_found"
    assert str(integration_workspace_root_path) not in missing_shot_body.decode("utf-8", "replace")
    assert ".png" not in missing_shot_payload["error"]

    missing_browser_status, missing_browser_body = await asyncio.to_thread(
        _read_http_error_status_and_body,
        _browser_http_request(
            browser_plugin_gateway,
            "/api/browsers/browser_doesnotexist/screenshots/screenshot_x",
        ),
    )
    assert missing_browser_status == 404
    missing_browser_payload = json.loads(missing_browser_body)
    assert missing_browser_payload["code"] == "browser_page_not_found"
    assert str(integration_workspace_root_path) not in missing_browser_body.decode("utf-8", "replace")


    # 真实页面同时包含大量正文和交互项；正文不能被元素列表挤出摘要。
    large_raw = await run_playwright_code.ainvoke({"uri": opened["uri"], "code": (
        "await page.evaluate(() => { for (let i = 0; i < 90; i++) { "
        "const button = document.createElement('button');"
        "button.textContent = ('Long label ' + i + ' ').repeat(30); document.body.append(button);"
        "} }); return {text: '完整内容'.repeat(2000), tail: '完整结果结束'};"
    )})
    large = _json_tool_result(large_raw)
    assert "result" not in large and "完整结果结束" not in large_raw
    assert len(large_raw.encode()) < 4096
    saved = ToolOutputStore(workspace_root=context.workspace_root).read(
        session_id, large["full_result"]["read_path"], 50_000,
    )
    assert len(saved.data) == large["full_result"]["byte_count"]
    assert json.loads(saved.data) == {"text": "完整内容" * 2000, "tail": "完整结果结束"}

    before_reload = _json_tool_result(await read_page.ainvoke({"uri": opened["uri"]}))
    summary_text = before_reload["summary"]
    assert "仅列出部分元素" in summary_text
    assert "正文已截断" in summary_text
    assert "Backyard Browser Tool Test" in summary_text
    assert len(summary_text) < 7000
    apply_ref = re.search(r'\[ref=(r\d+_[0-9a-f]{16}_e\d+)\] <button[^>]*> "Apply"', summary_text)
    assert apply_ref is not None
    stale_apply_ref = apply_ref[1]
    reloaded = _json_tool_result(
        await navigate_page.ainvoke({"uri": opened["uri"], "type": "reload"})
    )
    assert reloaded["uri"] == opened["uri"]
    stale_started_at = time.monotonic()
    with pytest.raises(ToolException) as stale_error:
        await click_element.ainvoke({"uri": opened["uri"], "ref": stale_apply_ref})
    assert time.monotonic() - stale_started_at < 1
    assert isinstance(stale_error.value.__cause__, BrowserRequestError)
    assert stale_error.value.__cause__.code == "browser_stale_element_ref"
    assert "请重新调用 readPage" in str(stale_error.value)

    gateway_path = browser_plugin_gateway.http_service_url().split("?", 1)[0]
    local_service_path = gateway_path.removeprefix("http://") + "/api/browsers"
    bare_navigation = _json_tool_result(
        await navigate_page.ainvoke({"uri": opened["uri"], "type": "url", "url": local_service_path})
    )
    assert bare_navigation["url"] == f"http://{local_service_path}"

    resources_response = await integration_client.get(
        f"/api/v1/sessions/{session_id}/resources"
    )
    assert resources_response.status_code == 200
    resources = resources_response.json()["data"]["items"]
    browser_resource = next(
        resource
        for resource in resources
        if resource["kind"] == "browser" and resource["resource_id"] == page_id
    )
    assert browser_resource["status"] == "running"
    assert "cancel" in browser_resource["available_actions"]
    assert "delete" in browser_resource["available_actions"]
    assert "attach_url" not in browser_resource["metadata"]

    grant = await _grant(integration_client, page_id)
    async with websockets.connect(_browser_websocket_url(browser_plugin_gateway)) as websocket:
        await websocket.send(json.dumps({"type": "attach", "browserId": page_id, "grantToken": grant["grant_token"]}))
        attached = await _recv_ws_type(websocket, "attached")
        assert attached["browserId"] == page_id
        await websocket.send(json.dumps({"type": "detach"}))
        detached = await _recv_ws_type(websocket, "detached")
        assert detached["browserId"] == page_id

    skill_root = Path(integration_workspace_root_path) / ".bkyd" / "skills"
    assert {entry.name for entry in skill_root.iterdir() if entry.is_dir()} == {
        BROWSER_CONTROL_SKILL_NAME,
        "large-test-output",
        "test-tool-2",
    }
    skill_path = skill_root / BROWSER_CONTROL_SKILL_NAME / "SKILL.md"
    skill_text = skill_path.read_text(encoding="utf-8")
    for tool_name in [
        "listBrowserPage",
        "openBrowserPage",
        "readPage",
        "clickElement",
        "typeInPage",
        "hoverElement",
        "dragElement",
        "handleDialog",
        "navigatePage",
        "screenshotPage",
        "runPlaywrightCode",
    ]:
        assert tool_name in skill_text

    delete_response = await _delete(integration_client, page_id)
    assert delete_response.status_code == 200
    assert delete_response.json()["data"]["status"] == "deleted"

    resources_after_delete = await integration_client.get(
        f"/api/v1/sessions/{session_id}/resources"
    )
    assert resources_after_delete.status_code == 200
    assert all(
        resource["resource_id"] != page_id
        for resource in resources_after_delete.json()["data"]["items"]
    )


@pytest.mark.asyncio
async def test_playwright_timeout_recovery_allows_immediate_page_actions(
    browser_plugin_gateway: DeveloperToolsGateway,
    integration_client: httpx.AsyncClient,
    browser_context: CustomToolFactoryContext,
):
    context = browser_context
    open_page = create_open_browser_page_tool(context)
    run_playwright_code = create_run_playwright_code_tool(context)
    read_page = create_read_page_tool(context)
    screenshot_page = create_screenshot_page_tool(context)

    opened = _json_tool_result(
        await open_page.ainvoke({"url": _browser_test_data_url(), "forceNew": True})
    )
    page_id = _instance_id(opened)

    with pytest.raises(ToolException) as rejected:
        await run_playwright_code.ainvoke(
            {
                "uri": opened["uri"],
                # 等待发生在真实页面，reset 关闭旧 Page 时必须结束原执行。
                "code": "await page.evaluate(() => new Promise(() => undefined));",
                "timeoutMs": 25,
            }
        )
    timeout_result = _json_tool_result(str(rejected.value))
    assert timeout_result["status"] == "error"
    assert timeout_result["code"] == "browser_tool_timeout"
    assert timeout_result["retryable"] is True
    assert timeout_result["recovery"] == "page_reset"

    with pytest.raises(ToolException, match="browser_tab_stale"):
        await read_page.ainvoke({"uri": opened["uri"]})
    listed = _json_tool_result(await create_list_browser_page_tool(browser_context).ainvoke({"uri": opened["browser"]["uri"]}))
    replacement, = listed["browsers"][0]["tabs"]
    assert replacement["uri"] != opened["uri"]
    keyboard_result = _json_tool_result(
        await run_playwright_code.ainvoke(
            {
                "uri": replacement["uri"],
                "code": "await page.keyboard.press('r'); return await page.title();",
                "timeoutMs": 3000,
            }
        )
    )
    assert keyboard_result["result"] == "Backyard Browser Tool Test"

    summary = _json_tool_result(await read_page.ainvoke({"uri": replacement["uri"]}))
    assert "Backyard Browser Tool Test" in str(summary["summary"])

    screenshot = _json_tool_result(
        await screenshot_page.ainvoke({"uri": replacement["uri"]})
    )
    assert str(screenshot["mime_type"]) == "image/png"
    deleted = await _delete(integration_client, page_id)
    assert deleted.status_code == 200, deleted.text


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["async"])
async def test_injected_page_recovery_failure_keeps_native_cause_in_diagnostics(
    mode: str, integration_client: httpx.AsyncClient,
    browser_context: CustomToolFactoryContext, browser_runtime: WorkspaceToolRuntime,
    browser_plugin_gateway: DeveloperToolsGateway,
) -> None:
    container, _session, _invocation = browser_runtime
    created = await integration_client.post("/api/v1/resources/browsers", json={
        "session_id": browser_context.invocation_context.thread_binding.session_id,
        "thread_id": browser_context.invocation_context.thread_binding.thread_id,
        "url": "about:blank",
    })
    assert created.status_code == 200, created.text
    resource = created.json()["data"]
    browser_id = resource["resource_id"]
    root = Path(container.workspace_root)
    native_path = str(root / ".bkyd/browser-manager" / f"injected-profile-{mode}")
    reason = f"injected EACCES: {native_path}"
    # 只替换第三方 Playwright 的建页边界；超时、队列、HTTP和持久化均走产品链路。
    code = (
        f"context.newPage = async () => {{ throw new Error({json.dumps(reason)}); }};"
        "await page.evaluate(() => new Promise(() => undefined));"
    )
    transport = _browser_client(container, browser_plugin_gateway)
    with pytest.raises(BrowserRequestError) as caught:
        payload = {"code": code, "timeoutMs": 25}
        await transport._json_request(GatewayCall.POST, f"/api/browsers/{browser_id}/run", payload)
    failure = caught.value
    assert failure.status == 408
    assert failure.code == "browser_tool_timeout"
    assert failure.payload["retryable"] is True
    assert failure.payload["timeout_ms"] == 25
    assert failure.payload["recovery"] == "page_reset_failed"
    assert failure.payload["recovery_error"] == "浏览器页面重置失败: stage=reset_page"
    assert failure.payload["operation_outcome"] == "failed"
    assert str(root) not in json.dumps(failure.payload)

    # 恢复屏障失败应阻止新脚本，不把同一原生异常重新公开，也不伪报重试成功。
    command = {
        "action": "run", "expected_revision": resource["owner_revision"],
        "payload": {"code": "return 'must-not-execute';", "timeoutMs": 100},
    }
    blocked = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json=command)
    assert blocked.status_code == 500, blocked.text
    assert "stage=reset_page" in blocked.text
    assert browser_id in blocked.text
    assert str(root) not in blocked.text
    assert blocked.headers["X-Request-ID"]
    observed = (await integration_client.get(f"/api/v1/resources/{browser_id}")).json()["data"]
    assert observed["reconciliation_status"] == "verified"
    assert container.browser_resource_owner._leases.leases_for_resource(browser_id) == []
    records = json.loads((root / ".bkyd/browser-manager/browsers.json").read_text())
    record, = [item for item in records["browsers"] if item["browser_id"] == browser_id]
    assert record["last_operation"]["status"] == "failed"
    assert str(root) not in json.dumps(record)
    artifacts = TestRunContext.from_test_file(Path(__file__)).prepare().artifacts_dir
    diagnostics = _browser_plugin_log(browser_plugin_gateway)
    assert "[browser-runtime] 页面超时恢复失败" in diagnostics
    assert reason in diagnostics
    (artifacts / f"timeout-recovery-failure-{mode}-{time.time_ns()}.json").write_text(json.dumps({
        "transport_payload": failure.payload, "api_status": blocked.status_code,
        "api_body": blocked.json(), "request_id": blocked.headers["X-Request-ID"],
        "owner_projection": observed, "node_record": record,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    # reset 失败时旧页面仍持有 evaluate；由正式管理停止先关闭 context，核实后再删除。
    stopped = await integration_client.post(f"/api/v1/resources/{browser_id}/stop", json={
        "expected_revision": observed["owner_revision"],
    })
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["data"]["status"] == "closed"
    assert stopped.json()["data"]["reconciliation_status"] == "verified"
    deleted = await _delete(integration_client, browser_id)
    assert deleted.status_code == 200, deleted.text


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["async"])
async def test_injected_registration_failure_shares_safe_http_state_and_record(
    mode: str, integration_client: httpx.AsyncClient,
    browser_context: CustomToolFactoryContext, browser_runtime: WorkspaceToolRuntime,
    browser_plugin_gateway: DeveloperToolsGateway,
) -> None:
    container, _session, _invocation = browser_runtime
    created = await integration_client.post("/api/v1/resources/browsers", json={
        "session_id": browser_context.invocation_context.thread_binding.session_id,
        "thread_id": browser_context.invocation_context.thread_binding.thread_id,
        "url": "about:blank",
    })
    assert created.status_code == 200, created.text
    resource = created.json()["data"]
    browser_id = resource["resource_id"]
    root = Path(container.workspace_root)
    reason = f"injected EACCES: {root / '.bkyd/browser-manager/native-profile'}"
    transport = _browser_client(container, browser_plugin_gateway)
    # 通过脚本入口仅替换第三方CDP连接创建；真实注册、事件、HTTP与落盘保持产品实现。
    installed = await transport.perform(browser_id, "run", {"tab_id": resource["metadata"]["active_page_id"], "code": (
        "context.__testOriginalNewCDPSession = context.newCDPSession.bind(context);"
        f"context.newCDPSession = async () => {{ throw new Error({json.dumps(reason)}); }};"
        "return 'installed';"
    )}, actor="agent")
    assert installed["result"] == "installed"
    grant = await _grant(integration_client, browser_id)
    states: list[dict[str, object]] = []
    async with websockets.connect(_browser_websocket_url(browser_plugin_gateway)) as websocket:
        await websocket.send(json.dumps({"type": "attach", "browserId": browser_id, "grantToken": grant["grant_token"]}))
        assert (await _recv_ws_type(websocket, "attached"))["browserId"] == browser_id
        with pytest.raises(BrowserRequestError) as caught:
            payload = {"type": "new_tab", "url": "about:blank"}
            await transport._json_request(GatewayCall.POST, f"/api/browsers/{browser_id}/navigate", payload)
        failure = caught.value
        assert failure.status == 500
        assert "stage=register_page" in str(failure)
        assert browser_id in str(failure)
        assert failure.payload["operation_outcome"] == "failed"
        assert str(root) not in json.dumps(failure.payload)
        async with asyncio.timeout(8):
            while True:
                state = (await _recv_ws_type(websocket, "state"))["state"]
                states.append(state)
                if "stage=register_page" in str(state.get("error_message")):
                    break
        assert all(str(root) not in json.dumps(state) for state in states)
        assert state["status"] == "running"
        assert len(state["pages"]) == 1
        command = {
            "action": "navigate", "payload": payload,
            "expected_revision": resource["owner_revision"],
        }
        api_failure = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json=command)
        assert api_failure.status_code == 500, api_failure.text
        assert "stage=register_page" in api_failure.text
        assert str(root) not in api_failure.text
        assert api_failure.headers["X-Request-ID"]
        await websocket.send(json.dumps({"type": "detach"}))
        assert (await _recv_ws_type(websocket, "detached"))["browserId"] == browser_id

    observed = (await integration_client.get(f"/api/v1/resources/{browser_id}")).json()["data"]
    assert observed["reconciliation_status"] == "verified"
    assert container.browser_resource_owner._leases.leases_for_resource(browser_id) == []
    records = json.loads((root / ".bkyd/browser-manager/browsers.json").read_text())
    record, = [item for item in records["browsers"] if item["browser_id"] == browser_id]
    assert "stage=register_page" in record["error_message"]
    assert record["last_operation"]["status"] == "failed"
    assert str(root) not in json.dumps(record)
    restored = await transport.perform(browser_id, "run", {"tab_id": resource["metadata"]["active_page_id"], "code": (
        "context.newCDPSession = context.__testOriginalNewCDPSession;"
        "delete context.__testOriginalNewCDPSession; return 'restored';"
    )}, actor="agent")
    assert restored["result"] == "restored"
    retried = await transport.perform(browser_id, "navigate", payload, actor="agent")
    assert retried["created_page_id"] != resource["metadata"]["active_page_id"]
    assert len(retried["browser"]["pages"]) == 2
    artifacts = TestRunContext.from_test_file(Path(__file__)).prepare().artifacts_dir
    diagnostics = _browser_plugin_log(browser_plugin_gateway)
    assert "[browser-session] 注册浏览器标签页失败" in diagnostics
    assert reason in diagnostics
    (artifacts / f"registration-failure-{mode}-{time.time_ns()}.json").write_text(json.dumps({
        "transport_payload": failure.payload, "states": states,
        "api_body": api_failure.json(), "request_id": api_failure.headers["X-Request-ID"],
        "owner_projection": observed, "node_record": record, "retried": retried,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    deleted = await _delete(integration_client, browser_id)
    assert deleted.status_code == 200, deleted.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("stage", "mode"), [
    ("create_page", "async"), ("close_page", "api"),
    ("Page.stopLoading", "websocket"), ("目录准备", "websocket"),
])
async def test_page_control_failure_keeps_native_details_in_diagnostics(
    stage: str, mode: str, integration_client: httpx.AsyncClient, browser_context: CustomToolFactoryContext,
    browser_runtime: WorkspaceToolRuntime, browser_plugin_gateway: DeveloperToolsGateway,
) -> None:
    container, _session, _invocation = browser_runtime
    created = await integration_client.post("/api/v1/resources/browsers", json={
        "session_id": browser_context.invocation_context.thread_binding.session_id,
        "thread_id": browser_context.invocation_context.thread_binding.thread_id,
        "url": "about:blank",
    })
    assert created.status_code == 200, created.text
    resource = created.json()["data"]
    browser_id = resource["resource_id"]
    transport = _browser_client(container, browser_plugin_gateway)
    prepared = await transport.perform(browser_id, "navigate", {"type": "new_tab", "url": "about:blank"}, actor="agent")
    page_id = prepared["created_page_id"]
    root = Path(container.workspace_root)
    reason = f"injected EACCES: {root / '.bkyd/browser-manager/private-page-control-profile'}"
    failure = f"throw Object.assign(new Error({json.dumps(reason)}), {{code: 'EACCES'}});"
    captures = root / ".bkyd/browser-manager/captures"
    pending = captures / ".pending"
    if stage == "目录准备":
        captures.mkdir(exist_ok=True)
        if pending.is_dir():
            pending.rmdir()
        pending.write_bytes(b"directory-conflict")
        reason = str(pending)
    elif stage == "create_page":
        code = "const original = context.newPage; context.newPage = async function (...args) { context.newPage = original; " + failure + " };"
    elif stage == "close_page":
        code = "const original = page.close; page.close = async function (...args) { page.close = original; " + failure + " };"
    else:
        code = (
            "const cdp = await context.newCDPSession(page); const proto = Object.getPrototypeOf(cdp);"
            " const original = proto.send; await cdp.detach(); proto.send = async function (method, params) {"
            f" if (method === '{stage}') {{ proto.send = original; {failure} }}"
            " return await original.call(this, method, params); };"
        )
    navigation = {"type": "new_tab", "url": "about:blank"} if stage == "create_page" else {"type": "close_tab", "tab_id": page_id}
    api_command = {"action": "navigate", "payload": navigation, "expected_revision": resource["owner_revision"]}
    ws_command = {"type": "command", "name": "stop", "browserId": browser_id}
    grant = await _grant(integration_client, browser_id)
    async with websockets.connect(_browser_websocket_url(browser_plugin_gateway)) as websocket:
        await websocket.send(json.dumps({"type": "attach", "browserId": browser_id, "grantToken": grant["grant_token"]}))
        assert (await _recv_ws_type(websocket, "attached"))["browserId"] == browser_id
        if stage == "目录准备":
            # 所见截图只保存客户端已确认的帧，不重新请求 CDP 截图。
            async with asyncio.timeout(8):
                while isinstance(raw := await websocket.recv(), str):
                    assert json.loads(raw)["type"] != "error", raw
            offset = 4 + int.from_bytes(raw[:4], "big")
            frame = json.loads(raw[4:offset])
            assert frame["pageId"] == page_id
            jpeg = raw[offset:]
            await websocket.send(json.dumps({"type": "frameAck", "browserId": browser_id, "frameId": frame["frameId"], "displayed": True}))
            ws_command = {"type": "captureScreenshot", "browserId": browser_id, "pageId": page_id, "frameId": frame["frameId"]}
        else:
            await transport.perform(browser_id, "run", {"tab_id": page_id, "code": code}, actor="agent")
        if mode == "async":
            with pytest.raises(BrowserRequestError) as caught:
                await transport.perform(browser_id, "navigate", navigation, actor="agent")
            assert caught.value.code == "EACCES"
            assert caught.value.status == 500
            receipt = caught.value.payload
        elif mode == "api":
            response = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json=api_command)
            assert response.status_code == 500, response.text
            assert response.headers["X-Request-ID"] == response.json()["request_id"]
            receipt = response.json()
        else:
            await websocket.send(json.dumps(ws_command))
            receipt = await _recv_ws_type(websocket, "error")
            if stage == "目录准备":
                assert receipt.get("code") in {"EEXIST", "ENOTDIR", "EPERM"}, receipt
                assert pending.read_bytes() == b"directory-conflict"
                pending.unlink()
            else:
                assert receipt["code"] == "EACCES"
        assert f"stage={stage}" in json.dumps(receipt, ensure_ascii=False)
        assert str(root) not in json.dumps(receipt)
        state = await transport.get_resource(browser_id)
        assert state["status"] == "running"
        assert state["reconciliation_status"] == "verified"
        assert state["active_page_id"] == page_id
        assert len(state["pages"]) == 2
        assert state["last_operation"]["status"] == "failed"
        if stage == "目录准备":
            # 并发截图不立即落盘；通过原控制入口发布状态，不替换失败操作事实。
            await transport.perform(browser_id, "resource-policy", {"policy": "keep_alive" if state["resource_policy"] == "automatic" else "automatic"}, actor="agent")
        records = json.loads((root / ".bkyd/browser-manager/browsers.json").read_text())
        record, = [item for item in records["browsers"] if item["browser_id"] == browser_id]
        assert record["last_operation"]["operation_id"] == state["last_operation"]["operation_id"]
        assert f"stage={stage}" in record["last_operation"]["error"]
        assert str(root) not in json.dumps(record)
        if mode == "websocket":
            await websocket.send(json.dumps(ws_command))
            retried = await _recv_ws_type(websocket, "screenshotResult" if stage == "目录准备" else "commandResult")
            if stage == "目录准备":
                capture = retried["capture"]
                assert capture["mediaType"] == "image/jpeg" and capture["bytes"] == len(jpeg)
                assert (captures / capture["id"]).read_bytes() == jpeg
                assert capture["uri"].endswith("/resources/browser-captures/" + capture["id"])
        else:
            retried = await transport.perform(browser_id, "navigate", navigation, actor="agent")
            assert retried["operation"]["status"] == "completed"
            assert len(retried["browser"]["pages"]) == (3 if stage == "create_page" else 1)
        await websocket.send(json.dumps({"type": "detach"}))
        assert (await _recv_ws_type(websocket, "detached"))["browserId"] == browser_id
    observed = (await integration_client.get(f"/api/v1/resources/{browser_id}")).json()["data"]
    assert observed["reconciliation_status"] == "verified"
    assert container.browser_resource_owner._leases.leases_for_resource(browser_id) == []
    artifacts = TestRunContext.from_test_file(Path(__file__)).prepare().artifacts_dir
    assert reason in _browser_plugin_log(browser_plugin_gateway)
    (artifacts / f"page-control-failure-{stage}-{mode}-{time.time_ns()}.json").write_text(json.dumps({
        "receipt": receipt, "node_record": record, "owner_projection": observed, "retried": retried,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    deleted = await _delete(integration_client, browser_id)
    assert deleted.status_code == 200, deleted.text


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["stream", "close", "stream_close"])
async def test_artifact_stream_and_close_failures_keep_server_available(
    mode: str, integration_client: httpx.AsyncClient, browser_context: CustomToolFactoryContext,
    browser_plugin_gateway: DeveloperToolsGateway, browser_runtime: WorkspaceToolRuntime,
) -> None:
    container, _session, _invocation = browser_runtime
    created = await integration_client.post("/api/v1/resources/browsers", json={
        "session_id": browser_context.invocation_context.thread_binding.session_id,
        "thread_id": browser_context.invocation_context.thread_binding.thread_id, "url": "about:blank",
    })
    assert created.status_code == 200, created.text
    resource = created.json()["data"]
    browser_id = resource["resource_id"]
    saved = _json_tool_result(await create_screenshot_page_tool(browser_context).ainvoke({"uri": _tab_uri(resource)}))
    artifact_id, route = _screenshot_http_parts(saved, browser_id)
    root = Path(container.workspace_root)
    file = root / ".bkyd/browser-manager/screenshots" / f"{browser_id}-{artifact_id}.png"
    expected = file.read_bytes()
    transport = _browser_client(container, browser_plugin_gateway)
    # 一次性注入文件句柄/流故障；HTTP、pipeline、响应销毁及真实句柄关闭均走产品链路。
    await transport.perform(browser_id, "run", {"tab_id": resource["metadata"]["active_page_id"], "code": f"""
const fs = (await import('node:fs')).default;
const {{syncBuiltinESMExports}} = await import('node:module');
const {{Readable}} = await import('node:stream');
const originalOpen = fs.promises.open;
context.__artifactOriginalOpen = originalOpen;
fs.promises.open = async (...args) => {{
  if (args[0] !== {json.dumps(str(file))}) return originalOpen(...args);
  fs.promises.open = originalOpen; syncBuiltinESMExports();
  const handle = await originalOpen(...args);
  if ({json.dumps(mode)}.startsWith('stream')) {{
    handle.createReadStream = () => Readable.from((async function* () {{
      yield Buffer.from('partial');
      await new Promise(resolve => setTimeout(resolve, 25));
      throw Object.assign(new Error('injected stream EIO ' + args[0]), {{code: 'EIO'}});
    }})());
  }}
  const originalClose = handle.close.bind(handle);
  handle.close = async () => {{
    await originalClose();
    console.error('artifact-test-original-handle-closed', {json.dumps(artifact_id)});
    if ({json.dumps(mode)}.includes('close')) throw Object.assign(
      new Error('injected close EBADF ' + args[0]), {{code: 'EBADF'}});
  }};
  return handle;
}};
syncBuiltinESMExports(); return 'armed';
"""}, actor="agent")
    try:
        if mode.startswith("stream"):
            with pytest.raises(httpx.RemoteProtocolError):
                await _browser_http_get(browser_plugin_gateway, route)
        else:
            completed = await _browser_http_get(browser_plugin_gateway, route)
            assert completed.status_code == 200 and completed.content == expected
        deadline = time.monotonic() + 8
        while True:
            diagnostics = _browser_plugin_log(browser_plugin_gateway)
            marker = f"读取浏览器产物失败: browser_id={browser_id}, artifact_id={artifact_id}, kind=screenshot, stage="
            stage, code = ("stream", "EIO") if mode.startswith("stream") else ("close", "EBADF")
            if marker + f"{stage}, code={code}" in diagnostics:
                break
            assert time.monotonic() < deadline, "未收到流/关闭失败诊断"
            await asyncio.sleep(0.05)
        assert f"artifact-test-original-handle-closed {artifact_id}" in diagnostics
        assert "[browser-backend] 响应开始后传输失败" in diagnostics
        if mode.startswith("stream"):
            assert "injected stream EIO " + str(file) in diagnostics
        if "close" in mode:
            assert "injected close EBADF " + str(file) in diagnostics
        if mode == "stream_close":
            assert "AggregateError: 产物读取及关闭失败" in diagnostics
        retried = await _browser_http_get(browser_plugin_gateway, route)
        assert retried.status_code == 200 and retried.content == expected
        assert (await transport.get_resource(browser_id))["reconciliation_status"] == "verified"
    finally:
        await transport.perform(browser_id, "run", {"tab_id": resource["metadata"]["active_page_id"], "code": """
const fs = (await import('node:fs')).default;
fs.promises.open = context.__artifactOriginalOpen;
delete context.__artifactOriginalOpen;
(await import('node:module')).syncBuiltinESMExports(); return 'restored';
"""}, actor="agent")
        deleted = await _delete(integration_client, browser_id)
        assert deleted.status_code == 200, deleted.text


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["screenshot", "download"])
async def test_browser_artifact_read_failure_reports_identity_and_allows_retry(
    kind: str, integration_client: httpx.AsyncClient, browser_context: CustomToolFactoryContext,
    browser_plugin_gateway: DeveloperToolsGateway, browser_runtime: WorkspaceToolRuntime,
) -> None:
    container, _session, _invocation = browser_runtime
    created = await integration_client.post("/api/v1/resources/browsers", json={
        "session_id": browser_context.invocation_context.thread_binding.session_id,
        "thread_id": browser_context.invocation_context.thread_binding.thread_id, "url": "about:blank",
    })
    assert created.status_code == 200, created.text
    resource = created.json()["data"]
    browser_id = resource["resource_id"]
    root = Path(container.workspace_root)
    transport = _browser_client(container, browser_plugin_gateway)
    if kind == "screenshot":
        saved = _json_tool_result(await create_screenshot_page_tool(browser_context).ainvoke({"uri": _tab_uri(resource)}))
        artifact_id, route = _screenshot_http_parts(saved, browser_id)
        file = root / ".bkyd/browser-manager/screenshots" / f"{browser_id}-{artifact_id}.png"
        expected_type = "image/png"
    else:
        await transport.perform(browser_id, "run", {"tab_id": resource["metadata"]["active_page_id"], "code": """
const started = page.waitForEvent('download');
await page.evaluate(() => {
  const anchor = document.createElement('a');
  anchor.href = URL.createObjectURL(new Blob(['真实下载正文'], {type: 'text/plain'}));
  anchor.download = '下载 文件.txt'; anchor.click();
});
await started;
"""}, actor="agent")
        deadline = time.monotonic() + 10
        while True:
            state = await transport.get_resource(browser_id)
            if state.get("downloads"):
                break
            assert time.monotonic() < deadline, "真实下载未完成"
            await asyncio.sleep(0.05)
        saved, = state["downloads"]
        artifact_id = saved["download_id"]
        file = root / ".bkyd/browser-manager/downloads" / browser_id / f"{artifact_id}-{saved['filename']}"
        route = f"/api/browsers/{browser_id}/downloads/{artifact_id}"
        expected_type = "application/octet-stream"
    expected = file.read_bytes()
    if kind == "screenshot":
        assert expected.startswith(b"\x89PNG")
    else:
        assert expected.decode() == "真实下载正文"
    state_file = root / ".bkyd/browser-manager/browsers.json"
    state_before = state_file.read_bytes()
    receipts: list[dict[str, object]] = []
    for mode, status, code in [
        ("parent_file", 500, "ENOTDIR"), ("missing", 404, "browser_artifact_not_found"),
        ("directory", 500, "EISDIR"), ("permission", 500, "EACCES"),
    ]:
        if mode == "permission" and os.name == "nt":
            continue  # Windows权限失败由目标ACL验收，不用chmod冒充。
        if mode == "missing":
            file.unlink()
        elif mode == "parent_file":
            parked = file.parent.with_name(f"{file.parent.name}-artifact-read-backup")
            file.parent.rename(parked)
            file.parent.write_bytes(b"not-a-directory")
        elif mode == "directory":
            file.unlink()
            file.mkdir()
        else:
            file.chmod(0)
        try:
            failed = await _browser_http_get(browser_plugin_gateway, route)
            assert failed.status_code == status, failed.text
            receipt = failed.json()
            assert receipt["code"] == code
            assert f"browser_id={browser_id}" in receipt["error"]
            assert f"artifact_id={artifact_id}" in receipt["error"]
            assert f"kind={kind}" in receipt["error"]
            assert str(root) not in failed.text
            assert state_file.read_bytes() == state_before
            receipts.append(receipt)
        finally:
            if mode == "missing":
                file.write_bytes(expected)
            elif mode == "parent_file":
                file.parent.unlink()
                parked.rename(file.parent)
            elif mode == "directory":
                file.rmdir()
                file.write_bytes(expected)
            else:
                file.chmod(0o600)
        recovered = await _browser_http_get(browser_plugin_gateway, route)
        assert recovered.status_code == 200, recovered.text
        assert recovered.content == expected
        assert recovered.headers["content-type"] == expected_type
        if kind == "download":
            assert recovered.headers["content-disposition"] == "attachment; filename*=UTF-8''" + quote(saved["filename"], safe="")
    artifacts = TestRunContext.from_test_file(Path(__file__)).prepare().artifacts_dir
    diagnostics = _browser_plugin_log(browser_plugin_gateway)
    assert str(file) in diagnostics and "ENOTDIR" in diagnostics
    assert (await transport.get_resource(browser_id))["reconciliation_status"] == "verified"
    (artifacts / f"artifact-read-failure-{kind}-{time.time_ns()}.json").write_text(json.dumps({
        "receipts": receipts, "artifact_id": artifact_id, "byte_length": len(expected),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    deleted = await _delete(integration_client, browser_id)
    assert deleted.status_code == 200, deleted.text


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["async"])
async def test_summary_failure_keeps_native_details_out_of_receipts_and_recovery(
    mode: str, integration_client: httpx.AsyncClient, browser_context: CustomToolFactoryContext,
    browser_runtime: WorkspaceToolRuntime, browser_plugin_gateway: DeveloperToolsGateway,
) -> None:
    container, _session, _invocation = browser_runtime
    created = await integration_client.post("/api/v1/resources/browsers", json={
        "session_id": browser_context.invocation_context.thread_binding.session_id,
        "thread_id": browser_context.invocation_context.thread_binding.thread_id,
        "url": "about:blank",
    })
    assert created.status_code == 200, created.text
    resource = created.json()["data"]
    browser_id = resource["resource_id"]
    root = Path(container.workspace_root)
    reason = f"page.evaluate: EACCES {root / '.bkyd/browser-manager/private-summary'}"
    transport = _browser_client(container, browser_plugin_gateway)
    # 仅令真实页面的摘要采集失败；操作接纳、HTTP回执、owner投影和恢复写入均由产品完成。
    installed = await transport.perform(browser_id, "run", {"tab_id": resource["metadata"]["active_page_id"], "code": (
        "await page.setContent('<title>摘要重试</title><button>读取标记</button>');"
        "page.__summaryOriginalEvaluate = page.evaluate;"
        "page.evaluate = async function (...args) {"
        " if (args[1]?.maxElements) {"
        f" throw Object.assign(new Error({json.dumps(reason)}), {{code: 'EACCES', statusCode: 503}}); }}"
        " return page.__summaryOriginalEvaluate.apply(this, args); }; return 'installed';"
    )}, actor="agent")
    assert installed["result"] == "installed"
    with pytest.raises(BrowserRequestError) as caught:
        path = f"/api/browsers/{browser_id}/read"
        await transport._json_request(GatewayCall.GET, path)
    failure = caught.value
    assert failure.status == 503 and failure.code == "EACCES"
    assert failure.payload["operation_outcome"] == "failed"
    assert "stage=read_summary" in str(failure)
    assert f"page_id={resource['metadata']['active_page_id']}" in str(failure)
    assert str(root) not in json.dumps(failure.payload)
    receipt_state = failure.payload["browser"]
    assert receipt_state["last_operation"]["status"] == "failed"
    assert receipt_state["last_operation"]["error"] == failure.payload["error"]
    command = {
        "action": "read", "payload": {}, "expected_revision": resource["owner_revision"],
    }
    api_failure = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json=command)
    assert api_failure.status_code == 503, api_failure.text
    assert "stage=read_summary" in api_failure.text and str(root) not in api_failure.text
    assert api_failure.headers["X-Request-ID"]
    with pytest.raises(ToolException) as tool_failure:
        await create_read_page_tool(browser_context).ainvoke({"uri": _tab_uri(resource)})
    assert json.loads(str(tool_failure.value))["code"] == "EACCES"
    assert "stage=read_summary" in str(tool_failure.value) and str(root) not in str(tool_failure.value)
    observed = (await integration_client.get(f"/api/v1/resources/{browser_id}")).json()["data"]
    assert observed["reconciliation_status"] == "verified"
    assert str(root) not in json.dumps(observed)
    assert container.browser_resource_owner._leases.leases_for_resource(browser_id) == []
    # read为非可见操作；由既有策略写入入口保存当前恢复事实，不替产品手写记录。
    await transport.perform(browser_id, "resource-policy", {"policy": "keep_alive"}, actor="user:http")
    saved = json.loads((root / ".bkyd/browser-manager/browsers.json").read_text())
    record, = [item for item in saved["browsers"] if item["browser_id"] == browser_id]
    assert record["last_operation"]["status"] == "failed"
    assert record["last_operation"]["error"] == failure.payload["error"]
    assert str(root) not in json.dumps(record)
    restored = await transport.perform(browser_id, "run", {"tab_id": resource["metadata"]["active_page_id"], "code": (
        "page.evaluate = page.__summaryOriginalEvaluate; delete page.__summaryOriginalEvaluate; return 'restored';"
    )}, actor="agent")
    assert restored["result"] == "restored"
    retried = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json=command)
    assert retried.status_code == 200, retried.text
    assert "读取标记" in retried.json()["data"]["summary"]
    assert retried.json()["data"]["browser"]["metadata"]["last_operation"]["status"] == "completed"
    artifacts = TestRunContext.from_test_file(Path(__file__)).prepare().artifacts_dir
    diagnostics = _browser_plugin_log(browser_plugin_gateway)
    assert reason in diagnostics and "stage: 'read_summary'" in diagnostics
    (artifacts / f"summary-failure-{mode}-{time.time_ns()}.json").write_text(json.dumps({
        "transport_receipt": failure.payload, "api_body": api_failure.json(),
        "owner_projection": observed, "node_record": record, "retried": retried.json(),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    deleted = await _delete(integration_client, browser_id)
    assert deleted.status_code == 200, deleted.text


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["read_clipboard", "find_text"])
async def test_text_query_failure_keeps_native_details_in_diagnostics_and_allows_retry(
    stage: str, integration_client: httpx.AsyncClient, browser_context: CustomToolFactoryContext,
    browser_runtime: WorkspaceToolRuntime, browser_plugin_gateway: DeveloperToolsGateway,
) -> None:
    container, _session, _invocation = browser_runtime
    created = await integration_client.post("/api/v1/resources/browsers", json={
        "session_id": browser_context.invocation_context.thread_binding.session_id,
        "thread_id": browser_context.invocation_context.thread_binding.thread_id,
        "url": "about:blank",
    })
    assert created.status_code == 200, created.text
    resource = created.json()["data"]
    browser_id = resource["resource_id"]
    root = Path(container.workspace_root)
    reason = f"injected EACCES: {root / '.bkyd/browser-manager/private-text-query'}"
    transport = _browser_client(container, browser_plugin_gateway)
    await transport.perform(browser_id, "run", {"tab_id": resource["metadata"]["active_page_id"], "code": """
await page.setContent('<title>文本查询</title><input id="text" value="clipboard marker"><p>find marker</p>');
await page.locator('#text').focus();
await page.locator('#text').evaluate((input) => input.select());
"""}, actor="agent")
    grant = await _grant(integration_client, browser_id)
    async with websockets.connect(_browser_websocket_url(browser_plugin_gateway)) as websocket:
        await websocket.send(json.dumps({"type": "attach", "browserId": browser_id, "grantToken": grant["grant_token"]}))
        assert (await _recv_ws_type(websocket, "attached"))["browserId"] == browser_id
        # 原生采集只失败一次，原方法在抛错前恢复；不替产品写操作或恢复记录。
        await transport.perform(browser_id, "run", {"tab_id": resource["metadata"]["active_page_id"], "code": (
            "const original = page.evaluate; page.evaluate = async function (...args) {"
            f" page.evaluate = original; throw Object.assign(new Error({json.dumps(reason)}), {{code: 'EACCES'}}); }};"
        )}, actor="agent")
        request = {"type": "readClipboard", "browserId": browser_id} if stage == "read_clipboard" else {
            "type": "command", "name": "find", "query": "find marker", "browserId": browser_id,
        }
        await websocket.send(json.dumps(request))
        receipt = await _recv_ws_type(websocket, "error")
        assert receipt["code"] == "EACCES"
        assert f"stage={stage}" in receipt["message"]
        assert f"page_id={resource['metadata']['active_page_id']}" in receipt["message"]
        assert str(root) not in json.dumps(receipt)
        state = await transport.get_resource(browser_id)
        assert state["reconciliation_status"] == "verified" and state["status"] == "running"
        assert state["last_operation"]["status"] == "failed"
        assert f"stage={stage}" in state["last_operation"]["error"]
        assert str(root) not in json.dumps(state)
        # clipboard是非可见交互，使用原policy writer验证其失败记录的序列化界限。
        await transport.perform(browser_id, "resource-policy", {"policy": "keep_alive" if state["resource_policy"] == "automatic" else "automatic"}, actor="agent")
        saved = json.loads((root / ".bkyd/browser-manager/browsers.json").read_text())
        record, = [item for item in saved["browsers"] if item["browser_id"] == browser_id]
        assert record["last_operation"] == state["last_operation"]
        assert str(root) not in json.dumps(record)
        await websocket.send(json.dumps(request))
        retried = await _recv_ws_type(websocket, "clipboardText" if stage == "read_clipboard" else "commandResult")
        if stage == "read_clipboard":
            assert retried["text"] == "clipboard marker"
        else:
            assert retried["state"]["find_found"] is True
            assert retried["state"]["find_query"] == "find marker"
        await websocket.send(json.dumps({"type": "detach"}))
        assert (await _recv_ws_type(websocket, "detached"))["browserId"] == browser_id
    observed = (await integration_client.get(f"/api/v1/resources/{browser_id}")).json()["data"]
    assert observed["reconciliation_status"] == "verified"
    assert str(root) not in json.dumps(observed)
    assert container.browser_resource_owner._leases.leases_for_resource(browser_id) == []
    artifacts = TestRunContext.from_test_file(Path(__file__)).prepare().artifacts_dir
    diagnostics = _browser_plugin_log(browser_plugin_gateway)
    assert reason in diagnostics and f"stage={stage}" in diagnostics
    (artifacts / f"text-query-failure-{stage}-{time.time_ns()}.json").write_text(json.dumps({
        "receipt": receipt, "node_record": record, "owner_projection": observed, "retried": retried,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    deleted = await _delete(integration_client, browser_id)
    assert deleted.status_code == 200, deleted.text


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["debug_dom", "debug_sources", "debug_title"])
async def test_debug_snapshot_failure_keeps_native_details_in_diagnostics_and_allows_retry(
    stage: str, integration_client: httpx.AsyncClient, browser_context: CustomToolFactoryContext,
    browser_runtime: WorkspaceToolRuntime, browser_plugin_gateway: DeveloperToolsGateway,
) -> None:
    container, _session, _invocation = browser_runtime
    created = await integration_client.post("/api/v1/resources/browsers", json={
        "session_id": browser_context.invocation_context.thread_binding.session_id,
        "thread_id": browser_context.invocation_context.thread_binding.thread_id,
        "url": "about:blank",
    })
    assert created.status_code == 200, created.text
    resource = created.json()["data"]
    browser_id = resource["resource_id"]
    root = Path(container.workspace_root)
    reason = f"injected EACCES: {root / '.bkyd/browser-manager/private-debug-profile'}"
    transport = _browser_client(container, browser_plugin_gateway)
    grant = await _grant(integration_client, browser_id)
    async with websockets.connect(_browser_websocket_url(browser_plugin_gateway)) as websocket:
        await websocket.send(json.dumps({"type": "attach", "browserId": browser_id, "grantToken": grant["grant_token"]}))
        assert (await _recv_ws_type(websocket, "attached"))["browserId"] == browser_id
        # 只让真实Playwright采集调用失败一次；不替产品写快照、operation或持久状态。
        method = "title" if stage == "debug_title" else "evaluate"
        fail_at = 1 if stage == "debug_dom" else 2
        await transport.perform(browser_id, "run", {"tab_id": resource["metadata"]["active_page_id"], "code": (
            f"const original = page.{method}; let count = 0;"
            f" page.{method} = async function (...args) {{ if (++count === {fail_at}) {{"
            f" page.{method} = original; throw Object.assign(new Error({json.dumps(reason)}), {{code: 'EACCES'}}); }}"
            " return await original.apply(this, args); };"
        )}, actor="agent")
        await websocket.send(json.dumps({"type": "debugSnapshot", "browserId": browser_id}))
        receipt = await _recv_ws_type(websocket, "error")
        assert receipt["code"] == "EACCES"
        assert f"stage={stage}" in receipt["message"]
        assert f"page_id={resource['metadata']['active_page_id']}" in receipt["message"]
        assert str(root) not in json.dumps(receipt)
        state = await transport.get_resource(browser_id)
        assert state["reconciliation_status"] == "verified" and state["status"] == "running"
        assert state["last_operation"]["action"] == "debug-snapshot"
        assert state["last_operation"]["status"] == "failed"
        assert f"stage={stage}" in state["last_operation"]["error"]
        assert str(root) not in json.dumps(state)
        # 非排队的原policy入口发布当前操作事实，不能用手工落盘替代产品writer。
        await transport.perform(browser_id, "resource-policy", {"policy": "keep_alive" if state["resource_policy"] == "automatic" else "automatic"}, actor="agent")
        saved = json.loads((root / ".bkyd/browser-manager/browsers.json").read_text())
        record, = [item for item in saved["browsers"] if item["browser_id"] == browser_id]
        assert record["last_operation"] == state["last_operation"]
        assert str(root) not in json.dumps(record)
        await websocket.send(json.dumps({"type": "debugSnapshot", "browserId": browser_id}))
        retried = await _recv_ws_type(websocket, "debugSnapshot")
        assert retried["data"]["page_id"] == state["active_page_id"]
        assert retried["data"]["url"] == "about:blank"
        assert retried["data"]["elements"]["tag"] == "html"
        assert isinstance(retried["data"]["sources"], list)
        await websocket.send(json.dumps({"type": "detach"}))
        assert (await _recv_ws_type(websocket, "detached"))["browserId"] == browser_id
    observed = (await integration_client.get(f"/api/v1/resources/{browser_id}")).json()["data"]
    assert observed["reconciliation_status"] == "verified"
    assert str(root) not in json.dumps(observed)
    assert container.browser_resource_owner._leases.leases_for_resource(browser_id) == []
    artifacts = TestRunContext.from_test_file(Path(__file__)).prepare().artifacts_dir
    diagnostics = _browser_plugin_log(browser_plugin_gateway)
    assert reason in diagnostics and f"stage={stage}" in diagnostics
    (artifacts / f"debug-snapshot-failure-{stage}-{time.time_ns()}.json").write_text(json.dumps({
        "receipt": receipt, "node_record": record, "owner_projection": observed, "retried": retried,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    deleted = await _delete(integration_client, browser_id)
    assert deleted.status_code == 200, deleted.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "mode", "arguments"), [
    ("dismiss", "async", {"acceptModal": False}),
    ("accept", "async", {}),
    ("accept", "tool", {"promptText": "重试后的输入"}),
    ("dismiss", "api", {"acceptModal": False}),
])
async def test_dialog_failure_keeps_native_details_in_diagnostics_and_allows_retry(
    method: str, mode: str, arguments: dict[str, object], integration_client: httpx.AsyncClient,
    browser_context: CustomToolFactoryContext, browser_runtime: WorkspaceToolRuntime,
    browser_plugin_gateway: DeveloperToolsGateway,
) -> None:
    container, _session, _invocation = browser_runtime
    created = await integration_client.post("/api/v1/resources/browsers", json={
        "session_id": browser_context.invocation_context.thread_binding.session_id,
        "thread_id": browser_context.invocation_context.thread_binding.thread_id,
        "url": "about:blank",
    })
    assert created.status_code == 200, created.text
    resource = created.json()["data"]
    browser_id = resource["resource_id"]
    tab_id = resource["metadata"]["active_page_id"]
    root = Path(container.workspace_root)
    reason = f"injected EACCES: {root / '.bkyd/browser-manager/private-dialog-profile'}"
    transport = _browser_client(container, browser_plugin_gateway)
    # 由真实页面生成对话框；仅第三方 accept/dismiss 方法一次失败，不替产品写 pending 状态。
    opened = await transport.perform(browser_id, "run", {"tab_id": tab_id, "code": (
        "page.once('dialog', dialog => {"
        f" const original = dialog.{method}; dialog.{method} = async function (...args) {{"
        f" this.{method} = original; throw Object.assign(new Error({json.dumps(reason)}), {{code: 'EACCES'}}); }};"
        " }); await page.evaluate(() => { window.dialogResult = window.prompt('原生提示', '原输入'); });"
    )}, actor="agent")
    assert opened["browser"]["pending_dialog"]["message"] == "原生提示"
    page_id = opened["browser"]["active_page_id"]
    handle_dialog = create_handle_dialog_tool(browser_context)
    if mode == "api":
        failed = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json={
            "expected_revision": resource["owner_revision"],
            "action": "dialog", "payload": arguments,
        })
        assert failed.status_code == 500, failed.text
        assert failed.headers["X-Request-ID"] == failed.json()["request_id"]
        receipt = failed.json()
    else:
        with pytest.raises(ToolException if mode == "tool" else BrowserRequestError) as caught:
            if mode == "async":
                await transport.perform(browser_id, "dialog", {"tab_id": tab_id, **arguments}, actor="agent")
            else:
                await handle_dialog.ainvoke({"uri": _tab_uri(resource), **arguments})
        error = caught.value.__cause__ if mode == "tool" else caught.value
        assert isinstance(error, BrowserRequestError)
        assert error.status == 500 and error.code == "EACCES"
        receipt = error.payload
    assert f"stage=dialog.{method}" in json.dumps(receipt)
    assert f"page_id={page_id}" in json.dumps(receipt)
    assert str(root) not in json.dumps(receipt)
    state = await transport.get_resource(browser_id)
    assert state["pending_dialog"] == opened["browser"]["pending_dialog"]
    assert state["last_operation"]["status"] == "failed"
    assert f"stage=dialog.{method}" in state["last_operation"]["error"]
    records = json.loads((root / ".bkyd/browser-manager/browsers.json").read_text())
    record, = [item for item in records["browsers"] if item["browser_id"] == browser_id]
    assert record["last_operation"] == state["last_operation"]
    assert str(root) not in json.dumps(record)
    observed = (await integration_client.get(f"/api/v1/resources/{browser_id}")).json()["data"]
    assert observed["reconciliation_status"] == "verified"
    assert str(root) not in json.dumps(observed)
    assert container.browser_resource_owner._leases.leases_for_resource(browser_id) == []
    retried = _json_tool_result(await handle_dialog.ainvoke({"uri": _tab_uri(resource), **arguments}))
    assert retried["summary"] == f"已{'取消' if method == 'dismiss' else '接受'}对话框: 原生提示"
    assert (await transport.get_resource(browser_id))["pending_dialog"] is None
    result = await transport.perform(browser_id, "run", {"tab_id": tab_id, "code": "return await page.evaluate(() => window.dialogResult);"}, actor="agent")
    assert result["result"] == (None if method == "dismiss" else arguments.get("promptText", ""))
    artifacts = TestRunContext.from_test_file(Path(__file__)).prepare().artifacts_dir
    diagnostics = _browser_plugin_log(browser_plugin_gateway)
    assert reason in diagnostics and f"dialog.{method}" in diagnostics
    (artifacts / f"dialog-failure-{method}-{mode}-{time.time_ns()}.json").write_text(json.dumps({
        "receipt": receipt, "state": state, "node_record": record,
        "owner_projection": observed, "retried": retried, "result": result,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    deleted = await _delete(integration_client, browser_id)
    assert deleted.status_code == 200, deleted.text


@pytest.mark.asyncio
async def test_file_selection_failure_keeps_native_path_in_diagnostics_and_allows_retry(
    integration_client: httpx.AsyncClient, browser_context: CustomToolFactoryContext,
    browser_plugin_gateway: DeveloperToolsGateway, browser_runtime: WorkspaceToolRuntime,
) -> None:
    container, _session, _invocation = browser_runtime
    created = await integration_client.post("/api/v1/resources/browsers", json={
        "session_id": browser_context.invocation_context.thread_binding.session_id,
        "thread_id": browser_context.invocation_context.thread_binding.thread_id,
        "url": "about:blank",
    })
    assert created.status_code == 200, created.text
    resource = created.json()["data"]
    browser_id = resource["resource_id"]
    tab_id = resource["metadata"]["active_page_id"]
    root = Path(container.workspace_root)
    missing = root / "不存在的上传 文件.txt"
    selected = root / "本机上传 文件.txt"
    selected.write_text("目标机器上的文件正文", encoding="utf-8")
    assert not missing.exists()
    transport = _browser_client(container, browser_plugin_gateway)
    chooser_code = "await page.setContent('<input id=upload type=file>'); await page.locator('#upload').click();"
    opened = await transport.perform(browser_id, "run", {"tab_id": tab_id, "code": chooser_code}, actor="agent")
    assert opened["browser"]["pending_file_chooser"] is True
    page_id = opened["browser"]["active_page_id"]
    handle_dialog = create_handle_dialog_tool(browser_context)
    receipts: list[dict[str, object]] = []
    payload = {"selectFiles": [str(missing)]}
    for mode in ("async", "tool", "api"):
        if mode == "api":
            failed = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json={
                "expected_revision": resource["owner_revision"],
                "action": "dialog", "payload": payload,
            })
            assert failed.status_code == 500, failed.text
            assert failed.headers["X-Request-ID"] == failed.json()["request_id"]
            receipt = failed.json()
        else:
            with pytest.raises(ToolException if mode == "tool" else BrowserRequestError) as caught:
                if mode == "async":
                    await transport.perform(browser_id, "dialog", {"tab_id": tab_id, **payload}, actor="agent")
                else:
                    await handle_dialog.ainvoke({"uri": _tab_uri(resource), **payload})
            error = caught.value.__cause__ if mode == "tool" else caught.value
            assert isinstance(error, BrowserRequestError)
            assert error.status == 500
            assert error.code == "ENOENT"
            receipt = error.payload
        assert "stage=select_files" in json.dumps(receipt)
        assert "code=ENOENT" in json.dumps(receipt)
        assert f"page_id={page_id}" in json.dumps(receipt)
        assert str(root) not in json.dumps(receipt)
        state = await transport.get_resource(browser_id)
        assert state["pending_file_chooser"] is True
        assert state["last_operation"]["status"] == "failed"
        records = json.loads((root / ".bkyd/browser-manager/browsers.json").read_text())
        record, = [item for item in records["browsers"] if item["browser_id"] == browser_id]
        assert record["last_operation"] == state["last_operation"]
        assert str(root) not in json.dumps(record)
        receipts.append(receipt)
    observed = (await integration_client.get(f"/api/v1/resources/{browser_id}")).json()["data"]
    assert observed["reconciliation_status"] == "verified"
    assert container.browser_resource_owner._leases.leases_for_resource(browser_id) == []
    retried = _json_tool_result(await handle_dialog.ainvoke({"uri": _tab_uri(resource), "selectFiles": [str(selected)]}))
    assert retried["summary"] == "已选择 1 个文件"
    assert (await transport.get_resource(browser_id))["pending_file_chooser"] is False
    read_file_code = "return await page.locator('#upload').evaluate(async e => ({name: e.files[0].name, text: await e.files[0].text()}));"
    native_file = await transport.perform(browser_id, "run", {"tab_id": tab_id, "code": read_file_code}, actor="agent")
    assert native_file["result"] == {"name": selected.name, "text": selected.read_text(encoding="utf-8")}
    await transport.perform(browser_id, "run", {"tab_id": tab_id, "code": chooser_code}, actor="agent")
    grant = await _grant(integration_client, browser_id)
    async with websockets.connect(_browser_websocket_url(browser_plugin_gateway), proxy=None) as websocket:
        await websocket.send(json.dumps({"type": "attach", "browserId": browser_id, "participantId": "user_file_selection_client", "grantToken": grant["grant_token"]}))
        await _recv_ws_type(websocket, "attached")
        await websocket.send(json.dumps({
            "type": "selectFiles", "browserId": browser_id, "clientOperationId": "upload-client-file",
            "files": [{"name": "客户端 文件.txt", "mimeType": "text/plain", "data": "5a6i5oi356uv5q2j5paH"}],
        }))
        completed = await _recv_ws_type(websocket, "operationAck")
        assert completed["clientOperationId"] == "upload-client-file"
        assert completed["operation"]["status"] == "completed"
        uploaded = await transport.perform(browser_id, "run", {"tab_id": tab_id, "code": read_file_code}, actor="agent")
        assert uploaded["result"] == {"name": "客户端 文件.txt", "text": "客户端正文"}
        await websocket.send(json.dumps({"type": "detach"}))
        await _recv_ws_type(websocket, "detached")
    artifacts = TestRunContext.from_test_file(Path(__file__)).prepare().artifacts_dir
    diagnostics = _browser_plugin_log(browser_plugin_gateway)
    assert str(missing) in diagnostics and "ENOENT" in diagnostics
    assert "stage: 'select_files'" in diagnostics
    (artifacts / f"file-selection-failure-{time.time_ns()}.json").write_text(json.dumps({
        "receipts": receipts, "node_record": record, "owner_projection": observed,
        "native_file": native_file, "uploaded_file": uploaded,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    deleted = await _delete(integration_client, browser_id)
    assert deleted.status_code == 200, deleted.text
    assert (await integration_client.get(f"/api/v1/sessions/{browser_context.invocation_context.thread_binding.session_id}/resources")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(("stage", "enabling"), [
    ("Network.setCacheDisabled", True), ("Network.setBypassServiceWorker", True),
    ("device_profile_goto", True), ("restore_device_page_url", True),
    ("Network.setBypassServiceWorker", False), ("Network.setCacheDisabled", False),
    ("multiple", False), ("stream_restart", False),
])
async def test_device_switch_failure_preserves_primary_and_cleanup_details(
    stage: str, enabling: bool, integration_client: httpx.AsyncClient,
    browser_context: CustomToolFactoryContext, browser_runtime: WorkspaceToolRuntime,
    browser_plugin_gateway: DeveloperToolsGateway,
) -> None:
    container, _session, _invocation = browser_runtime
    root = Path(container.workspace_root)
    native_page = root / "设备 切换 #100%.html"
    native_page.write_text('<!doctype html><meta charset="utf-8"><title>设备切换页面</title>'
                          '<body><script>setInterval(() => {document.body.textContent = String(Date.now())}, 50)</script>', encoding="utf-8")
    url = native_page.as_uri()
    created = await integration_client.post("/api/v1/resources/browsers", json={
        "session_id": browser_context.invocation_context.thread_binding.session_id,
        "thread_id": browser_context.invocation_context.thread_binding.thread_id, "url": url,
    })
    assert created.status_code == 200, created.text
    resource = created.json()["data"]
    browser_id = resource["resource_id"]
    transport = _browser_client(container, browser_plugin_gateway)
    private_path = str(root / ".bkyd/browser-manager/private-device-profile")
    reason = f"injected EACCES: {private_path}"
    failure = f"throw Object.assign(new Error({json.dumps(reason)}), {{code: 'EACCES'}});"
    if stage in {"device_profile_goto", "multiple", "stream_restart"}:
        code = "let rollbackPending = false; const original = page.goto; page.goto = async function (...args) { page.goto = original; rollbackPending = true; " + failure + " };"
        if stage == "multiple":
            code += (
                " const viewport = page.setViewportSize; page.setViewportSize = async function (...args) {"
                " if (rollbackPending) { page.setViewportSize = viewport;"
                f" throw Object.assign(new Error({json.dumps(reason + '-rollback')}), {{code: 'EIO'}}); }}"
                " return await viewport.apply(this, args); };"
            )
    elif stage == "restore_device_page_url":
        code = (
            "const original = page.evaluate; page.evaluate = async function (fn, arg, ...args) {"
            " if (typeof arg === 'string' && arg.startsWith('file:')) { page.evaluate = original; " + failure + " }"
            " return await original.call(this, fn, arg, ...args); };"
        )
    else:
        code = ""
    if stage == "stream_restart":
        code += (
            " const cdp = await context.newCDPSession(page); const proto = Object.getPrototypeOf(cdp);"
            " const send = proto.send; await cdp.detach(); proto.send = async function (method, params) {"
            " if (method === 'Page.startScreencast' && rollbackPending) { proto.send = send;"
            f" throw Object.assign(new Error({json.dumps(reason + '-stream')}), {{code: 'EIO'}}); }}"
            " return await send.call(this, method, params); };"
        )
    elif stage.startswith("Network.") or stage == "multiple":
        method = "Network.setBypassServiceWorker" if stage == "multiple" else stage
        injected = failure if stage != "multiple" else f"throw Object.assign(new Error({json.dumps(reason + '-cleanup')}), {{code: 'EIO'}});"
        code += (
            " const cdp = await context.newCDPSession(page); const proto = Object.getPrototypeOf(cdp);"
            " const send = proto.send; await cdp.detach(); proto.send = async function (method, params) {"
            f" if (method === '{method}' && (params.cacheDisabled ?? params.bypass) === {json.dumps(enabling)}) {{ proto.send = send; {injected} }}"
            " return await send.call(this, method, params); };"
        )
    grant = await _grant(integration_client, browser_id)
    expected_status = "verified" if enabling else "unknown"
    async with websockets.connect(_browser_websocket_url(browser_plugin_gateway)) as websocket:
        await websocket.send(json.dumps({"type": "attach", "browserId": browser_id, "grantToken": grant["grant_token"]}))
        assert (await _recv_ws_type(websocket, "attached"))["browserId"] == browser_id
        await transport.perform(browser_id, "run", {"tab_id": resource["metadata"]["active_page_id"], "code": code}, actor="agent")
        command = {"type": "deviceProfile", "browserId": browser_id, "profileId": "pixel-7", "clientOperationId": "device-switch"}
        await websocket.send(json.dumps(command))
        receipt = await _recv_ws_type(websocket, "error")
        assert receipt["code"] == "EACCES"
        assert f"stage={'device_profile_goto' if stage in {'multiple', 'stream_restart'} else stage}" in receipt["message"]
        assert private_path not in json.dumps(receipt)
        state = await transport.get_resource(browser_id)
        assert state["status"] == "running"
        assert state["reconciliation_status"] == expected_status
        assert state["device_profile"] == "desktop"
        assert state["last_operation"]["status"] == "failed"
        if stage == "restore_device_page_url":
            # 页面已提交而replaceState失败，verified只证明运行时身份，不承诺撤销导航。
            assert state["url"].split("?")[0] == url
            assert "__backyard_device_profile=" in state["url"]
        else:
            assert state["url"] == url
        records = json.loads((root / ".bkyd/browser-manager/browsers.json").read_text())
        record, = [item for item in records["browsers"] if item["browser_id"] == browser_id]
        assert record["last_operation"] == state["last_operation"]
        assert private_path not in json.dumps(record)
        if enabling:
            assert state["stream_metrics"]["profile"] is not None
            after_failure = time.time()
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                raw = await asyncio.wait_for(websocket.recv(), timeout=max(0.1, deadline - time.monotonic()))
                if isinstance(raw, str):
                    assert json.loads(raw)["type"] != "error", raw
                    continue
                header_length = int.from_bytes(raw[:4], "big")
                frame = json.loads(raw[4:4 + header_length])
                assert frame["browserId"] == browser_id
                assert raw[4 + header_length:][:2] == b"\xff\xd8"
                await websocket.send(json.dumps({"type": "frameAck", "browserId": browser_id, "frameId": frame["frameId"]}))
                if frame["timestamp"] >= after_failure:
                    break
            else:
                raise AssertionError("设备回滚后没有收到新产生的画面帧")
            await websocket.send(json.dumps(command))
            ack = await _recv_ws_type(websocket, "operationAck")
            assert ack["clientOperationId"] == command["clientOperationId"]
            assert ack["operation"]["status"] == "completed"
            assert (await transport.get_resource(browser_id))["device_profile"] == "pixel-7"
        await websocket.send(json.dumps({"type": "detach"}))
        assert (await _recv_ws_type(websocket, "detached"))["browserId"] == browser_id
    observed = (await integration_client.get(f"/api/v1/resources/{browser_id}")).json()["data"]
    assert observed["reconciliation_status"] == expected_status
    assert container.browser_resource_owner._leases.leases_for_resource(browser_id) == []
    artifacts = TestRunContext.from_test_file(Path(__file__)).prepare().artifacts_dir
    diagnostics = _browser_plugin_log(browser_plugin_gateway)
    assert reason in diagnostics
    if stage == "multiple":
        assert reason + "-cleanup" in diagnostics
        assert reason + "-rollback" in diagnostics
        assert "stage=Network.setBypassServiceWorker" in record["last_operation"]["error"]
        assert "stage=set_viewport" in record["last_operation"]["error"]
    if stage == "stream_restart":
        assert reason + "-stream" in diagnostics
        assert "stage=Page.startScreencast" in record["last_operation"]["error"]
    if expected_status == "unknown":
        rejected = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json={
            "action": "run", "payload": {"code": "throw new Error('must-not-execute');"},
            "expected_revision": observed["owner_revision"],
        })
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["request_id"] == rejected.headers["X-Request-ID"]
        await transport.stop_resource(browser_id)
        reconciled = await integration_client.post(f"/api/v1/resources/{browser_id}/stop", json={"expected_revision": observed["owner_revision"]})
        assert reconciled.status_code == 200, reconciled.text
        assert reconciled.json()["data"]["reconciliation_status"] == "verified"
    (artifacts / f"device-switch-failure-{stage}-{enabling}-{time.time_ns()}.json").write_text(json.dumps({
        "receipt": receipt, "node_record": record, "owner_projection": observed,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    deleted = await _delete(integration_client, browser_id)
    assert deleted.status_code == 200, deleted.text


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", [
    "acquire_context", "create_page", "read_browser_defaults", "set_viewport", "Emulation.setDeviceMetricsOverride",
])
async def test_browser_startup_failure_keeps_native_details_in_diagnostics(
    stage: str, integration_client: httpx.AsyncClient, browser_context: CustomToolFactoryContext,
    browser_runtime: WorkspaceToolRuntime, browser_plugin_gateway: DeveloperToolsGateway,
) -> None:
    container, _session, _invocation = browser_runtime
    command = {
        "session_id": browser_context.invocation_context.thread_binding.session_id,
        "thread_id": browser_context.invocation_context.thread_binding.thread_id,
        "url": "about:blank",
    }
    seeded = await integration_client.post("/api/v1/resources/browsers", json=command)
    assert seeded.status_code == 200, seeded.text
    seed_id = seeded.json()["data"]["resource_id"]
    root = Path(container.workspace_root)
    reason = f"injected EACCES: {root / '.bkyd/browser-manager/private-startup-profile'}"
    transport = _browser_client(container, browser_plugin_gateway)
    failure = f"throw Object.assign(new Error({json.dumps(reason)}), {{code: 'EACCES'}});"
    # 只在第三方边界注入一次故障；新资源接纳、启动、清理和失败落盘仍由产品入口完成。
    if stage == "acquire_context":
        code = (
            "const proto = Object.getPrototypeOf(context.browser()); const original = proto.newContext;"
            " proto.newContext = async function (...args) { proto.newContext = original; " + failure + " };"
        )
    elif stage == "create_page":
        code = (
            "const proto = Object.getPrototypeOf(context); const original = proto.newPage;"
            " proto.newPage = async function (...args) { proto.newPage = original; " + failure + " };"
        )
    elif stage in {"read_browser_defaults", "set_viewport"}:
        method = "evaluate" if stage == "read_browser_defaults" else "setViewportSize"
        condition = "this !== originalPage"
        if stage == "read_browser_defaults":
            condition += " && String(args[0]).includes('navigator.userAgent')"
        code = (
            f"const originalPage = page; const proto = Object.getPrototypeOf(page); const original = proto.{method};"
            f" proto.{method} = async function (...args) {{ if ({condition}) {{ proto.{method} = original; {failure} }}"
            " return await original.call(this, ...args); };"
        )
    else:
        code = (
            "const cdp = await context.newCDPSession(page); const proto = Object.getPrototypeOf(cdp);"
            " const original = proto.send; await cdp.detach(); proto.send = async function (method, params) {"
            f" if (method === '{stage}') {{ proto.send = original; {failure} }}"
            " return await original.call(this, method, params); };"
        )
    await transport.perform(seed_id, "run", {"tab_id": seeded.json()["data"]["metadata"]["active_page_id"], "code": code}, actor="agent")
    failed = await integration_client.post("/api/v1/resources/browsers", json=command)
    assert failed.status_code == 500, failed.text
    assert failed.headers["X-Request-ID"] == failed.json()["request_id"]
    assert f"stage={stage}" in failed.text
    assert str(root) not in failed.text
    listed = await integration_client.get(f"/api/v1/sessions/{browser_context.invocation_context.thread_binding.session_id}/resources")
    listed_failure, = [item for item in listed.json()["data"]["items"] if item["kind"] == "browser" and item["resource_id"] != seed_id]
    assert listed_failure["available_actions"] == ["delete"]
    assert listed_failure["metadata"]["reconciliation_status"] == "verified"
    browser_id = listed_failure["resource_id"]
    observed = (await integration_client.get(f"/api/v1/resources/{browser_id}")).json()["data"]
    assert observed["status"] == "failed"
    assert observed["reconciliation_status"] == "verified"
    assert "stop" in observed["available_actions"]
    assert f"stage={stage}" in observed["metadata"]["error_message"]
    assert container.browser_resource_owner._leases.leases_for_resource(browser_id) == []
    state = await transport.get_resource(browser_id)
    transport_response = await transport._json_request(GatewayCall.GET, f"/api/browsers/{browser_id}", None)
    assert transport_response["data"]["error_message"] == state["error_message"]
    assert state["reconciliation_status"] == "verified"
    assert state["pages"] == []
    records = json.loads((root / ".bkyd/browser-manager/browsers.json").read_text())
    record, = [item for item in records["browsers"] if item["browser_id"] == browser_id]
    assert record["error_message"] == state["error_message"]
    assert str(root) not in json.dumps(record)
    assert str(root) not in json.dumps(observed)
    artifacts = TestRunContext.from_test_file(Path(__file__)).prepare().artifacts_dir
    diagnostics = _browser_plugin_log(browser_plugin_gateway)
    assert reason in diagnostics
    assert "service=browser pid=" in diagnostics
    assert "runtime_instance_id=" in diagnostics
    assert f'workspace_id="{container.workspace_id}"' in diagnostics
    # 创建失败已由正式回执核实；仍通过显式 stop 关闭资源。
    reconciled = await integration_client.post(f"/api/v1/resources/{browser_id}/stop", json={
        "expected_revision": observed["owner_revision"],
    })
    assert reconciled.status_code == 200, reconciled.text
    assert reconciled.json()["data"]["reconciliation_status"] == "verified"
    assert container.browser_resource_owner._leases.leases_for_resource(browser_id) == []
    # 故障不会破坏共享Chromium，也不让已失败资源占据实际context。
    retried = await integration_client.post("/api/v1/resources/browsers", json=command)
    assert retried.status_code == 200, retried.text
    assert retried.json()["data"]["status"] == "running"
    (artifacts / f"startup-failure-{stage}-{time.time_ns()}.json").write_text(json.dumps({
        "receipt": failed.json(), "owner_projection": observed, "node_record": record,
        "transport_response": transport_response, "retried": retried.json(),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    for resource_id in [browser_id, seed_id, retried.json()["data"]["resource_id"]]:
        deleted = await _delete(integration_client, resource_id)
        assert deleted.status_code == 200, deleted.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("navigation_type", "method", "mode"), [
    ("url", "goto", "async"), ("reload", "reload", "async"),
    ("back", "goBack", "api"), ("forward", "goForward", "async"),
])
async def test_navigation_failure_keeps_native_details_in_diagnostics(
    navigation_type: str, method: str, mode: str, integration_client: httpx.AsyncClient,
    browser_context: CustomToolFactoryContext, browser_runtime: WorkspaceToolRuntime,
    browser_plugin_gateway: DeveloperToolsGateway,
) -> None:
    container, _session, _invocation = browser_runtime
    created = await integration_client.post("/api/v1/resources/browsers", json={
        "session_id": browser_context.invocation_context.thread_binding.session_id,
        "thread_id": browser_context.invocation_context.thread_binding.thread_id,
        "url": "about:blank",
    })
    assert created.status_code == 200, created.text
    resource = created.json()["data"]
    browser_id = resource["resource_id"]
    root = Path(container.workspace_root)
    reason = f"injected EACCES: {root / '.bkyd/browser-manager/private-navigation-profile'}"
    transport = _browser_client(container, browser_plugin_gateway)
    # 一次性替换第三方导航边界；收据、状态更新和持久化仍由真实产品入口完成。
    await transport.perform(browser_id, "run", {"tab_id": resource["metadata"]["active_page_id"], "code": (
        f"const original = page.{method}; page.{method} = async function (...args) {{ page.{method} = original;"
        f" throw Object.assign(new Error({json.dumps(reason)}), {{code: 'EACCES'}}); }};"
    )}, actor="agent")
    payload = {"tab_id": resource["metadata"]["active_page_id"], "type": navigation_type, "url": "https://example.test/navigation-target"}
    if mode == "api":
        failed = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json={
            "expected_revision": resource["owner_revision"],
            "action": "navigate", "payload": payload,
        })
        assert failed.status_code == 500, failed.text
        assert failed.headers["X-Request-ID"]
        receipt = failed.json()
    else:
        with pytest.raises(BrowserRequestError) as caught:
            await transport.perform(browser_id, "navigate", payload, actor="agent")
        assert caught.value.status == 500
        assert caught.value.code == "EACCES"
        receipt = caught.value.payload
    assert f"stage=page.{method}" in json.dumps(receipt)
    assert str(root) not in json.dumps(receipt)
    observed = (await integration_client.get(f"/api/v1/resources/{browser_id}")).json()["data"]
    assert observed["reconciliation_status"] == "verified"
    assert container.browser_resource_owner._leases.leases_for_resource(browser_id) == []
    state = await transport.get_resource(browser_id)
    assert state["navigation_error"]["message"] == state["last_operation"]["error"]
    assert f"stage=page.{method}" in state["navigation_error"]["message"]
    records = json.loads((root / ".bkyd/browser-manager/browsers.json").read_text())
    record, = [item for item in records["browsers"] if item["browser_id"] == browser_id]
    assert str(root) not in json.dumps(record)
    artifacts = TestRunContext.from_test_file(Path(__file__)).prepare().artifacts_dir
    diagnostics = _browser_plugin_log(browser_plugin_gateway)
    assert reason in diagnostics
    retried = await transport.perform(browser_id, "navigate", {"tab_id": resource["metadata"]["active_page_id"], "type": "url", "url": "about:blank"}, actor="agent")
    assert retried["operation"]["status"] == "completed"
    assert (await transport.get_resource(browser_id))["navigation_error"] is None
    (artifacts / f"navigation-failure-{method}-{mode}-{time.time_ns()}.json").write_text(json.dumps({
        "receipt": receipt, "node_record": record, "owner_projection": observed, "retried": retried,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    deleted = await _delete(integration_client, browser_id)
    assert deleted.status_code == 200, deleted.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("stage", "mode", "action", "expected_state", "reconciliation"), [
    ("capture_context", "async", "freeze", "background", "verified"),
    ("Page.setWebLifecycleState", "async", "freeze", "background", "verified"),
    ("Page.setWebLifecycleState", "api", "wake", "restoring", "unknown"),
    ("create_page", "async", "wake", "discarded", "verified"),
    ("sync_page", "async", "wake", "discarded", "verified"),
    ("release_context", "api", "discard", "discarding", "unknown"),
])
async def test_runtime_lifecycle_failure_keeps_native_cause_out_of_receipts(
    stage: str, mode: str, action: str, expected_state: str, reconciliation: str,
    integration_client: httpx.AsyncClient, browser_context: CustomToolFactoryContext,
    browser_runtime: WorkspaceToolRuntime, browser_plugin_gateway: DeveloperToolsGateway,
) -> None:
    container, _session, _invocation = browser_runtime
    created = await integration_client.post("/api/v1/resources/browsers", json={
        "session_id": browser_context.invocation_context.thread_binding.session_id,
        "thread_id": browser_context.invocation_context.thread_binding.thread_id,
        "url": "about:blank",
    })
    assert created.status_code == 200, created.text
    resource = created.json()["data"]
    browser_id = resource["resource_id"]
    root = Path(container.workspace_root)
    reason = f"injected EACCES: {root / '.bkyd/browser-manager/private-runtime-profile'}"
    transport = _browser_client(container, browser_plugin_gateway)
    command = {"expected_revision": resource["owner_revision"]}
    failure = f"throw Object.assign(new Error({json.dumps(reason)}), {{code: 'EACCES'}});"
    # 仅替换真实Playwright边界，触发一次后恢复原方法；状态转换、回滚与落盘由产品执行。
    if stage == "capture_context":
        code = "const original = context.storageState; context.storageState = async function (...args) { context.storageState = original; " + failure + " };"
    elif stage == "release_context":
        code = "const original = context.close; context.close = async function (...args) { context.close = original; " + failure + " };"
    elif stage == "create_page":
        code = "const proto = Object.getPrototypeOf(context); const original = proto.newPage; proto.newPage = async function (...args) { proto.newPage = original; " + failure + " };"
    elif stage == "sync_page":
        code = (
            "const originalPage = page; const proto = Object.getPrototypeOf(page); const original = proto.title;"
            " proto.title = async function (...args) {"
            f" if (this !== originalPage) {{ proto.title = original; {failure} }}"
            " return await original.call(this, ...args); };"
        )
    else:
        value = "active" if action == "wake" else "frozen"
        code = (
            "const cdp = await context.newCDPSession(page); const proto = Object.getPrototypeOf(cdp);"
            " const original = proto.send; await cdp.detach();"
            " proto.send = async function (method, params) {"
            f" if (method === 'Page.setWebLifecycleState' && params.state === '{value}') {{ proto.send = original; {failure} }}"
            " return await original.call(this, method, params); };"
        )
    await transport.perform(browser_id, "run", {"tab_id": resource["metadata"]["active_page_id"], "code": code}, actor="agent")
    if action != "freeze":
        prepared = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json={**command, "action": "freeze"})
        assert prepared.status_code == 200, prepared.text
    if stage in {"create_page", "sync_page"}:
        prepared = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json={**command, "action": "discard"})
        assert prepared.status_code == 200, prepared.text
    if mode == "api":
        response = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json={**command, "action": action})
        assert response.status_code == 500, response.text
        assert response.headers["X-Request-ID"]
        receipt = response.json()
    else:
        with pytest.raises(BrowserRequestError) as caught:
            await transport._json_request(GatewayCall.POST, f"/api/browsers/{browser_id}/{action}", {})
        assert caught.value.status == 500
        assert caught.value.code == "EACCES"
        receipt = caught.value.payload
    assert f"stage={stage}" in json.dumps(receipt)
    assert str(root) not in json.dumps(receipt)
    observed = (await integration_client.get(f"/api/v1/resources/{browser_id}")).json()["data"]
    assert observed["reconciliation_status"] == reconciliation
    assert observed["metadata"]["resource_state"] == expected_state
    assert f"stage={stage}" in observed["metadata"]["resource_transition_error"]
    pending = container.browser_resource_owner._leases.leases_for_resource(browser_id)
    if reconciliation == "unknown":
        lease, = pending
        assert (lease.status, lease.operation_id) == ("reconcile_required", response.headers["X-Request-ID"])
    else:
        assert not pending
    transport_response = await transport._json_request(GatewayCall.GET, f"/api/browsers/{browser_id}", None)
    assert transport_response["data"]["resource_transition_error"] == (await transport.get_resource(browser_id))["resource_transition_error"]
    records = json.loads((root / ".bkyd/browser-manager/browsers.json").read_text())
    record, = [item for item in records["browsers"] if item["browser_id"] == browser_id]
    assert str(root) not in json.dumps(record)
    assert record["resource_transition_error"] == observed["metadata"]["resource_transition_error"]
    artifacts = TestRunContext.from_test_file(Path(__file__)).prepare().artifacts_dir
    diagnostics = _browser_plugin_log(browser_plugin_gateway)
    assert reason in diagnostics
    assert "[browser-runtime] 资源生命周期操作失败" in diagnostics
    if reconciliation == "unknown":
        rejected = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json={
            **command, "action": "run", "payload": {"code": "throw new Error('must-not-execute');"},
        })
        assert rejected.status_code == 409, rejected.text
        # 显式关闭实际运行时后，由 owner 核实终态并结清原租约。
        closed = await transport.stop_resource(browser_id)
        assert closed["browser"]["status"] == "closed"
        assert closed["browser"]["reconciliation_status"] == "verified"
        reconciled = await integration_client.post(f"/api/v1/resources/{browser_id}/stop", json={
            "expected_revision": observed["owner_revision"],
        })
        assert reconciled.status_code == 200, reconciled.text
        assert reconciled.json()["data"]["reconciliation_status"] == "verified"
        assert not container.browser_resource_owner._leases.leases_for_resource(browser_id)
    elif action == "freeze":
        retried = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json={**command, "action": action})
        assert retried.status_code == 200, retried.text
    (artifacts / f"runtime-lifecycle-{stage}-{mode}-{time.time_ns()}.json").write_text(json.dumps({
        "receipt": receipt, "owner_projection": observed, "node_record": record,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    deleted = await _delete(integration_client, browser_id)
    assert deleted.status_code == 200, deleted.text


@pytest.mark.asyncio
async def test_native_file_page_url_survives_checkpoint_and_timeout_recovery(
    integration_client: httpx.AsyncClient, browser_context: CustomToolFactoryContext,
    browser_runtime: WorkspaceToolRuntime, browser_plugin_gateway: DeveloperToolsGateway,
) -> None:
    container, _session, _invocation = browser_runtime
    root = Path(container.workspace_root)
    native_page = root / "native-pages" / "本地 页面 #100%.html"
    native_page.parent.mkdir()
    native_page.write_text(
        '<!doctype html><meta charset="utf-8"><title>本机文件页面</title>'
        '<input id="value" value="initial"><p>native-file-target</p>', encoding="utf-8",
    )
    url = native_page.as_uri()
    created = await integration_client.post("/api/v1/resources/browsers", json={
        "session_id": browser_context.invocation_context.thread_binding.session_id,
        "thread_id": browser_context.invocation_context.thread_binding.thread_id,
        "url": url,
    })
    assert created.status_code == 200, created.text
    resource = created.json()["data"]
    browser_id = resource["resource_id"]
    assert resource["metadata"]["url"] == url
    assert resource["metadata"]["actual_url"] == url
    transport = _browser_client(container, browser_plugin_gateway)
    transport_response = await transport._json_request(GatewayCall.GET, f"/api/browsers/{browser_id}", None)
    assert transport_response["data"]["url"] == url
    assert (await transport.get_resource(browser_id))["url"] == url
    command = {"expected_revision": resource["owner_revision"]}
    edited = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json={
        **command, "action": "run", "payload": {"code": "await page.locator('#value').fill('restored-value'); return await page.title();"},
    })
    assert edited.status_code == 200, edited.text
    assert edited.json()["data"]["result"] == "本机文件页面"
    frozen = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json={**command, "action": "freeze"})
    assert frozen.status_code == 200, frozen.text
    # 检查点使用加密存储，正文由正式唤醒入口读取并在真实页面验证。
    checkpoint = (root / ".bkyd/browser-manager/checkpoints" / f"{browser_id}.json").read_bytes()
    assert checkpoint and url.encode() not in checkpoint and b"restored-value" not in checkpoint
    discarded = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json={**command, "action": "discard"})
    assert discarded.status_code == 200, discarded.text
    assert discarded.json()["data"]["browser"]["metadata"]["resource_state"] == "discarded"
    awakened = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json={**command, "action": "wake"})
    assert awakened.status_code == 200, awakened.text
    restored_id = awakened.json()["data"]["browser"]["metadata"]["active_page_id"]
    assert restored_id != resource["metadata"]["active_page_id"]
    restored = await transport.perform(browser_id, "run", {"tab_id": restored_id, "code": (
        "return {url: page.url(), title: await page.title(), value: await page.locator('#value').inputValue(),"
        " text: await page.locator('p').textContent()};"
    )}, actor="agent")
    assert restored["result"] == {"url": url, "title": "本机文件页面", "value": "restored-value", "text": "native-file-target"}

    missing_url = (native_page.parent / "不存在的页面.html").as_uri()
    missing = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json={
        **command, "action": "navigate", "payload": {"type": "url", "url": missing_url},
    })
    assert missing.status_code == 500, missing.text
    assert missing_url in missing.text
    failed_page = await transport.get_resource(browser_id)
    assert failed_page["navigation_error"]["requested_url"] == missing_url
    assert missing_url in failed_page["navigation_error"]["message"]
    assert failed_page["pages"][0]["navigation_error"]["requested_url"] == missing_url
    await transport.perform(browser_id, "navigate", {"tab_id": restored_id, "type": "url", "url": url}, actor="agent")
    with pytest.raises(BrowserRequestError) as caught:
        await transport.perform(browser_id, "run", {"tab_id": restored_id,
            "code": "await page.evaluate(() => new Promise(() => undefined));", "timeoutMs": 25,
        }, actor="agent")
    assert caught.value.status == 408
    assert caught.value.code == "browser_tool_timeout"
    # 超时响应先返回；下一条真实动作经恢复屏障核对旧标签，不允许自动改投新页面。
    with pytest.raises(BrowserRequestError) as stale:
        await transport.perform(browser_id, "run", {"tab_id": restored_id, "code": "return await page.title();"}, actor="agent")
    assert stale.value.code == "browser_tab_stale"
    replacement_id = (await transport.get_resource(browser_id))["active_page_id"]
    assert replacement_id and replacement_id != restored_id
    recovered = await transport.perform(browser_id, "run", {"tab_id": replacement_id, "code": "return {url: page.url(), title: await page.title()};"}, actor="agent")
    assert recovered["result"] == {"url": url, "title": "本机文件页面"}
    records = json.loads((root / ".bkyd/browser-manager/browsers.json").read_text())
    record, = [item for item in records["browsers"] if item["browser_id"] == browser_id]
    assert record["url"] == url
    # 只豁免完整页面URL，不能让同一记录中的其它字段携带产物或存储位置。
    assert str(root) not in json.dumps(record).replace(json.dumps(url), '"file-page-url"')
    artifacts = TestRunContext.from_test_file(Path(__file__)).prepare().artifacts_dir
    (artifacts / f"native-file-url-lifecycle-{time.time_ns()}.json").write_text(json.dumps({
        "created": resource, "checkpoint_bytes": len(checkpoint), "restored": restored,
        "navigation_failure": missing.json(), "failed_page": failed_page,
        "timeout": caught.value.payload, "recovered": recovered, "record": record,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    deleted = await _delete(integration_client, browser_id)
    assert deleted.status_code == 200, deleted.text


@pytest.mark.asyncio
async def test_new_browser_page_allows_minimal_actions_without_explicit_timeout(
    browser_plugin_gateway: DeveloperToolsGateway,
    integration_client: httpx.AsyncClient,
    browser_context: CustomToolFactoryContext,
):
    context = browser_context
    open_page = create_open_browser_page_tool(context)
    navigate_page = create_navigate_page_tool(context)
    run_playwright_code = create_run_playwright_code_tool(context)
    read_page = create_read_page_tool(context)
    screenshot_page = create_screenshot_page_tool(context)

    opened = _json_tool_result(
        await open_page.ainvoke({"url": _browser_test_data_url(), "forceNew": True})
    )
    _instance_id(opened)

    navigated = _json_tool_result(
        await navigate_page.ainvoke(
            {
                "uri": opened["uri"],
                "type": "url",
                "url": _browser_test_data_url(),
            }
        )
    )
    assert navigated["uri"] == opened["uri"]
    assert navigated["browser"] == opened["browser"]
    assert "page_id" not in navigated

    title = _json_tool_result(
        await run_playwright_code.ainvoke(
            {"uri": opened["uri"], "code": "return await page.title();"}
        )
    )
    assert title["result"] == "Backyard Browser Tool Test"

    keyboard = _json_tool_result(
        await run_playwright_code.ainvoke(
            {
                "uri": opened["uri"],
                "code": "await page.keyboard.press('r'); return 'keyboard-ok';",
            }
        )
    )
    assert keyboard["result"] == "keyboard-ok"

    summary = _json_tool_result(await read_page.ainvoke({"uri": opened["uri"]}))
    assert "Backyard Browser Tool Test" in str(summary["summary"])

    screenshot = _json_tool_result(
        await screenshot_page.ainvoke({"uri": opened["uri"]})
    )
    assert screenshot["mime_type"] == "image/png"

    with pytest.raises(ToolException) as selector_info:
        await run_playwright_code.ainvoke(
            {
                "uri": opened["uri"],
                "code": "await page.click('#focus');",
                "timeoutMs": 1000,
            }
        )
    cause = selector_info.value.__cause__
    assert isinstance(cause, BrowserRequestError)
    assert cause.status == 500
    assert cause.operation_confirmed is True
    assert cause.code is None
    assert "Timeout 750ms exceeded" in str(selector_info.value)

    recovered_keyboard = _json_tool_result(
        await run_playwright_code.ainvoke(
            {
                "uri": opened["uri"],
                "code": "await page.keyboard.press('r'); return 'recovered';",
            }
        )
    )
    assert recovered_keyboard["result"] == "recovered"
    recovered_summary = _json_tool_result(
        await read_page.ainvoke({"uri": opened["uri"]})
    )
    assert "Backyard Browser Tool Test" in str(recovered_summary["summary"])
    recovered_screenshot = _json_tool_result(
        await screenshot_page.ainvoke({"uri": opened["uri"]})
    )
    assert recovered_screenshot["mime_type"] == "image/png"


@pytest.mark.asyncio
async def test_browser_open_failure_is_exposed_as_failed_resource(
    browser_plugin_gateway: DeveloperToolsGateway,
    integration_client: httpx.AsyncClient,
    browser_context: CustomToolFactoryContext,
):
    del browser_plugin_gateway
    session_id = browser_context.invocation_context.thread_binding.session_id
    open_page = create_open_browser_page_tool(browser_context)

    with pytest.raises(ToolException) as exc_info:
        await open_page.ainvoke(
            {"url": "http://127.0.0.1:9/backyard-browser-open-failure"}
        )

    assert "page.goto" in str(exc_info.value)
    assert "ERR_UNSAFE_PORT" in str(exc_info.value)
    resources_response = await integration_client.get(
        f"/api/v1/sessions/{session_id}/resources"
    )
    assert resources_response.status_code == 200
    resources = resources_response.json()["data"]["items"]
    failed_browser = next(resource for resource in resources if resource["kind"] == "browser")
    assert failed_browser["status"] == "failed"
    assert failed_browser["available_actions"] == ["delete"]
    assert "page.goto" in failed_browser["metadata"]["error_message"]

    deleted = await _delete(integration_client, failed_browser["resource_id"])
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["data"]["status"] == "deleted"


@pytest.mark.asyncio
@pytest.mark.parametrize("browser_plugin_gateway", ["low-memory"], indirect=True)
async def test_browser_memory_rejection_finishes_the_model_tool_call(
    browser_plugin_gateway: DeveloperToolsGateway,
    integration_client: httpx.AsyncClient,
    browser_context: CustomToolFactoryContext,
) -> None:
    # 模块复用工作区可能留有已显式删除的历史记录；验证拒绝不新增逻辑记录或活 context。
    before = await browser_process_health(browser_plugin_gateway)
    tool = create_open_browser_page_tool(browser_context)
    node = adapt_agent_tool_node(ToolNode([tool]))
    async with asyncio.timeout(5):
        result = await node.tools_by_name[tool.name].ainvoke({
            "type": "tool_call", "name": tool.name, "id": "browser-low-memory",
            "args": {"url": "about:blank", "forceNew": True},
        })
    assert isinstance(result, ToolMessage) and result.status == "error"
    assert result.tool_call_id == "browser-low-memory"
    outcome = json.loads(result.content)
    assert "256 MiB" in outcome["error"] and "1024 MiB" in outcome["error"]
    assert "未启动新浏览器" in outcome["error"]
    assert outcome["outcome"] == "not_created" and outcome["retryable"] is False
    assert outcome["recovery"] == "free_memory_or_reuse_browser"
    rejected = await integration_client.post("/api/v1/resources/browsers", json={
        "session_id": browser_context.invocation_context.thread_binding.session_id, "url": "about:blank",
    })
    assert rejected.status_code == 503
    assert rejected.json()["detail"]["code"] == "browser_creation_paused_memory_pressure"
    assert rejected.json()["detail"]["outcome"] == "not_created"

    session = browser_context.invocation_context.thread_binding.session_id
    resources = await integration_client.get(f"/api/v1/sessions/{session}/resources")
    assert resources.status_code == 200, resources.text
    assert not any(item["kind"] == "browser" for item in resources.json()["data"]["items"])
    health = await browser_process_health(browser_plugin_gateway)
    assert health["browser_count"] == before["browser_count"]
    assert health["browser_runtime"]["context_count"] == before["browser_runtime"]["context_count"]


@pytest.mark.asyncio
async def test_browser_delete_while_attached_keeps_manager_alive(
    browser_plugin_gateway: DeveloperToolsGateway,
    integration_client: httpx.AsyncClient,
    browser_context: CustomToolFactoryContext,
):
    context = browser_context
    open_page = create_open_browser_page_tool(context)
    opened = _json_tool_result(
        await open_page.ainvoke({"url": _browser_test_data_url(), "forceNew": True})
    )
    page_id = _instance_id(opened)

    grant = await _grant(integration_client, page_id)
    async with websockets.connect(_browser_websocket_url(browser_plugin_gateway)) as websocket:
        await websocket.send(json.dumps({"type": "attach", "browserId": page_id, "grantToken": grant["grant_token"]}))
        attached = await _recv_ws_type(websocket, "attached")
        assert attached["browserId"] == page_id
        deleted = await _delete(integration_client, page_id)
        assert deleted.status_code == 200, deleted.text

    await browser_process_health(browser_plugin_gateway)


@pytest.mark.asyncio
async def test_real_node_agent_lock_rejection_preserves_owner_and_never_executes_callback(
    browser_context: CustomToolFactoryContext,
) -> None:
    opened = _json_tool_result(await create_open_browser_page_tool(browser_context).ainvoke({
        "url": _browser_test_data_url(), "forceNew": True,
    }))
    resource_id = _instance_id(opened)
    owner = browser_context.browser_resource_owner
    resource = await owner.get_resource(resource_id)
    arguments = {
        "expected_revision": resource["owner_revision"],
        "holder_id": "request:lock-real", "operation_id": "lock-real",
    }
    with pytest.raises(BrowserRequestError) as invalid:
        await owner.perform(resource_id, action="agent-lock", payload={"locked": True, "owner_id": "user-real"}, **arguments)
    assert invalid.value.payload["operation_outcome"] == "failed"
    unchanged = await owner.get_resource(resource_id)
    assert unchanged["reconciliation_status"] == "verified"
    assert unchanged["agent_access_locked"] is False
    assert owner._leases.leases_for_resource(resource_id) == []
    await owner.perform(resource_id, action="agent-lock", payload={"locked": True, "owner_id": "user_real_lock_owner"}, **arguments)
    run = create_run_playwright_code_tool(browser_context)
    with pytest.raises(ToolException) as rejected:
        await run.ainvoke({
            "uri": opened["uri"],
            "code": "return await page.evaluate(() => window.rejectedCallbackCount = (window.rejectedCallbackCount || 0) + 1);",
        })
    rejection = json.loads(str(rejected.value))
    assert rejection["code"] == "browser_agent_access_locked"
    assert rejection["outcome"] == "not_accepted"
    assert (await owner.get_resource(resource_id))["reconciliation_status"] == "verified"
    assert owner._leases.leases_for_resource(resource_id) == []
    await owner.perform(resource_id, action="agent-lock", payload={"locked": False, "owner_id": "user_real_lock_owner"}, **arguments)
    executed = _json_tool_result(await run.ainvoke({
        "uri": opened["uri"],
        "code": "return await page.evaluate(() => window.rejectedCallbackCount = (window.rejectedCallbackCount || 0) + 1);",
    }))
    assert executed["result"] == 1
    promoted = await owner.command(
        resource_id, action="promote", expected_revision=resource["owner_revision"],
        holder_id="request:promote-real", operation_id="promote-real",
    )
    assert promoted["retention_scope"] == "workspace"
    assert promoted["reconciliation_status"] == "verified"
    await owner.command(resource_id, action="stop", expected_revision=promoted["owner_revision"],
                        holder_id="request:stop-real", operation_id="stop-real")


@pytest.mark.asyncio
async def test_agent_stop_respects_actual_viewer_and_preserves_exact_resource(
    integration_client: httpx.AsyncClient, browser_context: CustomToolFactoryContext,
    browser_plugin_gateway: DeveloperToolsGateway,
) -> None:
    open_browser = create_open_browser_page_tool(browser_context)
    close_browser, = build_custom_tools(parse_custom_tool_specs([{"tool_id": "closeBrowser"}]), context=browser_context)
    navigate = create_navigate_page_tool(browser_context)
    original = _json_tool_result(await open_browser.ainvoke({"url": "about:blank"}))
    rid = _instance_id(original)
    instance_uri = original["browser"]["uri"]
    resource_path = f"/api/v1/resources/{rid}"
    before = (await integration_client.get(resource_path)).json()["data"]
    with pytest.raises(ToolException) as missing:
        await close_browser.ainvoke({"uri": instance_uri.rsplit("/", 1)[0] + "/browser_" + "f" * 32})
    assert _json_tool_result(str(missing.value))["outcome"] == "not_dispatched"
    grant = await _grant(integration_client, rid)
    async with websockets.connect(_browser_websocket_url(browser_plugin_gateway)) as viewer:
        await viewer.send(json.dumps({"type": "attach", "browserId": rid, "grantToken": grant["grant_token"]}))
        assert (await _recv_ws_type(viewer, "attached"))["browserId"] == rid
        with pytest.raises(ToolException) as stopped:
            await close_browser.ainvoke({"uri": instance_uri})
        assert _json_tool_result(str(stopped.value))["code"] == "browser_agent_stop_protected"
        with pytest.raises(ToolException) as last_tab:
            await navigate.ainvoke({"uri": original["uri"], "type": "close_tab"})
        assert _json_tool_result(str(last_tab.value))["code"] == "browser_last_tab_requires_stop"
        after_denial = (await integration_client.get(resource_path)).json()["data"]
        assert after_denial["owner_revision"] == before["owner_revision"]
        assert after_denial["status"] == "running"
        assert after_denial["metadata"]["active_page_id"] == parse_resource_uri(original["uri"]).logical_name
        await viewer.send(json.dumps({"type": "detach"}))
        assert (await _recv_ws_type(viewer, "detached"))["browserId"] == rid
    detached = (await integration_client.get(resource_path)).raise_for_status().json()["data"]
    assert detached["status"] == "running" and detached["metadata"]["active_page_id"] == parse_resource_uri(original["uri"]).logical_name
    dispatch = adapt_agent_tool_node(ToolNode([close_browser])).tools_by_name["closeBrowser"]
    stopped = await dispatch.ainvoke({
        "type": "tool_call", "name": "closeBrowser", "id": "verified-stop", "args": {"uri": instance_uri},
    })
    assert isinstance(stopped, ToolMessage) and stopped.status == "success"
    terminal = _json_tool_result(stopped.content)
    assert terminal == {"uri": instance_uri, "status": "closed"}
    repeated = _json_tool_result(await close_browser.ainvoke({"uri": instance_uri}))
    assert repeated == terminal
    after_stop = (await integration_client.get(resource_path)).json()["data"]
    assert after_stop["reconciliation_status"] == "verified"
    assert after_stop["source_thread"] == before["source_thread"]


@pytest.mark.asyncio
async def test_screenshot_cancelled_after_publication_keeps_original_lease_without_frame_ack(
    browser_context: CustomToolFactoryContext, browser_plugin_gateway: DeveloperToolsGateway,
    integration_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    browser = _json_tool_result(await create_open_browser_page_tool(browser_context).ainvoke({"url": "about:blank"}))
    rid = _instance_id(browser)
    owner = browser_context.browser_resource_owner
    perform = owner._transport.perform
    published = asyncio.Event()
    receipts = []

    async def pause_receipt(resource_id, action, payload, *, actor):
        result = await perform(resource_id, action, payload, actor=actor)
        if action == "screenshot":
            receipts.append(result["screenshot_id"])
            published.set()
            await asyncio.Event().wait()
        return result

    monkeypatch.setattr(owner._transport, "perform", pause_receipt)
    url = _browser_websocket_url(browser_plugin_gateway)
    async with websockets.connect(url) as first, websockets.connect(url) as second:
        for viewer in (first, second):
            grant = await _grant(integration_client, rid)
            await viewer.send(json.dumps({"type": "attach", "browserId": rid, "grantToken": grant["grant_token"]}))
            assert (await _recv_ws_type(viewer, "attached"))["browserId"] == rid
            async with asyncio.timeout(8):
                while isinstance(frame := await viewer.recv(), str):
                    assert json.loads(frame)["type"] != "error", frame
                assert frame[4 + int.from_bytes(frame[:4], "big"):][:2] == b"\xff\xd8"
        # 两端都不确认展示帧，真实截图仍发布。只扣住 HTTP 回执进入 Workspace 的最后一步。
        tool = create_screenshot_page_tool(browser_context)
        pending = asyncio.create_task(tool.ainvoke({"uri": browser["uri"]}))
        try:
            await asyncio.wait_for(published.wait(), 10)
            original, = owner._leases.leases_for_resource(rid)
            assert original.status == "dispatching"
            await first.close()
        finally:
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
    retained, = owner._leases.leases_for_resource(rid)
    assert retained.lease_id == original.lease_id and retained.status == "reconcile_required"
    assert owner._store.get(rid).reconciliation_status == "unknown"
    with pytest.raises(ToolException) as rejected:
        await tool.ainvoke({"uri": browser["uri"]})
    assert _json_tool_result(str(rejected.value))["outcome"] == "not_dispatched"
    screenshot_id, = receipts
    directory = Path(browser_context.workspace_root) / ".bkyd/browser-manager/screenshots"
    image, = directory.glob(f"{rid}-*.png")
    assert image.name == f"{rid}-{screenshot_id}.png" and image.read_bytes().startswith(b"\x89PNG")


@pytest.mark.asyncio
async def test_agent_stop_with_lost_receipt_is_unknown_and_not_replayed(
    browser_context: CustomToolFactoryContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    open_browser = create_open_browser_page_tool(browser_context)
    browser = _json_tool_result(await open_browser.ainvoke({"url": "about:blank"}))
    rid = _instance_id(browser)
    instance_uri = browser["browser"]["uri"]
    owner = browser_context.browser_resource_owner
    perform = owner._transport.perform
    actual_stops: list[str] = []

    async def drop_stop_receipt(resource_id, action, payload, *, actor):
        result = await perform(resource_id, action, payload, actor=actor)
        if action == "close":
            assert result["browser"]["status"] == "closed"
            actual_stops.append(resource_id)
            raise ConnectionError("丢弃真实停止回执")
        return result

    monkeypatch.setattr(owner._transport, "perform", drop_stop_receipt)
    tool = create_close_browser_tool(browser_context)
    dispatch = adapt_agent_tool_node(ToolNode([tool])).tools_by_name["closeBrowser"]
    failure = await dispatch.ainvoke({
        "type": "tool_call", "name": "closeBrowser", "id": "lost-stop", "args": {"uri": instance_uri},
    })
    assert isinstance(failure, ToolMessage) and failure.status == "error"
    receipt = _json_tool_result(failure.content)
    assert (receipt["stage"], receipt["outcome"], receipt["uri"]) == ("stop", "unknown", instance_uri)
    assert receipt["retryable"] is False and receipt["recovery"] == "inspect_resource"
    assert actual_stops == [rid]
    assert owner._store.get(rid).reconciliation_status == "unknown"
    results = _json_tool_result(await create_list_browser_page_tool(browser_context).ainvoke({}))["browsers"]
    observed = next(item for item in results if item["uri"] == instance_uri)
    assert observed["reconciliationStatus"] != "verified"
    assert actual_stops == [rid]


@pytest.mark.asyncio
async def test_policy_changes_without_navigation_and_retains_committed_promotion(
    integration_client: httpx.AsyncClient, browser_context: CustomToolFactoryContext,
) -> None:
    open_browser = create_open_browser_page_tool(browser_context)
    original = _json_tool_result(await open_browser.ainvoke({"url": "about:blank"}))
    rid = _instance_id(original)
    instance_uri = original["browser"]["uri"]
    resource_path = f"/api/v1/resources/{rid}"
    before = (await integration_client.get(resource_path)).json()["data"]
    request = {"action": "resource-policy", "payload": {"policy": "keep_alive"},
               "expected_revision": before["owner_revision"]}
    denied = await integration_client.post(resource_path + "/browser-operation", json=request)
    assert denied.status_code == 409, denied.text
    with pytest.raises(ToolException) as rejected:
        await open_browser.ainvoke({"url": "http://127.0.0.1:9/unsafe-port", "retention_scope": "workspace"})
    receipt = _json_tool_result(str(rejected.value))
    assert {k: receipt[k] for k in ("status", "stage", "uri", "retention_scope")} == {
        "status": "partial", "stage": "navigate", "uri": original["uri"], "retention_scope": "workspace",
    }
    assert receipt["outcome"] == "failed"
    promoted = (await integration_client.get(resource_path)).json()["data"]
    assert promoted["metadata"]["resource_policy"] == "automatic"
    stale = await integration_client.post(resource_path + "/browser-operation", json=request)
    assert stale.status_code == 409, stale.text
    request["expected_revision"] = promoted["owner_revision"]
    applied = await integration_client.post(resource_path + "/browser-operation", json=request)
    assert applied.status_code == 200, applied.text
    saved = applied.json()["data"]["browser"]
    assert saved["resource_id"] == rid
    assert saved["metadata"]["resource_policy"] == "keep_alive"
    assert saved["metadata"]["active_page_id"] == promoted["metadata"]["active_page_id"]
    assert saved["source_thread"] == promoted["source_thread"]
    with pytest.raises(ToolException) as refuse_stop:
        await create_close_browser_tool(browser_context).ainvoke({"uri": instance_uri})
    assert _json_tool_result(str(refuse_stop.value))["outcome"] == "not_dispatched"


@pytest.mark.asyncio
async def test_kept_browser_page_outlives_real_idle_unload(
    integration_client: httpx.AsyncClient, browser_context: CustomToolFactoryContext,
    browser_runtime: WorkspaceToolRuntime, browser_plugin_gateway: DeveloperToolsGateway,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container, session_id, context = browser_runtime
    thread_id = context.thread_binding.thread_id
    tracker = container.thread_residency_tracker
    clock = [0.]
    monkeypatch.setattr(tracker, "_clock", lambda: clock[0])
    lease = await tracker.acquire(
        MutationIntentOwner(session_id, thread_id), require_current_execution_admission(),
        "retained-browser", lambda _session, _thread, _scope: object(),
    )
    lease.release()
    ticker = quote("<title>tick:0</title><script>let n=0;setInterval(()=>document.title='tick:'+ ++n,100);</script>")
    open_browser = create_open_browser_page_tool(browser_context)
    kept = _json_tool_result(await open_browser.ainvoke({"url": "data:text/html," + ticker, "retention_scope": "workspace"}))
    temporary = _json_tool_result(await open_browser.ainvoke({"url": "about:blank", "forceNew": True}))
    rid = _instance_id(kept)
    path = f"/api/v1/resources/{rid}"
    before = (await integration_client.get(path)).raise_for_status().json()["data"]
    policy = await integration_client.post(path + "/browser-operation", json={
        "action": "resource-policy", "payload": {"policy": "keep_alive"}, "expected_revision": before["owner_revision"],
    })
    assert policy.status_code == 200, policy.text
    grant = await _grant(integration_client, rid)
    async with websockets.connect(_browser_websocket_url(browser_plugin_gateway)) as viewer:
        await viewer.send(json.dumps({"type": "attach", "browserId": rid, "grantToken": grant["grant_token"]}))
        assert (await _recv_ws_type(viewer, "attached"))["browserId"] == rid
    clock[0] = 1799.
    assert not await tracker.sweep()
    clock[0] = 1800.
    assert len(await tracker.sweep()) == 1
    assert tracker.snapshot(session_id, thread_id).residency == "cold"
    released = (await integration_client.get(f"/api/v1/resources/{_instance_id(temporary)}"))
    assert released.status_code == 404 or released.raise_for_status().json()["data"]["status"] == "deleted"
    after = (await integration_client.get(path)).raise_for_status().json()["data"]
    assert after["source_thread"] == before["source_thread"]
    assert after["owner_revision"] == before["owner_revision"]
    assert after["metadata"]["active_page_id"] == parse_resource_uri(kept["uri"]).logical_name
    assert after["metadata"]["resource_policy"] == "keep_alive"
    read = {"action": "read", "expected_revision": after["owner_revision"]}
    first = (await integration_client.post(path + "/browser-operation", json=read)).raise_for_status().json()["data"]["browser"]
    start = int(first["metadata"]["title"].split(":")[1])
    async with asyncio.timeout(5):
        while True:
            current = (await integration_client.post(path + "/browser-operation", json=read)).raise_for_status().json()["data"]["browser"]
            assert current["metadata"]["active_page_id"] == parse_resource_uri(kept["uri"]).logical_name
            if int(current["metadata"]["title"].split(":")[1]) > start:
                break
            await asyncio.sleep(0.1)
    stopped = await integration_client.post(path + "/stop", json={"expected_revision": after["owner_revision"]})
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["data"]["status"] == "closed"
    assert stopped.json()["data"]["reconciliation_status"] == "verified"


@pytest.mark.asyncio
async def test_screenshot_failure_reports_stage_and_recovers_through_tool(
    integration_client: httpx.AsyncClient, browser_context: CustomToolFactoryContext,
    browser_plugin_gateway: DeveloperToolsGateway, browser_runtime: WorkspaceToolRuntime,
) -> None:
    container, _session, _invocation = browser_runtime
    created = await integration_client.post("/api/v1/resources/browsers", json={
        "session_id": browser_context.invocation_context.thread_binding.session_id,
        "thread_id": browser_context.invocation_context.thread_binding.thread_id,
        "url": "about:blank",
    })
    assert created.status_code == 200, created.text
    resource = created.json()["data"]
    browser_id = resource["resource_id"]
    root = Path(container.workspace_root)
    destination = root / ".bkyd/browser-manager/screenshots"
    parked = destination.with_name(f"{destination.name}-{browser_id}-backup")
    if destination.exists():
        destination.rename(parked)
    transport = _browser_client(container, browser_plugin_gateway)
    failures: list[dict[str, object]] = []
    screenshot_page = create_screenshot_page_tool(browser_context)
    try:
        destination.write_bytes(b"existing-directory-conflict")
        for mode in ("async", "tool"):
            if mode == "async":
                with pytest.raises(BrowserRequestError) as caught:
                    await transport._json_request(GatewayCall.POST, f"/api/browsers/{browser_id}/screenshot", {})
                failure = caught.value
            else:
                with pytest.raises(ToolException) as caught_tool:
                    await screenshot_page.ainvoke({"uri": _tab_uri(resource)})
                tool_payload = _json_tool_result(str(caught_tool.value))
                failure = caught_tool.value.__cause__
                assert isinstance(failure, BrowserRequestError)
                assert (tool_payload["stage"], tool_payload["outcome"]) == ("screenshot", "failed")
                assert tool_payload["code"] == failure.code
                assert str(root) not in json.dumps(tool_payload)
            assert failure.status == 500
            assert failure.code in {"EEXIST", "ENOTDIR", "EPERM"}
            assert failure.payload["error"].startswith(f"保存浏览器截图失败: browser_id={browser_id}, screenshot_id=screenshot_")
            assert failure.payload["error"].endswith(f"stage=目录创建, code={failure.code}")
            assert failure.payload["operation_outcome"] == "failed"
            assert str(root) not in json.dumps(failure.payload)
            assert str(root) not in str(failure)
            failures.append(failure.payload)
            assert destination.read_bytes() == b"existing-directory-conflict"
        observed = await integration_client.get(f"/api/v1/resources/{browser_id}")
        assert observed.status_code == 200, observed.text
        assert observed.headers["X-Request-ID"] == observed.json()["request_id"]
        assert observed.json()["data"]["reconciliation_status"] == "verified"
        assert container.browser_resource_owner._leases.leases_for_resource(browser_id) == []
        records = json.loads((root / ".bkyd/browser-manager/browsers.json").read_text())
        record, = [item for item in records["browsers"] if item["browser_id"] == browser_id]
        assert str(root) not in json.dumps(record)
        assert "screenshot_error" not in record
        artifacts = TestRunContext.from_test_file(Path(__file__)).prepare().artifacts_dir
        diagnostics = _browser_plugin_log(browser_plugin_gateway)
        assert "[browser-state-store] 保存浏览器截图失败" in diagnostics
        assert str(destination) in diagnostics
        destination.unlink()
        if parked.exists():
            parked.rename(destination)
        saved = _json_tool_result(await screenshot_page.ainvoke({"uri": _tab_uri(resource)}))
        assert saved["mime_type"] == "image/png"
        assert str(root) not in json.dumps(saved)
        artifact_id, route = _screenshot_http_parts(saved, browser_id)
        artifact_path = destination / f"{browser_id}-{artifact_id}.png"
        expected = artifact_path.read_bytes()
        assert expected.startswith(b"\x89PNG\r\n\x1a\n")
        assert len(expected) == saved["byte_length"]
        status, body = await asyncio.to_thread(
            _read_http, _browser_http_request(browser_plugin_gateway, route),
        )
        assert status == 200 and body == expected
        (artifacts / f"screenshot-failure-{time.time_ns()}.json").write_text(json.dumps({
            "transport_failures": failures, "resource_response": observed.json(),
            "node_record": record, "recovered_screenshot": saved,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        if destination.is_file():
            destination.unlink()
        if parked.exists():
            parked.rename(destination)
        deleted = await _delete(integration_client, browser_id)
        assert deleted.status_code == 200, deleted.text


@pytest.mark.asyncio
async def test_tool_runtime_reentry_retains_cancelled_queue_and_releases_holder(
    integration_workspace_root_path: str, integration_startup_mount: MountedWorkspace,
) -> None:
    from app.core.session_lifecycle_gate import ThreadExecutionHolderGate

    workspace = Path(integration_workspace_root_path)
    previous = None
    facts = []
    for _attempt in range(2):
        async with workspace_tool_runtime(workspace, startup_mount=integration_startup_mount) as (container, session_id, invocation):
            thread_id = invocation.thread_binding.thread_id
            admission = require_current_execution_admission(langgraph_thread_id=thread_id)
            record = container.checkpointer.execution_queue_record(session_id, thread_id, admission.job_id)
            assert record.phase == "started"
            assert record.cursor.admission == admission
            selection = await container.session_service.thread_selection(session_id, thread_id)
            assert record.input.agent_id == selection.agent_id
            accepted = container.checkpointer.accepted_user_message(
                session_id, thread_id=thread_id, job_id=admission.job_id,
                message_id=record.input.message_id,
            )[1]
            assert accepted.id == record.input.message_id
            assert accepted.content == "运行真实 工作区资源工具"
            async with ThreadExecutionHolderGate(workspace / ".bkyd/sessions").lock_for(session_id, thread_id) as competing:
                assert competing.acquired is False
            if previous is not None:
                prior_session, prior_thread, prior_job = previous
                settled = container.checkpointer.execution_queue_record(prior_session, prior_thread, prior_job)
                assert (settled.phase, settled.outcome) == ("terminal", "cancelled")
                assert await container.execution_queue_service.records(session_id=prior_session) == ()
            facts.append({"session_id": session_id, "thread_id": thread_id, "job_id": admission.job_id,
                          "message_id": record.input.message_id, "claim_generation": record.claim_generation})
            previous = session_id, thread_id, admission.job_id
        async with ThreadExecutionHolderGate(workspace / ".bkyd/sessions").lock_for(session_id, thread_id) as released:
            assert released.acquired is True
    artifacts = TestRunContext.from_test_file(Path(__file__)).prepare().artifacts_dir
    (artifacts / f"tool-runtime-reentry-{time.time_ns()}.json").write_text(
        json.dumps(facts, ensure_ascii=False, indent=2), encoding="utf-8",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("native_failure", ["filesystem", "esm-loader", "commonjs-loader"])
async def test_script_native_failure_keeps_paths_out_of_http_and_operation_records(
    integration_client: httpx.AsyncClient, browser_context: CustomToolFactoryContext,
    browser_runtime: WorkspaceToolRuntime, browser_plugin_gateway: DeveloperToolsGateway,
    native_failure: str,
) -> None:
    container, _session, _invocation = browser_runtime
    created = await integration_client.post("/api/v1/resources/browsers", json={
        "session_id": browser_context.invocation_context.thread_binding.session_id,
        "thread_id": browser_context.invocation_context.thread_binding.thread_id,
        "url": "about:blank",
    })
    assert created.status_code == 200, created.text
    resource = created.json()["data"]
    browser_id = resource["resource_id"]
    root = Path(container.workspace_root)
    # 用真实文件阻挡截图父目录，异常由原生 Playwright/文件系统产生。
    blocker = root / "script-output-parent"
    blocker.write_bytes(b"keep-original-file")
    native_path = str(blocker / "screenshot.png")
    payload = {"code": f"await page.screenshot({{path: {json.dumps(native_path)}}});"}
    if native_failure == "esm-loader":
        missing_module = root / "missing-script-module.mjs"
        native_path = str(missing_module)
        payload = {"code": f"await import({json.dumps(missing_module.as_uri())});"}
    elif native_failure == "commonjs-loader":
        missing_module = root / "missing-script-module.cjs"
        native_path = str(missing_module)
        payload = {"code": (
            "const {createRequire} = await import('node:module');"
            f"createRequire({json.dumps((root / 'script-entry.cjs').as_uri())})"
            f"({json.dumps(str(missing_module))});"
        )}
    transport = _browser_client(container, browser_plugin_gateway)
    command = {"action": "run", "expected_revision": resource["owner_revision"]}
    receipts: list[dict[str, object]] = []
    for mode in ("async", "api"):
        if mode == "api":
            failed = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json={**command, "payload": payload})
            assert failed.status_code == 500, failed.text
            assert failed.json()["request_id"] == failed.headers["X-Request-ID"]
            detail = failed.json()["detail"]
            assert detail == f"BrowserRequestError: {receipts[0]['error']} (code={receipts[0]['code']})"
            assert str(root) not in failed.text
        else:
            with pytest.raises(BrowserRequestError) as caught:
                await transport._json_request(GatewayCall.POST, f"/api/browsers/{browser_id}/run", payload)
            failure = caught.value
            assert failure.status == 500
            assert isinstance(failure.code, str) and failure.code
            receipt = failure.payload
            assert isinstance(receipt, dict)
            assert receipt["code"] == failure.code
            assert receipt["operation_outcome"] == "failed"
            assert f"browser_id={browser_id}" in receipt["error"]
            assert "page_id=" in receipt["error"] and "stage=run_code" in receipt["error"]
            assert "code=" in receipt["error"]
            assert str(root) not in json.dumps(receipt)
            receipts.append(receipt)
        observed = (await integration_client.get(f"/api/v1/resources/{browser_id}")).json()["data"]
        assert observed["reconciliation_status"] == "verified"
        assert observed["metadata"]["last_operation"]["status"] == "failed"
        assert observed["metadata"]["last_operation"]["error"] == receipts[0]["error"]
        assert str(root) not in json.dumps(observed)
        records = json.loads((root / ".bkyd/browser-manager/browsers.json").read_text())
        record, = [item for item in records["browsers"] if item["browser_id"] == browser_id]
        assert record["last_operation"] == observed["metadata"]["last_operation"]
        assert str(root) not in json.dumps(record)
        assert blocker.read_bytes() == b"keep-original-file"
        assert container.browser_resource_owner._leases.leases_for_resource(browser_id) == []
    user_error = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json={
        **command, "payload": {"code": "throw Object.assign(new Error('脚本校验 marker'), {code: 'user_script_validation'});"},
    })
    assert user_error.status_code == 500, user_error.text
    assert user_error.json()["detail"] == "BrowserRequestError: 脚本校验 marker (code=user_script_validation)"
    assert user_error.json()["request_id"] == user_error.headers["X-Request-ID"]
    recovered = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json={
        **command, "payload": {"code": "return {marker: 'script-retry-ok', url: page.url()};"},
    })
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["data"]["result"] == {"marker": "script-retry-ok", "url": "about:blank"}
    artifacts = TestRunContext.from_test_file(Path(__file__)).prepare().artifacts_dir
    diagnostics = _browser_plugin_log(browser_plugin_gateway)
    assert "[browser-runtime] 资源生命周期操作失败" in diagnostics
    assert native_path in diagnostics
    (artifacts / f"script-native-failure-{time.time_ns()}.json").write_text(json.dumps({
        "transport_receipts": receipts, "api_status": failed.status_code, "api_body": failed.json(),
        "owner_projection": observed, "node_record": record, "user_error": user_error.json(), "recovered": recovered.json(),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    deleted = await _delete(integration_client, browser_id)
    assert deleted.status_code == 200, deleted.text


@pytest.mark.asyncio
async def test_state_publish_failure_reports_workspace_stage_and_requires_settlement(
    integration_client: httpx.AsyncClient,
    browser_plugin_gateway: DeveloperToolsGateway, browser_runtime: WorkspaceToolRuntime,
) -> None:
    container, _session, _invocation = browser_runtime
    created = await integration_client.post("/api/v1/resources/browsers", json={"url": "about:blank", "retention_scope": "workspace"})
    assert created.status_code == 200, created.text
    resource = created.json()["data"]
    browser_id = resource["resource_id"]
    root = Path(container.workspace_root)
    state_file = root / ".bkyd/browser-manager/browsers.json"
    published_bytes = state_file.read_bytes()
    backup = state_file.with_suffix(".published-test-backup")
    state_file.rename(backup)
    state_file.mkdir()
    command = {"action": "resource-policy", "expected_revision": resource["owner_revision"],
               "payload": {"policy": "keep_alive"}}
    try:
        failed = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json=command)
        assert failed.status_code == 500, failed.text
        assert failed.json()["request_id"] == failed.headers["X-Request-ID"]
        message = failed.json()["detail"]
        assert f"写入浏览器状态失败: workspace_id={container.workspace_id}, artifact=browser_records, stage=文件发布" in message
        assert any(f"code={code}" in message for code in ("EISDIR", "EPERM", "EEXIST"))
        assert str(root) not in failed.text
        assert state_file.is_dir() and list(state_file.iterdir()) == []
        assert backup.read_bytes() == published_bytes
        assert list(state_file.parent.glob("browsers.json.*.tmp")) == []
        observed = (await integration_client.get(f"/api/v1/resources/{browser_id}")).json()["data"]
        assert observed["reconciliation_status"] == "unknown"
        assert "resource-policy" not in observed["available_actions"]
        assert container.browser_resource_owner._leases.leases_for_resource(browser_id)
    finally:
        state_file.rmdir()
        backup.rename(state_file)
    # 发布失败留下未核实的原操作，禁止重放策略写入，恢复存储后由显式停止结算。
    blocked = await integration_client.post(f"/api/v1/resources/{browser_id}/browser-operation", json=command)
    assert blocked.status_code == 409, blocked.text
    stopped = await integration_client.post(f"/api/v1/resources/{browser_id}/stop", json={"expected_revision": resource["owner_revision"]})
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["data"]["reconciliation_status"] == "verified"
    assert not container.browser_resource_owner._leases.leases_for_resource(browser_id)
    records = json.loads(state_file.read_text())
    record, = [entry for entry in records["browsers"] if entry["browser_id"] == browser_id]
    assert record["status"] == "closed"
    assert str(root) not in json.dumps(record)
    diagnostics = _browser_plugin_log(browser_plugin_gateway)
    assert "[browser-state-store] 写入浏览器状态失败" in diagnostics
    assert str(state_file) in diagnostics


async def test_agent_peer_uses_browser_by_uri_without_default_reuse(
    browser_context: CustomToolFactoryContext, browser_runtime: WorkspaceToolRuntime,
    browser_plugin_gateway: DeveloperToolsGateway,
) -> None:
    original = _json_tool_result(await create_open_browser_page_tool(browser_context).ainvoke({"url": "about:blank"}))
    rid = _instance_id(original)
    instance_uri = original["browser"]["uri"]
    owner = browser_context.browser_resource_owner
    before = await owner.get_resource(rid)
    gateway = browser_plugin_gateway
    wrong_workspace = await gateway.client.get(
        gateway.http_service_url(f"/api/browsers/{rid}"),
        headers={**gateway.workspace_headers, "X-Backyard-Workspace-Id": str(uuid4())},
    )
    assert wrong_workspace.status_code == 422 and "插件实例与请求工作区不一致" in wrong_workspace.text
    async with workspace_tool_session(browser_runtime[0]) as (_, _, peer):
        context = replace(browser_context, invocation_context=peer)
        pages = _json_tool_result(await create_list_browser_page_tool(context).ainvoke({}))
        assert not pages["browsers"]
        own = _json_tool_result(await create_open_browser_page_tool(context).ainvoke({"url": "about:blank"}))
        assert _instance_id(own) != rid
        run = create_run_playwright_code_tool(context)
        result = _json_tool_result(await run.ainvoke({
            "uri": original["uri"], "code": "return await page.title()",
        }))
        assert result["result"] == ""
        with pytest.raises(ToolException) as rejected:
            await run.ainvoke({"uri": instance_uri + "/tabs/page_" + "f" * 32,
                               "code": "return await page.evaluate(() => document.title = 'wrong')"})
        assert _json_tool_result(str(rejected.value))["code"] == "browser_tab_stale"
        assert (await owner.get_resource(rid))["title"] != "wrong"
        assert (await owner.get_resource(rid))["source_thread"] == before["source_thread"]
        stopped = _json_tool_result(await create_close_browser_tool(context).ainvoke({"uri": instance_uri}))
        assert stopped == {"uri": instance_uri, "status": "closed"}


@pytest.mark.asyncio
async def test_tab_and_document_references_never_fall_back_to_selectors(
    browser_context: CustomToolFactoryContext, integration_client: httpx.AsyncClient,
) -> None:
    page_url = "data:text/html;charset=utf-8," + quote("""
        <button id="first" draggable="true">first</button><button id="second">second</button>
        <script>
        window.actions = [];
        for (const type of ["mousedown", "click", "dragstart"]) {
            document.addEventListener(type, event => window.actions.push([type, event.target.id]));
        }
        </script>
    """)
    context = browser_context
    navigate = create_navigate_page_tool(context)
    read = create_read_page_tool(context)
    click = create_click_element_tool(context)
    drag = create_drag_element_tool(context)
    run = create_run_playwright_code_tool(context)
    first = _json_tool_result(await create_open_browser_page_tool(context).ainvoke({"url": page_url}))
    instance = first["browser"]["uri"]

    async def references(uri: str) -> list[str]:
        snapshot = _json_tool_result(await read.ainvoke({"uri": uri}))
        assert snapshot["uri"] == uri
        refs = re.findall(r"\[ref=([^\]]+)\]", snapshot["summary"])
        assert len(refs) == 2, snapshot
        return refs

    async def actions(uri: str) -> list:
        result = await run.ainvoke({"uri": uri, "code": "return await page.evaluate(() => window.actions);"})
        return _json_tool_result(result)["result"]

    try:
        a, b = await references(first["uri"])
        other = _json_tool_result(await navigate.ainvoke({"uri": instance, "type": "new_tab", "url": page_url}))
        x, y = await references(other["uri"])
        assert first["uri"] != other["uri"] and len({a, b, x, y}) == 4
        for tool, target in (
            (click, {"ref": a, "selector": "#first"}),
            (drag, {"fromRef": a, "fromSelector": "#first", "toRef": y}),
            (drag, {"fromRef": x, "toRef": b, "toSelector": "#second"}),
        ):
            with pytest.raises(ToolException, match="browser_stale_element_ref"):
                await tool.ainvoke({"uri": other["uri"], **target})
        assert await actions(other["uri"]) == await actions(first["uri"]) == []
        refreshed = _json_tool_result(await navigate.ainvoke({"uri": first["uri"], "type": "reload"}))
        assert refreshed["uri"] == first["uri"]
        with pytest.raises(ToolException, match="browser_stale_element_ref"):
            await click.ainvoke({"uri": first["uri"], "ref": a, "selector": "#first"})
        fresh, _ = await references(first["uri"])
        assert fresh != a and await actions(first["uri"]) == []
        await click.ainvoke({"uri": first["uri"], "ref": fresh})
        await click.ainvoke({"uri": other["uri"], "selector": "#second"})
        assert (await actions(first["uri"]))[-1] == ["click", "first"]
        assert (await actions(other["uri"]))[-1] == ["click", "second"]
    finally:
        deleted = await _delete(integration_client, _instance_id(first))
        assert deleted.status_code == 200, deleted.text


@pytest.mark.asyncio
async def test_real_browser_default_navigation_keeps_user_form_and_rejects_replaced_tab(
    browser_context: CustomToolFactoryContext, integration_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    binding = browser_context.invocation_context.thread_binding
    source = {"session_id": binding.session_id, "thread_id": binding.thread_id}
    url = "data:text/html," + quote("<title>same</title><input value='unchanged'>")
    opened = (await integration_client.post("/api/v1/resources/browsers", json={**source, "url": url})).raise_for_status()
    user = opened.json()["data"]
    user_uri = _tab_uri(user)
    assert user["metadata"]["creator_kind"] == "user"
    owner = browser_context.browser_resource_owner
    start = create_open_browser_page_tool(browser_context)
    navigate = create_navigate_page_tool(browser_context)
    inspect = create_run_playwright_code_tool(browser_context)
    listing = create_list_browser_page_tool(browser_context)

    async def form(uri: str) -> str:
        return _json_tool_result(await inspect.ainvoke({
            "uri": uri, "code": "return await page.locator('input').inputValue();",
        }))["result"]

    await inspect.ainvoke({"uri": user_uri, "code": "await page.locator('input').fill('user draft');"})
    first = _json_tool_result(await start.ainvoke({"url": url}))
    second = _json_tool_result(await start.ainvoke({"url": url, "forceNew": True, "retention_scope": "workspace"}))
    rid = _instance_id(second)
    assert not first["reused"] and not second["reused"]
    assert (await owner.get_resource(rid))["creator_kind"] == "agent"
    assert len({first["uri"], second["uri"], user_uri}) == 3
    expected = {user["resource_id"], _instance_id(first), rid}
    for scope in ({}, {"scope": "workspace"}):
        items = _json_tool_result(await listing.ainvoke(scope))["browsers"]
        assert expected <= {parse_resource_uri(item["uri"]).logical_name for item in items}
    assert await form(user_uri) == "user draft"
    reuse = _json_tool_result(await start.ainvoke({"url": url}))
    assert reuse["reused"] and reuse["uri"] == second["uri"]
    args = {"expected_revision": (await owner.get_resource(rid))["owner_revision"], "holder_id": "user:lock"}
    for locked in (True, False):
        await owner.perform(rid, action="agent-lock", payload={"locked": locked, "owner_id": "user_real_lock_owner"},
                            operation_id=f"control-{locked}", **args)
        if locked:
            alternative = _json_tool_result(await start.ainvoke({"url": url}))
            assert alternative["reused"] and alternative["uri"] == first["uri"]
    active = _json_tool_result(await navigate.ainvoke({"uri": second["browser"]["uri"], "type": "new_tab", "url": url}))
    # 在原 owner 已选定目标、尚未派发时，使用真实页面操作关闭并重建同名、同网址的标签。
    select = BrowserOperations.reusable_browser
    replacements = []

    async def replace_selected(operation):
        selected = await select(operation)
        assert selected["browser_id"] == rid
        assert selected["active_page_id"] == parse_resource_uri(active["uri"]).tail_segments[-1]
        await navigate.ainvoke({"uri": active["uri"], "type": "close_tab"})
        replacement = _json_tool_result(await navigate.ainvoke({
            "uri": second["browser"]["uri"], "type": "new_tab", "url": url,
        }))
        replacements.append(replacement["uri"])
        return selected

    monkeypatch.setattr(BrowserOperations, "reusable_browser", replace_selected)
    with pytest.raises(ToolException, match="browser_tab_stale"):
        await start.ainvoke({"url": "data:text/html,<title>wrong target</title>"})
    replacement, = replacements
    assert replacement != active["uri"]
    assert await form(user_uri) == "user draft"
    for uri in (first["uri"], second["uri"], replacement):
        assert await form(uri) == "unchanged"
    for target in expected:
        assert (await _delete(integration_client, target)).status_code == 200


@pytest.fixture
async def browser_network_targets():
    requests = {"proxy": [], "direct": []}

    async def respond(reader, writer, route):
        try:
            lines = await reader.readuntil(b"\r\n\r\n")
            target = lines.split(b" ")[1].decode()
            if lines.startswith(b"GET "):
                requests[route].append(target)
            body = f"<title>{route}</title><p>{route}</p>".encode()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\n\r\n" + body)
            await writer.drain()
        except asyncio.IncompleteReadError as error:
            assert not error.partial
        finally:
            writer.close()
            await writer.wait_closed()

    proxy = await asyncio.start_server(lambda r, w: respond(r, w, "proxy"), "127.0.0.1", 0)
    direct = await asyncio.start_server(lambda r, w: respond(r, w, "direct"), "127.0.0.1", 0)
    async with proxy, direct:
        yield requests, f"http://127.0.0.1:{proxy.sockets[0].getsockname()[1]}", f"http://127.0.0.1:{direct.sockets[0].getsockname()[1]}"


@pytest.mark.asyncio
async def test_browser_network_binding_and_cold_wake(
    browser_context: CustomToolFactoryContext, integration_client: httpx.AsyncClient,
    integration_workspace_config_path: str, browser_network_targets, browser_plugin_artifacts: Path,
) -> None:
    requests, proxy, base = browser_network_targets
    path = Path(integration_workspace_config_path)
    config = json.loads(path.read_text(encoding="utf-8"))
    service = browser_context.config_service
    browser = browser_context.browser_resource_owner
    start = create_open_browser_page_tool(browser_context)
    navigate = create_navigate_page_tool(browser_context)
    original = {"mode": "explicit", "url": proxy, "bypass": ["localhost"]}

    async def configure(policy):
        config.setdefault("profiles", {})["office"] = {"settings": {"network": {"proxy": policy}}}
        config["settings"]["workspace"].setdefault("tooling", {})["network"] = {
            "profiles": {"office": {"label": "办公代理", "config_ref": "#/profiles/office"}},
            "defaults": {"openBrowserPage": "office"},
        }
        path.write_text(json.dumps(config), encoding="utf-8")
        assert await service.reload()

    await configure(original)
    first = _json_tool_result(await start.ainvoke({"url": base + "/first"}))
    assert first["network_profile"] == "office" and base + "/first" in requests["proxy"]
    rid = _instance_id(first)
    direct = _json_tool_result(await start.ainvoke({
        "url": base + "/direct", "network_profile": "direct", "retention_scope": "workspace",
    }))
    assert not direct["reused"] and direct["network_profile"] == "direct" and "/direct" in requests["direct"]
    assert (await browser.get_resource(rid))["retention_scope"] == "thread"
    forced = _json_tool_result(await start.ainvoke({"url": base + "/forced", "network_profile": "direct", "forceNew": True}))
    assert len({rid, _instance_id(direct), _instance_id(forced)}) == 3
    bypass = _json_tool_result(await start.ainvoke({"url": base.replace("127.0.0.1", "localhost") + "/bypass"}))
    assert bypass["reused"] and bypass["uri"] == first["uri"] and "/bypass" in requests["direct"]
    await configure({"mode": "direct"})
    changed = _json_tool_result(await start.ainvoke({"url": base + "/changed"}))
    assert not changed["reused"] and "/changed" in requests["direct"]
    await navigate.ainvoke({"uri": first["browser"]["uri"], "type": "new_tab", "url": base + "/old"})
    assert base + "/old" in requests["proxy"]
    with pytest.raises(ToolException, match="网络出口不可用"):
        await start.ainvoke({"url": base + "/invalid", "network_profile": "missing"})

    async def manage(action):
        revision = (await browser.get_resource(rid))["owner_revision"]
        return await integration_client.post(f"/api/v1/resources/{rid}/browser-operation",
                                             json={"action": action, "expected_revision": revision})

    for action in ("freeze", "discard"):
        response = await manage(action)
        assert response.status_code == 200, response.text
    previous = requests["proxy"].count(base + "/old")
    rejected = await manage("wake")
    assert rejected.status_code == 409 and "browser_network_changed" in rejected.text, rejected.text
    assert (await browser.get_resource(rid))["resource_state"] == "discarded"
    assert requests["proxy"].count(base + "/old") == previous and "/old" not in requests["direct"]
    await configure(original)
    recovered = await manage("wake")
    assert recovered.status_code == 200, recovered.text
    assert requests["proxy"].count(base + "/old") == previous + 1
    assert not any("invalid" in url for urls in requests.values() for url in urls)
    (browser_plugin_artifacts / "network-routes.json").write_text(json.dumps(requests), encoding="utf-8")


@pytest.mark.skipif(os.environ.get("BACKYARD_TEST_ISOLATED_SECRET_SERVICE") != "1", reason="需要隔离 Secret Service 和 Xtigervnc")
@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["office", "direct"])
async def test_persistent_browser_network(
    browser_context: CustomToolFactoryContext, integration_client: httpx.AsyncClient, selection: str,
    integration_workspace_config_path: str, browser_network_targets,
) -> None:
    requests, proxy, base = browser_network_targets
    path = Path(integration_workspace_config_path)
    config = json.loads(path.read_text(encoding="utf-8"))
    config.setdefault("profiles", {})["office"] = {"settings": {"network": {"proxy": {"mode": "explicit", "url": proxy}}}}
    config["settings"]["workspace"].setdefault("tooling", {})["network"] = {
        "profiles": {"office": {"label": "测试代理", "config_ref": "#/profiles/office"}},
        "defaults": {"openBrowserPage": selection},
    }
    path.write_text(json.dumps(config), encoding="utf-8")
    assert await browser_context.config_service.reload()
    response = await integration_client.post("/api/v1/resources/browsers/persistent/open")
    assert response.status_code == 200, response.text
    resource = response.json()["data"]
    assert resource["metadata"]["network_binding"]["profile"] == selection
    rid = resource["resource_id"]
    navigation = await integration_client.post(f"/api/v1/resources/{rid}/browser-operation", json={
        "action": "navigate", "expected_revision": resource["owner_revision"],
        "payload": {"type": "url", "url": base + "/persistent", "tab_id": resource["metadata"]["active_page_id"],
                    "runtime_generation": resource["metadata"]["runtime_generation"]},
    })
    assert navigation.status_code == 200, navigation.text
    assert (base + "/persistent" in requests["proxy"]) == (selection == "office")
    assert ("/persistent" in requests["direct"]) == (selection == "direct")
    opened = _json_tool_result(await create_open_browser_page_tool(browser_context).ainvoke({"url": base + "/agent"}))
    assert _instance_id(opened) != rid and not opened["reused"]
    stopped = await integration_client.post(f"/api/v1/resources/{rid}/stop", json={"expected_revision": resource["owner_revision"]})
    assert stopped.status_code == 200, stopped.text
