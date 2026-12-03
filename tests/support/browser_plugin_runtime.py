"""真实 Gateway Browser 插件、owner 挂载与可控的在途操作。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from app.core.mounted_workspaces import MountedWorkspace
from app.core.workspace_identity import load_or_create_workspace_id
from app.services.infrastructure.browser_manager_client import BrowserManagerClient
from app.services.infrastructure.config_service import ConfigService
from tests.harness.python.developer_tools_gateway import (
    DeveloperToolsGateway,
    developer_tools_gateway_for_workspace,
)
from tests.harness.python.run_context import TestRunContext
from tests.support.workspaces import (
    clear_test_provider_api_keys,
    install_test_workspace_config,
    prepare_default_test_workspace,
    render_test_workspace_config,
)


@asynccontextmanager
async def _open_browser_plugin(
    request: pytest.FixtureRequest,
    workspace_root: str,
    config_path: str,
    monkeypatch: pytest.MonkeyPatch,
    port: int,
    package_root: Path,
    *,
    companion_plugin_ids: tuple[str, ...] = (),
) -> AsyncIterator[tuple[DeveloperToolsGateway, Path, TestRunContext]]:
    with TestRunContext.from_test_file(request.path) as run:
        runtime = run.runtime_root_for_node(request.node.nodeid)
        runtime.mkdir(parents=True, exist_ok=True)
        for name in ("TMPDIR", "TMP", "TEMP"):
            monkeypatch.setenv(name, str(runtime))
        root = prepare_default_test_workspace(
            workspace_root=Path(workspace_root) / uuid4().hex,
            template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
        )
        install_test_workspace_config(
            workspace_root=root, config_path=Path(config_path),
            schema_path=Path.cwd() / "configs/workspace_schema.jsonc",
        )
        home = run.boxteam_home_for_node(request.node.nodeid)
        monkeypatch.setenv("BOXTEAM_HOME", str(home))
        async with developer_tools_gateway_for_workspace(
            root, run.artifacts_dir, port, home,
            plugin_id="browser", companion_plugin_ids=companion_plugin_ids,
            prepared_package_root=package_root,
        ) as gateway:
            yield gateway, root, run


@pytest.fixture
async def browser_plugin(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    integration_config_path: str,
    monkeypatch: pytest.MonkeyPatch,
    unused_tcp_port: int,
    prepared_developer_tools_package: Path,
) -> AsyncIterator[tuple[DeveloperToolsGateway, Path, TestRunContext]]:
    async with _open_browser_plugin(
        request, integration_workspace_root_path, integration_config_path,
        monkeypatch, unused_tcp_port, prepared_developer_tools_package,
    ) as plugin:
        yield plugin


@asynccontextmanager
async def _browser_client(
    runtime: tuple[DeveloperToolsGateway, Path, TestRunContext],
) -> AsyncIterator[tuple[BrowserManagerClient, Path, TestRunContext]]:
    gateway, root, run = runtime
    client = BrowserManagerClient(
        workspace_id=gateway.workspace_id,
        config_service=ConfigService(workspace_root=root),
        gateway_url=gateway.gateway_url,
        binding=gateway.binding,
    )
    try:
        yield client, root, run
    finally:
        await client.aclose()


@pytest.fixture
async def browser_client(
    browser_plugin: tuple[DeveloperToolsGateway, Path, TestRunContext],
) -> AsyncIterator[tuple[BrowserManagerClient, Path, TestRunContext]]:
    async with _browser_client(browser_plugin) as client:
        yield client


@pytest.fixture
async def resource_client(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    integration_config_path: str,
    monkeypatch: pytest.MonkeyPatch,
    unused_tcp_port: int,
    prepared_developer_tools_package: Path,
) -> AsyncIterator[tuple[BrowserManagerClient, Path, TestRunContext]]:
    async with (
        _open_browser_plugin(
            request, integration_workspace_root_path, integration_config_path,
            monkeypatch, unused_tcp_port, prepared_developer_tools_package,
            companion_plugin_ids=("terminal",),
        ) as plugin,
        _browser_client(plugin) as client,
    ):
        yield client


@pytest.fixture
def resource_owner_mount(
    resource_client: tuple[BrowserManagerClient, Path, TestRunContext],
) -> MountedWorkspace:
    _client, root, _run = resource_client
    return MountedWorkspace(load_or_create_workspace_id(root), root)


@pytest.fixture
def resource_workspace(
    resource_client: tuple[BrowserManagerClient, Path, TestRunContext],
) -> tuple[BrowserManagerClient, Path, TestRunContext]:
    _browser, root, _run = resource_client
    # 此测试不调用模型，仅覆盖资源入口；隔离配置不能依赖个人 Provider 凭据。
    config_path = root / ".boxteam/workspace.jsonc"
    config = json.loads(render_test_workspace_config(config_path.read_text(encoding="utf-8")))
    clear_test_provider_api_keys(config, endpoint="http://127.0.0.1:1/v1")
    config_path.write_text(json.dumps(config, ensure_ascii=False) + "\n", encoding="utf-8")
    return resource_client


async def browser_process_health(gateway: DeveloperToolsGateway) -> dict:
    async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
        response = await client.get(gateway.process_health_url)
    response.raise_for_status()
    health = response.json()
    assert health["ok"] is True
    assert health["workspace_id"] == gateway.workspace_id
    return health


@pytest.fixture
async def owner_mount(
    browser_client: tuple[BrowserManagerClient, Path, TestRunContext],
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[MountedWorkspace]:
    _client, root, run = browser_client
    home = run.boxteam_home_for_node(request.node.nodeid)
    monkeypatch.setenv("BOXTEAM_HOME", str(home))
    yield MountedWorkspace(load_or_create_workspace_id(root), root)


@pytest.fixture
async def blocked_action() -> AsyncIterator[tuple[str, asyncio.Event, asyncio.Event]]:
    arrived = asyncio.Event()
    release = asyncio.Event()
    handlers: list[asyncio.Task[None]] = []

    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            arrived.set()
            await release.wait()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        handlers.append(asyncio.create_task(respond(reader, writer)))

    async with await asyncio.start_server(accept, "127.0.0.1", 0) as server:
        try:
            yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/", arrived, release
        finally:
            release.set()
            if handlers:
                await asyncio.wait_for(asyncio.gather(*handlers), 5)
