"""初始化复用本次连接，后续调用仍拒绝新出现的结构与发布故障。"""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import copy_context
from pathlib import Path

import pytest

from app.core.identifier import create_uuid_hex
from app.services.infrastructure.rollout_context.store import RolloutContextStore
from tests.support.catalog_session_bundle import seed_catalog_session_bundle


@pytest.fixture
def rollout(tmp_path: Path) -> tuple[RolloutContextStore, str, str]:
    sessions = tmp_path / ".bkyd/sessions"
    sessions.mkdir(parents=True)
    session_id = f"ses_{create_uuid_hex()}"
    seed_catalog_session_bundle(sessions, session_id, title="初始化连接")
    store = RolloutContextStore(sessions)
    return store, session_id, store.storage.main_thread_id(session_id)


def test_initialization_is_idempotent_and_closes_connections(
    rollout: tuple[RolloutContextStore, str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, session_id, thread_id = rollout
    connections: list[sqlite3.Connection] = []
    connect = store.storage._connect

    def track(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connections.append(connection)
        return connection

    monkeypatch.setattr(store.storage, "_connect", track)
    initial = store.storage.initialize(session_id, thread_id=thread_id)
    assert store.storage.initialize(session_id, thread_id=thread_id) == initial
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            connection.execute("SELECT 1")


def test_fresh_initialization_rolls_back_schema_when_activation_fails(
    rollout: tuple[RolloutContextStore, str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, session_id, thread_id = rollout
    initialize_activation = store.storage._initialize_activation

    def reject_activation(connection: sqlite3.Connection) -> None:
        initialize_activation(connection)
        raise RuntimeError("activation bootstrap failed")

    monkeypatch.setattr(store.storage, "_initialize_activation", reject_activation)
    with pytest.raises(RuntimeError, match="activation bootstrap failed"):
        store.storage.initialize(session_id, thread_id=thread_id)
    with closing(sqlite3.connect(store.storage.index_path(session_id, thread_id=thread_id))) as connection:
        assert connection.execute("SELECT name FROM sqlite_master").fetchall() == []


@pytest.mark.parametrize("operation", ["initialize", "read_snapshot"])
def test_next_rollout_operation_checks_live_thread_owner(
    rollout: tuple[RolloutContextStore, str, str], operation: str,
) -> None:
    store, session_id, thread_id = rollout
    store.storage.initialize(session_id, thread_id=thread_id)
    resolver = store.storage._path_resolver
    def run() -> None:
        if operation == "initialize":
            store.storage.initialize(session_id, thread_id=thread_id)
        else:
            with store.storage.open_read_snapshot(session_id, thread_id) as snapshot:
                assert (snapshot.session_id, snapshot.thread_id) == (session_id, thread_id)

    run()
    run()
    control = resolver.resolve_session_node(session_id) / "session-control.sqlite"
    with sqlite3.connect(control) as connection:
        connection.execute(
            "UPDATE thread_catalog SET thread_id=? WHERE kind='main'",
            (f"thr_{create_uuid_hex()}",),
        )
    with pytest.raises(RuntimeError, match="main_thread"):
        run()


def test_writer_resolves_once_across_submission_contexts_only_inside_sync_operation(
    rollout: tuple[RolloutContextStore, str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, session_id, thread_id = rollout
    storage = store.storage
    storage.initialize(session_id, thread_id=thread_id)
    catalog = storage._path_resolver.catalog_store
    resolve = catalog.resolve_session_locator
    reads = []

    def track(locator: str) -> Path:
        reads.append(locator)
        return resolve(locator)

    def locate() -> Path:
        return storage.jsonl_path(session_id, thread_id=thread_id)

    monkeypatch.setattr(catalog, "resolve_session_locator", track)
    submissions = [copy_context(), copy_context()]
    with storage.write_connection(session_id, thread_id):
        expected = locate()
        for context in submissions:
            assert context.run(locate) == expected
        assert len(reads) == 1
        captured = copy_context()
        with ThreadPoolExecutor(max_workers=1) as executor:
            assert executor.submit(captured.run, locate).result() == expected
        assert len(reads) == 2
    assert captured.run(locate) == expected
    assert len(reads) == 3


def test_scoped_live_node_does_not_override_private_fork_source(
    rollout: tuple[RolloutContextStore, str, str], tmp_path: Path,
) -> None:
    store, session_id, thread_id = rollout
    paths = store.storage.fork_paths
    live = paths.thread_node(session_id, thread_id)
    captured = tmp_path / "captured-source"
    captured.mkdir()
    with store.storage._path_resolver.thread_resolution_scope():
        assert paths.thread_node(session_id, thread_id) == live
        with paths.fork_source_snapshot_scope(
            session_id=session_id, thread_id=thread_id, captured_root=captured,
        ):
            assert paths.thread_node(session_id, thread_id) == captured
            with pytest.raises(RuntimeError, match="只授予冻结 source Thread"):
                paths.thread_node(session_id, f"thr_{create_uuid_hex()}")
        assert paths.thread_node(session_id, thread_id) == live


@pytest.mark.parametrize("damage,message", [
    ("migrating", "rollout-publication-incomplete"),
    ("reasoning", "reasoning_blocks schema 不完整"),
    ("schema_journal", "checksum"),
    ("view_creation_index", "缺少 view 创建顺序结构"),
])
def test_repeated_initialization_still_rejects_damage_before_namespace_write(
    rollout: tuple[RolloutContextStore, str, str], damage: str, message: str,
) -> None:
    store, session_id, thread_id = rollout
    store.storage.initialize(session_id, thread_id=thread_id)
    index = store.storage.index_path(session_id, thread_id=thread_id)
    canonical = store.storage.jsonl_path(session_id, thread_id=thread_id)
    original = canonical.read_bytes()
    with sqlite3.connect(index) as connection:
        if damage == "migrating":
            connection.execute("UPDATE database_meta SET database_state='migrating'")
        elif damage == "reasoning":
            connection.execute("ALTER TABLE reasoning_blocks RENAME COLUMN carrier_type TO removed_carrier")
        elif damage == "schema_journal":
            connection.execute("UPDATE schema_migrations SET migration_checksum='broken' WHERE from_version=0")
        else:
            connection.execute("DROP INDEX context_views_creation_sequence")
    with pytest.raises(RuntimeError, match=message):
        store.storage.initialize(session_id, "new-namespace", thread_id=thread_id)
    assert canonical.read_bytes() == original
    with sqlite3.connect(index) as connection:
        assert connection.execute("SELECT 1 FROM checkpoint_namespace_state WHERE checkpoint_ns='new-namespace'").fetchone() is None


@pytest.mark.parametrize("damage,message", [
    ("ddl", "缺少 view 创建顺序结构"),
    ("replace", "缺少 view 创建顺序结构"),
    ("journal", "checksum"),
    ("version", "版本高于"),
    ("state", "尚未完成发布"),
])
def test_warm_read_reuses_only_verified_layout(
    rollout: tuple[RolloutContextStore, str, str], monkeypatch: pytest.MonkeyPatch,
    damage: str, message: str,
) -> None:
    store, session_id, thread_id = rollout
    storage = store.storage
    storage.initialize(session_id, thread_id=thread_id)
    index = storage.index_path(session_id, thread_id=thread_id)
    owner = storage._maintenance_owner
    original = owner._validate_schema_state
    checks = []

    def validate(connection, **kwargs):
        checks.append(connection.in_transaction)
        return original(connection, **kwargs)

    monkeypatch.setattr(owner, "_validate_schema_state", validate)
    for _ in range(2):
        with storage.open_read_snapshot(session_id, thread_id) as snapshot:
            assert snapshot.manifest.rollout_id
    assert checks == [True]
    target = index
    if damage == "replace":
        target = index.with_suffix(".replacement")
        with closing(sqlite3.connect(index)) as source, closing(sqlite3.connect(target)) as copy:
            cookie = source.execute("PRAGMA schema_version").fetchone()[0]
            source.backup(copy)
    with closing(sqlite3.connect(target)) as connection, connection:
        if damage in ("ddl", "replace"):
            connection.execute("DROP INDEX context_views_creation_sequence")
            if damage == "replace":
                # 替换库恰好有相同的 SQLite schema cookie，不能沿用原文件的回执。
                connection.execute(f"PRAGMA schema_version={cookie}")
        elif damage == "journal":
            connection.execute("UPDATE schema_migrations SET migration_checksum='broken' WHERE from_version=0")
        elif damage == "version":
            connection.execute("UPDATE database_meta SET schema_version=9999")
        else:
            connection.execute("UPDATE database_meta SET database_state='migrating'")
    if target != index:
        target.replace(index)
    with pytest.raises(RuntimeError, match=message), storage.open_read_snapshot(session_id, thread_id):
        pytest.fail("损坏的库不能取得可用快照")
