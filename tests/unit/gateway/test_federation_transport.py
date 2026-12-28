from __future__ import annotations

import asyncio

import pytest
from starlette.types import Message
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState
from websockets.exceptions import ConnectionClosed

from app.gateway.federation.channel import (
    ChannelHandshake,
    FederationChannelSession,
    FederationTransport,
)
from app.gateway.federation.identity import FederationPeerIdentity
from app.gateway.federation.protocol import FRAME_PING, FederationFrame
from app.gateway.federation.transport import (
    FastApiWebSocketTransport,
    WebSocketsClientTransport,
)
from app.protocol.federation import (
    FEDERATION_CHANNEL_CLOSED,
    FEDERATION_MALFORMED_FRAME,
    FederationError,
)


class FakeConnection:
    def __init__(self, result: str | bytes | Exception) -> None:
        self.result = result

    async def send(self, message: str) -> None:
        del message

    async def recv(self) -> str | bytes:
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    async def close(self) -> None:
        return None


class _FailOnceConnection(FakeConnection):
    def __init__(self) -> None:
        super().__init__("frame")
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1
        if self.close_calls == 1:
            raise OSError("connection close failed")


class _FailOnceWebSocket:
    client_state = application_state = WebSocketState.CONNECTED

    def __init__(self) -> None:
        self.close_calls = 0

    async def close(self, *, code: int, reason: str) -> None:
        del code, reason
        self.close_calls += 1
        if self.close_calls == 1:
            raise OSError("websocket close failed")


async def _receive(result: str | bytes | Exception) -> str | None:
    return await WebSocketsClientTransport(FakeConnection(result)).receive_text()


@pytest.mark.asyncio
async def test_text_is_returned_and_connection_close_is_none() -> None:
    assert await _receive("frame") == "frame"
    assert await _receive(ConnectionClosed(None, None)) is None


@pytest.mark.asyncio
async def test_binary_frame_is_an_explicit_protocol_error() -> None:
    with pytest.raises(FederationError) as caught:
        await _receive(b"frame")
    assert caught.value.code == FEDERATION_MALFORMED_FRAME


@pytest.mark.asyncio
async def test_programming_error_from_recv_is_preserved() -> None:
    with pytest.raises(TypeError, match="recv failure"):
        await _receive(TypeError("recv failure"))


@pytest.mark.asyncio
async def test_client_adapter_close_failure_does_not_mark_transport_closed() -> None:
    connection = _FailOnceConnection()
    transport = WebSocketsClientTransport(connection)

    with pytest.raises(OSError, match="connection close failed"):
        await transport.close(code=1000, reason="shutdown")
    await transport.close(code=1000, reason="shutdown")

    assert connection.close_calls == 2


@pytest.mark.asyncio
async def test_server_adapter_close_failure_does_not_mark_transport_closed() -> None:
    websocket = _FailOnceWebSocket()
    transport = FastApiWebSocketTransport(websocket)  # type: ignore[arg-type]

    with pytest.raises(OSError, match="websocket close failed"):
        await transport.close(code=1000, reason="shutdown")
    await transport.close(code=1000, reason="shutdown")

    assert websocket.close_calls == 2


@pytest.mark.asyncio
async def test_server_adapter_close_keeps_code_and_reason_when_connected() -> None:
    sent: list[dict[str, object]] = []

    async def receive() -> dict[str, object]:
        return {"type": "websocket.connect"}

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    websocket = WebSocket(
        {
            "type": "websocket",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "scheme": "ws",
            "path": "/channel",
            "raw_path": b"/channel",
            "query_string": b"",
            "headers": [],
            "client": ("test", 1),
            "server": ("test", 2),
            "subprotocols": [],
        },
        receive,
        send,
    )
    await websocket.accept()
    transport = FastApiWebSocketTransport(websocket)

    await transport.close(code=1008, reason="federation-missing-credential: missing")
    await transport.close(code=1008, reason="ignored duplicate")

    assert sent[-1] == {
        "type": "websocket.close",
        "code": 1008,
        "reason": "federation-missing-credential: missing",
    }
    assert sum(message["type"] == "websocket.close" for message in sent) == 1


@pytest.mark.asyncio
async def test_server_disconnect_during_pong_preserves_cause_and_joins() -> None:
    ping = FederationFrame(frame_type=FRAME_PING, payload={}).encode()

    messages = iter(
        [{"type": "websocket.connect"}, {"type": "websocket.receive", "text": ping}]
    )

    async def receive() -> Message:
        return next(messages)

    async def send(message: Message) -> None:
        if message["type"] == "websocket.send":
            raise BrokenPipeError("peer disconnected")

    websocket = WebSocket({"type": "websocket"}, receive, send)
    await websocket.accept()
    session = _channel(FastApiWebSocketTransport(websocket))
    session.start()
    reason = await session.wait_closed()
    await session.close()
    await session.join()

    assert reason is not None and reason.code == FEDERATION_CHANNEL_CLOSED
    assert isinstance(reason.__cause__, WebSocketDisconnect)
    assert reason.__cause__.code == 1006


def _channel(transport: FederationTransport) -> FederationChannelSession:
    class Handler:
        async def handle(self, *, method, request, session, deadline_at):
            del method, request, session, deadline_at
            return {}

    return FederationChannelSession(
        transport=transport,
        handshake=ChannelHandshake(
            channel_instance_id="chan_test",
            channel_epoch=1,
            local_gateway_id="gateway_local",
            peer=FederationPeerIdentity(
                gateway_id="gateway_peer",
                connection_id="connection_peer",
                public_key_pem="",
            ),
            credential_digest="0" * 64,
        ),
        handler=Handler(),
    )


@pytest.mark.asyncio
async def test_receive_loop_preserves_transport_federation_error_for_pending_request() -> None:
    session = _channel(WebSocketsClientTransport(FakeConnection(b"binary frame")))
    pending: asyncio.Future[dict[str, object]] = (
        asyncio.get_running_loop().create_future()
    )
    session._pending["request-1"] = pending

    await session._receive_loop()

    reason = session._closed_reason
    assert reason is not None
    assert reason.code == FEDERATION_MALFORMED_FRAME
    with pytest.raises(FederationError) as caught:
        await pending
    assert caught.value.code == FEDERATION_MALFORMED_FRAME


@pytest.mark.asyncio
async def test_receive_loop_preserves_programming_error_cause_for_pending_request() -> None:
    original = TypeError("recv failure")
    session = _channel(WebSocketsClientTransport(FakeConnection(original)))
    pending: asyncio.Future[dict[str, object]] = (
        asyncio.get_running_loop().create_future()
    )
    session._pending["request-1"] = pending

    await session._receive_loop()

    reason = session._closed_reason
    assert reason is not None
    assert reason.code == FEDERATION_CHANNEL_CLOSED
    assert reason.__cause__ is original
    assert original.__traceback__ is not None
    with pytest.raises(FederationError) as caught:
        await pending
    assert caught.value is reason
