"""目标 Gateway 归属必须在原工作区代理准入前确定，与发送方身份分离。"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from starlette.requests import Request
from starlette.responses import Response

from app.core.gateway_credentials import get_gateway_local_token
from app.core.resource_uri import resource_display_uri
from app.core.trace_middleware import TraceMiddleware
from app.gateway.auth import LOCAL_TOKEN, LocalAuthEvidenceMiddleware
from app.gateway.control.catalog_search import (
    GatewaySessionCatalogSearchService,
    _CatalogSnapshot,
)
from app.gateway.credentials import FederationCredentialStore, load_or_create_gateway_id
from app.gateway.federation import FEDERATION_PROTOCOL_VERSION, RemoteGatewayConnection
from app.gateway.main import gateway_http_exception_handler
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from app.gateway.runtime.workspace import WorkspaceRuntime
from app.gateway.server.resource_navigation import router as navigation_router
from app.gateway.server.session_catalog import router as catalog_router
from app.gateway.server.text_mutation import router as text_mutation_router
from app.gateway.server.workspace_proxy import router
from app.protocol.federation import (
    FEDERATION_CHANNEL_CLOSED,
    FEDERATION_DEADLINE_EXCEEDED,
    FederationError,
)
from app.protocol.gateway_http import (
    GATEWAY_READ_DEADLINE_HEADER,
    TARGET_GATEWAY_ID_HEADER,
)
from app.schemas.gateway.federation_targets import (
    ContextGrantTarget,
    ResourceNavigationGrantTarget,
)
from app.schemas.gateway.management_targets import GatewayConnectionStateDTO
from app.schemas.gateway.workspace_identity import GatewaySearchWorkspaceOwnerDTO
from app.schemas.internal_v2.session_navigation import SessionCatalogNodeDTO
from app.services.business.session_navigation.catalog_query import (
    compute_catalog_view_revision,
)
from app.services.infrastructure.resource_platform.virtual_resources.session_context import (
    workspace_session_inventory_identity,
    workspace_session_inventory_uri,
)

WORKSPACE_ID = "00000000-0000-4000-8000-000000000001"
REMOTE_GATEWAY_IDS = ("gateway_" + "b" * 32, "gateway_" + "c" * 32)


@dataclass
class Relay:
    gateway_id: str
    calls: list[dict[str, object]] = field(default_factory=list)

    async def relay_operation(self, **arguments: object) -> dict[str, object]:
        self.calls.append(arguments)
        target = arguments["target"]
        if isinstance(target, ContextGrantTarget):
            return {"selected_gateway": target.gateway_id, "uri": target.uri}
        assert isinstance(target, ResourceNavigationGrantTarget)
        uri = target.uri
        return {"node": {"uri": uri, "resource_shape": "file", "operations": ["describe", "read"]}, "content": "REMOTE"}


@dataclass
class Proxy:
    client: httpx.AsyncClient
    registry: GatewayWorkspaceRegistry
    gateway_id: str
    requests: list[httpx.Request]
    relay: Relay
    credentials: FederationCredentialStore
    catalog: GatewaySessionCatalogSearchService


@pytest.fixture
async def target_proxy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Proxy]:
    root = tmp_path / "gateway"
    monkeypatch.setenv("BACKYARD_GATEWAY_ROOT", str(root))
    gateway_id = load_or_create_gateway_id(root / "identity.json")
    registry = GatewayWorkspaceRegistry(storage_path=root / "workspaces.json", gateway_id=gateway_id)
    registry.upsert(WorkspaceTarget(
        gateway_id=gateway_id, workspace_id=WORKSPACE_ID, name="本机",
        root_path=str(tmp_path / "native"), backend_url="http://local.test", connection_kind="local",
    ))
    credentials = FederationCredentialStore(storage_path=root / "credentials/federation.json")
    for index, owner in enumerate(REMOTE_GATEWAY_IDS):
        connection_id = f"rgw_{index}"
        connection = RemoteGatewayConnection(
            connection_id=connection_id, name="远端", host=f"remote-{index}.test", port=22, username="unit",
            private_key_path=None, ssh_config_host=None, remote_gateway_port=8014, remote_gateway_id=owner,
            protocol_version=FEDERATION_PROTOCOL_VERSION, source_owner="manual", remote_config_event_cursor=1,
        )
        registry.apply_remote_projection_snapshot(connection=connection, projections=(WorkspaceTarget(
            gateway_id=owner, workspace_id=WORKSPACE_ID, name="远端", root_path=None,
            backend_url=f"http://remote-{index}.test", connection_kind="remote_gateway", owner="remote_projection",
            remote_gateway_connection_ids=(connection_id,),
        ),), runtime=WorkspaceRuntime(service_urls={"workspace_api": f"http://remote-{index}.test"}))
        credentials.issue(
            connection_id=connection_id, peer_gateway_id=gateway_id,
        )
    forwarded: list[httpx.Request] = []

    def receive(request: httpx.Request) -> httpx.Response:
        forwarded.append(request)
        if request.headers["X-Request-ID"] == "req_forged":
            return httpx.Response(401, json={"detail": "invalid local token"},
                                  headers={"X-Backyard-Local-Auth-Rejected": "req_forged"})
        if request.method == "HEAD":
            return httpx.Response(200, headers={
                "Content-Type": "image/jpeg", "Content-Length": "137",
                "Content-Disposition": "inline; filename*=utf-8''%E5%8E%9F%E4%BB%B6.jpg",
                "Cache-Control": "no-store", "X-Request-ID": request.headers["X-Request-ID"],
            })
        return httpx.Response(200, json={"data": {"host": request.url.host},
                                         "request_id": request.headers["X-Request-ID"]})

    app = FastAPI()
    app.add_middleware(LocalAuthEvidenceMiddleware)
    app.add_middleware(TraceMiddleware)

    async def http_error(request: Request, error: Exception) -> Response:
        assert isinstance(error, HTTPException)
        return await gateway_http_exception_handler(request, error)

    app.add_exception_handler(HTTPException, http_error)
    app.include_router(navigation_router)
    app.include_router(catalog_router)
    app.include_router(text_mutation_router)
    app.include_router(router)
    app.state.registry = registry
    app.state.gateway_id = gateway_id
    relay = Relay(gateway_id)
    app.state.federation_rpc_service = relay
    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as upstream:
        app.state.http_client = app.state.streaming_http_client = upstream
        catalog = GatewaySessionCatalogSearchService(registry=registry, http_client=upstream, cache_dir=tmp_path / "catalog-index")
        app.state.session_catalog_search_service = catalog
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway.test",
                                    headers={"X-Local-Token": get_gateway_local_token()}) as client:
            try:
                yield Proxy(client, registry, gateway_id, forwarded, relay, credentials, catalog)
            finally:
                for task in tuple(catalog._in_flight.values()):
                    task.cancel()
                await asyncio.gather(*catalog._in_flight.values(), return_exceptions=True)
                registry.close()


@pytest.fixture
def recovering_proxy(target_proxy: Proxy, monkeypatch: pytest.MonkeyPatch):
    registry = target_proxy.registry
    owner = Mock()
    monkeypatch.setattr(registry, "connection_owner", owner)
    observers = set(registry._directory_observers)

    def publish(status):
        registry.publish_connection_state("rgw_0", GatewayConnectionStateDTO(
            generation=registry.connection_generation("rgw_0"), attempt=1, status=status,
            failure_scope=None if status == "connected" else "gateway", actions=["reconnect"],
            connection_error="远端不可达" if status == "offline" else None,
        ))

    publish("connecting")
    yield publish
    owner.reconnect.assert_not_called()
    assert registry._directory_observers == observers
    registry.assert_connection_requests_drained("rgw_0")


async def test_restore_workspace_reads_wait_before_routing_without_blocking_other_targets(
    target_proxy: Proxy, recovering_proxy,
) -> None:
    client, registry = target_proxy.client, target_proxy.registry
    headers = {TARGET_GATEWAY_ID_HEADER: REMOTE_GATEWAY_IDS[0], "X-Backyard-Workspace-Id": WORKSPACE_ID}
    explicit = {**headers, "X-Backyard-Gateway-Connection-Id": "rgw_0"}
    # 恢复标签时只有稳定归属。目录可携带显式选路，两者都没有后端专用的读取期限头。
    reads = [
        asyncio.create_task(client.get("/api/v1/sessions/ses_restore", headers={**headers, "X-Request-ID": "restore_session"})),
        asyncio.create_task(client.get("/api/v1/session-catalog/children", headers={**explicit, "X-Request-ID": "restore_tree"})),
    ]
    try:
        async with asyncio.timeout(2):
            while len(registry._directory_observers) < 2 and not any(task.done() for task in reads):
                await asyncio.sleep(0)
            assert not any(task.done() for task in reads)
            assert registry.route_reference_counts((REMOTE_GATEWAY_IDS[0], WORKSPACE_ID)) == (0, 0)
            registry.assert_connection_requests_drained("rgw_0")
            write = await client.post("/api/v1/sessions", headers=explicit, json={})
            assert write.status_code == 503
            other = await client.get("/api/v1/workspace", headers={**headers, TARGET_GATEWAY_ID_HEADER: REMOTE_GATEWAY_IDS[1]})
            assert other.status_code == 200
            assert [req.url.host for req in target_proxy.requests] == ["remote-1.test"]
            recovering_proxy("connected")
            responses = await asyncio.gather(*reads)
    finally:
        for task in reads:
            task.cancel()
        await asyncio.gather(*reads, return_exceptions=True)
    assert [r.status_code for r in responses] == [200, 200]
    assert sorted((req.headers["X-Request-ID"], req.url.host) for req in target_proxy.requests[1:]) == [
        ("restore_session", "remote-0.test"), ("restore_tree", "remote-0.test"),
    ]


async def test_recovering_workspace_read_obeys_deadline_cancel_and_offline(
    target_proxy: Proxy, recovering_proxy,
) -> None:
    client = target_proxy.client
    headers = {TARGET_GATEWAY_ID_HEADER: REMOTE_GATEWAY_IDS[0], "X-Backyard-Workspace-Id": WORKSPACE_ID}
    path = "/api/v1/workspace"
    expired = await client.get(path, headers={**headers, GATEWAY_READ_DEADLINE_HEADER: "1"})
    assert expired.status_code == 504
    pending = asyncio.create_task(client.head("/api/v1/workspace/files/raw", headers=headers))
    async with asyncio.timeout(2):
        while not target_proxy.registry._directory_observers and not pending.done():
            await asyncio.sleep(0)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        recovering_proxy("offline")
        failed = await client.get(path, headers=headers)
    assert failed.status_code == 503 and "远端不可达" in failed.text
    assert target_proxy.requests == []


@pytest.mark.parametrize("index", [None, 0, 1])
async def test_canonical_workspace_route_uses_target_gateway_without_merging_equal_uuid(target_proxy: Proxy, index: int | None) -> None:
    state = target_proxy
    owner = state.gateway_id if index is None else REMOTE_GATEWAY_IDS[index]
    response = await state.client.get(f"/api/v1/workspaces/{WORKSPACE_ID}/workspace", headers={
        TARGET_GATEWAY_ID_HEADER: owner, "X-Backyard-Gateway-Id": "gateway_" + "f" * 32,
        "X-Request-ID": "req_target_owner",
    })
    assert response.status_code == 200, response.text
    outgoing, = state.requests
    assert outgoing.url.host == ("local.test" if index is None else f"remote-{index}.test")
    assert outgoing.headers["X-Backyard-Gateway-Id"] == state.gateway_id
    assert outgoing.headers["X-Request-ID"] == response.headers["X-Request-ID"] == response.json()["request_id"] == "req_target_owner"
    assert outgoing.url.path == f"/api/v1/workspaces/{WORKSPACE_ID}/workspace"
    assert outgoing.headers["X-Backyard-Workspace-Id"] == WORKSPACE_ID
    assert outgoing.headers.get(TARGET_GATEWAY_ID_HEADER) == (None if index is None else owner)
    if index is None:
        assert outgoing.headers["X-Local-Token"] == LOCAL_TOKEN
        assert "X-Backyard-Federation-Token" not in outgoing.headers
    else:
        assert outgoing.headers["X-Backyard-Federation-Token"] == state.credentials.get(f"rgw_{index}").token
        assert "X-Local-Token" not in outgoing.headers
    assert state.registry.active_workspace == (state.gateway_id, WORKSPACE_ID)
    assert all(state.registry.route_reference_counts(target.key) == (0, 0) for target in state.registry.targets())


@pytest.mark.parametrize("path,scope", [("children", {"parent_node_id": "folder"}), ("breadcrumb/folder", {}), ("export", {"node_id": "folder"})])
async def test_catalog_mirror_keeps_owner_request_and_105_minimum_on_authoritative_fallback(target_proxy: Proxy, path, scope):
    state = target_proxy
    owner = GatewaySearchWorkspaceOwnerDTO(gateway_id=state.gateway_id, workspace_id=WORKSPACE_ID)
    snapshot = _CatalogSnapshot(owner, 103, compute_catalog_view_revision(103, "config"), datetime.now(UTC), {
        "folder": SessionCatalogNodeDTO(node_id="folder", kind="folder", name="镜像目录", node_revision=1, folder_id="folder"),
    })
    state.catalog._snapshots[owner] = snapshot
    state.catalog._confirmed_at[owner] = datetime.now(UTC)
    headers = {TARGET_GATEWAY_ID_HEADER: state.gateway_id, "X-Backyard-Workspace-Id": WORKSPACE_ID, "X-Request-ID": "req_catalog_scope"}
    response = await state.client.get(f"/api/v1/session-catalog/{path}", params=scope, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["catalog_revision"] == 103
    assert response.json()["data"]["sync"]["source"] == "gateway_mirror"
    assert response.headers["X-Request-ID"] == response.json()["request_id"] == "req_catalog_scope"
    assert state.requests == []
    response = await state.client.get(f"/api/v1/session-catalog/{path}", params={**scope, "minimum_catalog_revision": 105}, headers=headers)
    assert response.status_code == 200, response.text
    foreground, = [request for request in state.requests if not request.url.path.endswith("/version")]
    assert foreground.url.host == "local.test" and foreground.url.params["minimum_catalog_revision"] == "105"
    assert foreground.headers["X-Backyard-Workspace-Id"] == WORKSPACE_ID
    assert foreground.headers["X-Backyard-Gateway-Id"] == state.gateway_id
    assert foreground.headers["X-Request-ID"] == "req_catalog_scope"
    assert state.catalog._snapshots[owner] is snapshot
    assert state.registry.route_reference_counts((state.gateway_id, WORKSPACE_ID)) == (0, 0)


@pytest.mark.parametrize("path,scope", [("children", {"parent_node_id": "folder"}), ("breadcrumb/folder", {}), ("export", {"node_id": "folder"})])
@pytest.mark.parametrize("target_gateway", [None, REMOTE_GATEWAY_IDS[0]])
async def test_same_catalog_number_with_changed_projection_uses_authoritative_range(target_proxy: Proxy, path, scope, target_gateway):
    state = target_proxy
    owner = GatewaySearchWorkspaceOwnerDTO(gateway_id=target_gateway or state.gateway_id, workspace_id=WORKSPACE_ID)
    state.catalog._snapshots[owner] = _CatalogSnapshot(owner, 105, "old-config", datetime.now(UTC), {
        "folder": SessionCatalogNodeDTO(node_id="folder", kind="folder", name="旧投影", node_revision=1, folder_id="folder"),
    })
    state.catalog._confirmed_at[owner] = datetime.now(UTC)
    headers = {TARGET_GATEWAY_ID_HEADER: owner.gateway_id, "X-Backyard-Workspace-Id": WORKSPACE_ID,
        "X-Backyard-Catalog-Revision": "new-config", "X-Request-ID": "req_config_projection"}
    response = await state.client.get(f"/api/v1/session-catalog/{path}", params={**scope, "minimum_catalog_revision": 105}, headers=headers)
    assert response.status_code == 200, response.text
    foreground, = [request for request in state.requests if not request.url.path.endswith("/version")]
    assert foreground.url.params["minimum_catalog_revision"] == "105"
    assert foreground.headers["X-Backyard-Catalog-Revision"] == "new-config"
    assert foreground.url.host == ("remote-0.test" if target_gateway else "local.test")
    assert foreground.headers["X-Request-ID"] == response.json()["request_id"] == "req_config_projection"
    assert state.registry.route_reference_counts((owner.gateway_id, WORKSPACE_ID)) == (0, 0)


@pytest.mark.parametrize("index", [None, 0, 1])
async def test_raw_head_preserves_method_owner_and_original_headers(target_proxy: Proxy, index: int | None) -> None:
    state = target_proxy
    owner = state.gateway_id if index is None else REMOTE_GATEWAY_IDS[index]
    uri = resource_display_uri(scope="workspace", scope_id=WORKSPACE_ID, kind="attachments",
                               tail_segments=("att_019b781159d47374805bc4427d081a14", "original", "content"))
    response = await state.client.head("/api/v1/workspace/files/raw", params={"path": uri}, headers={
        TARGET_GATEWAY_ID_HEADER: owner, "X-Backyard-Workspace-Id": WORKSPACE_ID, "X-Request-ID": "req_raw_head",
    })
    assert response.status_code == 200
    assert response.content == b""
    assert response.headers["Content-Type"] == "image/jpeg"
    assert response.headers["Content-Length"] == "137"
    assert response.headers["Content-Disposition"] == "inline; filename*=utf-8''%E5%8E%9F%E4%BB%B6.jpg"
    assert response.headers["Cache-Control"] == "no-store"
    outgoing, = state.requests
    assert outgoing.method == "HEAD" and outgoing.content == b""
    assert outgoing.url.path == "/api/v1/workspace/files/raw" and outgoing.url.params["path"] == uri
    assert outgoing.url.host == ("local.test" if index is None else f"remote-{index}.test")
    assert outgoing.headers["X-Backyard-Workspace-Id"] == WORKSPACE_ID
    assert outgoing.headers["X-Backyard-Gateway-Id"] == state.gateway_id
    assert outgoing.headers.get(TARGET_GATEWAY_ID_HEADER) == (None if index is None else owner)
    assert outgoing.headers["X-Request-ID"] == response.headers["X-Request-ID"] == "req_raw_head"
    assert state.registry.active_workspace == (state.gateway_id, WORKSPACE_ID)
    assert all(state.registry.route_reference_counts(target.key) == (0, 0) for target in state.registry.targets())


@pytest.mark.parametrize("index", [None, 0, 1])
async def test_text_mutation_keeps_canonical_owner_and_command(
    target_proxy: Proxy, index: int | None,
) -> None:
    state = target_proxy
    owner = state.gateway_id if index is None else REMOTE_GATEWAY_IDS[index]
    command = {
        "target": resource_display_uri(scope="workspace", scope_id=WORKSPACE_ID, kind="files",
                                       tail_segments=("root", "result.txt"), gateway_authority=owner),
        "content": "保留目标机器上的修改正文\n",
    }
    before = state.registry._capture_registry_state()
    response = await state.client.post(f"/api/v1/workspaces/{WORKSPACE_ID}/resources/text-mutations", json={"create": command},
        headers={TARGET_GATEWAY_ID_HEADER: owner, "X-Request-ID": "req_text_owner"})
    assert response.status_code == 200, response.text
    outgoing, = state.requests
    assert outgoing.method == "POST"
    assert outgoing.url.host == ("local.test" if index is None else f"remote-{index}.test")
    assert outgoing.url.path == f"/api/v1/workspaces/{WORKSPACE_ID}/resources/text-mutations"
    assert json.loads(outgoing.content)["create"] == command
    assert outgoing.headers["X-Backyard-Workspace-Id"] == WORKSPACE_ID
    assert outgoing.headers["X-Backyard-Gateway-Id"] == state.gateway_id
    assert outgoing.headers.get(TARGET_GATEWAY_ID_HEADER) == (None if index is None else owner)
    assert outgoing.headers["X-Request-ID"] == response.headers["X-Request-ID"] == response.json()["request_id"] == "req_text_owner"
    assert "X-Backyard-Backend-Workspace-Id" not in outgoing.headers
    if index is None:
        assert outgoing.headers["X-Local-Token"] == LOCAL_TOKEN
        assert "X-Backyard-Federation-Token" not in outgoing.headers
    else:
        assert outgoing.headers["X-Backyard-Federation-Token"] == state.credentials.get(f"rgw_{index}").token
        assert "X-Local-Token" not in outgoing.headers
    assert state.registry._capture_registry_state() == before
    assert all(state.registry.route_reference_counts(target.key) == (0, 0) for target in state.registry.targets())


async def test_text_mutation_rejects_path_header_conflict_before_write_admission(target_proxy: Proxy) -> None:
    state = target_proxy
    before = state.registry._capture_registry_state()
    response = await state.client.post(f"/api/v1/workspaces/{WORKSPACE_ID}/resources/text-mutations", json={"create": {
        "target": resource_display_uri(scope="workspace", scope_id=WORKSPACE_ID, kind="files", tail_segments=("root", "result.txt")),
        "content": "不能写入",
    }}, headers={"X-Backyard-Workspace-Id": "00000000-0000-4000-8000-000000000002", "X-Request-ID": "req_text_conflict"})
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "路径与请求头的工作区 UUID 不一致"
    assert response.headers["X-Request-ID"] == response.json()["request_id"] == "req_text_conflict"
    assert state.requests == state.relay.calls == []
    assert state.registry._capture_registry_state() == before
    assert all(state.registry.route_reference_counts(target.key) == (0, 0) for target in state.registry.targets())


@pytest.mark.parametrize("native_registered", [False, True])
async def test_uuid_without_target_gateway_uses_native_owner_instead_of_remote_active(
    target_proxy: Proxy, native_registered: bool,
) -> None:
    registry = target_proxy.registry
    remote_key = REMOTE_GATEWAY_IDS[0], WORKSPACE_ID
    registry.activate(remote_key)
    if not native_registered:
        registry.remove((target_proxy.gateway_id, WORKSPACE_ID))
    before = registry._capture_registry_state()
    response = await target_proxy.client.get(f"/api/v1/workspaces/{WORKSPACE_ID}/workspace",
        headers={"X-Request-ID": "req_native_owner", "X-Backyard-Gateway-Id": REMOTE_GATEWAY_IDS[1]})
    assert response.status_code == (200 if native_registered else 404), response.text
    assert response.json()["request_id"] == response.headers["X-Request-ID"] == "req_native_owner"
    if native_registered:
        outgoing, = target_proxy.requests
        assert outgoing.url.host == "local.test"
        assert outgoing.url.path == f"/api/v1/workspaces/{WORKSPACE_ID}/workspace"
        assert outgoing.headers["X-Backyard-Gateway-Id"] == target_proxy.gateway_id
        assert outgoing.headers["X-Request-ID"] == "req_native_owner"
        assert outgoing.headers["X-Backyard-Workspace-Id"] == WORKSPACE_ID
        assert outgoing.headers["X-Local-Token"] == LOCAL_TOKEN
        assert TARGET_GATEWAY_ID_HEADER not in outgoing.headers
        assert "X-Backyard-Federation-Token" not in outgoing.headers
    else:
        assert target_proxy.requests == []
    assert target_proxy.relay.calls == []
    assert registry._capture_registry_state() == before
    assert registry.active_workspace == remote_key
    assert all(registry.route_reference_counts(target.key) == (0, 0) for target in registry.targets())


@pytest.mark.parametrize("owner,status", [("", 400), ("http://remote.test", 400), ("gateway_" + "e" * 32, 404)])
async def test_invalid_or_unregistered_target_gateway_never_uses_active_workspace(target_proxy: Proxy, owner: str, status: int) -> None:
    before = target_proxy.registry._capture_registry_state()
    response = await target_proxy.client.get(f"/api/v1/workspaces/{WORKSPACE_ID}/workspace", headers={
        TARGET_GATEWAY_ID_HEADER: owner, "X-Request-ID": "req_invalid_target",
    })
    assert response.status_code == status, response.text
    assert response.json()["request_id"] == response.headers["X-Request-ID"] == "req_invalid_target"
    assert target_proxy.requests == target_proxy.relay.calls == []
    assert target_proxy.registry._capture_registry_state() == before
    assert target_proxy.registry.active_workspace == (target_proxy.gateway_id, WORKSPACE_ID)
    assert all(target_proxy.registry.route_reference_counts(target.key) == (0, 0) for target in target_proxy.registry.targets())


async def test_selected_workspace_and_gateway_conflict_is_rejected_before_proxy_admission(target_proxy: Proxy) -> None:
    before = target_proxy.registry._capture_registry_state()
    response = await target_proxy.client.get("/api/v1/workspace", headers={
        TARGET_GATEWAY_ID_HEADER: REMOTE_GATEWAY_IDS[0], "X-Request-ID": "req_active_conflict",
    })
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "目标 Gateway 与选定工作区归属冲突"
    assert response.json()["request_id"] == response.headers["X-Request-ID"] == "req_active_conflict"
    assert target_proxy.requests == target_proxy.relay.calls == []
    assert target_proxy.registry._capture_registry_state() == before
    assert target_proxy.registry.active_workspace == (target_proxy.gateway_id, WORKSPACE_ID)
    assert all(target_proxy.registry.route_reference_counts(target.key) == (0, 0) for target in target_proxy.registry.targets())


@pytest.mark.parametrize("index", [0, 1])
async def test_workspace_navigation_disambiguates_equal_uuid_before_rpc(target_proxy: Proxy, index: int) -> None:
    uri = f"backyard://workspace/{WORKSPACE_ID}/resources/files/root/main.py"
    response = await target_proxy.client.post(f"/api/v1/workspaces/{WORKSPACE_ID}/resources/navigation",
        headers={TARGET_GATEWAY_ID_HEADER: REMOTE_GATEWAY_IDS[index]}, json={"uri": uri, "operation": "read"})
    assert response.status_code == 200, response.text
    call, = target_proxy.relay.calls
    target = call["target"]
    assert isinstance(target, ResourceNavigationGrantTarget)
    assert target.gateway_id == REMOTE_GATEWAY_IDS[index]
    assert json.loads(response.content)["data"]["content"] == "REMOTE"
    assert target_proxy.requests == []


@pytest.mark.parametrize("explicit_uri", [False, True])
async def test_navigation_uri_cannot_be_retargeted_by_gateway_header(target_proxy: Proxy, explicit_uri: bool) -> None:
    uri = f"backyard://workspace/{WORKSPACE_ID}/resources/files/root/main.py"
    if explicit_uri:
        uri = uri.replace("backyard://", f"backyard://{target_proxy.gateway_id}/")
    response = await target_proxy.client.post("/api/v1/resources/navigation",
        headers={TARGET_GATEWAY_ID_HEADER: REMOTE_GATEWAY_IDS[0]}, json={"uri": uri, "operation": "read"})
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "目标 Gateway 与导航 URI 归属不一致"
    assert target_proxy.requests == target_proxy.relay.calls == []


@pytest.mark.parametrize("operation", ["read", "search"])
@pytest.mark.parametrize("remote", [False, True])
async def test_context_target_gateway_keeps_uri_owner_and_request_identity(
    target_proxy: Proxy, operation: str, remote: bool,
) -> None:
    owner = REMOTE_GATEWAY_IDS[0] if remote else target_proxy.gateway_id
    uri = workspace_session_inventory_uri(WORKSPACE_ID, gateway_authority=owner)
    payload = {"resource_identity": str(workspace_session_inventory_identity(WORKSPACE_ID)),
               "uri": uri, "scope": "workspace"}
    if operation == "search":
        payload["query"] = "目标内容"
    response = await target_proxy.client.post(f"/api/v1/context/{operation}", json=payload,
        headers={TARGET_GATEWAY_ID_HEADER: owner, "X-Request-ID": "req_context_target"})
    assert response.status_code == 200, response.text
    assert response.json()["request_id"] == response.headers["X-Request-ID"] == "req_context_target"
    if remote:
        call, = target_proxy.relay.calls
        target = call["target"]
        assert isinstance(target, ContextGrantTarget)
        assert target.gateway_id == owner and target.uri == uri
        assert call["operation"] == "read"
        assert target_proxy.requests == []
    else:
        outgoing, = target_proxy.requests
        assert outgoing.url.host == "local.test"
        assert outgoing.headers["X-Backyard-Gateway-Id"] == owner
        assert TARGET_GATEWAY_ID_HEADER not in outgoing.headers
        assert json.loads(outgoing.content)["uri"] == workspace_session_inventory_uri(WORKSPACE_ID)
        assert target_proxy.relay.calls == []
    assert all(target_proxy.registry.route_reference_counts(target.key) == (0, 0)
               for target in target_proxy.registry.targets())


@pytest.mark.parametrize("operation", ["read", "search"])
@pytest.mark.parametrize("uri_owner", [None, *REMOTE_GATEWAY_IDS])
async def test_context_uri_cannot_be_retargeted_by_gateway_header(
    target_proxy: Proxy, operation: str, uri_owner: str | None,
) -> None:
    payload = {"resource_identity": str(workspace_session_inventory_identity(WORKSPACE_ID)),
               "uri": workspace_session_inventory_uri(WORKSPACE_ID, gateway_authority=uri_owner),
               "scope": "workspace"}
    if operation == "search":
        payload["query"] = "目标内容"
    wrong_owner = REMOTE_GATEWAY_IDS[0] if uri_owner is None else target_proxy.gateway_id
    response = await target_proxy.client.post(f"/api/v1/context/{operation}", json=payload,
        headers={TARGET_GATEWAY_ID_HEADER: wrong_owner})
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "目标 Gateway 与上下文 URI 归属不一致"
    assert target_proxy.requests == target_proxy.relay.calls == []
    assert all(target_proxy.registry.route_reference_counts(target.key) == (0, 0)
               for target in target_proxy.registry.targets())


async def test_only_ingress_can_attest_rejection_before_forwarding(target_proxy: Proxy) -> None:
    path = f"/api/v1/workspaces/{WORKSPACE_ID}/workspace"
    proof = "X-Backyard-Local-Auth-Rejected"
    headers = {TARGET_GATEWAY_ID_HEADER: REMOTE_GATEWAY_IDS[0]}
    response = await target_proxy.client.get(path, headers={
        **headers, "X-Local-Token": "stale", "X-Request-ID": "req_stale",
    })
    assert response.status_code == 401 and not target_proxy.requests
    assert response.headers[proof] == response.headers["X-Request-ID"] == "req_stale"
    response = await target_proxy.client.get(path, headers={**headers, "X-Request-ID": "req_forged"})
    assert response.status_code == 401 and len(target_proxy.requests) == 1
    assert proof not in response.headers


async def test_recovery_waits_before_read_post_and_preserves_body(target_proxy: Proxy, recovering_proxy) -> None:
    thread = "/api/v1/sessions/ses_restore/threads/thr_restore"
    paths = [
        "/api/v1/sessions/ses_restore/history", thread + "/history", thread + "/history/search",
        thread + "/items/inspect", thread + "/status-notices/state", "/api/v1/session-catalog/refresh",
        "/api/v1/workspace/files/references", "/api/v1/config/sources/inline/model-options",
        f"/api/v1/workspaces/{WORKSPACE_ID}/workspace/files/references",
    ]
    client, registry = target_proxy.client, target_proxy.registry
    headers = {TARGET_GATEWAY_ID_HEADER: REMOTE_GATEWAY_IDS[0], "X-Backyard-Workspace-Id": WORKSPACE_ID}
    body = b'{"cursor":"frozen"}'
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        reads = [group.create_task(client.post(path, headers={**headers, "X-Request-ID": f"read_{i}"}, content=body))
                 for i, path in enumerate(paths)]
        while len(registry._directory_observers) < len(reads):
            assert not any(task.done() for task in reads)
            await asyncio.sleep(0)
        for path in ["/api/v1/sessions", thread + "/messages", "/api/v1/derived-executions"]:
            response = await client.post(path, headers={**headers, GATEWAY_READ_DEADLINE_HEADER: "9999999999",
                                                       "X-Backyard-Operation": "read"}, content=body)
            assert response.status_code == 503
        assert not target_proxy.requests
        registry.assert_connection_requests_drained("rgw_0")
        reads[-1].cancel()
        await asyncio.sleep(0)
        recovering_proxy("connected")
    assert reads[-1].cancelled()
    assert [task.result().status_code for task in reads[:-1]] == [200] * (len(paths) - 1)
    assert sorted((req.headers["X-Request-ID"], req.content) for req in target_proxy.requests) == [
        (f"read_{i}", body) for i in range(len(paths) - 1)
    ]


async def test_recovery_management_and_observations_share_unavailability(target_proxy: Proxy, recovering_proxy) -> None:
    from app.gateway.control import router as control
    from app.gateway.routes import (
        channels,
        diagnostic_logs,
        health_config,
        provider_usage,
        secrets,
        workspaces_lifecycle,
        workspaces_managed,
    )
    from app.gateway.server import service_plugins

    app = target_proxy.client._transport.app
    for module in (health_config, provider_usage, channels, diagnostic_logs, secrets, service_plugins,
                   control, workspaces_lifecycle, workspaces_managed):
        app.include_router(module.router)
    app.state.channel_service = Mock(spec=channels.ChannelService)
    app.state.service_plugins = Mock()
    app.state.secret_vault = Mock()
    gateway = REMOTE_GATEWAY_IDS[0]
    target = {"gateway_id": gateway, "gateway_connection_id": "rgw_0"}
    headers = {TARGET_GATEWAY_ID_HEADER: gateway}
    cases = [("GET", "/api/gateway/" + path, headers, None) for path in (
        "diagnostics?gateway_connection_id=rgw_0", "local-directories?gateway_connection_id=rgw_0",
        "managed-workspaces?gateway_connection_id=rgw_0", "diagnostics/logs", "diagnostics/logs/stream?log_id=log",
        "config/sources", "config/events/stream", "provider-usage/events", "config/user-data/status?gateway_connection_id=rgw_0",
        "provider-usage?start_day=2026-12-01&end_day=2026-12-31", "secrets",
    )]
    cases.append(("POST", "/api/gateway/diagnostics/query", headers, {"query": "probe", "scope": {"source": "gateway"}}))
    cases.append(("POST", "/api/gateway/diagnostics/logs/history", headers, {
        "log_id": "log", "cursor": "cursor", "direction": "before",
    }))
    cases.extend(("POST", "/api/gateway/channels/" + path, {}, {"target": target}) for path in ("snapshot", "events"))
    cases.extend(("POST", "/api/gateway/service-plugins/" + path, {}, target) for path in (
        "inventory", "status", "inventory/events", "status/events", "configuration-schemas/events",
    ))
    cases.append(("POST", "/api/v1/sessions/ses_restore/threads/thr_restore/status-notices/events",
                  {**headers, "X-Backyard-Workspace-Id": WORKSPACE_ID}, {}))
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        reads = [group.create_task(target_proxy.client.request(method, path, headers=h, json=body))
                 for method, path, h, body in cases]
        while len(target_proxy.registry._directory_observers) < len(reads):
            for task, (_, path, _, _) in zip(reads, cases, strict=True):
                assert not task.done(), (path, task.result().text)
            await asyncio.sleep(0)
        target_proxy.registry.assert_connection_requests_drained("rgw_0")
        recovering_proxy("offline")
    assert [(task.result().request.url.path, task.result().status_code) for task in reads
            if task.result().status_code != 503] == []
    assert not target_proxy.requests


async def test_rpc_recovery_does_not_hold_http_or_queue_writes(target_proxy: Proxy, recovering_proxy) -> None:
    registry = target_proxy.registry
    gateway = REMOTE_GATEWAY_IDS[0]
    registry.publish_connection_state("rgw_0", GatewayConnectionStateDTO(
        generation=registry.connection_generation("rgw_0"), attempt=2, status="reconnecting",
        failure_scope="rpc", actions=["reconnect"],
    ))
    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        pending = group.create_task(registry.admit_rpc(gateway, None, time.time() + 2, True))
        while not registry._directory_observers:
            await asyncio.sleep(0)
        response = await target_proxy.client.get("/api/v1/workspace", headers={
            TARGET_GATEWAY_ID_HEADER: gateway, "X-Backyard-Workspace-Id": WORKSPACE_ID,
        })
        assert response.status_code == 200 and not pending.done()
        with pytest.raises(FederationError) as write:
            await registry.admit_rpc(gateway, "rgw_0", time.time() + 1, False)
        assert write.value.code == FEDERATION_CHANNEL_CLOSED
        with pytest.raises(FederationError) as expired:
            await registry.admit_rpc(gateway, "rgw_0", time.time() - 1, True)
        assert expired.value.code == FEDERATION_DEADLINE_EXCEEDED
        recovering_proxy("connected")
    assert pending.result() is None and len(target_proxy.requests) == 1


async def test_management_rechecks_implicit_route_after_second_connection(target_proxy: Proxy, recovering_proxy) -> None:
    from app.gateway.routes import secrets

    app = target_proxy.client._transport.app
    app.include_router(secrets.router)
    app.state.secret_vault = Mock()
    registry = target_proxy.registry
    gateway = REMOTE_GATEWAY_IDS[0]
    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        read = group.create_task(target_proxy.client.get("/api/gateway/secrets", headers={TARGET_GATEWAY_ID_HEADER: gateway}))
        while not registry._directory_observers:
            assert not read.done()
            await asyncio.sleep(0)
        registry.apply_remote_projection_snapshot(
            connection=RemoteGatewayConnection(
                connection_id="rgw_new", name="新路径", host="other.test", port=22, username="unit",
                private_key_path=None, ssh_config_host=None, remote_gateway_port=8014, remote_gateway_id=gateway,
                protocol_version=FEDERATION_PROTOCOL_VERSION, source_owner="manual", remote_config_event_cursor=1,
            ),
            projections=(),
            runtime=WorkspaceRuntime(service_urls={"workspace_api": "http://other.test"}),
        )
        recovering_proxy("connected")
    assert read.result().status_code == 409
    assert not target_proxy.requests


async def test_management_deadline_includes_response_body(target_proxy: Proxy, recovering_proxy) -> None:
    from app.gateway.routes import secrets

    app = target_proxy.client._transport.app
    app.include_router(secrets.router)
    app.state.secret_vault = Mock()
    recovering_proxy("connected")
    closed = asyncio.Event()

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"{"
            await asyncio.Event().wait()

        async def aclose(self):
            closed.set()

    def receive(request: httpx.Request) -> httpx.Response:
        target_proxy.requests.append(request)
        return httpx.Response(200, stream=Body())

    deadline = time.time() + 0.25
    async with asyncio.timeout(3), httpx.AsyncClient(transport=httpx.MockTransport(receive)) as upstream:
        app.state.http_client = upstream
        response = await target_proxy.client.get("/api/gateway/secrets", headers={
            TARGET_GATEWAY_ID_HEADER: REMOTE_GATEWAY_IDS[0], GATEWAY_READ_DEADLINE_HEADER: str(deadline),
        })
        assert response.status_code == 504
        assert closed.is_set()
    forwarded, = target_proxy.requests
    assert float(forwarded.headers[GATEWAY_READ_DEADLINE_HEADER]) == pytest.approx(deadline, rel=0, abs=0.001)

async def test_config_read_revoked_while_waiting_never_dispatches(target_proxy: Proxy, recovering_proxy) -> None:
    from app.gateway.routes import health_config

    target_proxy.client._transport.app.include_router(health_config.router)
    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        read = group.create_task(target_proxy.client.get(
            "/api/gateway/config/sources", headers={TARGET_GATEWAY_ID_HEADER: REMOTE_GATEWAY_IDS[0]},
        ))
        while not target_proxy.registry._directory_observers:
            assert not read.done()
            await asyncio.sleep(0)
        target_proxy.credentials.remove("rgw_0")
        recovering_proxy("connected")
    assert read.result().status_code == 404 and "缺少联邦凭据" in read.result().text
    assert not target_proxy.requests
