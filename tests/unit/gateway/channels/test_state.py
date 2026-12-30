"""通道绑定 CAS 与已开始发送的真实结清回归。"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from app.gateway.channels import state as channel_state_module
from app.gateway.channels.state import ChannelStateOwner
from app.gateway.control.gateway_state import GatewayStateStore
from app.schemas.gateway.channels import (
    ChannelBindingTarget,
    ChannelChatIdentity,
    ChannelMessageSendRequest,
    ChannelReplyTarget,
    ChannelThreadContextRequest,
)
from app.services.infrastructure.config.state import ConfigConflictError

GATEWAY_ID = "gateway_00000000000040008000000000000001"
WORKSPACE_ID = "00000000-0000-4000-8000-000000000001"
SESSION_ID = "ses_019c0d94c86473198d801cbee5588f88"
THREAD_ID = "thr_019c0d94c86473198d801cbee5588f88"


@pytest.fixture
def channel_state(tmp_path: Path) -> Iterator[ChannelStateOwner]:
    with GatewayStateStore(path=tmp_path / "gateway.sqlite") as store:
        yield ChannelStateOwner(store)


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


def _request(target, *, operation="send", source="workbench", selected=None, unique=None):
    return ChannelMessageSendRequest(owner=target, source_operation_id=source,
        operation_id=operation, text="progress", target=selected, unique_binding_revision=unique)


def test_default_selection_source_and_multiple_targets(channel_state, channel_chat, binding_target):
    binding, _ = channel_state.bind(chat=channel_chat, target=binding_target, expected_revision=0)
    source, _, _ = channel_state.record_source(chat=channel_chat, source_message_id="inbound")
    second = channel_chat.model_copy(update={"conversation_id": "other"})
    other, _ = channel_state.bind(chat=second, target=binding_target, expected_revision=0)
    context = channel_state.thread_context(ChannelThreadContextRequest(owner=binding_target,
        source_operation_id=source.operation_id))
    assert len(context.bindings) == 2 and context.source.binding_revision == binding.revision
    incoming, created, _ = channel_state.begin_send(_request(binding_target, source=source.operation_id), 1)
    assert created and incoming.delivery.chat == channel_chat
    with pytest.raises(ConfigConflictError, match="唯一"):
        channel_state.begin_send(_request(binding_target, operation="ambiguous"), 1)
    proactive, _, _ = channel_state.begin_send(_request(binding_target, operation="explicit",
        selected=ChannelReplyTarget(chat=other.chat, binding_revision=other.revision)), 1)
    assert proactive.delivery.chat == second and proactive.delivery.source_message_id is None


def test_thread_context_reuses_published_state_until_another_owner_rebinds(
    channel_state, channel_chat, binding_target, monkeypatch,
):
    binding, _ = channel_state.bind(chat=channel_chat, target=binding_target, expected_revision=0)
    source, _, _ = channel_state.record_source(chat=channel_chat, source_message_id="original")
    other = binding_target.model_copy(update={"thread_id": "thr_019c0d94c86473198d801cbee5588f89"})
    request = ChannelThreadContextRequest(owner=binding_target, source_operation_id=source.operation_id)
    unrelated = request.model_copy(update={"owner": other})
    writer = ChannelStateOwner(channel_state._store)
    decode = channel_state._decode
    reads = 0

    def counted(raw):
        nonlocal reads
        reads += 1
        return decode(raw)

    monkeypatch.setattr(channel_state, "_decode", counted)
    channel_state.thread_context(request).bindings.clear()
    for _ in range(20):
        context = channel_state.thread_context(request)
        assert context.bindings == [binding] and context.source_message_id == "original"
        empty = channel_state.thread_context(unrelated)
        assert not empty.bindings and empty.source is None
    assert reads == 1
    replacement, _ = writer.bind(chat=channel_chat, target=other, expected_revision=binding.revision)
    original = channel_state.thread_context(request)
    assert not original.bindings and original.source.binding_revision == binding.revision
    current = channel_state.thread_context(unrelated)
    assert current.bindings == [replacement] and current.source is None
    assert reads == 2
    with pytest.raises(ConfigConflictError):
        channel_state.begin_send(_request(binding_target, source=source.operation_id), 1)


def test_rebinding_invalidates_original_default_without_rerouting(channel_state, channel_chat, binding_target):
    first, _ = channel_state.bind(chat=channel_chat, target=binding_target, expected_revision=0)
    source, _, _ = channel_state.record_source(chat=channel_chat, source_message_id="original")
    channel_state.unbind(chat=channel_chat, expected_revision=first.revision)
    replacement, _ = channel_state.bind(chat=channel_chat, target=binding_target, expected_revision=0)
    assert replacement.revision > first.revision
    with pytest.raises(ConfigConflictError, match="失效"):
        channel_state.begin_send(_request(binding_target, source=source.operation_id), 1)
    with pytest.raises(ConfigConflictError):
        channel_state.begin_send(_request(binding_target, selected=ChannelReplyTarget(
            chat=channel_chat, binding_revision=first.revision)), 1)


def test_thread_ownership_and_no_binding(channel_state, channel_chat, binding_target):
    with pytest.raises(ConfigConflictError):
        channel_state.begin_send(_request(binding_target), 1)
    binding, _ = channel_state.bind(chat=channel_chat, target=binding_target, expected_revision=0)
    other_thread = binding_target.model_copy(update={"thread_id": "thr_019c0d94c86473198d801cbee5588f89"})
    with pytest.raises(ConfigConflictError):
        channel_state.begin_send(_request(other_thread, selected=ChannelReplyTarget(
            chat=channel_chat, binding_revision=binding.revision)), 1)


def test_independent_progress_calls_no_shared_reply_quota(channel_state, channel_chat, binding_target):
    binding, _ = channel_state.bind(chat=channel_chat, target=binding_target, expected_revision=0)
    for index in range(9):
        request = _request(binding_target, unique=binding.revision, operation=f"progress-{index}")
        item, created, _ = channel_state.begin_send(request, 1)
        assert created
        channel_state.qualify_segment(operation_id=request.operation_id, segment_index=0, total_segments=1)
        item, _ = channel_state.finish_segment(operation_id=request.operation_id, segment_index=0,
            result="sent", platform_message_id=f"receipt-{index}")
        assert item.delivery.status == "sent"
        same, created, _ = channel_state.begin_send(request, 1)
        assert not created and same.delivery.platform_message_ids == [f"receipt-{index}"]


def test_source_sequence_is_shared_across_calls_and_owner_reopen(channel_state, channel_chat, binding_target):
    binding, _ = channel_state.bind(chat=channel_chat, target=binding_target, expected_revision=0)
    source, _, _ = channel_state.record_source(chat=channel_chat, source_message_id="inbound")
    for index in range(1, 4):
        owner = ChannelStateOwner(channel_state._store)
        request = _request(binding_target, unique=binding.revision, operation=f"progress-{index}", source=source.operation_id)
        owner.begin_send(request, 1)
        segment, _ = owner.qualify_segment(operation_id=request.operation_id, segment_index=0, total_segments=1)
        assert segment.source_sequence == index
        owner.finish_segment(operation_id=request.operation_id, segment_index=0,
            result="unknown" if index == 1 else "sent")
        _, created, _ = owner.begin_send(request, 1)
        assert not created
        # 重复的原平台事件也不能把来源序号清零。
        owner.record_source(chat=channel_chat, source_message_id="inbound")
    proactive = _request(binding_target, unique=binding.revision, operation="proactive")
    channel_state.begin_send(proactive, 1)
    segment, _ = channel_state.qualify_segment(operation_id=proactive.operation_id, segment_index=0, total_segments=1)
    assert segment.source_sequence is None


@pytest.mark.parametrize("revoke", ["unbind", "stop"])
def test_inflight_receipt_preserved_and_remainder_revoked(channel_state, channel_chat, binding_target, revoke):
    binding, _ = channel_state.bind(chat=channel_chat, target=binding_target, expected_revision=0)
    channel_state.begin_send(_request(binding_target, unique=binding.revision), 2)
    channel_state.qualify_segment(operation_id="send", segment_index=0, total_segments=2)
    if revoke == "unbind":
        channel_state.unbind(chat=channel_chat, expected_revision=binding.revision)
    else:
        channel_state.stop_account(account_id="account", code="stopped", message="stopped")
    with pytest.raises(ConfigConflictError):
        channel_state.settle_without_send(operation_id="send", status="unknown")
    result, _ = channel_state.finish_segment(operation_id="send", segment_index=0, result="sent", platform_message_id="receipt")
    assert result.delivery.status == "partial" and result.delivery.sent_segments == 1
    assert result.delivery.platform_message_ids == ["receipt"]
    with pytest.raises(ConfigConflictError):
        channel_state.qualify_segment(operation_id="send", segment_index=1, total_segments=2)


def test_restart_never_replays_and_new_operation_can_send(channel_state, channel_chat, binding_target):
    binding, _ = channel_state.bind(chat=channel_chat, target=binding_target, expected_revision=0)
    channel_state.begin_send(_request(binding_target, unique=binding.revision), 1)
    channel_state.qualify_segment(operation_id="send", segment_index=0, total_segments=1)
    channel_state.recover_interrupted_sends()
    prior, created, _ = channel_state.begin_send(_request(binding_target, unique=binding.revision), 1)
    assert not created and prior.delivery.status == "unknown"
    _, created, _ = channel_state.begin_send(_request(binding_target, unique=binding.revision, operation="new"), 1)
    assert created


def test_recovery_without_recent_send_facts_never_regains_send_permission(channel_state, channel_chat, binding_target):
    binding, _ = channel_state.bind(chat=channel_chat, target=binding_target, expected_revision=0)
    request = _request(binding_target, unique=binding.revision).model_copy(update={"recovery": True})
    item, created, _ = channel_state.begin_send(request, 1)
    assert not created and item.delivery.status == "unknown"
    assert item.delivery.failure.code == "send_history_unavailable"
    with pytest.raises(ConfigConflictError):
        channel_state.qualify_segment(operation_id=request.operation_id, segment_index=0, total_segments=1)


def test_retained_source_deduplication(channel_state, channel_chat, binding_target, monkeypatch):
    monkeypatch.setattr(channel_state_module, "_MAX_RECENT_SOURCES", 2)
    channel_state.bind(chat=channel_chat, target=binding_target, expected_revision=0)
    _, created, _ = channel_state.record_source(chat=channel_chat, source_message_id="original")
    assert created
    for index in range(4):
        channel_state.record_source(chat=channel_chat.model_copy(update={"conversation_id": f"unbound-{index}"}),
            source_message_id=str(index))
    _, created, _ = channel_state.record_source(chat=channel_chat, source_message_id="original")
    assert not created


def test_active_source_protection_follows_execution_release(channel_state, channel_chat, binding_target, monkeypatch):
    monkeypatch.setattr(channel_state_module, "_MAX_RECENT_SOURCES", 2)
    monkeypatch.setattr(channel_state_module, "_MAX_TERMINAL_DELIVERIES", 1)
    binding, _ = channel_state.bind(chat=channel_chat, target=binding_target, expected_revision=0)
    source, _, _ = channel_state.record_source(chat=channel_chat, source_message_id="active")
    channel_state.mark_forwarding(chat=channel_chat, source_message_id="active")
    channel_state.mark_submission(chat=channel_chat, source_message_id="active", status="accepted", turn_id="turn")
    request = ChannelThreadContextRequest(owner=binding_target, source_operation_id=source.operation_id)
    for index in range(4):
        message = f"other-{index}"
        channel_state.record_source(chat=channel_chat, source_message_id=message)
        channel_state.mark_submission(chat=channel_chat, source_message_id=message, status="not_received")
    assert channel_state.thread_context(request).source is not None
    channel_state.release_source(request)
    released = channel_state.snapshot()
    channel_state.release_source(request)
    assert channel_state.snapshot() == released
    channel_state.record_source(chat=channel_chat.model_copy(update={"conversation_id": "unbound"}), source_message_id="prune")
    assert channel_state.thread_context(request).source is None
    with pytest.raises(ConfigConflictError, match="释放"):
        channel_state.begin_send(_request(binding_target, source=source.operation_id), 1)
    # 来源丢失不能换默认聊天，但当前有效绑定仍允许明确选择。
    item, created, _ = channel_state.begin_send(_request(binding_target, source=source.operation_id,
        selected=ChannelReplyTarget(chat=channel_chat, binding_revision=binding.revision)), 1)
    assert created and item.delivery.chat == channel_chat and item.delivery.source_message_id is None


def test_model_cut_multiple_inputs_and_replaced_unique_binding(channel_state, channel_chat, binding_target):
    first, _ = channel_state.bind(chat=channel_chat, target=binding_target, expected_revision=0)
    original = _request(binding_target, unique=first.revision)
    one, _, _ = channel_state.record_source(chat=channel_chat, source_message_id="one")
    two, _, _ = channel_state.record_source(chat=channel_chat, source_message_id="two")
    request = _request(binding_target, source=one.operation_id, operation="same").model_copy(
        update={"steering_operation_ids": [two.operation_id]})
    same, created, _ = channel_state.begin_send(request, 1)
    assert created and same.delivery.chat == channel_chat and same.delivery.source_message_id is None
    other = channel_chat.model_copy(update={"conversation_id": "other"})
    second, _ = channel_state.bind(chat=other, target=binding_target, expected_revision=0)
    three, _, _ = channel_state.record_source(chat=other, source_message_id="three")
    mixed = request.model_copy(update={"operation_id": "mixed", "steering_operation_ids": [three.operation_id]})
    with pytest.raises(ConfigConflictError, match="多个聊天"):
        channel_state.begin_send(mixed, 1)
    explicit, created, _ = channel_state.begin_send(mixed.model_copy(update={
        "target": ChannelReplyTarget(chat=other, binding_revision=second.revision),
    }), 1)
    assert created and explicit.delivery.source_message_id == "three" and explicit.delivery.chat == other
    channel_state.unbind(chat=channel_chat, expected_revision=first.revision)
    with pytest.raises(ConfigConflictError, match="唯一"):
        channel_state.begin_send(original, 1)
    recovered, created, _ = channel_state.begin_send(request, 1)
    assert not created and recovered.delivery.chat == channel_chat
