"""同一 Thread 队列中的未绑定 Composer 输入，以及原操作的持久对账。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, ExitStack
from dataclasses import asdict
from threading import RLock
from typing import TYPE_CHECKING, Literal, Protocol

from app.core.identifier import create_prefixed_id
from app.core.sqlite_state import utc_now_text
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.enums import CommitKind, CommitMode, TurnScope
from app.domain.itemized.execution_admission import TurnExecutionIdentity
from app.domain.itemized.execution_queue import (
    BoundaryInputsChanged,
    ComposerDelivery,
    ComposerPendingRecord,
    ComposerQueueInput,
    ComposerQueueReceipt,
    ExecutionQueueInput,
    ExecutionQueueRecord,
    MessageSubmissionConflictError,
    QueueOrderConflictError,
    QueueWithdrawalOutcome,
)
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.checkpoint.codec.metadata import (
    ANNOTATION_SCHEMA,
)
from app.services.infrastructure.rollout_context.execution.queue import (
    _UNIFIED_QUEUE_ORDER,
)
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

_RESULTS_PER_BOUNDARY = 32
_STEERING_INPUTS_PER_BOUNDARY = 32
_BoundarySource = Literal["user", "collaboration", "background"]


class CollaborationAdoption(Protocol):
    def __call__(
        self, session_id: str, thread_id: str,
    ) -> AbstractContextManager[Callable[[str], bool | None]]: ...


class RolloutComposerQueueMixin:
    _storage: RolloutStorage
    background_result_guard: Callable[[str, str, str, str, str], bool | None] | None = None
    background_result_publication_lock: RLock | None = None
    collaboration_adoption: CollaborationAdoption | None = None

    def _collaboration_eligibility(
        self, admission: ExitStack, session_id: str, thread_id: str,
    ) -> Callable[[str], bool | None]:
        if self.collaboration_adoption is None:
            raise RuntimeError("协作引导缺少原 inbox 的采用校验")
        return admission.enter_context(self.collaboration_adoption(session_id, thread_id))

    def _background_result_is_current(self, session_id: str, thread_id: str, frozen: ComposerQueueInput) -> bool | None:
        assert isinstance(frozen.payload, dict)
        return self._allows_background_result(
            session_id, thread_id, frozen.extensions, frozen.payload["source_id"], frozen.agent_id,
        )

    def _allows_background_result(
        self, session_id: str, thread_id: str, extensions: Mapping[str, object], source_id: str, agent_id: str,
    ) -> bool | None:
        guard = self.background_result_guard
        envelope = extensions.get(ANNOTATION_SCHEMA)
        annotations = envelope.get("value") if isinstance(envelope, Mapping) else None
        kind = annotations.get("structured_prompt_kind") if isinstance(annotations, Mapping) else None
        if guard is None or not isinstance(kind, str):
            return True
        return guard(session_id, thread_id, kind, source_id, agent_id)

    def require_first_source_input_seal(
        self, connection: sqlite3.Connection, snapshot: ContextAssemblySnapshot, *, checkpoint_ns: str,
        admission: ExitStack,
    ) -> Callable[[str], bool | None] | None:
        if checkpoint_ns or snapshot.turn_id is None:
            return None
        root = connection.execute(
            "SELECT turn.root_input_item_id,json_extract(queue.input_json,'$.agent_id'),queue.steering_is_collaboration "
            "FROM execution_queue queue "
            "JOIN turn_records turn ON turn.turn_id=? AND turn.session_id=? AND turn.thread_id=? "
            "WHERE queue.checkpoint_ns='' AND queue.execution_id=? "
            "AND (queue.result_batch IS NOT NULL OR queue.steering_is_collaboration=1) "
            "AND NOT EXISTS (SELECT 1 FROM context_assemblies assembly WHERE assembly.execution_id=queue.execution_id)",
            (snapshot.turn_id, snapshot.session_id, snapshot.thread_id, snapshot.execution_id),
        ).fetchone()
        if root is None:
            return None
        item = self._storage._read_canonical_item_from_catalog(
            connection, session_id=snapshot.session_id, thread_id=snapshot.thread_id,
            checkpoint_ns=checkpoint_ns, item_id=root[0],
        )
        if self.background_result_publication_lock is not None:
            admission.enter_context(self.background_result_publication_lock)
        if root[2]:
            eligible = self._collaboration_eligibility(admission, snapshot.session_id, snapshot.thread_id)
            if not eligible(item.payload["source_id"]):
                raise QueueOrderConflictError("协作引导在领取后、首次封存前已失去执行资格")
            return eligible
        # 已领取的结果保留原执行。恢复尚未分辨资格时，不写入失效终态。
        if self._allows_background_result(
            snapshot.session_id, snapshot.thread_id, item.extensions, item.payload["source_id"], root[1],
        ) is False:
            raise QueueOrderConflictError("后台结果在领取后、首次封存前已失去执行资格")
        return None

    @staticmethod
    def _composer_receipt(connection: sqlite3.Connection, operation_id: str) -> ComposerQueueReceipt | None:
        row = connection.execute(
            "SELECT q.composer_operation_id,q.composer_message_id,q.composer_received_commit_id,"
            "q.composer_submission_hash,CASE WHEN q.steering_commit_id=q.composer_received_commit_id "
            "THEN 'start_or_steer_turn' ELSE 'after_execution' END,"
            "CASE WHEN q.steering_stopped_by IS NOT NULL THEN 'not_applied' ELSE "
            "COALESCE(q.composer_result,CASE WHEN q.steering_commit_id IS NULL THEN 'queued' ELSE 'pending_steering' END) END,"
            "CASE WHEN q.steering_is_collaboration=1 THEN e.job_id ELSE q.job_id END,"
            "e.execution_id,e.turn_id,q.composer_assembly_id,r.revision "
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
        result_batch: str | None = None, result_boundary_execution_id: str | None = None,
        start_or_steer_turn: bool = False, collaboration: bool = False,
        rewind: Callable[[sqlite3.Connection], None] | None = None,
    ) -> ComposerQueueReceipt:
        """受理只写入原队列与不可变输入，不分配 Turn、Job 或 execution。"""
        if delivery != "after_execution":
            raise ValueError("此投递策略已退役；引导使用 start_or_steer_turn")
        with self._storage.write_connection(session_id, thread_id, history_prune=rewind is not None) as connection:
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
            if rewind is not None:
                rewind(connection)
            if result_boundary_execution_id is not None:
                self.execution_admission(
                    session_id, thread_id=thread_id, execution_id=result_boundary_execution_id,
                    writer_connection=connection,
                )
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
            if frozen.required_catalog_member is None:
                del body["required_catalog_member"]
            if frozen.required_source_revision is None:
                del body["required_source_revision"]
            connection.execute(
                "INSERT INTO execution_queue(checkpoint_ns,admission_commit_id,queue_dispatch_policy,"
                "phase,created_at,updated_at,queue_position,idle_eligible,composer_operation_id,composer_submission_hash,"
                "composer_message_id,composer_received_commit_id,result_batch,result_boundary_execution_id,steering_commit_id,steering_is_collaboration) "
                "VALUES('',?,?,'queued',?,?,?,?,?,?,?,?,?,?,?,?)",
                (received, delivery, frozen.created_at, utc_now_text(), received,
                 int(idle_eligible), operation_id, submission_hash, message_id, received,
                 result_batch, result_boundary_execution_id, received if start_or_steer_turn else None, int(collaboration)),
            )
            connection.execute(
                "INSERT INTO composer_input_payloads(received_commit_id,payload_json,payload_hash) VALUES(?,?,?)",
                (received, canonical_json_text(body), sha256_jcs(body)),
            )
            receipt = self._composer_receipt(connection, operation_id)
            assert receipt is not None  # 与新插入的队列行处于同一写快照。
            self._storage._commit_connection(connection)
            return receipt

    def steer_queued_input(
        self, session_id: str, thread_id: str, *, message_id: str, operation_id: str, expected_revision: int,
    ) -> ComposerQueueReceipt:
        """在原待发项上提交一次引导动作，冻结独立顺序并保持原输入身份。"""
        action_key = f"steer-input:{operation_id}"
        with self._storage.write_connection(session_id, thread_id) as connection:
            connection.execute("BEGIN IMMEDIATE")
            known = connection.execute(
                "SELECT c.subject_id,json_extract(c.metadata_json,'$.expected_revision'),q.composer_operation_id "
                "FROM storage_commits c JOIN execution_queue q ON q.steering_commit_id=c.commit_id "
                "WHERE q.checkpoint_ns='' AND c.idempotency_key=? AND c.status='committed'",
                (action_key,),
            ).fetchone()
            if known is not None:
                if known[:2] != (message_id, expected_revision):
                    raise MessageSubmissionConflictError("引导 operation_id 已用于不同动作")
                receipt = self._composer_receipt(connection, known[2])
                assert receipt is not None
                return receipt

            paused = self._read_queue_pause(connection, session_id, thread_id, "")
            if paused is not None or self._read_queue_revision(connection) != expected_revision:
                raise QueueOrderConflictError("Thread 已暂停或队列版本已变化")
            row = connection.execute(
                "SELECT composer_operation_id FROM execution_queue "
                "WHERE checkpoint_ns='' AND composer_message_id=? AND phase='queued' "
                "AND composer_result IS NULL AND result_batch IS NULL AND steering_commit_id IS NULL",
                (message_id,),
            ).fetchone()
            if row is None:
                raise QueueOrderConflictError("输入已领取、撤回或转为引导")

            commit_id, _ = self._storage._append_v2_records_transaction(
                connection, thread_id, "", (), session_id=session_id,
                commit_kind=CommitKind.COMPOSER_RECEIVED.value, commit_mode=CommitMode.METADATA_ONLY.value,
                metadata={"expected_revision": expected_revision}, subject_id=message_id,
                idempotency_key=action_key, begin_transaction=False,
            )
            connection.execute(
                "UPDATE execution_queue SET steering_commit_id=?,updated_at=? "
                "WHERE checkpoint_ns='' AND composer_message_id=?",
                (commit_id, utc_now_text(), message_id),
            )
            receipt = self._composer_receipt(connection, row[0])
            assert receipt is not None
            self._storage._commit_connection(connection)
            return receipt

    def withdraw_composer_inputs(
        self, session_id: str, thread_id: str, message_ids: tuple[str, ...], *, for_edit: bool = False, user_only: bool = False,
    ) -> dict[str, QueueWithdrawalOutcome]:
        with self._storage.write_connection(session_id, thread_id) as connection:
            connection.execute("BEGIN IMMEDIATE")
            outcomes: dict[str, QueueWithdrawalOutcome] = {}
            now = utc_now_text()
            for message_id in message_ids:
                if self._withdraw_composer_input(connection, message_id, now, for_edit=for_edit, user_only=user_only):
                    outcomes[message_id] = "withdrawn"
                    continue
                recorded = connection.execute(
                    "SELECT composer_result FROM execution_queue WHERE checkpoint_ns='' AND composer_message_id=? "
                    "AND (?=0 OR (steering_is_collaboration=0 AND result_batch IS NULL))",
                    (message_id, int(user_only)),
                ).fetchone()
                if recorded is not None:
                    outcomes[message_id] = "withdrawn" if recorded[0] == "withdrawn" else "claimed"
            self._storage._commit_connection(connection)
            return outcomes

    @staticmethod
    def _withdraw_composer_input(
        connection: sqlite3.Connection, message_id: str, now: str, *, for_edit: bool = False, user_only: bool = False,
    ) -> bool:
        changed = connection.execute(
            "UPDATE execution_queue SET phase='terminal',composer_result='withdrawn',steering_stopped_by=NULL,updated_at=? "
            "WHERE checkpoint_ns='' AND composer_message_id=? AND "
            "(?=0 OR (steering_is_collaboration=0 AND result_batch IS NULL)) AND "
            "((composer_result IS NULL AND phase='queued' AND (?=0 OR steering_commit_id IS NULL)) "
            "OR (steering_stopped_by IS NOT NULL AND steering_is_collaboration=0)) RETURNING composer_received_commit_id",
            (now, message_id, int(user_only or for_edit), int(for_edit)),
        ).fetchone()
        if changed is None:
            return False
        connection.execute("DELETE FROM composer_input_payloads WHERE received_commit_id=?", changed)
        return True

    def composer_queue_head(self, session_id: str, thread_id: str) -> ComposerPendingRecord | None:
        try:
            with self._storage.read_connection(session_id, thread_id) as connection:
                head = self._composer_head(connection)
                return None if head is None else ComposerPendingRecord(
                    session_id, thread_id, *head[:6], projection_input=self._composer_input(connection, head[2]),
                    background_result=head[6] is not None, collaboration=bool(head[7]),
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
        if member := body.get("required_catalog_member"):
            body["required_catalog_member"] = tuple(member)
        if requirement := body.get("required_source_revision"):
            body["required_source_revision"] = tuple(requirement)
        return ComposerQueueInput(**body)

    @staticmethod
    def _composer_head(connection: sqlite3.Connection) -> tuple[str, str, int, ComposerDelivery, str, str, str | None, int] | None:
        row = connection.execute(
            "SELECT composer_operation_id,composer_message_id,composer_received_commit_id,"
            "queue_dispatch_policy,created_at,updated_at,result_batch,steering_is_collaboration,job_id FROM execution_queue "
            "WHERE checkpoint_ns='' AND phase<>'terminal' "
            f"ORDER BY {_UNIFIED_QUEUE_ORDER} LIMIT 1",
        ).fetchone()
        return row[:8] if row is not None and row[8] is None else None

    @staticmethod
    def _boundary_input_prefix(
        connection: sqlite3.Connection, execution_id: str,
    ) -> Iterator[tuple[int, str, _BoundarySource]]:
        active = connection.execute(
            "SELECT 1 FROM execution_queue q JOIN executions e ON e.execution_id=q.execution_id "
            "WHERE q.checkpoint_ns='' AND q.execution_id=? AND q.phase='started' AND e.outcome='unknown' "
            "AND NOT EXISTS(SELECT 1 FROM execution_queue_pause WHERE checkpoint_ns='')",
            (execution_id,),
        ).fetchone()
        if active is None:
            return
        for received, message_id, collaboration in connection.execute(
            "SELECT composer_received_commit_id,composer_message_id,steering_is_collaboration FROM execution_queue "
            "WHERE checkpoint_ns='' AND phase='queued' AND steering_commit_id IS NOT NULL AND result_batch IS NULL "
            "ORDER BY steering_commit_id LIMIT ?",
            (_STEERING_INPUTS_PER_BOUNDARY,),
        ):
            yield received, message_id, "collaboration" if collaboration else "user"
        for received, message_id in connection.execute(
            "SELECT composer_received_commit_id,composer_message_id FROM execution_queue "
            "WHERE phase='queued' AND result_boundary_execution_id=? "
            "ORDER BY composer_received_commit_id LIMIT ?",
            (execution_id, _RESULTS_PER_BOUNDARY),
        ):
            yield received, message_id, "background"

    def boundary_input_items(
        self, snapshot: RolloutReadSnapshot, *, execution_id: str, turn_id: str | None,
        after_sequence: int, has_catalog_member: Callable[[str, str], bool] | None = None,
        has_source_revision: Callable[[str, str, int], bool] | None = None,
    ) -> Iterator[CanonicalItemRecord]:
        if snapshot.checkpoint_ns:
            return
        sequence = after_sequence
        with ExitStack() as admission:
            eligible = None
            for received, message_id, source in self._boundary_input_prefix(snapshot.connection, execution_id):
                frozen = self._composer_input(snapshot.connection, received)
                if source == "background" and not self._background_result_is_current(snapshot.session_id, snapshot.thread_id, frozen):
                    continue
                if source == "collaboration":
                    if eligible is None:
                        eligible = self._collaboration_eligibility(admission, snapshot.session_id, snapshot.thread_id)
                    if not eligible(frozen.payload["source_id"]):
                        continue
                if frozen.required_catalog_member is not None and (
                    has_catalog_member is None or not has_catalog_member(*frozen.required_catalog_member)
                ):
                    continue
                if frozen.required_source_revision is not None and (
                    has_source_revision is None or not has_source_revision(*frozen.required_source_revision)
                ):
                    continue
                sequence += 1
                if source != "user":
                    assert isinstance(frozen.payload, dict)
                    payload = frozen.payload["input"]
                    yield CanonicalItemRecord.create(
                        item_id=f"item-{message_id}", item_sequence=sequence,
                        semantic_kind="runtime_notice", payload_kind="text" if isinstance(payload, str) else "structured_content",
                        payload=payload, status="completed",
                        producer_ref={"producer_kind": "runtime", "producer_id": frozen.payload["source_id"],
                                      "invocation_id": message_id},
                        projection_identity=ItemProjectionIdentity(projection_message_id=message_id),
                        turn_id=turn_id, turn_scope=TurnScope.TURN_MEMBER if turn_id is not None else TurnScope.AMBIENT,
                        wire_role="user", created_at=frozen.created_at, extensions=frozen.extensions,
                    )
                    continue
                yield CanonicalItemRecord.create(
                    item_id=f"item-{message_id}", item_sequence=sequence, semantic_kind="user_input",
                    payload_kind=frozen.payload_kind, status="completed", payload=frozen.payload,
                    producer_ref={"producer_kind": "user", "producer_id": message_id, "invocation_id": execution_id},
                    projection_identity=ItemProjectionIdentity(projection_message_id=message_id),
                    turn_id=turn_id, turn_scope=TurnScope.TURN_MEMBER if turn_id is not None else None,
                    wire_role="user", created_at=frozen.created_at, extensions=frozen.extensions,
                )

    def apply_boundary_inputs(
        self, connection: sqlite3.Connection, snapshot: ContextAssemblySnapshot,
        items: tuple[CanonicalItemRecord, ...], *, checkpoint_ns: str, admission: ExitStack,
        collaboration_eligible: Callable[[str], bool | None] | None,
    ) -> None:
        if not items:
            return
        # 只比较冻结的前缀，不用队列总 revision；追加未消费尾部不会废弃本请求。
        from itertools import islice

        selected = {item.item_id for item in items}
        if self.background_result_publication_lock is not None:
            admission.enter_context(self.background_result_publication_lock)

        def eligible_prefix() -> Iterator[tuple[int, str, _BoundarySource]]:
            nonlocal collaboration_eligible
            for received, message_id, source in self._boundary_input_prefix(connection, snapshot.execution_id):
                if source == "collaboration":
                    if collaboration_eligible is None:
                        collaboration_eligible = self._collaboration_eligibility(
                            admission, snapshot.session_id, snapshot.thread_id,
                        )
                    if not collaboration_eligible(self._composer_input(connection, received).payload["source_id"]):
                        continue
                if source == "background" and (
                    f"item-{message_id}" not in selected or not self._background_result_is_current(
                        snapshot.session_id, snapshot.thread_id, self._composer_input(connection, received),
                    )
                ):
                    continue
                yield received, message_id, source

        prefix = tuple(islice(eligible_prefix(), len(items)))
        if (
            checkpoint_ns or snapshot.model_call_id is None
            or tuple(f"item-{message_id}" for _, message_id, _ in prefix) != tuple(item.item_id for item in items)
            or tuple(entry.ref.ref_id for entry in snapshot.selection
                     if entry.included and entry.ref.ref_type == "canonical_item" and entry.ref.ref_id in selected)
            != tuple(item.item_id for item in items)
            or self._storage._active_context_view_id(connection, checkpoint_ns) != snapshot.active_view_id
        ):
            raise BoundaryInputsChanged("封存前 Composer 待发前缀或活动边界已变化")
        item_sequence, message_sequence = connection.execute(
            "SELECT last_item_sequence,last_message_sequence FROM database_meta WHERE singleton_id=1",
        ).fetchone()
        if items[0].item_sequence != item_sequence + 1:
            raise BoundaryInputsChanged("封存前 canonical 输入位置已变化")
        timestamp = utc_now_text()
        commit_id, _ = self._storage._append_v2_records_transaction(
            connection, snapshot.thread_id, checkpoint_ns, items, session_id=snapshot.session_id,
            commit_kind=CommitKind.ITEM_CONVERGENCE.value, subject_id=snapshot.assembly_id,
            idempotency_key=f"composer-application:{snapshot.assembly_id}", begin_transaction=False,
        )
        for offset, (item, (received, _, _)) in enumerate(zip(items, prefix, strict=True), 1):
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

        with self._storage.write_connection(session_id, thread_id) as connection, ExitStack() as admission:
            connection.execute("BEGIN IMMEDIATE")
            head = self._composer_head(connection)
            if head is None or head[0] != operation_id or self._read_queue_pause(connection, session_id, thread_id, ""):
                raise QueueOrderConflictError("待发队首已变化或 Thread 已暂停")
            receipt = self._composer_receipt(connection, operation_id)
            assert receipt is not None  # 原队首校验和回执在同一写事务内。
            self._require_dispatch_boundary(connection, checkpoint_ns="", completed_execution_id=completed_execution_id)
            payload = self._composer_input(connection, receipt.received_commit_id)
            result_batch = head[6]
            if result_batch is not None or head[7]:
                # 在校验资格和原领取提交之间，配置发布不能撤销该来源。
                if self.background_result_publication_lock is not None:
                    admission.enter_context(self.background_result_publication_lock)
                eligible = (self._collaboration_eligibility(admission, session_id, thread_id)(payload.payload["source_id"])
                            if head[7] else self._background_result_is_current(session_id, thread_id, payload))
                if eligible is None:
                    raise QueueOrderConflictError("引导来源正在恢复，保留原队列")
                if not eligible:
                    self._withdraw_composer_input(connection, receipt.message_id, utc_now_text())
                    self._storage._commit_connection(connection)
                    raise QueueOrderConflictError("原引导来源已失去执行资格")
            binding = TurnExecutionIdentity(
                turn_id=create_prefixed_id("turn"), job_id=create_prefixed_id("job"),
                admission_idempotency_key=operation_id,
            )
            self.accept_turn(
                session_id, thread_id=thread_id,
                accepted_ingress_id=receipt.message_id if result_batch is None and not head[7] else None,
                acceptance_idempotency_key=f"message:{receipt.message_id}", job_id=binding.job_id,
                admission_idempotency_key=operation_id, turn_id=binding.turn_id,
                root_item_id=f"item-{receipt.message_id}", payload=payload.payload, payload_kind=payload.payload_kind,
                extensions=payload.extensions, writer_connection=connection,
                queue_input=ExecutionQueueInput(
                    binding, receipt.message_id, payload.agent_id, payload.model_plan_id, "after_execution",
                    payload.gateway_id, payload.request_id, payload.created_at,
                    reasoning_effort=payload.reasoning_effort, submission_hash=receipt.submission_hash,
                ),
            )
            record = self._execution_queue_record(connection, session_id, thread_id, "", binding.job_id)
            if result_batch is not None:
                connection.execute(
                    "UPDATE execution_queue SET result_boundary_execution_id=?,updated_at=? "
                    "WHERE composer_received_commit_id IN ("
                    "SELECT composer_received_commit_id FROM execution_queue WHERE phase='queued' "
                    "AND result_batch=? AND job_id IS NULL ORDER BY composer_received_commit_id LIMIT ?)",
                    (record.cursor.admission.execution_id, utc_now_text(), result_batch, _RESULTS_PER_BOUNDARY - 1),
                )
            self._activate_queued_context(connection, record, checkpoint_ns="")
            connection.execute(
                "UPDATE execution_queue SET phase='claimed',claim_owner=?,claim_generation=1,updated_at=? "
                "WHERE checkpoint_ns='' AND job_id=?",
                (claim_owner, utc_now_text(), binding.job_id),
            )
            claimed = self._execution_queue_record(connection, session_id, thread_id, "", binding.job_id)
            self._storage._commit_connection(connection)
            return claimed
