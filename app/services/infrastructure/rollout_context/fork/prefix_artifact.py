"""从权威读快照正向写出前缀制品。"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from collections import defaultdict
from collections.abc import Callable
from contextlib import closing
from functools import lru_cache
from itertools import groupby
from pathlib import Path
from typing import TYPE_CHECKING

from app.core.filesystem import native_io_path, restrict_private_path_access
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.sqlite_state import load_sql, sqlite_file_uri
from app.domain.itemized.hashing import canonical_json_bytes
from app.domain.session_catalog import SharedForkSegment
from app.services.infrastructure.rollout_context.fork.copy_items import (
    ReadInheritedItems,
    _copy_selected_jsonl,
    retire_prefix_replays,
    select_view_prefix,
)
from app.services.infrastructure.rollout_context.fork.source_snapshot import (
    EXPORT_ROLLOUT_SOURCES,
    PREFIX_CONTROL_NAME,
    ForkRolloutSourceSnapshot,
    ForkSnapshotFile,
    _file_sha256,
    capture_tool_outputs,
    write_rollout_snapshot_manifest,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.block_pages import (
    BlockReference,
    page_in_set_sql,
    publish_block_pages,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.store import (
    COLUMNS,
    store_block,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    configure_rollout_pages,
    initialize_rollout_schema,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    validate_commit_boundary,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.checkpoint.fork_source import (
        ForkSourceSelection,
    )
    from app.services.infrastructure.rollout_context.storage.primitives import (
        RolloutReadSnapshot,
    )
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )


def capture_prefix_artifact(
    storage: RolloutStorage, snapshot: RolloutReadSnapshot, *, captured_root: Path,
    snapshot_id: str, selection: ForkSourceSelection,
    add_frozen_prefix: Callable[[Path], tuple[ForkSnapshotFile, ...]] | None = None,
    read_inherited_items: ReadInheritedItems | None = None,
    frozen_segment: SharedForkSegment | None = None,
    source_owner: tuple[str, str] | None = None,
    export_ranges: bool = False,
    direct_to_target: bool = False,
) -> ForkRolloutSourceSnapshot:
    files, offset = _capture_prefix_files(
        storage, snapshot, captured_root=captured_root, selection=selection,
        frozen_segment=frozen_segment, read_inherited_items=read_inherited_items,
        export_source=captured_root / EXPORT_ROLLOUT_SOURCES / "rollout.jsonl" if export_ranges else None,
        direct_to_target=direct_to_target,
    )
    if add_frozen_prefix is not None:
        files += add_frozen_prefix(captured_root / "rollout")
    physical_owner = (snapshot.session_id, snapshot.thread_id)
    session_id, thread_id = source_owner or physical_owner
    owner = _freeze_control(storage, session_id, thread_id)
    encoded = canonical_json_bytes(owner)
    if not direct_to_target:
        with native_io_path(captured_root / PREFIX_CONTROL_NAME).open("xb") as stream:
            stream.write(encoded)
    return write_rollout_snapshot_manifest(
        captured_root=captured_root, snapshot_id=snapshot_id,
        source_session_id=session_id, source_thread_id=thread_id,
        source_files=tuple(sorted(files, key=lambda file: file.relative_path)), committed_offset=offset,
        control_sha256=hashlib.sha256(encoded).hexdigest(), source_lifecycle_generation=owner["generation"],
        selected_prefix=True, seed_checkpoint_id=selection.point.source_checkpoint_id,
        physical_owner=physical_owner if (session_id, thread_id) != physical_owner else None,
        persist=not direct_to_target,
    )


def capture_frozen_segment(
    storage: RolloutStorage, snapshot: RolloutReadSnapshot, *, captured_root: Path,
    selection: ForkSourceSelection, segment: SharedForkSegment,
    read_inherited_items: ReadInheritedItems, export_source: Path | None = None,
) -> tuple[ForkSnapshotFile, ...]:
    files, _ = _capture_prefix_files(
        storage, snapshot, captured_root=captured_root, selection=selection,
        frozen_segment=segment, read_inherited_items=read_inherited_items, export_source=export_source,
    )
    lock = ".rollout.write.lock"
    native_io_path(captured_root / lock).touch(exist_ok=False, mode=0o600)
    return (ForkSnapshotFile(lock, 0, hashlib.sha256(b"").hexdigest()), *(
        ForkSnapshotFile("rollout/" + file.relative_path, file.size_bytes, file.sha256) for file in files
    ))


@lru_cache(maxsize=1)
def _empty_rollout_image(initialize_activation: Callable[[sqlite3.Connection], None]) -> bytes:
    """从当前 schema owner 构建空索引，每个进程复用同一份空白镜像。"""
    with closing(sqlite3.connect(":memory:")) as connection:
        configure_rollout_pages(connection)
        initialize_rollout_schema(connection, initialize_activation=initialize_activation)
        connection.commit()
        return connection.serialize()


def _capture_prefix_files(
    storage: RolloutStorage, snapshot: RolloutReadSnapshot, *, captured_root: Path,
    selection: ForkSourceSelection, frozen_segment: SharedForkSegment | None = None,
    read_inherited_items: ReadInheritedItems | None = None,
    export_source: Path | None = None,
    direct_to_target: bool = False,
) -> tuple[tuple[ForkSnapshotFile, ...], int]:
    connection = snapshot.connection
    point = selection.point
    source_view_id = point.source_view_id
    source_checkpoint_id = point.source_checkpoint_id
    if source_view_id is None:
        raise ValueError("source-mismatch: 前缀制品缺少已解析来源 view")
    root = native_io_path(captured_root)
    stage = root / "rollout"
    if not direct_to_target:
        root.mkdir(parents=True, exist_ok=False, mode=0o700)
        restrict_private_path_access(root, is_directory=True)
    stage.mkdir(mode=0o700)
    index = stage / "index.sqlite"
    with index.open("xb") as stream:
        stream.write(_empty_rollout_image(storage._initialize_activation))
    # main 通过 mode=ro 打开并持有同一在线读事务。TEMP 与唯一附加的私有输出可写。
    connection.execute("PRAGMA query_only=OFF")
    connection.execute("ATTACH DATABASE ? AS frozen", (sqlite_file_uri(index) + "?mode=rw",))
    # 选集写入中断时丢弃未完成输出，回滚日志可留在内存。
    connection.execute("PRAGMA frozen.journal_mode=MEMORY")
    connection.execute("PRAGMA defer_foreign_keys=ON")
    files: list[ForkSnapshotFile] = []
    source_rollout = snapshot.thread_node / "rollout"
    original_jsonl = native_io_path(source_rollout / "rollout.jsonl")
    if export_source is not None:
        # 硬链接保留确切 inode；后续 append 和删除源目录都不会改变冻结字节区间。
        if original_jsonl.is_symlink() or not original_jsonl.is_file():
            raise ValueError("source-mismatch: 来源 rollout JSONL 不是普通文件")
        pin = native_io_path(export_source)
        pin.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.link(original_jsonl, pin)
    select_view_prefix(
        storage, connection, source_jsonl=original_jsonl,
        source_view_id=source_view_id, context_cutoff=selection.context_cutoff,
        source_checkpoint_id=source_checkpoint_id, anchor_item_id=point.anchor_item_id,
        checkpoint_ns=snapshot.checkpoint_ns,
        commit_cutoff=frozen_segment.commit_cutoff if frozen_segment is not None else None,
        read_inherited_items=read_inherited_items,
    )
    _write_facts(
        connection, view_id=source_view_id, seed_id=source_checkpoint_id, namespace=snapshot.checkpoint_ns,
    )
    # 冻结制品的派生索引使用选中的真实载体，源索引和 canonical 正文保持原样。
    rebound = connection.executemany(
        "UPDATE frozen.tool_calls SET result_message_sequence=result.message_sequence, "
        "completed_at=result.created_at "
        "FROM frozen.messages AS result WHERE result.message_sequence=? AND result.role='tool' "
        "AND assistant_message_sequence=? AND tool_call_id=?",
        ((result, assistant, call_id) for assistant, call_id, result in selection.tool_result_bindings),
    )
    if rebound.rowcount != len(selection.tool_result_bindings):
        raise ValueError("source-mismatch: 冻结前缀缺少经验证的工具结果")
    omissions = connection.executemany(
        "UPDATE frozen.tool_calls SET fork_missing_result_item_id=?, result_message_sequence=NULL, "
        "completed_at=NULL,status='pending',summary_text=tool_name || ' (pending)' "
        "WHERE assistant_message_sequence=? AND tool_call_id=? AND EXISTS ("
        "SELECT 1 FROM fork_selected_items WHERE item_id=? AND visible_ordinal IS NOT NULL)",
        ((result.call_item_id, result.assistant_sequence, result.stored_call_id, result.call_item_id)
         for result in selection.missing_tool_results),
    )
    if omissions.rowcount != len(selection.missing_tool_results):
        raise ValueError("source-mismatch: 冻结前缀缺少经验证的工具调用")
    # 仅作审计的声明也可能指向已裁掉的后缀结果。目标会继续分配消息序号，
    # 必须在冻结时解除这些引用，避免后来写入的消息占用同一序号。
    connection.execute(
        "UPDATE frozen.tool_calls AS call SET result_message_sequence=NULL, "
        "completed_at=NULL, status='pending', summary_text=tool_name || ' (pending)' "
        "WHERE call.result_message_sequence IS NOT NULL AND NOT EXISTS ("
        "SELECT 1 FROM frozen.messages result WHERE result.message_sequence=call.result_message_sequence)",
    )
    _write_memberships(connection)
    _preserve_clipped_selections(connection)
    files.extend(capture_tool_outputs(
        connection, table="frozen",
        source_session_id=snapshot.session_id, workspace_id=storage.workspace_id,
        session_node=None if snapshot.frozen_copy else storage.fork_paths.session_node(snapshot.session_id),
        source_rollout=source_rollout, destination=stage,
    ))
    # 选集、制品索引及它指向的 JSONL 坐标在同一次私有事务中生成。
    emitted_size = _copy_selected_jsonl(
        connection, stage, source=original_jsonl, database="frozen",
        export_ranges=export_source is not None,
    )
    try:
        connection.commit()
    except sqlite3.IntegrityError as error:
        error.add_note(f"冻结前缀引用不完整: {connection.execute('PRAGMA frozen.foreign_key_check').fetchmany(8)!r}")
        raise
    # 提交后直接在已附加的目标库核对边界，避免重新打开并解析整个索引。
    size = emitted_size if export_source is not None else (stage / "rollout.jsonl").stat().st_size
    offset = validate_commit_boundary(connection, size, database="frozen")
    connection.execute("DETACH DATABASE frozen")
    files.extend((
        ForkSnapshotFile("index.sqlite", index.stat().st_size, None if direct_to_target else _file_sha256(index)),
        ForkSnapshotFile("rollout.jsonl", emitted_size, None),
    ))
    if offset != emitted_size:
        raise ValueError("source-mismatch: 目标 JSONL 与冻结提交边界不一致")
    return tuple(files), offset


def _freeze_control(storage: RolloutStorage, session_id: str, thread_id: str) -> dict[str, object]:
    path = storage.fork_paths.session_node(session_id) / CONTROL_DATABASE_NAME
    with closing(sqlite3.connect(sqlite_file_uri(path) + "?mode=ro", uri=True)) as connection:
        row = connection.execute(
            "SELECT thread.kind,creation.state,fence.state,fence.generation "
            "FROM thread_catalog thread CROSS JOIN lifecycle_fence fence "
            "LEFT JOIN thread_creation_records creation ON creation.child_thread_id=thread.thread_id "
            "WHERE thread.thread_id=? AND fence.id=1", (thread_id,),
        ).fetchone()
    if (row is None or row[0] not in {"main", "child"} or (row[0] == "child" and row[1] != "published")
            or row[2] != "active" or type(row[3]) is not int or row[3] < 1):
        raise ValueError("source-mismatch: 冻结 session-control owner/fence 不一致")
    return {"session_id": session_id, "thread_id": thread_id,
            "kind": row[0], "publication": row[1], "state": row[2], "generation": row[3]}


def _write_facts(
    connection: sqlite3.Connection, *, view_id: str, seed_id: str | None, namespace: str,
) -> None:
    """从选集主键驱动事实读取。历史 view 的成员只有冻结依赖。"""
    for table in ("turns", "executions", "plans"):
        connection.execute(load_sql(__package__, f"migrations/fork_selected_{table}.sql"))
    connection.execute(load_sql(__package__, "migrations/fork_copy_views.sql"))
    connection.execute("INSERT INTO fork_copy_views(view_id) VALUES (?)", (view_id,))
    connection.execute(
        "INSERT OR IGNORE INTO fork_copy_views(view_id) "
        "SELECT cp.view_id FROM fork_selected_checkpoints chosen JOIN checkpoints cp USING(checkpoint_id) "
        "UNION SELECT ch.context_view_id FROM fork_selected_checkpoints chosen "
        "JOIN checkpoint_channels ch USING(checkpoint_id) WHERE ch.context_view_id IS NOT NULL "
        "UNION SELECT transition.target_view_id FROM fork_selected_transitions chosen "
        "JOIN context_epoch_transitions transition USING(transition_id) "
        "UNION SELECT assembly.snapshot_view_id "
        "FROM fork_selected_assemblies chosen CROSS JOIN context_assemblies assembly USING(assembly_id) "
        "WHERE chosen.expand_body=1 AND assembly.snapshot_view_id IS NOT NULL",
    )
    # 仅保留真实父边的祖先 metadata，维持原正文选集与跳转索引。
    connection.execute(
        "WITH RECURSIVE lineage(view_id) AS (SELECT view_id FROM fork_copy_views "
        "UNION SELECT view.parent_view_id FROM lineage CROSS JOIN context_views view USING(view_id) "
        "WHERE view.parent_view_id IS NOT NULL) "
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
        "CROSS JOIN item_catalog item USING(item_id) WHERE item.commit_id IS NOT NULL "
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
        ("reasoning_blocks", "item_id", "fork_selected_items"),
        ("item_resource_references", "item_id", "fork_selected_items"),
        ("item_tool_output_refs", "item_id", "fork_selected_items"),
        ("canonical_item_relations", "item_sequence", "SELECT item_sequence FROM frozen.item_catalog"),
        ("execution_steers", "item_id", "fork_selected_items"),
        ("turns", "turn_id", "fork_selected_turns"),
        ("turn_acceptances", "turn_id", "fork_selected_turns"),
        ("turn_records", "turn_id", "fork_selected_turns"),
        ("executions", "execution_id", "fork_selected_executions"),
        ("turn_execution_links", "execution_id", "fork_selected_executions"),
        ("model_calls", "model_call_id", "fork_selected_model_calls"),
        ("context_assemblies", "assembly_id", "fork_selected_assemblies"),
        ("context_assembly_contribution_uses", "seal_sequence", "SELECT seal_sequence FROM frozen.context_assemblies"),
        ("context_assembly_selection_uses", "seal_sequence", "SELECT seal_sequence FROM frozen.context_assemblies"),
        ("context_assembly_ranges", "seal_sequence", "SELECT seal_sequence FROM frozen.context_assemblies"),
        ("context_plan_seal_failures", "plan_id", "fork_selected_plans"),
        ("checkpoints", "checkpoint_id", "fork_selected_checkpoints"),
        ("checkpoint_runtime", "checkpoint_id", "fork_selected_checkpoints"),
        ("pending_writes", "checkpoint_id", "fork_selected_checkpoints"),
        ("context_plan_details", "detail_ref", "fork_selected_details"),
        ("context_epoch_transitions", "transition_id", "fork_selected_transitions"),
        ("storage_commits", "commit_id", "fork_copy_commits"),
    ):
        relation = f"({selection})" if selection.startswith("SELECT ") else selection
        projections = None
        if table == "context_assemblies":
            projections = {"activation_snapshot_id": "CASE WHEN chosen.expand_body=1 THEN src.activation_snapshot_id END"}
        # Fork 可裁剪任意旧选段。只把目标实际引用的范围展开到其私有目录。
        source = "context_assembly_all_ranges" if table == "context_assembly_ranges" else table
        _copy_facts(connection, table, f"{relation} chosen CROSS JOIN main.{source} src "
                    f"ON src.{key}=chosen.{key} WHERE chosen.{key} IS NOT NULL", projections=projections)
    _copy_facts(connection, "checkpoint_channel_bindings",
                "frozen.checkpoints chosen CROSS JOIN main.checkpoint_channel_bindings src "
                "ON src.checkpoint_sequence=chosen.control_sequence")
    _copy_facts(connection, "canonical_relation_owners",
                "(SELECT DISTINCT target_owner_id FROM frozen.canonical_item_relations "
                "WHERE target_owner_id IS NOT NULL) chosen "
                "CROSS JOIN main.canonical_relation_owners src ON src.owner_id=chosen.target_owner_id")
    _copy_facts(connection, "execution_model_plan_versions",
                "(SELECT DISTINCT model_plan_sequence FROM frozen.executions "
                "WHERE model_plan_sequence IS NOT NULL) chosen "
                "CROSS JOIN main.execution_model_plan_versions src ON src.plan_sequence=chosen.model_plan_sequence")
    # 仅冻结依赖正文的 view 引用坐标；同一来源选集只裁剪一次。
    _copy_facts(connection, "context_turn_coordinate_sets",
                "(SELECT DISTINCT src.turn_set_sequence FROM fork_copy_views chosen "
                "CROSS JOIN main.context_views src USING(view_id) WHERE chosen.copy_membership=1 "
                "AND src.turn_set_sequence IS NOT NULL) selected "
                "CROSS JOIN main.context_turn_coordinate_sets src ON src.set_sequence=selected.turn_set_sequence",
                projections={"content_hash": "NULL"})
    _copy_facts(connection, "context_block_sets",
                "(SELECT DISTINCT src.block_set_sequence FROM fork_copy_views chosen "
                "CROSS JOIN main.context_views src USING(view_id) WHERE chosen.copy_membership=1 "
                "AND src.block_set_sequence IS NOT NULL) selected "
                "CROSS JOIN main.context_block_sets src ON src.set_sequence=selected.block_set_sequence",
                projections={"directory_id": "NULL", "prefix_end": "0"})
    _copy_facts(connection, "context_views", "fork_copy_views chosen CROSS JOIN main.context_views src USING(view_id)",
                projections={field: f"CASE WHEN chosen.copy_membership=1 THEN src.{field} END"
                             for field in ("turn_set_sequence", "block_set_sequence")})
    retire_prefix_replays(connection, database="frozen")
    # 只复制仍保留完整请求的草稿。
    _copy_facts(
        connection, "context_plans",
        "frozen.context_assemblies sealed CROSS JOIN main.context_plans src "
        "USING(session_id,thread_id,plan_id,assembly_id) WHERE sealed.replay_retired_at IS NULL",
    )
    _copy_facts(connection, "context_assembly_contribution_keys",
                "(SELECT DISTINCT contribution_key FROM frozen.context_assembly_selection_uses) chosen "
                "CROSS JOIN main.context_assembly_contribution_keys src USING(contribution_key)")
    for role in ("selection", "contribution"):
        _copy_facts(connection, f"context_assembly_{role}_descriptions",
                    f"(SELECT DISTINCT description_id FROM frozen.context_assembly_{role}_uses) chosen "
                    f"CROSS JOIN main.context_assembly_{role}_descriptions src USING(description_id)")
    _copy_facts(connection, "item_projections",
                "frozen.item_catalog chosen CROSS JOIN main.item_projections src USING(item_sequence)")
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
    selected_source_snapshots = (
        "(SELECT checkpoint_id FROM fork_selected_checkpoints UNION "
        "SELECT checkpoint_id FROM fork_selected_source_checkpoints) chosen "
        "CROSS JOIN main.checkpoint_context_source_uses src USING(checkpoint_id)"
    )
    selected_versions = (
        f"(SELECT DISTINCT src.source_version_id FROM {selected_source_snapshots}) chosen "
        "CROSS JOIN main.checkpoint_context_source_versions src USING(source_version_id)"
    )
    _copy_facts(connection, "checkpoint_context_source_sets",
                f"(SELECT DISTINCT src.state_set_id FROM {selected_versions} "
                "WHERE src.state_set_id IS NOT NULL) chosen "
                "CROSS JOIN main.checkpoint_context_source_sets src USING(state_set_id)")
    selected_source_states = (
        "(SELECT DISTINCT entry.value AS state_id FROM frozen.checkpoint_context_source_sets sets "
        "CROSS JOIN json_each(sets.state_ids_json) entry) chosen "
        "CROSS JOIN main.checkpoint_context_source_states src USING(state_id)"
    )
    _copy_facts(connection, "checkpoint_context_source_descriptions",
                f"(SELECT DISTINCT src.description_id FROM {selected_source_states}) chosen "
                "CROSS JOIN main.checkpoint_context_source_descriptions src USING(description_id)")
    _copy_facts(connection, "checkpoint_context_source_states", selected_source_states)
    _copy_facts(connection, "checkpoint_context_source_versions", selected_versions)
    _copy_facts(connection, "checkpoint_context_source_uses", selected_source_snapshots)
    _copy_facts(connection, "resource_activation_snapshot_facts",
                "(SELECT DISTINCT snapshot.facts_id FROM fork_selected_activations chosen "
                "CROSS JOIN main.resource_activation_snapshots snapshot USING(session_id,thread_id,activation_snapshot_id)) chosen "
                "CROSS JOIN main.resource_activation_snapshot_facts src USING(facts_id)")
    # 选集由调用向父执行展开，插入时必须先满足资源快照的父执行约束。
    _copy_facts(connection, "resource_activation_snapshots",
                "fork_selected_activations chosen CROSS JOIN main.resource_activation_snapshots src "
                "USING(session_id,thread_id,activation_snapshot_id) ORDER BY src.parent_execution_snapshot_id IS NOT NULL")
    _copy_facts(connection, "resource_activation_bindings",
                "fork_selected_activations chosen CROSS JOIN main.resource_activation_bindings src "
                "USING(session_id,thread_id,activation_snapshot_id)")
    _copy_facts(connection, "messages", "frozen.item_catalog item "
                "CROSS JOIN main.messages src USING(jsonl_offset,jsonl_length)")
    # 冻结 Turn 的最终正文定位必须指向制品内实际保留的依赖。
    connection.execute(
        "UPDATE frozen.turn_records AS turn SET final_item_id=NULL "
        "WHERE final_item_id IS NOT NULL AND NOT EXISTS "
        "(SELECT 1 FROM frozen.item_catalog item WHERE item.item_id=turn.final_item_id)",
    )
    connection.execute(
        "UPDATE frozen.turns AS turn SET final_message_sequence=NULL,final_message_id=NULL "
        "WHERE final_message_sequence IS NOT NULL AND NOT EXISTS "
        "(SELECT 1 FROM frozen.messages message WHERE message.message_sequence=turn.final_message_sequence)",
    )
    for table, column in (("message_projections", "message_sequence"), ("tool_calls", "assistant_message_sequence")):
        _copy_facts(connection, table, "frozen.messages message "
                    f"CROSS JOIN main.{table} src ON src.{column}=message.message_sequence")
    # 从已选 Turn 点查坐标页；同一页只复制一次，且只携带原制品中选中的坐标。
    _copy_facts(connection, "context_turn_set_pages",
                "(SELECT DISTINCT ref.set_sequence,ref.page_ordinal FROM frozen.turns turn "
                "CROSS JOIN main.context_turn_page_coordinates coordinate USING(turn_ordinal) "
                "CROSS JOIN main.context_turn_set_pages ref USING(page_id) "
                "CROSS JOIN frozen.context_turn_coordinate_sets retained USING(set_sequence) "
                "CROSS JOIN frozen.item_catalog root ON root.item_sequence=coordinate.root_item_sequence) chosen "
                "CROSS JOIN main.context_turn_set_pages src USING(set_sequence,page_ordinal)")
    _copy_facts(connection, "context_turn_coordinate_pages",
                "(SELECT DISTINCT page_id FROM frozen.context_turn_set_pages) selected "
                "CROSS JOIN main.context_turn_coordinate_pages src USING(page_id)",
                projections={"content_key": "NULL"})
    _copy_facts(connection, "context_turn_page_coordinates",
                "frozen.context_turn_coordinate_pages page "
                "CROSS JOIN main.context_turn_page_coordinates src USING(page_id) "
                "WHERE src.turn_ordinal IN (SELECT turn_ordinal FROM frozen.turns) "
                "AND src.root_item_sequence IN (SELECT item_sequence FROM frozen.item_catalog)",
                projections={"final_message_sequence": (
                    "CASE WHEN src.final_message_sequence IN (SELECT message_sequence FROM fork_visible_messages) "
                    "THEN src.final_message_sequence END"
                )})
    # 继承冻结摘要的原文行坐标。只有已选的正文支撑才携带可读取的行定位。
    connection.execute(load_sql(__package__, "migrations/fork_compaction_history_ranges.sql"), (namespace,))
    _copy_facts(connection, "compaction_history_lines",
                "frozen.compaction_history_range_index history CROSS JOIN main.compaction_history_lines src "
                "USING(checkpoint_ns,line_start) WHERE history.item_sequence IS NOT NULL")
    _copy_facts(connection, "control_events",
                "(SELECT DISTINCT control_sequence FROM frozen.context_views WHERE control_sequence IS NOT NULL "
                "UNION SELECT transition.control_sequence FROM frozen.context_epoch_transitions transition "
                "WHERE transition.control_sequence IS NOT NULL "
                "UNION SELECT adopted_control_sequence FROM frozen.compaction_history_range_index) chosen "
                "CROSS JOIN main.control_events src USING(control_sequence)")
    _copy_facts(connection, "checkpoint_state_values",
                "(SELECT DISTINCT value_id FROM frozen.checkpoint_channels WHERE value_id IS NOT NULL) chosen "
                "CROSS JOIN main.checkpoint_state_values src USING(value_id)")
    connection.execute(
        "CREATE TABLE frozen.fork_selected_items AS SELECT item_id,visible_ordinal FROM temp.fork_selected_items",
    )
    connection.execute(
        "CREATE TABLE frozen.fork_visible_messages AS SELECT * FROM temp.fork_visible_messages",
    )
    # 保留 seed 所用的上下文索引；非闭合的 seed 不能被公开为历史 checkpoint。
    if seed_id is not None and connection.execute(
        "SELECT 1 FROM frozen.checkpoints WHERE checkpoint_id=?", (seed_id,),
    ).fetchone() is None:
        raise ValueError("source-mismatch: 冻结 seed checkpoint 缺少必要历史依赖")


def _copy_facts(
    connection: sqlite3.Connection, table: str, relation: str, parameters: tuple = (),
    *, projections: dict[str, str] | None = None,
) -> None:
    # 经升级的来源可能与新建库列顺序不同。只复制目标现行 schema 声明的列。
    columns = tuple(row[1] for row in connection.execute(f"PRAGMA frozen.table_info({table})"))
    if table in {"context_assemblies", "model_calls"}:
        # 两个 owner 以 rowid 判定封存顺序。临时选集主键无顺序语义。
        columns = ("rowid", *columns)
    projections = projections or {}
    expressions = ",".join(projections.get(name, f"src.{name}") for name in columns)
    connection.execute(
        f"INSERT INTO frozen.{table}({','.join(columns)}) SELECT {expressions} FROM {relation}",
        parameters,
    )


def _preserve_clipped_selections(connection: sqlite3.Connection) -> None:
    """压缩前的正文依赖在目标仅供审计。失去选择坐标的范围改存原采用关系，不恢复可见性。"""
    clipped = connection.execute(
        "SELECT a.assembly_id,r.seal_sequence,r.plan_ordinal,r.member_count "
        "FROM frozen.context_assembly_ranges r JOIN frozen.context_assemblies a USING(seal_sequence) "
        "WHERE EXISTS (SELECT 1 FROM main.context_assembly_selections s "
        "JOIN fork_selected_items chosen ON chosen.item_id=s.ref_id "
        "WHERE s.assembly_id=a.assembly_id AND s.plan_ordinal>=r.plan_ordinal "
        "AND s.plan_ordinal<r.plan_ordinal+r.member_count AND chosen.visible_ordinal IS NULL)",
    ).fetchall()
    for assembly, seal, start, count in clipped:
        connection.execute(
            "DELETE FROM frozen.context_assembly_ranges WHERE seal_sequence=? AND plan_ordinal=?", (seal, start),
        )
        connection.execute(
            "INSERT INTO frozen.context_assembly_selections SELECT * FROM main.context_assembly_selections "
            "WHERE assembly_id=? AND plan_ordinal>=? AND plan_ordinal<?", (assembly, start, start + count),
        )
        if connection.execute(
            "SELECT count(*) FROM frozen.context_assembly_selection_uses "
            "WHERE seal_sequence=? AND plan_ordinal>=? AND plan_ordinal<?", (seal, start, start + count),
        ).fetchone() != (count,):
            raise ValueError("source-mismatch: 冻结前缀的封存选择不完整")


def _write_memberships(connection: sqlite3.Connection) -> None:
    # 升级前的展示和恢复 view 可能共用选集。冻结裁剪规则不同，先分开目标选集。
    shared = connection.execute(
        "SELECT block_set_sequence FROM frozen.context_views WHERE block_set_sequence IS NOT NULL "
        "GROUP BY block_set_sequence HAVING MIN(view_kind='checkpoint_messages')<>MAX(view_kind='checkpoint_messages')",
    ).fetchall()
    for (original,) in shared:
        target, = connection.execute("INSERT INTO frozen.context_block_sets DEFAULT VALUES RETURNING set_sequence").fetchone()
        connection.execute(
            "UPDATE frozen.context_views SET block_set_sequence=? WHERE block_set_sequence=? AND view_kind='checkpoint_messages'",
            (target, original),
        )
    refs = connection.execute(
        "WITH blocks AS MATERIALIZED (SELECT DISTINCT member.block_id FROM fork_selected_items chosen "
        "CROSS JOIN context_membership_item_ids member USING(item_id)) "
        "SELECT DISTINCT blocks.block_id,target.block_set_sequence,refs.block_ordinal,target.view_kind='checkpoint_messages' AS recovery "
        "FROM blocks CROSS JOIN frozen.context_views target "
        "CROSS JOIN main.context_views source ON source.view_id=target.view_id "
        "CROSS JOIN main.context_block_page_entries refs ON refs.block_id=blocks.block_id "
        f"WHERE target.block_set_sequence IS NOT NULL AND {page_in_set_sql('refs', 'source.block_set_sequence')} "
        "ORDER BY blocks.block_id,recovery",
    )
    # 选中 Item 直接沿倒排索引取成员，避免同一页内的无关后缀进入读取或整块重验。
    members_by_block = groupby(connection.execute(
        f"SELECT member.block_id,{','.join('member.' + name for name in COLUMNS.split(','))},"
        "chosen.visible_ordinal IS NOT NULL "
        "FROM fork_selected_items chosen CROSS JOIN context_membership_item_ids member USING(item_id) "
        "ORDER BY member.block_id,member.member_index",
    ), key=lambda row: row[0])
    member_block, block_members = next(members_by_block, (None, ()))
    by_set: dict[int, list[BlockReference]] = defaultdict(list)
    for block_id, view_refs in groupby(refs, key=lambda row: row[0]):
        while member_block is not None and member_block < block_id:
            member_block, block_members = next(members_by_block, (None, ()))
        if member_block != block_id:
            raise ValueError("source-mismatch: 冻结 view 块缺少选中的成员")
        rows = list(block_members)
        for recovery, destinations in groupby(view_refs, key=lambda row: row[3]):
            # 历史 checkpoint 的恢复选集保持原坐标。展示视图中的额外依赖只供审计，不能再次选点。
            members = [
                (item_id, logical, visible, kind, selected, context)
                if recovery or in_prefix else (item_id, logical, 0, kind, 0, None)
                for _, item_id, logical, visible, kind, selected, context, in_prefix in rows
            ]
            frozen_block = store_block(connection, members, database="frozen")
            for _, set_sequence, ordinal, _ in destinations:
                by_set[set_sequence].append((ordinal, frozen_block, None, None))
    for set_sequence, references in by_set.items():
        publish_block_pages(connection, set_sequence, sorted(references), database="frozen")
