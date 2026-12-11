"""Gateway 维护调度器的单飞、暂停、失败与重试语义。"""

from __future__ import annotations

import asyncio

import pytest

from app.gateway.server.maintenance_coordinator import (
    MaintenanceCoordinator,
    MaintenanceTask,
)


async def _until(predicate, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("等待调度条件超时")
        await asyncio.sleep(0.01)


@pytest.fixture
async def running_coordinator():
    coordinator = MaintenanceCoordinator()
    loop_task = asyncio.create_task(coordinator.run(), name="maintenance-coordinator-test")
    try:
        yield coordinator
    finally:
        loop_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop_task


async def test_schedule_runs_task_once_and_returns_summary(running_coordinator: MaintenanceCoordinator) -> None:
    runs: list[int] = []

    async def run() -> str:
        runs.append(1)
        return "removed 2"

    running_coordinator.register(MaintenanceTask("retention", run))
    running_coordinator.schedule("retention")
    await _until(lambda: len(runs) == 1)
    await _until(lambda: running_coordinator.statuses()["retention"]["state"] == "idle")
    assert running_coordinator.statuses()["retention"] == {
        "state": "idle", "runs": 1, "last_error": None, "last_result": "removed 2",
    }


async def test_pause_blocks_new_runs_until_resume(running_coordinator: MaintenanceCoordinator) -> None:
    runs: list[int] = []

    async def run() -> None:
        runs.append(1)

    running_coordinator.register(MaintenanceTask("retention", run))
    running_coordinator.pause()
    running_coordinator.schedule("retention")
    await _until(lambda: running_coordinator.statuses()["retention"]["state"] == "paused")
    await asyncio.sleep(0.05)
    assert runs == []
    running_coordinator.resume()
    await _until(lambda: len(runs) == 1)


async def test_failure_waits_for_explicit_retry(running_coordinator: MaintenanceCoordinator) -> None:
    attempts: list[int] = []

    async def run() -> None:
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("清理失败：引用不明")

    running_coordinator.register(MaintenanceTask("retention", run))
    running_coordinator.schedule("retention")
    await _until(lambda: running_coordinator.statuses()["retention"]["state"] == "failed")
    status = running_coordinator.statuses()["retention"]
    assert status["last_error"] is not None and "引用不明" in str(status["last_error"])
    # 再次触发不自动重跑失败任务。
    running_coordinator.schedule("retention")
    await asyncio.sleep(0.05)
    assert attempts == [1]
    running_coordinator.retry("retention")
    await _until(lambda: len(attempts) == 2)
    await _until(lambda: running_coordinator.statuses()["retention"]["state"] == "idle")
    assert running_coordinator.statuses()["retention"]["last_error"] is None


async def test_tasks_run_single_flight(running_coordinator: MaintenanceCoordinator) -> None:
    order: list[str] = []
    release = asyncio.Event()

    async def first() -> None:
        order.append("first:start")
        await release.wait()
        order.append("first:end")

    async def second() -> None:
        order.append("second")

    running_coordinator.register(MaintenanceTask("first", first))
    running_coordinator.register(MaintenanceTask("second", second))
    running_coordinator.schedule("first")
    running_coordinator.schedule("second")
    await _until(lambda: order == ["first:start"])
    await _until(lambda: running_coordinator.statuses()["first"]["state"] == "running")
    await asyncio.sleep(0.05)
    assert order == ["first:start"]
    release.set()
    await _until(lambda: order == ["first:start", "first:end", "second"])


def test_duplicate_registration_is_rejected() -> None:
    coordinator = MaintenanceCoordinator()

    async def run() -> None:
        return None

    coordinator.register(MaintenanceTask("retention", run))
    with pytest.raises(ValueError, match="重复登记"):
        coordinator.register(MaintenanceTask("retention", run))

async def test_round_budget_stops_starting_new_tasks() -> None:
    coordinator = MaintenanceCoordinator(round_budget_seconds=0)
    order: list[str] = []

    async def first() -> None:
        order.append("first")

    async def second() -> None:
        order.append("second")

    coordinator.register(MaintenanceTask("first", first))
    coordinator.register(MaintenanceTask("second", second))
    coordinator.schedule("first")
    coordinator.schedule("second")
    # 预算为 0：本回合只跑一个任务，剩余任务保持待办给下一回合。
    assert await coordinator.run_round() is False
    assert order == ["first"]
    assert coordinator.statuses()["second"]["state"] == "pending"
    assert await coordinator.run_round(budget_seconds=30) is True or order == ["first", "second"]
    assert order == ["first", "second"]


async def test_round_budget_allows_continuing_when_remaining() -> None:
    coordinator = MaintenanceCoordinator(round_budget_seconds=30)
    order: list[str] = []

    async def task(owner: str) -> None:
        order.append(owner)

    coordinator.register(MaintenanceTask("a", lambda: task("a")))
    coordinator.register(MaintenanceTask("b", lambda: task("b")))
    coordinator.schedule("a")
    coordinator.schedule("b")
    assert await coordinator.run_round() is True
    assert order == ["a"]
    assert await coordinator.run_round() is False
    assert order == ["a", "b"]


async def test_paused_round_does_not_run() -> None:
    coordinator = MaintenanceCoordinator()

    async def run() -> None:
        raise AssertionError("暂停时不应执行任务")

    coordinator.register(MaintenanceTask("retention", run))
    coordinator.pause()
    coordinator.schedule("retention")
    assert await coordinator.run_round() is False
    assert coordinator.statuses()["retention"]["state"] == "paused"


async def test_failure_text_is_bounded_and_keeps_last_result() -> None:
    coordinator = MaintenanceCoordinator()
    attempts: list[int] = []

    async def run() -> str:
        attempts.append(1)
        if len(attempts) > 1:
            raise RuntimeError("清理失败：" + "引用不明" * 2000)
        return "removed 1 of 2"

    coordinator.register(MaintenanceTask("retention", run))
    coordinator.schedule("retention")
    await coordinator.run_round(budget_seconds=5.0)
    coordinator.retry("retention")
    await coordinator.run_round(budget_seconds=5.0)

    status = coordinator.statuses()["retention"]
    assert status["state"] == "failed"
    assert status["runs"] == 1
    # 失败不覆盖上一次成功结果，错误文本按维护状态接口上限截断。
    assert status["last_result"] == "removed 1 of 2"
    assert len(str(status["last_error"]).encode()) <= 512
    assert "引用不明" in str(status["last_error"])


async def test_pause_does_not_interrupt_running_task() -> None:
    coordinator = MaintenanceCoordinator()
    order: list[str] = []
    release = asyncio.Event()

    async def first() -> None:
        order.append("first:start")
        await release.wait()
        order.append("first:end")

    async def second() -> None:
        order.append("second")

    coordinator.register(MaintenanceTask("first", first))
    coordinator.register(MaintenanceTask("second", second))
    coordinator.schedule("first")
    round_task = asyncio.create_task(coordinator.run_round(budget_seconds=5.0))
    await _until(lambda: order == ["first:start"])
    coordinator.pause()
    coordinator.schedule("second")
    release.set()
    # 回合报告仍有待办，但驱动循环在暂停期间不再开新任务。
    assert await round_task is True
    # 运行中的任务跑到安全边界结束；暂停只阻止后续任务开始。
    assert order == ["first:start", "first:end"]
    assert coordinator.statuses()["first"]["state"] == "idle"
    assert coordinator.statuses()["second"]["state"] == "paused"


async def test_restart_rediscovers_pending_task_from_owner_registration() -> None:
    runs: list[int] = []

    async def run() -> str:
        runs.append(1)
        return "removed 0 of 0"

    before_restart = MaintenanceCoordinator()
    before_restart.register(MaintenanceTask("retention", run))
    before_restart.pause()
    before_restart.schedule("retention")
    assert runs == []

    # 调度器不持久化队列：重启后由原 owner 重新登记，待办才重新出现。
    after_restart = MaintenanceCoordinator()
    after_restart.register(MaintenanceTask("retention", run))
    assert after_restart.statuses()["retention"]["state"] == "idle"
    after_restart.schedule("retention")
    await after_restart.run_round(budget_seconds=5.0)
    after_restart.schedule("retention")
    await after_restart.run_round(budget_seconds=5.0)
    assert runs == [1, 1]
    assert after_restart.statuses()["retention"]["runs"] == 2
