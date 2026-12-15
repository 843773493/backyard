"""验证已登记 Thread 的上下文清单迁移保留封存请求和修订事实。"""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from app.domain.itemized.identity.refs import ContextRef
from app.domain.itemized.plans.request import ContextRequestPlan
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from configs.maintenance.session_history import (
    migrate_session_history,
    preview_rollout_manifests,
)
from tests.support.rollout.context_registry import (
    registry_db as registry_db,  # noqa: PLC0414 - 显式注入 pytest fixture
)
from tests.support.rollout.context_registry import (
    restore_rollout_v42,
)


def test_v42_sqlite_to_v43_sqlite(registry_db):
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
    with connection:
        restore_rollout_v42(connection)
    original_jsonl = jsonl.read_bytes()
    plan = preview_rollout_manifests(workspace)
    assert plan is not None and [path for path, _ in plan.databases] == [index]

    result = migrate_session_history(workspace, rollout_manifests=True)
    assert result is not None and result["state"] == "completed"
    asset, = json.loads(Path(str(result["journal"])).read_bytes())["assets"]
    with closing(sqlite3.connect(asset["before"])) as old:
        assert old.execute("SELECT schema_version FROM database_meta").fetchone() == (42,)
        assert old.execute("SELECT ref_id FROM context_plan_refs").fetchall() == [(ref.ref_id,)]
        assert old.execute("SELECT creation_json=draft_json FROM context_plans WHERE plan_id='sealed'").fetchone() == (1,)
    with RolloutCheckpointSaver(storage.sessions_dir) as cold:
        assert cold.get_context_assembly(session, thread, assembly_id=sealed.assembly_id) == sealed
        assert cold.get_context_plan_registration(session, thread_id=thread, plan_id="sealed") == original_sealed
        assert cold.create_context_plan(session, draft) == revised
    with closing(sqlite3.connect(index)) as new:
        assert new.execute("SELECT schema_version FROM database_meta").fetchone() == (43,)
        assert new.execute("SELECT 1 FROM sqlite_schema WHERE name='context_plan_refs'").fetchone() is None
        assert new.execute("SELECT plan_id, creation_json FROM context_plans ORDER BY plan_id").fetchall() == [
            ("revised", original_draft.draft_json), ("sealed", ""),
        ]
    assert jsonl.read_bytes() == original_jsonl
    assert preview_rollout_manifests(workspace) is None
