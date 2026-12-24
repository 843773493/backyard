"""ContextStore runtime wakeup owner：仅保存请求引用与调度状态。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict, replace
from datetime import datetime
from typing import TYPE_CHECKING, Literal

from app.core.sqlite_state import utc_now_text
from app.domain.itemized.execution_admission import TaskTrigger, TurnExecutionIdentity
from app.domain.itemized.execution_queue import ExecutionQueueInput
from app.domain.itemized.identity.item_projection import ItemProjectionManifest
from app.domain.itemized.mutation_intents import ApplySourceLifecycleDecision
from app.domain.itemized.records import CanonicalItemRecord, InternalDisplayProvenance
from app.domain.itemized.runtime_wakeup import (
    RuntimeExecutionProgress,
    RuntimeExecutionWakeup,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
    RolloutReadSnapshot,
)
from app.services.mapping.itemized.carrier_dedup import (
    ItemCarrierMetadata,
    superseded_canonical_message_item_ids,
    superseded_stream_content_item_ids,
)

if TYPE_CHECKING:
    from sqlite3 import Connection

    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )
    from app.services.infrastructure.rollout_context.store import RolloutContextStore

_COLUMNS = tuple(RuntimeExecutionWakeup.__dataclass_fields__)


class RuntimeWakeupStorageMixin:
    """source/admission/wakeup 使用同一 ContextStore transaction。"""

    _context: RolloutContextStore
    _storage: RolloutStorage

    def commit_runtime_source_wakeup(
        self,
        item: CanonicalItemRecord,
        wakeup: RuntimeExecutionWakeup,
        *, queue_input: ExecutionQueueInput,
        state_decision: ApplySourceLifecycleDecision | None = None,
        state_item: CanonicalItemRecord | None = None,
        task_trigger: TaskTrigger,
    ) -> RuntimeExecutionWakeup:
        if wakeup.queue_dispatch_policy != "after_execution":
            raise ValueError("独立运行时唤醒仅受理普通投递")
        if (
            wakeup.source_item_id != item.item_id
            or wakeup.admission_idempotency_key != queue_input.execution_binding.admission_idempotency_key
        ):
            raise ValueError("runtime source/wakeup owner、input 或 execution identity 不一致")
        if (state_decision is None) != (state_item is None):
            raise ValueError("runtime state 必须同时提供来源决策与canonical正文")
        if state_decision is not None and (
            (state_decision.owner.session_id, state_decision.owner.thread_id) != (wakeup.session_id, wakeup.thread_id)
            or state_decision.source_id != wakeup.source_id
            or state_decision.source_kind != "runtime_state" or state_decision.execution_id is not None
        ):
            raise ValueError("runtime state 与wakeup来源归属不一致")
        with self._execution_input_transaction(wakeup.session_id, wakeup.thread_id) as connection:
            values = asdict(wakeup)
            existing = connection.execute(
                f"SELECT {','.join(_COLUMNS)} FROM runtime_execution_wakeups "
                "WHERE admission_idempotency_key = ?", (wakeup.admission_idempotency_key,),
            ).fetchone()
            if existing is not None:
                frozen = RuntimeExecutionWakeup(**dict(zip(_COLUMNS, existing, strict=True)))
                # Trace 与 Agent 由首次准入冻结；正文和 source 仍必须完全相同。
                for column in _COLUMNS:
                    if column not in {"gateway_id", "request_id", "agent_id"} and getattr(frozen, column) != values[column]:
                        raise ValueError("runtime wakeup 幂等请求 identity 漂移")
                queue_input = replace(queue_input, agent_id=frozen.agent_id,
                                      gateway_id=frozen.gateway_id, request_id=frozen.request_id)
            turn_binding = TurnExecutionIdentity(
                wakeup.job_id, f"turn-{wakeup.execution_id}", wakeup.admission_idempotency_key,
            )
            self.accept_turn(
                wakeup.session_id, thread_id=wakeup.thread_id, accepted_ingress_id=None,
                acceptance_idempotency_key=wakeup.admission_idempotency_key, job_id=wakeup.job_id,
                admission_idempotency_key=wakeup.admission_idempotency_key,
                turn_id=turn_binding.turn_id, root_item_id=item.item_id, initial_execution_id=wakeup.execution_id,
                payload_kind="structured_content",
                payload={"trigger": task_trigger, "source_id": wakeup.source_id, "input": item.payload},
                extensions=item.extensions, provenance_relations=item.provenance_relations,
                queue_input=replace(queue_input, execution_binding=turn_binding),
                writer_connection=connection,
            )
            if existing is not None:
                return frozen
            if state_decision is not None:
                self._context.checkpoints._apply_source_lifecycle_decision_transaction(connection, state_decision, state_item)
            expected = tuple(values[column] for column in _COLUMNS)
            connection.execute(
                f"INSERT INTO runtime_execution_wakeups ({','.join(_COLUMNS)},state,updated_at) "
                f"VALUES ({','.join('?' for _ in _COLUMNS)},'pending',?)",
                (*expected, utc_now_text()),
            )
        self._storage.notify_thread_task_changed(wakeup.session_id, wakeup.thread_id)
        return wakeup

    def runtime_wakeup_for_admission(
        self, session_id: str, thread_id: str, admission_idempotency_key: str, *,
        snapshot: RolloutReadSnapshot | None = None,
    ) -> RuntimeExecutionWakeup | None:
        """按准入键读取首次冻结的 wakeup，不从当前配置补造执行参数。"""
        try:
            with self._storage.read_connection(session_id, thread_id, snapshot=snapshot, stable_metadata=True) as connection:
                row = connection.execute(
                    f"SELECT {','.join(_COLUMNS)} FROM runtime_execution_wakeups "
                    "WHERE session_id=? AND thread_id=? AND admission_idempotency_key=?",
                    (session_id, thread_id, admission_idempotency_key),
                ).fetchone()
        except RolloutNotMaterializedError:
            return None
        return None if row is None else RuntimeExecutionWakeup(**dict(zip(_COLUMNS, row, strict=True)))

    def pending_runtime_wakeups(
        self, session_id: str, thread_id: str,
    ) -> tuple[RuntimeExecutionWakeup, ...]:
        """恢复未写派发回执的原准入，以及还需恢复的活动执行。"""
        try:
            with self._storage.read_connection(session_id, thread_id, stable_metadata=True) as connection:
                rows = connection.execute(
                    f"SELECT {','.join(_COLUMNS)} FROM runtime_execution_wakeups "
                    "WHERE session_id=? AND thread_id=? AND (state='pending' OR execution_id IN "
                    "(SELECT execution_id FROM executions WHERE outcome='unknown'))",
                    (session_id, thread_id),
                ).fetchall()
                ordered = []
                for row in rows:
                    wakeup = RuntimeExecutionWakeup(**dict(zip(_COLUMNS, row, strict=True)))
                    admission = self.execution_admission(
                        session_id, thread_id=thread_id, execution_id=wakeup.execution_id,
                        writer_connection=connection,
                    )
                    if (admission.job_id != wakeup.job_id
                            or admission.admission_idempotency_key != wakeup.admission_idempotency_key):
                        raise RuntimeError("runtime wakeup 与 canonical admission identity 不一致")
                    cursor = self.execution_admission_cursor(admission, connection=connection)
                    ordered.append((cursor.commit_id, wakeup))
        except RolloutNotMaterializedError:
            return ()
        return tuple(wakeup for _commit_id, wakeup in sorted(ordered, key=lambda entry: entry[0]))


    def runtime_wakeup_input(self, wakeup: RuntimeExecutionWakeup) -> CanonicalItemRecord:
        with self._storage.read_connection(wakeup.session_id, wakeup.thread_id, "") as connection:
            self._storage._require_current_rollout_format(connection)
            return self._storage._read_canonical_item_from_catalog(
                connection, session_id=wakeup.session_id, thread_id=wakeup.thread_id,
                checkpoint_ns="", item_id=wakeup.source_item_id,
            )

    def internal_execution_request_input(self, session_id: str, thread_id: str, execution_id: str) -> dict[str, object]:
        with self._storage.read_connection(session_id, thread_id, "") as connection:
            row = connection.execute(
                "SELECT session_id,thread_id,job_id,admission_idempotency_key,admission_payload_hash FROM executions "
                "WHERE execution_id=? "
                "AND execution_origin='internal' AND turn_id IS NULL",
                (execution_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"internal execution 不存在: {execution_id}")
            require_historical_scope(connection, row[0], row[1], current_owner=(session_id, thread_id))
            preimage = self.internal_execution_admission_preimage(
                connection, session_id=row[0], thread_id=row[1], checkpoint_ns="",
                execution_id=execution_id, job_id=row[2], admission_key=row[3], admission_hash=row[4],
            )
            return dict(preimage["input"])

    def execution_output(self, session_id: str, thread_id: str, execution_id: str, *, final_only: bool = False) -> tuple[str, InternalDisplayProvenance]:
        with self._storage.read_connection(session_id, thread_id, "") as connection:
            self._storage._require_current_rollout_format(connection)
            execution = connection.execute(
                "SELECT last_model_call_id, turn_id FROM executions WHERE session_id=? AND thread_id=? AND execution_id=?",
                (session_id, thread_id, execution_id),
            ).fetchone()
            if execution is None:
                raise KeyError(f"execution 输出来源不存在: {execution_id}")
            # 正文的替代关系可能登记在同组末尾的工具声明或思考 Item。
            # 先读组身份选定版本，再从 JSONL 读取保留的正文。
            sql = (
                "SELECT item_id,item_sequence,semantic_kind,turn_id,message_group_id,projection_manifest_json "
                "FROM item_catalog WHERE execution_id=? "
                "AND semantic_kind IN ('assistant_output','tool_call','reasoning')"
            )
            args = (execution_id,)
            if final_only:
                sql += " AND status='completed' AND json_extract(projection_manifest_json,'$.projection_identity.model_call_id')=?"
                args = (execution_id, execution[0])
            carriers = []
            for item_id, sequence, kind, turn_id, group_id, manifest_json in connection.execute(sql, args):
                manifest = ItemProjectionManifest.from_dict(json.loads(manifest_json))
                carriers.append(ItemCarrierMetadata(
                    item_id, sequence, kind, turn_id, group_id, manifest.projection_identity,
                    manifest.projection_group, manifest.provenance_relations,
                ))
            revised = superseded_canonical_message_item_ids(carriers)
            selected = [item for item in carriers if item.item_id not in revised]
            shadows = superseded_stream_content_item_ids(selected)
            output_ids = [
                item.item_id for item in selected
                if item.semantic_kind == "assistant_output" and item.item_id not in shadows
            ]
            items = self._storage.read_items(
                session_id, thread_id, item_ids=output_ids, connection=connection,
            ) if output_ids else []
        codec = self._storage._codec()
        return (
            # 只投影所选输出的正文；组内单项不作为完整消息重建，也不补读思考／工具。
            "\n".join(codec.visible_text({"data": {"content":
                item.payload["content"] if isinstance(item.payload, Mapping) and "invalid_tool_calls" in item.payload
                else item.payload}}) for item in items),
            InternalDisplayProvenance(
                source_session_id=session_id, source_thread_id=thread_id,
                source_execution_id=execution_id,
                source_turn_id=execution[1],
                source_item_id=items[-1].item_id if items else None,
            ),
        )

    def cold_execution_observations(self, session_id: str, thread_id: str, *, job_ids: list[str] | None = None, turn_id: str | None = None) -> list[dict[str, str]]:
        """只读当前 owner 的可观察执行。"""
        root = self._storage.root(session_id, thread_id=thread_id)
        if not (root / "index.sqlite").is_file():
            return []
        clauses = ["execution.session_id=?", "execution.thread_id=?"]
        params: list[object] = [session_id, thread_id]
        if job_ids is not None:
            if not job_ids:
                return []
            clauses.append("execution.job_id IN (" + ",".join("?" for _ in job_ids) + ")")
            params.extend(job_ids)
        if turn_id is not None:
            clauses.append("execution.turn_id=?")
            params.append(turn_id)
        with self._storage._connect(thread_id, "", session_id=session_id, read_only=True) as connection:
            self._storage._require_current_rollout_format(connection)
            rows = connection.execute(
                "SELECT execution.job_id,execution.execution_id,execution.outcome,"
                "execution.updated_at,execution.last_model_call_id FROM executions execution WHERE "
                + " AND ".join(clauses)
                + " ORDER BY execution.execution_ordinal DESC,execution.attempt DESC,"
                "execution.created_at DESC,execution.execution_id", params,
            ).fetchall()
        if turn_id is not None:
            rows = rows[:1]
        states = {"pending": "pending", "running": "running", "completed": "completed", "completed_empty": "completed", "failed": "failed", "cancelled": "cancelled", "interrupted": "cancelled", "execution_lost": "failed"}
        result = []
        for job_id, execution_id, outcome, updated_at, last_model_call_id in rows:
            if outcome == "unknown":
                state = "pending" if last_model_call_id is None else "running"
            else:
                state = states.get(outcome)
            if state is None:
                raise RuntimeError(f"未知 execution wait outcome: {outcome!r}")
            result.append({"job_id": job_id, "execution_id": execution_id, "state": state, "revision": f"{execution_id}:{outcome}:{updated_at}:{last_model_call_id}"})
        return result

    def historical_input_settlement(
        self, session_id: str, thread_id: str, *, execution_id: str, operation_id: str,
    ) -> tuple[Literal["completed", "cancelled"], str] | None:
        """读取已退役执行引导的结算事实，供原通信回执观察。"""
        with self._storage.read_connection(session_id, thread_id, stable_metadata=True) as connection:
            row = connection.execute(
                "SELECT status,revision FROM execution_steers "
                "WHERE checkpoint_ns='' AND execution_id=? AND operation_id=?",
                (execution_id, operation_id),
            ).fetchone()
        if row is None:
            return None
        status, revision = row
        if status == "pending":
            raise RuntimeError(f"旧执行引导尚未结算，保留原件: {operation_id}")
        return ("completed" if status == "applied" else "cancelled", str(revision))

    def runtime_execution_outcome(
        self, session_id: str, thread_id: str, execution_id: str, *, snapshot: RolloutReadSnapshot | None = None,
    ) -> str:
        return self.runtime_execution_state(session_id, thread_id, execution_id, snapshot=snapshot)[0]

    def runtime_execution_state(
        self, session_id: str, thread_id: str, execution_id: str, *, snapshot: RolloutReadSnapshot | None = None,
    ) -> tuple[str, str | None]:
        if snapshot is None:
            with self._storage._connect(thread_id, "", session_id=session_id, read_only=True) as connection:
                return self._execution_outcome_row(connection, session_id, thread_id, execution_id)
        with self._storage.read_connection(session_id, thread_id, snapshot=snapshot) as connection:
            return self._execution_outcome_row(connection, session_id, thread_id, execution_id)

    @staticmethod
    def _execution_outcome_row(connection: Connection, session_id: str, thread_id: str, execution_id: str) -> tuple[str, str | None]:
        row = connection.execute(
            "SELECT outcome,turn_id FROM executions WHERE session_id = ? AND thread_id = ? AND execution_id = ?",
            (session_id, thread_id, execution_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"runtime execution admission 不存在: {execution_id}")
        return row[0], row[1]

    def child_thread_list_state(
        self, session_id: str, thread_id: str, report_id: str | None,
    ) -> tuple[datetime | None, tuple[str, str | None] | None]:
        """用原 Turn 索引定位本地准入。Fork 继承的 acceptance 保留来源 owner。"""
        try:
            with self._storage.read_connection(session_id, thread_id, stable_metadata=True) as connection:
                row = connection.execute(
                    "SELECT acceptance.created_at FROM turn_records turn "
                    "JOIN turn_acceptances acceptance USING(session_id,thread_id,turn_id) "
                    "WHERE turn.session_id=? AND turn.thread_id=? "
                    "ORDER BY turn.turn_ordinal DESC LIMIT 1",
                    (session_id, thread_id),
                ).fetchone()
                report = self._execution_outcome_row(connection, session_id, thread_id, report_id) if report_id else None
        except RolloutNotMaterializedError:
            if report_id is not None:
                raise
            return None, None
        return (None if row is None else datetime.fromisoformat(row[0])), report

    def execution_progress(self, session_id: str, thread_id: str, *, job_id: str, execution_id: str) -> RuntimeExecutionProgress:
        """核对原准入，累计各 ModelCall 的 canonical 用量；失败也保留已发生的调用。"""
        with self._storage.read_connection(session_id, thread_id) as connection:
            record = self._context.executions._execution_queue_record(connection, session_id, thread_id, "", job_id)
            admission = record.cursor.admission
            if admission.execution_id != execution_id:
                raise RuntimeError("runtime 进度与原准入 identity 不一致")
            return RuntimeExecutionProgress(record.outcome, record.updated_at, self.execution_tokens(connection, execution_id))

    @staticmethod
    def execution_tokens(connection: Connection, execution_id: str) -> int:
        """按原 canonical ModelCall 累计，同一调用的多条投影只计一次。"""
        usage_path = '$.extensions."backyard.checkpoint.annotations".value.model_token_usage'
        rows = connection.execute(
            "SELECT json_extract(projection_manifest_json,'$.projection_identity.model_call_id'),"
            "json_extract(projection_manifest_json,?),json_type(projection_manifest_json,?) "
            "FROM item_catalog WHERE execution_id=? AND json_type(projection_manifest_json,?) IS NOT NULL",
            (usage_path, usage_path, execution_id, usage_path),
        ).fetchall()
        usage_by_call: dict[str, int] = {}
        for model_call_id, usage, usage_type in rows:
            if usage_type != "integer" or usage < 0 or not model_call_id:
                raise ValueError("canonical ModelCall 用量非法")
            usage_by_call[model_call_id] = max(usage_by_call.get(model_call_id, 0), usage)
        return sum(usage_by_call.values())

    def claim_runtime_wakeup(self, wakeup: RuntimeExecutionWakeup) -> int:
        with self._execution_input_transaction(wakeup.session_id, wakeup.thread_id) as connection:
            cursor = connection.execute(
                "UPDATE runtime_execution_wakeups SET dispatch_generation = dispatch_generation + 1 "
                "WHERE admission_idempotency_key = ? AND execution_id = ? AND job_id = ?",
                (wakeup.admission_idempotency_key, wakeup.execution_id, wakeup.job_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("runtime wakeup claim 没有命中冻结 identity")
            return int(connection.execute(
                "SELECT dispatch_generation FROM runtime_execution_wakeups WHERE admission_idempotency_key = ?",
                (wakeup.admission_idempotency_key,),
            ).fetchone()[0])

    def runtime_wakeup_dispatch_settled(self, wakeup: RuntimeExecutionWakeup) -> bool:
        """已取得派发回执且原队列已终结时，恢复无需再领取这次派发。"""
        with self._storage.read_connection(wakeup.session_id, wakeup.thread_id) as connection:
            return connection.execute(
                "SELECT 1 FROM runtime_execution_wakeups AS wakeup JOIN execution_queue AS queue "
                "ON queue.checkpoint_ns = '' AND queue.job_id = wakeup.job_id AND queue.execution_id = wakeup.execution_id "
                "WHERE wakeup.session_id = ? AND wakeup.thread_id = ? AND wakeup.admission_idempotency_key = ? "
                "AND wakeup.state = 'dispatched' AND wakeup.dispatch_receipt_json IS NOT NULL AND queue.phase = 'terminal'",
                (wakeup.session_id, wakeup.thread_id, wakeup.admission_idempotency_key),
            ).fetchone() is not None

    def runtime_wakeup_dispatch_receipt(self, wakeup: RuntimeExecutionWakeup) -> str | None:
        with self._storage.read_connection(wakeup.session_id, wakeup.thread_id) as connection:
            row = connection.execute(
                "SELECT dispatch_receipt_json FROM runtime_execution_wakeups "
                "WHERE admission_idempotency_key=? AND execution_id=? AND job_id=?",
                (wakeup.admission_idempotency_key, wakeup.execution_id, wakeup.job_id),
            ).fetchone()
            return row[0] if row is not None else None

    def finish_runtime_wakeup(
        self, wakeup: RuntimeExecutionWakeup, *, dispatch_generation: int,
        receipt: Mapping[str, object] | None = None, error: str | None = None,
    ) -> None:
        with self._execution_input_transaction(wakeup.session_id, wakeup.thread_id) as connection:
            cursor = connection.execute(
                "UPDATE runtime_execution_wakeups SET state = ?, last_error = ?, updated_at = ?, "
                "dispatch_receipt_json = COALESCE(?, dispatch_receipt_json) "
                "WHERE admission_idempotency_key = ? AND execution_id = ? AND job_id = ? "
                "AND dispatch_generation = ?",
                ("pending" if error is not None else "dispatched", error, utc_now_text(),
                 json.dumps(dict(receipt), ensure_ascii=False, sort_keys=True) if receipt is not None else None,
                 wakeup.admission_idempotency_key, wakeup.execution_id, wakeup.job_id, dispatch_generation),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("runtime wakeup dispatch callback 已失效（generation CAS 失败）")


__all__ = ["RuntimeWakeupStorageMixin"]
