"""通信 startup 恢复必须等待精确源 backend，不能只看 Gateway health。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import httpx
import pytest
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)

from app.services.infrastructure import gateway_communication_client as client_module
from app.services.infrastructure.gateway_client_common import (
    GatewayCall,
    GatewayRequests,
    GatewayTransportConnection,
)
from app.services.infrastructure.gateway_communication_client import (
    GatewayCommunicationClient,
)
from tests.support.communication.probe import WORKSPACE_ID

REQUEST_ID = "communication-startup-ready"
GATEWAY_ID = "gateway_11111111111111111111111111111111"
GATEWAY_HEALTH = "/api/gateway/health"
WORKSPACE_HEALTH = f"/api/v1/workspaces/{WORKSPACE_ID}/health"


@dataclass
class StartupClock:
    now: float = 0.0

    def timeout_at(self, deadline: float) -> asyncio.Timeout:
        return asyncio.timeout(deadline - self.now)

    def get_running_loop(self) -> StartupClock:
        return self

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await asyncio.sleep(0)


@dataclass
class ReadyResponses:
    http: httpx.AsyncClient

    def client(self, seconds: float = 1) -> GatewayCommunicationClient:
        connection = GatewayTransportConnection(gateway_url="http://gateway-ready.test", timeout_seconds=seconds)
        return GatewayCommunicationClient(GatewayRequests(connection, self.http, lambda: "communication-ready-token"))

    gateway_id: str = GATEWAY_ID
    workspace_id: str = WORKSPACE_ID
    gateway_request_id: str = REQUEST_ID
    workspace_request_id: str = REQUEST_ID
    workspace_status: str = "ok"
    workspace_http_statuses: list[int] = field(default_factory=lambda: [502, 503, 200])
    service_error: str = "backend 尚未监听"
    requests: list[httpx.Request] = field(default_factory=list)
    responses: list[httpx.Response] = field(default_factory=list)
    clock: StartupClock = field(default_factory=StartupClock)

    async def respond(self, client: httpx.AsyncClient, method: str, path: str, **kwargs: object) -> httpx.Response:
        request = client.build_request(method, path, headers=kwargs.get("headers"))
        self.requests.append(request)
        assert request.headers["X-Local-Token"] == "communication-ready-token"
        assert request.headers["X-Request-ID"] == REQUEST_ID
        if request.url.path == GATEWAY_HEALTH:
            status = 200
            request_id = self.gateway_request_id
            data = {"data": {"gateway_id": self.gateway_id}, "request_id": request_id}
        else:
            assert request.url.path == WORKSPACE_HEALTH and not request.url.params
            assert request.headers["X-Backyard-Target-Gateway-Id"] == GATEWAY_ID
            status = self.workspace_http_statuses.pop(0) if len(self.workspace_http_statuses) > 1 else self.workspace_http_statuses[0]
            request_id = self.workspace_request_id
            data = {"workspace_id": self.workspace_id, "status": self.workspace_status} if status == 200 else {
                "detail": self.service_error, "request_id": request_id,
            }
        response = httpx.Response(status, request=request, json=data, headers={"X-Request-ID": request_id})
        self.responses.append(response)
        return response


@pytest.mark.parametrize("header", ["x-Request-ID", "X-LOCAL-Token", "x-backyard-gateway-read-deadline"])
async def test_write_cannot_supply_transport_headers(ready_responses: ReadyResponses, header: str) -> None:
    transport = GatewayRequests(GatewayTransportConnection(), ready_responses.http, lambda: "local")
    with pytest.raises(ValueError, match="不能覆盖"):
        await transport.request(GatewayCall.WRITE, "/api/gateway/communication", json_body={},
                                request_id=REQUEST_ID, target_headers={header: "untrusted"})
    assert not ready_responses.requests


@pytest.fixture
async def ready_responses(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ReadyResponses]:
    responses = ReadyResponses(http=httpx.AsyncClient(trust_env=False))
    monkeypatch.setattr(client_module, "asyncio", responses.clock)
    monkeypatch.setattr("app.services.infrastructure.gateway_client_common.asyncio", responses.clock)
    monkeypatch.setattr("app.services.infrastructure.gateway_client_common.time", responses.clock)

    async def request(client: httpx.AsyncClient, method: str, path: str, **kwargs: object) -> httpx.Response:
        return await responses.respond(client, method, path, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "request", request)
    token = set_current_request_id(REQUEST_ID)
    try:
        yield responses
    finally:
        reset_current_request_id(token)
        await responses.http.aclose()


@pytest.mark.asyncio
async def test_ready_gateway_does_not_skip_unreachable_source_backend(ready_responses: ReadyResponses) -> None:
    client = ready_responses.client(1)
    await client.wait_ready(gateway_id=GATEWAY_ID, workspace_id=WORKSPACE_ID)
    assert [request.url.path for request in ready_responses.requests] == [
        GATEWAY_HEALTH, WORKSPACE_HEALTH, WORKSPACE_HEALTH, WORKSPACE_HEALTH,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["gateway", "workspace", "workspace_request_id", "gateway_request_id"])
async def test_startup_ready_rejects_identity_drift(ready_responses: ReadyResponses, drift: str) -> None:
    if drift == "gateway":
        ready_responses.gateway_id = "gateway_" + "2" * 32
    elif drift == "workspace":
        ready_responses.workspace_id = "00000000-0000-4000-8000-000000000002"
    elif drift == "workspace_request_id":
        ready_responses.workspace_http_statuses = [200]
        ready_responses.workspace_request_id = "other-request"
    else:
        ready_responses.gateway_request_id = "other-request"
    client = ready_responses.client(1)
    with pytest.raises(RuntimeError, match="身份|request_id"):
        await client.wait_ready(gateway_id=GATEWAY_ID, workspace_id=WORKSPACE_ID)


@pytest.mark.asyncio
async def test_unreachable_source_backend_fails_with_bounded_diagnostic(
    ready_responses: ReadyResponses, caplog: pytest.LogCaptureFixture,
) -> None:
    ready_responses.workspace_http_statuses = [503]
    client = ready_responses.client(0.1)
    with pytest.raises(RuntimeError, match="workspace_id=.*stage=backend_readiness, status=503") as caught:
        await client.wait_ready(gateway_id=GATEWAY_ID, workspace_id=WORKSPACE_ID)
    assert isinstance(caught.value.__cause__, httpx.HTTPStatusError)
    assert any(ready_responses.responses[-1].text in record.getMessage() for record in caplog.records)


@pytest.fixture(params=["/private/startup/backend", r"C:\private\startup\backend", r"\\server\private\startup\backend"])
def native_diagnostic(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.mark.parametrize("endpoint", [GATEWAY_HEALTH, WORKSPACE_HEALTH])
@pytest.mark.parametrize("failure_type", [httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout])
@pytest.mark.parametrize("with_request", [True, False])
async def test_startup_transport_error_keeps_classification_and_original_diagnostic(
    ready_responses: ReadyResponses, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, native_diagnostic: str,
    endpoint: str, failure_type: type[httpx.RequestError], with_request: bool,
) -> None:
    failures: list[httpx.RequestError] = []

    async def fail(client, method, path, **kwargs):
        if client.base_url.join(path).path == endpoint:
            request = httpx.Request(method, client.base_url.join(path), headers=kwargs["headers"])
            ready_responses.requests.append(request)
            failure = failure_type("连接失败: " + native_diagnostic, request=request if with_request else None)
            failures.append(failure)
            raise failure
        return await ready_responses.respond(client, method, path, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "request", fail)
    client = ready_responses.client(1)
    retryable = failure_type in (httpx.ConnectError, httpx.ConnectTimeout)
    with pytest.raises(RuntimeError if retryable else failure_type) as caught:
        await client.wait_ready(gateway_id=GATEWAY_ID, workspace_id=WORKSPACE_ID)
    public = str(caught.value)
    assert native_diagnostic not in public and "private" not in public
    assert f"path={endpoint}" in public and f"request_id={REQUEST_ID}" in public
    assert f"workspace_id={WORKSPACE_ID}" in public and f"gateway_id={GATEWAY_ID}" in public
    assert f"stage=connection, error_type={failure_type.__name__}" in public
    assert caught.value.__cause__ is failures[-1]
    assert native_diagnostic in str(failures[-1])
    assert any(record.exc_info and record.exc_info[1] is failures[-1] for record in caplog.records)
    if retryable:
        assert "恢复等待超时" in public
    else:
        assert type(caught.value) is failure_type and len(failures) == 1
        if with_request:
            assert caught.value.request is failures[0].request
        else:
            with pytest.raises(RuntimeError, match="request property has not been set"):
                _ = caught.value.request


@pytest.mark.parametrize("status_kind", ["unreachable", "invalid"])
async def test_startup_backend_diagnostic_is_logged_without_changing_readiness(
    ready_responses: ReadyResponses, caplog: pytest.LogCaptureFixture,
    native_diagnostic: str, status_kind: str,
) -> None:
    ready_responses.workspace_http_statuses = [502] if status_kind == "unreachable" else [200]
    ready_responses.workspace_status = ready_responses.service_error = native_diagnostic
    client = ready_responses.client(1)
    with pytest.raises(RuntimeError) as caught:
        await client.wait_ready(gateway_id=GATEWAY_ID, workspace_id=WORKSPACE_ID)
    public = str(caught.value)
    assert native_diagnostic not in public and "private" not in public
    assert f"request_id={REQUEST_ID}" in public
    assert any(ready_responses.responses[-1].text in record.getMessage() for record in caplog.records)
    if status_kind == "unreachable":
        assert "恢复等待超时" in public and "stage=backend_readiness, status=502" in public
        assert isinstance(caught.value.__cause__, httpx.HTTPStatusError)
    else:
        assert caught.value.__cause__ is None
        assert "stage=backend_status_validation, status_type=str" in public
        assert len(ready_responses.responses) == 2


@pytest.mark.parametrize(("endpoint", "status"), [(GATEWAY_HEALTH, 503), (WORKSPACE_HEALTH, 403), (WORKSPACE_HEALTH, 503)])
async def test_startup_http_failure_preserves_response_and_does_not_retry(
    ready_responses: ReadyResponses, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, native_diagnostic: str, endpoint: str, status: int,
) -> None:
    failed_responses: list[httpx.Response] = []

    async def reject(client, method, path, **kwargs):
        if client.base_url.join(path).path != endpoint:
            return await ready_responses.respond(client, method, path, **kwargs)
        request = httpx.Request(method, client.base_url.join(path), headers=kwargs["headers"])
        # 无可信 request_id 的 503 不当作原 Workspace 的临时就绪结果。
        response = httpx.Response(status, request=request, text=native_diagnostic)
        failed_responses.append(response)
        return response

    monkeypatch.setattr(httpx.AsyncClient, "request", reject)
    client = ready_responses.client(1)
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await client.wait_ready(gateway_id=GATEWAY_ID, workspace_id=WORKSPACE_ID)
    assert len(failed_responses) == 1
    assert caught.value.response is failed_responses[0]
    assert caught.value.request is failed_responses[0].request
    original = caught.value.__cause__
    assert isinstance(original, httpx.HTTPStatusError) and original.response is caught.value.response
    public = str(caught.value)
    assert native_diagnostic not in public and "private" not in public
    assert f"path={endpoint}" in public and f"stage=http_response, status={status}" in public
    assert any(record.exc_info and record.exc_info[1] is original for record in caplog.records)
    assert any(native_diagnostic in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("endpoint", [GATEWAY_HEALTH, WORKSPACE_HEALTH])
async def test_startup_transient_connection_failure_retries_original_target(
    ready_responses: ReadyResponses, monkeypatch: pytest.MonkeyPatch, endpoint: str,
) -> None:
    original_requests: list[httpx.Request] = []

    async def transient(client, method, path, **kwargs):
        if client.base_url.join(path).path == endpoint and not original_requests:
            request = client.build_request(method, path, headers=kwargs.get("headers"))
            original_requests.append(request)
            raise httpx.ConnectError("临时连接失败", request=request)
        return await ready_responses.respond(client, method, path, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "request", transient)
    client = ready_responses.client(1)
    await client.wait_ready(gateway_id=GATEWAY_ID, workspace_id=WORKSPACE_ID)
    retried = next(request for request in ready_responses.requests if request.url.path == endpoint)
    assert original_requests[0].url == retried.url and original_requests[0].headers == retried.headers
    assert ready_responses.responses[-1].json()["status"] == "ok"


async def test_startup_gateway_and_backend_share_one_deadline(
    ready_responses: ReadyResponses, monkeypatch: pytest.MonkeyPatch,
) -> None:
    budgets: list[float] = []
    ready_responses.workspace_http_statuses = [503]

    async def consume_gateway_budget(client, method, path, **kwargs):
        if client.base_url.join(path).path == GATEWAY_HEALTH:
            ready_responses.clock.now += 0.75
        else:
            budgets.append(kwargs["timeout"])
        return await ready_responses.respond(client, method, path, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "request", consume_gateway_budget)
    client = ready_responses.client(1)
    with pytest.raises(RuntimeError, match="stage=backend_readiness, status=503"):
        await client.wait_ready(gateway_id=GATEWAY_ID, workspace_id=WORKSPACE_ID)
    assert ready_responses.clock.now == 1 and budgets == pytest.approx([0.25, 0.15, 0.05])


async def test_startup_cancels_unfinished_response_without_retry(
    ready_responses: ReadyResponses, monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests = []
    closed = asyncio.Event()

    async def blocked(client, method, path, **kwargs):
        requests.append(path)
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(httpx.AsyncClient, "request", blocked)
    with pytest.raises(RuntimeError, match="恢复等待超时"):
        await ready_responses.client(0.05).wait_ready(gateway_id=GATEWAY_ID, workspace_id=WORKSPACE_ID)
    assert closed.is_set() and len(requests) == 1
