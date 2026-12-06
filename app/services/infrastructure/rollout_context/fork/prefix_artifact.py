"""从权威读快照正向写出前缀制品。"""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryFile
from typing import TYPE_CHECKING

from app.core.atomic_fs import native_io_path
from app.core.file_permissions import restrict_private_path_access
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.sqlite_state import load_sql, sqlite_file_uri
from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs
from app.services.infrastructure.rollout_context.assembly.content_store import (
    freeze_snapshot_nodes,
    read_snapshot_manifest,
)
from app.services.infrastructure.rollout_context.fork.copy_items import (
    _copy_selected_jsonl,
    select_view_prefix,
)
from app.services.infrastructure.rollout_context.fork.source_snapshot import (
    PREFIX_CONTROL_NAME,
    ForkRolloutSourceSnapshot,
    ForkSnapshotFile,
    _file_sha256,
    write_rollout_snapshot_manifest,
)
from app.services.infrastructure.rollout_context.runtime.detail_manifest import (
    detail_relative_path,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.store import (
    COLUMNS,
    store_block,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    initialize_rollout_schema,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    validate_commit_boundary,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.primitives import (
        RolloutReadSnapshot,
    )
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )


def capture_prefix_artifact(
    storage: RolloutStorage, snapshot: RolloutReadSnapshot, *, captured_root: Path,
    snapshot_id: str, source_view_id: str, source_checkpoint_id: str | None,
    anchor_item_id: str | None, anchor_mode: str,
) -> ForkRolloutSourceSnapshot:
    connection = snapshot.connection
    root = native_io_path(captured_root)
    stage = root / "rollout"
    root.mkdir(parents=True, exist_ok=False, mode=0o700)
    restrict_private_path_access(root, is_directory=True)
    stage.mkdir(mode=0o700)
    index = stage / "index.sqlite"
    with closing(sqlite3.connect(sqlite_file_uri(index), uri=True)) as destination:
        initialize_rollout_schema(destination, initialize_activation=storage._initialize_activation)
        destination.commit()
    # main 通过 mode=ro 打开并持有同一在线读事务。TEMP 与唯一附加的私有输出可写。
    connection.execute("PRAGMA query_only=OFF")
    connection.execute("ATTACH DATABASE ? AS frozen", (sqlite_file_uri(index) + "?mode=rw",))
    connection.execute("PRAGMA defer_foreign_keys=ON")
    files: list[ForkSnapshotFile] = []

    def write_detail(ref, raw: bytes) -> None:
        relative = detail_relative_path(ref).relative_to("rollout")
        target = stage / relative
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with target.open("xb") as stream:
            stream.write(raw)
        files.append(ForkSnapshotFile(relative.as_posix(), len(raw), hashlib.sha256(raw).hexdigest()))

    with TemporaryFile(dir=root) as spool:
        select_view_prefix(
            storage, connection, stage=native_io_path(snapshot.thread_node / "rollout"),
            source_view_id=source_view_id, source_view_revision=snapshot.manifest.history_view_revision,
            source_checkpoint_id=source_checkpoint_id, anchor_item_id=anchor_item_id, anchor_mode=anchor_mode,
            checkpoint_ns=snapshot.checkpoint_ns, spool=spool, write_detail=write_detail,
        )
        _write_facts(
            connection, view_id=source_view_id, seed_id=source_checkpoint_id, namespace=snapshot.checkpoint_ns,
        )
        _write_memberships(connection)
        try:
            connection.commit()
        except sqlite3.IntegrityError as error:
            error.add_note(f"冻结前缀引用不完整: {connection.execute('PRAGMA frozen.foreign_key_check').fetchmany(8)!r}")
            raise
        connection.execute("DETACH DATABASE frozen")
        with closing(sqlite3.connect(sqlite_file_uri(index), uri=True)) as destination:
            destination.execute("BEGIN IMMEDIATE")
            jsonl_digest = _copy_selected_jsonl(destination, stage, spool=spool)
            offset = validate_commit_boundary(destination, (stage / "rollout.jsonl").stat().st_size)
            destination.commit()
    files.extend((
        ForkSnapshotFile("index.sqlite", index.stat().st_size, _file_sha256(index)),
        ForkSnapshotFile("rollout.jsonl", offset, jsonl_digest),
    ))
    owner = _freeze_control(storage, snapshot)
    encoded = canonical_json_bytes(owner)
    with (root / PREFIX_CONTROL_NAME).open("xb") as stream:
        stream.write(encoded)
    return write_rollout_snapshot_manifest(
        captured_root=captured_root, snapshot_id=snapshot_id,
        source_session_id=snapshot.session_id, source_thread_id=snapshot.thread_id,
        source_files=tuple(sorted(files, key=lambda file: file.relative_path)), committed_offset=offset,
        control_sha256=hashlib.sha256(encoded).hexdigest(), source_lifecycle_generation=owner["generation"],
        selected_prefix=True, seed_checkpoint_id=source_checkpoint_id,
    )


def _freeze_control(storage: RolloutStorage, snapshot: RolloutReadSnapshot) -> dict[str, object]:
    path = storage.fork_paths.session_node(snapshot.session_id) / CONTROL_DATABASE_NAME
    with closing(sqlite3.connect(sqlite_file_uri(path) + "?mode=ro", uri=True)) as connection:
        row = connection.execute(
            "SELECT thread.kind,creation.state,fence.state,fence.generation "
            "FROM thread_catalog thread CROSS JOIN lifecycle_fence fence "
            "LEFT JOIN thread_creation_records creation ON creation.child_thread_id=thread.thread_id "
            "WHERE thread.thread_id=? AND fence.id=1", (snapshot.thread_id,),
        ).fetchone()
    if (row is None or row[0] not in {"main", "child"} or (row[0] == "child" and row[1] != "published")
            or row[2] != "active" or type(row[3]) is not int or row[3] < 1):
        raise ValueError("source-mismatch: 冻结 session-control owner/fence 不一致")
    return {"session_id": snapshot.session_id, "thread_id": snapshot.thread_id,
            "kind": row[0], "publication": row[1], "state": row[2], "generation": row[3]}


def _write_facts(
    connection: sqlite3.Connection, *, view_id: str, seed_id: str | None, namespace: str,
) -> None:
    """从选集主键驱动事实读取。历史 view 的成员只有冻结依赖。"""
    for table in ("turns", "executions", "plans"):
        connection.execute(load_sql(__package__, f"migrations/fork_selected_{table}.sql"))
    connection.execute(load_sql(__package__, "migrations/fork_copy_views.sql"))
    connection.execute("INSERT INTO fork_copy_views(view_id) VALUES (?)", (view_id,))
    for session, thread, raw in connection.execute(
        "SELECT src.session_id,src.thread_id,src.snapshot_json FROM fork_selected_assemblies chosen "
        "CROSS JOIN context_assemblies src USING(assembly_id) WHERE chosen.expand_body<=0",
    ):
        freeze_snapshot_nodes(connection, read_snapshot_manifest(raw), owner=(session, thread), require_body=False)
    connection.execute(
        "INSERT OR IGNORE INTO fork_copy_views(view_id) "
        "SELECT cp.view_id FROM fork_selected_checkpoints chosen JOIN checkpoints cp USING(checkpoint_id) "
        "UNION SELECT ch.context_view_id FROM fork_selected_checkpoints chosen "
        "JOIN checkpoint_channels ch USING(checkpoint_id) WHERE ch.context_view_id IS NOT NULL "
        "UNION SELECT transition.target_view_id FROM fork_selected_transitions chosen "
        "JOIN context_epoch_transitions transition USING(transition_id) "
        "UNION SELECT json_extract(assembly.snapshot_json,'$.active_view_id') "
        "FROM fork_selected_assemblies chosen CROSS JOIN context_assemblies assembly USING(assembly_id) "
        "WHERE chosen.expand_body=1 AND json_type(assembly.snapshot_json,'$.active_view_id')='text'",
    )
    # range 图是历史审计所需的结构引用。仅保留该引用的祖先 metadata，维持原正文选集。
    connection.execute(
        "WITH RECURSIVE lineage(view_id) AS (SELECT view_id FROM fork_copy_views "
        "UNION SELECT view.parent_view_id FROM lineage CROSS JOIN context_views view USING(view_id) "
        "WHERE view.parent_view_id IS NOT NULL "
        "UNION SELECT range.source_view_id FROM lineage CROSS JOIN context_view_ranges range USING(view_id) "
        "WHERE range.source_kind='view') "
        "INSERT OR IGNORE INTO fork_copy_views(view_id,copy_membership) SELECT view_id,0 FROM lineage",
    )
    if connection.execute(
        "SELECT 1 FROM fork_copy_views chosen LEFT JOIN context_views source USING(view_id) "
        "WHERE source.view_id IS NULL LIMIT 1",
    ).fetchone() is not None:
        raise ValueError("source-mismatch: 冻结 view 缺少历史来源")
    connection.execute(load_sql(__package__, "migrations/fork_copy_commits.sql"))
    connection.execute(
        "INSERT OR IGNORE INTO fork_copy_commits SELECT item.commit_id FROM fork_selected_items chosen "
        "JOIN item_catalog item USING(item_id) WHERE item.commit_id IS NOT NULL "
        "UNION SELECT cp.commit_id FROM fork_selected_checkpoints chosen JOIN checkpoints cp USING(checkpoint_id) "
        "JOIN storage_commits bound USING(commit_id) WHERE bound.commit_mode='metadata_only' "
        "UNION SELECT transition.notice_consumption_acceptance_id FROM fork_selected_transitions chosen "
        "JOIN context_epoch_transitions transition USING(transition_id) "
        "WHERE transition.notice_consumption_acceptance_id IS NOT NULL "
        "UNION SELECT steer.accepted_commit_id FROM fork_selected_items chosen "
        "CROSS JOIN execution_steers steer USING(item_id) "
        "UNION SELECT commit_record.commit_id FROM fork_selected_executions chosen "
        "CROSS JOIN storage_commits commit_record ON commit_record.commit_kind='execution_admission' "
        "AND commit_record.subject_id=chosen.execution_id",
    )
    _copy_facts(connection, "database_meta", "main.database_meta src WHERE singleton_id=1")
    _copy_facts(connection, "schema_migrations", "main.schema_migrations src")
    _copy_facts(connection, "checkpoint_namespace_state",
                "main.checkpoint_namespace_state src WHERE checkpoint_ns=?", (namespace,))
    _copy_facts(connection, "branches", "main.branches src WHERE branch_id IN ("
                "SELECT view.branch_id FROM fork_copy_views chosen JOIN context_views view USING(view_id) "
                "UNION SELECT active_branch_id FROM frozen.checkpoint_namespace_state)")
    _copy_facts(connection, "history_namespace_bindings", "main.history_namespace_bindings src")
    for table, key, selection in (
        ("item_catalog", "item_id", "fork_selected_items"),
        ("item_projections", "item_id", "fork_selected_items"),
        ("reasoning_blocks", "item_id", "fork_selected_items"),
        ("item_resource_references", "item_id", "fork_selected_items"),
        ("item_relations", "canonical_item_id", "SELECT item_id canonical_item_id FROM fork_selected_items"),
        ("execution_steers", "item_id", "fork_selected_items"),
        ("turns", "turn_id", "fork_selected_turns"),
        ("turn_acceptances", "turn_id", "fork_selected_turns"),
        ("turn_records", "turn_id", "fork_selected_turns"),
        ("executions", "execution_id", "fork_selected_executions"),
        ("turn_execution_links", "execution_id", "fork_selected_executions"),
        ("model_calls", "model_call_id", "fork_selected_model_calls"),
        ("context_assemblies", "assembly_id", "fork_selected_assemblies"),
        ("assembly_item_refs", "assembly_id", "fork_selected_assemblies"),
        ("context_assembly_contributions", "assembly_id", "fork_selected_assemblies"),
        ("context_assembly_selections", "assembly_id", "fork_selected_assemblies"),
        ("tool_set_snapshots", "assembly_id", "fork_selected_assemblies"),
        ("context_plans", "plan_id", "fork_selected_plans"),
        ("context_plan_refs", "plan_id", "fork_selected_plans"),
        ("context_plan_contributions", "plan_id", "fork_selected_plans"),
        ("context_plan_seal_failures", "plan_id", "fork_selected_plans"),
        ("context_views", "view_id", "fork_copy_views"),
        ("context_view_ranges", "view_id", "fork_copy_views"),
        ("checkpoints", "checkpoint_id", "fork_selected_checkpoints"),
        ("checkpoint_channels", "checkpoint_id", "fork_selected_checkpoints"),
        ("pending_writes", "checkpoint_id", "fork_selected_checkpoints"),
        ("context_plan_details", "detail_ref", "fork_selected_details"),
        ("context_epoch_transitions", "transition_id", "fork_selected_transitions"),
        ("storage_commits", "commit_id", "fork_copy_commits"),
    ):
        relation = f"({selection})" if selection.startswith("SELECT ") else selection
        _copy_facts(connection, table, f"{relation} chosen CROSS JOIN main.{table} src "
                    f"ON src.{key}=chosen.{key} WHERE chosen.{key} IS NOT NULL")
    # 无新 Item 的 checkpoint 只引用源库当时的提交水位，可能碰巧落在未入选的补充正文上。
    # 前缀库将这个物理水位投影到最近的保留提交；不读入正文，也不制造空的 item-bearing 提交。
    connection.execute(
        "UPDATE frozen.checkpoints SET commit_id=(SELECT MAX(bound.commit_id) FROM frozen.storage_commits bound "
        "WHERE bound.commit_id<=checkpoints.commit_id) WHERE NOT EXISTS "
        "(SELECT 1 FROM frozen.storage_commits bound WHERE bound.commit_id=checkpoints.commit_id)",
    )
    # 封存 contribution 与可继续组装的 registry 是不同记录。
    # 从真实封存引用定位 registry 及 overlay，避免导入源 Thread 后续注册的规则。
    _copy_facts(connection, "source_overlays",
                "(SELECT DISTINCT json_extract(binding_manifest_json,'$.source_binding.overlay_id') overlay_id "
                "FROM frozen.context_assembly_contributions WHERE overlay_id IS NOT NULL) chosen "
                "CROSS JOIN main.source_overlays src USING(overlay_id)")
    _copy_facts(connection, "context_contributions",
                "(SELECT contribution_id FROM frozen.context_assembly_contributions "
                "UNION SELECT registry.contribution_id FROM frozen.source_overlays overlay "
                "CROSS JOIN main.context_contributions registry ON "
                "json_extract(registry.binding_manifest_json,'$.source_binding.overlay_id')=overlay.overlay_id) chosen "
                "CROSS JOIN main.context_contributions src USING(contribution_id)")
    for table in ("checkpoint_context_source_snapshots", "checkpoint_context_source_states"):
        _copy_facts(connection, table, "(SELECT checkpoint_id FROM fork_selected_checkpoints UNION "
                    "SELECT checkpoint_id FROM fork_selected_source_checkpoints) chosen "
                    f"CROSS JOIN main.{table} src USING(checkpoint_id)")
    for table in ("resource_activation_bindings", "resource_activation_snapshots"):
        _copy_facts(connection, table, "fork_selected_activations chosen "
                    f"CROSS JOIN main.{table} src USING(session_id,thread_id,activation_snapshot_id)")
    _copy_facts(connection, "resource_activation_assembly_bindings",
                "fork_selected_assemblies assembly CROSS JOIN main.resource_activation_assembly_bindings src "
                "USING(assembly_id) WHERE EXISTS (SELECT 1 FROM fork_selected_activations activation "
                "WHERE activation.session_id=src.session_id AND activation.thread_id=src.thread_id "
                "AND activation.activation_snapshot_id=src.activation_snapshot_id)")
    _copy_facts(connection, "messages", "frozen.item_catalog item "
                "CROSS JOIN main.messages src USING(jsonl_offset,jsonl_length)")
    for table, column in (("message_projections", "message_sequence"), ("tool_calls", "assistant_message_sequence")):
        _copy_facts(connection, table, "frozen.messages message "
                    f"CROSS JOIN main.{table} src ON src.{column}=message.message_sequence")
    _copy_facts(connection, "context_view_turns", "fork_copy_views view "
                "CROSS JOIN main.context_view_turns src USING(view_id) "
                "WHERE view.copy_membership=1 AND src.turn_id IN (SELECT turn_id FROM fork_selected_turns) "
                "AND src.root_input_item_id IN (SELECT item_id FROM fork_selected_items)")
    _copy_facts(connection, "context_view_jumps", "fork_copy_views view "
                "CROSS JOIN main.context_view_jumps src USING(view_id) "
                "WHERE src.ancestor_view_id IN (SELECT view_id FROM fork_copy_views)")
    # 继承冻结摘要的原文行坐标。只有已选的正文支撑才携带可读取的行定位。
    _copy_facts(connection, "compaction_history_ranges",
                "(SELECT DISTINCT history.rowid FROM frozen.item_catalog item "
                "CROSS JOIN frozen.item_relations relation ON relation.canonical_item_id=item.item_id "
                "CROSS JOIN main.compaction_history_ranges history ON history.checkpoint_ns=? "
                "AND history.item_id=json_extract(relation.target_ref,'$.target_id') "
                "WHERE item.semantic_kind='compaction_summary' AND relation.relation='derived_from' "
                "AND json_extract(relation.target_ref,'$.target_kind')='canonical_item' "
                "AND json_extract(history.ref_json,'$.session_id')=json_extract(relation.target_ref,'$.target_session_id') "
                "AND json_extract(history.ref_json,'$.thread_id')=json_extract(relation.target_ref,'$.target_thread_id')) chosen "
                "CROSS JOIN main.compaction_history_ranges src ON src.rowid=chosen.rowid", (namespace,))
    _copy_facts(connection, "compaction_history_lines",
                "frozen.compaction_history_ranges history CROSS JOIN frozen.item_catalog item "
                "USING(item_id,source_revision) CROSS JOIN main.compaction_history_lines src "
                "USING(checkpoint_ns,item_id,source_revision)")
    _copy_facts(connection, "control_events",
                "(SELECT DISTINCT control_sequence FROM frozen.context_views WHERE control_sequence IS NOT NULL "
                "UNION SELECT transition.control_sequence FROM frozen.context_epoch_transitions transition "
                "WHERE transition.control_sequence IS NOT NULL "
                "UNION SELECT adopted_control_sequence FROM frozen.compaction_history_ranges) chosen "
                "CROSS JOIN main.control_events src USING(control_sequence)")
    _copy_facts(connection, "checkpoint_state_values",
                "(SELECT DISTINCT value_id FROM frozen.checkpoint_channels WHERE value_id IS NOT NULL) chosen "
                "CROSS JOIN main.checkpoint_state_values src USING(value_id)")
    _copy_facts(connection, "assembly_content_nodes", "fork_selected_nodes chosen "
                "CROSS JOIN main.assembly_content_nodes src USING(session_id,thread_id,node_id)")
    connection.execute(
        "CREATE TABLE frozen.fork_selected_items AS SELECT item_id,visible_ordinal,spool_offset FROM temp.fork_selected_items",
    )
    connection.execute(
        "CREATE TABLE frozen.fork_visible_messages AS SELECT * FROM temp.fork_visible_messages",
    )
    # 保留 seed 所用的上下文索引；非闭合的 seed 不能被公开为历史 checkpoint。
    if seed_id is not None and connection.execute(
        "SELECT 1 FROM frozen.checkpoints WHERE checkpoint_id=?", (seed_id,),
    ).fetchone() is None:
        raise ValueError("source-mismatch: 冻结 seed checkpoint 缺少必要历史依赖")


def _copy_facts(connection: sqlite3.Connection, table: str, relation: str, parameters: tuple = ()) -> None:
    # 经升级的来源可能与新建库列顺序不同。只复制目标现行 schema 声明的列。
    columns = tuple(row[1] for row in connection.execute(f"PRAGMA frozen.table_info({table})"))
    if table in {"context_assemblies", "model_calls"}:
        # 两个 owner 以 rowid 判定封存顺序。临时选集主键无顺序语义。
        columns = ("rowid", *columns)
    connection.execute(
        f"INSERT INTO frozen.{table}({','.join(columns)}) SELECT "
        f"{','.join(f'src.{name}' for name in columns)} FROM {relation}",
        parameters,
    )


def _write_memberships(connection: sqlite3.Connection) -> None:
    refs = connection.execute(
        "WITH blocks AS MATERIALIZED (SELECT DISTINCT member.block_id FROM fork_selected_items chosen "
        "CROSS JOIN context_membership_items member USING(item_id)) "
        "SELECT blocks.block_id,refs.view_id,refs.block_ordinal FROM blocks CROSS JOIN fork_copy_views view "
        "CROSS JOIN context_view_item_blocks refs ON refs.block_id=blocks.block_id AND refs.view_id=view.view_id "
        "WHERE view.copy_membership=1 ORDER BY blocks.block_id",
    )
    for block_id, view_refs in groupby(refs, key=lambda row: row[0]):
        rows = connection.execute(
            f"SELECT {','.join('member.' + name for name in COLUMNS.split(','))},chosen.item_id IS NOT NULL "
            "FROM context_membership_items member LEFT JOIN fork_selected_items chosen USING(item_id) "
            "WHERE member.block_id=? ORDER BY member.member_index", (block_id,),
        ).fetchall()
        digest = connection.execute(
            "SELECT content_hash FROM context_membership_blocks WHERE block_id=?", (block_id,),
        ).fetchone()
        if digest is None or sha256_jcs([list(row[:-1]) for row in rows]) != digest[0]:
            raise ValueError(f"source-mismatch: 冻结 view member block hash 不一致: {block_id}")
        frozen_block = store_block(connection, [row[:-1] for row in rows if row[-1]], database="frozen")
        connection.executemany(
            "INSERT INTO frozen.context_view_item_blocks(view_id,block_ordinal,block_id) VALUES (?,?,?)",
            ((view_id, ordinal, frozen_block) for _, view_id, ordinal in view_refs),
        )
