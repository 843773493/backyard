"""生产 ASGI 配置准入与流披露；下游 HTTP 使用受控 transport，不启动真实服务。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from starlette.requests import Request
from starlette.responses import Response

from app.core.gateway_credentials import get_gateway_local_token
from app.core.trace_middleware import TraceMiddleware
from app.gateway.config import GatewayConfigReloadService, load_gateway_config
from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.credentials import FederationCredentialStore, load_or_create_gateway_id
from app.gateway.main import gateway_http_exception_handler
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from app.gateway.routes.health_config import router as config_router
from app.gateway.runtime.workspace import WorkspaceRuntime
from app.gateway.server.workspace_proxy import router as proxy_router

WORKSPACE_ID = "00000000-0000-4000-8000-000000000001"
PEER = "gateway_" + "a" * 32


@dataclass
class Backend:
    requests: list[httpx.Request] = field(default_factory=list)
    stream: httpx.AsyncByteStream | None = None
    before_response: Callable[[], None] | None = None

    async def respond(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        self.requests.append(request)
        if self.before_response is not None:
            self.before_response()
        if self.stream is not None:
            return httpx.Response(200, headers={"content-type": "application/x-ndjson"}, stream=self.stream)
        return httpx.Response(200, json={"data": {"source_key": "native-source"}})


@dataclass
class ConfigurationAccess:
    app: FastAPI
    client: httpx.AsyncClient
    registry: GatewayWorkspaceRegistry
    backend: Backend
    service: GatewayConfigReloadService
    state: GatewayStateStore
    token: str
    gateway_id: str



@pytest.fixture
async def configuration_access(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConfigurationAccess]:
    home = tmp_path / "home"
    root = home / "gateway"
    monkeypatch.setenv("BACKYARD_HOME", str(home))
    monkeypatch.setenv("BACKYARD_GATEWAY_ROOT", str(root))
    gateway_id = load_or_create_gateway_id(root / "identity.json")
    token = FederationCredentialStore(storage_path=root / "credentials/federation.json").issue(
        connection_id="configuration-peer", peer_gateway_id=PEER, issued_via_ssh_pairing=True,
    ).token
    config_path = home / "config/gateway.jsonc"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(json.dumps({
        "config_version": 6, "extends": "builtin:gateway",
        "settings": {"gateway": {"workspaces": []}},
    }))
    schema_path = Path.cwd() / "configs/gateway_schema.jsonc"
    state = GatewayStateStore(path=root / "gateway.sqlite")
    config = load_gateway_config(config_path=config_path, schema_path=schema_path, state_store=state)
    service = GatewayConfigReloadService(
        state_store=state, config=config, config_path=config_path,
        local_config_path=config_path.with_name("gateway_local.jsonc"), schema_path=schema_path, gateway_id=gateway_id,
    )
    service.initialize_active_snapshot()
    registry = GatewayWorkspaceRegistry(gateway_id=gateway_id, storage_path=root / "registry.json")
    registry.upsert(WorkspaceTarget(
        gateway_id=gateway_id, workspace_id=WORKSPACE_ID, name="原生工作区", root_path=str(tmp_path / "workspace"),
        backend_url="http://backend.test", connection_kind="local",
    ), runtime=WorkspaceRuntime(service_urls={"workspace_api": "http://backend.test"}))
    backend = Backend()
    app = FastAPI()
    app.add_middleware(TraceMiddleware)

    async def http_error(request: Request, error: Exception) -> Response:
        assert isinstance(error, HTTPException)
        return await gateway_http_exception_handler(request, error)

    app.add_exception_handler(HTTPException, http_error)
    app.include_router(config_router)
    app.include_router(proxy_router)
    app.state.registry = registry
    app.state.gateway_id = gateway_id
    app.state.gateway_state = state
    app.state.gateway_config_reload = service
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(backend.respond)) as upstream:
            app.state.http_client = app.state.streaming_http_client = upstream
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://gateway.test",
                headers={"X-Backyard-Federation-Token": token, "X-Request-ID": "configuration-access"},
            ) as client:
                yield ConfigurationAccess(app, client, registry, backend, service, state, token, gateway_id)
    finally:
        registry.close()
        state.close()


@pytest.mark.parametrize("path", ["config/sources/native", f"workspaces/{WORKSPACE_ID}/config/sources/native"])
async def test_invalid_peer_token_cannot_read_configuration(
    configuration_access: ConfigurationAccess, path: str,
) -> None:
    case = configuration_access
    response = await case.client.get(f"/api/v1/{path}", headers={"X-Backyard-Gateway-Id": "forged-principal", "X-Backyard-Federation-Token": "invalid"})
    assert response.status_code == 401, response.text
    assert response.json()["request_id"] == response.headers["X-Request-ID"] == "configuration-access"
    assert not case.backend.requests
    assert case.registry.route_reference_counts(WORKSPACE_ID) == (0, 0)


async def test_paired_config_read_write_reaches_original_backend(configuration_access: ConfigurationAccess) -> None:
    case = configuration_access
    path = f"/api/v1/workspaces/{WORKSPACE_ID}/config/sources/native"
    response = await case.client.put(path, json={"idempotency_key": "same-intent"})
    assert response.status_code == 200 and response.json()["data"]["source_key"] == "native-source"
    forwarded, = case.backend.requests
    assert forwarded.url.host == "backend.test" and forwarded.url.path == path
    assert forwarded.headers["X-Backyard-Gateway-Id"] == case.gateway_id
    assert not forwarded.headers.get("X-Backyard-Federation-Token")
    assert json.loads(forwarded.content) == {"idempotency_key": "same-intent"}
    preview = await case.client.get(path + "/model-options", params={"plan_id": "default"})
    assert preview.status_code == 200 and len(case.backend.requests) == 2
    assert case.backend.requests[-1].url.params["plan_id"] == "default"


@pytest.mark.parametrize("path,status", [
    (f"workspaces/{WORKSPACE_ID}/anything/%2e%2e/config/sources/native", 400),
    (f"workspaces/{WORKSPACE_ID}/anything/%252e%252e/config/sources/native", 400),
])
async def test_encoded_configuration_and_dot_paths_cannot_enter_backend(
    configuration_access: ConfigurationAccess, path: str, status: int,
) -> None:
    case = configuration_access
    response = await case.client.get(f"/api/v1/{path}")
    assert response.status_code == status, response.text
    assert not case.backend.requests and case.registry.route_reference_counts(WORKSPACE_ID) == (0, 0)


@pytest.mark.parametrize("path,body", [
    ("retry-restart", None),
    ("discard-restart", {"expected_active_revision": 1, "expected_active_digest": "digest"}),
    ("resolve-restart", {"candidate_ref": "candidate", "candidate_id": "candidate-id", "generation": "generation",
                         "loaded_source": "pending", "pending_revision": 2, "candidate_digest": "candidate-digest",
                         "effective_digest": "effective-digest", "secret_binding_digest": "binding-digest",
                         "fencing_token_digest": "fencing-digest", "health_digest": "health-digest", "gateway_id": "gateway"}),
])
async def test_paired_gateway_pending_mutations_reach_owner(
    configuration_access: ConfigurationAccess, monkeypatch: pytest.MonkeyPatch, path: str, body: dict[str, object] | None,
) -> None:
    case = configuration_access
    calls: list[str] = []
    method = {"retry-restart": "retry_pending_restart", "discard-restart": "discard_pending_restart", "resolve-restart": "resolve_pending_restart"}[path]

    def accepted(**_: object):
        calls.append(method)
        return case.service.status()

    monkeypatch.setattr(case.service, method, accepted)
    allowed = await case.client.post(f"/api/gateway/config/{path}?candidate_ref=candidate", json=body)
    assert allowed.status_code == 200, allowed.text
    assert calls == [method]


async def test_local_config_access_keeps_original_authentication(configuration_access: ConfigurationAccess) -> None:
    case = configuration_access
    response = await case.client.get("/api/gateway/config/reload-status", headers={"X-Local-Token": get_gateway_local_token()})
    assert response.status_code == 200, response.text
    denied = await case.client.post("/api/gateway/runtime/restart-development")
    assert denied.status_code == 403 and "远程 Gateway" in denied.json()["detail"]
