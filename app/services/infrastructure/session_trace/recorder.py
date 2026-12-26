from __future__ import annotations

from app.abstractions.job_event_bus import JobEventBusProtocol
from app.abstractions.trace_event_sink import TraceEventSinkProtocol
from app.core.key_lock_pool import KeyLockPool
from app.schemas.event import Event

# Job 已经到达终态后不再发布任何事件，其 job_id -> session_id 映射可以就地回收。
_TERMINAL_JOB_EVENT_TYPES = frozenset(
    {"job_completed", "job_failed", "job_cancelled"}
)


class TraceEventRecorder:
    """将 JobEventBus 的事件同步写入权威会话 trace。"""

    def __init__(
        self,
        *,
        bus: JobEventBusProtocol,
        store: TraceEventSinkProtocol,
    ) -> None:
        self._bus = bus
        self._store = store
        # job_id -> session_id 只服务于「payload 不带 session_id 的进程内事件」，
        # Job 终态后即可回收，上界不随历史 Job 数增长。
        self._job_sessions: dict[str, str] = {}
        self._session_locks = KeyLockPool()
        self._started = False

    async def start(self) -> None:
        if self._started:
            return
        await self._bus.register_durable_listener(self._handle_event)
        self._started = True

    async def stop(self) -> None:
        if not self._started:
            return
        await self._bus.unregister_durable_listener(self._handle_event)
        self._started = False

    async def _handle_event(self, event: Event) -> None:
        session_id = self._resolve_session_id(event)
        if not session_id:
            raise RuntimeError(
                "无法持久化缺少 session_id 的事件: "
                f"event_id={event.event_id} type={event.type} job_id={event.job_id}"
            )

        async with self._session_locks.lock_for(session_id):
            await self._store.append(session_id, event)
            if event.type in {"job_created", "job_started"}:
                # 恢复沿原 Job 发布真实 started，不重造 created；持久写入成功后
                # 重建本进程的事件路由，供同一 publisher 的全部后续事件使用。
                self._job_sessions[event.job_id] = session_id
            elif event.type in _TERMINAL_JOB_EVENT_TYPES:
                # Job 终态：后续事件要么属于别的 job_id，要么自带 session_id，
                # 该映射已无消费者，就地回收避免随历史 Job 数无界增长。
                self._job_sessions.pop(event.job_id, None)

    def _resolve_session_id(self, event: Event) -> str | None:
        payload = event.payload

        if hasattr(payload, "session_id"):
            value = payload.session_id
            if isinstance(value, str) and value:
                return value

        mapped = self._job_sessions.get(event.job_id)
        if mapped:
            return mapped

        return None
