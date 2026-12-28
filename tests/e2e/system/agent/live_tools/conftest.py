from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from tests.e2e.system.agent.live_tools.harness import LiveTools, data
from tests.harness.python.run_context import TestRunContext
from tests.support.api_waiters import wait_for_workspace_ready
from tests.support.developer_tools import (
    enable_developer_tools_plugins,
    seed_developer_tools_package,
)
from tests.support.model_stream.config import (
    live_workspace_config as live_workspace_config,  # noqa: PLC0414
)
from tests.support.model_stream.live_requests import live_composition
from tests.support.ports import TestFilePorts
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)


@pytest.fixture(scope="module")
def live_gateway_plugins() -> tuple[str, ...]:
    return ()


@pytest.fixture(scope="module")
async def live_gateway(
    request: pytest.FixtureRequest,
    e2e_workspace_root_path: str,
    e2e_workspace_config_path: str,
    e2e_service_ports: TestFilePorts,
    live_gateway_plugins: tuple[str, ...],
    e2e_model_environment: dict[str, str],
) -> AsyncIterator[tuple[str, dict[str, str]]]:
    context = TestRunContext.from_test_file(request.path)
    home = context.backyard_home_for_node(request.node.nodeid)
    package = (
        seed_developer_tools_package(request.getfixturevalue("prepared_developer_tools_package"), home)
        if live_gateway_plugins else None
    )
    port = e2e_service_ports.port(1)
    url = f"http://127.0.0.1:{port}"
    asgi_app, observer_env = live_composition(context.run_root / "artifacts", target="gateway")
    gateway = start_gateway_process(
        workspace_root=Path(e2e_workspace_root_path), default_backend_url=None, port=port,
        backyard_home=home, artifacts_dir=context.run_root / "artifacts",
        asgi_app=asgi_app,
        extra_env={**observer_env, **e2e_model_environment, "BACKYARD_DEFAULT_BACKEND_PORT": str(e2e_service_ports.port(0))},
    )
    try:
        async with httpx.AsyncClient(base_url=url, headers=LOCAL_TOKEN_HEADERS, timeout=60, trust_env=False) as setup:
            active = data(await setup.get("/api/gateway/workspaces"))["active_workspace"]
            gateway_id, workspace_id = active["gateway_id"], active["workspace_id"]
            headers = {
                **LOCAL_TOKEN_HEADERS,
                "X-Backyard-Workspace-Id": workspace_id,
                "X-Backyard-Target-Gateway-Id": gateway_id,
            }
            setup.headers.update(headers)
            await wait_for_workspace_ready(setup, workspace_id)
            assert data(await setup.get("/api/v1/workspace"))["workspace_id"] == workspace_id
            if package is not None:
                await enable_developer_tools_plugins(
                    setup, gateway_id=gateway_id, workspace_id=workspace_id,
                    plugin_ids=live_gateway_plugins, package_version=package.name,
                )
        yield url, headers
    finally:
        close_gateway_process(gateway)


@pytest.fixture
async def client(live_gateway: tuple[str, dict[str, str]]) -> AsyncIterator[httpx.AsyncClient]:
    url, headers = live_gateway
    async with httpx.AsyncClient(base_url=url, headers=headers, timeout=30, trust_env=False) as connection:
        yield connection


@pytest.fixture
def live_tools(request: pytest.FixtureRequest, client: httpx.AsyncClient) -> LiveTools:
    return LiveTools(client, request.config.getoption("--live-tool-plan"),
                     TestRunContext.from_test_file(request.path))
