"""真实封存历史的24→25维护升级与旧选择基准。"""

import json

from app.domain.itemized.hashing import canonical_json_bytes
from app.services.infrastructure.rollout_context.storage.migrations.assembly.content_dag_through_v56 import (
    expand_snapshot_content,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    EXECUTION_SCHEDULING_MIGRATION_SQL,
    SKILL_SELECTION_MIGRATION_SQL,
    TEAM_OBSERVATIONS_MIGRATION_SQL,
    VIEW_CREATION_MIGRATION_SQL,
)
from tests.integration.backend.sessions.rollout_context._channel_version_fixtures import (
    restore_schema24,
)
from tests.integration.backend.sessions.rollout_context.test_context_epoch_transition import (
    epoch_case as epoch_case,  # noqa: PLC0414 - 复用真实准入与封存 fixture
)
from tests.integration.backend.sessions.rollout_context.test_context_epoch_transition import (
    epoch_db as epoch_db,  # noqa: PLC0414 - 按当前文件隔离工作区
)


def _legacy_snapshot(connection, assembly_id):
    packed, = connection.execute(
        "SELECT snapshot_json FROM context_assemblies WHERE assembly_id=?", (assembly_id,),
    ).fetchone()
    manifest = json.loads(packed)
    assert manifest.pop("_storage_format") == "assembly_content_v1"
    return canonical_json_bytes(expand_snapshot_content(connection, manifest))


def test_schema24_upgrade_preserves_sealed_bytes_and_selection_columns(epoch_case):
    case = epoch_case
    case.load_snapshot()
    original = case.snapshot(case.prepare("before-selection-migration"))
    case.checkpoint("selection-migration-checkpoint")
    storage = case.saver._storage.storage
    path = storage.jsonl_path(case.owner.session_id, thread_id=case.owner.thread_id)
    old_jsonl = path.read_bytes()
    restore_schema24(case.connection)
    old_bytes = _legacy_snapshot(case.connection, original.assembly_id)
    storage.migrate_schema(
        case.owner.thread_id, session_id=case.owner.session_id, to_version=25,
        migration_name="skill_selection_024_025", migration_sql=SKILL_SELECTION_MIGRATION_SQL,
    )

    storage.migrate_schema(
        case.owner.thread_id, session_id=case.owner.session_id, to_version=26,
        migration_name="view_creation_025_026", migration_sql=VIEW_CREATION_MIGRATION_SQL,
    )
    storage.migrate_schema(
        case.owner.thread_id, session_id=case.owner.session_id, to_version=27,
        migration_name="execution_queue_026_027", migration_sql=EXECUTION_SCHEDULING_MIGRATION_SQL,
    )
    storage.migrate_schema(
        case.owner.thread_id, session_id=case.owner.session_id, to_version=28,
        migration_name="team_observations_027_028", migration_sql=TEAM_OBSERVATIONS_MIGRATION_SQL,
    )
    assert path.read_bytes() == old_jsonl
    assert _legacy_snapshot(case.connection, original.assembly_id) == old_bytes
    for table in ("context_source_control_states", "checkpoint_context_source_states"):
        assert case.connection.execute(
            f"SELECT DISTINCT selection_sequence,latest_visible_selection_sequence FROM {table}",
        ).fetchall() == [(0, 0)]


def test_cold_skill_selection_with_zero_sequence_uses_sealed_sources(epoch_case, monkeypatch):
    # 迁移用例止于 v28，当前 Saver 只能打开现行结构。这里单独注入迁移产生的零次序输入。
    case = epoch_case
    case.load_snapshot()
    original = case.snapshot(case.prepare("before-zero-sequence"))
    case.checkpoint("zero-sequence-checkpoint")
    with case.connection:
        case.connection.execute(
            "UPDATE context_source_control_states SET selection_sequence=0,latest_visible_selection_sequence=0",
        )
    assert all(state.selection_sequence == state.latest_visible_selection_sequence == 0
               for state in case.saver.load_context_source_control_states(case.owner))
    case.restart()
    with monkeypatch.context() as check:
        def reject_full_request(*args, **kwargs):
            raise AssertionError("同名 Skill 判定不能解码完整封存请求")

        check.setattr(case.saver._storage.assemblies, "_read_context_assembly_connection", reject_full_request)
        case.load_snapshot()
    assert case.manager.load_skill("one-shot").append_status == "already_active"
    assert case.manager.prepare_pending() is None
    assert case.snapshot(case.prepare("after-selection-migration")).seal_binding.prefix.state.frames == original.seal_binding.prefix.state.frames
