"""成员块结构、事务和旧库迁移；产品fork/恢复另由真实入口负载验收。"""

from __future__ import annotations

import sqlite3

import pytest

from app.domain.itemized.records import CanonicalItemRecord, ItemProjectionIdentity
from app.services.infrastructure.rollout_context.storage import (
    rollout_maintenance_owner,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.block_pages import (
    publish_block_pages,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.store import (
    append_members,
    clone_members,
    make_members_writable,
    read_members,
    replace_members,
    store_block,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutViewPrefix,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    VIEW_MEMBERSHIP_MIGRATION_SQL,
)
from tests.integration.backend.sessions.rollout_context._channel_version_fixtures import (
    restore_schema22,
)
from tests.integration.backend.sessions.rollout_context.test_rollout_checkpoint_saver import (
    _execution_scope,
)
from tests.support.rollout.context_registry import (
    registry_db as registry_db,  # noqa: PLC0414 - 显式注入 pytest fixture
)


@pytest.fixture
def member_case(registry_db, request):
    saver, session, connection, accepted = registry_db
    thread = saver._storage.storage.main_thread_id(session)
    admission = saver.execution_admission(session, thread_id=thread, execution_id=accepted["initial_execution_id"])
    members = [(f"member-{i}", i, 1, "canonical", 1, i) for i in range(getattr(request, "param", 128))]
    with _execution_scope(admission):
        saver.append_items(session, tuple(
            CanonicalItemRecord.create(
                item_sequence=index, item_id=key, semantic_kind="assistant_output", payload_kind="text",
                status="completed", payload=key, wire_role="assistant", turn_id=admission.turn_id,
                turn_scope="turn_member",
                producer_ref={"producer_kind": "provider", "producer_id": key, "invocation_id": admission.execution_id},
                projection_identity=ItemProjectionIdentity(projection_message_id=key),
            )
            for index, key in enumerate([*(row[0] for row in members), "appended"], 1)
        ), thread_id=thread)
    with connection:
        for view in ("shared-members-source", "shared-members-target"):
            connection.execute(
                "INSERT INTO context_views(view_id,branch_id,parent_view_id,view_kind,head_turn_id,"
                "head_message_sequence,logical_turn_count,created_at) "
                "SELECT ?,branch_id,NULL,'checkpoint',head_turn_id,head_message_sequence,logical_turn_count,created_at "
                "FROM context_views LIMIT 1", (view,),
            )
        replace_members(connection, "shared-members-source", members)
    return saver, session, thread, connection, members


@pytest.mark.parametrize("member_case", [1152], indirect=True)
@pytest.mark.parametrize(
    ("kind", "kept_count", "changed_prefix"),
    [("history_replay", 1024, False), ("rewind", 1017, False), ("rewind", 1017, True)],
)
def test_replay_reuses_only_unchanged_directory_prefixes(member_case, kind, kept_count, changed_prefix):
    saver, _, _, connection, members = member_case
    source = "shared-members-source"
    branch, timestamp = connection.execute(
        "SELECT branch_id,created_at FROM context_views WHERE view_id=?", (source,),
    ).fetchone()
    original = list(members)
    if changed_prefix:
        # 原选集早期的 context 顺序有差异，派生时必须重新生成坐标。
        original[0] = (*members[0][:-1], 1)
        original[1] = (*members[1][:-1], 0)
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            replace_members(connection, source, original)
    kept = members[:kept_count]
    block = connection.execute(
        "SELECT refs.block_ordinal FROM context_view_item_blocks refs "
        "JOIN context_membership_item_ids member USING(block_id) WHERE refs.view_id=? AND member.item_id=?",
        (source, kept[-1][0]),
    ).fetchone()[0]
    anchor = RolloutViewPrefix(source, kept[-1][0], kept[-1][1], block, "inclusive", ())
    initial_refs = connection.execute("SELECT count(*) FROM context_block_page_refs").fetchone()[0]
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        replay = saver._storage.storage._create_view(
            connection, branch, source, (), timestamp, view_kind=kind, parent_prefix=anchor,
        )
    assert read_members(connection, source) == original
    assert read_members(connection, replay) == kept
    replay_refs = connection.execute("SELECT count(*) FROM context_block_page_refs").fetchone()[0]
    # 同一份选集按原发布方式再写一次，直接比较实际新增的页引用。
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        replace_members(connection, "shared-members-target", kept)
    baseline_refs = connection.execute("SELECT count(*) FROM context_block_page_refs").fetchone()[0] - replay_refs
    assert baseline_refs == 8
    assert replay_refs - initial_refs == (baseline_refs if changed_prefix else 1)
    directories = dict(connection.execute(
        "SELECT views.view_id,sets.directory_id FROM context_views views "
        "JOIN context_block_sets sets ON sets.set_sequence=views.block_set_sequence WHERE views.view_id IN (?,?)",
        (source, replay),
    ))
    assert directories[source] is not None
    assert (directories[source] == directories[replay]) is (not changed_prefix)


def test_clone_and_append_share_frozen_blocks_and_keep_selection_independent(member_case):
    _saver, _session, _thread, connection, members = member_case
    original_count = connection.execute("SELECT count(*) FROM context_membership_items").fetchone()[0]
    original_refs = connection.execute("SELECT count(*) FROM context_view_blocks").fetchone()[0]
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        clone_members(connection, "shared-members-source", "shared-members-target")
    assert connection.execute("SELECT count(*) FROM context_membership_items").fetchone()[0] == original_count
    assert connection.execute("SELECT count(*) FROM context_view_blocks").fetchone()[0] == original_refs
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        append_members(connection, "shared-members-target", [("appended", 128, 1, "display_only", 1, 128)])
    page_uses = connection.execute(
        "SELECT page.page_ordinal,page.page_id FROM context_views view "
        "JOIN context_block_set_pages page ON page.set_sequence=view.block_set_sequence "
        "WHERE view.view_id IN ('shared-members-source','shared-members-target') "
        "ORDER BY view.view_id,page.page_ordinal",
    ).fetchall()
    source_page, shared_page, target_tail = page_uses
    assert source_page == shared_page and source_page[0] == 0 and target_tail[0] == 1
    assert read_members(connection, "shared-members-source") == members
    assert connection.execute("SELECT count(*) FROM context_membership_items").fetchone()[0] == original_count + 1
    changed = list(members)
    changed[5] = (*changed[5][:2], 0, "canonical", 0, None)
    changed[6] = (*changed[6][:4], 1, 9)
    changed[9] = (*changed[9][:4], 1, 6)
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        replace_members(connection, "shared-members-target", changed)
    assert read_members(connection, "shared-members-source") == members
    assert read_members(connection, "shared-members-target") == changed
    assert connection.execute("SELECT type FROM sqlite_master WHERE name='context_view_items'").fetchone() == ("view",)


def test_shared_sparse_directory_does_not_adopt_sibling_pages(member_case):
    saver, _session, _thread, connection, members = member_case
    original, sibling = "shared-members-source", "shared-members-target"
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        pages = [store_block(connection, [member]) for member in members[:4]]
        revision, = connection.execute("SELECT history_view_revision FROM database_meta").fetchone()
        connection.execute("UPDATE branches SET head_view_id=? WHERE branch_id="
                           "(SELECT active_branch_id FROM checkpoint_namespace_state WHERE checkpoint_ns='')", (original,))

        def tail():
            return saver._storage.storage.provider_preflight_tail(
                connection, checkpoint_ns="", view_id=original, history_view_revision=revision,
            )

        assert tail()[:2] == (7, 127)
        replace_members(connection, original, [])
        assert tail() is None
        source_set = make_members_writable(connection, original)
        publish_block_pages(connection, source_set, [(0, pages[0], None, None), (16, pages[2], None, None)])
        # 模拟冻结 Fork 中跳过整页的稀疏成员引用。
        clone_members(connection, original, sibling)
        target_set = make_members_writable(connection, sibling)
        publish_block_pages(connection, target_set, [(8, pages[1], None, None), (24, pages[3], None, None)])
        (source_directory, source_end), (target_directory, target_end) = connection.execute(
            "SELECT directory_id,prefix_end FROM context_block_sets WHERE set_sequence IN (?,?) ORDER BY set_sequence",
            (source_set, target_set),
        ).fetchall()
        assert source_directory == target_directory
        assert (source_end, target_end) == (1, 3)
        assert read_members(connection, original) == [members[0], members[2]]
        assert tail()[:2] == (16, 2)
        assert read_members(connection, sibling) == members[:4]
        publish_block_pages(connection, source_set, [(24, pages[3], None, None)])
        assert read_members(connection, original) == [members[0], members[2], members[3]]
        assert read_members(connection, sibling) == members[:4]
        connection.execute("DELETE FROM context_views WHERE view_id=?", (sibling,))
    assert connection.execute(
        "SELECT 1 FROM context_block_directories WHERE directory_id=?", (source_directory,),
    ).fetchone() is None
    assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_duplicate_coordinates_and_content_collision_fail_without_publishing(member_case):
    _saver, _session, _thread, connection, members = member_case
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        clone_members(connection, "shared-members-source", "shared-members-target")
    before = read_members(connection, "shared-members-target")
    with pytest.raises(sqlite3.IntegrityError), connection:
        connection.execute("BEGIN IMMEDIATE")
        replace_members(connection, "shared-members-target", [*members, ("other", 0, 1, "canonical", 1, 49)])
    assert read_members(connection, "shared-members-target") == before
    with connection:
        connection.execute("UPDATE context_membership_items SET visible=0 WHERE item_sequence=(SELECT item_sequence FROM item_catalog WHERE item_id='member-0')")
    with pytest.raises(ValueError, match="同版本异内容"), connection:
        connection.execute("BEGIN IMMEDIATE")
        store_block(connection, members[:16])


@pytest.mark.parametrize("interrupted", [False, True])
def test_explicit_schema22_migration_preserves_all_coordinates_or_rolls_back(member_case, monkeypatch, interrupted):
    saver, session, thread, connection, _members = member_case
    restore_schema22(connection)
    before = connection.execute("SELECT * FROM context_view_items ORDER BY view_id,logical_item_ordinal").fetchall()
    if interrupted:
        migrate = rollout_maintenance_owner.migrate_members

        def fail_after_conversion(db):
            migrate(db)
            raise RuntimeError("view迁移发布前中断")

        monkeypatch.setattr(rollout_maintenance_owner, "migrate_members", fail_after_conversion)
        with pytest.raises(RuntimeError, match="发布前中断"):
            saver._storage.storage.migrate_schema(thread, session_id=session, to_version=23,
                                                 migration_name="view_membership", migration_sql=VIEW_MEMBERSHIP_MIGRATION_SQL)
        assert connection.execute("SELECT schema_version,database_state FROM database_meta").fetchone() == (22, "recovery_required")
        assert connection.execute("SELECT type FROM sqlite_master WHERE name='context_view_items'").fetchone() == ("table",)
    else:
        saver._storage.storage.migrate_schema(thread, session_id=session, to_version=23,
                                             migration_name="view_membership", migration_sql=VIEW_MEMBERSHIP_MIGRATION_SQL)
        assert connection.execute("SELECT schema_version,database_state FROM database_meta").fetchone() == (23, "active")
        assert connection.execute("SELECT type FROM sqlite_master WHERE name='context_view_items'").fetchone() == ("view",)
        assert connection.execute("SELECT 1 FROM sqlite_master WHERE name='context_view_items_legacy'").fetchone() is None
    assert connection.execute("SELECT * FROM context_view_items ORDER BY view_id,logical_item_ordinal").fetchall() == before
