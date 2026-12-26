"""``KeyLockPool`` 固定分片锁池的有界性、稳定性与互斥性。"""

from __future__ import annotations

import asyncio

import pytest

from app.core.key_lock_pool import KeyLockPool


@pytest.fixture
def key_lock_pool() -> KeyLockPool:
    return KeyLockPool()


def test_lock_table_stays_bounded_across_many_keys(
    key_lock_pool: KeyLockPool,
) -> None:
    """锁对象数量必须有固定上界，不随出现过的 key 数增长。"""
    for index in range(5000):
        key_lock_pool.lock_for("key-" + str(index))
    assert len(key_lock_pool) <= 64


def test_lock_is_stable_per_key(key_lock_pool: KeyLockPool) -> None:
    """同一 key 恒得同一把锁。"""
    assert key_lock_pool.lock_for("shared") is key_lock_pool.lock_for("shared")


def test_rejects_empty_key(key_lock_pool: KeyLockPool) -> None:
    """空 key 快速失败，不得静默落到固定槽位。"""
    with pytest.raises(ValueError, match="key"):
        key_lock_pool.lock_for("")


def test_rejects_non_positive_shards() -> None:
    """非法分片数快速失败。"""
    with pytest.raises(ValueError, match="分片数"):
        KeyLockPool(shards=0)


@pytest.mark.asyncio
async def test_same_key_critical_section_is_serialized(
    key_lock_pool: KeyLockPool,
) -> None:
    """同 key 并发临界区严格互斥（峰值恒为 1）。"""
    shared_key_lock = key_lock_pool.lock_for("shared")
    concurrent = 0
    peak = 0

    async def worker() -> None:
        nonlocal concurrent, peak
        async with shared_key_lock:
            concurrent += 1
            peak = max(peak, concurrent)
            await asyncio.sleep(0.01)
            concurrent -= 1

    await asyncio.gather(*(worker() for _ in range(20)))
    assert peak == 1


async def test_cancelled_waiter_does_not_own_or_release_lock(key_lock_pool: KeyLockPool) -> None:
    lock = key_lock_pool.lock_for("key")
    async with lock:
        waiting = asyncio.create_task(key_lock_pool.lock_for("key").acquire())
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert lock.locked()
        assert not KeyLockPool().lock_for("key").locked()
    assert not lock.locked()
