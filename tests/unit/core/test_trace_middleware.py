from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID

import pytest
from backyard_plugin_sdk.commands import PluginCommandEventDTO
from backyard_plugin_sdk.http import get_request_id
from backyard_plugin_sdk.logging import RuntimeLogRecord, format_runtime_log_record
from backyard_plugin_sdk.logging_contract import load_runtime_log_contract
from backyard_plugin_sdk.request_context import (
    get_current_request_id,
    require_current_request_id,
)
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send

from app.core import failures
from app.core.execution_identity import (
    get_current_gateway_id,
    get_current_navigation_actor,
    require_current_gateway_id,
)
from app.core.trace_middleware import TraceMiddleware
from app.protocol.gateway_http import GATEWAY_ID_HEADER
from app.schemas.internal_v2.common import APIResponse


def _build_client(*, raise_server_exceptions: bool = True) -> TestClient:
    app = FastAPI()
    app.add_middleware(TraceMiddleware)

    @app.get("/request-id")
    async def request_id_endpoint(
        request_id: str = Depends(get_request_id),
    ) -> APIResponse[dict[str, str]]:
        return APIResponse(data={"request_id": request_id}, request_id=request_id)

    @app.get("/failure")
    async def failure_endpoint() -> None:
        raise RuntimeError("测试请求失败")

    @app.get("/http-exception")
    async def http_exception_endpoint() -> None:
        raise HTTPException(status_code=409, detail="业务冲突")

    @app.get("/current-request-id")
    async def current_request_id_endpoint() -> APIResponse[dict[str, str]]:
        # 模拟 start_job 在请求作用域内读取权威 request_id 并随 job 携带。
        observed = get_current_request_id()
        return APIResponse(data={"observed": observed or ""}, request_id=observed or "")

    return TestClient(app, raise_server_exceptions=raise_server_exceptions)


@pytest.fixture
def trace_client() -> Iterator[TestClient]:
    with _build_client() as client:
        yield client


@pytest.fixture
def trace_error_client() -> Iterator[TestClient]:
    with _build_client(raise_server_exceptions=False) as client:
        yield client


def test_generated_request_id_is_identical_in_header_and_body(
    trace_client: TestClient,
) -> None:
    response = trace_client.get("/request-id")

    assert response.status_code == 200
    request_id = response.headers["X-Request-ID"]
    assert UUID(request_id).version == 7
    assert response.json()["request_id"] == request_id
    assert response.json()["data"]["request_id"] == request_id


def test_incoming_request_id_is_used_as_the_single_authority(
    trace_client: TestClient,
) -> None:
    response = trace_client.get(
        "/request-id",
        headers={"X-Request-ID": "req_from_client"},
    )

    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == "req_from_client"
    assert response.json()["request_id"] == "req_from_client"


def test_http_exception_keeps_its_status_and_request_id(
    trace_client: TestClient,
) -> None:
    response = trace_client.get(
        "/http-exception",
        headers={"X-Request-ID": "req_http_exception"},
    )

    assert response.status_code == 409
    assert response.headers["X-Request-ID"] == "req_http_exception"
    assert response.json() == {"detail": "业务冲突"}


def test_request_id_is_bound_to_request_scope_contextvar(
    trace_client: TestClient,
) -> None:
    """job 创建点从请求级 ContextVar 读取权威 request_id，不补造第二个。"""
    response = trace_client.get(
        "/current-request-id",
        headers={"X-Request-ID": "req_carried_into_job"},
    )

    assert response.status_code == 200
    assert response.json()["data"]["observed"] == "req_carried_into_job"


def test_request_scope_contextvar_is_reset_after_dispatch(
    trace_client: TestClient,
) -> None:
    """请求结束后执行根不再残留 request_id，独立执行根必须显式携带。"""
    trace_client.get("/current-request-id", headers={"X-Request-ID": "req_reset"})

    assert get_current_request_id() is None


def test_concurrent_trace_requests_share_authoritative_id_with_logging_and_commands(
    trace_client: TestClient,
) -> None:
    barrier = asyncio.Barrier(2)

    async def context_endpoint(request_id: str = Depends(get_request_id)) -> APIResponse[dict[str, str]]:
        await barrier.wait()
        observed = require_current_request_id("test-command")
        log = format_runtime_log_record(RuntimeLogRecord(
            timestamp="2026-11-20T00:00:00Z", level="info", service="plugin", pid=1,
            runtime_instance_id="instance", logger="test", message="ok", context={"request_id": observed},
        ), pretty=False, contract=load_runtime_log_contract())
        event = PluginCommandEventDTO(
            instance_id="instance", registration_id="registration", command_id="command", call_id="call",
            request_id=observed, sequence=1, kind="started",
        )
        return APIResponse(data={"request_id": observed, "log": log, "event": event.request_id},
                           request_id=request_id)

    app = FastAPI()
    app.add_middleware(TraceMiddleware)
    app.add_api_route("/context", context_endpoint)
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(client.get, "/context", headers={"X-Request-ID": request_id})
                   for request_id in ("req-concurrent-a", "req-concurrent-b")]
        responses = [future.result() for future in futures]
    assert {response.json()["data"]["request_id"] for response in responses} == {
        "req-concurrent-a", "req-concurrent-b",
    }
    for response in responses:
        expected = response.headers["X-Request-ID"]
        assert response.json()["request_id"] == expected
        assert f'request_id="{expected}"' in response.json()["data"]["log"]
        assert response.json()["data"]["event"] == expected


def test_successful_request_trace_is_emitted_at_debug_level(
    caplog: pytest.LogCaptureFixture,
    trace_client: TestClient,
) -> None:
    caplog.set_level(logging.DEBUG, logger="app.core.trace_middleware")

    response = trace_client.get(
        "/request-id",
        headers={"X-Request-ID": "req_trace_log"},
    )

    assert response.status_code == 200
    assert "[TRACE] method=GET path=/request-id status=200" in caplog.text
    assert "request_id=req_trace_log" in caplog.text


def test_failed_request_trace_is_emitted_with_exception(
    caplog: pytest.LogCaptureFixture,
    trace_error_client: TestClient,
) -> None:
    caplog.set_level(logging.ERROR, logger="app.core.trace_middleware")

    response = trace_error_client.get(
        "/failure",
        headers={"X-Request-ID": "req_trace_failure"},
    )

    assert response.status_code == 500
    assert response.headers["X-Request-ID"] == "req_trace_failure"
    assert response.json() == {
        "code": 500,
        "message": "请求处理失败: stage=http_request, error=RuntimeError, reason=测试请求失败",
        "data": None,
        "request_id": "req_trace_failure",
    }
    assert "[TRACE] method=GET path=/failure status=500" in caplog.text
    assert "request_id=req_trace_failure" in caplog.text
    assert "测试请求失败" in caplog.text


def _build_gateway_client() -> TestClient:
    app = FastAPI()
    app.add_middleware(TraceMiddleware)

    @app.get("/gateway-id")
    async def gateway_id_endpoint() -> APIResponse[dict[str, str | None]]:
        return APIResponse(
            data={"gateway_id": get_current_gateway_id()}, request_id="req"
        )

    @app.get("/require-gateway-id")
    async def require_gateway_id_endpoint() -> dict[str, str]:
        return {"gateway_id": require_current_gateway_id("测试消费方")}

    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def gateway_trace_client() -> Iterator[TestClient]:
    with _build_gateway_client() as client:
        yield client


def test_gateway_id_header_is_read_into_request_scope(
    gateway_trace_client: TestClient,
) -> None:
    """请求级注入通道：带头即绑定，缺头即保持未绑定。"""
    with_header = gateway_trace_client.get(
        "/gateway-id",
        headers={GATEWAY_ID_HEADER: "gateway_0123456789abcdef0123456789abcdef"},
    )
    assert with_header.status_code == 200
    assert with_header.json()["data"]["gateway_id"] == "gateway_0123456789abcdef0123456789abcdef"
    assert with_header.headers["X-Request-ID"]

    without_header = gateway_trace_client.get("/gateway-id")
    assert without_header.status_code == 200
    assert without_header.json()["data"]["gateway_id"] is None

    blank_header = gateway_trace_client.get(
        "/gateway-id", headers={GATEWAY_ID_HEADER: "   "}
    )
    assert blank_header.json()["data"]["gateway_id"] is None


def test_require_gateway_id_fails_closed_without_header(
    gateway_trace_client: TestClient,
) -> None:
    """缺头时消费方 fail-closed，MUST NOT 回退任何虚假默认值。"""
    assert gateway_trace_client.get("/require-gateway-id").status_code == 500

    ok = gateway_trace_client.get(
        "/require-gateway-id",
        headers={GATEWAY_ID_HEADER: "gateway_0123456789abcdef0123456789abcdef"},
    )
    assert ok.status_code == 200
    assert ok.json() == {"gateway_id": "gateway_0123456789abcdef0123456789abcdef"}


def test_gateway_id_does_not_leak_across_requests(
    gateway_trace_client: TestClient,
) -> None:
    """按请求注入而非进程级单例：后一个请求不得继承前一个请求的绑定。"""
    first = gateway_trace_client.get(
        "/gateway-id",
        headers={GATEWAY_ID_HEADER: "gateway_11111111111111111111111111111111"},
    )
    assert first.json()["data"]["gateway_id"] == "gateway_11111111111111111111111111111111"

    second = gateway_trace_client.get("/gateway-id")
    assert second.json()["data"]["gateway_id"] is None


@pytest.mark.parametrize("gateway_id", [
    "local", "8014", "127.0.0.1:8014", "localhost", "gateway_abc",
    "gateway_" + "a" * 31, "gateway_" + "g" * 32, "gateway_" + "A" * 32,
    "channel_epoch_1",
])
def test_gateway_identity_consumers_reject_invalid_header(
    gateway_trace_client: TestClient,
    gateway_id: str,
) -> None:
    for path in ("/gateway-id", "/require-gateway-id"):
        response = gateway_trace_client.get(
            path,
            headers={
                GATEWAY_ID_HEADER: gateway_id,
                "X-Request-ID": "invalid-gateway",
            },
        )
        assert response.status_code == 500
        assert response.json()["message"] == ("请求处理失败: stage=http_request, error=ValueError, reason="
            + f"非法 gateway_id（要求 gateway_<32位小写hex>）: {gateway_id!r}")
        assert response.headers["X-Request-ID"] == response.json()["request_id"] == "invalid-gateway"
    assert get_current_gateway_id() is None


@pytest.mark.asyncio
async def test_cancelled_request_resets_trace_contextvars() -> None:
    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/cancel",
        "raw_path": b"/cancel",
        "query_string": b"",
        "headers": [
            (b"x-request-id", b"req_cancel"),
            (GATEWAY_ID_HEADER.lower().encode(), b"gateway_cccccccccccccccccccccccccccccccc"),
            (b"x-backyard-navigation-actor", b"actor_cancel"),
        ],
        "client": ("127.0.0.1", 1234),
        "server": ("127.0.0.1", 80),
    }

    async def app(_: Scope, __: Receive, ___: Send) -> None:
        assert get_current_request_id() == "req_cancel"
        assert get_current_gateway_id() == "gateway_cccccccccccccccccccccccccccccccc"
        assert get_current_navigation_actor() == "actor_cancel"
        raise asyncio.CancelledError("请求取消")

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_: Message) -> None:
        raise AssertionError("取消的请求不应发送响应")

    with pytest.raises(asyncio.CancelledError, match="请求取消"):
        await TraceMiddleware(app)(scope, receive, send)

    assert get_current_request_id() is None
    assert get_current_gateway_id() is None
    assert get_current_navigation_actor() is None


@pytest.mark.asyncio
async def test_stream_chunk_is_forwarded_and_started_response_error_propagates(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.ERROR, logger="app.core.trace_middleware")
    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/events",
        "raw_path": b"/events",
        "query_string": b"",
        "headers": [(b"x-request-id", b"req_stream")],
        "client": ("127.0.0.1", 1234),
        "server": ("127.0.0.1", 80),
    }
    first_chunk_sent = asyncio.Event()
    release_app = asyncio.Event()
    messages: list[Message] = []

    async def app(_: Scope, __: Receive, send: Send) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await send(
            {"type": "http.response.body", "body": b"data: first\n\n", "more_body": True}
        )
        first_chunk_sent.set()
        await release_app.wait()
        raise RuntimeError("流式响应开始后失败")

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        messages.append(message)

    task = asyncio.create_task(TraceMiddleware(app)(scope, receive, send))
    try:
        await asyncio.wait_for(first_chunk_sent.wait(), timeout=1)
        assert [message["type"] for message in messages] == [
            "http.response.start",
            "http.response.body",
        ]
        assert dict(messages[0]["headers"])[b"x-request-id"] == b"req_stream"
        assert messages[1]["body"] == b"data: first\n\n"
        release_app.set()
        with pytest.raises(RuntimeError, match="流式响应开始后失败"):
            await task
        diagnostic = next(record.getMessage() for record in caplog.records
                          if "request_id=req_stream" in record.getMessage())
        assert "response_started=true" in diagnostic and "status=200" in diagnostic
        assert "流式响应开始后失败" in diagnostic
        assert all(record.exc_info is None for record in caplog.records)
    finally:
        release_app.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_non_http_scope_is_passed_through() -> None:
    scope: Scope = {"type": "lifespan", "asgi": {"version": "3.0"}}
    downstream_scopes: list[Scope] = []
    messages: list[Message] = []

    async def app(scope: Scope, _: Receive, send: Send) -> None:
        downstream_scopes.append(scope)
        await send({"type": "lifespan.startup.complete"})

    async def receive() -> Message:
        return {"type": "lifespan.startup"}

    async def send(message: Message) -> None:
        messages.append(message)

    await TraceMiddleware(app)(scope, receive, send)

    assert len(downstream_scopes) == 1
    assert downstream_scopes[0] is scope
    assert messages == [{"type": "lifespan.startup.complete"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("native_location", ["/private/http-failure", r"C:\private\http-failure", r"\\server\private\http-failure"])
@pytest.mark.parametrize("error_type", [RuntimeError, OSError])
@pytest.mark.parametrize("sink_fails", [False, True])
@pytest.mark.parametrize("response_started", [False, True])
async def test_http_failure_keeps_native_diagnostics_and_original_stream_identity(
    native_location: str, error_type: type[RuntimeError | OSError],
    sink_fails: bool, response_started: bool,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    failure = OSError(5, "request failed", native_location) if error_type is OSError else RuntimeError(f"request failed: {native_location}")
    cause = ValueError(f"source failed: {native_location}")
    failure.__cause__ = cause
    failure.add_note(f"cleanup failed: {native_location}")
    sink = OSError(28, "diagnostic sink failed", native_location)
    if sink_fails:
        def reject_log(*_args: object, **_kwargs: object) -> None:
            raise sink

        monkeypatch.setattr(failures.logger, "error", reject_log)
    scope: Scope = {
        "type": "http", "method": "GET", "path": "/http-failure", "raw_path": b"/http-failure",
        "scheme": "http", "query_string": b"", "server": ("127.0.0.1", 80),
        "headers": [(b"x-request-id", b"req_failure"), (b"x-backyard-navigation-actor", b"actor_failure"),
                    (GATEWAY_ID_HEADER.lower().encode(), b"gateway_cccccccccccccccccccccccccccc")],
    }
    messages: list[Message] = []
    fail_request = True

    async def app(_: Scope, __: Receive, send: Send) -> None:
        assert get_current_request_id() == "req_failure"
        assert get_current_navigation_actor() == "actor_failure"
        if response_started or not fail_request:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"first chunk", "more_body": fail_request})
        if fail_request:
            raise failure

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        messages.append(message)

    middleware = TraceMiddleware(app)
    if response_started:
        with pytest.raises(error_type) as caught:
            await middleware(scope, receive, send)
        assert caught.value is failure and caught.value.__cause__ is cause
        assert len(messages) == 2 and messages[1]["body"] == b"first chunk"
        assert messages[0]["status"] == 200 and messages[1]["more_body"] is True
    else:
        await middleware(scope, receive, send)
        body = json.loads(b"".join(message["body"] for message in messages if message["type"] == "http.response.body"))
        expected = "请求处理失败: stage=http_request, error=" + error_type.__name__
        if error_type is OSError:
            expected += ", errno=5"
        expected += ", reason=" + str(failure)
        if sink_fails:
            expected += ", diagnostic_sink_error=OSError"
        assert messages[0]["status"] == 500
        assert body == {"code": 500, "message": expected, "data": None, "request_id": "req_failure"}
    assert (b"x-request-id", b"req_failure") in messages[0]["headers"]
    assert get_current_request_id() is get_current_gateway_id() is get_current_navigation_actor() is None
    if sink_fails:
        assert any(str(sink) in note for note in failure.__notes__)
    else:
        assert all(record.exc_info is None for record in caplog.records)
        assert str(failure) in caplog.text
        assert str(cause) in caplog.text and f"cleanup failed: {native_location}" in caplog.text
    fail_request = False
    messages.clear()
    await middleware(scope, receive, send)
    assert messages[0]["status"] == 200 and messages[1]["more_body"] is False
    assert get_current_request_id() is get_current_gateway_id() is get_current_navigation_actor() is None
