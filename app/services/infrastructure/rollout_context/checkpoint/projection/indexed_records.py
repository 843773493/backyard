"""v2 catalog 的 indexed Turn/item history SQL 查询。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import nullcontext
from functools import partial
from typing import TYPE_CHECKING

from app.domain.itemized.identity.item_projection import ItemProjectionManifest
from app.domain.itemized.identity.tool_call_identity import matches_tool_call_id
from app.services.infrastructure.rollout_context.storage.catalog.item_recovery import (
    ItemReadGap,
)
from app.services.infrastructure.rollout_context.storage.catalog.message_groups import (
    read_message_group,
)
from app.services.infrastructure.rollout_context.storage.catalog.turn_projections import (
    VISIBLE_NORMAL_TURN_PREDICATE,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
    strict_optional_text,
    strict_text,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.primitives import (
        RolloutReadSnapshot,
    )


def _positive_int(value: object, *, field: str) -> int:
    result = strict_non_negative_int(value, field=field)
    if result == 0:
        raise RuntimeError(f"{field} 必须是正整数")
    return result


def _indexed_row(row: tuple[object, ...], *, field: str) -> tuple[int, str, int, int]:
    if len(row) != 4:
        raise RuntimeError(f"{field} 字段数非法: {len(row)}")
    sequence = _positive_int(row[0], field=f"{field}.message_sequence")
    turn_id = strict_text(row[1], field=f"{field}.turn_id")
    offset = strict_non_negative_int(row[2], field=f"{field}.jsonl_offset")
    length = _positive_int(row[3], field=f"{field}.jsonl_length")
    return sequence, turn_id, offset, length


def _turn_span_row(row: tuple[object, ...], *, field: str) -> tuple[str, int, int]:
    if len(row) != 3:
        raise RuntimeError(f"{field} 字段数非法: {len(row)}")
    turn_id = strict_text(row[0], field=f"{field}.turn_id")
    first_sequence = _positive_int(row[1], field=f"{field}.first_message_sequence")
    last_sequence = _positive_int(row[2], field=f"{field}.last_message_sequence")
    if last_sequence < first_sequence:
        raise RuntimeError(f"{field} 消息范围反向: turn_id={turn_id}")
    return turn_id, first_sequence, last_sequence


def _sequence_ranges(
    ranges: Iterable[tuple[str, int, int]] | None,
) -> tuple[tuple[str, int, int], ...]:
    result: list[tuple[str, int, int]] = []
    for index, value in enumerate(ranges or ()):
        if len(value) != 3:
            raise RuntimeError(f"context sequence range 字段数非法: index={index}")
        view_id = strict_text(value[0], field="context sequence range.view_id")
        start = strict_non_negative_int(value[1], field="context sequence range.start")
        end = strict_non_negative_int(value[2], field="context sequence range.end")
        if end < start:
            raise RuntimeError(
                f"context sequence range 不能反向: view={view_id}, start={start}, end={end}"
            )
        result.append((view_id, start, end))
    return tuple(result)


class IndexedRecordQueryMixin:
    """按已提交索引读取 Turn/item 记录，不扫描 v1 或 wire message。"""

    def _records_for_turns(
        self,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str,
        turn_ids: Iterable[str],
        *,
        message_roles: Iterable[str] | None = None,
        sequences: Iterable[int] | None = None,
        tool_kinds: Iterable[str] | None = None,
        tool_call_ids: Iterable[str] | None = None,
        view_id: str | None = None,
        connection: sqlite3.Connection | None = None,
        context_cutoff: int | None = None,
        commit_cutoff: int | None = None,
    ) -> list[tuple[int, str, int, int]]:
        ids = tuple(
            dict.fromkeys(
                strict_text(value, field="indexed_records.turn_id")
                for value in turn_ids
            )
        )
        if not ids:
            return []
        if connection is None:
            with self._storage.read_connection(session_id, thread_id, checkpoint_ns) as owned_connection:
                return self._records_for_turns(
                    session_id,
                    thread_id,
                    checkpoint_ns,
                    ids,
                    message_roles=message_roles,
                    sequences=sequences,
                    tool_kinds=tool_kinds,
                    tool_call_ids=tool_call_ids,
                    view_id=view_id,
                    connection=owned_connection,
                    context_cutoff=context_cutoff,
                    commit_cutoff=commit_cutoff,
                )
        predicates = ["m.turn_id IN (" + ",".join("?" for _ in ids) + ")"]
        # 任务根由已派发的 ContextNotice 投影；消息分页只返回真实用户正文。
        predicates.append(
            "(m.role<>'user' OR NOT EXISTS (SELECT 1 FROM turn_records owner "
            "JOIN item_catalog root ON root.item_id=owner.root_input_item_id "
            "WHERE owner.turn_id=m.turn_id AND root.semantic_kind='task_input' "
            "AND root.jsonl_offset=m.jsonl_offset AND root.jsonl_length=m.jsonl_length))"
        )
        params: list[object] = list(ids)
        roles = tuple(
            dict.fromkeys(
                strict_text(value, field="indexed_records.message_role")
                for value in (message_roles or ())
            )
        )
        if message_roles is not None and not roles:
            # 显式空角色集合表示调用方不需要普通 message 行；不能退化为
            # 不加 role 条件，否则 ToolRow 定点补载会重新读取整轮消息。
            predicates.append("0")
        elif roles:
            predicates.append("m.role IN (" + ",".join("?" for _ in roles) + ")")
            params.extend(roles)
        selected = {
            _positive_int(value, field="indexed_records.message_sequence")
            for value in sequences or ()
        }
        if selected:
            predicates.append(
                "m.message_sequence IN (" + ",".join("?" for _ in selected) + ")"
            )
            params.extend(sorted(selected))
        view_id = strict_optional_text(view_id, field="indexed_records.view_id")
        if view_id is not None:
            predicates.append(
                "EXISTS (SELECT 1 FROM context_view_turns cvt WHERE cvt.view_id = ? AND cvt.turn_id = m.turn_id)"
            )
            params.append(view_id)
        rows = connection.execute(
            # 未指定精确序号时按 Turn 索引定位；role 索引会扫描整个历史的同角色消息。
            "SELECT m.message_sequence, m.turn_id, m.jsonl_offset, m.jsonl_length "
            "FROM messages m "
            + ("" if selected else "INDEXED BY messages_turn_index ")
            + "WHERE "
            + " AND ".join(predicates)
            + " ORDER BY m.message_sequence",
            tuple(params),
        ).fetchall()
        result = {
            _indexed_row(tuple(row), field="indexed_records.message") for row in rows
        }
        tool_predicates: list[str] = []
        tool_params: list[object] = []
        selected_tool_ids = tuple(
            strict_text(value, field="indexed_records.tool_call_id")
            for value in dict.fromkeys(tool_call_ids or ())
        )
        if selected_tool_ids:
            carriers = connection.execute(
                "SELECT tc.tool_call_id, tc.assistant_message_sequence, carrier.projection_manifest_json "
                "FROM tool_calls tc JOIN messages assistant "
                "ON assistant.message_sequence = tc.assistant_message_sequence "
                "JOIN item_catalog carrier ON carrier.jsonl_offset = assistant.jsonl_offset "
                "AND carrier.jsonl_length = assistant.jsonl_length "
                "WHERE assistant.turn_id IN ("
                + ",".join("?" for _ in ids)
                + ")",
                ids,
            ).fetchall()
            for call_id, assistant_sequence, manifest_json in carriers:
                call_id = strict_text(call_id, field="tool_calls.tool_call_id")
                identity = ItemProjectionManifest.from_dict(
                    json.loads(
                        strict_text(
                            manifest_json,
                            field="item_catalog.projection_manifest_json",
                        )
                    )
                ).projection_identity
                if any(
                    matches_tool_call_id(identity, call_id, selected_id)
                    for selected_id in selected_tool_ids
                ):
                    tool_predicates.append(
                        "(tc.tool_call_id = ? AND tc.assistant_message_sequence = ?)"
                    )
                    tool_params.extend(
                        (call_id, _positive_int(assistant_sequence, field="tool_calls.assistant_message_sequence"))
                    )
        tool_id_filter = (
            " AND (" + " OR ".join(tool_predicates) + ")"
            if tool_predicates
            else " AND 0" if tool_call_ids is not None else ""
        )
        tool_id_params = tuple(tool_params)
        if tool_predicates:
            # 一个 assistant message 可能同时声明多个工具；先取命中 call 所在的
            # assistant message，后续 mapper 再按 tool_call_id 过滤 payload。
            assistant_rows = connection.execute(
                "SELECT tc.assistant_message_sequence, m.turn_id, m.jsonl_offset, m.jsonl_length "
                "FROM tool_calls tc JOIN messages m ON m.message_sequence = tc.assistant_message_sequence "
                "WHERE m.turn_id IN ("
                + ",".join("?" for _ in ids)
                + ")"
                + tool_id_filter,
                (*ids, *tool_id_params),
            ).fetchall()
            result.update(
                _indexed_row(tuple(row), field="indexed_records.tool_call")
                for row in assistant_rows
            )
        if tool_kinds:
            for kind in dict.fromkeys(
                strict_text(value, field="indexed_records.tool_kind")
                for value in tool_kinds
            ):
                if kind == "tool_call":
                    tool_rows = connection.execute(
                        "SELECT tc.assistant_message_sequence, m.turn_id, m.jsonl_offset, m.jsonl_length FROM tool_calls tc JOIN messages m ON m.message_sequence = tc.assistant_message_sequence WHERE m.turn_id IN ("
                        + ",".join("?" for _ in ids)
                        + ")"
                        + tool_id_filter,
                        (*ids, *tool_id_params),
                    ).fetchall()
                elif kind == "tool_result":
                    tool_rows = connection.execute(
                        "SELECT tc.result_message_sequence, m.turn_id, m.jsonl_offset, m.jsonl_length FROM tool_calls tc JOIN messages m ON m.message_sequence = tc.result_message_sequence WHERE tc.result_message_sequence IS NOT NULL AND m.turn_id IN ("
                        + ",".join("?" for _ in ids)
                        + ")"
                        + tool_id_filter,
                        (*ids, *tool_id_params),
                    ).fetchall()
                else:
                    raise ValueError(f"未知 indexed record tool kind: {kind}")
                result.update(
                    _indexed_row(tuple(row), field=f"indexed_records.{kind}")
                    for row in tool_rows
                )
        if view_id is not None and result:
            # backing 只供恢复与归属校验；历史正文必须整组属于实际展示 view。
            # 从本页消息定位 item；逐成员聚合 membership，避免 LEFT JOIN 展开所有历史 view。
            # MIN 要求命中的 membership 全部可见且为 canonical；无 membership 的 NULL 同样拒绝。
            visible_rows = connection.execute(
                "SELECT m.message_sequence FROM messages AS m "
                "CROSS JOIN item_catalog AS anchor ON anchor.jsonl_offset = m.jsonl_offset "
                "AND anchor.jsonl_length = m.jsonl_length "
                "CROSS JOIN context_view_items AS membership ON membership.item_id = anchor.item_id "
                "AND membership.view_id = ? AND membership.visible = 1 "
                "AND membership.source_kind = 'canonical' "
                "AND (? IS NULL OR membership.context_selected=1 AND membership.context_ordinal<=? AND anchor.commit_id<=?) "
                "WHERE m.message_sequence IN ("
                + ",".join("?" for _ in result)
                + ") AND NOT EXISTS (SELECT 1 FROM item_catalog AS member "
                "WHERE member.message_group_id = anchor.message_group_id "
                "AND (SELECT MIN(selected.visible = 1 AND selected.source_kind = 'canonical' "
                "AND (? IS NULL OR selected.context_selected=1 AND selected.context_ordinal<=? AND member.commit_id<=?)) "
                "FROM context_view_items AS selected WHERE selected.item_id = member.item_id "
                "AND selected.view_id = membership.view_id) IS NOT 1)",
                (view_id, context_cutoff, context_cutoff, commit_cutoff, *(row[0] for row in result),
                 context_cutoff, context_cutoff, commit_cutoff),
            ).fetchall()
            visible_sequences = {row[0] for row in visible_rows}
            result = {row for row in result if row[0] in visible_sequences}
        return sorted(result)

    def read_indexed_records(
        self,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str = "",
        *,
        after_sequence: int = 0,
        through_sequence: int | None = None,
        sequence_ranges: Iterable[tuple[str, int, int]] | None = None,
        branch_id: str | None = None,
        turn_id: str | None = None,
        kinds: Iterable[str] | None = None,
        snapshot: RolloutReadSnapshot | None = None,
    ) -> list[dict[str, object]]:
        strict_text(session_id, field="read_indexed_records.session_id")
        strict_text(thread_id, field="read_indexed_records.thread_id")
        strict_text(
            checkpoint_ns, field="read_indexed_records.checkpoint_ns", allow_empty=True
        )
        after_sequence = strict_non_negative_int(
            after_sequence, field="read_indexed_records.after_sequence"
        )
        if through_sequence is not None:
            through_sequence = strict_non_negative_int(
                through_sequence, field="read_indexed_records.through_sequence"
            )
            if through_sequence < after_sequence:
                raise ValueError(
                    "read_indexed_records through_sequence 不能小于 after_sequence"
                )
        branch_id = strict_optional_text(
            branch_id, field="read_indexed_records.branch_id"
        )
        del branch_id
        if kinds is not None:
            for kind in kinds:
                if (
                    strict_text(kind, field="read_indexed_records.kind")
                    != "message_append"
                ):
                    raise ValueError(f"未知 indexed record kind: {kind}")
        ranges = _sequence_ranges(sequence_ranges)
        with self._storage.read_connection(
            session_id, thread_id, checkpoint_ns, snapshot=snapshot,
        ) as connection:
            if turn_id is None:
                return []
            upper_bound = (
                through_sequence if through_sequence is not None else after_sequence
            )
            rows = self._records_for_turns(
                session_id,
                thread_id,
                checkpoint_ns,
                (turn_id,),
                sequences=range(after_sequence + 1, upper_bound + 1),
                view_id=ranges[-1][0] if ranges else None,
                connection=connection,
            )
            return self._read_record_envelopes(
                session_id,
                thread_id,
                checkpoint_ns,
                rows,
                connection=connection,
                snapshot=snapshot,
            )

    def read_indexed_records_batch(
        self,
        snapshot: RolloutReadSnapshot,
        *,
        turn_ids: Iterable[str],
        sequence_ranges: Iterable[tuple[str, int, int]] | None = None,
        branch_id: str | None = None,
        kinds: Iterable[str] | None = None,
        message_roles: Iterable[str] | None = None,
        tool_kinds: Iterable[str] | None = None,
        tool_call_ids: Iterable[str] | None = None,
        required_sequences: Mapping[str, Iterable[int]] | None = None,
        queued_roots: Mapping[str, int] | None = None,
        history_gaps: dict[str, list[ItemReadGap]] | None = None,
        context_cutoff: int | None = None,
        commit_cutoff: int | None = None,
    ) -> dict[str, list[dict[str, object]]]:
        branch_id = strict_optional_text(
            branch_id, field="read_indexed_records_batch.branch_id"
        )
        del branch_id
        if kinds is not None:
            for kind in kinds:
                if (
                    strict_text(kind, field="read_indexed_records_batch.kind")
                    != "message_append"
                ):
                    raise ValueError(f"未知 indexed record kind: {kind}")
        connection = snapshot.connection
        session_id = strict_text(
            snapshot.session_id, field="read_indexed_records_batch.session_id"
        )
        thread_id = strict_text(
            snapshot.thread_id, field="read_indexed_records_batch.thread_id"
        )
        checkpoint_ns = strict_text(
            snapshot.checkpoint_ns,
            field="read_indexed_records_batch.checkpoint_ns",
            allow_empty=True,
        )
        ids = tuple(
            dict.fromkeys(
                strict_text(value, field="read_indexed_records_batch.turn_id")
                for value in turn_ids
            )
        )
        ranges = _sequence_ranges(sequence_ranges)
        view_id = ranges[-1][0] if ranges else None
        result: dict[str, list[dict[str, object]]] = {turn_id: [] for turn_id in ids}
        rows = self._records_for_turns(
            session_id,
            thread_id,
            checkpoint_ns,
            ids,
            message_roles=message_roles,
            tool_kinds=tool_kinds,
            tool_call_ids=tool_call_ids,
            view_id=view_id,
            connection=connection,
            context_cutoff=context_cutoff,
            commit_cutoff=commit_cutoff,
        )
        required = required_sequences or {}
        # 先校验全部必需序号，再只补查基础选集缺少的消息；普通分页的 final 通常已在选集中。
        required_values = {
            _positive_int(
                sequence, field="read_indexed_records_batch.required_sequence"
            )
            for sequences in required.values()
            for sequence in sequences
        } - {row[0] for row in rows}
        if required_values:
            rows.extend(
                self._records_for_turns(
                    session_id,
                    thread_id,
                    checkpoint_ns,
                    ids,
                    sequences=required_values,
                    view_id=view_id,
                    connection=connection,
                    context_cutoff=context_cutoff,
                    commit_cutoff=commit_cutoff,
                )
            )
        if queued_roots and (message_roles is None or "user" in message_roles):
            rows.extend(self._records_for_turns(
                session_id, thread_id, checkpoint_ns, queued_roots,
                message_roles=("user",), sequences=queued_roots.values(), connection=connection,
            ))
        records = self._read_record_envelopes(
            session_id,
            thread_id,
            checkpoint_ns,
            sorted(rows),
            history_gaps=history_gaps,
            connection=connection,
            snapshot=snapshot,
        )
        for record in records:
            turn_id = record.get("turn_id")
            if not isinstance(turn_id, str) or turn_id not in result:
                raise RuntimeError("indexed record 返回未知或非法 turn_id")
            result[turn_id].append(record)
        return result

    def _read_record_envelopes(
        self,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str,
        rows: Iterable[tuple[int, str, int, int]],
        *,
        connection: sqlite3.Connection,
        snapshot: RolloutReadSnapshot | None,
        history_gaps: dict[str, list[ItemReadGap]] | None = None,
    ) -> list[dict[str, object]]:
        session_id = strict_text(session_id, field="_read_record_envelopes.session_id")
        thread_id = strict_text(thread_id, field="_read_record_envelopes.thread_id")
        checkpoint_ns = strict_text(
            checkpoint_ns,
            field="_read_record_envelopes.checkpoint_ns",
            allow_empty=True,
        )
        row_values = tuple(rows)
        if not row_values:
            return []
        row_values = tuple(
            _indexed_row(tuple(row), field="indexed_records.input")
            for row in row_values
        )
        result: list[dict[str, object]] = []
        indexed_rows = tuple(row_values)
        message_rows = connection.execute(
            "SELECT message_sequence, message_id, turn_id, role, created_at "
            "FROM messages WHERE message_sequence IN ("
            + ",".join("?" for _ in indexed_rows)
            + ")",
            tuple(row[0] for row in indexed_rows),
        ).fetchall()
        messages_by_sequence = {
            _positive_int(row[0], field="messages.message_sequence"): (
                strict_text(row[1], field="messages.message_id"),
                strict_text(row[2], field="messages.turn_id"),
                strict_text(row[3], field="messages.role"),
                strict_text(row[4], field="messages.created_at"),
            )
            for row in message_rows
        }
        # 历史批读已经逐组核过本页的可见性。整组消息不能精确还原时，
        # 仅跳过这次消息投影；独立的活动成员由 Turn 坐标按各自记录展示。
        if history_gaps is not None:
            groups, by_id, gaps = self._available_message_groups(
                session_id, thread_id, checkpoint_ns, (row[0] for row in indexed_rows),
                connection=connection, snapshot=snapshot,
            )
        path = snapshot.jsonl_path if snapshot is not None else self._storage.jsonl_path(
            session_id, checkpoint_ns, thread_id=thread_id,
        )
        with (path.open("rb") if history_gaps is None else nullcontext()) as stream:
            # 只在本次有界只读批次复用提交与历史授权，不能跨请求或写入复用。
            read_item = partial(
                self._storage._read_item_at,
                validated_commits=set(), validated_scopes=set(),
            )
            for sequence, turn_id_value, offset, length in indexed_rows:
                if history_gaps is not None:
                    group = groups[sequence]
                    if missing := [gaps[key] for key in group if key in gaps]:
                        history_gaps.setdefault(turn_id_value, []).extend(missing)
                        continue
                    items = tuple(by_id[key] for key in group)
                else:
                    items = read_message_group(
                        connection, stream, offset=offset, length=length, read_item=read_item,
                    )
                message_identity = messages_by_sequence.get(sequence)
                if message_identity is None:
                    raise RuntimeError(
                        f"indexed message 缺少 SQLite identity: sequence={sequence}"
                    )
                message_id, message_turn_id, role, created_at = message_identity
                message = self._storage._codec().project_message(items)
                if history_gaps is not None:
                    anchor = items[-1]
                    if (anchor.turn_id, anchor.wire_role, message["data"]["id"]) != (message_turn_id, role, message_id):
                        history_gaps.setdefault(turn_id_value, []).append(
                            ItemReadGap(anchor.item_id, anchor.item_sequence, "invalid_projection"),
                        )
                        continue
                message = self._context.attachment_projection.project_message_attachments(session_id, thread_id, message)
                message = self._hydrate_message_identity(
                    message,
                    message_id=message_id,
                    turn_id=message_turn_id,
                    created_at=created_at,
                )
                if message_turn_id != turn_id_value:
                    raise RuntimeError(
                        "indexed message 的 Turn identity 不一致: "
                        f"sequence={sequence}"
                    )
                result.append(
                    {
                        "kind": "message_append",
                        "sequence": sequence,
                        "_indexed_sequence": sequence,
                        "turn_id": message_turn_id,
                        "message_id": message_id,
                        "message": message,
                        "role": role,
                    }
                )
        return result

    def indexed_turn_spans(
        self,
        thread_id: str,
        checkpoint_ns: str = "",
        *,
        after_sequence: int = 0,
        through_sequence: int | None = None,
        branch_id: str | None = None,
        snapshot: RolloutReadSnapshot | None = None,
    ) -> list[tuple[str, int, int]]:
        strict_text(thread_id, field="indexed_turn_spans.thread_id")
        strict_text(
            checkpoint_ns, field="indexed_turn_spans.checkpoint_ns", allow_empty=True
        )
        after_sequence = strict_non_negative_int(
            after_sequence, field="indexed_turn_spans.after_sequence"
        )
        if through_sequence is not None:
            through_sequence = strict_non_negative_int(
                through_sequence, field="indexed_turn_spans.through_sequence"
            )
            if through_sequence < after_sequence:
                raise ValueError(
                    "indexed_turn_spans through_sequence 不能小于 after_sequence"
                )
        branch_id = strict_optional_text(
            branch_id, field="indexed_turn_spans.branch_id"
        )
        del branch_id

        def read(
            connection: sqlite3.Connection, active_branch_id: str
        ) -> list[tuple[str, int, int]]:
            active_branch_id = strict_text(
                active_branch_id, field="indexed_turn_spans.active_branch_id"
            )
            view_row = connection.execute(
                "SELECT head_view_id FROM branches WHERE branch_id = ? AND status = 'active'",
                (active_branch_id,),
            ).fetchone()
            if view_row is None or view_row[0] is None:
                raise RuntimeError(
                    "active branch 缺少 context view，拒绝从全局 turns 推导历史"
                )
            view_id = strict_text(view_row[0], field="indexed_turn_spans.head_view_id")
            rows = connection.execute(
                f"SELECT t.turn_id, t.first_message_sequence, t.last_message_sequence "
                f"FROM context_view_turns AS cvt JOIN turns AS t ON t.turn_id = cvt.turn_id "
                f"WHERE cvt.view_id = ? AND t.last_message_sequence > ? "
                f"AND (? IS NULL OR t.first_message_sequence <= ?) "
                f"AND {VISIBLE_NORMAL_TURN_PREDICATE} "
                "ORDER BY cvt.logical_turn_ordinal",
                (view_id, after_sequence, through_sequence, through_sequence),
            ).fetchall()
            return [
                _turn_span_row(tuple(row), field="indexed_turn_spans.row")
                for row in rows
            ]

        if snapshot is not None:
            return read(snapshot.connection, snapshot.manifest.active_branch_id)
        session_id = self._storage._session_id_from_owner_scope(thread_id)
        try:
            with self._storage.open_read_snapshot(session_id, thread_id, checkpoint_ns) as owned:
                return read(owned.connection, owned.manifest.active_branch_id)
        except RolloutNotMaterializedError:
            return []

    def indexed_turn_spans_for_ranges(
        self, snapshot: RolloutReadSnapshot, ranges: Iterable[tuple[str, int, int]]
    ) -> list[tuple[str, int, int]]:
        values = _sequence_ranges(ranges)
        if not values:
            return []
        view_id = values[-1][0]
        connection = snapshot.connection
        rows = connection.execute(
            f"SELECT cvt.turn_id, t.first_message_sequence, t.last_message_sequence FROM context_view_turns cvt JOIN turns t ON t.turn_id = cvt.turn_id WHERE cvt.view_id = ? AND {VISIBLE_NORMAL_TURN_PREDICATE} ORDER BY cvt.logical_turn_ordinal",
            (view_id,),
        ).fetchall()
        return [
            _turn_span_row(tuple(row), field="indexed_turn_spans_for_ranges.row")
            for row in rows
        ]
