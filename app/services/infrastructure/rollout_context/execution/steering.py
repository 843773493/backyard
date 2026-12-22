"""显式补充输入与原 canonical 接收、Thread revision、assembly 封存共用事务。"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping

from app.core.sqlite_state import utc_now_text
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.enums import CommitKind, TurnScope
from app.domain.itemized.execution_steering import (
    ExecutionSteerReceipt,
    ExecutionSteerSnapshot,
    SteerConflictError,
    SteerPendingError,
    SteerTargetExpiredError,
)
from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.storage.catalog.view_items.store import (
    set_context_selection,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
    RolloutReadSnapshot,
)
from app.services.infrastructure.rollout_context.storage.transaction import strict_text

_STEER_RECEIPT_SELECT = (
    "SELECT s.operation_id,e.session_id,e.thread_id,s.execution_id,e.job_id,e.turn_id,"
    "s.message_id,s.item_id,s.submission_hash,s.status,s.revision,s.created_at,s.reason,s.assembly_id,s.model_call_id,"
    "json_extract(accepted.metadata_json,'$.after_model_call_id') "
    "FROM execution_steers s JOIN executions e ON e.execution_id=s.execution_id "
    "JOIN storage_commits accepted ON accepted.commit_id=s.accepted_commit_id "
    "WHERE s.checkpoint_ns=? AND e.session_id=? AND e.thread_id=? "
)


def _has_queued_user_input(connection: sqlite3.Connection, checkpoint_ns: str) -> bool:
    version = connection.execute("SELECT schema_version FROM database_meta WHERE singleton_id=1").fetchone()[0]
    # v82 开始支持把后台结果放入 Composer 队列；此前每个 Composer 项都是用户输入。
    composer_input = "q.composer_operation_id IS NOT NULL"
    if version >= 82:
        composer_input += " AND q.result_batch IS NULL"
    return connection.execute(
        "SELECT 1 FROM execution_queue q LEFT JOIN executions e ON e.execution_id=q.execution_id "
        "WHERE q.checkpoint_ns=? AND q.phase='queued' AND q.priority=0 "
        f"AND (({composer_input}) OR "
        "(e.accepted_ingress_id IS NOT NULL AND e.resumed_from_execution_id IS NULL)) LIMIT 1",
        (checkpoint_ns,),
    ).fetchone() is not None


def _pending_steer_item_id(connection: sqlite3.Connection, session_id: str, thread_id: str,
                           execution_id: str, checkpoint_ns: str) -> str | None:
    row = connection.execute(
        "SELECT s.item_id FROM execution_steers s JOIN executions e ON e.execution_id=s.execution_id "
        "WHERE s.checkpoint_ns=? AND s.execution_id=? AND s.status='pending' "
        "AND e.session_id=? AND e.thread_id=? ORDER BY s.accepted_commit_id LIMIT 1",
        (checkpoint_ns, execution_id, session_id, thread_id),
    ).fetchone()
    return row[0] if row is not None else None


class RolloutExecutionSteeringMixin:
    @staticmethod
    def has_execution_steer(connection: sqlite3.Connection, execution_id: str, predecessor_execution_id: str) -> bool:
        """steer 可改变旧成员选择，即使没有新的 checkpoint。"""
        return connection.execute(
            "SELECT 1 FROM execution_steers WHERE execution_id IN (?,?) LIMIT 1",
            (execution_id, predecessor_execution_id),
        ).fetchone() is not None

    def execution_steer_snapshot(self, session_id: str, thread_id: str) -> ExecutionSteerSnapshot:
        """完整 pending 引用和水位来自同一事务；导入历史不属于当前控制面。"""
        try:
            with self._storage.read_connection(session_id, thread_id, stable_metadata=True) as connection:
                revision = connection.execute(
                    "SELECT revision FROM execution_queue_revision WHERE singleton_id=1",
                ).fetchone()[0]
                pending = tuple(ExecutionSteerReceipt(*row) for row in connection.execute(
                    _STEER_RECEIPT_SELECT + "AND s.status='pending' ORDER BY s.accepted_commit_id",
                    ("", session_id, thread_id),
                ))
                return ExecutionSteerSnapshot(revision, pending, _has_queued_user_input(connection, ""))
        except RolloutNotMaterializedError:
            return ExecutionSteerSnapshot(0, (), False)

    @staticmethod
    def _steer_receipt(connection: sqlite3.Connection, session_id: str, thread_id: str,
                       operation_id: str, checkpoint_ns: str) -> ExecutionSteerReceipt | None:
        row = connection.execute(
            _STEER_RECEIPT_SELECT + "AND s.operation_id=?", (checkpoint_ns, session_id, thread_id, operation_id),
        ).fetchone()
        if row is not None:
            return ExecutionSteerReceipt(*row)
        if connection.execute(
            "SELECT 1 FROM executions WHERE admission_idempotency_key=? AND session_id=? AND thread_id=? "
            "UNION ALL SELECT 1 FROM execution_queue WHERE checkpoint_ns=? AND composer_operation_id=? LIMIT 1",
            (operation_id, session_id, thread_id, checkpoint_ns, operation_id),
        ).fetchone() is not None:
            raise SteerConflictError("operation_id 已用于普通执行输入")
        return None

    def get_execution_steer_receipt(self, session_id: str, thread_id: str, operation_id: str,
                        *, checkpoint_ns: str = "") -> ExecutionSteerReceipt | None:
        """只读原操作，不借查询恢复或应用输入。"""
        try:
            with self._storage.read_connection(session_id, thread_id, checkpoint_ns, stable_metadata=True) as connection:
                return self._steer_receipt(connection, session_id, thread_id, operation_id, checkpoint_ns)
        except RolloutNotMaterializedError:
            return None

    def pending_execution_steers(self, session_id: str, thread_id: str,
                                 execution_id: str) -> tuple[ExecutionSteerReceipt, ...]:
        with self._storage.read_connection(session_id, thread_id, stable_metadata=True) as connection:
            return tuple(ExecutionSteerReceipt(*row) for row in connection.execute(
                _STEER_RECEIPT_SELECT + "AND s.execution_id=? AND s.status='pending' ORDER BY s.accepted_commit_id",
                ("", session_id, thread_id, execution_id),
            ))

    def pending_steer_input(self, snapshot: RolloutReadSnapshot, execution_id: str) -> CanonicalItemRecord | None:
        """在请求的原只读快照中取得队首正文，不提前修改共享选集。"""
        item_id = _pending_steer_item_id(
            snapshot.connection, snapshot.session_id, snapshot.thread_id, execution_id, snapshot.checkpoint_ns,
        )
        if item_id is None:
            return None
        return self._storage.read_items(
            snapshot.session_id, snapshot.thread_id, checkpoint_ns=snapshot.checkpoint_ns,
            item_ids=(item_id,), snapshot=snapshot,
        )[0]

    def steer_request_inputs(self, session_id: str, thread_id: str, execution_id: str, *,
                             known_message_ids: frozenset[str], checkpoint_ns: str = "",
                             previous_candidate_id: str | None = None,
                             ) -> tuple[tuple[ExecutionSteerReceipt, ...], tuple[CanonicalItemRecord, ...], str | None, bool]:
        """补齐本次 Graph 缺少的已应用输入和一个候选，正文沿原快照定点读取。"""
        with self._storage.open_read_snapshot(session_id, thread_id, checkpoint_ns=checkpoint_ns) as snapshot:
            receipts = tuple(ExecutionSteerReceipt(*row) for row in snapshot.connection.execute(
                _STEER_RECEIPT_SELECT
                + "AND s.execution_id=? AND s.status IN ('pending','applied') ORDER BY s.accepted_commit_id",
                (checkpoint_ns, session_id, thread_id, execution_id),
            ))
            pending = tuple(receipt for receipt in receipts if receipt.status == "pending")
            candidate = pending[0] if pending else None
            selected = [receipt for receipt in receipts if receipt.status == "applied" or receipt is candidate]
            missing = tuple(receipt.item_id for receipt in selected if receipt.message_id not in known_message_ids)
            items = self._storage.read_items(session_id, thread_id, checkpoint_ns=checkpoint_ns,
                                             item_ids=missing, snapshot=snapshot) if missing else ()
            discard = previous_candidate_id is not None and all(
                receipt.message_id != previous_candidate_id for receipt in selected
            )
            return pending, tuple(items), selected[-1].operation_id if selected else None, discard

    @staticmethod
    def _next_input_revision(connection: sqlite3.Connection) -> int:
        return connection.execute(
            "UPDATE execution_queue_revision SET revision=revision+1 WHERE singleton_id=1 RETURNING revision",
        ).fetchone()[0]

    def accept_execution_steer(self, session_id: str, thread_id: str, *, execution_id: str,
                               operation_id: str, message_id: str, submission_hash: str,
                               payload: object, payload_kind: str,
                               extensions: Mapping[str, object] | None = None,
                               source_invocation_id: str | None = None,
                               source_kind: str | None = None,
                               checkpoint_ns: str = "") -> ExecutionSteerReceipt:
        for name, value in (("operation_id", operation_id), ("message_id", message_id),
                            ("execution_id", execution_id), ("submission_hash", submission_hash)):
            strict_text(value, field=name)
        with self._storage.write_connection(session_id, thread_id, checkpoint_ns) as connection:
            connection.execute("BEGIN IMMEDIATE")
            original = self._steer_receipt(connection, session_id, thread_id, operation_id, checkpoint_ns)
            if original is not None:
                if (original.execution_id, original.message_id, original.submission_hash) != (
                    execution_id, message_id, submission_hash,
                ):
                    raise SteerConflictError("steer operation_id 已用于不同目标或输入")
                return original
            target = connection.execute(
                "SELECT e.job_id,e.turn_id,e.outcome,q.phase,turn.last_execution_id FROM executions e "
                "LEFT JOIN execution_queue q ON q.execution_id=e.execution_id AND q.checkpoint_ns=? "
                "LEFT JOIN turn_records turn ON turn.turn_id=e.turn_id "
                "AND turn.session_id=e.session_id AND turn.thread_id=e.thread_id "
                "WHERE e.session_id=? AND e.thread_id=? AND e.execution_id=?",
                (checkpoint_ns, session_id, thread_id, execution_id),
            ).fetchone()
            if target is None:
                raise SteerConflictError("目标执行不存在或不属于当前 Thread")
            job_id, turn_id, outcome, phase, last_execution_id = target
            if turn_id is None:
                raise SteerConflictError("当前执行没有已准入的任务 Turn")
            if last_execution_id is not None and last_execution_id != execution_id:
                raise SteerTargetExpiredError("replaced")
            if outcome != "unknown" or phase == "terminal":
                raise SteerTargetExpiredError("ended")
            if last_execution_id is None or phase != "started":
                raise SteerConflictError("当前执行尚未开始")
            if connection.execute(
                "SELECT 1 FROM execution_queue_pause WHERE checkpoint_ns=?", (checkpoint_ns,),
            ).fetchone() is not None:
                raise SteerConflictError("执行正在暂停或已经暂停")
            if _has_queued_user_input(connection, checkpoint_ns):
                raise SteerConflictError("已有普通用户消息等待，须先处理或撤回队首")
            sequence = connection.execute(
                "SELECT last_item_sequence+1 FROM database_meta WHERE singleton_id=1",
            ).fetchone()[0]
            item = CanonicalItemRecord.create(
                item_sequence=sequence, item_id=f"item-{message_id}",
                semantic_kind="user_input" if source_invocation_id is None else "runtime_notice",
                payload_kind=payload_kind, status="completed", payload=payload,
                producer_ref={"producer_kind": "user", "producer_id": message_id, "invocation_id": execution_id}
                if source_invocation_id is None else {
                    "producer_kind": "runtime", "producer_id": strict_text(source_kind, field="steer source_kind"),
                    "invocation_id": source_invocation_id,
                },
                projection_identity=ItemProjectionIdentity(projection_message_id=message_id),
                turn_id=turn_id, turn_scope=TurnScope.TURN_MEMBER, wire_role="user", extensions=extensions,
            )
            # 正在流出的内容可能在补充输入之后才封存。冻结实际调用边界，应用回执不改变它。
            preceding_model = connection.execute(
                "SELECT model_call_id FROM model_calls WHERE execution_id=? ORDER BY attempt DESC LIMIT 1",
                (execution_id,),
            ).fetchone()
            after_model_call_id = preceding_model[0] if preceding_model else None
            commit_id, _ = self._storage._append_v2_records_transaction(
                connection, thread_id, checkpoint_ns, (item,), session_id=session_id,
                commit_kind=CommitKind.ITEM_CONVERGENCE.value, subject_id=item.item_id,
                idempotency_key=f"steer:{operation_id}", begin_transaction=False,
                metadata={"operation_id": operation_id, "execution_id": execution_id,
                          "after_model_call_id": after_model_call_id},
            )
            self._storage._bind_canonical_item_execution(connection, item_id=item.item_id, execution_id=execution_id)
            timestamp = utc_now_text()
            message_sequence = connection.execute(
                "SELECT last_message_sequence+1 FROM database_meta WHERE singleton_id=1",
            ).fetchone()[0]
            self._context.checkpoints._materialize_canonical_message_projection(
                connection, item, session_id=session_id, thread_id=thread_id, checkpoint_ns=checkpoint_ns,
                commit_id=commit_id, message_sequence=message_sequence, timestamp=timestamp,
            )
            connection.execute(
                "UPDATE database_meta SET last_message_sequence=?,history_view_revision=history_view_revision+1,"
                "updated_at=? WHERE singleton_id=1", (message_sequence, timestamp),
            )
            self._storage._append_context_view_items(
                connection, checkpoint_ns=checkpoint_ns, item_ids=(item.item_id,), context_selected=False,
            )
            revision = self._next_input_revision(connection)
            connection.execute(
                "INSERT INTO execution_steers(checkpoint_ns,operation_id,execution_id,item_id,message_id,"
                "submission_hash,accepted_commit_id,status,revision,created_at) VALUES(?,?,?,?,?,?,?,'pending',?,?)",
                (checkpoint_ns, operation_id, execution_id, item.item_id, message_id, submission_hash,
                 commit_id, revision, timestamp),
            )
            self._storage._commit_connection(connection)
            return ExecutionSteerReceipt(
                operation_id, session_id, thread_id, execution_id, job_id, turn_id, message_id, item.item_id,
                submission_hash, "pending", revision, timestamp, after_model_call_id=after_model_call_id,
            )

    def bind_steer_in_assembly(self, connection: sqlite3.Connection, snapshot: ContextAssemblySnapshot,
                               checkpoint_ns: str) -> None:
        """在原 seal 事务中，以已写入的选集确认本次实际采用的队首。"""
        item_id = _pending_steer_item_id(
            connection, snapshot.session_id, snapshot.thread_id, snapshot.execution_id, checkpoint_ns,
        )
        selected = connection.execute(
            "SELECT s.item_id,a.ref_thread_id FROM context_assembly_selections a "
            "CROSS JOIN execution_steers s ON s.item_id=a.ref_id "
            "WHERE a.assembly_id=? AND a.ref_type='canonical_item' AND a.included=1 "
            "AND s.status<>'applied' LIMIT 2",
            (snapshot.assembly_id,),
        ).fetchall()
        if selected and selected != [(item_id, snapshot.thread_id)]:
            if len(selected) == 1 and selected[0][1] == snapshot.thread_id and connection.execute(
                "SELECT 1 FROM execution_steers WHERE checkpoint_ns=? AND item_id=? "
                "AND execution_id=? AND status='not_applied' AND reason='withdrawn'",
                (checkpoint_ns, selected[0][0], snapshot.execution_id),
            ).fetchone() is not None:
                raise SteerPendingError("准备期间原协作补充已撤回，须重取候选")
            raise SteerConflictError("请求包含其它 pending 或未应用的 steer 输入")
        if item_id is None:
            return
        if not selected:
            raise SteerPendingError("请求尚未包含等待首次采用的 steer 输入")
        if snapshot.model_call_id is None or snapshot.active_view_id is None:
            raise SteerConflictError("steer 首次采用缺少 model call 或有效 context view")
        if connection.execute(
            "SELECT 1 FROM executions e JOIN execution_queue q ON q.execution_id=e.execution_id "
            "WHERE e.execution_id=? AND e.outcome='unknown' AND q.phase='started' "
            "AND NOT EXISTS(SELECT 1 FROM execution_queue_pause WHERE checkpoint_ns=?)",
            (snapshot.execution_id, checkpoint_ns),
        ).fetchone() is None:
            raise SteerConflictError("封存前 steer 目标已停止或暂停")
        if self._storage._active_context_view_id(connection, checkpoint_ns) != snapshot.active_view_id:
            raise SteerConflictError("封存前 steer 的 context view 已改变")
        # assembly 保留准备时的来源 view；应用只修改可写 head，不能回写已冻结 checkpoint。
        view_id = self._storage._writable_active_context_view_id(connection, checkpoint_ns)
        set_context_selection(connection, view_id, item_id, selected=True)
        connection.execute(
            "UPDATE execution_steers SET status='applied',assembly_id=?,model_call_id=?,revision=? "
            "WHERE item_id=?",
            (snapshot.assembly_id, snapshot.model_call_id, self._next_input_revision(connection), item_id),
        )

    def withdraw_execution_steer(self, session_id: str, thread_id: str, operation_id: str) -> bool:
        with self._storage.write_connection(session_id, thread_id, "") as connection:
            connection.execute("BEGIN IMMEDIATE")
            receipt = self._steer_receipt(connection, session_id, thread_id, operation_id, "")
            if receipt is None:
                return False
            if receipt.status != "pending":
                return receipt.status == "not_applied" and receipt.reason == "withdrawn"
            connection.execute(
                "UPDATE execution_steers SET status='not_applied',reason='withdrawn',revision=? "
                "WHERE checkpoint_ns='' AND operation_id=? AND status='pending'",
                (self._next_input_revision(connection), operation_id),
            )
            self._storage._commit_connection(connection)
            return True

    def settle_pending_steers(self, connection: sqlite3.Connection, execution_id: str, *,
                              reason: str, checkpoint_ns: str = "") -> None:
        """由原停止／恢复事务结算，不以读回执驱动状态变化。"""
        pending = connection.execute(
            "SELECT operation_id FROM execution_steers WHERE checkpoint_ns=? "
            "AND execution_id=? AND status='pending'", (checkpoint_ns, execution_id),
        ).fetchall()
        for (operation_id,) in pending:
            connection.execute(
                "UPDATE execution_steers SET status='not_applied',reason=?,revision=? "
                "WHERE checkpoint_ns=? AND execution_id=? AND operation_id=?",
                (reason, self._next_input_revision(connection), checkpoint_ns, execution_id, operation_id),
            )
