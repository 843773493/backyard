"""通道输入交接、工具发送与账号生命周期回归。"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.gateway.channels.configuration import (
    ChannelAccountConfigurationOwner,
    ConfiguredChannelAccount,
)
from app.gateway.channels.registration import _FlowRecord
from app.gateway.channels.runtime import ChannelPluginRuntimeBridge
from app.gateway.channels.service import ChannelService
from app.gateway.channels.state import ChannelStateOwner, chat_state_key
from app.gateway.channels.workspace import (
    ChannelWorkspaceBridge,
    WorkspaceSubmissionResult,
)
from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.runtime.service_plugins.runtime import PluginSlot
from app.schemas.gateway.channels import (
    ChannelAccountMutationRequest,
    ChannelAccountRuntimeStatus,
    ChannelBindingMutationRequest,
    ChannelBindingTarget,
    ChannelChatDTO,
    ChannelChatIdentity,
    ChannelProviderIdentity,
    ChannelProviderRegistration,
    ChannelRegistrationFlowCallResult,
    ChannelRegistrationFlowDTO,
    ChannelRegistrationFlowRequest,
    ChannelRuntimeEventDTO,
    ChannelRuntimeTarget,
    ChannelSendEventDTO,
    ChannelSnapshotDTO,
)
from app.schemas.gateway.service_plugin import PluginBinding
from app.services.infrastructure.config.state import ConfigConflictError

GATEWAY_ID = "gateway_00000000000040008000000000000001"
WORKSPACE_ID = "00000000-0000-4000-8000-000000000001"
SESSION_ID = "ses_019c0d94c86473198d801cbee5588f88"
THREAD_ID = "thr_019c0d94c86473198d801cbee5588f88"


def _provider_identity(*, provider_id: str = "fixture.mock") -> ChannelProviderIdentity:
    return ChannelProviderIdentity(
        package_id="proof.channel-fixture",
        package_version="1.0.0",
        plugin_id="fixture",
        provider_id=provider_id,
    )


def _runtime_target() -> ChannelRuntimeTarget:
    return ChannelRuntimeTarget(
        **_provider_identity().model_dump(), gateway_id=GATEWAY_ID, instance_id="instance",
        registration_id="registration", service_id="fixture",
    )


def _registration_flow(
    *,
    status: str,
    next_action: str,
    expires_at: str | None = None,
    next_poll_at: str | None = None,
) -> ChannelRegistrationFlowDTO:
    return ChannelRegistrationFlowDTO.model_validate({
        "flow_id": "flow-proof",
        "provider": _provider_identity().model_dump(mode="json"),
        "registration_method": "credentials",
        "status": status,
        "next_action": next_action,
        "expires_at": expires_at,
        "next_poll_at": next_poll_at,
    })


def _provider_registration(
    *,
    max_segment_characters: int = 128,
) -> ChannelProviderRegistration:
    return ChannelProviderRegistration.model_validate({
        "provider_id": "fixture.mock",
        "service_id": "fixture",
        "registration_id": "registration",
        "registration_methods": ["credentials"],
        "capabilities": ["direct_text"],
        "text_limits": {
            "max_segment_characters": max_segment_characters,
        },
    })


def _flow_request(action: str) -> ChannelRegistrationFlowRequest:
    payload: dict[str, object] = {
        "target": {"gateway_id": GATEWAY_ID},
        "action": action,
        "flow_id": "flow-proof",
    }
    if action == "save":
        payload["config"] = {
            "source_key": "gateway_mutable_override",
            "expected_configuration_revision": "revision",
            "operation_id": "save-proof",
        }
    return ChannelRegistrationFlowRequest.model_validate(payload)


def _slot() -> PluginSlot:
    return PluginSlot(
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


def _account(*, connect_enabled: bool, provider_id: str = "fixture.mock") -> ConfiguredChannelAccount:
    return ConfiguredChannelAccount(
        package_id="proof.channel-fixture",
        plugin_id="fixture",
        account_id="account",
        provider_id=provider_id,
        platform_identity="platform-account",
        tenant_id=None,
        display_name="Account",
        registration_method="credentials",
        connect_enabled=connect_enabled,
        parameters={},
        credentials={"app_id": "platform-account", "app_secret": "secret"},
        revision="revision",
    )


def _message_event(*, text: str = "hello", display_name: str = "Chat") -> ChannelRuntimeEventDTO:
    return ChannelRuntimeEventDTO.model_validate({
        "instance_id": "instance",
        "registration_id": "registration",
        "provider_id": "fixture.mock",
        "stream_id": "stream",
        "sequence": 1,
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
                "display_name": display_name,
            },
            "sender": {
                "sender_id": "sender",
                "display_name": "Sender",
                "is_self": False,
                "is_bot": False,
            },
            "text": text,
            "trigger_kind": "direct_text",
            "mention_verified": False,
            "historical": False,
        },
    })


def _status_event(connection_state: str) -> ChannelRuntimeEventDTO:
    return ChannelRuntimeEventDTO.model_validate({
        "instance_id": "instance",
        "registration_id": "registration",
        "provider_id": "fixture.mock",
        "stream_id": "stream",
        "sequence": 1,
        "event_id": "status-event",
        "occurred_at": "2026-11-26T00:00:00Z",
        "kind": "account_status",
        "account_id": "account",
        "account_status": {
            "account_id": "account",
            "connection_state": connection_state,
        },
    })


@pytest.fixture
def gateway_state_store(tmp_path: Path) -> Iterator[GatewayStateStore]:
    with GatewayStateStore(path=tmp_path / "gateway.sqlite") as store:
        yield store


@pytest.fixture
def channel_state(gateway_state_store: GatewayStateStore) -> ChannelStateOwner:
    return ChannelStateOwner(gateway_state_store)


@pytest.fixture
def channel_chat() -> ChannelChatIdentity:
    return ChannelChatIdentity.model_validate({
        "provider": {
            "package_id": "proof.channel-fixture",
            "package_version": "1.0.0",
            "plugin_id": "fixture",
            "provider_id": "fixture.mock",
        },
        "account_id": "account",
        "conversation_kind": "direct",
        "conversation_id": "chat",
    })


@pytest.fixture
def binding_target() -> ChannelBindingTarget:
    return ChannelBindingTarget(
        gateway_id=GATEWAY_ID,
        workspace_id=WORKSPACE_ID,
        session_id=SESSION_ID,
        thread_id=THREAD_ID,
    )




@pytest.fixture
def workspace_bridge() -> MagicMock:
    return MagicMock(spec=ChannelWorkspaceBridge)


@pytest.fixture
def channel_service(
    channel_state: ChannelStateOwner,
    workspace_bridge: MagicMock,
) -> ChannelService:
    return ChannelService(
        gateway_id=GATEWAY_ID,
        state=channel_state,
        configuration=MagicMock(spec=ChannelAccountConfigurationOwner),
        workspace=workspace_bridge,
        network_proxy=lambda: None,
    )




@pytest.mark.asyncio
async def test_late_accepted_submission_cannot_revive_stopped_delivery(
    channel_service: ChannelService,
    channel_state: ChannelStateOwner,
    channel_chat: ChannelChatIdentity,
    binding_target: ChannelBindingTarget,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel_state.bind(chat=channel_chat, target=binding_target, expected_revision=0)
    channel_state.record_source(
        chat=channel_chat,
        source_message_id="late-accepted",
    )
    forwarding, _ = channel_state.mark_forwarding(
        chat=channel_chat,
        source_message_id="late-accepted",
    )
    channel_state.stop_account(
        account_id=channel_chat.account_id,
        code="account_stopped",
        message="账号已停止",
    )
    stopped = channel_state.delivery_record(channel_chat, "late-accepted")
    assert stopped is not None
    assert stopped.delivery.status == "cancelled"
    revision = channel_state.revision()

    await channel_service._apply_submission(
        forwarding,
        WorkspaceSubmissionResult("accepted", "late-turn"),
    )

    assert channel_state.revision() == revision
    assert channel_state.delivery_record(channel_chat, "late-accepted") == stopped












@pytest.mark.asyncio
async def test_save_after_known_expiration_settles_expired_without_calling_candidate(
    channel_service: ChannelService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = MagicMock(spec=ChannelPluginRuntimeBridge)
    channel_service.bind_runtime(runtime)
    flow = _registration_flow(
        status="save_ready",
        next_action="confirm",
        expires_at=(datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
    )
    channel_service._flows[flow.flow_id] = _FlowRecord(flow=flow, target=_runtime_target(), account_id=None)
    snapshot = ChannelSnapshotDTO(
        gateway_id=GATEWAY_ID, revision="1", configuration_revision="revision",
        writable_source_keys=[], providers=[], accounts=[], chats=[], bindings=[], deliveries=[], flows=[],
    )
    monkeypatch.setattr(channel_service, "snapshot", AsyncMock(return_value=snapshot))

    receipt = await channel_service.registration(_flow_request("save"))
    assert receipt.flow_id == flow.flow_id
    assert receipt.snapshot is snapshot

    runtime.registration_flow.assert_not_awaited()
    settled = channel_service._flows[flow.flow_id].flow
    assert settled.status == "expired"
    assert settled.next_action == "done"
    assert settled.failure is not None
    assert settled.failure.code == "registration_expired"


@pytest.mark.asyncio
async def test_page_poll_rejection_does_not_cancel_gateway_poll_task(
    channel_service: ChannelService,
) -> None:
    channel_service.bind_runtime(MagicMock(spec=ChannelPluginRuntimeBridge))
    flow = _registration_flow(status="waiting", next_action="poll")
    blocker = asyncio.Event()
    task = asyncio.create_task(blocker.wait())
    channel_service._flows[flow.flow_id] = _FlowRecord(
        flow=flow,
        target=_runtime_target(),
        account_id=None,
        poll_task=task,
    )
    try:
        with pytest.raises(ValueError, match="页面不得主动轮询"):
            await channel_service.registration(_flow_request("poll"))
        assert not task.done()
        assert channel_service._flows[flow.flow_id].poll_task is task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_poll_invalid_transition_releases_candidate_and_settles_failed(
    channel_service: ChannelService,
) -> None:
    runtime = MagicMock(spec=ChannelPluginRuntimeBridge)
    channel_service.bind_runtime(runtime)
    flow = _registration_flow(status="waiting", next_action="poll")
    invalid = _registration_flow(status="waiting", next_action="confirm")
    cancelled = _registration_flow(status="cancelled", next_action="done")
    runtime.registration_flow = AsyncMock(side_effect=[
        ChannelRegistrationFlowCallResult(flow=invalid),
        ChannelRegistrationFlowCallResult(flow=cancelled),
    ])
    channel_service._flows[flow.flow_id] = _FlowRecord(flow=flow, target=_runtime_target(), account_id=None)

    await channel_service._poll_flow(flow.flow_id)

    assert [item.kwargs["action"] for item in runtime.registration_flow.await_args_list] == [
        "poll",
        "cancel",
    ]
    settled = channel_service._flows[flow.flow_id].flow
    assert settled.status == "failed"
    assert settled.failure is not None
    assert settled.failure.code == "registration_poll_failed"


@pytest.mark.asyncio
async def test_local_poll_expiration_releases_candidate_before_expired(
    channel_service: ChannelService,
) -> None:
    runtime = MagicMock(spec=ChannelPluginRuntimeBridge)
    channel_service.bind_runtime(runtime)
    flow = _registration_flow(
        status="waiting",
        next_action="poll",
        expires_at=(datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
    )
    cancelled = _registration_flow(status="cancelled", next_action="done")
    runtime.registration_flow = AsyncMock(
        return_value=ChannelRegistrationFlowCallResult(flow=cancelled),
    )
    channel_service._flows[flow.flow_id] = _FlowRecord(flow=flow, target=_runtime_target(), account_id=None)

    await channel_service._poll_flow(flow.flow_id)

    runtime.registration_flow.assert_awaited_once_with(
        target=_runtime_target(),
        action="cancel",
        flow_id=flow.flow_id,
    )
    settled = channel_service._flows[flow.flow_id].flow
    assert settled.status == "expired"
    assert settled.failure is not None
    assert settled.failure.code == "registration_expired"


@pytest.mark.asyncio
async def test_confirm_failure_releases_candidate_and_settles_flow_failed(
    channel_service: ChannelService,
) -> None:
    runtime = MagicMock(spec=ChannelPluginRuntimeBridge)
    channel_service.bind_runtime(runtime)
    flow = _registration_flow(
        status="save_ready",
        next_action="confirm",
        expires_at=(datetime.now(UTC) + timedelta(minutes=1)).isoformat(),
    )
    cancelled = _registration_flow(status="cancelled", next_action="done")
    runtime.registrations.return_value = {"fixture.mock": _provider_registration()}
    runtime.registration_flow = AsyncMock(side_effect=[
        RuntimeError("confirm failed"),
        ChannelRegistrationFlowCallResult(flow=cancelled),
    ])
    channel_service._flows[flow.flow_id] = _FlowRecord(flow=flow, target=_runtime_target(), account_id=None)

    with pytest.raises(RuntimeError, match="confirm failed"):
        await channel_service.registration(_flow_request("save"))

    assert [item.kwargs["action"] for item in runtime.registration_flow.await_args_list] == [
        "confirm",
        "cancel",
    ]
    settled = channel_service._flows[flow.flow_id].flow
    assert settled.status == "failed"
    assert settled.failure is not None
    assert settled.failure.code == "registration_save_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("account_state", ["deleted", "stopped"])
async def test_late_message_for_revoked_account_does_not_change_channel_state(
    channel_service: ChannelService,
    channel_state: ChannelStateOwner,
    account_state: str,
) -> None:
    if account_state == "deleted":
        channel_service.configuration.account.side_effect = LookupError("deleted")
    else:
        channel_service.configuration.account.return_value = _account(connect_enabled=False)
    before = channel_state.revision()

    await channel_service.on_event(_slot().runtime_view(), _message_event())

    assert channel_state.revision() == before
    assert channel_service._chats == {}
    channel_service.workspace.submit_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_late_connected_status_cannot_override_disabled_account(
    channel_service: ChannelService,
    channel_state: ChannelStateOwner,
) -> None:
    channel_service.configuration.account.return_value = _account(connect_enabled=False)
    stopped = ChannelAccountRuntimeStatus(
        account_id="account",
        connection_state="stopped",
    )
    channel_service._account_statuses["account"] = stopped
    before = channel_state.revision()

    await channel_service.on_event(_slot().runtime_view(), _status_event("connected"))

    assert channel_service._account_statuses["account"] == stopped
    assert channel_state.revision() == before


@pytest.mark.asyncio
async def test_delete_account_removes_discovery_settles_flow_and_rejects_old_chat_binding(
    channel_service: ChannelService,
    channel_chat: ChannelChatIdentity,
    binding_target: ChannelBindingTarget,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _account(connect_enabled=True)
    channel_service.configuration.account.return_value = account
    channel_service.configuration.delete = AsyncMock()
    channel_service._chats[chat_state_key(channel_chat)] = ChannelChatDTO(
        identity=channel_chat,
        display_name="Chat",
        last_sender_name="Sender",
        preview="hello",
        observed_at="2026-11-26T00:00:00Z",
        trigger_kind="direct_text",
    )
    flow = _registration_flow(status="save_ready", next_action="confirm")
    channel_service._flows[flow.flow_id] = _FlowRecord(
        flow=flow,
        target=_runtime_target(),
        account_id=account.account_id,
    )
    runtime = MagicMock(spec=ChannelPluginRuntimeBridge)
    runtime.registration_flow = AsyncMock(return_value=ChannelRegistrationFlowCallResult(
        flow=_registration_flow(status="cancelled", next_action="done"),
    ))
    channel_service.bind_runtime(runtime)
    snapshot = MagicMock()
    monkeypatch.setattr(channel_service, "snapshot", AsyncMock(return_value=snapshot))
    deleted = ChannelAccountMutationRequest.model_validate({
        "target": {"gateway_id": GATEWAY_ID},
        "action": "delete",
        "account_id": account.account_id,
        "expected_account_revision": account.revision,
        "config": {
            "source_key": "gateway_mutable_override",
            "expected_configuration_revision": "configuration",
            "operation_id": "delete-account",
        },
    })

    assert await channel_service.mutate_account(deleted) is snapshot

    assert channel_service._chats == {}
    assert channel_service._flows[flow.flow_id].flow.status == "cancelled"
    runtime.registration_flow.assert_awaited_once_with(
        target=_runtime_target(),
        action="cancel",
        flow_id=flow.flow_id,
    )
    binding = ChannelBindingMutationRequest.model_validate({
        "target": {"gateway_id": GATEWAY_ID},
        "action": "bind",
        "chat": channel_chat.model_dump(mode="json"),
        "binding_target": binding_target.model_dump(mode="json"),
        "expected_revision": 0,
    })
    with pytest.raises(LookupError, match="尚未在当前 Gateway 发现"):
        await channel_service.mutate_binding(binding, request_id="bind-after-delete")
    channel_service.workspace.resolve_target.assert_not_awaited()


@pytest.mark.asyncio
async def test_bind_rechecks_account_after_target_resolution(
    channel_service: ChannelService,
    channel_state: ChannelStateOwner,
    channel_chat: ChannelChatIdentity,
    binding_target: ChannelBindingTarget,
) -> None:
    channel_service._chats[chat_state_key(channel_chat)] = ChannelChatDTO(
        identity=channel_chat,
        display_name="Chat",
        last_sender_name="Sender",
        preview="hello",
        observed_at="2026-11-26T00:00:00Z",
        trigger_kind="direct_text",
    )
    channel_service.workspace.resolve_target = AsyncMock(return_value=binding_target)
    channel_service.configuration.account.side_effect = LookupError("account deleted")
    request = ChannelBindingMutationRequest.model_validate({
        "target": {"gateway_id": GATEWAY_ID},
        "action": "bind",
        "chat": channel_chat.model_dump(mode="json"),
        "binding_target": binding_target.model_dump(mode="json"),
        "expected_revision": 0,
    })

    with pytest.raises(LookupError, match="account deleted"):
        await channel_service.mutate_binding(request, request_id="delete-during-resolve")

    assert channel_state.binding(channel_chat) is None


@pytest.mark.asyncio
async def test_late_message_still_rejects_cross_provider_account_identity(
    channel_service: ChannelService,
) -> None:
    channel_service.configuration.account.return_value = _account(
        connect_enabled=False,
        provider_id="other.mock",
    )

    with pytest.raises(ValueError, match="不属于当前插件 provider"):
        await channel_service.on_event(_slot().runtime_view(), _message_event())


@pytest.mark.asyncio
async def test_duplicate_source_with_changed_chat_projection_advances_revision(
    channel_service: ChannelService,
    channel_state: ChannelStateOwner,
) -> None:
    channel_service.configuration.account.return_value = _account(connect_enabled=True)
    channel_service._account_statuses["account"] = ChannelAccountRuntimeStatus(
        account_id="account",
        connection_state="connected",
    )
    slot = _slot().runtime_view()
    await channel_service.on_event(slot, _message_event(text="first", display_name="First"))
    first_revision = channel_state.revision()

    await channel_service.on_event(slot, _message_event(text="changed", display_name="Changed"))

    assert channel_state.revision() == first_revision + 1
    chat = next(iter(channel_service._chats.values()))
    assert chat.display_name == "Changed"
    assert chat.preview == "changed"




@pytest.fixture
def sending_service(channel_service, channel_chat):
    channel_service.configuration.account.return_value = _account(connect_enabled=True)
    channel_service._account_statuses[channel_chat.account_id] = ChannelAccountRuntimeStatus(
        account_id=channel_chat.account_id, connection_state="connected")
    runtime = MagicMock(spec=ChannelPluginRuntimeBridge)
    runtime.registration.return_value = (_runtime_target(), _provider_registration(max_segment_characters=3))

    async def send(**values):
        common = {"instance_id": "instance", "registration_id": "registration", "provider_id": "fixture.mock",
            "delivery_id": values["segment"].delivery_id, "request_id": values["request_id"]}
        return (ChannelSendEventDTO(**common, sequence=1, kind="started"),
            ChannelSendEventDTO(**common, sequence=2, kind="sent", platform_message_id="receipt"))
    runtime.send_segment = AsyncMock(side_effect=send)
    channel_service.bind_runtime(runtime)
    return channel_service, runtime


@pytest.mark.asyncio
async def test_tool_send_waits_for_all_receipts_without_local_quota(sending_service, channel_state, channel_chat, binding_target):
    from app.schemas.gateway.channels import ChannelMessageSendRequest
    service, runtime = sending_service
    binding, _ = channel_state.bind(chat=channel_chat, target=binding_target, expected_revision=0)
    request = ChannelMessageSendRequest(owner=binding_target, source_operation_id="workbench",
        unique_binding_revision=binding.revision,
        operation_id="model-call-1-tool-call", text="abc" * 10)
    result = await service.send_message(request)
    assert result.delivery.status == "sent" and result.delivery.sent_segments == 10
    assert result.delivery.platform_message_ids == ["receipt"] * 10
    assert runtime.send_segment.await_count == 10
    assert all(call.kwargs["source_message_id"] is None for call in runtime.send_segment.await_args_list)
    assert await service.send_message(request) == result
    assert runtime.send_segment.await_count == 10


@pytest.mark.asyncio
async def test_send_keeps_first_receipt_when_original_registration_is_replaced(
    sending_service, channel_state, channel_chat, binding_target,
):
    from app.schemas.gateway.channels import ChannelMessageSendRequest

    service, runtime = sending_service
    binding, _ = channel_state.bind(chat=channel_chat, target=binding_target, expected_revision=0)
    original = _runtime_target()
    replacement = original.model_copy(update={"instance_id": "replacement", "registration_id": "new-registration"})
    active = original
    send = runtime.send_segment.side_effect

    def require_target(target):
        if target != active:
            raise LookupError("原通道插件实例或 provider 登记已失效")

    async def confirm_first_segment(**values):
        nonlocal active
        result = await send(**values)
        active = replacement
        runtime.registration.return_value = (replacement, _provider_registration(max_segment_characters=3))
        return result

    runtime.require_target.side_effect = require_target
    runtime.send_segment.side_effect = confirm_first_segment
    request = ChannelMessageSendRequest(owner=binding_target, source_operation_id="workbench",
        unique_binding_revision=binding.revision,
        operation_id="send-before-replacement", text="first then more")
    result = await service.send_message(request)
    assert result.delivery.status == "partial"
    assert result.delivery.sent_segments == 1
    assert result.delivery.platform_message_ids == ["receipt"]
    assert result.delivery.failure.code == "send_revoked"
    assert await service.send_message(request) == result
    assert runtime.registration.call_count == 1
    assert runtime.send_segment.await_count == 1
    assert runtime.send_segment.await_args.kwargs["target"] == original


@pytest.mark.asyncio
async def test_source_replies_forward_shared_sequence_across_calls_and_segments(
    sending_service, channel_state, channel_chat, binding_target,
):
    from app.schemas.gateway.channels import ChannelMessageSendRequest
    service, runtime = sending_service
    channel_state.bind(chat=channel_chat, target=binding_target, expected_revision=0)
    source, _, _ = channel_state.record_source(chat=channel_chat, source_message_id="original-message")
    for operation in ("progress", "conclusion"):
        result = await service.send_message(ChannelMessageSendRequest(owner=binding_target,
            source_operation_id=source.operation_id, operation_id=operation, text="abcdef"))
        assert result.delivery.status == "sent" and result.delivery.sent_segments == 2
    calls = runtime.send_segment.await_args_list
    assert [call.kwargs["source_message_id"] for call in calls] == ["original-message"] * 4
    assert [call.kwargs["segment"].source_sequence for call in calls] == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_duplicate_waiter_cancellation_does_not_cancel_original(sending_service, channel_state, channel_chat, binding_target):
    from app.schemas.gateway.channels import ChannelMessageSendRequest
    service, runtime = sending_service
    binding, _ = channel_state.bind(chat=channel_chat, target=binding_target, expected_revision=0)
    original_send = runtime.send_segment.side_effect
    started, release = asyncio.Event(), asyncio.Event()
    async def blocked(**values):
        started.set()
        await release.wait()
        return await original_send(**values)
    runtime.send_segment.side_effect = blocked
    request = ChannelMessageSendRequest(owner=binding_target, source_operation_id="workbench",
        unique_binding_revision=binding.revision, operation_id="one", text="abc")
    first = asyncio.create_task(service.send_message(request))
    await started.wait()
    duplicate = asyncio.create_task(service.send_message(request))
    await asyncio.sleep(0)
    duplicate.cancel()
    with pytest.raises(asyncio.CancelledError):
        await duplicate
    assert runtime.send_segment.await_count == 1
    waiting = await service.send_message(request.model_copy(update={"timeout_ms": 5}))
    assert waiting.delivery.status == "unknown"
    assert channel_state.send_record(request.operation_id).delivery.status == "sending"
    with pytest.raises(ConfigConflictError, match="不属于当前 Thread"):
        await service.send_message(request.model_copy(update={
            "owner": binding_target.model_copy(update={"thread_id": "different-thread"}),
        }))
    assert runtime.send_segment.await_count == 1
    release.set()
    assert (await first).delivery.status == "sent"
    await service.close()


@pytest.mark.asyncio
async def test_accepted_input_never_observes_final(sending_service, channel_state, channel_chat, binding_target, workspace_bridge):
    service, runtime = sending_service
    channel_state.bind(chat=channel_chat, target=binding_target, expected_revision=0)
    source, _, _ = channel_state.record_source(chat=channel_chat, source_message_id="inbound")
    item, _ = channel_state.mark_forwarding(chat=channel_chat, source_message_id="inbound")
    await service._apply_submission(item, WorkspaceSubmissionResult("accepted", "turn"))
    runtime.send_segment.assert_not_awaited()
    assert channel_state.delivery_record(channel_chat, "inbound").delivery.status == "accepted"
    await service.start()
    assert not service._delivery_tasks and not service._send_tasks
    assert source.target == binding_target
    await service.close()


@pytest.mark.asyncio
async def test_stop_rejects_new_call_then_restart_allows_proactive_send(sending_service, channel_state, channel_chat, binding_target):
    from app.schemas.gateway.channels import ChannelMessageSendRequest
    service, runtime = sending_service
    binding, _ = channel_state.bind(chat=channel_chat, target=binding_target, expected_revision=0)
    service.configuration.account.return_value = _account(connect_enabled=False)
    request = ChannelMessageSendRequest(owner=binding_target, source_operation_id="workbench",
        unique_binding_revision=binding.revision, operation_id="stopped", text="abc")
    assert (await service.send_message(request)).delivery.status == "failed"
    runtime.send_segment.assert_not_awaited()
    service.configuration.account.return_value = _account(connect_enabled=True)
    assert (await service.send_message(request.model_copy(update={"operation_id": "new"}))).delivery.status == "sent"


@pytest.mark.asyncio
async def test_waiting_sender_timeout_does_not_cancel_previous_operation(sending_service, channel_state, channel_chat, binding_target):
    from app.schemas.gateway.channels import ChannelMessageSendRequest
    service, runtime = sending_service
    binding, _ = channel_state.bind(chat=channel_chat, target=binding_target, expected_revision=0)
    original_send = runtime.send_segment.side_effect
    started, release = asyncio.Event(), asyncio.Event()
    async def blocked(**values):
        started.set()
        await release.wait()
        return await original_send(**values)
    runtime.send_segment.side_effect = blocked
    first_request = ChannelMessageSendRequest(owner=binding_target, source_operation_id="workbench",
        unique_binding_revision=binding.revision, operation_id="first", text="abc")
    first = asyncio.create_task(service.send_message(first_request))
    await started.wait()
    second = await service.send_message(first_request.model_copy(update={"operation_id": "second", "timeout_ms": 5}))
    assert second.delivery.status == "failed" and second.delivery.sent_segments == 0
    assert runtime.send_segment.await_count == 1
    release.set()
    assert (await first).delivery.status == "sent"
    assert not service._send_locks


@pytest.mark.asyncio
async def test_cancel_before_sender_starts_releases_unsent_operation(
    sending_service, channel_state, channel_chat, binding_target, monkeypatch,
):
    from app.schemas.gateway.channels import ChannelMessageSendRequest
    service, runtime = sending_service
    binding, _ = channel_state.bind(chat=channel_chat, target=binding_target, expected_revision=0)
    create_task = asyncio.create_task

    def cancel_sender(coro, *, name=None):
        task = create_task(coro, name=name)
        if name is not None and name.startswith("channel-send:"):
            task.cancel()
        return task

    monkeypatch.setattr(asyncio, "create_task", cancel_sender)
    request = ChannelMessageSendRequest(owner=binding_target, source_operation_id="workbench",
        unique_binding_revision=binding.revision,
        operation_id="cancel-before-start", text="abc")
    with pytest.raises(asyncio.CancelledError):
        await service.send_message(request)
    assert channel_state.send_record(request.operation_id).delivery.status == "failed"
    runtime.send_segment.assert_not_awaited()
    assert not service._send_tasks and not service._send_locks
