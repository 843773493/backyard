"""Thread 执行队列引用与原 admission 共用唯一 rollout 事务。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import AbstractContextManager, ExitStack, nullcontext
from dataclasses import asdict
from datetime import datetime
from typing import TYPE_CHECKING, cast

from app.core.identifier import create_prefixed_id
from app.core.sqlite_state import utc_now_text
from app.domain.itemized.execution_admission import (
    ExecutionAdmission,
    InternalExecutionIntent,
    TurnExecutionIdentity,
    TurnExecutionInterrupt,
)
from app.domain.itemized.execution_queue import (
    ComposerPendingRecord,
    ComposerQueuePage,
    ExecutionCompletion,
    ExecutionCompletionPage,
    ExecutionQueueDispatch,
    ExecutionQueueInput,
    ExecutionQueuePause,
    ExecutionQueueRecord,
    ExecutionQueueSnapshot,
    ExecutionQueueStart,
    QueueOrderConflictError,
    TurnExecutionState,
)
from app.domain.itemized.hashing import sha256_jcs
from app.domain.model_plan import ExecutionModelPlanBinding
from app.domain.persistent_task_storage import normalize_task_trigger
from app.domain.session_stop import ThreadInterruptBinding
from app.schemas.internal_v2.pending_request import (
    PendingRequestSummaryDTO,
    PendingRequestSummaryListDTO,
)
from app.services.infrastructure.rollout_context.execution.terminal_helpers import (
    has_execution_preparation,
    read_terminal_result,
)
from app.services.infrastructure.rollout_context.storage.catalog.turn_coordinates import (
    add_turn_coordinate,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
    RolloutReadSnapshot,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text,
)

# 用户输入先于内部完成通知，后台任务最后；沿用原冻结输入，不新增优先级账本。
# 负位置只由显式继续分配，保证恢复原执行先于保留输入。活动执行始终不被抢占。
_QUEUE_ORDER = (
    "CASE phase WHEN 'queued' THEN 1 ELSE 0 END,"
    "CASE WHEN queue_position<0 THEN -1 WHEN priority=1 THEN 2 "
    "WHEN (composer_operation_id IS NOT NULL AND result_batch IS NULL) "
    "OR EXISTS (SELECT 1 FROM executions e WHERE e.execution_id=execution_queue.execution_id "
    "AND e.accepted_ingress_id IS NOT NULL AND e.resumed_from_execution_id IS NULL) THEN 0 ELSE 1 END,"
    "queue_position,admission_commit_id"
)
# 历史库只用于只读预检或迁移，调度使用当前引导顺序。
_UNIFIED_QUEUE_ORDER = (
    "dispatch_phase,dispatch_steering,dispatch_steering_order,queue_position,admission_commit_id"
)
_QUEUE_ORDER_WITHOUT_RESULT_BATCHES = _QUEUE_ORDER.replace(" AND result_batch IS NULL", "")
_ORDINARY_WAITING = "checkpoint_ns=? AND phase='queued' AND dispatch_steering=1"

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )


def queue_order(version: int | None) -> str:
    """按原库结构读取稳定队列顺序，不为摘要触发历史升级。"""
    if version is None:
        return _UNIFIED_QUEUE_ORDER
    return _QUEUE_ORDER_WITHOUT_RESULT_BATCHES if version < 82 else _QUEUE_ORDER


class RolloutExecutionQueueMixin:
    _storage: RolloutStorage
    queue_claim_admission: Callable[[ExecutionQueueRecord], AbstractContextManager[bool]] | None = None

    @staticmethod
    def _insert_ordinary_position(connection: sqlite3.Connection, checkpoint_ns: str, priority: int) -> int:
        """把新项插在最后一个同级或更高优先项后，保持已有待发项的相对顺序。"""
        row = connection.execute(
            f"SELECT queue_position FROM execution_queue WHERE {_ORDINARY_WAITING} AND dispatch_class<=? "
            "ORDER BY queue_position DESC LIMIT 1", (checkpoint_ns, priority),
        ).fetchone()
        position = row[0] + 1 if row is not None else 1
        connection.execute(
            f"UPDATE execution_queue SET queue_position=queue_position+1 WHERE {_ORDINARY_WAITING} AND queue_position>=?",
            (checkpoint_ns, position),
        )
        return position

    def execution_queue_blocks_idle(self, session_id: str, thread_id: str) -> bool:
        """只读原推进门及部分索引中的未结算项，包含尚未领取的输入。"""
        try:
            with self._storage.read_connection(session_id, thread_id, stable_metadata=True) as connection:
                return bool(connection.execute(
                    "SELECT EXISTS(SELECT 1 FROM execution_queue_pause WHERE checkpoint_ns='') "
                    "OR EXISTS(SELECT 1 FROM execution_queue WHERE checkpoint_ns='' AND phase<>'terminal')",
                ).fetchone()[0])
        except RolloutNotMaterializedError:
            return False

    def thread_has_pending_execution_work(self, session_id: str, thread_id: str) -> bool:
        """以稳定元数据快照读取未终结队列、composer 接收和 runtime wakeup。"""
        try:
            with self._storage.read_connection(session_id, thread_id, stable_metadata=True) as connection:
                return bool(connection.execute(
                    "SELECT EXISTS(SELECT 1 FROM execution_queue "
                    "WHERE checkpoint_ns='' AND phase<>'terminal') "
                    "OR EXISTS(SELECT 1 FROM runtime_execution_wakeups w "
                    "WHERE w.session_id=? AND w.thread_id=? AND (w.state='pending' OR EXISTS("
                    "SELECT 1 FROM executions e WHERE e.execution_id=w.execution_id AND e.outcome='unknown'))) ",
                    (session_id, thread_id),
                ).fetchone()[0])
        except RolloutNotMaterializedError:
            return False

    def execution_queue_activity(self, session_id: str, thread_id: str, *, limit: int) -> dict[str, object]:
        """只投影活动记录；不加载冻结输入、不打开 rollout JSONL。"""
        try:
            with self._storage.read_connection(session_id, thread_id, stable_metadata=True) as connection:
                version = self._storage._deferred_rollout_version(connection)
                order = queue_order(version)
                active = connection.execute(
                    "SELECT q.job_id,q.execution_id,q.phase,e.turn_id,a.task_trigger,w.source_id "
                    "FROM execution_queue q JOIN executions e USING(execution_id) "
                    "LEFT JOIN turn_acceptances a USING(session_id,thread_id,turn_id) "
                    "LEFT JOIN runtime_execution_wakeups w ON w.job_id=q.job_id "
                    "WHERE q.checkpoint_ns='' AND q.phase IN ('claimed','started')",
                ).fetchone()
                pause = self._read_queue_pause(connection, session_id, thread_id, "")
                steering_pending = "execution_queue.steering_commit_id IS NOT NULL" if version is None else "0"
                rows = connection.execute(
                    "SELECT execution_queue.job_id,execution_queue.execution_id,e.turn_id,execution_queue.queue_dispatch_policy,"
                    f"a.task_trigger,w.source_id,execution_queue.composer_message_id,{steering_pending} "
                    "FROM execution_queue LEFT JOIN executions e USING(execution_id) "
                    "LEFT JOIN turn_acceptances a USING(session_id,thread_id,turn_id) "
                    "LEFT JOIN runtime_execution_wakeups w ON w.job_id=execution_queue.job_id "
                    "WHERE execution_queue.checkpoint_ns='' AND execution_queue.phase<>'terminal' "
                    "AND execution_queue.phase='queued' "
                    f"ORDER BY {order} LIMIT ?", (limit + 1,),
                ).fetchall()
                current = None
                if active is not None:
                    job_id, execution_id, phase, turn_id, trigger, source_id = active
                    current = {
                        "job_id": job_id, "execution_id": execution_id, "phase": phase, "turn_id": turn_id,
                        "source": normalize_task_trigger(trigger), "source_id": source_id,
                    }
                queue = [
                    {"job_id": job, "execution_id": execution, "turn_id": turn,
                     "source": normalize_task_trigger(trigger), "source_id": source_id,
                     **({"message_id": message_id} if message_id is not None else {}),
                     "queue_dispatch_policy": policy,
                     "pending_steering": bool(steering),
                     "waiting_for": "paused" if pause is not None else
                     "steering_boundary" if steering else "active_execution" if active is not None else
                     "earlier_queue_item" if index else "dispatch_gate"}
                    for index, (job, execution, turn, policy, trigger, source_id, message_id, steering) in enumerate(rows[:limit])
                ]
                return {"revision": self._read_queue_revision(connection), "execution": current,
                        "paused": pause is not None,
                        "queue": queue, "queue_truncated": len(rows) > limit}
        except RolloutNotMaterializedError:
            return {"revision": 0, "execution": None, "paused": False,
                    "queue": [], "queue_truncated": False}

    def execution_queue_phase(self, session_id: str, thread_id: str, job_id: str) -> str:
        with self._storage.read_connection(session_id, thread_id, stable_metadata=True) as connection:
            row = connection.execute(
                "SELECT phase FROM execution_queue WHERE checkpoint_ns='' AND job_id=?", (job_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"执行队列引用不存在: job_id={job_id}")
        return row[0]

    @staticmethod
    def _previous_dispatch(connection: sqlite3.Connection, checkpoint_ns: str) -> tuple[str, str | None] | None:
        return connection.execute(
            "SELECT q.execution_id,e.turn_id FROM execution_queue q INDEXED BY execution_queue_dispatch_order "
            "JOIN executions e USING(execution_id) "
            "WHERE q.checkpoint_ns=? AND q.dispatch_order IS NOT NULL ORDER BY q.dispatch_order DESC LIMIT 1",
            (checkpoint_ns,),
        ).fetchone()

    def turn_execution_states(
        self, session_id: str, thread_id: str, turn_ids: Collection[str],
    ) -> dict[str, TurnExecutionState]:
        """按 Turn 索引读取最近一次执行和暂停意图，不读取队列输入。"""
        with self._storage.read_connection(session_id, thread_id, stable_metadata=True) as connection:
            return {
                turn_id: TurnExecutionState(*row)
                for turn_id in turn_ids
                if (row := connection.execute(
                    "SELECT e.job_id,e.execution_id,q.phase,e.outcome,p.execution_id,p.pause_id "
                    "FROM turn_records t JOIN executions e "
                    "ON e.execution_id=COALESCE(t.last_execution_id,t.initial_execution_id) "
                    "JOIN execution_queue q ON q.execution_id=e.execution_id AND q.checkpoint_ns='' "
                    "LEFT JOIN execution_queue_pause p ON p.checkpoint_ns=q.checkpoint_ns "
                    "AND p.execution_id IN (e.execution_id,e.resumed_from_execution_id) "
                    "WHERE t.session_id=? AND t.thread_id=? AND t.turn_id=?",
                    (session_id, thread_id, turn_id),
                ).fetchone()) is not None
            }

    def execution_queue_input(self, session_id: str, thread_id: str, execution_id: str) -> ExecutionQueueInput:
        """外部结果沿用实际来源执行冻结的路由。"""
        with self._storage.read_connection(session_id, thread_id) as connection:
            row = connection.execute(
                "SELECT job_id FROM executions WHERE session_id=? AND thread_id=? AND execution_id=?",
                (session_id, thread_id, execution_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"缺少原来源执行: {execution_id}")
            return self._execution_queue_record(connection, session_id, thread_id, "", row[0]).input

    def execution_completions(self, session_id: str, thread_id: str, *,
                              after_commit_id: int | None, limit: int = 100) -> ExecutionCompletionPage:
        """以原终态提交顺序增量读取；None只取得新订阅的起点。"""
        if limit < 1 or (after_commit_id is not None and after_commit_id < 0):
            raise ValueError("执行终态游标及页大小非法")
        try:
            with self._storage.read_connection(session_id, thread_id, stable_metadata=True) as connection:
                upper = connection.execute("SELECT COALESCE(MAX(commit_id),0) FROM storage_commits WHERE status='committed'").fetchone()[0]
                if after_commit_id is None or after_commit_id == upper:
                    return ExecutionCompletionPage((), upper)
                if after_commit_id > upper:
                    raise RuntimeError("执行终态来源游标超过原owner历史，拒绝重置")
                # 沿 commit 主键截取增量；两种归属分别用 execution/turn 索引定位，避免 OR 关联全部历史。
                # 先限制首次结束页，再逐个定位最新修正；不展开页外执行，也不重复投递旧执行。
                rows = connection.execute(
                    "WITH page AS MATERIALIZED (SELECT c.commit_id AS first_commit_id,e.execution_id,e.job_id,e.execution_origin,e.turn_id "
                    "FROM storage_commits c NOT INDEXED CROSS JOIN executions e ON e.execution_id IN ("
                    "SELECT execution_id FROM executions WHERE execution_id=c.subject_id AND execution_origin='internal' "
                    "UNION ALL SELECT execution_id FROM executions WHERE turn_id=c.subject_id AND execution_origin='turn' "
                    "AND c.idempotency_key IN ('terminal:'||turn_id||':'||execution_id||':'||c.outcome,"
                    "'execution-lost:'||turn_id||':'||execution_id)) "
                    "WHERE c.commit_id>? AND c.status='committed' AND c.commit_kind='terminal_convergence' "
                    "AND e.session_id=? AND e.thread_id=? AND NOT EXISTS (SELECT 1 FROM storage_commits previous "
                    "WHERE previous.commit_kind='terminal_convergence' AND previous.status='committed' "
                    "AND previous.subject_id=CASE e.execution_origin WHEN 'internal' THEN e.execution_id ELSE e.turn_id END "
                    "AND previous.commit_id<c.commit_id AND (e.execution_origin='internal' OR previous.idempotency_key IN "
                    "('terminal:'||e.turn_id||':'||e.execution_id||':'||previous.outcome,'execution-lost:'||e.turn_id||':'||e.execution_id))) "
                    "ORDER BY c.commit_id LIMIT ?) "
                    "SELECT c.commit_id,t.execution_id,t.job_id,c.outcome,json_extract(q.input_json,'$.request_id'),t.first_commit_id "
                    "FROM page t JOIN storage_commits c ON c.commit_id=(SELECT MAX(latest.commit_id) FROM storage_commits latest "
                    "WHERE latest.commit_kind='terminal_convergence' AND latest.status='committed' "
                    "AND latest.subject_id=CASE t.execution_origin WHEN 'internal' THEN t.execution_id ELSE t.turn_id END "
                    "AND (t.execution_origin='internal' OR latest.idempotency_key IN "
                    "('terminal:'||t.turn_id||':'||t.execution_id||':'||latest.outcome,'execution-lost:'||t.turn_id||':'||t.execution_id))) "
                    "LEFT JOIN execution_queue q ON q.execution_id=t.execution_id AND q.checkpoint_ns='' "
                    "WHERE c.commit_id<=? ORDER BY t.first_commit_id",
                    (after_commit_id, session_id, thread_id, limit, upper),
                ).fetchall()
                records = tuple(ExecutionCompletion(*row) for row in rows)
                return ExecutionCompletionPage(records, records[-1].cursor_commit_id if len(rows) == limit else upper)
        except RolloutNotMaterializedError:
            if after_commit_id not in {None, 0}:
                raise RuntimeError("已订阅的执行终态来源历史缺失，拒绝重置") from None
            return ExecutionCompletionPage((), 0)

    def publish_execution_queue_input(
        self, connection: sqlite3.Connection, admission: ExecutionAdmission,
        queue_input: ExecutionQueueInput, *, checkpoint_ns: str,
    ) -> ExecutionQueueRecord:
        """只接受原 admission writer 的活动事务；同 identity 不同调度输入拒绝。"""
        if not connection.in_transaction:
            raise RuntimeError("执行队列输入必须与 admission 同事务发布")
        if queue_input.queue_dispatch_policy != "after_execution":
            raise ValueError("执行队列仅受理普通投递")
        self._validate_execution_queue_input(connection, admission, queue_input)
        cursor = self.execution_admission_cursor(admission, connection=connection, checkpoint_ns=checkpoint_ns)
        payload = asdict(queue_input)
        # 旧队列的准入 hash 不因新增可选因果引用而变化。
        if queue_input.dispatch_prerequisite is None:
            del payload["dispatch_prerequisite"]
        digest = sha256_jcs(payload)
        if isinstance(queue_input.execution_binding, TurnExecutionIdentity):
            del payload["execution_binding"]
        frozen_input = canonical_json_text(payload)
        row = connection.execute(
            "SELECT input_hash FROM execution_queue WHERE checkpoint_ns=? AND job_id=?",
            (checkpoint_ns, admission.job_id),
        ).fetchone()
        if row is not None:
            if row != (digest,):
                raise ValueError(f"执行队列输入冲突: job_id={admission.job_id}")
        else:
            promoted = connection.execute(
                "UPDATE execution_queue SET job_id=?,execution_id=?,admission_commit_id=?,input_json=?,input_hash=?,"
                "queue_dispatch_policy=?,composer_result='opened',updated_at=? "
                "WHERE checkpoint_ns=? AND composer_operation_id=? AND composer_submission_hash=? "
                "AND composer_message_id=? AND composer_result IS NULL AND phase='queued' RETURNING composer_received_commit_id",
                (admission.job_id, admission.execution_id, cursor.commit_id, frozen_input, digest,
                 queue_input.queue_dispatch_policy, utc_now_text(), checkpoint_ns,
                 admission.admission_idempotency_key, queue_input.submission_hash, queue_input.message_id),
            ).fetchone()
            if promoted is not None:
                connection.execute("DELETE FROM composer_input_payloads WHERE received_commit_id=?", promoted)
                return self._execution_queue_record(connection, admission.session_id, admission.thread_id, checkpoint_ns, admission.job_id)
            outcome, admitted_user = connection.execute(
                "SELECT outcome,accepted_ingress_id IS NOT NULL AND resumed_from_execution_id IS NULL "
                "FROM executions WHERE execution_id=?", (admission.execution_id,),
            ).fetchone()
            idle_eligible = (
                connection.execute(
                    "SELECT 1 FROM execution_queue WHERE checkpoint_ns=? AND phase<>'terminal' LIMIT 1",
                    (checkpoint_ns,),
                ).fetchone() is None
                and self._read_queue_pause(connection, admission.session_id, admission.thread_id, checkpoint_ns) is None
            )
            position = cursor.commit_id
            if outcome == "unknown":
                priority = 2 if queue_input.background else (0 if admitted_user else 1)
                position = self._insert_ordinary_position(connection, checkpoint_ns, priority)
            connection.execute(
                "INSERT INTO execution_queue(checkpoint_ns,job_id,execution_id,admission_commit_id,input_json,input_hash,"
                "queue_dispatch_policy,phase,created_at,updated_at,queue_position,priority,idle_eligible,admitted_user) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (checkpoint_ns, admission.job_id, admission.execution_id, cursor.commit_id,
                 frozen_input, digest, queue_input.queue_dispatch_policy,
                 "queued" if outcome == "unknown" else "terminal", queue_input.created_at, queue_input.created_at,
                 position, int(queue_input.background), int(idle_eligible), admitted_user),
            )
        return self._execution_queue_record(connection, admission.session_id, admission.thread_id, checkpoint_ns, admission.job_id)

    def _validate_execution_queue_input(self, connection: sqlite3.Connection, admission: ExecutionAdmission, queue_input: ExecutionQueueInput) -> None:
        binding = queue_input.execution_binding
        if binding.admission_idempotency_key != admission.admission_idempotency_key:
            raise ValueError("队列输入与 admission key 不一致")
        if isinstance(binding, TurnExecutionIdentity):
            root = connection.execute(
                "SELECT message.message_id FROM turn_records turn JOIN turns projection ON projection.turn_id=turn.turn_id "
                "JOIN messages message ON message.message_sequence=projection.user_message_sequence "
                "WHERE turn.session_id=? AND turn.thread_id=? AND turn.turn_id=?",
                (admission.session_id, admission.thread_id, admission.turn_id),
            ).fetchone()
            if (admission.execution_origin, admission.job_id, admission.turn_id) != (
                "turn", binding.job_id, binding.turn_id,
            ) or root != (queue_input.message_id,):
                raise ValueError("队列输入与任务根 identity 不一致")
        elif isinstance(binding, InternalExecutionIntent):
            if admission.execution_origin != "internal" or binding.execution_id != admission.execution_id:
                raise ValueError("队列输入与 internal admission identity 不一致")
            # 以原准入事实隔离派生请求，不能仅相信调用方换掉 reference 后的 binding。
            kind = connection.execute(
                "SELECT json_extract(metadata_json,'$.request_input.kind') FROM storage_commits "
                "WHERE commit_kind='execution_admission' AND subject_id=? AND idempotency_key=?",
                (admission.execution_id, f"internal-admission:{admission.admission_idempotency_key}"),
            ).fetchone()
            if kind == ("derived_reference",):
                raise ValueError("摘要派生 execution 不得进入普通 Agent Job 队列")

    def _execution_queue_record(
        self, connection: sqlite3.Connection, session_id: str, thread_id: str,
        checkpoint_ns: str, job_id: str,
    ) -> ExecutionQueueRecord:
        row = connection.execute(
            "SELECT execution_id,admission_commit_id,input_json,input_hash,queue_dispatch_policy,phase,"
            "claim_owner,claim_generation,updated_at,(SELECT outcome FROM executions WHERE execution_id=execution_queue.execution_id),queue_position,priority,idle_eligible,"
            "(SELECT MIN(attempt.started_at) FROM executions execution JOIN executions attempt "
            "ON attempt.session_id=execution.session_id AND attempt.thread_id=execution.thread_id AND attempt.turn_id=execution.turn_id "
            "WHERE execution.execution_id=execution_queue.execution_id),"
            "(SELECT acceptance.task_trigger FROM executions execution "
            "JOIN turn_acceptances acceptance USING(session_id,thread_id,turn_id) "
            "WHERE execution.execution_id=execution_queue.execution_id),"
            "(SELECT accepted_ingress_id IS NOT NULL AND resumed_from_execution_id IS NULL "
            "FROM executions WHERE execution_id=execution_queue.execution_id),composer_operation_id,composer_source "
            "FROM execution_queue WHERE checkpoint_ns=? AND job_id=?",
            (checkpoint_ns, job_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"执行队列引用不存在: job_id={job_id}")
        admission = self._read_execution_admission_connection(
            connection, session_id=session_id, thread_id=thread_id, execution_id=row[0], checkpoint_ns=checkpoint_ns,
        )
        # TODO：旧开发版仅保留历史读取；待退役其 rollout 格式后移除这个切换检查。
        if admission.turn_id is None and row[5] != "terminal" and connection.execute(
            "SELECT 1 FROM runtime_execution_wakeups WHERE admission_idempotency_key=?",
            (admission.admission_idempotency_key,),
        ).fetchone() is not None:
            raise RuntimeError(
                "旧无 Turn 运行时任务须在旧 runtime 结算后再升级: "
                f"session_id={session_id}, thread_id={thread_id}, job_id={job_id}"
            )
        cursor = self.execution_admission_cursor(admission, connection=connection, checkpoint_ns=checkpoint_ns)
        payload = json.loads(row[2])
        if admission.execution_origin == "turn":
            payload["execution_binding"] = asdict(TurnExecutionIdentity(
                admission.job_id, admission.turn_id, admission.admission_idempotency_key,
            ))
        if row[1] != cursor.commit_id or sha256_jcs(payload) != row[3]:
            raise RuntimeError(f"执行队列输入与准入游标/hash 不一致: job_id={job_id}")
        queue_input = ExecutionQueueInput.from_frozen_record(payload)
        self._validate_execution_queue_input(connection, admission, queue_input)
        if admission.job_id != job_id:
            raise RuntimeError("执行队列与 admission Job identity 不一致")
        return ExecutionQueueRecord(
            cursor, queue_input, row[4], row[5], row[6], row[7], row[8], row[9], bool(row[12]),
            row[10], row[11], row[13], normalize_task_trigger(row[14]), row[11] == 0 and bool(row[15]),
            composer_operation_id=row[16], composer_source=row[17],
        )

    def execution_queue_revision(self, session_id: str, thread_id: str) -> int:
        """版本通知只读原事务递增的计数，不物化或校验未消费的队列输入。"""
        try:
            with self._storage.read_connection(session_id, thread_id, stable_metadata=True) as connection:
                return self._read_queue_revision(connection)
        except RolloutNotMaterializedError:
            return 0

    def execution_queue_job_summary(
        self, session_id: str, thread_id: str, *, limit: int,
    ) -> PendingRequestSummaryListDTO:
        """历史启动只需要活动 Job 和有界已绑定待发引用，不读取冻结输入。"""
        try:
            with self._storage.read_connection(session_id, thread_id) as connection:
                active = connection.execute(
                    "SELECT job_id FROM execution_queue WHERE checkpoint_ns='' AND phase IN ('claimed','started')",
                ).fetchone()
                count = connection.execute(
                    "SELECT count(*) FROM execution_queue WHERE checkpoint_ns='' AND phase='queued' AND job_id IS NOT NULL",
                ).fetchone()[0]
                entries = connection.execute(
                    "SELECT job_id,json_extract(input_json,'$.message_id'),admission_commit_id,queue_dispatch_policy,updated_at "
                    "FROM execution_queue WHERE checkpoint_ns='' AND phase<>'terminal' AND dispatch_phase=1 AND job_id IS NOT NULL "
                    f"ORDER BY {_UNIFIED_QUEUE_ORDER} LIMIT ?", (limit,),
                )
                return PendingRequestSummaryListDTO(
                    session_id=session_id, thread_id=thread_id, active_job_id=active[0] if active else None,
                    requests=[PendingRequestSummaryDTO(
                        job_id=job_id, message_id=message_id, thread_id=thread_id, enqueue_sequence=commit,
                        queue_dispatch_policy=policy, status="queued", updated_at=datetime.fromisoformat(updated_at),
                    ) for job_id, message_id, commit, policy, updated_at in entries],
                    request_count=count, snapshot_version=self._read_queue_revision(connection), truncated=count > limit,
                )
        except RolloutNotMaterializedError:
            return PendingRequestSummaryListDTO(session_id=session_id, thread_id=thread_id, request_count=0)

    def execution_queue_snapshot(
        self, session_id: str, thread_id: str, *, checkpoint_ns: str = "", validate_inputs: bool = False,
        include_composer_payloads: bool = False,
    ) -> ExecutionQueueSnapshot:
        """运行编排在同一快照校验冻结输入；历史和迁移可独立读取未导入投影。"""
        try:
            for stable_metadata in (True, False):
                with self._storage.read_connection(
                    session_id, thread_id, checkpoint_ns, stable_metadata=stable_metadata,
                ) as connection:
                    version = self._storage._deferred_rollout_version(connection) if stable_metadata else None
                    if version is not None and connection.execute(
                        "SELECT 1 FROM execution_queue WHERE checkpoint_ns=? AND phase<>'terminal' LIMIT 1",
                        (checkpoint_ns,),
                    ).fetchone() is not None:
                        # 只有真实待执行输入才需要当前载荷合同，先归还共享锁。
                        continue
                    if validate_inputs:
                        self._validate_snapshot_inputs(connection, session_id, thread_id, checkpoint_ns)
                    if version is not None:
                        return ExecutionQueueSnapshot(
                            (), self._read_queue_revision(connection),
                            self._read_queue_pause(connection, session_id, thread_id, checkpoint_ns),
                        )
                    return self._read_queue_snapshot(
                        connection, session_id, thread_id, checkpoint_ns, include_composer_payloads=include_composer_payloads,
                    )
        except RolloutNotMaterializedError:
            return ExecutionQueueSnapshot((), 0)
        raise RuntimeError("未能打开当前执行队列快照")

    @staticmethod
    def _validate_snapshot_inputs(
        connection: sqlite3.Connection, session_id: str, thread_id: str, checkpoint_ns: str,
    ) -> None:
        # 派生执行由后台任务调度，不属于普通队列；通知和 seed 执行仍须有冻结输入。
        missing = connection.execute(
            "SELECT execution.job_id FROM executions execution LEFT JOIN execution_queue queued "
            "ON queued.execution_id=execution.execution_id AND queued.checkpoint_ns=? "
            "WHERE execution.session_id=? AND execution.thread_id=? AND execution.outcome='unknown' "
            "AND queued.execution_id IS NULL AND NOT EXISTS ("
            "SELECT 1 FROM storage_commits admission WHERE execution.execution_origin='internal' "
            "AND admission.commit_kind='execution_admission' AND admission.subject_id=execution.execution_id "
            "AND admission.idempotency_key='internal-admission:'||execution.admission_idempotency_key "
            "AND json_extract(admission.metadata_json,'$.request_input.kind')='derived_reference') LIMIT 1",
            (checkpoint_ns, session_id, thread_id),
        ).fetchone()
        if missing is not None:
            raise RuntimeError(
                "执行缺少冻结队列输入；旧 active 须在旧 runtime 结算后再升级，不能从 Trace 猜测重建: "
                f"session_id={session_id}, thread_id={thread_id}, job_id={missing[0]}"
            )

    @staticmethod
    def _read_queue_revision(connection: sqlite3.Connection) -> int:
        row = connection.execute("SELECT revision FROM execution_queue_revision WHERE singleton_id=1").fetchone()
        if row is None:
            raise RuntimeError("执行队列 revision 缺失")
        return row[0]

    def _read_queue_snapshot(self, connection: sqlite3.Connection, session_id: str, thread_id: str,
                             checkpoint_ns: str, *, include_composer_payloads: bool = False) -> ExecutionQueueSnapshot:
        pause = self._read_queue_pause(connection, session_id, thread_id, checkpoint_ns)
        entries = tuple(self._project_queue_rows(
            connection, session_id, thread_id, checkpoint_ns,
            connection.execute(
                "SELECT job_id,result_batch IS NOT NULL,steering_commit_id IS NOT NULL,composer_source,"
                "composer_operation_id,composer_message_id,composer_received_commit_id,"
                "queue_dispatch_policy,created_at,updated_at,admission_commit_id "
                "FROM execution_queue WHERE checkpoint_ns=? AND phase<>'terminal' "
                f"ORDER BY {_UNIFIED_QUEUE_ORDER}", (checkpoint_ns,),
            ),
            pause=pause, include_composer_payloads=include_composer_payloads,
        ))
        recoverable = (
            tuple(self._recoverable_inputs(connection, session_id, thread_id))
            if include_composer_payloads and checkpoint_ns == "" else ()
        )
        return ExecutionQueueSnapshot(entries, self._read_queue_revision(connection), pause, recoverable)

    def _project_queue_rows(
        self, connection: sqlite3.Connection, session_id: str, thread_id: str, checkpoint_ns: str,
        rows: Iterable[tuple], *, pause: ExecutionQueuePause | None, include_composer_payloads: bool,
    ) -> Iterator[ExecutionQueueRecord | ComposerPendingRecord]:
        with ExitStack() as observation:
            eligible = None
            for job_id, background_result, pending_steering, source, *input_columns in rows:
                composer = input_columns[:-1]
                if job_id is not None:
                    yield self._execution_queue_record(connection, session_id, thread_id, checkpoint_ns, job_id)
                    continue
                frozen = self._composer_input(connection, composer[2]) if include_composer_payloads else None
                steerable = False
                if source != "user" and not pending_steering and pause is None and frozen is not None:
                    assert isinstance(frozen.payload, dict)
                    if source == "collaboration":
                        if eligible is None:
                            eligible = self._collaboration_eligibility(observation, session_id, thread_id)
                        steerable = eligible(frozen.payload["source_id"], True) is True
                    else:
                        steerable = self._background_result_is_current(session_id, thread_id, frozen) is True
                yield ComposerPendingRecord(
                    session_id, thread_id, *composer, source=source, projection_input=frozen,
                    background_result=bool(background_result), pending_steering=bool(pending_steering),
                    source_steerable=steerable,
                )

    def _recoverable_inputs(
        self, connection: sqlite3.Connection, session_id: str, thread_id: str,
    ) -> Iterator[ComposerPendingRecord]:
        for row in connection.execute(
            "SELECT composer_operation_id,composer_message_id,composer_received_commit_id,"
            "queue_dispatch_policy,created_at,updated_at FROM execution_queue INDEXED BY execution_queue_stopped_steering "
            "WHERE checkpoint_ns='' AND steering_stopped_by IS NOT NULL AND composer_source='user' "
            "AND EXISTS(SELECT 1 FROM composer_input_payloads WHERE received_commit_id=composer_received_commit_id) "
            "ORDER BY steering_stopped_by DESC,steering_commit_id DESC LIMIT 32",
        ):
            yield ComposerPendingRecord(
                session_id, thread_id, *row,
                projection_input=self._composer_input(connection, row[2]), steering_not_applied=True,
            )

    def composer_queue_page(
        self, session_id: str, thread_id: str, *, limit: int, after_commit: int | None = None,
        expected_revision: int | None = None,
    ) -> ComposerQueuePage:
        """按原调度索引续读，只为当前页解冻消息正文。"""
        if not 1 <= limit <= 32:
            raise ValueError("待发队列 limit 必须在 1..32 范围内")
        try:
            with self._storage.read_connection(session_id, thread_id) as connection:
                self._validate_snapshot_inputs(connection, session_id, thread_id, "")
                revision = self._read_queue_revision(connection)
                if expected_revision is not None and revision != expected_revision:
                    raise QueueOrderConflictError("待发页已过期")
                if after_commit is not None and expected_revision is None:
                    raise ValueError("待发续页必须携带原队列版本")
                pause = self._read_queue_pause(connection, session_id, thread_id, "")
                active = connection.execute(
                    "SELECT job_id FROM execution_queue WHERE checkpoint_ns='' AND phase IN ('claimed','started')",
                ).fetchone()
                rows = self._composer_page_rows(connection, after_commit=after_commit, limit=limit + 1)
                count = connection.execute(
                    "SELECT count(*) FROM execution_queue WHERE checkpoint_ns='' AND phase<>'terminal' AND dispatch_phase=1",
                ).fetchone()[0]
                entries = tuple(self._project_queue_rows(
                    connection, session_id, thread_id, "", rows[:limit], pause=pause, include_composer_payloads=True,
                ))
                recoverable = tuple(self._recoverable_inputs(connection, session_id, thread_id)) if after_commit is None else ()
                return ComposerQueuePage(
                    ExecutionQueueSnapshot(entries, revision, pause, recoverable), active[0] if active is not None else None,
                    count, rows[limit - 1][-1] if len(rows) > limit else None,
                )
        except RolloutNotMaterializedError:
            if after_commit is not None:
                raise QueueOrderConflictError("原续页所在的队列已不存在") from None
            return ComposerQueuePage(ExecutionQueueSnapshot((), 0), None, 0, None)

    @staticmethod
    def _composer_page_rows(
        connection: sqlite3.Connection, *, after_commit: int | None, limit: int,
    ) -> list[tuple]:
        # 在每个调度组内按现有索引的下一段定位。空的引导排序值用 IS 匹配。
        first_class = -1
        tail = None
        if after_commit is not None:
            tail = connection.execute(
                "SELECT dispatch_steering,dispatch_steering_order,queue_position FROM execution_queue "
                "WHERE checkpoint_ns='' AND admission_commit_id=? AND phase='queued'", (after_commit,),
            ).fetchone()
            if tail is None:
                raise QueueOrderConflictError("待发续页位置已不存在")
            first_class = tail[0]
        rows = []
        for dispatch_class in range(first_class, 3):
            predicate = ""
            args = [dispatch_class]
            if tail is not None and dispatch_class == first_class:
                if tail[1] is None:
                    predicate = "AND dispatch_steering_order IS NULL AND (queue_position,admission_commit_id)>(?,?) "
                    args.extend((tail[2], after_commit))
                else:
                    predicate = "AND dispatch_steering_order>? "
                    args.append(tail[1])
            rows.extend(connection.execute(
                "SELECT job_id,result_batch IS NOT NULL,steering_commit_id IS NOT NULL,composer_source,"
                "composer_operation_id,composer_message_id,composer_received_commit_id,queue_dispatch_policy,created_at,"
                "updated_at,admission_commit_id FROM execution_queue WHERE checkpoint_ns='' AND phase<>'terminal' "
                "AND dispatch_phase=1 AND dispatch_steering=? "
                f"{predicate}ORDER BY dispatch_steering_order,queue_position,admission_commit_id LIMIT ?",
                (*args, limit - len(rows)),
            ).fetchall())
            if len(rows) == limit:
                break
        return rows

    def execution_queue_source_page(
        self, session_id: str, thread_id: str, source_owner: str, *, after: int, limit: int,
    ) -> tuple[tuple[int, ExecutionQueueRecord | ComposerPendingRecord], ...]:
        """凭原队列的来源身份选中待结算项，普通输入只参与索引筛选。"""
        try:
            with self._storage.read_connection(session_id, thread_id) as connection:
                return tuple(
                    (commit_id, self._execution_queue_record(connection, session_id, thread_id, "", job_id)
                     if job_id is not None else ComposerPendingRecord(
                         session_id, thread_id, *composer, background_result=True,
                     ))
                    for commit_id, job_id, *composer in connection.execute(
                        "SELECT q.admission_commit_id,q.job_id,q.composer_operation_id,q.composer_message_id,"
                        "q.composer_received_commit_id,q.queue_dispatch_policy,q.created_at,q.updated_at "
                        "FROM execution_queue q LEFT JOIN composer_input_payloads p "
                        "ON q.composer_received_commit_id=p.received_commit_id AND q.result_batch IS NOT NULL "
                        "WHERE q.checkpoint_ns='' AND q.phase<>'terminal' AND q.admission_commit_id>? "
                        "AND (json_extract(q.input_json,'$.dispatch_prerequisite.owner')=? "
                        "OR json_extract(p.payload_json,'$.required_source_revision[1]')=?) "
                        "ORDER BY q.admission_commit_id LIMIT ?", (after, source_owner, source_owner, limit),
                    )
                )
        except RolloutNotMaterializedError:
            return ()

    def execution_queue_dispatch(self, session_id: str, thread_id: str, job_id: str) -> ExecutionQueueDispatch:
        """只消费已核验准入的可变状态、当前队列位置和同一事务的 revision。"""
        with self._storage.read_connection(session_id, thread_id, stable_metadata=True) as connection:
            target = connection.execute(
                "SELECT q.phase,e.outcome,q.queue_dispatch_policy FROM execution_queue q JOIN executions e "
                "ON e.execution_id=q.execution_id WHERE q.checkpoint_ns='' AND q.job_id=?",
                (job_id,),
            ).fetchone()
            if target is None:
                raise KeyError(f"执行队列引用不存在: job_id={job_id}")
            version = self._storage._deferred_rollout_version(connection)
            order = queue_order(version)
            rows = connection.execute(
                "SELECT job_id,phase FROM execution_queue WHERE checkpoint_ns='' AND job_id IS NOT NULL AND phase<>'terminal' "
                f"ORDER BY {order}",
            ).fetchall()
            active = next((candidate for candidate, phase in rows if phase in {"claimed", "started"}), None)
            return ExecutionQueueDispatch(*target, active,
                tuple(candidate for candidate, phase in rows if phase == "queued"), self._read_queue_revision(connection))

    @staticmethod
    def _read_queue_pause(connection: sqlite3.Connection, session_id: str, thread_id: str,
                          checkpoint_ns: str) -> ExecutionQueuePause | None:
        row = connection.execute(
            "SELECT p.pause_id,p.execution_id,e.outcome FROM execution_queue_pause p "
            "LEFT JOIN executions e ON e.execution_id=p.execution_id WHERE p.checkpoint_ns=?",
            (checkpoint_ns,),
        ).fetchone()
        return None if row is None else ExecutionQueuePause(session_id, thread_id, *row)

    def execution_queue_pause(self, session_id: str, thread_id: str) -> ExecutionQueuePause | None:
        try:
            with self._storage.read_connection(session_id, thread_id, stable_metadata=True) as connection:
                return self._read_queue_pause(connection, session_id, thread_id, "")
        except RolloutNotMaterializedError:
            return None

    def _turn_interrupt_event(
        self, connection: sqlite3.Connection, session_id: str, thread_id: str, execution_id: str,
    ) -> TurnExecutionInterrupt | None:
        row = connection.execute(
            "SELECT control_kind,entity_type,entity_id,payload_json FROM control_events WHERE control_id=?",
            (f"turn-interrupt:{execution_id}",),
        ).fetchone()
        if row is None:
            return None
        if row[:3] != ("interrupt.requested", "execution", execution_id):
            raise RuntimeError("Turn 中断控制事件身份冲突")
        raw = json.loads(row[3])
        request = TurnExecutionInterrupt(**{**raw, "admission": ExecutionAdmission(**raw["admission"])})
        actual = self.execution_admission(
            session_id, thread_id=thread_id, execution_id=execution_id, writer_connection=connection,
        )
        if request.admission != actual:
            raise RuntimeError("Turn 中断与原 execution admission 不一致")
        return request

    def turn_execution_interrupt(self, admission: ExecutionAdmission) -> TurnExecutionInterrupt | None:
        with self._storage.read_connection(admission.session_id, admission.thread_id) as reader:
            request = self._turn_interrupt_event(reader, admission.session_id, admission.thread_id, admission.execution_id)
            if request is not None and request.admission != admission:
                raise ValueError("Turn 中断读取与精确 admission 不一致")
            return request

    def request_turn_execution_interrupt(self, request: TurnExecutionInterrupt) -> TurnExecutionInterrupt | str:
        """同一写事务裁决自然终态与打断。重复提交保留第一次冻结的时间和提示。"""
        admission = request.admission
        session_id, thread_id = admission.session_id, admission.thread_id
        with self._storage.write_connection(session_id, thread_id) as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = self._turn_interrupt_event(connection, session_id, thread_id, admission.execution_id)
            if existing is not None:
                if existing.admission != admission or (
                    existing.interrupt_request_id == request.interrupt_request_id and existing.payload != request.payload
                ):
                    raise ValueError("Turn 中断重试与原请求冲突")
                return existing
            if self.execution_admission(session_id, thread_id=thread_id, execution_id=admission.execution_id,
                                        writer_connection=connection) != admission:
                raise ValueError("Turn 中断提交与精确 admission 不一致")
            terminal = read_terminal_result(connection, execution_id=admission.execution_id, turn_id=admission.turn_id)
            if terminal is not None:
                return terminal.outcome
            current = connection.execute(
                "SELECT t.last_execution_id,q.phase FROM turn_records t JOIN execution_queue q "
                "ON q.execution_id=t.last_execution_id AND q.job_id=? "
                "WHERE t.turn_id=? AND t.session_id=? AND t.thread_id=? AND q.checkpoint_ns=''",
                (admission.job_id, admission.turn_id, session_id, thread_id),
            ).fetchone()
            if current is None or current[0] != admission.execution_id or current[1] not in {"claimed", "started"}:
                raise ValueError("Turn 中断目标不再占用原执行槽")
            self._insert_queue_control(
                connection, "interrupt.requested", "execution", admission.execution_id,
                f"turn-interrupt:{admission.execution_id}",
                {"admission": asdict(admission), "interrupt_request_id": request.interrupt_request_id,
                 "reason": request.reason, "reminder": request.reminder, "response_metadata": request.response_metadata},
            )
            self._storage._commit_connection(connection)
            return request

    def bind_thread_interrupt(self, session_id: str, thread_id: str, *,
                              operation_id: str, binding: ThreadInterruptBinding) -> ThreadInterruptBinding:
        control_id = f"thread-interrupt:{thread_id}:{operation_id}"
        with self._storage.write_connection(session_id, thread_id) as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT payload_json FROM control_events WHERE control_id=?", (control_id,),
            ).fetchone()
            if existing is not None:
                return ThreadInterruptBinding.model_validate_json(existing[0])
            self._insert_queue_control(connection, "thread.interrupt.bound", "thread", thread_id, control_id,
                                        binding.model_dump(mode="json"))
            self._storage._commit_connection(connection)
        return binding

    def _insert_queue_control(self, connection: sqlite3.Connection, kind: str, entity_type: str, entity_id: str,
                               control_id: str, payload: dict[str, object]) -> None:
        timestamp = utc_now_text()
        sequence = self._storage._insert_control(
            connection, kind, entity_type, entity_id, None, None, None,
            payload, control_id, timestamp, control_id=control_id,
        )
        connection.execute(
            "UPDATE database_meta SET last_control_sequence=?,updated_at=? WHERE singleton_id=1",
            (sequence, timestamp),
        )

    def pause_execution_queue(self, session_id: str, thread_id: str, *,
                              execution_id: str | None, operation_id: str | None = None,
                              expected_head: str | None = None, completed_execution_id: str | None = None) -> ExecutionQueuePause | None:
        control_id = f"thread-pause:{thread_id}:{operation_id}" if operation_id is not None else None
        with self._storage.write_connection(session_id, thread_id) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if control_id is not None and connection.execute(
                "SELECT 1 FROM control_events WHERE control_id=?", (control_id,),
            ).fetchone():
                return None
            if expected_head is not None:
                head = self._queue_head(connection)
                if head is None or head[0] != expected_head or head[8] is not None:
                    return None
                if self._read_queue_pause(connection, session_id, thread_id, "") is not None:
                    return None
                try:
                    self._require_dispatch_boundary(connection, checkpoint_ns="", completed_execution_id=completed_execution_id)
                except QueueOrderConflictError:
                    return None
            # 用户重复暂停可以确认当前门；系统停止结算仍可解除原执行绑定。
            conflict = ("DO NOTHING" if control_id is not None else "DO UPDATE SET execution_id=excluded.execution_id")
            connection.execute(
                "INSERT INTO execution_queue_pause(checkpoint_ns,pause_id,execution_id) VALUES('',?,?) "
                f"ON CONFLICT(checkpoint_ns) {conflict}",
                (create_prefixed_id("pause"), execution_id),
            )
            pause = self._read_queue_pause(connection, session_id, thread_id, "")
            assert pause is not None
            if control_id is not None:
                self._insert_queue_control(
                    connection, "thread.pause.accepted", "thread", thread_id, control_id,
                    {"pause_id": pause.pause_id, "execution_id": pause.execution_id},
                )
            self.commit_execution(connection, session_id, thread_id)
        return pause

    def resume_execution_queue(self, session_id: str, thread_id: str, *, pause_id: str,
                               continuation_job_id: str | None = None) -> None:
        with self._storage.write_connection(session_id, thread_id, history_prune=True) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("DELETE FROM execution_queue_pause WHERE checkpoint_ns='' AND pause_id=?", (pause_id,)).rowcount != 1:
                raise QueueOrderConflictError("Thread 暂停意图已变化")
            if continuation_job_id is not None:
                # 恢复原任务先于旧排队输入；不改原接受身份和其余项的相对顺序。
                changed = connection.execute(
                    "UPDATE execution_queue SET queue_position=(SELECT MIN(COALESCE(MIN(queue_position),0),0)-1 "
                    "FROM execution_queue WHERE checkpoint_ns='' AND phase='queued' AND priority=0) "
                    "WHERE checkpoint_ns='' AND job_id=? AND phase='queued'",
                    (continuation_job_id,),
                ).rowcount
                if changed != 1:
                    raise QueueOrderConflictError("继续执行尚未进入原 Thread 等待队列")
            self.commit_execution(connection, session_id, thread_id)

    def reorder_execution_queue(self, session_id: str, thread_id: str, *,
                                message_ids: tuple[str, ...], expected_revision: int) -> ExecutionQueueSnapshot:
        """重排同一版本内有调序资格的待发行，保留已领取位置和固定交付位置。"""
        with self._storage.write_connection(session_id, thread_id) as connection:
            connection.execute("BEGIN IMMEDIATE")
            revision = self._read_queue_revision(connection)
            if revision != expected_revision:
                raise QueueOrderConflictError("队列快照已过期")
            rows = connection.execute(
                "SELECT q.rowid,COALESCE(q.composer_message_id,json_extract(q.input_json,'$.message_id')),q.queue_position "
                "FROM execution_queue q LEFT JOIN executions e ON e.execution_id=q.execution_id "
                "WHERE q.checkpoint_ns='' AND q.phase='queued' AND q.queue_position>=0 AND q.priority=0 AND "
                "((q.composer_operation_id IS NOT NULL AND q.composer_result IS NULL AND q.result_batch IS NULL AND q.steering_commit_id IS NULL) OR "
                "(e.accepted_ingress_id IS NOT NULL AND e.resumed_from_execution_id IS NULL)) "
                "ORDER BY q.queue_position,q.admission_commit_id",
            ).fetchall()
            by_message = {row[1]: row[0] for row in rows}
            if len(message_ids) != len(set(message_ids)) or not set(message_ids).issubset(by_message):
                raise QueueOrderConflictError("只能重排当前快照中具备调序资格的待发项")
            selected = set(message_ids)
            rows = [row for row in rows if row[1] in selected]
            if tuple(row[1] for row in rows) != message_ids:
                # 复用可移动项所在的位置，固定交付及原操作身份不受影响。
                connection.executemany(
                    "UPDATE execution_queue SET queue_position=?,updated_at=? WHERE rowid=? AND phase='queued'",
                    ((row[2], utc_now_text(), by_message[message_id]) for row, message_id in zip(rows, message_ids, strict=True)),
                )
            snapshot = self._read_queue_snapshot(connection, session_id, thread_id, "")
            self.commit_execution(connection, session_id, thread_id)
            return snapshot

    def execution_queue_record(
        self, session_id: str, thread_id: str, job_id: str, *, checkpoint_ns: str = "",
        snapshot: RolloutReadSnapshot | None = None,
    ) -> ExecutionQueueRecord:
        with self._storage.read_connection(session_id, thread_id, checkpoint_ns, snapshot=snapshot) as connection:
            return self._execution_queue_record(connection, session_id, thread_id, checkpoint_ns, job_id)

    @staticmethod
    def _model_plan_row(connection: sqlite3.Connection, admission: ExecutionAdmission) -> tuple[str | None] | None:
        return connection.execute(
            "SELECT plan.binding_json FROM executions execution "
            "LEFT JOIN execution_model_plan_versions plan ON plan.plan_sequence=execution.model_plan_sequence "
            "WHERE execution.session_id=? AND execution.thread_id=? AND execution_id=? AND job_id=?",
            (admission.session_id, admission.thread_id, admission.execution_id, admission.job_id),
        ).fetchone()

    def bind_execution_model_plan(
        self, connection: sqlite3.Connection, admission: ExecutionAdmission,
        freeze: Callable[[], ExecutionModelPlanBinding],
    ) -> ExecutionModelPlanBinding:
        """只在原执行还没有绑定时采纳配置快照。恢复不能用今天的配置覆盖原方案。"""
        row = self._model_plan_row(connection, admission)
        if row is None:
            raise RuntimeError("无法绑定已准入 Execution 的模型方案")
        encoded = row[0]
        if encoded is None:
            encoded = canonical_json_text(dict(freeze()))
            connection.execute(
                "INSERT INTO execution_model_plan_versions(binding_json) VALUES (?) "
                "ON CONFLICT(binding_json) DO NOTHING",
                (encoded,),
            )
            if connection.execute(
                "UPDATE executions SET model_plan_sequence=("
                "SELECT plan_sequence FROM execution_model_plan_versions WHERE binding_json=?) "
                "WHERE session_id=? AND thread_id=? AND execution_id=? AND job_id=? AND outcome='unknown' "
                "AND model_plan_sequence IS NULL",
                (encoded, admission.session_id, admission.thread_id, admission.execution_id, admission.job_id),
            ).rowcount != 1:
                raise RuntimeError("无法绑定已结清或原绑定不可读的 Execution 模型方案")
        return cast(ExecutionModelPlanBinding, json.loads(encoded))

    def execution_model_plan_binding(
        self, admission: ExecutionAdmission, *, checkpoint_ns: str = "",
        freeze: Callable[[], ExecutionModelPlanBinding] | None = None,
    ) -> ExecutionModelPlanBinding | None:
        if freeze is None:
            with self._storage.read_connection(admission.session_id, admission.thread_id, checkpoint_ns) as connection:
                row = self._model_plan_row(connection, admission)
                return cast(ExecutionModelPlanBinding, json.loads(row[0])) if row is not None and row[0] is not None else None
        # 尚无父图或不需要写输入 checkpoint 时，独立结清同一绑定。
        with self._storage.write_connection(admission.session_id, admission.thread_id, checkpoint_ns) as connection:
            connection.execute("BEGIN IMMEDIATE")
            binding = self.bind_execution_model_plan(connection, admission, freeze)
            self._storage._commit_connection(connection)
            return binding

    def claim_execution_queue(
        self, session_id: str, thread_id: str, *, job_id: str, claim_owner: str,
        previous_generation: int, checkpoint_ns: str = "", completed_execution_id: str | None = None,
    ) -> ExecutionQueueRecord:
        """调用方已独占精确 Thread holder；同事务核验 FIFO、暂停门、当前执行终态及旧 generation。"""
        if not isinstance(claim_owner, str) or not claim_owner:
            raise ValueError("claim_owner 必须是非空字符串")
        with (
            self._storage._lock(thread_id, checkpoint_ns, session_id=session_id),
            self._storage._connect(thread_id, checkpoint_ns, session_id=session_id) as connection,
        ):
            connection.execute("BEGIN IMMEDIATE")
            record = self._execution_queue_record(connection, session_id, thread_id, checkpoint_ns, job_id)
            if record.phase == "terminal":
                raise RuntimeError(f"不能领取终态执行: job_id={job_id}")
            if record.claim_generation != previous_generation:
                raise RuntimeError(f"执行领取 generation 冲突: job_id={job_id}")
            head = connection.execute(
                "SELECT job_id FROM execution_queue WHERE checkpoint_ns=? AND phase<>'terminal' "
                f"ORDER BY {_UNIFIED_QUEUE_ORDER} LIMIT 1", (checkpoint_ns,),
            ).fetchone()
            if head != (job_id,):
                raise QueueOrderConflictError(f"调度队首已变化: job_id={job_id}")
            if record.phase == "queued":
                if self._read_queue_pause(connection, session_id, thread_id, checkpoint_ns) is not None:
                    raise QueueOrderConflictError(f"Thread 已暂停，不能领取新执行: job_id={job_id}")
                self._require_dispatch_boundary(
                    connection, checkpoint_ns=checkpoint_ns, completed_execution_id=completed_execution_id,
                )
                self._activate_queued_context(connection, record, checkpoint_ns=checkpoint_ns)
            else:
                # 已领取的旧代在独占接管时先恢复写入边界，覆盖目录已结清后进程退出的窗口。
                self._storage.reconcile_execution_tail(connection, session_id, thread_id)
            connection.execute(
                "UPDATE execution_queue SET phase='claimed',claim_owner=?,claim_generation=claim_generation+1,updated_at=? "
                "WHERE checkpoint_ns=? AND job_id=? AND claim_generation=?",
                (claim_owner, utc_now_text(), checkpoint_ns, job_id, previous_generation),
            )
            claimed = self._execution_queue_record(connection, session_id, thread_id, checkpoint_ns, job_id)
            admission = self.queue_claim_admission
            with admission(record) if admission is not None else nullcontext(True) as allowed:
                if not allowed:
                    raise QueueOrderConflictError(f"队首已失去当前派发资格: job_id={job_id}")
                self.commit_execution(connection, session_id, thread_id)
            return claimed

    def _require_dispatch_boundary(
        self, connection: sqlite3.Connection, *, checkpoint_ns: str, completed_execution_id: str | None,
    ) -> None:
        previous = self._previous_dispatch(connection, checkpoint_ns)
        if completed_execution_id is not None and (previous is None or previous[0] != completed_execution_id):
            raise QueueOrderConflictError(f"执行边界通知已过期: execution_id={completed_execution_id}")
        if previous is not None and read_terminal_result(
            connection, execution_id=previous[0], turn_id=previous[1],
        ) is None:
            raise QueueOrderConflictError("前序执行尚未收敛")

    def _activate_queued_context(self, connection: sqlite3.Connection, record: ExecutionQueueRecord, *, checkpoint_ns: str) -> None:
        """首次领取发布任务根和消费顺序；恢复保留原顺序。"""
        admission = record.cursor.admission
        if record.cursor.commit_kind == "acceptance":
            self._publish_queued_turn(connection, admission, checkpoint_ns=checkpoint_ns)
        order = connection.execute("SELECT COALESCE(MAX(dispatch_order),0)+1 FROM execution_queue").fetchone()[0]
        connection.execute(
            "UPDATE execution_queue SET dispatch_order=? WHERE job_id=?", (order, admission.job_id),
        )

    def _publish_queued_turn(self, connection: sqlite3.Connection, admission: ExecutionAdmission, *, checkpoint_ns: str) -> None:
        """首次消费或撤回时使输入进入可读历史；未消费项仍由因果边界排除。"""
        branch_id = connection.execute(
            "SELECT active_branch_id FROM checkpoint_namespace_state WHERE checkpoint_ns=?", (checkpoint_ns,),
        ).fetchone()[0]
        root_id, _root_sequence = connection.execute(
            "SELECT root_input_item_id,root_input_item_sequence FROM turn_records WHERE turn_id=?", (admission.turn_id,),
        ).fetchone()
        self._storage._append_context_view_items(connection, checkpoint_ns=checkpoint_ns, item_ids=(root_id,), branch_id=branch_id)
        view_id = self._storage._active_context_view_id(connection, checkpoint_ns, branch_id)
        message_sequence = connection.execute("SELECT user_message_sequence FROM turns WHERE turn_id=?", (admission.turn_id,)).fetchone()[0]
        ordinal = connection.execute("SELECT COALESCE(MAX(logical_turn_ordinal),0)+1 FROM context_view_turns WHERE view_id=?", (view_id,)).fetchone()[0]
        add_turn_coordinate(connection, view_id, (admission.turn_id, ordinal, message_sequence, None, root_id))
        connection.execute("UPDATE context_views SET head_turn_id=?,logical_turn_count=? WHERE view_id=?", (admission.turn_id, ordinal, view_id))
        connection.execute("UPDATE database_meta SET history_view_revision=history_view_revision+1 WHERE singleton_id=1")

    def start_execution_queue(
        self, session_id: str, thread_id: str, *, job_id: str, claim_owner: str,
        claim_generation: int, checkpoint_ns: str = "", completed_execution_id: str | None = None,
    ) -> ExecutionQueueStart:
        """保留 claim 到任务/终态结算；旧 owner 的迟到启动必须失败。"""
        first_input = None
        with (
            self._storage._lock(thread_id, checkpoint_ns, session_id=session_id),
            self._storage._connect(thread_id, checkpoint_ns, session_id=session_id) as connection,
        ):
            connection.execute("BEGIN IMMEDIATE")
            if completed_execution_id is not None:
                # 已领取但任务创建失败的重试，也只能由其真实前序执行唤醒。
                previous = connection.execute(
                    "SELECT q.execution_id FROM execution_queue q JOIN execution_queue target "
                    "ON target.checkpoint_ns=q.checkpoint_ns "
                    "WHERE target.checkpoint_ns=? AND target.job_id=? AND q.dispatch_order<target.dispatch_order "
                    "ORDER BY q.dispatch_order DESC LIMIT 1", (checkpoint_ns, job_id),
                ).fetchone()
                if previous != (completed_execution_id,):
                    raise QueueOrderConflictError(f"执行启动边界通知已过期: execution_id={completed_execution_id}")
            started_at = utc_now_text()
            changed = connection.execute(
                "UPDATE execution_queue SET phase='started',updated_at=? WHERE checkpoint_ns=? AND job_id=? "
                "AND phase IN ('claimed','started') AND claim_owner=? AND claim_generation=? "
                "RETURNING composer_operation_id,execution_id",
                (started_at, checkpoint_ns, job_id, claim_owner, claim_generation),
            ).fetchone()
            if changed is None:
                raise RuntimeError(f"执行启动 claim 已失效: job_id={job_id}")
            started = connection.execute(
                "UPDATE executions SET started_at=? WHERE started_at IS NULL "
                "AND execution_id=? "
                "RETURNING execution_id,turn_id",
                (started_at, changed[1]),
            ).fetchone()
            if started is not None and started[1] is not None:
                connection.execute(
                    "UPDATE turn_records SET status='active',updated_at=? "
                    "WHERE turn_id=? AND last_execution_id=? AND status IN ('open','active')",
                    (started_at, started[1], started[0]),
                )
                connection.execute("UPDATE database_meta SET history_view_revision=history_view_revision+1 WHERE singleton_id=1")
                connection.execute(
                    "UPDATE execution_queue SET human_text_admitted=1 WHERE checkpoint_ns=? AND job_id=? AND EXISTS ("
                    "SELECT 1 FROM turn_records turn JOIN item_catalog item ON item.item_id=turn.root_input_item_id "
                    "JOIN item_projections p USING(item_sequence) "
                    "WHERE turn.initial_execution_id=? AND turn.accepted_ingress_id IS NOT NULL "
                    "AND item.semantic_kind='user_input' AND p.content_length>0)",
                    (checkpoint_ns, job_id, started[0]),
                )
                first = connection.execute(
                    "SELECT job_id FROM execution_queue WHERE checkpoint_ns=? AND human_text_admitted=1 "
                    "ORDER BY dispatch_order LIMIT 1", (checkpoint_ns,),
                ).fetchone()
                if first == (job_id,):
                    view_id = self._storage._active_context_view_id(connection, checkpoint_ns)
                    row = connection.execute(
                        "SELECT member.logical_item_ordinal,turn.root_input_item_id FROM turn_records turn "
                        "CROSS JOIN context_membership_item_ids member ON member.item_id=turn.root_input_item_id "
                        "CROSS JOIN context_view_item_blocks refs ON refs.block_id=member.block_id AND refs.view_id=? "
                        "WHERE turn.turn_id=?", (view_id, started[1]),
                    ).fetchone()
                    if row is not None:
                        first_input = (view_id, *row)
            receipt = self._composer_receipt(connection, changed[0]) if changed[0] is not None else None
            if changed[0] is not None and (receipt is None or receipt.job_id != job_id):
                raise RuntimeError(f"启动执行缺少原 Composer 回执: job_id={job_id}")
            result = ExecutionQueueStart(self._read_queue_revision(connection), first_input, receipt)
            self.commit_execution(connection, session_id, thread_id)
        return result

    def import_execution_queue(self, session_id: str, thread_id: str,
                               inputs: tuple[tuple[str, ExecutionQueueInput], ...]) -> None:
        """显式迁移既有 v5 引用；每个 Thread 校验原准入顺序后一次提交。"""
        with self._execution_input_transaction(session_id, thread_id, directory=True) as connection:
            previous_cursor = 0
            for job_id, queue_input in inputs:
                row = connection.execute(
                    "SELECT execution_id FROM executions WHERE session_id=? AND thread_id=? AND job_id=?",
                    (session_id, thread_id, job_id),
                ).fetchone()
                if row is None:
                    raise RuntimeError("迁移队列缺少 canonical admission")
                admission = self._read_execution_admission_connection(
                    connection, session_id=session_id, thread_id=thread_id, execution_id=row[0], checkpoint_ns="",
                )
                record = self.publish_execution_queue_input(connection, admission, queue_input, checkpoint_ns="")
                if record.cursor.commit_id <= previous_cursor:
                    raise RuntimeError("迁移队列顺序与原 admission commit cursor 冲突")
                previous_cursor = record.cursor.commit_id

    def execution_queue_before_dispatch(self, record: ExecutionQueueRecord) -> bool:
        admission = record.cursor.admission
        with self._storage.read_connection(admission.session_id, admission.thread_id) as connection:
            current = self._execution_queue_record(connection, admission.session_id, admission.thread_id, "", admission.job_id)
            if current.claim_owner != record.claim_owner or current.claim_generation != record.claim_generation:
                raise RuntimeError("恢复检查的 execution claim 已失效")
            return not has_execution_preparation(connection, admission.execution_id)
