"""Rollout v2 execution resume/lost recovery owner。"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import replace

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import utc_now_text as _now
from app.domain.itemized.enums import (
    CommitKind,
    CommitMode,
    ControlOutcome,
    TurnStatus,
)
from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.execution_admission import (
    TurnExecutionIdentity,
    turn_admission_payload_hash,
)
from app.domain.itemized.execution_queue import QueueOrderConflictError
from app.domain.itemized.mutation_intents import ApplySourceLifecycleDecision
from app.domain.itemized.validation import validate_turn_transition
from app.services.business.runtime_reminder import execution_lost_reminder
from app.services.infrastructure.rollout_context.checkpoint.mutation.saver_mutation_intents import (
    source_lifecycle_item,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_resumable_turn,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_optional_text,
    strict_text,
)


class RolloutExecutionRecoveryMixin:
    """只拥有 execution resume 与 execution-lost 的恢复状态机。"""

    def _record_execution_loss(
        self, connection: sqlite3.Connection, session_id: str, thread_id: str, execution_id: str,
        failure: Mapping[str, object] | None,
    ) -> None:
        """与原终态同事务提交，失败时保留原未结义务，终态重入不重新生成正文。"""
        if failure and failure.get("code") in {
            "user_interrupt", "job_timeout", "job_startup_timeout", "scope_deadline_exceeded", "tool_dispatch_timeout",
        }:
            return
        decision = execution_lost_reminder(session_id, thread_id, execution_id)
        self._context.checkpoints._apply_source_lifecycle_decision_transaction(
            connection, decision, source_lifecycle_item(decision),
        )

    def resume_turn(
        self, session_id: str, *, thread_id: str, job_id: str, turn_id: str,
        checkpoint_ns: str = "", pause_id: str | None = None,
        expected_execution_id: str | None = None,
        resume_notice: ApplySourceLifecycleDecision | None = None,
    ) -> dict[str, object]:
        """复用任务根，通过新的准入提交绑定继续执行。"""
        owner_thread_id = self._storage.fork_paths.thread_identity(session_id, thread_id)
        with self._storage.write_connection(session_id, owner_thread_id, checkpoint_ns) as connection:
            connection.execute("BEGIN IMMEDIATE")
            require_resumable_turn(connection, session_id, owner_thread_id, turn_id)
            row = connection.execute(
                "SELECT turn.status,turn.last_execution_id,a.accepted_ingress_id,a.payload_hash "
                "FROM turn_records turn JOIN turn_acceptances a USING(session_id,thread_id,turn_id) "
                "WHERE turn.session_id=? AND turn.thread_id=? AND turn.turn_id=?",
                (session_id, owner_thread_id, turn_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"Turn 缺少准入: {turn_id}")
            status, previous_id, ingress_id, payload_hash = row
            if pause_id is not None:
                pause = self._read_queue_pause(connection, session_id, owner_thread_id, checkpoint_ns)
                if (pause is None or pause.pause_id != pause_id or pause.execution_id != expected_execution_id
                        or pause.outcome != "execution_lost"):
                    raise QueueOrderConflictError("Thread 暂停意图已变化")
                existing = connection.execute(
                    "SELECT execution_id,resumed_from_execution_id,admission_idempotency_key,attempt,turn_id "
                    "FROM executions WHERE job_id=?", (job_id,),
                ).fetchone()
                if existing is not None:
                    if existing[0] != previous_id or existing[1] != expected_execution_id or existing[4] != turn_id:
                        raise QueueOrderConflictError("Thread 继续绑定已变化")
                    return {"turn_id": turn_id, "execution_id": existing[0], "job_id": job_id,
                            "admission_idempotency_key": existing[2], "attempt": existing[3]}
                if previous_id != expected_execution_id:
                    raise QueueOrderConflictError("Turn 最近执行已变化")
            previous = connection.execute(
                "SELECT job_id,attempt,outcome,model_plan_sequence FROM executions WHERE execution_id=?",
                (previous_id,),
            ).fetchone()
            if previous is None:
                raise RuntimeError(f"可恢复 Turn 缺少前序 execution: {turn_id}")
            if status not in {"interrupted", "unknown"}:
                raise ValueError("turn_not_resumable")
            try:
                validate_turn_transition(
                    status, TurnStatus.ACTIVE.value, explicit_resume=True,
                    execution_lost=previous[2] == ControlOutcome.EXECUTION_LOST.value,
                )
            except ItemSchemaError as error:
                raise ValueError("turn_not_resumable") from error
            execution_id = "execution-" + create_uuid_hex()
            attempt = previous[1] + 1
            admission_key = f"resume:{job_id}"
            timestamp = _now()
            admission_hash = turn_admission_payload_hash(
                session_id=session_id, thread_id=owner_thread_id, turn_id=turn_id,
                execution_id=execution_id, job_id=job_id, accepted_ingress_id=ingress_id,
                admission_idempotency_key=admission_key, payload_hash=payload_hash,
            )
            self._storage._append_records_transaction(
                connection, owner_thread_id, checkpoint_ns, (), session_id=session_id,
                commit_kind=CommitKind.EXECUTION_ADMISSION.value, commit_mode=CommitMode.METADATA_ONLY.value,
                outcome=None, subject_id=execution_id, idempotency_key=admission_key,
                metadata={"job_id": job_id, "turn_id": turn_id, "previous_execution_id": previous_id},
                begin_transaction=False,
            )
            connection.execute(
                "INSERT INTO executions(execution_id,session_id,thread_id,turn_id,execution_origin,job_id,"
                "admission_idempotency_key,admission_payload_hash,attempt,execution_ordinal,accepted_ingress_id,"
                "outcome,resumed_from_execution_id,model_plan_sequence,created_at,updated_at) "
                "VALUES(?,?,?,?,'turn',?,?,?,?,?,?,'unknown',?,?,?,?)",
                (execution_id, session_id, owner_thread_id, turn_id, job_id, admission_key, admission_hash,
                 attempt, attempt, ingress_id, previous_id, previous[3], timestamp, timestamp),
            )
            connection.execute(
                "INSERT INTO turn_execution_links(session_id,thread_id,turn_id,execution_id,execution_role,"
                "execution_ordinal,link_idempotency_key,created_at) VALUES(?,?,?,?,'resume',?,?,?)",
                (session_id, owner_thread_id, turn_id, execution_id, attempt, admission_key, timestamp),
            )
            connection.execute(
                "UPDATE turn_records SET status='active',last_execution_id=?,updated_at=? WHERE turn_id=?",
                (execution_id, timestamp, turn_id),
            )
            if pause_id is not None:
                prior = self._execution_queue_record(connection, session_id, owner_thread_id, checkpoint_ns, previous[0])
                admission = self._read_execution_admission_connection(
                    connection, session_id=session_id, thread_id=owner_thread_id,
                    execution_id=execution_id, checkpoint_ns=checkpoint_ns,
                )
                self.publish_execution_queue_input(
                    connection, admission, replace(
                        prior.input, execution_binding=TurnExecutionIdentity(
                            job_id=job_id, turn_id=turn_id, admission_idempotency_key=admission_key,
                        ), created_at=timestamp, queue_dispatch_policy="after_execution",
                    ), checkpoint_ns=checkpoint_ns,
                )
            if resume_notice is not None:
                resume_notice = replace(resume_notice, execution_id=execution_id)
                self._context.checkpoints._apply_source_lifecycle_decision_transaction(
                    connection, resume_notice, source_lifecycle_item(resume_notice),
                )
            connection.execute("UPDATE database_meta SET history_view_revision=history_view_revision+1 WHERE singleton_id=1")
            self.commit_execution(connection, session_id, owner_thread_id)
            return {"turn_id": turn_id, "execution_id": execution_id, "job_id": job_id,
                    "admission_idempotency_key": admission_key, "attempt": attempt}

    def mark_execution_lost(
        self,
        session_id: str,
        *,
        turn_id: str | None,
        thread_id: str,
        execution_id: str | None = None,
        checkpoint_ns: str = "",
        reason: str = "provider_result_commit_missing",
        failure: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        """把 dispatch 后、terminal commit 前丢失的 execution 收敛为 unknown。"""
        session_id = strict_text(session_id, field="session_id")
        owner_thread_id = self._storage.fork_paths.thread_identity(session_id, strict_text(thread_id, field="thread_id"))
        turn_id = strict_optional_text(turn_id, field="turn_id")
        strict_text(checkpoint_ns, field="checkpoint_ns", allow_empty=True)
        strict_text(reason, field="execution lost reason")
        execution_id = strict_optional_text(execution_id, field="execution_id")
        if turn_id is None:
            if execution_id is None:
                raise ValueError("Turn-less execution lost 必须指定 execution_id")
            with self._storage._lock(owner_thread_id, checkpoint_ns, session_id=session_id):
                admission = self.execution_admission(
                    session_id, thread_id=owner_thread_id, execution_id=execution_id,
                    checkpoint_ns=checkpoint_ns,
                )
                if admission.execution_origin != "internal":
                    raise ValueError("Turn-less execution lost 不得收敛 user execution")
                with self._storage.read_connection(session_id, owner_thread_id, checkpoint_ns) as connection:
                    outcome = strict_text(connection.execute(
                        "SELECT outcome FROM executions WHERE execution_id=?", (execution_id,),
                    ).fetchone()[0], field="executions.outcome")
                if outcome not in {ControlOutcome.UNKNOWN.value, ControlOutcome.EXECUTION_LOST.value}:
                    return {"execution_id": execution_id, "status": outcome, "outcome": outcome}
                self.converge_execution(
                    session_id,
                    thread_id=owner_thread_id,
                    turn_id=None,
                    execution_id=execution_id,
                    outcome=ControlOutcome.EXECUTION_LOST.value,
                    turn_status=None,
                    checkpoint_ns=checkpoint_ns,
                    failure=failure,
                )
            return {
                "execution_id": execution_id,
                "status": ControlOutcome.EXECUTION_LOST.value,
                "outcome": ControlOutcome.EXECUTION_LOST.value,
                "reason": reason,
            }
        with self._storage._lock(owner_thread_id, checkpoint_ns, session_id=session_id):
            self._storage.initialize(session_id, checkpoint_ns, thread_id=owner_thread_id)
            with self._storage._connect(
                owner_thread_id, checkpoint_ns, session_id=session_id
            ) as connection:
                target_execution = execution_id or self.execution_for_turn(
                    session_id, thread_id=owner_thread_id,
                    turn_id=turn_id, checkpoint_ns=checkpoint_ns, writer_connection=connection,
                )
                admission = self.execution_admission(
                    session_id, thread_id=owner_thread_id,
                    execution_id=target_execution, checkpoint_ns=checkpoint_ns, writer_connection=connection,
                )
                if admission.turn_id != turn_id:
                    raise KeyError(f"execution 不存在或不属于 Turn: {target_execution}")
                turn = connection.execute(
                    "SELECT status FROM turn_records "
                    "WHERE session_id = ? AND thread_id = ? AND turn_id = ?",
                    (session_id, owner_thread_id, turn_id),
                ).fetchone()
                if turn is None:
                    raise KeyError(f"Turn 不存在: {turn_id}")
                current_status = strict_text(turn[0], field="turn_records.status")
                execution_outcome = strict_text(
                    connection.execute(
                        "SELECT outcome FROM executions WHERE execution_id = ?",
                        (target_execution,),
                    ).fetchone()[0],
                    field="executions.outcome",
                )
            if current_status in {
                TurnStatus.COMPLETED.value, TurnStatus.COMPLETED_EMPTY.value,
                TurnStatus.FAILED.value, TurnStatus.CANCELLED.value,
                TurnStatus.INTERRUPTED.value,
            }:
                return {
                    "turn_id": turn_id, "execution_id": target_execution,
                    "status": current_status, "outcome": execution_outcome,
                }
            already_lost = (
                current_status == TurnStatus.UNKNOWN.value
                and execution_outcome == ControlOutcome.EXECUTION_LOST.value
            )
            commit_id = self.converge_execution(
                session_id, thread_id=owner_thread_id,
                turn_id=turn_id, execution_id=target_execution,
                outcome=ControlOutcome.EXECUTION_LOST.value,
                turn_status=TurnStatus.UNKNOWN.value, checkpoint_ns=checkpoint_ns,
                loss_reason=reason,
                failure=failure,
            )
            result = {
                "turn_id": turn_id, "execution_id": target_execution,
                "status": TurnStatus.UNKNOWN.value,
                "outcome": ControlOutcome.EXECUTION_LOST.value,
                "commit_id": commit_id,
            }
            if already_lost:
                result["idempotent"] = True
            return result


__all__ = ["RolloutExecutionRecoveryMixin"]
