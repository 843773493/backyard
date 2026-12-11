"""同一 Thread 队列中的未绑定 Composer 输入，以及原操作的持久对账。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from dataclasses import asdict
from typing import TYPE_CHECKING

from app.core.identifier import create_prefixed_id
from app.core.sqlite_state import utc_now_text
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.enums import CommitKind, CommitMode, TurnScope
from app.domain.itemized.execution_admission import TurnExecutionIdentity
from app.domain.itemized.execution_queue import (
    ComposerDelivery,
    ComposerPendingRecord,
    ComposerQueueInput,
    ComposerQueueReceipt,
    ExecutionQueueInput,
    ExecutionQueueRecord,
    MessageSubmissionConflictError,
    QueueOrderConflictError,
)
from app.domain.itemized.execution_steering import SteerPendingError
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.execution.queue import _QUEUE_ORDER
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
    RolloutReadSnapshot,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )


class RolloutComposerQueueMixin:
    _storage: RolloutStorage

    @staticmethod
    def _composer_receipt(connection: sqlite3.Connection, operation_id: str) -> ComposerQueueReceipt | None:
        row = connection.execute(
            "SELECT q.composer_operation_id,q.composer_message_id,q.composer_received_commit_id,"
            "q.composer_submission_hash,q.queue_dispatch_policy,COALESCE(q.composer_result,'queued'),"
            "q.job_id,e.execution_id,e.turn_id,q.composer_assembly_id,r.revision "
            "FROM execution_queue q LEFT JOIN executions e ON e.execution_id=COALESCE(q.execution_id,q.composer_target_execution_id) "
            "CROSS JOIN execution_queue_revision r WHERE q.checkpoint_ns='' AND q.composer_operation_id=? AND r.singleton_id=1",
            (operation_id,),
        ).fetchone()
        return ComposerQueueReceipt(*row) if row is not None else None

    def composer_queue_receipt(self, session_id: str, thread_id: str, operation_id: str) -> ComposerQueueReceipt | None:
        try:
            with self._storage.read_connection(session_id, thread_id) as connection:
                return self._composer_receipt(connection, operation_id)
        except RolloutNotMaterializedError:
            return None

    def enqueue_composer_input(
        self, session_id: str, thread_id: str, *, operation_id: str, message_id: str,
        submission_hash: str, delivery: ComposerDelivery, frozen: ComposerQueueInput,
    ) -> ComposerQueueReceipt:
        """受理只写入原队列与不可变输入，不分配 Turn、Job 或 execution。"""
        with self._storage.write_connection(session_id, thread_id) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if original := self._composer_receipt(connection, operation_id):
                if original.submission_hash != submission_hash:
                    raise MessageSubmissionConflictError("operation_id 已用于不同消息输入")
                return original
            if connection.execute(
                "SELECT 1 FROM execution_steers WHERE checkpoint_ns='' AND operation_id=? "
                "UNION ALL SELECT 1 FROM executions WHERE admission_idempotency_key=? LIMIT 1",
                (operation_id, operation_id),
            ).fetchone():
                raise MessageSubmissionConflictError("operation_id 已用于另一类输入")
            idle_eligible = connection.execute(
                "SELECT 1 FROM execution_queue WHERE checkpoint_ns='' AND phase<>'terminal' "
                "UNION ALL SELECT 1 FROM execution_queue_pause WHERE checkpoint_ns='' LIMIT 1",
            ).fetchone() is None
            received, _ = self._storage._append_v2_records_transaction(
                connection, thread_id, "", (), session_id=session_id,
                commit_kind=CommitKind.COMPOSER_RECEIVED.value, commit_mode=CommitMode.METADATA_ONLY.value,
                subject_id=message_id, idempotency_key=f"composer:{operation_id}", begin_transaction=False,
            )
            body = asdict(frozen)
            connection.execute(
                "INSERT INTO execution_queue(checkpoint_ns,admission_commit_id,queue_dispatch_policy,"
                "phase,created_at,updated_at,queue_position,idle_eligible,composer_operation_id,composer_submission_hash,"
                "composer_message_id,composer_received_commit_id) VALUES('',?,?,'queued',?,?,?,?,?,?,?,?)",
                (received, delivery, frozen.created_at, utc_now_text(), received,
                 int(idle_eligible), operation_id, submission_hash, message_id, received),
            )
            connection.execute(
                "INSERT INTO composer_input_payloads(received_commit_id,payload_json,payload_hash) VALUES(?,?,?)",
                (received, canonical_json_text(body), sha256_jcs(body)),
            )
            receipt = self._composer_receipt(connection, operation_id)
            assert receipt is not None  # 与新插入的队列行处于同一写快照。
            self._storage._commit_connection(connection)
            return receipt

    def update_composer_delivery(
        self, session_id: str, thread_id: str, *, message_id: str,
        delivery: ComposerDelivery, expected_revision: int,
    ) -> None:
        with self._storage.write_connection(session_id, thread_id) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if self._read_queue_revision(connection) != expected_revision:
                raise QueueOrderConflictError("队列快照已过期")
            if connection.execute(
                "UPDATE execution_queue SET queue_dispatch_policy=?,updated_at=? "
                "WHERE checkpoint_ns='' AND composer_message_id=? AND composer_result IS NULL AND phase='queued'",
                (delivery, utc_now_text(), message_id),
            ).rowcount != 1:
                raise QueueOrderConflictError("Composer 输入已不再等待")
            self._storage._commit_connection(connection)

    def withdraw_composer_input(self, session_id: str, thread_id: str, *, message_id: str) -> bool:
        with self._storage.write_connection(session_id, thread_id) as connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                "UPDATE execution_queue SET phase='terminal',composer_result='withdrawn',updated_at=? "
                "WHERE checkpoint_ns='' AND composer_message_id=? AND composer_result IS NULL AND phase='queued' "
                "RETURNING composer_received_commit_id",
                (utc_now_text(), message_id),
            ).fetchone()
            if changed is None:
                return False
            connection.execute("DELETE FROM composer_input_payloads WHERE received_commit_id=?", changed)
            self._storage._commit_connection(connection)
            return True

    def composer_queue_head(self, session_id: str, thread_id: str) -> ComposerPendingRecord | None:
        try:
            with self._storage.read_connection(session_id, thread_id) as connection:
                head = self._composer_head(connection)
                return None if head is None else ComposerPendingRecord(
                    session_id, thread_id, *head, projection_input=self._composer_input(connection, head[2]),
                )
        except RolloutNotMaterializedError:
            return None

    @staticmethod
    def _composer_input(connection: sqlite3.Connection, received: int) -> ComposerQueueInput:
        row = connection.execute(
            "SELECT payload_json,payload_hash FROM composer_input_payloads WHERE received_commit_id=?", (received,),
        ).fetchone()
        if row is None:
            raise RuntimeError(f"Composer 队列缺少被冻结正文: received_commit_id={received}")
        body = json.loads(row[0])
        if sha256_jcs(body) != row[1]:
            raise RuntimeError(f"Composer 队列冻结输入校验失败: received_commit_id={received}")
        return ComposerQueueInput(**body)

    @staticmethod
    def _composer_head(connection: sqlite3.Connection) -> tuple[str, str, int, ComposerDelivery, str, str] | None:
        row = connection.execute(
            "SELECT composer_operation_id,composer_message_id,composer_received_commit_id,"
            "queue_dispatch_policy,created_at,updated_at,job_id FROM execution_queue WHERE checkpoint_ns='' AND phase<>'terminal' "
            f"ORDER BY {_QUEUE_ORDER} LIMIT 1",
        ).fetchone()
        return row[:6] if row is not None and row[6] is None else None

    @staticmethod
    def _composer_supplement_prefix(
        connection: sqlite3.Connection, execution_id: str,
    ) -> Iterator[tuple[int, str]]:
        active = connection.execute(
            "SELECT 1 FROM execution_queue q JOIN executions e ON e.execution_id=q.execution_id "
            "WHERE q.checkpoint_ns='' AND q.execution_id=? AND q.phase='started' AND e.outcome='unknown' "
            "AND NOT EXISTS(SELECT 1 FROM execution_queue_pause WHERE checkpoint_ns='') "
            "AND NOT EXISTS(SELECT 1 FROM execution_steers WHERE execution_id=? AND status='pending')",
            (execution_id, execution_id),
        ).fetchone()
        if active is None:
            return
        for received, message_id, delivery in connection.execute(
            "SELECT composer_received_commit_id,composer_message_id,queue_dispatch_policy FROM execution_queue "
            "WHERE checkpoint_ns='' AND phase='queued' "
            f"ORDER BY {_QUEUE_ORDER}",
        ):
            if received is None or delivery != "supplement":
                break
            yield received, message_id

    def composer_supplement_items(
        self, snapshot: RolloutReadSnapshot, *, execution_id: str, turn_id: str | None,
        after_sequence: int,
    ) -> Iterator[CanonicalItemRecord]:
        if snapshot.checkpoint_ns:
            return
        for offset, (received, message_id) in enumerate(
            self._composer_supplement_prefix(snapshot.connection, execution_id), 1,
        ):
            frozen = self._composer_input(snapshot.connection, received)
            yield CanonicalItemRecord.create(
                item_id=f"item-{message_id}", item_sequence=after_sequence + offset, semantic_kind="user_input",
                payload_kind=frozen.payload_kind, status="completed", payload=frozen.payload,
                producer_ref={"producer_kind": "user", "producer_id": message_id, "invocation_id": execution_id},
                projection_identity=ItemProjectionIdentity(projection_message_id=message_id),
                turn_id=turn_id, turn_scope=TurnScope.TURN_MEMBER if turn_id is not None else None,
                wire_role="user", created_at=frozen.created_at, extensions=frozen.extensions,
            )

    def apply_composer_supplements(
        self, connection: sqlite3.Connection, snapshot: ContextAssemblySnapshot,
        items: tuple[CanonicalItemRecord, ...], *, checkpoint_ns: str,
    ) -> None:
        if not items:
            return
        # 只比较冻结的前缀，不用队列总 revision；追加未消费尾部不会废弃本请求。
        from itertools import islice

        prefix = tuple(islice(self._composer_supplement_prefix(connection, snapshot.execution_id), len(items)))
        selected = {item.item_id for item in items}
        if (
            checkpoint_ns or snapshot.model_call_id is None
            or tuple(f"item-{message_id}" for _, message_id in prefix) != tuple(item.item_id for item in items)
            or tuple(entry.ref.ref_id for entry in snapshot.selection
                     if entry.included and entry.ref.ref_type == "canonical_item" and entry.ref.ref_id in selected)
            != tuple(item.item_id for item in items)
            or self._storage._active_context_view_id(connection, checkpoint_ns) != snapshot.active_view_id
        ):
            raise SteerPendingError("封存前 Composer 待发前缀或活动边界已变化")
        item_sequence, message_sequence = connection.execute(
            "SELECT last_item_sequence,last_message_sequence FROM database_meta WHERE singleton_id=1",
        ).fetchone()
        if items[0].item_sequence != item_sequence + 1:
            raise SteerPendingError("封存前 canonical 输入位置已变化")
        timestamp = utc_now_text()
        commit_id, _ = self._storage._append_v2_records_transaction(
            connection, snapshot.thread_id, checkpoint_ns, items, session_id=snapshot.session_id,
            commit_kind=CommitKind.ITEM_CONVERGENCE.value, subject_id=snapshot.assembly_id,
            idempotency_key=f"composer-application:{snapshot.assembly_id}", begin_transaction=False,
            first_message_sequence=message_sequence + 1, last_message_sequence=message_sequence + len(items),
        )
        for offset, (item, (received, _)) in enumerate(zip(items, prefix, strict=True), 1):
            self._storage._bind_canonical_item_execution(
                connection, item_id=item.item_id, execution_id=snapshot.execution_id,
            )
            self._context.checkpoints._materialize_canonical_message_projection(
                connection, item, session_id=snapshot.session_id, thread_id=snapshot.thread_id,
                checkpoint_ns=checkpoint_ns, commit_id=commit_id, message_sequence=message_sequence + offset,
                timestamp=item.created_at,
            )
            connection.execute(
                "UPDATE execution_queue SET phase='terminal',composer_result='applied',"
                "composer_target_execution_id=?,composer_assembly_id=?,updated_at=? WHERE composer_received_commit_id=?",
                (snapshot.execution_id, snapshot.assembly_id, timestamp, received),
            )
            connection.execute("DELETE FROM composer_input_payloads WHERE received_commit_id=?", (received,))
        connection.execute(
            "UPDATE database_meta SET last_message_sequence=?,history_view_revision=history_view_revision+1,"
            "updated_at=? WHERE singleton_id=1", (message_sequence + len(items), timestamp),
        )
        self._storage._append_context_view_items(
            connection, checkpoint_ns=checkpoint_ns, item_ids=(item.item_id for item in items), require_view=True,
            source_kind="canonical" if snapshot.turn_id is not None else "display_only",
        )

    def claim_composer_root(
        self, session_id: str, thread_id: str, *, operation_id: str, claim_owner: str,
        completed_execution_id: str | None,
    ) -> ExecutionQueueRecord:
        """已有 Thread holder 的调用方在一次写提交中提升队首并领取原执行。"""

        with self._storage.write_connection(session_id, thread_id) as connection:
            connection.execute("BEGIN IMMEDIATE")
            head = self._composer_head(connection)
            if head is None or head[0] != operation_id or self._read_queue_pause(connection, session_id, thread_id, ""):
                raise QueueOrderConflictError("待发队首已变化或 Thread 已暂停")
            receipt = self._composer_receipt(connection, operation_id)
            assert receipt is not None  # 原队首校验和回执在同一写事务内。
            idle_eligible = connection.execute(
                "SELECT idle_eligible FROM execution_queue WHERE composer_received_commit_id=?",
                (receipt.received_commit_id,),
            ).fetchone()[0]
            self._require_dispatch_boundary(
                connection, checkpoint_ns="", completed_execution_id=completed_execution_id,
                accepted_commit_id=receipt.received_commit_id, policy=receipt.delivery, idle_eligible=bool(idle_eligible),
            )
            payload = self._composer_input(connection, receipt.received_commit_id)
            binding = TurnExecutionIdentity(
                turn_id=create_prefixed_id("turn"), job_id=create_prefixed_id("job"),
                admission_idempotency_key=operation_id,
            )
            policy = "after_execution" if receipt.delivery == "supplement" else receipt.delivery
            self.accept_turn(
                session_id, thread_id=thread_id, accepted_ingress_id=receipt.message_id,
                acceptance_idempotency_key=f"message:{receipt.message_id}", job_id=binding.job_id,
                admission_idempotency_key=operation_id, turn_id=binding.turn_id,
                root_item_id=f"item-{receipt.message_id}", payload=payload.payload, payload_kind=payload.payload_kind,
                extensions=payload.extensions, writer_connection=connection,
                queue_input=ExecutionQueueInput(
                    binding, receipt.message_id, payload.agent_id, payload.model_plan_id, policy,
                    payload.gateway_id, payload.request_id, payload.created_at,
                    reasoning_effort=payload.reasoning_effort, submission_hash=receipt.submission_hash,
                ),
            )
            record = self._execution_queue_record(connection, session_id, thread_id, "", binding.job_id)
            self._activate_queued_context(connection, record, checkpoint_ns="")
            connection.execute(
                "UPDATE execution_queue SET phase='claimed',claim_owner=?,claim_generation=1,updated_at=? "
                "WHERE checkpoint_ns='' AND job_id=?",
                (claim_owner, utc_now_text(), binding.job_id),
            )
            claimed = self._execution_queue_record(connection, session_id, thread_id, "", binding.job_id)
            self._storage._commit_connection(connection)
            return claimed
