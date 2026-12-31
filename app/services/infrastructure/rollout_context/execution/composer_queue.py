"""同一 Thread 队列中的未绑定 Composer 输入，以及原操作的持久对账。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, ExitStack
from dataclasses import asdict, replace
from typing import TYPE_CHECKING, Literal, Protocol

from app.core.identifier import create_prefixed_id
from app.core.sqlite_state import utc_now_text
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.enums import CommitKind, CommitMode, TurnScope
from app.domain.itemized.execution_admission import (
    ExecutionAdmission,
    TurnExecutionIdentity,
)
from app.domain.itemized.execution_queue import (
    BoundaryInputsChanged,
    ComposerDelivery,
    ComposerInputSource,
    ComposerPendingRecord,
    ComposerQueueInput,
    ComposerQueueReceipt,
    ExecutionQueueInput,
    ExecutionQueueRecord,
    MessageSubmissionConflictError,
    QueueOrderConflictError,
    QueueWithdrawal,
    QueueWithdrawalOutcome,
    QueueWithdrawalScope,
)
from app.domain.itemized.hashing import canonical_json_bytes_and_hash, sha256_jcs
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

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )

_RESULTS_PER_BOUNDARY = 32
_STEERING_INPUTS_PER_BOUNDARY = 32
_USER_INPUT = "composer_source='user' AND result_batch IS NULL"
_WITHDRAWABLE_INPUT = (
    # 独立开轮前暂停的真人引导仍可取回编辑；活动执行正在等待采用的引导不可抢走。
    "((composer_result IS NULL AND phase='queued' AND (?=0 OR steering_commit_id IS NULL OR ("
    "EXISTS(SELECT 1 FROM execution_queue_pause WHERE checkpoint_ns='' AND execution_id IS NULL) "
    "AND NOT EXISTS(SELECT 1 FROM execution_queue WHERE checkpoint_ns='' AND phase IN ('claimed','started'))))) "
    "OR (steering_stopped_by IS NOT NULL AND composer_source='user' AND EXISTS("
    "SELECT 1 FROM composer_input_payloads WHERE received_commit_id=composer_received_commit_id)))"
)
_BoundarySource = Literal["user", "collaboration", "persistent_task", "background"]
BackgroundInputGuard = Callable[[str, str, str, str, str, Mapping[str, object]], bool | None]
CollaborationEligibility = Callable[[str, bool], bool | None]


class CollaborationAdoption(Protocol):
    def __call__(
        self, session_id: str, thread_id: str,
    ) -> AbstractContextManager[CollaborationEligibility]: ...


class RolloutComposerQueueMixin:
    _storage: RolloutStorage
    background_result_guard: BackgroundInputGuard | None = None
    background_input_publication: Callable[[], AbstractContextManager[None]] | None = None
    collaboration_adoption: CollaborationAdoption | None = None

    def _collaboration_eligibility(
        self, admission: ExitStack, session_id: str, thread_id: str,
    ) -> CollaborationEligibility:
        if self.collaboration_adoption is None:
            raise RuntimeError("协作输入缺少原 inbox 的采用校验")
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
        return guard(session_id, thread_id, kind, source_id, agent_id, annotations)

    def require_first_source_input_seal(
        self, connection: sqlite3.Connection, snapshot: ContextAssemblySnapshot, *, checkpoint_ns: str,
        admission: ExitStack,
    ) -> CollaborationEligibility | None:
        if checkpoint_ns or snapshot.turn_id is None:
            return None
        root = connection.execute(
            "SELECT turn.root_input_item_id,json_extract(queue.input_json,'$.agent_id'),queue.composer_source,"
            "queue.steering_commit_id IS NOT NULL "
            "FROM execution_queue queue "
            "JOIN turn_records turn ON turn.turn_id=? AND turn.session_id=? AND turn.thread_id=? "
            "WHERE queue.checkpoint_ns='' AND queue.execution_id=? "
            "AND (queue.result_batch IS NOT NULL OR queue.composer_source<>'user') "
            "AND NOT EXISTS (SELECT 1 FROM context_assemblies assembly WHERE assembly.execution_id=queue.execution_id)",
            (snapshot.turn_id, snapshot.session_id, snapshot.thread_id, snapshot.execution_id),
        ).fetchone()
        if root is None:
            return None
        item = self._storage._read_canonical_item_from_catalog(
            connection, session_id=snapshot.session_id, thread_id=snapshot.thread_id,
            checkpoint_ns=checkpoint_ns, item_id=root[0],
        )
        if self.background_input_publication is not None:
            admission.enter_context(self.background_input_publication())
        if root[2] == "collaboration":
            eligible = self._collaboration_eligibility(admission, snapshot.session_id, snapshot.thread_id)
            if not eligible(item.payload["source_id"], bool(root[3])):
                raise QueueOrderConflictError("协作输入在领取后、首次封存前已失去执行资格")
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
            "q.composer_submission_hash,CASE WHEN q.steering_commit_id IS NOT NULL "
            "THEN 'start_or_steer_turn' ELSE 'after_execution' END,"
            "CASE WHEN q.steering_stopped_by IS NOT NULL THEN 'not_applied' ELSE "
            "COALESCE(q.composer_result,CASE WHEN q.steering_commit_id IS NULL THEN 'queued' ELSE 'pending_steering' END) END,"
            "e.job_id,e.execution_id,e.turn_id,COALESCE(q.composer_assembly_id,q.composer_root_assembly_id),r.revision,"
            "first_call.model_call_id,first_call.dispatch_state,e.outcome "
            "FROM execution_queue q LEFT JOIN executions e ON e.execution_id=COALESCE(q.execution_id,q.composer_target_execution_id) "
            "LEFT JOIN model_calls first_call ON first_call.model_call_id=("
            "SELECT m.model_call_id FROM model_calls m "
            "WHERE m.assembly_id=COALESCE(q.composer_assembly_id,q.composer_root_assembly_id) "
            "AND m.session_id=e.session_id AND m.thread_id=e.thread_id AND m.execution_id=e.execution_id "
            "ORDER BY m.attempt LIMIT 1) "
            "CROSS JOIN execution_queue_revision r WHERE q.checkpoint_ns='' AND q.composer_operation_id=? AND r.singleton_id=1",
            (operation_id,),
        ).fetchone()
        return ComposerQueueReceipt(*row) if row is not None else None

    def composer_queue_receipt(
        self, session_id: str, thread_id: str, operation_id: str, *, expected_message_id: str | None = None,
    ) -> ComposerQueueReceipt | None:
        try:
            with self._storage.read_connection(session_id, thread_id, stable_metadata=True) as connection:
                if expected_message_id is not None:
                    # 后台回报必须能证明原操作从未接收。队列和接收提交同事务写入。
                    receipt = self._composer_receipt(connection, operation_id)
                    if receipt is not None:
                        if receipt.message_id != expected_message_id:
                            raise RuntimeError(f"后台结果回执与原消息身份不一致: {operation_id}")
                        return receipt
                    if not connection.execute(
                        "SELECT 1 FROM execution_queue_revision WHERE singleton_id=1",
                    ).fetchone() or connection.execute(
                        "SELECT 1 FROM storage_commits WHERE commit_kind=? AND subject_id=? LIMIT 1",
                        (CommitKind.COMPOSER_RECEIVED.value, expected_message_id),
                    ).fetchone():
                        raise RuntimeError(f"无法核实后台结果的原队列回执: {operation_id}")
                    return None
                # 老结构没有 composer 回执列；其数据库不能含有此版本引入的接收记录。
                columns = {row[1] for row in connection.execute("PRAGMA table_info(execution_queue)")}
                if not {"composer_operation_id", "steering_commit_id", "steering_stopped_by"} <= columns:
                    return None
                return self._composer_receipt(connection, operation_id)
        except RolloutNotMaterializedError:
            if expected_message_id is not None:
                raise
            return None

    def enqueue_composer_input(
        self, session_id: str, thread_id: str, *, operation_id: str, message_id: str,
        submission_hash: str, delivery: ComposerDelivery, frozen: ComposerQueueInput,
        result_batch: str | None = None, result_boundary_execution_id: str | None = None,
        start_or_steer_turn: bool = False, source: ComposerInputSource = "user",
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
            received, _ = self._storage._append_records_transaction(
                connection, thread_id, "", (), session_id=session_id,
                commit_kind=CommitKind.COMPOSER_RECEIVED.value, commit_mode=CommitMode.METADATA_ONLY.value,
                subject_id=message_id, idempotency_key=f"composer:{operation_id}", begin_transaction=False,
            )
            body = asdict(frozen)
            if frozen.required_catalog_member is None:
                del body["required_catalog_member"]
            if frozen.required_source_revision is None:
                del body["required_source_revision"]
            priority = int(source != "user" or result_batch is not None)
            position = (received if start_or_steer_turn and result_batch is None
                        else self._insert_ordinary_position(connection, "", priority))
            connection.execute(
                "INSERT INTO execution_queue(checkpoint_ns,admission_commit_id,queue_dispatch_policy,"
                "phase,created_at,updated_at,queue_position,idle_eligible,composer_operation_id,composer_submission_hash,"
                "composer_message_id,composer_received_commit_id,result_batch,result_boundary_execution_id,steering_commit_id,composer_source) "
                "VALUES('',?,?,'queued',?,?,?,?,?,?,?,?,?,?,?,?)",
                (received, delivery, frozen.created_at, utc_now_text(), position,
                 int(idle_eligible), operation_id, submission_hash, message_id, received,
                 result_batch, result_boundary_execution_id, received if start_or_steer_turn else None, source),
            )
            encoded, digest = canonical_json_bytes_and_hash(body)
            connection.execute(
                "INSERT INTO composer_input_payloads(received_commit_id,payload_json,payload_hash) VALUES(?,?,?)",
                (received, encoded.decode("utf-8"), digest),
            )
            receipt = self._composer_receipt(connection, operation_id)
            assert receipt is not None  # 与新插入的队列行处于同一写快照。
            self.commit_execution(connection, session_id, thread_id)
        if self.on_input_accepted is not None:
            self.on_input_accepted(session_id, thread_id, message_id, source)
        return receipt

    def steer_queued_input(
        self, session_id: str, thread_id: str, *, message_id: str, operation_id: str, expected_revision: int,
    ) -> ComposerQueueReceipt:
        """在原待发项上提交一次引导动作，冻结独立顺序并保持原输入身份。"""
        action_key = f"steer-input:{operation_id}"
        with self._storage.write_connection(session_id, thread_id) as connection, ExitStack() as admission:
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
                "SELECT composer_operation_id,composer_source,composer_received_commit_id FROM execution_queue "
                "WHERE checkpoint_ns='' AND composer_message_id=? AND phase='queued' "
                "AND composer_result IS NULL AND result_batch IS NULL AND steering_commit_id IS NULL",
                (message_id,),
            ).fetchone()
            if row is None:
                raise QueueOrderConflictError("输入已领取、撤回或转为引导")
            if row[1] != "user":
                if self.background_input_publication is not None:
                    admission.enter_context(self.background_input_publication())
                original = self._composer_input(connection, row[2])
                eligible = (self._collaboration_eligibility(admission, session_id, thread_id)(
                    original.payload["source_id"], True,
                ) if row[1] == "collaboration" else self._background_result_is_current(session_id, thread_id, original))
                if eligible is not True:
                    raise QueueOrderConflictError("原输入来源当前不可引导目标 Thread")

            commit_id, _ = self._storage._append_records_transaction(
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
            self.commit_execution(connection, session_id, thread_id)
            return receipt

    def editable_composer_input(self, session_id: str, thread_id: str, message_id: str) -> ComposerQueueInput | None:
        try:
            with self._storage.read_connection(session_id, thread_id) as connection:
                row = connection.execute(
                    "SELECT composer_received_commit_id FROM execution_queue "
                    "WHERE checkpoint_ns='' AND composer_message_id=? "
                    f"AND {_USER_INPUT} AND {_WITHDRAWABLE_INPUT}",
                    (message_id, True),
                ).fetchone()
                return self._composer_input(connection, row[0]) if row is not None else None
        except RolloutNotMaterializedError:
            return None

    def withdraw_composer_inputs(
        self, session_id: str, thread_id: str, message_ids: tuple[str, ...], *,
        for_edit: bool = False, scope: QueueWithdrawalScope = "owner",
    ) -> QueueWithdrawal:
        # 请求来自目标 Composer 时只能撤回真人项和未领取的普通协作项。
        predicate = {
            "owner": "1",
            "user": _USER_INPUT,
            "composer": "result_batch IS NULL AND (composer_source<>'collaboration' OR steering_commit_id IS NULL)",
        }["user" if for_edit else scope]
        with self._storage.write_connection(session_id, thread_id) as connection:
            connection.execute("BEGIN IMMEDIATE")
            outcomes: dict[str, QueueWithdrawalOutcome] = {}
            communication_admissions: list[str] = []
            now = utc_now_text()
            for message_id in message_ids:
                changed = self._withdraw_composer_input(
                    connection, message_id, now, for_edit=for_edit, scope_predicate=predicate,
                )
                recorded = connection.execute(
                    "SELECT composer_result,composer_source,composer_operation_id FROM execution_queue "
                    f"WHERE checkpoint_ns='' AND composer_message_id=? AND ({predicate})",
                    (message_id,),
                ).fetchone()
                if recorded is not None:
                    if changed or (not for_edit and recorded[0] == "withdrawn"):
                        outcomes[message_id] = "withdrawn"
                        if scope == "composer" and recorded[1] == "collaboration":
                            communication_admissions.append(recorded[2])
                    else:
                        outcomes[message_id] = "claimed"
            self.commit_execution(connection, session_id, thread_id, settling=scope == "owner" and not for_edit)
        return QueueWithdrawal(outcomes, tuple(communication_admissions))

    @staticmethod
    def _withdraw_composer_input(
        connection: sqlite3.Connection, message_id: str, now: str, *,
        for_edit: bool = False, scope_predicate: str = "1",
    ) -> bool:
        changed = connection.execute(
            "UPDATE execution_queue SET phase='terminal',composer_result='withdrawn',updated_at=? "
            "WHERE checkpoint_ns='' AND composer_message_id=? AND "
            f"({scope_predicate}) AND {_WITHDRAWABLE_INPUT} RETURNING composer_received_commit_id",
            (now, message_id, int(for_edit)),
        ).fetchone()
        if changed is None:
            return False
        connection.execute("DELETE FROM composer_input_payloads WHERE received_commit_id=?", changed)
        return True

    def execution_queue_head(self, session_id: str, thread_id: str) -> ComposerPendingRecord | ExecutionQueueRecord | None:
        try:
            with self._storage.read_connection(session_id, thread_id) as connection:
                head = self._queue_head(connection)
                if head is None:
                    return None
                if head[8] is not None:
                    return self._execution_queue_record(connection, session_id, thread_id, "", head[8])
                operation_id, message_id, received, delivery, created_at, updated_at, result_batch, source, _ = head
                if operation_id is None or message_id is None or received is None:
                    raise RuntimeError("未领取队首缺少原输入身份")
                return ComposerPendingRecord(
                    session_id, thread_id, operation_id, message_id, received, delivery, created_at, updated_at,
                    projection_input=self._composer_input(connection, received),
                    background_result=result_batch is not None, source=source,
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
    def _queue_head(connection: sqlite3.Connection) -> tuple[
        str | None, str | None, int | None, ComposerDelivery, str, str, str | None, ComposerInputSource, str | None,
    ] | None:
        return connection.execute(
            "SELECT composer_operation_id,composer_message_id,composer_received_commit_id,"
            "queue_dispatch_policy,created_at,updated_at,result_batch,composer_source,job_id FROM execution_queue "
            "WHERE checkpoint_ns='' AND phase<>'terminal' "
            f"ORDER BY {_UNIFIED_QUEUE_ORDER} LIMIT 1",
        ).fetchone()

    @staticmethod
    def _boundary_input_prefix(
        connection: sqlite3.Connection, execution_id: str, *, explicit_steering_only: bool = False,
    ) -> Iterator[tuple[int, str, _BoundarySource]]:
        active = connection.execute(
            "SELECT 1 FROM execution_queue q JOIN executions e ON e.execution_id=q.execution_id "
            "WHERE q.checkpoint_ns='' AND q.execution_id=? AND q.phase='started' AND e.outcome='unknown' "
            "AND NOT EXISTS(SELECT 1 FROM execution_queue_pause WHERE checkpoint_ns='')",
            (execution_id,),
        ).fetchone()
        if active is None:
            return
        for received, message_id, source, steering_commit in connection.execute(
            "SELECT composer_received_commit_id,composer_message_id,composer_source,steering_commit_id FROM execution_queue "
            "WHERE checkpoint_ns='' AND phase='queued' AND steering_commit_id IS NOT NULL AND result_batch IS NULL "
            "ORDER BY steering_commit_id LIMIT ?",
            (_STEERING_INPUTS_PER_BOUNDARY,),
        ):
            # 队列行转引导有独立提交序号，即使原输入来自后台也是用户显式操作。
            if not explicit_steering_only or source == "user" or steering_commit != received:
                yield received, message_id, source
        if explicit_steering_only:
            return
        for received, message_id in connection.execute(
            "SELECT composer_received_commit_id,composer_message_id FROM execution_queue "
            "WHERE phase='queued' AND result_boundary_execution_id=? "
            "ORDER BY composer_received_commit_id LIMIT ?",
            (execution_id, _RESULTS_PER_BOUNDARY),
        ):
            yield received, message_id, "background"

    def read_legacy_execution_steering_settlement(
        self, session_id: str, thread_id: str, *, execution_id: str, operation_id: str,
    ) -> tuple[Literal["applied", "not_applied"], str] | None:
        """定点读取旧 execution 绑定的采用回执，不读取当前待采用候选。"""
        with self._storage.read_connection(session_id, thread_id, stable_metadata=True) as connection:
            row = connection.execute(
                "SELECT status,revision FROM execution_steers "
                "WHERE checkpoint_ns='' AND execution_id=? AND operation_id=?",
                (execution_id, operation_id),
            ).fetchone()
        if row is None:
            return None
        status, revision = row
        if status not in {"applied", "not_applied"}:
            raise RuntimeError(f"旧执行引导尚未结算，保留原件: {operation_id}")
        return status, str(revision)

    def pending_steering_for_model_replacement(self, admission: ExecutionAdmission) -> str | None:
        """只观察当前执行可选前缀里的用户引导和显式队列转引导。"""
        with self._storage.read_connection(admission.session_id, admission.thread_id) as connection:
            pending = next(self._boundary_input_prefix(
                connection, admission.execution_id, explicit_steering_only=True,
            ), None)
            return None if pending is None else pending[1]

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
                if source in {"background", "persistent_task"} and not self._background_result_is_current(
                    snapshot.session_id, snapshot.thread_id, frozen,
                ):
                    continue
                if source == "collaboration":
                    if eligible is None:
                        eligible = self._collaboration_eligibility(admission, snapshot.session_id, snapshot.thread_id)
                    if not eligible(frozen.payload["source_id"], True):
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
        collaboration_eligible: CollaborationEligibility | None,
    ) -> tuple[str, ...]:
        if not items:
            return ()
        # 只比较冻结的前缀，不用队列总 revision；追加未消费尾部不会废弃本请求。
        from itertools import islice

        selected = {item.item_id for item in items}
        if self.background_input_publication is not None:
            admission.enter_context(self.background_input_publication())

        def eligible_prefix() -> Iterator[tuple[int, str, _BoundarySource]]:
            nonlocal collaboration_eligible
            for received, message_id, source in self._boundary_input_prefix(connection, snapshot.execution_id):
                if source == "collaboration":
                    if collaboration_eligible is None:
                        collaboration_eligible = self._collaboration_eligibility(
                            admission, snapshot.session_id, snapshot.thread_id,
                        )
                    if not collaboration_eligible(self._composer_input(connection, received).payload["source_id"], True):
                        continue
                if source in {"background", "persistent_task"} and (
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
        commit_id, _ = self._storage._append_records_transaction(
            connection, snapshot.thread_id, checkpoint_ns, items, session_id=snapshot.session_id,
            commit_kind=CommitKind.ITEM_CONVERGENCE.value, subject_id=snapshot.assembly_id,
            idempotency_key=f"composer-application:{snapshot.assembly_id}", begin_transaction=False,
        )
        settled: list[str] = []
        for offset, (item, (received, _, source)) in enumerate(zip(items, prefix, strict=True), 1):
            self._storage._bind_canonical_item_execution(
                connection, item_id=item.item_id, execution_id=snapshot.execution_id,
            )
            self._context.checkpoints._materialize_canonical_message_projection(
                connection, item, session_id=snapshot.session_id, thread_id=snapshot.thread_id,
                checkpoint_ns=checkpoint_ns, commit_id=commit_id, message_sequence=message_sequence + offset,
                timestamp=item.created_at,
            )
            operation_id, = connection.execute(
                "UPDATE execution_queue SET phase='terminal',composer_result='applied',"
                "composer_target_execution_id=?,composer_assembly_id=?,updated_at=? WHERE composer_received_commit_id=? "
                "RETURNING composer_operation_id",
                (snapshot.execution_id, snapshot.assembly_id, timestamp, received),
            ).fetchone()
            if source == "collaboration":
                settled.append(operation_id)
            connection.execute("DELETE FROM composer_input_payloads WHERE received_commit_id=?", (received,))
        connection.execute(
            "UPDATE database_meta SET last_message_sequence=?,history_view_revision=history_view_revision+1,"
            "updated_at=? WHERE singleton_id=1", (message_sequence + len(items), timestamp),
        )
        self._storage._append_context_view_items(
            connection, checkpoint_ns=checkpoint_ns, item_ids=(item.item_id for item in items), require_view=True,
            source_kind="canonical" if snapshot.turn_id is not None else "display_only",
        )

        return tuple(settled)

    @staticmethod
    def record_first_root_adoption(
        connection: sqlite3.Connection, snapshot: ContextAssemblySnapshot, *, checkpoint_ns: str,
    ) -> bool:
        """同一次封存按实际执行定位原队列行，只在根输入真正入选时登记。"""
        if (checkpoint_ns or snapshot.turn_id is None or snapshot.model_call_id is None
                or snapshot.selection_policy == "derived_request"):
            return False
        # Turn 根始终单独登记。展开连续范围会为每次续跑重读旧工具历史。
        return connection.execute(
            "UPDATE execution_queue SET composer_root_assembly_id=? "
            "WHERE checkpoint_ns='' AND execution_id=? "
            "AND composer_result='opened' AND composer_root_assembly_id IS NULL "
            "AND EXISTS (SELECT 1 FROM turn_records root CROSS JOIN context_assembly_explicit_selections selected "
            "WHERE root.turn_id=? AND selected.assembly_id=? AND selected.ref_type='canonical_item' "
            "AND selected.ref_id=root.root_input_item_id AND selected.ref_thread_id=? AND selected.included=1)",
            (snapshot.assembly_id, snapshot.execution_id, snapshot.turn_id, snapshot.assembly_id, snapshot.thread_id),
        ).rowcount == 1

    def claim_composer_root(
        self, session_id: str, thread_id: str, *, operation_id: str, claim_owner: str,
        completed_execution_id: str | None,
    ) -> tuple[ExecutionQueueRecord, CanonicalItemRecord, int]:
        """已有 Thread holder 的调用方在一次写提交中提升队首并领取原执行。"""

        with self._storage.write_connection(session_id, thread_id) as connection, ExitStack() as admission:
            connection.execute("BEGIN IMMEDIATE")
            head = self._queue_head(connection)
            if head is None or head[8] is not None or head[0] != operation_id or self._read_queue_pause(connection, session_id, thread_id, ""):
                raise QueueOrderConflictError("待发队首已变化或 Thread 已暂停")
            receipt = self._composer_receipt(connection, operation_id)
            assert receipt is not None  # 原队首校验和回执在同一写事务内。
            self._require_dispatch_boundary(connection, checkpoint_ns="", completed_execution_id=completed_execution_id)
            payload = self._composer_input(connection, receipt.received_commit_id)
            result_batch = head[6]
            if result_batch is not None or head[7] != "user":
                # 在校验资格和原领取提交之间，配置发布不能撤销该来源。
                if self.background_input_publication is not None:
                    admission.enter_context(self.background_input_publication())
                eligible = (self._collaboration_eligibility(admission, session_id, thread_id)(
                                payload.payload["source_id"], receipt.delivery == "start_or_steer_turn")
                            if head[7] == "collaboration" else self._background_result_is_current(session_id, thread_id, payload))
                if eligible is None:
                    raise QueueOrderConflictError("输入来源正在恢复，保留原队列")
                if not eligible:
                    self._withdraw_composer_input(connection, receipt.message_id, utc_now_text())
                    self.commit_execution(connection, session_id, thread_id)
                    raise QueueOrderConflictError("原输入来源已失去执行资格")
            binding = TurnExecutionIdentity(
                turn_id=create_prefixed_id("turn"), job_id=create_prefixed_id("job"),
                admission_idempotency_key=operation_id,
            )
            self.accept_turn(
                session_id, thread_id=thread_id,
                accepted_ingress_id=receipt.message_id if result_batch is None and head[7] == "user" else None,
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
            # 准入正文和游标已在本事务内核验。只从实际更新行取回领取字段。
            claimed = connection.execute(
                "UPDATE execution_queue SET phase='claimed',claim_owner=?,claim_generation=1,updated_at=? "
                "WHERE checkpoint_ns='' AND job_id=? AND phase='queued' "
                "RETURNING phase,claim_owner,claim_generation,updated_at",
                (claim_owner, utc_now_text(), binding.job_id),
            ).fetchone()
            if claimed is None:
                raise QueueOrderConflictError("Composer 新执行未能领取原队首")
            claimed = replace(record, phase=claimed[0], claim_owner=claimed[1],
                              claim_generation=claimed[2], updated_at=claimed[3])
            # 创建事件与运行态取自同一领取版本，不在提交后再打开快照拼装。
            root = self._accepted_root(connection, claimed.cursor.admission, "")
            revision = self._read_queue_revision(connection)
            self.commit_execution(connection, session_id, thread_id)
        if head[7] == "collaboration" and self.on_collaboration_settled is not None:
            self.on_collaboration_settled(session_id, (operation_id,))
        return claimed, root, revision
