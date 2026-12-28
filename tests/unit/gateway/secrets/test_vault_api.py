from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError

from app.core.filesystem import atomic_write_private
from app.core.gateway_credentials import get_gateway_local_token
from app.core.path_utils import get_gateway_root
from app.core.trace_middleware import TraceMiddleware
from app.gateway.credentials import FederationCredentialStore
from app.gateway.federation import FEDERATION_PROTOCOL_VERSION, RemoteGatewayConnection
from app.gateway.main import gateway_http_exception_handler
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.routes.secrets import router
from app.gateway.routes.website_fill import router as website_router
from app.gateway.runtime.external_http import GatewayExternalHTTPTransport
from app.gateway.secrets import vault as vault_module
from app.gateway.secrets.vault import SecretConflictError, SecretVault
from app.protocol.codecs.http_validation import request_validation_error_response
from app.schemas.gateway.secrets import CreateSecretRequest, SecretBinding, SecretUse

GATEWAY_ID = "gateway_00000000000040008000000000000001"
SECRET_ID = "sec_00000000000040008000000000000001"
OTHER_SECRET_ID = "sec_00000000000040008000000000000002"


BINDING = SecretBinding(purpose="model", target="https://models.example/v1", provider_id="primary")
USE = SecretUse(id=SECRET_ID, binding=BINDING)
MODEL = {"purpose": "model", "bindings": [BINDING.model_dump(exclude_none=True)]}
RESOLVE = {"gateway_id": GATEWAY_ID, "uses": [USE.model_dump(exclude_none=True)]}


@pytest.fixture
def vault(tmp_path: Path) -> SecretVault:
    return SecretVault(tmp_path / "credentials" / "secrets", gateway_id=GATEWAY_ID)


@pytest.fixture
def gateway_app(vault: SecretVault, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("BACKYARD_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("BACKYARD_GATEWAY_ROOT", raising=False)
    app = FastAPI()
    app.add_middleware(TraceMiddleware, component="gateway")
    app.include_router(router)
    app.add_exception_handler(HTTPException, gateway_http_exception_handler)
    app.add_exception_handler(RequestValidationError, request_validation_error_response)
    app.state.secret_vault = vault
    app.state.external_http_transport = GatewayExternalHTTPTransport(vault)
    app.state.gateway_id = GATEWAY_ID
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "registry.json", gateway_id=GATEWAY_ID)
    app.state.registry = registry
    try:
        yield app
    finally:
        registry.close()


@pytest.fixture
async def client(gateway_app: FastAPI):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(gateway_app, client=("127.0.0.1", 50000)), base_url="http://gateway",
        headers={"X-Local-Token": get_gateway_local_token(), "X-Request-ID": "req_named_secrets"}) as client:
        yield client


def test_encrypted_roundtrip_and_revision_conflict(vault: SecretVault) -> None:
    created = vault.create(CreateSecretRequest(**MODEL, id=SECRET_ID, name="共享 Key", value="test-secret-value"))
    assert created.id == SECRET_ID
    raw = (vault.directory / "vault.json").read_text()
    assert "test-secret-value" not in raw
    assert "test-secret-value" not in repr(vault.resolve([USE]))
    restarted = SecretVault(vault.directory, gateway_id=GATEWAY_ID)
    assert restarted.resolve([USE])[created.id].value.get_secret_value() == "test-secret-value"
    renamed = restarted.update(created.id, expected_revision=1, name="重命名", value=None)
    assert renamed[0].id == created.id and renamed[0].revision == 2
    assert restarted.resolve([USE])[created.id].value.get_secret_value() == "test-secret-value"
    with pytest.raises(SecretConflictError):
        restarted.update(created.id, expected_revision=1, name="陈旧修改", value="wrong")
    assert restarted.list() == renamed
    updated = restarted.update(created.id, expected_revision=2, name="重命名", value="rotated")
    assert updated[0].revision == 3
    assert restarted.resolve([USE])[created.id].value.get_secret_value() == "rotated"
    assert restarted.delete(created.id, expected_revision=3) == []
    with pytest.raises(KeyError):
        restarted.resolve([USE])


def test_empty_list_has_no_storage_side_effect(vault: SecretVault) -> None:
    assert vault.list() == []
    assert not vault.directory.exists()


def test_permission_failure_preserves_committed_vault(
    vault: SecretVault, monkeypatch: pytest.MonkeyPatch,
) -> None:
    item = vault.create(CreateSecretRequest(**MODEL, id=SECRET_ID, name="key", value="before"))
    path = vault.directory / "vault.json"
    original = path.read_bytes()
    denied = PermissionError("私有目录权限不可用")

    def reject_directory(path: Path, *, is_directory: bool) -> None:
        assert path == vault.directory and is_directory
        raise denied

    monkeypatch.setattr(vault_module, "restrict_private_path_access", reject_directory)
    with pytest.raises(PermissionError) as caught:
        vault.update(item.id, expected_revision=1, name="key", value="after")
    assert caught.value is denied
    assert path.read_bytes() == original
    assert vault.resolve([USE])[item.id].value.get_secret_value() == "before"


def test_missing_master_key_never_rebuilds_existing_vault(vault: SecretVault) -> None:
    vault.create(CreateSecretRequest(**MODEL, id=SECRET_ID, name="key", value="before"))
    raw = (vault.directory / "vault.json").read_bytes()
    (vault.directory / "master.key").unlink()
    with pytest.raises(RuntimeError, match="主密钥缺失"):
        vault.resolve([USE])
    with pytest.raises(RuntimeError, match="主密钥缺失"):
        vault.create(CreateSecretRequest(**MODEL, id=OTHER_SECRET_ID, name="other", value="after"))
    assert (vault.directory / "vault.json").read_bytes() == raw
    assert not (vault.directory / "master.key").exists()


def test_corrupt_vault_is_not_replaced(vault: SecretVault) -> None:
    vault.create(CreateSecretRequest(**MODEL, id=SECRET_ID, name="key", value="before"))
    payload = json.loads((vault.directory / "vault.json").read_text())
    payload["version"] = 999
    (vault.directory / "vault.json").write_text(json.dumps(payload))
    with pytest.raises(ValueError):
        vault.list()
    assert json.loads((vault.directory / "vault.json").read_text())["version"] == 999


async def test_http_management_never_returns_value_and_internal_resolution_is_private(client: httpx.AsyncClient) -> None:
    listed = await client.get("/api/gateway/secrets")
    assert listed.status_code == 200 and listed.json()["data"]["items"] == []
    created = await client.post("/api/gateway/secrets", json={**MODEL, "id": SECRET_ID, "name": "Shared", "value": "never-in-metadata"})
    assert created.status_code == 200
    assert "never-in-metadata" not in created.text and "ciphertext" not in created.text
    item = created.json()["data"]["item"]
    assert item["id"] == SECRET_ID
    assert created.json()["data"]["gateway_id"] == GATEWAY_ID
    assert created.headers["X-Request-ID"] == created.json()["request_id"]
    path = "/api/gateway/internal/secrets/resolve"
    resolved = await client.post(path, json={**RESOLVE, "uses": RESOLVE["uses"] * 2})
    assert resolved.status_code == 200 and resolved.headers["cache-control"] == "no-store"
    assert resolved.json()["data"]["items"][item["id"]] == {"value": "never-in-metadata", "revision": 1}
    for headers in ({"Origin": "http://gateway"}, {"Sec-Fetch-Site": "same-origin"}):
        rejected = await client.post(path, json=RESOLVE, headers=headers)
        assert rejected.status_code == 403 and "never-in-metadata" not in rejected.text
    assert (await client.get("/api/gateway/secrets/" + item["id"])).status_code == 405
    renamed = await client.put("/api/gateway/secrets/" + item["id"], json={"name": "Renamed", "expected_revision": 1})
    assert renamed.status_code == 200 and renamed.json()["data"]["items"][0]["revision"] == 2
    conflict = await client.delete("/api/gateway/secrets/" + item["id"], params={"expected_revision": 1})
    assert conflict.status_code == 409
    deleted = await client.delete("/api/gateway/secrets/" + item["id"], params={"expected_revision": 2})
    assert deleted.status_code == 200 and deleted.json()["data"]["items"] == []
    assert (await client.post(path, json=RESOLVE)).status_code == 404


async def test_secret_request_validation_never_echoes_input(client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture) -> None:
    response = await client.post("/api/gateway/secrets", json={**MODEL, "id": SECRET_ID, "name": "", "value": "never-log-this-value"})
    assert response.status_code == 422
    assert "never-log-this-value" not in response.text + caplog.text
    rejected = await client.get("/api/gateway/secrets", headers={"X-Local-Token": "wrong"})
    assert rejected.status_code == 401
    rejected = await client.get("/api/gateway/secrets", params={"gateway_connection_id": "not-local"})
    assert rejected.status_code == 409


@pytest.mark.parametrize("fault", [None, "route_replaced", "invalid_receipt", "wrong_owner", "request_id"])
async def test_remote_management_routes_original_secret_without_writing_local_vault(
    client: httpx.AsyncClient, gateway_app: FastAPI, vault: SecretVault, fault: str | None,
) -> None:
    from app.gateway.registry import WorkspaceRuntime

    remote_id = "gateway_" + "2" * 32
    registry = gateway_app.state.registry
    connection = RemoteGatewayConnection(
        connection_id="rgw_secrets", name="远端", host="remote.test", port=22, username="unit",
        private_key_path=None, ssh_config_host=None, remote_gateway_port=8014, remote_gateway_id=remote_id,
        protocol_version=FEDERATION_PROTOCOL_VERSION, source_owner="manual", remote_config_event_cursor=1,
    )
    registry.apply_remote_projection_snapshot(connection=connection, projections=(),
        runtime=WorkspaceRuntime(service_urls={"workspace_api": "http://remote.test"}))
    credential = FederationCredentialStore(storage_path=get_gateway_root() / "credentials/federation.json").issue(
        connection_id="rgw_secrets", peer_gateway_id=GATEWAY_ID,
    )
    requests: list[httpx.Request] = []
    item = {**MODEL, "id": "sec_" + "3" * 32, "name": "远端共享", "revision": 1, "created_at": "now", "updated_at": "now"}

    def receive(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if fault == "route_replaced":
            registry.apply_remote_projection_snapshot(connection=replace(connection, remote_config_event_cursor=2),
                projections=(), runtime=WorkspaceRuntime(service_urls={"workspace_api": "http://replacement.test"}))
        if fault == "invalid_receipt":
            return httpx.Response(200, headers={"X-Request-ID": request.headers["X-Request-ID"]},
                json={"request_id": request.headers["X-Request-ID"], "data": {}})
        return httpx.Response(200, headers={"X-Request-ID": request.headers["X-Request-ID"]}, json={
            "request_id": "req_other" if fault == "request_id" else request.headers["X-Request-ID"],
            "data": {"gateway_id": GATEWAY_ID if fault == "wrong_owner" else remote_id, "item": item},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as outgoing:
        gateway_app.state.http_client = outgoing
        created = await client.post("/api/gateway/secrets?gateway_connection_id=rgw_secrets",
            headers={"X-Backyard-Target-Gateway-Id": remote_id}, json={**MODEL, "id": item["id"], "name": "远端共享", "value": "remote-value"})
    assert created.status_code == (502 if fault else 200), created.text
    if fault is None:
        assert created.json()["data"] == {"gateway_id": remote_id, "item": item}
    assert "remote-value" not in created.text
    request, = requests
    assert str(request.url) == "http://remote.test/api/gateway/secrets"
    assert json.loads(request.content) == {**MODEL, "id": item["id"], "name": "远端共享", "value": "remote-value"}
    assert request.headers["X-Backyard-Federation-Token"] == credential.token
    assert request.headers["X-Backyard-Target-Gateway-Id"] == remote_id
    assert request.headers["X-Request-ID"] == created.json()["request_id"]
    assert vault.list() == [] and not vault.directory.exists()


async def test_client_id_is_required_and_concurrent_duplicate_never_replaces_original(
    client: httpx.AsyncClient, vault: SecretVault,
) -> None:
    for invalid_id in (None, "invalid-id"):
        payload = {**MODEL, "name": "Key", "value": "request-only-secret"}
        if invalid_id is not None:
            payload["id"] = invalid_id
        response = await client.post("/api/gateway/secrets", json=payload)
        assert response.status_code == 422 and "request-only-secret" not in response.text
    assert not vault.directory.exists()
    responses = await asyncio.gather(*(client.post("/api/gateway/secrets", json={
        **MODEL, "id": SECRET_ID, "name": name, "value": value,
    }) for name, value in (("first", "first-secret"), ("second", "second-secret"))))
    assert sorted(response.status_code for response in responses) == [200, 409]
    created, = [response.json()["data"]["item"] for response in responses if response.status_code == 200]
    assert created["id"] == SECRET_ID and created["revision"] == 1
    assert len(vault.list()) == 1
    original = (vault.directory / "vault.json").read_bytes()
    rejected = await client.post("/api/gateway/secrets", json={**MODEL, "id": SECRET_ID, "name": "replacement", "value": "wrong"})
    assert rejected.status_code == 409
    assert (vault.directory / "vault.json").read_bytes() == original
    # 创建回执遗失时，重启后的现有元数据入口足以按预定 ID 找回资源。
    listed = await client.get("/api/gateway/secrets")
    assert listed.json()["data"]["items"] == [created]
    assert [item.model_dump(mode="json") for item in SecretVault(vault.directory, gateway_id=GATEWAY_ID).list()] == [created]


@pytest.mark.parametrize("change", ["target", "provider", "purpose", "revision", "gateway", "id_only"])
async def test_batch_rejects_any_unauthorized_use_before_decryption(client, vault, monkeypatch, change):
    vault.create(CreateSecretRequest(**MODEL, id=SECRET_ID, name="key", value="never-disclose"))
    monkeypatch.setattr(vault, "_cipher", lambda: pytest.fail("未完成批量准入就解密"))
    use = USE.model_dump(exclude_none=True)
    body = {**RESOLVE, "uses": [*RESOLVE["uses"], use]}
    status = 403
    if change == "target":
        use["binding"]["target"] += "/elsewhere"
    elif change == "provider":
        use["binding"]["provider_id"] = "other"
    elif change == "purpose":
        use["binding"] = {"purpose": "proxy", "target": BINDING.target, "username": "proxy"}
    elif change == "revision":
        use["expected_revision"] = 2
        status = 409
    elif change == "gateway":
        body["gateway_id"] = "gateway_" + "2" * 32
    else:
        body = {"ids": [SECRET_ID]}
        status = 422
    response = await client.post("/api/gateway/internal/secrets/resolve", json=body)
    assert response.status_code == status and "never-disclose" not in response.text
    assert (await client.get("/api/gateway/secrets")).status_code == 200


async def test_shared_key_explicit_rebind_and_revoke(client, vault):
    vault.create(CreateSecretRequest(**MODEL, id=SECRET_ID, name="key", value="private"))
    second = {**MODEL["bindings"][0], "provider_id": "second"}
    path = "/api/gateway/secrets/" + SECRET_ID
    result = await client.put(path, json={"name": "renamed", "expected_revision": 1,
                                          "replace_bindings": {"items": [*MODEL["bindings"], second]}})
    assert result.status_code == 200 and "private" not in result.text
    uses = [USE, SecretUse(id=SECRET_ID, binding=SecretBinding(**second))]
    assert list(vault.resolve(uses)) == [SECRET_ID]
    result = await client.put(path, json={"name": "renamed", "expected_revision": 2,
                                          "replace_bindings": {"items": []}})
    assert result.status_code == 200 and result.json()["data"]["items"][0]["bindings"] == []
    for use in uses:
        with pytest.raises(PermissionError):
            vault.resolve([use])


@pytest.mark.parametrize("tamper", ["binding", "ciphertext", "revision", "gateway"])
def test_authenticated_record_rejects_substitution_without_resealing(vault, tamper):
    for key in (SECRET_ID, OTHER_SECRET_ID):
        vault.create(CreateSecretRequest(**MODEL, id=key, name="key", value="private-" + key))
    path = vault.directory / "vault.json"
    payload = json.loads(path.read_text())
    first, second = payload["items"]
    if tamper == "binding":
        first["bindings"][0]["target"] += "/substitute"
    elif tamper == "ciphertext":
        first["ciphertext"] = second["ciphertext"]
    elif tamper == "revision":
        first["revision"] += 1
    else:
        vault = SecretVault(vault.directory, gateway_id="gateway_" + "2" * 32)
    path.write_text(json.dumps(payload))
    original = path.read_bytes()
    with pytest.raises(PermissionError):
        vault.resolve([SecretUse(id=SECRET_ID, binding=SecretBinding(**first["bindings"][0]))])
    with pytest.raises(PermissionError):
        vault.update(SECRET_ID, expected_revision=first["revision"], name="changed", value="new")
    assert path.read_bytes() == original


@pytest.mark.parametrize("version", [1, 999])
def test_unverified_format_preserves_source_without_key_creation(vault, version):
    vault.directory.mkdir(parents=True)
    path = vault.directory / "vault.json"
    original = json.dumps({"version": version, "items": []}).encode()
    atomic_write_private(path, original)
    with pytest.raises(ValueError, match="核实来源"):
        vault.list()
    with pytest.raises(ValueError, match="核实来源"):
        vault.create(CreateSecretRequest(**MODEL, id=SECRET_ID, name="key", value="private"))
    assert path.read_bytes() == original
    assert list(vault.directory.iterdir()) == [path]


def test_plugin_release_cannot_remove_user_credentials_even_in_mixed_batch(vault):
    vault.create(CreateSecretRequest(**MODEL, id=SECRET_ID, name="key", value="user-owned"))
    binding = SecretBinding(purpose="plugin", target=GATEWAY_ID, layer="gateway_mutable_override",
                            package_id="probe.tools", plugin_id="probe", package_version="1.0.0",
                            parameter="/credential", version=OTHER_SECRET_ID[4:])
    vault.create(CreateSecretRequest(purpose="plugin", bindings=(binding,), id=OTHER_SECRET_ID,
                                     name="probe", value="plugin-private"))
    use = SecretUse(id=OTHER_SECRET_ID, binding=binding)
    forged = SecretUse(id=SECRET_ID, binding=binding.model_copy(update={"version": SECRET_ID[4:]}))
    original = (vault.directory / "vault.json").read_bytes()
    with pytest.raises(PermissionError):
        vault.release_plugin_versions([use, forged])
    assert (vault.directory / "vault.json").read_bytes() == original
    assert vault.release_plugin_versions([use]) == [OTHER_SECRET_ID]
    assert vault.release_plugin_versions([use]) == []
    assert vault.resolve([USE])[SECRET_ID].value.get_secret_value() == "user-owned"


def test_fixed_header_version_is_workspace_and_server_scoped(vault):
    binding = SecretBinding(purpose="mcp_header", target="https://service.test/events", header_name="X-Key",
                            server_id="server", workspace_id="00000000-0000-4000-8000-000000000001",
                            version=SECRET_ID[4:])
    vault.create(CreateSecretRequest(purpose="mcp_header", bindings=(binding,), id=SECRET_ID, name="header", value="original"))
    for change in ({"workspace_id": "00000000-0000-4000-8000-000000000002"}, {"server_id": "other"},
                   {"header_name": "Authorization"}, {"target": "https://service.test/other"}, {"version": "3" * 32}):
        with pytest.raises(PermissionError):
            vault.resolve([SecretUse(id=SECRET_ID, binding=binding.model_copy(update=change))])
    with pytest.raises(SecretConflictError):
        vault.update(SECRET_ID, expected_revision=1, name="header", value="replacement")
    with pytest.raises(SecretConflictError):
        vault.delete(SECRET_ID, expected_revision=1)
    resolved = vault.resolve([SecretUse(id=SECRET_ID, binding=binding)])
    assert resolved[SECRET_ID].value.get_secret_value() == "original"


async def test_website_account_stays_private_and_requires_the_confirmed_revision(client, vault):
    account = json.dumps({"username": "hidden-user", "password": "private-value"})
    binding = SecretBinding(purpose="website", target="https://accounts.test",
                            workspace_id="00000000-0000-4000-8000-000000000001")
    vault.create(CreateSecretRequest(id=SECRET_ID, purpose="website", bindings=(binding,), name="alias", value=account))
    use = SecretUse(id=SECRET_ID, binding=binding, expected_revision=1)
    assert vault.resolve([use])[SECRET_ID].value.get_secret_value() == account
    with pytest.raises(ValueError, match="精确凭据修订"):
        SecretUse(id=SECRET_ID, binding=binding)
    vault.update(SECRET_ID, expected_revision=1, name="new alias", value=None)
    with pytest.raises(SecretConflictError):
        vault.resolve([use])
    listing = await client.get("/api/gateway/secrets")
    assert listing.status_code == 200 and listing.json()["data"]["items"] == []
    response = await client.post("/api/gateway/internal/secrets/resolve", json={
        "gateway_id": GATEWAY_ID, "uses": [use.model_dump()],
    })
    assert response.status_code == 403
    for marker in ("hidden-user", "private-value"):
        assert marker not in listing.text + response.text + (vault.directory / "vault.json").read_text()


async def test_website_delivery_only_after_browser_isolation(gateway_app, client, vault, monkeypatch, caplog):
    gateway_app.include_router(website_router)
    origin = "https://accounts.test"
    workspace_id = "00000000-0000-4000-8000-000000000001"
    account = {"username": "private-login-user", "password": "private-login-password"}
    vault.create(CreateSecretRequest(id=SECRET_ID, purpose="website", name="login", value=json.dumps(account),
        bindings=(SecretBinding(purpose="website", target=origin, workspace_id=workspace_id),)))
    target = SimpleNamespace(connection_kind="local")
    monkeypatch.setattr(gateway_app.state.registry, "resolve", lambda _: target)
    stopped = asyncio.Event()

    def endpoint(binding, *, service_id, instance_id):
        assert (binding.workspace_id, binding.package_version, binding.plugin_id) == (workspace_id, "0.1.1", "browser")
        assert (service_id, instance_id) == ("http", "original")
        return SimpleNamespace(url="http://browser/services/http", token="plugin-token", stopped=stopped)

    desktop_active = False
    delivering = False

    @asynccontextmanager
    async def delivery():
        nonlocal delivering
        if desktop_active:
            raise PermissionError("电脑操作插件仍在运行")
        delivering = True
        try:
            yield
        finally:
            delivering = False

    gateway_app.state.service_plugins = SimpleNamespace(service_endpoint=endpoint, website_fill_delivery=delivery)
    actions = []
    permitted = False

    def browser(request):
        body = json.loads(request.content)
        assert delivering
        actions.append(body["action"])
        assert request.headers["X-Request-ID"] == "req_named_secrets"
        assert request.headers["X-Local-Token"] == "plugin-token"
        if body["action"] == "isolate":
            assert "account" not in body
            return httpx.Response(200 if permitted else 409, json={"data": {"status": "isolated"}})
        assert body["action"] == "confirm"
        assert body["account"] == account
        return httpx.Response(200, json={"data": {"status": "filled", **account}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(browser)) as transport:
        gateway_app.state.http_client = transport
        operation = {"gateway_id": GATEWAY_ID, "browser_id": "browser_" + "1" * 32,
            "workspace_id": workspace_id, "grant_token": "x" * 43, "instance_id": "original", "package_version": "0.1.1",
            "action": "confirm", "confirmation_id": "approval", "origin": origin, "secret_id": SECRET_ID,
            "expected_revision": 1}
        path = "/api/gateway/website-fill"
        for fields in ({"expected_revision": 2}, {"origin": "https://another.test"}, {"gateway_id": "different"}):
            assert (await client.post(path, json={**operation, **fields})).status_code in {403, 409}
        desktop_active = True
        blocked = await client.post(path, json=operation)
        assert blocked.status_code == 409 and "电脑操作插件" in blocked.text
        assert actions == []
        desktop_active = False
        assert (await client.post(path, json=operation)).status_code == 409
        assert actions == ["isolate"]
        permitted = True
        result = await client.post(path, json=operation)
        assert result.status_code == 200
        assert result.json()["data"] == {"status": "filled"}
        assert actions == ["isolate", "isolate", "confirm"]
        stopped.set()
        assert (await client.post(path, json=operation)).status_code == 409
        assert len(actions) == 3
        for value in account.values():
            assert value not in caplog.text + result.text
