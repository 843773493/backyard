"""验证 JSONL 尾部回滚、读快照释放与图执行内 SQLite 连接的独占复用。"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from app.services.infrastructure.rollout_context.storage import primitives
from app.services.infrastructure.rollout_context.storage.guards import (
    JsonlTransactionGuard,
    register_jsonl_guard,
)


@pytest.mark.parametrize("truncate_fails", [False, True])
def test_transaction_exit_closes_connection_after_tail_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, truncate_fails: bool,
) -> None:
    index = tmp_path / "index.sqlite"
    canonical = tmp_path / "rollout.jsonl"
    canonical.write_bytes(b"committed\n")
    connection = primitives._RolloutSQLiteConnection.open(index, read_only=False, frozen_source=False)
    connection.execute("CREATE TABLE marker(value TEXT)")
    original = RuntimeError("原事务失败")
    failure = OSError("JSONL 尾部回滚失败")
    truncate = primitives.truncate_uncommitted_tail
    guards: list[JsonlTransactionGuard] = []

    def cleanup(guard: JsonlTransactionGuard) -> None:
        guards.append(guard)
        if truncate_fails:
            raise failure
        truncate(guard)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(primitives, "truncate_uncommitted_tail", cleanup)
            with pytest.raises((OSError, RuntimeError)) as caught, connection:
                connection.execute("INSERT INTO marker VALUES ('未提交')")
                register_jsonl_guard(connection, canonical, original_size=canonical.stat().st_size)
                with canonical.open("ab") as stream:
                    stream.write(b"uncommitted\n")
                raise original
        assert caught.value is (failure if truncate_fails else original)
        if truncate_fails:
            assert caught.value.__context__ is original
        assert len(guards) == 1
        assert canonical.read_bytes() == (b"committed\nuncommitted\n" if truncate_fails else b"committed\n")
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            connection.execute("SELECT 1")
        with sqlite3.connect(index) as cold:
            assert cold.execute("SELECT * FROM marker").fetchall() == []
    finally:
        connection.close()


async def test_execution_reuses_idle_handles_but_never_a_transaction(source_seal_case):
    saver = source_seal_case.saver
    storage = saver._storage.storage
    owner = source_seal_case.owner
    key = owner.session_id, owner.thread_id
    async with saver.execution_connections(*key):
        with storage.read_connection(*key) as reader, storage.read_connection(*key) as parallel:
            assert reader is not parallel
            assert reader.in_transaction and parallel.in_transaction
            assert reader.execute("PRAGMA query_only").fetchone() == (1,)
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            reader.execute("SELECT 1")
        assert not parallel.in_transaction
        with storage.write_connection(*key, "fresh") as writer:
            assert writer is not parallel
            assert writer.execute("PRAGMA foreign_keys").fetchone() == (1,)
        with storage.read_connection(*key, "fresh") as current:
            assert current is parallel and current.in_transaction
            assert current.execute(
                "SELECT COUNT(*) FROM checkpoint_namespace_state WHERE checkpoint_ns='fresh'",
            ).fetchone() == (1,)
        with pytest.raises(RuntimeError, match="中止"), storage.write_connection(*key) as failed:
            assert failed is writer
            failed.execute("DELETE FROM checkpoint_namespace_state WHERE checkpoint_ns='fresh'")
            raise RuntimeError("中止")
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            writer.execute("SELECT 1")
        with storage.write_connection(*key) as replacement:
            assert replacement.execute(
                "SELECT COUNT(*) FROM checkpoint_namespace_state WHERE checkpoint_ns='fresh'",
            ).fetchone() == (1,)
    for closed in (parallel, replacement):
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            closed.execute("SELECT 1")


async def test_execution_ends_while_worker_still_holds_snapshot(source_seal_case):
    saver = source_seal_case.saver
    key = source_seal_case.owner.session_id, source_seal_case.owner.thread_id
    async with saver.execution_connections(*key):
        snapshot = saver._storage.storage.open_read_snapshot(*key)
    with snapshot:
        connection = snapshot.connection
        assert connection.execute("SELECT 1").fetchone() == (1,)
    with pytest.raises(RuntimeError, match="snapshot 已关闭"):
        _ = snapshot.connection
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        connection.execute("SELECT 1")


@pytest.mark.parametrize("preparing", [False, True])
async def test_cancelled_execution_closes_worker_connections(source_seal_case, preparing):
    saver = source_seal_case.saver
    storage = saver._storage.storage
    key = source_seal_case.owner.session_id, source_seal_case.owner.thread_id
    ready = asyncio.Event()
    handles = []

    def read() -> None:
        with storage.read_connection(*key) as reader:
            handles.append(reader)

    async def run() -> None:
        lease = saver.preparation_connections if preparing else saver.execution_connections
        async with lease(*key):
            await asyncio.to_thread(read)
            with storage.open_read_snapshot(*key) as snapshot:
                assert snapshot.connection is handles[0]
            with storage.read_connection(*key) as reused:
                assert reused is handles[0]
                with pytest.raises(RuntimeError, match="snapshot 已关闭"):
                    _ = snapshot.connection
            ready.set()
            await asyncio.Future()

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(ready.wait(), timeout=5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        handles[0].execute("SELECT 1")


async def test_execution_closes_writer_last_to_settle_wal(source_seal_case):
    saver = source_seal_case.saver
    storage = saver._storage.storage
    key = source_seal_case.owner.session_id, source_seal_case.owner.thread_id
    wal = storage.index_path(key[0], thread_id=key[1]).with_name("index.sqlite-wal")
    async with saver.execution_connections(*key):
        with storage.read_connection(*key):
            pass
        with storage.write_connection(*key, "wal-test"):
            pass
        assert wal.stat().st_size > 0
    assert not wal.exists() or wal.stat().st_size == 0


def test_reader_with_private_temp_tables_is_not_reused(tmp_path: Path):
    path = tmp_path / "index.sqlite"
    with primitives._RolloutSQLiteConnection.open(path, read_only=False, frozen_source=False) as db:
        db.execute("CREATE TABLE marker(value TEXT)")
    execution = primitives.ExecutionConnections("session", "thread")
    try:
        with primitives._RolloutSQLiteConnection.open(
            path, read_only=True, frozen_source=False, execution=execution,
        ) as reader:
            reader.execute("PRAGMA query_only=OFF")
            reader.execute("CREATE TEMP TABLE fork_private(value TEXT)")
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            reader.execute("SELECT 1")
    finally:
        execution.close()


async def test_preparation_isolates_graph_writes_and_releases_inherited_connections(source_seal_case):
    saver = source_seal_case.saver
    storage = saver._storage.storage
    key = source_seal_case.owner.session_id, source_seal_case.owner.thread_id
    resume = asyncio.Event()

    async def late_reader():
        await resume.wait()
        assert saver.active_writes() is None
        with storage.read_connection(*key) as reader:
            assert reader.execute("SELECT 1").fetchone() == (1,)
        return reader

    async with saver.execution_connections(*key):
        graph = saver.active_writes()
        assert graph is not None
        async with saver.preparation_connections(*key):
            assert saver.active_writes() is None
            with storage.read_connection(*key) as first:
                pass
            async with saver.preparation_connections(*key):
                with storage.read_connection(*key) as nested:
                    assert nested is not first
            with storage.read_connection(*key) as second:
                assert second is first
            task = asyncio.create_task(late_reader())
        assert saver.active_writes() is graph
        resume.set()
        late = await task
        for closed in (first, nested, late):
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                closed.execute("SELECT 1")


async def test_resident_thread_reuses_only_idle_handles_until_unload(source_seal_case):
    saver = source_seal_case.saver
    storage = saver._storage.storage
    key = source_seal_case.owner.session_id, source_seal_case.owner.thread_id
    storage.bind_thread_runtime(*key, "runtime-1")
    async with storage.execution_connections(*key) as first:
        with storage.write_connection(*key) as writer, storage.read_connection(*key) as reader:
            cursor = writer.checkpoint_cursor
            assert cursor is not None and writer.execution is first
    assert writer.execution is reader.execution is writer.checkpoint_cursor is None
    assert not writer.in_transaction and not reader.in_transaction
    with storage.read_connection(*key) as observed:
        assert observed is reader and observed.execution is None
    async with storage.execution_connections(*key) as second:
        with storage.write_connection(*key) as reused:
            assert reused is writer and reused.execution is second and second is not first
            assert reused.checkpoint_cursor is not cursor and reused.checkpoint_cursor is not None
    with storage.read_connection(*key) as active:
        assert active is reader
        await storage.release_thread_runtime(*key, 1)
        assert active.execute("SELECT 1").fetchone() == (1,)
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            writer.execute("SELECT 1")
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        reader.execute("SELECT 1")


async def test_late_execution_cannot_seed_replacement_runtime(source_seal_case):
    storage = source_seal_case.saver._storage.storage
    key = source_seal_case.owner.session_id, source_seal_case.owner.thread_id
    storage.bind_thread_runtime(*key, "runtime-1")
    async with storage.execution_connections(*key):
        with storage.write_connection(*key) as first:
            pass
        await storage.release_thread_runtime(*key, 1)
        storage.bind_thread_runtime(*key, "runtime-2")
        with storage.read_connection(*key) as late:
            pass
    for connection in (first, late):
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            connection.execute("SELECT 1")
    await storage.release_thread_runtime(*key, 2)
