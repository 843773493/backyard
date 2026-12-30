"""持久精确 Thread 邮箱；进程内 Event 只唤醒，消息与消费回执全部读控制库。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol

from pydantic import JsonValue

from app.core.session_lifecycle_gate import OperationHolderGate
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.background_work import (
    BackgroundConsumptionState,
    BackgroundMessageBatchDTO,
    BackgroundMessageBatchMetadata,
    BackgroundMessageDTO,
    BackgroundMessageKind,
    BackgroundToolResultIdentity,
)
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.identity.tool_call_identity import (
    provider_tool_call_id,
    software_tool_operation_id,
)
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.background_work_store import BackgroundWorkStore

if TYPE_CHECKING:
    from app.services.orchestration.thread_recovery import ThreadRecovery


class BackgroundToolResultReader(Protocol):
    def committed_tool_result_id(
        self, session_id: str, thread_id: str, model_call_id: str, tool_call_id: str,
    ) -> str | None: ...


class BackgroundMailbox:
    def __init__(self, *, store: BackgroundWorkStore, thread_recovery: ThreadRecovery | None = None) -> None:
        self._store = store
        self._recovery = thread_recovery
        self._consumers = OperationHolderGate(store.sessions_dir, namespace="background_consumers")
        self._waiters: dict[tuple[str, str], set[asyncio.Event]] = {}

    def close_session(self, session_id: str, *, thread_id: str | None = None) -> None:
        active = [key for key, events in self._waiters.items() if key[0] == session_id
                  and (thread_id is None or key[1] == thread_id) and events]
        if active:
            raise RuntimeError(f"后台消息收集尚未排空: session_id={session_id}, owners={active}")
        # durable 邮箱随整个 Session 物理节点删除；关闭连接不丢弃冷历史。

    async def emit(
        self, session_id: str, thread_id: str, content: str, *,
        message_id: str, kind: BackgroundMessageKind | str = BackgroundMessageKind.normal,
        source_id: str | None = None, payload: dict[str, JsonValue] | None = None,
        authorize: Callable[[], None] | None = None,
    ) -> BackgroundMessageDTO:
        if not message_id or not content:
            raise ValueError("message_id 和 content 必须显式提供")
        message = BackgroundMessageDTO(
            message_id=message_id, session_id=session_id, thread_id=thread_id,
            source_id=source_id or message_id,
            kind=BackgroundMessageKind(kind), content=content, payload=payload or {},
            timestamp=datetime.now(UTC),
        )
        def emit() -> BackgroundMessageDTO:
            self._store.resolve_thread(session_id, thread_id)
            with self._store.control(session_id) as control:
                return control.emit_background_message(message)
        with self._recovery.writing(session_id, thread_id) if self._recovery is not None else nullcontext():
            async with self._store.admission(session_id):
                if authorize is not None:
                    await run_sync_shielded(authorize)
                message = await run_sync_shielded(emit)
        for waiter in self._waiters.get((session_id, thread_id), ()):
            waiter.set()
        return message

    def message_under_session_admission(
        self, session_id: str, thread_id: str, message_id: str,
    ) -> BackgroundMessageDTO | None:
        """按精确身份核对原收件，调用方已持会话读取或删除结算准入。"""
        with self._store.control(session_id, read_only=True) as control:
            return control.background_message(thread_id, message_id)

    async def list_messages(
        self, session_id: str, thread_id: str, *,
        source_id: str | None = None, after_message_id: str | None = None, limit: int = 100,
    ) -> list[BackgroundMessageDTO]:
        def read() -> list[BackgroundMessageDTO]:
            self._store.resolve_thread(session_id, thread_id)
            with self._store.control(session_id, read_only=True) as control:
                return control.list_background_messages(thread_id, source_id=source_id,
                                                        after_message_id=after_message_id, limit=limit)
        async with self._store.admission(session_id):
            return await run_sync_shielded(read)

    async def collect(
        self, session_id: str, thread_id: str, *, consumption_id: str,
        source_id: str | None = None, after_message_id: str | None = None,
        timeout_seconds: int = 300, poll_interval_seconds: float = 1.0,
        stop_on_interrupt: bool = True,
        tool_result_identity: BackgroundToolResultIdentity | None = None,
    ) -> BackgroundMessageBatchDTO:
        async with self._consumers.lock_for(f"{session_id}:{consumption_id}"):
            recovery = self._recovery if tool_result_identity is not None else None
            with recovery.writing(session_id, thread_id) if recovery is not None else nullcontext():
                return await self._collect(
                    session_id, thread_id, consumption_id=consumption_id,
                    source_id=source_id, after_message_id=after_message_id,
                    timeout_seconds=timeout_seconds, poll_interval_seconds=poll_interval_seconds,
                    stop_on_interrupt=stop_on_interrupt,
                    tool_result_identity=tool_result_identity,
                )

    async def _collect(
        self, session_id: str, thread_id: str, *, consumption_id: str,
        source_id: str | None, after_message_id: str | None, timeout_seconds: int,
        poll_interval_seconds: float, stop_on_interrupt: bool,
        tool_result_identity: BackgroundToolResultIdentity | None,
    ) -> BackgroundMessageBatchDTO:
        if timeout_seconds <= 0 or poll_interval_seconds <= 0 or not consumption_id:
            raise ValueError("消费 identity 必须显式提供，超时和轮询间隔必须大于 0")
        preimage_hash = sha256_jcs({
            "session_id": session_id, "thread_id": thread_id,
            "source_id": source_id, "after_message_id": after_message_id,
            "timeout_seconds": timeout_seconds, "poll_interval_seconds": poll_interval_seconds,
            "stop_on_interrupt": stop_on_interrupt,
            "tool_result_identity": tool_result_identity.model_dump() if tool_result_identity else None,
        })
        def open_consumption() -> BackgroundConsumptionState:
            self._store.resolve_thread(session_id, thread_id)
            with self._store.control(session_id) as control:
                return control.open_background_consumption(
                    BackgroundMessageBatchMetadata(
                        session_id=session_id, thread_id=thread_id,
                        consumption_id=consumption_id, source_id=source_id,
                        last_message_id=after_message_id, collected_at=datetime.now(UTC),
                        tool_result_identity=tool_result_identity,
                    ), preimage_hash=preimage_hash,
                )
        async with self._store.admission(session_id):
            state = await run_sync_shielded(open_consumption)

        def advance() -> tuple[BackgroundMessageBatchDTO | None, bool]:
            with self._store.control(session_id) as control:
                current, caught_up = control.advance_background_consumption(
                    consumption_id, preimage_hash=preimage_hash, deadline_at=deadline,
                    stop_on_interrupt=stop_on_interrupt,
                )
                batch = (
                    control.get_background_consumption(consumption_id, preimage_hash=preimage_hash)
                    if current.interrupted or current.timed_out else None
                )
                return batch, caught_up
        key = (session_id, thread_id)
        waiter = asyncio.Event()
        self._waiters.setdefault(key, set()).add(waiter)
        # 重启继续原 durable 消费窗口，不能每次重新延长超时。
        remaining_window = timeout_seconds - (datetime.now(UTC) - state.collected_at).total_seconds()
        deadline = asyncio.get_running_loop().time() + max(0, remaining_window)
        try:
            while True:
                waiter.clear()
                async with self._store.admission(session_id):
                    batch, caught_up = await run_sync_shielded(advance)
                if batch is not None:
                    return batch
                if not caught_up:
                    continue
                remaining = max(0, deadline - asyncio.get_running_loop().time())
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=min(remaining, poll_interval_seconds))
                except TimeoutError:
                    # Event 是提示；跨进程 producer 和合并通知都从 durable sequence 对账。
                    continue
        finally:
            self._waiters[key].discard(waiter)
            if not self._waiters[key]:
                del self._waiters[key]

    def acknowledge(self, session_id: str, consumption_id: str) -> None:
        with self._store.control(session_id, read_only=True) as control:
            thread_id = control.background_consumption_thread_id(consumption_id)
        if thread_id is None:
            raise KeyError(consumption_id)
        with (
            self._recovery.writing(session_id, thread_id) if self._recovery is not None else nullcontext(),
            self._store.control(session_id) as control,
        ):
            control.acknowledge_background_consumption(consumption_id)

    def acknowledge_tool_results(
        self, session_id: str, thread_id: str, items: Sequence[CanonicalItemRecord]
    ) -> None:
        """仅供 canonical sink 在真实 append 提交后调用；不从工具返回正文取身份。"""
        consumption_ids: list[str] = []
        for item in items:
            identity = item.projection_identity
            if (
                item.semantic_kind != "tool_result"
                or item.status != "completed"
                or identity is None
                or identity.model_call_id is None
                or item.tool_call_id is None
            ):
                continue
            consumption_ids.append(
                software_tool_operation_id(
                    "background_collect",
                    session_id,
                    thread_id,
                    identity.model_call_id,
                    provider_tool_call_id(identity, item.tool_call_id),
                )
            )
        if not consumption_ids:
            return
        # 内置和扩展工具都能登记消费。按原身份查控制库，普通结果无需竞争写锁。
        with self._store.control(session_id, read_only=True) as reader:
            pending = [key for key in consumption_ids if reader.background_consumption_pending(key)]
        if not pending:
            return
        with (
            self._recovery.writing(session_id, thread_id) if self._recovery is not None else nullcontext(),
            self._store.control(session_id) as control,
        ):
            for consumption_id in pending:
                control.acknowledge_background_consumption(consumption_id)

    async def recover_thread(
        self, session_id: str, thread_id: str, reader: BackgroundToolResultReader,
    ) -> int:
        """只核对指定 Thread 已完成且尚未确认的工具结果消费。"""
        with self._store.control(session_id, read_only=True) as control:
            pending = control.unacknowledged_background_consumptions_for_thread(thread_id)
        acknowledged = 0
        for consumption_id, identity in pending:
            if reader.committed_tool_result_id(
                session_id, thread_id, identity.model_call_id, identity.tool_call_id,
            ) is None:
                continue
            with self._recovery.writing(session_id, thread_id) if self._recovery is not None else nullcontext():
                async with self._store.admission(session_id):
                    with self._store.control(session_id) as control:
                        if not control.background_consumption_pending(consumption_id):
                            continue
                        control.acknowledge_background_consumption(consumption_id)
                    acknowledged += 1
        return acknowledged
