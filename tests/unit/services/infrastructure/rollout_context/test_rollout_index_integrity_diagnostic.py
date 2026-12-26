from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import BinaryIO

import pytest
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from app.core.identifier import create_uuid_hex
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)
from app.services.infrastructure.rollout_context.storage import rollout_index_reads
from app.services.infrastructure.rollout_context.store import RolloutContextStore
from tests.support.catalog_session_bundle import seed_catalog_session_bundle


@pytest.fixture
def storage_owner(tmp_path: Path) -> tuple[RolloutContextStore, str, str]:
    sessions_root = tmp_path / ".bkyd" / "sessions"
    sessions_root.mkdir(parents=True)
    session_id = f"ses_{create_uuid_hex()}"
    seed_catalog_session_bundle(sessions_root, session_id, title="integrity diagnostic")
    storage = RolloutContextStore(
        sessions_root,
        serde=JsonPlusSerializer(),
        message_codec=LangChainMessageCodec(),
    )
    thread_id = storage.storage.main_thread_id(session_id)
    storage.storage.initialize(session_id, thread_id=thread_id)
    return storage, session_id, thread_id


def _damage_database_page_count(index_path: Path) -> None:
    """用独立 4096 字节页的测试库验证原生孤页诊断。"""
    with closing(sqlite3.connect(index_path)) as connection:
        assert connection.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        connection.execute("PRAGMA page_size=4096")
        connection.execute("VACUUM")
        assert connection.execute("PRAGMA page_size").fetchone() == (4096,)
        # SQLite 3.45.1 和 3.53.1 的 IntegrityCk 首个根为视图的 0 时可能漏报孤页。
        # 在重排后的视图之后建立实际表，记录损坏前的页数，保持两版均可复现原生诊断。
        connection.execute("CREATE TABLE diagnostic_page_reference AS SELECT page_count FROM pragma_page_count")
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        page_count = connection.execute("SELECT page_count FROM diagnostic_page_reference").fetchone()[0]
        assert connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    assert index_path.stat().st_size == page_count * 4096
    with index_path.open("r+b") as database:
        database.seek(0, 2)
        database.write(bytes(4096))
        database.seek(28)
        database.write((page_count + 1).to_bytes(4, byteorder="big"))


def _damage_database_index(index_path: Path) -> None:
    # 建立仅含一条记录的普通索引，离线将其根页置为空叶页。业务行和 schema 保持可读，
    # 完整审计必须报告遗漏该行的索引名称。
    with closing(sqlite3.connect(index_path)) as connection:
        connection.execute("CREATE INDEX diagnostic_index ON database_meta(rollout_id)")
        root_page = connection.execute("SELECT rootpage FROM sqlite_master WHERE name='diagnostic_index'").fetchone()[0]
        page_size = connection.execute("PRAGMA page_size").fetchone()[0]
        assert connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
    with index_path.open("r+b") as database:
        database.seek((root_page - 1) * page_size)
        database.write(b"\x0a" + bytes(4) + (page_size % 65536).to_bytes(2, "big") + bytes(page_size - 7))


@pytest.mark.parametrize(("damage", "expected"), [
    (_damage_database_page_count, ("never used",)),
    (_damage_database_index, ("missing from index diagnostic_index", "wrong # of entries in index diagnostic_index")),
], ids=["unused-page", "missing-index-entry"])
def test_integrity_failure_reports_owner_without_path_and_releases_handles(
    storage_owner: tuple[RolloutContextStore, str, str],
    monkeypatch: pytest.MonkeyPatch, damage: Callable[[Path], None], expected: tuple[str, ...],
) -> None:
    storage, session_id, thread_id = storage_owner
    index_path = storage.storage.index_path(session_id, thread_id=thread_id)
    damage(index_path)

    opened_connections: list[sqlite3.Connection] = []
    original_connect = storage.storage._connect

    def track_connection(
        owner_thread_id: str,
        checkpoint_ns: str = "",
        *,
        session_id: str | None = None,
        read_only: bool = False,
    ) -> sqlite3.Connection:
        connection = original_connect(
            owner_thread_id,
            checkpoint_ns,
            session_id=session_id,
            read_only=read_only,
        )
        if read_only:
            opened_connections.append(connection)
        return connection

    read_locks: list[rollout_index_reads._RolloutFileLock] = []
    opened_lock_handles: list[BinaryIO] = []
    original_file_lock = rollout_index_reads._RolloutFileLock
    original_open_handle = original_file_lock._open_handle

    def track_lock_handle(lock: rollout_index_reads._RolloutFileLock) -> BinaryIO:
        handle = original_open_handle(lock)
        opened_lock_handles.append(handle)
        return handle

    def track_file_lock(
        path: Path,
        *,
        exclusive: bool,
    ) -> rollout_index_reads._RolloutFileLock:
        file_lock = original_file_lock(path, exclusive=exclusive)
        read_locks.append(file_lock)
        return file_lock

    monkeypatch.setattr(storage.storage, "_connect", track_connection)
    monkeypatch.setattr(original_file_lock, "_open_handle", track_lock_handle)
    monkeypatch.setattr(rollout_index_reads, "_RolloutFileLock", track_file_lock)

    with pytest.raises(RuntimeError, match="integrity_check 失败") as raised:
        storage.storage.validate_index(session_id, thread_id)

    diagnostic = str(raised.value)
    assert "recovery_required" in diagnostic
    assert f"session_id={session_id}, thread_id={thread_id}" in diagnostic
    assert any(message in diagnostic for message in expected), diagnostic
    assert str(index_path) not in diagnostic
    assert len(opened_connections) == 1
    assert len(read_locks) == 1
    assert len(opened_lock_handles) == 1
    assert opened_lock_handles[0].closed
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        opened_connections[0].execute("SELECT 1")


def test_existing_index_error_reports_owner_and_explicit_recovery_without_path(
    storage_owner: tuple[RolloutContextStore, str, str],
) -> None:
    storage, session_id, thread_id = storage_owner
    index_path = storage.storage.index_path(session_id, thread_id=thread_id)
    index_path.write_bytes(b"not a SQLite database")

    with (
        pytest.raises(RuntimeError, match="recovery_required") as raised,
        storage.storage._existing_index_connection(
            thread_id,
            "",
            session_id=session_id,
        ),
    ):
        raise AssertionError("damaged SQLite must fail before yielding")

    diagnostic = str(raised.value)
    assert f"session_id={session_id}, thread_id={thread_id}" in diagnostic
    assert "SQLite backup 执行显式恢复，禁止从 JSONL 重建" in diagnostic
    assert str(index_path) not in diagnostic
    assert isinstance(raised.value.__cause__, sqlite3.DatabaseError)
