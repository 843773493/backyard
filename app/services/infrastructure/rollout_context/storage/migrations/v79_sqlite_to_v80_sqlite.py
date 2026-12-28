"""用独立检查点坐标保留创建顺序，退役重复的普通创建事件。"""

import sqlite3
from pathlib import Path

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import load_sql, utc_now_text
from app.services.infrastructure.rollout_context.activation.schema import (
    ACTIVATION_BINDING_SCHEMA_SQL,
    read_resource_activation_schema_version,
)
from app.services.infrastructure.rollout_context.assembly.content_store import (
    read_snapshot_manifest,
    retire_snapshot,
)
from app.services.infrastructure.rollout_context.assembly.replay_retention import (
    prune_retired_assembly_selection,
    replay_evidence_ordinals,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_text_ranges import (
    INLINE_HISTORY_ITEM_BYTES,
)
from app.services.infrastructure.rollout_context.storage.catalog.unreferenced_content import (
    collect_unreferenced_assembly_descriptions,
)
from app.services.infrastructure.rollout_context.storage.rollout_maintenance_owner import (
    migrate_schema_snapshot,
)
from app.services.infrastructure.rollout_context.storage.rollout_schema_introspection import (
    RolloutSchemaIntrospectionMixin,
)


def upgrade_rollout_v79(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        RolloutSchemaIntrospectionMixin._validate_schema_state(connection, expected_version=79)
        if row := connection.execute(
            "SELECT commit_id FROM storage_commits WHERE "
            "jsonl_start_offset IS NOT jsonl_offset_before OR jsonl_end_offset IS NOT jsonl_offset_after "
            "OR (commit_mode='item_bearing' AND (typeof(jsonl_fsync_at)<>'text' OR jsonl_fsync_at='')) "
            "OR first_control_sequence IS NOT NULL OR last_control_sequence IS NOT NULL LIMIT 1",
        ).fetchone():
            raise ValueError(f"提交边界、fsync 回执或控制坐标无法迁移到 v80: commit_id={row[0]}")
        if row := connection.execute(
            "SELECT channel.context_view_id FROM checkpoint_channels channel LEFT JOIN context_views view "
            "ON view.view_id=channel.context_view_id WHERE channel.context_view_id IS NOT NULL "
            "AND view.creation_sequence IS NULL LIMIT 1",
        ).fetchone():
            raise ValueError(f"检查点通道缺少已登记视图，无法升级到 v80: {row[0]}")
        if row := connection.execute(
            "SELECT queue.job_id FROM execution_queue queue JOIN executions execution USING(execution_id) "
            "WHERE execution.execution_origin='turn' AND ("
            "queue.input_json->>'$.execution_binding.job_id' IS NOT execution.job_id OR "
            "queue.input_json->>'$.execution_binding.turn_id' IS NOT execution.turn_id OR "
            "queue.input_json->>'$.execution_binding.admission_idempotency_key' IS NOT execution.admission_idempotency_key "
            "OR (SELECT COUNT(*) FROM json_each(queue.input_json,'$.execution_binding'))<>3) LIMIT 1",
        ).fetchone():
            raise ValueError(f"队列输入与原 Turn 准入不一致，无法升级到 v80: {row[0]}")
        if read_resource_activation_schema_version(connection) != 5:
            raise ValueError("rollout v79 缺少 activation v5 结构")
        if row := connection.execute(
            "SELECT binding.assembly_id FROM resource_activation_assembly_bindings binding "
            "LEFT JOIN context_assemblies assembly USING(assembly_id) "
            "LEFT JOIN resource_activation_snapshots snapshot "
            "ON (binding.session_id,binding.thread_id,binding.activation_snapshot_id)="
            "(snapshot.session_id,snapshot.thread_id,snapshot.activation_snapshot_id) "
            "WHERE binding.session_id IS NOT assembly.session_id OR binding.thread_id IS NOT assembly.thread_id "
            "OR binding.plan_id IS NOT assembly.plan_id OR binding.plan_hash IS NOT assembly.plan_hash "
            "OR binding.request_hash IS NOT assembly.request_hash "
            "OR binding.bindings_hash IS NOT snapshot.bindings_hash "
            "OR binding.activation_provenance_hash IS NOT snapshot.activation_provenance_hash "
            "OR snapshot.execution_id IS NOT assembly.execution_id OR snapshot.turn_id IS NOT assembly.turn_id LIMIT 1",
        ).fetchone():
            raise ValueError(f"activation 绑定与原封存或 snapshot 不一致: {row[0]}")
        migrate_schema_snapshot(
            connection, current_version=79, to_version=80, migration_name="v79_sqlite_to_v80_sqlite",
            migration_sql=load_sql(__package__, "v79_sqlite_to_v80_sqlite.sql") + ACTIVATION_BINDING_SCHEMA_SQL,
            jsonl_path=jsonl,
            transaction_id=create_uuid_hex(), timestamp=utc_now_text(),
        )
        if connection.execute(
            "SELECT 1 FROM resource_activation_snapshots WHERE facts_id IS NULL LIMIT 1",
        ).fetchone():
            raise ValueError("旧资源激活快照缺少可核对的冻结策略，无法升级到 v80")
        if connection.execute("SELECT 1 FROM checkpoints WHERE control_sequence IS NULL LIMIT 1").fetchone():
            raise ValueError("检查点缺少已提交控制坐标，无法升级到 v80")
        connection.execute(
            "DELETE FROM compaction_history_lines WHERE (checkpoint_ns,line_start) IN ("
            "SELECT history.checkpoint_ns,history.line_start FROM compaction_history_range_index history "
            "JOIN item_catalog item USING(item_sequence) WHERE item.jsonl_length<=?)",
            (INLINE_HISTORY_ITEM_BYTES,),
        )
        if connection.execute(
            "SELECT 1 FROM context_assemblies WHERE replay_retired_at IS NOT NULL "
            "AND retired_plan_creation_key IS NULL LIMIT 1",
        ).fetchone():
            raise ValueError("退役请求缺少原封存登记，无法升级到 v80")
        # v80 的每一项均为显式选择。仅在旧候选的退役事务中提供该关系。
        connection.execute("CREATE TEMP VIEW context_assembly_explicit_selections AS SELECT * FROM main.context_assembly_selections")
        for assembly, raw in connection.execute(
            "SELECT assembly_id,snapshot_json FROM context_assemblies "
            "WHERE replay_retired_at IS NOT NULL",
        ):
            manifest = read_snapshot_manifest(raw)
            if manifest["assembly_id"] != assembly or "_replay" in manifest:
                raise ValueError(f"退役封存清单与组装身份不一致: {assembly}")
            evidence = replay_evidence_ordinals(connection, assembly_id=assembly)
            compact = retire_snapshot(connection, manifest, evidence_ordinals=evidence)
            prune_retired_assembly_selection(connection, assembly, evidence)
            connection.execute(
                "UPDATE context_assemblies SET snapshot_json=? WHERE assembly_id=?", (compact, assembly),
            )
        connection.execute("DROP VIEW temp.context_assembly_explicit_selections")
        collect_unreferenced_assembly_descriptions(connection)
