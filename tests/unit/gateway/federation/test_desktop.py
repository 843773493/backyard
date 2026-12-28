"""使用内存传输核验桌面帧方向、并发、读取额度和断流语义。"""

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from app.gateway.federation.desktop import DESKTOP_STREAM, DesktopStreams
from app.gateway.federation.protocol import FederationFrame
from app.protocol.federation import FederationError


@pytest.fixture
async def desktop_pair():
    def endpoint(role):
        return DesktopStreams(SimpleNamespace(local_role=role, closed=False, peer_gateway_id="target",
            handshake=SimpleNamespace(capabilities={DESKTOP_STREAM})))

    spoke, hub = endpoint("spoke"), endpoint("hub")

    async def request(raw):
        hub.dispatch(FederationFrame.decode(raw).payload)

    async def response(raw):
        spoke.dispatch(FederationFrame.decode(raw).payload)

    spoke.session.transport = SimpleNamespace(send_text=request)
    hub.session.transport = SimpleNamespace(send_text=response)
    try:
        yield spoke, hub
    finally:
        tasks = [task for task, _ in hub.writers.values()]
        spoke.close()
        hub.close()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_slow_reader_does_not_delay_other_response_or_cancel(desktop_pair):
    spoke, hub = desktop_pair
    progress = []

    async def serve(request, write):
        name = request["name"]
        await write({"kind": "headers", "status": 200, "headers": {}})
        try:
            await write({"kind": "data", "data": name.encode()})
            progress.append(name)
            await write({"kind": "data", "data": b"!"})
        finally:
            progress.append("exit:" + name)

    hub.session.serve_desktop = serve
    slow = await spoke.open({"name": "slow"})
    fast = await spoke.open({"name": "fast"})
    assert await fast.aread() == b"fast!"
    assert progress == ["fast", "exit:fast"]
    await slow.aclose()
    await asyncio.sleep(0)
    assert progress[-1] == "exit:slow"
    assert not spoke.readers


async def test_lost_channel_discards_undelivered_body(desktop_pair):
    spoke, hub = desktop_pair

    async def serve(request, write):
        await write({"kind": "headers", "status": 200, "headers": {}})
        await write({"kind": "data", "data": b"private"})

    hub.session.serve_desktop = serve
    response = await spoke.open({})
    spoke.close()
    with pytest.raises(httpx.RemoteProtocolError, match="断开"):
        await response.aread()
    await response.aclose()
    assert not spoke.readers


async def test_direction_identity_and_negotiation_required(desktop_pair):
    spoke, hub = desktop_pair
    frame = {"kind": "open", "nonce": "id", "request": {"nonce": "id"}}
    with pytest.raises(FederationError, match="中继"):
        spoke.dispatch(frame)
    with pytest.raises(FederationError, match="标识"):
        hub.dispatch({**frame, "nonce": "another"})
    hub.session.handshake.capabilities.clear()
    with pytest.raises(FederationError, match="未协商"):
        hub.dispatch(frame)
    assert not hub.writers


async def test_denied_request_is_not_a_retryable_stream_failure(desktop_pair):
    from app.protocol.federation import FEDERATION_CAPABILITY_DENIED

    spoke, hub = desktop_pair

    async def deny(request, write):
        raise FederationError(FEDERATION_CAPABILITY_DENIED, "尚未允许")

    hub.session.serve_desktop = deny
    response = await spoke.open({"method": "GET"})
    assert response.status_code == 403
    assert await response.aread() == b""
    with pytest.raises(httpx.RemoteProtocolError, match="尚未允许"):
        await spoke.open({"method": "DISCOVER"})
    assert not spoke.readers
