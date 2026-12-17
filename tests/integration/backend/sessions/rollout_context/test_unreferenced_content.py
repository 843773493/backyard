"""不可变内容闭包与事务故障；完整恢复/fork由Gateway产品负载另验。"""

from __future__ import annotations

import sqlite3

import pytest

from app.domain.itemized.hashing import canonical_json_bytes
from app.services.infrastructure.rollout_context.assembly.content_store import (
    load_snapshot,
)
from app.services.infrastructure.rollout_context.storage.catalog.unreferenced_content import (
    collect_unreferenced_content,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.store import (
    store_block,
)
from app.services.infrastructure.rollout_context.storage.checkpoint_state_values import (
    persist_state_value,
)
from tests.integration.backend.sessions.rollout_context.test_assembly_content import (
    shared_assemblies as shared_assemblies,  # noqa: PLC0414
)
from tests.integration.backend.sessions.rollout_context.test_context_production_prefix import (
    production_context as production_context,  # noqa: PLC0414
)
from tests.support.rollout.context_registry import (
    registry_db as registry_db,  # noqa: PLC0414 - 显式注入 pytest fixture
)

pytestmark = pytest.mark.parametrize("registry_db", ["protected"], indirect=True)
_TABLES = ("checkpoint_state_values", "context_membership_items", "context_membership_blocks")


def _rows(connection):
    return {table: connection.execute(f"SELECT * FROM {table} ORDER BY 1,2").fetchall() for table in _TABLES}


@pytest.fixture
def gc_case(shared_assemblies):
    saver, session, thread, connection, _manager, first, second = shared_assemblies
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        item_id, = connection.execute("SELECT item_id FROM item_catalog LIMIT 1").fetchone()
        store_block(connection, [(item_id, 1_000_000, 1, "canonical", 1, 1_000_000)])
        persist_state_value(saver._storage.storage, connection, session_id=session, thread_id=thread,
                            checkpoint_ns="", channel="unused-channel", version="unused-version",
                            candidate={"unreferenced": "复杂状态。" * 100}, parent_checkpoint_id=None, is_new_version=True)
    return saver, session, thread, connection, first, second


def test_collects_only_unreferenced_content_and_preserves_frozen_requests(gc_case):
    _saver, _session, _thread, connection, first, second = gc_case
    roots = [raw for (raw,) in connection.execute("SELECT snapshot_json FROM context_assemblies")]
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        removed = collect_unreferenced_content(connection)
    assert removed["state_values"] == 1
    assert removed["membership_items"] >= 1 and removed["membership_blocks"] >= 1
    assert [raw for (raw,) in connection.execute("SELECT snapshot_json FROM context_assemblies")] == roots
    for original in (first, second):
        raw, = connection.execute("SELECT snapshot_json FROM context_assemblies WHERE assembly_id=?", (original.assembly_id,)).fetchone()
        assert canonical_json_bytes(load_snapshot(connection, raw)) == canonical_json_bytes(original.to_dict())
        original.validate_hashes()
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        assert not any(collect_unreferenced_content(connection).values())


@pytest.mark.parametrize("damage", ["block", "checkpoint"])
def test_invalid_retained_dependency_fails_before_any_deletion(gc_case, damage):
    _saver, _session, _thread, connection, _first, _second = gc_case
    with connection:
        if damage == "block":
            connection.execute("UPDATE context_membership_blocks SET content_hash='corrupt' "
                               "WHERE block_id IN (SELECT block_id FROM context_view_item_blocks)")
        else:
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute(
                "INSERT INTO checkpoint_channel_bindings(checkpoint_sequence,channel_name,storage_kind,value_state,created_at) "
                "VALUES (-1,'dangling-channel','blob','present','2026-10-21T00:00:00Z')",
            )
    before = _rows(connection)
    with pytest.raises((ValueError, RuntimeError), match="不一致|悬空引用"), connection:
        connection.execute("BEGIN IMMEDIATE")
        collect_unreferenced_content(connection)
    assert _rows(connection) == before


def test_delete_failure_rolls_back_all_collected_families(gc_case):
    _saver, _session, _thread, connection, _first, _second = gc_case
    before = _rows(connection)
    connection.execute("CREATE TEMP TRIGGER fail_gc BEFORE DELETE ON context_membership_blocks "
                       "BEGIN SELECT RAISE(ABORT,'回收发布前中断'); END")
    with pytest.raises(sqlite3.IntegrityError, match="回收发布前中断"), connection:
        connection.execute("BEGIN IMMEDIATE")
        collect_unreferenced_content(connection)
    assert _rows(connection) == before
