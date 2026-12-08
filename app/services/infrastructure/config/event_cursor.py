from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import TYPE_CHECKING

from app.core.shielded_cleanup import run_sync_shielded
from app.services.infrastructure.config.state import ConfigEventRecord
from app.services.infrastructure.events.event_channel_service import (
    EventChannelService,
    EventChannelSpec,
    channel_name,
)

if TYPE_CHECKING:
    from app.services.infrastructure.workspace_state_store import WorkspaceStateStore


class ConfigEventNotifications:
    """配置 outbox 提交后唤醒读者；无订阅时不查询、不采样。"""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._channel = EventChannelService().ensure_channel(EventChannelSpec(
            name=channel_name("config.lifecycle", "outbox"), overflow_policy="gap", max_queue_size=1,
        ))

    def notify(self) -> None:
        loop = self._loop
        if loop is not None:
            # 配置提交可能在线程池完成；队列发布仍在所属事件循环执行。
            loop.call_soon_threadsafe(self._channel.publish, True)

    async def records(self, read: Callable[[int], tuple[ConfigEventRecord, ...]], after: int) -> AsyncIterator[ConfigEventRecord]:
        async for _ in self.changes():
            while True:
                events = await run_sync_shielded(read, after)
                for event in events:
                    after = event.event_seq
                    yield event
                if not events:
                    break

    async def changes(self) -> AsyncIterator[None]:
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            raise RuntimeError("配置事件观察不能跨事件循环共享")
        self._loop = loop
        subscription = self._channel.subscribe(label="config-outbox")
        try:
            yield None
            while True:
                await subscription.next()
                subscription.pending()
                yield None
        finally:
            self._channel.unsubscribe(subscription)
            if not self._channel.subscriber_ids:
                self._loop = None



class ConfigEventCursor:
    """承载 Workspace 配置事件的游标族读写（列表、消费者认领与投递确认）。"""

    def __init__(
        self,
        *,
        store: WorkspaceStateStore | None,
        config_domain: str,
    ) -> None:
        self._store = store
        self._config_domain = config_domain

    def changes(self):
        if self._store is None:
            raise RuntimeError("当前 Workspace 没有配置事件状态库")
        return self._store.config_event_notifications.changes()

    async def stream(self, *, after: int) -> AsyncIterator[ConfigEventRecord]:
        if self._store is None:
            raise RuntimeError("当前 Workspace 没有配置事件状态库")
        async for event in self._store.config_event_notifications.records(
            lambda cursor: self.list_config_events(after=cursor, limit=200), after,
        ):
            yield event

    def list_config_events(
        self,
        *,
        after: int = 0,
        limit: int = 100,
    ) -> tuple[ConfigEventRecord, ...]:
        """按游标重放配置事件，游标越界时由状态库抛出 CursorGone。"""

        if self._store is None:
            return ()
        return self._store.list_config_events(
            config_domain=self._config_domain,
            after=after,
            limit=limit,
        )

    def claim_config_events_for_consumer(
        self,
        *,
        after: int,
        consumer_id: str,
        limit: int = 100,
    ) -> tuple[ConfigEventRecord, ...]:
        """按消费者独立认领事件，避免一个消费者的确认导致其他消费者丢事件。"""

        if self._store is None:
            return ()
        return self._store.claim_config_events_for_consumer(
            config_domain=self._config_domain,
            after=after,
            consumer_id=consumer_id,
            limit=limit,
        )

    def mark_config_event_delivered_for_consumer(
        self,
        *,
        event_id: str,
        consumer_id: str,
    ) -> ConfigEventRecord:
        """确认单个事件对某消费者已投递；重复确认必须保持幂等。"""

        if self._store is None:
            raise RuntimeError("当前 Workspace 没有配置事件状态库")
        return self._store.mark_config_event_delivered_for_consumer(
            event_id=event_id,
            consumer_id=consumer_id,
        )

    def ensure_config_event_cursor(self, *, after: int) -> None:
        """校验游标仍在保留窗口内，越界时抛出 CursorGone。"""

        if self._store is None:
            return
        self._store.ensure_config_event_cursor(
            config_domain=self._config_domain,
            after=after,
        )
