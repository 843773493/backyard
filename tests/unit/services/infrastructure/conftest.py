"""基础设施服务单元测试的公共 fixture。"""

from __future__ import annotations

import httpx
import pytest

from app.services.infrastructure.events.event_channel_service import EventChannelService
from app.services.infrastructure.gateway_client_common import (
    GatewayRequests,
    GatewayTransportConnection,
)


@pytest.fixture
def event_channel_service() -> EventChannelService:
    return EventChannelService()


@pytest.fixture
async def config_gateway():
    clients = []

    def bind(service, handler):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        clients.append(client)
        service.bind_gateway_requests(GatewayRequests(
            GatewayTransportConnection(config_service=service), client, lambda: "test-token",
        ))

    yield bind
    for client in clients:
        await client.aclose()
