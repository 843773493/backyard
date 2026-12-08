"""通道插件事件 ProtoJSON 与观察释放边界回归。"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from boxteam.gateway.v2 import channels_pb2

from app.gateway.channels.runtime import (
    ChannelPluginRuntimeBridge,
    _EventObservation,
    _normalize_protojson,
)
from app.gateway.runtime.service_plugins.runtime import GatewayPluginRuntime, PluginSlot
from app.schemas.gateway.channels import (
    ChannelProviderRegistration,
    ChannelRuntimeEventDTO,
)
from app.schemas.gateway.service_plugin import PluginBinding

GATEWAY_ID = "gateway_00000000000040008000000000000001"


def _slot() -> PluginSlot:
    slot = PluginSlot(
        binding=PluginBinding(
            package_id="proof.channel-fixture",
            package_version="1.0.0",
            plugin_id="fixture",
            enabled=True,
        ),
        revision="revision",
        declaration=None,
        gateway_id=GATEWAY_ID,
        package_digest=None,
    )
    slot.base_url = "http://plugin.test"
    slot.token = "token"
    slot.state = "ready"
    slot.receipt = MagicMock(instance_id="instance")
    slot.channel_registrations = {
        "fixture.mock": ChannelProviderRegistration.model_validate({
            "provider_id": "fixture.mock",
            "service_id": "fixture",
            "registration_id": "registration",
            "registration_methods": ["credentials"],
            "capabilities": ["direct_text"],
            "text_limits": {
                "max_segment_characters": 128,
            },
        }),
    }
    slot.channel_configuration_revision = "configuration"
    return slot


def _bridge(
    client: httpx.AsyncClient,
    *,
    preserve_for_handoff: bool,
) -> tuple[ChannelPluginRuntimeBridge, AsyncMock]:
    runtime = MagicMock(spec=GatewayPluginRuntime)
    runtime.client = client
    runtime_change = AsyncMock()
    bridge = ChannelPluginRuntimeBridge(
        runtime=runtime,
        network_proxy=lambda: None,
        on_event=AsyncMock(),
        on_statuses=AsyncMock(),
        on_runtime_change=runtime_change,
        preserve_for_handoff=lambda: preserve_for_handoff,
    )
    return bridge, runtime_change


def test_protojson_normalization_restores_uint64_and_default_bools() -> None:
    normalized = _normalize_protojson({
        "instance_id": "instance",
        "registration_id": "registration",
        "provider_id": "fixture.mock",
        "stream_id": "stream",
        "sequence": "1",
        "event_id": "event",
        "occurred_at": "2026-11-26T00:00:00Z",
        "kind": "message",
        "account_id": "account",
        "message": {
            "source_message_id": "source",
            "platform_event_type": "fixture.direct",
            "occurred_at": "2026-11-26T00:00:00Z",
            "conversation": {
                "conversation_kind": "direct",
                "conversation_id": "chat",
                "display_name": "Chat",
            },
            "sender": {"sender_id": "sender", "display_name": "Sender"},
            "text": "hello",
            "trigger_kind": "direct_text",
        },
    }, channels_pb2.ChannelRuntimeEventDTO())

    event = ChannelRuntimeEventDTO.model_validate(normalized)
    assert event.sequence == 1
    assert event.message is not None
    assert not event.message.sender.is_self
    assert not event.message.sender.is_bot
    assert not event.message.mention_verified
    assert not event.message.historical


@pytest.mark.asyncio
@pytest.mark.parametrize("preserve_for_handoff", [False, True])
async def test_event_stream_eof_only_fails_live_runtime(
    preserve_for_handoff: bool,
) -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(
        200,
        headers={"content-type": "application/x-ndjson"},
        content=b"",
    ))) as client:
        bridge, runtime_change = _bridge(
            client,
            preserve_for_handoff=preserve_for_handoff,
        )
        slot = _slot()
        ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        await bridge._consume_events(slot, ready)

    if preserve_for_handoff:
        assert slot.channel_registrations
        assert slot.channel_configuration_revision == "configuration"
        runtime_change.assert_not_awaited()
    else:
        assert slot.channel_registrations == {}
        assert slot.channel_configuration_revision is None
        runtime_change.assert_awaited_once()
        assert "事件流失败" in runtime_change.await_args.args[1]


class _BlockingStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        await asyncio.Event().wait()
        yield b""


@pytest.mark.asyncio
async def test_close_is_idempotent_and_only_releases_observation() -> None:
    stream = _BlockingStream()
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(
        200,
        headers={"content-type": "application/x-ndjson"},
        stream=stream,
    ))) as client:
        bridge, runtime_change = _bridge(client, preserve_for_handoff=False)
        slot = _slot()
        ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(bridge._consume_events(slot, ready))
        bridge._observations[id(slot)] = _EventObservation(task=task, ready=ready)
        await ready

        await bridge.close()
        await bridge.close()

    assert task.cancelled()
    assert slot.channel_registrations
    assert slot.channel_configuration_revision == "configuration"
    runtime_change.assert_not_awaited()
