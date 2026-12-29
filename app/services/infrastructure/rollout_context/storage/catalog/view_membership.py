"""canonical catalog 的 active context view item membership。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import utc_now_text
from app.services.infrastructure.rollout_context.storage.catalog.turn_coordinates import (
    add_turn_coordinate,
    freeze_turn_coordinates,
    update_turn_coordinate,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_ancestry import (
    store_view_lineage,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.block_pages import (
    page_in_set_sql,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.store import (
    BLOCK_SIZE,
    Member,
    append_members,
    clone_members,
    read_members,
    replace_members,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    CheckpointCursor,
    RolloutViewPrefix,
    ViewTail,
    _RolloutSQLiteConnection,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
    strict_optional_non_negative_int,
    strict_optional_text,
    strict_text,
)


@dataclass(frozen=True, slots=True)
class InputAppend:
    """同一读取快照见证的旧图消息和新根。写入前仍需复核活动分支及两份选集。"""

    messages_view: str
    active_view: str
    assembly_id: str
    item_id: str
    sequence: int


@dataclass(slots=True)
class ViewCatalog:
    """同一提交内两个 view 共用的定位结果，不共享其成员资格或排序。"""

    messages: dict[int, tuple[str | None, str]] = field(default_factory=dict)
    items: dict[str, tuple[int, str, str | None, str | None, str | None, str | None]] = field(default_factory=dict)
    turns: dict[str, tuple[str, int, int, int | None, int | None, str | None]] = field(default_factory=dict)
    cursor: CheckpointCursor | None = None


class RolloutViewMembershipMixin:
    """集中维护 view-local item ordinal，避免各写入入口各自分配顺序。"""

    @staticmethod
    def checkpoint_cursor(connection: sqlite3.Connection) -> CheckpointCursor | None:
        return connection.checkpoint_cursor if isinstance(connection, _RolloutSQLiteConnection) else None

    if TYPE_CHECKING:
        def _view_message_sequences_from_connection(
            self, connection: sqlite3.Connection, view_id: str, *, prefix: RolloutViewPrefix | None = None,
        ) -> list[int]: ...

        def _shared_fork_retains_view(self, connection: sqlite3.Connection, view_id: str) -> bool: ...

    @staticmethod
    def _active_context_view_id(
        connection: sqlite3.Connection,
        checkpoint_ns: str,
        branch_id: str | None = None,
    ) -> str | None:
        checkpoint_ns = strict_text(
            checkpoint_ns,
            field="checkpoint_namespace_state.checkpoint_ns",
            allow_empty=True,
        )
        branch_id = (
            strict_text(branch_id, field="branches.branch_id")
            if branch_id is not None
            else None
        )
        row = connection.execute(
            "SELECT target.branch_id,branch.head_view_id FROM (SELECT COALESCE(?,"
            "(SELECT active_branch_id FROM checkpoint_namespace_state WHERE checkpoint_ns=?)) AS branch_id) target "
            "LEFT JOIN branches branch ON branch.branch_id=target.branch_id AND branch.status='active'",
            (branch_id, checkpoint_ns),
        ).fetchone()
        if row[0] is None:
            return None
        strict_text(row[0], field="checkpoint_namespace_state.active_branch_id")
        return strict_optional_text(row[1], field="branches.head_view_id")

    def _writable_active_context_view_id(
        self,
        connection: sqlite3.Connection,
        checkpoint_ns: str,
        branch_id: str | None = None,
    ) -> str:
        """实际写入前隔离 checkpoint 或 Fork 保留的 head，并在同一事务发布 successor。"""
        view_id = self._active_context_view_id(connection, checkpoint_ns, branch_id)
        if view_id is None:
            raise RuntimeError(f"rollout namespace 缺少 active context view: {checkpoint_ns!r}")
        pinned = connection.execute(
            "SELECT 1 FROM checkpoints WHERE view_id = ? UNION ALL "
            "SELECT 1 FROM checkpoint_channel_bindings WHERE view_sequence = "
            "(SELECT creation_sequence FROM context_views WHERE view_id = ?) UNION ALL "
            "SELECT 1 FROM context_assemblies a JOIN context_assembly_ranges r USING(seal_sequence) "
            "WHERE a.snapshot_view_id=? LIMIT 1",
            (view_id, view_id, view_id),
        ).fetchone()
        if pinned is None and not self._shared_fork_retains_view(connection, view_id):
            return view_id
        branch = connection.execute(
            "SELECT branch_id FROM branches WHERE head_view_id = ? AND status = 'active'",
            (view_id,),
        ).fetchone()
        if branch is None:
            raise RuntimeError(f"active context view 缺少所属 branch: {view_id}")
        active_branch = strict_text(branch[0], field="branches.branch_id")
        timestamp = utc_now_text()
        successor = self._create_view(
            connection, active_branch, view_id, (), timestamp, view_kind="active"
        )
        published = connection.execute(
            "UPDATE branches SET head_view_id = ?, updated_at = ? "
            "WHERE branch_id = ? AND head_view_id = ? AND status = 'active'",
            (successor, timestamp, active_branch, view_id),
        )
        if published.rowcount != 1:
            raise RuntimeError(f"active successor head 发布失败: {active_branch}/{view_id}")
        return successor

    def _append_context_view_items(
        self,
        connection: sqlite3.Connection,
        *,
        checkpoint_ns: str,
        item_ids: Iterable[str],
        branch_id: str | None = None,
        require_view: bool = False,
        source_kind: Literal["canonical", "display_only"] = "canonical",
        context_selected: bool = True,
    ) -> bool:
        """把 canonical item 幂等加入 active view，并集中分配 item ordinal。

        ``context_view_items`` 是 view 的派生 membership；canonical item 的
        物理 ``item_sequence`` 只用于本次新成员的稳定候选排序，不能覆盖已
        存在的 view-local ordinal。缺失 catalog 或 ordinal 冲突直接报错，不能
        用 ``INSERT OR IGNORE`` 把索引损坏伪装成成功。
        """
        values = tuple(
            dict.fromkeys(
                strict_text(item_id, field="context_view_items.item_id")
                for item_id in item_ids
            )
        )
        if source_kind not in {"canonical", "display_only"}:
            raise ValueError(f"context view item source_kind 非法: {source_kind!r}")
        if not values:
            return False
        view_id = self._active_context_view_id(connection, checkpoint_ns, branch_id)
        if view_id is None:
            if require_view:
                raise RuntimeError(
                    f"rollout namespace 缺少 active context view: {checkpoint_ns!r}"
                )
            return False
        placeholders = ",".join("?" for _ in values)
        catalog_rows = connection.execute(
            f"SELECT item_id, semantic_kind, turn_id, turn_scope, execution_id "
            f"FROM item_catalog WHERE item_id IN ({placeholders}) "
            "ORDER BY item_sequence, item_id",
            values,
        ).fetchall()
        found = {
            strict_text(row[0], field="item_catalog.item_id") for row in catalog_rows
        }
        missing = tuple(item_id for item_id in values if item_id not in found)
        if missing:
            raise RuntimeError(
                "active view membership 缺少 canonical catalog item: "
                + ",".join(missing)
            )
        pending: list[str] = []
        for item_id, semantic_kind, turn_id, turn_scope, execution_id in catalog_rows:
            item_id = strict_text(item_id, field="item_catalog.item_id")
            semantic_kind = strict_text(
                semantic_kind, field=f"item_catalog.semantic_kind: {item_id}"
            )
            turn_id = strict_optional_text(
                turn_id, field=f"item_catalog.turn_id: {item_id}"
            )
            turn_scope = strict_optional_text(
                turn_scope, field=f"item_catalog.turn_scope: {item_id}"
            )
            if turn_scope not in {
                None,
                "turn_root",
                "turn_member",
                "ambient",
                "pending_next_turn",
            }:
                raise RuntimeError(f"item_catalog.turn_scope 非法: {item_id}")
            execution_id = strict_optional_text(
                execution_id, field=f"item_catalog.execution_id: {item_id}"
            )
            if source_kind == "canonical":
                if turn_scope not in {"turn_root", "turn_member"} and not (
                    semantic_kind == "runtime_notice" and turn_scope == "ambient"
                    and turn_id is None and execution_id is None
                ):
                    continue
            elif (
                execution_id is None
                or turn_id is not None
                or (
                    semantic_kind == "runtime_notice"
                    and turn_scope not in {"ambient", "pending_next_turn"}
                )
                or (
                    semantic_kind != "runtime_notice"
                    and turn_scope is not None
                )
            ):
                raise RuntimeError(
                    "display_only membership 必须引用已绑定 execution 的 Turn-less item: "
                    f"item_id={item_id}, semantic_kind={semantic_kind}, "
                    f"turn_scope={turn_scope}"
                )
            existing = connection.execute(
                "SELECT member.logical_item_ordinal,member.visible,member.source_kind FROM context_views view "
                "CROSS JOIN context_membership_item_ids member CROSS JOIN context_block_page_entries entry USING(block_id) "
                f"WHERE view.view_id=? AND member.item_id=? AND {page_in_set_sql('entry', 'view.block_set_sequence')}",
                (view_id, item_id),
            ).fetchone()
            if existing is not None:
                strict_non_negative_int(
                    existing[0],
                    field=f"context_view_items.logical_item_ordinal: {item_id}",
                )
                if (
                    existing[1] != 1
                    or strict_text(
                        existing[2], field=f"context_view_items.source_kind: {item_id}"
                    )
                    != source_kind
                ):
                    raise RuntimeError(
                        "context view item 已有不同 membership 身份: "
                        f"view_id={view_id}, item_id={item_id}, source_kind={source_kind}"
                    )
                continue
            pending.append(item_id)
        if not pending:
            return False
        cursor = self.checkpoint_cursor(connection)
        frozen = cursor.history if cursor else None
        source_view = view_id
        view_id = self._writable_active_context_view_id(
            connection, checkpoint_ns, branch_id
        )
        if frozen and frozen.view_id == source_view and view_id != source_view:
            # 首次写入的 successor 刚从同一冻结选集克隆，沿用完整选集计算过的两套坐标。
            next_ordinal, next_context = frozen.next_logical, frozen.next_context
        else:
            # context 顺序可按 selection 独立重排；末块的 context 坐标不能代表全局最大值。
            next_ordinal, next_context = connection.execute(
                "SELECT COALESCE(MAX(member.logical_item_ordinal), -1) + 1, "
                "COALESCE(MAX(member.context_ordinal), -1) + 1 FROM context_view_item_blocks refs "
                "CROSS JOIN context_membership_items member USING(block_id) WHERE refs.view_id=?",
                (view_id,),
            ).fetchone()
        next_ordinal = strict_non_negative_int(
            next_ordinal,
            field="context_view_items.logical_item_ordinal",
        )
        # display_only 区分展示来源，不取消上下文资格；pending notice 仍须由
        # execution fence 和 acceptance 消费选集决定是否进入本次请求。
        append_members(connection, view_id, (
            (item_id, next_ordinal + offset, 1, source_kind, int(context_selected),
             next_context + offset if context_selected else None)
            for offset, item_id in enumerate(pending)
        ))
        return True

    @staticmethod
    def _stream_checkpoint_tail(
        connection: sqlite3.Connection, cursor: CheckpointCursor, active_view_id: str,
    ) -> bool:
        """同一 Turn 的 stream 可先于图消息提交。前缀目录必须相同，只对照发生变化的尾块。"""
        tail = cursor.history
        pages = connection.execute(
            "SELECT old.page_id,new.page_id,dst.set_sequence,old.page_ordinal FROM context_views parent "
            "JOIN context_views active ON active.parent_view_id=parent.view_id "
            "JOIN context_block_sets src ON src.set_sequence=parent.block_set_sequence "
            "JOIN context_block_sets dst ON dst.set_sequence=active.block_set_sequence "
            "JOIN context_block_page_refs old ON old.owner_set=src.set_sequence "
            "JOIN context_block_set_pages new ON new.set_sequence=dst.set_sequence "
            "WHERE parent.view_id=? AND active.view_id=? AND active.view_kind='active' "
            "AND active.turn_set_sequence=parent.turn_set_sequence AND active.head_turn_id=parent.head_turn_id "
            "AND (src.prefix_end=0 OR src.directory_id=dst.directory_id) AND src.prefix_end<=dst.prefix_end "
            "AND old.page_ordinal=new.page_ordinal", (tail.view_id, active_view_id),
        ).fetchone()
        if not pages:
            return False
        previous, current = (
            connection.execute(
                "SELECT block_ordinal,block_id FROM context_block_page_entries WHERE page_id=? ORDER BY block_ordinal",
                (page,),
            ).fetchall() for page in pages[:2]
        )
        if not previous or previous[:-1] != current[:len(previous) - 1]:
            return False
        # 末块可能不足一块，已有成员的展示、选择和顺序均不可改变。
        old_tail = connection.execute(
            "SELECT item_sequence,logical_item_ordinal,visible,source_kind,context_selected,context_ordinal "
            "FROM context_membership_items WHERE block_id=? ORDER BY member_index", (previous[-1][1],),
        ).fetchall()
        rows = connection.execute(
            "SELECT member.item_sequence,logical_item_ordinal,visible,member.source_kind,context_selected,context_ordinal,"
            "item.turn_id,item.turn_scope,item.semantic_kind,item.item_id,message.message_sequence,"
            "CASE WHEN message.message_sequence IS NULL THEN "
            "json_extract(item.projection_manifest_json,'$.projection_group.ordinal')+1 "
            "< json_extract(item.projection_manifest_json,'$.projection_group.size') END "
            "FROM context_block_set_pages pages CROSS JOIN context_block_page_entries entry USING(page_id) "
            "CROSS JOIN context_membership_items member USING(block_id) CROSS JOIN item_catalog item USING(item_sequence) "
            "LEFT JOIN messages message ON message.jsonl_offset=item.jsonl_offset AND message.jsonl_length=item.jsonl_length "
            "WHERE pages.set_sequence=? AND pages.page_ordinal>=? AND entry.block_ordinal>=? "
            "ORDER BY entry.block_ordinal,member.member_index", (pages[2], pages[3], previous[-1][0]),
        ).fetchall()
        if [row[:6] for row in rows[:len(old_tail)]] != old_tail:
            return False
        logical, context = tail.next_logical, tail.next_context
        added = rows[len(old_tail):]
        head = tail.head_sequence
        for _, ordinal, visible, source, selected, position, turn, scope, kind, _, sequence, companion in added:
            if (not visible or source != "canonical" or ordinal != logical or selected and position != context
                    or turn != tail.turn_id or scope != "turn_member"
                    or kind not in {"assistant_output", "reasoning", "tool_call", "tool_result"}
                    or sequence is None and kind != "reasoning" and not companion
                    or sequence is not None and sequence <= head):
                return False
            if sequence is not None:
                head = sequence
            logical += 1
            context += selected
        cursor.stream += tuple(row[-3:-1] for row in added)
        cursor.history = ViewTail(active_view_id, tail.turn_id, logical, context, tail.head_sequence)
        return True

    @staticmethod
    def _input_view_tails(
        connection: sqlite3.Connection, root: InputAppend, *, branch: str, checkpoint: str,
        history: str, turn: str, execution: str, count: int,
    ) -> tuple[ViewTail, ViewTail, str] | None:
        # 接纳已经复制原历史并发布根及其 Turn 坐标。只复用它的直接后继，不能把
        # 未进入图的 stream 成员或历史的完整 Turn 数当成 messages 的坐标。
        row = connection.execute(
            "SELECT h.head_message_sequence,member.logical_item_ordinal,member.context_ordinal,"
            "m.head_turn_id,m.head_message_sequence,runtime.submitted_message_ranges_json "
            "FROM branches b JOIN context_views h ON h.view_id=b.head_view_id "
            "JOIN checkpoint_runtime runtime ON runtime.checkpoint_id=b.head_checkpoint_id "
            "JOIN context_views m ON m.view_id=? AND m.branch_id=b.branch_id "
            "JOIN turns t ON t.turn_id=h.head_turn_id JOIN turn_records r USING(turn_id) "
            "JOIN messages msg ON msg.message_sequence=t.user_message_sequence "
            "JOIN context_view_items member ON member.view_id=h.view_id AND member.item_id=r.root_input_item_id "
            "WHERE b.branch_id=? AND b.head_checkpoint_id=? AND h.view_id=? AND h.parent_view_id=? "
            "AND h.view_kind='active' AND m.view_kind='checkpoint_messages' "
            "AND t.turn_id=? AND t.first_message_sequence=t.last_message_sequence AND t.final_message_sequence IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM turns old WHERE old.turn_id=m.head_turn_id "
            "AND old.final_message_sequence IS NOT NULL AND NOT EXISTS ("
            "SELECT 1 FROM messages final JOIN item_catalog item USING(jsonl_offset,jsonl_length) "
            "JOIN context_view_items v ON v.item_id=item.item_id AND v.view_id=m.view_id "
            "WHERE final.message_sequence=old.final_message_sequence AND v.visible=1)) "
            "AND msg.execution_id=? AND msg.message_sequence=? AND r.root_input_item_id=? "
            "AND member.source_kind='canonical' AND member.visible=1 AND member.context_selected=1 "
            "AND NOT EXISTS (SELECT 1 FROM messages other WHERE other.message_id=msg.message_id "
            "AND other.message_sequence<>msg.message_sequence) "
            "AND NOT EXISTS (SELECT 1 FROM context_view_items later WHERE later.view_id=h.view_id "
            "AND later.logical_item_ordinal>member.logical_item_ordinal) "
            # 消息视图的坐标可能独立于展示顺序。仅在同一次遍历同时证明数量和
            # 所有成员的资格后才继承，直接读块内坐标，无需再关联每条历史的正文目录。
            "AND (SELECT COUNT(*)=? AND COUNT(*)=COUNT(*) FILTER (WHERE old.visible=1 "
            "AND old.source_kind='canonical' AND old.logical_item_ordinal=old.context_ordinal "
            "AND old.context_selected=1) FROM context_view_item_blocks refs "
            "CROSS JOIN context_membership_items old USING(block_id) WHERE refs.view_id=m.view_id)",
            (root.messages_view, branch, checkpoint, root.active_view, history, turn, execution,
             root.sequence, root.item_id, count),
        ).fetchone()
        if row is None or max(row[0], row[4]) >= root.sequence:
            return None
        return (ViewTail(root.active_view, turn, row[1] + 1, row[2] + 1, row[0]),
                ViewTail(root.messages_view, row[3], count, count, row[4]), row[5])

    @staticmethod
    def _append_checkpoint_view(
        connection: sqlite3.Connection, tail: ViewTail, item_ids: Sequence[str],
        head_sequence: int, timestamp: str, *, messages: bool, new_turn: str | None = None,
    ) -> ViewTail:
        """复制不可变页引用并写尾块。新根必须独立推进消息视图的 Turn 坐标。"""
        if not item_ids and head_sequence == tail.head_sequence:
            return tail
        view_id = "view-" + create_uuid_hex()
        header = connection.execute(
            "INSERT INTO context_views(view_id,branch_id,parent_view_id,view_kind,head_turn_id,"
            "head_message_sequence,logical_turn_count,created_at,turn_set_sequence) "
            "SELECT ?,branch_id,?,?,head_turn_id,?,logical_turn_count,?,turn_set_sequence "
            "FROM context_views WHERE view_id=? AND head_turn_id IS ?",
            (view_id, None if messages else tail.view_id, "checkpoint_messages" if messages else "checkpoint",
             head_sequence, timestamp, tail.view_id, tail.turn_id),
        )
        if header.rowcount != 1:
            raise RuntimeError(f"checkpoint 追加的父视图已变化: {tail.view_id}")
        if not messages:
            store_view_lineage(connection, view_id)
        clone_members(connection, tail.view_id, view_id)
        append_members(connection, view_id, (
            (item_id, tail.next_logical + offset, 1, "canonical", 1, tail.next_context + offset)
            for offset, item_id in enumerate(item_ids)
        ), inherit_roots=messages and new_turn is None)
        if new_turn is not None:
            # 上轮最终正文可能晚于其图检查点提交。只更新图中已有的上轮坐标，
            # 历史中独有的、不完整的工具 Turn 保持缺席。
            if tail.turn_id is not None:
                user, final, root = connection.execute(
                    "SELECT t.user_message_sequence,t.final_message_sequence,r.root_input_item_id "
                    "FROM turns t JOIN turn_records r USING(turn_id) WHERE t.turn_id=?", (tail.turn_id,),
                ).fetchone()
                if final is not None:
                    update_turn_coordinate(connection, view_id, tail.turn_id, user, final, root)
            ordinal, = connection.execute(
                "UPDATE context_views SET logical_turn_count=logical_turn_count+1,head_turn_id=? "
                "WHERE view_id=? RETURNING logical_turn_count", (new_turn, view_id),
            ).fetchone()
            add_turn_coordinate(connection, view_id, (new_turn, ordinal, head_sequence, None, item_ids[0]))
        return ViewTail(view_id, new_turn or tail.turn_id, tail.next_logical + len(item_ids),
                        tail.next_context + len(item_ids), head_sequence, tail.incomplete_turn_id)

    def _create_view(
        self,
        connection: sqlite3.Connection,
        branch_id: str,
        parent_view_id: str | None,
        visible_sequences: Sequence[int],
        timestamp: str,
        *,
        view_kind: str = "checkpoint",
        ordered_context_item_ids: Sequence[str] | None = None,
        parent_prefix: RolloutViewPrefix | None = None,
        previous_messages_view: str | None = None,
        history_members: list[Member] | None = None,
        catalog: ViewCatalog | None = None,
    ) -> str:
        branch_id = strict_text(branch_id, field="context_views.branch_id")
        parent_view_id = strict_optional_text(
            parent_view_id, field="context_views.parent_view_id"
        )
        timestamp = strict_text(timestamp, field="context_views.created_at")
        view_kind = strict_text(view_kind, field="context_views.view_kind")
        view_id = "view-" + create_uuid_hex()
        sequence_values = tuple(
            dict.fromkeys(
                strict_non_negative_int(value, field="messages.message_sequence")
                for value in visible_sequences
            )
        )
        if any(value == 0 for value in sequence_values):
            raise ValueError("messages.message_sequence 必须为正数")
        parent_sequences: tuple[int, ...] = ()
        inherits_members = parent_view_id is not None and view_kind in {"checkpoint", "checkpoint_messages", "compaction"}
        if inherits_members:
            parent_sequences = tuple(self._view_message_sequences_from_connection(connection, parent_view_id))
        if view_kind == "active" and (parent_view_id is None or sequence_values):
            raise ValueError("active successor 必须严格复制一个既有 parent view")
        same_messages = (
            view_kind == "checkpoint_messages" and parent_view_id is not None
            and sequence_values == parent_sequences and ordered_context_item_ids is None and parent_prefix is None
        )
        if same_messages and connection.execute(
            "SELECT 1 FROM context_views WHERE view_id=? AND branch_id=? AND view_kind='checkpoint_messages'",
            (parent_view_id, branch_id),
        ).fetchone():
            return parent_view_id
        if view_kind == "active" or same_messages:
            header = connection.execute(
                "INSERT INTO context_views(view_id, branch_id, parent_view_id, view_kind, "
                "head_turn_id, head_message_sequence, logical_turn_count, control_sequence, created_at, turn_set_sequence) "
                "SELECT ?, ?, ?, ?, head_turn_id, head_message_sequence, "
                "logical_turn_count, control_sequence, ?, turn_set_sequence FROM context_views WHERE view_id = ?",
                (view_id, branch_id, parent_view_id, view_kind, timestamp, parent_view_id),
            )
            if header.rowcount != 1:
                raise RuntimeError(f"context view 克隆的 parent 不存在: {parent_view_id}")
            clone_members(connection, parent_view_id, view_id)
            store_view_lineage(connection, view_id)
            return view_id
        materialized_sequences = tuple(dict.fromkeys((*parent_sequences, *sequence_values)))
        # 同批元数据交给 SQLite 一次编码、Python 一次解码；避免多个 checkpoint
        # worker 为每一行反复切换 GIL，长时间占用各自 Thread 的写锁。
        if catalog is None:
            catalog = ViewCatalog()
        missing = [sequence for sequence in materialized_sequences if sequence not in catalog.messages]
        if missing:
            found = json.loads(connection.execute(
                # 一次取回 Turn 与 canonical locator，避免再遍历消息并逐条查 catalog。
                # 按消息聚合仍区分 locator 缺失和重复，不能用任意一条匹配掩盖损坏。
                "SELECT json_group_array(json_array(message_sequence,turn_id,message_id,item_id,item_count)) FROM ("
                "SELECT m.message_sequence,m.turn_id,m.message_id,MIN(item.item_id) AS item_id,COUNT(item.item_id) AS item_count "
                "FROM messages m LEFT JOIN item_catalog item "
                "ON item.jsonl_offset=m.jsonl_offset AND item.jsonl_length=m.jsonl_length "
                "WHERE m.message_sequence IN ("
                + ",".join("?" for _ in missing)
                + ") GROUP BY m.message_sequence ORDER BY m.message_sequence)",
                missing,
            ).fetchone()[0])
            if len(found) != len(missing):
                raise RuntimeError(f"context view 引用了不存在的 message: view_id={view_id}")
            for sequence, turn_id, message_id, item_id, item_count in found:
                message_id = strict_text(message_id, field="messages.message_id")
                if item_count == 0:
                    raise RuntimeError(f"message projection 缺少 canonical item: {message_id}")
                if item_count != 1:
                    raise RuntimeError(
                        f"message projection 对应多个 canonical item: message_id={message_id}, count={item_count}"
                    )
                catalog.messages[sequence] = (turn_id, strict_text(item_id, field="item_catalog.item_id"))
        selected_turns: dict[str, None] = {}
        for sequence in materialized_sequences:
            turn_id = strict_optional_text(catalog.messages[sequence][0], field="messages.turn_id")
            if turn_id is not None:
                selected_turns[turn_id] = None
        # 先按父 view 定位选集页。逐 Turn LEFT JOIN 展开的选集会反复物化整库坐标。
        parent_turns = connection.execute(
            "SELECT turn.turn_id,coordinate.logical_turn_ordinal,coordinate.user_message_sequence,"
            "coordinate.final_message_sequence,root.item_id "
            "FROM context_views parent CROSS JOIN context_turn_set_pages page ON page.set_sequence=parent.turn_set_sequence "
            "CROSS JOIN context_turn_page_coordinates coordinate USING(page_id) "
            "CROSS JOIN turns turn USING(turn_ordinal) "
            "LEFT JOIN item_catalog root ON root.item_sequence=coordinate.root_item_sequence "
            "WHERE parent.view_id=? ORDER BY page.page_ordinal,coordinate.logical_turn_ordinal",
            (parent_view_id,),
        ).fetchall() if parent_view_id is not None else []
        parent_turn_by_id = {row[0]: row for row in parent_turns}
        rows: list[tuple[str, int, int, int | None, str | None]] = []
        sequence_set = set(materialized_sequences)
        parent_turn_sequences: dict[str, set[int]] = {}
        if history_members is not None:
            # 历史 view 的 parent_sequences 已覆盖所有可见消息。messages 通道只含选中项，
            # 其余分支仍须按父 view 的全部可见消息核验 Turn 是否完整。
            for sequence in parent_sequences:
                turn = catalog.messages[sequence][0]
                if turn is not None:
                    parent_turn_sequences.setdefault(turn, set()).add(sequence)
        elif parent_view_id is not None and parent_prefix is None:
            # 只按冻结父 view 读一次；不能逐 Turn 扫 view，也不能从全物理 Turn
            # 读完所有已被 rewind 排除的消息后才回头核 membership。
            for turn, sequence in json.loads(connection.execute(
                "SELECT json_group_array(json_array(message.turn_id,message.message_sequence)) "
                "FROM context_view_items member "
                "CROSS JOIN item_catalog item ON item.item_id=member.item_id "
                "CROSS JOIN messages message ON message.jsonl_offset=item.jsonl_offset "
                "AND message.jsonl_length=item.jsonl_length "
                "WHERE member.view_id=? AND member.visible=1 AND message.turn_id IS NOT NULL",
                (parent_view_id,),
            ).fetchone()[0]):
                parent_turn_sequences.setdefault(strict_text(turn, field="messages.turn_id"), set()).add(
                    strict_non_negative_int(sequence, field="messages.message_sequence"),
                )
        # 同次提交只共享 Turn 的物理坐标。是否完整、可见及其顺序由每个 view 独立判断。
        missing_turns = [turn for turn in selected_turns if turn not in catalog.turns]
        if missing_turns:
            for turn_row in connection.execute(
                "SELECT turn.turn_id,turn.turn_kind,turn.first_message_sequence,turn.last_message_sequence,"
                "turn.user_message_sequence,turn.final_message_sequence,record.root_input_item_id "
                "FROM turns turn LEFT JOIN turn_records record ON record.turn_id=turn.turn_id "
                "WHERE turn.turn_id IN (SELECT value FROM json_each(?))", (json.dumps(missing_turns),),
            ):
                catalog.turns[turn_row[0]] = turn_row[1:]
        # 未继承的 Turn 至少有一条已定位的消息。按 Turn 索引只找首个未选序号，
        # 不展开被排除的尾部，也不能用连续范围推断并发消息是否完整。
        new_turns = [turn for turn in selected_turns if turn not in parent_turn_by_id]
        omitted_messages = dict(connection.execute(
            "SELECT requested.value,(SELECT message_sequence FROM messages WHERE turn_id=requested.value "
            "AND message_sequence NOT IN (SELECT value FROM json_each(?)) ORDER BY message_sequence LIMIT 1) "
            "FROM json_each(?) requested",
            (json.dumps(materialized_sequences), json.dumps(new_turns)),
        )) if new_turns else {}
        for value in selected_turns:
            row = catalog.turns.get(value)
            if row is None:
                raise RuntimeError(f"message Turn projection 缺失: {value}")
            turn_kind = strict_text(row[0], field=f"turns.turn_kind: {value}")
            first_sequence = strict_non_negative_int(
                row[1], field=f"turns.first_message_sequence: {value}"
            )
            last_sequence = strict_non_negative_int(
                row[2], field=f"turns.last_message_sequence: {value}"
            )
            user_sequence = strict_optional_non_negative_int(
                row[3], field=f"turns.user_message_sequence: {value}"
            )
            final_sequence = strict_optional_non_negative_int(
                row[4], field=f"turns.final_message_sequence: {value}"
            )
            if turn_kind != "normal" or user_sequence is None:
                continue
            if (
                first_sequence == 0
                or last_sequence == 0
                or last_sequence < first_sequence
                or final_sequence is not None
                and final_sequence < user_sequence
            ):
                raise RuntimeError(f"Turn message sequence 索引非法: {value}")
            # 完整性相对于冻结来源 view 判断；全局 catalog 还包含其它分支、
            # 被替换版本及 fork 的增量恢复 backing，不能要求它们全部可见。
            # 新出现的 Turn 才使用当前已提交消息；并发序号仍不能按连续范围推断。
            inherited_turn = parent_turn_by_id.get(value)
            if inherited_turn is not None and parent_prefix is not None:
                omitted = connection.execute(
                    "SELECT 1 FROM messages message INDEXED BY messages_turn_index CROSS JOIN item_catalog item "
                    "ON item.jsonl_offset=message.jsonl_offset AND item.jsonl_length=message.jsonl_length "
                    "CROSS JOIN context_membership_items member ON member.item_sequence=item.item_sequence "
                    "CROSS JOIN context_view_item_blocks refs ON refs.block_id=member.block_id AND refs.view_id=? "
                    "WHERE message.turn_id=? AND member.visible=1 AND member.logical_item_ordinal>? LIMIT 1",
                    (parent_view_id, value, parent_prefix.last_included_ordinal),
                ).fetchone()
                if user_sequence not in sequence_set or omitted is not None:
                    continue
            elif inherited_turn is not None:
                turn_sequences = parent_turn_sequences.get(value)
                if not turn_sequences or not turn_sequences.issubset(sequence_set):
                    continue
            elif (missing_sequence := omitted_messages[value]) is not None:
                strict_non_negative_int(missing_sequence, field=f"messages.message_sequence: {value}")
                continue
            # 复用同一查询中已校验的 Turn 坐标与 root，不再逐 Turn 回读、重复解码。
            # 前缀 fork 的隐藏 final 仍按父 view 判断；本来没有 final 时无需查父指针。
            if final_sequence is not None and final_sequence not in sequence_set:
                if inherited_turn is None or inherited_turn[3] is not None:
                    raise RuntimeError(f"context view 丢失 canonical final message: {view_id}/{value}")
                final_sequence = None
            ordinal = (
                strict_non_negative_int(inherited_turn[1], field="context_view_turns.logical_turn_ordinal")
                if inherited_turn is not None else 0
            )
            rows.append((
                value, ordinal, user_sequence, final_sequence,
                strict_text(row[5], field="turn_records.root_input_item_id") if row[5] is not None else None,
            ))
        turn_ids = [row[0] for row in rows]
        members = []
        # 两种 view 的选集独立。历史还含未进入 messages 的 stream 组，消息只取其真实 anchor。
        candidate_item_ids = {catalog.messages[sequence][1] for sequence in materialized_sequences}
        if ordered_context_item_ids is not None:
            candidate_item_ids.update(ordered_context_item_ids)
        # provider block item 没有独立的 message_sequence；它们仍属于同一
        # Turn 的 active context view。message mirror 与 block item 必须先合并，
        # 再按 canonical item_sequence 排序，不能把 block item 盲目追加到旧
        # LangChain message 顺序之后；否则 assistant tool_call 会落到 tool
        # result 之后，provider/history projector 得到非法因果顺序。
        # 完整继承时，下方的父成员查询已包含该 Turn 的所有可见 block。
        if turn_ids and not inherits_members and view_kind != "checkpoint_messages" and parent_prefix is None:
            placeholders = ",".join("?" for _ in turn_ids)
            block_items = connection.execute(
                "SELECT item.item_id FROM item_catalog item "
                "JOIN context_view_items member ON member.item_id=item.item_id "
                f"WHERE member.view_id=? AND member.visible=1 AND item.turn_id IN ({placeholders}) "
                "ORDER BY member.logical_item_ordinal"
                if parent_view_id is not None else
                f"SELECT item_id FROM item_catalog WHERE turn_id IN ({placeholders}) ORDER BY item_sequence, item_id",
                (parent_view_id, *turn_ids) if parent_view_id is not None else tuple(turn_ids),
            ).fetchall()
            candidate_item_ids.update(
                strict_text(item_id, field="item_catalog.item_id")
                for (item_id,) in block_items
            )
        display_only_item_ids: set[str] = set()
        parent_item_order: list[str] = []
        parent_context_order: list[str] = []
        inherited_members: dict[str, tuple[str, int, int, str, int, int | None]] = {}
        backing_only_ids: set[str] = set()
        parent_members = []
        if parent_prefix is not None:
            parent_members = [
                member for member in read_members(connection, parent_prefix.view_id, prefix=parent_prefix)
                if member[2] == 1 and (member[3] == "canonical" or member[0] in parent_prefix.retained_notice_ids)
            ]
            inherited_members = {row[0]: row for row in parent_members}
            parent_item_order = list(inherited_members)
            parent_context_order = parent_item_order
            candidate_item_ids.update(parent_item_order)
        elif inherits_members:
            parent_members = history_members if history_members is not None else read_members(connection, parent_view_id)
            inherited_members = {row[0]: row for row in parent_members}
            backing_only_ids = {row[0] for row in parent_members if row[2] == 0}
            parent_item_order = [row[0] for row in parent_members]
            if ordered_context_item_ids is None:
                parent_context_order = [row[0] for row in sorted(
                    (row for row in parent_members if row[2] == 1 and row[4] == 1),
                    key=lambda row: strict_non_negative_int(row[5], field="context_view_items.context_ordinal"),
                )]
            candidate_item_ids.update(parent_item_order)
            display_only_item_ids = {
                strict_text(row[0], field="context_view_items.item_id")
                for row in parent_members if row[3] == "display_only"
            }
        if candidate_item_ids:
            missing_items = candidate_item_ids.difference(catalog.items)
            if missing_items:
                placeholders = ",".join("?" for _ in missing_items)
                found = json.loads(connection.execute(
                    "SELECT json_group_array(json_array(i.item_id,i.item_sequence,i.semantic_kind,i.turn_id,i.turn_scope,"
                    "i.execution_id,s.status)) FROM item_catalog i LEFT JOIN execution_steers s ON s.item_id=i.item_id "
                    f"WHERE i.item_id IN ({placeholders})", tuple(missing_items),
                ).fetchone()[0])
                catalog.items.update((row[0], tuple(row[1:])) for row in found)
            # 展示坐标沿用父视图并按物理位置追加。消息通道的摘要可能先于更早落盘的尾部。
            candidate_item_ids.intersection_update(catalog.items)
            appended = sorted(
                candidate_item_ids.difference(inherited_members), key=lambda key: (catalog.items[key][0], key),
            )
            ordered_items = [key for key in parent_item_order if key in candidate_item_ids] + appended
            if ordered_context_item_ids is not None:
                context_order = list(ordered_context_item_ids)
            elif view_kind == "checkpoint_messages" and not inherits_members:
                context_order = [catalog.messages[sequence][1] for sequence in sequence_values]
            else:
                context_order = [key for key in parent_context_order if key in candidate_item_ids] + appended
            if len(context_order) != len(set(context_order)) or set(context_order) - candidate_item_ids:
                raise ValueError("context selection 含重复或不属于该历史 view 的 item")
            # 显式 checkpoint/compaction 选集也不能把未应用补充输入重新提升为模型输入。
            context_order = [
                key for key in context_order if key not in backing_only_ids and catalog.items[key][5] in (None, "applied")
            ]
            if parent_view_id is not None and (history_members is None or any(
                item_id in inherited_members and not inherited_members[item_id][4] for item_id in context_order
            )):
                placeholders = ",".join("?" for _ in candidate_item_ids)
                # 重建选集不能重新采用来源 view 已排除的失败或截断模型输出。
                excluded_outputs = {row[0] for row in connection.execute(
                    "SELECT member.item_id FROM context_view_items member "
                    "JOIN item_catalog i ON i.item_id=member.item_id JOIN model_calls m "
                    "ON m.model_call_id=json_extract(i.projection_manifest_json,'$.projection_identity.model_call_id') "
                    "WHERE member.view_id=? AND member.context_selected=0 AND m.outcome IN ('interrupted','failed') "
                    f"AND i.item_id IN ({placeholders})",
                    (parent_view_id, *candidate_item_ids),
                )}
                context_order = [item_id for item_id in context_order if item_id not in excluded_outputs]
            context_ordinals = {item_id: ordinal for ordinal, item_id in enumerate(context_order)}
            # 展示坐标跨普通 checkpoint 保持稳定；不可见 backing 也保留原行，
            # 使连续空 checkpoint 不丢失高水位，且不会因 raw message 候选而复活。
            next_logical_item_ordinal = max((row[1] for row in inherited_members.values()), default=-1) + 1
            for item_id in ordered_items:
                _, semantic_kind, turn_id, turn_scope, execution_id, _ = catalog.items[item_id]
                if item_id in backing_only_ids:
                    members.append(inherited_members[item_id])
                    continue
                inherited = inherited_members.get(item_id)
                item_id = strict_text(item_id, field="item_catalog.item_id")
                semantic_kind = strict_text(
                    semantic_kind, field=f"item_catalog.semantic_kind:{item_id}"
                )
                turn_id = strict_optional_text(
                    turn_id, field=f"item_catalog.turn_id:{item_id}"
                )
                turn_scope = strict_optional_text(
                    turn_scope, field=f"item_catalog.turn_scope:{item_id}"
                )
                execution_id = strict_optional_text(
                    execution_id, field=f"item_catalog.execution_id:{item_id}"
                )
                source_kind = (
                    "display_only"
                    if item_id in display_only_item_ids or (
                        turn_id is None
                        and execution_id is not None and turn_scope not in {"turn_root", "turn_member"}
                    )
                    else "canonical"
                )
                if source_kind == "display_only":
                    if (
                        turn_id is not None
                        or execution_id is None
                        or (
                            semantic_kind == "runtime_notice"
                            and turn_scope not in {"ambient", "pending_next_turn"}
                        )
                        or (
                            semantic_kind != "runtime_notice"
                            and turn_scope is not None
                        )
                    ):
                        raise RuntimeError(
                            "父 context view 的 display_only membership 指向非法 runtime item: "
                            f"view_id={parent_view_id}, item_id={item_id}"
                        )
                elif turn_scope not in {"turn_root", "turn_member"} and not (
                    semantic_kind == "runtime_notice" and turn_scope == "ambient"
                    and turn_id is None and execution_id is None
                ):
                    # Turn-less internal checkpoint message 不会因为进入
                    # LangGraph messages channel 而变成 canonical history。
                    continue
                if inherited is None:
                    logical_item_ordinal = next_logical_item_ordinal
                    next_logical_item_ordinal += 1
                else:
                    logical_item_ordinal = inherited[1]
                members.append((item_id, logical_item_ordinal, 1, source_kind, int(item_id in context_ordinals), context_ordinals.get(item_id)))
        # 完整 Turn 可能在 rewind 后才补回；坐标必须服从本次 root membership，
        # 不能将补回的前序 Turn 编到末尾。已有稀疏坐标足够时保持原值，
        # 插入前序 Turn 导致冲突时只在新 view 中后移后继，不修改父 view。
        member_ordinals = {member[0]: member[1] for member in members}
        rows.sort(key=lambda row: member_ordinals[strict_text(row[4], field="turn_records.root_input_item_id")])
        last_turn_ordinal = 0
        for index, (turn_id, ordinal, user_sequence, final_sequence, root_item_id) in enumerate(rows):
            last_turn_ordinal = max(last_turn_ordinal + 1, ordinal)
            rows[index] = (turn_id, last_turn_ordinal, user_sequence, final_sequence, root_item_id)
        head_turn = rows[-1][0] if rows else None
        head_message_sequence = (
            max(materialized_sequences) if materialized_sequences else 0
        )
        # 完整 messages 快照独立选择成员。只借用原检查点的物理块，不继承其选集语义。
        block_source = None
        if parent_prefix is None and view_kind in {"checkpoint", "compaction"}:
            block_source = parent_view_id
        elif view_kind == "checkpoint_messages" and previous_messages_view and len(members) > BLOCK_SIZE:
            block_source = previous_messages_view
            parent_members = read_members(connection, block_source)
        keeps_parent = block_source is not None and members[:len(parent_members)] == parent_members
        if (
            keeps_parent and view_kind == "checkpoint" and len(members) == len(parent_members)
            and connection.execute(
                "SELECT branch_id,head_turn_id,head_message_sequence,logical_turn_count "
                "FROM context_views WHERE view_id=?",
                (parent_view_id,),
            ).fetchone() == (branch_id, head_turn, head_message_sequence, len(rows))
            and parent_turns == rows
        ):
            view_id = parent_view_id
        if catalog.cursor is not None and members:
            # 展示可以含独立的 stream 成员和隐藏项。消息视图必须逐个对应本次提交的 anchor，
            # 才能在后续纯追加中连同重试区间一起继承。
            open_turn = head_turn if rows and rows[-1][3] is None else None
            history = catalog.cursor.history
            if view_kind == "checkpoint" and open_turn is not None:
                next_context = max((row[5] for row in members if row[5] is not None), default=-1) + 1
                catalog.cursor.history = ViewTail(view_id, head_turn, members[-1][1] + 1, next_context, head_message_sequence)
            elif view_kind == "checkpoint_messages" and history and len(members) == len(sequence_values) and all(
                member == (catalog.messages[sequence][1], index, 1, "canonical", 1, index)
                for index, (member, sequence) in enumerate(zip(members, sequence_values, strict=True))
            ):
                # 当前 Turn 已跳过一个独立 stream anchor，且缺口在冻结前缀内。
                # 只有新序号才能走追加，无法补回该缺口；继续共享原有完整 Turn 坐标。
                omitted = omitted_messages.get(history.turn_id)
                if open_turn == history.turn_id or (
                    omitted is not None and omitted < head_message_sequence <= history.head_sequence
                ):
                    catalog.cursor.messages = ViewTail(
                        view_id, head_turn, len(members), len(members), head_message_sequence,
                        history.turn_id if omitted is not None else None,
                    )
        if view_id == parent_view_id:
            return view_id
        view_cursor = connection.execute(
            "INSERT INTO context_views(view_id, branch_id, parent_view_id, view_kind, head_turn_id, head_message_sequence, logical_turn_count, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                view_id,
                branch_id,
                parent_view_id,
                view_kind,
                head_turn,
                head_message_sequence,
                len(rows),
                timestamp,
            ),
        )
        if view_cursor.rowcount != 1:
            raise RuntimeError(f"context view 插入失败: {view_id}")
        if parent_view_id:
            store_view_lineage(connection, view_id)
        freeze_turn_coordinates(connection, view_id, rows)
        if keeps_parent:
            # 逐坐标相同的前缀直接共用不可变页，仅为新增成员重写尾块。
            clone_members(connection, block_source, view_id)
            if len(members) > len(parent_members):
                append_members(connection, view_id, members[len(parent_members):])
        elif candidate_item_ids:
            prefix_source = None
            if view_kind in {"rewind", "history_replay"}:
                prefix_source = parent_prefix.view_id if parent_prefix is not None else parent_view_id
            replace_members(connection, view_id, members, prefix_source=prefix_source)
        return view_id



__all__ = ["RolloutViewMembershipMixin", "ViewCatalog"]
