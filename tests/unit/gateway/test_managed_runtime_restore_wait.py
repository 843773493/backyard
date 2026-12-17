"""Gateway 目录请求等待托管工作区恢复：并发等待且受单一总预算约束。"""

from __future__ import annotations

import asyncio

import pytest

from app.gateway.routes import _shared


@pytest.mark.asyncio
async def test_pending_restores_share_one_total_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """多个工作区同时恢复时不能退化成 N×预算，否则会先于前端超时。"""
    monkeypatch.setattr(_shared, "MANAGED_RUNTIME_RESTORE_WAIT_BUDGET_SECONDS", 0.2)

    async def slow_restore() -> None:
        await asyncio.sleep(30)

    tasks = [asyncio.create_task(slow_restore()) for _ in range(3)]
    started = asyncio.get_running_loop().time()
    try:
        await _shared._wait_for_managed_runtime_restore_tasks(
            {f"workspace-{index}": task for index, task in enumerate(tasks)}
        )
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    elapsed = asyncio.get_running_loop().time() - started
    assert elapsed < 1.0, f"等待耗时 {elapsed:.2f}s，说明没有按总预算收敛"


@pytest.mark.asyncio
async def test_finished_restore_returns_without_waiting() -> None:
    finished = asyncio.create_task(asyncio.sleep(0))
    await _shared._wait_for_managed_runtime_restore_tasks({"workspace": finished})
    assert finished.done()


@pytest.mark.asyncio
async def test_non_task_values_are_ignored() -> None:
    await _shared._wait_for_managed_runtime_restore_tasks({"workspace": object()})
    await _shared._wait_for_managed_runtime_restore_tasks(None)
    await _shared._wait_for_managed_runtime_restore_tasks({"workspace": asyncio.create_task(asyncio.sleep(0))})
