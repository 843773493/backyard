from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.api import resources as resources_api
from app.api import session_navigation as api
from app.api.persistent_tasks import open_persistent_task_events
from app.schemas.internal_v2.persistent_task import (
    PersistentTaskListDTO,
    TaskRuntimeStatusDTO,
)
from app.schemas.internal_v2.session_navigation.operations import NavigationSnapshotDTO
from app.services.infrastructure.events.event_channel_service import EventChannelService
from app.services.infrastructure.persistent_tasks.events import (
    PersistentTaskChanged,
    TaskObservation,
)

SESSION_ID = "ses_019bef80066f7038ae8e88ccb2e5e2ea"
THREAD_ID = "thr_018f0000000070008000000000000001"


@pytest.fixture
def task_snapshot_service():
    channel = TaskObservation(EventChannelService(), "task-snapshot-test")
    snapshot = PersistentTaskListDTO(items=[], runtime=TaskRuntimeStatusDTO(state="running", recovering_tasks=0))
    return SimpleNamespace(runtime=SimpleNamespace(events=channel), snapshot=lambda _session: snapshot)


@pytest.mark.parametrize("overflow", [False, True])
async def test_goal_notifications_keep_history_but_event_gaps_invalidate_it(task_snapshot_service, overflow):
    stream = open_persistent_task_events(task_snapshot_service)
    try:
        initial = json.loads(await anext(stream))["data"]
        assert initial["history_invalidated"] is True
        for _ in range(65 if overflow else 1):
            task_snapshot_service.runtime.events.publish(PersistentTaskChanged(history_invalidated=False))
        invalidations = [json.loads(await anext(stream))["data"]["history_invalidated"]
                         for _ in range(64 if overflow else 1)]
        assert invalidations == ([False] * 63 + [True] if overflow else [False])
    finally:
        await stream.aclose()


async def test_idle_navigation_heartbeat_never_reads_snapshot(monkeypatch):
    changed = asyncio.Event()
    closed = asyncio.Event()
    snapshot = NavigationSnapshotDTO(workspace_id="workspace", catalog_revision=7, event_seq_watermark=2, generation=7, projection_revision="old")
    reads = []

    async def changes():
        try:
            reads.append(7)
            yield snapshot
            await changed.wait()
            reads.append(8)
            yield snapshot.model_copy(update={"catalog_revision": 8, "projection_revision": "new"})
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(api, "EVENT_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    stream = api._stream_navigation_changes(SimpleNamespace(navigation_changes=changes))
    try:
        assert json.loads(await anext(stream))["event"] == "session_navigation"
        for _ in range(3):
            assert await asyncio.wait_for(anext(stream), 0.5) == '{"type":"heartbeat"}\n'
        assert reads == [7]
        changed.set()
        frame = await asyncio.wait_for(anext(stream), 0.5)
        assert json.loads(frame)["data"]["catalog_revision"] == 8
        assert reads == [7, 8]
    finally:
        await stream.aclose()
    assert closed.is_set()


async def test_navigation_commit_keeps_frame_when_scalar_version_is_unchanged():
    snapshot = NavigationSnapshotDTO(workspace_id="workspace", catalog_revision=7, event_seq_watermark=2, generation=7)

    async def changes():
        yield snapshot
        yield snapshot

    service = SimpleNamespace(navigation_changes=changes)
    stream = api._stream_navigation_changes(service)
    try:
        first = await anext(stream)
        assert await anext(stream) == first
    finally:
        await stream.aclose()



async def test_terminal_changes_are_initial_and_pushed_while_heartbeat_does_not_query(monkeypatch):
    changed = asyncio.Event()
    closed = asyncio.Event()

    async def changes():
        try:
            yield None
            await changed.wait()
            yield frozenset({"term_changed"})
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(resources_api, "EVENT_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    stream = resources_api._stream_resource_changes(SimpleNamespace(changes=changes))
    try:
        assert await anext(stream) == '{"type":"event","event":"resources_changed","id":null,"data":{"resource_ids":null}}\n'
        assert await asyncio.wait_for(anext(stream), 0.5) == '{"type":"heartbeat"}\n'
        changed.set()
        assert await asyncio.wait_for(anext(stream), 0.5) == '{"type":"event","event":"resources_changed","id":null,"data":{"resource_ids":["term_changed"]}}\n'
    finally:
        await stream.aclose()
    assert closed.is_set()
