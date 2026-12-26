from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
from collections.abc import Mapping
from contextlib import ExitStack, aclosing, closing, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TypeAlias
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessageChunk, ToolMessage

import app.services.infrastructure.message_stream_store as message_stream_store_module
from app.abstractions.turn_terminal_status import ToolResultCompletion
from app.core.key_lock_pool import KEY_LOCK_SHARDS
from app.core.path_utils import get_session_path_resolver
from app.core.session_catalog_resolver import SessionCatalogPathResolver
from app.core.session_control_store import SessionControlStore
from app.core.session_lifecycle_gate import SessionLifecycleGate
from app.core.sqlite_state import SQLiteStateDatabase, load_sql
from app.schemas.internal_v2.message_stream import (
    TranscriptHistoryVersionDTO,
    TranscriptPositionDTO,
    TranscriptSettledDTO,
)
from app.schemas.internal_v2.turn import TranscriptContextNoticesDTO
from app.services.infrastructure.message_stream_store import (
    MessageStreamCursorAheadError,
    MessageStreamCursorGoneError,
    MessageStreamError,
    MessageStreamExpiredError,
    MessageStreamMissingProcessError,
    MessageStreamNotFoundError,
    MessageStreamRecord,
    MessageStreamStore,
    MessageStreamTerminalError,
)
from app.services.orchestration.message_stream.activities import (
    ActivityHandlerRegistry,
    ActivityRuntime,
)
from app.services.orchestration.message_stream.runtime import MessageStreamRuntime
from tests.support.canonical_id_at import thread_id_at
from tests.support.catalog_session_bundle import seed_catalog_session_bundle
from tests.support.messages import admit_message_stream_writer

MessageStreamStoreCase: TypeAlias = tuple[
    MessageStreamStore,
    SessionCatalogPathResolver,
    str,
]


@pytest.fixture
def message_stream_store(
    empty_workspace_scope: tuple[str, Path],
) -> MessageStreamStoreCase:
    _, workspace_root = empty_workspace_scope
    sessions_root = workspace_root / ".bkyd" / "sessions"

    resolver = get_session_path_resolver(sessions_root)
    resolver.initialize()
    session_id = "ses_00000000400070008000000000000011"
    seed_catalog_session_bundle(sessions_root, session_id)
    return MessageStreamStore(path_resolver=resolver), resolver, session_id


@pytest.fixture
def sibling_thread(message_stream_store: MessageStreamStoreCase) -> str:
    _, resolver, session_id = message_stream_store
    session_node = resolver.resolve_session_node(session_id)
    created_at = datetime(2026, 6, 1, 12, tzinfo=UTC)
    thread_id = thread_id_at(created_at)
    control = SessionControlStore(session_node / "session-control.sqlite")
    try:
        control.create_or_get_thread_creation_record(
            idempotency_key="stream-sibling", initial_state="idle", preimage_hash="a" * 64,
            graph_binding=json.dumps({"graph_id": "stream-owner", "graph_revision": 1,
                "graph_schema_hash": "sha256:" + "a" * 64, "capability_profile_hash": "sha256:" + "b" * 64}),
            capability_profile="{}", created_at=created_at, thread_id=thread_id,
        )
        control.freeze_thread_creation_artifact_manifest(
            "stream-sibling", artifact_manifest="{}",
            artifact_manifest_hash="44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a",
        )
        record = control.publish_thread_creation_record("stream-sibling", session_id=session_id)
    finally:
        control.close()
    (session_node / record.final_relative_locator).mkdir(parents=True)
    return thread_id


@pytest.mark.asyncio
async def test_same_local_turn_streams_are_isolated_by_thread_on_warm_and_cold_reads(
    message_stream_store: MessageStreamStoreCase, sibling_thread: str,
) -> None:
    store, resolver, session_id = message_stream_store
    main = resolver.main_thread_id(session_id)
    streams = {}
    for thread in (main, sibling_thread):
        writer = await store.open(session_id=session_id, thread_id=thread, turn_id="same-turn")
        streams[thread] = writer.turn_stream_id
        await writer.commit("model.started", {"model_call_id": "same-call", "attempt": 1})
        await writer.commit("model.completed", {"model_call_id": "same-call", "status": "completed"})
        await writer.commit("stream.completed", {"status": "completed"})
    assert len(set(streams.values())) == 2
    index = json.loads(store._index_path(session_id).read_text())
    assert index == {"format_version": 2, "threads": {thread: {"same-turn": stream} for thread, stream in streams.items()}}
    for reader in (store, MessageStreamStore(path_resolver=resolver)):
        for thread, stream in streams.items():
            writer = await reader.open_existing(session_id=session_id, thread_id=thread, turn_id="same-turn")
            assert writer.turn_stream_id == stream
            state = await reader.get_state(stream)
            assert (state["session_id"], state["thread_id"], state["turn_id"]) == (session_id, thread, "same-turn")
            with pytest.raises(MessageStreamError, match="关联键不匹配"):
                await reader.open_existing(session_id=session_id, thread_id=thread, turn_id="same-turn",
                    turn_stream_id=streams[sibling_thread if thread == main else main])
    child_only = await store.open(session_id=session_id, thread_id=sibling_thread, turn_id="child-only")
    with pytest.raises(MessageStreamNotFoundError):
        await store.open_existing(session_id=session_id, thread_id=main, turn_id="child-only")
    assert child_only.thread_id == sibling_thread


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["open", "open_existing"])
@pytest.mark.parametrize("thread", ["missing", None, "", "main"])
async def test_stream_lookup_requires_explicit_canonical_thread_before_any_write(
    message_stream_store: MessageStreamStoreCase, operation: str, thread: str | None,
) -> None:
    store, resolver, session_id = message_stream_store
    node = resolver.resolve_session_node(session_id)
    before = {path: path.read_bytes() for path in node.rglob("*") if path.is_file()}
    arguments = {"session_id": session_id, "turn_id": "turn"}
    if thread != "missing":
        arguments["thread_id"] = thread
    with pytest.raises((TypeError, ValueError), match="thread_id"):
        await getattr(store, operation)(**arguments)
    assert {path: path.read_bytes() for path in node.rglob("*") if path.is_file()} == before


@pytest.mark.asyncio
async def test_legacy_session_only_stream_index_is_explicitly_incompatible(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, resolver, session_id = message_stream_store
    path = store._index_path(session_id)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"same-turn": "old-stream"}))
    with pytest.raises(MessageStreamError, match="索引格式不兼容"):
        await store.open_existing(session_id=session_id, thread_id=resolver.main_thread_id(session_id), turn_id="same-turn")
    assert json.loads(path.read_text()) == {"same-turn": "old-stream"}


@pytest.mark.asyncio
async def test_event_commit_is_idempotent_and_terminal_gate_is_strict(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, _, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_message_stream_test")
    subscription = await store.subscribe(writer.turn_stream_id)
    first = await writer.commit(
        "block.started",
        {
            "block_id": "block_1",
            "block_index": 0,
            "carrier_type": "reasoning",
        },
        block_id="block_1",
        event_id="evt_idempotent",
    )
    duplicate = await writer.commit(
        "block.started",
        {
            "block_id": "block_1",
            "block_index": 0,
            "carrier_type": "reasoning",
        },
        block_id="block_1",
        event_id="evt_idempotent",
    )
    assert duplicate == first
    assert (await subscription.get())["event_id"] == "evt_idempotent"

    await writer.commit(
        "block.completed",
        {
            "block_id": "block_1",
            "block_index": 0,
            "carrier_type": "reasoning",
            "status": "completed",
            "completion_reason": "upstream_completed",
        },
        block_id="block_1",
    )
    await writer.commit("stream.completed", {"status": "completed"})
    with pytest.raises(MessageStreamTerminalError):
        await writer.commit(
            "block.delta",
            {
                "block_id": "block_1",
                "carrier_type": "reasoning",
                "operation": "append",
                "text": "迟到",
            },
            block_id="block_1",
        )
    rejected = await writer.commit(
        "interrupt.requested",
        {"interrupt_request_id": "intr_late", "reason": "user_requested"},
    )
    assert rejected["type"] == "interrupt.rejected"

    await store.unsubscribe(subscription)
    events = await store.list_events(
        session_id=session_id,
        turn_stream_id=writer.turn_stream_id,
    )
    assert "stream.completed" in [event["type"] for event in events]
    assert events[-1]["type"] == "interrupt.rejected"


@pytest.mark.asyncio
async def test_tool_event_identity_is_persisted_and_mismatch_is_rejected(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    _, resolver, session_id = message_stream_store
    store = MessageStreamStore(path_resolver=resolver, workspace_id="workspace_1")
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_tool_identity")
    event = await writer.commit(
        "tool.completed",
        {
            "model_call_id": "model_1",
            "tool_execution_id": "exec_1",
            "tool_call_id": "call_1",
            "tool_invocation_id": "invocation_1",
            "tool_attempt_id": "attempt_1",
            "tool_name": "shell",
            "status": "completed",
            "outcome": "success",
            "completion_reason": "tool_completed",
            "result": "ok",
        },
    )

    assert event["workspace_id"] == "workspace_1"
    assert event["model_call_id"] == "model_1"
    assert event["tool_execution_id"] == "exec_1"
    assert event["tool_call_id"] == "call_1"
    assert event["tool_invocation_id"] == "invocation_1"
    assert event["tool_attempt_id"] == "attempt_1"
    assert "workspace_id" not in event["payload"]

    with pytest.raises(MessageStreamError, match="tool_call_id"):
        await writer.commit(
            "tool.completed",
            {**event["payload"], "tool_call_id": "call_2"},
            model_call_id="model_1",
            tool_execution_id="exec_1",
            tool_call_id="call_1",
            tool_invocation_id="invocation_1",
            tool_attempt_id="attempt_1",
        )


@pytest.mark.asyncio
async def test_stream_terminal_event_survives_unrelated_catalog_drift(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, resolver, session_id = message_stream_store
    session_dir = resolver.resolve_session_node(session_id)
    (session_dir.parent / "ses_unindexed_runtime_drift_12345678").mkdir()

    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id="job_runtime_drift_terminal",
    )
    await writer.commit("stream.failed", {"code": "execution_error", "message": "工具执行失败", "resumable": True, "after_interrupt_requested": False})

    state = await store.get_state(writer.turn_stream_id)
    assert state["stream_status"] == "failed"
    assert state["failure"]["code"] == "execution_error"


@pytest.mark.asyncio
async def test_stream_events_do_not_duplicate_full_checkpoint_on_disk(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, resolver, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_compact_checkpoint")
    for _ in range(32):
        await writer.commit(
            "block.delta",
            {
                "block_id": "block_1",
                "carrier_type": "text",
                "operation": "append",
                "text": "x" * 256,
            },
            block_id="block_1",
        )

    stream_path = (
        resolver.resolve_session_node(session_id)
        / "message_streams"
        / f"{writer.turn_stream_id}.jsonl"
    )
    state_path = stream_path.with_suffix(".state.json")
    records = [json.loads(line) for line in stream_path.read_text().splitlines()]
    assert all(record["checkpoint"] == {} for record in records)
    assert state_path.is_file()
    assert stream_path.stat().st_size < 100_000

    restarted = MessageStreamStore(path_resolver=resolver)
    restarted_writer = await restarted.open(thread_id=restarted._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id="job_compact_checkpoint",
    )
    state = await restarted.get_state(restarted_writer.turn_stream_id)
    assert state["snapshot_seq"] == 33
    assert state["blocks"][0]["text"] == "x" * (256 * 32)


@pytest.mark.asyncio
async def test_live_projection_bounds_large_text_until_canonical_history_is_ready(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, _, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_large_live_text")
    await writer.commit(
        "block.started",
        {"block_id": "block_large", "block_index": 0, "carrier_type": "text"},
        block_id="block_large",
    )
    await writer.commit(
        "block.delta",
        {
            "block_id": "block_large",
            "carrier_type": "text",
            "operation": "append",
            "text": "a" * 200_000,
        },
        block_id="block_large",
    )
    await writer.commit(
        "block.delta",
        {
            "block_id": "block_large",
            "carrier_type": "text",
            "operation": "append",
            "text": "b" * 200_000,
        },
        block_id="block_large",
    )
    await writer.commit(
        "tool.started",
        {
            "tool_execution_id": "tool_large",
            "tool_call_id": "call_large",
            "tool_name": "large_tool",
        },
        tool_execution_id="tool_large",
    )
    await writer.commit(
        "tool.completed",
        {
            "tool_execution_id": "tool_large",
            "tool_call_id": "call_large",
            "tool_name": "large_tool",
            "status": "completed",
            "result": "r" * 100_000,
        },
        tool_execution_id="tool_large",
    )

    state = await store.get_state(writer.turn_stream_id)
    block_text = state["blocks"][0]["text"]
    assert len(block_text) == 256 * 1024
    assert block_text.startswith("a")
    assert block_text.endswith("b")
    assert "消息流展示已截断" in block_text
    tool_result = state["tool_executions"][0]["result"]
    assert len(tool_result) == 64 * 1024
    assert "消息流展示已截断" in tool_result


@pytest.mark.asyncio
async def test_slow_state_snapshot_keeps_fanout_live_and_coalesces_pending_versions(
    message_stream_store: MessageStreamStoreCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, resolver, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_snapshot_fanout")
    subscription = await store.subscribe(writer.turn_stream_id)
    monkeypatch.setattr(
        message_stream_store_module,
        "MESSAGE_STREAM_SNAPSHOT_INTERVAL_EVENTS",
        1,
    )

    snapshot_started = threading.Event()
    release_snapshot = threading.Event()
    original_write_snapshot = store._write_state_snapshot

    def slow_write_snapshot(
        snapshot_session_id: str,
        turn_stream_id: str,
        state: dict[str, object],
    ) -> None:
        snapshot_started.set()
        if not release_snapshot.wait(timeout=10):
            raise TimeoutError("模拟状态快照阻塞")
        original_write_snapshot(snapshot_session_id, turn_stream_id, state)

    monkeypatch.setattr(store, "_write_state_snapshot", slow_write_snapshot)
    commit_task = asyncio.create_task(
        writer.commit(
            "block.delta",
            {
                "block_id": "block_1",
                "carrier_type": "text",
                "operation": "append",
                "text": "即时",
            },
            block_id="block_1",
        )
    )
    try:
        await asyncio.wait_for(asyncio.to_thread(snapshot_started.wait, 1), 2)
        event = await asyncio.wait_for(subscription.get(), 0.2)
        assert event["type"] == "block.delta"
        assert not release_snapshot.is_set()
        assert commit_task.done()
        await commit_task
        for _ in range(64):
            await writer.commit("block.delta", {
                "block_id": "block_1", "operation": "append", "text": "后续",
            }, block_id="block_1")
        await writer.commit("stream.completed", {"status": "completed"})
        # 慢盘期间仍继续提交，但不能每触发一次快照就多保留一棵历史状态。
        pending = [task for task in asyncio.all_tasks()
                   if task.get_coro().cr_code is store._persist_state_snapshot.__func__.__code__]
        assert len(pending) == 1
    finally:
        release_snapshot.set()
        if not commit_task.done():
            await commit_task
        await asyncio.gather(*store._snapshot_tasks.values())
        await store.unsubscribe(subscription)
    state = await store.get_state(writer.turn_stream_id)
    assert state["stream_status"] == "completed"
    assert state["blocks"][0]["text"] == "即时" + "后续" * 64
    assert json.loads(store._state_path(session_id, writer.turn_stream_id).read_text()) == state
    cold = MessageStreamStore(path_resolver=resolver)
    await cold.open_existing(session_id=session_id, thread_id=resolver.main_thread_id(session_id), turn_id=writer.turn_id)
    assert await cold.get_state(writer.turn_stream_id) == state


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["completed", "cancelled", "snapshot_failed"])
async def test_compaction_settles_pending_snapshot_before_recovery(
    message_stream_store: MessageStreamStoreCase,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    store, resolver, session_id = message_stream_store
    thread_id = resolver.main_thread_id(session_id)
    writer = await store.open(session_id=session_id, thread_id=thread_id, turn_id="snapshot_order")
    await asyncio.gather(*store._snapshot_tasks.values())
    monkeypatch.setattr(message_stream_store_module, "MESSAGE_STREAM_SNAPSHOT_INTERVAL_EVENTS", 1)
    started, release, appended = threading.Event(), threading.Event(), threading.Event()
    original_snapshot, original_append = store._write_state_snapshot, store._append_event

    def blocked_snapshot(owner: str, stream: str, state: Mapping[str, Any]) -> None:
        if state["snapshot_seq"] == 2:
            started.set()
            if not release.wait(5):
                raise TimeoutError("旧快照未释放")
        if state["snapshot_seq"] == 3 and outcome == "snapshot_failed":
            raise OSError("裁剪前快照写入失败")
        original_snapshot(owner, stream, state)

    def observed_append(path: Path, record: MessageStreamRecord) -> bool:
        result = original_append(path, record)
        if record.event["event_seq"] == 3:
            appended.set()
        return result

    monkeypatch.setattr(store, "_write_state_snapshot", blocked_snapshot)
    monkeypatch.setattr(store, "_append_event", observed_append)
    payload = {"block_id": "text", "operation": "append", "text": "旧"}
    await writer.commit("block.delta", payload)
    pending = None
    try:
        assert await asyncio.to_thread(started.wait, 3)
        monkeypatch.setattr(message_stream_store_module, "MESSAGE_STREAM_MAX_BYTES", 1)
        monkeypatch.setattr(message_stream_store_module, "MESSAGE_STREAM_RETAINED_BYTES", 1)
        pending = asyncio.create_task(writer.commit("block.delta", {**payload, "text": "新"}))
        assert await asyncio.to_thread(appended.wait, 3)
        if outcome == "cancelled":
            pending.cancel()
        assert not pending.done(), "裁剪提交必须等待旧快照结算"
    finally:
        release.set()
        results = await asyncio.gather(*([pending] if pending else []), return_exceptions=True)
        await asyncio.gather(*store._snapshot_tasks.values(), return_exceptions=True)
    if outcome == "completed":
        assert results[0]["event_seq"] == 3
    else:
        assert isinstance(results[0], asyncio.CancelledError if outcome == "cancelled" else OSError)
    cold = MessageStreamStore(path_resolver=resolver)
    await cold.open_existing(session_id=session_id, thread_id=thread_id, turn_id=writer.turn_id)
    state = await cold.get_state(writer.turn_stream_id)
    assert state["snapshot_seq"] == 3
    assert state["blocks"][0]["text"] == "旧新"
    if outcome == "snapshot_failed":
        events = await cold.list_events(session_id=session_id, turn_stream_id=writer.turn_stream_id, after_seq=0)
        assert [event["event_seq"] for event in events] == [1, 2, 3]
    else:
        assert json.loads(store._state_path(session_id, writer.turn_stream_id).read_text()) == state
    following = await writer.commit("block.delta", {**payload, "text": "后"})
    assert following["event_seq"] == 4
    await asyncio.gather(*store._snapshot_tasks.values())


@pytest.mark.asyncio
async def test_thread_observer_rechecks_transitions_during_initial_history_read(
    message_stream_store: MessageStreamStoreCase,
    sibling_thread: str,
) -> None:
    store, resolver, session_id = message_stream_store
    thread_id = resolver.main_thread_id(session_id)
    started, release_first = asyncio.Event(), asyncio.Event()
    initial = TranscriptHistoryVersionDTO(projection_epoch=1, history_view_revision=0)
    settled = TranscriptHistoryVersionDTO(projection_epoch=1, history_view_revision=1)
    current = initial

    async def read_version() -> TranscriptHistoryVersionDTO:
        version = current
        if not started.is_set():
            started.set()
            await release_first.wait()
        return version

    read = AsyncMock(side_effect=read_version)
    async with asyncio.timeout(5), aclosing(store.thread_records(
        session_id=session_id, thread_id=thread_id, turn_stream_id=None, after_seq=0,
        read_history_version=read,
    )) as records, aclosing(store.thread_records(
        session_id=session_id, thread_id=thread_id, turn_stream_id=None, after_seq=0,
        read_history_version=read,
    )) as second_records:
        async with asyncio.TaskGroup() as pending:
            first_position = pending.create_task(anext(records))
            await started.wait()
            second_position = pending.create_task(anext(second_records))
            await asyncio.sleep(0)
            await store.open(session_id=session_id, thread_id=sibling_thread, turn_id="sibling")
            read.assert_awaited_once()
            first = await store.open(session_id=session_id, thread_id=thread_id, turn_id="settled-before-first-read")
            await first.commit("stream.completed", {"status": "completed"})
            current = settled
            release_first.set()
        expected = TranscriptPositionDTO(**settled.model_dump(), active_turn_stream_id=None)
        assert first_position.result() == second_position.result() == expected
        assert read.await_count == 2
        next_stream = await store.open(session_id=session_id, thread_id=thread_id, turn_id="running")
        assert await anext(records) == TranscriptPositionDTO(
            **settled.model_dump(), active_turn_stream_id=next_stream.turn_stream_id,
        )
        opened = await anext(records)
        assert isinstance(opened, dict) and opened["type"] == "stream.opened"
        assert opened["turn_stream_id"] == next_stream.turn_stream_id
    assert store._thread_observers == {}
    assert store._subscriptions == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("after_seq", "use_snapshot"),
    [(0, True), (1, True), (2, False)],
    ids=["initial-snapshot", "long-gap", "short-gap"],
)
async def test_thread_transcript_selects_snapshot_and_preserves_the_live_tail(
    message_stream_store: MessageStreamStoreCase,
    monkeypatch: pytest.MonkeyPatch,
    after_seq: int,
    use_snapshot: bool,
) -> None:
    store, resolver, session_id = message_stream_store
    thread_id = resolver.main_thread_id(session_id)
    writer = await store.open(session_id=session_id, thread_id=thread_id, turn_id="active")
    text_events = message_stream_store_module.MESSAGE_STREAM_TRANSCRIPT_REPLAY_EVENTS + 1
    delta = {"block_id": "block", "operation": "append", "text": "字"}
    for _ in range(text_events):
        await writer.commit("block.delta", delta)

    replay = AsyncMock(wraps=store.list_events)
    monkeypatch.setattr(store, "list_events", replay)
    appended = None

    recover = store._recovery_snapshot

    async def append_during_snapshot(stream_id):
        nonlocal appended
        snapshot = await recover(stream_id)
        appended = await writer.commit("block.delta", {**delta, "text": "尾"})
        return snapshot

    monkeypatch.setattr(store, "_recovery_snapshot", append_during_snapshot)

    version = TranscriptHistoryVersionDTO(projection_epoch=1, history_view_revision=0)
    read_version = AsyncMock(return_value=version)
    high_water = text_events + 1
    async with asyncio.timeout(5), aclosing(store.thread_records(
        session_id=session_id, thread_id=thread_id,
        turn_stream_id=writer.turn_stream_id if after_seq else None, after_seq=after_seq,
        read_history_version=read_version,
    )) as records:
        assert await anext(records) == TranscriptPositionDTO(
            **version.model_dump(), active_turn_stream_id=writer.turn_stream_id,
        )
        if not after_seq:
            updated = version.model_copy(update={"history_view_revision": 1})
            read_version.return_value = updated
            store.publish_history_changed(session_id, thread_id)
            assert await anext(records) == TranscriptPositionDTO(
                **updated.model_dump(), active_turn_stream_id=writer.turn_stream_id,
            )
        if use_snapshot:
            snapshot = await anext(records)
            assert isinstance(snapshot, dict) and snapshot["type"] == "stream.snapshot"
            assert snapshot["event_seq"] == high_water
            assert snapshot["payload"]["blocks"][0]["text"] == "字" * text_events
        else:
            for seq in range(after_seq + 1, high_water + 1):
                event = await anext(records)
                assert isinstance(event, dict) and event["event_seq"] == seq
                assert event["type"] == ("stream.opened" if seq == 1 else "block.delta")
        if appended is None:
            appended = await writer.commit("block.delta", {**delta, "text": "尾"})
        assert appended["event_seq"] == high_water + 1
        assert await anext(records) == appended
        assert replay.await_count == (0 if use_snapshot else 1)


@pytest.mark.asyncio
async def test_thread_context_projection_shares_reads_and_replays_at_body_cursor(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, resolver, session_id = message_stream_store
    thread_id = resolver.main_thread_id(session_id)
    writer = await store.open(session_id=session_id, thread_id=thread_id, turn_id="paired")
    version = TranscriptHistoryVersionDTO(projection_epoch=1, history_view_revision=0)
    position = TranscriptPositionDTO(**version.model_dump(), active_turn_stream_id=writer.turn_stream_id)
    start = await writer.commit("model.started", {"model_call_id": "paired-call", "attempt": 1})
    marker = TranscriptContextNoticesDTO.model_validate({
        "turn_id": writer.turn_id, "turn_stream_id": writer.turn_stream_id,
        "event_seq": start["event_seq"], "projection_epoch": 1,
        "items": [{"id": "reminder", "kind": "context_notice", "projection": "summary",
                   "source": {"message_sequence": 1}, "context_model_call_id": "paired-call",
                   "context_anchor": "before_user_message",
                   "context_content_ref": {"kind": "item", "item_id": "reminder"}}],
    })
    read = AsyncMock(return_value=marker)

    def observe(after_seq: int = 0):
        return store.thread_records(
            session_id=session_id, thread_id=thread_id, turn_stream_id=writer.turn_stream_id,
            after_seq=after_seq, read_history_version=AsyncMock(return_value=version), read_context_notices=read,
        )

    async with asyncio.timeout(5), aclosing(observe()) as first, aclosing(observe()) as second:
        for records in (first, second):
            assert await anext(records) == position
            assert await anext(records) == marker
        read.assert_awaited_once()
        assert read.await_args.args[0]["type"] == "stream.snapshot"
        await first.aclose()
        snapshot = await anext(second)
        assert isinstance(snapshot, dict) and snapshot["event_seq"] == start["event_seq"]
        assert snapshot["type"] == "stream.snapshot"
        async with aclosing(observe(after_seq=1)) as reconnected:
            assert await anext(reconnected) == position
            assert await anext(reconnected) == marker
            assert await anext(reconnected) == start
        assert read.await_count == 2
        assert read.await_args.args == (start,)


@pytest.mark.asyncio
async def test_thread_settled_follows_terminal_records_and_survives_resubscription(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, resolver, session_id = message_stream_store
    thread_id = resolver.main_thread_id(session_id)
    version = TranscriptHistoryVersionDTO(projection_epoch=1, history_view_revision=0)
    def observe():
        return store.thread_records(
            session_id=session_id, thread_id=thread_id, turn_stream_id=None, after_seq=0,
            read_history_version=AsyncMock(return_value=version),
        )

    writer = await store.open(session_id=session_id, thread_id=thread_id, turn_id="settle", job_id="job_first")
    async with asyncio.timeout(5), aclosing(observe()) as records:
        assert await anext(records) == TranscriptPositionDTO(
            **version.model_dump(), active_turn_stream_id=writer.turn_stream_id,
        )
        opened = await anext(records)
        assert isinstance(opened, dict) and opened["type"] == "stream.snapshot"
        await writer.commit("stream.completed", {"status": "completed"})
        store.publish_thread_settled(session_id, thread_id, "job_first", "settle")
        terminal = await anext(records)
        assert isinstance(terminal, dict) and terminal["type"] == "stream.completed"
        assert terminal["payload"]["status"] == "completed" and terminal["job_id"] == "job_first"
        assert await anext(records) == TranscriptPositionDTO(**version.model_dump(), active_turn_stream_id=None)
        settlement = await anext(records)
        assert isinstance(settlement, TranscriptSettledDTO) and settlement.job_id == "job_first"
        assert settlement.prediction_event_id is not None
        source = store.composer_prediction_event(session_id, thread_id, settlement.prediction_event_id)
        assert source is not None and (source.job_id, source.turn_id) == ("job_first", "settle")
    async with asyncio.timeout(5), aclosing(observe()) as reconnected:
        assert await anext(reconnected) == TranscriptPositionDTO(**version.model_dump(), active_turn_stream_id=None)
        assert await anext(reconnected) == TranscriptSettledDTO(job_id="job_first")
        store.publish_history_changed(session_id, thread_id)
        assert store.composer_prediction_event(session_id, thread_id, settlement.prediction_event_id) is None
        writer = await store.open(session_id=session_id, thread_id=thread_id, turn_id="settle-next", job_id="job_next")
        assert await anext(reconnected) == TranscriptPositionDTO(
            **version.model_dump(), active_turn_stream_id=writer.turn_stream_id,
        )
        opened = await anext(reconnected)
        assert isinstance(opened, dict) and opened["type"] == "stream.opened"


@pytest.mark.asyncio
async def test_history_only_observer_only_receives_versions_and_settlement_reports_reply(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, resolver, session_id = message_stream_store
    thread_id = resolver.main_thread_id(session_id)
    version = TranscriptHistoryVersionDTO(projection_epoch=1, history_view_revision=0)
    records_version = AsyncMock(return_value=version)
    records = store.thread_records(
        session_id=session_id, thread_id=thread_id, turn_stream_id=None, after_seq=0,
        read_history_version=records_version, history_only=True,
    )
    async with asyncio.timeout(5), aclosing(records):
        assert await anext(records) == TranscriptPositionDTO(**version.model_dump(), active_turn_stream_id=None)
        writer = await store.open(session_id=session_id, thread_id=thread_id, turn_id="reply-turn", job_id="reply-job")
        assert await anext(records) == TranscriptPositionDTO(
            **version.model_dump(), active_turn_stream_id=writer.turn_stream_id,
        )
        await writer.commit("block.delta", {
            "block_id": "reply", "carrier_type": "text", "operation": "append", "text": "回复",
        })
        await writer.commit("stream.completed", {"status": "completed"})
        assert await anext(records) == TranscriptPositionDTO(**version.model_dump(), active_turn_stream_id=None)
        waiting = asyncio.create_task(anext(records))
        await asyncio.sleep(0)
        assert not waiting.done()
        assert store.publish_thread_settled(session_id, thread_id, "reply-job", "reply-turn")
        assert not store.publish_thread_settled(session_id, thread_id, "reply-job", "reply-turn")
        next_version = version.model_copy(update={"history_view_revision": 1})
        records_version.return_value = next_version
        store.publish_history_changed(session_id, thread_id)
        assert await waiting == TranscriptPositionDTO(**next_version.model_dump(), active_turn_stream_id=None)


@pytest.mark.asyncio
async def test_oversized_stream_retains_tail_and_recovers_from_snapshot(
    message_stream_store: MessageStreamStoreCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, resolver, session_id = message_stream_store
    monkeypatch.setattr(message_stream_store_module, "MESSAGE_STREAM_MAX_BYTES", 1_000)
    monkeypatch.setattr(message_stream_store_module, "MESSAGE_STREAM_RETAINED_BYTES", 260)
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_stream_retention")

    for index in range(12):
        await writer.commit(
            "block.delta",
            {
                "block_id": "block_1",
                "operation": "append",
                "text": f"event-{index}",
            },
            block_id="block_1",
        )

    stream_path = (
        resolver.resolve_session_node(session_id)
        / "message_streams"
        / f"{writer.turn_stream_id}.jsonl"
    )
    assert stream_path.stat().st_size < 1_000
    with pytest.raises(MessageStreamCursorGoneError):
        await store.list_events(
            session_id=session_id,
            turn_stream_id=writer.turn_stream_id,
            after_seq=0,
        )

    snapshot = await store.snapshot_event(writer.turn_stream_id)
    assert snapshot["payload"]["snapshot_seq"] == 13
    assert snapshot["payload"]["blocks"][0]["text"].endswith("event-11")
    version = TranscriptHistoryVersionDTO(projection_epoch=1, history_view_revision=0)
    async with asyncio.timeout(5), aclosing(store.thread_records(
        session_id=session_id, thread_id=writer.thread_id, turn_stream_id=writer.turn_stream_id, after_seq=1,
        read_history_version=AsyncMock(return_value=version),
    )) as records:
        assert await anext(records) == TranscriptPositionDTO(
            **version.model_dump(), active_turn_stream_id=writer.turn_stream_id,
        )
        recovered = await anext(records)
        assert isinstance(recovered, dict)
        assert recovered["type"] == "stream.snapshot"
        assert (recovered["turn_stream_id"], recovered["event_seq"]) == (writer.turn_stream_id, 13)
        assert recovered["payload"] == snapshot["payload"]
        appended = await writer.commit("block.delta", {
            "block_id": "block_1", "operation": "append", "text": "恢复后继续",
        }, block_id="block_1")
        assert await anext(records) == appended

    restarted = MessageStreamStore(path_resolver=resolver)
    restarted_writer = await restarted.open(thread_id=restarted._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id="job_stream_retention",
    )
    restarted_state = await restarted.get_state(restarted_writer.turn_stream_id)
    assert restarted_state["snapshot_seq"] == 14
    assert restarted_state["blocks"][0]["text"].endswith("event-11恢复后继续")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mutation", "error_pattern"),
    [
        ("gap", "事件序号不连续"),
        ("duplicate_event_id", "重复 event_id"),
        ("foreign_stream", "事件关联键不匹配"),
    ],
)
async def test_restart_rejects_corrupt_event_log_identity_and_order(
    message_stream_store: MessageStreamStoreCase,
    mutation: str,
    error_pattern: str,
) -> None:
    store, resolver, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id=f"job_corrupt_message_stream_{mutation}",
    )
    await writer.commit(
        "block.delta",
        {
            "block_id": "block_1",
            "carrier_type": "text",
            "operation": "append",
            "text": "已持久化",
        },
        block_id="block_1",
    )
    stream_path = (
        resolver.resolve_session_node(session_id)
        / "message_streams"
        / f"{writer.turn_stream_id}.jsonl"
    )
    records = [json.loads(line) for line in stream_path.read_text().splitlines()]
    if mutation == "gap":
        records[1]["event"]["event_seq"] = 4
    elif mutation == "duplicate_event_id":
        records[1]["event"]["event_id"] = records[0]["event"]["event_id"]
    else:
        records[1]["event"]["turn_stream_id"] = "strm_foreign_message_stream"
    stream_path.write_text(
        "".join(
            f"{json.dumps(record, ensure_ascii=False, separators=(',', ':'))}\n"
            for record in records
        ),
        encoding="utf-8",
    )

    restarted = MessageStreamStore(path_resolver=resolver)
    with pytest.raises(MessageStreamError, match=error_pattern):
        await restarted.open_existing(
            thread_id=restarted._path_resolver.main_thread_id(session_id), session_id=session_id,
            turn_id=writer.turn_id,
            turn_stream_id=writer.turn_stream_id,
        )


@pytest.mark.asyncio
async def test_restart_rejects_state_snapshot_with_foreign_identity(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, resolver, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id="job_foreign_message_stream_snapshot",
    )
    snapshot_task = store._snapshot_tasks.get(writer.turn_stream_id)
    if snapshot_task is not None:
        await snapshot_task
    stream_path = (
        resolver.resolve_session_node(session_id)
        / "message_streams"
        / f"{writer.turn_stream_id}.jsonl"
    )
    state_path = stream_path.with_suffix(".state.json")
    state = await store.get_state(writer.turn_stream_id)
    state["turn_stream_id"] = "strm_foreign_message_stream"
    state_path.write_text(
        json.dumps(state, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )

    restarted = MessageStreamStore(path_resolver=resolver)
    with pytest.raises(MessageStreamError, match="状态快照关联键不匹配"):
        await restarted.open_existing(
            thread_id=restarted._path_resolver.main_thread_id(session_id), session_id=session_id,
            turn_id=writer.turn_id,
            turn_stream_id=writer.turn_stream_id,
        )


@pytest.mark.asyncio
async def test_restart_rejects_damaged_state_snapshot(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, resolver, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id="job_damaged_message_stream_snapshot",
    )
    snapshot_task = store._snapshot_tasks.get(writer.turn_stream_id)
    if snapshot_task is not None:
        await snapshot_task
    state_path = (
        resolver.resolve_session_node(session_id)
        / "message_streams"
        / f"{writer.turn_stream_id}.state.json"
    )
    state_path.write_text("{ damaged snapshot", encoding="utf-8")

    restarted = MessageStreamStore(path_resolver=resolver)
    with pytest.raises(MessageStreamError, match="状态快照损坏"):
        await restarted.open_existing(
            thread_id=restarted._path_resolver.main_thread_id(session_id), session_id=session_id,
            turn_id=writer.turn_id,
            turn_stream_id=writer.turn_stream_id,
        )


@pytest.mark.asyncio
async def test_completed_stream_rejects_unfinished_entities(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, _, session_id = message_stream_store

    model_writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id="job_completed_with_model_running",
    )
    await model_writer.commit(
        "model.started",
        {"model_call_id": "model_1", "attempt": 1, "model": "test"},
        model_call_id="model_1",
    )
    with pytest.raises(MessageStreamError, match="model_calls"):
        await model_writer.commit("stream.completed", {"status": "completed"})
    assert (await store.get_state(model_writer.turn_stream_id))["stream_status"] == "open"

    tool_writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id="job_completed_with_tool_running",
    )
    await tool_writer.commit(
        "tool.started",
        {
            "tool_execution_id": "exec_1",
            "tool_call_id": "call_1",
            "tool_name": "shell",
        },
        tool_execution_id="exec_1",
    )
    with pytest.raises(MessageStreamError, match="tool_executions"):
        await tool_writer.commit("stream.completed", {"status": "completed"})

    activity_writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id="job_completed_with_activity_running",
    )
    await activity_writer.commit(
        "activity.started",
        {
            "activity_id": "activity_1",
            "kind": "context.compaction",
            "status": "running",
        },
    )
    with pytest.raises(MessageStreamError, match="activities"):
        await activity_writer.commit("stream.completed", {"status": "completed"})


@pytest.mark.asyncio
async def test_terminal_stream_cache_is_bounded_and_evicted_state_reloads(
    message_stream_store: MessageStreamStoreCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _, session_id = message_stream_store
    monkeypatch.setattr(
        message_stream_store_module,
        "MESSAGE_STREAM_TERMINAL_CACHE_MAX_ENTRIES",
        3,
    )
    stream_ids: list[str] = []
    for index in range(6):
        writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id),
            session_id=session_id,
            turn_id=f"job_terminal_cache_{index}",
        )
        await writer.commit("stream.completed", {"status": "completed"})
        stream_ids.append(writer.turn_stream_id)

    terminal_ids = [
        stream_id
        for stream_id, state in store._states.items()
        if state["stream_status"] == "completed"
    ]
    assert terminal_ids == stream_ids[-3:]
    assert set(store._terminal_state_sizes) == set(terminal_ids)
    assert stream_ids[0] not in store._event_ids
    assert stream_ids[0] not in store._replay_events

    reopened = await store.open_existing(
        thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id,
        turn_id="job_terminal_cache_0",
    )
    assert reopened.turn_stream_id == stream_ids[0]
    assert (await store.get_state(stream_ids[0]))["stream_status"] == "completed"
    assert len(
        [
            state
            for state in store._states.values()
            if state["stream_status"] == "completed"
        ]
    ) == 3


@pytest.mark.asyncio
async def test_terminal_stream_cache_respects_byte_budget(
    message_stream_store: MessageStreamStoreCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _, session_id = message_stream_store
    monkeypatch.setattr(
        message_stream_store_module,
        "MESSAGE_STREAM_TERMINAL_CACHE_MAX_ENTRIES",
        10,
    )
    monkeypatch.setattr(
        message_stream_store_module,
        "MESSAGE_STREAM_TERMINAL_CACHE_MAX_BYTES",
        96 * 1024,
    )
    stream_ids: list[str] = []
    for index in range(3):
        writer = await store.open(
            thread_id=store._path_resolver.main_thread_id(session_id),
            session_id=session_id,
            turn_id=f"job_terminal_cache_bytes_{index}",
        )
        # 快照始终很小，事件正文足以触发同一缓存字节预算。
        for event_index in range(4):
            await writer.commit("block.delta", {
                "block_id": "reply", "operation": "item_upsert",
                "item": {"id": "current", "text": f"{index}:{event_index}:" + "x" * 16_384},
            }, event_id=f"cache-{index}-{event_index}")
        await writer.commit("stream.completed", {"status": "completed"})
        stream_ids.append(writer.turn_stream_id)

    terminal_ids = [
        stream_id
        for stream_id, state in store._states.items()
        if state["stream_status"] in {"completed", "interrupted", "failed"}
    ]
    assert terminal_ids == [stream_ids[-1]]
    assert set(store._terminal_state_sizes) == set(terminal_ids)
    reopened = await store.open_existing(
        thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id,
        turn_id="job_terminal_cache_bytes_0",
    )
    original = await reopened.get_event("cache-0-0")
    assert original is not None and original["payload"]["item"]["text"] == "0:0:" + "x" * 16_384
    page = await store.list_events(session_id=session_id, turn_stream_id=reopened.turn_stream_id,
                                   after_seq=0, limit=2)
    assert [event["event_seq"] for event in page] == [1, 2]
    assert page[1] == original
    assert (await reopened.snapshot())["payload"]["stream_status"] == "completed"


@pytest.mark.asyncio
async def test_restart_does_not_retain_terminal_history_in_memory(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, resolver, session_id = message_stream_store
    for index in range(4):
        writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id),
            session_id=session_id,
            turn_id=f"job_restart_terminal_{index}",
        )
        await writer.commit("stream.completed", {"status": "completed"})
    if store._snapshot_tasks:
        await asyncio.gather(*store._snapshot_tasks.values())

    restarted = MessageStreamStore(path_resolver=resolver)
    assert await restarted.reconcile_unfinished_streams() == 0
    assert restarted._states == {}
    assert restarted._event_ids == {}


@pytest.mark.asyncio
async def test_tool_call_projection_does_not_erase_known_name_or_arguments(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, _, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_tool_call_merge")

    await writer.commit(
        "tool_call",
        {
            "tool_call_id": "call_1",
            "tool_name": "invoke_extension_tool",
            "arguments": {"tool_name": "unknown_tool"},
            "status": "streaming",
        },
    )
    await writer.commit(
        "tool_call",
        {
            "tool_call_id": "call_1",
            "tool_name": "",
            "arguments": {},
            "status": "streaming",
        },
    )

    state = await store.get_state(writer.turn_stream_id)
    assert len(state["tool_calls"]) == 1
    tool_call = state["tool_calls"][0]
    assert tool_call["tool_call_id"] == "call_1"
    assert tool_call["tool_name"] == "invoke_extension_tool"
    assert tool_call["arguments"] == {"tool_name": "unknown_tool"}
    assert tool_call["status"] == "streaming"
    assert tool_call["started_seq"] == 2
    assert tool_call["last_event_seq"] == 3
    assert isinstance(tool_call["started_at"], str)
    assert tool_call["updated_at"] == tool_call["started_at"] or isinstance(
        tool_call["updated_at"], str
    )


@pytest.mark.asyncio
async def test_validation_retry_marks_previous_model_blocks_intermediate(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, _, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_retry_projection")
    await writer.commit(
        "model.started",
        {"model_call_id": "model_1", "attempt": 1, "model": "primary"},
        model_call_id="model_1",
    )
    await writer.commit(
        "block.started",
        {
            "block_id": "answer_1",
            "block_index": 0,
            "carrier_type": "text",
        },
        model_call_id="model_1",
        block_id="answer_1",
    )
    await writer.commit(
        "block.completed",
        {
            "block_id": "answer_1",
            "block_index": 0,
            "carrier_type": "text",
            "status": "completed",
        },
        model_call_id="model_1",
        block_id="answer_1",
    )
    await writer.commit(
        "model.completed",
        {
            "model_call_id": "model_1",
            "attempt": 1,
            "outcome": "validation_failed",
        },
        model_call_id="model_1",
    )
    await writer.commit(
        "model.retrying",
        {
            "model_call_id": "model_1",
            "attempt": 1,
            "reason": "需要重新请求",
        },
        model_call_id="model_1",
    )

    state = await store.get_state(writer.turn_stream_id)
    assert state["blocks"][0]["model_call_id"] == "model_1"
    assert state["blocks"][0]["projection"] == "intermediate"


@pytest.mark.asyncio
async def test_restart_reconciles_interrupt_and_unknown_tool_result(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, resolver, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_restart_test", job_id="job_restart_test_owner")
    await writer.commit(
        "tool.started",
        {
            "tool_execution_id": "tool_1",
            "tool_call_id": "call_1",
            "tool_name": "shell",
        },
        tool_execution_id="tool_1",
    )
    await writer.commit(
        "interrupt.requested",
        {"interrupt_request_id": "intr_1", "reason": "user_requested"},
    )

    restarted_store = MessageStreamStore(path_resolver=resolver)
    assert await restarted_store.reconcile_unfinished_streams(terminal_status_writer=admit_message_stream_writer(writer, resolver)) == 1
    state = await restarted_store.get_state(writer.turn_stream_id)
    assert state["stream_status"] == "failed"
    assert state["failure"]["code"] == "execution_lost"
    assert state["failure"]["after_interrupt_requested"] is True
    assert state["tool_executions"][0]["status"] == "completed"
    assert state["tool_executions"][0]["outcome"] == "outcome_unknown"


@pytest.mark.asyncio
async def test_terminal_stream_conservatively_closes_running_activities(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, _, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id="job_activity_terminal_projection",
    )
    await writer.commit(
        "activity.started",
        {
            "activity_id": "approval_1",
            "kind": "approval.wait",
            "status": "running",
            "side_effect_policy": "none",
        },
    )
    await writer.commit(
        "activity.started",
        {
            "activity_id": "resource_1",
            "kind": "resource.operation",
            "status": "running",
            "side_effect_policy": "external",
        },
    )
    await writer.commit(
        "interrupt.requested",
        {"interrupt_request_id": "intr_activity", "reason": "user_requested"},
    )
    await writer.commit("stream.interrupted", {"interrupt_request_id": "intr_activity", "status": "interrupted"})

    state = await store.get_state(writer.turn_stream_id)
    activities = {item["activity_id"]: item for item in state["activities"]}
    assert activities["approval_1"]["status"] == "completed"
    assert activities["approval_1"]["outcome"] == "user_interrupt"
    assert activities["resource_1"]["status"] == "failed"
    assert activities["resource_1"]["outcome"] == "outcome_unknown"


@pytest.mark.asyncio
async def test_interrupt_gate_rejects_late_delta_and_preserves_request(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, _, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_interrupt_gate")
    await writer.commit(
        "block.started",
        {"block_id": "block_1", "block_index": 0, "carrier_type": "reasoning"},
    )
    await writer.commit(
        "interrupt.requested",
        {"interrupt_request_id": "intr_1", "reason": "user_requested"},
    )

    with pytest.raises(MessageStreamTerminalError):
        await writer.commit(
            "block.delta",
            {
                "block_id": "block_1",
                "operation": "append",
                "text": "迟到的 delta",
            },
        )
    with pytest.raises(MessageStreamTerminalError):
        await writer.commit("stream.completed", {"status": "completed"})

    repeated = await writer.commit(
        "interrupt.requested",
        {"interrupt_request_id": "intr_2", "reason": "user_requested"},
        event_id="evt_repeated_interrupt",
    )
    assert repeated["type"] == "interrupt.rejected"
    assert await writer.commit(
        "interrupt.requested",
        {"interrupt_request_id": "intr_2", "reason": "user_requested"},
        event_id="evt_repeated_interrupt",
    ) == repeated
    state = await store.get_state(writer.turn_stream_id)
    assert state["interrupt_state"] == {
        "request_id": "intr_1",
        "status": "requested",
        "reason": "user_requested",
    }

    await writer.commit("stream.interrupted", {"interrupt_request_id": "intr_1", "status": "interrupted"})
    state = await store.get_state(writer.turn_stream_id)
    assert state["stream_status"] == "interrupted"
    assert state["blocks"][0]["status"] == "interrupted"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stage",),
    [("reasoning",), ("text",), ("tool_call",), ("tool_execution",)],
)
async def test_delta_boundary_interrupt_matrix_has_same_live_checkpoint_snapshot_terminal(
    message_stream_store: MessageStreamStoreCase,
    stage: str,
) -> None:
    store, resolver, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id=f"job_delta_interrupt_{stage}",
    )
    subscription = await store.subscribe(writer.turn_stream_id)
    if stage in {"reasoning", "text"}:
        carrier = stage
        await writer.commit(
            "block.started",
            {
                "block_id": f"block_{stage}",
                "block_index": 0,
                "carrier_type": carrier,
            },
            block_id=f"block_{stage}",
        )
        await writer.commit(
            "block.delta",
            {
                "block_id": f"block_{stage}",
                "block_index": 0,
                "carrier_type": carrier,
                "operation": "append",
                "text": f"partial-{stage}",
            },
            block_id=f"block_{stage}",
        )
    elif stage == "tool_call":
        await writer.commit(
            "tool_call.delta",
            {
                "tool_call_id": "call_partial",
                "tool_name": "shell",
                "arguments": {"command": "echo"},
                "status": "accumulating",
                "arguments_complete": False,
            },
        )
    else:
        await writer.commit(
            "tool.started",
            {
                "tool_execution_id": "exec_unknown",
                "tool_call_id": "call_unknown",
                "tool_name": "shell",
            },
            tool_execution_id="exec_unknown",
        )

    await writer.commit(
        "interrupt.requested",
        {
            "interrupt_request_id": f"intr_{stage}",
            "reason": "user_requested",
        },
        event_id=f"intr_{stage}",
    )
    await writer.commit("stream.interrupted", {"interrupt_request_id": f"intr_{stage}", "status": "interrupted"})
    live_events = [
        await subscription.get()
        for _ in range(4 if stage in {"reasoning", "text"} else 3)
    ]
    live_types = [event["type"] for event in live_events]
    assert "interrupt.requested" in live_types
    assert live_types[-1] == "stream.interrupted"

    state = await store.get_state(writer.turn_stream_id)
    assert state["stream_status"] == "interrupted"
    assert state["snapshot_seq"] == live_events[-1]["event_seq"]
    if stage == "tool_execution":
        assert state["tool_executions"][0]["outcome"] == "outcome_unknown"
    if stage == "tool_call":
        assert state["tool_calls"][0]["status"] in {"cancelled", "incomplete"}
    if stage in {"reasoning", "text"}:
        assert state["blocks"][0]["partial"] is True

    restarted = MessageStreamStore(path_resolver=resolver)
    restarted_writer = await restarted.open_existing(
        thread_id=restarted._path_resolver.main_thread_id(session_id), session_id=session_id,
        turn_id=f"job_delta_interrupt_{stage}",
        turn_stream_id=writer.turn_stream_id,
    )
    snapshot = await restarted_writer.snapshot()
    assert snapshot["event_seq"] == live_events[-1]["event_seq"]
    assert snapshot["payload"]["stream_status"] == "interrupted"


@pytest.mark.asyncio
async def test_tool_message_completion_stays_persisted_through_interrupt_and_reopen(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, resolver, session_id = message_stream_store
    turn_id = "job_reconciled_tool_message_interrupt"
    writer = await store.open(
        thread_id=store._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id=turn_id,
    )
    canonical_item_sink = AsyncMock()
    tool_result_sink = AsyncMock(wraps=lambda completion: SimpleNamespace(
        tool_execution=completion.tool_execution,
        payload={"content": completion.content, "tool_outcome": completion.tool_outcome},
    ))
    runtime = MessageStreamRuntime(
        writer,
        canonical_item_sink=canonical_item_sink,
        tool_result_sink=tool_result_sink,
    )

    model_call_id = "model_tool_message"
    provider_call_id = "call_tool_message"
    await runtime.start_model(model_call_id, "primary")
    await runtime.accept_message_chunk(
        AIMessageChunk(
            content="",
            tool_call_chunks=[
                {
                    "index": 0,
                    "id": provider_call_id,
                    "name": "read_file",
                    "args": '{"path":"README.md"}',
                }
            ],
        )
    )
    reconcile = asyncio.create_task(
        runtime.complete_tool_from_message(
            ToolMessage(
                content="README 内容",
                tool_call_id=provider_call_id,
                name="read_file",
            ),
            model_call_id=model_call_id,
        )
    )
    call_id = f"{model_call_id}:tool-call:{provider_call_id}"
    await asyncio.sleep(0)
    assert not reconcile.done()
    assert runtime.claim_tool_call_id(model_call_id, provider_call_id) == call_id
    await runtime.start_tool(
        tool_execution_id="execution_a",
        tool_call_id=call_id,
        tool_name="read_file",
    )
    await reconcile
    canonical_item_sink.assert_not_awaited()
    tool_result_sink.assert_awaited_once()
    completion: ToolResultCompletion = tool_result_sink.await_args.args[0]
    assert completion.model_call_id == model_call_id
    assert completion.tool_call_id == call_id
    assert completion.tool_invocation_id == (
        f"tool-invocation:{model_call_id}:{provider_call_id}"
    )
    assert completion.tool_attempt_id == "execution_a"
    assert completion.content == "README 内容"
    assert completion.tool_outcome == "success"

    tool_events = [
        event for event in await store.list_events(
            session_id=session_id,
            turn_stream_id=writer.turn_stream_id,
        )
        if event["type"] in {"tool_call.completed", "tool.started", "tool.completed"}
    ]
    assert [event["type"] for event in tool_events] == [
        "tool_call.completed",
        "tool.started",
        "tool.completed",
    ]
    assert tool_events[0]["payload"]["completion_reason"] == "tool_started"
    assert tool_events[1]["payload"]["tool_execution_id"] == "execution_a"
    assert tool_events[2]["payload"]["tool_execution_id"] == "execution_a"
    assert tool_events[2]["payload"]["completion_reason"] == "tool_completed"

    await writer.commit(
        "interrupt.requested",
        {"interrupt_request_id": "intr_tool_message", "reason": "user_requested"},
    )
    await runtime.finalize_interruption_facts()
    await writer.commit("stream.interrupted", {"interrupt_request_id": "intr_tool_message", "status": "interrupted"})
    tool_result_sink.assert_awaited_once()

    state = await store.get_state(writer.turn_stream_id)
    assert state["stream_status"] == "interrupted"
    assert len(state["tool_calls"]) == 1
    assert state["tool_calls"][0]["status"] == "completed"
    assert state["tool_calls"][0]["completion_reason"] == "tool_started"
    assert state["tool_calls"][0]["arguments_complete"] is True
    executions_by_id = {
        execution["tool_execution_id"]: execution
        for execution in state["tool_executions"]
    }
    assert set(executions_by_id) == {"execution_a"}
    assert executions_by_id["execution_a"]["status"] == "completed"
    assert executions_by_id["execution_a"]["outcome"] == "success"
    assert executions_by_id["execution_a"]["result"] == "README 内容"
    assert executions_by_id["execution_a"]["completion_reason"] == "tool_completed"

    events = await store.list_events(
        session_id=session_id,
        turn_stream_id=writer.turn_stream_id,
    )
    call_completions = [
        event for event in events if event["type"] == "tool_call.completed"
    ]
    assert len(call_completions) == 1
    assert (
        call_completions[0]["payload"]["completion_reason"]
        == "tool_started"
    )
    tool_completions = [event for event in events if event["type"] == "tool.completed"]
    assert len(tool_completions) == 1
    assert call_completions[0]["event_seq"] < tool_completions[0]["event_seq"]

    restarted = MessageStreamStore(path_resolver=resolver)
    restarted_writer = await restarted.open_existing(
        thread_id=restarted._path_resolver.main_thread_id(session_id), session_id=session_id,
        turn_id=turn_id,
        turn_stream_id=writer.turn_stream_id,
    )
    reopened = (await restarted_writer.snapshot())["payload"]
    assert reopened["stream_status"] == "interrupted"
    assert reopened["tool_calls"][0]["status"] == "completed"
    assert reopened["tool_calls"][0]["completion_reason"] == "tool_started"
    reopened_executions = {
        execution["tool_execution_id"]: execution
        for execution in reopened["tool_executions"]
    }
    assert set(reopened_executions) == {"execution_a"}
    assert reopened_executions["execution_a"]["status"] == "completed"
    assert reopened_executions["execution_a"]["outcome"] == "success"
    assert reopened_executions["execution_a"]["result"] == "README 内容"
    assert reopened_executions["execution_a"]["completion_reason"] == "tool_completed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "completion_path",
    ["normal", "tool_message", "pending_tool_message"],
)
@pytest.mark.parametrize("failure_stage", ["before_append", "after_fsync"])
async def test_tool_completion_writer_failure_reuses_original_completion(
    message_stream_store: MessageStreamStoreCase,
    monkeypatch: pytest.MonkeyPatch,
    completion_path: str,
    failure_stage: str,
) -> None:
    store, resolver, session_id = message_stream_store
    turn_id = f"job_tool_completion_{completion_path}_{failure_stage}"
    writer = await store.open(
        thread_id=resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id=turn_id,
    )
    canonical_item_sink = AsyncMock()
    tool_result_sink = AsyncMock(wraps=lambda completion: SimpleNamespace(
        tool_execution=completion.tool_execution,
        payload={"content": completion.content, "tool_outcome": completion.tool_outcome},
    ))
    runtime = MessageStreamRuntime(
        writer,
        canonical_item_sink=canonical_item_sink,
        tool_result_sink=tool_result_sink,
    )
    model_call_id = "model_tool_completion"
    provider_call_id = "provider_tool_completion"
    await runtime.start_model(model_call_id, "primary")
    await runtime.accept_message_chunk(
        AIMessageChunk(
            content="",
            tool_call_chunks=[
                {
                    "index": 0,
                    "id": provider_call_id,
                    "name": "read_file",
                    "args": '{"path":"README.md"}',
                }
            ],
        )
    )
    call_id = runtime._tool_call_order[-1]
    tool_execution_id = "exec_tool_completion"

    async def start_attempt() -> None:
        runtime.register_tool_start(model_call_id, provider_call_id, tool_execution_id)
        binding = await runtime.tool_binding_for_callback(tool_execution_id)
        assert binding.tool_call_id == call_id
        await runtime.start_tool(
            tool_execution_id=tool_execution_id,
            tool_call_id=call_id,
            tool_name="read_file",
            started_at=binding.started_at,
        )
        runtime.observe_tool_completion(tool_execution_id)

    if completion_path != "pending_tool_message":
        await start_attempt()

    async def complete() -> None:
        if completion_path in {"tool_message", "pending_tool_message"}:
            # ToolMessage 由真实消息流先到达；此处验证它等待工具 start 后持久化结果。
            await runtime.complete_tool_from_message(
                ToolMessage(
                    content="README 原始内容",
                    tool_call_id=provider_call_id,
                    name="read_file",
                    # 此处是 ToolMessage 消息 ID；本测试故意让它与持久 attempt 值相同，不能据消息 ID 创建 attempt。
                    id=(
                        tool_execution_id
                        if completion_path == "pending_tool_message"
                        else None
                    ),
                ),
                model_call_id=model_call_id,
            )
        else:
            await runtime.complete_tool(
                tool_execution_id=tool_execution_id,
                tool_call_id=call_id,
                tool_name="read_file",
                status="succeeded",
                result="README 原始内容",
            )

    original_append = store._append_event
    injected = False
    injected_error = RuntimeError(f"injected {failure_stage}")

    def append_with_failure(path: Path, record: MessageStreamRecord) -> bool:
        nonlocal injected
        event = record.event
        if (
            not injected
            and isinstance(event, Mapping)
            and event.get("type") == "tool.completed"
        ):
            injected = True
            if failure_stage == "after_fsync":
                original_append(path, record)
            raise injected_error
        return original_append(path, record)

    monkeypatch.setattr(store, "_append_event", append_with_failure)
    completion_calls: list[tuple[dict[str, object], str | None]] = []
    original_commit = writer.commit

    async def capture_completion_commit(
        event_type: str,
        payload: Mapping[str, object] | None = None,
        **kwargs: object,
    ) -> dict[str, object]:
        if event_type == "tool.completed":
            completion_calls.append((dict(payload or {}), kwargs.get("event_id")))
        return await original_commit(event_type, payload, **kwargs)

    monkeypatch.setattr(writer, "commit", capture_completion_commit)

    if completion_path == "pending_tool_message":
        completing = asyncio.create_task(complete())
        await asyncio.sleep(0)
        assert not completing.done()
        await start_attempt()
        with pytest.raises(RuntimeError, match=f"injected {failure_stage}") as error_info:
            await completing
    else:
        with pytest.raises(RuntimeError, match=f"injected {failure_stage}") as error_info:
            await complete()
    assert error_info.value is injected_error

    pending = runtime._pending_tool_completions[tool_execution_id]
    active = runtime._active_tool_executions[tool_execution_id]
    assert (active.tool_call_id, active.tool_name) == (call_id, "read_file")
    assert active.evidence is not None
    assert active.evidence.execution_completed_at is not None
    assert tool_execution_id not in runtime._completed_tool_execution_ids
    assert pending.payload["result"] == "README 原始内容"
    if failure_stage == "before_append":
        state_after_failure = await store.get_state(writer.turn_stream_id)
        assert state_after_failure["tool_executions"][0]["status"] == "running"
    else:
        state_after_failure = await store.get_state(writer.turn_stream_id)
        assert state_after_failure["tool_executions"][0]["status"] == "completed"
    tool_result_sink.assert_awaited_once()

    await runtime.fail_active_tool_executions(
        completion_reason="execution_error",
        error="清理错误不得覆盖原结果",
    )
    await writer.commit("stream.failed", {"code": "execution_error", "message": "注入 writer 错误后的清理已完成", "after_interrupt_requested": False, "resumable": False})

    assert injected
    assert runtime._pending_tool_completions == {}
    assert tool_execution_id not in runtime._active_tool_executions
    assert tool_execution_id in runtime._completed_tool_execution_ids
    assert len(completion_calls) == 2
    assert completion_calls[0] == completion_calls[1]
    events = await store.list_events(
        session_id=session_id,
        turn_stream_id=writer.turn_stream_id,
    )
    tool_completions = [event for event in events if event["type"] == "tool.completed"]
    assert len(tool_completions) == 1
    assert tool_completions[0]["event_id"] == completion_calls[0][1]
    expected_payload = {
        **completion_calls[0][0],
        "model_call_id": "model_tool_completion",
    }
    assert tool_completions[0]["payload"] == expected_payload
    assert tool_completions[0]["payload"]["result"] == "README 原始内容"
    assert tool_completions[0]["payload"]["completion_reason"] == "tool_completed"
    final_state = await store.get_state(writer.turn_stream_id)
    assert final_state["stream_status"] == "failed"
    assert final_state["tool_executions"][0]["status"] == "completed"
    tool_result_sink.assert_awaited_once()
    completion: ToolResultCompletion = tool_result_sink.await_args.args[0]
    assert completion.model_call_id == model_call_id
    assert completion.tool_call_id == call_id
    assert completion.tool_invocation_id == (
        f"tool-invocation:{model_call_id}:{provider_call_id}"
    )
    assert completion.tool_attempt_id == tool_execution_id
    assert completion.tool_name == "read_file"
    assert completion.content == "README 原始内容"
    assert completion.tool_outcome == "success"


@pytest.mark.asyncio
async def test_zero_argument_tool_call_stays_complete_through_interrupt_and_reopen(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, resolver, session_id = message_stream_store
    turn_id = "job_zero_argument_tool_interrupt"
    writer = await store.open(
        thread_id=store._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id=turn_id,
    )
    runtime = MessageStreamRuntime(writer)

    await runtime.start_model("model_zero_arguments", "primary")
    await runtime.accept_message_chunk(
        AIMessageChunk(
            content="",
            tool_call_chunks=[
                {
                    "index": 0,
                    "id": "call_zero_arguments",
                    "name": "test_tool",
                    "args": "{}",
                }
            ],
        )
    )
    await writer.commit(
        "interrupt.requested",
        {"interrupt_request_id": "intr_zero_arguments", "reason": "user_requested"},
    )
    await runtime.finalize_interruption_facts()
    await writer.commit("stream.interrupted", {"interrupt_request_id": "intr_zero_arguments", "status": "interrupted"})

    call_id = "model_zero_arguments:tool-call:call_zero_arguments"
    state = await store.get_state(writer.turn_stream_id)
    tool_call = state["tool_calls"][0]
    assert state["stream_status"] == "interrupted"
    assert tool_call["tool_call_id"] == call_id
    assert tool_call["arguments"] == {}
    assert tool_call["arguments_complete"] is True
    assert tool_call["status"] == "cancelled"

    restarted = MessageStreamStore(path_resolver=resolver)
    restarted_writer = await restarted.open_existing(
        thread_id=restarted._path_resolver.main_thread_id(session_id), session_id=session_id,
        turn_id=turn_id,
        turn_stream_id=writer.turn_stream_id,
    )
    reopened = (await restarted_writer.snapshot())["payload"]
    reopened_call = reopened["tool_calls"][0]
    assert reopened["stream_status"] == "interrupted"
    assert reopened_call["tool_call_id"] == call_id
    assert reopened_call["arguments"] == {}
    assert reopened_call["arguments_complete"] is True
    assert reopened_call["status"] == "cancelled"


@pytest.mark.asyncio
async def test_interrupt_and_model_completion_race_has_one_terminal_winner(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, _, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_interrupt_completion_race")

    async def request_interrupt() -> dict[str, object]:
        return await writer.commit(
            "interrupt.requested",
            {
                "interrupt_request_id": "intr_race",
                "reason": "user_requested",
            },
            event_id="intr_race",
        )

    results = await asyncio.gather(
        request_interrupt(),
        writer.commit("stream.completed", {"status": "completed"}),
        return_exceptions=True,
    )
    state = await store.get_state(writer.turn_stream_id)
    if state["stream_status"] == "interrupting":
        await writer.commit("stream.interrupted", {"interrupt_request_id": "intr_race", "status": "interrupted"})
        state = await store.get_state(writer.turn_stream_id)

    assert state["stream_status"] in {"completed", "interrupted"}
    types = [
        result["type"]
        for result in results
        if isinstance(result, dict) and isinstance(result.get("type"), str)
    ]
    assert "stream.completed" in types or "interrupt.requested" in types


@pytest.mark.asyncio
async def test_restart_keeps_event_idempotence_and_open_is_serialized(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, resolver, session_id = message_stream_store
    writers = await asyncio.gather(*(
        store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_open_race")
        for _ in range(4)
    ))
    assert len({writer.turn_stream_id for writer in writers}) == 1

    first = await writers[0].commit(
        "block.started",
        {"block_id": "block_restart", "carrier_type": "text"},
        event_id="evt_restart_idempotent",
    )
    restarted_store = MessageStreamStore(path_resolver=resolver)
    restarted_writer = await restarted_store.open(thread_id=restarted_store._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id="job_open_race",
    )
    duplicate = await restarted_writer.commit(
        "block.started",
        {"block_id": "block_restart", "carrier_type": "text"},
        event_id="evt_restart_idempotent",
    )
    assert duplicate == first


@pytest.mark.asyncio
async def test_commit_failure_before_persist_does_not_publish_or_recover_delta(
    message_stream_store: MessageStreamStoreCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, resolver, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_fsync_failure")

    def fail_encode(*_: object, **__: object) -> str:
        raise OSError("模拟 event/checkpoint 编码失败")

    # 全局 JSON 注入只覆盖被测提交，不污染 pytest 的性能记录及收尾。
    with monkeypatch.context() as patch:
        patch.setattr(
            "app.services.infrastructure.message_stream_store.json.dumps",
            fail_encode,
        )
        with pytest.raises(OSError, match="编码"):
            await writer.commit(
                "block.delta",
                {"block_id": "block_1", "operation": "append", "text": "不会发布"},
            )

    state = await store.get_state(writer.turn_stream_id)
    assert state["snapshot_seq"] == 1
    assert state["blocks"] == []
    restarted_store = MessageStreamStore(path_resolver=resolver)
    restarted_writer = await restarted_store.open(thread_id=restarted_store._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id="job_fsync_failure",
    )
    restarted_state = await restarted_store.get_state(restarted_writer.turn_stream_id)
    assert restarted_state["snapshot_seq"] == 1
    assert restarted_state["blocks"] == []


@pytest.mark.asyncio
async def test_event_application_failure_does_not_consume_event_seq(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, _, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_apply_failure")

    with pytest.raises(MessageStreamError, match="block 事件缺少 block_id"):
        await writer.commit(
            "block.started",
            {"block_index": 0, "carrier_type": "text"},
        )

    event = await writer.commit(
        "block.started",
        {"block_id": "block_1", "block_index": 0, "carrier_type": "text"},
    )
    assert event["event_seq"] == 2


@pytest.mark.asyncio
async def test_fsync_failure_reloads_uncertain_append_before_next_commit(
    message_stream_store: MessageStreamStoreCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, resolver, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_fsync_uncertain")
    subscription = await store.subscribe(writer.turn_stream_id)

    stream_stat = store._stream_path(session_id, writer.turn_stream_id).stat()
    original_fsync = os.fsync
    failed = False

    def fail_once(fd: int) -> None:
        nonlocal failed
        # 打开流可能还有后台快照写入，只让目标 JSONL 的 fsync 失败。
        if not failed and os.path.samestat(os.fstat(fd), stream_stat):
            failed = True
            raise OSError("模拟 fsync 边界失败")
        original_fsync(fd)

    monkeypatch.setattr(
        "app.services.infrastructure.message_stream_store.os.fsync",
        fail_once,
    )
    with pytest.raises(OSError, match="fsync"):
        await writer.commit(
            "block.delta",
            {
                "block_id": "block_1",
                "operation": "append",
                "text": "边界事件",
            },
        )

    next_event = await writer.commit(
        "block.delta",
        {
            "block_id": "block_1",
            "operation": "append",
            "text": "后续事件",
        },
    )
    events = await store.list_events(
        session_id=session_id,
        turn_stream_id=writer.turn_stream_id,
    )
    seqs = [int(event["event_seq"]) for event in events]
    assert seqs == sorted(set(seqs))
    assert next_event["event_seq"] == seqs[-1]

    # 失败提交没有 live fanout；订阅者只能看到后续成功提交的事件。
    assert subscription.queue.get_nowait()["event_seq"] == next_event["event_seq"]
    with pytest.raises(asyncio.QueueEmpty):
        subscription.queue.get_nowait()

    restarted_store = MessageStreamStore(path_resolver=resolver)
    restarted_writer = await restarted_store.open(thread_id=restarted_store._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id="job_fsync_uncertain",
    )
    restarted_state = await restarted_store.get_state(restarted_writer.turn_stream_id)
    assert restarted_state["snapshot_seq"] == seqs[-1]
    assert restarted_state["blocks"][0]["text"] in {"边界事件后续事件", "后续事件"}


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["events", "cold_open"])
async def test_cancelled_stream_read_settles_before_following_append(
    message_stream_store: MessageStreamStoreCase, monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    store, resolver, session_id = message_stream_store
    writer = await store.open(session_id=session_id, thread_id=store._path_resolver.main_thread_id(session_id),
                              turn_id="job_cancelled_read")
    path = store._stream_path(session_id, writer.turn_stream_id)
    if operation == "cold_open":
        store = MessageStreamStore(path_resolver=resolver)
    entered, release = threading.Event(), threading.Event()
    original_open = Path.open

    def blocked_open(target: Path, mode: str = "r", *args, **kwargs):
        if target == path and mode == "rb":
            entered.set()
            assert release.wait(3), "事件读取阻塞了事件循环，无法释放读取屏障"
        return original_open(target, mode, *args, **kwargs)

    if operation == "cold_open":
        monkeypatch.setattr(Path, "open", blocked_open)
    else:
        event_for_log = store._event_for_log

        def blocked_event(event):
            entered.set()
            assert release.wait(3), "事件复制阻塞了事件循环，无法释放读取屏障"
            return event_for_log(event)

        monkeypatch.setattr(store, "_event_for_log", blocked_event)
    reader = asyncio.create_task(
        store.list_events(session_id=session_id, turn_stream_id=writer.turn_stream_id) if operation == "events"
        else store.open_existing(session_id=session_id, thread_id=writer.thread_id, turn_id=writer.turn_id)
    )

    async def append():
        reopened = await store.open_existing(session_id=session_id, thread_id=writer.thread_id, turn_id=writer.turn_id)
        return await reopened.commit("block.delta", {
            "block_id": "block_read", "operation": "append", "text": "后续内容",
        })

    following = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        reader.cancel()
        await asyncio.sleep(0)
        reader.cancel()
        following = asyncio.create_task(append())
        await asyncio.sleep(0.02)
        assert not reader.done() and not following.done()
    finally:
        release.set()
        settled = await asyncio.gather(reader, *([following] if following else []), return_exceptions=True)
    assert isinstance(settled[0], asyncio.CancelledError)
    assert isinstance(settled[1], dict) and settled[1]["event_seq"] == 2
    events = await store.list_events(session_id=session_id, turn_stream_id=writer.turn_stream_id)
    assert [event["event_seq"] for event in events] == [1, 2]
    assert events[-1]["payload"]["text"] == "后续内容"


@pytest.mark.asyncio
@pytest.mark.parametrize("fsync_fails", [False, True])
async def test_cancelled_commit_waits_for_fsync_before_next_commit(
    message_stream_store: MessageStreamStoreCase,
    monkeypatch: pytest.MonkeyPatch,
    fsync_fails: bool,
) -> None:
    store, resolver, session_id = message_stream_store
    writer = await store.open(
        thread_id=store._path_resolver.main_thread_id(session_id),
        session_id=session_id, turn_id="job_cancelled_fsync",
    )
    subscription = await store.subscribe(writer.turn_stream_id)
    entered, release, append_finished = threading.Event(), threading.Event(), threading.Event()
    original_fsync = os.fsync
    original_append = store._append_event
    stream_path = store._stream_path(session_id, writer.turn_stream_id)
    first_fsync = True

    def observed_append(
        path: Path, record: MessageStreamRecord,
    ) -> bool:
        try:
            return original_append(path, record)
        finally:
            if record.event["event_id"] == "evt_cancelled_fsync":
                append_finished.set()

    def blocked_fsync(fd: int) -> None:
        nonlocal first_fsync
        if first_fsync and os.path.samefile(fd, stream_path):
            first_fsync = False
            entered.set()
            if not release.wait(5):
                raise TimeoutError("取消测试的真实 fsync 屏障未释放")
            if fsync_fails:
                raise OSError("取消后的真实 fsync 失败")
        original_fsync(fd)

    monkeypatch.setattr(message_stream_store_module.os, "fsync", blocked_fsync)
    monkeypatch.setattr(store, "_append_event", observed_append)
    cancelled_payload = {
        "block_id": "block_cancelled", "operation": "append", "text": "取消边界",
    }
    first = asyncio.create_task(writer.commit(
        "block.delta", cancelled_payload, event_id="evt_cancelled_fsync",
    ))
    following_started = asyncio.Event()

    async def commit_following() -> dict[str, object]:
        following_started.set()
        return await writer.commit(
            "block.delta", {**cancelled_payload, "text": "后续边界"},
            event_id="evt_following_fsync",
        )

    following = None
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        # fsync 前已 flush 完整事件；取消不能把 worker 的写入事实当成未发生。
        records = [json.loads(line) for line in store._stream_path(
            session_id, writer.turn_stream_id,
        ).read_text().splitlines()]
        assert [record["event"]["event_seq"] for record in records] == [1, 2]
        assert records[-1]["event"]["event_id"] == "evt_cancelled_fsync"
        for _ in range(3):
            first.cancel()
            await asyncio.sleep(0)
        following = asyncio.create_task(commit_following())
        await following_started.wait()
        assert not first.done(), "真实 append worker 未结算前不能传播取消或释放 Turn 锁"
        assert not following.done(), "同 Turn 后继提交不能越过未结算 fsync"
    finally:
        release.set()
        assert await asyncio.to_thread(append_finished.wait, 3), "真实 append worker 未退出"
        settled = await asyncio.gather(
            *([first, following] if following is not None else [first]),
            return_exceptions=True,
        )
    expected_failure = OSError if fsync_fails else asyncio.CancelledError
    assert isinstance(settled[0], expected_failure), settled[0]
    next_event = settled[1]
    assert isinstance(next_event, dict) and next_event["event_seq"] == 3
    assert subscription.queue.get_nowait() == next_event
    with pytest.raises(asyncio.QueueEmpty):
        subscription.queue.get_nowait()
    duplicate = await writer.commit(
        "block.delta", cancelled_payload, event_id="evt_cancelled_fsync",
    )
    assert duplicate["event_seq"] == 2
    terminal = await writer.commit("stream.interrupted", {"interrupt_request_id": "intr_cancelled_fsync", "status": "interrupted"})
    assert terminal["event_seq"] == 4
    events = await store.list_events(session_id=session_id, turn_stream_id=writer.turn_stream_id)
    assert [event["event_seq"] for event in events] == [1, 2, 3, 4]
    assert [event["event_id"] for event in events].count("evt_cancelled_fsync") == 1
    state = await store.get_state(writer.turn_stream_id)
    assert state["blocks"][0]["text"] == "取消边界后续边界"
    assert state["stream_status"] == "interrupted"
    cold = MessageStreamStore(path_resolver=resolver)
    cold_writer = await cold.open_existing(
        session_id=session_id, thread_id=writer.thread_id, turn_id=writer.turn_id,
    )
    assert cold_writer.turn_stream_id == writer.turn_stream_id
    assert await cold.get_state(writer.turn_stream_id) == state
    assert await cold.list_events(session_id=session_id, turn_stream_id=writer.turn_stream_id) == events
    await store.unsubscribe(subscription)


@pytest.mark.asyncio
async def test_fanout_failure_keeps_durable_event(
    message_stream_store: MessageStreamStoreCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, resolver, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_fanout_failure")
    subscription = await store.subscribe(writer.turn_stream_id)

    def fail_offer(_: object) -> bool:
        raise RuntimeError("模拟 fanout 失败")

    monkeypatch.setattr(subscription, "offer", fail_offer)
    event = await writer.commit(
        "block.delta",
        {"block_id": "block_1", "operation": "append", "text": "已持久化"},
    )
    assert event["event_seq"] == 2
    restarted_store = MessageStreamStore(path_resolver=resolver)
    restarted_writer = await restarted_store.open(thread_id=restarted_store._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id="job_fanout_failure",
    )
    restarted_state = await restarted_store.get_state(restarted_writer.turn_stream_id)
    assert restarted_state["snapshot_seq"] == 2
    assert restarted_state["blocks"][0]["text"] == "已持久化"


@pytest.mark.asyncio
async def test_snapshot_control_frame_uses_checkpoint_high_water_without_new_event(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, _, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id="job_snapshot_high_water",
        job_id="job_snapshot_high_water",
    )
    await writer.commit(
        "block.delta",
        {
            "block_id": "block_1",
            "carrier_type": "text",
            "operation": "append",
            "text": "已提交",
        },
    )
    before = await store.list_events(
        session_id=session_id,
        turn_stream_id=writer.turn_stream_id,
    )
    snapshot = await writer.snapshot()
    after = await store.list_events(
        session_id=session_id,
        turn_stream_id=writer.turn_stream_id,
    )

    assert snapshot["type"] == "stream.snapshot"
    assert snapshot["event_seq"] == snapshot["payload"]["snapshot_seq"] == 2
    assert [event["event_seq"] for event in after] == [event["event_seq"] for event in before]
    assert snapshot["job_id"] == "job_snapshot_high_water"


@pytest.mark.asyncio
async def test_activity_lifecycle_is_replayable_and_snapshot_safe(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, resolver, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_activity_lifecycle")
    runtime = ActivityRuntime(writer, ActivityHandlerRegistry())

    await runtime.started(
        activity_id="activity_1",
        kind="resource.operation",
        summary="启动开发服务",
        resource_refs=("dev_server_1",),
        resumable=True,
    )
    await runtime.updated(
        activity_id="activity_1",
        kind="resource.operation",
        status="waiting",
        summary="等待服务就绪",
    )
    await runtime.failed(
        activity_id="activity_1",
        kind="resource.operation",
        outcome="outcome_unknown",
        summary="后端重启，服务状态未知",
    )

    events = await store.list_events(
        session_id=session_id,
        turn_stream_id=writer.turn_stream_id,
    )
    assert [event["type"] for event in events] == [
        "stream.opened",
        "activity.started",
        "activity.updated",
        "activity.failed",
    ]
    snapshot = await writer.snapshot()
    assert snapshot["payload"]["activities"][0]["status"] == "failed"
    assert snapshot["payload"]["activities"][0]["outcome"] == "outcome_unknown"

    restarted = MessageStreamStore(path_resolver=resolver)
    restarted_writer = await restarted.open_existing(
        thread_id=restarted._path_resolver.main_thread_id(session_id), session_id=session_id,
        turn_id="job_activity_lifecycle",
        turn_stream_id=writer.turn_stream_id,
    )
    restarted_snapshot = await restarted_writer.snapshot()
    assert restarted_snapshot["payload"]["activities"][0]["detail_available"] is False


async def test_activity_notice_can_confirm_original_attempt_after_retry(
    message_stream_store: MessageStreamStoreCase, sibling_thread: str,
) -> None:
    store, resolver, session_id = message_stream_store
    thread_id = resolver.main_thread_id(session_id)
    turn_id = "turn-retried"
    first = await store.open(session_id=session_id, thread_id=thread_id, turn_id=turn_id, execution_id="execution-first")
    runtime = ActivityRuntime(first, ActivityHandlerRegistry())
    await runtime.started(activity_id="work", kind="resource.operation")
    await runtime.failed(activity_id="work", kind="resource.operation", summary="第一次失败")
    await runtime.started(activity_id="settled-by-turn", kind="resource.operation")
    await first.commit("stream.failed", {"status": "failed", "message": "第一次失败"})
    await first.commit("interrupt.rejected", {"interrupt_request_id": "late-interrupt", "reason": "already_terminal"})
    notices = (await store.failed_activity_notices(session_id, thread_id, turn_id)).items
    assert len(notices) == 1
    original = notices[0].notice_id
    second = await store.open(session_id=session_id, thread_id=thread_id, turn_id=turn_id, execution_id="execution-second")
    runtime = ActivityRuntime(second, ActivityHandlerRegistry())
    await runtime.started(activity_id="work", kind="resource.operation")
    await runtime.failed(activity_id="work", kind="resource.operation", summary="第二次失败")

    restarted = MessageStreamStore(path_resolver=resolver)
    notices = (await restarted.failed_activity_notices(session_id, thread_id, turn_id)).items
    assert len(notices) == 1 and notices[0].notice_id != original
    requested = {original, notices[0].notice_id}
    assert await restarted.verify_activity_notices(session_id, thread_id, first.turn_stream_id, requested) == {original}
    assert await restarted.verify_activity_notices(session_id, sibling_thread, first.turn_stream_id, requested) == set()


async def test_activity_notice_pages_remain_bound_to_the_original_stream(
    message_stream_store: MessageStreamStoreCase, sibling_thread: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, resolver, session_id = message_stream_store
    thread_id = resolver.main_thread_id(session_id)
    stream = await store.open(session_id=session_id, thread_id=thread_id, turn_id="turn-paged")
    runtime = ActivityRuntime(stream, ActivityHandlerRegistry())
    # 同一 Turn 包含数 MB 无关正文，提醒冷读不能按原流大小增长。
    await stream.commit("block.started", {"block_id": "answer", "block_index": 0, "carrier_type": "text"})
    for _ in range(32):
        await stream.commit("block.delta", {
            "block_id": "answer", "block_index": 0, "carrier_type": "text",
            "operation": "append", "text": "历史正文" * 8192,
        })
    await stream.commit("block.completed", {
        "block_id": "answer", "block_index": 0, "carrier_type": "text",
        "status": "completed", "completion_reason": "upstream_completed",
    })
    for index in range(66):
        await runtime.started(activity_id=f"work-{index}", kind="resource.operation")
        await runtime.failed(activity_id=f"work-{index}", kind="resource.operation", summary=f"失败 {index}")
    await stream.commit("stream.completed", {"status": "completed"})
    assert store._stream_path(session_id, stream.turn_stream_id).stat().st_size > 3 * 1024 * 1024

    # 模拟旧版本有原消息流、没有派生 SQLite 索引。恢复走真实 owner。
    store._stream_index(session_id)._required.unlink()
    store._stream_index(session_id).path.unlink()
    restarted = MessageStreamStore(path_resolver=resolver)
    assert await restarted.reconcile_unfinished_streams() == 0

    def forbid_history(*_args, **_kwargs):
        raise AssertionError("冷读活动摘要和确认不能打开原消息流历史")

    monkeypatch.setattr(restarted, "_read_index", forbid_history)
    monkeypatch.setattr(restarted, "_read_state_from_disk", forbid_history)
    first = await restarted.failed_activity_notices(session_id, thread_id, "turn-paged")
    assert [notice.message for notice in first.items] == [f"失败 {index}" for index in range(65, 1, -1)]
    assert first.next_after == first.items[-1].notice_id
    older = await restarted.adjacent_activity_notices(session_id, thread_id, first.next_after, newer=False)
    assert older.previous_before == older.items[0].notice_id
    newer = await restarted.adjacent_activity_notices(session_id, thread_id, older.previous_before, newer=True)
    assert newer == first
    assert [notice.message for notice in older.items] == ["失败 1", "失败 0"]
    assert older.next_after is None
    wanted = {first.items[3].notice_id, older.items[1].notice_id, f"activity:{stream.turn_stream_id}:missing"}
    assert await restarted.verify_activity_notices(session_id, thread_id, stream.turn_stream_id, wanted) == wanted - {
        f"activity:{stream.turn_stream_id}:missing",
    }
    with pytest.raises(MessageStreamNotFoundError):
        await restarted.adjacent_activity_notices(session_id, sibling_thread, first.next_after, newer=False)


async def test_message_stream_index_recovers_append_before_index_publication(
    message_stream_store: MessageStreamStoreCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, resolver, session_id = message_stream_store
    thread_id = resolver.main_thread_id(session_id)
    stream = await store.open(session_id=session_id, thread_id=thread_id, turn_id="turn-index-failure")
    runtime = ActivityRuntime(stream, ActivityHandlerRegistry())
    await runtime.started(activity_id="work", kind="resource.operation")

    def unavailable(*_args):
        raise RuntimeError("模拟索引未提交")

    with monkeypatch.context() as failure:
        failure.setattr(type(store._stream_index(session_id)), "update", unavailable)
        with pytest.raises(RuntimeError, match="索引未提交"):
            await runtime.failed(activity_id="work", kind="resource.operation", summary="原流已提交")
    await stream.commit("stream.completed", {"status": "completed"})
    cold = MessageStreamStore(path_resolver=resolver)
    assert [item.message for item in (await cold.failed_activity_notices(session_id, thread_id, "turn-index-failure")).items] == [
        "原流已提交",
    ]


async def test_message_stream_index_fails_explicitly_until_startup_recovers(
    message_stream_store: MessageStreamStoreCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, resolver, session_id = message_stream_store
    thread_id = resolver.main_thread_id(session_id)
    stream = await store.open(session_id=session_id, thread_id=thread_id, turn_id="turn-index-unavailable")
    runtime = ActivityRuntime(stream, ActivityHandlerRegistry())
    await runtime.started(activity_id="work", kind="resource.operation")
    await runtime.failed(activity_id="work", kind="resource.operation", summary="主执行前的独立失败")

    def unavailable(*_args, **_kwargs):
        raise OSError("模拟索引持续无法提交")

    with monkeypatch.context() as failure:
        index = type(store._stream_index(session_id))
        failure.setattr(index, "update", unavailable)
        failure.setattr(index, "recover", unavailable)
        with pytest.raises(OSError, match="持续无法提交"):
            await stream.commit("stream.failed", {"status": "failed", "message": "执行失败"})
        with pytest.raises(MessageStreamError, match="活动索引不可用"):
            await store.failed_activity_notices(session_id, thread_id, stream.turn_id)

    assert await store.reconcile_unfinished_streams() == 0
    page = await store.failed_activity_notices(session_id, thread_id, stream.turn_id)
    assert [notice.message for notice in page.items] == ["主执行前的独立失败"]


@pytest.mark.asyncio
async def test_repeated_compaction_keeps_ordered_lifecycles_across_snapshot_and_restart(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    store, resolver, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_repeated_compaction")
    runtime = ActivityRuntime(writer, ActivityHandlerRegistry())

    await writer.commit(
        "model.started",
        {"model_call_id": "model_1", "attempt": 1, "model": "primary"},
        model_call_id="model_1",
    )
    await writer.commit(
        "block.started",
        {"block_id": "block_1", "block_index": 0, "carrier_type": "text"},
        model_call_id="model_1",
        block_id="block_1",
    )
    await writer.commit(
        "block.delta",
        {
            "block_id": "block_1",
            "carrier_type": "text",
            "operation": "append",
            "text": "第一段",
        },
        model_call_id="model_1",
        block_id="block_1",
    )
    await writer.commit(
        "block.completed",
        {
            "block_id": "block_1",
            "block_index": 0,
            "carrier_type": "text",
            "status": "completed",
        },
        model_call_id="model_1",
        block_id="block_1",
    )
    await writer.commit(
        "model.completed",
        {"model_call_id": "model_1", "attempt": 1, "outcome": "accepted"},
        model_call_id="model_1",
    )
    await runtime.started(
        activity_id="compaction_1",
        kind="context.compaction",
        summary="第一次压缩",
    )
    await runtime.completed(
        activity_id="compaction_1",
        kind="context.compaction",
        summary="第一次压缩完成",
    )
    await writer.commit(
        "model.started",
        {"model_call_id": "model_2", "attempt": 2, "model": "primary"},
        model_call_id="model_2",
    )
    await writer.commit(
        "block.started",
        {"block_id": "block_2", "block_index": 0, "carrier_type": "reasoning"},
        model_call_id="model_2",
        block_id="block_2",
    )
    await writer.commit(
        "block.delta",
        {
            "block_id": "block_2",
            "carrier_type": "reasoning",
            "operation": "append",
            "text": "第二段思考",
        },
        model_call_id="model_2",
        block_id="block_2",
    )
    await runtime.started(
        activity_id="compaction_2",
        kind="context.compaction",
        summary="第二次压缩",
    )

    running_snapshot = await writer.snapshot()
    assert running_snapshot["event_seq"] == running_snapshot["payload"]["snapshot_seq"] == 12
    running_activities = running_snapshot["payload"]["activities"]
    assert [activity["activity_id"] for activity in running_activities] == [
        "compaction_1",
        "compaction_2",
    ]
    assert running_activities[0]["status"] == "completed"
    assert running_activities[1]["status"] == "running"
    assert running_activities[0]["started_seq"] < running_activities[1]["started_seq"]
    assert running_activities[0]["completed_seq"] < running_activities[1]["started_seq"]
    assert running_snapshot["payload"]["model_calls"][0]["completed_seq"] == 6
    assert running_snapshot["payload"]["model_calls"][1]["started_seq"] == 9
    assert running_snapshot["payload"]["blocks"][0]["last_event_seq"] < running_snapshot["payload"]["blocks"][1]["started_seq"]

    await runtime.updated(
        activity_id="compaction_2",
        kind="context.compaction",
        summary="第二次压缩完成",
    )
    await runtime.completed(
        activity_id="compaction_2",
        kind="context.compaction",
        summary="第二次压缩完成",
    )
    await writer.commit(
        "block.completed",
        {
            "block_id": "block_2",
            "block_index": 0,
            "carrier_type": "reasoning",
            "status": "completed",
        },
        model_call_id="model_2",
        block_id="block_2",
    )
    await writer.commit(
        "model.completed",
        {"model_call_id": "model_2", "attempt": 2, "outcome": "accepted"},
        model_call_id="model_2",
    )

    final_snapshot = await writer.snapshot()
    assert final_snapshot["event_seq"] == final_snapshot["payload"]["snapshot_seq"] == 16
    assert [activity["activity_id"] for activity in final_snapshot["payload"]["activities"]] == [
        "compaction_1",
        "compaction_2",
    ]
    assert all(
        activity["completed_seq"] is not None
        for activity in final_snapshot["payload"]["activities"]
    )

    restarted = MessageStreamStore(path_resolver=resolver)
    restarted_writer = await restarted.open_existing(
        thread_id=restarted._path_resolver.main_thread_id(session_id), session_id=session_id,
        turn_id="job_repeated_compaction",
        turn_stream_id=writer.turn_stream_id,
    )
    replayed_snapshot = await restarted_writer.snapshot()
    assert replayed_snapshot["payload"] == final_snapshot["payload"]
    assert replayed_snapshot["event_seq"] == 16
    replayed_activities = replayed_snapshot["payload"]["activities"]
    assert [activity["activity_id"] for activity in replayed_activities] == [
        "compaction_1",
        "compaction_2",
    ]
    assert replayed_activities[0]["started_seq"] < replayed_activities[1]["started_seq"]
    assert replayed_activities[0]["updated_at"]
    assert replayed_activities[1]["completed_at"]


@pytest.mark.asyncio
async def test_completed_stream_closes_running_blocks_with_public_events(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    """终态原子收口必须以规范 block.completed 事件表达，而不是内部标记。"""
    store, resolver, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_autoclose_public")
    subscription = await store.subscribe(writer.turn_stream_id)
    await writer.commit(
        "model.started",
        {"model_call_id": "model_1", "attempt": 1, "model": "probe"},
        model_call_id="model_1",
    )
    await writer.commit(
        "block.started",
        {"block_id": "block_1", "block_index": 0, "carrier_type": "text"},
        model_call_id="model_1",
        block_id="block_1",
    )
    await writer.commit(
        "model.completed",
        {"model_call_id": "model_1", "attempt": 1, "outcome": "accepted"},
        model_call_id="model_1",
    )
    # provider delta hook 晚于 model.completed 到达，形成新的 running block。
    await writer.commit(
        "block.started",
        {"block_id": "block_late", "block_index": 1, "carrier_type": "text"},
        model_call_id="model_1",
        block_id="block_late",
    )

    completed = await writer.commit("stream.completed", {"status": "completed"})
    # 内部事件不得再携带任何绕过公共协议的收口标记。
    assert "auto_closed_blocks" not in completed["payload"]
    assert completed["payload"] == {"status": "completed"}

    closed: list[dict[str, object]] = []
    while not subscription.queue.empty():
        event = await subscription.get()
        if event["type"] == "block.completed":
            closed.append(event)
    assert [event["block_id"] for event in closed] == ["block_1", "block_late"]
    for event in closed:
        assert event["block_id"] == event["payload"]["block_id"]
        assert event["payload"]["status"] == "completed"
        assert event["payload"]["completion_reason"] == "stream_completed"
        assert event["payload"]["partial"] is False

    state = await store.get_state(writer.turn_stream_id)
    assert state["stream_status"] == "completed"
    for block in state["blocks"]:
        assert block["status"] == "completed"
        assert block["completion_reason"] == "stream_completed"
        assert block["partial"] is False
        assert block["completed_seq"] is not None
    assert state["blocks"][0]["completed_seq"] < state["blocks"][1]["completed_seq"]
    assert state["blocks"][0]["completed_seq"] < state["snapshot_seq"]

    # 快照路径必须与事件路径表达同一份终态事实。
    snapshot = await writer.snapshot()
    assert snapshot["payload"]["stream_status"] == "completed"
    assert [
        (block["block_id"], block["status"], block["completion_reason"])
        for block in snapshot["payload"]["blocks"]
    ] == [
        ("block_1", "completed", "stream_completed"),
        ("block_late", "completed", "stream_completed"),
    ]

    # 进程重启后从事件日志重放，公共序列与内存态一致。
    restarted = MessageStreamStore(path_resolver=resolver)
    restarted_writer = await restarted.open_existing(
        thread_id=restarted._path_resolver.main_thread_id(session_id), session_id=session_id,
        turn_id="job_autoclose_public",
        turn_stream_id=writer.turn_stream_id,
    )
    events = await restarted.list_events(
        session_id=session_id,
        turn_stream_id=restarted_writer.turn_stream_id,
    )
    assert [event["type"] for event in events] == [
        "stream.opened",
        "model.started",
        "block.started",
        "model.completed",
        "block.started",
        "block.completed",
        "block.completed",
        "stream.completed",
    ]
    replayed_state = await restarted.get_state(restarted_writer.turn_stream_id)
    assert [
        (block["block_id"], block["status"], block["completion_reason"])
        for block in replayed_state["blocks"]
    ] == [
        ("block_1", "completed", "stream_completed"),
        ("block_late", "completed", "stream_completed"),
    ]
    await store.unsubscribe(subscription)


@pytest.mark.asyncio
async def test_completed_stream_rejects_deprecated_auto_closed_blocks(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    """手工提交已下线的 auto_closed_blocks 必须响亮失败，且不得改写内部状态。"""
    store, _, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_autoclose_rejected")
    await writer.commit(
        "block.started",
        {"block_id": "block_still_running", "block_index": 0, "carrier_type": "text"},
        block_id="block_still_running",
    )

    with pytest.raises(MessageStreamError, match="auto_closed_blocks"):
        await writer.commit(
            "stream.completed",
            {"status": "completed", "auto_closed_blocks": ["block_still_running"]},
        )

    # 响亮拒绝必须发生在终态收口之前：既不能留下终态事件，也不能闭合 block。
    state = await store.get_state(writer.turn_stream_id)
    assert state["stream_status"] == "open"
    assert [
        (block["block_id"], block["status"]) for block in state["blocks"]
    ] == [("block_still_running", "running")]
    events = await store.list_events(
        session_id=session_id,
        turn_stream_id=writer.turn_stream_id,
    )
    assert [event["type"] for event in events] == [
        "stream.opened",
        "block.started",
    ]


@pytest.mark.asyncio
async def test_stream_records_delivers_terminal_event_beyond_list_events_page_limit(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    """事件数超过 list_events 默认分页上限时，SSE 续播仍必须送达终态事件。

    回归：``stream_records`` 曾直接复用 ``list_events`` 的默认 ``limit=1000``，
    在超过 1000 条事件的 Turn 上静默丢弃尾部（含 ``stream.completed``），前端
    收到前 1000 条后永久转圈。
    """
    store, _, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_sse_long_tail")
    for index in range(1100):
        await writer.commit(
            "block.delta",
            {"block_id": "block_1", "operation": "append", "text": f"x{index}"},
            block_id="block_1",
        )
    await writer.commit(
        "block.completed",
        {
            "block_id": "block_1",
            "block_index": 0,
            "carrier_type": "text",
            "status": "completed",
            "completion_reason": "upstream_completed",
        },
        block_id="block_1",
    )
    await writer.commit("stream.completed", {"status": "completed"})
    state = await store.get_state(writer.turn_stream_id)

    stream = store.stream_records(
        session_id=session_id,
        turn_stream_id=writer.turn_stream_id,
        after_seq=0,
    )
    events = []
    try:
        while True:
            events.append(await asyncio.wait_for(anext(stream), timeout=5.0))
    except StopAsyncIteration:
        pass
    finally:
        await stream.aclose()

    assert events[-1]["event_seq"] == state["snapshot_seq"]
    assert events[-1]["type"] == "stream.completed"


@pytest.mark.asyncio
async def test_evicted_terminal_streams_release_serial_locks(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    """大量终态 Turn 后，逐流串行锁必须随缓存淘汰一起收敛。"""
    store, _, session_id = message_stream_store
    for index in range(64):
        writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id),
            session_id=session_id,
            turn_id=f"job_lock_eviction_{index:04d}",
        )
        await writer.commit(
            "block.delta",
            {"block_id": "block_1", "operation": "append", "text": "t"},
            block_id="block_1",
        )
        await writer.commit("stream.completed", {"status": "completed"})

    cache_limit = message_stream_store_module.MESSAGE_STREAM_TERMINAL_CACHE_MAX_ENTRIES
    assert len(store._locks) <= cache_limit
    # 会话级索引锁同样必须收敛：分片锁池长度恒为分片数，不随会话数量增长。
    assert len(store._index_locks) == KEY_LOCK_SHARDS


@pytest.mark.asyncio
async def test_terminal_stream_converges_running_model_calls(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    """终态收敛必须同时闭合 running model_call，否则快照/事件两条路径不一致。

    回归：``stream.interrupted`` / ``stream.failed`` 收敛了 blocks、tool_calls、
    tool_executions 与 activities，却漏掉 model_calls；重启恢复
    （``reconcile_unfinished_streams`` 提交 stream.failed）或中断收口后，
    snapshot 仍把 model_call 报为 running。前端事件路径会
    ``finishRunningModelCalls``，快照路径直接采用 ``snapshot.model_calls``，
    于是同一条终态流按事件重放与按快照 hydrate 会得到不同的 model_call 状态。
    """
    store, _, session_id = message_stream_store

    interrupted = await store.open(thread_id=store._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id="job_terminal_model_call_interrupted",
    )
    await interrupted.commit(
        "model.started",
        {"model_call_id": "mc_interrupted", "attempt": 1},
        model_call_id="mc_interrupted",
    )
    await interrupted.commit(
        "stream.interrupted",
        {"interrupt_request_id": "intr_mc", "status": "interrupted"},
    )
    interrupted_state = await store.get_state(interrupted.turn_stream_id)
    assert interrupted_state["stream_status"] == "interrupted"
    assert interrupted_state["model_calls"][0]["status"] == "failed"
    assert interrupted_state["model_calls"][0]["outcome"] == "user_interrupt"
    assert interrupted_state["model_calls"][0]["retryable"] is False
    assert (
        interrupted_state["model_calls"][0]["completion_reason"]
        == "user_interrupt"
    )

    failed = await store.open(thread_id=store._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id="job_terminal_model_call_failed",
    )
    await failed.commit(
        "model.started",
        {"model_call_id": "mc_failed", "attempt": 1},
        model_call_id="mc_failed",
    )
    await failed.commit(
        "stream.failed",
        {"code": "execution_lost", "message": "boom", "resumable": False},
    )
    failed_state = await store.get_state(failed.turn_stream_id)
    assert failed_state["stream_status"] == "failed"
    assert failed_state["model_calls"][0]["status"] == "failed"
    assert failed_state["model_calls"][0]["outcome"] == "execution_lost"
    assert failed_state["model_calls"][0]["retryable"] is False

    # 重启恢复路径（reconcile 提交 stream.failed）同样不得遗留 running model_call。
    crashed = await store.open(thread_id=store._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id="job_terminal_model_call_restart", job_id="job_terminal_model_call_restart_owner",
    )
    await crashed.commit(
        "model.started",
        {"model_call_id": "mc_restart", "attempt": 1},
        model_call_id="mc_restart",
    )
    restarted_store = MessageStreamStore(path_resolver=store._path_resolver)
    assert await restarted_store.reconcile_unfinished_streams(terminal_status_writer=admit_message_stream_writer(crashed, store._path_resolver)) >= 1
    restarted_state = await restarted_store.get_state(crashed.turn_stream_id)
    assert restarted_state["stream_status"] == "failed"
    assert restarted_state["model_calls"][0]["status"] == "failed"
    assert restarted_state["model_calls"][0]["completed_seq"] == (
        restarted_state["snapshot_seq"]
    )


async def _collect_stream(store: MessageStreamStore, session_id: str, turn_stream_id: str, after_seq: int) -> list[dict[str, Any]]:
    stream = store.stream_records(
        session_id=session_id,
        turn_stream_id=turn_stream_id,
        after_seq=after_seq,
    )
    events: list[dict[str, Any]] = []
    try:
        while True:
            events.append(await asyncio.wait_for(anext(stream), timeout=3.0))
    except StopAsyncIteration:
        pass
    finally:
        await stream.aclose()
    return events


@pytest.mark.asyncio
async def test_stream_records_closes_when_cursor_is_at_terminal_event(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    """游标已落在终态事件上时，SSE 续播必须收敛并关闭，不能永久挂起等待。

    回归：``stream_records`` 只在重放窗口里出现终态事件时才 ``return``；若客户端
    用 ``Last-Event-ID`` 指向它已经收到过的终态帧（或终态之后又追加了
    ``interrupt.rejected`` 这类非终态事件），重放窗口里就不再有终态事件，
    生成器于是永久阻塞在订阅队列上、一直占着订阅。前端 SSE 连接既不结束也收不到
    任何帧，表现为连接一直挂着。
    """
    store, _, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id="job_sse_terminal_cursor",
    )
    await writer.commit(
        "block.started",
        {"block_id": "block_1", "block_index": 0, "carrier_type": "text"},
        block_id="block_1",
    )
    await writer.commit(
        "block.completed",
        {
            "block_id": "block_1",
            "block_index": 0,
            "carrier_type": "text",
            "status": "completed",
            "completion_reason": "upstream_completed",
        },
        block_id="block_1",
    )
    await writer.commit("stream.completed", {"status": "completed"})
    terminal_seq = int((await store.get_state(writer.turn_stream_id))["snapshot_seq"])

    # 场景 A：Last-Event-ID 恰好指向已收到的终态帧。
    events = await _collect_stream(
        store,
        session_id,
        writer.turn_stream_id,
        after_seq=terminal_seq,
    )
    assert events[-1]["type"] == "stream.snapshot"
    assert events[-1]["payload"]["stream_status"] == "completed"
    assert not store._subscriptions.get(writer.turn_stream_id)

    # 场景 B：终态之后又追加了终态闸门允许的非终态事件（interrupt.rejected）。
    await writer.commit(
        "interrupt.requested",
        {"interrupt_request_id": "late", "reason": "user_requested"},
    )
    tail_seq = int((await store.get_state(writer.turn_stream_id))["snapshot_seq"])
    tail_events = await _collect_stream(
        store,
        session_id,
        writer.turn_stream_id,
        after_seq=tail_seq - 1,
    )
    assert [event["type"] for event in tail_events] == [
        "interrupt.rejected",
        "stream.snapshot",
    ]
    assert tail_events[-1]["payload"]["stream_status"] == "completed"
    assert not store._subscriptions.get(writer.turn_stream_id)


@pytest.mark.asyncio
async def test_stream_records_rejects_cursor_beyond_high_water_without_hanging(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    """游标越过最高水位时必须 fail-closed，不能静默挂起 SSE 续播。

    回归：``list_events`` 只在「游标早于保留窗口」时报 CursorGone，对「游标越过
    最高水位」静默返回空页。于是 ``stream_records`` 既无重放事件、流又处于非终态，
    生成器永久阻塞在订阅队列上：SSE 连接、订阅与心跳都不释放，客户端既不收帧也
    收不到结束。这里断言越界立刻抛 ``MessageStreamCursorAheadError``（而非超时），
    并保留「游标恰好等于最高水位」是合法追平态这一既有契约。
    """
    store, _, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_sse_future_cursor")
    await writer.commit(
        "block.started",
        {"block_id": "block_1", "block_index": 0, "carrier_type": "text"},
        block_id="block_1",
    )
    high_water_seq = int((await store.get_state(writer.turn_stream_id))["snapshot_seq"])

    with pytest.raises(MessageStreamCursorAheadError) as captured:
        await store.list_events(
            session_id=session_id,
            turn_stream_id=writer.turn_stream_id,
            after_seq=high_water_seq + 1,
        )
    assert captured.value.turn_stream_id == writer.turn_stream_id
    assert captured.value.after_seq == high_water_seq + 1
    assert captured.value.high_water_seq == high_water_seq
    # 游标恰好等于最高水位是「已追平」，仍是合法的空页，不得误判为越界。
    assert (
        await store.list_events(
            session_id=session_id,
            turn_stream_id=writer.turn_stream_id,
            after_seq=high_water_seq,
        )
        == []
    )

    # 续播入口同样必须立刻报错而不是阻塞在订阅队列上（``_collect_stream`` 带 3s
    # 超时，一旦回归成挂起就会以 asyncio.TimeoutError 失败）。
    with pytest.raises(MessageStreamCursorAheadError):
        await _collect_stream(
            store,
            session_id,
            writer.turn_stream_id,
            after_seq=high_water_seq + 1,
        )
    assert not store._subscriptions.get(writer.turn_stream_id)


@pytest.mark.asyncio
async def test_require_cursor_reachable_rejects_cursor_beyond_high_water(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    """SSE 建流前的游标校验必须与 ``list_events`` 共用同一越界判定。"""
    store, _, session_id = message_stream_store
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_sse_cursor_gate")
    await writer.commit(
        "block.started",
        {"block_id": "block_1", "block_index": 0, "carrier_type": "text"},
        block_id="block_1",
    )
    high_water_seq = int((await store.get_state(writer.turn_stream_id))["snapshot_seq"])

    await store.require_cursor_reachable(
        turn_stream_id=writer.turn_stream_id,
        after_seq=high_water_seq,
    )
    with pytest.raises(MessageStreamCursorAheadError) as captured:
        await store.require_cursor_reachable(
            turn_stream_id=writer.turn_stream_id,
            after_seq=high_water_seq + 5,
        )
    assert captured.value.high_water_seq == high_water_seq


@pytest.mark.asyncio
async def test_explicit_event_id_idempotence_survives_retention_compaction(
    message_stream_store: MessageStreamStoreCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """保留窗口裁剪掉旧记录后，显式 event_id 重放仍必须幂等。

    回归：``_compact_stream_log`` 只按保留尾部重建 event_id 表，已被裁剪的 id
    从此与「从未出现」无法区分，重放会静默追加第二条事件并重复应用副作用。
    """
    store, _, session_id = message_stream_store
    monkeypatch.setattr(message_stream_store_module, "MESSAGE_STREAM_MAX_BYTES", 1_200)
    monkeypatch.setattr(message_stream_store_module, "MESSAGE_STREAM_RETAINED_BYTES", 500)
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_idempotent_compaction")
    first = await writer.commit(
        "block.delta",
        {"block_id": "block_1", "operation": "append", "text": "DUP"},
        block_id="block_1",
        event_id="evt_stable_explicit",
    )
    # 把日志挤过保留上限，使 evt_stable_explicit 的物理记录被裁剪掉。
    for _ in range(30):
        await writer.commit(
            "block.delta",
            {"block_id": "block_1", "operation": "append", "text": "." * 30},
            block_id="block_1",
        )
    retained_ids = [
        record.event["event_id"]
        for record in store._read_records(
            store._stream_path(session_id, writer.turn_stream_id),
            expected_session_id=session_id,
            expected_turn_stream_id=writer.turn_stream_id,
        )
    ]
    assert "evt_stable_explicit" not in retained_ids
    retained = await store.list_events(
        session_id=session_id, turn_stream_id=writer.turn_stream_id,
        after_seq=(await store.get_state(writer.turn_stream_id))["snapshot_seq"] - len(retained_ids),
    )
    assert [event["event_id"] for event in retained] == retained_ids
    text_before = (await store.get_state(writer.turn_stream_id))["blocks"][0]["text"]

    replay = await writer.commit(
        "block.delta",
        {"block_id": "block_1", "operation": "append", "text": "DUP"},
        block_id="block_1",
        event_id="evt_stable_explicit",
    )

    assert replay == first
    text_after = (await store.get_state(writer.turn_stream_id))["blocks"][0]["text"]
    assert text_after.count("DUP") == text_before.count("DUP")


@pytest.mark.asyncio
@pytest.mark.parametrize("restart_before_compaction", [False, True])
async def test_explicit_event_id_idempotence_survives_restart_after_compaction(
    message_stream_store: MessageStreamStoreCase,
    monkeypatch: pytest.MonkeyPatch,
    restart_before_compaction: bool,
) -> None:
    """重启后从被裁剪日志重建时，显式 event_id 重放同样必须幂等。"""
    store, resolver, session_id = message_stream_store
    monkeypatch.setattr(message_stream_store_module, "MESSAGE_STREAM_MAX_BYTES", 1_200)
    monkeypatch.setattr(message_stream_store_module, "MESSAGE_STREAM_RETAINED_BYTES", 500)
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_idempotent_restart")
    first = await writer.commit(
        "block.delta",
        {"block_id": "block_1", "operation": "append", "text": "DUP"},
        block_id="block_1",
        event_id="evt_stable_restart",
    )
    if restart_before_compaction:
        await asyncio.gather(*store._snapshot_tasks.values())
        store = MessageStreamStore(path_resolver=resolver)
        writer = await store.open_existing(
            session_id=session_id, thread_id=resolver.main_thread_id(session_id),
            turn_id="job_idempotent_restart",
        )
    for _ in range(30):
        await writer.commit(
            "block.delta",
            {"block_id": "block_1", "operation": "append", "text": "." * 30},
            block_id="block_1",
        )

    restarted = MessageStreamStore(path_resolver=resolver)
    restarted_writer = await restarted.open(thread_id=restarted._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id="job_idempotent_restart",
    )
    duplicate = await restarted_writer.commit(
        "block.delta",
        {"block_id": "block_1", "operation": "append", "text": "DUP"},
        block_id="block_1",
        event_id="evt_stable_restart",
    )

    assert duplicate == first
    assert (await restarted.get_state(writer.turn_stream_id))["blocks"][0]["text"].count(
        "DUP"
    ) == 1


@pytest.mark.asyncio
async def test_fresh_explicit_event_id_is_accepted_after_compaction(
    message_stream_store: MessageStreamStoreCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """修复幂等遗忘不能反过来拒绝裁剪后到达的全新显式 event_id。"""
    store, _, session_id = message_stream_store
    monkeypatch.setattr(message_stream_store_module, "MESSAGE_STREAM_MAX_BYTES", 1_200)
    monkeypatch.setattr(message_stream_store_module, "MESSAGE_STREAM_RETAINED_BYTES", 500)
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id), session_id=session_id, turn_id="job_fresh_after_compaction")
    for _ in range(30):
        await writer.commit(
            "block.delta",
            {"block_id": "block_1", "operation": "append", "text": "." * 30},
            block_id="block_1",
        )

    fresh = await writer.commit(
        "interrupt.requested",
        {"interrupt_request_id": "intr_fresh", "reason": "user_requested"},
        event_id="intr_fresh",
    )

    assert fresh["type"] == "interrupt.requested"
    assert fresh["event_id"] == "intr_fresh"


@pytest.mark.asyncio
async def test_index_locks_are_bounded_and_stable_per_session(
    message_stream_store: MessageStreamStoreCase,
) -> None:
    """会话级索引锁按 session_id 哈希分片：数量有界，且同 session 恒同一把锁。

    回归：``_index_locks`` 曾用 ``setdefault(session_id, asyncio.Lock())`` 且无任何
    回收路径，每出现一个 session_id 就永久多留一把 Lock，进程内存随历史会话
    总数无界增长。改为固定分片锁池后，锁对象数量恒为分片数；正确性红线是同一
    session_id 必须始终映射到同一把锁，否则同会话并发会各自进入临界区。
    """
    store, _, _ = message_stream_store
    shards = KEY_LOCK_SHARDS

    # 红线：同一 session_id 多次取锁必须是同一对象（互斥不被破坏）。
    pinned = store._index_locks.lock_for("ses_index_lock_same")
    assert store._index_locks.lock_for("ses_index_lock_same") is pinned
    other = MessageStreamStore(path_resolver=store._path_resolver)
    async with pinned, other._index_locks.lock_for("ses_index_lock_same"):
        waiting = asyncio.create_task(store._index_locks.lock_for("ses_index_lock_same").acquire())
        await asyncio.sleep(0)
        assert not waiting.done()
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
    assert not pinned.locked()

    # 有界：大量不同 session_id 去重后的锁对象数不得超过分片数。
    distinct_locks = {store._index_locks.lock_for(f"ses_index_bound_{index}") for index in range(1000)}
    assert len(distinct_locks) <= shards
    assert len(store._index_locks) == shards


@pytest.mark.asyncio
async def test_settled_process_expires_after_read_release_then_retries_cleanup_and_resumes(
    message_stream_store: MessageStreamStoreCase, sibling_thread: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, resolver, session_id = message_stream_store
    thread_id = resolver.main_thread_id(session_id)
    turn_id = "retirement-resume"
    selector = {"session_id": session_id, "thread_id": thread_id, "turn_id": turn_id}
    writer = await store.open(**selector, job_id="job-retirement", execution_id=f"execution:{turn_id}")
    owner = admit_message_stream_writer(writer, resolver)
    admission = owner.execution_admission_for_job(session_id, thread_id=thread_id, job_id=writer.job_id)
    runtime = ActivityRuntime(writer, ActivityHandlerRegistry())
    await runtime.started(activity_id="independent-failure", kind="resource.operation")
    await runtime.failed(activity_id="independent-failure", kind="resource.operation", summary="稍后仍可确认")
    await runtime.started(activity_id="subsequent-failure", kind="resource.operation")
    await runtime.failed(activity_id="subsequent-failure", kind="resource.operation", summary="另一次独立失败")
    owner.mark_execution_lost(session_id, thread_id=thread_id, turn_id=turn_id, execution_id=admission.execution_id,
                              failure={"code": "execution_lost", "message": "验收前序执行"})
    admit_session = lambda _: nullcontext()
    before = await store.retire_settled_streams(owner, admit_session)
    assert before.candidates == 0
    terminal = await writer.close_from_execution(owner, admission)
    await asyncio.gather(*store._snapshot_tasks.values())
    index = store._stream_index(session_id)
    record = index.stream(writer.turn_stream_id)
    assert record.terminal_commit_id == terminal["payload"]["terminal_commit_id"]
    assert record.retire_after <= int(datetime.now(UTC).timestamp() * 1_000_000)
    legacy_deadline = int((datetime.now(UTC) + timedelta(days=7)).timestamp() * 1_000_000)
    with index._connection(write=True) as connection:
        connection.execute("UPDATE activity_streams SET retire_after=? WHERE stream_id=?",
                           (legacy_deadline, writer.turn_stream_id))
    paths = store._process_paths(session_id, writer.turn_stream_id)
    expected_bytes = sum(path.stat().st_size for path in paths if path.exists())
    with ExitStack() as scope:
        await store.open_existing(**selector, read_scope=scope)
        held = await store.retire_settled_streams(owner, admit_session)
        assert (held.candidates, held.expired) == (1, 0)
        assert paths[0].is_file()
    unlink = Path.unlink

    def fail_snapshot(path: Path, *args, **kwargs):
        if path == paths[1]:
            raise PermissionError("测试占用原快照")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "unlink", fail_snapshot)
        with pytest.raises(ExceptionGroup, match="消息流回收存在失败"):
            await store.retire_settled_streams(owner, admit_session)
    assert not paths[0].exists() and paths[1].exists()
    assert index.stream(writer.turn_stream_id).retirement_state == 1
    with pytest.raises(MessageStreamExpiredError):
        await store.open_existing(**selector)
    with pytest.raises(MessageStreamNotFoundError):
        await store.open_existing(**{**selector, "thread_id": sibling_thread}, turn_stream_id=writer.turn_stream_id)
    with pytest.raises(MessageStreamNotFoundError):
        await store.open_existing(**selector, turn_stream_id=writer.turn_stream_id, execution_id="another-execution")

    cold = MessageStreamStore(path_resolver=resolver)
    with monkeypatch.context() as probe:
        probe.setattr(cold, "_read_state_from_disk", lambda *_: pytest.fail("重启不得重放已过期原件"))
        assert await cold.reconcile_unfinished_streams(terminal_status_writer=owner) == 0
    retained_bytes = paths[1].stat().st_size
    gate = SessionLifecycleGate(resolver.sessions_root)
    cleanup_entered, cleanup_released = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    remove = cold._remove_process_files

    def pause_cleanup(session_id, stream_id):
        loop.call_soon_threadsafe(cleanup_entered.set)
        assert cleanup_released.wait(5), "清理屏障未释放"
        return remove(session_id, stream_id)

    monkeypatch.setattr(cold, "_remove_process_files", pause_cleanup)
    sweep = asyncio.create_task(cold.retire_settled_streams(owner, gate.shared))
    try:
        await asyncio.wait_for(cleanup_entered.wait(), 3)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05), gate.exclusive(session_id):
                pytest.fail("Session 删除准入不得越过仍在清理的流")
        async with asyncio.timeout(3):
            successor = owner.resume_turn(session_id, thread_id=thread_id, turn_id=turn_id, job_id="job-successor")
            writers = await asyncio.gather(*(cold.open(
                **selector, job_id=successor["job_id"], execution_id=successor["execution_id"],
            ) for _ in range(2)))
            with pytest.raises(MessageStreamExpiredError):
                await cold.open_existing(**selector, execution_id=admission.execution_id)
    finally:
        cleanup_released.set()
        swept = await sweep
    assert swept.expired == 0 and swept.cleaned == 1 and swept.released_bytes == retained_bytes < expected_bytes
    assert not any(path.exists() for path in paths)
    assert index.stream(writer.turn_stream_id).retirement_state == 2
    notices = await cold.failed_activity_notices(session_id, thread_id, turn_id, execution_id=admission.execution_id)
    cursor, original = notices.items
    older = await cold.adjacent_activity_notices(session_id, thread_id, cursor.notice_id, newer=False)
    assert older.items == [original]
    notice_id = original.notice_id
    assert await cold.verify_activity_notices(session_id, thread_id, writer.turn_stream_id, {notice_id}) == {notice_id}
    assert await cold.verify_activity_notices(session_id, sibling_thread, writer.turn_stream_id, {notice_id}) == set()

    assert writers[0].turn_stream_id == writers[1].turn_stream_id != writer.turn_stream_id
    with pytest.raises(MessageStreamExpiredError):
        await cold.open_existing(**selector, execution_id=admission.execution_id)
    with pytest.raises(MessageStreamExpiredError):
        await cold.open(**selector, execution_id=admission.execution_id)
    await cold.publish_interrupt_terminal(owner, admission)
    assert (await cold.get_state(writers[0].turn_stream_id))["stream_status"] == "open"
    async with asyncio.timeout(3), gate.exclusive(session_id):
        assert not any(path.exists() for path in paths)
    index.path.unlink()
    with pytest.raises(RuntimeError, match="消息流活动索引缺失"):
        await MessageStreamStore(path_resolver=resolver).reconcile_unfinished_streams(terminal_status_writer=owner)
    assert not index.path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["failed", "interrupted"])
async def test_known_v1_index_backup_and_handoff_survive_restarts(
    message_stream_store: MessageStreamStoreCase, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    store, resolver, session_id = message_stream_store
    thread_id = resolver.main_thread_id(session_id)
    turn_id, job_id = "v1-upgrade", "job-v1-upgrade"
    writer = await store.open(session_id=session_id, thread_id=thread_id, turn_id=turn_id, job_id=job_id)
    owner = admit_message_stream_writer(writer, resolver)
    admission = owner.execution_admission_for_job(session_id, thread_id=thread_id, job_id=job_id)
    commit_id = owner.converge_execution(session_id, thread_id=thread_id, turn_id=turn_id,
        execution_id=admission.execution_id, outcome=outcome, turn_status=outcome)
    await writer.close_from_execution(owner, admission)
    await asyncio.gather(*store._snapshot_tasks.values())
    paths = store._process_paths(session_id, writer.turn_stream_id)
    original = {path: path.read_bytes() for path in paths if path.exists()}

    index = store._stream_index(session_id)
    index.path.unlink()
    index._required.unlink()
    v1 = load_sql("app.services.infrastructure.message_stream_index", "migrations/001_activity_index.sql")
    with (
        SQLiteStateDatabase(path=index.path, schema_version=1, migrations=(v1,)),
        closing(sqlite3.connect(index.path)) as connection,
        connection,
    ):
        connection.execute(
            "INSERT INTO activity_streams VALUES (?, ?, ?, NULL, 1)", (writer.turn_stream_id, thread_id, turn_id),
        )

    cold = MessageStreamStore(path_resolver=resolver)
    assert cold.preview_stream_index_upgrade() == 1
    assert await cold.reconcile_unfinished_streams(terminal_status_writer=owner) == 0
    assert cold.preview_stream_index_upgrade() is None
    registered = index.stream(writer.turn_stream_id)
    assert registered.retire_after <= int(datetime.now(UTC).timestamp() * 1_000_000)
    assert registered.execution_id == admission.execution_id
    assert (registered.terminal_commit_id, registered.terminal_outcome) == (commit_id, outcome)
    backups = list(index.path.parent.glob("activity-index.sqlite.v1-*.bak"))
    backup, = backups
    with closing(sqlite3.connect(backup)) as connection:
        assert connection.execute("SELECT version FROM schema_migrations").fetchall() == [(1,)]
        assert connection.execute("SELECT stream_id FROM activity_streams").fetchall() == [(writer.turn_stream_id,)]
    def unexpected_replay(*_args, **_kwargs):
        pytest.fail("已有终态交接的消息流不应在启动时重放正文")

    with monkeypatch.context() as observe:
        observe.setattr(cold, "_load_state_from_disk", unexpected_replay)
        assert await cold.reconcile_unfinished_streams(terminal_status_writer=owner) == 0
    assert index.stream(writer.turn_stream_id) == registered
    assert {path: path.read_bytes() for path in original} == original
    assert list(index.path.parent.glob("activity-index.sqlite.v1-*.bak")) == backups

    monkeypatch.setattr(resolver, "list_nodes", lambda **_: pytest.fail("维护不应投影全部会话"))
    paths[0].unlink()
    with pytest.raises(ExceptionGroup) as failure:
        await cold.retire_settled_streams(owner, lambda _: nullcontext())
    assert any(isinstance(error, MessageStreamMissingProcessError) for error in failure.value.exceptions)
    assert index.stream(writer.turn_stream_id).retirement_state == 0


@pytest.mark.asyncio
async def test_retirement_batch_advances_past_busy_stream_and_drains_cancelled_cleanup(
    message_stream_store: MessageStreamStoreCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, resolver, session_id = message_stream_store
    thread_id = resolver.main_thread_id(session_id)
    streams = []
    for turn_id in ("batch-one", "batch-two"):
        writer = await store.open(session_id=session_id, thread_id=thread_id, turn_id=turn_id,
                                  job_id=f"job-{turn_id}", execution_id=f"execution:{turn_id}")
        owner = admit_message_stream_writer(writer, resolver)
        admission = owner.execution_admission_for_job(session_id, thread_id=thread_id, job_id=writer.job_id)
        owner.mark_execution_lost(session_id, thread_id=thread_id, turn_id=turn_id, execution_id=admission.execution_id,
                                  failure={"code": "execution_lost", "message": "验收批次推进"})
        await writer.close_from_execution(owner, admission)
        streams.append(writer)
    await asyncio.gather(*store._snapshot_tasks.values())
    monkeypatch.setattr(message_stream_store_module, "MESSAGE_STREAM_MAINTENANCE_STREAMS", 1)
    gate = SessionLifecycleGate(resolver.sessions_root)
    index = store._stream_index(session_id)
    remove = store._remove_process_files
    entered, released = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def pause_cleanup(session_id, stream_id):
        assert stream_id == streams[1].turn_stream_id
        loop.call_soon_threadsafe(entered.set)
        assert released.wait(5), "清理屏障未释放"
        return remove(session_id, stream_id)

    with ExitStack() as scope:
        await store.open_existing(session_id=session_id, thread_id=thread_id, turn_id="batch-one", read_scope=scope)
        blocked = await store.retire_settled_streams(owner, gate.shared)
        assert (blocked.candidates, blocked.expired) == (1, 0)
        with monkeypatch.context() as probe:
            probe.setattr(store, "_remove_process_files", pause_cleanup)
            sweep = asyncio.create_task(store.retire_settled_streams(owner, gate.shared))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                sweep.cancel()
                with pytest.raises(TimeoutError):
                    async with asyncio.timeout(0.05), gate.exclusive(session_id):
                        pytest.fail("维护取消后仍须等待原文件删除完成")
                assert not sweep.done()
            finally:
                released.set()
                with pytest.raises(asyncio.CancelledError):
                    await sweep
        assert index.stream(streams[0].turn_stream_id).retirement_state == 0
        assert index.stream(streams[1].turn_stream_id).retirement_state == 1
        retried = await store.retire_settled_streams(owner, gate.shared)
        assert (retried.candidates, retried.expired, retried.cleaned) == (1, 0, 1)

    await store.retire_settled_streams(owner, gate.shared)
    wrapped = await store.retire_settled_streams(owner, gate.shared)
    assert (wrapped.candidates, wrapped.expired, wrapped.cleaned) == (1, 1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("tail", ["lost", "json", "utf8", "no-newline", "bad-line", "invalid", "invalid-utf8", "middle"])
async def test_stream_repairs_only_incomplete_tail_before_append(
    message_stream_store: MessageStreamStoreCase, tail: str,
) -> None:
    store, resolver, session_id = message_stream_store
    scope = {"session_id": session_id, "thread_id": resolver.main_thread_id(session_id), "turn_id": "tail"}
    writer = await store.open(**scope)
    delta = {"block_id": "b", "carrier_type": "text", "operation": "append", "text": "甲"}
    await writer.commit("block.delta", delta)
    await writer.commit("block.delta", {**delta, "text": "乙"})
    path = store._stream_path(session_id, writer.turn_stream_id)
    opened, first, last = path.read_bytes().splitlines(keepends=True)
    damaged = {
        "lost": b"", "json": last[:-5], "utf8": last[:last.index("乙".encode()) + 1],
        "no-newline": last[:-1], "bad-line": last[:-5] + b"\n", "invalid": b'{"event":!}',
        "invalid-utf8": b'{"event":"\xff', "middle": b'{"event":\n' + last,
    }[tail]
    path.write_bytes(opened + first + damaged)
    restarted = MessageStreamStore(path_resolver=resolver)
    if tail in {"bad-line", "invalid", "invalid-utf8", "middle"}:
        with pytest.raises(MessageStreamError):
            await restarted.open(**scope)
        assert path.read_bytes() == opened + first + damaged
        return
    recovered = await restarted.open(**scope)
    await recovered.commit("block.delta", {**delta, "text": "丙"})
    again = MessageStreamStore(path_resolver=resolver)
    await again.open(**scope)
    events = await again.list_events(session_id=session_id, turn_stream_id=writer.turn_stream_id)
    assert [event["event_seq"] for event in events] == list(range(1, len(events) + 1))
    assert "".join(event["payload"]["text"] for event in events[1:]) == ("甲乙丙" if tail == "no-newline" else "甲丙")


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [-1, 0, 1])
async def test_reopened_thread_snapshot_supersedes_numeric_cursor(
    message_stream_store: MessageStreamStoreCase, offset: int,
) -> None:
    store, resolver, session_id = message_stream_store
    thread_id = resolver.main_thread_id(session_id)
    scope = {"session_id": session_id, "thread_id": thread_id, "turn_id": "recovered"}
    writer = await store.open(**scope)
    delta = {"block_id": "b", "carrier_type": "thinking", "operation": "append", "text": "旧"}
    for _ in range(2):
        await writer.commit("block.delta", delta)
    path = store._stream_path(session_id, writer.turn_stream_id)
    path.write_bytes(path.read_bytes().splitlines(keepends=True)[0])
    restarted = MessageStreamStore(path_resolver=resolver)
    recovered = await restarted.open(**scope)
    for _ in range(2 + offset):
        await recovered.commit("block.delta", {**delta, "text": "新"})
    async with asyncio.timeout(3), aclosing(restarted.thread_records(
        session_id=session_id, thread_id=thread_id, turn_stream_id=writer.turn_stream_id, after_seq=3,
        read_history_version=AsyncMock(return_value=TranscriptHistoryVersionDTO(projection_epoch=1, history_view_revision=1)),
    )) as records:
        assert isinstance(await anext(records), TranscriptPositionDTO)
        snapshot = await anext(records)
        assert isinstance(snapshot, dict) and snapshot["type"] == "stream.snapshot"
        assert snapshot["event_seq"] == 3 + offset
        assert snapshot["payload"]["blocks"][0]["text"] == "新" * (2 + offset)
        tail = await recovered.commit("block.delta", {**delta, "text": "续"})
        assert await anext(records) == tail
    with pytest.raises(MessageStreamCursorAheadError):
        await restarted.list_events(session_id=session_id, turn_stream_id=writer.turn_stream_id, after_seq=6)


@pytest.mark.asyncio
async def test_text_sync_boundaries_and_lossless_encoding(
    message_stream_store: MessageStreamStoreCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, resolver, session = message_stream_store
    writer = await store.open(session_id=session, thread_id=resolver.main_thread_id(session), turn_id="sync")
    path = store._stream_path(session, writer.turn_stream_id)
    fsync = os.fsync
    synced: list[int] = []

    def observe(fd: int) -> None:
        fsync(fd)
        if os.path.samefile(fd, path):
            synced.append(len(path.read_bytes().splitlines()))

    monkeypatch.setattr(os, "fsync", observe)
    delta = {"block_id": "b", "operation": "append", "carrier_type": "text", "text": "片"}
    subscription = await store.subscribe(writer.turn_stream_id)
    for sequence in range(2, 66):
        if sequence == 30:
            event = await writer.commit("model.usage", {"model_call_id": "m", "usage": {}})
        else:
            event = await writer.commit("block.delta", delta)
        assert subscription.queue.get_nowait() == event
        assert event["event_seq"] == sequence
        assert synced == [seq for seq in (30, 32, 64) if seq <= sequence]
    await store.unsubscribe(subscription)
    for carrier in ("output_text", "thinking", "reasoning", "reasoning_content"):
        await writer.commit("block.delta", {**delta, "carrier_type": carrier})
    assert synced == [30, 32, 64]
    for change in ({"carrier_type": "refusal"}, {"item": {"secret": 1}}, {"carrier_type": "media"},
                   {"local_seq": {"secret": 1}}):
        event = await writer.commit("block.delta", {**delta, **change})
        assert synced[-1] == event["event_seq"]
    event = await writer.commit("block.delta", delta, event_id="evt_explicit")
    assert synced[-1] == event["event_seq"]
    for char in ("汉", "\n"):
        payload = {**delta, "text": char * 96}
        budget = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode())
        monkeypatch.setattr(message_stream_store_module, "MESSAGE_STREAM_EVENT_MAX_PAYLOAD_BYTES", budget)
        count = len(synced)
        await writer.commit("block.delta", payload)
        assert len(synced) == count
        event = await writer.commit("block.delta", {**payload, "text": payload["text"] + char})
        assert synced[-1] == event["event_seq"]
    before = path.read_bytes()
    with pytest.raises(MessageStreamError):
        await writer.commit("stream.snapshot")
    with pytest.raises(MessageStreamError, match="未注册"):
        await writer.commit("block.new_event", delta)
    assert path.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["index", "snapshot"])
async def test_stream_replace_failure_preserves_published_generation(
    message_stream_store: MessageStreamStoreCase, monkeypatch: pytest.MonkeyPatch, target: str,
) -> None:
    store, resolver, session = message_stream_store
    scope = {"session_id": session, "thread_id": resolver.main_thread_id(session), "turn_id": "atomic"}
    writer = await store.open(**scope)
    await asyncio.gather(*store._snapshot_tasks.values())
    log = store._stream_path(session, writer.turn_stream_id)
    path = store._index_path(session) if target == "index" else store._state_path(session, writer.turn_stream_id)
    previous = path.read_bytes()
    replace_file = Path.replace

    def reject(candidate: Path, dest: Path) -> Path:
        if dest == path:
            raise OSError("拒绝候选替换")
        return replace_file(candidate, dest)

    payload = {"block_id": "b", "carrier_type": "text", "operation": "append", "text": "保留"}
    await writer.commit("block.delta", payload)
    with monkeypatch.context() as patch, pytest.raises(OSError, match="拒绝候选替换"):
        patch.setattr(Path, "replace", reject)
        if target == "index":
            await store.open(**{**scope, "turn_id": "unpublished"})
        else:
            patch.setattr(message_stream_store_module, "MESSAGE_STREAM_MAX_BYTES", 1)
            patch.setattr(message_stream_store_module, "MESSAGE_STREAM_RETAINED_BYTES", 1)
            await writer.commit("block.delta", payload)
    assert path.read_bytes() == previous
    assert not list(path.parent.glob(f".{path.name}.*"))
    reopened = MessageStreamStore(path_resolver=resolver)
    assert (await reopened.open_existing(**scope)).turn_stream_id == writer.turn_stream_id
    assert (await reopened.get_state(writer.turn_stream_id))["blocks"][0]["text"] == "保留" * (1 if target == "index" else 2)
    if target == "index":
        with pytest.raises(MessageStreamNotFoundError):
            await reopened.open_existing(**{**scope, "turn_id": "unpublished"})
    else:
        log.write_bytes(log.read_bytes().splitlines(keepends=True)[-1])
        with pytest.raises(MessageStreamError, match="间隙"):
            await MessageStreamStore(path_resolver=resolver).open_existing(**scope)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["write", "flush", "close", "fsync"])
async def test_failed_commit_settles_original_record_without_duplicate_fanout(
    message_stream_store: MessageStreamStoreCase, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    store, resolver, session = message_stream_store
    writer = await store.open(session_id=session, thread_id=resolver.main_thread_id(session), turn_id="failure")
    await asyncio.gather(*store._snapshot_tasks.values())
    subscription = await store.subscribe(writer.turn_stream_id)
    path = store._stream_path(session, writer.turn_stream_id)
    fsync, open_file = os.fsync, Path.open
    syncs = []

    def observe(fd: int) -> None:
        if os.path.samefile(fd, path):
            syncs.append(fd)
            if stage == "fsync" and len(syncs) == 1:
                raise OSError(stage)
        fsync(fd)

    class BrokenAppend:
        def __enter__(self):
            self.file = open_file(path, "ab")
            return self

        def __exit__(self, *args):
            self.file.close()
            if stage == "close":
                raise OSError(stage)

        def write(self, data: bytes):
            if stage == "write":
                self.file.write(data[:20])
                raise OSError(stage)
            self.file.write(data)

        def flush(self):
            self.file.flush()
            if stage == "flush":
                raise OSError(stage)

        def fileno(self):
            return self.file.fileno()

    def fault(file: Path, mode="r", *args, **kwargs):
        return BrokenAppend() if file == path and mode == "ab" else open_file(file, mode, *args, **kwargs)

    payload = {"tool_execution_id": "exec", "tool_call_id": "call", "tool_name": "shell"}
    with monkeypatch.context() as patch, pytest.raises(OSError, match=stage):
        patch.setattr(Path, "open", fault)
        patch.setattr(os, "fsync", observe)
        await writer.commit("tool.started", payload, event_id="evt_tool")
    assert subscription.queue.empty()
    assert len(syncs) == (2 if stage in {"close", "fsync"} else 1)
    retry = await writer.commit("tool.started", payload, event_id="evt_tool")
    assert retry["event_seq"] == 2
    assert subscription.queue.qsize() == int(stage == "write")
    assert len(path.read_bytes().splitlines()) == 2
