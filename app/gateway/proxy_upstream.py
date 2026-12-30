"""Gateway 上游请求的统一发送入口。

Gateway 的两个 httpx 客户端都不设读取超时：NDJSON 事件与有限 SSE 必须能占用到工作区后端的连接。
响应头不属于流式传输，上游接受 TCP 后永不回写时浏览器请求会永久挂起，同时上游
连接与代理任务一起泄漏。工作区 API 与辅助服务代理共用这里的同一份响应头上限。

代理的两条边界也共用这里：上游 URL 的组装（必须留在目标前缀内）与上游响应在
客户端取消下的释放。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from contextlib import aclosing
from urllib.parse import unquote, urlsplit, urlunsplit

import backyard_plugin_sdk.lifecycle as _sdk_lifecycle
import httpx
from fastapi import HTTPException, WebSocket
from starlette.background import BackgroundTask
from starlette.responses import ContentStream, StreamingResponse
from starlette.types import Receive, Scope, Send
from websockets.asyncio.client import ClientConnection

from app.core.async_channel import close_channel
from app.core.failures import HTTP_FAILURE_HEADER, mark_http_failure
from app.core.identifier import validate_gateway_id
from app.core.search_deadline import bounded_seconds
from app.protocol.event_stream import encode_event
from app.protocol.gateway_http import (
    DISPATCH_STAGE_HEADER,
    ENTRY_GATEWAY_ID_HEADER,
    GATEWAY_READ_DEADLINE_HEADER,
    GATEWAY_REGISTRATION_ID_HEADER,
    TARGET_GATEWAY_ID_HEADER,
)
from app.protocol.realtime import (
    REALTIME_ERROR_EVENT,
    REALTIME_MAX_ERROR_BYTES,
    REALTIME_MAX_LINE_BYTES,
    REALTIME_STALL_SECONDS,
    RealtimeLines,
    realtime_frame,
)

__all__ = [
    "GATEWAY_PROXY_DROPPED_HEADERS",
    "UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS",
    "ProxyStreamingResponse",
    "UpstreamResponseBody",
    "build_upstream_url",
    "build_upstream_websocket_url",
    "close_upstream_response",
    "filter_hop_by_hop_headers",
    "load_proxy_gateway_id",
    "parse_target_gateway_id",
    "relay_websocket_client_to_upstream",
    "relay_websocket_upstream_to_client",
    "send_upstream_request",
]

UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS = 60.0

# httpx 按 RFC 3986 解析 path 组件：`#` 之后算 fragment、`?` 之后算 query，两者都
# 不能出现在 path 里，ASCII 控制字符同样非法。uvicorn 只对请求行解码一层，因此
# 文件名里的 `#`/`?`（客户端编码成 %23/%3F 发送）到达代理时已是字面量形态，必须
# 在这里重新编码，否则 httpx 抛 InvalidURL，合法文件名被代理解析成 500。
_PATH_COMPONENT_DELIMITER_ESCAPES = str.maketrans(
    {
        "#": "%23",
        "?": "%3F",
        **{chr(code): f"%{code:02X}" for code in range(0x20)},
        "\x7f": "%7F",
    }
)

# 代理两端（工作区 API 与辅助服务）必须剔除同一组逐跳头部，否则上游的
# 连接管理头部会漂到浏览器侧或被转发回上游。集合与过滤函数只此一份。
#
# 逐跳头部的完整定义有两部分，缺一不可：RFC 7230 6.1 的固定清单，以及由
# Connection 头部逐个点名的字段（Connection 值为 X-Internal 时，X-Internal
# 也是这条连接专属的）。只剔固定清单会让「被点名」的字段原样漂到对端；上游
# 用它标注内部/私有头部时会直接泄漏给浏览器。固定清单里的名字取 RFC 7230 的
# 规范拼写：Trailer（RFC 2616 的 Trailers 是历史拼写，不是真实头部名）。
HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)

# 工作区 API 代理与辅助服务代理都要剥离的 Gateway 凭据与目标选择头部。它们绝不
# 能透传给上游，否则客户端可以伪造工作区选择或把本地凭据漂到被代理服务。集合与
# 逐跳头部一样只此一份，避免两条代理各写一份而漏掉其中一个。
#
# ``x-backyard-gateway-id`` 与 ``x-backyard-navigation-actor`` 也在此列：二者均由
# Gateway 在完成本跳认证后按请求注入权威值。先剥离同名入站头，才能保证客户端与
# federation 对端都不能替当前 Gateway 伪造目标工作区的幂等身份。
GATEWAY_PROXY_DROPPED_HEADERS = frozenset(
    {
        "x-backyard-resource-owner",
        "host",
        "x-request-id",
        "x-local-token",
        "x-backyard-federation-token",
        "x-backyard-workspace-id",
        "x-backyard-gateway-id",
        "x-backyard-target-gateway-id",
        "x-backyard-gateway-connection-id",
        DISPATCH_STAGE_HEADER.lower(),
        GATEWAY_READ_DEADLINE_HEADER.lower(),
        GATEWAY_REGISTRATION_ID_HEADER.lower(),
        ENTRY_GATEWAY_ID_HEADER.lower(),
        "x-backyard-navigation-actor",
        "x-backyard-extension-client-id",
        HTTP_FAILURE_HEADER.lower(),
    }
)


def parse_target_gateway_id(value: str | None) -> str | None:
    """目标归属与本跳发送方身份分离，非法显式值不能退回活动工作区。"""
    if value is None:
        return None
    try:
        return validate_gateway_id(value)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


def load_proxy_gateway_id() -> str:
    """读取本机 Gateway 的稳定身份，作为按请求注入的权威 gateway_id。

    取值来源是 ``${BACKYARD_HOME}/gateway/identity.json`` 的
    ``load_or_create_gateway_id``（``gateway_<32hex>``），MUST NOT 用 host:port、
    监听端口或任何瞬时通道标识（channel instance/epoch/route）。
    """
    from app.core.path_utils import get_gateway_root
    from app.gateway.credentials import load_or_create_gateway_id

    return load_or_create_gateway_id(get_gateway_root() / "identity.json")


def filter_hop_by_hop_headers(
    headers: Iterable[tuple[str, str]],
) -> dict[str, str]:
    """按 RFC 7230 剔除逐跳头部，保留其余头部的原样顺序。

    逐跳头部 = 固定清单里的名字并上 Connection 头部点名的名字。点名的名字要
    按大小写不敏感比较，且可能出现在任意一条 Connection 里；因此先扫出全部
    Connection 值中的逗号分隔 token，再连同固定清单一并过滤。
    """
    normalized = list(headers)
    nominated: set[str] = set()
    for key, value in normalized:
        if key.lower() != "connection":
            continue
        nominated.update(
            token.strip().lower() for token in value.split(",") if token.strip()
        )
    return {
        key: value
        for key, value in normalized
        if key.lower() not in HOP_BY_HOP_HEADERS
        and key.lower() not in nominated
    }


async def send_upstream_request(
    client: httpx.AsyncClient,
    request: httpx.Request,
    *,
    response_headers_timeout_seconds: float | None = None,
) -> httpx.Response:
    """发送上游请求，只约束响应头等待，不约束响应体的流式读取。

    超时由 :func:`asyncio.wait_for` 取消 ``send``；httpcore 在取消时会把该请求移出
    连接池并关闭已建立的上游连接，因此挂起的上游不会随代理任务一起泄漏。
    """

    timeout = UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS if response_headers_timeout_seconds is None else response_headers_timeout_seconds
    if (deadline := request.headers.get(GATEWAY_READ_DEADLINE_HEADER)) is not None:
        timeout = bounded_seconds(timeout, float(deadline), utc_now=time.time())
    try:
        if timeout <= 0:
            raise TimeoutError("上游请求派发前期限已耗尽")
        response = await asyncio.wait_for(client.send(request, stream=True), timeout=timeout)
    except (httpx.RequestError, TimeoutError) as error:
        target = {
            field: value for field, header in (
                ("gateway_id", TARGET_GATEWAY_ID_HEADER),
                ("workspace_id", "X-Backyard-Workspace-Id"),
            ) if (value := request.headers.get(header)) is not None
        }
        mark_http_failure(error, {
            "stage": "upstream_headers" if isinstance(error, TimeoutError) else "upstream_request",
            "error_type": type(error).__name__,
            "status_code": 504 if isinstance(error, TimeoutError) else 502,
            "target": target,
        })
        raise
    if response.is_error and HTTP_FAILURE_HEADER not in response.headers:
        # 外部服务可能只返回普通 HTTP 错误；未知来源不能被末端 Gateway 冒认。
        response.headers[HTTP_FAILURE_HEADER] = json.dumps({
            "source": {"component": "unknown_upstream"},
            "stage": "upstream_response",
        }, separators=(",", ":"))
    return response


async def close_upstream_response(
    response: httpx.Response,
    pending_tasks: list[asyncio.Task[object]],
    on_close: Callable[[], None] | None,
) -> None:
    """结算读取任务后关闭上游，再释放原代理引用。"""
    await asyncio.gather(*pending_tasks, return_exceptions=True)
    try:
        await response.aclose()
    finally:
        if on_close is not None:
            on_close()


class UpstreamResponseBody:
    """响应体与外层 ASGI 共同等待唯一清理任务，覆盖首次迭代前的取消。"""

    def __init__(
        self,
        response: httpx.Response,
        on_close: Callable[[], None] | None = None,
    ) -> None:
        self._response = response
        self._on_close = on_close
        self._close_task: asyncio.Task[None] | None = None

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async for chunk in self._response.aiter_bytes():
                yield chunk
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        if self._close_task is None:
            self._close_task = asyncio.create_task(
                close_upstream_response(self._response, [], self._on_close)
            )
        close_task = self._close_task
        await _sdk_lifecycle.run_cleanup_shielded(lambda: close_task)


async def budgeted_realtime_response(response: httpx.Response) -> httpx.Response:
    """已打开的流在每跳限制编码和拒绝正文；原响应仍由调用方结清。"""
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise HTTPException(422, "实时订阅上游返回了未经约定的内容编码")
    if response.is_success:
        return response
    body = bytearray()
    try:
        async with asyncio.timeout(REALTIME_STALL_SECONDS):
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > REALTIME_MAX_ERROR_BYTES:
                    raise HTTPException(422, "实时订阅错误正文超出字节预算")
                body.extend(chunk)
    except TimeoutError as error:
        raise HTTPException(504, "实时订阅错误正文读取超时") from error
    return httpx.Response(response.status_code, headers=response.headers, content=bytes(body))


async def forward_realtime_body(body: UpstreamResponseBody, *,
                                line_limit: int = REALTIME_MAX_LINE_BYTES) -> AsyncIterator[bytes]:
    """中继在交付前分帧，原目标的明确终止帧继续沿原流送出。"""
    lines = RealtimeLines(line_limit)
    try:
        async with aclosing(body.__aiter__()) as chunks:
            async for chunk in chunks:
                for line in lines.feed(chunk):
                    is_realtime_error = realtime_frame(line).get("event") == REALTIME_ERROR_EVENT
                    yield line + b"\n"
                    if is_realtime_error:
                        return
        lines.finish()
    except ValueError as error:
        yield encode_event(REALTIME_ERROR_EVENT, {"status": 422, "message": str(error)}).encode()
    except httpx.ReadTimeout:
        yield encode_event(REALTIME_ERROR_EVENT, {"status": 504, "message": "实时订阅上游停止交付"}).encode()


def validated_proxy_path(path: str) -> str:
    """分类与实际转发共用路径边界，在查询路由表之前就拒绝越界。"""
    decoded = path
    while True:
        next_decoded = unquote(decoded)
        if next_decoded == decoded:
            break
        decoded = next_decoded
    if ".." in decoded.split("/"):
        raise ValueError(
            "Gateway 代理路径归一后含 .. 点段: "
            f"path={path!r}, 归一结果={decoded!r}"
        )
    return decoded


def build_upstream_url(
    base_url: str,
    fixed_segments: tuple[str, ...],
    path: str,
) -> httpx.URL:
    """把代理路径拼到上游 base URL 的固定命名空间下，越界即响亮失败。

    越界有两条来源，必须一起堵住：

    1. uvicorn 把请求行里的 %2e%2e 解码成 ..，httpx 随后按 RFC 3986 折叠点段，
       于是 /api/v1/%2e%2e/%2e%2e/api/gateway/health 折叠出 /api/gateway/health。
    2. uvicorn 对请求行只解码一层，%252e%252e 会被解成字面量 %2e%2e；httpx 不再
       二次解码、也就不会折叠，前缀校验看见的仍是 /api/v1/%2e%2e/...，于是放行。
       但上游（工作区后端与辅助服务都是 uvicorn）会再解码一层并折叠点段，请求
       照样落到上游自身命名空间之外。

    第 2 条要求「判断归属之前先把百分号编码归一」。这里反复 unquote 到不动点：
    每轮 unquote 都把 %XX 三个字节换成单个字节，字节长度严格递减，所以最多
    len(path) 轮就到达不动点，不存在无限解码，也不依赖对输入的任何形状假设。

    为什么不改成「解码后仍含 % 就拒绝」：文件名里的字面量百分号会被编码成 %25
    （如 100%25.txt → 100%.txt），它解码后仍含 %，一律拒绝会误杀合法文件；而不
    动点法只看最终形状里是否真的出现 .. 点段。

    点段在解码过程中只增不减（unquote 只替换 %XX，不动字面量点），所以不动点形
    式是解码链上「点段最多」的一端；只要它没有 .. 点段，上游无论解几层都构造不
    出 ..，前缀校验因此成立。校验通过后仍按原始编码路径转发，保证 docs%2Fa.png
    这类「编码斜杠」路径的分段语义不被改写。
    """

    validated_proxy_path(path)
    base = httpx.URL(base_url)
    base_prefix = base.path.rstrip("/")
    namespace = "/".join(fixed_segments)
    head = f"{namespace}/" if namespace else ""
    url = base.copy_with(
        path=f"{base_prefix}/{head}{path.lstrip('/')}".translate(
            _PATH_COMPONENT_DELIMITER_ESCAPES
        )
    )
    allowed_prefix = f"{base_prefix}/{head}" if head else f"{base_prefix}/"
    if not url.path.startswith(allowed_prefix):
        raise ValueError(
            "Gateway 代理路径越出上游命名空间: "
            f"allowed_prefix={allowed_prefix!r}, path={path!r}, "
            f"规范化结果={url.path!r}"
        )
    return url


def build_upstream_websocket_url(base_url: str, path: str) -> str:
    """将目标 Gateway 的 HTTP(S) 地址转换为同一路径的 WS(S) 地址。"""
    parsed = urlsplit(base_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return urlunsplit((scheme, parsed.netloc, f"{parsed.path.rstrip('/')}/{path.lstrip('/')}", "", ""))


async def relay_websocket_client_to_upstream(
    websocket: WebSocket, upstream: ClientConnection,
) -> None:
    while True:
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            return
        if (text := message.get("text")) is not None:
            await upstream.send(text)
        elif (body := message.get("bytes")) is not None:
            await upstream.send(body)


async def relay_websocket_upstream_to_client(
    websocket: WebSocket, upstream: ClientConnection, *, send_timeout: float | None = None,
) -> None:
    try:
        async for message in upstream:
            send = websocket.send_text if isinstance(message, str) else websocket.send_bytes
            if send_timeout is None:
                await send(message)
                continue
            async with asyncio.timeout(send_timeout):
                await send(message)
    finally:
        if upstream.close_code is not None:
            # 保留原服务的撤权／握手失败语义；保留码不能作为wire关闭帧发送。
            code = 1011 if upstream.close_code in {1005, 1006, 1015} else upstream.close_code
            await close_channel(websocket, code=code, reason=upstream.close_reason)


class ProxyStreamingResponse(StreamingResponse):
    """发送被取消时也关闭上游迭代器，释放路由租约与反压中的连接。"""

    def __init__(self, content: ContentStream, status_code: int = 200, headers: Mapping[str, str] | None = None,
                 media_type: str | None = None, background: BackgroundTask | None = None,
                 *, stopped: asyncio.Event | None = None,
                 invalidation: Callable[[], Awaitable[bytes]] | None = None,
                 close: Callable[[], Awaitable[None]] | None = None) -> None:
        super().__init__(content, status_code=status_code, headers=headers, media_type=media_type, background=background)
        self._stopped = stopped
        self._invalidation = invalidation
        self._close = close

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            if self._stopped is None and self._invalidation is None:
                await super().__call__(scope, receive, send)
            else:
                serving = asyncio.current_task()
                assert serving is not None
                stop_token = object()
                error_frame = b""
                started = completed = False

                async def write(message) -> None:
                    nonlocal started, completed
                    async with asyncio.timeout(REALTIME_STALL_SECONDS):
                        await send(message)
                    started |= message["type"] == "http.response.start"
                    completed |= message["type"] == "http.response.body" and not message.get("more_body", False)

                async def watch() -> None:
                    nonlocal error_frame
                    if self._invalidation is not None:
                        error_frame = await self._invalidation()
                    else:
                        assert self._stopped is not None
                        await self._stopped.wait()
                        error_frame = encode_event(REALTIME_ERROR_EVENT, {
                            "status": 503, "message": "原 Gateway 路由已退役",
                        }).encode()
                    if not serving.cancelling():
                        serving.cancel(stop_token)

                watcher = asyncio.create_task(watch())
                try:
                    await super().__call__(scope, receive, write)
                except asyncio.CancelledError as error:
                    # 只结束本租约发起的关闭；外部取消沿原调用栈及原异常继续传播。
                    if error.args != (stop_token,):
                        raise
                    serving.uncancel()
                    if error_frame and not completed:
                        if not started:
                            await write({"type": "http.response.start", "status": self.status_code,
                                         "headers": self.raw_headers})
                        await write({"type": "http.response.body", "body": error_frame, "more_body": False})
                finally:
                    watcher.cancel()
                    async def settle() -> None:
                        await asyncio.gather(watcher, return_exceptions=True)
                    await _sdk_lifecycle.run_cleanup_shielded(settle)
        finally:
            async def cleanup() -> None:
                try:
                    await self.body_iterator.aclose()
                finally:
                    if self._close is not None:
                        await self._close()
            await _sdk_lifecycle.run_cleanup_shielded(cleanup)
