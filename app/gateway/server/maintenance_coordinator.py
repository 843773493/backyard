"""Gateway 进程内的维护任务调度：单飞、可暂停、失败保留并需显式重试。

调度器不执行迁移本身：任务由原 owner 注册并调用既有维护入口。它只决定"何时跑、
是否继续、失败后是否等待重试"，不持久化队列或完成状态；重启后由原 owner 重新注册。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from app.core.failures import bounded_failure_text
from app.schemas.update_status import MaintenancePauseResultDTO, MaintenanceUnitDTO

MaintenanceUnitState = Literal["current", "pending", "running", "error", "paused"]

DEFAULT_ROUND_BUDGET_SECONDS = 20.0


@dataclass(slots=True)
class MaintenanceUnit:
    """一个可被调度的维护动作；`run` 必须是幂等的既有维护入口。"""

    owner_id: str
    run: Callable[[], Awaitable[str | None]]
    triggered: bool = False
    last_error: str | None = None
    last_result: str | None = None
    runs: int = 0


class MaintenanceCoordinator:
    """进程内唯一的维护任务调度；同一时刻只运行一个任务。"""

    def __init__(self, *, round_budget_seconds: float = DEFAULT_ROUND_BUDGET_SECONDS) -> None:
        if round_budget_seconds < 0:
            raise ValueError("维护回合预算不能为负数")
        self._budget = round_budget_seconds
        self._tasks: dict[str, MaintenanceUnit] = {}
        self._paused = False
        self._running: str | None = None
        self._wake = asyncio.Event()

    def register(self, task: MaintenanceUnit) -> None:
        if task.owner_id in self._tasks:
            raise ValueError(f"维护任务重复登记: {task.owner_id}")
        self._tasks[task.owner_id] = task

    def schedule(self, owner_id: str) -> None:
        task = self._tasks[owner_id]
        task.triggered = True
        self._wake.set()

    def set_paused(self, paused: bool) -> MaintenancePauseResultDTO:
        self._paused = paused
        if not paused:
            self._wake.set()
        return self.status()

    def retry(self, owner_id: str) -> MaintenanceUnitDTO:
        """失败任务不自动重试；只有显式重试才清除错误并重新排队。"""
        task = self._tasks[owner_id]
        if self._state(task) != "error":
            raise ValueError("维护任务当前不可重试")
        task.last_error = None
        self.schedule(owner_id)
        return self._unit(task)

    def status(self) -> MaintenancePauseResultDTO:
        return MaintenancePauseResultDTO(
            units=[self._unit(task) for task in self._tasks.values()],
            paused=self._paused, pause_action="resume" if self._paused else "pause",
        )

    def _unit(self, task: MaintenanceUnit) -> MaintenanceUnitDTO:
        state = self._state(task)
        return MaintenanceUnitDTO(
            owner_id=task.owner_id, tier="content", resource="gateway",
            state=state, error=task.last_error, can_retry=state == "error",
        )

    def _state(self, task: MaintenanceUnit) -> MaintenanceUnitState:
        if self._running == task.owner_id:
            return "running"
        if task.last_error is not None:
            return "error"
        if task.triggered:
            return "paused" if self._paused else "pending"
        return "current"

    async def run(self) -> None:
        """唯一调度循环；暂停期间不开始新任务，运行中的任务跑到安全边界结束。"""
        while True:
            await self._wake.wait()
            self._wake.clear()
            while not self._paused and await self.run_round():
                continue
            # 预算用尽但仍有待办：让出事件循环后进入下一回合。
            if not self._paused and self._next_triggered() is not None:
                await asyncio.sleep(0)
                self._wake.set()

    async def run_round(self, *, budget_seconds: float | None = None) -> bool:
        """执行一个任务；返回是否还能在本回合继续（预算未用尽且未暂停）。"""
        if self._paused or self._running is not None:
            return False
        owner_id = self._next_triggered()
        if owner_id is None:
            return False
        budget = self._budget if budget_seconds is None else budget_seconds
        started = asyncio.get_running_loop().time()
        await self._execute(owner_id)
        remaining = self._next_triggered() is not None
        return remaining and asyncio.get_running_loop().time() - started < budget

    async def _execute(self, owner_id: str) -> None:
        task = self._tasks[owner_id]
        # 领取时消费本轮触发，执行期间的新触发留给下一轮。
        task.triggered = False
        self._running = owner_id
        try:
            task.last_result = await task.run()
            task.runs += 1
        except Exception as error:  # noqa: BLE001 - 失败必须保留并等待显式重试
            task.last_error = bounded_failure_text(f"{type(error).__name__}: {error}", max_bytes=512)
        finally:
            self._running = None

    def _next_triggered(self) -> str | None:
        for owner_id, task in self._tasks.items():
            if task.triggered and task.last_error is None:
                return owner_id
        return None
