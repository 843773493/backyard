"""v2 checkpoint boundary、rewind 与 active view/anchor 的持久化 owner。

这里在 RolloutContextStore 的同一 SQLite 事务内提交 view、branch 与 control 状态，
并委托唯一 tool protocol validator 判定闭合边界。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import nullcontext
from typing import TYPE_CHECKING

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import utc_now_text as _now
from app.domain.itemized.mutation_intents import (
    MutationIntentOwner,
    RebuildContextEpochIntent,
)
from app.services.infrastructure.rollout_context.activation.reads import (
    validate_view_activation_owners,
)
from app.services.infrastructure.rollout_context.checkpoint.boundary.tool_protocol_boundary import (
    ToolProtocolBoundary,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
    strict_optional_text,
    strict_text,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.primitives import (
        RolloutManifest,
        RolloutTurnAnchor,
    )


class RolloutCheckpointOperationsMixin:
    """checkpoint boundary、rewind 与 view revision 的持久化 owner。"""

    def create_context_boundary(
        self,
        *,
        thread_id: str,
        checkpoint_ns: str,
        boundary: str,
        source_checkpoint_id: str | None,
        source_anchor: str | None,
        source_view_id: str | None = None,
        source_turn_id: str | None = None,
        frozen_anchor: RolloutTurnAnchor | None = None,
        anchor_mode: str = "inclusive",
        writer_connection: sqlite3.Connection | None = None,
        consume_epoch_intent: Callable[[RebuildContextEpochIntent, sqlite3.Connection], None] | None = None,
    ) -> tuple[RolloutManifest, str]:
        thread_id = strict_text(thread_id, field="context_boundary.thread_id")
        strict_text(
            checkpoint_ns, field="context_boundary.checkpoint_ns", allow_empty=True
        )
        boundary = strict_text(boundary, field="context_boundary.boundary")
        source_checkpoint_id = strict_optional_text(
            source_checkpoint_id, field="context_boundary.source_checkpoint_id"
        )
        source_anchor = strict_optional_text(
            source_anchor, field="context_boundary.source_anchor"
        )
        source_view_id = strict_optional_text(
            source_view_id, field="context_boundary.source_view_id"
        )
        source_turn_id = strict_optional_text(
            source_turn_id, field="context_boundary.source_turn_id"
        )
        anchor_mode = strict_text(anchor_mode, field="context_boundary.anchor_mode")
        if anchor_mode not in {"inclusive", "before"}:
            raise ValueError("context anchor_mode 必须是 inclusive 或 before")
        if boundary not in {"rewind", "history_replay", "compaction"}:
            raise ValueError(
                "context boundary 必须是 rewind、history_replay 或 compaction"
            )
        session_id = self._storage._session_id_from_owner_scope(thread_id)
        with (self._storage.write_connection(session_id, thread_id, checkpoint_ns, history_prune=True)
              if writer_connection is None else nullcontext(writer_connection)) as connection:
            if writer_connection is None:
                connection.execute("BEGIN IMMEDIATE")
            resolved = None
            if source_turn_id is not None:
                if frozen_anchor is not None:
                    active_view, revision = connection.execute(
                        "SELECT branch.head_view_id,meta.history_view_revision "
                        "FROM checkpoint_namespace_state namespace JOIN branches branch "
                        "ON branch.branch_id=namespace.active_branch_id "
                        "JOIN database_meta meta ON meta.singleton_id=1 WHERE namespace.checkpoint_ns=?",
                        (checkpoint_ns,),
                    ).fetchone()
                    if (active_view, revision) != (frozen_anchor.active_view_id, frozen_anchor.history_view_revision):
                        raise ValueError("replay-source-conflict: 读取后 active view 或源范围已变化")
                resolved = self._resolve_turn_anchor_connection(
                    connection,
                    source_turn_id,
                    checkpoint_ns=checkpoint_ns,
                    anchor_mode=anchor_mode,
                )
                if frozen_anchor is not None and resolved != frozen_anchor:
                    raise ValueError("replay-source-conflict: 读取后 active view 或源范围已变化")
                source_checkpoint_id = resolved.checkpoint_id
                source_view_id = resolved.view_id
                source_anchor = None
            source = self._checkpoint_row(
                connection,
                checkpoint_ns,
                source_checkpoint_id,
            )
            if source is None:
                raise KeyError(
                    f"context-boundary-checkpoint-unavailable: {boundary} source checkpoint 不存在或不可用: "
                    f"session_id={session_id}, thread_id={thread_id}, "
                    f"checkpoint_ns={checkpoint_ns!r}, checkpoint_id={source_checkpoint_id!r}"
                )
            source_checkpoint_value = strict_text(
                source[0], field="checkpoints.checkpoint_id"
            )
            state_header_checkpoint_id = (
                source_checkpoint_value if resolved is None else resolved.state_header_checkpoint_id
            )
            source_view_id = source_view_id or strict_text(
                source[6], field="checkpoints.view_id"
            )
            prefix = None if resolved is None else resolved.prefix
            if source_anchor is not None:
                prefix = self._resolve_message_prefix(connection, source_view_id, source_anchor, anchor_mode)
            visible_sequences = self._storage._view_message_sequences_from_connection(
                connection, source_view_id, prefix=prefix,
            )
            # 在创建目标 view/branch 前验证 tool protocol closure：
            # 冲突时旧 active view 与全部状态保持零副作用。
            cutoff = len(visible_sequences)
            tools = ToolProtocolBoundary(connection, visible_sequences)
            if source_anchor is not None and not tools.is_safe(cutoff):
                # 原消息入口的冲突回执还要提供切点之后的最近安全位置。
                # 只有实际发生冲突才读取修复建议所需的完整消息坐标。
                source_sequences = self._storage._view_message_sequences_from_connection(connection, source_view_id)
                if source_sequences[:cutoff] == visible_sequences:
                    ToolProtocolBoundary(connection, source_sequences).validate(cutoff)
            tools.validate(cutoff)
            timestamp = _now()
            old_active_branch, _projection_epoch = self._storage._namespace_state(
                connection, checkpoint_ns
            )
            history_only = boundary == "history_replay"
            branch_id = old_active_branch if history_only else "branch-" + create_uuid_hex()
            view_id = self._storage._create_view(
                connection,
                branch_id,
                source_view_id,
                visible_sequences,
                timestamp,
                view_kind=boundary,
                parent_prefix=prefix,
            )
            validate_view_activation_owners(
                connection,
                session_id=session_id,
                thread_id=thread_id,
                view_id=source_view_id if prefix is None else view_id,
            )
            if history_only:
                # history view 是显式只读投影，不能替换 execution head。
                cursor = connection.execute(
                    "UPDATE checkpoint_namespace_state SET projection_epoch = projection_epoch + 1, "
                    "updated_at = ? WHERE checkpoint_ns = ?",
                    (timestamp, checkpoint_ns),
                )
            else:
                cursor = connection.execute(
                    "INSERT INTO branches(branch_id, branch_kind, status, head_view_id, head_checkpoint_id, parent_branch_id, created_at, updated_at) VALUES (?, ?, 'active', ?, ?, ?, ?, ?)",
                    (branch_id, boundary, view_id, source_checkpoint_value, old_active_branch, timestamp, timestamp),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError("context boundary 新 branch 未写入")
                cursor = connection.execute(
                    "UPDATE branches SET status = 'inactive', updated_at = ? WHERE branch_id = ?",
                    (timestamp, old_active_branch),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError("context boundary 旧 active branch 更新失败")
                cursor = connection.execute(
                    "UPDATE checkpoint_namespace_state SET active_branch_id = ?, projection_epoch = projection_epoch + 1, updated_at = ? WHERE checkpoint_ns = ?",
                    (branch_id, timestamp, checkpoint_ns),
                )
            if cursor.rowcount != 1:
                raise RuntimeError("context boundary namespace state 更新失败")
            control_payload: dict[str, object] = {
                "source_checkpoint_id": source_checkpoint_id,
                "state_header_checkpoint_id": state_header_checkpoint_id,
                "source_anchor": source_anchor,
                "source_turn_id": source_turn_id,
                "source_view_id": source_view_id,
                "source_item_id": None if prefix is None else prefix.item_id,
                "anchor_mode": anchor_mode,
                "cutoff_message_sequence": (
                    visible_sequences[-1] if visible_sequences else None
                ),
            }
            control_sequence = self._storage._insert_control(
                connection,
                boundary,
                "view" if history_only else "branch",
                view_id if history_only else branch_id,
                branch_id,
                view_id,
                source_checkpoint_value,
                control_payload,
                create_uuid_hex(),
                timestamp,
            )
            cursor = connection.execute(
                "UPDATE database_meta SET last_control_sequence = ?, history_view_revision = history_view_revision + 1, updated_at = ? WHERE singleton_id = 1",
                (control_sequence, timestamp),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("context boundary database_meta 更新失败")
            cursor = connection.execute(
                "UPDATE context_views SET control_sequence = ? WHERE view_id = ?",
                (control_sequence, view_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("context boundary context view 更新失败")
            if boundary in {"rewind", "compaction"}:
                revision = connection.execute(
                    "SELECT history_view_revision FROM database_meta WHERE singleton_id=1"
                ).fetchone()
                intent = RebuildContextEpochIntent(
                    owner=MutationIntentOwner(session_id, thread_id),
                    epoch_reason="rewind" if boundary == "rewind" else "compaction",
                    view_revision=strict_non_negative_int(
                        revision[0], field="database_meta.history_view_revision",
                    ),
                    control_revision=control_sequence,
                    checkpoint_ns=checkpoint_ns,
                    source_checkpoint_id=source_checkpoint_value,
                    state_header_checkpoint_id=strict_text(
                        state_header_checkpoint_id, field="context_boundary.state_header_checkpoint_id",
                    ),
                    target_view_id=view_id,
                )
                consumer = self.consume_context_epoch_rebuild_intent if consume_epoch_intent is None else consume_epoch_intent
                consumer(intent, connection)
            if writer_connection is None:
                self._storage._commit_connection(connection)
            return self._storage._manifest_from_connection(connection, checkpoint_ns), view_id

    def rewind_to_checkpoint(
        self,
        *,
        thread_id: str,
        checkpoint_ns: str = "",
        checkpoint_id: str,
        source_anchor: str | None = None,
        anchor_mode: str = "inclusive",
        consume_epoch_intent: Callable[[RebuildContextEpochIntent, sqlite3.Connection], None] | None = None,
    ) -> RolloutManifest:
        manifest, _view_id = self.create_context_boundary(
            thread_id=thread_id,
            checkpoint_ns=checkpoint_ns,
            boundary="rewind",
            source_checkpoint_id=checkpoint_id,
            source_anchor=source_anchor,
            anchor_mode=anchor_mode,
            consume_epoch_intent=consume_epoch_intent,
        )
        return manifest

    def rewind_to_turn(
        self,
        *,
        thread_id: str,
        checkpoint_ns: str = "",
        turn_id: str,
        anchor_mode: str = "inclusive",
        frozen_anchor: RolloutTurnAnchor | None = None,
        consume_epoch_intent: Callable[[RebuildContextEpochIntent, sqlite3.Connection], None] | None = None,
    ) -> RolloutManifest:
        """只接受用户 Turn 锚点，内部解析实际 source view/checkpoint。"""
        manifest, _view_id = self.create_context_boundary(
            thread_id=thread_id,
            checkpoint_ns=checkpoint_ns,
            boundary="rewind",
            source_checkpoint_id=None,
            source_anchor=None,
            source_turn_id=turn_id,
            anchor_mode=anchor_mode,
            frozen_anchor=frozen_anchor,
            consume_epoch_intent=consume_epoch_intent,
        )
        return manifest

    def history_replay_to_turn(
        self,
        *,
        thread_id: str,
        checkpoint_ns: str = "",
        turn_id: str,
        anchor_mode: str = "inclusive",
    ) -> tuple[RolloutManifest, str]:
        """为历史投影建立新 view，但不创建 execution 或新的 Turn。"""
        manifest, view_id = self.create_context_boundary(
            thread_id=thread_id,
            checkpoint_ns=checkpoint_ns,
            boundary="history_replay",
            source_checkpoint_id=None,
            source_anchor=None,
            source_turn_id=turn_id,
            anchor_mode=anchor_mode,
        )
        return manifest, view_id
