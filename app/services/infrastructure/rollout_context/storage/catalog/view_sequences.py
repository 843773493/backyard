"""v2 checkpoint context view message projection owner。"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import NamedTuple

from app.domain.itemized.identity.item_projection import ItemProjectionManifest
from app.services.infrastructure.rollout_context.storage.catalog.view_items.block_pages import (
    page_in_set_sql,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutViewPrefix,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
    strict_text,
)

# 已定位的 Item 只在原请求冻结的页内反查。正向读全量选集才展开整个视图。
_FROZEN_RANGE_MEMBER = (
    "CROSS JOIN context_assembly_range_members member "
    "ON member.seal_sequence=assembly.seal_sequence AND member.item_sequence=item.item_sequence "
    "CROSS JOIN context_block_page_entries entry ON entry.block_id=member.block_id "
    f"AND {page_in_set_sql('entry', 'view.block_set_sequence')} "
)


def selected_item_assemblies(*, restrict_call: bool) -> str:
    """按 Item 反查采用请求，显式例外和冻结页共用同一请求范围。"""
    scope = "AND assembly.assembly_id=(SELECT assembly_id FROM model_calls WHERE model_call_id=:call) " if restrict_call else ""
    return (
        "SELECT assembly.assembly_id FROM context_assembly_explicit_selections assembly "
        "WHERE assembly.ref_type='canonical_item' AND assembly.ref_id=:item "
        "AND assembly.ref_thread_id=:thread AND assembly.included=1 " + scope +
        "UNION ALL SELECT assembly.assembly_id FROM item_catalog item "
        "CROSS JOIN context_assemblies assembly CROSS JOIN context_views view ON view.view_id=assembly.snapshot_view_id "
        + _FROZEN_RANGE_MEMBER +
        "WHERE item.item_id=:item AND item.semantic_kind NOT IN ('task_input','runtime_notice') "
        "AND assembly.thread_id=:thread " + scope
    )


# 相关子查询只按唯一 assembly_id 定位。不能为同组每一个旧工具再次物化前驱表。
_FROZEN_ITEM_SELECTION = (
    "SELECT (SELECT selection.plan_ordinal FROM context_assembly_selection_descriptions description "
    "CROSS JOIN context_assembly_selection_uses selection INDEXED BY context_assembly_selection_uses_description "
    "ON selection.description_id=description.description_id AND selection.seal_sequence=assembly.seal_sequence "
    "WHERE description.ref_type='canonical_item' AND description.ref_id=item.item_id "
    "AND description.ref_thread_id=assembly.thread_id AND selection.included=1 "
    "UNION ALL SELECT member.plan_ordinal FROM context_views view "
    + _FROZEN_RANGE_MEMBER + "WHERE view.view_id=assembly.snapshot_view_id) "
    "FROM context_assemblies assembly WHERE assembly.assembly_id=? AND assembly.thread_id=?"
)


class ProviderPreflightTail(NamedTuple):
    """实际 Provider 封存时由同一事务固定的成员与投影坐标。"""

    block_ordinal: int
    logical_item_ordinal: int
    message_sequence: int
    control_sequence: int


@dataclass(frozen=True, slots=True)
class ProviderPreflightPrefix:
    assembly_id: str
    execution_id: str
    turn_id: str | None
    view_id: str
    tail: ProviderPreflightTail


class RolloutViewSequenceMixin:
    @staticmethod
    def provider_preflight_tail(
        connection: sqlite3.Connection, *, checkpoint_ns: str, view_id: str, history_view_revision: int,
    ) -> ProviderPreflightTail | None:
        # 每个非空选集独占一个末页。按 owner_set 定位，避免为取最后一项排序整个共享目录。
        row = connection.execute(
            "SELECT refs.block_ordinal,member.logical_item_ordinal,meta.last_message_sequence,meta.last_control_sequence "
            "FROM checkpoint_namespace_state namespace CROSS JOIN branches branch "
            "ON branch.branch_id=namespace.active_branch_id AND branch.head_view_id=? "
            "CROSS JOIN database_meta meta ON meta.singleton_id=1 AND meta.history_view_revision=? "
            "CROSS JOIN context_views view ON view.view_id=branch.head_view_id "
            "CROSS JOIN context_block_page_refs tail ON tail.owner_set=view.block_set_sequence "
            "CROSS JOIN context_block_page_entries refs ON refs.page_id=tail.page_id "
            "CROSS JOIN context_membership_items member ON member.block_id=refs.block_id "
            "WHERE namespace.checkpoint_ns=? "
            "ORDER BY refs.block_ordinal DESC,member.logical_item_ordinal DESC LIMIT 1",
            (view_id, history_view_revision, checkpoint_ns),
        ).fetchone()
        return None if row is None else ProviderPreflightTail(*row)

    @staticmethod
    def provider_preflight_prefix_changed(
        connection: sqlite3.Connection, *, assembly_id: str, thread_id: str,
        branch_id: str, tail: ProviderPreflightTail,
    ) -> bool:
        """判断旧成员或其消息投影是否变化。"""
        if connection.execute(
            "SELECT 1 FROM branches WHERE branch_id=? AND last_context_rewrite_sequence>?",
            (branch_id, tail.control_sequence),
        ).fetchone() is not None:
            return True
        # 新消息可能投影先前已提交的 Item，或让既有声明绑定另一条结果。
        # 未追加新 canonical Item 不能单独证明旧配对未被影响。
        return connection.execute(
            "WITH changed(sequence) AS ("
            "SELECT assistant_message_sequence FROM tool_calls WHERE result_message_sequence>? "
            "AND assistant_message_sequence<=? "
            "UNION ALL SELECT message_sequence FROM messages WHERE message_sequence>? AND role IN ('assistant','tool')) "
            "SELECT 1 FROM changed CROSS JOIN messages message ON message.message_sequence=changed.sequence "
            "CROSS JOIN item_catalog item ON item.jsonl_offset=message.jsonl_offset "
            "AND item.jsonl_length=message.jsonl_length "
            "WHERE (" + _FROZEN_ITEM_SELECTION + ") IS NOT NULL LIMIT 1",
            (tail.message_sequence, tail.message_sequence, tail.message_sequence, assembly_id, thread_id),
        ).fetchone() is not None

    @staticmethod
    def provider_preflight_members(
        connection: sqlite3.Connection, *, assembly_id: str, thread_id: str, view_id: str,
        tail: ProviderPreflightTail,
    ) -> list[tuple[str, int, str]]:
        """按冻结逻辑尾点取现有选集 owner 的候选范围。"""
        return connection.execute(
            "SELECT item.item_id,member.context_ordinal,member.source_kind FROM context_view_item_blocks refs "
            "CROSS JOIN context_membership_items member ON member.block_id=refs.block_id "
            "CROSS JOIN item_catalog item USING(item_sequence) "
            "WHERE refs.view_id=? AND refs.block_ordinal>=? AND member.logical_item_ordinal>? "
            "AND member.visible=1 AND member.context_selected=1 "
            "AND (" + _FROZEN_ITEM_SELECTION + ") IS NULL ORDER BY member.context_ordinal",
            (view_id, tail.block_ordinal, tail.logical_item_ordinal, assembly_id, thread_id),
        ).fetchall()

    @staticmethod
    def appended_tool_message_sequences(
        connection: sqlite3.Connection, *, assembly_id: str, thread_id: str, item_ids: tuple[str, ...],
        require_new_tool_groups: bool = False,
    ) -> list[int] | None:
        """按实际新增 canonical refs 查询消息序位及同 ModelCall 的原封存载体。"""
        appended = json.dumps(item_ids)
        suffix = connection.execute(
            "SELECT ref.key,message.message_sequence, item.semantic_kind, "
            "json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id') "
            "FROM json_each(?) ref CROSS JOIN item_catalog item ON item.item_id=ref.value "
            "LEFT JOIN messages message ON message.jsonl_offset=item.jsonl_offset "
            "AND message.jsonl_length=item.jsonl_length", (appended,),
        ).fetchall()
        suffix.sort()
        scopes = {scope for _, _, kind, scope in suffix if kind in {"tool_call", "tool_result"}}
        if None in scopes:
            # 没有 ModelCall 身份的导入工具消息沿精确选集验证。
            return None
        if not scopes:
            return []
        # 两个入口均已按冻结前缀剔除旧成员。只排除相同 Item，不能按消息或
        # ModelCall 整组排除，否则会漏掉同一消息重新投影时受影响的旧载体。
        affected = [sequence for sequence, ordinal in connection.execute(
            "SELECT message.message_sequence, (" + _FROZEN_ITEM_SELECTION + ") AS ordinal "
            "FROM json_each(?) scope "
            "CROSS JOIN item_catalog item INDEXED BY item_catalog_model_tool_index "
            "ON json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id')=scope.value "
            "CROSS JOIN messages message ON message.jsonl_offset=item.jsonl_offset "
            "AND message.jsonl_length=item.jsonl_length "
            "WHERE item.item_id NOT IN (SELECT value FROM json_each(?)) ORDER BY ordinal",
            (assembly_id, thread_id, json.dumps(sorted(scopes)), appended),
        ) if ordinal is not None]
        if require_new_tool_groups and affected:
            # 早期尚无实际编译结果。涉及旧组时须按当前完整选集完成载体择一。
            return None
        return affected + [
            sequence for _, sequence, _, _ in suffix if sequence is not None
        ]

    def _view_message_sequences(
        self,
        thread_id: str,
        checkpoint_ns: str,
        view_id: str,
        *,
        session_id: str | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> list[int]:
        if connection is None:
            if session_id is None:
                raise ValueError("读取 context view message sequences 必须显式提供 session_id")
            with self.read_connection(session_id, thread_id, checkpoint_ns) as owned_connection:
                return self._view_message_sequences_from_connection(
                    owned_connection, view_id,
                )
        return self._view_message_sequences_from_connection(connection, view_id)

    def _view_message_sequences_from_connection(
        self,
        connection: sqlite3.Connection,
        view_id: str,
        *,
        prefix: RolloutViewPrefix | None = None,
    ) -> list[int]:
        """仅按目标 canonical membership 选取消息。"""
        view_id = strict_text(view_id, field="context_views.view_id")
        view = connection.execute("SELECT view_kind FROM context_views WHERE view_id = ?", (view_id,)).fetchone()
        if view is None:
            raise RuntimeError(f"context view 不存在: {view_id}")
        messages_view = view[0] == "checkpoint_messages"
        if prefix is not None and (prefix.view_id != view_id or messages_view):
            raise ValueError("消息前缀必须属于同一 canonical view")
        bounds = ""
        coordinates = (view_id,)
        if prefix is not None:
            bounds = "AND refs.block_ordinal<=? AND member.logical_item_ordinal<=? "
            coordinates = (view_id, prefix.block_ordinal, prefix.last_included_ordinal)
        # 直接继承父消息视图时也要核对显式组。沿本次选集的 anchor 查组索引，
        # 不再展开整份历史，也不把每个 anchor 的完整投影传回 Python。
        # 逐行取回会为每个旧 anchor 重新争用解释器。一次只交接本次请求的定位列。
        rows = json.loads(connection.execute(
            "SELECT json_group_array(json_array(item.item_id, item.semantic_kind, "
            "CASE WHEN message.message_sequence IS NULL THEN item.projection_manifest_json END, "
            "message.message_sequence, CASE WHEN ? AND message.message_sequence IS NOT NULL "
            "AND json_extract(item.projection_manifest_json,'$.projection_group') IS NOT NULL "
            "THEN (SELECT COUNT(*) FROM item_catalog peer WHERE peer.message_group_id=item.message_group_id) "
            "!= json_extract(item.projection_manifest_json,'$.projection_group.size') END) "
            + ("ORDER BY member.context_ordinal) " if messages_view else "ORDER BY member.logical_item_ordinal) ")
            + "FROM context_view_item_blocks AS refs "
            "CROSS JOIN context_membership_items AS member ON member.block_id=refs.block_id "
            "CROSS JOIN item_catalog AS item ON item.item_sequence = member.item_sequence "
            "LEFT JOIN messages AS message ON message.jsonl_offset = item.jsonl_offset "
            "AND message.jsonl_length = item.jsonl_length "
            "WHERE refs.view_id = ? AND member.visible = 1 " + bounds
            + ("AND member.context_selected=1" if messages_view else ""),
            (messages_view, *coordinates),
        ).fetchone()[0])
        sequences: list[int] = []
        for item_id, semantic_kind, projection_manifest, sequence, incomplete_group in rows:
            if incomplete_group:
                raise RuntimeError(f"继承消息 selection 缺少完整 canonical group: view={view_id}, item={item_id}")
            if sequence is None:
                if semantic_kind not in {"user_input", "task_input", "assistant_output", "tool_call", "tool_result"}:
                    continue
                group = ItemProjectionManifest.from_dict(json.loads(projection_manifest)).projection_group
                if group is not None and group.ordinal < group.size - 1:
                    continue
                raise RuntimeError(
                    f"context view canonical item 缺少已提交 message projection: view={view_id}, item={item_id}"
                )
            sequences.append(strict_non_negative_int(sequence, field="messages.message_sequence"))
        # 工具配对索引可以引用冻结选集之外的审计载体；恢复只消费已提交的成员。
        return list(dict.fromkeys(sequences))
