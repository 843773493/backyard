from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path

import commentjson
import httpx
import pytest
import websockets

from app.schemas.gateway.service_plugin import PluginBinding
from tests.e2e.system.workspace_services.terminal.terminal_history_fixture import (
    seed_historical_terminal_checkpoint,
)
from tests.harness.python.developer_tools_gateway import PluginServiceEndpoint
from tests.harness.python.run_context import TestRunContext
from tests.support.developer_tools import (
    enable_developer_tools_plugins,
    seed_developer_tools_package,
    wait_for_developer_tools_plugins,
)
from tests.support.ports import TestFilePorts
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
    workspace_id_from_response,
)
from tests.support.session_navigation.http_operations import submit_navigation_operation
from tests.support.terminal_runtime.process_observation import (
    prepare_empty_terminal_e2e_workspace,
)
from tests.support.workspaces import clear_test_provider_api_keys


async def _recv_ws_type(websocket, expected_type: str) -> dict[str, object]:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        raw = await asyncio.wait_for(
            websocket.recv(), timeout=max(deadline - time.monotonic(), 0.1)
        )
        message = json.loads(raw)
        if message.get("type") == "error":
            raise AssertionError(f"Terminal WS 拒绝操作: {message}")
        if message.get("type") == expected_type:
            return message
    raise TimeoutError(f"未收到 WebSocket 消息: {expected_type}")


@pytest.fixture(scope="module")
def e2e_workspace_root_path() -> str:
    return prepare_empty_terminal_e2e_workspace(Path(__file__))


@pytest.fixture(scope="module")
async def persistent_terminal_gateway(
    request: pytest.FixtureRequest,
    e2e_workspace_root_path: str,
    e2e_workspace_config_path: str,
    e2e_service_ports: TestFilePorts,
    prepared_developer_tools_package: Path,
) -> AsyncIterator[PluginServiceEndpoint]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    home = context.backyard_home_for_node(request.node.nodeid)
    installation = seed_developer_tools_package(prepared_developer_tools_package, home)
    port = e2e_service_ports.port(48)
    base_url = f"http://127.0.0.1:{port}"
    config_path = Path(e2e_workspace_config_path)
    config = commentjson.loads(config_path.read_text(encoding="utf-8"))
    clear_test_provider_api_keys(config)
    workspace = config["settings"]["workspace"]
    connection = workspace.setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})
    connection["url"] = base_url
    config_path.write_text(json.dumps(config), encoding="utf-8")

    gateway = start_gateway_process(
        workspace_root=Path(e2e_workspace_root_path),
        default_backend_url=None,
        port=port,
        backyard_home=home,
        artifacts_dir=context.run_root / "artifacts",
        extra_env={"BACKYARD_DEFAULT_BACKEND_PORT": str(e2e_service_ports.port(0))},
    )
    try:
        async with httpx.AsyncClient(
            base_url=base_url, headers=LOCAL_TOKEN_HEADERS, timeout=60, trust_env=False,
        ) as gateway_client:
            response = await gateway_client.get("/api/gateway/workspaces")
            response.raise_for_status()
            active = response.json()["data"]["active_workspace"]
            gateway_id, workspace_id = active["gateway_id"], active["workspace_id"]
            headers = {
                **LOCAL_TOKEN_HEADERS,
                "X-Backyard-Workspace-Id": workspace_id,
                "X-Backyard-Target-Gateway-Id": gateway_id,
            }
            plugins = await enable_developer_tools_plugins(
                gateway_client, gateway_id=gateway_id, workspace_id=workspace_id,
                plugin_ids=("terminal",), package_version=installation.name,
            )
            response = await gateway_client.get("/api/v1/workspace", headers=headers)
            assert workspace_id_from_response(response) == workspace_id
        terminal = plugins["terminal"]
        yield PluginServiceEndpoint(
            gateway_url=base_url, gateway_id=gateway_id, workspace_id=workspace_id,
            workspace_headers=headers,
            instance=terminal.get("instance") or {},
            binding=PluginBinding.model_validate(terminal["binding"]),
        )
    finally:
        close_gateway_process(gateway)


@pytest.fixture
async def client(persistent_terminal_gateway: PluginServiceEndpoint) -> AsyncIterator[httpx.AsyncClient]:
    gateway = persistent_terminal_gateway
    async with httpx.AsyncClient(
        base_url=gateway.gateway_url, headers=gateway.workspace_headers, timeout=30, trust_env=False,
    ) as connection:
        yield connection


async def _create_resource(
    client: httpx.AsyncClient, title: str, *, scope: str = "thread"
) -> dict[str, object]:
    response = await client.post("/api/v1/sessions", json={"title": title})
    response.raise_for_status()
    session = response.json()["data"]
    main_response = await client.get(
        f"/api/v1/sessions/{session['session_id']}/main-thread"
    )
    main_response.raise_for_status()
    thread_id = main_response.json()["data"]["thread_id"]
    response = await client.post(
        "/api/v1/resources/terminals",
        json={
            "session_id": session["session_id"],
            "thread_id": thread_id,
            "retention_scope": scope,
            "title": title,
            "cwd_relative": ".",
        },
    )
    response.raise_for_status()
    assert response.headers["X-Request-ID"] == response.json()["request_id"]
    resource = response.json()["data"]
    assert resource["source_thread"] == {
        "session_id": session["session_id"],
        "thread_id": thread_id,
    }
    assert resource["thread_associations"] == [resource["source_thread"]]
    return resource


async def _wait_for_terminal_plugin(gateway: PluginServiceEndpoint, client: httpx.AsyncClient) -> None:
    slots = await wait_for_developer_tools_plugins(
        client,
        gateway_id=gateway.gateway_id,
        workspace_id=gateway.workspace_id,
        plugin_ids=("terminal",),
        package_version=gateway.binding.package_version,
    )
    terminal = slots["terminal"]
    instance = terminal.get("instance")
    if not isinstance(instance, dict):
        raise TypeError(f"Terminal 插件 ready 回执没有实例: {terminal}")
    gateway.instance = instance
    gateway.binding = PluginBinding.model_validate(terminal["binding"])


async def _grant(client: httpx.AsyncClient, resource: dict[str, object]) -> str:
    response = await client.post(
        f"/api/v1/resources/{resource['resource_id']}/transport-grant",
        json={
            "expected_revision": resource["owner_revision"],
            "thread": resource["source_thread"],
        },
    )
    response.raise_for_status()
    return response.json()["data"]["grant_token"]


@pytest.mark.asyncio
async def test_workspace_owner_resource_grant_attach_and_exact_detach_delete(
    persistent_terminal_gateway: PluginServiceEndpoint,
    client: httpx.AsyncClient,
) -> None:
    gateway = persistent_terminal_gateway
    resource = await _create_resource(client, "Persistent Terminal Resource Test")
    await _wait_for_terminal_plugin(gateway, client)
    terminal_id = resource["resource_id"]
    source = resource["source_thread"]
    tools_response = await client.get("/api/v1/tools")
    tools_response.raise_for_status()
    assert {
        "exec_command",
        "write_stdin",
        "list_terminal_sessions",
        "kill_terminal",
    }.issubset({tool["tool_id"] for tool in tools_response.json()["data"]})
    resources_response = await client.get(
        f"/api/v1/sessions/{source['session_id']}/resources"
    )
    resources_response.raise_for_status()
    terminal = next(
        item
        for item in resources_response.json()["data"]["items"]
        if item["resource_id"] == terminal_id
    )
    assert terminal["status"] == "running"
    assert terminal["available_actions"] == ["cancel"]
    assert terminal["metadata"]["thread_associations"] == [source]
    assert "attach_url" not in terminal["metadata"]

    grant = await _grant(client, resource)
    async with websockets.connect(
        gateway.websocket_url,
        additional_headers=gateway.workspace_headers,
    ) as websocket:
        await websocket.send(
            json.dumps(
                {
                    "type": "attach",
                    "terminalId": terminal_id,
                    "grantToken": grant,
                    "cols": 100,
                    "rows": 30,
                }
            )
        )
        attached = await _recv_ws_type(websocket, "attached")
        assert attached["snapshot"]["client_count"] == 1
        assert not {
            "session_id",
            "source_thread_id",
            "retention_scope",
            "thread_associations",
            "owner_revision",
        }.intersection(attached["snapshot"])
        await websocket.send(
            json.dumps({"type": "input", "data": "printf 'BACKYARD_TERMINAL_OK\\n'\r"})
        )
        await _recv_ws_type(websocket, "input")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            output = (await client.get(f"/api/v1/resources/{terminal_id}")).json()[
                "data"
            ]
            if "BACKYARD_TERMINAL_OK" in output["metadata"]["display_buffer"]:
                break
            await asyncio.sleep(0.05)
        else:
            raise AssertionError("真实 PTY 输出未进入 owner 投影")
        assert output["metadata"]["client_count"] == 1
        assert output["metadata"]["last_input_source"] == "user"
        await websocket.send(json.dumps({"type": "detach"}))
        await _recv_ws_type(websocket, "detached")

    promoted = await client.post(
        f"/api/v1/resources/{terminal_id}/promote",
        json={"expected_revision": resource["owner_revision"]},
    )
    promoted.raise_for_status()
    resource = promoted.json()["data"]
    assert resource["source_thread"] == source
    assert resource["retention_scope"] == "workspace"
    cancel = await client.post(
        f"/api/v1/sessions/{source['session_id']}/resources/terminal/{terminal_id}/control",
        json={"action": "cancel"},
    )
    cancel.raise_for_status()
    assert cancel.json()["data"]["resource"]["status"] == "terminated"
    resource = (await client.get(f"/api/v1/resources/{terminal_id}")).json()["data"]
    deletion = await client.post(
        f"/api/v1/resources/{terminal_id}/delete",
        json={"expected_revision": resource["owner_revision"]},
    )
    assert deletion.status_code == 409
    session_delete = await client.post(
        f"/api/v1/sessions/{source['session_id']}/resources/terminal/{terminal_id}/control",
        json={"action": "delete"},
    )
    assert session_delete.status_code == 409
    detach = await client.post(
        f"/api/v1/resources/{terminal_id}/detach",
        json={"expected_revision": resource["owner_revision"], "thread": source},
    )
    detach.raise_for_status()
    detached = detach.json()["data"]
    assert detached["thread_associations"] == []
    assert detached["unattached_since"] is None and detached["reclaim_at"] is None
    deleted = await client.post(
        f"/api/v1/resources/{terminal_id}/delete",
        json={"expected_revision": detached["owner_revision"]},
    )
    deleted.raise_for_status()
    assert deleted.json()["data"]["status"] == "deleted"
    assert (await client.get(f"/api/v1/resources/{terminal_id}")).json()["data"][
        "status"
    ] == "deleted"
    assert all(
        item["resource_id"] != terminal_id
        for item in (
            await client.get(f"/api/v1/sessions/{source['session_id']}/resources")
        ).json()["data"]["items"]
    )


@pytest.mark.asyncio
async def test_terminal_resize_does_not_create_fake_newlines_or_input(
    persistent_terminal_gateway: PluginServiceEndpoint,
    client: httpx.AsyncClient,
) -> None:
    gateway = persistent_terminal_gateway
    resource = await _create_resource(client, "Terminal Resize Regression")
    await _wait_for_terminal_plugin(gateway, client)
    terminal_id = resource["resource_id"]
    async with httpx.AsyncClient(
        base_url=gateway.gateway_url,
        headers={**gateway.workspace_headers, "X-Backyard-Resource-Owner": "workspace-terminal"},
        timeout=5,
    ) as transport:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            candidate = (await transport.get(gateway.http_service_url(f"/api/terminals/{terminal_id}"))).json()[
                "data"
            ]
            if str(candidate["buffer"]).endswith("$ "):
                break
            await asyncio.sleep(0.05)
        else:
            raise AssertionError("交互式 shell 未在期限内进入 prompt")
        grant = await _grant(client, resource)
        async with websockets.connect(
            gateway.websocket_url,
            additional_headers=gateway.workspace_headers,
        ) as websocket:
            await websocket.send(
                json.dumps(
                    {
                        "type": "attach",
                        "terminalId": terminal_id,
                        "grantToken": grant,
                        "cols": 80,
                        "rows": 24,
                    }
                )
            )
            await _recv_ws_type(websocket, "attached")
            await asyncio.sleep(0.1)
            before = (await transport.get(gateway.http_service_url(f"/api/terminals/{terminal_id}"))).json()[
                "data"
            ]
            for _ in range(12):
                await websocket.send(
                    json.dumps({"type": "resize", "cols": 80, "rows": 24})
                )
            await asyncio.sleep(0.15)
            unchanged = (await transport.get(gateway.http_service_url(f"/api/terminals/{terminal_id}"))).json()[
                "data"
            ]
            assert unchanged["sequence"] == before["sequence"]
            assert (
                unchanged["last_input"] is None
                and unchanged["last_input_source"] is None
            )
            for cols in (79, 78, 77, 76):
                await websocket.send(
                    json.dumps({"type": "resize", "cols": cols, "rows": 24})
                )
            await asyncio.sleep(0.2)
        resized = (await transport.get(gateway.http_service_url(f"/api/terminals/{terminal_id}"))).json()["data"]
        assert resized["last_input"] is None and resized["last_input_source"] is None
        assert "\r\x1b[K\r" in resized["display_buffer"]
        assert "\r\n\x1b[K\r\n" not in resized["display_buffer"]
    detach = await client.post(
        f"/api/v1/resources/{terminal_id}/detach",
        json={
            "expected_revision": resource["owner_revision"],
            "thread": resource["source_thread"],
        },
    )
    detach.raise_for_status()
    detached = detach.json()["data"]
    assert detached["status"] == "running"
    assert detached["unattached_since"] and detached["reclaim_at"]
    deleted = await client.post(
        f"/api/v1/resources/{terminal_id}/delete",
        json={"expected_revision": detached["owner_revision"]},
    )
    deleted.raise_for_status()


@pytest.mark.asyncio
async def test_historical_terminal_checkpoint_does_not_create_resource_owner(
    client: httpx.AsyncClient,
    e2e_workspace_root_path: str,
) -> None:
    response = await client.post(
        "/api/v1/sessions", json={"title": "Historical Terminal Resource Test"}
    )
    response.raise_for_status()
    session_id = response.json()["data"]["session_id"]
    terminal_id = "term_historical_missing"
    seed_historical_terminal_checkpoint(
        workspace_root=e2e_workspace_root_path,
        session_id=session_id,
        terminal_id=terminal_id,
    )
    resources = await client.get(f"/api/v1/sessions/{session_id}/resources")
    resources.raise_for_status()
    assert all(
        item["resource_id"] != terminal_id for item in resources.json()["data"]["items"]
    )
    assert (await client.get(f"/api/v1/resources/{terminal_id}")).status_code == 404


@pytest.mark.asyncio
async def test_workspace_terminal_survives_source_session_delete(
    client: httpx.AsyncClient,
    persistent_terminal_gateway: PluginServiceEndpoint,
) -> None:
    resource = await _create_resource(
        client, "Workspace terminal survives source", scope="workspace"
    )
    await _wait_for_terminal_plugin(persistent_terminal_gateway, client)
    terminal_id = resource["resource_id"]
    receipt = await submit_navigation_operation(
        client, "delete_session", target_node_id=resource["source_thread"]["session_id"],
        wait_for_settlement=True,
    )
    assert receipt["state"] == "committed", receipt
    survivor = (await client.get(f"/api/v1/resources/{terminal_id}")).json()["data"]
    assert survivor["source_thread"] == resource["source_thread"]
    assert survivor["thread_associations"] == [] and survivor["status"] == "running"
    assert survivor["unattached_since"] is None and survivor["reclaim_at"] is None
    deleted = await client.post(
        f"/api/v1/resources/{terminal_id}/delete",
        json={"expected_revision": survivor["owner_revision"]},
    )
    deleted.raise_for_status()
