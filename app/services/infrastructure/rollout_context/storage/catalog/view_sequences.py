"""v2 checkpoint context view message projection owner。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import NamedTuple

from app.domain.itemized.identity.item_projection import ItemProjectionManifest
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutViewPrefix,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
    strict_text,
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
        row = connection.execute(
            "SELECT refs.block_ordinal,member.logical_item_ordinal,meta.last_message_sequence,meta.last_control_sequence "
            "FROM checkpoint_namespace_state namespace CROSS JOIN branches branch "
            "ON branch.branch_id=namespace.active_branch_id AND branch.head_view_id=? "
            "CROSS JOIN database_meta meta ON meta.singleton_id=1 AND meta.history_view_revision=? "
            "CROSS JOIN context_view_item_blocks refs ON refs.view_id=branch.head_view_id "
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
            "SELECT 1 FROM control_events WHERE control_sequence>? AND branch_id=? "
            "AND control_kind='checkpoint_created' "
            "AND json_type(payload_json,'$.context_append_only') IS NOT 'true' LIMIT 1",
            (tail.control_sequence, branch_id),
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
            "CROSS JOIN context_assembly_selections prior ON prior.assembly_id=? AND prior.ref_type='canonical_item' "
            "AND prior.ref_id=item.item_id AND prior.ref_thread_id=? WHERE prior.included=1 LIMIT 1",
            (tail.message_sequence, tail.message_sequence, tail.message_sequence, assembly_id, thread_id),
        ).fetchone() is not None

    @staticmethod
    def provider_preflight_members(
        connection: sqlite3.Connection, *, assembly_id: str, thread_id: str, view_id: str,
        tail: ProviderPreflightTail,
    ) -> list[tuple[str, int, str]]:
        """按冻结逻辑尾点取现有选集 owner 的候选范围。"""
        return connection.execute(
            "SELECT member.item_id,member.context_ordinal,member.source_kind FROM context_view_item_blocks refs "
            "CROSS JOIN context_membership_items member ON member.block_id=refs.block_id "
            "WHERE refs.view_id=? AND refs.block_ordinal>=? AND member.logical_item_ordinal>? "
            "AND member.visible=1 AND member.context_selected=1 "
            "AND NOT EXISTS (SELECT 1 FROM context_assembly_selections prior WHERE prior.assembly_id=? "
            "AND prior.ref_type='canonical_item' AND prior.ref_id=member.item_id "
            "AND prior.ref_thread_id=? AND prior.included=1) ORDER BY member.context_ordinal",
            (view_id, tail.block_ordinal, tail.logical_item_ordinal, assembly_id, thread_id),
        ).fetchall()

    @staticmethod
    def appended_tool_message_sequences(
        connection: sqlite3.Connection, *, assembly_id: str, thread_id: str, item_ids: tuple[str, ...],
        require_new_tool_groups: bool = False,
    ) -> list[int] | None:
        """按实际新增 canonical refs 查询消息序位及同 ModelCall 的原封存载体。"""
        suffix = connection.execute(
            "SELECT message.message_sequence, item.semantic_kind, "
            "json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id') "
            "FROM json_each(?) ref CROSS JOIN item_catalog item ON item.item_id=ref.value "
            "LEFT JOIN messages message ON message.jsonl_offset=item.jsonl_offset "
            "AND message.jsonl_length=item.jsonl_length ORDER BY ref.key", (json.dumps(item_ids),),
        ).fetchall()
        scopes = {scope for _, kind, scope in suffix if kind in {"tool_call", "tool_result"}}
        if None in scopes:
            # 没有 ModelCall 身份的导入工具消息沿精确选集验证。
            return None
        if not scopes:
            return []
        affected = connection.execute(
            "SELECT message.message_sequence FROM json_each(?) scope "
            "CROSS JOIN item_catalog item INDEXED BY item_catalog_model_tool_index "
            "ON json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id')=scope.value "
            "CROSS JOIN context_assembly_selections prior ON prior.assembly_id=? "
            "AND prior.ref_type='canonical_item' AND prior.ref_id=item.item_id AND prior.ref_thread_id=? "
            "CROSS JOIN messages message ON message.jsonl_offset=item.jsonl_offset "
            "AND message.jsonl_length=item.jsonl_length "
            "WHERE prior.included=1 ORDER BY prior.plan_ordinal",
            (json.dumps(sorted(scopes)), assembly_id, thread_id),
        ).fetchall()
        if require_new_tool_groups and affected:
            # 早期尚无实际编译结果。涉及旧组时须按当前完整选集完成载体择一。
            return None
        return [sequence for (sequence,) in affected] + [
            sequence for sequence, _, _ in suffix if sequence is not None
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
    @staticmethod
    def _include_tool_call_declarations(
        connection: sqlite3.Connection,
        sequences: Sequence[int],
    ) -> list[int]:
        """确保 view 中的工具结果始终带有对应的 assistant 工具声明。

        旧版本在增量 checkpoint 只携带 ToolMessage，或在并行工具组被拆成
        多段 delta 时，可能把结果范围写入 view，却漏掉父 view 中的
        AIMessage。Responses provider 会把这种状态编码为孤立
        ``function_call_output`` 并直接拒绝请求。tool_calls projection 是
        canonical 消息之外的配对索引；读取时补回声明序号不会修改 JSONL，
        也不会把缺少配对索引的损坏结果伪装成成功。
        """
        ordered = list(
            dict.fromkeys(
                strict_non_negative_int(sequence, field="message_sequence")
                for sequence in sequences
            )
        )
        if not ordered:
            return []
        rows: list[sqlite3.Row | tuple[object, ...]] = []
        for offset in range(0, len(ordered), 500):
            chunk = ordered[offset : offset + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows.extend(
                connection.execute(
                    "SELECT assistant_message_sequence FROM tool_calls "
                    f"WHERE result_message_sequence IN ({placeholders})",
                    tuple(chunk),
                ).fetchall()
            )
        present = set(ordered)
        missing: set[int] = set()
        for row in rows:
            if row[0] is None:
                continue
            assistant_sequence = strict_non_negative_int(
                row[0], field="tool_calls.assistant_message_sequence"
            )
            if assistant_sequence not in present:
                missing.add(assistant_sequence)
        if not missing:
            return ordered
        return sorted((*present, *missing))
    def _view_message_sequences_from_connection(
        self,
        connection: sqlite3.Connection,
        view_id: str,
        *,
        prefix: RolloutViewPrefix | None = None,
    ) -> list[int]:
        """仅按目标 canonical membership 选取消息；历史 range 图留给完整审计。"""
        view_id = strict_text(view_id, field="context_views.view_id")
        # 消息选集已冻结在目标 membership；祖先 range 图只在恢复和完整审计时遍历。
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
        rows = connection.execute(
            "SELECT member.item_id, item.semantic_kind, item.projection_manifest_json, "
            "message.message_sequence FROM context_view_item_blocks AS refs "
            "CROSS JOIN context_membership_items AS member ON member.block_id=refs.block_id "
            "CROSS JOIN item_catalog AS item ON item.item_id = member.item_id "
            "LEFT JOIN messages AS message ON message.jsonl_offset = item.jsonl_offset "
            "AND message.jsonl_length = item.jsonl_length "
            "WHERE refs.view_id = ? AND member.visible = 1 " + bounds
            + ("AND member.context_selected=1 ORDER BY member.context_ordinal" if messages_view
               else "ORDER BY member.logical_item_ordinal"),
            coordinates,
        ).fetchall()
        sequences: list[int] = []
        for item_id, semantic_kind, projection_manifest, sequence in rows:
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
        return (list(dict.fromkeys(sequences)) if prefix is not None
                else self._include_tool_call_declarations(connection, sequences))
