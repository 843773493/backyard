"""工作区 HTTP port 验证响应身份及披露范围，保留 owner 已公开的错误。"""

from __future__ import annotations

import copy
import json
from collections.abc import Awaitable, Callable
from types import SimpleNamespace

import httpx
import pytest

from app.domain.communication_observation import (
    RemoteObservationError,
    observation_error_code,
)
from app.gateway.federation import workspace_port
from app.protocol.federation import (
    FEDERATION_SESSION_MAIN_UNAVAILABLE,
    FEDERATION_TARGET_OWNER_REJECTED,
    FederationError,
)
from app.schemas.internal_v2.communication import CommunicationAcceptanceRequest
from tests.unit.gateway.test_federation_workspace_port import (
    REQUEST_ID,
    TARGET_SESSION,
    TARGET_THREAD,
    WORKSPACE_ID,
    _HTTPContext,
)
from tests.unit.gateway.test_federation_workspace_port import (
    http_context as http_context,  # noqa: PLC0414 — 复用原 HTTP port 装配
)
from tests.unit.gateway.test_federation_workspace_port import (
    read_body as read_body,  # noqa: PLC0414 — 复用原受认证通信 envelope
)


@pytest.fixture(params=["catalog", "fixed_catalog", "read", "send"])
def entrypoint(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture(params=["/private/workspace/upstream", r"C:\private\workspace\upstream", r"\\server\private\workspace\upstream"])
def native_path(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
def http_invocation(
    entrypoint: str, http_context: _HTTPContext, read_body: dict[str, object], monkeypatch: pytest.MonkeyPatch,
) -> Callable[[], Awaitable[object]]:
    if entrypoint in {"catalog", "fixed_catalog"}:
        http_context.data = {"request_id": REQUEST_ID, "data": {
            "workspace_id": WORKSPACE_ID, "session_id": TARGET_SESSION, "main_thread_id": TARGET_THREAD,
        }}
        return lambda: http_context.port.discover_local_sessions(
            gateway_id="gateway_source", workspace_id=WORKSPACE_ID if entrypoint == "fixed_catalog" else None,
            session_id=TARGET_SESSION,
        )
    # 固定两轮调用的本地耗时，仍逐字段比较实际发出的请求及剩余超时。
    ticks = iter((100.0, 100.25, 200.0, 200.25))
    monkeypatch.setattr(workspace_port, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    if entrypoint == "send":
        request = CommunicationAcceptanceRequest(
            communication_id="comm_http_diagnostics", source=read_body["source"],
            target=read_body["target"], payload={"content": "原通信正文"}, request_id=REQUEST_ID,
        )
        body = request.model_dump(mode="json")
    else:
        body = read_body
    return lambda: http_context.port.execute(
        operation=entrypoint, target=body["target"], body=body, origin="gateway_source", timeout=5,
    )


@pytest.fixture
def http_replies(http_context: _HTTPContext, monkeypatch: pytest.MonkeyPatch) -> list[httpx.Response]:
    replies: list[httpx.Response] = []
    original = httpx.AsyncClient.request

    async def record(client, method, url, **kwargs):
        response = await original(client, method, url, **kwargs)
        replies.append(response)
        return response

    monkeypatch.setattr(httpx.AsyncClient, "request", record)
    return replies


@pytest.mark.parametrize("failure_type", [httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError])
async def test_workspace_connection_error_preserves_type_cause_and_original_retry(
    http_invocation: Callable[[], Awaitable[object]], entrypoint: str,
    native_path: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    failure_type: type[httpx.RequestError],
) -> None:
    sent: list[dict[str, object]] = []
    failures: list[httpx.RequestError] = []
    rejected = True
    original = httpx.AsyncClient.request

    async def request(client, method, url, **kwargs):
        sent.append(copy.deepcopy({
            "method": method, "url": url, "headers": kwargs["headers"],
            "body": kwargs.get("json"), "timeout": kwargs["timeout"],
        }))
        if rejected:
            failure = failure_type("连接失败: " + native_path, request=httpx.Request(method, url, headers=kwargs["headers"]))
            failures.append(failure)
            raise failure
        return await original(client, method, url, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "request", request)
    expected_type = FederationError if entrypoint in {"catalog", "fixed_catalog", "send"} else failure_type
    with pytest.raises(expected_type) as caught:
        await http_invocation()
    assert len(failures) == 1
    projected = caught.value.__cause__ if entrypoint in {"catalog", "fixed_catalog", "send"} else caught.value
    assert projected is not None and projected.__cause__ is failures[0]
    assert native_path in str(failures[0])
    public = str(projected)
    assert native_path not in public and "private" not in public
    assert f"request_id={REQUEST_ID}" in public and f"error_type={failure_type.__name__}" in public
    assert any(record.exc_info and record.exc_info[1] is failures[0] for record in caplog.records)
    if entrypoint in {"catalog", "fixed_catalog"}:
        assert caught.value.code == FEDERATION_SESSION_MAIN_UNAVAILABLE
        assert "stage=connection" in public and "private" not in json.dumps(caught.value.to_wire())
    else:
        assert isinstance(projected, failure_type) and projected.request is failures[0].request
        assert "stage=connection" in public
        if entrypoint == "send":
            assert caught.value.code == FEDERATION_SESSION_MAIN_UNAVAILABLE
            assert caught.value.detail == {"delivery": "unconfirmed", "cause_type": failure_type.__name__}
    rejected = False
    assert await http_invocation() is not None
    assert sent[0] == sent[1]


@pytest.mark.parametrize("failure_format", ["json", "plain", "malformed_json"])
async def test_workspace_http_rejection_logs_body_without_disclosing_or_reclassifying(
    http_invocation: Callable[[], Awaitable[object]], http_context: _HTTPContext,
    http_replies: list[httpx.Response], native_path: str, failure_format: str,
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    valid = copy.deepcopy(http_context.data)
    http_context.status = 409 if failure_format == "json" else 503
    if failure_format == "json":
        http_context.data = {"request_id": REQUEST_ID, "detail": {"message": native_path}}
    else:
        http_context.raw = (("{\"detail\":\"" if failure_format == "malformed_json" else "upstream failure: ") + native_path).encode()
    if failure_format == "malformed_json":
        original = httpx.AsyncClient.request

        async def declared_json(client, method, url, **kwargs):
            response = await original(client, method, url, **kwargs)
            response.headers["Content-Type"] = "application/json"
            return response

        monkeypatch.setattr(httpx.AsyncClient, "request", declared_json)
    with pytest.raises(FederationError) as caught:
        await http_invocation()
    assert caught.value.code == FEDERATION_SESSION_MAIN_UNAVAILABLE
    assert caught.value.__cause__ is None
    assert "private" not in json.dumps(caught.value.to_wire())
    assert f"status={http_context.status}" in str(caught.value)
    assert any(http_replies[0].text[:2000] in record.getMessage() for record in caplog.records)
    http_context.status, http_context.raw, http_context.data = 200, None, valid
    assert await http_invocation() is not None
    first, second = http_context.requests
    assert (first.method, first.url, first.headers, first.content, first.extensions) == (
        second.method, second.url, second.headers, second.content, second.extensions,
    )


async def test_workspace_invalid_success_json_preserves_raw_cause_and_request(
    http_invocation: Callable[[], Awaitable[object]], http_context: _HTTPContext,
    http_replies: list[httpx.Response], native_path: str, caplog: pytest.LogCaptureFixture,
) -> None:
    http_context.raw = ("invalid JSON: " + native_path).encode()
    with pytest.raises(FederationError) as caught:
        await http_invocation()
    assert caught.value.code == FEDERATION_SESSION_MAIN_UNAVAILABLE
    assert "private" not in json.dumps(caught.value.to_wire())
    assert f"request_id={REQUEST_ID}, stage=response_json, error_type=JSONDecodeError" in str(caught.value)
    original = caught.value.__cause__
    assert isinstance(original, json.JSONDecodeError) and original.doc == http_context.raw.decode()
    assert any(record.exc_info and record.exc_info[1] is original for record in caplog.records)
    assert any(http_replies[0].text[:2000] in record.getMessage() for record in caplog.records)
    http_context.raw = None
    assert await http_invocation() is not None
    first, second = http_context.requests
    assert (first.method, first.url, first.headers, first.content, first.extensions) == (
        second.method, second.url, second.headers, second.content, second.extensions,
    )


async def test_workspace_observation_rejection_keeps_owner_result(
    http_context: _HTTPContext, read_body: dict[str, object],
) -> None:
    detail = {**RemoteObservationError("read-snapshot-invalid").to_wire(), "owner": "communication_observation"}
    http_context.status = 409
    http_context.error_disclosure = "public"
    http_context.data = {"request_id": REQUEST_ID, "detail": detail}
    with pytest.raises(FederationError) as caught:
        await http_context.port.execute(
            operation="read", target=read_body["target"], body=read_body, origin="gateway_source", timeout=5,
        )
    assert caught.value.code == FEDERATION_TARGET_OWNER_REJECTED
    assert caught.value.detail == {**detail, "workspace_status": 409}
    assert observation_error_code(caught.value.to_wire()) == "read-snapshot-invalid"


@pytest.mark.parametrize("identity", ["valid", "body_drift", "header_drift", "body_missing"])
@pytest.mark.parametrize(("disclosure", "status", "expected_code"), [
    ("hidden", 403, "target_not_resolvable"),
    ("hidden", 404, "target_not_resolvable"),
    (None, 418, FEDERATION_SESSION_MAIN_UNAVAILABLE),
    ("public", 418, FEDERATION_TARGET_OWNER_REJECTED),
    ("public", 500, FEDERATION_SESSION_MAIN_UNAVAILABLE),
])
async def test_workspace_rejection_requires_owner_disclosure_and_original_request_identity(
    http_context: _HTTPContext, identity: str, disclosure: str | None, status: int, expected_code: str,
) -> None:
    detail = {"owner": "new_owner", "code": "new_rejection", "reason": "new_reason",
              "message": "文件操作失败 /report/log.txt", "facts": {"original": 3}}
    http_context.status = status
    http_context.error_disclosure = disclosure
    http_context.data = {"request_id": REQUEST_ID if identity != "body_drift" else "other", "detail": detail}
    if identity == "body_missing":
        del http_context.data["request_id"]
    http_context.header_request_id = REQUEST_ID if identity != "header_drift" else "other"
    with pytest.raises(FederationError) as caught:
        await http_context.port._request(
            workspace_id=WORKSPACE_ID, method="POST", path="/api/v1/future-operation", origin="gateway_source", body={},
        )
    if identity != "valid":
        assert caught.value.code == FEDERATION_SESSION_MAIN_UNAVAILABLE and caught.value.detail == {}
        assert "错误信封或请求身份无效" in caught.value.message
    else:
        assert caught.value.code == expected_code
        if expected_code == FEDERATION_TARGET_OWNER_REJECTED:
            assert caught.value.detail == {**detail, "workspace_status": status}
        else:
            assert caught.value.detail == {}
            assert "/report/log.txt" not in caught.value.message
    request, = http_context.requests
    assert request.headers["X-Request-ID"] == REQUEST_ID
