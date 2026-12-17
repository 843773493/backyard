"""view 前缀与 typed 正文闭包；可见成员和冷读支撑事实分别选择。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Callable, Mapping, Iterable
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Literal

from app.core.filesystem import native_io_path
from app.core.sqlite_state import load_sql
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.dispatch_ref import SealedContextDispatchRef
from app.domain.itemized.epoch.prefix_epoch import ProviderProfileItemFrame
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.identity.refs import ContextRef
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.itemized.serde.assembly import parse_context_selection_entry
from app.domain.itemized.serde.registry import parse_context_ref, parse_contribution
from app.services.infrastructure.rollout_context.assembly.content_store import (
    read_snapshot_seal_lineage,
    read_snapshot_tool_definition_frames,
    restore_snapshot,
)
from app.services.infrastructure.rollout_context.assembly.detail_identity import (
    detail_ref_from_key,
    detail_ref_key,
)
from app.services.infrastructure.rollout_context.assembly.reader import (
    read_committed_assembly_manifest,
)
from app.services.infrastructure.rollout_context.checkpoint.codec.pending_messages import (
    MESSAGE_REFERENCE_SERIALIZER,
    visit_message_write_references,
)
from app.services.infrastructure.rollout_context.checkpoint.durable.message_writes import (
    PendingMessageReferences,
    decode_message_reference,
)
from app.services.infrastructure.rollout_context.checkpoint.durable.writes import (
    _pending_write_row,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.tool_definitions import (
    DefinitionProvenance,
    definition_source_values_from_frames,
)
from app.services.infrastructure.rollout_context.runtime.detail_manifest import (
    detail_relative_path,
)
from app.services.infrastructure.rollout_context.runtime.detail_payload import (
    parse_detail_payload,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    current_scope,
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.catalog.message_revisions import (
    validate_message_revision_source,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.store import (
    EFFECTIVE_PREFIX_SQL,
    dispatched_reminder_anchors,
    prune_members,
)
from app.services.infrastructure.rollout_context.storage.checkpoint_lineage import (
    DeltaHistoryReader,
    delta_recovery_channels,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    _storage_failure,
    _storage_io,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )

_BATCH_SIZE = 256
_BUFFER_SIZE = 1024 * 1024


def _include_discovered_definitions(
    connection: sqlite3.Connection, frames: Iterable[ProviderProfileItemFrame],
) -> None:
    """定义来源的历史依赖只作为 backing 复制，不扩大可见前缀或恢复旧调用。"""
    for value, _revision in definition_source_values_from_frames(frames):
        discovered = value.discovered_from
        references: list[DefinitionProvenance] = [discovered]
        if value.definition is not None:
            references.append(value.definition.provenance)
        for ref in references:
            row = connection.execute(
                "SELECT session_id,thread_id,activation_snapshot_id FROM resource_activation_bindings "
                "WHERE activation_snapshot_id=? AND resource_id=? AND revision=? "
                "AND facet='definition' AND resource_kind='mcp_tool_catalog'",
                (ref.activation_snapshot_id, ref.resource_id, ref.revision),
            ).fetchone()
            if row is None:
                raise ValueError("source-mismatch: 活动定义缺少原冻结资源")
            require_historical_scope(connection, *row[:2])
            connection.execute(
                "INSERT OR IGNORE INTO fork_selected_activations(session_id,thread_id,activation_snapshot_id) VALUES (?,?,?)",
                row,
            )
        call = connection.execute(
            "SELECT assembly_id FROM model_calls WHERE model_call_id=?", (discovered.model_call_id,),
        ).fetchone()
        if call is None or call[0] is None:
            raise ValueError("source-mismatch: 活动定义缺少原发现请求")
        connection.execute(
            "INSERT INTO fork_selected_assemblies(assembly_id,expand_body) VALUES (?,0) "
            "ON CONFLICT(assembly_id) DO UPDATE SET expand_body=MAX(expand_body,0),"
            "visited=CASE WHEN expand_body<0 THEN 0 ELSE visited END", (call[0],),
        )
        connection.execute(
            "INSERT OR IGNORE INTO fork_selected_items(item_id) SELECT item_id FROM item_catalog "
            "WHERE json_extract(projection_manifest_json,'$.projection_identity.model_call_id')=?",
            (discovered.model_call_id,),
        )

def _include_detail(connection: sqlite3.Connection, ref: DetailRef) -> None:
    """只消费领域 owner 已解析的 DetailRef，不解释普通 JSON 正文。"""
    require_historical_scope(connection, ref.session_id, ref.thread_id)
    key = detail_ref_key(ref)
    row = connection.execute(
        "SELECT session_id,thread_id,assembly_id FROM context_plan_details WHERE detail_ref=?", (key,),
    ).fetchone()
    if row != (ref.session_id, ref.thread_id, ref.assembly_id):
        raise ValueError("detail-unavailable: typed 正文依赖缺少精确冻结 manifest")
    connection.execute(
        "INSERT OR IGNORE INTO fork_selected_details(detail_ref) VALUES (?)", (key,),
    )
    connection.execute(
        "INSERT OR IGNORE INTO fork_selected_assemblies(assembly_id) "
        "SELECT assembly_id FROM context_assemblies WHERE assembly_id=?", (ref.assembly_id,),
    )


ReadInheritedItems = Callable[
    [str, str, tuple[str, ...]], Mapping[str, tuple[CanonicalItemRecord, tuple[str, str]]]
]


def _include_context_ref(
    connection: sqlite3.Connection, ref: ContextRef, read_inherited_items: ReadInheritedItems | None,
) -> None:
    require_historical_scope(connection, ref.session_id, ref.thread_id)
    if ref.ref_type == "canonical_item":
        row = connection.execute(
            "SELECT content_hash,payload_length,source_revision,item_sequence "
            "FROM item_catalog WHERE item_id=?", (ref.ref_id,),
        ).fetchone()
        if row is None and read_inherited_items is not None:
            item, _ = read_inherited_items(*current_scope(connection), (ref.ref_id,))[ref.ref_id]
            if ContextRef.canonical_item(item, session_id=ref.session_id, thread_id=ref.thread_id) != ref:
                raise ValueError("source-mismatch: 继承 canonical 正文与封存引用不一致")
            return
        if row != (ref.content_hash, ref.content_length, ref.source_revision, ref.item_sequence):
            raise ValueError("source-mismatch: typed canonical 正文依赖缺失或 manifest 不一致")
        connection.execute(
            "INSERT OR IGNORE INTO fork_selected_items(item_id) VALUES (?)", (ref.ref_id,),
        )
    elif isinstance(ref.source_ref, DetailRef):
        _include_detail(connection, ref.source_ref)


def select_view_prefix(
    storage: RolloutStorage, connection: sqlite3.Connection, *, stage: Path,
    source_view_id: str, anchor_item_id: str | None, context_cutoff: int | None,
    source_checkpoint_id: str | None, checkpoint_ns: str = "",
    spool: BinaryIO | None = None, write_detail: Callable[[DetailRef, bytes], None] | None = None,
    capture_tool_output: Callable[[CanonicalItemRecord], None] | None = None,
    commit_cutoff: int | None = None, read_inherited_items: ReadInheritedItems | None = None,
) -> None:
    """SQLite 去重、防环；只有可见根展开 canonical 正文，封存详情留作 backing。"""
    if anchor_item_id is None:
        empty = connection.execute(
            "SELECT 1 FROM context_view_items WHERE view_id=? AND visible=1 LIMIT 1", (source_view_id,),
        ).fetchone()
        if empty is not None:
            raise ValueError("fork_source_not_completed: source view 没有可复制的安全锚点")
    connection.execute(
        load_sql(__package__, "migrations/fork_selected_items.sql"),
    )
    connection.execute(
        load_sql(__package__, "migrations/fork_selected_assemblies.sql"),
    )
    connection.execute(
        load_sql(__package__, "migrations/fork_selected_details.sql"),
    )
    connection.execute(
        load_sql(__package__, "migrations/fork_selected_model_calls.sql"),
    )
    connection.execute(
        load_sql(__package__, "migrations/fork_selected_source_checkpoints.sql"),
    )
    connection.execute(
        load_sql(__package__, "migrations/fork_selected_activations.sql"),
    )
    connection.execute(
        "INSERT INTO fork_selected_items(item_id,visible_ordinal) "
        f"SELECT prefix.item_id,logical_item_ordinal FROM ({EFFECTIVE_PREFIX_SQL}) prefix "
        "JOIN item_catalog item USING(item_id) WHERE (? IS NULL OR item.commit_id<=?)",
        (source_view_id, context_cutoff, commit_cutoff, commit_cutoff),
    )
    # 独立内部执行的历史输入沿选中视图保留。只有等待被后续 Turn 采用的提醒
    # 需要依派发锚点裁切，内部执行的输入不以曾被普通 Turn 派发为前提。
    reminders = tuple(row[0] for row in connection.execute(
        "SELECT item.item_id FROM fork_selected_items selected CROSS JOIN item_catalog item USING(item_id) "
        "JOIN storage_commits admission ON admission.commit_id=item.commit_id "
        "WHERE item.semantic_kind='runtime_notice' AND item.turn_scope='pending_next_turn' "
        "AND admission.commit_kind<>'execution_admission'",
    ))
    anchors = dispatched_reminder_anchors(connection, source_view_id, reminders)
    for notice_id in reminders:
        anchor = anchors.get(notice_id)
        if anchor is None or connection.execute(
            "SELECT 1 FROM context_view_items root WHERE root.view_id=? AND root.item_id=? AND root.visible=1 "
            "AND (root.context_selected=0 OR EXISTS (SELECT 1 FROM fork_selected_items selected "
            "WHERE selected.item_id=root.item_id))",
            (source_view_id, anchor[0]),
        ).fetchone() is None:
            connection.execute("DELETE FROM fork_selected_items WHERE item_id=?", (notice_id,))
    if anchor_item_id is None and source_checkpoint_id is not None:
        binding = connection.execute(
            "SELECT json_extract(metadata_json,'$.boxteam_execution_binding') "
            "FROM checkpoints WHERE checkpoint_id=?", (source_checkpoint_id,),
        ).fetchone()
        if binding is None or binding[0] is None:
            raise ValueError("source-mismatch: 空上下文缺少精确 internal checkpoint binding")
        frozen = json.loads(binding[0])
        owner = connection.execute(
            "SELECT session_id,thread_id,job_id,admission_idempotency_key,admission_payload_hash "
            "FROM executions WHERE execution_id=? AND execution_origin='internal' "
            "AND turn_id IS NULL AND outcome IN ('completed','completed_empty')",
            (frozen["execution_id"],),
        ).fetchone()
        if owner is None or frozen != {"execution_id": frozen["execution_id"], "job_id": owner[2],
                                      "admission_idempotency_key": owner[3], "admission_payload_hash": owner[4]}:
            raise ValueError("source-mismatch: 空上下文 internal admission 与 checkpoint 不一致")
        require_historical_scope(connection, owner[0], owner[1])
        # metadata-only seed 没有 canonical producer；只展开该冻结 execution 的真实封存正文。
        assemblies = connection.execute(
            "INSERT INTO fork_selected_assemblies(assembly_id,expand_body) "
            "SELECT assembly_id,1 FROM context_assemblies WHERE session_id=? AND thread_id=? "
            "AND execution_id=? AND status='terminal'", (*owner[:2], frozen["execution_id"]),
        )
        if assemblies.rowcount < 1:
            raise ValueError("source-mismatch: 空 internal checkpoint 缺少真实完成的封存 assembly")
    connection.execute(load_sql(__package__, "migrations/fork_selected_transitions.sql"))
    checkpoints_frozen = False
    source_owner = current_scope(connection)
    validated_commits: set[int] = set()
    validated_scopes: set[tuple[str, str]] = set()
    # 精确读取 locator 范围，避免 Python 缓冲把相邻未选中的 JSONL 正文读进来。
    with (stage / "rollout.jsonl").open("rb", buffering=0) as stream:
        while True:
            items = connection.execute(
                "SELECT item.item_id,item.item_sequence,item.jsonl_offset,item.jsonl_length,"
                "selected.visible_ordinal FROM fork_selected_items selected "
                "CROSS JOIN item_catalog item ON item.item_id=selected.item_id "
                "WHERE selected.visited=0 ORDER BY item.item_sequence LIMIT ?", (_BATCH_SIZE,),
            ).fetchall()
            for item_id, sequence, offset, length, visible in items:
                spool_offset = spool.tell() if spool is not None else None

                item = storage._read_item_at(
                    connection, stream, sequence=sequence, offset=offset, length=length,
                    validated_commits=validated_commits, validated_scopes=validated_scopes,
                    capture_bytes=spool.write if spool is not None else None,
                )
                connection.execute(
                    "UPDATE fork_selected_items SET visited=1,spool_offset=? WHERE item_id=?",
                    (spool_offset, item_id),
                )
                if capture_tool_output is not None and item.semantic_kind == "tool_result":
                    capture_tool_output(item)
                if item.wire_role == "tool":
                    # 结果的原声明也是历史配对依赖；即使已被另一 sink 替代，
                    # 仍作为 backing 保留，不能把它重新选入目标可见前缀。
                    connection.execute(
                        "INSERT OR IGNORE INTO fork_selected_items(item_id) "
                        "SELECT item.item_id FROM messages result JOIN tool_calls call "
                        "ON call.result_message_sequence=result.message_sequence "
                        "JOIN messages assistant ON assistant.message_sequence=call.assistant_message_sequence "
                        "JOIN item_catalog item ON item.jsonl_offset=assistant.jsonl_offset "
                        "AND item.jsonl_length=assistant.jsonl_length "
                        "WHERE result.jsonl_offset=? AND result.jsonl_length=?",
                        (offset, length),
                    )
                source = validate_message_revision_source(connection, item)
                if source is not None:
                    connection.execute(
                        "INSERT OR IGNORE INTO fork_selected_items(item_id) VALUES (?)", (source.item_id,),
                    )
                if item.semantic_kind == "compaction_summary":
                    # 历史范围沿摘要链继承。旧摘要只作为回读支撑，不重新成为可见消息。
                    connection.execute(
                        "INSERT OR IGNORE INTO fork_selected_items(item_id) "
                        "SELECT source.item_id FROM canonical_item_relation_targets relation JOIN item_catalog source "
                        "ON source.item_id=relation.target_id "
                        "JOIN executions owner ON owner.execution_id=source.execution_id "
                        "WHERE relation.item_sequence=? AND relation.relation='derived_from' "
                        "AND relation.target_kind='canonical_item' "
                        "AND source.semantic_kind='compaction_summary' AND source.item_sequence<? "
                        "AND owner.session_id=relation.target_session_id "
                        "AND owner.thread_id=relation.target_thread_id",
                        (sequence, sequence),
                    )
                if item.message_group_id is not None:
                    connection.execute(
                        "INSERT OR IGNORE INTO fork_selected_items(item_id) "
                        "SELECT item_id FROM item_catalog WHERE message_group_id=?", (item.message_group_id,),
                    )
                if item.turn_id is not None:
                    # Turn 根是历史身份依赖。最终回复只沿可见选集或实际正文引用进入制品。
                    connection.execute(
                        "INSERT OR IGNORE INTO fork_selected_items(item_id) "
                        "SELECT root_input_item_id FROM turn_records WHERE turn_id=?", (item.turn_id,),
                    )
                connection.execute(
                    "INSERT OR IGNORE INTO fork_selected_assemblies(assembly_id,expand_body) "
                    "SELECT assembly_id,0 FROM execution_steers WHERE item_id=? AND status='applied'",
                    (item_id,),
                )
                call_id = item.projection_identity.model_call_id if item.projection_identity is not None else None
                if call_id is not None:
                    assembly_id = storage._require_canonical_model_call(
                        connection, item_id=item_id, model_call_id=call_id,
                    )
                    connection.execute(
                        "INSERT OR IGNORE INTO fork_selected_model_calls(model_call_id) VALUES (?)", (call_id,),
                    )
                    connection.execute(
                        "INSERT INTO fork_selected_assemblies(assembly_id,expand_body) "
                        "VALUES (?,?) "
                        "ON CONFLICT(assembly_id) DO UPDATE SET expand_body=MAX(expand_body,excluded.expand_body),"
                        "visited=CASE WHEN excluded.expand_body>expand_body THEN 0 ELSE visited END",
                        # 采用的摘要需要派生请求的审计记录，摘要输入不再进入目标正文。
                        (assembly_id, int(visible is not None and item.semantic_kind != "compaction_summary")),
                    )
            assemblies = connection.execute(
                "SELECT selected.assembly_id,selected.expand_body,assembly.detail_ref "
                "FROM fork_selected_assemblies selected LEFT JOIN context_assemblies assembly USING(assembly_id) "
                "WHERE selected.visited=0 LIMIT ?", (_BATCH_SIZE,),
            ).fetchall()
            details = connection.execute(
                "SELECT detail_ref FROM fork_selected_details WHERE visited=0 LIMIT ?", (_BATCH_SIZE,),
            ).fetchall()
            activations = connection.execute(
                "SELECT session_id,thread_id,activation_snapshot_id FROM fork_selected_activations "
                "WHERE visited=0 LIMIT ?", (_BATCH_SIZE,),
            ).fetchall()
            if not items and not assemblies and not details and not activations:
                if checkpoints_frozen:
                    if _include_runtime_states(storage, connection):
                        continue
                    break
                # 先冻结原有前缀允许保留的 checkpoint，再展开 pending 正文依赖。
                # backing item 不能反过来扩大 checkpoint 集合而递归带入锚点之后的历史。
                for table in ("turns", "executions"):
                    connection.execute(load_sql(__package__, f"migrations/fork_selected_{table}.sql"))
                last_commit = connection.execute(
                    "SELECT MAX(commit_id) FROM ("
                    "SELECT item.commit_id FROM fork_selected_items selected CROSS JOIN item_catalog item USING(item_id) "
                    "UNION ALL SELECT commit_id FROM checkpoints WHERE checkpoint_id=?)",
                    (source_checkpoint_id,),
                ).fetchone()[0]
                connection.execute(
                    load_sql(__package__, "migrations/fork_selected_checkpoints.sql"),
                    (source_view_id, last_commit, checkpoint_ns),
                )
                connection.execute(load_sql(__package__, "migrations/drop_fork_selected_turns.sql"))
                connection.execute(load_sql(__package__, "migrations/drop_fork_selected_executions.sql"))
                if source_checkpoint_id is not None:
                    connection.execute(
                        "INSERT INTO fork_selected_checkpoints SELECT ? WHERE NOT EXISTS("
                        "SELECT 1 FROM fork_selected_checkpoints WHERE checkpoint_id=?)",
                        (source_checkpoint_id, source_checkpoint_id),
                    )
                _include_delta_history(connection)
                _include_pending_message_references(storage, connection)
                # 无输出的完成边界没有 ModelCall producer，由已选 checkpoint 的冻结请求引用保留事实。
                connection.execute(
                    "INSERT INTO fork_selected_assemblies(assembly_id,expand_body) "
                    "SELECT DISTINCT assembly.assembly_id,1 FROM fork_selected_checkpoints selected "
                    "JOIN checkpoint_context_source_snapshots source ON source.checkpoint_id=selected.checkpoint_id "
                    "JOIN context_assemblies assembly ON assembly.assembly_id=source.source_assembly_id "
                    "JOIN turn_records turn ON turn.last_execution_id=assembly.execution_id "
                    "AND turn.session_id=assembly.session_id AND turn.thread_id=assembly.thread_id "
                    "JOIN fork_selected_items root ON root.item_id=turn.root_input_item_id "
                    "WHERE turn.root_input_item_id=? AND root.visible_ordinal IS NOT NULL "
                    "AND turn.status='completed_empty' AND assembly.status='terminal' "
                    "ON CONFLICT(assembly_id) DO UPDATE SET expand_body=1,"
                    "visited=CASE WHEN expand_body<1 THEN 0 ELSE visited END",
                    (anchor_item_id,),
                )
                checkpoints_frozen = True
                continue
            for assembly_id, expand_body, detail_key in assemblies:
                manifest = read_committed_assembly_manifest(connection, *source_owner, assembly_id=assembly_id)
                owner = (manifest["session_id"], manifest["thread_id"])
                if expand_body and "_replay" in manifest:
                    ContextAssemblySnapshot.from_dict(restore_snapshot(connection, manifest.copy())).validate_hashes()
                _include_discovered_definitions(connection, read_snapshot_tool_definition_frames(manifest))
                previous, transition = read_snapshot_seal_lineage(manifest)
                if manifest["model_call_id"] is not None:
                    connection.execute(
                        "INSERT OR IGNORE INTO fork_selected_model_calls(model_call_id) VALUES (?)",
                        (manifest["model_call_id"],),
                    )
                predecessor_ids = {previous}
                if transition is not None:
                    connection.execute(
                        "INSERT OR IGNORE INTO fork_selected_transitions VALUES (?)",
                        (transition.transition_id,),
                    )
                if transition is not None and transition.reason.value in {"rewind", "compaction"}:
                    inherited = connection.execute(
                        "SELECT header.checkpoint_id,header.source_assembly_id "
                        "FROM context_epoch_transitions transition "
                        "JOIN checkpoint_context_source_snapshots header "
                        "ON header.checkpoint_id=transition.source_checkpoint_id "
                        "AND header.checkpoint_ns=transition.checkpoint_ns "
                        "WHERE transition.transition_id=? AND header.session_id=? AND header.thread_id=?",
                        (transition.transition_id, *owner),
                    ).fetchone()
                    if inherited is None:
                        raise ValueError("source-mismatch: 封存 rebuild 缺少精确 checkpoint source selection")
                    connection.execute(
                        "INSERT OR IGNORE INTO fork_selected_source_checkpoints(checkpoint_id) VALUES (?)", (inherited[0],),
                    )
                    predecessor_ids.add(inherited[1])
                for predecessor_id in predecessor_ids - {None}:
                    # 精确前任只作封存 header 证据；-1 不展开正文，真实 producer 可升级到 0/1。
                    connection.execute(
                        "INSERT OR IGNORE INTO fork_selected_assemblies(assembly_id,visited,expand_body) VALUES (?,1,-1)",
                        (predecessor_id,),
                    )
                    connection.execute(
                        "INSERT OR IGNORE INTO fork_selected_model_calls(model_call_id) "
                        "SELECT model_call_id FROM model_calls WHERE assembly_id=?",
                        (predecessor_id,),
                    )
                activation = connection.execute(
                    "SELECT session_id,thread_id,activation_snapshot_id "
                    "FROM resource_activation_assembly_bindings WHERE assembly_id=?", (assembly_id,),
                ).fetchone()
                if activation is not None:
                    if activation[:2] != owner:
                        raise ValueError("source-mismatch: assembly activation 的历史 owner 不一致")
                    connection.execute(
                        "INSERT OR IGNORE INTO fork_selected_activations "
                        "(session_id,thread_id,activation_snapshot_id) VALUES (?,?,?)", activation,
                    )
                if expand_body and "_replay" not in manifest:
                    # 本地 canonical 正文依赖由 seal 同事务写入的 selection 坐标定位。
                    # 缺失行仍由 selected_items 的原 catalog 读取路径拒绝。
                    rows = connection.execute(
                        "SELECT selected.ref_id, item.item_id FROM context_assembly_selections selected "
                        "LEFT JOIN item_catalog item ON item.item_sequence=selected.ref_item_sequence "
                        "AND item.item_id=selected.ref_id AND item.source_revision=selected.source_revision "
                        "AND item.payload_length=selected.content_length AND item.content_hash=selected.content_hash "
                        "WHERE selected.assembly_id=? AND selected.ref_thread_id=? "
                        "AND selected.ref_type='canonical_item' AND selected.included=1",
                        (assembly_id, owner[1]),
                    ).fetchall()
                    if any(item_id is None for _, item_id in rows):
                        raise ValueError("source-mismatch: 退役请求的 canonical 正文依赖缺失或定位不一致")
                    connection.executemany(
                        "INSERT OR IGNORE INTO fork_selected_items(item_id) VALUES (?)",
                        ((ref_id,) for ref_id, _ in rows),
                    )
                included_sources = set()
                for raw in manifest["selection"]:
                    if not raw["included"]:
                        continue
                    if raw["ref"]["ref_type"] != "tool_set":
                        entry = parse_context_selection_entry(raw)
                        if entry.assembly_id != assembly_id:
                            raise ValueError("source-mismatch: fork selection 不属于封存 assembly")
                        if expand_body and isinstance(entry.ref, ContextRef):
                            _include_context_ref(connection, entry.ref, read_inherited_items)
                    if raw["detail_ref"] is not None:
                        detail = DetailRef.from_dict(raw["detail_ref"])
                        detail.require_owner(*owner, assembly_id)
                        _include_detail(connection, detail)
                    included_sources.add(raw["contribution_id"])
                for raw in manifest["contributions"]:
                    contribution = parse_contribution(raw)
                    binding = contribution.source_binding
                    if contribution.contribution_id in included_sources and binding is not None and binding.summary_result_ref is not None:
                        _include_detail(connection, binding.summary_result_ref)
                if detail_key is not None:
                    _include_detail(connection, detail_ref_from_key(detail_key))
                connection.execute(
                    "UPDATE fork_selected_assemblies SET visited=1 WHERE assembly_id=?", (assembly_id,),
                )
            for session_id, thread_id, snapshot_id in activations:
                require_historical_scope(connection, session_id, thread_id)
                activation = connection.execute(
                    "SELECT lineage_detail_ref,parent_execution_snapshot_id,payload_retired FROM resource_activation_snapshots "
                    "WHERE session_id=? AND thread_id=? AND activation_snapshot_id=?",
                    (session_id, thread_id, snapshot_id),
                ).fetchone()
                if activation is None:
                    raise ValueError("resource-activation-unavailable: 所需冻结 snapshot 缺失")
                if not activation[2]:
                    lineage = detail_ref_from_key(activation[0])
                    lineage.require_owner(session_id, thread_id)
                    _include_detail(connection, lineage)
                if activation[1] is not None:
                    connection.execute(
                        "INSERT OR IGNORE INTO fork_selected_activations "
                        "(session_id,thread_id,activation_snapshot_id) VALUES (?,?,?)",
                        (session_id, thread_id, activation[1]),
                    )
                for (key,) in connection.execute(
                    "SELECT detail_ref FROM resource_activation_bindings "
                    "WHERE session_id=? AND thread_id=? AND activation_snapshot_id=? AND detail_ref IS NOT NULL",
                    (session_id, thread_id, snapshot_id),
                ):
                    detail = detail_ref_from_key(key)
                    detail.require_owner(session_id, thread_id)
                    _include_detail(connection, detail)
                    # retry 的原正文 snapshot 是 backing；保留 lineage，不增加任何可见 item。
                    connection.execute(
                        "INSERT OR IGNORE INTO fork_selected_activations "
                        "(session_id,thread_id,activation_snapshot_id) VALUES (?,?,?)",
                        (session_id, thread_id, detail.assembly_id),
                    )
                connection.execute(
                    "UPDATE fork_selected_activations SET visited=1 "
                    "WHERE session_id=? AND thread_id=? AND activation_snapshot_id=?",
                    (session_id, thread_id, snapshot_id),
                )
            for (key,) in details:
                ref = detail_ref_from_key(key)
                row = connection.execute(
                    "SELECT availability,required,content_hash FROM context_plan_details WHERE detail_ref=?", (key,),
                ).fetchone()
                if row is None:
                    raise ValueError("detail-unavailable: 所需正文缺少冻结 manifest")
                if row[0] == "available":
                    path = native_io_path(stage / detail_relative_path(ref).relative_to("rollout"))
                    with _storage_io(path, "source-mismatch: fork detail 读取失败", "detail_copy", artifact="fork_source"):
                        for candidate in (path.parent.parent, path.parent, path):
                            if candidate.is_symlink():
                                raise _storage_failure(
                                    candidate, RuntimeError("source-mismatch: 冻结 detail 不能经过符号链接"),
                                    "detail_copy", artifact="fork_source",
                                )
                        if not path.is_file():
                            raise ValueError("detail-unavailable: 所需正文缺少捕获文件")
                        raw = path.read_bytes()
                    _value, record = parse_detail_payload(raw, detail_ref=ref)
                    if record.content_hash != row[2]:
                        raise ValueError("source-mismatch: captured detail 与权威 manifest hash 不一致")
                    if write_detail is not None:
                        write_detail(ref, raw)
                    if record.detail_kind == "compaction_result":
                        manifest = _value["detail"]
                        dispatch = SealedContextDispatchRef.from_dict(manifest["dispatch_ref"])
                        for value in manifest["output_refs"]:
                            _include_context_ref(connection, parse_context_ref(value), read_inherited_items)
                        connection.execute(
                            "INSERT INTO fork_selected_assemblies(assembly_id,expand_body) VALUES (?,0) "
                            "ON CONFLICT(assembly_id) DO UPDATE SET expand_body=MAX(expand_body,0),"
                            "visited=CASE WHEN expand_body<0 THEN 0 ELSE visited END", (dispatch.assembly_id,),
                        )
                elif row[1]:
                    raise ValueError("detail-unavailable: required 正文依赖不可用")
                connection.execute("UPDATE fork_selected_details SET visited=1 WHERE detail_ref=?", (key,))
    if connection.execute(
        "SELECT 1 FROM fork_selected_items selected LEFT JOIN item_catalog item "
        "ON item.item_id=selected.item_id WHERE item.item_id IS NULL LIMIT 1",
    ).fetchone():
        raise ValueError("source-mismatch: 前缀正文闭包存在缺失 canonical item")
    connection.execute(
        load_sql(__package__, "migrations/fork_visible_messages.sql"),
    )


def _include_delta_history(connection: sqlite3.Connection) -> None:
    """只展开已冻结 checkpoint 的 on-path 基准和中间写入，不扩大可见前缀。"""
    pending = {row[0] for row in connection.execute("SELECT checkpoint_id FROM fork_selected_checkpoints")}
    expanded: set[str] = set()
    lineage = DeltaHistoryReader(connection)
    while pending:
        checkpoint_id = pending.pop()
        expanded.add(checkpoint_id)
        checkpoint_ns = connection.execute(
            "SELECT checkpoint_ns FROM checkpoints WHERE checkpoint_id=?", (checkpoint_id,),
        ).fetchone()[0]
        for ancestor in lineage.path(
            checkpoint_id, checkpoint_ns=checkpoint_ns,
            channels=delta_recovery_channels(connection, checkpoint_id),
        ):
            connection.execute(
                "INSERT INTO fork_selected_checkpoints(checkpoint_id) "
                "SELECT ? WHERE NOT EXISTS(SELECT 1 FROM fork_selected_checkpoints WHERE checkpoint_id=?)",
                (ancestor, ancestor),
            )
            if ancestor not in expanded:
                pending.add(ancestor)
    # checkpoint header 的展示 view 可以含已压缩的旧正文；messages channel
    # 才决定恢复所需消息。旧坐标和审计关系由视图事实保留。
    connection.execute(
        "INSERT OR IGNORE INTO fork_selected_items(item_id) "
        "SELECT member.item_id FROM fork_selected_checkpoints chosen "
        "CROSS JOIN checkpoint_channels channel USING(checkpoint_id) "
        "CROSS JOIN context_views view ON view.view_id=channel.context_view_id "
        "CROSS JOIN context_view_item_blocks refs USING(view_id) "
        "CROSS JOIN context_membership_item_ids member USING(block_id) "
        "WHERE member.visible=1 AND (view.view_kind<>'checkpoint_messages' OR member.context_selected=1)",
    )


def _include_runtime_states(storage: RolloutStorage, connection: sqlite3.Connection) -> int:
    """只保护冻结控制版本的canonical正文，不带入来源的后继状态或创建新可见成员。"""
    count = 0
    for source_id, latest, applied in connection.execute(
        "SELECT DISTINCT source_id,latest_revision,latest_visible_committed_revision "
        "FROM checkpoint_context_source_entries WHERE source_kind='runtime_state' AND checkpoint_id IN "
        "(SELECT checkpoint_id FROM fork_selected_checkpoints UNION SELECT checkpoint_id FROM fork_selected_source_checkpoints)",
    ):
        for revision in {latest, applied} - {None}:
            item_id = storage.find_runtime_state_item_id(connection, source_id, revision)
            if item_id is None:
                raise ValueError("runtime-state-unavailable: fork缺少冻结来源版本的canonical正文")
            count += connection.execute("INSERT OR IGNORE INTO fork_selected_items(item_id) VALUES (?)", (item_id,)).rowcount
    return count


def _include_pending_message_references(storage: RolloutStorage, connection: sqlite3.Connection) -> None:
    session_id, thread_id = current_scope(connection)
    for row in connection.execute(
        "SELECT pending.task_id,pending.task_path,pending.write_index,pending.channel,pending.serializer_name,"
        "pending.value_blob,pending.value_length,pending.value_hash,pending.status,pending.created_at,checkpoint.checkpoint_ns "
        "FROM fork_selected_checkpoints selected CROSS JOIN pending_writes pending USING(checkpoint_id) "
        "CROSS JOIN checkpoints checkpoint USING(checkpoint_id)",
    ):
        _pending_write_row(tuple(row[:10]))
        if not row[4].startswith(MESSAGE_REFERENCE_SERIALIZER):
            continue
        references = PendingMessageReferences(
            storage, connection, session_id=session_id, thread_id=thread_id,
            checkpoint_ns=row[10],
        )

        def include(reference, *, references=references):
            connection.executemany(
                "INSERT OR IGNORE INTO fork_selected_items(item_id) VALUES (?)",
                ((item_id,) for item_id, _digest in references.frozen_group(reference)),
            )

        descriptor = decode_message_reference(storage, row[4], row[5])
        visit_message_write_references(descriptor["write"], include)


def prune_view_prefix(
    connection: sqlite3.Connection, *, stage: Path,
) -> None:
    """裁去必要集合之外的事实；selection 已由同一事务的 capture 内核固定。"""
    _prune_prefix_facts(connection)
    _copy_selected_jsonl(connection, stage)
    details_root = native_io_path(stage / "context-plan-details")
    if details_root.exists():
        for directory, _subdirs, files in os.walk(details_root):
            for name in files:
                path = Path(directory) / name
                key = detail_ref_key(DetailRef(
                    storage_scope[0], storage_scope[1], path.parent.name, path.name,
                )) if (storage_scope := _detail_file_owner(connection, path.parent.name, path.name)) else None
                if key is None or connection.execute(
                    "SELECT 1 FROM fork_selected_details WHERE detail_ref=?", (key,),
                ).fetchone() is None:
                    path.unlink()


def _detail_file_owner(connection: sqlite3.Connection, assembly_id: str, detail_id: str) -> tuple[str, str] | None:
    row = connection.execute(
        "SELECT session_id,thread_id FROM context_plan_details WHERE assembly_id=? AND detail_id=?",
        (assembly_id, detail_id),
    ).fetchone()
    return row


def _prune_prefix_facts(connection: sqlite3.Connection) -> None:
    """保留关系由各事实 owner 明确列出，不凭同名列推断业务依赖。"""
    connection.execute(
        load_sql(__package__, "migrations/fork_selected_turns.sql"),
    )
    connection.execute(
        load_sql(__package__, "migrations/fork_selected_executions.sql"),
    )
    connection.execute(
        load_sql(__package__, "migrations/fork_selected_plans.sql"),
    )
    connection.execute(
        "DELETE FROM messages WHERE NOT EXISTS(SELECT 1 FROM item_catalog item "
        "JOIN fork_selected_items selected ON selected.item_id=item.item_id "
        "WHERE item.jsonl_offset=messages.jsonl_offset AND item.jsonl_length=messages.jsonl_length)",
    )
    connection.execute(
        "DELETE FROM message_projections WHERE message_sequence NOT IN (SELECT message_sequence FROM messages)",
    )
    connection.execute(
        "DELETE FROM tool_calls WHERE assistant_message_sequence NOT IN (SELECT message_sequence FROM messages)",
    )
    connection.execute(
        "DELETE FROM execution_steers WHERE item_id NOT IN (SELECT item_id FROM fork_selected_items)",
    )
    connection.execute(
        "DELETE FROM item_projections WHERE item_sequence NOT IN (SELECT item.item_sequence "
        "FROM fork_selected_items selected JOIN item_catalog item USING(item_id))",
    )
    # 成员通过 catalog 还原 Item 身份，须在裁掉 locator 前重建保留块。
    prune_members(connection)
    # 较早冻结的完整副本进入旧前缀裁剪时，保留被排除原件的行号。
    connection.execute(
        "UPDATE compaction_history_range_index AS range SET item_sequence=NULL,detached_item_id=item.item_id,"
        "detached_revision=item.source_revision,detached_hash=item.content_hash FROM item_catalog item "
        "WHERE range.item_sequence=item.item_sequence "
        "AND NOT EXISTS (SELECT 1 FROM fork_selected_items selected WHERE selected.item_id=item.item_id)",
    )
    connection.execute(
        "DELETE FROM compaction_history_lines WHERE (checkpoint_ns,line_start) IN ("
        "SELECT checkpoint_ns,line_start FROM compaction_history_range_index WHERE item_sequence IS NULL)",
    )
    for table in ("item_resource_references", "item_catalog", "reasoning_blocks"):
        connection.execute(
            f"DELETE FROM {table} WHERE item_id NOT IN (SELECT item_id FROM fork_selected_items)",
        )
    for table in ("turns", "turn_records", "turn_acceptances"):
        connection.execute(
            f"DELETE FROM {table} WHERE turn_id NOT IN (SELECT turn_id FROM fork_selected_turns)",
        )
    for table in ("executions", "turn_execution_links"):
        connection.execute(
            f"DELETE FROM {table} WHERE execution_id NOT IN (SELECT execution_id FROM fork_selected_executions)",
        )
    connection.execute(
        "DELETE FROM execution_model_plan_versions WHERE NOT EXISTS ("
        "SELECT 1 FROM executions WHERE model_plan_sequence=execution_model_plan_versions.plan_sequence)",
    )
    connection.execute(
        "DELETE FROM model_calls WHERE model_call_id NOT IN (SELECT model_call_id FROM fork_selected_model_calls)",
    )
    for table in ("context_assembly_contribution_uses", "context_assembly_selection_uses"):
        connection.execute(
            f"DELETE FROM {table} WHERE seal_sequence NOT IN ("
            "SELECT assembly.seal_sequence FROM fork_selected_assemblies chosen "
            "JOIN context_assemblies assembly USING(assembly_id))",
        )
    connection.execute(
        "DELETE FROM context_assemblies WHERE assembly_id NOT IN (SELECT assembly_id FROM fork_selected_assemblies)",
    )
    for table in ("context_plan_seal_failures", "context_plans"):
        connection.execute(
            f"DELETE FROM {table} WHERE plan_id NOT IN (SELECT plan_id FROM fork_selected_plans)",
        )
    connection.execute(
        "UPDATE context_assemblies AS assembly SET activation_snapshot_id=NULL "
        "WHERE activation_snapshot_id IS NOT NULL AND NOT EXISTS ("
        "SELECT 1 FROM fork_selected_activations selected "
        "WHERE selected.session_id=assembly.session_id AND selected.thread_id=assembly.thread_id "
        "AND selected.activation_snapshot_id=assembly.activation_snapshot_id)",
    )
    for table in ("resource_activation_bindings", "resource_activation_snapshots"):
        connection.execute(
            f"DELETE FROM {table} WHERE NOT EXISTS(SELECT 1 FROM fork_selected_activations selected "
            f"WHERE selected.session_id={table}.session_id AND selected.thread_id={table}.thread_id "
            f"AND selected.activation_snapshot_id={table}.activation_snapshot_id)",
        )
    connection.execute(
        "DELETE FROM resource_activation_snapshot_facts WHERE facts_id NOT IN "
        "(SELECT facts_id FROM resource_activation_snapshots)",
    )
    for table in ("checkpoint_runtime", "checkpoints", "pending_writes"):
        connection.execute(
            f"DELETE FROM {table} WHERE checkpoint_id NOT IN (SELECT checkpoint_id FROM fork_selected_checkpoints)",
        )
    connection.execute(
        "DELETE FROM checkpoint_context_source_uses WHERE checkpoint_id NOT IN "
        "(SELECT checkpoint_id FROM fork_selected_checkpoints UNION "
        "SELECT checkpoint_id FROM fork_selected_source_checkpoints)",
    )
    connection.execute(
        "DELETE FROM checkpoint_context_source_versions WHERE source_version_id NOT IN "
        "(SELECT source_version_id FROM checkpoint_context_source_uses)",
    )
    connection.execute(
        "DELETE FROM checkpoint_context_source_sets WHERE state_set_id NOT IN "
        "(SELECT state_set_id FROM checkpoint_context_source_versions WHERE state_set_id IS NOT NULL)",
    )
    connection.execute(
        "DELETE FROM checkpoint_context_source_states WHERE state_id NOT IN "
        "(SELECT entry.value FROM checkpoint_context_source_sets sets CROSS JOIN json_each(sets.state_ids_json) entry)",
    )
    connection.execute(
        "DELETE FROM checkpoint_context_source_descriptions WHERE description_id NOT IN "
        "(SELECT description_id FROM checkpoint_context_source_states)",
    )
    connection.execute(
        "DELETE FROM context_plan_details WHERE detail_ref NOT IN (SELECT detail_ref FROM fork_selected_details)",
    )
    connection.execute(
        "DELETE FROM storage_commits WHERE commit_mode='item_bearing' AND commit_id NOT IN "
        "(SELECT commit_id FROM item_catalog WHERE commit_id IS NOT NULL)",
    )


def _copy_selected_jsonl(
    connection: sqlite3.Connection, stage: Path, *,
    spool: BinaryIO | None = None, database: Literal["main", "frozen"] = "main",
) -> str:
    target = stage / "rollout.jsonl"
    destination = stage / ".prefix.jsonl"
    connection.execute(
        load_sql(__package__, "migrations/fork_item_offsets.sql"),
    )
    cursor = connection.execute(
        "SELECT item.jsonl_offset,item.jsonl_length," + ("selected.spool_offset" if spool is not None else "item.jsonl_offset")
        + f" FROM {database}.item_catalog item "
        + ("JOIN temp.fork_selected_items selected USING(item_id) " if spool is not None else "")
        + "ORDER BY item.item_sequence",
    )
    digest = hashlib.sha256()
    with (target.open("rb") if spool is None else nullcontext(spool)) as reader, destination.open("xb") as writer:
        while rows := cursor.fetchmany(_BATCH_SIZE):
            for offset, length, read_offset in rows:
                new_offset = writer.tell()
                reader.seek(read_offset)
                remaining = length
                while remaining:
                    chunk = reader.read(min(remaining, _BUFFER_SIZE))
                    if not chunk:
                        raise ValueError("source-mismatch: captured canonical locator 短读")
                    writer.write(chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
                connection.execute(
                    "INSERT INTO fork_item_offsets VALUES (?,?,?,?)",
                    (offset, offset + length, new_offset, writer.tell()),
                )
        size = writer.tell()
    # 捕获与安装均在各自的发布边界统一同步最终制品。
    for table in ("messages", "item_catalog"):
        connection.execute(
            f"UPDATE {database}.{table} SET jsonl_offset=(SELECT new_offset FROM fork_item_offsets "
            f"WHERE old_offset={table}.jsonl_offset AND old_end={table}.jsonl_offset+{table}.jsonl_length)",
        )
    for column in ("jsonl_start_offset", "jsonl_end_offset"):
        connection.execute(
            f"UPDATE {database}.storage_commits SET {column}=COALESCE("
            f"(SELECT new_end FROM fork_item_offsets WHERE old_end<=storage_commits.{column} ORDER BY old_end DESC LIMIT 1),0)",
        )
    connection.execute(
        f"UPDATE {database}.storage_commits SET jsonl_record_count=(SELECT COUNT(*) FROM {database}.item_catalog "
        "WHERE item_catalog.commit_id=storage_commits.commit_id)",
    )
    connection.execute(
        f"UPDATE {database}.database_meta SET committed_jsonl_offset=?,"
        f"last_item_sequence=COALESCE((SELECT MAX(item_sequence) FROM {database}.item_catalog),0),"
        f"last_message_sequence=COALESCE((SELECT MAX(message_sequence) FROM {database}.messages),0),"
        f"last_commit_id=(SELECT MAX(commit_id) FROM {database}.storage_commits) WHERE singleton_id=1", (size,),
    )
    destination.replace(target)
    return digest.hexdigest()


__all__ = ["prune_view_prefix", "select_view_prefix"]
