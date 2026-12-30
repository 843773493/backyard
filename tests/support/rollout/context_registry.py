"""正式 rollout schema 的 Session、执行准入与 registry 连接前提。"""

import json
import sqlite3
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from zlib import compress, decompress

import pytest

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import load_sql
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.hash.hash_projection import (
    FrozenRefEvidence,
    original_preimage,
)
from app.domain.itemized.hash.request_hash import context_request_hash
from app.domain.itemized.hashing import canonical_json_bytes, content_hash, sha256_jcs
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.itemized.serde.plan import unsealed_context_plan_from_dict
from app.services.infrastructure.rollout_context.assembly.content_store import (
    load_snapshot,
    pack_snapshot_manifest,
    snapshot_manifest,
)
from app.services.infrastructure.rollout_context.assembly.plans.manifest import (
    _creation_hash_manifest,
    persisted_runtime_seal_hash,
)
from app.services.infrastructure.rollout_context.checkpoint.durable.context_source_control import (
    ContextSourceControlStorageMixin,
)
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceControlMutation,
    ContextSourceControlReceipt,
    ContextSourceControlStatePort,
)
from app.services.infrastructure.rollout_context.storage.catalog.item_reader import (
    RolloutCanonicalReadMixin,
)
from app.services.infrastructure.rollout_context.storage.catalog.message_groups import (
    read_message_group,
)
from app.services.infrastructure.rollout_context.storage.catalog.projections import (
    CANONICAL_PROJECTION_BODY,
    canonical_projection_content,
    unpack_projection_text,
)
from app.services.infrastructure.rollout_context.storage.migrations.assembly import (
    content_dag_through_v56,
)
from app.services.infrastructure.rollout_context.storage.migrations.v4_jsonl_to_v5_jsonl import (
    convert_v4_envelope,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    ASSEMBLY_CONTENT_SCHEMA_SQL,
    ASSEMBLY_REF_SCHEMA_SQL,
    COMPACTION_CANDIDATES_SCHEMA_SQL,
    ROLLOUT_SCHEMA_VERSION,
)
from tests.harness.python.run_context import TestRunContext


def commit_source_control(
    port: ContextSourceControlStatePort | ContextSourceControlStorageMixin, mutation: ContextSourceControlMutation,
) -> ContextSourceControlReceipt:
    """在真实控制事务中提交测试预设的 CAS 候选。"""
    ids = {mutation.state.source_id}
    if mutation.replaced_state is not None:
        ids.add(mutation.replaced_state.source_id)
    with port.context_source_control_batch(mutation.state.owner, frozenset(ids)) as batch:
        return batch.apply(mutation)


def restore_assembly_content_v56(connection: sqlite3.Connection) -> None:
    """只在旧格式测试中重建 DAG，使用实际封存正文与原 codec。"""
    if connection.execute("SELECT 1 FROM sqlite_schema WHERE name='assembly_content_nodes'").fetchone():
        return
    if connection.execute("SELECT activation_schema_version FROM resource_activation_schema_state").fetchone() == (6,):
        connection.execute("CREATE TEMP TABLE fixture_activation_edges AS SELECT * FROM resource_activation_assembly_bindings")
        connection.execute("DROP VIEW resource_activation_assembly_bindings")
        connection.execute("ALTER TABLE context_assemblies DROP COLUMN activation_snapshot_id")
        connection.execute("DROP INDEX resource_activation_definition_source")
        ddl = load_sql("app.services.infrastructure.rollout_context.activation", "migrations/resource_activation.sql")
        for statement in ddl.split(";"):
            if ("CREATE TABLE resource_activation_assembly_bindings (" in statement
                    or "ON resource_activation_assembly_bindings(" in statement
                    or "CREATE INDEX resource_activation_bindings_resource_index" in statement):
                connection.execute(statement)
        connection.execute(
            "INSERT INTO resource_activation_assembly_bindings "
            "SELECT edge.assembly_id,edge.session_id,edge.thread_id,edge.activation_snapshot_id,"
            "assembly.plan_id,assembly.plan_hash,assembly.request_hash,'fixture-selection-hash',"
            "snapshot.bindings_hash,snapshot.activation_provenance_hash,assembly.created_at "
            "FROM fixture_activation_edges edge JOIN context_assemblies assembly USING(assembly_id) "
            "JOIN resource_activation_snapshot_headers snapshot "
            "ON (snapshot.session_id,snapshot.thread_id,snapshot.activation_snapshot_id)="
            "(edge.session_id,edge.thread_id,edge.activation_snapshot_id)",
        )
        connection.execute("DROP TABLE fixture_activation_edges")
        connection.execute("DROP TRIGGER resource_activation_snapshot_admission")
        connection.execute("DROP VIEW resource_activation_snapshot_headers")
        for column, data_type in (
            ("activation_policy_revision", "TEXT"), ("activation_policy_hash", "TEXT"),
            ("activation_policy_json", "TEXT"), ("registry_generation", "INTEGER"),
            ("bindings_hash", "TEXT"), ("activation_provenance_hash", "TEXT"), ("binding_count", "INTEGER"),
            ("lineage_manifest_digest", "TEXT"),
        ):
            connection.execute(f"ALTER TABLE resource_activation_snapshots ADD COLUMN {column} {data_type}")
            connection.execute(
                f"UPDATE resource_activation_snapshots SET {column}=facts.{column} "
                "FROM resource_activation_snapshot_facts facts WHERE facts.facts_id=resource_activation_snapshots.facts_id",
            )
        connection.execute("ALTER TABLE resource_activation_snapshots DROP COLUMN facts_id")
        connection.execute("DROP TABLE resource_activation_snapshot_facts")
        start = ddl.index("CREATE TRIGGER resource_activation_snapshot_admission")
        end = ddl.index("CREATE TABLE resource_activation_bindings", start)
        connection.execute(ddl[start:end])
    if "payload_retired" in {row[1] for row in connection.execute("PRAGMA table_info(resource_activation_snapshots)")}:
        connection.execute("ALTER TABLE resource_activation_snapshots DROP COLUMN payload_retired")
        connection.execute("UPDATE resource_activation_schema_state SET activation_schema_version=4")
    connection.execute(ASSEMBLY_CONTENT_SCHEMA_SQL)
    for assembly_id, raw in connection.execute("SELECT assembly_id,snapshot_json FROM context_assemblies"):
        snapshot = load_snapshot(connection, raw)
        encoded = content_dag_through_v56.store_snapshot(connection, snapshot)
        connection.execute("UPDATE context_assemblies SET snapshot_json=? WHERE assembly_id=?", (encoded, assembly_id))
    columns = {row[1] for row in connection.execute("PRAGMA table_info(context_assemblies)")}
    if "snapshot_selection_policy" in columns:
        connection.execute("ALTER TABLE context_assemblies DROP COLUMN snapshot_selection_policy")
        connection.execute("ALTER TABLE context_assemblies DROP COLUMN snapshot_view_id")


def restore_flat_seal_relations(connection: sqlite3.Connection) -> None:
    """按历史 DDL 恢复草稿索引和两张扁平封存关系。"""
    if not connection.in_transaction:
        connection.execute("BEGIN IMMEDIATE")
    restore_assembly_content_v56(connection)
    for name in ("plan_registry.sql", "tool_set_snapshot.sql"):
        ddl = load_sql("app.services.infrastructure.rollout_context.storage", "migrations/assembly/" + name)
        connection.executescript(ddl)
    if connection.execute(
        "SELECT type FROM sqlite_schema WHERE name='context_assembly_selections'",
    ).fetchone() != ("view",):
        return
    package = "app.services.infrastructure.rollout_context.storage"
    for role in ("selection", "contribution"):
        table = f"context_assembly_{role}s"
        fields = ",".join(row[1] for row in connection.execute(f"PRAGMA table_info({table})"))
        connection.execute(f"CREATE TEMP TABLE fixture_seal_{role} AS SELECT * FROM {table}")
        connection.execute(f"DROP VIEW {table}")
        connection.execute(f"DROP TABLE context_assembly_{role}_uses")
        connection.execute(f"DROP TABLE context_assembly_{role}_descriptions")
        ddl = ASSEMBLY_REF_SCHEMA_SQL if role == "selection" else load_sql(package, "migrations/rollout.sql")
        for statement in ddl.split(";"):
            if f"CREATE TABLE IF NOT EXISTS {table} (" in statement or f" ON {table}(" in statement:
                connection.execute(statement)
        if role == "selection":
            for statement in load_sql(package, "migrations/v47_sqlite_to_v48_sqlite.sql").split(";"):
                if f"ALTER TABLE {table} DROP COLUMN" in statement:
                    connection.execute(statement)
            connection.execute(f"ALTER TABLE {table} ADD COLUMN ref_item_sequence INTEGER")
        connection.execute(f"INSERT INTO {table}({fields}) SELECT {fields} FROM fixture_seal_{role}")
        connection.execute(f"DROP TABLE fixture_seal_{role}")
    # 冻结 fixture 使用当时的表形态。来源正文和逐条关系仍来自真实提交。
    connection.execute("ALTER TABLE item_relations RENAME TO fixture_operation_edges")
    rollout_ddl = load_sql(package, "migrations/rollout.sql")
    connection.execute(next(
        statement for statement in rollout_ddl.split(";")
        if "CREATE TABLE IF NOT EXISTS item_relations (" in statement
    ))
    connection.executescript("""
        INSERT INTO item_relations(relation_id,relation,source_ref,target_ref,attempt,supersedes_relation_id,replay_input,created_at)
        SELECT * FROM fixture_operation_edges;
        INSERT INTO item_relations(relation_id,relation,canonical_item_id,canonical_relation_ordinal,source_ref,target_ref,created_at)
        SELECT 'canonical-relation:'||item.item_id||':'||edge.relation_ordinal,edge.relation,item.item_id,
               edge.relation_ordinal,item.item_id,edge.target_ref,item.created_at
        FROM item_catalog item JOIN canonical_item_relation_targets edge USING(item_sequence);
        UPDATE item_catalog AS item SET projection_manifest_json=json_set(projection_manifest_json,'$.provenance_relations',(
            SELECT json_group_array(json(target_ref) ORDER BY relation_ordinal)
            FROM canonical_item_relation_targets WHERE item_sequence=item.item_sequence
        )) WHERE item.semantic_kind='compaction_summary';
        DROP TABLE fixture_operation_edges;
        DROP VIEW canonical_item_relation_targets;
        DROP TABLE canonical_item_relations;
        DROP TABLE canonical_relation_owners;
    """)
    connection.execute("DROP TABLE IF EXISTS context_assembly_contribution_keys")
    if connection.execute(
        "SELECT 1 FROM pragma_table_info('context_assemblies') WHERE name='seal_sequence'",
    ).fetchone():
        connection.execute("DROP TRIGGER context_assemblies_assign_seal_sequence")
        connection.execute("DROP INDEX context_assemblies_seal_sequence")
        connection.execute("ALTER TABLE context_assemblies DROP COLUMN seal_sequence")
    connection.execute("UPDATE database_meta SET schema_version=54")
    connection.execute(
        "UPDATE schema_migrations SET to_version=54,migration_name='rollout_sqlite_v54',migration_checksum=?",
        (sha256(b"rollout_sqlite_v54").hexdigest(),),
    )


def mutate_seal_projection(
    connection: sqlite3.Connection, statement: str, parameters: tuple = (),
) -> sqlite3.Cursor:
    """故障注入使用私有快照，避免顺便覆盖其他请求共享的不可变说明。"""
    table = statement.split()[1]
    role = {"context_assembly_selections": "selection", "context_assembly_contributions": "contribution"}.get(table)
    if role is None:
        return connection.execute(statement, parameters)
    if not connection.in_transaction:
        connection.execute("BEGIN IMMEDIATE")
    connection.execute(f"CREATE TEMP TABLE {table} AS SELECT * FROM main.{table}")
    try:
        result = connection.execute(statement, parameters)
        connection.execute(f"DELETE FROM main.context_assembly_{role}_uses")
        connection.execute(f"INSERT INTO main.{table} SELECT * FROM temp.{table}")
    finally:
        connection.execute(f"DROP TABLE temp.{table}")
    return result


def read_assembly_v2_signatures(connection: sqlite3.Connection) -> dict[str, tuple]:
    """逐计划观察原始签名，迁移前后均不重新计算。"""
    return {plan: tuple(signatures) for plan, *signatures in connection.execute(
        "SELECT p.plan_id,p.creation_hash,p.draft_hash,p.seal_hash,a.plan_hash,a.request_hash "
        "FROM context_plans p LEFT JOIN context_assemblies a ON a.assembly_id=p.assembly_id",
    )}


def _restore_assembly_v2(connection: sqlite3.Connection) -> None:
    """用正式提交的来源和请求还原旧版精确清单，供完整升级链核对原签名。"""
    def evidence(plan):
        included = {(entry.ref.thread_id, entry.ref.ref_id) for entry in plan.selection if entry.included}
        for ref in plan.refs:
            if ref.ref_type != "canonical_item":
                continue
            revision, digest = connection.execute(
                "SELECT source_revision,content_hash FROM item_catalog WHERE item_sequence=? AND item_id=?",
                (ref.item_sequence, ref.ref_id),
            ).fetchone()
            key = ref.thread_id, ref.ref_id
            selection = (revision, digest) if key in included else (None, None)
            yield FrozenRefEvidence(*key, revision, digest, *selection)

    def draft(raw):
        plan = unsealed_context_plan_from_dict(json.loads(decompress(raw)))
        original = replace(plan, v2_evidence=tuple(evidence(plan)))
        return original_preimage(original.to_dict(include_contribution_bodies=False), original.v2_evidence)

    for plan_id, current, initial, assembly_id, seal_input in connection.execute(
        "SELECT plan_id,draft_manifest,creation_manifest,assembly_id,seal_input_hash FROM context_plans",
    ):
        value = draft(current)
        creation = draft(initial) if initial else value
        connection.execute(
            "UPDATE context_plans SET draft_manifest=?,draft_hash=?,creation_manifest=?,creation_hash=? WHERE plan_id=?",
            (compress(canonical_json_bytes(value), level=1), sha256_jcs(value),
             compress(canonical_json_bytes(creation), level=1) if initial else initial,
             _creation_hash_manifest(creation), plan_id),
        )
        if assembly_id is None:
            continue
        raw, detail = connection.execute(
            "SELECT snapshot_json,detail_ref FROM context_assemblies WHERE assembly_id=?", (assembly_id,),
        ).fetchone()
        snapshot = ContextAssemblySnapshot.from_dict(load_snapshot(connection, raw))
        sealed = replace(snapshot.as_sealed_plan(), v2_evidence=tuple(evidence(snapshot)))
        plan_hash = sealed.plan_hash()
        request_hash = context_request_hash(
            sealed, snapshot.provider_version, projector_id=snapshot.projector_id,
            projector_version=snapshot.projector_version, target_format=snapshot.target_format,
            wire_request=snapshot.request_hash_preimage,
        )
        exact = original_preimage(
            {**snapshot.to_dict(), "plan_hash": plan_hash, "request_hash": request_hash}, sealed.v2_evidence,
        )
        connection.execute(
            "UPDATE context_assemblies SET snapshot_json=?,plan_hash=?,request_hash=? WHERE assembly_id=?",
            (pack_snapshot_manifest(snapshot_manifest(exact)), plan_hash, request_hash, assembly_id),
        )
        connection.execute(
            "UPDATE context_plans SET seal_hash=? WHERE plan_id=?",
            (persisted_runtime_seal_hash(canonical_json_bytes(exact).decode(), detail, seal_input), plan_id),
        )
    connection.execute(
        "UPDATE context_assembly_selection_descriptions AS ref SET source_revision=item.source_revision,"
        "content_hash=item.content_hash FROM item_catalog item WHERE ref.ref_type='canonical_item' "
        "AND ref.ref_item_sequence=item.item_sequence AND ref.ref_id=item.item_id",
    )


def restore_rollout_v86(connection: sqlite3.Connection, *, preserve_jsonl: bool = False) -> None:
    """将正式入口生成的 Item 还原为 v4 行和对应物理坐标，供历史版本装具降版。"""
    if connection.execute("SELECT 1 FROM pragma_table_info('item_catalog') WHERE name='source_revision_override'").fetchone():
        return
    package = "app.services.infrastructure.rollout_context.storage"
    if connection.execute("SELECT 1 FROM sqlite_schema WHERE name='context_assembly_ranges'").fetchone():
        # 用原显式条目还原旧结构，不能把新范围和接收证据带回旧版。
        for name, in connection.execute(
            "SELECT name FROM sqlite_schema WHERE type='trigger' AND name GLOB 'invalidate_selection_*'",
        ).fetchall():
            connection.execute(f"DROP TRIGGER {name}")
        original = load_sql(package, "migrations/v63_sqlite_to_v64_sqlite.sql")
        connection.executescript("""
            CREATE TEMP TABLE fixture_members AS SELECT * FROM context_assembly_selections;
            DROP VIEW context_assembly_selections;
            DROP VIEW context_assembly_range_members;
            DROP VIEW context_assembly_explicit_selections;
            DROP TRIGGER release_retired_selection_ranges;
            DROP VIEW IF EXISTS context_assembly_all_ranges;
            DROP TRIGGER IF EXISTS retire_range_root;
            DROP TABLE IF EXISTS context_range_roots;
            DROP TABLE IF EXISTS context_range_segments;
            DROP TABLE context_assembly_ranges;
            DROP INDEX context_assembly_frozen_view;
            DELETE FROM context_assembly_selection_uses;
            ALTER TABLE database_meta DROP COLUMN selection_revision;
            ALTER TABLE model_calls DROP COLUMN provider_received;
        """ + original[original.index("CREATE VIEW context_assembly_selections AS"):] + """
            INSERT INTO context_assembly_selections SELECT * FROM fixture_members;
            DROP TABLE fixture_members;
        """)
    connection.execute("DROP TABLE IF EXISTS derived_outputs")
    # 老库只包含精确草稿与封存记录，复用其原始 DDL 恢复约束。
    plans = load_sql(package, "migrations/assembly/plan_registry.sql").split("CREATE TABLE IF NOT EXISTS context_plan_contributions")[0]
    connection.executescript(
        "ALTER TABLE context_plans RENAME TO current_plans;" + plans
        + load_sql(package, "migrations/v48_sqlite_to_v49_sqlite.sql")
        + "INSERT INTO context_plans SELECT * FROM current_plans; DROP TABLE current_plans;"
    )
    assert connection.execute("SELECT 1 FROM compaction_history_ranges LIMIT 1").fetchone() is None
    index = Path(connection.execute("PRAGMA database_list").fetchone()[2])
    jsonl = index.with_name("rollout.jsonl")
    # 旧版展示摘要由当时的消息正文产生。先按当前原文坐标投影，再改写旧版行。
    connection.executescript("""
        ALTER TABLE messages ADD COLUMN content_length INTEGER;
        ALTER TABLE messages ADD COLUMN content_hash TEXT;
        ALTER TABLE tool_calls ADD COLUMN argument_length INTEGER;
        ALTER TABLE tool_calls ADD COLUMN argument_hash TEXT;
        ALTER TABLE tool_calls ADD COLUMN result_length INTEGER;
        ALTER TABLE tool_calls ADD COLUMN result_hash TEXT;
    """)
    codec = LangChainMessageCodec()
    with jsonl.open("rb") as stream:
        for sequence, offset, length in connection.execute("SELECT message_sequence,jsonl_offset,jsonl_length FROM messages"):
            group = read_message_group(connection, stream, offset=offset, length=length, read_item=RolloutCanonicalReadMixin._read_item_at)
            data = codec.project_message(group)["data"]
            body = canonical_json_bytes(data["content"])
            facts = len(body), sha256(body).hexdigest(), sequence
            connection.execute("UPDATE messages SET content_length=?,content_hash=? WHERE message_sequence=?", facts)
            connection.execute("UPDATE tool_calls SET result_length=?,result_hash=? WHERE result_message_sequence=?", facts)
            for ordinal, call in enumerate(data.get("tool_calls", ())):
                args = canonical_json_bytes(call["args"])
                connection.execute(
                    "UPDATE tool_calls SET argument_length=?,argument_hash=? WHERE assistant_message_sequence=? AND call_index=?",
                    (len(args), sha256(args).hexdigest(), sequence, ordinal),
                )
    connection.executescript("""
        DROP VIEW compaction_history_ranges;
        DROP TABLE compaction_history_lines;
        DROP TABLE compaction_history_range_index;
        DROP INDEX item_catalog_runtime_state_locator;
        DROP INDEX source_selection_revision;
        DROP INDEX resource_payload_revision;
        ALTER TABLE item_catalog RENAME COLUMN source_revision TO source_revision_override;
        ALTER TABLE item_catalog ADD COLUMN content_hash TEXT NOT NULL DEFAULT '';
        ALTER TABLE item_catalog ADD COLUMN source_revision TEXT GENERATED ALWAYS AS (
            COALESCE(source_revision_override,'canonical:'||item_id||':'||content_hash)
        ) VIRTUAL;
    """)
    ddl = load_sql(package, "migrations/v74_sqlite_to_v75_sqlite.sql")
    connection.executescript(
        ddl[ddl.index("CREATE TABLE compaction_history_range_index"):ddl.index("INSERT INTO compaction_history_range_index")]
        + ddl[ddl.index("CREATE VIEW compaction_history_ranges"):ddl.index("INSERT INTO compaction_history_lines")]
        + load_sql(package, "migrations/catalog/runtime_state_locator_index.sql")
    )
    offsets = {}
    legacy = bytearray()
    with jsonl.open("rb") as source:
        for row in source:
            item = json.loads(row)
            item["format_version"] = 4
            digest = item["content_hash"] = content_hash(item["payload_kind"], item["payload"])
            if preserve_jsonl:
                connection.execute("UPDATE item_catalog SET content_hash=? WHERE item_sequence=?", (digest, item["item_sequence"]))
                continue
            encoded = canonical_json_bytes(item) + b"\n"
            old = source.tell() - len(row)
            offsets[old] = len(legacy)
            connection.execute(
                "UPDATE item_catalog SET content_hash=?,jsonl_offset=?,jsonl_length=? WHERE item_sequence=?",
                (digest, len(legacy), len(encoded), item["item_sequence"]),
            )
            legacy.extend(encoded)
    if preserve_jsonl:
        return
    _restore_assembly_v2(connection)
    offsets[jsonl.stat().st_size] = len(legacy)
    jsonl.write_bytes(legacy)
    connection.create_function("old_offset", 1, offsets.__getitem__)
    connection.execute(
        "UPDATE messages SET jsonl_length=old_offset(jsonl_offset+jsonl_length)-old_offset(jsonl_offset),"
        "jsonl_offset=old_offset(jsonl_offset)"
    )
    connection.execute(
        "UPDATE storage_commits SET jsonl_start_offset=old_offset(jsonl_start_offset),"
        "jsonl_end_offset=old_offset(jsonl_end_offset)"
    )
    connection.execute("UPDATE database_meta SET rollout_format_version=4,schema_version=86,committed_jsonl_offset=?", (len(legacy),))
    connection.execute(
        "UPDATE schema_migrations SET to_version=86,migration_name='rollout_sqlite_v86',migration_checksum=?",
        (sha256(b"rollout_sqlite_v86").hexdigest(),),
    )


def restore_rollout_v49(connection: sqlite3.Connection) -> None:
    """以当前成员、正文边界和跳转事实生成旧版文本键结构。"""
    if connection.execute("SELECT 1 FROM sqlite_schema WHERE name='context_view_blocks'").fetchone() is None:
        return

    restore_rollout_v86(connection, preserve_jsonl=True)
    connection.execute("DROP TABLE IF EXISTS item_tool_output_refs")
    if connection.execute("SELECT 1 FROM sqlite_schema WHERE name='checkpoint_channel_bindings'").fetchone():
        connection.executescript("""
            UPDATE execution_queue AS queue SET input_json=json_set(
                queue.input_json, '$.execution_binding', json_object('job_id',execution.job_id,
                'turn_id',execution.turn_id,'admission_idempotency_key',execution.admission_idempotency_key)
            ) FROM executions execution
            WHERE queue.execution_id=execution.execution_id AND execution.execution_origin='turn';
            CREATE TEMP TABLE fixture_channels AS SELECT * FROM checkpoint_channels;
            DROP VIEW checkpoint_channels;
            DROP TABLE checkpoint_channel_bindings;
        """ + load_sql("app.services.infrastructure.rollout_context.storage",
                       "migrations/checkpoint/checkpoint_channels.sql") + """
            INSERT INTO checkpoint_channels SELECT * FROM fixture_channels;
            CREATE INDEX checkpoint_channels_view_index ON checkpoint_channels(context_view_id);
            DROP TABLE fixture_channels;
        """)
    connection.executescript("""
        UPDATE context_membership_blocks SET content_hash='sha256:jcs:v1:'||lower(hex(content_hash));
        DROP INDEX storage_commits_idempotency_index;
        UPDATE storage_commits SET idempotency_value=idempotency_key;
        ALTER TABLE storage_commits DROP COLUMN idempotency_key;
        ALTER TABLE storage_commits RENAME COLUMN idempotency_value TO idempotency_key;
        CREATE INDEX storage_commits_idempotency_index ON storage_commits(commit_kind,subject_id,idempotency_key);
        ALTER TABLE storage_commits ADD COLUMN transaction_id TEXT;
        ALTER TABLE storage_commits ADD COLUMN first_message_sequence INTEGER;
        ALTER TABLE storage_commits ADD COLUMN last_message_sequence INTEGER;
        UPDATE storage_commits SET transaction_id='fixture-commit:'||commit_id,
            first_message_sequence=(SELECT MIN(message_sequence) FROM messages WHERE commit_id=storage_commits.commit_id),
            last_message_sequence=(SELECT MAX(message_sequence) FROM messages WHERE commit_id=storage_commits.commit_id);
        CREATE UNIQUE INDEX fixture_storage_commit_transaction ON storage_commits(transaction_id);
        ALTER TABLE storage_commits ADD COLUMN jsonl_offset_before INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE storage_commits ADD COLUMN jsonl_offset_after INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE storage_commits ADD COLUMN jsonl_fsync_at TEXT;
        ALTER TABLE storage_commits ADD COLUMN committed_at TEXT;
        ALTER TABLE storage_commits ADD COLUMN first_control_sequence INTEGER;
        ALTER TABLE storage_commits ADD COLUMN last_control_sequence INTEGER;
        UPDATE storage_commits SET jsonl_offset_before=jsonl_start_offset, jsonl_offset_after=jsonl_end_offset,
            jsonl_fsync_at=CASE WHEN commit_mode='item_bearing' THEN created_at END, committed_at=created_at;

        DROP INDEX retired_assembly_plan;
        DROP INDEX retired_assembly_creation;
        ALTER TABLE context_assemblies DROP COLUMN retired_plan_creation_key;
        INSERT OR IGNORE INTO control_events(
            control_sequence,control_id,control_kind,entity_type,entity_id,
            branch_id,view_id,checkpoint_id,payload_json,transaction_id,created_at
        )
        SELECT checkpoint.control_sequence,'fixture-checkpoint:'||checkpoint.checkpoint_id,
            'checkpoint_created','checkpoint',checkpoint.checkpoint_id,
            checkpoint.branch_id,checkpoint.view_id,checkpoint.checkpoint_id,
            json_object('message_count',checkpoint.message_count,'context_append_only',
                json(CASE WHEN branch.last_context_rewrite_sequence=checkpoint.control_sequence THEN 'false' ELSE 'true' END)),
            'fixture-checkpoint:'||checkpoint.checkpoint_id,view.created_at
        FROM checkpoints checkpoint JOIN context_views view USING(view_id)
        JOIN branches branch ON branch.branch_id=checkpoint.branch_id;
        ALTER TABLE branches DROP COLUMN last_context_rewrite_sequence;
        DROP INDEX checkpoints_control_sequence;
        DROP INDEX checkpoint_view_namespace_commit;
        ALTER TABLE checkpoints DROP COLUMN control_sequence;
        CREATE INDEX checkpoint_view_namespace_commit ON checkpoints(view_id,checkpoint_ns,commit_id DESC);

        ALTER TABLE executions ADD COLUMN model_plan_binding_json TEXT;
        UPDATE executions SET model_plan_binding_json=plan.binding_json
        FROM execution_model_plan_versions plan WHERE plan.plan_sequence=executions.model_plan_sequence;
        DROP INDEX executions_model_plan;
        ALTER TABLE executions DROP COLUMN model_plan_sequence;
        DROP TABLE execution_model_plan_versions;

        ALTER TABLE checkpoints ADD COLUMN envelope_serializer_name TEXT NOT NULL DEFAULT 'json';
        ALTER TABLE checkpoints ADD COLUMN versions_seen_type TEXT NOT NULL DEFAULT 'json';
        ALTER TABLE checkpoints ADD COLUMN versions_seen_blob BLOB NOT NULL DEFAULT X'7B7D';
        ALTER TABLE checkpoints ADD COLUMN versions_seen_length INTEGER NOT NULL DEFAULT 2;
        ALTER TABLE checkpoints ADD COLUMN versions_seen_hash TEXT NOT NULL DEFAULT '';
        ALTER TABLE checkpoints ADD COLUMN pending_sends_type TEXT NOT NULL DEFAULT 'json';
        ALTER TABLE checkpoints ADD COLUMN pending_sends_blob BLOB NOT NULL DEFAULT X'5B5D';
        ALTER TABLE checkpoints ADD COLUMN pending_sends_length INTEGER NOT NULL DEFAULT 2;
        ALTER TABLE checkpoints ADD COLUMN pending_sends_hash TEXT NOT NULL DEFAULT '';
        ALTER TABLE checkpoints ADD COLUMN submitted_message_ranges_json TEXT NOT NULL DEFAULT '[]';
        ALTER TABLE checkpoints ADD COLUMN runtime_retired INTEGER NOT NULL DEFAULT 1;
        UPDATE checkpoints SET checkpoint_json=runtime.checkpoint_json,metadata_json=runtime.metadata_json,
            versions_seen_type=runtime.versions_seen_type,versions_seen_blob=runtime.versions_seen_blob,
            versions_seen_length=runtime.versions_seen_length,versions_seen_hash=runtime.versions_seen_hash,
            pending_sends_type=runtime.pending_sends_type,pending_sends_blob=runtime.pending_sends_blob,
            pending_sends_length=length(runtime.pending_sends_blob),runtime_retired=0,
            submitted_message_ranges_json=runtime.submitted_message_ranges_json
        FROM checkpoint_runtime runtime WHERE checkpoints.checkpoint_id=runtime.checkpoint_id;
        DROP TABLE checkpoint_runtime;
        CREATE INDEX checkpoints_unretired_runtime ON checkpoints(checkpoint_ns,commit_id)
        WHERE runtime_retired=0 AND status='active' AND checkpoint_kind='normal';

        CREATE TEMP TABLE fixture_checkpoint_sources AS
        SELECT snapshot.*,COALESCE(checkpoint.checkpoint_timestamp,'1970-01-01T00:00:00Z') AS created_at
        FROM checkpoint_context_source_snapshots snapshot LEFT JOIN checkpoints checkpoint USING(checkpoint_id);
        DROP VIEW checkpoint_context_source_entries;
        UPDATE checkpoint_context_source_sets AS sets
        SET state_ids_json=(SELECT json_group_array(json_array(
            description.description_json->>'$[0]',description.description_json->>'$[1]',
            description.description_json->>'$[2]',description.description_json->>'$[3]',
            description.description_json->>'$[4]',description.description_json->>'$[5]',
            description.description_json->>'$[6]',state.selection_json->>'$[0]',description.description_json->>'$[7]',
            state.selection_json->>'$[1]',state.selection_json->>'$[2]',state.selection_json->>'$[3]'
        ) ORDER BY entry.key)
            FROM json_each(sets.state_ids_json) entry CROSS JOIN checkpoint_context_source_states state
            ON state.state_id=entry.value CROSS JOIN checkpoint_context_source_descriptions description USING(description_id));
        ALTER TABLE checkpoint_context_source_sets RENAME COLUMN state_ids_json TO states_json;
        DROP TABLE checkpoint_context_source_states;
        DROP TABLE checkpoint_context_source_descriptions;
        DROP VIEW checkpoint_context_source_snapshots;
        DROP TABLE checkpoint_context_source_uses;
        DROP TABLE checkpoint_context_source_versions;
        CREATE TABLE checkpoint_context_source_snapshots (
            checkpoint_id TEXT PRIMARY KEY, checkpoint_ns TEXT NOT NULL, session_id TEXT NOT NULL,
            thread_id TEXT NOT NULL, source_count INTEGER NOT NULL, source_assembly_id TEXT,
            created_at TEXT NOT NULL, state_set_id INTEGER REFERENCES checkpoint_context_source_sets(state_set_id)
        );
        INSERT INTO checkpoint_context_source_snapshots
        SELECT checkpoint_id,checkpoint_ns,session_id,thread_id,source_count,source_assembly_id,created_at,state_set_id
        FROM fixture_checkpoint_sources;
        DROP TABLE fixture_checkpoint_sources;
    """)
    migration = load_sql("app.services.infrastructure.rollout_context.storage", "migrations/v44_sqlite_to_v45_sqlite.sql")
    old_entries = next(statement for statement in migration.split(";") if "CREATE VIEW checkpoint_context_source_entries" in statement)
    connection.execute(old_entries)
    assert connection.execute("SELECT 1 FROM compaction_history_ranges LIMIT 1").fetchone() is None
    restore_flat_seal_relations(connection)
    # v72 之前带预检坐标的提交同时携带原封存身份，按已还原的旧清单恢复 JCS 回执。
    for commit_id, raw, session, thread, assembly, plan_hash, request_hash in connection.execute(
        "SELECT c.commit_id,c.metadata_json,a.session_id,a.thread_id,a.assembly_id,a.plan_hash,a.request_hash "
        "FROM storage_commits c JOIN context_assemblies a ON c.subject_id=a.assembly_id "
        "WHERE c.commit_kind='assembly_sealed' AND json_type(c.metadata_json,'$.provider_preflight_tail') IS NOT NULL"
    ).fetchall():
        metadata = json.loads(raw)
        metadata.update(session_id=session, thread_id=thread, assembly_id=assembly,
                        plan_hash=plan_hash, request_hash=request_hash)
        connection.execute("UPDATE storage_commits SET metadata_json=? WHERE commit_id=?",
                           (canonical_json_bytes(metadata).decode(), commit_id))
    connection.executescript("""
        DROP VIEW compaction_history_ranges;
        DROP TABLE compaction_history_lines;
        DROP TABLE compaction_history_range_index;
        DROP INDEX item_catalog_runtime_state_locator;
        ALTER TABLE item_catalog ADD COLUMN fixture_source_revision TEXT;
        UPDATE item_catalog SET fixture_source_revision=CASE
            WHEN (SELECT rollout_format_version FROM database_meta)=4 THEN source_revision
            ELSE source_revision_override END;
        ALTER TABLE item_catalog DROP COLUMN source_revision;
        ALTER TABLE item_catalog DROP COLUMN source_revision_override;
        ALTER TABLE item_catalog RENAME COLUMN fixture_source_revision TO source_revision;
        ALTER TABLE control_events ADD COLUMN previous_event_hash TEXT;
        ALTER TABLE control_events ADD COLUMN event_hash TEXT NOT NULL DEFAULT '';
    """ + COMPACTION_CANDIDATES_SCHEMA_SQL)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(model_calls)")}
    if "context_notice_projection" in columns:
        connection.execute("DROP INDEX model_calls_context_notices")
        connection.execute("ALTER TABLE model_calls DROP COLUMN context_notice_projection")
    connection.executescript("""
        CREATE INDEX IF NOT EXISTS context_plan_details_owner_index
        ON context_plan_details(session_id,thread_id,assembly_id);
        CREATE TEMP TABLE fixture_view_turns AS
        SELECT view_id,turn_id,logical_turn_ordinal,user_message_sequence,final_message_sequence,root_input_item_id
        FROM context_view_turns;
        DROP VIEW context_view_turns;
        DROP TRIGGER context_view_turn_set_replaced;
        DROP TRIGGER context_view_turn_set_deleted;
        DROP INDEX context_views_turn_sets;
        ALTER TABLE context_views DROP COLUMN turn_set_sequence;
        DROP VIEW context_view_turn_coordinates;
        DROP TABLE context_turn_set_pages;
        DROP TABLE context_turn_page_coordinates;
        DROP TABLE context_turn_coordinate_pages;
        DROP TABLE context_turn_coordinate_sets;
        CREATE TABLE context_view_turns (
            view_id TEXT NOT NULL,turn_id TEXT NOT NULL,logical_turn_ordinal INTEGER NOT NULL,
            user_message_sequence INTEGER,final_message_sequence INTEGER,root_input_item_id TEXT,
            fork_lineage_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY(view_id,turn_id),UNIQUE(view_id,logical_turn_ordinal)
        );
        CREATE INDEX context_view_turns_turn_index ON context_view_turns(turn_id,view_id);
        INSERT INTO context_view_turns SELECT *,'{}' FROM fixture_view_turns;
        DROP TABLE fixture_view_turns;
        CREATE TEMP TABLE fixture_view_blocks AS SELECT
        view_id,block_ordinal,block_id,rewind_root_headers_json,rewind_root_headers_control_sequence,first_context_ordinal
        FROM context_view_item_blocks;
        CREATE TEMP TABLE fixture_view_text AS
        SELECT view.view_id,block.block_ordinal,'question' AS facet,block.question_ordinal AS first_ordinal
        FROM context_view_blocks block JOIN context_views view ON view.block_set_sequence=block.set_sequence
        WHERE block.question_ordinal IS NOT NULL
        UNION ALL SELECT view.view_id,block.block_ordinal,'summary',block.summary_ordinal
        FROM context_view_blocks block JOIN context_views view ON view.block_set_sequence=block.set_sequence
        WHERE block.summary_ordinal IS NOT NULL
        UNION ALL SELECT view.view_id,block.block_ordinal,'previous_reply',block.previous_reply_ordinal
        FROM context_view_blocks block JOIN context_views view ON view.block_set_sequence=block.set_sequence
        WHERE block.previous_reply_ordinal IS NOT NULL;
        CREATE TEMP TABLE fixture_block_text AS SELECT * FROM context_block_text_bounds;
        DROP TRIGGER context_view_text_final;
        DROP TRIGGER context_block_text_insert;
        DROP VIEW context_view_items;
        DROP VIEW context_view_item_blocks;
        CREATE TEMP TABLE fixture_members AS SELECT * FROM context_membership_item_ids;
        DROP VIEW context_membership_item_ids;
        DROP VIEW context_text_members;
        DROP TABLE context_membership_items;
        DROP VIEW context_view_blocks;
        DROP TRIGGER context_block_page_replaced;
        DROP TRIGGER context_block_page_removed;
        DROP VIEW context_block_set_pages;
        DROP TRIGGER context_block_directory_replaced;
        DROP TRIGGER context_block_directory_removed;
        DROP TABLE context_block_page_refs;
        DROP TABLE context_block_page_entries;
        DROP TABLE context_block_pages;
        DROP TRIGGER context_view_block_set_replaced;
        DROP TRIGGER context_view_block_set_deleted;
        DROP INDEX context_views_block_sets;
        ALTER TABLE context_views DROP COLUMN block_set_sequence;
        DROP TABLE context_block_sets;
        DROP TABLE context_block_directories;
        DROP TABLE context_block_text_bounds;
        CREATE TABLE context_view_jumps (
            view_id TEXT NOT NULL, jump_level INTEGER NOT NULL,
            ancestor_view_id TEXT NOT NULL, ancestor_depth INTEGER NOT NULL,
            PRIMARY KEY(view_id,jump_level)
        );
        INSERT INTO context_view_jumps
        SELECT view_id,0,parent_view_id,1 FROM context_views WHERE parent_view_id IS NOT NULL;
        ALTER TABLE context_views DROP COLUMN lineage_skip_sequence;
        ALTER TABLE context_views DROP COLUMN lineage_depth;
    """)
    level = 0
    while connection.execute(
        "INSERT INTO context_view_jumps "
        "SELECT lower.view_id,lower.jump_level+1,upper.ancestor_view_id,lower.ancestor_depth*2 "
        "FROM context_view_jumps lower JOIN context_view_jumps upper ON upper.view_id=lower.ancestor_view_id "
        "AND upper.jump_level=lower.jump_level WHERE lower.jump_level=?", (level,),
    ).rowcount:
        level += 1
    if connection.execute(
        "SELECT 1 FROM pragma_table_info('checkpoints') WHERE name='runtime_retired'",
    ).fetchone():
        connection.execute("DROP INDEX checkpoints_unretired_runtime")
        connection.execute("ALTER TABLE checkpoints DROP COLUMN runtime_retired")
    package = "app.services.infrastructure.rollout_context.storage"
    if connection.execute(
        "SELECT 1 FROM pragma_table_info('item_projections') WHERE name='is_refusal'",
    ).fetchone():
        connection.execute("ALTER TABLE item_projections RENAME TO fixture_item_projections")
        rollout = load_sql(package, "migrations/rollout.sql")
        for statement in rollout.split(";"):
            if ("CREATE TABLE IF NOT EXISTS item_projections (" in statement
                    or " ON item_projections(" in statement):
                connection.execute(statement)
        rows = connection.execute(
            "SELECT item_sequence,item_id,item_id,semantic_kind,payload_kind,status,turn_id,turn_scope,"
            "message_group_id,wire_role,p.content,p.content_length,p.content_truncated,semantic_kind='reasoning',"
            "semantic_kind='tool_call',p.phase,content_hash,1,created_at,p.updated_at,jsonl_offset,jsonl_length "
            "FROM fixture_item_projections p "
            "JOIN item_catalog USING(item_sequence)",
        )
        index = Path(connection.execute("PRAGMA database_list").fetchone()[2])
        with index.with_name("rollout.jsonl").open("rb") as stream:
            values = []
            for *row, offset, length in rows:
                content = row[10]
                if content == CANONICAL_PROJECTION_BODY:
                    stream.seek(offset)
                    raw = json.loads(stream.read(length))
                    item = convert_v4_envelope(raw) if raw["format_version"] == 4 else CanonicalItemRecord.from_dict(raw)
                    content = canonical_projection_content(item)
                values.append((*row[:10], unpack_projection_text(content), *row[11:]))
        connection.executemany(
            "INSERT INTO item_projections VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", values,
        )
        connection.execute("DROP TABLE fixture_item_projections")
    connection.executescript(load_sql(package, "migrations/views/view_membership.sql"))
    connection.executescript("""
        INSERT INTO context_membership_items SELECT * FROM fixture_members;
        DROP TABLE fixture_members;
        ALTER TABLE context_view_item_blocks ADD COLUMN rewind_root_headers_json TEXT;
        ALTER TABLE context_view_item_blocks ADD COLUMN rewind_root_headers_control_sequence INTEGER;
        ALTER TABLE context_view_item_blocks ADD COLUMN first_context_ordinal INTEGER;
        INSERT INTO context_view_item_blocks SELECT * FROM fixture_view_blocks;
        DROP TABLE fixture_view_blocks;
        CREATE INDEX view_block_context_cutoff
        ON context_view_item_blocks(view_id,first_context_ordinal,block_id)
        WHERE first_context_ordinal IS NOT NULL;
    """)
    triggers = load_sql(package, "migrations/v46_sqlite_to_v47_sqlite.sql")
    connection.executescript("CREATE TRIGGER view_block_bounds_insert" + triggers.split(
        "CREATE TRIGGER view_block_bounds_insert", 1,
    )[1])
    connection.executescript(load_sql(package, "migrations/views/bounded_view_text.sql"))
    connection.executescript("""
        INSERT INTO context_view_text_bounds SELECT * FROM fixture_view_text;
        INSERT INTO context_block_text_bounds SELECT * FROM fixture_block_text;
        DROP TABLE fixture_view_text;
        DROP TABLE fixture_block_text;
        UPDATE database_meta SET schema_version=49;
    """)
    connection.execute(
        "UPDATE schema_migrations SET to_version=49,migration_name='rollout_sqlite_v49',migration_checksum=?",
        (sha256(b"rollout_sqlite_v49").hexdigest(),),
    )


def restore_rollout_v48(connection: sqlite3.Connection) -> None:
    """卸下当前草稿压缩，生成 v48 或更早的迁移输入。"""
    restore_rollout_v49(connection)
    if connection.execute(
        "SELECT 1 FROM pragma_table_info('context_plans') WHERE name='draft_manifest'",
    ).fetchone() is None:
        return
    connection.execute("ALTER TABLE context_plans ADD COLUMN creation_json TEXT NOT NULL DEFAULT ''")
    connection.execute("ALTER TABLE context_plans ADD COLUMN draft_json TEXT NOT NULL DEFAULT ''")
    for session, thread, plan, initial, draft in connection.execute(
        "SELECT session_id,thread_id,plan_id,creation_manifest,draft_manifest FROM context_plans",
    ):
        connection.execute(
            "UPDATE context_plans SET creation_json=?,draft_json=? WHERE session_id=? AND thread_id=? AND plan_id=?",
            (decompress(initial).decode() if initial else "", decompress(draft).decode() if draft else "",
             session, thread, plan),
        )
    connection.execute("ALTER TABLE context_plans DROP COLUMN creation_manifest")
    connection.execute("ALTER TABLE context_plans DROP COLUMN draft_manifest")
    connection.execute("UPDATE database_meta SET schema_version=48")
    connection.execute(
        "UPDATE schema_migrations SET to_version=48,migration_name='rollout_sqlite_v48',migration_checksum=?",
        (sha256(b"rollout_sqlite_v48").hexdigest(),),
    )


def restore_rollout_v47(connection: sqlite3.Connection) -> None:
    """显式迁移装具使用冻结清单还原已退役的重复索引。"""
    restore_rollout_v48(connection)
    if connection.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='assembly_item_refs'",
    ).fetchone():
        return
    columns = (
        "selection_kind", "omission_reason", "loss_json", "source_overlay_epoch",
        "overlay_from_revision", "overlay_to_revision", "overlay_diff_hash", "contribution_ordinal",
    )
    definitions = (
        "TEXT NOT NULL DEFAULT ''", "TEXT", "TEXT NOT NULL DEFAULT '[]'", "INTEGER", "TEXT", "TEXT", "TEXT", "INTEGER",
    )
    for name, definition in zip(columns, definitions, strict=True):
        connection.execute(f"ALTER TABLE context_assembly_selections ADD COLUMN {name} {definition}")
    connection.executescript(ASSEMBLY_REF_SCHEMA_SQL)
    connection.execute(
        "CREATE INDEX context_view_turns_ordinal_index ON context_view_turns(view_id,logical_turn_ordinal)",
    )
    for assembly, raw in connection.execute("SELECT assembly_id,snapshot_json FROM context_assemblies"):
        manifest = content_dag_through_v56.read_snapshot_manifest(raw)
        entries = {(
            entry["ref"]["ref_type"], entry["ref"]["ref_id"], entry["ref"]["thread_id"],
        ): entry for entry in manifest["selection"]}
        for entry in entries.values():
            values = [entry.get(name) for name in columns]
            values[2] = canonical_json_bytes(entry.get("loss", [])).decode()
            connection.execute(
                "UPDATE context_assembly_selections SET " + ",".join(f"{column}=?" for column in columns)
                + " WHERE assembly_id=? AND plan_ordinal=?", (*values, assembly, entry["plan_ordinal"]),
            )
        for ordinal, ref in enumerate(manifest["refs"]):
            entry = entries.get((ref["ref_type"], ref["ref_id"], ref["thread_id"]), {})
            detail = entry.get("detail_ref")
            connection.execute(
                "INSERT INTO assembly_item_refs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (assembly, ordinal, ref["ref_type"], ref["ref_id"], ref["thread_id"],
                 ref.get("semantic_kind"), ref.get("payload_kind"), ref.get("status"),
                 ref.get("content_hash"), ref.get("source_revision"), ref.get("content_length"),
                 canonical_json_bytes(detail).decode() if detail is not None else None,
                 entry.get("contribution_id"), ref["visibility"], ref["protection"], ref["availability"]),
            )
    connection.execute("UPDATE database_meta SET schema_version=47")
    connection.execute(
        "UPDATE schema_migrations SET to_version=47,migration_name='rollout_sqlite_v47',migration_checksum=?",
        (sha256(b"rollout_sqlite_v47").hexdigest(),),
    )


def restore_rollout_v46(connection: sqlite3.Connection) -> None:
    """只在升级 fixture 中重建历史索引和旧文本投影列。"""
    restore_rollout_v47(connection)
    from app.services.infrastructure.rollout_context.storage.schema import (
        MESSAGE_PROJECTIONS_SCHEMA_SQL,
    )

    package = "app.services.infrastructure.rollout_context.storage"
    connection.execute("ALTER TABLE message_projections RENAME TO message_projections_v47_fixture")
    connection.execute(MESSAGE_PROJECTIONS_SCHEMA_SQL)
    connection.execute(
        "INSERT INTO message_projections SELECT flags.message_sequence,substr(projection.content,1,512),"
        "projection.content,length(COALESCE(projection.content,'')),flags.visible_text_truncated,0,0,"
        "flags.has_tool_calls,CASE WHEN flags.has_tool_calls=1 THEN 'tool_request' "
        "WHEN message.role='assistant' THEN 'assistant_text' END,3,message.created_at "
        "FROM message_projections_v47_fixture flags JOIN messages message USING(message_sequence) "
        "LEFT JOIN item_catalog item ON item.jsonl_offset=message.jsonl_offset AND item.jsonl_length=message.jsonl_length "
        "LEFT JOIN item_projections projection USING(item_id)"
    )
    connection.execute("DROP TABLE message_projections_v47_fixture")
    connection.execute("DROP TRIGGER view_block_bounds_insert")
    connection.execute("DROP TRIGGER view_block_bounds_update")
    connection.execute("DROP INDEX view_block_context_cutoff")
    connection.execute("ALTER TABLE context_view_item_blocks DROP COLUMN first_context_ordinal")
    connection.executescript(load_sql(package, "migrations/views/fork_member_bounds.sql"))
    connection.execute("UPDATE database_meta SET schema_version=46")
    connection.execute(
        "UPDATE schema_migrations SET to_version=46,migration_name='rollout_sqlite_v46',migration_checksum=?",
        (sha256(b"rollout_sqlite_v46").hexdigest(),),
    )


def restore_rollout_v45(connection: sqlite3.Connection) -> None:
    """从真实 seal 生成 v45 清单，供原升级入口读取。"""
    restore_rollout_v46(connection)
    for assembly_id, raw in connection.execute("SELECT assembly_id,snapshot_json FROM context_assemblies"):
        manifest = content_dag_through_v56.read_snapshot_manifest(raw)
        legacy = canonical_json_bytes({**manifest, "_storage_format": "assembly_content_v1"}).decode("utf-8")
        connection.execute("UPDATE context_assemblies SET snapshot_json=? WHERE assembly_id=?", (legacy, assembly_id))
    connection.execute("ALTER TABLE context_assembly_selections DROP COLUMN ref_item_sequence")
    connection.execute("UPDATE database_meta SET schema_version=45")
    connection.execute(
        "UPDATE schema_migrations SET to_version=45,migration_name='rollout_sqlite_v45',migration_checksum=?",
        (sha256(b"rollout_sqlite_v45").hexdigest(),),
    )


def restore_rollout_v44(connection: sqlite3.Connection) -> None:
    """用原建表资产还原 v44，再从现有真实 checkpoint 导出旧表数据。"""
    if "payload" in {row[1] for row in connection.execute("PRAGMA table_info(context_plan_details)")}:
        index = Path(connection.execute("PRAGMA database_list").fetchone()[2])
        for relative, payload in connection.execute(
            "SELECT relative_path,payload FROM context_plan_details WHERE payload IS NOT NULL",
        ):
            target = index.parent / Path(relative).relative_to("rollout")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
        connection.execute("ALTER TABLE context_plan_details DROP COLUMN payload")
    restore_rollout_v45(connection)
    package = "app.services.infrastructure.rollout_context.storage"
    rollout = load_sql(package, "migrations/rollout.sql")
    sources = load_sql(package, "migrations/context_sources/context_source_versions.sql")
    for script, table in ((rollout, "context_view_ranges"), (sources, "checkpoint_context_source_states")):
        ddl = next(statement for statement in script.split(";") if f"CREATE TABLE IF NOT EXISTS {table} (" in statement)
        connection.execute(ddl)
    connection.execute(
        "INSERT INTO context_view_ranges(view_id,range_index,source_kind,start_message_sequence,end_message_sequence) "
        "SELECT DISTINCT channel.context_view_id,entry.key,'messages',"
        "json_extract(entry.value,'$[0]'),json_extract(entry.value,'$[1]') FROM checkpoints checkpoint "
        "JOIN checkpoint_channels channel USING(checkpoint_id),json_each(checkpoint.submitted_message_ranges_json) entry "
        "WHERE channel.channel_name='messages'",
    )
    connection.execute("INSERT INTO checkpoint_context_source_states SELECT * FROM checkpoint_context_source_entries")
    connection.execute("DROP VIEW checkpoint_context_source_entries")
    connection.execute("ALTER TABLE checkpoint_context_source_snapshots DROP COLUMN state_set_id")
    connection.execute("DROP TABLE checkpoint_context_source_sets")
    connection.execute("ALTER TABLE checkpoints DROP COLUMN submitted_message_ranges_json")
    connection.execute("UPDATE database_meta SET schema_version=44")
    connection.execute(
        "UPDATE schema_migrations SET to_version=44,migration_name='rollout_sqlite_v44',migration_checksum=?",
        (sha256(b"rollout_sqlite_v44").hexdigest(),),
    )


def restore_v42_plan_storage(connection: sqlite3.Connection) -> None:
    """为历史迁移装具恢复旧版的两份清单和逐条引用投影。"""
    restore_rollout_v48(connection)
    connection.execute("DROP INDEX context_assemblies_replay_expiry")
    connection.execute("ALTER TABLE context_assemblies DROP COLUMN replay_retired_at")
    connection.executescript("""
        CREATE TABLE context_plan_refs (
            session_id TEXT NOT NULL,
            thread_id TEXT NOT NULL,
            plan_id TEXT NOT NULL,
            ref_thread_id TEXT NOT NULL,
            ref_type TEXT NOT NULL CHECK(ref_type IN ('canonical_item', 'request_only')),
            ref_id TEXT NOT NULL,
            ref_json TEXT NOT NULL,
            PRIMARY KEY(session_id, thread_id, plan_id, ref_type, ref_id, ref_thread_id),
            FOREIGN KEY(session_id, thread_id, plan_id)
                REFERENCES context_plans(session_id, thread_id, plan_id)
        );
        INSERT INTO context_plan_refs
        SELECT p.session_id, p.thread_id, p.plan_id, ref.value->>'thread_id',
               ref.value->>'ref_type', ref.value->>'ref_id', ref.value
        FROM context_plans p, json_each(p.draft_json, '$.refs') ref;
        UPDATE context_plans SET creation_json = draft_json WHERE creation_json = '';
        INSERT OR IGNORE INTO tool_set_snapshots(
            session_id, thread_id, plan_id, tool_set_snapshot_id, assembly_id, source_revision,
            tool_set_schema, tool_set_schema_version, tool_policy_version, content_length, content_hash,
            protection, availability, tool_policy_json, tools_json, created_at
        )
        SELECT p.session_id, p.thread_id, p.plan_id, ref.value->>'ref_id', p.assembly_id,
               ref.value->>'source_revision', ref.value->>'tool_set_schema',
               ref.value->>'tool_set_schema_version', ref.value->>'tool_policy_version',
               ref.value->>'content_length', ref.value->>'content_hash', ref.value->>'protection',
               ref.value->>'availability', ref.value->'tool_policy', ref.value->'tools', p.created_at
        FROM context_plans p, json_each(p.draft_json, '$.tool_set_refs') ref;
    """)


def _remove_thread_steering_schema(connection: sqlite3.Connection) -> None:
    connection.execute("DROP INDEX IF EXISTS executions_unsettled_owner")
    for index in ("execution_queue_dispatch_head", "execution_queue_ordinary_position", "execution_queue_steering_order",
                  "execution_queue_pending_steering", "execution_queue_stopped_steering"):
        connection.execute(f"DROP INDEX IF EXISTS {index}")
    current_columns = {row[1] for row in connection.execute("PRAGMA table_xinfo(execution_queue)")}
    for column in ("composer_root_assembly_id", "dispatch_steering_order", "dispatch_steering", "dispatch_class", "dispatch_phase", "admitted_user",
                   "steering_stopped_by", "composer_source", "steering_is_collaboration", "steering_commit_id"):
        if column in current_columns:
            connection.execute(f"ALTER TABLE execution_queue DROP COLUMN {column}")


def restore_rollout_v82(connection: sqlite3.Connection) -> None:
    restore_rollout_v86(connection)
    _remove_thread_steering_schema(connection)
    connection.execute("ALTER TABLE context_plan_details DROP COLUMN payload")
    connection.execute("DROP TABLE item_tool_output_refs")
    connection.execute("UPDATE database_meta SET schema_version=82")
    connection.execute(
        "UPDATE schema_migrations SET to_version=82,migration_name='rollout_sqlite_v82',migration_checksum=?",
        (sha256(b"rollout_sqlite_v82").hexdigest(),),
    )


def restore_rollout_v42(connection: sqlite3.Connection) -> None:
    restore_rollout_v86(connection)
    restore_rollout_v44(connection)
    restore_v42_plan_storage(connection)
    _remove_thread_steering_schema(connection)
    connection.execute("DROP INDEX item_catalog_created_at_seek")
    connection.execute("ALTER TABLE item_catalog DROP COLUMN created_at_utc_us")
    connection.execute("DROP INDEX execution_queue_pending_result_boundary")
    connection.execute("DROP INDEX execution_queue_pending_result_batch")
    connection.execute("ALTER TABLE execution_queue DROP COLUMN result_boundary_execution_id")
    connection.execute("ALTER TABLE execution_queue DROP COLUMN result_batch")
    connection.execute("DROP INDEX tool_calls_fork_missing_result_item")
    connection.execute("ALTER TABLE tool_calls DROP COLUMN fork_missing_result_item_id")
    connection.execute("UPDATE database_meta SET schema_version=42")
    connection.execute(
        "UPDATE schema_migrations SET to_version=42,migration_name='rollout_sqlite_v42',migration_checksum=?",
        (sha256(b"rollout_sqlite_v42").hexdigest(),),
    )


@pytest.fixture
def registry_db(request, session_bundle_factory):
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    workspace = context.runtime_root_for_node(request.node.nodeid) / "workspace"
    sessions = workspace / ".bkyd" / "sessions"
    session_id = f"ses_{create_uuid_hex()}"
    session_bundle_factory(sessions, session_id)
    saver = RolloutCheckpointSaver(
        sessions,
    )
    accepted = saver.accept_turn(
        session_id,
        thread_id=saver._storage.storage.main_thread_id(session_id), accepted_ingress_id="registry-ingress",
        acceptance_idempotency_key="registry-root",
        job_id="registry-job",
        admission_idempotency_key="registry-admission",
        payload="独立草稿",
        payload_kind="text",
    )
    with saver._storage.storage._connect(
        saver._storage.storage.main_thread_id(session_id), "", session_id=session_id
    ) as owner_connection:
        database_path = owner_connection.execute("PRAGMA database_list").fetchone()[2]
    connection = sqlite3.connect(database_path)
    connection.execute("PRAGMA foreign_keys = ON")
    assert connection.execute(
        "SELECT schema_version, database_state FROM database_meta"
    ).fetchone() == (ROLLOUT_SCHEMA_VERSION, "active")
    try:
        yield saver, session_id, connection, accepted
    finally:
        connection.close()
