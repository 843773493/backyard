"""通道绑定及近期交接事实；复用 Gateway ``gateway_config`` 单行 KV。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from app.core.sqlite_state import utc_now_text
from app.gateway.control.gateway_state import GatewayStateStore
from app.schemas.gateway.channels import (
    ChannelBindingDTO,
    ChannelBindingTarget,
    ChannelChatIdentity,
    ChannelDeliveryDTO,
    ChannelFailureDTO,
    ChannelMessageSendRequest,
    ChannelReplyTarget,
    ChannelRuntimeSender,
    ChannelThreadContextDTO,
    ChannelThreadContextRequest,
)
from app.services.infrastructure.config.state import ConfigConflictError, dump_json

_STATE_KEY = "gateway_channels"
_STRUCTURE_VERSION = 2
_MAX_RECENT_SOURCES = 512
_MAX_TERMINAL_DELIVERIES = 256
_TERMINAL_DELIVERY_STATES = frozenset({
    "accepted", "not_received", "sent", "partial", "failed", "cancelled", "unknown",
})
_ACTIVE_DELIVERY_STATES = frozenset({
    "preparing", "forwarding", "sending",
})
T = TypeVar("T")


class _StoredSource(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    source_key: str
    source_message_id: str
    sender: ChannelRuntimeSender | None = None
    source_sequence: int = Field(default=0, ge=0)
    chat: ChannelChatIdentity
    state: Literal[
        "discovered", "preparing", "forwarding", "accepted", "not_received", "terminal", "unknown",
    ]
    target: ChannelBindingTarget | None = None
    binding_revision: int | None = Field(default=None, ge=1)
    operation_id: str | None = None
    turn_id: str | None = None
    updated_at: str


class _StoredDelivery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    delivery: ChannelDeliveryDTO
    target: ChannelBindingTarget
    binding_revision: int = Field(ge=1)
    binding: ChannelBindingDTO | None = None
    active_segment: int | None = Field(default=None, ge=0)
    source_sequence: int | None = Field(default=None, ge=1)


class _ChannelState(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    revision: int = Field(default=0, ge=0)
    bindings: dict[str, ChannelBindingDTO] = Field(default_factory=dict)
    sources: dict[str, _StoredSource] = Field(default_factory=dict)
    deliveries: dict[str, _StoredDelivery] = Field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _ThreadContexts:
    payload: bytes
    bindings: dict[ChannelBindingTarget, list[ChannelBindingDTO]]
    sources: dict[tuple[ChannelBindingTarget, str], _StoredSource]


def _stable_chat_payload(chat: ChannelChatIdentity) -> list[str]:
    return [
        chat.provider.package_id,
        chat.provider.plugin_id,
        chat.provider.provider_id,
        chat.account_id,
        chat.tenant_id or "",
        chat.conversation_kind,
        chat.conversation_id,
        chat.topic_id or "",
    ]


def chat_state_key(chat: ChannelChatIdentity) -> str:
    raw = json.dumps(_stable_chat_payload(chat), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def source_state_key(chat: ChannelChatIdentity, source_message_id: str) -> str:
    raw = json.dumps([*_stable_chat_payload(chat), source_message_id], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def source_operation_id(chat: ChannelChatIdentity, source_message_id: str) -> str:
    return "channel_" + source_state_key(chat, source_message_id)[:48]



class ChannelStateOwner:
    """一行 KV 的同步事务 owner；调用方负责异步业务锁及发布实时变更。"""

    def __init__(self, store: GatewayStateStore) -> None:
        self._store = store
        self._contexts: _ThreadContexts | None = None
        self._ensure_initialized()

    @staticmethod
    def _read_payload(connection) -> bytes | None:
        row = connection.execute(
            "SELECT config_version,CAST(payload_json AS BLOB) FROM gateway_config WHERE config_key=?",
            (_STATE_KEY,),
        ).fetchone()
        if row is None:
            return None
        if int(row[0]) != _STRUCTURE_VERSION:
            raise RuntimeError(f"通道 KV 结构版本不受支持: {row[0]}")
        return row[1]

    @staticmethod
    def _decode(raw: bytes | None) -> _ChannelState:
        if raw is None:
            return _ChannelState()
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as error:
            raise RuntimeError("通道 KV JSON 无效") from error
        return _ChannelState.model_validate(payload)

    def _read_row(self, connection) -> _ChannelState:
        return self._decode(self._read_payload(connection))

    @staticmethod
    def _pruned(state: _ChannelState) -> _ChannelState:
        deliveries = dict(state.deliveries)
        terminal = sorted(
            (item for item in deliveries.values() if item.delivery.status in _TERMINAL_DELIVERY_STATES),
            key=lambda item: (item.delivery.updated_at, item.delivery.operation_id),
        )
        for item in terminal[:max(0, len(terminal) - _MAX_TERMINAL_DELIVERIES)]:
            deliveries = {key: value for key, value in deliveries.items() if value is not item}

        sources = dict(state.sources)
        if len(sources) > _MAX_RECENT_SOURCES:
            protected = {
                key for key, source in sources.items()
                # 回执仍保留时，不能先删去重来源并让重复事件覆盖已结清的发送事实。
                if key in deliveries or source.state in {"preparing", "forwarding", "accepted"}
            }
            removable = sorted(
                (source for key, source in sources.items() if key not in protected),
                key=lambda item: (item.updated_at, item.source_key),
            )
            for source in removable[:max(0, len(sources) - _MAX_RECENT_SOURCES)]:
                sources.pop(source.source_key, None)

        return state.model_copy(update={"sources": sources, "deliveries": deliveries})

    def _ensure_initialized(self) -> None:
        self._mutate(lambda state: (state, None, False), initialize=True)

    def _mutate(
        self,
        mutate: Callable[[_ChannelState], tuple[_ChannelState, T, bool]],
        *,
        initialize: bool = False,
    ) -> tuple[T, int]:
        connection = self._store.connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            before = self._read_row(connection)
            after, result, changed = mutate(before)
            if changed:
                after = self._pruned(after.model_copy(update={"revision": before.revision + 1}))
            row_exists = connection.execute(
                "SELECT 1 FROM gateway_config WHERE config_key=?", (_STATE_KEY,),
            ).fetchone() is not None
            if changed or initialize and not row_exists:
                connection.execute(
                    """
                    INSERT INTO gateway_config(config_key,config_version,payload_json,updated_at)
                    VALUES (?,?,?,?)
                    ON CONFLICT(config_key) DO UPDATE SET
                        config_version=excluded.config_version,
                        payload_json=excluded.payload_json,
                        updated_at=excluded.updated_at
                    """,
                    (
                        _STATE_KEY,
                        _STRUCTURE_VERSION,
                        dump_json(after.model_dump(mode="json")),
                        utc_now_text(),
                    ),
                )
            connection.execute("COMMIT")
            if changed:
                self._contexts = None
            return result, after.revision
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def snapshot(self) -> tuple[int, tuple[ChannelBindingDTO, ...], tuple[ChannelDeliveryDTO, ...]]:
        connection = self._store.connection()
        try:
            state = self._read_row(connection)
        finally:
            connection.close()
        return (
            state.revision,
            tuple(sorted(state.bindings.values(), key=lambda item: chat_state_key(item.chat))),
            tuple(sorted(
                (item.delivery.model_copy(update={
                    "target": item.target,
                    "binding_revision": item.binding_revision,
                    "direction": "inbound" if item.binding is None else "outbound",
                }) for item in state.deliveries.values()),
                key=lambda item: (item.updated_at, item.operation_id),
                reverse=True,
            )),
        )

    def revision(self) -> int:
        return self.snapshot()[0]

    def touch(self) -> int:
        _, revision = self._mutate(lambda state: (state, None, True))
        return revision

    def binding(self, chat: ChannelChatIdentity) -> ChannelBindingDTO | None:
        connection = self._store.connection()
        try:
            return self._read_row(connection).bindings.get(chat_state_key(chat))
        finally:
            connection.close()

    @staticmethod
    def _cancel_delivery(item: _StoredDelivery, *, code: str, message: str, now: str) -> _StoredDelivery:
        failure = ChannelFailureDTO(code=code, message=message, retryable=False)
        # 平台已经开始发送后必须等待真实回执；把撤销原因留在同一 delivery，
        # 当前 segment 结清后据此阻止剩余 segment，重启也不会丢失资格撤销事实。
        if item.active_segment is not None:
            return item.model_copy(update={
                "delivery": item.delivery.model_copy(update={
                    "updated_at": now,
                    "failure": failure,
                }),
            })
        delivery = item.delivery.model_copy(update={
            "status": "partial" if item.delivery.sent_segments else "cancelled",
            "updated_at": now,
            "failure": failure,
        })
        return item.model_copy(update={"delivery": delivery, "active_segment": None})

    @staticmethod
    def _settle_source(
        sources: dict[str, _StoredSource],
        key: str,
        *,
        status: str,
        now: str,
    ) -> None:
        source = sources.get(key)
        if source is not None and status in _TERMINAL_DELIVERY_STATES:
            sources[key] = source.model_copy(update={
                "state": "unknown" if status == "unknown" else "terminal",
                "updated_at": now,
            })

    def bind(
        self,
        *,
        chat: ChannelChatIdentity,
        target: ChannelBindingTarget,
        expected_revision: int,
    ) -> tuple[ChannelBindingDTO, int]:
        key = chat_state_key(chat)

        def mutate(state: _ChannelState) -> tuple[_ChannelState, ChannelBindingDTO, bool]:
            previous = state.bindings.get(key)
            actual = previous.revision if previous is not None else 0
            if actual != expected_revision:
                raise ConfigConflictError(
                    f"通道绑定 revision 冲突: expected={expected_revision}, actual={actual}"
                )
            now = utc_now_text()
            binding = ChannelBindingDTO(
                chat=chat,
                target=target,
                revision=state.revision + 1,
                created_at=previous.created_at if previous is not None else now,
                updated_at=now,
            )
            bindings = {**state.bindings, key: binding}
            deliveries = dict(state.deliveries)
            sources = dict(state.sources)
            for delivery_key, item in deliveries.items():
                if (chat_state_key(item.delivery.chat) == key
                        and item.delivery.status in _ACTIVE_DELIVERY_STATES):
                    updated = self._cancel_delivery(
                        item,
                        code="binding_changed",
                        message="聊天绑定已变化，原执行不会转投新目标",
                        now=now,
                    )
                    deliveries[delivery_key] = updated
                    self._settle_source(
                        sources, delivery_key, status=updated.delivery.status, now=now,
                    )
            return state.model_copy(update={
                "bindings": bindings,
                "sources": sources,
                "deliveries": deliveries,
            }), binding, True

        return self._mutate(mutate)

    def unbind(self, *, chat: ChannelChatIdentity, expected_revision: int) -> int:
        key = chat_state_key(chat)

        def mutate(state: _ChannelState) -> tuple[_ChannelState, None, bool]:
            previous = state.bindings.get(key)
            actual = previous.revision if previous is not None else 0
            if previous is None or actual != expected_revision:
                raise ConfigConflictError(
                    f"通道绑定 revision 冲突: expected={expected_revision}, actual={actual}"
                )
            now = utc_now_text()
            bindings = dict(state.bindings)
            bindings.pop(key)
            deliveries = dict(state.deliveries)
            sources = dict(state.sources)
            for delivery_key, item in deliveries.items():
                if (chat_state_key(item.delivery.chat) == key
                        and item.delivery.status in _ACTIVE_DELIVERY_STATES):
                    updated = self._cancel_delivery(
                        item,
                        code="binding_removed",
                        message="聊天已解绑，原执行结果不再发送",
                        now=now,
                    )
                    deliveries[delivery_key] = updated
                    self._settle_source(
                        sources, delivery_key, status=updated.delivery.status, now=now,
                    )
            return state.model_copy(update={
                "bindings": bindings,
                "sources": sources,
                "deliveries": deliveries,
            }), None, True

        _, revision = self._mutate(mutate)
        return revision

    def remove_account(self, *, account_id: str) -> int:
        def mutate(state: _ChannelState) -> tuple[_ChannelState, None, bool]:
            bindings = {
                key: binding for key, binding in state.bindings.items()
                if binding.chat.account_id != account_id
            }
            now = utc_now_text()
            deliveries = dict(state.deliveries)
            sources = dict(state.sources)
            for key, item in deliveries.items():
                if item.delivery.chat.account_id == account_id and item.delivery.status in _ACTIVE_DELIVERY_STATES:
                    updated = self._cancel_delivery(
                        item,
                        code="account_deleted",
                        message="通道账号已删除，原执行结果不再发送",
                        now=now,
                    )
                    deliveries[key] = updated
                    self._settle_source(sources, key, status=updated.delivery.status, now=now)
            changed = (
                bindings != state.bindings
                or sources != state.sources
                or deliveries != state.deliveries
            )
            return state.model_copy(update={
                "bindings": bindings,
                "sources": sources,
                "deliveries": deliveries,
            }), None, changed

        _, revision = self._mutate(mutate)
        return revision

    def stop_account(self, *, account_id: str, code: str, message: str) -> int:
        """撤销账号的新发送资格；已交给平台的 segment 继续等待真实回执。"""

        def mutate(state: _ChannelState) -> tuple[_ChannelState, None, bool]:
            now = utc_now_text()
            deliveries = dict(state.deliveries)
            sources = dict(state.sources)
            for key, item in deliveries.items():
                if item.delivery.chat.account_id == account_id and item.delivery.status in _ACTIVE_DELIVERY_STATES:
                    updated = self._cancel_delivery(
                        item,
                        code=code,
                        message=message,
                        now=now,
                    )
                    deliveries[key] = updated
                    self._settle_source(sources, key, status=updated.delivery.status, now=now)
            changed = sources != state.sources or deliveries != state.deliveries
            return state.model_copy(update={
                "sources": sources,
                "deliveries": deliveries,
            }), None, changed

        _, revision = self._mutate(mutate)
        return revision

    def record_source(
        self,
        *,
        chat: ChannelChatIdentity,
        source_message_id: str,
        sender: ChannelRuntimeSender | None = None,
    ) -> tuple[_StoredSource, bool, int]:
        key = source_state_key(chat, source_message_id)

        def mutate(state: _ChannelState) -> tuple[_ChannelState, tuple[_StoredSource, bool], bool]:
            existing = state.sources.get(key)
            if existing is not None:
                return state, (existing, False), False
            now = utc_now_text()
            binding = state.bindings.get(chat_state_key(chat))
            source = _StoredSource(
                source_key=key,
                source_message_id=source_message_id,
                sender=sender,
                chat=chat,
                state="discovered" if binding is None else "preparing",
                target=binding.target if binding is not None else None,
                binding_revision=binding.revision if binding is not None else None,
                operation_id=source_operation_id(chat, source_message_id) if binding is not None else None,
                updated_at=now,
            )
            sources = {**state.sources, key: source}
            deliveries = dict(state.deliveries)
            if binding is not None:
                deliveries[key] = _StoredDelivery(
                    delivery=ChannelDeliveryDTO(
                        source_message_id=source_message_id,
                        chat=chat,
                        operation_id=source.operation_id or "",
                        status="preparing",
                        sent_segments=0,
                        total_segments=0,
                        updated_at=now,
                    ),
                    target=binding.target,
                    binding_revision=binding.revision,
                )
            return state.model_copy(update={"sources": sources, "deliveries": deliveries}), (source, True), True

        (source, created), revision = self._mutate(mutate)
        return source, created, revision

    def delivery_record(self, chat: ChannelChatIdentity, source_message_id: str) -> _StoredDelivery | None:
        connection = self._store.connection()
        try:
            return self._read_row(connection).deliveries.get(source_state_key(chat, source_message_id))
        finally:
            connection.close()

    def pending_deliveries(self) -> tuple[_StoredDelivery, ...]:
        connection = self._store.connection()
        try:
            state = self._read_row(connection)
        finally:
            connection.close()
        return tuple(
            item for item in state.deliveries.values()
            if item.delivery.status in _ACTIVE_DELIVERY_STATES
        )

    def mark_forwarding(self, *, chat: ChannelChatIdentity, source_message_id: str) -> tuple[_StoredDelivery, int]:
        key = source_state_key(chat, source_message_id)

        def mutate(state: _ChannelState) -> tuple[_ChannelState, _StoredDelivery, bool]:
            source = state.sources.get(key)
            item = state.deliveries.get(key)
            if source is None or item is None or source.state != "preparing" or item.delivery.status != "preparing":
                raise ConfigConflictError("通道来源没有取得唯一 Workspace 转发资格")
            now = utc_now_text()
            source = source.model_copy(update={"state": "forwarding", "updated_at": now})
            item = item.model_copy(update={"delivery": item.delivery.model_copy(update={
                "status": "forwarding", "updated_at": now,
            })})
            return state.model_copy(update={
                "sources": {**state.sources, key: source},
                "deliveries": {**state.deliveries, key: item},
            }), item, True

        return self._mutate(mutate)

    def mark_submission(
        self,
        *,
        chat: ChannelChatIdentity,
        source_message_id: str,
        status: Literal["accepted", "not_received", "unknown"],
        turn_id: str | None = None,
        failure: ChannelFailureDTO | None = None,
    ) -> tuple[_StoredDelivery, bool, int]:
        key = source_state_key(chat, source_message_id)

        def mutate(
            state: _ChannelState,
        ) -> tuple[_ChannelState, tuple[_StoredDelivery, bool], bool]:
            source = state.sources.get(key)
            item = state.deliveries.get(key)
            if source is None or item is None:
                raise KeyError("通道来源近期记录不存在")
            if item.delivery.status not in {"preparing", "forwarding"}:
                return state, (item, False), False
            now = utc_now_text()
            source_state = "terminal" if source.state == "terminal" else status
            source = source.model_copy(update={
                "state": source_state,
                "turn_id": turn_id,
                "updated_at": now,
            })
            delivery_status = status
            item = item.model_copy(update={"delivery": item.delivery.model_copy(update={
                "turn_id": turn_id,
                "status": delivery_status,
                "updated_at": now,
                "failure": failure,
            })})
            return state.model_copy(update={
                "sources": {**state.sources, key: source},
                "deliveries": {**state.deliveries, key: item},
            }), (item, True), True

        (item, transitioned), revision = self._mutate(mutate)
        return item, transitioned, revision

    def thread_context(self, request: ChannelThreadContextRequest) -> ChannelThreadContextDTO:
        connection = self._store.connection()
        try:
            payload = self._read_payload(connection)
        finally:
            connection.close()
        if payload is None:
            raise RuntimeError("通道 KV 未初始化")
        # 换代期间另一 Gateway 也可提交；精确比对已发布行，避免用时间戳或进程内序号推断版本。
        contexts = self._contexts
        if contexts is None or contexts.payload != payload:
            state = self._decode(payload)
            by_target: dict[ChannelBindingTarget, list[ChannelBindingDTO]] = {}
            for binding in state.bindings.values():
                by_target.setdefault(binding.target, []).append(binding)
            contexts = _ThreadContexts(payload, by_target, {
                (item.target, item.operation_id): item for item in state.sources.values()
                if item.target is not None and item.operation_id is not None
            })
            self._contexts = contexts
        source = contexts.sources.get((request.owner, request.source_operation_id))
        return ChannelThreadContextDTO(
            owner=request.owner, bindings=contexts.bindings.get(request.owner, []),
            source=ChannelReplyTarget(chat=source.chat, binding_revision=source.binding_revision)
                if source is not None and source.binding_revision is not None else None,
            source_message_id=source.source_message_id if source is not None else None,
            source_sender=source.sender if source is not None else None,
        )

    def release_source(self, request: ChannelThreadContextRequest) -> None:
        """原执行 owner 收尾后释放来源保护；保留近期事实，不扫描或观察 Turn。"""
        def mutate(state: _ChannelState) -> tuple[_ChannelState, None, bool]:
            sources = dict(state.sources)
            for key, source in sources.items():
                if source.operation_id == request.source_operation_id and source.target == request.owner and source.state != "terminal":
                    # Workspace 接收回执可能晚于执行收尾，先释放保护，迟到回执不复活来源。
                    sources[key] = source.model_copy(update={"state": "terminal", "updated_at": utc_now_text()})
                    return state.model_copy(update={"sources": sources}), None, True
            return state, None, False
        self._mutate(mutate)

    def begin_send(
        self, request: ChannelMessageSendRequest, total_segments: int,
    ) -> tuple[_StoredDelivery, bool, int]:
        """在原 KV 事务内冻结绑定；重复 operation 永不重新取得发送资格。"""
        key = request.operation_id

        def mutate(state: _ChannelState) -> tuple[_ChannelState, tuple[_StoredDelivery, bool], bool]:
            existing = state.deliveries.get(key)
            if existing is not None:
                if existing.target != request.owner:
                    raise ConfigConflictError("通道发送 operation 不属于当前 Thread")
                return state, (existing, False), False
            operations = set(request.steering_operation_ids)
            if request.source_operation_id.startswith("channel_"):
                operations.add(request.source_operation_id)
            sources = [entry for entry in state.sources.values()
                       if entry.target == request.owner and entry.operation_id in operations]
            selected = request.target
            if selected is None and operations:
                if len(sources) != len(operations):
                    raise ConfigConflictError("原通道来源已释放或不属于此 Thread，不能重新选择默认目标")
                if len({(entry.chat.stable_key, entry.binding_revision) for entry in sources}) != 1:
                    raise ConfigConflictError("本次输入来自多个聊天，请显式选择 target")
                selected = ChannelReplyTarget(chat=sources[0].chat, binding_revision=sources[0].binding_revision)
            if selected is None:
                candidates = [binding for binding in state.bindings.values() if binding.target == request.owner]
                if len(candidates) != 1 or candidates[0].revision != request.unique_binding_revision:
                    raise ConfigConflictError("当前 Thread 没有与原请求一致的唯一通道绑定，请显式选择有效 target")
                binding = candidates[0]
            else:
                binding = state.bindings.get(chat_state_key(selected.chat))
                if binding is None or binding.revision != selected.binding_revision or binding.target != request.owner:
                    raise ConfigConflictError("通道 target 已失效或不属于当前 Thread，请重新选择")
            matching = [entry for entry in sources if entry.chat.stable_key == binding.chat.stable_key
                        and entry.binding_revision == binding.revision]
            reply = matching[0].source_message_id if len(matching) == 1 and len(sources) == len(operations) else None
            item = _StoredDelivery(
                delivery=ChannelDeliveryDTO(
                    source_message_id=reply,
                    chat=binding.chat, operation_id=key, status="unknown" if request.recovery else "sending",
                    sent_segments=0, total_segments=total_segments, updated_at=utc_now_text(),
                    failure=ChannelFailureDTO(code="send_history_unavailable",
                        message="原发送事实已不可确认，不会重新发送", retryable=False) if request.recovery else None,
                ), target=request.owner, binding_revision=binding.revision, binding=binding,
            )
            return state.model_copy(update={"deliveries": {**state.deliveries, key: item}}), (item, not request.recovery), True

        (item, created), revision = self._mutate(mutate)
        return item, created, revision

    def send_record(self, operation_id: str) -> _StoredDelivery:
        connection = self._store.connection()
        try:
            return self._read_row(connection).deliveries[operation_id]
        finally:
            connection.close()

    def qualify_segment(
        self,
        *,
        operation_id: str,
        segment_index: int,
        total_segments: int,
    ) -> tuple[_StoredDelivery, int]:
        key = operation_id

        def mutate(state: _ChannelState) -> tuple[_ChannelState, _StoredDelivery, bool]:
            item = state.deliveries.get(key)
            binding = state.bindings.get(chat_state_key(item.delivery.chat)) if item is not None else None
            if item is None:
                raise KeyError("通道投递近期记录不存在")
            if (binding is None or binding.revision != item.binding_revision
                    or binding.target != item.target):
                raise ConfigConflictError("通道绑定已变化，拒绝发送原执行结果")
            delivery = item.delivery
            if (item.active_segment is not None or delivery.failure is not None
                    or delivery.status != "sending"
                    or segment_index != delivery.sent_segments or total_segments <= segment_index
                    or delivery.total_segments not in {0, total_segments}):
                raise ConfigConflictError("通道 segment 已开始、顺序错误或投递已结清")
            now = utc_now_text()
            sources = state.sources
            source_sequence = None
            if delivery.source_message_id is not None:
                source_key = source_state_key(delivery.chat, delivery.source_message_id)
                source = sources.get(source_key)
                if source is None:
                    raise ConfigConflictError("原发送来源已不可确认，不能重新领取来源序号")
                source_sequence = source.source_sequence + 1
                sources = {**sources, source_key: source.model_copy(update={"source_sequence": source_sequence})}
            item = item.model_copy(update={
                "active_segment": segment_index,
                "source_sequence": source_sequence,
                "delivery": delivery.model_copy(update={
                    "status": "sending",
                    "total_segments": total_segments,
                    "updated_at": now,
                }),
            })
            return state.model_copy(update={"sources": sources, "deliveries": {**state.deliveries, key: item}}), item, True

        return self._mutate(mutate)

    def finish_segment(
        self,
        *,
        operation_id: str,
        segment_index: int,
        result: Literal["sent", "failed", "unknown"],
        failure: ChannelFailureDTO | None = None,
        platform_message_id: str | None = None,
    ) -> tuple[_StoredDelivery, int]:
        key = operation_id

        def mutate(state: _ChannelState) -> tuple[_ChannelState, _StoredDelivery, bool]:
            item = state.deliveries.get(key)
            if item is None or item.active_segment != segment_index:
                raise ConfigConflictError("通道 segment 终态不属于当前发送资格")
            delivery = item.delivery
            sent = delivery.sent_segments + (result == "sent")
            terminal_failure = failure
            binding = state.bindings.get(chat_state_key(item.delivery.chat)) if item is not None else None
            binding_changed = (
                binding is None
                or binding.revision != item.binding_revision
                or binding.target != item.target
            )
            revoked = delivery.failure
            if revoked is None and binding_changed:
                revoked = ChannelFailureDTO(
                    code="binding_changed",
                    message="平台已确认当前片段发送成功，但绑定已变化，剩余片段不会发送",
                    retryable=False,
                )
            if result == "sent" and revoked is not None and sent < delivery.total_segments:
                status = "partial"
                terminal_failure = revoked
            elif result == "sent":
                status = "sent" if sent == delivery.total_segments else "sending"
            elif result == "unknown":
                status = "unknown"
            else:
                status = "partial" if sent or delivery.sent_segments else "failed"
            now = utc_now_text()
            item = item.model_copy(update={
                "active_segment": None,
                "delivery": delivery.model_copy(update={
                    "status": status,
                    "sent_segments": sent,
                    "platform_message_ids": [*delivery.platform_message_ids, *([platform_message_id] if platform_message_id else [])],
                    "updated_at": now,
                    "failure": terminal_failure,
                }),
            })
            sources = state.sources
            if status in _TERMINAL_DELIVERY_STATES and key in sources:
                sources = {**sources, key: sources[key].model_copy(update={
                    "state": "terminal" if status != "unknown" else "unknown",
                    "updated_at": now,
                })}
            return state.model_copy(update={
                "sources": sources,
                "deliveries": {**state.deliveries, key: item},
            }), item, True

        return self._mutate(mutate)

    def settle_without_send(
        self,
        *,
        operation_id: str,
        status: Literal["partial", "failed", "cancelled", "unknown"],
        failure: ChannelFailureDTO | None = None,
    ) -> tuple[_StoredDelivery, int]:
        key = operation_id

        def mutate(state: _ChannelState) -> tuple[_ChannelState, _StoredDelivery, bool]:
            item = state.deliveries.get(key)
            if item is None or item.delivery.status in _TERMINAL_DELIVERY_STATES:
                raise ConfigConflictError("通道投递已经结清或不存在")
            if item.active_segment is not None:
                raise ConfigConflictError("通道 segment 正在发送，不能由其他观察者结清")
            now = utc_now_text()
            item = item.model_copy(update={
                "active_segment": None,
                "delivery": item.delivery.model_copy(update={
                    "status": status,
                    "updated_at": now,
                    "failure": failure,
                }),
            })
            source = state.sources.get(key)
            sources = state.sources if source is None else {**state.sources, key: source.model_copy(update={
                "state": "unknown" if status == "unknown" else "terminal",
                "updated_at": now,
            })}
            return state.model_copy(update={
                "sources": sources,
                "deliveries": {**state.deliveries, key: item},
            }), item, True

        return self._mutate(mutate)

    def recover_interrupted_sends(self) -> int:
        """重启时只结清已开始发送，不重放任何已交给平台的 segment。"""

        def mutate(state: _ChannelState) -> tuple[_ChannelState, None, bool]:
            deliveries = dict(state.deliveries)
            sources = dict(state.sources)
            changed = False
            now = utc_now_text()
            for key, item in deliveries.items():
                delivery = item.delivery
                if item.active_segment is not None:
                    status = "unknown"
                    failure = ChannelFailureDTO(
                        code="send_interrupted",
                        message="平台发送已开始但未取得终态，结果未知且不会自动重放",
                        retryable=False,
                    )
                elif delivery.status == "sending":
                    status = "partial" if delivery.sent_segments else "failed"
                    failure = ChannelFailureDTO(
                        code="send_interrupted",
                        message="长回复发送中断，已发送部分不会自动续发",
                        retryable=False,
                    )
                else:
                    continue
                deliveries[key] = item.model_copy(update={
                    "active_segment": None,
                    "delivery": delivery.model_copy(update={
                        "status": status,
                        "updated_at": now,
                        "failure": failure,
                    }),
                })
                self._settle_source(sources, key, status=status, now=now)
                changed = True
            return state.model_copy(update={
                "sources": sources,
                "deliveries": deliveries,
            }), None, changed

        _, revision = self._mutate(mutate)
        return revision


__all__ = [
    "ChannelStateOwner",
    "chat_state_key",
    "source_operation_id",
    "source_state_key",
]
