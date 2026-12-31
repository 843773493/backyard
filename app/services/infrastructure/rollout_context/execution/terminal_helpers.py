"""terminal convergence 使用的 canonical item 与 active view helper。"""

from __future__ import annotations

import json
import sqlite3

from app.domain.itemized.enums import ControlOutcome
from app.domain.itemized.execution_admission import (
    ExecutionAdmission,
    ExecutionTerminalResult,
)
from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.itemized.identity.tool_call_identity import (
    provider_tool_call_id,
    scoped_tool_call_id,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.catalog.turn_coordinates import (
    add_turn_coordinate,
    update_turn_coordinate,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    load_committed_storage_commit,
    strict_non_negative_int,
    strict_optional_non_negative_int,
    strict_text,
)


def has_execution_preparation(connection: sqlite3.Connection, execution_id: str) -> bool:
    """首个上下文装配或 ModelCall 表明执行已越过可直接重启的边界。"""
    return connection.execute(
        "SELECT 1 FROM model_calls WHERE execution_id=? UNION ALL "
        "SELECT 1 FROM context_assemblies WHERE execution_id=? LIMIT 1",
        (execution_id, execution_id),
    ).fetchone() is not None


def interrupted_tool_receipt(
    connection: sqlite3.Connection, call_item_id: str, *, through_commit: int | None = None,
) -> dict[str, str] | None:
    """原声明属实且执行已中断才允许在请求中配对。旧封存只核对当时的提交范围。"""
    row = connection.execute(
        "SELECT item.turn_id,item.execution_id,item.commit_id,item.tool_call_id,model.model_call_id,execution.outcome "
        "FROM item_catalog item JOIN executions execution ON execution.execution_id=item.execution_id "
        "AND execution.turn_id IS item.turn_id JOIN model_calls model ON model.execution_id=execution.execution_id "
        "AND model.session_id=execution.session_id AND model.thread_id=execution.thread_id "
        "AND model.model_call_id=json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id') "
        "WHERE item.item_id=? AND item.semantic_kind='tool_call' AND item.status='completed'",
        (call_item_id,),
    ).fetchone()
    if row is None:
        return None
    turn_id, execution_id, declared, stored_id, model, outcome = row
    terminal = read_terminal_result(
        connection, execution_id=execution_id, turn_id=turn_id, through_commit=through_commit,
    )
    if (terminal is None or declared > terminal.commit_id
            or terminal.outcome not in {ControlOutcome.EXECUTION_LOST, ControlOutcome.INTERRUPTED, ControlOutcome.CANCELLED}
            or through_commit is None and terminal.outcome != outcome):
        return None
    # 过滤、未完成或错配的原结果不能被解释为调用中断；迟到的真实结果只影响后续请求。
    raw_id = provider_tool_call_id(ItemProjectionIdentity(model_call_id=model), stored_id)
    if connection.execute(
        "SELECT 1 FROM item_catalog WHERE semantic_kind='tool_result' "
        "AND json_extract(projection_manifest_json,'$.projection_identity.model_call_id')=? "
        "AND tool_call_id IN (?,?) AND (? IS NULL OR commit_id<=?) LIMIT 1",
        (model, raw_id, scoped_tool_call_id(model, raw_id), through_commit, through_commit),
    ).fetchone() is not None:
        return None
    # 同批其它调用可能已有副作用，不能把审批等待外推到整次模型请求。
    details = (terminal.failure or {}).get("details")
    approval = details.get("undispatched_approval") if isinstance(details, dict) else None
    undispatched = (
        terminal.outcome == ControlOutcome.EXECUTION_LOST and isinstance(approval, dict)
        and approval.get("checkpoint_id") and approval.get("model_call_id") == model
        and isinstance(approval.get("tool_call_ids"), list) and raw_id in approval["tool_call_ids"]
    )
    return {
        "call_item_id": call_item_id, "terminal_commit_id": str(terminal.commit_id),
        "outcome": "not_executed" if undispatched else (
            "not_started" if terminal.outcome == ControlOutcome.EXECUTION_LOST
            and isinstance(details, dict) and details.get("verified_tool_stream")
            and scoped_tool_call_id(model, raw_id) not in details.get("interrupted_observations", ()) else "interrupted"
        ),
    }


def read_terminal_result(
    connection: sqlite3.Connection, *, execution_id: str, turn_id: str | None,
    through_commit: int | None = None,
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
        "AND (? IS NULL OR commit_id<=?) "
        "ORDER BY commit_id DESC LIMIT 1",
        (subject, prefix, loss_key, through_commit, through_commit),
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

    def job_settlement(
        self, session_id: str, *, thread_id: str, job_id: str,
    ) -> tuple[ExecutionAdmission, ExecutionTerminalResult | None]:
        """恢复与回收按同一读事务核验 Job 准入和终态，避免两次快照间发生切换。"""
        with self._storage.read_connection(session_id, thread_id, stable_metadata=True) as reader:
            admission = self._read_execution_admission_for_job_connection(
                reader, session_id=session_id, thread_id=thread_id, job_id=job_id, checkpoint_ns="",
            )
            return admission, read_terminal_result(
                reader, execution_id=admission.execution_id, turn_id=admission.turn_id,
            )

    def execution_terminal_result(
        self, admission: ExecutionAdmission, *, checkpoint_ns: str = "",
        connection: sqlite3.Connection | None = None,
    ) -> ExecutionTerminalResult | None:
        """按精确准入读取原终态提交；调用方可传入历史的同一只读快照。"""
        with self._storage.read_connection(
            admission.session_id, admission.thread_id, checkpoint_ns, connection=connection, stable_metadata=True,
        ) as reader:
            stored = self._read_execution_admission_connection(
                reader, session_id=admission.session_id, thread_id=admission.thread_id,
                execution_id=admission.execution_id, checkpoint_ns=checkpoint_ns,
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
            update_turn_coordinate(connection, view_id, turn_id, user_sequence, final_sequence, root_item_id)
            return
        ordinal = strict_non_negative_int(
            connection.execute(
                "SELECT COALESCE(MAX(logical_turn_ordinal), 0) + 1 "
                "FROM context_view_turns WHERE view_id = ?",
                (view_id,),
            ).fetchone()[0],
            field="context_view_turns.logical_turn_ordinal",
        )
        add_turn_coordinate(connection, view_id, (turn_id, ordinal, user_sequence, final_sequence, root_item_id))


__all__ = ["RolloutTerminalProjectionMixin"]
