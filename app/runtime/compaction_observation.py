"""压缩结算的有界后台写入；运行事实仍归原模型、候选与采用 owner。"""

from __future__ import annotations

import asyncio
from collections import deque
from threading import RLock

from backyard_plugin_sdk.lifecycle import LifetimeScope, run_cleanup_shielded

from app.core.failures import report_failure
from app.core.shielded_cleanup import run_sync_shielded
from app.services.infrastructure.compaction_policy.models import (
    AdoptionObservation,
    OutputObservation,
    TimingObservation,
)
from app.services.infrastructure.compaction_policy.service import CompactionPolicyOwner

Observation = TimingObservation | OutputObservation | AdoptionObservation


class CompactionObservationWriter:
    """队列满时显式报告丢弃诊断，不阻断对话或无限累积。"""

    def __init__(self, owner: CompactionPolicyOwner) -> None:
        self._owner = owner
        self._queue: deque[Observation] = deque(maxlen=256)
        self._lock = RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._scope = LifetimeScope("compaction-observations")
        self._task: asyncio.Future[object] | None = None
        self._accepting = True

    def bind(self) -> None:
        loop = asyncio.get_running_loop()
        with self._lock:
            self._loop = loop
            queued = bool(self._queue)
        if queued:
            loop.call_soon(self._start)

    def submit(self, observation: Observation) -> None:
        with self._lock:
            if not self._accepting or self._scope.state != "open":
                return
            if len(self._queue) == self._queue.maxlen:
                report_failure(RuntimeError("compaction-observation-queue-full"), detail="压缩观测队列已满，本次诊断未持久化")
                return
            self._queue.append(observation)
            loop = self._loop
        if loop is not None:
            loop.call_soon_threadsafe(self._start)

    def _start(self) -> None:
        if self._scope.state == "open" and (self._task is None or self._task.done()):
            self._task = self._scope.start_task(self._flush, label="compaction-observation-settle")

    async def _flush(self) -> None:
        while True:
            with self._lock:
                if not self._queue:
                    return
                batch = tuple(self._queue.popleft() for _ in range(min(32, len(self._queue))))

            for observation in batch:
                try:
                    await run_sync_shielded(
                        self._owner.settle_batch,
                        (observation,),
                    )
                except Exception as error:  # noqa: BLE001 — 单条坏观测不能阻断同批无关事实。
                    report_failure(
                        error,
                        detail="压缩观测持久化失败，保留上一有效策略",
                    )

    async def _close(self) -> None:
        with self._lock:
            self._accepting = False
            queued = bool(self._queue)
            loop = self._loop
        if queued and loop is None:
            # 生命周期从未绑定事件循环时仍要在关闭方所在 loop 排空。
            self._loop = asyncio.get_running_loop()
        self._start()
        task = self._task
        if task is not None:
            await asyncio.shield(task)
        await self._scope.close()
        await run_sync_shielded(self._owner.close)

    async def close(self) -> None:
        await run_cleanup_shielded(self._close)
