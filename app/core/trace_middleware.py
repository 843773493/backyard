import json
import logging
import time
from collections.abc import Callable
from uuid import UUID

from backyard_plugin_sdk.http import get_request_id
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.execution_identity import (
    reset_current_gateway_id,
    reset_current_navigation_actor,
    set_current_gateway_id,
    set_current_navigation_actor,
)
from app.core.failures import (
    HTTP_FAILURE_HEADER,
    failure_detail,
    http_failure_context,
    public_failure_message,
)
from app.core.identifier import create_uuid_hex
from app.protocol.gateway_http import GATEWAY_ID_HEADER, NAVIGATION_ACTOR_HEADER

logger = logging.getLogger(__name__)


def http_failure_headers(request: HTTPConnection, error: BaseException | None = None) -> dict[str, str]:
    """只在失败时组装来源；不读取身份文件、不复制凭据、URL 或原异常正文。"""
    # HTTP 头不区分大小写；已有来源由原响应传回，避免两份 JSON 合并成非法头部。
    if any(name.lower() == HTTP_FAILURE_HEADER.lower() for name in (getattr(error, "headers", None) or {})):
        return {}
    context = http_failure_context(error)
    context.setdefault("stage", "http_request")
    if error is not None:
        context.setdefault("error_type", type(error).__name__)
    source = {"component": request.scope["state"].get("http_component", "http_service")}
    state = getattr(request.scope.get("app"), "state", None)
    if source["component"] == "gateway":
        registry = getattr(state, "registry", None)
        if registry is not None:
            source["gateway_id"] = registry.gateway_id
    elif source["component"] == "workspace_backend":
        backend_id = getattr(state, "backend_id", None)
        if backend_id is not None:
            source["backend_id"] = backend_id
        registry = getattr(state, "workspace_container_registry", None)
        workspace_id = request.headers.get("X-Backyard-Workspace-Id")
        if registry is not None and workspace_id is not None and workspace_id in registry.workspace_ids:
            source["workspace_id"] = workspace_id
    context.setdefault("source", source)
    return {HTTP_FAILURE_HEADER: json.dumps(context, separators=(",", ":"))}


def http_error_response(request: Request, error: HTTPException) -> JSONResponse:
    """保留协议响应头，错误正文与响应头只承认入口绑定的请求身份。"""
    request_id = get_request_id(request)
    headers = {key: value for key, value in (error.headers or {}).items() if key.lower() != "x-request-id"}
    return JSONResponse(
        status_code=error.status_code,
        headers={**http_failure_headers(request, error), **headers, "X-Request-ID": request_id},
        content={"detail": error.detail, "request_id": request_id},
    )


class TraceMiddleware:
    """
    Middleware for request tracing and performance logging.
    
    Adds:
    - Unique request ID for tracing across services
    - Request execution timing
    - Structured logging for all requests
    - Trace headers propagation
    """
    
    def __init__(self, app: ASGIApp, *,
                 component: str = "http_service",
                 on_request_complete: Callable[[Scope, int, float, bool], None] | None = None) -> None:
        self.app = app
        self.component = component
        self.on_request_complete = on_request_complete

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive=receive) if scope["type"] == "http" else HTTPConnection(scope)
        incoming_request_id = request.headers.get("X-Request-ID", "").strip()
        request_id = incoming_request_id or str(UUID(create_uuid_hex(namespace="req")))
        start_time = time.perf_counter()

        incoming_gateway_id = request.headers.get(GATEWAY_ID_HEADER, "").strip()
        gateway_id_token = set_current_gateway_id(incoming_gateway_id or None)
        incoming_navigation_actor = request.headers.get(
            NAVIGATION_ACTOR_HEADER, ""
        ).strip()
        navigation_actor_token = set_current_navigation_actor(
            incoming_navigation_actor or None
        )

        # Attach trace info to request state
        request.state.request_id = request_id
        request.state.http_component = self.component
        request.state.start_time = start_time
        # 同时绑定到请求级 ContextVar：后台 job 创建点在请求作用域内读取该值，
        # 显式随 job 携带，避免下游补造第二个 request ID。
        request_id_token = set_current_request_id(request_id)

        if scope["type"] == "websocket":
            async def websocket_send(message: Message) -> None:
                if message["type"] == "websocket.accept":
                    headers = [(name, value) for name, value in message.get("headers", [])
                               if name.lower() != b"x-request-id"]
                    headers.append((b"x-request-id", request_id.encode("latin-1")))
                    message = {**message, "headers": headers}
                await send(message)

            try:
                await self.app(scope, receive, websocket_send)
            finally:
                reset_current_request_id(request_id_token)
                reset_current_navigation_actor(navigation_actor_token)
                reset_current_gateway_id(gateway_id_token)
            return

        assert isinstance(request, Request)

        response_started = False
        response_status = 500
        failed = False
        completed = False

        async def traced_send(message: Message) -> None:
            nonlocal response_started, response_status
            if message["type"] == "http.response.start":
                response_started = True
                response_status = int(message["status"])
                headers = [
                    (name, value)
                    for name, value in message.get("headers", [])
                    if name.lower() != b"x-request-id"
                ]
                headers.append((b"x-request-id", request_id.encode("latin-1")))
                if response_status >= 400 and not any(name.lower() == HTTP_FAILURE_HEADER.lower().encode() for name, _ in headers):
                    headers.extend((name.lower().encode(), value.encode("ascii"))
                                   for name, value in http_failure_headers(request).items())
                message = {**message, "headers": headers}
            await send(message)

        try:
            # 直接调用 ASGI 入口，保留取消、已开始响应后的错误和流式响应原有语义。
            await self.app(scope, receive, traced_send)
            if not response_started:
                raise RuntimeError("No response returned.")
            completed = True
        except Exception as error:
            failed = True
            duration = time.perf_counter() - start_time
            # 请求位置与原notes只留诊断；日志失败也不能替换原流异常或阻止500结算。
            error.add_note(
                f"[TRACE] method={request.method} path={request.url.path} status={response_status} "
                f"duration={duration:.4f}s request_id={request_id} response_started={str(response_started).lower()}"
            )
            message = public_failure_message(error)
            if message is None:
                message = failure_detail(
                    error, stage="http_response_stream" if response_started else "http_request", label="请求处理失败",
                    secrets=(request.headers["X-Local-Token"],) if "X-Local-Token" in request.headers else (),
                )
            if response_started:
                raise
            status_code = http_failure_context(error).get("status_code", 500)
            response = JSONResponse(
                status_code=status_code,
                headers={"X-Request-ID": request_id, **http_failure_headers(request, error)},
                content={
                    "code": status_code,
                    "message": message,
                    "data": None,
                    "request_id": request_id,
                },
            )
            await response(scope, receive, traced_send)
            return
        finally:
            duration = time.perf_counter() - start_time
            reset_current_request_id(request_id_token)
            reset_current_navigation_actor(navigation_actor_token)
            reset_current_gateway_id(gateway_id_token)
            if self.on_request_complete is not None:
                self.on_request_complete(scope, response_status, duration * 1000,
                                         failed or not completed or response_status >= 400)

        logger.debug(
            "[TRACE] method=%s path=%s status=%s duration=%.4fs request_id=%s",
            request.method,
            request.url.path,
            response_status,
            duration,
            request_id,
        )
