"""共享 WebSocket 复用原 API 的流响应，不拥有业务事件和恢复游标。"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from itertools import count
from urllib.parse import urlsplit

import httpx
from backyard_plugin_sdk.failures import public_error
from backyard_plugin_sdk.http import get_request_id
from backyard_plugin_sdk.lifecycle import LifetimeScope, run_cleanup_shielded
from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import ValidationError
from starlette.types import Message

from app.core.failures import report_failure
from app.gateway.auth import verify_gateway_token
from app.gateway.protocol.proxy import (
    is_plugin_observation_stream,
    is_realtime_subscription_path,
)
from app.protocol.gateway_http import (
    ENTRY_GATEWAY_ID_HEADER,
    GATEWAY_READ_DEADLINE_HEADER,
    GATEWAY_REGISTRATION_ID_HEADER,
)
from app.protocol.realtime import (
    PLUGIN_REALTIME_MAX_LINE_BYTES,
    REALTIME_ERROR_EVENT,
    REALTIME_MAX_CONNECTION_BYTES,
    REALTIME_MAX_CONTROL_BYTES,
    REALTIME_MAX_ERROR_BYTES,
    REALTIME_MAX_LINE_BYTES,
    REALTIME_MAX_SUBSCRIPTIONS,
    REALTIME_STALL_SECONDS,
    RealtimeLines,
    realtime_frame,
)
from app.schemas.gateway.realtime import RealtimeRequest

router = APIRouter()
logger = logging.getLogger(__name__)
_ROUTING_HEADERS = {
    "x-backyard-target-gateway-id", "x-backyard-workspace-id", "x-backyard-gateway-connection-id", "last-event-id",
    ENTRY_GATEWAY_ID_HEADER.lower(), GATEWAY_REGISTRATION_ID_HEADER.lower(), GATEWAY_READ_DEADLINE_HEADER.lower(),
}
_WINDOW_BYTES = 1024 * 1024


class _DeliveryError(Exception):
    """响应已进入 ASGI 发送阶段，错误只结算逻辑订阅。"""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class _ConnectionBudget:
    occupied: int = 0


@dataclass
class _Subscription:
    budget: _ConnectionBudget
    task: asyncio.Future[object] | None = None
    occupied: int = 0
    in_flight: int = 0
    handshake_id: int | None = None
    admitted: asyncio.Event = field(default_factory=asyncio.Event)
    changed: asyncio.Event = field(default_factory=asyncio.Event)

    def charge(self, size: int) -> None:
        if self.budget.occupied + size > REALTIME_MAX_CONNECTION_BYTES:
            raise _DeliveryError(503, "实时连接待发预算已满")
        self.budget.occupied += size
        self.occupied += size

    def release(self, size: int) -> None:
        self.budget.occupied -= size
        self.occupied -= size

    async def wait_for_window(self, size: int) -> None:
        async with asyncio.timeout(REALTIME_STALL_SECONDS):
            while self.in_flight > max(0, _WINDOW_BYTES - size):
                self.changed.clear()
                await self.changed.wait()

    def acknowledge(self, size: int) -> None:
        if size > self.in_flight:
            raise ValueError("实时订阅确认超过实际已发送字节数")
        self.in_flight -= size
        self.release(size)
        self.changed.set()


def _request_scope(websocket: WebSocket, command: RealtimeRequest, token: str) -> dict:
    target = urlsplit(command.path or "")
    method = command.method or "GET"
    if target.scheme or target.netloc or target.fragment or not is_realtime_subscription_path(method, target.path):
        raise ValueError("未登记的实时订阅入口")
    if method == "GET" and command.body:
        raise ValueError("实时 GET 订阅不接受请求正文")
    headers = {key.lower(): value for key, value in command.headers.items()}
    if not headers.keys() <= _ROUTING_HEADERS:
        raise ValueError("实时订阅只接受目标路由与游标请求头")
    headers.update({"x-local-token": token, "accept": "application/x-ndjson", "content-type": "application/json"})
    # 来源只能由实际连接提供，订阅命令不能代填浏览器身份。
    for key in ("host", "origin", "sec-fetch-site"):
        if key in websocket.headers:
            headers[key] = websocket.headers[key]
    # 每个逻辑请求重新经过原 TraceMiddleware，由它生成唯一请求身份。
    return {**websocket.scope, "type": "http", "method": method, "scheme": "https" if websocket.url.scheme == "wss" else "http",
            "path": target.path, "raw_path": target.path.encode(), "query_string": target.query.encode(),
            "headers": [(name.encode(), value.encode("latin-1")) for name, value in headers.items()],
            "state": {},
            "asgi": {"version": "3.0", "spec_version": "2.3"}}


@router.websocket("/api/gateway/realtime")
async def realtime(websocket: WebSocket) -> None:
    # 凭据由首个控制帧传递，不能进入 URL、浏览器历史或代理访问日志。
    if websocket.headers.get("sec-fetch-site") not in {None, "same-origin", "same-site"}:
        await websocket.close(code=1008, reason="same_site_required")
        return
    await websocket.accept()
    subscription_scope: LifetimeScope = websocket.app.state.realtime_subscriptions
    subscriptions: dict[int, _Subscription] = {}
    budget = _ConnectionBudget()
    handshakes = count(1)
    send_lock = asyncio.Lock()
    connection = asyncio.current_task()
    assert connection is not None
    closing = False
    transport_disconnected = object()

    async def close_connection(code: int, reason: str) -> None:
        nonlocal closing
        async with send_lock:
            # 先关出站准入，避免原订阅在 ASGI close 发出后再发送事件。
            closing = True
            await websocket.close(code=code, reason=reason)

    async def send_text(text: str, before_write=None) -> None:
        nonlocal closing
        async with send_lock:
            if closing:
                raise asyncio.CancelledError
            if before_write is not None:
                before_write()
            try:
                async with asyncio.timeout(REALTIME_STALL_SECONDS):
                    await websocket.send_text(text)
            except (WebSocketDisconnect, RuntimeError) as error:
                # Uvicorn 的 legacy websockets transport 在读端先见到关闭时不会抛出 OSError。
                if isinstance(error, RuntimeError) and str(error) != (
                    "Unexpected ASGI message 'websocket.send', after sending 'websocket.close' "
                    "or response already completed."
                ):
                    raise
                closing = True
                if asyncio.current_task() is not connection:
                    connection.cancel(transport_disconnected)
                raise asyncio.CancelledError(transport_disconnected) from error
            except TimeoutError:
                connection.cancel()
                raise

    async def send(value: dict) -> None:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if len(text.encode()) > REALTIME_MAX_CONTROL_BYTES:
            raise ValueError("实时订阅控制帧超出字节预算")
        await send_text(text)

    async def receive_command() -> RealtimeRequest:
        payload = await websocket.receive_text()
        if len(payload.encode()) > REALTIME_MAX_CONTROL_BYTES:
            raise ValueError("实时连接收到超出字节预算的控制帧")
        return RealtimeRequest.model_validate_json(payload)

    async def stream(identity: int, command: RealtimeRequest, state: _Subscription, token: str) -> None:
        request_id = None
        try:
            scope = _request_scope(websocket, command, token)
            sent_body = False

            @asynccontextmanager
            async def suspend_handshake():
                # 逻辑订阅一直保留。恢复后等客户端重新分配握手名额，才允许申请上游租约。
                generation = next(handshakes)
                frame = {"subscription_id": identity, "handshake_id": generation}
                await send({"type": "waiting", **frame})
                yield
                state.admitted.clear()
                state.handshake_id = generation
                try:
                    await send({"type": "resume", **frame})
                    await state.admitted.wait()
                finally:
                    state.handshake_id = None

            scope["suspend_handshake"] = suspend_handshake

            async def receive() -> Message:
                nonlocal sent_body
                if not sent_body:
                    sent_body = True
                    return {"type": "http.request", "body": (command.body or "").encode(), "more_body": False}
                await asyncio.Future()
                raise AssertionError("不可达")

            response_headers: dict = {}
            status = 0
            lines = RealtimeLines(PLUGIN_REALTIME_MAX_LINE_BYTES if is_plugin_observation_stream(
                scope["method"], scope["path"],
            ) else REALTIME_MAX_LINE_BYTES)
            error_body = bytearray()

            async def forward(message: Message) -> None:
                nonlocal request_id, response_headers, status
                if message["type"] == "http.response.start":
                    scope.pop("suspend_handshake", None)
                    headers = {key.decode(): value.decode("latin-1") for key, value in message.get("headers", [])}
                    request_id = headers.get("x-request-id")
                    status = message["status"]
                    response_headers = {"type": "headers", "subscription_id": identity, "status": status, "headers": headers}
                    if 200 <= status < 300:
                        if headers.get("content-type", "").split(";", 1)[0] != "application/x-ndjson":
                            raise ValueError("实时订阅源必须返回 application/x-ndjson")
                        await send(response_headers)
                elif message["type"] == "http.response.body":
                    body = message.get("body", b"")
                    if not 200 <= status < 300:
                        if len(error_body) + len(body) > REALTIME_MAX_ERROR_BYTES:
                            raise ValueError("实时订阅错误正文超出字节预算")
                        state.charge(len(body))
                        error_body.extend(body)
                        return
                    buffered = lines.buffered_bytes
                    state.charge(len(body))
                    try:
                        for line in lines.feed(body):
                            frame = realtime_frame(line)
                            if frame.get("event") == REALTIME_ERROR_EVENT:
                                detail = frame.get("data")
                                if (not isinstance(detail, dict) or detail.get("status") not in (403, 422, 503, 504)
                                        or not isinstance(detail.get("message"), str)):
                                    raise ValueError("实时订阅源返回无效终止状态")
                                raise _DeliveryError(detail["status"], detail["message"])
                            frame["subscription_id"] = identity
                            text = json.dumps(frame, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                            size = len(text.encode("utf-8"))
                            del frame, line
                            state.charge(size)
                            written = False

                            def sending(size: int = size) -> None:
                                nonlocal written
                                written = True
                                state.in_flight += size

                            try:
                                await state.wait_for_window(size)
                                await send_text(text, sending)
                            finally:
                                if not written:
                                    state.release(size)
                            del text
                            await asyncio.sleep(0)
                    finally:
                        retained = lines.buffered_bytes - buffered
                        state.release(len(body) - retained)

            await websocket.app(scope, receive, forward)
            lines.finish()
            if not 200 <= status < 300:
                await send({**response_headers, "error_body": error_body.decode("utf-8")})
            await send({"type": "end", "subscription_id": identity})
        except Exception as error:  # noqa: BLE001 — 原订阅异常交付后结束本流，不中断兄弟订阅。
            detail = public_error(error, stage="realtime-subscription", secrets=(token,))
            report_failure(error, detail=f"实时订阅失败: subscription={identity} request_id={request_id}",
                           diagnostic_logger=logger, secrets=(token,))
            # 上游响应体断开保留传输失败归属；领域及 NDJSON 校验异常仍按原失败交付。
            status = (error.status if isinstance(error, _DeliveryError) else
                      error.status_code if isinstance(error, HTTPException) else
                      504 if isinstance(error, (httpx.ReadTimeout, TimeoutError)) else
                      502 if isinstance(error, (httpx.ReadError, httpx.RemoteProtocolError)) else
                      422 if isinstance(error, ValueError) else 500)
            await send({"type": "error", "subscription_id": identity, "status": status, "message": detail["message"],
                        "detail": detail, "path": command.path, "request_id": request_id})

    async def serve() -> None:
        async with asyncio.timeout(15):
            auth = await receive_command()
        if auth.type != "auth":
            raise ValueError("实时连接首帧必须认证")
        token = verify_gateway_token(auth.token)
        await send({"type": "ready", "request_id": get_request_id(websocket)})
        while True:
            command = await receive_command()
            if command.subscription_id is None:
                raise ValueError("实时订阅缺少 subscription_id")
            identity = command.subscription_id
            if command.type == "subscribe":
                if subscription_scope.state != "open":
                    await close_connection(1012, "gateway_shutdown")
                    return
                if identity in subscriptions:
                    raise ValueError("实时订阅 ID 重复")
                if len(subscriptions) >= REALTIME_MAX_SUBSCRIPTIONS:
                    await send({"type": "error", "subscription_id": identity, "status": 429,
                                "message": f"实时连接的逻辑订阅已达上限（{REALTIME_MAX_SUBSCRIPTIONS}）"})
                    continue
                state = _Subscription(budget)
                subscriptions[identity] = state
                # Gateway 先关闭这些观察流，再关闭 Backend；仍等待原代理释放上游响应与路由租约。
                state.task = subscription_scope.start_task(
                    partial(stream, identity, command, state, token), label=f"subscription:{identity}",
                )
                # task 可能尚未开始就被取消，不能只依赖 stream 的 finally 回收登记。
                def retired(_task, identity=identity, state=state):
                    state.release(state.occupied)
                    subscriptions.pop(identity, None)
                state.task.add_done_callback(retired)
            elif command.type == "resume":
                state = subscriptions.get(identity)
                if state and command.handshake_id is not None and command.handshake_id == state.handshake_id:
                    state.admitted.set()
            elif command.type == "unsubscribe":
                state = subscriptions.get(identity)
                if state is not None and state.task is not None:
                    state.task.cancel()
                    # 原 task 完成后才释放登记；不能阻塞其它订阅的控制帧。
            elif command.type == "ack":
                state = subscriptions.get(identity)
                if state is not None:
                    if command.consumed_bytes is None:
                        raise ValueError("实时订阅确认缺少 consumed_bytes")
                    state.acknowledge(command.consumed_bytes)
            else:
                raise ValueError("实时连接不能重复认证")
    try:
        try:
            await serve()
        except (HTTPException, ValidationError, ValueError, TimeoutError) as error:
            detail = public_error(error, stage="realtime-connection")
            await send({"type": "error", "status": error.status_code if isinstance(error, HTTPException) else 400,
                        "message": detail["message"], "detail": detail, "request_id": get_request_id(websocket)})
            await close_connection(1008, "realtime_protocol_error")
    except WebSocketDisconnect:
        pass
    except asyncio.CancelledError as error:
        if error.args != (transport_disconnected,):
            raise
    finally:
        closing = True
        tasks = [state.task for state in subscriptions.values() if state.task is not None]
        for task in tasks:
            task.cancel()
        async def settle() -> None:
            await asyncio.gather(*tasks, return_exceptions=True)
        await run_cleanup_shielded(settle)
