"""在原认证通道上复用受管桌面的 HTTP 响应流，逐块交还读取额度。"""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import TYPE_CHECKING

import httpx

from app.gateway.federation.identity import FederationPeerIdentity
from app.gateway.federation.ports import new_origin_nonce
from app.gateway.federation.protocol import (
    FRAME_DESKTOP,
    FederationFrame,
    require_mapping,
    require_str,
)
from app.protocol.federation import (
    FEDERATION_CAPABILITY_DENIED,
    FEDERATION_MALFORMED_FRAME,
    FederationError,
)

if TYPE_CHECKING:
    from app.gateway.federation.channel import FederationChannelSession

logger = logging.getLogger(__name__)
DESKTOP_STREAM = "desktop_stream_v1"
DESKTOP_BLOCK = 64 * 1024
DESKTOP_RESPONSE_HEADERS = {"content-type", "cache-control", "mcp-session-id", "mcp-protocol-version",
                            "x-backyard-plugin-instance-id", "x-backyard-plugin-package-digest", "x-backyard-plugin-gateway-id"}
_HEADERS_TIMEOUT = 30
Frame = dict[str, object]
WriteFrame = Callable[[Frame], Awaitable[None]]
DesktopHandler = Callable[[FederationPeerIdentity, Frame, WriteFrame, Callable[[], None]], Awaitable[None]]


class _Response(httpx.AsyncByteStream):
    def __init__(self, streams: DesktopStreams, key: str) -> None:
        self.streams, self.key = streams, key
        # 一份响应头、一个待消费块、一个终止回执。慢读者不能堵住心跳或同通道的取消。
        self.frames: asyncio.Queue[Frame] = asyncio.Queue(maxsize=3)
        self.finished = False

    async def receive(self) -> Frame:
        frame = await self.frames.get()
        if frame["kind"] == "error":
            self.finished = True
            raise httpx.RemoteProtocolError(require_str(frame, "message"))
        return frame

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            frame = await self.receive()
            if frame["kind"] == "end":
                self.finished = True
                return
            if frame["kind"] != "data":
                raise httpx.RemoteProtocolError("桌面响应正文帧顺序错误")
            yield base64.b64decode(require_str(frame, "data"), validate=True)
            await self.streams.send(self.key, {"kind": "ack"})

    async def aclose(self) -> None:
        if self.streams.readers.pop(self.key, None) is not None and not self.finished and not self.streams.session.closed:
            await self.streams.send(self.key, {"kind": "cancel"})


class DesktopStreams:
    def __init__(self, session: FederationChannelSession) -> None:
        self.session = session
        self.readers: dict[str, _Response] = {}
        self.writers: dict[str, tuple[asyncio.Task[None], asyncio.Event]] = {}

    async def send(self, key: str, frame: Frame) -> None:
        if self.session.closed:
            raise httpx.RemoteProtocolError("原反向桌面通道已关闭")
        encoded = FederationFrame(FRAME_DESKTOP, {"nonce": key, **frame}).encode()
        if len(encoded.encode()) > 1024 * 1024:
            raise httpx.RemoteProtocolError("桌面请求超过联邦帧上限")
        await self.session.transport.send_text(encoded)

    async def open(self, request: Frame) -> httpx.Response:
        key = new_origin_nonce()
        reader = self.readers[key] = _Response(self, key)
        try:
            async with asyncio.timeout(_HEADERS_TIMEOUT):
                await self.send(key, {"kind": "open", "request": {
                    **request, "nonce": key, "gateway_id": self.session.peer_gateway_id,
                    "deadline_at": time.time() + _HEADERS_TIMEOUT,
                }})
                frame = await reader.receive()
            status = frame.get("status")
            if frame["kind"] != "headers" or not isinstance(status, int) or not 200 <= status <= 599:
                raise httpx.RemoteProtocolError("反向桌面缺少 HTTP 响应头")
            headers = require_mapping(frame, "headers")
            if any(key not in DESKTOP_RESPONSE_HEADERS or not isinstance(value, str) or "\n" in value or "\r" in value
                   for key, value in headers.items()):
                raise httpx.RemoteProtocolError("反向桌面 HTTP 响应头非法")
            return httpx.Response(status, headers=headers, stream=reader)
        except BaseException:
            await reader.aclose()
            raise

    def dispatch(self, payload: Frame) -> None:
        key, kind = require_str(payload, "nonce"), require_str(payload, "kind")
        if DESKTOP_STREAM not in self.session.handshake.capabilities:
            raise FederationError(FEDERATION_MALFORMED_FRAME, "对端未协商桌面流")
        if self.session.local_role == "spoke" and kind in {"headers", "data", "end", "error"}:
            if reader := self.readers.get(key):
                if reader.frames.full():
                    raise FederationError(FEDERATION_MALFORMED_FRAME, "反向桌面超出读取额度")
                reader.frames.put_nowait(payload)
            return
        if self.session.local_role != "hub":
            raise FederationError(FEDERATION_MALFORMED_FRAME, "不允许反向桌面流再次中继")
        if kind in {"ack", "cancel"}:
            if writer := self.writers.get(key):
                if kind == "cancel":
                    writer[0].cancel()
                else:
                    writer[1].set()
            return
        request = require_mapping(payload, "request")
        if kind != "open" or request.get("nonce") != key or key in self.writers:
            raise FederationError(FEDERATION_MALFORMED_FRAME, "反向桌面流标识无效")
        credit = asyncio.Event()
        task = asyncio.create_task(self._serve(key, request, credit), name="federation-desktop")
        self.writers[key] = task, credit

        def finished(done: asyncio.Task[None]) -> None:
            self.writers.pop(key, None)
            if not done.cancelled() and (error := done.exception()):
                logger.error("反向桌面流未能交付终止回执", exc_info=error)

        task.add_done_callback(finished)

    async def _serve(self, key: str, request: Frame, credit: asyncio.Event) -> None:
        async def write(frame: Frame) -> None:
            data = frame.get("data")
            if not isinstance(data, bytes):
                await self.send(key, frame)
                return
            credit.clear()
            await self.send(key, {"kind": "data", "data": base64.b64encode(data).decode()})
            async with asyncio.timeout(_HEADERS_TIMEOUT):
                await credit.wait()

        try:
            await self.session.serve_desktop(request, write)
            await self.send(key, {"kind": "end"})
        except Exception as error:
            if isinstance(error, FederationError):
                logger.info("反向桌面通道拒绝请求: %s", error.code)
                if error.code == FEDERATION_CAPABILITY_DENIED and request.get("method") != "DISCOVER":
                    # 新请求未获准入，向原 MCP 会话明确返回失效；在途撤权仍属于断流。
                    await self.send(key, {"kind": "headers", "status": 403, "headers": {}})
                    await self.send(key, {"kind": "end"})
                    return
                message = error.message
            else:
                logger.exception("反向桌面流失败")
                message = "反向桌面传输中断"
            if not self.session.closed:
                await self.send(key, {"kind": "error", "message": message})

    def close(self) -> None:
        for reader in self.readers.values():
            while not reader.frames.empty():
                reader.frames.get_nowait()
            reader.frames.put_nowait({"kind": "error", "message": "原反向桌面通道已断开"})
        for task, _ in self.writers.values():
            task.cancel()
