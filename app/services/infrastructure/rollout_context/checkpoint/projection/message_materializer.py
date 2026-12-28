"""v2 checkpoint message materialization and view-chain validation owner。

本模块只从已经提交的 item/catalog/view 读取并校验，不推断 v1 物理
邻接，也不把 LangChain message 作为持久化事实。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import nullcontext
from functools import partial
from typing import TYPE_CHECKING

from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.execution.terminal_helpers import (
    read_terminal_result,
)
from app.services.infrastructure.rollout_context.storage.catalog.message_groups import (
    read_message_group,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_ancestry import (
    validate_view_lineage,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
    strict_optional_text,
    strict_text,
)
from app.services.mapping.itemized.carrier_dedup import superseded_item_ids

if TYPE_CHECKING:
    from app.domain.itemized.execution_admission import ExecutionAdmission
    from app.services.infrastructure.rollout_context.storage.primitives import (
        RolloutReadSnapshot,
    )


class RolloutMessageMaterializerMixin:
    """消息 locator、canonical item 读取和 context view chain 校验 owner。"""

    def _available_message_groups(
        self, session_id: str, thread_id: str, checkpoint_ns: str, sequences: Iterable[int],
        *, connection: sqlite3.Connection, snapshot: RolloutReadSnapshot | None = None,
    ):
        """只展开调用方核过可见性的冻结消息组，保留缺口对应的原序号。"""
        groups: dict[int, list[str]] = {}
        for sequence, item_id in connection.execute(
            "SELECT m.message_sequence,member.item_id FROM json_each(?) requested "
            "CROSS JOIN messages m ON m.message_sequence=requested.value "
            "CROSS JOIN item_catalog anchor ON anchor.jsonl_offset=m.jsonl_offset AND anchor.jsonl_length=m.jsonl_length "
            "CROSS JOIN item_catalog member ON member.item_id=anchor.item_id OR "
            "(member.message_group_id=anchor.message_group_id AND json_type(anchor.projection_manifest_json,'$.projection_group')='object') "
            "ORDER BY m.message_sequence,member.item_sequence",
            (json.dumps(tuple(sequences)),),
        ):
            groups.setdefault(sequence, []).append(item_id)
        available = self._storage.read_available_items(
            session_id, thread_id, checkpoint_ns=checkpoint_ns, snapshot=snapshot,
            connection=connection if snapshot is None else None,
            item_ids=(item_id for group in groups.values() for item_id in group),
        )
        return groups, {item.item_id: item for item in available.items}, {gap.item_id: gap for gap in available.gaps}

    @staticmethod
    def _interrupted_tool_models(
        connection: sqlite3.Connection, sequence_values: tuple[int, ...], admission: ExecutionAdmission,
    ) -> set[tuple[str | None, str]]:
        """私有图读写共同排除的旧工具组，原请求选集仍保留其成员。"""
        lost_calls = set()
        for execution, turn, model, outcome in connection.execute(
            "SELECT DISTINCT m.execution_id,m.turn_id,"
            "json_extract(i.projection_manifest_json,'$.projection_identity.model_call_id'),e.outcome "
            "FROM json_each(?) selected JOIN messages m ON m.message_sequence=selected.value "
            "JOIN item_catalog i ON i.jsonl_offset=m.jsonl_offset AND i.jsonl_length=m.jsonl_length "
            "JOIN executions e ON e.execution_id=m.execution_id AND e.turn_id IS m.turn_id "
            "JOIN tool_calls t ON t.assistant_message_sequence=m.message_sequence "
            "WHERE m.execution_id<>? AND e.outcome IN ('execution_lost','interrupted','cancelled') "
            "AND t.result_message_sequence IS NULL AND t.fork_missing_result_item_id IS NULL",
            (json.dumps(sequence_values), admission.execution_id),
        ):
            terminal = read_terminal_result(connection, execution_id=execution, turn_id=turn)
            if terminal is None or terminal.outcome != outcome or not model:
                raise RuntimeError("history-unavailable: 未闭合工具组缺少原模型调用或中断提交")
            lost_calls.add((turn, model))
        return lost_calls

    def _read_messages(
        self,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str,
        sequences: Iterable[int],
        *,
        connection: sqlite3.Connection | None = None,
        admission: ExecutionAdmission | None = None,
    ) -> list[dict[str, object]]:
        session_id = strict_text(session_id, field="_read_messages.session_id")
        thread_id = strict_text(thread_id, field="_read_messages.thread_id")
        sequence_values = tuple(
            dict.fromkeys(
                strict_non_negative_int(value, field="message_sequence")
                for value in sequences
            )
        )
        if not sequence_values:
            return []
        values: list[tuple[int, tuple[CanonicalItemRecord, ...], dict[str, object]]] = []
        if connection is None:
            with self._storage.read_connection(session_id, thread_id, checkpoint_ns) as owned_connection:
                return self._read_messages(
                    session_id,
                    thread_id,
                    checkpoint_ns,
                    sequence_values,
                    connection=owned_connection,
                    admission=admission,
                )
        rows = connection.execute(
            "SELECT m.message_sequence, m.message_id, m.turn_id, m.created_at, "
            "m.jsonl_offset, m.jsonl_length FROM messages AS m "
            "WHERE m.message_sequence IN ("
            + ",".join("?" for _ in sequence_values)
            + ") ORDER BY m.message_sequence",
            sequence_values,
        ).fetchall()
        found_sequences: set[int] = set()
        skipped = set()
        if admission is not None:
            groups, by_id, gaps = self._available_message_groups(
                session_id, thread_id, checkpoint_ns, sequence_values, connection=connection,
            )
            # 中断且缺结果的组只能在 Provider 请求中补齐。私有图不能再调度旧工具，
            # 也不能将临时配对写回下一次 checkpoint。
            lost_calls = self._interrupted_tool_models(connection, sequence_values, admission)
            if gaps:
                if admission.turn_id is None:
                    raise RuntimeError("history-unavailable: 内部执行缺少原消息组")
                lost_calls.update(self.require_terminal_history_gaps(connection, gaps, admission.turn_id))
            if gaps or lost_calls:
                # 私有图通道不能把残缺消息组重新写成原消息，也不能留下孤立工具结果。
                # 请求选集独立读取原 canonical 成员，仍然保留可配对的工具调用和结果。
                skipped = {sequence for sequence, group in groups.items() if any(
                    key in gaps or (by_id[key].projection_identity is not None and
                    (by_id[key].turn_id, by_id[key].projection_identity.model_call_id) in lost_calls)
                    for key in group
                )}
        with (nullcontext() if admission is not None else self._storage.jsonl_path(
            session_id,
            checkpoint_ns,
            thread_id=thread_id,
        ).open("rb")) as stream:
            # 同一批消息只读同一事务；commit 与历史授权共用成功校验，
            # 每条 item 的 locator、正文和投影仍逐条核验，下一批重新检查。
            read_item = partial(
                self._storage._read_item_at,
                validated_commits=set(), validated_scopes=set(),
            )
            for (
                sequence_value,
                message_id,
                turn_id,
                created_at,
                offset_value,
                length_value,
            ) in rows:
                sequence = strict_non_negative_int(
                    sequence_value,
                    field="SQLite message_sequence",
                )
                if sequence in found_sequences:
                    raise RuntimeError(
                        f"SQLite messages 存在重复 message_sequence: {sequence}"
                    )
                found_sequences.add(sequence)
                if sequence in skipped:
                    continue
                message_id = strict_text(message_id, field="messages.message_id")
                turn_id = strict_optional_text(turn_id, field="messages.turn_id")
                created_at = strict_text(
                    created_at, field="messages.created_at"
                )
                offset = strict_non_negative_int(
                    offset_value,
                    field=f"SQLite message offset: {message_id}",
                )
                length = strict_non_negative_int(
                    length_value,
                    field=f"SQLite message length: {message_id}",
                )
                if length == 0:
                    raise RuntimeError(
                        f"SQLite message length 必须大于 0: {message_id}"
                    )
                items = tuple(by_id[key] for key in groups[sequence]) if admission is not None else read_message_group(
                    connection,
                    stream,
                    offset=offset,
                    length=length,
                    read_item=read_item,
                )
                item = items[-1]
                # checkpoint 与 fork anchor 会再次进入 canonical 提交，必须保留原 payload；
                # target-local 附件引用只在公开历史和 Provider 请求边界投影。
                message = self._storage._codec().project_message(items)
                item_message_id = (item.projection_identity.projection_message_id if item.projection_identity is not None else None)
                item_message_id = strict_optional_text(
                    item_message_id,
                    field="canonical item projection_message_id",
                )
                if item_message_id is not None and item_message_id != message_id:
                    raise RuntimeError(
                        "item 与 SQLite message identity 不一致: "
                        f"message={message_id}, item={item.item_id}"
                    )
                values.append(
                    (sequence, tuple(items), self._hydrate_message_identity(
                        message,
                        message_id=message_id,
                        turn_id=turn_id,
                        created_at=created_at,
                    ))
                )
        missing_sequences = tuple(
            sequence for sequence in sequence_values if sequence not in found_sequences
        )
        if missing_sequences:
            raise RuntimeError(
                "SQLite messages 缺少请求的 message_sequence: "
                + ",".join(str(sequence) for sequence in missing_sequences)
            )
        order = {sequence: index for index, sequence in enumerate(sequence_values)}
        values.sort(key=lambda group_value: order[group_value[0]])
        # 私有 checkpoint 恢复也复用 typed carrier 去重；已被完整 checkpoint
        # carrier 替代的 stream 影子不得再次成为 LangGraph 工具调用输入。
        superseded = superseded_item_ids(tuple(
            item for _sequence, group, _value in values for item in group
        ))
        return [value for _sequence, group, value in values
                if not all(item.item_id in superseded for item in group)]




    @staticmethod
    def _hydrate_message_identity(
        message: Mapping[str, object],
        *,
        message_id: str,
        turn_id: str | None,
        created_at: str,
    ) -> dict[str, object]:
        """把 SQLite 的 canonical identity 回填到 LangChain 消息。

        JSONL 只保存模型消息原文，原文不要求把业务层的 message_id、Turn
        和持久化时间重复写入 response_metadata。SQLite 是这些字段的权威
        来源；读取 checkpoint、Replay 和 Fork 时必须把它们恢复到
        BaseMessage，否则同一条消息在 Web DTO 和 replay 定位中会失去身份。
        该回填只发生在内存中的反序列化副本，不改变 JSONL canonical 内容。
        """
        hydrated = dict(message)
        raw_data = hydrated.get("data")
        if not isinstance(raw_data, Mapping):
            raise TypeError("rollout 消息 data 必须是对象")
        data = dict(raw_data)
        raw_metadata = data.get("response_metadata")
        metadata = dict(raw_metadata) if isinstance(raw_metadata, Mapping) else {}
        metadata["message_id"] = message_id
        metadata["created_at"] = created_at
        metadata["updated_at"] = created_at
        raw_message_metadata = metadata.get("message_metadata")
        message_metadata = (
            dict(raw_message_metadata)
            if isinstance(raw_message_metadata, Mapping)
            else {}
        )
        if turn_id is None:
            message_metadata.pop("turn_id", None)
        else:
            message_metadata["turn_id"] = turn_id
        message_metadata.pop("job_id", None)
        metadata["message_metadata"] = message_metadata
        data["response_metadata"] = metadata
        data["id"] = message_id
        hydrated["data"] = data
        return hydrated


    def materialize_messages(
        self,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str,
        message_sequence: int,
        *,
        snapshot: RolloutReadSnapshot | None = None,
        context_ranges: Iterable[tuple[str, int, int]] | None = None,
    ) -> list[object]:
        session_id = strict_text(session_id, field="materialize_messages.session_id")
        thread_id = strict_text(thread_id, field="materialize_messages.thread_id")
        with self._storage.read_connection(
            session_id, thread_id, checkpoint_ns, snapshot=snapshot,
        ) as connection:
            ranges = tuple(context_ranges or ())
            if ranges:
                sequences = self._storage._view_message_sequences(
                    thread_id,
                    checkpoint_ns,
                    ranges[-1][0],
                    connection=connection,
                )
            else:
                row = self._checkpoint_row(connection, checkpoint_ns, None)
                sequences = (
                    self._storage._view_message_sequences(
                        thread_id,
                        checkpoint_ns,
                        strict_text(row[6], field="checkpoints.view_id"),
                        connection=connection,
                    )
                    if row
                    else []
                )
            return [
                self._storage._codec().from_dict(value)
                for value in self._read_messages(
                    session_id,
                    thread_id,
                    checkpoint_ns,
                    sequences,
                    connection=connection,
                )
            ]


    def resolve_context_chain_ranges(
        self, snapshot: RolloutReadSnapshot, message_sequence: int | None = None
    ) -> tuple[tuple[str, int, int], ...]:
        """省略序号读取 active view；显式序号读取冻结 checkpoint selection。"""
        connection = snapshot.connection
        row = None
        if message_sequence is not None:
            row = connection.execute(
                "SELECT c.view_id, c.message_sequence, c.control_sequence FROM checkpoints AS c "
                "WHERE c.checkpoint_ns = ? AND c.message_sequence = ? "
                "ORDER BY c.control_sequence DESC LIMIT 1",
                (snapshot.checkpoint_ns, message_sequence),
            ).fetchone()
        if row is not None:
            strict_non_negative_int(
                row[2], field="checkpoints.control_sequence"
            )
        if row is None:
            row = connection.execute(
                "SELECT cv.view_id, cv.head_message_sequence "
                "FROM context_views AS cv "
                "JOIN branches AS b ON b.head_view_id = cv.view_id "
                "WHERE b.branch_id = ? AND b.status = 'active' LIMIT 1",
                (snapshot.manifest.active_branch_id,),
            ).fetchone()
        if row is None or row[0] is None:
            return ()
        view_id = strict_text(row[0], field="context_views.view_id")
        head_sequence = strict_non_negative_int(
            row[1], field="context_views.head_message_sequence"
        )
        # 当前 view 已冻结完整 membership，分页和正文读取不沿祖先继承成员。
        # 父链和 jump 审计留给显式校验，避免普通读取随历史深度重复遍历。
        return ((view_id, 0, head_sequence),)


    def validate_context_view_chain(
        self,
        thread_id: str,
        checkpoint_ns: str,
        view_id: str,
    ) -> None:
        """校验 context view 父链与 jump table，发现损坏立即失败。"""
        session_id = self._storage._session_id_from_owner_scope(thread_id)
        with self._storage.read_connection(session_id, thread_id, checkpoint_ns) as connection:
            self._validate_context_view_chain_connection(connection, view_id)


    def _validate_context_view_chain_connection(
        self,
        connection: sqlite3.Connection,
        view_id: str,
    ) -> None:
        validate_view_lineage(connection, view_id)

    def decode_indexed_message(
        self, value: object, *, summary_only: bool = False
    ) -> object:
        del summary_only
        if not isinstance(value, dict):
            raise TypeError("rollout message 必须是对象")
        return self._storage._codec().from_dict(value)
