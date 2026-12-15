"""terminal convergence 使用的 canonical item 与 active view helper。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from app.domain.itemized.enums import ControlOutcome
from app.domain.itemized.execution_admission import (
    ExecutionAdmission,
    ExecutionTerminalResult,
)
from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.itemized.identity.tool_call_identity import (
    provider_tool_call_id,
    software_tool_operation_id,
)
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    load_committed_storage_commit,
    strict_non_negative_int,
    strict_optional_non_negative_int,
    strict_text,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )


def has_execution_preparation(connection: sqlite3.Connection, execution_id: str) -> bool:
    """首个上下文装配或 ModelCall 表明执行已越过可直接重启的边界。"""
    return connection.execute(
        "SELECT 1 FROM model_calls WHERE execution_id=? UNION ALL "
        "SELECT 1 FROM context_assemblies WHERE execution_id=? LIMIT 1",
        (execution_id, execution_id),
    ).fetchone() is not None


def execution_lost_tool_results(
    storage: RolloutStorage, admission: ExecutionAdmission, connection: sqlite3.Connection, *,
    turn_id: str | None, checkpoint_ns: str,
    items: Sequence[CanonicalItemRecord],
) -> tuple[CanonicalItemRecord, ...]:
    """闭合已提交但没有结果的声明；恢复通知不能冒充真实工具 attempt。"""
    session_id, thread_id, execution_id = admission.session_id, admission.thread_id, admission.execution_id
    if admission.turn_id != turn_id:
        raise ValueError("工具丢失通知与原 execution/Turn 不一致")
    rows = connection.execute(
        "SELECT item_id FROM item_catalog WHERE execution_id=? "
        "AND semantic_kind IN ('tool_call','tool_result') ORDER BY item_sequence",
        (execution_id,),
    ).fetchall()
    stored = storage.read_items(
        session_id, thread_id, checkpoint_ns=checkpoint_ns,
        item_ids=tuple(row[0] for row in rows), connection=connection,
    ) if rows else ()
    declarations: dict[tuple[str, str], str] = {}
    results: dict[tuple[str, str], CanonicalItemRecord] = {}
    for item in (*stored, *items):
        if item.status != "completed" or item.semantic_kind not in {"tool_call", "tool_result"}:
            continue
        identity = item.projection_identity
        if identity is None or identity.model_call_id is None:
            raise RuntimeError("已提交工具声明/结果缺少原 ModelCall 归属")
        model_call = identity.model_call_id
        payload = item.payload
        if not isinstance(payload, Mapping):
            raise TypeError("工具丢失恢复需要完整 canonical 声明/结果")
        if item.semantic_kind == "tool_result":
            call_id = strict_text(item.tool_call_id, field="tool_result.tool_call_id")
            results[(model_call, provider_tool_call_id(identity, call_id))] = item
            continue
        calls = payload.get("tool_calls", [payload])
        if not isinstance(calls, list):
            raise TypeError("工具丢失恢复的 tool_calls 必须是数组")
        for call in calls:
            if not isinstance(call, Mapping):
                raise TypeError("工具丢失恢复的声明必须是对象")
            call_id = strict_text(call.get("id", call.get("tool_call_id")), field="tool_call.id")
            name = strict_text(call.get("name"), field="tool_call.name")
            key = (model_call, provider_tool_call_id(identity, call_id))
            previous = declarations.setdefault(key, name)
            if previous != name:
                raise RuntimeError("工具丢失恢复的原调用声明冲突")
    recovered: list[CanonicalItemRecord] = []
    incoming = {item.item_id for item in items}
    for (model_call, call_id), name in declarations.items():
        recovery_id = software_tool_operation_id(
            "execution_lost_tool_result", session_id, thread_id, model_call, call_id,
        )
        item_id = f"item-{recovery_id}"
        previous = results.get((model_call, call_id))
        if previous is not None:
            # 重复终态提交必须使用原通知正文与时间，不重新生成或改写真实结果。
            if previous.item_id == item_id and item_id not in incoming:
                recovered.append(previous)
            continue
        recovered.append(CanonicalItemRecord.create(
            item_sequence=1, item_id=item_id,
            semantic_kind="tool_result", payload_kind="tool_result", status="completed",
            producer_ref={"producer_kind": "runtime", "producer_id": execution_id, "invocation_id": model_call},
            payload={
                "tool_call_id": call_id, "result_id": recovery_id, "name": name,
                "content": "工作区后端重启，原工具调用没有已确认结果；执行是否发生未知，禁止自动重试。",
                "tool_outcome": "unknown", "execution_confirmed": False,
            },
            projection_identity=ItemProjectionIdentity(model_call_id=model_call),
            turn_id=turn_id, turn_scope="turn_member" if turn_id is not None else None,
            message_group_id=f"message-{recovery_id}", wire_role="tool",
        ))
    return (*items, *recovered)


def read_terminal_result(
    connection: sqlite3.Connection, *, execution_id: str, turn_id: str | None,
) -> ExecutionTerminalResult | None:
    """由已校验 owner 的同一快照，按原稳定提交键定位执行结果。"""
    subject = turn_id or execution_id
    prefix = (
        f"terminal:{turn_id}:{execution_id}:"
        if turn_id is not None else f"internal-terminal:{execution_id}:"
    )
    loss_key = f"execution-lost:{turn_id}:{execution_id}" if turn_id is not None else None
    row = connection.execute(
        "SELECT commit_id FROM storage_commits WHERE subject_id=? "
        "AND commit_kind='terminal_convergence' AND status='committed' "
        "AND (idempotency_key=?||outcome OR idempotency_key=?) "
        "ORDER BY commit_id DESC LIMIT 1",
        (subject, prefix, loss_key),
    ).fetchone()
    if row is None:
        return None
    commit = load_committed_storage_commit(connection, commit_id=row[0])
    metadata = json.loads(commit.metadata_json)
    failure = metadata.get("failure")
    if failure is None and commit.outcome == ControlOutcome.INTERRUPTED:
        # 早期超时收尾只保存 interrupted 状态，失败原因仍在同次执行的失联提交。
        previous = connection.execute(
            "SELECT commit_id FROM storage_commits WHERE subject_id=? AND idempotency_key IN (?,?) "
            "AND commit_kind='terminal_convergence' AND status='committed' "
            "AND outcome='execution_lost' AND commit_id<? ORDER BY commit_id DESC LIMIT 1",
            (subject, f"{prefix}execution_lost", loss_key, commit.commit_id),
        ).fetchone()
        if previous is not None:
            loss = load_committed_storage_commit(connection, commit_id=previous[0])
            failure = json.loads(loss.metadata_json).get("failure")
    if failure is not None and (
        not isinstance(failure, dict)
        or not isinstance(failure.get("code"), str)
        or not isinstance(failure.get("message"), str)
    ):
        raise RuntimeError("terminal convergence failure 合同损坏")
    if commit.outcome in {"completed", "completed_empty"} and failure is not None:
        raise RuntimeError("成功 terminal convergence 不得携带 failure")
    return ExecutionTerminalResult(commit.commit_id, strict_text(commit.outcome, field="terminal outcome"), failure, bool(metadata.get("after_interrupt_requested", False)), metadata.get("interrupt_request_id"))


def require_failed_turn_execution(
    connection: sqlite3.Connection, *, session_id: str, thread_id: str, turn_id: str,
) -> None:
    """在已定位该 Turn 的历史快照内核对最近一次执行的原提交。"""
    row = connection.execute(
        "SELECT turn.session_id,turn.thread_id,execution.execution_id "
        "FROM turn_records turn LEFT JOIN executions execution "
        "ON execution.execution_id=turn.last_execution_id AND execution.turn_id=turn.turn_id "
        "AND execution.session_id=turn.session_id AND execution.thread_id=turn.thread_id "
        "AND execution.execution_origin='turn' WHERE turn.turn_id=?",
        (turn_id,),
    ).fetchone()
    if row is None or row[2] is None:
        raise ValueError(f"目标轮次缺少可确认归属的最近执行: turn_id={turn_id}")
    turn_session_id, turn_thread_id, execution_id = row
    require_historical_scope(
        connection, turn_session_id, turn_thread_id, current_owner=(session_id, thread_id),
    )
    terminal = read_terminal_result(connection, execution_id=execution_id, turn_id=turn_id)
    if terminal is None:
        raise ValueError(f"目标轮次的最近执行没有已提交终态: execution_id={execution_id}")
    if terminal.outcome not in {ControlOutcome.FAILED, ControlOutcome.INTERRUPTED, ControlOutcome.EXECUTION_LOST}:
        raise ValueError("目标轮次不是失败轮次")


class RolloutTerminalProjectionMixin:
    """只负责 terminal projection 所需的 durable item/view 辅助读取。"""

    def execution_terminal_result(
        self, admission: ExecutionAdmission, *, checkpoint_ns: str = "",
        connection: sqlite3.Connection | None = None,
    ) -> ExecutionTerminalResult | None:
        """按精确准入读取原终态提交；调用方可传入历史的同一只读快照。"""
        with self._storage.read_connection(
            admission.session_id, admission.thread_id, checkpoint_ns, connection=connection,
        ) as reader:
            stored = self.execution_admission(
                admission.session_id, thread_id=admission.thread_id,
                execution_id=admission.execution_id, checkpoint_ns=checkpoint_ns,
                writer_connection=reader,
            )
            if stored != admission:
                raise ValueError("terminal result 与 execution admission 归属冲突")
            return read_terminal_result(reader, execution_id=admission.execution_id, turn_id=admission.turn_id)

    def _ensure_active_view_turn(
        self,
        connection: sqlite3.Connection,
        *,
        checkpoint_ns: str,
        turn_id: str,
    ) -> None:
        """让没有先经过 checkpoint view 的 terminal Turn 也拥有 active 索引。"""
        branch = connection.execute(
            "SELECT active_branch_id FROM checkpoint_namespace_state "
            "WHERE checkpoint_ns = ?",
            (checkpoint_ns,),
        ).fetchone()
        if branch is None:
            raise RuntimeError(
                f"terminal convergence 缺少 active branch: {checkpoint_ns!r}"
            )
        branch_id = strict_text(
            branch[0], field="checkpoint_namespace_state.active_branch_id"
        )
        view = connection.execute(
            "SELECT head_view_id FROM branches "
            "WHERE branch_id = ? AND status = 'active'",
            (branch_id,),
        ).fetchone()
        turn = connection.execute(
            "SELECT user_message_sequence, final_message_sequence FROM turns "
            "WHERE turn_id = ?",
            (turn_id,),
        ).fetchone()
        root = connection.execute(
            "SELECT root_input_item_id FROM turn_records WHERE turn_id = ?",
            (turn_id,),
        ).fetchone()
        if view is None or turn is None or root is None:
            raise RuntimeError(f"terminal convergence 无法建立 active Turn view: {turn_id}")
        view_id = strict_text(view[0], field="branches.head_view_id")
        user_sequence = strict_optional_non_negative_int(
            turn[0], field="turns.user_message_sequence"
        )
        final_sequence = strict_optional_non_negative_int(
            turn[1], field="turns.final_message_sequence"
        )
        root_item_id = strict_text(
            root[0], field="turn_records.root_input_item_id"
        )
        existing = connection.execute(
            "SELECT user_message_sequence, final_message_sequence, root_input_item_id "
            "FROM context_view_turns WHERE view_id = ? AND turn_id = ?",
            (view_id, turn_id),
        ).fetchone()
        if existing == (user_sequence, final_sequence, root_item_id):
            return
        view_id = self._storage._writable_active_context_view_id(connection, checkpoint_ns, branch_id)
        if existing is not None:
            connection.execute(
                "UPDATE context_view_turns SET user_message_sequence = ?, "
                "final_message_sequence = ?, root_input_item_id = ? "
                "WHERE view_id = ? AND turn_id = ?",
                (user_sequence, final_sequence, root_item_id, view_id, turn_id),
            )
            return
        ordinal = strict_non_negative_int(
            connection.execute(
                "SELECT COALESCE(MAX(logical_turn_ordinal), 0) + 1 "
                "FROM context_view_turns WHERE view_id = ?",
                (view_id,),
            ).fetchone()[0],
            field="context_view_turns.logical_turn_ordinal",
        )
        connection.execute(
            "INSERT INTO context_view_turns(view_id, turn_id, logical_turn_ordinal, "
            "user_message_sequence, final_message_sequence, root_input_item_id, "
            "fork_lineage_json) VALUES (?, ?, ?, ?, ?, ?, '{}')",
            (
                view_id,
                turn_id,
                ordinal,
                user_sequence,
                final_sequence,
                root_item_id,
            ),
        )


__all__ = ["RolloutTerminalProjectionMixin"]
