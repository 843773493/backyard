"""v2 catalog 的 Turn projection/page SQL 查询。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from typing import TYPE_CHECKING

from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
    strict_optional_non_negative_int,
    strict_optional_text,
    strict_text,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.primitives import (
        RolloutReadSnapshot,
    )


# 可见性先按 Turn 索引选 item，再查 membership；CROSS JOIN 固定此顺序，
# 避免每个候选 Turn 都从头扫描整个 view，所有 canonical/可见性条件保持独立核验。
VISIBLE_NORMAL_TURN_PREDICATE = (
    "EXISTS (SELECT 1 FROM turn_records AS canonical_turn "
    "JOIN item_catalog AS root ON root.item_id = canonical_turn.root_input_item_id "
    "JOIN context_view_items AS membership ON membership.item_id = root.item_id "
    "AND membership.view_id = cvt.view_id "
    "WHERE canonical_turn.turn_id = cvt.turn_id "
    "AND cvt.root_input_item_id = canonical_turn.root_input_item_id "
    "AND root.turn_id = canonical_turn.turn_id "
    "AND root.semantic_kind IN ('user_input', 'task_input') AND root.turn_scope = 'turn_root' "
    "AND root.status = 'completed' AND membership.source_kind = 'canonical' "
    "AND EXISTS (SELECT 1 FROM item_catalog AS visible_item "
    "CROSS JOIN context_view_items AS visible_membership "
    "WHERE visible_item.turn_id = canonical_turn.turn_id "
    "AND visible_membership.item_id = visible_item.item_id "
    "AND visible_membership.view_id = cvt.view_id "
    "AND visible_membership.visible = 1 AND visible_membership.source_kind = 'canonical' "
    "AND visible_item.turn_scope IN ('turn_root', 'turn_member')))"
)


def _turn_page_rows(rows: Iterable[tuple[object, ...]]) -> list[tuple[str, int, int, int, int]]:
    """只校验本页实际使用的 root 坐标，避免每次分页遍历整个 view。"""
    result: list[tuple[str, int, int, int, int]] = []
    previous_root: int | None = None
    for row in rows:
        if len(row) != 5:
            raise RuntimeError("Turn projection row 字段数量不一致")
        turn_id = strict_text(row[0], field="context_view_turns.turn_id")
        first_sequence = strict_non_negative_int(
            row[1], field=f"turns.first_message_sequence:{turn_id}"
        )
        last_sequence = strict_non_negative_int(
            row[2], field=f"turns.last_message_sequence:{turn_id}"
        )
        ordinal = strict_non_negative_int(
            row[3], field=f"context_view_turns.logical_turn_ordinal:{turn_id}"
        )
        root_ordinal = strict_non_negative_int(
            row[4], field=f"context_view_items.root_logical_item_ordinal:{turn_id}"
        )
        if first_sequence == 0 or last_sequence == 0 or last_sequence < first_sequence:
            raise RuntimeError(f"Turn projection message range 非法: {turn_id}")
        if ordinal == 0:
            raise RuntimeError(f"Turn projection logical ordinal 非法: {turn_id}")
        if previous_root is not None and root_ordinal <= previous_root:
            raise RuntimeError(f"context view projection integrity error: Turn root membership 顺序与 Turn ordinal 冲突: {turn_id}")
        previous_root = root_ordinal
        result.append((turn_id, first_sequence, last_sequence, ordinal, root_ordinal))
    return result


class TurnProjectionQueryMixin:
    """读取已提交 Turn projection/cursor，不承担业务 DTO 规则。"""

    def read_context_turn_page(
        self,
        snapshot: RolloutReadSnapshot,
        view_id: str,
        *,
        direction: str,
        anchor_ordinal: int | None,
        upper_ordinal: int | None,
        limit: int,
    ) -> tuple[list[tuple[str, int, int, int, int]], bool]:
        """按逻辑 Turn 序号执行 keyset 分页，并多读一行判断是否还有数据。"""
        view_id = strict_text(view_id, field="context_views.view_id")
        if direction not in {"tail", "before", "head", "after"}:
            raise ValueError(f"不支持的 Turn keyset 方向: {direction}")
        limit = strict_non_negative_int(limit, field="turn_page.limit")
        if limit < 1:
            raise ValueError("Turn keyset limit 必须大于 0")
        anchor_ordinal = strict_optional_non_negative_int(
            anchor_ordinal, field="turn_page.anchor_ordinal"
        )
        upper_ordinal = strict_optional_non_negative_int(
            upper_ordinal, field="turn_page.upper_ordinal"
        )
        if upper_ordinal == 0:
            raise ValueError("turn_page.upper_ordinal 必须大于 0")
        connection = self._snapshot_connection(snapshot)
        if (
            connection.execute(
                "SELECT 1 FROM context_views WHERE view_id = ?",
                (view_id,),
            ).fetchone()
            is None
        ):
            raise KeyError(f"context view 不存在: {view_id}")
        if upper_ordinal is None:
            return [], False
        query_limit = limit + 1
        params: list[object] = [view_id]
        where = "cvt.view_id = ? AND cvt.logical_turn_ordinal <= ?"
        params.append(upper_ordinal)
        order = "ASC"
        if direction == "tail":
            order = "DESC"
        elif direction == "before":
            if anchor_ordinal is None:
                raise ValueError("before keyset 必须提供 anchor_ordinal")
            where += " AND cvt.logical_turn_ordinal < ?"
            params.append(anchor_ordinal)
            order = "DESC"
        elif direction == "head":
            order = "ASC"
        elif direction == "after":
            if anchor_ordinal is None:
                raise ValueError("after keyset 必须提供 anchor_ordinal")
            where += " AND cvt.logical_turn_ordinal > ?"
            params.append(anchor_ordinal)
            order = "ASC"
        rows = connection.execute(
            f"SELECT cvt.turn_id, t.first_message_sequence, t.last_message_sequence, "
            "cvt.logical_turn_ordinal, root_membership.logical_item_ordinal "
            f"FROM context_view_turns cvt JOIN turns t ON t.turn_id = cvt.turn_id "
            "JOIN context_view_items AS root_membership ON root_membership.view_id = cvt.view_id "
            "AND root_membership.item_id = cvt.root_input_item_id "
            f"WHERE {where} AND {VISIBLE_NORMAL_TURN_PREDICATE} ORDER BY cvt.logical_turn_ordinal {order} LIMIT ?",
            (*params, query_limit),
        ).fetchall()
        has_more = len(rows) > limit
        selected = rows[:limit]
        if direction in {"tail", "before"}:
            selected.reverse()
        return _turn_page_rows(selected), has_more

    def read_context_turn_window(
        self,
        snapshot: RolloutReadSnapshot,
        view_id: str,
        *,
        anchor_ordinal: int,
        before: int,
        after: int,
    ) -> list[tuple[str, int, int, int, int]]:
        """只读取游标附近的逻辑 Turn，用于 around 请求。"""
        view_id = strict_text(view_id, field="context_views.view_id")
        anchor_ordinal = strict_non_negative_int(
            anchor_ordinal, field="turn_window.anchor_ordinal"
        )
        before = strict_non_negative_int(before, field="turn_window.before")
        after = strict_non_negative_int(after, field="turn_window.after")
        if anchor_ordinal < 1:
            raise ValueError("around keyset 参数非法")
        connection = self._snapshot_connection(snapshot)
        rows = connection.execute(
            "SELECT cvt.turn_id, t.first_message_sequence, t.last_message_sequence, "
            "cvt.logical_turn_ordinal, root_membership.logical_item_ordinal "
            "FROM context_view_turns cvt JOIN turns t ON t.turn_id = cvt.turn_id "
            "JOIN context_view_items AS root_membership ON root_membership.view_id = cvt.view_id "
            "AND root_membership.item_id = cvt.root_input_item_id "
            f"WHERE cvt.view_id = ? AND cvt.logical_turn_ordinal BETWEEN ? AND ? AND {VISIBLE_NORMAL_TURN_PREDICATE} "
            "ORDER BY cvt.logical_turn_ordinal",
            (view_id, max(1, anchor_ordinal - before), anchor_ordinal + after),
        ).fetchall()
        return _turn_page_rows(rows)

    def read_context_turn_ids(
        self,
        snapshot: RolloutReadSnapshot,
        view_id: str,
        turn_ids: Iterable[str],
    ) -> list[tuple[str, int, int, int, int]]:
        """按指定 Turn ID 读取当前 view 中存在的 Turn，并按逻辑序号排序。"""
        view_id = strict_text(view_id, field="context_views.view_id")
        ids = tuple(
            dict.fromkeys(
                strict_text(turn_id, field="turn_ids.turn_id") for turn_id in turn_ids
            )
        )
        if not ids:
            return []
        connection = self._snapshot_connection(snapshot)
        placeholders = ",".join("?" for _ in ids)
        rows = connection.execute(
            f"SELECT cvt.turn_id, t.first_message_sequence, t.last_message_sequence, "
            "cvt.logical_turn_ordinal, root_membership.logical_item_ordinal "
            f"FROM context_view_turns cvt JOIN turns t ON t.turn_id = cvt.turn_id "
            "JOIN context_view_items AS root_membership ON root_membership.view_id = cvt.view_id "
            "AND root_membership.item_id = cvt.root_input_item_id "
            f"WHERE cvt.view_id = ? AND cvt.turn_id IN ({placeholders}) AND {VISIBLE_NORMAL_TURN_PREDICATE} "
            "ORDER BY cvt.logical_turn_ordinal",
            (view_id, *ids),
        ).fetchall()
        return _turn_page_rows(rows)

    def read_queued_turn_roots(
        self, snapshot: RolloutReadSnapshot, turn_ids: Iterable[str],
    ) -> list[tuple[str, int, int]]:
        """定点读取初始执行尚未领取的原根；排队受理序号不充当 view 坐标。"""
        ids = tuple(dict.fromkeys(turn_ids))
        if not ids:
            return []
        return self._snapshot_connection(snapshot).execute(
            "SELECT record.turn_id, turn.user_message_sequence, record.turn_ordinal "
            "FROM turn_records record JOIN turns turn ON turn.turn_id=record.turn_id "
            "JOIN execution_queue queue ON queue.execution_id=record.initial_execution_id "
            "JOIN item_catalog root ON root.item_id=record.root_input_item_id "
            "JOIN messages message ON message.message_sequence=turn.user_message_sequence "
            "AND message.jsonl_offset=root.jsonl_offset AND message.jsonl_length=root.jsonl_length "
            "WHERE record.session_id=? AND record.thread_id=? AND record.status='open' "
            "AND record.initial_execution_id=record.last_execution_id "
            "AND queue.checkpoint_ns=? AND queue.phase='queued' AND queue.dispatch_order IS NULL "
            "AND root.turn_id=record.turn_id AND root.commit_id=queue.admission_commit_id "
            "AND root.turn_scope='turn_root' AND root.semantic_kind IN ('user_input','task_input') "
            "AND root.status='completed' AND message.turn_id=record.turn_id "
            "AND record.turn_id IN (" + ",".join("?" for _ in ids) + ")",
            (snapshot.session_id, snapshot.thread_id, snapshot.checkpoint_ns, *ids),
        ).fetchall()

    def _upsert_turn(
        self,
        connection: sqlite3.Connection,
        turn_id: str,
        sequence: int,
        message_id: str,
        role: str,
        branch_id: str,
        timestamp: str,
    ) -> None:
        """按消息推进 Turn 索引投影。

        ``timestamp`` 在首次创建投影时同时写入 ``created_at`` 和
        ``updated_at``；已有投影只用它推进 ``updated_at``。
        """
        turn_id = strict_text(turn_id, field="turns.turn_id")
        sequence = strict_non_negative_int(sequence, field="turns.message_sequence")
        if sequence == 0:
            raise ValueError(f"turns.message_sequence 必须为正数: {turn_id}")
        message_id = strict_text(message_id, field="turns.message_id")
        role = strict_text(role, field="turns.role")
        branch_id = strict_text(branch_id, field="turns.branch_id")
        timestamp = strict_text(timestamp, field="turns.updated_at")
        row = connection.execute(
            "SELECT first_message_sequence, last_message_sequence, user_message_sequence, final_message_sequence, final_message_id FROM turns WHERE turn_id = ?",
            (turn_id,),
        ).fetchone()
        if row is None:
            if role != "user" or turn_id.startswith("internal-"):
                return
            ordinal = strict_non_negative_int(
                connection.execute(
                    "SELECT COALESCE(MAX(turn_ordinal), 0) + 1 FROM turns"
                ).fetchone()[0],
                field="turns.turn_ordinal",
            )
            if ordinal == 0:
                raise RuntimeError("turns.turn_ordinal 必须为正数")
            connection.execute(
                "INSERT INTO turns(turn_id, turn_ordinal, turn_kind, branch_id, first_message_sequence, last_message_sequence, user_message_sequence, final_message_sequence, final_message_id, status, created_at, updated_at) VALUES (?, ?, 'normal', ?, ?, ?, ?, NULL, NULL, 'running', ?, ?)",
                (
                    turn_id,
                    ordinal,
                    branch_id,
                    sequence,
                    sequence,
                    sequence,
                    timestamp,
                    timestamp,
                ),
            )
            return
        first_sequence = strict_non_negative_int(
            row[0], field=f"turns.first_message_sequence: {turn_id}"
        )
        last_sequence = strict_non_negative_int(
            row[1], field=f"turns.last_message_sequence: {turn_id}"
        )
        user_sequence_stored = strict_optional_non_negative_int(
            row[2], field=f"turns.user_message_sequence: {turn_id}"
        )
        final_sequence = strict_optional_non_negative_int(
            row[3], field=f"turns.final_message_sequence: {turn_id}"
        )
        final_message_id = strict_optional_text(
            row[4], field=f"turns.final_message_id: {turn_id}"
        )
        if final_sequence is not None and final_message_id is None:
            raise RuntimeError(f"turns final message identity 缺失: {turn_id}")
        if first_sequence == 0 or last_sequence == 0:
            raise RuntimeError(f"turns message sequence 必须为正数: {turn_id}")
        if last_sequence < first_sequence:
            raise RuntimeError(f"turns message sequence 倒序: {turn_id}")
        user_sequence = (
            user_sequence_stored
            if user_sequence_stored is not None
            else sequence
            if role == "user"
            else None
        )
        reopened = (
            final_sequence is not None
            and role in {"assistant", "tool"}
            and sequence > final_sequence
        )
        updated = connection.execute(
            "UPDATE turns SET last_message_sequence = ?, user_message_sequence = COALESCE(user_message_sequence, ?), final_message_sequence = ?, final_message_id = ?, status = ?, updated_at = ? WHERE turn_id = ?",
            (
                sequence,
                user_sequence,
                None if reopened else final_sequence,
                None if reopened else final_message_id,
                "running"
                if reopened
                else "completed"
                if final_sequence is not None
                else "running",
                timestamp,
                turn_id,
            ),
        )
        if updated.rowcount != 1:
            raise RuntimeError(f"turns 更新失败: {turn_id}")
