from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

import commentjson
import httpx
import pytest
from boxteam_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)

from app.core.trace_middleware import reset_current_gateway_id, set_current_gateway_id
from app.core.workspace_identity import read_workspace_id
from app.schemas.internal_v2.session_context import (
    SessionContextReadRequest,
)
from app.schemas.search_federation import GatewayContextSearchRequest
from app.services.business.session_context_query.gateway import (
    GatewayContextQueryService,
)
from app.services.business.session_context_query.resources import (
    gateway_session_inventory_identity,
    gateway_session_inventory_uri,
    session_resource_identity,
    session_resource_uri,
    workspace_session_inventory_identity,
    workspace_session_inventory_uri,
)
from app.services.infrastructure.gateway_session_context_client import (
    GatewaySessionContextClient,
)
from tests.support.ports import e2e_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    GatewayProcess,
    close_gateway_process,
    start_gateway_process,
    workspace_id_from_response,
    write_gateway_remote_gateway_config,
)
from tests.support.processes.gateway_docker import (
    docker_daemon_error,
    ensure_gateway_ssh_container,
)
from tests.support.processes.gateway_ssh import (
    GatewaySshTarget,
    GatewayTargetE2EPaths,
    build_remote_pair_command,
    install_gateway_ssh_assets_for_e2e,
    read_remote_workspace_owner,
    start_remote_gateway_via_ssh,
    stop_remote_gateway,
)


@pytest.fixture
def gateway_local_token_supplier() -> Callable[[], str]:
    return lambda: LOCAL_TOKEN_HEADERS["X-Local-Token"]


@pytest.mark.asyncio
async def test_gateway_federates_complete_remote_gateway_through_docker(
    request: pytest.FixtureRequest,
    e2e_workspace_root_path: str,
    docker_e2e_paths: GatewayTargetE2EPaths,
    gateway_local_token_supplier: Callable[[], str],
):
    # TODO：目标补齐发行配置引用的 Provider 凭据后，复验完整路由与注册表重启链路。
    if os.getenv("BOXTEAM_RUN_DOCKER_GATEWAY_E2E") != "1":
        pytest.skip("设置 BOXTEAM_RUN_DOCKER_GATEWAY_E2E=1 后运行 Docker SSH 跨端 e2e")
    docker_error = docker_daemon_error()
    if docker_error is not None:
        pytest.skip(f"Docker daemon 当前不可访问: {docker_error}")

    port_block = e2e_ports_for_file(Path(request.node.fspath))
    local_workspace = Path(e2e_workspace_root_path).resolve()
    boxteam_home = local_workspace.parent / "boxteam-home"
    gateway_port = port_block.port(21)
    remote_gateway_port = port_block.port(23)
    tunnel_port_range = (port_block.port(30), port_block.port(39))
    remote_workspace_path = docker_e2e_paths.remote_workspace
    remote_boxteam_home = docker_e2e_paths.remote_boxteam_home

    gateway: GatewayProcess | None = None
    remote_gateway_pid: str | None = None
    docker_target: GatewaySshTarget | None = None
    gateway_scope_token = None
    context_transport: GatewaySessionContextClient | None = None

    try:
        docker_target = ensure_gateway_ssh_container(
            known_hosts_path=(
                docker_e2e_paths.artifacts / "gateway_ssh_known_hosts"
            ),
        )
        remote_gateway_pid = start_remote_gateway_via_ssh(
            target=docker_target,
            remote_workspace_path=remote_workspace_path,
            remote_gateway_port=remote_gateway_port,
            remote_boxteam_home=remote_boxteam_home,
        )
        remote_gateway_id, remote_workspace_id = read_remote_workspace_owner(
            docker_target,
            remote_workspace_path=remote_workspace_path,
            remote_boxteam_home=remote_boxteam_home,
        )
        remote_owner = {"gateway_id": remote_gateway_id, "workspace_id": remote_workspace_id}
        remote_headers = {
            "X-BoxTeam-Workspace-Id": remote_workspace_id,
            "X-BoxTeam-Target-Gateway-Id": remote_gateway_id,
        }
        write_gateway_remote_gateway_config(
            workspace_root=local_workspace,
            ssh_port=docker_target.ssh_port,
            username=docker_target.username,
            remote_gateway_port=remote_gateway_port,
            private_key_path=install_gateway_ssh_assets_for_e2e(docker_e2e_paths.artifacts),
            remote_pair_command=build_remote_pair_command(
                docker_target,
                remote_boxteam_home=remote_boxteam_home,
            ),
        )
        gateway = start_gateway_process(
            workspace_root=local_workspace,
            boxteam_home=boxteam_home,
            default_backend_url=None,
            port=gateway_port,
            ssh_tunnel_port_range=tunnel_port_range,
            extra_env={
                "BOXTEAM_GATEWAY_SSH_KNOWN_HOSTS_FILE": str(
                    docker_target.known_hosts_path
                ),
            },
        )

        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=60,
        ) as client:
            health_response = await client.get("/api/gateway/health")
            assert health_response.status_code == 200, health_response.text
            gateway_id = health_response.json()["data"]["gateway_id"]
            gateway_scope_token = set_current_gateway_id(gateway_id)
            list_response = await client.get("/api/gateway/workspaces")
            assert list_response.status_code == 200, list_response.text
            workspace_list = list_response.json()["data"]
            assert str(local_workspace) not in list_response.text
            assert remote_workspace_path not in list_response.text
            assert all("root_path" not in item for item in workspace_list["items"])
            assert len(workspace_list["items"]) >= 2
            assert any(
                item["connection_kind"] == "local"
                and item["workspace_id"] == read_workspace_id(local_workspace)
                and item["gateway_id"] == gateway_id
                and item["status"] == "ready"
                for item in workspace_list["items"]
            )
            remote_workspace = next(
                item
                for item in workspace_list["items"]
                if item["connection_kind"] == "remote_gateway"
                and item["workspace_id"] == remote_workspace_id
                and item["gateway_id"] == remote_gateway_id
                and item["status"] == "ready"
            )
            assert remote_gateway_id != gateway_id
            assert workspace_list["active_workspace"] == {
                "gateway_id": gateway_id, "workspace_id": read_workspace_id(local_workspace),
            }
            remote_connections = remote_workspace["remote_gateways"]
            assert remote_connections
            assert all(connection["gateway_id"] == remote_gateway_id for connection in remote_connections)
            tunnel_port = urlparse(remote_workspace["backend_url"]).port
            assert tunnel_port is not None
            assert tunnel_port_range[0] <= tunnel_port <= tunnel_port_range[1]
            assert tunnel_port != remote_gateway_port

            ssh_connections_response = await client.get(
                "/api/gateway/ssh-connections"
            )
            assert ssh_connections_response.status_code == 200, (
                ssh_connections_response.text
            )
            configured_connection = next(
                item
                for item in ssh_connections_response.json()["data"]["items"]
                if item["source"] == "boxteam"
                and item["connection_id"] in {
                    connection["gateway_connection_id"] for connection in remote_connections
                }
            )
            assert configured_connection["initial_path"] is None
            assert remote_workspace_path not in ssh_connections_response.text
            assert configured_connection["ssh_config_host"] is None

            default_workspace_response = await client.get("/api/v1/workspace")
            assert workspace_id_from_response(default_workspace_response) == read_workspace_id(local_workspace)

            remote_workspace_response = await client.get(
                "/api/v1/workspace",
                headers=remote_headers,
            )
            assert workspace_id_from_response(remote_workspace_response) == remote_workspace_id

            remote_tools_response = await client.get(
                "/api/v1/tools",
                params={"agent_id": "default"},
                headers=remote_headers,
            )
            assert remote_tools_response.status_code == 200, remote_tools_response.text
            remote_tool_ids = {
                item["tool_id"] for item in remote_tools_response.json()["data"]
            }
            assert {
                "read_context",
                "search_context",
                "openBrowserPage",
                "runPlaywrightCode",
            } <= remote_tool_ids
            remote_tool_payload = remote_tools_response.json()["data"]
            assert all(
                {"execution_enabled", "model_visible"} <= item.keys()
                for item in remote_tool_payload
            )
            assert remote_tools_response.headers.get("X-Request-ID")

            remote_tool_tests_response = await client.get(
                "/api/v1/tools/tests",
                params={"limit": 50},
                headers=remote_headers,
            )
            assert remote_tool_tests_response.status_code == 200, remote_tool_tests_response.text
            assert isinstance(remote_tool_tests_response.json()["data"]["items"], list)

            create_response = await client.post(
                "/api/v1/sessions",
                headers=remote_headers,
                json={"title": "Docker SSH Routed Session"},
            )
            assert create_response.status_code == 200, create_response.text
            remote_session_id = create_response.json()["data"]["session_id"]

            inventory_ref = {
                "resource_identity": str(workspace_session_inventory_identity(remote_workspace_id)),
                "uri": workspace_session_inventory_uri(remote_workspace_id, gateway_authority=remote_gateway_id),
                "scope": "workspace",
            }
            context_search_response = await client.post(
                "/api/v1/context/search",
                headers=remote_headers,
                json={
                    **inventory_ref,
                    "query": "Docker SSH Routed Session",
                    "sources": ["session_catalog"],
                },
            )
            assert context_search_response.status_code == 200, (
                context_search_response.text
            )
            context_matches = context_search_response.json()["data"]["matches"]
            session_ref = {
                "resource_identity": str(session_resource_identity(remote_workspace_id, remote_session_id)),
                "uri": session_resource_uri(remote_workspace_id, remote_session_id, gateway_authority=remote_gateway_id),
                "scope": "workspace",
            }
            session_match = next(
                item
                for item in context_matches
                if item["resource_identity"] == session_ref["resource_identity"]
            )
            assert {key: session_match[key] for key in session_ref} == session_ref

            context_read_response = await client.post(
                "/api/v1/context/read",
                headers=remote_headers,
                json=session_ref,
            )
            assert context_read_response.status_code == 200, context_read_response.text
            context_read_data = context_read_response.json()["data"]
            assert {key: context_read_data[key] for key in session_ref} == session_ref

            sessions_response = await client.get(
                "/api/v1/sessions",
                headers=remote_headers,
            )
            assert sessions_response.status_code == 200, sessions_response.text
            session_titles = [
                item["title"]
                for item in sessions_response.json()["data"]["items"]
            ]
            assert "Docker SSH Routed Session" in session_titles

            activate_response = await client.post(
                f"/api/gateway/workspaces/{remote_workspace_id}/activate",
                headers=remote_headers,
            )
            assert activate_response.status_code == 200, activate_response.text
            assert activate_response.json()["data"]["active_workspace"] == remote_owner

        close_gateway_process(gateway)
        gateway = None
        config_path = boxteam_home / "config" / "gateway.jsonc"
        config_payload = commentjson.loads(config_path.read_text(encoding="utf-8"))
        config_payload.setdefault("settings", {}).setdefault("gateway", {})["workspaces"] = []
        config_path.write_text(
            json.dumps(config_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        gateway = start_gateway_process(
            workspace_root=local_workspace,
            boxteam_home=boxteam_home,
            default_backend_url=None,
            port=gateway_port,
            ssh_tunnel_port_range=tunnel_port_range,
            extra_env={
                "BOXTEAM_GATEWAY_SSH_KNOWN_HOSTS_FILE": str(
                    docker_target.known_hosts_path
                ),
            },
        )
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=60,
        ) as restarted_client:
            restored_response = await restarted_client.get("/api/gateway/workspaces")
            assert restored_response.status_code == 200, restored_response.text
            restored_list = restored_response.json()["data"]
            assert remote_workspace_path not in restored_response.text
            assert all("root_path" not in item for item in restored_list["items"])
            restored_health = await restarted_client.get("/api/gateway/health")
            assert restored_health.status_code == 200, restored_health.text
            assert restored_health.json()["data"]["gateway_id"] == gateway_id
            restored_ssh = next(
                item
                for item in restored_list["items"]
                if item["workspace_id"] == remote_workspace_id
                and item["gateway_id"] == remote_gateway_id
            )
            assert restored_ssh["status"] == "ready"
            assert restored_ssh["connection_error"] is None
            assert restored_list["active_workspace"] == remote_owner

        context_transport = GatewaySessionContextClient(
            gateway_url=f"http://127.0.0.1:{gateway.port}",
            local_token_supplier=gateway_local_token_supplier,
        )
        context_service = GatewayContextQueryService(transport=context_transport)
        gateway_inventory = await context_service.read_gateway_context(
            SessionContextReadRequest(
                resource_identity=gateway_session_inventory_identity(gateway_id),
                uri=gateway_session_inventory_uri(gateway_id),
                scope="gateway",
                view="inventory",
            )
        )
        assert any(
            item.resource_identity == workspace_session_inventory_identity(remote_workspace_id)
            and item.uri == workspace_session_inventory_uri(remote_workspace_id, gateway_authority=remote_gateway_id)
            and item.scope == "workspace"
            for item in gateway_inventory.items
        )

        stop_remote_gateway(docker_target, remote_gateway_pid)
        remote_gateway_pid = None
        request_token = set_current_request_id("docker-offline-context-search")
        try:
            offline_search = await context_service.search_gateway_context(GatewayContextSearchRequest.model_validate({
                "source_gateway_id": gateway_id,
                "resource_target": {"gateway_id": gateway_id,
                    "resource_identity": str(gateway_session_inventory_identity(gateway_id)),
                    "uri": gateway_session_inventory_uri(gateway_id), "scope": "gateway"},
                "resource_search": {"scope": {"mode": "all"}, "queries": [{
                    "category": "context", "operation": "content", "match_mode": "literal",
                    "query": "Docker SSH Routed Session", "context": {"sources": ["session_catalog"]},
                }]},
            }))
        finally:
            reset_current_request_id(request_token)
        assert offline_search.events[-1].summary is not None
        assert any(branch.branch.owner.workspace_id == remote_workspace_id
                   and branch.branch.owner.gateway_id == remote_gateway_id and branch.state == "failed"
                   for branch in offline_search.events[-1].summary.branches)

    finally:
        if context_transport is not None:
            await context_transport.aclose()
        if gateway_scope_token is not None:
            reset_current_gateway_id(gateway_scope_token)
        if gateway is not None:
            close_gateway_process(gateway)
        if remote_gateway_pid is not None and docker_target is not None:
            stop_remote_gateway(docker_target, remote_gateway_pid)
