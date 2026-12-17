"""v2 checkpoint/view/anchor durable owner。

这里只调用 RolloutContextStore 提供的 SQLite、JSONL 和 domain ports，不创建
LangChain message，也不读取 v1 数据。
"""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Literal

from app.core.hashing import sha256_hex
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.execution.terminal_helpers import (
    require_failed_turn_execution,
)
from app.services.infrastructure.rollout_context.storage.catalog.turn_coordinates import (
    TURN_COORDINATE_LOCATION_SQL,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.block_pages import (
    page_in_set_sql,
)
from app.services.infrastructure.rollout_context.storage.checkpoint_lineage import (
    require_checkpoint_messages_view,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
    strict_optional_non_negative_int,
    strict_optional_text,
    strict_text,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.primitives import (
        RolloutReadSnapshot,
        RolloutReplayTarget,
        RolloutTurnAnchor,
        RolloutViewPrefix,
    )




def _v2_json_line(value: object) -> bytes:
    from app.services.infrastructure.rollout_context.storage.serialization import (
        canonical_json_line,
    )

    return canonical_json_line(value)


_VISIBLE_NORMAL_TURN_PREDICATE = (
    "EXISTS (SELECT 1 FROM messages AS visible_user_message "
    "WHERE visible_user_message.turn_id = t.turn_id "
    "AND visible_user_message.role = 'user' "
    "AND visible_user_message.visibility = 'visible')"
)
_EMPTY_LIST_CONTENT_HASH = sha256_hex(b"[]")
# 与 str.strip() 使用相同的空白字符，包括 Unicode 空白。


class RolloutViewAnchorMixin:
    """active context view、Turn anchor 与 item 读取 owner。"""

    def _resolve_message_prefix(
        self, connection: sqlite3.Connection, view_id: str, message_id: str, anchor_mode: str,
    ) -> RolloutViewPrefix:
        """沿指定 view 定位消息版本；before 取同一消息组的第一项。"""
        from app.services.infrastructure.rollout_context.storage.primitives import (
            RolloutViewPrefix,
        )

        rows = connection.execute(
            "SELECT item.item_id,CASE WHEN json_extract(item.projection_manifest_json,'$.projection_group.size')>1 "
            "THEN item.message_group_id END,member.logical_item_ordinal,refs.block_ordinal, "
            "message.turn_id IS item.turn_id AND message.execution_id=item.execution_id "
            "FROM messages message INDEXED BY messages_logical_identity "
            "CROSS JOIN item_catalog item ON item.jsonl_offset=message.jsonl_offset AND item.jsonl_length=message.jsonl_length "
            "CROSS JOIN context_membership_items member ON member.item_sequence=item.item_sequence "
            "CROSS JOIN context_view_item_blocks refs ON refs.block_id=member.block_id AND refs.view_id=? "
            "WHERE message.message_id=? AND member.visible=1 AND member.source_kind='canonical' LIMIT 2",
            (view_id, message_id),
        ).fetchall()
        if not rows:
            raise KeyError(f"rewind anchor 不存在: {message_id}")
        if len(rows) != 1:
            raise RuntimeError(f"message locator 版本歧义，必须提供精确 canonical item/view: {message_id}")
        item_id, group_id, ordinal, block, matching_owner = rows[0]
        if not matching_owner:
            raise RuntimeError(f"message projection 与 canonical item attribution 不一致: {message_id}")
        if anchor_mode == "before" and group_id is not None:
            item_id, ordinal, block = connection.execute(
                "SELECT item.item_id,member.logical_item_ordinal,refs.block_ordinal "
                "FROM item_catalog item INDEXED BY item_catalog_group_index "
                "CROSS JOIN context_membership_items member ON member.item_sequence=item.item_sequence "
                "CROSS JOIN context_view_item_blocks refs ON refs.block_id=member.block_id AND refs.view_id=? "
                "WHERE item.message_group_id=? AND member.visible=1 AND member.source_kind='canonical' "
                "ORDER BY member.logical_item_ordinal LIMIT 1",
                (view_id, group_id),
            ).fetchone()
        return RolloutViewPrefix(view_id, item_id, ordinal, block, anchor_mode, ())

    def resolve_replay_target(
        self, snapshot: RolloutReadSnapshot, target_id: str, *, target_kind: Literal["message", "turn"],
        require_latest_user: bool, require_assistant_reply: bool, require_failed_execution: bool,
    ) -> tuple[RolloutReplayTarget, tuple[int, ...]] | None:
        """定点定位目标，只在重试或重新生成时核对后续消息。"""
        from app.services.infrastructure.rollout_context.storage.primitives import (
            RolloutReplayTarget,
        )

        connection = snapshot.connection
        checkpoint = self._checkpoint_row(connection, snapshot.checkpoint_ns, snapshot.manifest.latest_checkpoint_id)
        if checkpoint is None:
            return None
        channel = connection.execute(
            "SELECT context_view_id,channel_version FROM checkpoint_channels "
            "WHERE checkpoint_id=? AND channel_name='messages'", (checkpoint[0],),
        ).fetchone()
        if channel is None:
            raise RuntimeError(f"Replay checkpoint 缺少冻结 messages channel: {checkpoint[0]}")
        messages_view_id = require_checkpoint_messages_view(
            connection, checkpoint_id=checkpoint[0], history_view_id=checkpoint[6],
            branch_id=checkpoint[7], messages_view_id=channel[0],
        )
        active_view_id = self.active_view_id(snapshot)
        if target_kind == "message":
            target_index = "messages_logical_identity"
            target_selector = "message.message_id=?"
        else:
            target_index = "messages_turn_index"
            target_selector = "message.turn_id=? AND message.role='user' AND item.turn_scope='turn_root'"
        # 编辑旧历史以展示选集为准。失败重试和重新生成仍只针对执行头。
        execution_target = require_latest_user or require_assistant_reply or require_failed_execution
        target_view_id = messages_view_id if execution_target else active_view_id
        target_ordinal = "frozen.context_ordinal" if execution_target else "frozen.logical_item_ordinal"
        target = connection.execute(
            f"SELECT message.message_sequence, {target_ordinal}, message.turn_id, message.role, "
            "message.visibility, item.turn_scope "
            f"FROM messages message INDEXED BY {target_index} "
            "CROSS JOIN item_catalog item ON item.jsonl_offset=message.jsonl_offset AND item.jsonl_length=message.jsonl_length "
            "CROSS JOIN context_membership_items frozen ON frozen.item_sequence=item.item_sequence "
            "CROSS JOIN context_view_item_blocks refs ON refs.block_id=frozen.block_id AND refs.view_id=? "
            f"WHERE {target_selector} AND frozen.visible=1 AND frozen.source_kind='canonical' "
            "AND (?=0 OR frozen.context_selected=1 AND EXISTS (SELECT 1 FROM context_view_items active "
            "WHERE active.view_id=? AND active.item_id=item.item_id AND active.visible=1)) "
            "AND (message.role='user' OR message.role='assistant' AND EXISTS ("
            "SELECT 1 FROM message_projections projection WHERE projection.message_sequence=message.message_sequence "
            "AND projection.has_tool_calls=0 AND projection.has_visible_text=1)) "
            f"ORDER BY {target_ordinal} LIMIT 1",
            (target_view_id, target_id, execution_target, active_view_id),
        ).fetchone()
        if target is None:
            return None
        if target[3] != "user":
            raise ValueError("轮次操作只能以用户消息为目标")
        if target[2] is None:
            raise RuntimeError(f"目标用户消息缺少权威 Turn identity: sequence={target[0]}")
        if target[4] != "visible":
            return None
        anchor = self.resolve_turn_anchor(snapshot, target[2], anchor_mode="before")
        later_user = False
        has_reply = False
        possible_replies = ()
        if execution_target:
            members = (
                "FROM context_view_item_blocks refs "
                "CROSS JOIN context_membership_items member ON member.block_id=refs.block_id "
                "CROSS JOIN item_catalog item ON item.item_sequence=member.item_sequence "
                "CROSS JOIN messages message "
                "ON message.jsonl_offset=item.jsonl_offset AND message.jsonl_length=item.jsonl_length "
            )
            scope = (
                "WHERE refs.view_id=? AND member.visible=1 AND member.context_selected=1 AND member.context_ordinal>? "
                "AND (? OR EXISTS (SELECT 1 FROM context_view_items active "
                "WHERE active.view_id=? AND active.item_id=item.item_id AND active.visible=1)) "
            )
            bounds = (messages_view_id, target[1], checkpoint[7] == snapshot.manifest.active_branch_id, active_view_id)
            later_user, = connection.execute(
                "SELECT EXISTS (SELECT 1 " + members + scope + "AND message.role='user' AND message.visibility='visible')", bounds,
            ).fetchone()
            if require_assistant_reply and not later_user:
                replies = connection.execute(
                    "SELECT message.message_sequence, projection.has_visible_text "
                    + members + "JOIN message_projections projection USING(message_sequence) " + scope
                    + "AND message.role='assistant' AND projection.has_tool_calls=0 "
                    "AND (projection.has_visible_text=1 OR message.content_hash<>? AND ("
                    "projection.visible_text_truncated=1 OR item.payload_kind<>'text' OR item.semantic_kind='reasoning' "
                    "OR json_extract(item.projection_manifest_json,'$.projection_group.content_form')='list'))",
                    (*bounds, _EMPTY_LIST_CONTENT_HASH),
                ).fetchall()
                has_reply = any(visible for _, visible in replies)
                if not has_reply:
                    possible_replies = tuple(sequence for sequence, _ in replies)
        if require_failed_execution and not later_user:
            if target[5] != "turn_root":
                raise ValueError("失败重试只能以用户轮次的起始消息为目标")
            require_failed_turn_execution(
                connection, session_id=snapshot.session_id, thread_id=snapshot.thread_id, turn_id=anchor.turn_id,
            )
        return RolloutReplayTarget(
            message_sequence=target[0], message_ordinal=target[1], anchor=anchor,
            message_version=strict_text(channel[1], field="checkpoint_channels.channel_version"),
            is_latest_user=not later_user, has_assistant_reply=has_reply,
        ), possible_replies


    def read_items_for_view(
        self,
        snapshot: RolloutReadSnapshot,
        view_id: str,
    ) -> list[CanonicalItemRecord]:
        """按 active view 的 item 索引读取 canonical item，不扫描物理前缀。"""
        view_id = strict_text(view_id, field="context_views.view_id")
        connection = self._storage._snapshot_connection(snapshot)
        rows = connection.execute(
            "SELECT item.item_id,member.item_sequence FROM context_view_item_blocks refs "
            "CROSS JOIN context_membership_items member USING(block_id) "
            "LEFT JOIN item_catalog item USING(item_sequence) "
            "WHERE refs.view_id=? AND member.visible=1 ORDER BY member.logical_item_ordinal",
            (view_id,),
        ).fetchall()
        if missing := [sequence for item_id, sequence in rows if item_id is None]:
            raise RuntimeError(f"context view 引用缺少 canonical item: {view_id}/{missing}")
        item_ids = tuple(
            strict_text(row[0], field="context_view_items.item_id") for row in rows
        )
        items = self._storage.read_items(
            snapshot.session_id,
            snapshot.thread_id,
            checkpoint_ns=snapshot.checkpoint_ns,
            item_ids=item_ids,
            snapshot=snapshot,
        )
        by_id = {item.item_id: item for item in items}
        missing = tuple(item_id for item_id in item_ids if item_id not in by_id)
        if missing:
            raise RuntimeError(
                "context view 引用的 canonical item 未能完整恢复: "
                + ",".join(missing)
            )
        return [by_id[item_id] for item_id in item_ids]

    def resolve_turn_anchor(
        self,
        snapshot: RolloutReadSnapshot,
        turn_id: str,
        *,
        anchor_mode: str = "inclusive",
        require_completed: bool = False,
    ) -> RolloutTurnAnchor:
        """从 active head 沿 view lineage 解析用户可见的 Turn 锚点。

        `context_view_turns` 只提供候选完整 Turn，真正的选择顺序由 active
        head 的祖先链决定。这样同一个 Turn 出现在多个 branch/view 时，不会
        因为物理 sequence 或全局 control sequence 较大而选错上下文。
        """
        return self._resolve_turn_anchor_connection(
            self._storage._snapshot_connection(snapshot),
            turn_id,
            checkpoint_ns=snapshot.checkpoint_ns,
            anchor_mode=anchor_mode,
            require_completed=require_completed,
        )

    def resolve_latest_completed_turn_anchor(
        self,
        snapshot: RolloutReadSnapshot,
        *,
        anchor_mode: str = "inclusive",
    ) -> RolloutTurnAnchor | None:
        """从 active view lineage 找到最近一个已完成 Turn 的锚点。

        最新物理消息可能属于尚未完成的 Turn，不能用它作为前端默认 fork
        起点。这里先按 active head 到祖先 view 的逻辑顺序查找最近完成的
        normal Turn，再复用同一个 Turn resolver 取得 source view/checkpoint。
        """
        connection = self._storage._snapshot_connection(snapshot)
        active = connection.execute(
            "SELECT b.head_view_id FROM branches b WHERE b.branch_id = (SELECT active_branch_id FROM checkpoint_namespace_state WHERE checkpoint_ns = ?)",
            (snapshot.checkpoint_ns,),
        ).fetchone()
        active_view_id = (
            strict_optional_text(active[0], field="branches.head_view_id")
            if active is not None
            else None
        )
        if active_view_id is None:
            has_turn = connection.execute(
                f"SELECT 1 FROM turns AS t WHERE t.turn_kind = 'normal' AND t.user_message_sequence IS NOT NULL AND {_VISIBLE_NORMAL_TURN_PREDICATE} LIMIT 1"
            ).fetchone()
            if has_turn is None:
                return None
            raise ValueError("当前会话没有已完成的 Turn，无法创建 fork")

        current_view_id = active_view_id
        visited: set[str] = set()
        while current_view_id:
            if current_view_id in visited:
                raise RuntimeError(f"context view 父链成环: {current_view_id}")
            visited.add(current_view_id)
            row = connection.execute(
                f"SELECT cvt.turn_id FROM context_view_turns cvt JOIN turns t ON t.turn_id = cvt.turn_id WHERE cvt.view_id = ? AND t.turn_kind = 'normal' AND t.user_message_sequence IS NOT NULL AND t.final_message_sequence IS NOT NULL AND t.status IN ('completed', 'succeeded') AND {_VISIBLE_NORMAL_TURN_PREDICATE} ORDER BY cvt.page_ordinal DESC,cvt.logical_turn_ordinal DESC LIMIT 1",
                (current_view_id,),
            ).fetchone()
            if row is not None:
                return self._resolve_turn_anchor_connection(
                    connection,
                    strict_text(row[0], field="context_view_turns.turn_id"),
                    checkpoint_ns=snapshot.checkpoint_ns,
                    anchor_mode=anchor_mode,
                    require_completed=True,
                )
            parent = connection.execute(
                "SELECT parent_view_id FROM context_views WHERE view_id = ?",
                (current_view_id,),
            ).fetchone()
            if parent is None:
                raise RuntimeError(f"context view 不存在: {current_view_id}")
            current_view_id = strict_optional_text(
                parent[0], field="context_views.parent_view_id"
            ) or ""

        running = connection.execute(
            f"SELECT 1 FROM turns AS t WHERE t.turn_kind = 'normal' AND t.user_message_sequence IS NOT NULL AND (t.final_message_sequence IS NULL OR t.status NOT IN ('completed', 'succeeded')) AND {_VISIBLE_NORMAL_TURN_PREDICATE} LIMIT 1"
        ).fetchone()
        if running is not None:
            raise ValueError("当前会话没有已完成的 Turn，无法创建 fork")
        return None

    def _resolve_turn_anchor_connection(
        self,
        connection: sqlite3.Connection,
        turn_id: str,
        *,
        checkpoint_ns: str,
        anchor_mode: str,
        require_completed: bool = False,
    ) -> RolloutTurnAnchor:
        from app.services.infrastructure.rollout_context.storage.primitives import (
            RolloutTurnAnchor,
            RolloutViewPrefix,
        )

        turn_id = strict_text(turn_id, field="turns.turn_id")
        checkpoint_ns = strict_text(
            checkpoint_ns, field="checkpoint_ns", allow_empty=True
        )
        if anchor_mode not in {"inclusive", "before"}:
            raise ValueError("Turn anchor_mode 必须是 inclusive 或 before")
        turn = connection.execute(
            "SELECT turn_id, turn_kind, first_message_sequence, user_message_sequence, last_message_sequence, final_message_sequence, status FROM turns WHERE turn_id = ?",
            (turn_id,),
        ).fetchone()
        if turn is None:
            raise KeyError(f"Turn 不存在: {turn_id}")
        stored_turn_id = strict_text(turn[0], field="turns.turn_id")
        turn_kind = strict_text(turn[1], field="turns.turn_kind")
        first_sequence = strict_non_negative_int(
            turn[2], field=f"turns.first_message_sequence: {turn_id}"
        )
        user_sequence = strict_optional_non_negative_int(
            turn[3], field=f"turns.user_message_sequence: {turn_id}"
        )
        last_sequence = strict_non_negative_int(
            turn[4], field=f"turns.last_message_sequence: {turn_id}"
        )
        final_sequence = strict_optional_non_negative_int(
            turn[5], field=f"turns.final_message_sequence: {turn_id}"
        )
        turn_status = strict_text(turn[6], field=f"turns.status: {turn_id}")
        if stored_turn_id != turn_id:
            raise RuntimeError(f"Turn 索引 identity 不一致: {turn_id}")
        if first_sequence == 0 or last_sequence == 0 or last_sequence < first_sequence:
            raise RuntimeError(f"Turn message sequence 索引非法: {turn_id}")
        if turn_kind != "normal" or user_sequence is None:
            raise KeyError(f"Turn 不是可定位的 normal Turn: {turn_id}")
        if require_completed and (
            final_sequence is None or turn_status not in {"completed", "succeeded"}
        ):
            raise ValueError(f"运行中的 Turn 不支持 fork: turn_id={turn_id}")
        checkpoint_commit_limit = None
        if require_completed and anchor_mode == "inclusive":
            boundary = connection.execute(
                "SELECT i.commit_id FROM turn_records t JOIN item_catalog i ON i.item_id=t.final_item_id WHERE t.turn_id=?",
                (turn_id,),
            ).fetchone()
            if boundary is None:
                raise RuntimeError(f"source-mismatch: 完成 Turn 缺少 canonical 边界: {turn_id}")
            # 后继 admission 的 input checkpoint 可能尚未追加消息；消息序号相同
            # 不能证明非消息状态仍属于该 Turn，header 必须留在同一提交边界。
            checkpoint_commit_limit = strict_non_negative_int(
                boundary[0], field="turn_anchor.boundary_commit_id"
            )

        active = connection.execute(
            "SELECT b.branch_id, b.head_view_id FROM branches b WHERE b.branch_id = (SELECT active_branch_id FROM checkpoint_namespace_state WHERE checkpoint_ns = ?)",
            (checkpoint_ns,),
        ).fetchone()
        active_view_id = (
            strict_optional_text(active[1], field="branches.head_view_id")
            if active is not None
            else None
        )
        if active_view_id is None:
            raise RuntimeError(f"会话没有可用的 active context view: turn_id={turn_id}")

        current_view_id = active_view_id
        visited: set[str] = set()
        while current_view_id:
            if current_view_id in visited:
                raise RuntimeError(f"context view 父链成环: {current_view_id}")
            visited.add(current_view_id)
            # 沿当前 lineage 精确查 Turn；不为通常一次命中的定位加载所有历史候选。
            current_view = connection.execute(
                "SELECT view.branch_id,view.parent_view_id,turn.logical_turn_ordinal,root.item_id "
                "FROM context_views view LEFT JOIN context_turn_page_coordinates turn "
                "ON (turn.page_id,turn.turn_ordinal)="
                + TURN_COORDINATE_LOCATION_SQL.format(
                    view_set="view.turn_set_sequence", turn_ordinal="(SELECT turn_ordinal FROM turns WHERE turn_id=?)",
                ) + " "
                "LEFT JOIN item_catalog root ON root.item_sequence=turn.root_item_sequence WHERE view.view_id=?",
                (turn_id, current_view_id),
            ).fetchone()
            if current_view is None:
                raise RuntimeError(f"context view 不存在: {current_view_id}")
            if current_view[2] is not None:
                if anchor_mode == "before":
                    item_id = strict_text(current_view[3], field="context_view_turns.root_input_item_id")
                    position = connection.execute(
                        "SELECT member.logical_item_ordinal,refs.block_ordinal "
                        "FROM context_membership_item_ids member CROSS JOIN context_view_item_blocks refs "
                        "ON refs.block_id=member.block_id WHERE member.item_id=? AND refs.view_id=? "
                        "AND member.visible=1 AND member.source_kind='canonical' LIMIT 1",
                        (item_id, current_view_id),
                    ).fetchone()
                else:
                    # Turn 的最后一条消息由当前冻结 view 排序，物理编号只定位投影。
                    last_item = connection.execute(
                        "SELECT item.item_id,member.logical_item_ordinal,refs.block_ordinal "
                        "FROM messages message INDEXED BY messages_turn_index CROSS JOIN item_catalog item "
                        "ON item.jsonl_offset=message.jsonl_offset AND item.jsonl_length=message.jsonl_length "
                        "CROSS JOIN context_membership_items member ON member.item_sequence=item.item_sequence "
                        "CROSS JOIN context_view_item_blocks refs ON refs.block_id=member.block_id AND refs.view_id=? "
                        "WHERE message.turn_id=? AND member.visible=1 AND member.source_kind='canonical' "
                        "ORDER BY member.logical_item_ordinal DESC LIMIT 1",
                        (current_view_id, turn_id),
                    ).fetchone()
                    if last_item is None:
                        raise RuntimeError(f"source-mismatch: Turn 终点缺少 canonical Item: {turn_id}")
                    item_id = strict_text(last_item[0], field="turn_anchor.item_id")
                    position = last_item[1:]
                checkpoint_id = self._source_checkpoint_for_view(
                    connection,
                    current_view_id,
                    checkpoint_ns=checkpoint_ns,
                    max_commit_id=checkpoint_commit_limit,
                )
                if checkpoint_id is not None and position is not None:
                    state_header_checkpoint_id = checkpoint_id
                    if anchor_mode == "before":
                        state_header_checkpoint_id = self._checkpoint_for_turn_prefix(
                            connection, checkpoint_ns, checkpoint_id, item_id,
                        )
                    revision, = connection.execute(
                        "SELECT history_view_revision FROM database_meta WHERE singleton_id=1",
                    ).fetchone()
                    # 普通历史不含提醒消息；只继承相同根的真实派发在根前
                    # 冻结的跨轮来源。登记记录和旧请求中根后的提醒均不会补回。
                    retained_notices = tuple(row[0] for row in connection.execute(
                        "WITH dispatched AS MATERIALIZED ("
                        "SELECT call.assembly_id, root.plan_ordinal "
                        "FROM executions execution CROSS JOIN model_calls call "
                        "ON call.execution_id=execution.execution_id "
                        "JOIN context_assembly_selections root ON root.assembly_id=call.assembly_id "
                        "AND root.ref_type='canonical_item' AND root.ref_id=? AND root.included=1 "
                        "WHERE execution.turn_id=? AND call.dispatch_state IN ('dispatched','completed','failed') "
                        "ORDER BY call.rowid LIMIT 1) "
                        "SELECT notice.ref_id FROM dispatched "
                        "CROSS JOIN context_assembly_selections notice ON notice.assembly_id=dispatched.assembly_id "
                        "AND notice.plan_ordinal<dispatched.plan_ordinal AND notice.ref_type='canonical_item' "
                        "AND notice.included=1 "
                        "CROSS JOIN item_catalog item ON item.item_id=notice.ref_id "
                        "WHERE item.semantic_kind='runtime_notice' AND item.turn_scope='pending_next_turn' "
                        "AND EXISTS (SELECT 1 FROM context_view_items member "
                        "WHERE member.view_id=? AND member.item_id=item.item_id AND member.visible=1) "
                        "ORDER BY notice.plan_ordinal",
                        (current_view[3], turn_id, current_view_id),
                    ))
                    return RolloutTurnAnchor(
                        turn_id=stored_turn_id,
                        view_id=current_view_id,
                        checkpoint_id=checkpoint_id,
                        state_header_checkpoint_id=state_header_checkpoint_id,
                        branch_id=strict_text(
                            current_view[0],
                            field="context_views.branch_id",
                        ),
                        logical_turn_ordinal=strict_non_negative_int(
                            current_view[2],
                            field="context_view_turns.logical_turn_ordinal",
                        ),
                        first_message_sequence=first_sequence,
                        user_message_sequence=user_sequence,
                        last_message_sequence=last_sequence,
                        final_message_sequence=final_sequence,
                        prefix=RolloutViewPrefix(
                            view_id=current_view_id, item_id=item_id,
                            logical_ordinal=strict_non_negative_int(position[0], field="turn_anchor.logical_ordinal"),
                            block_ordinal=strict_non_negative_int(position[1], field="turn_anchor.block_ordinal"),
                            anchor_mode=anchor_mode, retained_notice_ids=retained_notices,
                        ),
                        active_view_id=active_view_id,
                        history_view_revision=strict_non_negative_int(revision, field="turn_anchor.history_view_revision"),
                    )
            current_view_id = strict_optional_text(
                current_view[1], field="context_views.parent_view_id"
            ) or ""

        raise KeyError(
            f"当前 active view lineage 不包含可恢复的完整 Turn: turn_id={turn_id}"
        )

    def _source_checkpoint_for_view(
        self,
        connection: sqlite3.Connection,
        view_id: str,
        *,
        checkpoint_ns: str,
        max_commit_id: int | None = None,
    ) -> str | None:
        view_id = strict_text(view_id, field="context_views.view_id")
        checkpoint_ns = strict_text(
            checkpoint_ns, field="checkpoint_ns", allow_empty=True
        )
        max_commit_id = (
            strict_non_negative_int(max_commit_id, field="max_commit_id")
            if max_commit_id is not None
            else None
        )
        row = connection.execute(
            "SELECT checkpoint_id FROM checkpoints WHERE checkpoint_ns = ? AND view_id = ? AND status = 'active' "
            "AND (? IS NULL OR commit_id <= ?) ORDER BY commit_id DESC,control_sequence DESC LIMIT 1",
            (checkpoint_ns, view_id, max_commit_id, max_commit_id),
        ).fetchone()
        if row is not None:
            return strict_text(row[0], field="checkpoints.checkpoint_id")
        row = connection.execute(
            "SELECT b.head_checkpoint_id FROM branches b JOIN checkpoints c ON c.checkpoint_id = b.head_checkpoint_id WHERE c.checkpoint_ns = ? AND b.head_view_id = ? AND b.head_checkpoint_id IS NOT NULL AND c.status = 'active' AND (? IS NULL OR c.commit_id <= ?) ORDER BY b.updated_at DESC LIMIT 1",
            (checkpoint_ns, view_id, max_commit_id, max_commit_id),
        ).fetchone()
        if row is not None:
            return strict_text(row[0], field="checkpoints.checkpoint_id")
        row = connection.execute(
            "SELECT ce.checkpoint_id FROM control_events ce JOIN checkpoints c ON c.checkpoint_id = ce.checkpoint_id WHERE c.checkpoint_ns = ? AND ce.view_id = ? AND ce.checkpoint_id IS NOT NULL AND c.status = 'active' AND (? IS NULL OR c.commit_id <= ?) ORDER BY ce.control_sequence DESC LIMIT 1",
            (checkpoint_ns, view_id, max_commit_id, max_commit_id),
        ).fetchone()
        return (
            strict_text(row[0], field="control_events.checkpoint_id")
            if row is not None
            else None
        )

    def _checkpoint_for_turn_prefix(
        self, connection: sqlite3.Connection, checkpoint_ns: str,
        checkpoint_id: str, item_id: str,
    ) -> str:
        """定点读取根连续入选的前序 header，并按活动父链基点限界。"""
        current = connection.execute(
            "SELECT checkpoint.view_id,checkpoint.branch_id,messages.view_id,"
            "checkpoint.rewind_base_control_sequence FROM checkpoints checkpoint "
            "LEFT JOIN checkpoint_channel_bindings channel ON channel.checkpoint_sequence=checkpoint.control_sequence "
            "AND channel.channel_name='messages' "
            "LEFT JOIN context_views messages ON messages.creation_sequence=channel.view_sequence "
            "WHERE checkpoint.checkpoint_id=? "
            "AND checkpoint.checkpoint_ns=? AND checkpoint.status='active'",
            (checkpoint_id, checkpoint_ns),
        ).fetchone()
        if current is None:
            raise RuntimeError(f"Turn prefix 缺少持久 checkpoint header: {checkpoint_id}")
        history_view, branch, messages_view, base = current
        require_checkpoint_messages_view(
            connection, checkpoint_id=checkpoint_id, history_view_id=history_view,
            branch_id=branch, messages_view_id=messages_view,
        )
        # 从根 Item 反查块，再以页和选集定位引用。直接 LEFT JOIN 展开的
        # context_view_item_blocks 会物化无关历史视图的块引用。
        root = connection.execute(
            "SELECT header.value FROM item_catalog item "
            "CROSS JOIN context_membership_items member ON member.item_sequence=item.item_sequence "
            "CROSS JOIN context_block_page_entries refs ON refs.block_id=member.block_id "
            "CROSS JOIN context_views view ON view.view_id=? "
            "LEFT JOIN checkpoints owner ON owner.control_sequence=refs.rewind_root_headers_control_sequence "
            "LEFT JOIN checkpoint_channel_bindings channel ON channel.checkpoint_sequence=owner.control_sequence "
            "AND channel.channel_name='messages' "
            "LEFT JOIN context_views owner_view ON owner_view.creation_sequence=channel.view_sequence "
            "LEFT JOIN json_each(COALESCE(refs.rewind_root_headers_json, ("
            "SELECT entry.rewind_root_headers_json FROM context_block_page_entries entry "
            f"WHERE entry.block_id=refs.block_id AND {page_in_set_sql('entry', 'owner_view.block_set_sequence')} "
            "LIMIT 1))) header ON header.key=item.item_id "
            "WHERE item.item_id=? AND member.visible=1 "
            f"AND {page_in_set_sql('refs', 'view.block_set_sequence')} LIMIT 1",
            (messages_view, item_id),
        ).fetchone()
        if root is None:
            # 压缩后的执行头不再包含旧输入。从输入的提交向前 seek 来源分支的
            # 第一个 header，采用该 header 的前驱。输入可能在 checkpoint 之前单独提交。
            historical = connection.execute(
                "SELECT prior.checkpoint_id "
                "FROM item_catalog item CROSS JOIN turn_records turn ON turn.turn_id=item.turn_id "
                "CROSS JOIN checkpoints first INDEXED BY checkpoint_branch_namespace "
                "ON first.branch_id=turn.source_branch_id AND first.checkpoint_ns=? "
                "AND first.commit_id BETWEEN item.commit_id AND "
                "(SELECT commit_id FROM checkpoints WHERE checkpoint_id=?) "
                "LEFT JOIN checkpoints parent ON parent.checkpoint_id=first.parent_checkpoint_id "
                "AND parent.checkpoint_ns=first.checkpoint_ns AND parent.status='active' "
                "JOIN checkpoints prior ON prior.checkpoint_id=COALESCE(parent.checkpoint_id,first.checkpoint_id) "
                "WHERE item.item_id=? AND first.status='active' "
                "ORDER BY first.commit_id,first.rowid LIMIT 1", (checkpoint_ns, checkpoint_id, item_id),
            ).fetchone()
            if historical is None:
                raise RuntimeError(f"Turn prefix 缺少该输入的冻结 checkpoint header: {item_id}")
            return strict_text(historical[0], field="checkpoints.checkpoint_id")
        sequence = max(
            strict_non_negative_int(base, field="checkpoints.rewind_base_control_sequence"),
            strict_non_negative_int(root[0], field="context_view_item_blocks.rewind_root_headers_json"),
        )
        header = connection.execute(
            "SELECT checkpoint_id FROM checkpoints WHERE control_sequence=? AND checkpoint_ns=? AND status='active'",
            (sequence, checkpoint_ns),
        ).fetchone()
        if header is None:
            raise RuntimeError(f"Turn prefix 缺少已索引的活动 checkpoint header: {checkpoint_id}/{sequence}")
        return strict_text(header[0], field="checkpoints.checkpoint_id")
