"""验证已登记 Thread 的上下文清单迁移保留封存请求和修订事实。"""

import errno
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from app.core.filesystem import native_io_path
from app.domain.itemized.identity.refs import ContextRef
from app.domain.itemized.plans.request import ContextRequestPlan
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.storage.migrations.v42_sqlite_to_v43_sqlite import (
    upgrade_rollout_v42,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    ROLLOUT_PAGE_SIZE,
    ROLLOUT_SCHEMA_VERSION,
)
from configs.maintenance import runtime_logging_commit
from configs.maintenance.session_history import (
    LEGACY_ROLLOUT_STORAGE_JOURNAL,
    ROLLOUT_STORAGE_JOURNAL,
    UnsupportedHistorySchemaError,
    migrate_session_history,
    preview_rollout_storage,
)
from configs.maintenance.startup import prepare_startup_migrations
from tests.support.rollout.context_registry import (
    registry_db as registry_db,  # noqa: PLC0414 - 显式注入 pytest fixture
)
from tests.support.rollout.context_registry import (
    restore_rollout_v42,
    restore_rollout_v44,
)


@pytest.mark.parametrize("source_version", [42, 43, 82])
def test_upgrade_compacts_in_one_publication(registry_db, source_version, monkeypatch):
    saver, session, connection, accepted = registry_db
    storage = saver._storage.storage
    thread = storage.main_thread_id(session)
    workspace = storage.sessions_dir.parent.parent
    index = storage.index_path(session, thread_id=thread)
    jsonl = index.with_name("rollout.jsonl")
    body = {"instructions": "保留原请求正文"}
    ref = ContextRef.request_only_ref(
        "manifest-ref", session_id=session, thread_id=thread, plan_id="sealed",
        source_ref="manifest-ref", source_revision="1", content=body,
    )
    sealed_input = ContextRequestPlan(
        session, thread, "sealed", refs=(ref,), plan_creation_idempotency_key="sealed-key",
    )
    registered = saver.create_context_plan(session, sealed_input)
    sealed = saver.seal_context_plan(
        session, thread, registered.draft, turn_id=accepted["turn_id"],
        execution_id=accepted["initial_execution_id"], provider_version="migration-test",
        wire_profile=None, wire_params=None, seal_idempotency_key="seal",
        request_only_content={ref.ref_id: body},
    )
    detail_ref = next(entry.detail_ref for entry in sealed.selection if entry.detail_ref is not None)
    original_detail = saver.read_context_plan_detail(
        session, thread, detail_ref=detail_ref, include_sensitive=True,
    )
    original_sealed = saver.get_context_plan_registration(session, thread_id=thread, plan_id="sealed")
    draft = ContextRequestPlan(session, thread, "revised", refs=(), plan_creation_idempotency_key="draft-key")
    original_draft = saver.create_context_plan(session, draft)
    revised = saver.revise_context_plan(session, replace(draft, history_view_revision=1), expected_revision=0)
    members = connection.execute(
        "SELECT * FROM context_view_items ORDER BY view_id,logical_item_ordinal",
    ).fetchall()
    turn_coordinates = connection.execute(
        "SELECT * FROM context_view_turns ORDER BY view_id,logical_turn_ordinal",
    ).fetchall()
    prior_epoch, = connection.execute("SELECT projection_epoch FROM checkpoint_namespace_state").fetchone()
    old_details = index.with_name("context-plan-details")
    detail_relative = Path(detail_ref.assembly_id, detail_ref.detail_id)
    old_detail_path = old_details / detail_relative
    previous_journal = workspace / ".boxteam" / LEGACY_ROLLOUT_STORAGE_JOURNAL
    previous_receipt = b'{"format_version":1,"state":"completed"}'
    with connection:
        if source_version == 82:
            payload, = connection.execute("SELECT payload FROM context_plan_details").fetchone()
            old_detail_path.parent.mkdir(parents=True)
            old_detail_path.write_bytes(payload)
            connection.execute("ALTER TABLE context_plan_details DROP COLUMN payload")
            connection.execute("DROP TABLE item_tool_output_refs")
            connection.execute("UPDATE database_meta SET schema_version=82")
            connection.execute(
                "UPDATE schema_migrations SET to_version=82,migration_name='rollout_sqlite_v82',migration_checksum=?",
                (sha256(b"rollout_sqlite_v82").hexdigest(),),
            )
            previous_journal.write_bytes(previous_receipt)
        else:
            restore_rollout_v42(connection)
    if source_version == 43:
        upgrade_rollout_v42(connection, jsonl=jsonl)
    original_jsonl = jsonl.read_bytes()
    original = index.read_bytes()
    detail_bytes = old_detail_path.read_bytes()
    plan = preview_rollout_storage(workspace)
    assert plan is not None and [path for path, _ in plan.databases] == [index]
    assert index.read_bytes() == original

    home = workspace.with_name("boxteam-home")
    startup = {
        "boxteam_home": home, "gateway_root": home / "state/gateway", "project_root": Path.cwd(),
        "workspaces": (workspace,),
    }
    journal_path = workspace / ".boxteam" / ROLLOUT_STORAGE_JOURNAL
    if source_version == 82:
        open_file = Path.open

        def open_without_detail_access(path, *args, **kwargs):
            if path == native_io_path(old_detail_path):
                raise PermissionError(errno.EACCES, "Access denied", str(path))
            return open_file(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "open", open_without_detail_access)
            with pytest.raises(PermissionError, match="当前用户无法读取升级原件") as denied:
                prepare_startup_migrations(**startup, preview=True)
        assert Path(denied.value.filename) == native_io_path(old_detail_path)
        assert index.read_bytes() == original
        assert not (workspace / ".boxteam/session-history-migrations").exists()
        assert not journal_path.exists()
    preview = prepare_startup_migrations(**startup, preview=True)["rollout_storage"]
    assert preview["state"] == "migration_required"
    assert not journal_path.exists()
    assert old_detail_path.read_bytes() == detail_bytes
    if source_version == 43:
        rename = runtime_logging_commit.rename_entry_exclusive

        def interrupt_after_move(source, target):
            assert source == old_details
            with closing(sqlite3.connect(index)) as published:
                assert published.execute("SELECT schema_version FROM database_meta").fetchone() == (ROLLOUT_SCHEMA_VERSION,)
            rename(source, target)
            raise OSError("模拟目录改名后的中断")

        with monkeypatch.context() as patch:
            patch.setattr(runtime_logging_commit, "rename_entry_exclusive", interrupt_after_move)
            with pytest.raises(OSError, match="模拟目录改名后的中断"):
                prepare_startup_migrations(**startup)
        assert json.loads(journal_path.read_bytes())["state"] == "applying"
        assert not old_details.exists()

    result, = prepare_startup_migrations(**startup)["rollout_storage"]["migrations"]
    assert result["state"] == "completed"
    asset, moved = json.loads(journal_path.read_bytes())["assets"]
    assert moved["path"] == str(old_details)
    archived_details = Path(moved["before"])
    assert archived_details.parent == Path(str(result["backup_root"]))
    assert (archived_details / detail_relative).read_bytes() == detail_bytes
    assert not old_details.exists()
    assert len(list((workspace / ".boxteam/session-history-migrations").iterdir())) == 1
    with closing(sqlite3.connect(asset["before"])) as backup:
        assert backup.execute("SELECT schema_version FROM database_meta").fetchone() == (source_version,)
        if source_version == 42:
            assert backup.execute("SELECT ref_id FROM context_plan_refs").fetchall() == [(ref.ref_id,)]
            assert backup.execute("SELECT creation_json=draft_json FROM context_plans WHERE plan_id='sealed'").fetchone() == (1,)

    with closing(sqlite3.connect(index)) as new:
        assert new.execute("SELECT schema_version FROM database_meta").fetchone() == (ROLLOUT_SCHEMA_VERSION,)
        assert new.execute(
            "SELECT payload FROM context_plan_details WHERE relative_path=?",
            ((Path("rollout", old_details.name) / detail_relative).as_posix(),),
        ).fetchone() == (detail_bytes,)
        assert new.execute("PRAGMA page_size").fetchone() == (ROLLOUT_PAGE_SIZE,)
        assert new.execute("PRAGMA auto_vacuum").fetchone() == (2,)
        assert new.execute("SELECT projection_epoch FROM checkpoint_namespace_state").fetchone() == (prior_epoch + 1,)
        assert new.execute(
            "SELECT name FROM sqlite_schema WHERE name IN ('context_plan_contributions','context_plan_refs',"
            "'tool_set_snapshots','context_view_text_locations')",
        ).fetchall() == []
        assert new.execute("SELECT * FROM context_view_items ORDER BY view_id,logical_item_ordinal").fetchall() == members
        assert new.execute(
            "SELECT * FROM context_view_turns ORDER BY view_id,logical_turn_ordinal",
        ).fetchall() == turn_coordinates
        assert new.execute("SELECT assembly_id,replay_retired_at FROM context_assemblies").fetchall() == [
            (sealed.assembly_id, None),
        ]
        assert new.execute("SELECT plan_id,creation_manifest FROM context_plans ORDER BY plan_id").fetchall() == [
            ("revised", original_draft.draft_manifest), ("sealed", b""),
        ]
        assert new.execute(
            "SELECT from_version,to_version FROM schema_migrations WHERE from_version>=? "
            "AND status='completed' ORDER BY migration_id", (source_version,),
        ).fetchall() == [(old, old + 1) for old in range(source_version, ROLLOUT_SCHEMA_VERSION)]
        assert new.execute(
            "SELECT count(*) FROM sqlite_schema WHERE type='index' AND name IN ("
            "'item_catalog_created_at_seek','execution_queue_pending_result_batch',"
            "'execution_queue_pending_result_boundary','tool_calls_fork_missing_result_item')"
        ).fetchone() == (4,)
        assert new.execute("SELECT count(*) FROM item_catalog WHERE created_at_utc_us IS NOT NULL").fetchone()[0] > 0
        assert new.execute("PRAGMA foreign_key_check").fetchall() == []
    assert jsonl.read_bytes() == original_jsonl
    assert preview_rollout_storage(workspace) is None
    assert "rollout_storage" not in prepare_startup_migrations(**startup)
    if source_version == 82:
        assert previous_journal.read_bytes() == previous_receipt
    if source_version == 43:
        # 显式回退只接受尚未开放业务写入的冻结 SQLite。
        restored = migrate_session_history(workspace, rollout_storage=True, restore=True)
        assert restored is not None and restored["state"] == "restored"
        assert not archived_details.exists()
        assert old_detail_path.read_bytes() == detail_bytes
        assert jsonl.read_bytes() == original_jsonl
        with closing(sqlite3.connect(index)) as old:
            assert old.execute("SELECT schema_version FROM database_meta").fetchone() == (source_version,)
    else:
        with RolloutCheckpointSaver(storage.sessions_dir) as cold:
            assert cold.get_context_assembly(session, thread, assembly_id=sealed.assembly_id) == sealed
            assert cold.read_context_plan_detail(
                session, thread, detail_ref=detail_ref, include_sensitive=True,
            ) == original_detail
            assert cold.get_context_plan_registration(session, thread_id=thread, plan_id="sealed") == original_sealed
            assert cold.create_context_plan(session, draft) == revised


def test_upgrade_rejects_unpublished_intermediate_and_preserves_original(registry_db):
    saver, session, connection, _ = registry_db
    storage = saver._storage.storage
    thread = storage.main_thread_id(session)
    workspace = storage.sessions_dir.parent.parent
    index = storage.index_path(session, thread_id=thread)
    jsonl = index.with_name("rollout.jsonl")
    with connection:
        restore_rollout_v44(connection)
    before = index.read_bytes(), jsonl.read_bytes()

    with pytest.raises(UnsupportedHistorySchemaError, match="不支持 rollout v44"):
        preview_rollout_storage(workspace)

    assert (index.read_bytes(), jsonl.read_bytes()) == before
    assert not (workspace / ".boxteam/session-history-migrations").exists()
