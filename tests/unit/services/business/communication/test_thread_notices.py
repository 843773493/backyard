"""Composer 只确认来源验证通过的发生身份，活跃订阅共享一个范围读取。"""

from __future__ import annotations

import asyncio
from contextlib import aclosing, asynccontextmanager
from types import SimpleNamespace

import pytest

from app.schemas.internal_v2.thread_notices import ThreadNoticeState
from app.services.business.communication.thread_notices import ThreadNoticeService


class NoticeStore:
    def __init__(self) -> None:
        self.acknowledged: set[str] = set()
        self.reads = 0

    def snapshot(self, session, thread, ids):
        self.reads += 1
        return ThreadNoticeState(
            session_id=session, thread_id=thread, revision=len(self.acknowledged),
            covered_ids=ids, acknowledged_ids=sorted(set(ids) & self.acknowledged),
        )

    def failed_executions(self, _session, _thread, ids):
        return ids & {"execution:current", "execution:next"}

    def acknowledge(self, session, thread, ids, accepted):
        self.acknowledged.update(accepted)
        return self.snapshot(session, thread, ids)


@asynccontextmanager
async def admission(_session, **_kwargs):
    yield


async def resolve_thread(_session, thread):
    return thread


@pytest.fixture
def notices():
    store = NoticeStore()
    sessions = SimpleNamespace(session_read_admission=admission, session_write_admission=admission, resolve_thread=resolve_thread)
    service = ThreadNoticeService(sessions=sessions, store=store, streams=None, compaction_failure=lambda *_: False)
    return service, store


async def test_scope_shared_and_full_after_missed_versions(notices):
    service, store = notices
    scope = ["execution:current", "execution:next"]
    async with aclosing(service.observe("s", "t", scope)) as first, aclosing(service.observe("s", "t", list(reversed(scope)))) as second:
        initial = await asyncio.gather(anext(first), anext(second))
        assert store.reads == 1
        assert all(not frame.acknowledged_ids for frame in initial)
        result = await service.acknowledge("s", "t", ["execution:current", "execution:foreign"])
        assert result.acknowledged_ids == ["execution:current"]
        assert result.rejected_ids == ["execution:foreign"]
        updated = await anext(first)
        assert updated.acknowledged_ids == ["execution:current"]
        assert (await service.acknowledge("s", "t", ["execution:current"])).revision == updated.revision
        await service.acknowledge("s", "t", ["execution:next"])
        skipped = await anext(second)
        assert skipped.revision > updated.revision
        assert set(skipped.covered_ids) == set(skipped.acknowledged_ids) == set(scope)


async def test_online_observer_recovers_after_commit_without_receipt(notices, monkeypatch):
    service, store = notices
    acknowledge = store.acknowledge

    def commit_then_fail(*args):
        acknowledge(*args)
        raise RuntimeError("提交完成后无法交付回执")

    monkeypatch.setattr(store, "acknowledge", commit_then_fail)
    scope = ["execution:current", "execution:next"]
    async with aclosing(service.observe("s", "t", scope)) as existing:
        assert (await anext(existing)).acknowledged_ids == []
        update = asyncio.create_task(anext(existing))
        with pytest.raises(RuntimeError, match="无法交付回执"):
            await service.acknowledge("s", "t", [scope[0]])
        committed = await asyncio.wait_for(update, timeout=1)
        assert committed.revision == 1
        assert committed.covered_ids == scope
        assert committed.acknowledged_ids == [scope[0]]
        assert (await service.snapshot("s", "other", [scope[1]])).acknowledged_ids == []


async def test_first_frame_discards_baseline_invalidated_during_read(notices, monkeypatch):
    service, _ = notices
    snapshot = service.snapshot
    reading, release = asyncio.Event(), asyncio.Event()

    async def pause_first_read(*args):
        state = await snapshot(*args)
        if not reading.is_set():
            reading.set()
            await release.wait()
        return state

    monkeypatch.setattr(service, "snapshot", pause_first_read)
    scope = ["execution:current"]
    async with aclosing(service.observe("s", "t", scope)) as observing:
        first = asyncio.create_task(anext(observing))
        try:
            await asyncio.wait_for(reading.wait(), timeout=1)
            await service.acknowledge("s", "t", scope)
        finally:
            release.set()
        state = await asyncio.wait_for(first, timeout=1)
        assert state.acknowledged_ids == scope
        assert state.revision == 1
