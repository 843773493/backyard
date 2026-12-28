"""v2 checkpoint context view message projection owner。"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection

from app.core.execution_admission_context import current_execution_admission
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_text,
)


class RolloutMessageViewMixin:
    """只按已提交 context view 查询消息 locator，不实现 projection。"""

    def _messages_for_view(
        self,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str,
        view_id: str,
        *,
        connection: sqlite3.Connection | None = None,
        selection_view_id: str | None = None,
        execution_view_id: str | None = None,
        additional_message_sequences: Collection[int] = (),
        execution_fenced: bool = False,
    ) -> list[object]:
        view_id = strict_text(view_id, field="context_views.view_id")
        sequences = self._storage._view_message_sequences(
            thread_id,
            checkpoint_ns,
            view_id,
            session_id=session_id,
            connection=connection,
        )
        if selection_view_id is not None:
            selected = set(self._storage._view_message_sequences(
                thread_id, checkpoint_ns, selection_view_id,
                session_id=session_id, connection=connection,
            ))
            sequences = [sequence for sequence in sequences if sequence in selected]
        additional = set(additional_message_sequences) - set(sequences)
        if execution_fenced or additional:
            if connection is None:
                raise RuntimeError("执行上下文过滤必须复用当前 checkpoint snapshot")
            predecessor = self._context.assemblies._latest_context_assembly_connection(
                connection, session_id, thread_id, checkpoint_ns=checkpoint_ns,
            )
            # raw 消息过滤与当前执行选集共用一次准入计算，避免各自重验全部历史执行。
            selected_ids, excluded_ids = self.execution_context_selection(
                connection, session_id=session_id, thread_id=thread_id,
                checkpoint_ns=checkpoint_ns, view_id=execution_view_id or view_id,
                predecessor=predecessor,
            )
            if excluded_ids:
                placeholders = ",".join("?" for _ in excluded_ids)
                excluded_sequences = {row[0] for row in connection.execute(
                    "SELECT message.message_sequence FROM messages AS message JOIN item_catalog AS item "
                    "ON item.jsonl_offset=message.jsonl_offset AND item.jsonl_length=message.jsonl_length "
                    f"WHERE item.item_id IN ({placeholders})", tuple(excluded_ids),
                )}
                sequences = [sequence for sequence in sequences if sequence not in excluded_sequences]
            if execution_fenced:
                # 运行中的 display_only 服从实际派发资格；冷读补全根输入时
                # 保留冻结 channel 内已经存在的独立内部历史。
                allowed = set(selected_ids)
                allowed.update(row[0] for row in connection.execute(
                    "SELECT item_id FROM context_view_items WHERE view_id=? "
                    "AND visible=1 AND source_kind='canonical'", (view_id,),
                ))
                placeholders = ",".join("?" for _ in sequences)
                by_sequence = dict(connection.execute(
                    "SELECT message.message_sequence,item.item_id FROM messages message JOIN item_catalog item "
                    "ON item.jsonl_offset=message.jsonl_offset AND item.jsonl_length=message.jsonl_length "
                    f"WHERE message.message_sequence IN ({placeholders})", sequences,
                ))
                sequences = [sequence for sequence in sequences if by_sequence.get(sequence) in allowed]
            if additional:
                ordered = self._ordered_item_message_sequences(connection, selected_ids)
                positions = {sequence: index for index, sequence in enumerate(ordered)}
                pending = iter(sequence for sequence in ordered if sequence in additional)
                next_sequence = next(pending, None)
                merged: list[int] = []
                # 冻结 raw 的相对顺序保留，只按共同选集定位本次需要补齐的根和工具消息。
                for sequence in sequences:
                    while (next_sequence is not None and sequence in positions
                           and positions[next_sequence] < positions[sequence]):
                        merged.append(next_sequence)
                        next_sequence = next(pending, None)
                    merged.append(sequence)
                if next_sequence is not None:
                    merged.extend((next_sequence, *pending))
                sequences = merged
        if not sequences:
            return []
        admission = current_execution_admission(langgraph_thread_id=thread_id) if execution_fenced else None
        values = self._read_messages(
            session_id,
            thread_id,
            checkpoint_ns,
            sequences,
            connection=connection,
            admission=admission,
        )
        return [self._storage._codec().from_dict(value) for value in values]
