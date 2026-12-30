"""工作区真实使用者的聚合活动与空闲时钟。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Self, TypeAlias
from uuid import uuid4

WORKSPACE_IDLE_RELEASE_SECONDS = 30 * 60
WorkspaceClock: TypeAlias = Callable[[], float]
WorkspaceActivityListener: TypeAlias = Callable[["WorkspaceResidencySnapshot"], None]
WorkspaceUsageListener: TypeAlias = Callable[["WorkspaceResidencySnapshot"], None]


@dataclass(frozen=True, slots=True)
class WorkspaceResidencySnapshot:
    """只读运行视图；不包含挂载、写权或持久工作状态。"""

    active: bool
    gateway_active: bool
    activity_revision: int
    active_thread_leases: int
    active_resource_leases: int
    active_kinds: frozenset[str]
    idle_seconds: float


class WorkspaceActivityLease:
    """其它业务真实持有工作区资源时的显式活动租约。"""

    __slots__ = ("_lease_id", "_owner", "_released")

    def __init__(self, owner: WorkspaceRuntimeResidency, lease_id: str) -> None:
        self._owner = owner
        self._lease_id = lease_id
        self._released = False

    def release(self) -> None:
        """释放本次使用权；重复释放幂等。"""
        if self._released:
            return
        self._released = True
        self._owner._release_resource(self._lease_id)

    def __enter__(self) -> Self:
        if self._released:
            raise RuntimeError("已释放的 WorkspaceActivityLease 不能重新进入")
        return self

    def __exit__(self, *_: object) -> None:
        self.release()


class WorkspaceRuntimeResidency:
    """聚合 Thread 执行及其它显式资源 lease，提供单调空闲时间与活动修订。"""

    def __init__(
        self,
        *,
        clock: WorkspaceClock = time.monotonic,
        idle_timeout_seconds: float = WORKSPACE_IDLE_RELEASE_SECONDS,
    ) -> None:
        if idle_timeout_seconds <= 0:
            raise ValueError("工作区 idle 阈值必须是正数")
        self._clock = clock
        self._idle_timeout_seconds = idle_timeout_seconds
        self._thread_leases: dict[tuple[str, str], int] = {}
        self._resource_leases: dict[str, str] = {}
        self._active_kinds: frozenset[str] = frozenset()
        self._listeners: list[WorkspaceActivityListener] = []
        self._usage_listeners: list[WorkspaceUsageListener] = []
        self._revision = 0
        self._idle_since = clock() - idle_timeout_seconds
        self._gateway_active = False
        self._activity_changed = asyncio.Event()
        self._handoff: Callable[[int], Awaitable[None]] | None = None

    def bind_handoff(self, wait: Callable[[int], Awaitable[None]]) -> None:
        self._handoff = wait

    @asynccontextmanager
    async def use_resource(self, reason: str) -> AsyncIterator[None]:
        """真实业务使用才申请激活。等待既有交接，取消单个调用不撤销其他使用者。"""
        with self.acquire_resource(reason):
            await self.wait_for_bindings()
            yield

    async def wait_until_active(self, kind: str) -> None:
        """只观察所属资源，不能因其他资源持有或观察者重连而唤醒工作区。"""
        while True:
            if self._gateway_active or kind in self._active_kinds:
                await self.wait_for_bindings()
                if self._gateway_active or kind in self._active_kinds:
                    return
            await self._activity_changed.wait()

    def add_listener(self, listener: WorkspaceActivityListener) -> None:
        """登记纯本地活动边沿观察者；监听器不得执行网络 I/O。"""
        self._listeners.append(listener)

    def add_usage_listener(self, listener: WorkspaceUsageListener) -> None:
        """登记真实使用者变化观察者，供 Workspace 重置唯一 idle timer。"""
        self._usage_listeners.append(listener)

    @property
    def idle_timeout_seconds(self) -> float:
        return self._idle_timeout_seconds

    def thread_lease_changed(self, session_id: str, thread_id: str, acquired: bool) -> None:
        """由 ThreadResidencyTracker 同步发布真实执行 lease 边沿。"""
        key = (session_id, thread_id)
        previous = self._thread_leases.get(key, 0)
        was_active = self._is_active()
        if acquired:
            self._thread_leases[key] = previous + 1
            self._idle_since = self._clock()
        else:
            if previous <= 0:
                raise RuntimeError(
                    "工作区收到未登记的 Thread lease 释放: "
                    f"session_id={session_id}, thread_id={thread_id}"
                )
            if previous == 1:
                del self._thread_leases[key]
            else:
                self._thread_leases[key] = previous - 1
        self._publish_if_changed(was_active)
        self._publish_usage()

    def acquire_resource(self, reason: str) -> WorkspaceActivityLease:
        """为终端、浏览器等真实运行资源登记一个工作区使用者。"""
        if not reason:
            raise ValueError("工作区资源 lease 必须说明用途")
        was_active = self._is_active()
        lease_id = uuid4().hex
        self._resource_leases[lease_id] = reason
        self._idle_since = self._clock()
        self._publish_if_changed(was_active)
        self._publish_usage()
        return WorkspaceActivityLease(self, lease_id)

    def bindings_changed(self) -> None:
        """临时资源依赖变更也使用原活动修订，不延长无关插件的驻留。"""
        self._publish_activity()

    async def wait_for_bindings(self) -> None:
        if self._handoff is not None:
            await self._handoff(self._revision)

    def set_active_kinds(self, kinds: frozenset[str]) -> None:
        """持久资源只保留各自依赖，不续期其他插件的空闲时钟。"""
        if self._active_kinds != kinds:
            self._active_kinds = kinds
            self._publish_activity()

    def reconcile_idle(self) -> WorkspaceResidencySnapshot:
        """到期后发布休眠边沿；调用方负责按当前资源 owner 复核再释放。"""
        self._sync_gateway_activity()
        return self.snapshot()

    def snapshot(self) -> WorkspaceResidencySnapshot:
        active_thread_leases = sum(self._thread_leases.values())
        active_resource_leases = len(self._resource_leases)
        active = active_thread_leases + active_resource_leases > 0
        idle_seconds = 0.0 if active else max(0.0, self._clock() - self._idle_since)
        return WorkspaceResidencySnapshot(
            active=active,
            gateway_active=self._gateway_active,
            activity_revision=self._revision,
            active_thread_leases=active_thread_leases,
            active_resource_leases=active_resource_leases,
            active_kinds=self._active_kinds,
            idle_seconds=idle_seconds,
        )

    def idle_release_due(self, *, expected_revision: int | None = None) -> bool:
        """只判断当前修订是否已空闲到期；释放仍须由资源 owner 锁内复核。"""
        snapshot = self.snapshot()
        return (
            not snapshot.active
            and (expected_revision is None or snapshot.activity_revision == expected_revision)
            and snapshot.idle_seconds >= self._idle_timeout_seconds
        )

    def _release_resource(self, lease_id: str) -> None:
        if lease_id not in self._resource_leases:
            raise RuntimeError(f"工作区资源 lease 不属于当前 owner: {lease_id}")
        was_active = self._is_active()
        del self._resource_leases[lease_id]
        self._publish_if_changed(was_active)
        self._publish_usage()

    def _is_active(self) -> bool:
        return bool(self._thread_leases or self._resource_leases)

    def _publish_if_changed(self, was_active: bool) -> None:
        if was_active and not self._is_active():
            self._idle_since = self._clock()
        self._sync_gateway_activity()

    def _sync_gateway_activity(self) -> None:
        desired = self._is_active() or max(0.0, self._clock() - self._idle_since) < self._idle_timeout_seconds
        if desired == self._gateway_active:
            return
        self._gateway_active = desired
        self._publish_activity()

    def _publish_activity(self) -> None:
        changed, self._activity_changed = self._activity_changed, asyncio.Event()
        changed.set()
        self._revision += 1
        snapshot = self.snapshot()
        for listener in self._listeners:
            listener(snapshot)

    def _publish_usage(self) -> None:
        snapshot = self.snapshot()
        for listener in self._usage_listeners:
            listener(snapshot)


__all__ = [
    "WORKSPACE_IDLE_RELEASE_SECONDS",
    "WorkspaceActivityLease",
    "WorkspaceResidencySnapshot",
    "WorkspaceRuntimeResidency",
]
