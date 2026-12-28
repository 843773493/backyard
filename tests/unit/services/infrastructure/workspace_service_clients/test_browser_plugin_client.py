from __future__ import annotations

import json
import logging
from unittest.mock import Mock

import httpx
import pytest

from app.abstractions.browser_resources import BrowserRequestError
from app.abstractions.workspace_resources import ResourceTransportGrantRejected
from app.schemas.gateway.service_plugin import PluginBinding
from app.services.infrastructure.browser_plugin_client import BrowserPluginClient
from app.services.infrastructure.gateway_client_common import GatewayCall
from tests.support.resource_owners.sessions import WORKSPACE_ID


@pytest.fixture
async def browser_plugin_client(monkeypatch: pytest.MonkeyPatch) -> BrowserPluginClient:
    monkeypatch.setattr("app.services.infrastructure.gateway_plugin_transport.get_gateway_local_token", lambda: "gateway-token")
    client = BrowserPluginClient(workspace_id=WORKSPACE_ID, gateway_url="http://gateway.test",
        config_service=Mock(), binding=PluginBinding(package_id="backyard.developer-tools", package_version="0.1.0",
            plugin_id="browser", enabled=True, workspace_id=WORKSPACE_ID))
    yield client
    await client.aclose()


@pytest.mark.asyncio
async def test_owner_client_sends_workspace_owner_and_per_call_actor_headers(
    browser_plugin_client: BrowserPluginClient, resource_http,
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"data": {"summary": "ok"}})

    resource_http(respond)
    assert await browser_plugin_client._json_request(GatewayCall.READ, "/api/browsers/browser_1/read", actor="agent") == {
        "data": {"summary": "ok"},
    }
    request, = requests
    assert request.headers["X-Backyard-Actor"] == "agent"
    assert request.headers["X-Backyard-Workspace-Id"] == WORKSPACE_ID
    assert request.headers["X-Backyard-Resource-Owner"] == "workspace-browser"


@pytest.mark.asyncio
async def test_locked_error_is_reported_as_clean_tool_message(
    browser_plugin_client: BrowserPluginClient, resource_http,
) -> None:
    resource_http(lambda request: httpx.Response(423, json={
        "code": "browser_agent_access_locked",
        "error": "用户锁定了浏览器，你暂时不能操作这个页面: browser_id=browser_1",
    }))
    with pytest.raises(RuntimeError, match="用户锁定了浏览器"):
        await browser_plugin_client._json_request(GatewayCall.READ, "/api/browsers/browser_1/read")


@pytest.mark.asyncio
async def test_timeout_error_preserves_retry_metadata(
    browser_plugin_client: BrowserPluginClient, resource_http,
) -> None:
    resource_http(lambda request: httpx.Response(408, json={
        "code": "browser_tool_timeout",
        "error": "Playwright 代码执行超时: 20000ms；浏览器页面已重置，可重试",
        "retryable": True, "recovery": "page_reset", "timeout_ms": 20_000,
    }))
    with pytest.raises(BrowserRequestError, match="可重试") as error_info:
        await browser_plugin_client._json_request(GatewayCall.WRITE, "/api/browsers/browser_1/run", {})
    error = error_info.value
    assert error.status == 408 and error.code == "browser_tool_timeout"
    assert error.retryable is True and error.recovery == "page_reset"
    assert error.timeout_ms == 20_000


@pytest.mark.asyncio
@pytest.mark.parametrize("path, payload, expected", [
    ("/api/browsers/browser_1/run", {"code": "await page.waitForTimeout(53000);", "timeoutMs": 60000}, 70),
    ("/api/browsers/browser_1/read", None, 30),
])
async def test_request_timeout_covers_declared_browser_budget(
    browser_plugin_client: BrowserPluginClient, resource_http, path: str, payload: dict[str, object] | None, expected: int,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.extensions["timeout"]["read"] == expected
        return httpx.Response(200, json={"data": {"result": "ok"}})

    resource_http(respond)
    result = await browser_plugin_client._json_request(GatewayCall.READ if payload is None else GatewayCall.WRITE, path, payload)
    assert result == {"data": {"result": "ok"}}


@pytest.mark.asyncio
async def test_browser_client_routes_through_the_exact_workspace_plugin(resource_http, browser_plugin_client) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"data": {"summary": "ok"}})

    resource_http(respond)
    await browser_plugin_client._json_request(GatewayCall.READ, "/api/browsers")
    request, = requests
    assert request.url == "http://gateway.test/api/gateway/service-plugins/backyard.developer-tools/browser/services/http/api/browsers?package_version=0.1.0&workspace_id=" + WORKSPACE_ID
    assert request.headers["X-Local-Token"] == "gateway-token"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation, data, stage", [
    ("list", "/private/browser", "list.data"),
    ("list", ["/private/browser"], "list.data"),
    ("grant", "/private/browser", "record.data"),
])
async def test_malformed_list_and_grant_fail_at_protocol_boundary(
    browser_plugin_client: BrowserPluginClient, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, operation: str, data: object, stage: str, resource_http,
) -> None:
    response = {"data": data}
    resource_http(lambda request: httpx.Response(200, json=response))
    with caplog.at_level(logging.ERROR), pytest.raises(TypeError) as caught:
        if operation == "list":
            await browser_plugin_client.list_resources()
        else:
            await browser_plugin_client.issue_transport_grant("browser_1", owner_revision=1, association=None)
    assert str(caught.value) == f"浏览器管理器响应协议错误: stage={stage}；请查看工作区浏览器服务日志"
    diagnostic, = [record for record in caplog.records if "Browser 传输响应协议错误" in record.getMessage()]
    assert diagnostic.args[-1] == (response if operation == "list" else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["file:///private/page.html", "file:///C:/Users/owner/page.html", "file://server/share/page.html"])
async def test_valid_local_page_url_survives_the_same_response_decoder(
    browser_plugin_client: BrowserPluginClient, monkeypatch: pytest.MonkeyPatch, url: str, resource_http,
) -> None:
    record = {
        "browser_id": "browser_1", "page_id": "page_1", "workspace_id": WORKSPACE_ID,
        "status": "running", "transport_owner_revision": 1, "reconciliation_status": "verified",
        "sequence": 0,
        "url": url, "pages": [{"page_id": "page_1", "url": url, "active": True}],
    }
    resource_http(lambda request: httpx.Response(200, json={"data": record}))
    actual = await browser_plugin_client.get_resource("browser_1")
    assert actual == record
    assert type(actual["sequence"]) is int


@pytest.fixture
def revision_receipt() -> dict[str, object]:
    return {
        "browser_id": "browser_1", "page_id": "page_1", "workspace_id": WORKSPACE_ID,
        "status": "running", "transport_owner_revision": 2, "reconciliation_status": "verified",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("field, value", [
    ("browser_id", "browser_other"), ("workspace_id", "00000000-0000-4000-8000-000000000002"),
    ("transport_owner_revision", 1), ("transport_owner_revision", 3),
])
async def test_revision_sync_rejects_a_snapshot_for_another_identity_or_version(
    browser_plugin_client: BrowserPluginClient, revision_receipt: dict[str, object],
    monkeypatch: pytest.MonkeyPatch, field: str, value: object, resource_http,
) -> None:
    revision_receipt[field] = value
    resource_http(lambda request: httpx.Response(200, json={"data": revision_receipt}))
    with pytest.raises(TypeError, match="stage=owner_revision.receipt"):
        await browser_plugin_client.sync_owner_revision("browser_1", 2, for_stop=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("for_stop, retained", [(False, None), (True, None), (True, []), (False, ["session/thread", None])])
async def test_revision_sync_consumes_the_complete_successful_snapshot(
    browser_plugin_client: BrowserPluginClient, revision_receipt: dict[str, object], resource_http, for_stop: bool, retained,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {"owner_revision": 2, "for_stop": for_stop, "retained_associations": retained}
        return httpx.Response(200, json={"data": revision_receipt})

    resource_http(respond)
    await browser_plugin_client.sync_owner_revision("browser_1", 2, for_stop=for_stop, retained_associations=retained)


@pytest.mark.asyncio
async def test_async_transport_timeout_does_not_confirm_recovery(
    browser_plugin_client: BrowserPluginClient, resource_http,
) -> None:
    def timed_out(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    resource_http(timed_out)
    with pytest.raises(BrowserRequestError, match="浏览器管理器操作超时") as error_info:
        await browser_plugin_client.perform("browser_1", "read", {}, actor="agent")
    error = error_info.value
    assert error.status == 408 and error.code == "browser_tool_timeout"
    assert error.retryable is False and error.recovery == "inspect_resource"
    assert not error.operation_confirmed
    assert error.timeout_ms == 30_000


@pytest.fixture
def grant_rejection_payload() -> dict[str, object]:
    return {
        "code": "browser_transport_grant_rejected", "operation_outcome": "rejected",
        "error": "Browser 传输版本或运行状态冲突",
        "browser": {
            "browser_id": "browser_test", "page_id": "page_test", "workspace_id": WORKSPACE_ID,
            "status": "closed", "transport_owner_revision": 2, "reconciliation_status": "verified",
        },
    }


@pytest.mark.asyncio
async def test_valid_grant_rejection_has_explicit_transport_type(
    grant_rejection_payload: dict[str, object],
    browser_plugin_client: BrowserPluginClient, resource_http,
) -> None:
    resource_http(lambda request: httpx.Response(409, json=grant_rejection_payload))
    with pytest.raises(ResourceTransportGrantRejected) as rejected:
        await browser_plugin_client.issue_transport_grant("browser_test", owner_revision=2, association=None)
    assert rejected.value.snapshot == grant_rejection_payload["browser"]


@pytest.mark.parametrize(("field", "value"), [
    ("browser_id", "browser_other"),
    ("workspace_id", "00000000-0000-4000-8000-000000000002"),
    ("reconciliation_status", "unknown"),
    ("transport_owner_revision", 1),
    ("transport_owner_revision", True),
    ("status", "running"),
    ("code", "another_conflict"),
    ("operation_outcome", "unknown"),
    ("error", ""),
])
@pytest.mark.asyncio
async def test_untrusted_409_is_not_deterministic_grant_rejection(
    grant_rejection_payload: dict[str, object],
    field: str,
    value: object,
    browser_plugin_client: BrowserPluginClient, resource_http,
) -> None:
    target = grant_rejection_payload if field in {"code", "operation_outcome", "error"} else grant_rejection_payload["browser"]
    assert isinstance(target, dict)
    target[field] = value
    resource_http(lambda request: httpx.Response(409, json=grant_rejection_payload))
    with pytest.raises((BrowserRequestError, ValueError, TypeError)):
        await browser_plugin_client.issue_transport_grant("browser_test", owner_revision=2, association=None)
