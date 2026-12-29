"""v2 checkpoint context view message projection owner。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection
from dataclasses import replace
from typing import TYPE_CHECKING

from app.core.execution_admission_context import current_execution_admission
from app.services.infrastructure.rollout_context.checkpoint.active_selection import (
    FrozenChannel,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_membership import (
    InputAppend,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_text,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.checkpoint.active_selection import (
        ChannelRead,
        CommittedPrefix,
    )
    from app.services.infrastructure.rollout_context.checkpoint.codec.message_channel import (
        MessageWindow,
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
        connection: sqlite3.Connection,
        selection_view_id: str | None = None,
        execution_view_id: str | None = None,
        additional_message_sequences: Collection[int] = (),
        execution_fenced: bool = False,
        committed: CommittedPrefix | None = None,
        capture: ChannelRead | None = None,
    ) -> list[object] | MessageWindow:
        view_id = strict_text(view_id, field="context_views.view_id")
        members = self._storage.view_message_members(connection, view_id)
        frozen = sequences = list(members)
        if selection_view_id is not None:
            selected = self._storage.view_message_members(connection, selection_view_id)
            sequences = [sequence for sequence in sequences if sequence in selected]
        additional = set(additional_message_sequences).difference(sequences)
        admission = current_execution_admission(langgraph_thread_id=thread_id) if execution_fenced else None
        appended_root = None
        private_members = False
        excluded_ids = ()
        if execution_fenced or additional:
            private_members = execution_fenced and any(source != "canonical" for _, source in members.values())
            # 冻结的 canonical 成员只受执行栅栏约束。补入新消息或恢复私有展示项时才需当前选集顺序。
            # 已核实前驱、通道和当前根。仅追加处于活动选集末尾的根时，旧 canonical
            # 消息的相对位置无需重算。私有展示、缺口和跨分支仍走完整选集。
            if (admission is not None and admission.turn_id and not private_members and len(additional) == 1
                    and committed is not None and committed.channel is not None and selection_view_id is None
                    and tuple(sequences) == committed.channel.sequences and admission.turn_id != committed.snapshot.turn_id):
                appended_root = connection.execute(
                    "SELECT item.item_id,message.message_sequence FROM turn_records turn "
                    "JOIN item_catalog item ON item.item_id=turn.root_input_item_id "
                    "JOIN messages message USING(jsonl_offset,jsonl_length) "
                    "JOIN context_view_items member ON member.item_id=item.item_id "
                    "WHERE member.view_id=? AND member.visible=1 AND member.context_selected=1 "
                    "AND member.source_kind='canonical' AND item.semantic_kind='user_input' "
                    "AND turn.turn_id=? AND message.execution_id=? AND message.message_sequence=? "
                    "AND member.context_ordinal=(SELECT MAX(context_ordinal) FROM context_view_items "
                    "WHERE view_id=member.view_id AND visible=1 AND context_selected=1)",
                    (execution_view_id, admission.turn_id, admission.execution_id, next(iter(additional))),
                ).fetchone()
                if appended_root is not None and appended_root[0] in committed.history.by_id:
                    appended_root = None
            if admission is not None and (not additional or appended_root is not None) and not private_members:
                if (admission.session_id, admission.thread_id) != (session_id, thread_id):
                    raise ValueError("execution context fence 与当前 owner 不一致")
                _, excluded_ids = self._context.executions.execution_context_fence(
                    admission, connection=connection, checkpoint_ns=checkpoint_ns,
                )
                selected_ids = ()
            else:
                predecessor = committed.snapshot if committed is not None else self._context.assemblies._latest_context_assembly_connection(
                    connection, session_id, thread_id, checkpoint_ns=checkpoint_ns,
                )
                selected_ids, excluded_ids = self.execution_context_selection(
                    connection, session_id=session_id, thread_id=thread_id,
                    checkpoint_ns=checkpoint_ns, view_id=execution_view_id or view_id,
                    predecessor=predecessor,
                )
            if excluded_ids or private_members:
                allowed = set(selected_ids)
                sequences = [
                    sequence for sequence in sequences
                    if members[sequence][0] not in excluded_ids
                    and (not execution_fenced or members[sequence][1] == "canonical" or members[sequence][0] in allowed)
                ]
            if appended_root is not None:
                if appended_root[0] not in excluded_ids:
                    sequences = [*sequences, appended_root[1]]
            elif additional:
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
        # 已核验分支、正文前缀和选集。只有在原通道后恰好追加当前根时，才可
        # 跳过旧消息组的再物化。工具补齐、改写、撤销或重排仍走完整投影。
        prior = committed.channel if committed is not None else None
        start = 0
        if (prior is not None and admission is not None and admission.turn_id is not None
                and len(sequences) == len(prior.sequences) + 1 and tuple(sequences[:-1]) == prior.sequences
                and connection.execute(
                    "SELECT 1 FROM turn_records t JOIN item_catalog i ON i.item_id=t.root_input_item_id "
                    "JOIN messages m USING(jsonl_offset,jsonl_length) WHERE t.turn_id=? AND m.message_sequence=? "
                    "AND m.execution_id=? AND i.semantic_kind='user_input'",
                    (admission.turn_id, sequences[-1], admission.execution_id),
                ).fetchone()):
            start = len(prior.sequences)
        elif (capture is not None and capture.freeze and capture.private_prefix is not None
                and admission is not None and selection_view_id is None and sequences == frozen
                and not private_members and not excluded_ids):
            # 新根已用冻结通道启动本轮。收尾时核对原字节、顺序和新增成员的执行归属，
            # 本轮的调用只能替换本轮载体，不能跨执行消掉旧消息。
            prefix = capture.private_prefix
            suffix = sequences[len(prefix.sequences):]
            if (suffix and tuple(sequences[:len(prefix.sequences)]) == prefix.sequences
                    and prefix.jsonl_prefix is not None
                    and prefix.jsonl_prefix.matches(self._storage.jsonl_path(
                        session_id, checkpoint_ns, thread_id=thread_id,
                    ).stat())
                    and connection.execute(
                        "SELECT COUNT(*) FROM messages WHERE execution_id=? AND message_sequence IN "
                        "(SELECT value FROM json_each(?))",
                        (admission.execution_id, json.dumps(suffix)),
                    ).fetchone() == (len(suffix),)):
                prior = prefix
                start = len(prefix.sequences)
        values = self._read_messages(
            session_id,
            thread_id,
            checkpoint_ns,
            sequences[start:] if start else sequences,
            connection=connection,
            admission=admission,
        )
        codec = self._storage._codec()
        if start:
            # 输入提交只读取消息与 anchor，借用写窗口的私有前缀。公开图仅读取独立副本。
            if capture is not None and capture.input_only:
                if (appended_root is not None and not excluded_ids and execution_view_id is not None
                        and sequences[:-1] == frozen and len(values) == 1
                        and not connection.execute(
                            "SELECT 1 FROM executions WHERE execution_id<>? AND outcome='unknown' LIMIT 1",
                            (admission.execution_id,),
                        ).fetchone()):
                    capture.root = InputAppend(view_id, execution_view_id, committed.layout.assembly_id, *appended_root)
                return [*prior.messages, *(codec.from_dict(value) for value in values)]
            if capture is not None and not capture.freeze:
                capture.private_prefix = prior
        if capture is not None and admission is not None and len(values) + start == len(sequences):
            # 已核对的追加只编码新增段。其它路径完整冻结，禁止按序号借用内容可能已变的前缀。
            capture.exact = selection_view_id is None and sequences == frozen
            if capture.freeze:
                private = tuple(codec.from_dict(value) for value in values)
                capture.channel = FrozenChannel.freeze(tuple(sequences), private, prior if start else None)
                if capture.exact and not private_members and not excluded_ids:
                    capture.channel = replace(
                        capture.channel, jsonl_prefix=self._storage.observe_jsonl_prefix(session_id, thread_id),
                    )
        if capture is not None and capture.channel is not None:
            return capture.channel.materialize()
        messages = [codec.from_dict(value) for value in values]
        return prior.materialize(messages) if start else messages
