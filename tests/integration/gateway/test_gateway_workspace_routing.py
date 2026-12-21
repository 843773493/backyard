from __future__ import annotations

import asyncio
import json
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import commentjson
import httpx
import pytest
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import BaseTool

from app.agents.tool_invocation_context import (
    ThreadRuntimeBinding,
    ToolInvocationContext,
)
from app.agents.tools.extension_invocation import (
    create_extension_catalog_resolver_from_tools,
    create_extension_tool_invoker_tool,
)
from app.agents.tools.session_history import (
    create_read_context_tool,
    create_search_context_tool,
)
from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import execution_admission_scope
from app.core.execution_identity import (
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.core.identifier import create_uuid_hex
from app.core.session_thread_context import session_thread_owner_scope
from app.core.workspace_identity import load_or_create_workspace_id, read_workspace_id
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.credentials import FederationCredentialStore, load_or_create_gateway_id
from app.gateway.federation import (
    FEDERATION_PROTOCOL_VERSION,
    RemoteGatewayConnection,
)
from app.gateway.federation.ports import principal_ref_for_gateway
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.remote_gateway import refresh_remote_gateway_projections
from app.gateway.runtime.workspace import WorkspaceRuntime
from app.schemas.internal_v2.session import SessionCreateRequest
from app.services.business.session_context_query.gateway import (
    GatewayContextQueryService,
)
from app.services.business.session_service import SessionService
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.gateway_communication_client import (
    GatewayCommunicationClient,
)
from app.services.infrastructure.gateway_session_context_client import (
    GatewaySessionContextClient,
)
from app.services.infrastructure.resource_platform.virtual_resources.session_context import (
    gateway_session_inventory_identity,
    gateway_session_inventory_uri,
    session_resource_identity,
    session_resource_uri,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.session_trace.store import TraceEventStore
from app.services.orchestration.communication.service import SessionCommunicationService
from tests.support.api_helpers import checkpoint_fixture
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    reset_gateway_persistent_state,
    start_gateway_process,
    workspace_id_from_response,
)
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
)
from tests.support.rollout.fixture_output import commit_fixture_output
from tests.support.session_catalog_owner import FixtureCatalogOwner


def _prepare_workspace(path: Path, name: str) -> Path:
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)
    (path / "README.md").write_text(f"# {name}\n", encoding="utf-8")
    return path


def _copy_workspace_config(source_workspace: Path, target_workspace: Path) -> None:
    target_config = target_workspace / ".bkyd" / "workspace.jsonc"
    target_config.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_workspace / ".bkyd" / "workspace.jsonc", target_config)
    shutil.copy2(
        source_workspace / ".bkyd" / "workspace_schema.jsonc",
        target_config.parent / "workspace_schema.jsonc",
    )


def _remove_remote_gateway_registration(
    *,
    registry: GatewayWorkspaceRegistry | None,
    gateway_root: Path,
    connection_id: str,
) -> None:
    """由连接 owner 统一解绑投影，再移除本测试签发的凭据。"""

    if registry is not None and any(
        connection.connection_id == connection_id for connection in registry.remote_gateway_connections()
    ):
        registry.remove_remote_gateway(connection_id)
    FederationCredentialStore(
        storage_path=gateway_root / "credentials" / "federation.json"
    ).remove(connection_id)


@pytest.fixture(autouse=True)
def isolated_gateway_state(
    integration_workspace_root_path: str,
) -> None:
    """每个测试函数都从干净的 Gateway 持久状态开始。

    同一个测试内会多次调用 `start_gateway_process` 重启 Gateway，并依赖
    `state/gateway` 中的持久化状态（pending 恢复、stale pending 等），因此
    这里只在测试函数开始前重置；测试函数内部产生的状态仍然跨进程保留。
    上一次运行或上一个用例遗留的远程投影、连接和 pending 候选不会让后续
    用例启动失败或读到过期 pending。
    """

    workspace_root = Path(integration_workspace_root_path)
    # 本测试文件同时使用主工作区与 remote-gateway-host 下的远程工作区，两者各自
    # 带一份跨运行持久的 BACKYARD_HOME，都要从干净状态开始。
    for root in (
        workspace_root,
        workspace_root.parent / "remote-gateway-host" / "workspace",
    ):
        reset_gateway_persistent_state(workspace_root=root)


async def _write_session_context_checkpoint(
    *,
    workspace_root: Path,
    session_id: str,
    marker: str,
    frozen_provider_prepare: Callable[..., ContextAssemblySnapshot],
    checkpoint_id: str = "ckpt-cross-workspace-context",
) -> str:
    saver = RolloutCheckpointSaver(
        sessions_dir=workspace_root / ".bkyd" / "sessions"
    )


    owner = saver.forks.source.resolve_main_thread_owner(session_id)
    config = build_checkpoint_config(owner.thread_id)
    turn_id = f"context-turn:{checkpoint_id}"
    job_id = f"context-job:{checkpoint_id}"
    execution_id = f"context-execution:{checkpoint_id}"
    user = HumanMessage(
        id=f"context-user:{checkpoint_id}",
        content=f"请记住 {marker}",
        response_metadata={"message_metadata": {"turn_id": turn_id, "job_id": job_id}},
    )
    messages = [
        user,
        AIMessage(
            id=f"context-assistant:{checkpoint_id}",
            content=[
                {
                    "type": "reasoning",
                    "reasoning": "SECRET_REASONING_E2E",
                },
                {"type": "text", "text": marker},
            ],
            tool_calls=[
                {
                    "name": "diagnostic_tool",
                    "args": {"value": "SECRET_TOOL_ARG_E2E"},
                    "id": f"call_context_e2e:{checkpoint_id}",
                    "type": "tool_call",
                }
            ],
        ),
        ToolMessage(
            id=f"context-tool-result:{checkpoint_id}",
            content="SECRET_TOOL_RESULT_E2E",
            tool_call_id=f"call_context_e2e:{checkpoint_id}",
            name="diagnostic_tool",
        ),
        AIMessage(id=f"context-final:{checkpoint_id}", content="工具已完成"),
    ]
    with session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id):
        previous = await saver.aget_tuple(config)
        version = 1
        if previous is not None:
            messages = [*previous.checkpoint["channel_values"]["messages"], *messages]
            config = previous.config
            version = int(previous.checkpoint["channel_versions"]["messages"].split(".", 1)[0]) + 1
        saver.accept_turn(
            session_id,
            thread_id=owner.thread_id,
            accepted_ingress_id=user.id,
            acceptance_idempotency_key=f"context-acceptance:{checkpoint_id}",
            job_id=job_id,
            admission_idempotency_key=f"context-admission:{checkpoint_id}",
            turn_id=turn_id,
            root_item_id=f"item-{user.id}",
            payload=user.content,
            initial_execution_id=execution_id,
        )
        admission = saver.execution_admission(
            session_id, thread_id=owner.thread_id, execution_id=execution_id
        )
        with execution_admission_scope(admission, langgraph_thread_id=owner.thread_id):
            snapshot = frozen_provider_prepare(
                saver, key=f"context-prepare:{checkpoint_id}",
            )
            for message in messages[-3:-1]:
                message.response_metadata["model_call_id"] = snapshot.model_call_id
            commit_fixture_output(saver, messages=messages)
            checkpoint = checkpoint_fixture(
                checkpoint_id, messages, channel_version=version
            )
            await saver.aput(
                config,
                checkpoint,
                {"source": "e2e_fixture", "step": version, "writes": {}},
                checkpoint["channel_versions"],
            )
            return snapshot.model_call_id


@pytest.fixture
def gateway_local_token_supplier() -> Callable[[], str]:
    return lambda: LOCAL_TOKEN_HEADERS["X-Local-Token"]


@pytest.fixture
def local_context_session_service(
    integration_workspace_root_path: str,
    session_catalog_owner: FixtureCatalogOwner,
) -> SessionService:
    workspace_root = Path(integration_workspace_root_path).resolve()
    sessions_root = workspace_root / ".bkyd" / "sessions"
    workspace_id = load_or_create_workspace_id(workspace_root)
    catalog = session_catalog_owner.get_catalog_components(sessions_root, workspace_id)
    return SessionService(
        config_service=ConfigService(workspace_root=workspace_root),
        trace_event_store=TraceEventStore(sessions_root), workspace_id=workspace_id,
        path_resolver=catalog.resolver, creation_service=catalog.creation_service,

    )


async def _wait_for_gateway_pending_restart(
    client: httpx.AsyncClient,
) -> dict[str, object]:
    deadline = time.monotonic() + 60
    last_data: dict[str, object] = {}
    while time.monotonic() < deadline:
        response = await client.get("/api/gateway/config/reload-status")
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert isinstance(data, dict)
        last_data = data
        if data.get("state") == "pending_restart" and data.get("candidate_ref"):
            return data
        await asyncio.sleep(0.25)
    raise AssertionError(
        "Gateway 未在 60 秒内生成 pending restart: "
        f"{last_data}"
    )


def _set_gateway_poll_interval(document: dict[str, object], seconds: float) -> None:
    document.setdefault("settings", {}).setdefault("gateway", {}).setdefault("runtime", {}).setdefault(
        "gateway", {},
    ).setdefault("process", {}).setdefault("health", {})["poll_interval_seconds"] = seconds


class _UnexpectedLocalQueryService:
    def __init__(self, workspace_id: str) -> None:
        self.workspace_id = workspace_id

    def __getattr__(self, name: str):
        raise AssertionError(f"跨工作区工具不应调用本地查询服务: {name}")



@pytest.mark.asyncio
async def test_gateway_routes_sessions_between_local_workspaces(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
):
    port_block = integration_ports_for_file(Path(request.node.fspath))
    primary_workspace = Path(integration_workspace_root_path).resolve()
    secondary_workspace = _prepare_workspace(
        primary_workspace.parent / "secondary-workspace",
        "secondary workspace",
    )
    _copy_workspace_config(primary_workspace, secondary_workspace)

    primary_backend = start_backend_process(
        workspace_root=str(primary_workspace),
        port=port_block.port(0),
        log_name="gateway-primary-backend",
    )
    secondary_backend = start_backend_process(
        workspace_root=str(secondary_workspace),
        port=port_block.port(1),
        log_name="gateway-secondary-backend",
    )
    gateway = start_gateway_process(
        workspace_root=primary_workspace,
        default_backend_url=f"http://127.0.0.1:{primary_backend.port}",
        port=port_block.port(2),
        refresh_config=True,
    )

    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=30,
        ) as client:
            default_workspace_response = await client.get("/api/v1/workspace")
            default_request_id = default_workspace_response.json()["request_id"]
            assert default_request_id
            assert default_workspace_response.headers["X-Request-ID"] == default_request_id
            assert workspace_id_from_response(default_workspace_response) == read_workspace_id(primary_workspace)

            add_response = await client.post(
                "/api/gateway/workspaces/local",
                json={
                    "root_path": str(secondary_workspace),
                    "name": "secondary",
                    "backend_url": f"http://127.0.0.1:{secondary_backend.port}",
                },
            )
            assert add_response.status_code == 200, add_response.text
            assert add_response.json()["request_id"]
            assert add_response.headers["X-Request-ID"] == add_response.json()["request_id"]
            workspace_list = add_response.json()["data"]
            health_response = await client.get("/api/gateway/health")
            assert health_response.status_code == 200, health_response.text
            gateway_id = health_response.json()["data"]["gateway_id"]
            default_workspace_id = next(
                item["workspace_id"]
                for item in workspace_list["items"]
                if item["workspace_id"] == read_workspace_id(primary_workspace)
                and item["gateway_id"] == gateway_id
            )
            default_owner = {"gateway_id": gateway_id, "workspace_id": default_workspace_id}
            assert workspace_list["active_workspace"] == default_owner
            default_workspace_item = next(
                item
                for item in workspace_list["items"]
                if item["workspace_id"] == default_workspace_id
            )
            assert default_workspace_item["system_default"] is True
            assert default_workspace_item["removable"] is False
            assert workspace_list["items"][0]["workspace_id"] == default_workspace_id
            secondary_workspace_item = next(
                item
                for item in workspace_list["items"]
                if item["workspace_id"] == read_workspace_id(secondary_workspace)
                and item["gateway_id"] == gateway_id
            )
            secondary_workspace_id = secondary_workspace_item["workspace_id"]
            secondary_owner = {"gateway_id": gateway_id, "workspace_id": secondary_workspace_id}
            assert secondary_workspace_item["system_default"] is False
            assert secondary_workspace_item["removable"] is True

            reorder_response = await client.put(
                "/api/gateway/workspaces/order",
                json={"workspaces": [secondary_owner, default_owner]},
            )
            assert reorder_response.status_code == 200, reorder_response.text
            reordered_list = reorder_response.json()["data"]
            assert reordered_list["active_workspace"] == default_owner
            assert [
                item["workspace_id"]
                for item in reordered_list["items"]
            ][:2] == [secondary_workspace_id, default_workspace_id]

            routed_workspace_response = await client.get("/api/v1/workspace")
            assert workspace_id_from_response(routed_workspace_response) == read_workspace_id(primary_workspace)

            create_response = await client.post(
                "/api/v1/sessions",
                json={"title": "Gateway Default Session"},
            )
            assert create_response.status_code == 200, create_response.text
            default_session_id = create_response.json()["data"]["session_id"]
            assert create_response.json()["data"]["workspace_id"] == default_workspace_id

            default_sessions_response = await client.get("/api/v1/sessions")
            assert default_sessions_response.status_code == 200
            default_titles = [
                item["title"]
                for item in default_sessions_response.json()["data"]["items"]
            ]
            assert "Gateway Default Session" in default_titles

            routed_create_response = await client.post(
                "/api/v1/sessions",
                headers={"X-Backyard-Workspace-Id": secondary_workspace_id},
                json={"title": "Gateway Routed Session"},
            )
            assert routed_create_response.status_code == 200, routed_create_response.text
            routed_session_id = routed_create_response.json()["data"]["session_id"]
            assert routed_create_response.json()["data"]["workspace_id"] == secondary_workspace_id

            secondary_sessions_response = await client.get(
                "/api/v1/sessions",
                headers={"X-Backyard-Workspace-Id": secondary_workspace_id},
            )
            assert secondary_sessions_response.status_code == 200
            secondary_titles = [
                item["title"]
                for item in secondary_sessions_response.json()["data"]["items"]
            ]
            assert "Gateway Routed Session" in secondary_titles

            primary_sessions_response = await client.get("/api/v1/sessions")
            assert primary_sessions_response.status_code == 200
            primary_session_ids = [
                item["session_id"]
                for item in primary_sessions_response.json()["data"]["items"]
            ]
            assert default_session_id in primary_session_ids
            assert routed_session_id not in primary_session_ids

            async def assert_tool_capability_protocol(workspace_id: str | None) -> None:
                headers = (
                    {"X-Backyard-Workspace-Id": workspace_id}
                    if workspace_id is not None
                    else {}
                )
                catalog_response = await client.get(
                    "/api/v1/tools?agent_id=default",
                    headers=headers,
                )
                assert catalog_response.status_code == 200, catalog_response.text
                catalog_payload = catalog_response.json()
                assert catalog_response.headers["X-Request-ID"] == catalog_payload["request_id"]
                items = catalog_payload["data"]
                assert items
                assert all(
                    "execution_enabled" in item and "model_visible" in item
                    for item in items
                )

                patch_response = await client.patch(
                    "/api/v1/tools/selection",
                    headers=headers,
                    json={
                        "agent_id": "default",
                        "changes": [
                            {
                                "tool_id": items[0]["tool_id"],
                                "execution_enabled": items[0]["execution_enabled"],
                                "model_visible": items[0]["model_visible"],
                            }
                        ],
                    },
                )
                assert patch_response.status_code == 200, patch_response.text
                patch_payload = patch_response.json()
                assert patch_response.headers["X-Request-ID"] == patch_payload["request_id"]
                assert patch_payload["data"][0]["tool_id"] == items[0]["tool_id"]

                invalid_response = await client.patch(
                    "/api/v1/tools/selection",
                    headers=headers,
                    json={
                        "agent_id": "default",
                        "changes": [
                            {
                                "tool_id": "gateway_unknown_tool",
                                "execution_enabled": False,
                                "model_visible": False,
                            }
                        ],
                    },
                )
                assert invalid_response.status_code == 400, invalid_response.text

            await assert_tool_capability_protocol(None)
            await assert_tool_capability_protocol(secondary_workspace_id)

            delete_default_response = await client.delete(
                f"/api/gateway/workspaces/{default_workspace_id}"
            )
            assert delete_default_response.status_code == 403

            delete_secondary_response = await client.delete(
                f"/api/gateway/workspaces/{secondary_workspace_id}"
            )
            assert delete_secondary_response.status_code == 200, delete_secondary_response.text
            after_delete_items = delete_secondary_response.json()["data"]["items"]
            assert all(
                item["workspace_id"] != secondary_workspace_id
                for item in after_delete_items
            )
    finally:
        close_gateway_process(gateway)
        close_backend_process(secondary_backend)
        close_backend_process(primary_backend)


@pytest.mark.asyncio
async def test_session_context_tools_query_another_workspace_through_gateway(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    gateway_local_token_supplier: Callable[[], str],
    local_context_session_service: SessionService,
    frozen_provider_prepare,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    port_block = integration_ports_for_file(Path(request.node.fspath))
    primary_workspace = Path(integration_workspace_root_path).resolve()
    secondary_workspace = _prepare_workspace(
        primary_workspace.parent / "context-tool-secondary-workspace",
        "context tool secondary workspace",
    )
    _copy_workspace_config(primary_workspace, secondary_workspace)
    gateway_port = port_block.port(22)
    gateway_url = f"http://127.0.0.1:{gateway_port}"
    primary_backend = start_backend_process(
        workspace_root=str(primary_workspace),
        port=port_block.port(20),
        log_name="context-tool-primary-backend",
    )
    secondary_backend = start_backend_process(
        workspace_root=str(secondary_workspace),
        port=port_block.port(21),
        log_name="context-tool-secondary-backend",
    )
    gateway = start_gateway_process(
        workspace_root=primary_workspace,
        default_backend_url=f"http://127.0.0.1:{primary_backend.port}",
        port=gateway_port,
    )

    gateway_scope_token = None
    request_scope_token = set_current_request_id("cross-workspace-context-tools")
    context_transport: GatewaySessionContextClient | None = None
    try:
        async with httpx.AsyncClient(
            base_url=gateway_url,
            headers=LOCAL_TOKEN_HEADERS,
            timeout=30,
        ) as client:
            health_response = await client.get("/api/gateway/health")
            assert health_response.status_code == 200, health_response.text
            gateway_id = health_response.json()["data"]["gateway_id"]
            gateway_scope_token = set_current_gateway_id(gateway_id)
            add_response = await client.post(
                "/api/gateway/workspaces/local",
                json={
                    "root_path": str(secondary_workspace),
                    "name": "context-tool-secondary",
                    "backend_url": f"http://127.0.0.1:{secondary_backend.port}",
                },
            )
            assert add_response.status_code == 200, add_response.text
            workspace_items = add_response.json()["data"]["items"]
            secondary_workspace_id = next(
                item["workspace_id"]
                for item in workspace_items
                if item["workspace_id"] == read_workspace_id(secondary_workspace)
                and item["gateway_id"] == gateway_id
            )

            create_response = await client.post(
                "/api/v1/sessions",
                headers={"X-Backyard-Workspace-Id": secondary_workspace_id},
                json={"title": "Cross Workspace Context Source"},
            )
            assert create_response.status_code == 200, create_response.text
            source_session_id = create_response.json()["data"]["session_id"]
            assert create_response.json()["data"]["workspace_id"] == secondary_workspace_id

        marker = "CROSS_WORKSPACE_CONTEXT_ALPHA"
        await _write_session_context_checkpoint(
            workspace_root=secondary_workspace,
            session_id=source_session_id,
            marker=marker,
            frozen_provider_prepare=frozen_provider_prepare,
        )

        context_transport = GatewaySessionContextClient(
            gateway_url=gateway_url,
            local_token_supplier=gateway_local_token_supplier,
        )
        context_client = GatewayContextQueryService(transport=context_transport)
        monkeypatch.setattr(
            "app.services.infrastructure.gateway_communication_client.get_gateway_local_token",
            gateway_local_token_supplier,
        )
        local_sessions = local_context_session_service
        caller = await local_sessions.create(SessionCreateRequest(title="跨工作区读取调用方"))
        caller_thread = await local_sessions.resolve_main_thread(caller.session_id)
        model_call_id = await _write_session_context_checkpoint(
            workspace_root=primary_workspace, session_id=caller.session_id,
            marker="读取远端上下文", frozen_provider_prepare=frozen_provider_prepare,
            checkpoint_id="context-tool-caller",
        )
        invocation = ToolInvocationContext(
            thread_binding=ThreadRuntimeBinding(caller.session_id, caller_thread)
        )
        local_query = _UnexpectedLocalQueryService(local_sessions.workspace_id)
        context = SimpleNamespace(
            session_id=caller.session_id,
            invocation_context=invocation,
            session_communication_service=SessionCommunicationService(
                sessions=local_sessions,
                saver=RolloutCheckpointSaver(primary_workspace / ".bkyd" / "sessions"),
                dispatcher=local_query,
                transport=GatewayCommunicationClient(gateway_url=gateway_url),
                query_service=local_query,
                persistent_tasks=local_query,
                messages=local_query,
                jobs=local_query,
                interrupt=local_query,
            ),
            session_context_query_service=local_query,
            workspace_session_context_client=context_client,
        )
        read_tool = create_read_context_tool(context)
        search_tool = create_search_context_tool(context)

        async def invoke(tool: BaseTool, arguments: dict[str, object]):
            # 不同调用使用独立 operation；同一 operation 的重试由通信 owner 冻结。
            token = invocation.set_tool_call_id(
                create_uuid_hex(), projection_identity=ItemProjectionIdentity(model_call_id=model_call_id)
            )
            try:
                return await tool.ainvoke(arguments)
            finally:
                invocation.reset_tool_call_id(token)
        resource_ref = {
            "resource_identity": str(session_resource_identity(secondary_workspace_id, source_session_id)),
            "uri": session_resource_uri(secondary_workspace_id, source_session_id),
            "scope": "workspace",
        }
        gateway_ref = {
            "resource_identity": str(gateway_session_inventory_identity(gateway_id)),
            "uri": gateway_session_inventory_uri(gateway_id),
            "scope": "gateway",
        }

        async with httpx.AsyncClient(base_url=gateway_url, timeout=30) as client:
            unauthenticated_response = await client.post(
                "/api/v1/context/read",
                headers={"X-Backyard-Workspace-Id": secondary_workspace_id},
                json=resource_ref,
            )
        assert unauthenticated_response.status_code == 401, (
            unauthenticated_response.text
        )

        overview_payload = json.loads(
            await invoke(read_tool, resource_ref)
        )
        revision = overview_payload["revision"]
        assert overview_payload["view"] == "overview"
        assert marker in json.dumps(overview_payload, ensure_ascii=False)
        overview_json = json.dumps(overview_payload, ensure_ascii=False)
        assert "diagnostic_tool" in overview_json
        assert "SECRET_REASONING_E2E" not in overview_json
        assert "SECRET_TOOL_ARG_E2E" not in overview_json
        assert "SECRET_TOOL_RESULT_E2E" not in overview_json

        detailed_payload = json.loads(
            await invoke(read_tool,
                {
                    **resource_ref,
                    "view": "records",
                    "include": [
                        "visible_text",
                        "reasoning",
                        "tool_calls",
                        "tool_results",
                    ],
                }
            )
        )
        detailed_json = json.dumps(detailed_payload, ensure_ascii=False)
        assert "SECRET_REASONING_E2E" in detailed_json
        assert "SECRET_TOOL_ARG_E2E" in detailed_json
        assert "SECRET_TOOL_RESULT_E2E" in detailed_json

        search_payload = json.loads(
            await search_tool.ainvoke(
                {
                    **resource_ref,
                    "query": marker,
                    "revision": revision,
                }
            )
        )
        assert search_payload["total_matches"] == 2
        match = search_payload["matches"][0]
        match_ref = {key: match[key] for key in ("resource_identity", "uri", "scope")}
        assert match_ref == resource_ref

        read_payload = json.loads(
            await invoke(read_tool,
                {
                    **match_ref,
                    "view": "records",
                    "revision": match["revision"],
                }
            )
        )
        assert marker in json.dumps(read_payload, ensure_ascii=False)

        inventory_payload = json.loads(
            await invoke(read_tool,
                {
                    **gateway_ref,
                    "view": "inventory",
                }
            )
        )
        assert secondary_workspace_id in json.dumps(inventory_payload)

        gateway_search_payload = json.loads(
            await search_tool.ainvoke(
                {
                    **gateway_ref,
                    "query": marker,
                }
            )
        )
        events = gateway_search_payload["events"]
        assert events[0]["type"] == "scope" and events[-1]["type"] == "end"
        assert events[-1]["summary"]["returned_results"] >= 2
        assert all(branch["state"] == "complete" for branch in events[-1]["summary"]["branches"])

        invoker = create_extension_tool_invoker_tool(
            [read_tool, search_tool],
            catalog_binding_resolver=create_extension_catalog_resolver_from_tools(
                [read_tool, search_tool]
            ),
        )
        await _write_session_context_checkpoint(
            workspace_root=secondary_workspace,
            session_id=source_session_id,
            marker=f"{marker}_UPDATED",
            frozen_provider_prepare=frozen_provider_prepare,
            checkpoint_id="ckpt-cross-workspace-context-updated",
        )
        stale_result = await invoke(invoker,
            {
                "type": "tool_call",
                "id": "call_stale_locator",
                "name": invoker.name,
                "args": {
                    "tool_name": read_tool.name,
                    "arguments": {
                        **match_ref,
                        "view": "records",
                        "revision": match["revision"],
                    },
                },
            }
        )
        assert isinstance(stale_result, ToolMessage)
        assert stale_result.status == "error"
        assert stale_result.text == "read-snapshot-mismatch"

        failed_result = await invoke(invoker,
            {
                "type": "tool_call",
                "id": "call_wrong_workspace",
                "name": invoker.name,
                "args": {
                    "tool_name": read_tool.name,
                    "arguments": {
                        "resource_identity": str(session_resource_identity("00000000-0000-4000-8000-000000000099", source_session_id)),
                        "uri": session_resource_uri("00000000-0000-4000-8000-000000000099", source_session_id),
                        "scope": "workspace",
                    },
                },
            }
        )
        assert isinstance(failed_result, ToolMessage)
        assert failed_result.status == "error"
        assert failed_result.text == (
            "Gateway 通信失败: path=/api/gateway/federation/discovery, "
            "request_id=cross-workspace-context-tools, stage=http_response, "
            "status=409, code=target_not_resolvable"
        )
        failure = json.loads(next(
            record.getMessage().split("；原始响应=", maxsplit=1)[1]
            for record in reversed(caplog.records)
            if record.name == "app.services.infrastructure.gateway_communication_client"
            and "code=target_not_resolvable；原始响应=" in record.getMessage()
        ))
        assert failure["detail"]["code"] == "target_not_resolvable"
        assert failure["request_id"] == "cross-workspace-context-tools"

        close_backend_process(secondary_backend)
        partial_gateway_search = json.loads(
            await search_tool.ainvoke(
                {**gateway_ref, "query": marker}
            )
        )
        branches = partial_gateway_search["events"][-1]["summary"]["branches"]
        assert any(branch["state"] == "failed" and branch["branch"]["owner"] == {
            "gateway_id": gateway_id, "workspace_id": secondary_workspace_id,
        } for branch in branches)
    finally:
        if context_transport is not None:
            await context_transport.aclose()
        if gateway_scope_token is not None:
            reset_current_gateway_id(gateway_scope_token)
        reset_current_request_id(request_scope_token)
        close_gateway_process(gateway)
        close_backend_process(secondary_backend)
        close_backend_process(primary_backend)


@pytest.mark.asyncio
async def test_gateway_restores_frontend_added_managed_local_workspace(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
):
    port_block = integration_ports_for_file(Path(request.node.fspath))
    primary_workspace = Path(integration_workspace_root_path).resolve()
    managed_workspace = _prepare_workspace(
        primary_workspace.parent / "managed-local-workspace",
        "managed local workspace",
    )
    _copy_workspace_config(primary_workspace, managed_workspace)
    primary_backend = start_backend_process(
        workspace_root=str(primary_workspace),
        port=port_block.port(10),
        log_name="gateway-managed-primary-backend",
    )
    gateway = start_gateway_process(
        workspace_root=primary_workspace,
        default_backend_url=f"http://127.0.0.1:{primary_backend.port}",
        port=port_block.port(11),
    )

    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=60,
        ) as client:
            add_response = await client.post(
                "/api/gateway/workspaces/local",
                json={"root_path": str(managed_workspace), "name": "managed-local"},
            )
            assert add_response.status_code == 200, add_response.text
            managed_item = next(
                item
                for item in add_response.json()["data"]["items"]
                if item["workspace_id"] == read_workspace_id(managed_workspace)
            )
            managed_workspace_id = managed_item["workspace_id"]
            managed_owner = {"gateway_id": managed_item["gateway_id"], "workspace_id": managed_workspace_id}
            assert managed_item["managed"] is True
            assert managed_item["status"] == "ready"
            assert managed_item["backend_generation"]
            assert managed_item["affected_workspace_ids"] == [managed_workspace_id]
            activate_response = await client.post(
                f"/api/gateway/workspaces/{managed_workspace_id}/activate"
            )
            assert activate_response.status_code == 200, activate_response.text

        close_gateway_process(gateway)
        gateway = start_gateway_process(
            workspace_root=primary_workspace,
            default_backend_url=f"http://127.0.0.1:{primary_backend.port}",
            port=port_block.port(11),
        )
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=60,
        ) as restarted_client:
            restored_response = await restarted_client.get("/api/gateway/workspaces")
            assert restored_response.status_code == 200, restored_response.text
            restored_list = restored_response.json()["data"]
            restored_item = next(
                item
                for item in restored_list["items"]
                if item["workspace_id"] == managed_workspace_id
            )
            assert restored_item["status"] == "ready"
            assert restored_item["connection_error"] is None
            assert restored_list["active_workspace"] == managed_owner
            cleanup_response = await restarted_client.delete(
                f"/api/gateway/workspaces/{managed_workspace_id}"
            )
            assert cleanup_response.status_code == 200, cleanup_response.text
    finally:
        close_gateway_process(gateway)
        close_backend_process(primary_backend)


@pytest.mark.asyncio
async def test_gateway_pending_restart_is_loaded_by_new_gateway_process(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
):
    port_block = integration_ports_for_file(Path(request.node.fspath))
    primary_workspace = Path(integration_workspace_root_path).resolve()
    primary_backend = start_backend_process(
        workspace_root=str(primary_workspace),
        port=port_block.port(10),
        log_name="gateway-pending-primary-backend",
    )
    gateway = start_gateway_process(
        workspace_root=primary_workspace,
        default_backend_url=f"http://127.0.0.1:{primary_backend.port}",
        port=port_block.port(11),
    )
    gateway_config_path = (
        primary_workspace.parent / "backyard-home" / "config" / "gateway.jsonc"
    )
    gateway_state_path = (
        primary_workspace.parent
        / "backyard-home"
        / "state"
        / "gateway"
        / "gateway.sqlite"
    )

    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=60,
        ) as client:
            document = gateway_config_path.read_text(encoding="utf-8")
            config = commentjson.loads(document)
            _set_gateway_poll_interval(config, 0.75)
            changed_document = json.dumps(config, ensure_ascii=False, indent=2)
            assert changed_document != document
            gateway_config_path.write_text(changed_document, encoding="utf-8")
            pending_status = await _wait_for_gateway_pending_restart(client)

        close_gateway_process(gateway)
        gateway = None
        state = GatewayStateStore(path=gateway_state_path)
        try:
            candidate_ref = pending_status["candidate_ref"]
            assert isinstance(candidate_ref, str)
            intent = state.get_gateway_restart_intent(candidate_ref=candidate_ref)
            assert intent is not None
            pending = state.get_pending_config_candidate(
                config_domain="gateway",
                candidate_id=intent.candidate_id,
            )
            assert pending is not None
        finally:
            state.close()

        gateway = start_gateway_process(
            workspace_root=primary_workspace,
            default_backend_url=f"http://127.0.0.1:{primary_backend.port}",
            port=port_block.port(11),
            extra_env={
                "BACKYARD_CONFIG_CANDIDATE_REF": intent.candidate_ref,
                "BACKYARD_CONFIG_GENERATION": intent.target_generation,
                "BACKYARD_CONFIG_FENCING_TOKEN": intent.fencing_token,
            },
        )
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=60,
        ) as restarted_client:
            status_response = await restarted_client.get(
                "/api/gateway/config/reload-status"
            )
            assert status_response.status_code == 200, status_response.text
            status = status_response.json()["data"]
            assert status["state"] == "active"
            assert status["restart_required"] is False
            assert status["candidate_ref"] is None
            assert status["pending_revision"] is None
            assert status["candidate_id"] is None
            assert status["attempt_id"] is None
            assert status["apply_id"] is None

        close_gateway_process(gateway)
        gateway = None
        state = GatewayStateStore(path=gateway_state_path)
        try:
            active_snapshot = state.get_active_config_snapshot("gateway")
            assert active_snapshot is not None
            assert (
                active_snapshot.payload["runtime"]["gateway"]["process"]["health"][
                    "poll_interval_seconds"
                ]
                == 0.75
            )
            new_generation = state.get_gateway_runtime_generation(
                generation_id=intent.target_generation
            )
            old_generation = state.get_gateway_runtime_generation(
                generation_id=intent.old_generation
            )
            assert new_generation is not None
            assert new_generation.state == "closed"
            assert new_generation.listener_state == "closed"
            assert old_generation is not None
            assert old_generation.state == "active"
            assert old_generation.listener_state == "draining"
        finally:
            state.close()
    finally:
        if gateway is not None:
            close_gateway_process(gateway)
        close_backend_process(primary_backend)


@pytest.mark.asyncio
async def test_gateway_expired_pending_requires_explicit_retry_before_startup(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
):
    port_block = integration_ports_for_file(Path(request.node.fspath))
    primary_workspace = Path(integration_workspace_root_path).resolve()
    primary_backend = start_backend_process(
        workspace_root=str(primary_workspace),
        port=port_block.port(12),
        log_name="gateway-expired-pending-backend",
    )
    gateway = start_gateway_process(
        workspace_root=primary_workspace,
        default_backend_url=f"http://127.0.0.1:{primary_backend.port}",
        port=port_block.port(13),
    )
    gateway_config_path = (
        primary_workspace.parent / "backyard-home" / "config" / "gateway.jsonc"
    )
    gateway_state_path = (
        primary_workspace.parent
        / "backyard-home"
        / "state"
        / "gateway"
        / "gateway.sqlite"
    )

    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=60,
        ) as client:
            document = gateway_config_path.read_text(encoding="utf-8")
            config = commentjson.loads(document)
            _set_gateway_poll_interval(config, 0.85)
            changed_document = json.dumps(config, ensure_ascii=False, indent=2)
            assert changed_document != document
            gateway_config_path.write_text(changed_document, encoding="utf-8")
            pending_status = await _wait_for_gateway_pending_restart(client)

        close_gateway_process(gateway)
        gateway = None
        state = GatewayStateStore(path=gateway_state_path)
        try:
            candidate_ref = pending_status["candidate_ref"]
            assert isinstance(candidate_ref, str)
            intent = state.get_gateway_restart_intent(candidate_ref=candidate_ref)
            assert intent is not None
            with state.connection() as connection:
                connection.execute(
                    "UPDATE gateway_restart_intent SET expires_at = ? "
                    "WHERE candidate_ref = ?",
                    ("1970-01-01T00:00:00+00:00", candidate_ref),
                )
                connection.commit()
        finally:
            state.close()

        with pytest.raises(RuntimeError, match="Gateway 提前退出"):
            start_gateway_process(
                workspace_root=primary_workspace,
                default_backend_url=f"http://127.0.0.1:{primary_backend.port}",
                port=port_block.port(13),
                extra_env={
                    "BACKYARD_CONFIG_CANDIDATE_REF": intent.candidate_ref,
                    "BACKYARD_CONFIG_GENERATION": intent.target_generation,
                    "BACKYARD_CONFIG_FENCING_TOKEN": intent.fencing_token,
                },
            )

        state = GatewayStateStore(path=gateway_state_path)
        try:
            retried = state.retry_gateway_restart(
                candidate_ref=intent.candidate_ref,
                target_generation="gateway-generation-expired-retry",
                requested_by="integration-test-retry",
            )
        finally:
            state.close()

        gateway = start_gateway_process(
            workspace_root=primary_workspace,
            default_backend_url=f"http://127.0.0.1:{primary_backend.port}",
            port=port_block.port(13),
            extra_env={
                "BACKYARD_CONFIG_CANDIDATE_REF": retried.candidate_ref,
                "BACKYARD_CONFIG_GENERATION": retried.target_generation,
                "BACKYARD_CONFIG_FENCING_TOKEN": retried.fencing_token,
            },
        )
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=60,
        ) as client:
            status_response = await client.get("/api/gateway/config/reload-status")
            assert status_response.status_code == 200, status_response.text
            status = status_response.json()["data"]
            assert status["state"] == "active"
            assert status["pending_revision"] is None
            assert status["candidate_id"] is None
            assert status["candidate_ref"] is None
            assert status["attempt_id"] is None
            assert status["apply_id"] is None
    finally:
        if gateway is not None:
            close_gateway_process(gateway)
        close_backend_process(primary_backend)


@pytest.mark.asyncio
async def test_gateway_pending_startup_failure_keeps_active_snapshot_recoverable(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
):
    port_block = integration_ports_for_file(Path(request.node.fspath))
    primary_workspace = Path(integration_workspace_root_path).resolve()
    primary_backend = start_backend_process(
        workspace_root=str(primary_workspace),
        port=port_block.port(14),
        log_name="gateway-pending-startup-failure-backend",
    )
    gateway = start_gateway_process(
        workspace_root=primary_workspace,
        default_backend_url=f"http://127.0.0.1:{primary_backend.port}",
        port=port_block.port(15),
    )
    gateway_config_path = (
        primary_workspace.parent / "backyard-home" / "config" / "gateway.jsonc"
    )
    gateway_state_path = (
        primary_workspace.parent
        / "backyard-home"
        / "state"
        / "gateway"
        / "gateway.sqlite"
    )

    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=60,
        ) as client:
            document = gateway_config_path.read_text(encoding="utf-8")
            config = commentjson.loads(document)
            _set_gateway_poll_interval(config, 0.9)
            changed_document = json.dumps(config, ensure_ascii=False, indent=2)
            assert changed_document != document
            gateway_config_path.write_text(changed_document, encoding="utf-8")
            pending_status = await _wait_for_gateway_pending_restart(client)

        close_gateway_process(gateway)
        gateway = None
        state = GatewayStateStore(path=gateway_state_path)
        try:
            candidate_ref = pending_status["candidate_ref"]
            assert isinstance(candidate_ref, str)
            intent = state.get_gateway_restart_intent(candidate_ref=candidate_ref)
            assert intent is not None
            pending = state.get_pending_config_candidate(
                config_domain="gateway",
                candidate_id=intent.candidate_id,
            )
            assert pending is not None
            active_before = state.get_active_config_snapshot("gateway")
            assert active_before is not None
            active_poll_interval = active_before.payload["runtime"]["gateway"][
                "process"
            ]["health"]["poll_interval_seconds"]
            with state.connection() as connection:
                connection.execute(
                    "UPDATE config_pending_candidate SET payload_json = ? "
                    "WHERE config_domain = 'gateway' AND candidate_id = ?",
                    (
                        json.dumps(
                            {"runtime": {"gateway": {"process": "invalid"}}},
                            ensure_ascii=False,
                        ),
                        pending.candidate_id,
                    ),
                )
                connection.commit()
        finally:
            state.close()

        with pytest.raises(RuntimeError, match=r"测试进程提前退出: .*returncode=3,"):
            start_gateway_process(
                workspace_root=primary_workspace,
                default_backend_url=f"http://127.0.0.1:{primary_backend.port}",
                port=port_block.port(15),
                extra_env={
                    "BACKYARD_CONFIG_CANDIDATE_REF": intent.candidate_ref,
                    "BACKYARD_CONFIG_GENERATION": intent.target_generation,
                    "BACKYARD_CONFIG_FENCING_TOKEN": intent.fencing_token,
                },
            )

        state = GatewayStateStore(path=gateway_state_path)
        try:
            failed_intent = state.get_gateway_restart_intent(
                candidate_ref=intent.candidate_ref
            )
            failed_pending = state.get_pending_config_candidate(
                config_domain="gateway",
                candidate_id=intent.candidate_id,
            )
            active_snapshot = state.get_active_config_snapshot("gateway")
            assert failed_intent is not None
            assert failed_intent.state == "recovery_required"
            assert failed_intent.last_error is not None
            assert failed_intent.last_error.startswith(
                "Gateway pending generation 启动失败: stage=startup, error="
            )
            assert failed_pending is not None
            assert failed_pending.state == "recovery_required"
            assert failed_pending.last_error == failed_intent.last_error
            assert str(primary_workspace) not in failed_intent.last_error
            assert str(gateway_state_path) not in failed_intent.last_error
            assert active_snapshot is not None
            assert active_snapshot.state == "active"
            assert (
                active_snapshot.payload["runtime"]["gateway"]["process"]["health"][
                    "poll_interval_seconds"
                ]
                == active_poll_interval
            )
        finally:
            state.close()

        gateway = start_gateway_process(
            workspace_root=primary_workspace,
            default_backend_url=f"http://127.0.0.1:{primary_backend.port}",
            port=port_block.port(15),
        )
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=60,
        ) as recovered_client:
            status_response = await recovered_client.get(
                "/api/gateway/config/reload-status"
            )
            assert status_response.status_code == 200, status_response.text
            status = status_response.json()["data"]
            assert status["state"] == "recovery_required"
            assert status["restart_required"] is False
            assert status["candidate_ref"] == intent.candidate_ref
            assert status["pending_revision"] == pending.pending_revision
            assert status["candidate_id"] == pending.candidate_id
            assert status["active_revision"] == active_before.active_revision
            assert status["revision"] == active_before.effective_digest
            assert status["last_error"] == failed_pending.last_error
            assert status["healthy"] is False
            assert status_response.headers["X-Request-ID"] == status_response.json()["request_id"]
            # 恢复态是可管理的旧 active 服务，不只是能返回配置状态。
            for endpoint in ("/api/gateway/health", "/api/gateway/workspaces", "/api/v1/workspace"):
                response = await recovered_client.get(endpoint)
                assert response.status_code == 200, response.text
                assert response.headers["X-Request-ID"] == response.json()["request_id"]
            events_response = await recovered_client.get("/api/gateway/config/events")
            assert events_response.status_code == 200, events_response.text
            events = events_response.json()["data"]["events"]
            assert [event["result"] for event in events] == ["restart_required", "recovery_required"]
            assert events[-1]["candidate_id"] == pending.candidate_id
            assert events[-1]["error"] == failed_pending.last_error

        close_gateway_process(gateway)
        gateway = None
        state = GatewayStateStore(path=gateway_state_path)
        try:
            assert state.get_pending_config_candidate(
                config_domain="gateway", candidate_id=intent.candidate_id,
            ) == failed_pending
            assert state.get_gateway_restart_intent(candidate_ref=intent.candidate_ref) == failed_intent
            assert state.get_active_config_snapshot("gateway") == active_before
        finally:
            state.close()
    finally:
        if gateway is not None:
            close_gateway_process(gateway)
        close_backend_process(primary_backend)


@pytest.mark.asyncio
async def test_gateway_stale_pending_startup_cannot_mutate_restart_state(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
):
    port_block = integration_ports_for_file(Path(request.node.fspath))
    primary_workspace = Path(integration_workspace_root_path).resolve()
    primary_backend = start_backend_process(
        workspace_root=str(primary_workspace),
        port=port_block.port(16),
        log_name="gateway-stale-pending-backend",
    )
    gateway = start_gateway_process(
        workspace_root=primary_workspace,
        default_backend_url=f"http://127.0.0.1:{primary_backend.port}",
        port=port_block.port(17),
    )
    gateway_config_path = (
        primary_workspace.parent / "backyard-home" / "config" / "gateway.jsonc"
    )
    gateway_state_path = (
        primary_workspace.parent
        / "backyard-home"
        / "state"
        / "gateway"
        / "gateway.sqlite"
    )

    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=60,
        ) as client:
            document = gateway_config_path.read_text(encoding="utf-8")
            config = commentjson.loads(document)
            _set_gateway_poll_interval(config, 0.95)
            changed_document = json.dumps(config, ensure_ascii=False, indent=2)
            assert changed_document != document
            gateway_config_path.write_text(changed_document, encoding="utf-8")
            pending_status = await _wait_for_gateway_pending_restart(client)

        close_gateway_process(gateway)
        gateway = None
        state = GatewayStateStore(path=gateway_state_path)
        try:
            candidate_ref = pending_status["candidate_ref"]
            assert isinstance(candidate_ref, str)
            intent = state.get_gateway_restart_intent(candidate_ref=candidate_ref)
            assert intent is not None
            pending = state.get_pending_config_candidate(
                config_domain="gateway",
                candidate_id=intent.candidate_id,
            )
            assert pending is not None
            pending_last_error = pending.last_error
        finally:
            state.close()

        with pytest.raises(RuntimeError, match="Gateway 提前退出"):
            start_gateway_process(
                workspace_root=primary_workspace,
                default_backend_url=f"http://127.0.0.1:{primary_backend.port}",
                port=port_block.port(17),
                extra_env={
                    "BACKYARD_CONFIG_CANDIDATE_REF": intent.candidate_ref,
                    "BACKYARD_CONFIG_GENERATION": (
                        f"stale-{intent.target_generation}"
                    ),
                    "BACKYARD_CONFIG_FENCING_TOKEN": intent.fencing_token,
                },
            )

        state = GatewayStateStore(path=gateway_state_path)
        try:
            unchanged_intent = state.get_gateway_restart_intent(
                candidate_ref=intent.candidate_ref
            )
            unchanged_pending = state.get_pending_config_candidate(
                config_domain="gateway",
                candidate_id=intent.candidate_id,
            )
            assert unchanged_intent is not None
            assert unchanged_intent.state == "pending"
            assert unchanged_intent.last_error is None
            assert unchanged_pending is not None
            assert unchanged_pending.state == "pending_restart"
            assert unchanged_pending.last_error == pending_last_error
        finally:
            state.close()

        gateway = start_gateway_process(
            workspace_root=primary_workspace,
            default_backend_url=f"http://127.0.0.1:{primary_backend.port}",
            port=port_block.port(17),
        )
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=60,
        ) as recovered_client:
            status_response = await recovered_client.get(
                "/api/gateway/config/reload-status"
            )
            assert status_response.status_code == 200, status_response.text
            status = status_response.json()["data"]
            assert status["state"] == "pending_restart"
            assert status["restart_required"] is True
            assert status["candidate_ref"] == intent.candidate_ref
    finally:
        if gateway is not None:
            close_gateway_process(gateway)
        close_backend_process(primary_backend)


@pytest.mark.asyncio
async def test_gateway_federation_reconciles_pending_restart_offline_and_cursor_gap(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    monkeypatch: pytest.MonkeyPatch,
):
    port_block = integration_ports_for_file(Path(request.node.fspath))
    local_workspace = Path(integration_workspace_root_path).resolve()
    remote_workspace = _prepare_workspace(
        local_workspace.parent / "remote-gateway-host" / "workspace",
        "remote gateway workspace",
    )
    _copy_workspace_config(local_workspace, remote_workspace)
    remote_backend = start_backend_process(
        workspace_root=str(remote_workspace),
        port=port_block.port(30),
        log_name="gateway-federation-remote-backend",
    )
    remote_gateway = start_gateway_process(
        workspace_root=remote_workspace,
        default_backend_url=f"http://127.0.0.1:{remote_backend.port}",
        port=port_block.port(31),
    )
    local_gateway_root = (
        local_workspace.parent / "backyard-home" / "state" / "gateway"
    )
    remote_gateway_root = (
        remote_workspace.parent / "backyard-home" / "state" / "gateway"
    )
    local_state = GatewayStateStore(path=local_gateway_root / "gateway.sqlite")
    local_registry: GatewayWorkspaceRegistry | None = None
    connection_id = "rgw_real_process_federation"
    try:
        monkeypatch.setenv("BACKYARD_GATEWAY_ROOT", str(local_gateway_root))
        remote_gateway_id = load_or_create_gateway_id(
            remote_gateway_root / "identity.json"
        )
        credential = FederationCredentialStore(
            storage_path=local_gateway_root / "credentials" / "federation.json"
        ).issue(
            connection_id=connection_id,
            peer_gateway_id="gateway_local_federation_test",
        )
        FederationCredentialStore(
            storage_path=remote_gateway_root / "credentials" / "federation.json"
        ).put(credential)
        local_registry = GatewayWorkspaceRegistry(
            storage_path=local_gateway_root / "workspaces.json",
            state_store=local_state,
        )
        local_registry.upsert_remote_gateway(
            RemoteGatewayConnection(
                connection_id=connection_id,
                name="real remote gateway",
                host="127.0.0.1",
                port=0,
                username="integration",
                private_key_path=None,
                ssh_config_host=None,
                remote_gateway_port=remote_gateway.port,
                remote_gateway_id=remote_gateway_id,
                protocol_version=FEDERATION_PROTOCOL_VERSION,
                source_owner="manual",
            ),
            runtime=WorkspaceRuntime(
                service_urls={
                    "workspace_api": f"http://127.0.0.1:{remote_gateway.port}"
                }
            ),
        )

        projected = await refresh_remote_gateway_projections(
            registry=local_registry,
            connection_id=connection_id,
        )
        assert projected
        projected_workspace_id = projected[0].workspace_id
        initial_cursor = local_registry.remote_gateway_connection(
            connection_id
        ).remote_config_event_cursor

        remote_config_path = (
            remote_workspace.parent / "backyard-home" / "config" / "gateway.jsonc"
        )
        document = remote_config_path.read_text(encoding="utf-8")
        remote_config = commentjson.loads(document)
        remote_config.setdefault("settings", {}).setdefault("gateway", {}).setdefault("permissions", {}).setdefault("federation", {}).setdefault("rules", []).append({
            "capability": "managed_workspace_admin",
            "effect": "allow",
            "principal_ref": principal_ref_for_gateway(credential.peer_gateway_id),
        })
        _set_gateway_poll_interval(remote_config, 0.75)
        changed_document = json.dumps(remote_config, ensure_ascii=False, indent=2)
        assert changed_document != document
        remote_config_path.write_text(changed_document, encoding="utf-8")
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{remote_gateway.port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=60,
        ) as remote_client:
            remote_pending_status = await _wait_for_gateway_pending_restart(
                remote_client
            )
        refreshed_pending = await refresh_remote_gateway_projections(
            registry=local_registry,
            connection_id=connection_id,
        )
        assert refreshed_pending[0].workspace_id == projected_workspace_id
        pending_connection = local_registry.remote_gateway_connection(connection_id)
        assert pending_connection.remote_restart_required is True
        assert pending_connection.remote_candidate_ref == remote_pending_status[
            "candidate_ref"
        ]
        assert pending_connection.remote_config_event_cursor is not None
        assert pending_connection.remote_config_event_cursor > (initial_cursor or 0)

        close_gateway_process(remote_gateway)
        remote_gateway = None
        with pytest.raises(httpx.HTTPError):
            await refresh_remote_gateway_projections(
                registry=local_registry,
                connection_id=connection_id,
            )
        assert local_registry.has_target(projected_workspace_id)
        assert (
            local_registry.remote_gateway_connection(connection_id).remote_candidate_ref
            == remote_pending_status["candidate_ref"]
        )

        remote_state = GatewayStateStore(path=remote_gateway_root / "gateway.sqlite")
        try:
            candidate_ref = remote_pending_status["candidate_ref"]
            assert isinstance(candidate_ref, str)
            intent = remote_state.get_gateway_restart_intent(
                candidate_ref=candidate_ref
            )
            assert intent is not None
            remote_first_cursor, remote_max_cursor = remote_state.config_event_bounds(
                config_domain="gateway"
            )
            assert remote_first_cursor is not None
            assert remote_max_cursor >= 1
        finally:
            remote_state.close()

        remote_gateway = start_gateway_process(
            workspace_root=remote_workspace,
            default_backend_url=f"http://127.0.0.1:{remote_backend.port}",
            port=port_block.port(31),
            extra_env={
                "BACKYARD_CONFIG_CANDIDATE_REF": intent.candidate_ref,
                "BACKYARD_CONFIG_GENERATION": intent.target_generation,
                "BACKYARD_CONFIG_FENCING_TOKEN": intent.fencing_token,
            },
        )
        refreshed_active = await refresh_remote_gateway_projections(
            registry=local_registry,
            connection_id=connection_id,
        )
        assert refreshed_active[0].workspace_id == projected_workspace_id
        active_connection = local_registry.remote_gateway_connection(connection_id)
        assert active_connection.remote_restart_required is False
        assert active_connection.remote_candidate_ref is None

        remote_managed_root = remote_workspace.parent / "managed-projection"
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{remote_gateway.port}",
            headers={"X-Backyard-Federation-Token": credential.token},
            timeout=60,
        ) as remote_client:
            create_response = await remote_client.post(
                "/api/gateway/federation/managed-workspaces",
                json={
                    "root_path": str(remote_managed_root),
                    "name": "projected managed workspace",
                    "create_directory": True,
                },
            )
            assert create_response.status_code == 200, create_response.text
        projected_after_update = await refresh_remote_gateway_projections(
            registry=local_registry,
            connection_id=connection_id,
        )
        assert any(
            item.name == "projected managed workspace" and item.root_path is None
            for item in projected_after_update
        )

        second_document = remote_config_path.read_text(encoding="utf-8")
        second_changed_document = second_document.replace(
            '"poll_interval_seconds": 0.75',
            '"poll_interval_seconds": 0.8',
            1,
        )
        assert second_changed_document != second_document
        remote_config_path.write_text(second_changed_document, encoding="utf-8")
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{remote_gateway.port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=60,
        ) as remote_client:
            await _wait_for_gateway_pending_restart(remote_client)
        close_gateway_process(remote_gateway)
        remote_gateway = None
        remote_state = GatewayStateStore(path=remote_gateway_root / "gateway.sqlite")
        try:
            _, max_cursor = remote_state.config_event_bounds(config_domain="gateway")
            assert max_cursor >= 3
            connection = remote_state.connection()
            try:
                connection.execute(
                    """
                    UPDATE config_events
                    SET occurred_at = '2000-01-01T00:00:00+00:00'
                    WHERE config_domain = 'gateway' AND event_seq < ?
                    """,
                    (max_cursor,),
                )
                connection.commit()
            finally:
                connection.close()
            assert remote_state.prune_config_events(config_domain="gateway") >= 1
            first_after_prune, _ = remote_state.config_event_bounds(
                config_domain="gateway"
            )
            assert first_after_prune == max_cursor
        finally:
            remote_state.close()
        remote_gateway = start_gateway_process(
            workspace_root=remote_workspace,
            default_backend_url=f"http://127.0.0.1:{remote_backend.port}",
            port=port_block.port(31),
        )
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{remote_gateway.port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=30,
        ) as remote_client:
            gap_response = await remote_client.get(
                "/api/gateway/config/events",
                params={"after": max_cursor - 2},
            )
            assert gap_response.status_code == 410, gap_response.text
            assert gap_response.json()["detail"]["code"] == "snapshot_required"
    finally:
        _remove_remote_gateway_registration(
            registry=local_registry,
            gateway_root=local_gateway_root,
            connection_id=connection_id,
        )
        if local_registry is not None:
            local_registry.close()
        local_state.close()
        if remote_gateway is not None:
            close_gateway_process(remote_gateway)
        close_backend_process(remote_backend)
