from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable, Mapping
from datetime import UTC, datetime
from typing import Literal

from app.schemas.internal_v2.node_debug import (
    ExtensionCatalogBindingAuditDTO,
    NodeDebugActionRecordDTO,
    NodeDebugSessionManifestDTO,
)
from app.services.infrastructure.events.event_channel_service import (
    EventChannelService,
    EventChannelSpec,
    channel_name,
)
from app.services.infrastructure.node_debug.runtime_state import NodeDebugRuntime
from app.services.infrastructure.node_debug.session.session_store import (
    NodeDebugSessionStore,
)
from app.services.infrastructure.node_debug.session.snapshot import (
    MAX_NODE_DEBUG_ACTIONS,
    append_pending_debug_action,
)
from app.services.infrastructure.node_debug.session.thread_owner import (
    NodeDebugOwner,
    normalize_node_debug_owner,
)


class NodeDebugSessionState:
    """维护 Thread 调试动作历史与状态通知。"""

    def __init__(
        self,
        *,
        runtimes: Mapping[NodeDebugOwner, NodeDebugRuntime],
        store: NodeDebugSessionStore | None = None,
    ) -> None:
        self._events = EventChannelService().ensure_channel(EventChannelSpec(
            name=channel_name("resource.observe", "node-debug"), overflow_policy="gap", max_queue_size=1,
        ))
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loaded: dict[NodeDebugOwner, object] = {}
        self._runtimes = runtimes
        self._store = store
        self._pending_actions: dict[NodeDebugOwner, list[NodeDebugActionRecordDTO]] = {}

    def notify(self, session_id: str, thread_id: str) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._events.publish, (session_id, thread_id))

    async def changes(self, session_id: str, thread_id: str) -> AsyncIterator[None]:
        self._loop = asyncio.get_running_loop()
        subscription = self._events.subscribe(label="debug-state")
        try:
            yield None
            while True:
                deliveries = (await subscription.next(), *subscription.pending())
                if any(item.gap or item.event == (session_id, thread_id) for item in deliveries):
                    yield None
        finally:
            self._events.unsubscribe(subscription)
            if not self._events.subscriber_ids:
                self._loop = None

    def ensure_loaded(self, session_id: str, thread_id: str) -> None:
        owner = normalize_node_debug_owner(session_id, thread_id)
        if owner in self._loaded:
            return
        manifest = self._store.read_manifest(*owner) if self._store is not None else None
        self._loaded[owner] = object()
        if manifest is not None:
            self.set_pending_actions(
                owner, manifest.actions,
            )

    def action_revision(self, owner: NodeDebugOwner) -> object | None:
        """未加载过的 Thread 不额外登记。首次加载和每次发布均使旧观察失效。"""
        return self._loaded.get(owner)

    def pending_actions(self, owner: NodeDebugOwner) -> list[NodeDebugActionRecordDTO]:
        pending_actions = self._pending_actions.get(owner)
        if pending_actions is None:
            return []
        return [
            action.model_copy(deep=True)
            for action in pending_actions
        ]

    def set_pending_actions(
        self,
        owner: NodeDebugOwner,
        actions: Iterable[NodeDebugActionRecordDTO],
    ) -> None:
        copied = [action.model_copy(deep=True) for action in actions]
        self._pending_actions[owner] = copied[-MAX_NODE_DEBUG_ACTIONS:]

    def replace_pending_action(
        self,
        owner: NodeDebugOwner,
        index: int,
        replacement: NodeDebugActionRecordDTO,
    ) -> None:
        actions = self._pending_actions.get(owner)
        if actions is None:
            actions = self._pending_actions.setdefault(owner, [])
        actions[index] = replacement.model_copy(deep=True)

    def append_pending_action(
        self,
        session_id: str,
        thread_id: str,
        action: str,
        message: str,
        *,
        actor: Literal["human", "ai", "system"],
        tool_name: str | None = None,
        tool_call_id: str | None = None,
        extension_catalog_binding: ExtensionCatalogBindingAuditDTO | None = None,
        result: Literal["success", "error"] = "success",
    ) -> None:
        # 冷恢复也会追加结算动作；必须先加载原 manifest，避免覆盖操作历史。
        self.ensure_loaded(session_id, thread_id)
        owner = normalize_node_debug_owner(session_id, thread_id)
        actions = self._pending_actions.get(owner)
        if actions is None:
            actions = self._pending_actions.setdefault(owner, [])
        append_pending_debug_action(
            actions,
            session_id=session_id,
            thread_id=thread_id,
            action=action,
            message=message,
            actor=actor,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            result=result,
            max_actions=MAX_NODE_DEBUG_ACTIONS,
            extension_catalog_binding=extension_catalog_binding,
        )

    def consume_pending_actions(
        self, owner: NodeDebugOwner
    ) -> list[NodeDebugActionRecordDTO]:
        actions = self.pending_actions(owner)
        self._pending_actions.pop(owner, None)
        return actions

    def write_session_manifest(self, session_id: str, thread_id: str) -> None:
        owner = normalize_node_debug_owner(session_id, thread_id)
        self.notify(session_id, thread_id)
        if self._store is None:
            self._loaded[owner] = object()
            return
        runtime = self._runtimes.get(owner)
        self._store.write_manifest(
            NodeDebugSessionManifestDTO(
                session_id=session_id,
                thread_id=thread_id,
                actions=(
                    [item for item in runtime.actions if isinstance(item, NodeDebugActionRecordDTO)]
                    if runtime is not None else self.pending_actions(owner)
                ),
                updated_at=datetime.now(UTC),
            )
        )
        self._loaded[owner] = object()


__all__ = ["NodeDebugSessionState"]
