"""在隔离的真实提交上注入局部损坏，不从正文推断控制事实。"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from app.core.identifier import create_uuid_hex
from app.domain.itemized.errors import FormatDispatchError, ItemSchemaError
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.storage.catalog.item_recovery import (
    ItemReadGap,
)
from app.services.infrastructure.rollout_context.store import RolloutContextStore


@pytest.fixture
def committed(tmp_path: Path, session_bundle_factory):
    sessions = tmp_path / ".bkyd/sessions"
    session = f"ses_{create_uuid_hex()}"
    session_bundle_factory(sessions, session)
    storage = RolloutContextStore(sessions).storage
    thread = storage.main_thread_id(session)
    storage.initialize(session, thread_id=thread)
    items = tuple(CanonicalItemRecord.create(
        item_sequence=i, item_id=f"item-{i}", semantic_kind="user_input", payload_kind="text",
        status="completed", payload=f"message-{i}", producer_ref={"producer_kind": "user", "producer_id": "test"},
    ) for i in range(1, 8))

    def append(batch, key):
        with storage.write_connection(session, thread) as connection:
            commit, _ = storage._append_records_transaction(
                connection, thread, "", batch, session_id=session, commit_kind="item_convergence", idempotency_key=key,
            )
            storage._commit_connection(connection)
            return commit

    append(items[:1], "first")
    append(items[1:6], "middle")
    append(items[6:], "last")
    return storage, session, thread, items, append


def test_bad_page_and_truncated_line_leave_suffix_and_next_sequence_intact(committed):
    storage, session, thread, items, append = committed
    path = storage.jsonl_path(session, thread_id=thread)
    lines = path.read_bytes().splitlines(keepends=True)
    lines[1] = b"\xff" + lines[1][1:]
    lines[2] = b"!" + lines[2][1:]
    lines[3] = lines[3].replace(b'"completed"', b'"malformed"')
    lines[4] = lines[4][:-1] + b"."
    lines[5] = lines[5].replace(b'"message-6"', b'00000000000')
    damaged = b"".join(lines)
    assert len(damaged) == path.stat().st_size
    path.write_bytes(damaged)
    storage.initialize(session, thread_id=thread)
    ids = [item.item_id for item in items]
    with storage.open_read_snapshot(session, thread) as snapshot:
        page = storage.read_available_items(session, thread, item_ids=ids[1:6], snapshot=snapshot)
        assert page.items == ()
        assert [(gap.item_id, gap.item_sequence) for gap in page.gaps] == list(zip(ids[1:6], range(2, 7), strict=True))
        with pytest.raises(RuntimeError, match="无法解码"):
            storage.read_items(session, thread, item_ids=ids, snapshot=snapshot)
        result = storage.read_available_items(session, thread, item_ids=[*reversed(ids), "missing"], snapshot=snapshot)
        assert result.items == (items[-1], items[0])
        assert result.gaps == (*reversed(page.gaps), ItemReadGap("missing", None, "missing_catalog"))
    with pytest.raises(ItemSchemaError, match="已存在"):
        append((replace(items[1], item_sequence=8),), "reuse-damaged-id")
    assert path.read_bytes() == damaged
    next_item = replace(items[0], item_id="item-8", item_sequence=8)
    append((next_item,), "new")
    assert path.read_bytes().startswith(damaged)
    assert storage.read_items(session, thread, item_ids=["item-8"]) == [next_item]


def test_repair_is_scoped_and_atomic_and_preserves_uncommitted_bytes(committed):
    storage, session, thread, items, _ = committed
    path = storage.jsonl_path(session, thread_id=thread)
    index = storage.index_path(session, thread_id=thread)
    with path.open("ab") as stream:
        stream.write(path.read_bytes().splitlines(keepends=True)[1])
    before = path.read_bytes()
    with sqlite3.connect(index) as conn:
        commits = conn.execute("SELECT * FROM storage_commits").fetchall()
        rows = conn.execute("SELECT * FROM item_catalog ORDER BY item_sequence").fetchall()
        previews = conn.execute("SELECT * FROM item_projections ORDER BY item_sequence").fetchall()
        conn.execute("UPDATE item_catalog SET jsonl_offset=(SELECT jsonl_offset FROM item_catalog WHERE item_sequence=4) WHERE item_sequence=3")
        conn.execute("DELETE FROM item_projections WHERE item_sequence=3")
        conn.execute("UPDATE item_projections SET content='wrong' WHERE item_sequence IN (2,4)")
        conn.execute("CREATE TRIGGER reject_repair BEFORE INSERT ON item_projections WHEN NEW.item_sequence=3 "
                     "BEGIN SELECT RAISE(ABORT,'repair aborted'); END")
        failed_rows = conn.execute("SELECT * FROM item_catalog ORDER BY item_sequence").fetchall()
    with pytest.raises(sqlite3.IntegrityError, match="repair aborted"):
        storage.read_available_items(session, thread, item_ids=["item-2", "item-3"])
    with sqlite3.connect(index) as conn:
        assert conn.execute("SELECT * FROM item_catalog ORDER BY item_sequence").fetchall() == failed_rows
        assert conn.execute("SELECT content FROM item_projections WHERE item_sequence=2").fetchone() == ("wrong",)
        conn.execute("DROP TRIGGER reject_repair")
    with storage.open_read_snapshot(session, thread) as snapshot:
        result = storage.read_available_items(session, thread, item_ids=["item-3", "item-2"], snapshot=snapshot)
        assert result.items == (items[2], items[1]) and not result.gaps
        assert storage.read_available_items(session, thread, item_ids=["item-3", "item-2"], snapshot=snapshot) == result
    with sqlite3.connect(index) as conn:
        assert conn.execute("SELECT * FROM item_catalog ORDER BY item_sequence").fetchall() == rows
        assert conn.execute("SELECT * FROM storage_commits").fetchall() == commits
        assert conn.execute("SELECT * FROM item_projections WHERE item_sequence<=3 ORDER BY item_sequence").fetchall() == previews[:3]
        assert conn.execute("SELECT content FROM item_projections WHERE item_sequence=4").fetchone() == ("wrong",)
    assert storage.read_items(session, thread, item_ids=["item-3"]) == [items[2]]
    assert path.read_bytes() == before


def test_explicit_foreign_format_and_io_failure_are_not_gaps(committed, monkeypatch):
    storage, session, thread, _, _ = committed
    path = storage.jsonl_path(session, thread_id=thread)
    before = path.read_bytes().replace(b'"format_version":5', b'"format_version":4', 1)
    assert before != path.read_bytes()
    path.write_bytes(before)
    with pytest.raises(FormatDispatchError, match="format_version"):
        storage.read_available_items(session, thread, item_ids=["item-1", "item-7"])
    original = Path.open

    def reject(file, *args, **kwargs):
        if file == path:
            raise PermissionError("test-io")
        return original(file, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", reject)
        with pytest.raises(PermissionError, match="test-io"):
            storage.read_available_items(session, thread, item_ids=["item-7"])
    assert path.read_bytes() == before


def test_commit_chain_damage_rejects_reads_and_append_without_reclaiming_tail(committed):
    storage, session, thread, _, append = committed
    path = storage.jsonl_path(session, thread_id=thread)
    with sqlite3.connect(storage.index_path(session, thread_id=thread)) as conn:
        conn.execute("DELETE FROM storage_commits WHERE commit_id=2")
    with path.open("ab") as stream:
        stream.write(b"uncommitted")
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="链断裂"):
        storage.read_available_items(session, thread, item_ids=["item-7"])
    with pytest.raises(RuntimeError, match="链断裂"):
        append((), "refuse")
    with pytest.raises(RuntimeError):
        storage.initialize(session, thread_id=thread)
    assert path.read_bytes() == before


def test_valid_equal_length_change_is_not_detectable_but_replay_checks_the_original_bytes(committed):
    storage, session, thread, items, append = committed
    path = storage.jsonl_path(session, thread_id=thread)
    exact = path.read_bytes()
    assert append(items[:1], "first") == 1
    changed = replace(items[0], payload="changed-1")
    with pytest.raises(ValueError, match="幂等键冲突"):
        append((changed,), "first")
    assert path.read_bytes() == exact
    # 普通正文没有逐字节摘要，合法的等长变化不能仅靠结构与坐标发现。
    path.write_bytes(exact.replace(b"message-1", b"changed-1"))
    assert storage.read_items(session, thread, item_ids=["item-1"]) == [changed]


def test_tail_locator_needs_its_original_commit_before_append(committed):
    storage, session, thread, items, append = committed
    index = storage.index_path(session, thread_id=thread)
    path = storage.jsonl_path(session, thread_id=thread)
    original = path.read_bytes()
    with sqlite3.connect(index) as connection:
        connection.execute("UPDATE item_catalog SET jsonl_offset=0 WHERE item_sequence=7")
    next_item = replace(items[0], item_id="item-8", item_sequence=8)
    with pytest.raises(RuntimeError, match="末尾边界不一致"):
        append((next_item,), "new")
    suffix = storage.read_available_items(session, thread, item_ids=["item-7"])
    assert suffix.items == (items[-1],) and not suffix.gaps
    assert path.read_bytes() == original
    append((next_item,), "new")
    assert storage.read_items(session, thread, item_ids=["item-8"]) == [next_item]


def test_unverified_membership_and_projection_never_publish_repairs(committed):
    storage, session, thread, _, _ = committed
    index = storage.index_path(session, thread_id=thread)
    with sqlite3.connect(index) as connection:
        connection.execute("UPDATE item_catalog SET status='partial' WHERE item_sequence=2")
        connection.execute("UPDATE item_catalog SET execution_id='unknown' WHERE item_sequence=3")
        connection.execute("UPDATE item_projections SET content='wrong' WHERE item_sequence=2")
    first = storage.read_available_items(session, thread, item_ids=["item-2", "item-4"])
    assert [item.item_id for item in first.items] == ["item-4"]
    assert first.gaps == (ItemReadGap("item-2", 2, "invalid_projection"),)
    with pytest.raises(ValueError, match="source-mismatch"):
        storage.read_available_items(session, thread, item_ids=["item-3"])
    with sqlite3.connect(index) as connection:
        assert connection.execute("SELECT content FROM item_projections WHERE item_sequence=2").fetchone() == ("wrong",)


@pytest.mark.parametrize("change", [
    "UPDATE item_catalog SET status='partial' WHERE item_sequence=3",
    "UPDATE item_catalog SET execution_id='unverified' WHERE item_sequence=3",
    "UPDATE storage_commits SET jsonl_start_offset=jsonl_start_offset-1 WHERE commit_id=2",
    "UPDATE item_projections SET content='newer' WHERE item_sequence=3",
])
def test_repair_rechecks_each_selected_row_and_rolls_back_on_concurrent_change(committed, change):
    storage, session, thread, _, _ = committed
    index = storage.index_path(session, thread_id=thread)
    path = storage.jsonl_path(session, thread_id=thread)
    original = path.read_bytes()
    with sqlite3.connect(index) as connection:
        connection.execute("UPDATE item_projections SET content='stale' WHERE item_sequence IN (2,3)")
    with storage.open_read_snapshot(session, thread) as snapshot:
        with sqlite3.connect(index) as connection:
            connection.execute(change)
            before = connection.execute("SELECT * FROM item_projections ORDER BY item_sequence").fetchall()
        with pytest.raises(RuntimeError, match="派生索引重建时"):
            storage.read_available_items(session, thread, item_ids=["item-2", "item-3"], snapshot=snapshot)
    with sqlite3.connect(index) as connection:
        assert connection.execute("SELECT * FROM item_projections ORDER BY item_sequence").fetchall() == before
    assert path.read_bytes() == original


@pytest.mark.parametrize("wrong_commit", [None, 2])
def test_tail_item_requires_its_own_commit_even_when_length_matches(committed, wrong_commit):
    storage, session, thread, items, append = committed
    path = storage.jsonl_path(session, thread_id=thread)
    original = path.read_bytes()
    with sqlite3.connect(storage.index_path(session, thread_id=thread)) as conn:
        conn.execute("UPDATE item_catalog SET commit_id=? WHERE item_sequence=7", (wrong_commit,))
    # 不依赖损坏行的旧内容仍可读。新追加必须证明末条的提交归属。
    assert storage.read_items(session, thread, item_ids=["item-1"]) == [items[0]]
    with pytest.raises(RuntimeError, match="末尾边界不一致"):
        append((replace(items[0], item_id="item-8", item_sequence=8),), "refuse")
    assert path.read_bytes() == original
