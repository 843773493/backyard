"""受信密钥解析复用连接与请求身份；不重试、不泄漏回执中的密钥。"""

import asyncio
import copy
import json

import httpx
import pytest
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)

from app.core.execution_identity import (
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.schemas.gateway.secrets import CreateSecretRequest, SecretBinding, SecretUse
from app.services.infrastructure.gateway_client_common import (
    GatewayRequests,
    GatewayTransportConnection,
)
from app.services.infrastructure.gateway_secrets.client import (
    GatewaySecretsClient,
    WorkspacePluginSecrets,
)

GATEWAY_ID = "gateway_00000000000040008000000000000001"
SECRET_ID = "sec_" + "1" * 32


USE = SecretUse(id=SECRET_ID, binding=SecretBinding(purpose="model", provider_id="primary", target="https://models.test"))


@pytest.fixture
async def resolver():
    requests = []
    reply = {"status": 200, "request_id": "req_secret_resolve", "data": {
        "gateway_id": GATEWAY_ID, "items": {SECRET_ID: {"revision": 2, "value": "private-test-key"}},
    }}

    async def post(request: httpx.Request):
        assert request.method == "POST"
        requests.append({"url": str(request.url), "json": json.loads(request.content),
                         "headers": {name: request.headers[name] for name in ("X-Local-Token", "X-Request-ID")}})
        return httpx.Response(reply["status"], headers={"X-Request-ID": reply["request_id"]},
                              json={"request_id": reply["request_id"], "data": reply["data"]})

    request_token = set_current_request_id("req_secret_resolve")
    gateway_token = set_current_gateway_id(GATEWAY_ID)
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(post)) as client:
            transport = GatewayRequests(GatewayTransportConnection(gateway_url="http://127.0.0.1:12345/"),
                                        client, lambda: "test-local-token")
            transport.bind_workspace_loop()
            yield GatewaySecretsClient(transport), requests, reply
    finally:
        reset_current_gateway_id(gateway_token)
        reset_current_request_id(request_token)


async def test_named_secret_batch_reuses_transport_and_request_identity(resolver) -> None:
    client, requests, _reply = resolver
    assert await client.resolve([]) == {} and requests == []
    resolved = await client.resolve([USE, USE])
    assert requests == [{"url": "http://127.0.0.1:12345/api/gateway/internal/secrets/resolve",
        "json": {"gateway_id": GATEWAY_ID, "uses": [USE.model_dump(exclude_none=True)]}, "headers": {"X-Local-Token": "test-local-token", "X-Request-ID": "req_secret_resolve"}}]
    assert resolved[SECRET_ID].revision == 2
    assert resolved[SECRET_ID].value.get_secret_value() == "private-test-key"
    assert "private-test-key" not in repr(resolved)


@pytest.mark.parametrize("fault", ["request_id", "gateway_id", "missing", "rejected", "invalid_value"])
async def test_named_secret_bad_receipt_is_rejected_once_without_secret_in_error(resolver, fault: str) -> None:
    client, requests, reply = resolver
    reply["data"] = copy.deepcopy(reply["data"])
    if fault == "request_id":
        reply["request_id"] = "req_another"
    elif fault == "gateway_id":
        reply["data"]["gateway_id"] = "gateway_00000000000040008000000000000002"
    elif fault == "missing":
        reply["data"]["items"] = {}
    elif fault == "rejected":
        reply["status"] = 404
    else:
        reply["data"]["items"][SECRET_ID]["value"] = {"raw": "private-test-key"}
    with pytest.raises((RuntimeError, ValueError)) as caught:
        await client.resolve([USE])
    assert len(requests) == 1
    assert "private-test-key" not in str(caught.value)


async def test_named_secret_requires_gateway_scope_before_network(resolver) -> None:
    client, requests, _reply = resolver
    token = set_current_gateway_id(None)
    try:
        with pytest.raises(RuntimeError, match="gateway_id"):
            await client.resolve([USE])
        assert requests == []
    finally:
        reset_current_gateway_id(token)


@pytest.fixture
def plugin_use():
    return SecretUse(id=SECRET_ID, binding=SecretBinding(
        purpose="plugin", target=GATEWAY_ID, layer="workspace", package_id="sample", plugin_id="probe",
        parameter="/key", package_version="1.0.0", version=SECRET_ID.removeprefix("sec_"),
    ))


async def test_plugin_secret_worker_reuses_workspace_pool_and_identity(resolver, plugin_use):
    client, requests, reply = resolver
    vault = WorkspacePluginSecrets(client._requests, GATEWAY_ID)
    binding = plugin_use.binding
    create = CreateSecretRequest(id=SECRET_ID, purpose="plugin", bindings=(binding,), name="key", value="private-test-key")
    resolved = reply["data"]
    reply["data"] = {"gateway_id": GATEWAY_ID, "item": {
        **create.model_dump(exclude={"value"}), "revision": 1, "created_at": "start", "updated_at": "end",
    }}
    assert (await asyncio.to_thread(vault.create, create)).id == SECRET_ID
    reply["data"] = resolved
    assert (await asyncio.to_thread(vault.resolve, [plugin_use]))[SECRET_ID].revision == 2
    reply["data"] = {"gateway_id": GATEWAY_ID, "removed": [SECRET_ID]}
    assert await asyncio.to_thread(vault.release_plugin_versions, [plugin_use]) == [SECRET_ID]
    assert [row["url"].rsplit("/", 1)[1] for row in requests] == ["create", "resolve", "release-plugin"]
    for row in requests:
        assert row["headers"] == {"X-Local-Token": "test-local-token", "X-Request-ID": "req_secret_resolve"}
        assert row["json"]["gateway_id"] == GATEWAY_ID


@pytest.mark.parametrize("status, identity, exception", [
    (403, "req_secret_resolve", PermissionError), (404, "req_secret_resolve", KeyError),
    (403, "stale", RuntimeError), (404, "stale", RuntimeError), (200, "stale", RuntimeError),
])
async def test_plugin_secret_denial_requires_original_request(resolver, plugin_use, status, identity, exception):
    client, requests, reply = resolver
    vault = WorkspacePluginSecrets(client._requests, GATEWAY_ID)
    reply.update(status=status, request_id=identity)
    with pytest.raises(exception) as error:
        await asyncio.to_thread(vault.resolve, [plugin_use])
    assert "private-test-key" not in str(error.value)
    assert len(requests) == 1


async def test_plugin_secret_never_blocks_loop_or_retargets(resolver, plugin_use):
    client, requests, _ = resolver
    with pytest.raises(RuntimeError, match="事件循环"):
        WorkspacePluginSecrets(client._requests, GATEWAY_ID).resolve([plugin_use])
    with pytest.raises(RuntimeError, match="Gateway 不一致"):
        await asyncio.to_thread(WorkspacePluginSecrets(client._requests, "other").resolve, [plugin_use])
    assert not requests
