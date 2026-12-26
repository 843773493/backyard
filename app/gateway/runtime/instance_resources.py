"""由目标 Gateway 读取 Launcher 所属的专用 Linux cgroup 实例计数。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from collections.abc import AsyncIterator, Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Self

from backyard_plugin_sdk.observation import StatisticsRuntimeSettings

from app.schemas.gateway.diagnostics import GatewayInstanceResourcesDTO
from app.services.infrastructure.events.event_channel_service import (
    EventChannel,
    EventChannelSpec,
    channel_name,
)

logger = logging.getLogger(__name__)


def _process_cgroup(pid: int | str) -> Path | None:
    for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
        if line.startswith("0::/"):
            path = Path(line[4:])
            if str(path) != "." and ".." not in path.parts:
                return path
    return None


def _owned_cgroup() -> Path | None:
    # 只消费启动 owner 显式登记的专用 unit，绝不把继承来的用户 slice 当实例。
    unit = os.environ.get("BACKYARD_RUNTIME_ACCOUNTING_UNIT")
    if sys.platform != "linux" or not unit or not unit.endswith((".scope", ".service")):
        return None
    relative = _process_cgroup("self")
    if relative is None or unit not in relative.parts:
        return None
    group = Path(*relative.parts[:relative.parts.index(unit) + 1])
    launcher = json.loads(os.environ.get("BACKYARD_LAUNCHER_CONTROL", "null"))
    if not isinstance(launcher, dict) or type(pid := launcher.get("pid")) is not int or pid <= 0:
        return None
    launcher_group = _process_cgroup(pid)
    if launcher_group is None or not launcher_group.is_relative_to(group):
        return None
    return group


class GatewayInstanceResources:
    def __init__(
        self, instance_id: str, settings: StatisticsRuntimeSettings,
        *, process_roots: Callable[[], Iterable[tuple[str, int]]],
        on_sample: Callable[[int, float, int, bool], None] | None = None,
    ) -> None:
        self._on_sample = on_sample
        self._instance_id = instance_id
        self._settings = settings
        self._process_roots = process_roots
        self._snapshot = GatewayInstanceResourcesDTO(instance_id=instance_id, status="disabled")
        self._updates = EventChannel[bool](spec=EventChannelSpec(
            name=channel_name("resource.observe", "gateway-instance-resources"), max_queue_size=1,
        ))
        self._timer: asyncio.Task[None] | None = None
        self._previous: tuple[int, int, float] | None = None

    async def __aenter__(self) -> Self:
        await self.apply(self._settings)
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.pause()

    async def apply(self, settings: StatisticsRuntimeSettings) -> None:
        if self._timer is not None and self._settings == settings:
            return
        await self.pause()
        self._settings = settings
        if not settings.enabled:
            self._publish("disabled")
            return
        # 定时器只在被明确登记、确实处于受管组时运行。
        try:
            group = _owned_cgroup()
        except (OSError, ValueError):
            logger.exception("无法核实 Gateway 实例的组计量边界")
            self._publish("failed")
            return
        if group is None:
            self._publish("unavailable")
            return
        self._sample(group)
        self._timer = asyncio.create_task(self._collect(group), name="gateway-instance-resources")

    async def pause(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            await asyncio.gather(self._timer, return_exceptions=True)
            self._timer = None
        self._previous = None

    async def _collect(self, group: Path) -> None:
        while True:
            await asyncio.sleep(self._settings.collection_interval_ms / 1000)
            self._sample(group)

    def _sample(self, group: Path) -> None:
        counters = Path("/sys/fs/cgroup") / group
        try:
            # 接管、跨边界运行的 Backend 不得被当作本组已经覆盖。只核实原 owner 的进程，
            # 不扫描全机、不调用插件，普通后代由 Linux cgroup 继承关系覆盖。
            for pid in {pid for _, pid in self._process_roots()}:
                try:
                    assigned = _process_cgroup(pid)
                except FileNotFoundError:
                    continue  # 已退出进程的 CPU 仍在原组累计计数中。
                if assigned is None or not assigned.is_relative_to(group):
                    self._publish("unavailable")
                    return
            generation = counters.stat().st_ino
            cpu_stat = dict(line.split() for line in (counters / "cpu.stat").read_text().splitlines())
            cpu_us = int(cpu_stat["usage_usec"])
            memory_bytes = int((counters / "memory.current").read_text())
            if cpu_us < 0 or memory_bytes < 0:
                raise ValueError("实例组计数为负")
        except (OSError, KeyError, ValueError):
            if self._snapshot.status != "failed":
                logger.exception("读取 Gateway 实例资源计数失败")
            self._publish("failed")
            return

        now = time.monotonic()
        previous = self._previous
        self._previous = (generation, cpu_us, now)
        percent = None
        if previous is not None and generation == previous[0] and cpu_us >= previous[1]:
            elapsed = now - previous[2]
            if 0 < elapsed <= 2 * self._settings.collection_interval_ms / 1000:
                percent = (cpu_us - previous[1]) / (elapsed * 10_000)
        if self._on_sample is not None:
            self._on_sample(generation, cpu_us / 1_000_000, memory_bytes, percent is not None)
        self._set_snapshot(GatewayInstanceResourcesDTO(
            instance_id=self._instance_id, status="sample", sampled_at=datetime.now(UTC).isoformat(),
            memory_bytes=memory_bytes, cpu_seconds=cpu_us / 1_000_000, cpu_percent=percent,
        ))

    def _publish(self, status: Literal["disabled", "unavailable", "failed"]) -> None:
        self._previous = None
        self._set_snapshot(GatewayInstanceResourcesDTO(instance_id=self._instance_id, status=status))

    def _set_snapshot(self, snapshot: GatewayInstanceResourcesDTO) -> None:
        if self._snapshot == snapshot:
            return
        self._snapshot = snapshot
        self._updates.publish(True)

    async def snapshots(self) -> AsyncIterator[GatewayInstanceResourcesDTO]:
        subscription = self._updates.subscribe(label="gateway-instance-resources")
        try:
            while True:
                snapshot = self._snapshot
                yield snapshot
                while self._snapshot is snapshot:
                    await subscription.next()
                subscription.pending()
        finally:
            self._updates.unsubscribe(subscription)
