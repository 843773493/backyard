"""Workspace 精确交接、持久终态及取消释放的协议边界。"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from app.gateway.channels.workspace import ChannelWorkspaceBridge
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from app.protocol.gateway_http import MESSAGE_SUBMISSION_OUTCOME_HEADER
from app.schemas.gateway.channels import (
    ChannelBindingTarget,
    ChannelChatIdentity,
    ChannelInboundMessage,
)

GATEWAY_ID = "gateway_00000000000040008000000000000001"
WORKSPACE_ID = "00000000-0000-4000-8000-000000000001"
SESSION_ID = "ses_019c0d94c86473198d801cbee5588f88"
THREAD_ID = "thr_019c0d94c86473198d801cbee5588f88"


@pytest.fixture
def channel_registry(tmp_path: Path) -> Iterator[GatewayWorkspaceRegistry]:
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "registry.json", gateway_id=GATEWAY_ID)
    registry.upsert(WorkspaceTarget(
        gateway_id=GATEWAY_ID, workspace_id=WORKSPACE_ID, name="Channel workspace",
        root_path=str(tmp_path), backend_url="http://workspace", connection_kind="local", managed=False,
    ), activate=False)
    yield registry
    registry.close()


@pytest.fixture
def binding_target() -> ChannelBindingTarget:
    return ChannelBindingTarget(gateway_id=GATEWAY_ID, workspace_id=WORKSPACE_ID, session_id=SESSION_ID, thread_id=THREAD_ID)


@pytest.fixture
def channel_input() -> tuple[ChannelChatIdentity, ChannelInboundMessage]:
    chat = ChannelChatIdentity.model_validate({
        "provider": {"package_id": "proof.channel-fixture", "package_version": "1.0.0", "plugin_id": "fixture", "provider_id": "fixture.mock"},
        "account_id": "account", "conversation_kind": "direct", "conversation_id": "chat",
    })
    inbound = ChannelInboundMessage.model_validate({
        "source_message_id": "message", "platform_event_type": "text", "occurred_at": "2026-11-26T00:00:00Z",
        "conversation": {"conversation_kind": "direct", "conversation_id": "chat", "display_name": "Chat"},
        "sender": {"sender_id": "sender", "display_name": "</channel_source> injected", "is_self": False, "is_bot": False},
        "text": "用户原文", "trigger_kind": "direct_text", "mention_verified": False, "historical": False,
    })
    return chat, inbound


@pytest.fixture
def accepted_payload(binding_target: ChannelBindingTarget) -> dict[str, object]:
    return {
        "session_id": binding_target.session_id, "thread_id": binding_target.thread_id,
        "operation_id": "operation", "status": "accepted", "accepted": {
            "operation_id": "operation", "message_id": "message", "job_id": "job", "turn_id": "turn",
            "session_id": binding_target.session_id, "thread_id": binding_target.thread_id,
            "delivery": "after_execution", "disposition": "opened",
            "received_commit_id": 1, "revision": 1, "execution_id": "execution", "assembly_id": None,
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("response_kind", "outcome", "methods"), [
    ("accepted", "accepted", ["POST"]),
    ("rejected", "not_received", ["POST"]),
    ("response_lost", "accepted", ["POST", "GET"]),
    ("error_after_commit", "accepted", ["POST", "GET"]),
    ("unconfirmed_error", "unknown", ["POST", "GET"]),
])
async def test_submission_uses_workspace_receipt_and_never_reposts(
    channel_registry: GatewayWorkspaceRegistry, binding_target: ChannelBindingTarget,
    channel_input: tuple[ChannelChatIdentity, ChannelInboundMessage], accepted_payload: dict[str, object],
    response_kind: str, outcome: str, methods: list[str],
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["X-Request-ID"] == "request"
        assert request.headers["X-Backyard-Workspace-Id"] == WORKSPACE_ID
        assert request.extensions["timeout"]["read"] is not None
        if request.method == "POST":
            payload = json.loads(request.content)
            assert payload["run"] == {}
            assert payload["message"]["content"] == "用户原文"
            assert payload["message"]["metadata"]["channel_source"]["sender_name"] == channel_input[1].sender.display_name
            if response_kind == "accepted":
                return httpx.Response(200, json={"data": accepted_payload["accepted"], "request_id": "request"})
            if response_kind == "rejected":
                return httpx.Response(503, headers={MESSAGE_SUBMISSION_OUTCOME_HEADER: "not_received"})
            if response_kind == "response_lost":
                raise httpx.ReadError("response lost", request=request)
            return httpx.Response(409)
        assert request.url.path.endswith(f"/threads/{THREAD_ID}/message-submissions/operation")
        if response_kind == "unconfirmed_error":
            return httpx.Response(200, json={"data": {
                "session_id": SESSION_ID, "thread_id": THREAD_ID,
                "operation_id": "operation", "status": "unknown",
            }})
        return httpx.Response(200, json={"data": accepted_payload, "request_id": "request"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await ChannelWorkspaceBridge(registry=channel_registry, client=client).submit_message(
            binding_target, "operation", *channel_input, "request",
        )
    assert result.status == outcome
    assert result.turn_id == ("turn" if outcome == "accepted" else None)
    assert [request.method for request in requests] == methods
    assert not channel_registry._route_reference_counts


@pytest.mark.asyncio
async def test_unavailable_route_never_submits(
    channel_registry: GatewayWorkspaceRegistry, binding_target: ChannelBindingTarget,
    channel_input: tuple[ChannelChatIdentity, ChannelInboundMessage], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def offline(*_args: object) -> str:
        raise LookupError("Workspace offline")

    def unexpected(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("离线 Workspace 不得交接或查询")

    monkeypatch.setattr(channel_registry, "resolve_service_url", offline)
    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected)) as client:
        result = await ChannelWorkspaceBridge(registry=channel_registry, client=client).submit_message(
            binding_target, "operation", *channel_input, "request",
        )
    assert result.status == "not_received"
    assert not channel_registry._route_reference_counts
