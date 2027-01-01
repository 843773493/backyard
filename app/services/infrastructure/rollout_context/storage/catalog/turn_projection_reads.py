"""v2 catalog 的 Turn projection 读取与 canonical activity 归并。"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import timedelta
from typing import TYPE_CHECKING

from app.core.sqlite_state import load_sql
from app.domain.itemized.execution_steering import ExecutionSteerReceipt
from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.itemized.identity.tool_call_identity import matches_tool_call_id
from app.domain.persistent_task_storage import normalize_task_trigger
from app.services.infrastructure.rollout_context.execution.terminal_helpers import (
    read_terminal_result,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.catalog.projections import (
    item_preview_text,
)
from app.services.infrastructure.rollout_context.storage.catalog.tool_result_identity import (
    read_tool_result_summaries,
)
from app.services.infrastructure.rollout_context.storage.catalog.turn_activity_merge import (
    _finalize_projections,
    _merge_activity_items,
)
from app.services.infrastructure.rollout_context.storage.catalog.turn_coordinates import (
    TURN_COORDINATE_LOCATION_SQL,
)
from app.services.infrastructure.rollout_context.storage.catalog.turn_projection_helpers import (
    _required_datetime,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.block_pages import (
    page_in_set_sql,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
    strict_optional_non_negative_int,
    strict_optional_text,
    strict_text,
)

if TYPE_CHECKING:
    from app.domain.session_catalog import SharedForkSegment
    from app.services.infrastructure.rollout_context.storage.primitives import (
        RolloutReadSnapshot,
    )


_ACTIVITY_COORDINATES_SQL = load_sql(
    "app.services.infrastructure.rollout_context.storage", "migrations/history/turn_activity_coordinates.sql",
).format(
    activity_clock=load_sql(
        "app.services.infrastructure.rollout_context.storage", "migrations/history/activity_clock.sql",
    ),
    group_stats=load_sql(
        "app.services.infrastructure.rollout_context.storage", "migrations/history/activity_group_stats.sql",
    ),
    page_check=page_in_set_sql("refs", "(SELECT block_set_sequence FROM context_views WHERE view_id=:view_id)"),
    replacements=load_sql(
        "app.services.infrastructure.rollout_context.storage", "migrations/history/content_carrier_replacements.sql",
    ),
    survivor=load_sql(
        "app.services.infrastructure.rollout_context.storage", "migrations/history/survivor.sql",
    ),
)
_TOOL_COORDINATES_SQL = load_sql(
    "app.services.infrastructure.rollout_context.storage", "migrations/history/tool_call_coordinates.sql",
)
_TURN_EXECUTIONS_SQL = load_sql(
    "app.services.infrastructure.rollout_context.storage", "migrations/history/turn_executions.sql",
)


_V2_TO_HISTORY_STATUS = {
    "open": "accepted",
    "active": "running",
    "completed": "completed",
    "completed_empty": "completed",
    "interrupted": "timed_out",
    "cancelled": "cancelled",
    "failed": "failed",
    "unknown": "failed",
    "execution_lost": "failed",
}


class TurnProjectionReadMixin:
    def read_existing_turn_ids(
        self, snapshot: RolloutReadSnapshot, turn_ids: Iterable[str]
    ) -> set[str]:
        """只查 canonical Turn 存在性，供已离开当前 view 的引用分类。"""
        ids = tuple(dict.fromkeys(strict_text(value, field="turn_ids.turn_id") for value in turn_ids))
        if not ids:
            return set()
        connection = snapshot.connection
        placeholders = ",".join("?" for _ in ids)
        return {
            strict_text(row[0], field="turn_records.turn_id")
            for row in connection.execute(
                f"SELECT turn_id FROM turn_records WHERE turn_id IN ({placeholders})",
                ids,
            )
        }

    def read_turn_projections(
        self, snapshot: RolloutReadSnapshot, view_id: str, turn_ids: Iterable[str], *,
        activity_before: int | None = None,
        activity_after: int | None = None,
        activity_around: int | None = None,
        activity_limit: int | None = None, item_ids: tuple[str, ...] | None = None,
        tool_call_ids: frozenset[str] | None = None,
        outline: bool = False, include: frozenset[str] | None = None,
        queued_turn_ids: frozenset[str] = frozenset(),
        frozen_segment: SharedForkSegment | None = None,
    ) -> dict[str, dict[str, object]]:
        view_id = strict_text(view_id, field="context_views.view_id")
        ids = tuple(
            dict.fromkeys(
                strict_text(turn_id, field="turn_ids.turn_id") for turn_id in turn_ids
            )
        )
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        connection = snapshot.connection
        context_cutoff = frozen_segment.context_cutoff if frozen_segment else None
        commit_cutoff = frozen_segment.commit_cutoff if frozen_segment else None
        if connection.execute("SELECT 1 FROM context_views WHERE view_id = ?", (view_id,)).fetchone() is None:
            raise KeyError(f"context view 不存在: {view_id}")
        turns = connection.execute(
            "SELECT t.turn_id, t.first_message_sequence, t.last_message_sequence, "
            "t.final_message_sequence, t.final_message_id, t.status, t.created_at, t.updated_at, "
            "root.created_at, root.message_id FROM turns t LEFT JOIN messages root "
            "ON root.message_sequence=t.user_message_sequence AND root.turn_id=t.turn_id "
            f"AND root.role='user' WHERE t.turn_id IN ({placeholders})",
            ids,
        ).fetchall()
        input_preview = include == {"input_preview"}
        v2_turns = connection.execute(
            _TURN_EXECUTIONS_SQL, {
                "input_preview": input_preview,
                "session_id": snapshot.session_id, "thread_id": snapshot.thread_id,
                "view_id": view_id, "turn_ids": json.dumps(ids), "context_cutoff": context_cutoff,
                "checkpoint_id": frozen_segment.checkpoint_id if frozen_segment else None, "commit_cutoff": commit_cutoff,
            },
        ).fetchall()
        final_rows = connection.execute(
            # 先按本页 final 定位成员，再做 LEFT JOIN；直接连接多表 view
            # 会物化整个父 view，连没有 final 的进行中 Turn 也会扫描旧历史。
            "WITH final_membership AS MATERIALIZED ("
            "SELECT member.item_id,member.logical_item_ordinal,member.visible,member.source_kind,"
            "member.context_selected,member.context_ordinal "
            "FROM turns t JOIN turn_records record ON record.turn_id=t.turn_id "
            "CROSS JOIN item_catalog item ON item.item_id=record.final_item_id "
            "CROSS JOIN context_view_items member ON member.item_id=item.item_id "
            f"WHERE t.turn_id IN ({placeholders}) AND member.view_id=?) "
            "SELECT t.turn_id, t.final_message_sequence, m.message_id, m.turn_id, "
            "item.item_id, item.turn_id, item.semantic_kind, item.status, "
            "membership.visible, membership.source_kind, "
            "CASE WHEN selected_turn.turn_ordinal IS NOT NULL THEN t.turn_id END, selected_turn.final_message_sequence, "
            "m.jsonl_offset=carrier.jsonl_offset AND m.jsonl_length=carrier.jsonl_length, "
            "EXISTS(SELECT 1 FROM message_projections canonical_projection "
            "WHERE canonical_projection.message_sequence = t.final_message_sequence), "
            "(? IS NULL OR membership.context_selected=1 AND membership.context_ordinal<=? AND item.commit_id<=?) "
            "FROM turns t "
            "LEFT JOIN turn_records record ON record.turn_id=t.turn_id "
            "LEFT JOIN messages m ON m.message_sequence = t.final_message_sequence "
            "LEFT JOIN item_catalog item ON item.item_id=record.final_item_id "
            "LEFT JOIN item_catalog carrier ON carrier.item_id=CASE WHEN "
            "json_type(item.projection_manifest_json,'$.projection_group')='object' "
            "THEN (SELECT tail.item_id FROM item_catalog tail "
            "WHERE tail.message_group_id=item.message_group_id "
            "AND json_extract(tail.projection_manifest_json,'$.projection_group.ordinal')="
            "json_extract(tail.projection_manifest_json,'$.projection_group.size')-1) ELSE item.item_id END "
            "LEFT JOIN context_turn_page_coordinates selected_turn "
            "ON (selected_turn.page_id,selected_turn.turn_ordinal)="
            + TURN_COORDINATE_LOCATION_SQL.format(
                view_set="(SELECT turn_set_sequence FROM context_views WHERE view_id=?)", turn_ordinal="t.turn_ordinal",
            ) + " "
            "LEFT JOIN final_membership AS membership ON membership.item_id = item.item_id "
            f"WHERE t.turn_id IN ({placeholders})",
            (*ids, view_id, context_cutoff, context_cutoff, commit_cutoff, view_id, *ids),
        ).fetchall()
        # 相同轻索引一次产生整轮统计与本页坐标；分页及正文 include 不重算标题计数。
        activity_stats: dict[str, dict[str, object]] = {}
        activity_bounds: dict[str, tuple[int | None, int | None]] = {}
        page_limit = min(activity_limit if activity_limit is not None else 256, 256)
        activity_params = {
            # 复用同一快照已定位的本页 final。冻结段仍要求可见且在成员和提交切点内。
            "final_items": json.dumps({
                turn_id: item_id
                for turn_id, _, _, _, item_id, _, _, _, visible, *_, within_cutoff in final_rows
                if item_id is not None and (context_cutoff is None or (visible and within_cutoff))
            }),
            "missing_item_ids": "[]",
            "view_id": view_id, "turn_ids": json.dumps(ids),
            "item_ids": json.dumps(item_ids) if item_ids is not None else None,
            "before_item": activity_before,
            "after_item": activity_after,
            "around_item": activity_around,
            "item_limit": page_limit + 1,
            "context_cutoff": context_cutoff,
            "commit_cutoff": commit_cutoff,
            "include_final": include is None or bool(include & {"final_response", "assistant", "activity_outline"}),
        }
        # 控制事件到达后常只读本轮根输入。尚无其它 Item 时，活动坐标和统计必为空，
        # 无需构建载体去重、工具分组和分页窗口。执行、用量与可见性仍按同一快照读取。
        has_activity = not input_preview and (len(ids) != 1 or connection.execute(
            "SELECT 1 FROM item_catalog WHERE turn_id=? AND semantic_kind NOT IN ('user_input','task_input') LIMIT 1",
            ids,
        ).fetchone() is not None)
        rows = connection.execute(_ACTIVITY_COORDINATES_SQL, activity_params).fetchall() if has_activity else ()
        coordinates = [row for row in rows if row[0] is not None]
        has_more = len(coordinates) > page_limit
        coordinates = coordinates[:page_limit]
        # 页边界沿原坐标前进，包括整页都不可读的情况。只有已授权的本页成员才参与正文核对。
        # 工具摘要和活动轮廓只取轻索引。仅校验实际请求的正文，不为折叠的工具打开参数或结果。
        read_reasoning = not outline and (include is None or bool(include & {"thinking", "reasoning_detail"}))
        read_summary = not outline and (include is None or read_reasoning or "reasoning_summary" in include)
        body_kinds = set()
        if include is None or include & {"assistant", "assistant_text", "text", "final_response", "activity_outline"}:
            body_kinds.add("text")
        if read_summary:
            body_kinds.update(("reasoning", "reasoning_summary", "reasoning_encrypted"))
        # 摘要预览已按响应单项上限裁剪；翻页和定点加载均不展开底层派生输出。
        read_compaction = False
        if include is not None and "encrypted_reasoning_meta" in include:
            body_kinds.add("reasoning_encrypted")
        if not outline:
            body_kinds.update(kind for kind in ("tool_call", "tool_result") if include is None or kind in include)
        body_ids = []
        for key, kind, *_, call_id, model_id in (row[:14] for row in coordinates):
            if kind == "compaction_summary":
                read_compaction = read_summary or (not outline and include is not None and "text" in include)
                continue
            if kind not in body_kinds:
                continue
            if tool_call_ids and kind in {"tool_call", "tool_result"}:
                identity = ItemProjectionIdentity(model_call_id=model_id)
                if not any(matches_tool_call_id(identity, call_id, selected) for selected in tool_call_ids):
                    continue
            body_ids.append(key)
        available = self.read_available_items(
            snapshot.session_id, snapshot.thread_id, item_ids=body_ids,
            checkpoint_ns=snapshot.checkpoint_ns, snapshot=snapshot,
        ) if body_ids else None
        bodies = {item.item_id: item for item in available.items} if available else {}
        gaps = {gap.item_id: gap for gap in available.gaps} if available else {}
        if gaps:
            # 只在本页发现坏行时，沿同一选集重算统计，保留原分页坐标和未读取页的边界。
            activity_params["missing_item_ids"] = json.dumps(list(gaps))
            rows = connection.execute(_ACTIVITY_COORDINATES_SQL, activity_params).fetchall()
        group_counts: dict[str, dict[str, object]] = {}
        for index, row in enumerate(rows):
            if row[15] is None:
                continue
            groups = group_counts.setdefault(row[5], {})
            counts = {"tool_count": row[15], "reasoning_count": row[16], "subcall_count": row[17]}
            if row[0] is not None:
                if index < page_limit and row[1] in ("tool_call", "tool_result", "reasoning", "reasoning_summary"):
                    groups[row[4]] = counts
            else:
                activity_bounds[row[5]] = (row[10], row[11])
                activity_stats[row[5]] = {
                    "counts": counts, "groups": groups,
                    "duration_ms": None,
                    "item_count": strict_non_negative_int(row[6], field="activity_stats.item_count"),
                    "first_item_sequence": strict_optional_non_negative_int(row[7], field="activity_stats.first_item_sequence"),
                    "last_item_sequence": strict_optional_non_negative_int(row[8], field="activity_stats.last_item_sequence"),
                }
        item_positions = {row[0]: row[2] for row in coordinates if row[0] not in gaps}
        tool_item_ids = tuple(dict.fromkeys(
            row[0] for row in coordinates if row[1] in {"tool_call", "tool_result"} and row[0] not in gaps
        ))
        # 从本页真实调用身份定点关联，组尾是否在页内不影响其它成员；
        # 配对坐标不得携带当前view已排除的回执。
        tool_rows = connection.execute(_TOOL_COORDINATES_SQL, {
            "view_id": view_id, "item_ids": json.dumps(tool_item_ids),
            "context_cutoff": context_cutoff, "commit_cutoff": commit_cutoff,
        }).fetchall() if tool_item_ids else ()
        reasoning_content = "COALESCE(rb.reasoning_text,rb.summary_text,'')" if read_reasoning else (
            "COALESCE(rb.summary_text,'')" if read_summary else "''"
        )
        reasoning_truncated = "CASE WHEN rb.reasoning_text IS NOT NULL THEN rb.reasoning_truncated ELSE rb.summary_truncated END" if read_reasoning else (
            "rb.summary_truncated" if read_summary else "0"
        )
        activity_rows = connection.execute(
            "SELECT ic.turn_id, ic.item_sequence, ic.item_id, ic.semantic_kind, "
            "ic.payload_kind, ic.status, ic.created_at, ic.producer_ref_json, "
            f"ic.projection_manifest_json, CASE WHEN ic.semantic_kind='reasoning' THEN {reasoning_content} "
            "WHEN ? AND ic.semantic_kind='compaction_summary' THEN ip.content "
            "WHEN ic.semantic_kind='tool_call' OR ic.semantic_kind='tool_result' AND ic.status='completed' THEN ip.content "
            f"ELSE '' END, CASE WHEN ic.semantic_kind='reasoning' THEN {reasoning_truncated} ELSE ip.content_truncated END, "
            "ic.tool_call_id, position.value, ic.message_group_id, item_message.message_sequence, rb.kind, ip.phase "
            # 同一快照中的有界坐标已选定可见成员；正文只按 Item 身份补读。
            "FROM json_each(?) position CROSS JOIN item_catalog AS ic ON ic.item_id=position.key "
            "LEFT JOIN item_projections ip ON ip.item_sequence=ic.item_sequence "
            "LEFT JOIN messages item_message ON item_message.jsonl_offset=ic.jsonl_offset "
            "AND item_message.jsonl_length=ic.jsonl_length "
            "LEFT JOIN reasoning_blocks rb ON rb.item_id=ic.item_id "
            "ORDER BY ic.turn_id,position.value",
            (read_compaction, json.dumps(item_positions)),
        ).fetchall() if item_positions else []
        result: dict[str, dict[str, object]] = {}
        for row in turns:
            if len(row) != 10:
                raise RuntimeError("Turn projection source row 字段数量不一致")
            turn_id = strict_text(row[0], field="turns.turn_id")
            first_sequence = strict_non_negative_int(
                row[1], field=f"turns.first_message_sequence:{turn_id}"
            )
            last_sequence = strict_non_negative_int(
                row[2], field=f"turns.last_message_sequence:{turn_id}"
            )
            final_sequence = strict_optional_non_negative_int(
                row[3], field=f"turns.final_message_sequence:{turn_id}"
            )
            if (
                first_sequence == 0
                or last_sequence == 0
                or last_sequence < first_sequence
            ):
                raise RuntimeError(f"Turn projection message range 非法: {turn_id}")
            final_message_id = strict_optional_text(
                row[4], field=f"turns.final_message_id:{turn_id}"
            )
            status = strict_text(row[5], field=f"turns.status:{turn_id}")
            created_at = strict_text(row[6], field=f"turns.created_at:{turn_id}")
            updated_at = strict_text(row[7], field=f"turns.updated_at:{turn_id}")
            # root 即便退出当前 visible 集合，消息时间仍来自同一冻结索引。
            user_created_at = strict_text(row[8], field=f"messages.user_created_at:{turn_id}")
            result[turn_id] = {
                "first_sequence": first_sequence,
                "last_sequence": last_sequence,
                "final_message_sequence": final_sequence,
                "final_message_id": final_message_id,
                "status": status,
                "final_source": "turn_finalize" if final_sequence is not None else None,
                "final_response_text": "",
                "final_response_text_truncated": False,
                "final_items": [],
                "thinking_blocks": [],
                "assistant_text_sequences": [],
                "has_encrypted_reasoning": False,
                "tool_items": [],
                "activity_items": [],
                "created_at": created_at,
                "user_created_at": user_created_at,
                "root_message_id": strict_text(row[9], field=f"messages.root_message_id:{turn_id}"),
                "user_supplements": {},
                "updated_at": updated_at,
                "activity_stats": activity_stats.get(turn_id, {
                    "counts": None if input_preview else {"tool_count": 0, "reasoning_count": 0, "subcall_count": 0},
                    "duration_ms": None,
                    "item_count": 0,
                    "first_item_sequence": None,
                    "last_item_sequence": None,
                }),
            }
        # TurnRecord 是 v2 的生命周期事实源；旧 turns 行仅保留 message
        # sequence projection，不能覆盖失败、取消或执行丢失等 v2 状态。
        projected_turn_ids: set[str] = set()
        validated_historical_owners: set[tuple[str, str]] = set()
        visible_finals = {
            turn_id for turn_id, *_, selected_final, _, _, within_cutoff in final_rows
            if selected_final is not None and within_cutoff
        }
        truncated_turns = set()
        # turn_records 保存记录自身的执行归属，可能等于当前归属，也可能是由本地冻结 binding 保留的来源归属；只在当前库校验，不重定向源路径。
        current_storage_owner = (snapshot.session_id, snapshot.thread_id)
        for (
            turn_id, status, final_item_id, historical_session_id, historical_thread_id,
            last_execution_id, execution_id, execution_session_id,
            execution_thread_id, execution_turn_id, job_id, created_at, changed_at, root_item_id, started_at, task_trigger,
            accepted_turn_id, model_requests, composer_operation_id, frozen_updated_at,
        ) in v2_turns:
            turn_id = strict_text(turn_id, field="turn_records.turn_id")
            historical_owner = (
                strict_text(
                    historical_session_id,
                    field=f"turn_records.session_id:{turn_id}",
                ),
                strict_text(
                    historical_thread_id,
                    field=f"turn_records.thread_id:{turn_id}",
                ),
            )
            last_execution_id = strict_text(
                last_execution_id, field=f"turn_records.last_execution_id:{turn_id}"
            )
            if (
                execution_id != last_execution_id
                or (execution_session_id, execution_thread_id) != historical_owner
                or execution_turn_id != turn_id
            ):
                raise RuntimeError(
                    "Turn 与 last execution owner/identity 不一致: "
                    f"turn_id={turn_id}, last_execution_id={last_execution_id}, "
                    f"turn_owner={historical_owner}, execution="
                    f"{(execution_id, execution_session_id, execution_thread_id, execution_turn_id)}"
                )
            if accepted_turn_id is None:
                raise RuntimeError(f"TurnRecord 缺少同归属的 acceptance: {turn_id}")
            if historical_owner not in validated_historical_owners:
                require_historical_scope(
                    connection, *historical_owner,
                    current_owner=current_storage_owner,
                )
                validated_historical_owners.add(historical_owner)
            job_id = strict_text(job_id, field=f"executions.job_id:{last_execution_id}")
            if job_id == turn_id:
                raise RuntimeError(f"Turn 与 last execution Job 身份不得别名: {turn_id}")
            status = strict_text(status, field=f"turn_records.status:{turn_id}")
            if status not in _V2_TO_HISTORY_STATUS:
                raise RuntimeError(f"未知 v2 Turn status: {status}")
            final_item_id = strict_optional_text(
                final_item_id, field=f"turn_records.final_item_id:{turn_id}"
            )
            projection = result.get(turn_id)
            if projection is None:
                raise RuntimeError(f"TurnRecord 缺少 turns projection: {turn_id}")
            # 历史制品可为审计保留来源终态。普通成功还须有本 view 的最终回复；
            # completed_empty 的根已由同一冻结 view 证明，其余终态需要原提交。
            imported = frozen_segment is not None or historical_owner != current_storage_owner
            truncated = imported and (
                status in {"open", "active"}
                or (status == "completed" and turn_id not in visible_finals)
            )
            terminal = None if truncated else read_terminal_result(
                connection, execution_id=last_execution_id, turn_id=turn_id, through_commit=commit_cutoff,
            )
            if terminal is None and imported and (frozen_segment is not None or status not in {"completed", "completed_empty"}):
                truncated = True
            if not truncated and terminal is not None and terminal.failure is not None:
                projection["failure"] = terminal.failure
            if truncated:
                truncated_turns.add(turn_id)
            projection["job_id"] = job_id
            projection["status"] = _V2_TO_HISTORY_STATUS[status]
            projection["execution_id"] = last_execution_id
            projection["root_input_item_id"] = root_item_id
            projection["composer_operation_id"] = composer_operation_id
            # 历史 Turn 以旧应用类型名持久化；对外统一为持久任务语义。
            projection["task_trigger"] = normalize_task_trigger(task_trigger)
            if not input_preview and model_requests and (status != "completed_empty" or not truncated):
                projection.update(json.loads(model_requests))
            started = _required_datetime(started_at, field="executions.started_at") if started_at is not None else None
            created = _required_datetime(created_at, field="turn_records.created_at")
            changed = _required_datetime(changed_at, field="turn_records.updated_at")
            if changed < created or started is not None and changed < started:
                raise RuntimeError(f"Turn 生命周期时间倒退: {turn_id}")
            if frozen_segment is not None and truncated:
                # 用户输入的原时刻可早于 Turn 接受。只继承已选成员和接受时刻。
                accepted_at = _required_datetime(projection["created_at"], field="turns.created_at")
                selected_at = _required_datetime(frozen_updated_at, field="frozen_updated_at") if frozen_updated_at else created
                last_seen_at = max(created, accepted_at, selected_at)
                projection["updated_at"] = last_seen_at.isoformat()
                if started is not None and started > last_seen_at:
                    started = None
            projection["started_at"] = started
            projection["activity_stats"]["duration_ms"] = (
                None if truncated or status in {"open", "active"} or started is None else (changed - started) // timedelta(milliseconds=1)
            )
            projected_turn_ids.add(turn_id)
            if final_item_id is not None:
                projection["final_item_id"] = final_item_id
        if projected_turn_ids != set(result):
            raise RuntimeError(
                f"turns projection 缺少 canonical TurnRecord: {set(result) - projected_turn_ids}"
            )
        for (
            turn_id, final_sequence, message_id, message_turn_id,
            item_id, item_turn_id, semantic_kind, item_status,
            final_visible, final_source_kind,
            selected_turn_id, selected_final_sequence, matches_final_carrier, has_canonical_projection, within_cutoff,
        ) in final_rows:
            turn_id = strict_text(turn_id, field="turns.turn_id")
            final_sequence = strict_optional_non_negative_int(
                final_sequence, field=f"turns.final_message_sequence:{turn_id}"
            )
            selected_final_sequence = strict_optional_non_negative_int(
                selected_final_sequence,
                field=f"context_view_turns.final_message_sequence:{view_id}/{turn_id}",
            )
            if selected_turn_id != turn_id and (turn_id not in queued_turn_ids or final_sequence is not None):
                raise RuntimeError(f"Turn 缺少所选 view projection: {view_id}/{turn_id}")
            if final_sequence is None:
                if result[turn_id].get("final_item_id") is not None or selected_final_sequence is not None:
                    raise RuntimeError(f"canonical final item 缺少 message projection: {turn_id}")
                continue
            projection = result[turn_id]
            if (
                item_id is None
                or item_id != projection.get("final_item_id")
                or matches_final_carrier != 1
                or message_id != projection["final_message_id"]
                or item_turn_id != turn_id
                or message_turn_id != turn_id
                or semantic_kind != "assistant_output"
                or item_status != "completed"
                or projection["status"] != "completed"
            ):
                raise RuntimeError(f"final projection 与 canonical Turn/item 指针不一致: {turn_id}")
            if has_canonical_projection != 1:
                raise RuntimeError(f"canonical final item 缺少 message projection: {turn_id}")
            if selected_final_sequence is None:
                if final_visible == 1:
                    raise RuntimeError(f"所选 view final 指针与可见 membership 不一致: {view_id}/{item_id}")
                # 历史 final 身份留在审计记录，公开投影只指向所选 view。
                projection.pop("final_item_id")
                projection["final_message_sequence"] = None
                projection["final_message_id"] = None
                projection["final_source"] = None
                continue
            if selected_final_sequence != final_sequence:
                raise RuntimeError(f"所选 view final 指针与 canonical Turn 不一致: {view_id}/{turn_id}")
            if final_visible != 1 or final_source_kind != "canonical":
                raise RuntimeError(f"canonical final item 缺少可见 view membership: {view_id}/{item_id}")
            if not within_cutoff:
                projection.pop("final_item_id")
                projection["final_message_sequence"] = None
                projection["final_message_id"] = None
                projection["final_source"] = None
        for turn_id in truncated_turns:
            result[turn_id]["status"] = "truncated"
        if input_preview:
            # 轮次仍可见不代表其根输入可见。只允许定点读取当前页、当前冻结范围内的根。
            visible_roots = dict(connection.execute(
                "SELECT tr.turn_id,root.item_id FROM turn_records tr "
                "CROSS JOIN item_catalog root ON root.item_id=tr.root_input_item_id "
                "CROSS JOIN context_view_items member ON member.item_id=root.item_id "
                f"WHERE tr.turn_id IN ({placeholders}) AND member.view_id=? AND member.visible=1 "
                "AND member.source_kind='canonical' AND root.turn_id=tr.turn_id AND root.turn_scope='turn_root' "
                "AND (? IS NULL OR member.context_selected=1 AND member.context_ordinal<=? AND root.commit_id<=?)",
                (*ids, view_id, context_cutoff, context_cutoff, commit_cutoff),
            ))
            for turn_id, projection in result.items():
                projection["root_input_item_id"] = visible_roots.get(turn_id)
            return result
        # 历史沿同一可见 Item 坐标；live 另使用原结算的首次封存调用。
        # Composer 已应用输入只消费队列原回执，不从创建时间推断其所在批次。
        for row in connection.execute(
            "SELECT item.turn_id,item.item_id,member.logical_item_ordinal,"
            "json_extract(item.projection_manifest_json,'$.projection_identity.projection_message_id'),"
            "s.operation_id,e.session_id,e.thread_id,s.execution_id,e.job_id,e.turn_id,"
            "s.message_id,s.item_id,s.submission_hash,s.status,s.revision,s.created_at,"
            "s.reason,s.assembly_id,s.model_call_id,json_extract(accepted.metadata_json,'$.after_model_call_id'),"
            "COALESCE(s.model_call_id, assembly.model_call_id) "
            "FROM item_catalog item CROSS JOIN context_view_items member "
            "ON member.item_id=item.item_id AND member.view_id=? AND member.visible=1 "
            "LEFT JOIN execution_steers s ON s.item_id=item.item_id "
            "LEFT JOIN executions e ON e.execution_id=s.execution_id "
            "LEFT JOIN storage_commits accepted ON accepted.commit_id=s.accepted_commit_id "
            "LEFT JOIN execution_queue application ON application.checkpoint_ns='' "
            "AND application.composer_message_id="
            "json_extract(item.projection_manifest_json,'$.projection_identity.projection_message_id') "
            "AND application.composer_result='applied' "
            "AND application.composer_target_execution_id=item.execution_id "
            "LEFT JOIN context_assemblies assembly ON assembly.assembly_id=application.composer_assembly_id "
            "AND assembly.execution_id=item.execution_id AND assembly.turn_id=item.turn_id "
            f"WHERE item.turn_id IN ({placeholders}) AND item.turn_scope='turn_member' "
            "AND item.semantic_kind='user_input' "
            "AND (? IS NULL OR member.context_selected=1 AND member.context_ordinal<=? AND item.commit_id<=?)",
            (view_id, *ids, context_cutoff, context_cutoff, commit_cutoff),
        ):
            turn_id, item_id, ordinal, message_id = row[:4]
            receipt = None
            if row[4] is not None:
                require_historical_scope(connection, row[5], row[6],
                                         current_owner=(snapshot.session_id, snapshot.thread_id))
                receipt = ExecutionSteerReceipt(*row[4:-1])
            result[turn_id]["user_supplements"][message_id] = (item_id, ordinal, receipt, row[-1])

        summary_previews = self.read_projection_texts(
            snapshot.session_id, snapshot.thread_id,
            ((row[2], row[9]) for row in activity_rows if row[3] == "compaction_summary"),
            checkpoint_ns=snapshot.checkpoint_ns, snapshot=snapshot,
        ) if read_compaction else {}

        def verified_rows():
            for row in activity_rows:
                if row[2] in summary_previews:
                    yield (*row[:9], summary_previews[row[2]], *row[10:])
                    continue
                item = bodies.get(row[2])
                if item is None or item.semantic_kind == "reasoning":
                    yield row
                    continue
                # 当前快照可能仍指向修复前的投影，已核验成员直接从原件取得安全预览。
                text, _, truncated, _, phase = item_preview_text(item)
                yield (*row[:9], text, truncated, *row[11:-1], phase)

        _merge_activity_items(result, (row for row in tool_rows if row[1] not in gaps), verified_rows())
        tool_results = read_tool_result_summaries(
            connection, view_id, tool_item_ids, context_cutoff=context_cutoff, commit_cutoff=commit_cutoff,
        )
        # 坐标来自相同轻索引，正文补读和任意分页均不重新猜组首或从页首计时。
        for turn_id, projection in result.items():
            selected = {row[0]: row for row in coordinates if row[5] == turn_id}
            projection["history_gaps"] = {
                key: (row[2], gaps[key]) for key, row in selected.items() if key in gaps
            }
            if item_ids is not None:
                projection["selected_items"] = bodies
            members = []
            for member in projection["activity_items"]:
                coordinate = selected[member["item_id"]]
                if coordinate[9]:
                    if member["status"] != "completed":
                        raise RuntimeError(f"final输出成员不是completed: {member['item_id']}")
                    # final 与过程共用同一选集和续点；只保留本页有界派生文本。
                    remaining = max(0, 65536 - len(projection["final_response_text"]))
                    clipped = len(member["text"]) > remaining
                    member["text"] = member["text"][:remaining]
                    member["truncated"] |= clipped
                    member["elapsed_ms"] = 0
                    projection["final_items"].append(member)
                    projection["final_response_text"] += member["text"]
                    projection["final_response_text_truncated"] |= member["truncated"]
                    continue
                member["previous_created_at"] = coordinate[3] or projection["created_at"]
                member["covered_at"] = coordinate[14]
                if member["kind"] in {"reasoning", "reasoning_summary", "reasoning_encrypted", "tool_call", "tool_result"}:
                    member["activity_group_item_id"] = coordinate[4]
                # 摘要与正文是同一 Item 的两种安全视图，不再生成第二个内容身份。
                if read_summary and not read_reasoning and member["kind"] == "reasoning" and member["text"]:
                    member["kind"] = "reasoning_summary"
                tool_result = tool_results.get(member["item_id"])
                if tool_result is not None:
                    member["tool_outcome"] = tool_result.tool_outcome
                    member["ui"] = tool_result.tool_ui
                    if tool_result.tool_execution is not None:
                        member["tool_execution"] = tool_result.tool_execution.to_dict()
                members.append(member)
            projection["activity_items"] = members
            projection["activity_has_more"] = has_more
            if outline and selected:
                lower, upper = activity_bounds[turn_id]
                first = min(row[2] for row in selected.values())
                last = max(row[2] for row in selected.values())
                projection["activity_page_bounds"] = (first, last, lower, upper)
        _finalize_projections(result)
        return result
