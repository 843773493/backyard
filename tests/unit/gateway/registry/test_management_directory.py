"""管理目录从原 registry 投影零成员连接及真实来源，不暴露凭据。"""

import asyncio
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI

from app.core.trace_middleware import TraceMiddleware
from app.gateway.auth import verify_gateway_token
from app.gateway.federation import FEDERATION_PROTOCOL_VERSION, RemoteGatewayConnection
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.routes import remote_connections, workspaces
from app.protocol.federation import FEDERATION_AUTHORIZATION_REVOKED, FederationError
from app.schemas.gateway.management_targets import GatewayConnectionStateDTO


@pytest.fixture
def management_registry(tmp_path: Path) -> Iterator[GatewayWorkspaceRegistry]:
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "registry.json", gateway_id="gateway_" + "1" * 32)
    for index, owner in enumerate(("manual", "config"), 2):
        registry.upsert_remote_gateway(RemoteGatewayConnection(
            connection_id=f"rgw_{owner}", name=f"{owner} 连接", host="example.test", port=22,
            username="developer", private_key_path="/private/key", ssh_config_host=None,
            remote_gateway_port=9000 + index, remote_gateway_id="gateway_" + str(index) * 32,
            protocol_version=FEDERATION_PROTOCOL_VERSION, source_owner=owner,
            connection_error="stage=restore, error=RuntimeError" if owner == "config" else None,
        ))
    try:
        yield registry
    finally:
        registry.close()


@pytest.fixture
def management_app(management_registry: GatewayWorkspaceRegistry) -> FastAPI:
    application = FastAPI()
    application.add_middleware(TraceMiddleware)
    application.include_router(workspaces.router)
    application.include_router(remote_connections.router)
    application.dependency_overrides[verify_gateway_token] = lambda: "test-token"
    application.dependency_overrides[workspaces.get_registry] = lambda: management_registry
    return application


@pytest.mark.asyncio
async def test_management_directory_serializes_zero_workspace_connections(
    management_app: FastAPI, management_registry: GatewayWorkspaceRegistry,
) -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=management_app), base_url="http://gateway") as client:
        response = await client.get("/api/gateway/management/gateways")
    assert response.status_code == 200
    payload = response.json()
    assert payload["request_id"] == response.headers["X-Request-ID"]
    directory = payload["data"]
    assert directory["local_gateway_id"] == management_registry.gateway_id
    local, manual, config = directory["items"]
    assert local["source_owner"] is None and local["remote_gateway_port"] is None
    assert manual["source_owner"] == "manual" and manual["remote_gateway_port"] == 9002
    assert config["source_owner"] == "config" and config["remote_gateway_port"] == 9003
    assert manual["gateway_connection_id"] == "rgw_manual"
    assert local["registration_id"] is None
    assert manual["registration_id"] == management_registry.connection_registration_id("rgw_manual")
    assert config["registration_id"] == management_registry.connection_registration_id("rgw_config")
    assert config["registration_id"] != manual["registration_id"]
    assert config["connection_error"] == "stage=restore, error=RuntimeError"
    assert management_registry.targets() == ()
    # 管理页编辑原连接需要路径；只暴露引用，不返回私钥正文或联邦凭据。
    assert manual["private_key_path"] == config["private_key_path"] == "/private/key"
    assert "token" not in response.text
    assert "BEGIN OPENSSH PRIVATE KEY" not in response.text


@pytest.mark.asyncio
async def test_reverse_access_authenticates_local_decision_and_cancels_owned_wait(
    management_app: FastAPI, management_registry: GatewayWorkspaceRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    management_app.dependency_overrides.pop(verify_gateway_token)
    monkeypatch.setattr("app.gateway.auth.get_gateway_local_token", lambda: "test-token")
    registry = management_registry
    connection_id = "rgw_config"
    peer = registry.remote_gateway_connection(connection_id).remote_gateway_id
    started = asyncio.Event()

    async def wait_for_peer() -> None:
        async with registry.authorize_reverse_access(connection_id, peer, "key-1", True):
            started.set()
            await asyncio.Future()

    async def assert_denied(fingerprint: str, reason: str) -> None:
        with pytest.raises(FederationError) as denied:
            async with registry.authorize_reverse_access(connection_id, peer, fingerprint, False):
                pytest.fail("未授权的反向请求进入业务执行")
        assert denied.value.detail["reason"] == reason

    await assert_denied("key-1", "reverse_access_confirmation_required")
    pending = registry.remote_gateway_connection(connection_id).reverse_access
    assert pending is not None and pending.status == "pending"
    await assert_denied("key-1", "reverse_access_confirmation_required")
    assert registry.remote_gateway_connection(connection_id).reverse_access == pending

    path = f"/api/gateway/remote-gateways/{connection_id}/reverse-access"
    auth = {"X-Local-Token": "test-token"}
    decision = {"expected_revision": pending.revision, "allowed": True}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=management_app), base_url="http://gateway") as client:
        assert (await client.put(path, json=decision, headers={"X-Backyard-Federation-Token": "test-token"})).status_code == 401
        response = await client.put(path, headers=auth, json=decision)
        assert response.status_code == 200, response.text
        assert (await client.put(path, json=decision, headers=auth)).status_code == 409
        allowed = registry.remote_gateway_connection(connection_id).reverse_access
        assert allowed is not None and allowed.status == "allowed"
        assert "key-1" not in response.text
        task = asyncio.create_task(wait_for_peer())
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            response = await client.put(path, json={"expected_revision": allowed.revision, "allowed": False}, headers=auth)
            assert response.status_code == 200, response.text
            with pytest.raises(FederationError) as revoked:
                await asyncio.wait_for(task, timeout=1)
            assert revoked.value.code == FEDERATION_AUTHORIZATION_REVOKED
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    await assert_denied("key-1", "reverse_access_blocked")
    await assert_denied("key-2", "reverse_access_confirmation_required")


async def test_retry_countdown_only_advances_directory_on_state_transition(
    management_registry: GatewayWorkspaceRegistry, management_app: FastAPI, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = management_registry
    key = "rgw_manual"
    now = 100
    monkeypatch.setattr("app.gateway.registry.remote.time.monotonic", lambda: now)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=management_app), base_url="http://gateway") as client:
        async def directory():
            return (await client.get("/api/gateway/management/gateways")).raise_for_status().json()["data"]

        before = await directory()
        registry.publish_connection_state(key, GatewayConnectionStateDTO(
            generation=registry.connection_generation(key), attempt=3, status="reconnecting",
            retry_after_ms=4000, failure_scope="gateway", actions=["reconnect"],
        ))
        changed = await directory()
        now += 1
        later = await directory()
    assert before["instance_id"] == changed["instance_id"] == later["instance_id"]
    assert before["revision"] == changed["revision"] == later["revision"]
    assert before["sequence"] + 1 == changed["sequence"] == later["sequence"]
    assert changed["items"][1]["retry_after_ms"] == 4000
    assert later["items"][1]["retry_after_ms"] == 3000


@pytest.mark.parametrize("outcome", ["online", "replaced", "blocked", "offline"])
async def test_readers_wait_without_lease_or_reconnect_and_recheck_original_registration(
    management_registry: GatewayWorkspaceRegistry, outcome: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = management_registry
    key = "rgw_manual"
    original = registry.remote_gateway_connection(key)
    owner = Mock()
    monkeypatch.setattr(registry, "connection_owner", owner)
    loop = asyncio.get_running_loop()
    observers = set(registry._directory_observers)

    def publish(status):
        registry.publish_connection_state(key, GatewayConnectionStateDTO(
            generation=registry.connection_generation(key), attempt=1, status=status,
            failure_scope=None if status == "connected" else "gateway", actions=["reconnect"],
        ))

    def wait(seconds):
        return registry.wait_for_connection_read(
            key, registration_id=original.registration_id, deadline=loop.time() + seconds,
        )

    publish("reconnecting")
    reader, cancelled = (asyncio.create_task(wait(3)) for _ in range(2))
    try:
        await asyncio.sleep(0)
        assert not reader.done() and not cancelled.done()
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        with pytest.raises(TimeoutError):
            await wait(0.01)
        assert not reader.done()
        registry.assert_connection_requests_drained(key)
        if outcome == "replaced":
            registry.remove_remote_gateway(key)
            registry.upsert_remote_gateway(original)
            assert registry.connection_registration_id(key) != original.registration_id
        publish("connected" if outcome in ("online", "replaced") else outcome)
        if outcome == "online":
            await reader
        else:
            with pytest.raises(LookupError):
                await reader
        owner.reconnect.assert_not_called()
    finally:
        reader.cancel()
        cancelled.cancel()
        await asyncio.gather(reader, cancelled, return_exceptions=True)
    assert registry._directory_observers == observers
