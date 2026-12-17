"""同一 Thread 的可见提醒范围共享确认读取和变更信号。"""

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field

from app.core.exceptions import NotFoundError
from app.core.shielded_cleanup import run_sync_shielded
from app.schemas.internal_v2.thread_notices import (
    ThreadActivityNoticePage,
    ThreadNoticeState,
)
from app.services.business.session_service import SessionService
from app.services.infrastructure.message_stream_store import (
    MessageStreamNotFoundError,
    MessageStreamStore,
)
from app.services.infrastructure.rollout_context.execution.thread_notices import (
    ThreadNoticeStore,
)


@dataclass
class _Observation:
    watchers: int = 0
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    read_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    state: ThreadNoticeState | None = None


class ThreadNoticeService:
    def __init__(
        self, *, sessions: SessionService, store: ThreadNoticeStore, streams: MessageStreamStore,
        compaction_failure: Callable[[str, str, str], bool],
    ) -> None:
        self._sessions = sessions
        self._store = store
        self._streams = streams
        self._compaction_failure = compaction_failure
        self._observations: dict[tuple[str, str], dict[frozenset[str], _Observation]] = {}

    async def activities(
        self, session_id: str, thread_id: str, *,
        turn_id: str | None = None, execution_id: str | None = None,
        after: str | None = None, before: str | None = None,
    ) -> ThreadActivityNoticePage:
        async with self._sessions.session_read_admission(session_id):
            await self._sessions.resolve_thread(session_id, thread_id)
            try:
                if (cursor := before or after) is not None:
                    return await self._streams.adjacent_activity_notices(session_id, thread_id, cursor, newer=before is not None)
                if turn_id is None:
                    raise ValueError("读取活动提醒缺少 Turn 身份")
                return await self._streams.failed_activity_notices(session_id, thread_id, turn_id, execution_id=execution_id)
            except MessageStreamNotFoundError as error:
                raise NotFoundError(str(error)) from error

    async def snapshot(self, session_id: str, thread_id: str, notice_ids: list[str]) -> ThreadNoticeState:
        async with self._sessions.session_read_admission(session_id):
            await self._sessions.resolve_thread(session_id, thread_id)
            return await run_sync_shielded(self._store.snapshot, session_id, thread_id, notice_ids)

    async def acknowledge(self, session_id: str, thread_id: str, notice_ids: list[str]) -> ThreadNoticeState:
        async with self._sessions.session_write_admission(session_id, thread_id=thread_id):
            await self._sessions.resolve_thread(session_id, thread_id)
            existing = await run_sync_shielded(self._store.snapshot, session_id, thread_id, notice_ids)
            remaining = set(notice_ids) - set(existing.acknowledged_ids)
            if not remaining:
                return existing
            accepted = await self._verify(session_id, thread_id, remaining)
            if accepted:
                try:
                    state = await run_sync_shielded(
                        self._store.acknowledge, session_id, thread_id, notice_ids, accepted,
                    )
                finally:
                    # 取消时同步事务也已结算。直接使受影响范围失效，无需通知入队。
                    self._invalidate(session_id, thread_id, accepted)
            else:
                state = existing
            return state.model_copy(update={"rejected_ids": sorted(remaining - accepted)})

    async def _verify(self, session_id: str, thread_id: str, requested: set[str]) -> set[str]:
        execution_ids = {item for item in requested if item.startswith("execution:")}
        accepted = await run_sync_shielded(self._store.failed_executions, session_id, thread_id, execution_ids) if execution_ids else set()
        activity_scopes: dict[str, set[str]] = {}
        for item in requested - execution_ids:
            kind, _, source = item.partition(":")
            if kind == "compaction":
                if await run_sync_shielded(self._compaction_failure, session_id, thread_id, source):
                    accepted.add(item)
            else:
                stream_id, separator, _ = source.partition(":")
                if separator and stream_id:
                    activity_scopes.setdefault(stream_id, set()).add(item)
        for stream_id, activity_ids in activity_scopes.items():
            matches = await self._streams.verify_activity_notices(session_id, thread_id, stream_id, activity_ids)
            accepted.update(matches)
        return accepted

    def _invalidate(self, session_id: str, thread_id: str, notice_ids: set[str]) -> None:
        for scope, observation in self._observations.get((session_id, thread_id), {}).items():
            if not scope.isdisjoint(notice_ids):
                observation.state = None
                observation.changed.set()
                observation.changed = asyncio.Event()

    async def observe(self, session_id: str, thread_id: str, notice_ids: list[str]) -> AsyncIterator[ThreadNoticeState]:
        scope = frozenset(notice_ids)
        owner = (session_id, thread_id)
        scopes = self._observations.setdefault(owner, {})
        observation = scopes.get(scope)
        if observation is None:
            observation = scopes[scope] = _Observation()
        observation.watchers += 1
        try:
            previous = None
            while True:
                async with observation.read_lock:
                    changed = observation.changed
                    state = observation.state
                    if state is None:
                        state = await self.snapshot(session_id, thread_id, notice_ids)
                        if changed is not observation.changed:
                            continue
                        observation.state = state
                if state != previous:
                    yield state
                    previous = state
                await changed.wait()
        finally:
            observation.watchers -= 1
            if not observation.watchers:
                del scopes[scope]
                if not scopes:
                    del self._observations[owner]
