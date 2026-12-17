"""验证已登记 Thread 的上下文清单迁移保留封存请求和修订事实。"""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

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
from configs.maintenance.session_history import (
    ROLLOUT_STORAGE_JOURNAL,
    UnsupportedHistorySchemaError,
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


@pytest.mark.parametrize("source_version", [42, 43])
def test_upgrade_compacts_in_one_publication(registry_db, source_version):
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
    with connection:
        restore_rollout_v42(connection)
    if source_version == 43:
        upgrade_rollout_v42(connection, jsonl=jsonl)
    original_jsonl = jsonl.read_bytes()
    original = index.read_bytes()
    plan = preview_rollout_storage(workspace)
    assert plan is not None and [path for path, _ in plan.databases] == [index]
    assert index.read_bytes() == original

    home = workspace.with_name("boxteam-home")
    startup = {
        "boxteam_home": home, "gateway_root": home / "state/gateway", "project_root": Path.cwd(),
        "workspaces": (workspace,),
    }
    preview = prepare_startup_migrations(**startup, preview=True)["rollout_storage"]
    assert preview["state"] == "migration_required"
    assert not (workspace / ".boxteam" / ROLLOUT_STORAGE_JOURNAL).exists()
    result, = prepare_startup_migrations(**startup)["rollout_storage"]["migrations"]
    assert result["state"] == "completed"
    asset, = json.loads(Path(str(result["journal"])).read_bytes())["assets"]
    assert len(list((workspace / ".boxteam/session-history-migrations").iterdir())) == 1
    with closing(sqlite3.connect(asset["before"])) as backup:
        assert backup.execute("SELECT schema_version FROM database_meta").fetchone() == (source_version,)
        if source_version == 42:
            assert backup.execute("SELECT ref_id FROM context_plan_refs").fetchall() == [(ref.ref_id,)]
            assert backup.execute("SELECT creation_json=draft_json FROM context_plans WHERE plan_id='sealed'").fetchone() == (1,)

    with RolloutCheckpointSaver(storage.sessions_dir) as cold:
        assert cold.get_context_assembly(session, thread, assembly_id=sealed.assembly_id) == sealed
        assert cold.get_context_plan_registration(session, thread_id=thread, plan_id="sealed") == original_sealed
        assert cold.create_context_plan(session, draft) == revised
    with closing(sqlite3.connect(index)) as new:
        assert new.execute("SELECT schema_version FROM database_meta").fetchone() == (ROLLOUT_SCHEMA_VERSION,)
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
