"""Rollout v2 Turn/execution/model-call 持久化 owner。

这些 mixin 只依赖 RolloutContextStore 提供的 SQLite、JSONL transaction 和 domain
ports；它们不承担 LangChain/provider projection，也不读取 v1 数据。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime

from app.core.sqlite_state import utc_now_text as _now
from app.domain.itemized.enums import (
    CommitKind,
    CommitMode,
    ControlOutcome,
)
from app.domain.itemized.errors import InternalExecutionInterruptedError
from app.domain.itemized.records import (
    CanonicalItemRecord,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    load_committed_idempotency_commit,
    load_committed_storage_commit,
    strict_non_negative_int,
    strict_optional_text,
    strict_text,
    validate_committed_item_replay,
)


class RolloutInternalConvergenceMixin:
    """Turn-less execution 与共享 ModelCall/assembly 的原子终态收敛。"""

    def store_derived_outputs(
        self, session_id: str, thread_id: str, *, checkpoint_ns: str, execution_id: str,
        model_call_id: str, outputs: tuple[str, ...],
    ) -> tuple[str, ...]:
        """只保存最终可交付文本。工具批次沿本次派生请求封存，不占用历史位置。"""
        from app.domain.itemized.hashing import sha256_jcs

        if not outputs:
            raise ValueError("派生模型缺少最终文本")
        ids = tuple(sha256_jcs([session_id, thread_id, execution_id, model_call_id, ordinal, text])
                    for ordinal, text in enumerate(outputs, 1))
        with self._storage.write_connection(session_id, thread_id, checkpoint_ns) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                "SELECT 1 FROM model_calls call JOIN context_assemblies a USING(assembly_id) "
                "JOIN storage_commits admission ON admission.subject_id=call.execution_id "
                "WHERE call.execution_id=? AND call.model_call_id=? AND call.session_id=? AND call.thread_id=? "
                "AND a.execution_id=call.execution_id AND a.turn_id IS NULL "
                "AND admission.commit_kind='execution_admission' AND admission.status='committed' "
                "AND json_extract(admission.metadata_json,'$.request_input.kind')='derived_reference'",
                (execution_id, model_call_id, session_id, thread_id),
            ).fetchone() is None:
                raise ValueError("派生输出与原执行、派发不匹配")
            connection.executemany(
                "INSERT INTO derived_outputs VALUES(?,?,?,?,?)",
                ((execution_id, model_call_id, ordinal, identity, text)
                 for ordinal, (identity, text) in enumerate(zip(ids, outputs, strict=True), 1)),
            )
            self._storage._commit_connection(connection)
        return ids

    def _terminal_model_call_id(
        self, connection, *, session_id: str, thread_id: str,
        execution_id: str, outcome: str,
    ) -> str | None:
        """校验最新调用；执行成功不能覆盖调用失败，执行中止可晚于调用完成。"""
        model_call = connection.execute(
            "SELECT model_call_id, outcome FROM model_calls "
            "WHERE session_id=? AND thread_id=? AND execution_id=? "
            "ORDER BY attempt DESC LIMIT 1",
            (session_id, thread_id, execution_id),
        ).fetchone()
        if model_call is None:
            return None
        model_call_id = strict_text(model_call[0], field="model_calls.model_call_id")
        model_outcome = strict_text(model_call[1], field="model_calls.outcome")
        if model_outcome not in {value.value for value in ControlOutcome}:
            raise ValueError(f"model_call outcome 非法: {model_call_id}")
        if outcome in {
            ControlOutcome.COMPLETED.value, ControlOutcome.COMPLETED_EMPTY.value,
        } and model_outcome not in {ControlOutcome.UNKNOWN.value, outcome}:
            raise ValueError(
                "terminal convergence 与最新 model_call outcome 冲突: "
                f"model_call={model_call_id}, existing={model_outcome}, requested={outcome}"
            )
        return model_call_id

    def _converge_execution_calls_and_assemblies(
        self, connection, *, session_id: str, thread_id: str,
        execution_id: str, latest_model_call_id: str | None,
        outcome: str, timestamp: str, control_correction: bool,
    ) -> None:
        """同事务闭合待定调用与 assembly，保留每次 Provider 调用的既有结果。

        assembly 的 outcome 沿其已登记 ModelCall；尚无调用或调用结果未知时，
        记录 execution 如何结束该封存请求。调用完成可以早于工具及执行完成。
        """
        if latest_model_call_id is not None:
            model_outcome = (
                ControlOutcome.UNKNOWN.value
                if outcome == ControlOutcome.EXECUTION_LOST.value else outcome
            )
            updated = connection.execute(
                "UPDATE model_calls SET outcome=CASE WHEN outcome='unknown' THEN ? "
                "ELSE outcome END, dispatch_state=CASE WHEN outcome!='unknown' "
                "THEN dispatch_state WHEN ? IN ('completed','completed_empty') "
                "THEN 'completed' WHEN ? IN ('failed','cancelled','interrupted') "
                "THEN 'failed' ELSE 'unknown' END "
                "WHERE session_id=? AND thread_id=? AND execution_id=? AND model_call_id=?",
                (model_outcome, model_outcome, model_outcome, session_id,
                 thread_id, execution_id, latest_model_call_id),
            )
            if updated.rowcount != 1:
                raise RuntimeError("terminal convergence latest model-call outcome 更新失败")
        assemblies = connection.execute(
            "SELECT a.assembly_id, a.model_call_id, m.outcome "
            "FROM context_assemblies a LEFT JOIN model_calls m "
            "ON m.session_id=a.session_id AND m.thread_id=a.thread_id "
            "AND m.execution_id=a.execution_id AND m.model_call_id=a.model_call_id "
            "WHERE a.session_id=? AND a.thread_id=? AND a.execution_id=? "
            "AND (a.status='sealed' OR (? AND a.status='terminal' "
            "AND a.outcome IN ('unknown','execution_lost')))",
            (session_id, thread_id, execution_id, control_correction),
        ).fetchall()
        for assembly_id, model_call_id, model_outcome in assemblies:
            # Provider fallback 可以复用同一封存 assembly；最终收敛时按其
            # 实际调用闭合。未登记响应事实的封存请求随 execution 收口。
            terminal_outcome = (
                outcome if model_outcome in {None, ControlOutcome.UNKNOWN.value}
                else strict_text(model_outcome, field=f"assembly model_call outcome: {assembly_id}")
            )
            if terminal_outcome not in {value.value for value in ControlOutcome}:
                raise ValueError(f"assembly model_call outcome 非法: {assembly_id}")
            updated = connection.execute(
                "UPDATE context_assemblies SET status='terminal', outcome=?, terminal_at=? "
                "WHERE session_id=? AND thread_id=? AND execution_id=? AND assembly_id=?",
                (terminal_outcome, timestamp, session_id, thread_id, execution_id, assembly_id),
            )
            if updated.rowcount != 1:
                raise RuntimeError(f"terminal convergence assembly outcome 更新失败: {assembly_id}")


    def _converge_internal_execution(
        self,
        connection,
        *,
        session_id: str,
        thread_id: str,
        execution_id: str,
        outcome: str,
        items: Sequence[CanonicalItemRecord],
        assembly_id: str | None,
        checkpoint_ns: str,
        failure: Mapping[str, object] | None = None,
        completion_deadline: datetime | None = None,
    ) -> int:
        if outcome == ControlOutcome.COMPLETED_EMPTY.value and items:
            raise ValueError("completed_empty internal execution 不得包含 canonical item")
        for item in items:
            if item.turn_id is not None or item.turn_scope is not None:
                raise ValueError(
                    "internal terminal item 不得归属 Turn 或 Turn scope: "
                    f"item={item.item_id}"
                )

        execution = connection.execute(
            "SELECT outcome, execution_origin, turn_id FROM executions "
            "WHERE session_id = ? AND thread_id = ? AND execution_id = ?",
            (session_id, thread_id, execution_id),
        ).fetchone()
        if execution is None:
            raise KeyError(f"internal execution 不存在: {execution_id}")
        if (
            strict_text(execution[1], field="executions.execution_origin") != "internal"
            or strict_optional_text(execution[2], field="executions.turn_id") is not None
        ):
            raise ValueError(
                f"internal terminal convergence 只接受 Turn-less internal execution: {execution_id}"
            )
        current_outcome = strict_text(execution[0], field="executions.outcome")
        admission = self.execution_admission(
            session_id, thread_id=thread_id, execution_id=execution_id,
            checkpoint_ns=checkpoint_ns, writer_connection=connection,
        )
        interrupt = self.internal_execution_interrupt(admission, connection=connection)
        if interrupt is not None and outcome in {ControlOutcome.COMPLETED.value, ControlOutcome.COMPLETED_EMPTY.value}:
            raise InternalExecutionInterruptedError(interrupt.interrupt_request_id)
        terminal_metadata = (
            {"interrupt_request_id": interrupt.interrupt_request_id, "after_interrupt_requested": True}
            if interrupt is not None else {}
        )
        if failure is not None:
            terminal_metadata["failure"] = dict(failure)
        control_correction = (
            current_outcome == ControlOutcome.EXECUTION_LOST.value
            and outcome in {ControlOutcome.CANCELLED.value, ControlOutcome.INTERRUPTED.value}
        )
        if current_outcome not in {ControlOutcome.UNKNOWN.value, outcome} and not control_correction:
            raise ValueError(
                "internal execution outcome 已收敛且与 terminal outcome 冲突: "
                f"execution={execution_id}, existing={current_outcome}, requested={outcome}"
            )

        idempotency_key = f"internal-terminal:{execution_id}:{outcome}"
        commit_mode = (
            CommitMode.ITEM_BEARING.value
            if items
            else CommitMode.METADATA_ONLY.value
        )
        committed = load_committed_idempotency_commit(
            connection,
            commit_kind=CommitKind.TERMINAL_CONVERGENCE.value,
            subject_id=execution_id,
            idempotency_key=idempotency_key,
            commit_mode=commit_mode,
            outcome=outcome,
            metadata=terminal_metadata,
            item_count=len(items),
        )
        if committed is not None:
            validate_committed_item_replay(
                connection, self._storage.jsonl_path(session_id, checkpoint_ns, thread_id=thread_id),
                commit=committed, items=items, compare_sequence=False,
            )
            return committed.commit_id
        if completion_deadline is not None and datetime.now(UTC) >= completion_deadline:
            raise TimeoutError("derived-deadline-exceeded: 派生结果在写入前已超过绝对期限")
        if control_correction:
            lost_row = connection.execute(
                "SELECT commit_id FROM storage_commits WHERE subject_id=? AND idempotency_key=? "
                "AND commit_kind='terminal_convergence' AND status='committed' AND outcome='execution_lost'",
                (execution_id, f"internal-terminal:{execution_id}:execution_lost"),
            ).fetchone()
            lost_commit = None if lost_row is None else load_committed_storage_commit(connection, commit_id=lost_row[0])
            if lost_commit is None:
                raise RuntimeError("internal execution_lost commit 缺失，禁止控制修正")
        if current_outcome != ControlOutcome.UNKNOWN.value and not control_correction:
            raise RuntimeError(
                "internal execution 已终态但 terminal convergence commit 缺失: "
                f"execution_id={execution_id}, outcome={current_outcome}"
            )

        derived = connection.execute(
            "SELECT 1 FROM storage_commits WHERE subject_id=? AND commit_kind='execution_admission' "
            "AND status='committed' AND json_extract(metadata_json,'$.request_input.kind')='derived_reference'",
            (execution_id,),
        ).fetchone()
        if derived:
            if items:
                raise ValueError("独立派生不得提交主历史")
            if outcome == ControlOutcome.COMPLETED.value:
                if connection.execute(
                    "SELECT 1 FROM derived_outputs WHERE execution_id=? AND model_call_id=("
                    "SELECT model_call_id FROM model_calls WHERE execution_id=? AND outcome='completed' "
                    "ORDER BY attempt DESC LIMIT 1) AND ordinal=1", (execution_id, execution_id),
                ).fetchone() is None:
                    raise ValueError("派生执行缺少最终模型结果")
            else:
                connection.execute("DELETE FROM derived_outputs WHERE execution_id=?", (execution_id,))
        elif outcome == ControlOutcome.COMPLETED.value and not items:
            # 原输出已由 checkpoint/stream writer 提交，终态只核可见归属，不复制正文。
            output = connection.execute(
                "SELECT 1 FROM item_catalog item "
                "JOIN checkpoint_namespace_state state ON state.checkpoint_ns=? "
                "JOIN branches branch ON branch.branch_id=state.active_branch_id "
                "JOIN context_view_items member ON member.view_id=branch.head_view_id "
                "AND member.item_id=item.item_id AND member.visible=1 "
                "WHERE item.execution_id=? AND item.turn_id IS NULL "
                "AND item.semantic_kind='assistant_output' AND item.status='completed' LIMIT 1",
                (checkpoint_ns, execution_id),
            ).fetchone()
            if output is None:
                raise ValueError("completed internal execution 缺少当前 view 可见的 canonical output item")

        if assembly_id is not None:
            assembly = connection.execute(
                "SELECT session_id, thread_id, turn_id, execution_id, status, outcome "
                "FROM context_assemblies WHERE assembly_id = ?",
                (assembly_id,),
            ).fetchone()
            if assembly is None:
                raise KeyError(f"sealed assembly 不存在: {assembly_id}")
            if (
                strict_text(assembly[0], field="context_assemblies.session_id")
                != session_id
                or strict_text(assembly[1], field="context_assemblies.thread_id")
                != thread_id
                or strict_optional_text(
                    assembly[2], field="context_assemblies.turn_id"
                )
                is not None
                or strict_text(
                    assembly[3], field="context_assemblies.execution_id"
                )
                != execution_id
                or strict_text(assembly[4], field="context_assemblies.status")
                != "sealed"
                or strict_optional_text(
                    assembly[5], field="context_assemblies.outcome"
                )
                not in {None, outcome}
            ):
                raise ValueError("internal terminal convergence assembly 关联冲突")

        model_call_id = self._terminal_model_call_id(
            connection, session_id=session_id, thread_id=thread_id,
            execution_id=execution_id, outcome=outcome,
        )

        if outcome == ControlOutcome.EXECUTION_LOST and not derived and interrupt is None and not checkpoint_ns:
            self._record_execution_loss(connection, session_id, thread_id, execution_id, failure)
        last_item_row = connection.execute(
            "SELECT last_item_sequence FROM database_meta WHERE singleton_id = 1"
        ).fetchone()
        if last_item_row is None:
            raise RuntimeError("internal terminal convergence 缺少 last_item_sequence")
        last_item_sequence = strict_non_negative_int(
            last_item_row[0], field="database_meta.last_item_sequence"
        )
        converged_items = tuple(
            replace(item, item_sequence=last_item_sequence + index + 1)
            for index, item in enumerate(items)
        )
        commit_id, _offset = self._storage._append_records_transaction(
            connection,
            thread_id,
            checkpoint_ns,
            converged_items,
            session_id=session_id,
            commit_kind=CommitKind.TERMINAL_CONVERGENCE.value,
            commit_mode=commit_mode,
            outcome=outcome,
            subject_id=execution_id,
            idempotency_key=idempotency_key,
            metadata=terminal_metadata,
            begin_transaction=False,
        )
        for item in converged_items:
            self._storage._bind_canonical_item_execution(
                connection,
                item_id=item.item_id,
                execution_id=execution_id,
            )

        message_meta = connection.execute(
            "SELECT last_message_sequence FROM database_meta WHERE singleton_id = 1"
        ).fetchone()
        if message_meta is None:
            raise RuntimeError(
                "internal terminal convergence 缺少 message sequence 元数据"
            )
        previous_last_message_sequence = strict_non_negative_int(
            message_meta[0], field="database_meta.last_message_sequence"
        )
        next_message_sequence = previous_last_message_sequence + 1
        new_message_sequences: list[int] = []
        for item in converged_items:
            materialized = self._context.checkpoints._materialize_canonical_message_projection(
                connection,
                item,
                thread_id=thread_id,
                session_id=session_id,
                checkpoint_ns=checkpoint_ns,
                commit_id=commit_id,
                message_sequence=next_message_sequence,
                timestamp=_now(),
            )
            if materialized is None:
                continue
            sequence, _message_id, _role = materialized
            if sequence > previous_last_message_sequence:
                new_message_sequences.append(sequence)
                next_message_sequence = sequence + 1

        if new_message_sequences:
            meta_update = connection.execute(
                "UPDATE database_meta SET last_message_sequence = ?, "
                "history_view_revision = history_view_revision + 1, updated_at = ? "
                "WHERE singleton_id = 1",
                (max(new_message_sequences), _now()),
            )
            if meta_update.rowcount != 1:
                raise RuntimeError(
                    "internal terminal last_message_sequence 更新失败"
                )

        timestamp = _now()
        execution_update = connection.execute(
            "UPDATE executions SET outcome = ?, updated_at = ? "
            "WHERE session_id = ? AND thread_id = ? AND execution_id = ? "
            "AND execution_origin = 'internal' AND turn_id IS NULL",
            (outcome, timestamp, session_id, thread_id, execution_id),
        )
        if execution_update.rowcount != 1:
            raise RuntimeError("internal terminal execution outcome 更新失败")
        self._converge_execution_calls_and_assemblies(
            connection, session_id=session_id, thread_id=thread_id,
            execution_id=execution_id, latest_model_call_id=model_call_id,
            outcome=outcome, timestamp=timestamp, control_correction=control_correction,
        )
        if not new_message_sequences:
            connection.execute(
                "UPDATE database_meta SET history_view_revision=history_view_revision+1, updated_at=? WHERE singleton_id=1",
                (_now(),),
            )
        if completion_deadline is not None and datetime.now(UTC) >= completion_deadline:
            raise TimeoutError("derived-deadline-exceeded: 派生结果在提交前已超过绝对期限")
        self.commit_execution(connection, session_id, thread_id, settling=True)
        return commit_id
