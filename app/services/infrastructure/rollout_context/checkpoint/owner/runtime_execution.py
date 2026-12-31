"""Saver 的执行准入、冻结输入与终态端口；持久事实归 execution owner。"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, closing, contextmanager, nullcontext
from dataclasses import asdict
from datetime import datetime
from typing import TYPE_CHECKING, Literal

from langchain_core.messages import HumanMessage

from app.abstractions.internal_message import PreparedInternalMessage
from app.abstractions.turn_terminal_status import (
    ToolResultCompletion,
    ToolResultRecovery,
)
from app.core.resource_uri import parse_message_attachment_uri
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import SessionControlStore
from app.core.sqlite_state import utc_now_text
from app.domain.itemized.enums import SemanticKind, TurnScope
from app.domain.itemized.execution_admission import (
    DerivedExecutionReference,
    ExecutionAdmission,
    ExecutionTerminalResult,
    InternalExecutionIntent,
    TaskTrigger,
    TurnExecutionIdentity,
    TurnExecutionInterrupt,
)
from app.domain.itemized.execution_queue import (
    ComposerAdmissionDelivery,
    ComposerPendingRecord,
    ComposerQueueInput,
    ComposerQueuePage,
    ComposerQueueReceipt,
    DispatchPrerequisite,
    ExecutionCompletionPage,
    ExecutionQueueDispatch,
    ExecutionQueueInput,
    ExecutionQueuePause,
    ExecutionQueueRecord,
    ExecutionQueueSnapshot,
    ExecutionQueueStart,
    QueueWithdrawal,
    QueueWithdrawalScope,
    TurnExecutionState,
)
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.identity.item_projection import ItemProvenanceRelation
from app.domain.itemized.mutation_intents import (
    ApplySourceLifecycleDecision,
    MutationIntentOwner,
)
from app.domain.itemized.records import (
    CanonicalItemRecord,
    InternalDisplayProvenance,
    RuntimeNoticePayload,
    task_input_notice,
)
from app.domain.itemized.runtime import ModelCallRecord
from app.domain.itemized.runtime_wakeup import (
    RuntimeDeliveryDetail,
    RuntimeExecutionProgress,
    RuntimeExecutionWakeup,
    RuntimeInputConsumption,
    runtime_source_operation_digest,
)
from app.domain.model_plan import ExecutionModelPlanBinding
from app.domain.session_stop import ThreadInterruptBinding
from app.prompting import internal_message_factory
from app.prompting.validation import validate_internal_message
from app.schemas.internal_v2.pending_request import PendingRequestSummaryListDTO
from app.services.infrastructure.rollout_context.checkpoint.codec.metadata import (
    message_annotations,
    project_annotations,
)
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    runtime_notice_payload,
)
from app.services.infrastructure.rollout_context.checkpoint.mutation.saver_mutation_intents import (
    source_lifecycle_item,
)
from app.services.infrastructure.rollout_context.checkpoint.owner.context_replay import (
    TurnReplacement,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
    ContextSourceDescriptor,
    ContextSourceSnapshot,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.runtime_state import (
    runtime_context_decision,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
    RolloutReadSnapshot,
)
from app.services.mapping.itemized.thread_seed import (
    THREAD_SEED_DISPLAY_CONTENT,
    frozen_thread_seed,
)

if TYPE_CHECKING:
    import sqlite3

    from app.services.infrastructure.rollout_context.execution.composer_queue import (
        BackgroundInputGuard,
        CollaborationAdoption,
    )
    from app.services.infrastructure.rollout_context.store import RolloutContextStore


class RuntimeExecutionOwnerMixin:
    def pending_steering_for_model_replacement(self, admission: ExecutionAdmission) -> str | None:
        return self._storage.executions.pending_steering_for_model_replacement(admission)

    def bind_collaboration_adoption(self, adoption: CollaborationAdoption) -> None:
        self._storage.executions.collaboration_adoption = adoption

    def bind_background_result_guard(
        self, guard: BackgroundInputGuard, *, publication: Callable[[], AbstractContextManager[None]],
    ) -> None:
        self._storage.executions.background_result_guard = guard
        self._storage.executions.background_input_publication = publication

    def enqueue_background_result(
        self, session_id: str, thread_id: str, *, operation_id: str, message_id: str,
        message: PreparedInternalMessage, submission_hash: str, source_id: str, batch: str,
        source_execution_id: str | None, agent_id: str, model_plan_id: str,
        gateway_id: str | None, request_id: str | None,
        required_catalog_member: tuple[str, str] | None = None,
        required_source_revision: tuple[str, str, int] | None = None,
        delivery: Literal["start_or_steer_turn", "queue"] = "start_or_steer_turn",
    ) -> ComposerQueueReceipt:
        created_at = utc_now_text()
        notice = runtime_notice_payload(message.content, message.metadata)
        body = message.content if notice is None else notice.to_dict()
        return self._storage.executions.enqueue_composer_input(
            session_id, thread_id, operation_id=operation_id, message_id=message_id,
            submission_hash=submission_hash, delivery="after_execution", result_batch=batch,
            start_or_steer_turn=delivery == "start_or_steer_turn",
            result_boundary_execution_id=source_execution_id if delivery == "start_or_steer_turn" else None,
            frozen=ComposerQueueInput(
                agent_id, model_plan_id, gateway_id, request_id, created_at,
                payload={"trigger": "follow_up", "source_id": source_id, "input": body},
                payload_kind="structured_content", extensions=message_annotations(message.metadata),
                required_catalog_member=required_catalog_member,
                required_source_revision=required_source_revision,
            ),
        )

    def enqueue_source_input(
        self, session_id: str, thread_id: str, *, operation_id: str, message_id: str,
        message: PreparedInternalMessage, submission_hash: str, source_id: str,
        agent_id: str, model_plan_id: str, gateway_id: str | None, request_id: str | None,
        delivery: ComposerAdmissionDelivery, source: Literal["collaboration", "persistent_task"],
    ) -> ComposerQueueReceipt:
        notice = runtime_notice_payload(message.content, message.metadata)
        return self._storage.executions.enqueue_composer_input(
            session_id, thread_id, operation_id=operation_id, message_id=message_id,
            submission_hash=submission_hash, delivery="after_execution",
            start_or_steer_turn=delivery == "start_or_steer_turn", source=source,
            frozen=ComposerQueueInput(
                agent_id, model_plan_id, gateway_id, request_id, utc_now_text(),
                payload={"trigger": "communication" if source == "collaboration" else source, "source_id": source_id,
                         "input": message.content if notice is None else notice.to_dict()},
                payload_kind="structured_content", extensions=message_annotations(message.metadata),
            ),
        )

    def enqueue_composer_input(
        self, session_id: str, thread_id: str, *, operation_id: str, message_id: str,
        submission_hash: str, delivery: ComposerAdmissionDelivery, frozen: ComposerQueueInput,
        replacement: TurnReplacement | None = None,
    ) -> ComposerQueueReceipt:
        return self._storage.executions.enqueue_composer_input(
            session_id, thread_id, operation_id=operation_id, message_id=message_id,
            submission_hash=submission_hash, delivery="after_execution", frozen=frozen,
            start_or_steer_turn=delivery == "start_or_steer_turn",
            rewind=None if replacement is None else lambda connection: self.write_turn_replacement(
                MutationIntentOwner(session_id, thread_id), replacement, connection,
            ),
        )

    def composer_queue_receipt(
        self, session_id: str, thread_id: str, operation_id: str, *, expected_message_id: str | None = None,
    ) -> ComposerQueueReceipt | None:
        return self._storage.executions.composer_queue_receipt(
            session_id, thread_id, operation_id, expected_message_id=expected_message_id,
        )

    def adopted_channel_steering(self, admission: ExecutionAdmission, model_call_id: str | None) -> list[str]:
        """用首次采用的 assembly 截断到发出工具的请求。收尾时释放整次执行已采用的来源。"""
        with self._storage.storage.read_connection(admission.session_id, admission.thread_id) as connection:
            rows = connection.execute(
                "SELECT DISTINCT q.composer_operation_id FROM execution_queue q "
                "JOIN model_calls m ON m.assembly_id=q.composer_assembly_id AND m.execution_id=q.composer_target_execution_id "
                "WHERE q.composer_target_execution_id=? AND q.composer_operation_id GLOB 'channel_*' "
                "AND (? IS NULL OR m.attempt <= (SELECT attempt FROM model_calls WHERE model_call_id=? AND execution_id=?))",
                (admission.execution_id, model_call_id, model_call_id, admission.execution_id),
            )
            return [row[0] for row in rows]

    def thread_has_pending_execution_work(self, session_id: str, thread_id: str) -> bool:
        return self._storage.executions.thread_has_pending_execution_work(session_id, thread_id)

    def task_execution_owner(self, session_id: str, thread_id: str, job_id: str) -> tuple[str, str, int] | None:
        """只从实际开轮的任务根读取独占用量归属，轮内输入不拥有整个执行。"""
        with self._storage.storage.open_read_snapshot(session_id, thread_id) as snapshot:
            row = snapshot.connection.execute(
                "SELECT t.root_input_item_id,q.composer_operation_id FROM execution_queue q "
                "JOIN executions e USING(execution_id) JOIN turn_records t USING(turn_id) "
                "WHERE q.checkpoint_ns='' AND q.job_id=? AND q.composer_source='persistent_task'",
                (job_id,),
            ).fetchone()
            if row is None:
                return None
            item = self._storage.storage._read_canonical_item_from_catalog(
                snapshot.connection, session_id=session_id, thread_id=thread_id, checkpoint_ns="", item_id=row[0],
            )
        metadata = project_annotations(item)
        task_id, run_id, revision = metadata["task_id"], metadata["task_run_id"], metadata["task_revision"]
        if not isinstance(task_id, str) or not isinstance(run_id, str) or type(revision) is not int:
            raise RuntimeError("持久任务开轮缺少冻结的用量归属")
        if row[1] != f"task:{runtime_source_operation_digest(session_id, thread_id, run_id)}":
            raise RuntimeError("持久任务开轮与原 Run 身份不一致")
        return task_id, run_id, revision

    def execution_queue_head(self, session_id: str, thread_id: str) -> ComposerPendingRecord | ExecutionQueueRecord | None:
        return self._storage.executions.execution_queue_head(session_id, thread_id)

    def editable_composer_input(self, session_id: str, thread_id: str, message_id: str) -> ComposerQueueInput | None:
        return self._storage.executions.editable_composer_input(session_id, thread_id, message_id)

    def steer_queued_input(
        self, session_id: str, thread_id: str, *, message_id: str, operation_id: str, expected_revision: int,
    ) -> ComposerQueueReceipt:
        return self._storage.executions.steer_queued_input(
            session_id, thread_id, message_id=message_id, operation_id=operation_id, expected_revision=expected_revision,
        )

    def withdraw_composer_inputs(
        self, session_id: str, thread_id: str, message_ids: tuple[str, ...], *, for_edit: bool = False, scope: QueueWithdrawalScope = "owner",
    ) -> QueueWithdrawal:
        return self._storage.executions.withdraw_composer_inputs(
            session_id, thread_id, message_ids, for_edit=for_edit, scope=scope,
        )

    def claim_composer_root(
        self, session_id: str, thread_id: str, *, operation_id: str, claim_owner: str, completed_execution_id: str | None,
    ) -> tuple[ExecutionQueueRecord, HumanMessage, int]:
        record, root, revision = self._storage.executions.claim_composer_root(
            session_id, thread_id, operation_id=operation_id, claim_owner=claim_owner,
            completed_execution_id=completed_execution_id,
        )

        message = self._accepted_message(record.cursor.admission, root, record.input.message_id)
        return record, message, revision

    _storage: RolloutContextStore

    def execution_queue_pause(self, session_id: str, thread_id: str) -> ExecutionQueuePause | None:
        return self._storage.executions.execution_queue_pause(session_id, thread_id)

    def bind_thread_interrupt(self, session_id: str, thread_id: str, *,
                              operation_id: str, binding: ThreadInterruptBinding) -> ThreadInterruptBinding:
        return self._storage.executions.bind_thread_interrupt(
            session_id, thread_id, operation_id=operation_id, binding=binding,
        )

    def pause_execution_queue(
        self, session_id: str, thread_id: str, *, execution_id: str | None, operation_id: str | None = None,
        expected_head: str | None = None, completed_execution_id: str | None = None,
    ) -> ExecutionQueuePause | None:
        return self._storage.executions.pause_execution_queue(
            session_id, thread_id, execution_id=execution_id, operation_id=operation_id,
            expected_head=expected_head, completed_execution_id=completed_execution_id,
        )

    def resume_execution_queue(self, session_id: str, thread_id: str, *, pause_id: str, continuation_job_id: str | None = None) -> None:
        self._storage.executions.resume_execution_queue(session_id, thread_id, pause_id=pause_id, continuation_job_id=continuation_job_id)

    def runtime_input_consumption(
        self, session_id: str, thread_id: str, *, item_id: str, source_id: str,
        source_revision: str | None = None, model_call_id: str | None = None,
    ) -> RuntimeInputConsumption | None:
        return self._storage.assemblies.runtime_input_consumption(
            session_id, thread_id, item_id=item_id, source_id=source_id, source_revision=source_revision,
            model_call_id=model_call_id,
        )

    def runtime_delivery_detail(
        self, session_id: str, thread_id: str, *, operation_id: str, source_id: str,
        item_id: str | None, source_revision: str | None, state_context: bool,
        execution_id: str | None, job_id: str | None,
    ) -> RuntimeDeliveryDetail:
        """读取原发布及原执行。状态采用证据可以来自另一个执行。"""
        digest = runtime_source_operation_digest(session_id, thread_id, operation_id)
        expected_item = f"item-rstate_{digest}" if state_context else f"item-rmsg_{digest}"
        if item_id != expected_item or (execution_id is None) != (job_id is None):
            raise RuntimeError("任务投递回执与冻结输入身份不一致")
        storage = self._storage.storage
        with storage.open_read_snapshot(session_id, thread_id) as snapshot:
            item = storage._read_canonical_item_from_catalog(
                snapshot.connection, session_id=session_id, thread_id=thread_id, checkpoint_ns="", item_id=item_id,
            )
            if state_context or execution_id is None:
                if (item.semantic_kind != SemanticKind.RUNTIME_NOTICE or item.turn_scope != TurnScope.AMBIENT
                        or item.producer_ref["producer_kind"] != "runtime" or item.producer_ref["producer_id"] != source_id
                        or item.source_manifest is None or item.source_manifest.source_revision != source_revision):
                    raise RuntimeError("任务投递来源或版本与原发布不一致")
                payload = item.payload
            else:
                if (item.semantic_kind != SemanticKind.TASK_INPUT or not isinstance(item.payload, Mapping)
                        or item.payload["trigger"] != "persistent_task" or item.payload["source_id"] != source_id):
                    raise RuntimeError("任务投递来源与原执行输入不一致")
                payload = task_input_notice(item.payload)

            outcome = None
            if execution_id is not None:
                wakeup = self._storage.executions.runtime_wakeup_for_admission(
                    session_id, thread_id, f"radm_{digest}", snapshot=snapshot,
                )
                if wakeup is None or (
                    wakeup.execution_id, wakeup.job_id, wakeup.source_id, wakeup.source_item_id
                ) != (execution_id, job_id, source_id, f"item-rmsg_{digest}"):
                    raise RuntimeError("任务绑定执行与原投递准入不一致")
                outcome = self._storage.executions.runtime_execution_outcome(
                    session_id, thread_id, execution_id, snapshot=snapshot,
                )
            consumption = self._storage.assemblies.runtime_input_consumption(
                session_id, thread_id, item_id=item_id, source_id=source_id,
                source_revision=source_revision if state_context else None, snapshot=snapshot,
            )
        content = payload if isinstance(payload, str) else RuntimeNoticePayload.from_dict(payload).prompt
        return RuntimeDeliveryDetail(content, consumption, outcome)

    def task_input_delivery_detail(
        self, session_id: str, thread_id: str, *, operation_id: str, source_id: str,
    ) -> tuple[ComposerQueueReceipt, str | None, RuntimeInputConsumption | None]:
        """按 Run 的输入引用读取队列、冻结正文和首次采用事实。"""
        storage = self._storage.storage
        with storage.open_read_snapshot(session_id, thread_id) as snapshot:
            queue = self._storage.executions
            receipt = queue._composer_receipt(snapshot.connection, operation_id)
            if receipt is None:
                raise RuntimeError("任务 Run 引用的原输入回执不存在")
            if receipt.disposition == "withdrawn":
                return receipt, None, None
            item_id = f"item-{receipt.message_id}"
            if receipt.disposition in {"queued", "pending_steering", "not_applied"}:
                frozen = queue._composer_input(snapshot.connection, receipt.received_commit_id)
                payload = task_input_notice(frozen.payload)
                owner = frozen.payload["source_id"]
            else:
                item = storage._read_canonical_item_from_catalog(
                    snapshot.connection, session_id=session_id, thread_id=thread_id, checkpoint_ns="", item_id=item_id,
                )
                if item.semantic_kind == SemanticKind.TASK_INPUT:
                    payload = task_input_notice(item.payload)
                    owner = item.payload["source_id"]
                else:
                    payload = item.payload
                    owner = item.producer_ref["producer_id"]
            if owner != source_id:
                raise RuntimeError("任务 Run 与原输入来源不一致")
            consumption = None if receipt.assembly_id is None else self._storage.assemblies.runtime_input_consumption(
                session_id, thread_id, item_id=item_id, source_id=source_id,
                model_call_id=receipt.model_call_id, snapshot=snapshot,
            )
            text = payload if isinstance(payload, str) else RuntimeNoticePayload.from_dict(payload).prompt
            return receipt, text, consumption

    def accepted_user_input(self, session_id: str, *, thread_id: str, job_id: str) -> CanonicalItemRecord:
        _admission, item = self._storage.executions.accepted_user_input(session_id, thread_id=thread_id, job_id=job_id)
        return item

    @contextmanager
    def open_job_input_snapshot(
        self, session_id: str, thread_id: str, job_id: str, *, checkpoint_ns: str = "",
    ) -> Iterator[RolloutReadSnapshot]:
        """准入与图恢复在同一只读事务中复用已核验的目录和相同正文。"""
        storage = self._storage.storage
        with storage._path_resolver.thread_resolution_scope(), storage.catalog_body_validation_scope():
            try:
                snapshot = storage.open_read_snapshot(session_id, thread_id, checkpoint_ns, allow_damaged_locator=False)
            except RolloutNotMaterializedError as error:
                raise KeyError(
                    f"Job execution admission 不存在: session_id={session_id!r}, thread_id={thread_id!r}, "
                    f"job_id={job_id!r}, checkpoint_ns={checkpoint_ns!r}"
                ) from error
            with snapshot:
                yield snapshot

    def execution_completions(self, session_id: str, thread_id: str, *,
                              after_commit_id: int | None) -> ExecutionCompletionPage:
        return self._storage.executions.execution_completions(session_id, thread_id, after_commit_id=after_commit_id)

    def import_execution_queue(self, session_id: str, thread_id: str,
                               inputs: tuple[tuple[str, ExecutionQueueInput], ...]) -> None:
        self._storage.executions.import_execution_queue(session_id, thread_id, inputs)

    def execution_queue_before_dispatch(self, record: ExecutionQueueRecord) -> bool:
        return self._storage.executions.execution_queue_before_dispatch(record)

    def execution_queue_input(self, session_id: str, thread_id: str, execution_id: str) -> ExecutionQueueInput:
        return self._storage.executions.execution_queue_input(session_id, thread_id, execution_id)

    def execution_queue_scope(self, session_id: str) -> tuple[int, tuple[MutationIntentOwner, ...]]:
        return self._storage.checkpoints.session_thread_scope(session_id)

    def execution_queue_snapshot(
        self, session_id: str, thread_id: str, *, validate_inputs: bool = False, include_composer_payloads: bool = False,
    ) -> ExecutionQueueSnapshot:
        return self._storage.executions.execution_queue_snapshot(
            session_id, thread_id, validate_inputs=validate_inputs, include_composer_payloads=include_composer_payloads,
        )

    def execution_queue_blocks_idle(self, session_id: str, thread_id: str) -> bool:
        return self._storage.executions.execution_queue_blocks_idle(session_id, thread_id)

    def execution_queue_activity(self, session_id: str, thread_id: str, *, limit: int) -> dict[str, object]:
        return self._storage.executions.execution_queue_activity(session_id, thread_id, limit=limit)

    def composer_queue_page(
        self, session_id: str, thread_id: str, *, limit: int, after_commit: int | None = None,
        expected_revision: int | None = None,
    ) -> ComposerQueuePage:
        return self._storage.executions.composer_queue_page(
            session_id, thread_id, limit=limit, after_commit=after_commit, expected_revision=expected_revision,
        )

    def execution_queue_source_page(
        self, session_id: str, thread_id: str, source_owner: str, *, after: int, limit: int,
    ) -> tuple[tuple[int, ExecutionQueueRecord | ComposerPendingRecord], ...]:
        return self._storage.executions.execution_queue_source_page(
            session_id, thread_id, source_owner, after=after, limit=limit,
        )

    def execution_queue_phase(self, session_id: str, thread_id: str, job_id: str) -> str:
        return self._storage.executions.execution_queue_phase(session_id, thread_id, job_id)

    def execution_queue_job_summary(self, session_id: str, thread_id: str, *, limit: int) -> PendingRequestSummaryListDTO:
        return self._storage.executions.execution_queue_job_summary(session_id, thread_id, limit=limit)

    def execution_queue_revision(self, session_id: str, thread_id: str) -> int:
        return self._storage.executions.execution_queue_revision(session_id, thread_id)

    def execution_queue_dispatch(self, session_id: str, thread_id: str, job_id: str) -> ExecutionQueueDispatch:
        return self._storage.executions.execution_queue_dispatch(session_id, thread_id, job_id)

    def turn_execution_interrupt(self, admission: ExecutionAdmission) -> TurnExecutionInterrupt | None:
        return self._storage.executions.turn_execution_interrupt(admission)

    def request_turn_execution_interrupt(self, request: TurnExecutionInterrupt) -> TurnExecutionInterrupt | str:
        return self._storage.executions.request_turn_execution_interrupt(request)

    def execution_queue_record(
        self, session_id: str, thread_id: str, job_id: str, *, snapshot: RolloutReadSnapshot | None = None,
    ) -> ExecutionQueueRecord:
        return self._storage.executions.execution_queue_record(session_id, thread_id, job_id, snapshot=snapshot)

    def execution_model_plan_binding(
        self, admission: ExecutionAdmission, *, checkpoint_ns: str = "",
        freeze: Callable[[], ExecutionModelPlanBinding] | None = None,
    ) -> ExecutionModelPlanBinding | None:
        return self._storage.executions.execution_model_plan_binding(admission, checkpoint_ns=checkpoint_ns, freeze=freeze)

    def claim_execution_queue(self, session_id: str, thread_id: str, *, job_id: str,
                              claim_owner: str, previous_generation: int, completed_execution_id: str | None = None) -> ExecutionQueueRecord:
        return self._storage.executions.claim_execution_queue(
            session_id, thread_id, job_id=job_id, claim_owner=claim_owner,
            previous_generation=previous_generation, completed_execution_id=completed_execution_id,
        )

    def bind_queue_claim_admission(
        self, admission: Callable[[ExecutionQueueRecord], AbstractContextManager[bool]],
    ) -> None:
        self._storage.executions.queue_claim_admission = admission

    def reorder_execution_queue(self, session_id: str, thread_id: str, *, message_ids: tuple[str, ...], expected_revision: int) -> ExecutionQueueSnapshot:
        return self._storage.executions.reorder_execution_queue(session_id, thread_id, message_ids=message_ids, expected_revision=expected_revision)

    def start_execution_queue(self, session_id: str, thread_id: str, *, job_id: str,
                              claim_owner: str, claim_generation: int, completed_execution_id: str | None = None) -> ExecutionQueueStart:
        return self._storage.executions.start_execution_queue(
            session_id, thread_id, job_id=job_id, claim_owner=claim_owner,
            claim_generation=claim_generation,
            completed_execution_id=completed_execution_id,
        )

    def attachment_message_references(self, session_id: str, thread_id: str, message_id: str) -> tuple[str, ...] | None:
        """核完整 canonical 使用索引后，仅向目录 owner 返回受管附件；缺消息与损坏须区分。"""
        storage = self._storage.storage
        item_id = f"item-{message_id}"
        try:
            with storage.read_connection(session_id, thread_id) as connection:
                row = connection.execute(
                    "SELECT execution_id FROM item_catalog WHERE item_id=?", (item_id,),
                ).fetchone()
                if row is None:
                    pending = connection.execute(
                        "SELECT composer_received_commit_id FROM execution_queue "
                        "WHERE checkpoint_ns='' AND composer_message_id=? "
                        "AND (composer_result IS NULL OR (steering_stopped_by IS NOT NULL AND EXISTS("
                        "SELECT 1 FROM composer_input_payloads WHERE received_commit_id=composer_received_commit_id)))",
                        (message_id,),
                    ).fetchone()
                    if pending is None:
                        return None
                    payload = self._storage.executions._composer_input(connection, pending[0]).payload
                else:
                    item = storage._read_canonical_item_from_catalog(
                        connection, session_id=session_id, thread_id=thread_id, checkpoint_ns="", item_id=item_id,
                    )
                    if item.semantic_kind not in {SemanticKind.USER_INPUT, SemanticKind.RUNTIME_NOTICE, SemanticKind.TASK_INPUT} or item.producer_ref["producer_id"] != message_id:
                        raise RuntimeError("附件消息身份与 canonical 输入不一致")
                    admission = self._storage.executions._read_execution_admission_connection(
                        connection, session_id=session_id, thread_id=thread_id, execution_id=row[0], checkpoint_ns="",
                    )
                    adopted_boundary_input = connection.execute(
                        "SELECT 1 FROM execution_queue WHERE checkpoint_ns='' AND composer_message_id=? "
                        "AND composer_result='applied' AND composer_target_execution_id=?",
                        (message_id, admission.execution_id),
                    ).fetchone()
                    if adopted_boundary_input is None:
                        if admission.execution_origin != "turn":
                            cursor = self._storage.executions.execution_admission_cursor(admission, connection=connection)
                            accepted = connection.execute(
                                "SELECT json_extract(metadata_json, '$.notice_item_id') FROM storage_commits WHERE commit_id=?",
                                (cursor.commit_id,),
                            ).fetchone()
                        elif item.turn_scope == TurnScope.TURN_MEMBER:
                            accepted = connection.execute(
                                "SELECT item_id FROM execution_steers WHERE item_id=? AND execution_id=?",
                                (item_id, admission.execution_id),
                            ).fetchone()
                        else:
                            accepted = connection.execute(
                                "SELECT root_input_item_id FROM turn_records WHERE turn_id=?", (admission.turn_id,),
                            ).fetchone()
                        if accepted != (item_id,):
                            raise RuntimeError("附件消息未绑定原始 canonical 接受提交")
                    payload = task_input_notice(item.payload) if item.semantic_kind == SemanticKind.TASK_INPUT else item.payload
                    references = tuple(uri for (uri,) in connection.execute(
                        "SELECT resource_uri FROM item_resource_references WHERE item_id=? "
                        "AND resource_kind='attachment' ORDER BY reference_ordinal", (item_id,),
                    ))
                    attachments = payload.get("attachments", []) if isinstance(payload, Mapping) else []
                    if references != tuple(entry["file_id"] for entry in attachments):
                        raise RuntimeError("canonical 附件正文与使用索引不一致")
                attachments = payload.get("attachments", []) if isinstance(payload, Mapping) else []
                projected = self._storage.attachment_projection.project_attachment_payload(session_id, thread_id, {"attachments": list(attachments)})
                return tuple(entry["file_id"] for entry in projected["attachments"]
                             if parse_message_attachment_uri(entry["file_id"]).attachment_id is not None)
        except RolloutNotMaterializedError:
            return None

    def attachment_reference_in_use(self, session_id: str, thread_id: str, attachment_id: str) -> bool:
        """查询该 Session 各已发布 Thread 的 canonical 使用，含 fork 和隐藏 notice。"""
        storage = self._storage.storage
        resolver = storage._path_resolver
        with closing(SessionControlStore(resolver.resolve_session_node(session_id) / CONTROL_DATABASE_NAME)) as control:
            threads = (resolver.main_thread_id(session_id), *(row.thread_id for row in control.list_child_thread_rows()))
        workspace_id = resolver.catalog_store.get_node(session_id).workspace_id
        if thread_id not in threads:
            raise RuntimeError("附件 owner Thread 不属于权威 Session catalog")
        for candidate in threads:
            try:
                with storage.read_connection(session_id, candidate) as connection:
                    references = tuple(uri for (uri,) in connection.execute(
                        "SELECT resource_uri FROM item_resource_references WHERE resource_kind='attachment' "
                        "UNION SELECT json_extract(a.value,'$.file_id') FROM composer_input_payloads p "
                        "JOIN execution_queue q ON q.composer_received_commit_id=p.received_commit_id "
                        "JOIN json_each(p.payload_json,'$.payload.attachments') a "
                        "WHERE q.checkpoint_ns='' AND (q.composer_result IS NULL OR q.steering_stopped_by IS NOT NULL)",
                    ))
                    projected = self._storage.attachment_projection.project_attachment_payload(session_id, candidate, {
                        "attachments": [{"file_id": uri} for uri in references],
                    })
                    for entry in projected["attachments"]:
                        parsed = parse_message_attachment_uri(entry["file_id"])
                        # 未继承的外部引用可以保留在历史中，不归本 Session owner。
                        if (parsed.scope_id == workspace_id and parsed.attachment_id == attachment_id
                                and (parsed.kind == "attachments" or parsed.tail_segments[0] == session_id)):
                            return True
            except RolloutNotMaterializedError:
                continue
        return False

    def accepted_user_message(
        self, session_id: str, *, thread_id: str, job_id: str, message_id: str,
        checkpoint_ns: str = "",
        snapshot: RolloutReadSnapshot | None = None,
    ) -> tuple[ExecutionAdmission, HumanMessage]:
        """Runtime 消费已冻结的用户正文与附件，不重新读取或生成附件预览。"""
        admission, item = self._storage.executions.accepted_user_input(
            session_id, thread_id=thread_id, job_id=job_id, checkpoint_ns=checkpoint_ns, snapshot=snapshot,
        )
        return admission, self._accepted_message(admission, item, message_id)

    def _accepted_message(self, admission: ExecutionAdmission, item: CanonicalItemRecord, message_id: str) -> HumanMessage:
        if item.producer_ref["producer_id"] != message_id:
            raise ValueError("Job 消息身份与已接受的用户根输入不一致")
        codec = self._storage.storage._codec()
        message = codec.from_dict(codec.project_message((item,)))
        if not isinstance(message, HumanMessage) or message.id != message_id:
            raise TypeError("已接受用户根输入未投影为同 ID 的 HumanMessage")
        return message.model_copy(update={"response_metadata": {
            **message.response_metadata,
            "message_id": message_id, "created_at": item.created_at, "updated_at": item.created_at,
            "message_metadata": {**message.response_metadata.get("message_metadata", {}),
                                 "turn_id": admission.turn_id, "job_id": admission.job_id},
        }})

    def admit_internal_execution(
        self, session_id: str, *, thread_id: str, job_id: str,
        intent: InternalExecutionIntent, message: HumanMessage | None,
        checkpoint_ns: str = "",
        queue_input: ExecutionQueueInput | None = None,
    ) -> ExecutionAdmission:
        notice, request_input = self._internal_execution_input(intent, message)
        return self._storage.executions.admit_internal_execution(
            session_id, thread_id=thread_id, execution_id=intent.execution_id,
            job_id=job_id, admission_idempotency_key=intent.admission_idempotency_key,
            runtime_notice_item=notice, request_input=request_input,
            checkpoint_ns=checkpoint_ns, queue_input=queue_input,
        )

    def accepted_internal_message(
        self, session_id: str, *, thread_id: str, job_id: str, message_id: str,
        intent: InternalExecutionIntent,
        checkpoint_ns: str = "", snapshot: RolloutReadSnapshot | None = None,
    ) -> tuple[ExecutionAdmission, HumanMessage]:
        """聊天输入只从 notice 或 seed 准入投影；摘要不伪造 HumanMessage。"""
        if intent.derived_reference is not None:
            raise ValueError("摘要派生 execution 不是普通 Agent 聊天输入")
        with (nullcontext(snapshot) if snapshot is not None else self.open_job_input_snapshot(
            session_id, thread_id, job_id, checkpoint_ns=checkpoint_ns,
        )) as read:
            admission = self._storage.executions.execution_admission_for_job(
                session_id, thread_id=thread_id, job_id=job_id, checkpoint_ns=checkpoint_ns, snapshot=read,
            )
            if (admission.execution_origin != "internal" or admission.execution_id != intent.execution_id
                    or admission.admission_idempotency_key != intent.admission_idempotency_key
                    or message_id != intent.message_id):
                raise ValueError("内部输入 reader 必须绑定同一完整 internal identity")
            frozen = self._storage.executions.read_internal_admission(
                read.connection, execution_id=admission.execution_id, checkpoint_ns=checkpoint_ns,
                current_owner=(session_id, thread_id),
            )
        request_input = frozen.preimage["input"]
        if request_input["kind"] == "derived_reference":
            raise ValueError("摘要派生 execution 不是普通 Agent 聊天输入")
        supplied_reference = json.loads(intent.input_reference_json) if intent.input_reference_json is not None else None
        if supplied_reference != request_input.get("reference"):
            raise ValueError("内部输入 reader 的 seed/reference 与已接受 preimage 不一致")
        if frozen.notice is not None:
            item = frozen.notice
            codec = self._storage.storage._codec()
            human = codec.from_dict(codec.project_message((item,)))
            if not isinstance(human, HumanMessage) or human.id != message_id:
                raise TypeError("已接受 notice 未投影为同 ID 的 HumanMessage")
            return admission, human.model_copy(update={"response_metadata": {
                **human.response_metadata, "message_id": message_id,
                "created_at": item.created_at, "updated_at": item.created_at,
            }})
        content = self._local_seed_content(session_id, thread_id, request_input["reference"])
        return admission, HumanMessage(id=message_id, content=content, response_metadata={
            "message_id": message_id, "created_at": frozen.created_at, "updated_at": frozen.created_at,
            "message_metadata": internal_message_factory.metadata_for(
                kind="delegated_task", display_content=THREAD_SEED_DISPLAY_CONTENT,
            ),
        })

    def derived_execution_reference(
        self, session_id: str, *, thread_id: str, execution_id: str,
    ) -> DerivedExecutionReference:
        """从原 admission commit 冷读摘要输入，不依赖 Graph 或当前任务状态。"""
        request = self._storage.executions.internal_execution_request_input(
            session_id, thread_id, execution_id,
        )
        if request["kind"] != "derived_reference":
            raise ValueError("execution 未绑定摘要派生输入")
        return DerivedExecutionReference(**request["reference"])

    def _internal_execution_input(
        self, intent: InternalExecutionIntent, message: HumanMessage | None,
    ) -> tuple[CanonicalItemRecord | None, dict[str, object]]:
        if not isinstance(intent, InternalExecutionIntent):
            raise TypeError("internal execution admission 必须使用 typed intent")
        if intent.derived_reference is not None:
            if message is not None:
                raise ValueError("摘要派生 admission 不得伪造 runtime notice")
            notice = None
            request_input = {
                "kind": "derived_reference",
                "reference": asdict(intent.derived_reference),
            }
        elif intent.input_reference_json is not None:
            if message is not None:
                raise ValueError("seed/reference admission 不得伪造 runtime notice")
            notice = None
            request_input = {
                "kind": "seed_reference",
                "reference": json.loads(intent.input_reference_json),
            }
        else:
            if not isinstance(message, HumanMessage):
                raise TypeError("internal execution notice 必须是 HumanMessage")
            response_metadata = message.response_metadata or {}
            message_id = response_metadata.get("message_id")
            created_at = response_metadata.get("created_at")
            if message_id != intent.message_id:
                raise ValueError(
                    "internal execution intent 与 message identity 不一致: "
                    f"intent={intent.message_id!r}, message={message_id!r}"
                )
            if not isinstance(created_at, str) or not created_at:
                raise ValueError("internal execution notice 缺少稳定 created_at")
            validate_internal_message(message.content, response_metadata)
            notice_items = self._storage.storage._codec().items_for_message(
                message,
                item_sequence=1,
                message_id=intent.message_id,
                turn_id=None,
                execution_id=intent.execution_id,
                timestamp=created_at,
            )
            if len(notice_items) != 1:
                raise ValueError("internal execution notice 不得展开成多个 canonical item")
            notice = notice_items[0]
            if (
                notice.item_id != intent.notice_item_id
                or notice.semantic_kind != SemanticKind.RUNTIME_NOTICE
                or notice.turn_id is not None
                or notice.turn_scope != TurnScope.PENDING_NEXT_TURN
            ):
                raise ValueError(
                    "internal execution notice 未生成预期的 pending runtime_notice"
                )
            request_input = {"kind": "runtime_notice", "payload": notice.payload}
        return notice, request_input

    def commit_runtime_source_wakeup(
        self, wakeup: RuntimeExecutionWakeup, *, intent: InternalExecutionIntent, message: HumanMessage,
        state_message: PreparedInternalMessage | None = None,
        background: bool = False,
        task_trigger: TaskTrigger,
        dispatch_prerequisite: DispatchPrerequisite | None = None,
    ) -> RuntimeExecutionWakeup:
        if wakeup.execution_id != intent.execution_id:
            raise ValueError("runtime wakeup 与原执行身份不一致")
        notice, _request = self._internal_execution_input(intent, message)
        if notice is None:
            raise ValueError("runtime source wakeup 必须绑定真实 notice")
        queue_input = ExecutionQueueInput(
            execution_binding=intent, message_id=intent.message_id, agent_id=wakeup.agent_id,
            model_plan_id=message.response_metadata["backyard_model_plan_id"],
            queue_dispatch_policy=wakeup.queue_dispatch_policy, gateway_id=wakeup.gateway_id,
            request_id=wakeup.request_id, created_at=wakeup.message_created_at,
            background=background,
            dispatch_prerequisite=dispatch_prerequisite,
        )
        state = None if state_message is None else runtime_context_decision(
            wakeup.session_id, wakeup.thread_id, state_message, source_id=wakeup.source_id,
            item_id="item-rstate_" + intent.message_id.removeprefix("rmsg_"), context_mode="state",
        )
        return self._storage.executions.commit_runtime_source_wakeup(
            notice, wakeup, queue_input=queue_input,
            state_decision=state, state_item=None if state is None else source_lifecycle_item(state),
            task_trigger=task_trigger,
        )

    def runtime_wakeup_for_admission(
        self, session_id: str, thread_id: str, admission_idempotency_key: str,
    ) -> RuntimeExecutionWakeup | None:
        return self._storage.executions.runtime_wakeup_for_admission(session_id, thread_id, admission_idempotency_key)

    def pending_runtime_wakeups(
        self, session_id: str, thread_id: str,
    ) -> tuple[RuntimeExecutionWakeup, ...]:
        return self._storage.executions.pending_runtime_wakeups(session_id, thread_id)

    def runtime_wakeup_message(self, wakeup: RuntimeExecutionWakeup) -> HumanMessage:
        item = self._storage.executions.runtime_wakeup_input(wakeup)
        message = self._storage.storage._codec().from_dict(self._storage.storage._codec().project_message((item,)))
        if not isinstance(message, HumanMessage):
            raise TypeError("runtime wakeup canonical projection 必须是 HumanMessage")
        return message.model_copy(update={"response_metadata": {**message.response_metadata,
            "message_id": message.id, "created_at": wakeup.message_created_at, "updated_at": wakeup.message_created_at}})

    def submit_execution_pending_source(self, decision: ApplySourceLifecycleDecision) -> None:
        """现有 execution 的 pending 来源沿 Session lease 提交，不新建 Job/Turn。"""
        if decision.execution_id is None or decision.decision_kind != "observe_pending":
            raise ValueError("execution pending source 缺少真实 execution 或 pending 决策")
        owner = decision.owner
        admission = self._storage.executions.execution_admission(owner.session_id, thread_id=owner.thread_id, execution_id=decision.execution_id)
        with closing(SessionControlStore(self._storage.storage._path_resolver.resolve_session_node(owner.session_id) / CONTROL_DATABASE_NAME)) as control:
            lease = control.create_or_get_lease(
                operation_kind="context_control", operation_identity=f"source:{decision.source_id}",
                preimage_hash=sha256_jcs({
                    "owner": {"session_id": owner.session_id, "thread_id": owner.thread_id},
                    "execution_id": admission.execution_id, "decision": asdict(decision),
                }).rsplit(":", 1)[1], recovery_ref=decision.item_id,
            )
            if lease.state == "active":
                lease = control.mark_lease_settling(lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token)
            if lease.state not in {"settling", "completed"}:
                raise RuntimeError("execution pending source lease 已失效")
            self.consume_mutation_intent(decision)
            # 通知可能在本次模型仍有输出时提交。保留正在配对的工具和追加位置，
            # 只让下一次准备失去复用前缀的资格。
            if (writes := self.active_writes()) is not None and writes.owner == (owner.session_id, owner.thread_id):
                writes.selection.origin = None
            if lease.state == "settling":
                control.settle_lease(lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token, outcome="completed")

    def register_execution_source(
        self, admission: ExecutionAdmission, *, source_id: str, message_id: str, message: PreparedInternalMessage,
    ) -> None:
        """执行附加来源只绑定当前 execution，不创建新 admission 或 Job。"""
        self._storage.executions.execution_admission(
            admission.session_id, thread_id=admission.thread_id, execution_id=admission.execution_id,
        )
        kind = message.metadata["structured_prompt_kind"]
        decision = ApplySourceLifecycleDecision(
            owner=MutationIntentOwner(session_id=admission.session_id, thread_id=admission.thread_id),
            source_id=source_id, source_kind=kind, name=kind,
            decision_kind="observe_pending", revision=sha256_jcs(message.content), pending_only=True,
            content=message.content, item_id=f"item-{message_id}",
            execution_id=admission.execution_id, turn_scope="ambient",
            extensions={"backyard.checkpoint.annotations": {
                "extension_version": "1", "protection": "public", "value": dict(message.metadata),
            }},
        )
        self.submit_execution_pending_source(decision)

    def _local_seed_content(self, session_id: str, thread_id: str, reference: Mapping[str, object]) -> str:
        with closing(SessionControlStore(
            self._storage.storage._path_resolver.resolve_session_node(session_id) / CONTROL_DATABASE_NAME,
        )) as control:
            record = control.get_thread_creation_record(reference["creation_idempotency_key"])
            if record.child_thread_id != thread_id:
                raise RuntimeError("seed reference 与当前 child thread 不一致")
            frozen = frozen_thread_seed(record)
            if frozen.reference != reference:
                raise RuntimeError("seed reference 与冻结 creation preimage 不一致")
            return frozen.message.content

    def internal_seed_source(self, session_id: str, thread_id: str, execution_id: str) -> ContextSourceSnapshot | None:
        with self._storage.storage.open_read_snapshot(session_id, thread_id) as snapshot:
            frozen = self._storage.executions.read_internal_admission(
                snapshot.connection, execution_id=execution_id, current_owner=(session_id, thread_id),
            )
            request = frozen.preimage["input"]
            if request["kind"] != "seed_reference":
                return None
            reference = request["reference"]
            source_id = f"thread-seed:{reference['creation_idempotency_key']}"
            revision = sha256_jcs(reference)
            execution_owner = (frozen.preimage["session_id"], frozen.preimage["thread_id"])
            imported = execution_owner != (session_id, thread_id)
            if imported:
                row = snapshot.connection.execute(
                    "SELECT assembly_id FROM context_assemblies WHERE execution_id=? "
                    "AND session_id=? AND thread_id=? AND status='terminal' ORDER BY rowid DESC LIMIT 1",
                    (execution_id, *execution_owner),
                ).fetchone()
                if row is None:
                    raise RuntimeError("source-mismatch: fork seed 缺少本地冻结 assembly")
                assembly, _audit = self._storage.assemblies._read_context_assembly_connection(
                    snapshot.connection, session_id, thread_id, assembly_id=row[0], checkpoint_ns="",
                )
                seed_ids = {source.contribution_id for source in assembly.contributions
                            if source.source_kind == "thread_task_seed" and source.source_revision == revision
                            and source.source_binding is not None and source.source_binding.source_ref == source_id}
                selected = tuple(entry for entry in assembly.selection
                                 if entry.included and entry.contribution_id in seed_ids)
                if len(selected) != 1 or selected[0].detail_ref is None:
                    raise RuntimeError("source-mismatch: fork seed 与冻结 reference selection 不一致")
                content = self.read_context_plan_detail(
                    session_id, thread_id, detail_ref=selected[0].detail_ref, snapshot=snapshot,
                )["detail"]
                if not isinstance(content, str):
                    raise TypeError("fork seed detail 必须是冻结文本")
        if not imported:
            content = self._local_seed_content(session_id, thread_id, reference)
        return ContextSourceSnapshot(
            descriptor=ContextSourceDescriptor(
                source_id=source_id,
                source_kind="thread_task_seed", name="冻结委派任务", description="初始 execution 请求输入",
                internal_locator=reference["creation_idempotency_key"], root_placement="tail_only",
            ),
            revision=revision, content=content,
            applied_revision=None, tracked=False,
        )

    def execution_output(self, session_id: str, thread_id: str, execution_id: str, *, final_only: bool = False) -> tuple[str, InternalDisplayProvenance]:
        return self._storage.executions.execution_output(session_id, thread_id, execution_id, final_only=final_only)

    def cold_execution_observations(self, session_id: str, thread_id: str, *, job_ids: list[str] | None = None, turn_id: str | None = None) -> list[dict[str, str]]:
        return self._storage.executions.cold_execution_observations(session_id, thread_id, job_ids=job_ids, turn_id=turn_id)

    def read_legacy_execution_steering_settlement(
        self, session_id: str, thread_id: str, *, execution_id: str, operation_id: str,
    ) -> tuple[Literal["applied", "not_applied"], str] | None:
        return self._storage.executions.read_legacy_execution_steering_settlement(
            session_id, thread_id, execution_id=execution_id, operation_id=operation_id,
        )

    def runtime_execution_outcome(self, session_id: str, thread_id: str, execution_id: str) -> str:
        return self._storage.executions.runtime_execution_outcome(session_id, thread_id, execution_id)

    def turn_execution_states(
        self, session_id: str, thread_id: str, turn_ids: Collection[str],
    ) -> dict[str, TurnExecutionState]:
        return self._storage.executions.turn_execution_states(session_id, thread_id, turn_ids)

    def execution_progress(self, session_id: str, thread_id: str, *, job_id: str, execution_id: str) -> RuntimeExecutionProgress:
        return self._storage.executions.execution_progress(session_id, thread_id, job_id=job_id, execution_id=execution_id)

    def claim_runtime_wakeup(self, wakeup: RuntimeExecutionWakeup) -> int:
        return self._storage.executions.claim_runtime_wakeup(wakeup)

    def runtime_wakeup_dispatch_settled(self, wakeup: RuntimeExecutionWakeup) -> bool:
        return self._storage.executions.runtime_wakeup_dispatch_settled(wakeup)

    def runtime_wakeup_dispatch_receipt(self, wakeup: RuntimeExecutionWakeup) -> str | None:
        return self._storage.executions.runtime_wakeup_dispatch_receipt(wakeup)

    def finish_runtime_wakeup(
        self, wakeup: RuntimeExecutionWakeup, *, dispatch_generation: int,
        receipt: dict[str, object] | None = None, error: str | None = None,
    ) -> None:
        self._storage.executions.finish_runtime_wakeup(
            wakeup, dispatch_generation=dispatch_generation, receipt=receipt, error=error,
        )

    def accept_seed_turn(
        self, session_id: str, *, thread_id: str, execution_id: str, queue_input: ExecutionQueueInput,
        reference: dict[str, object], message: HumanMessage,
    ) -> None:
        """从创建 owner 的冻结 seed 建立唯一任务根，并保留引用用于审计。"""
        binding = queue_input.execution_binding
        if not isinstance(binding, TurnExecutionIdentity):
            raise TypeError("seed 必须绑定任务 Turn")
        seed, _ = self._internal_execution_input(
            InternalExecutionIntent(queue_input.message_id, execution_id, binding.admission_idempotency_key), message,
        )
        if seed is None:
            raise RuntimeError("seed 缺少 canonical 输入")
        self.accept_turn(
            session_id, thread_id=thread_id, accepted_ingress_id=None, job_id=binding.job_id,
            acceptance_idempotency_key=binding.admission_idempotency_key,
            admission_idempotency_key=binding.admission_idempotency_key,
            turn_id=binding.turn_id, initial_execution_id=execution_id, root_item_id=seed.item_id,
            payload_kind="structured_content",
            payload={"trigger": "seed", "source_id": f"thread-seed:{reference['creation_idempotency_key']}",
                     "input": seed.payload, "reference": reference},
            extensions=seed.extensions, provenance_relations=seed.provenance_relations, queue_input=queue_input,
        )

    def accept_turn(
        self,
        session_id: str,
        *,
        thread_id: str,
        accepted_ingress_id: str | None,
        acceptance_idempotency_key: str,
        job_id: str,
        admission_idempotency_key: str,
        payload: object,
        payload_kind: str = "text",
        checkpoint_ns: str = "",
        branch_id: str | None = None,
        turn_id: str | None = None,
        turn_ordinal: int | None = None,
        root_item_id: str | None = None,
        initial_execution_id: str | None = None,
        extensions: Mapping[str, object] | None = None,
        source_session_id: str | None = None,
        source_accepted_ingress_id: str | None = None,
        source_acceptance_idempotency_key: str | None = None,
        provenance_relations: tuple[ItemProvenanceRelation, ...] = (),
        replay_of_turn_id: str | None = None,
        identity_origin: str = "runtime",
        queue_input: ExecutionQueueInput | None = None,
    ) -> dict[str, object]:
        """在 checkpoint owner 内接受独立对话任务并建立 Turn。"""
        return self._storage.executions.accept_turn(
            session_id,
            thread_id=thread_id,
            accepted_ingress_id=accepted_ingress_id,
            acceptance_idempotency_key=acceptance_idempotency_key,
            job_id=job_id,
            admission_idempotency_key=admission_idempotency_key,
            payload=payload,
            payload_kind=payload_kind,
            checkpoint_ns=checkpoint_ns,
            branch_id=branch_id,
            turn_id=turn_id,
            turn_ordinal=turn_ordinal,
            root_item_id=root_item_id,
            initial_execution_id=initial_execution_id,
            extensions=extensions,
            source_session_id=source_session_id,
            source_accepted_ingress_id=source_accepted_ingress_id,
            source_acceptance_idempotency_key=source_acceptance_idempotency_key,
            provenance_relations=provenance_relations,
            replay_of_turn_id=replay_of_turn_id,
            identity_origin=identity_origin,
            queue_input=queue_input,
        )

    def commit_tool_result(
        self, *, session_id: str, thread_id: str, job_id: str,
        completion: ToolResultCompletion, recovery: ToolResultRecovery | None = None,
        checkpoint_ns: str = "",
    ) -> CanonicalItemRecord | None:
        """工具终态始终解析原 Job 的 durable admission，不借用后继请求上下文。"""
        if checkpoint_ns:
            raise ValueError(f"canonical 工具终态不接受非空 checkpoint_ns: {checkpoint_ns!r}")
        admission = self.execution_admission_for_job(
            session_id, thread_id=thread_id, job_id=job_id, checkpoint_ns=checkpoint_ns,
        )
        return self._storage.executions.commit_tool_result(
            admission, completion, recovery=recovery, checkpoint_ns=checkpoint_ns,
        )

    def execution_for_turn(
        self,
        session_id: str,
        *,
        turn_id: str,
        thread_id: str,
        checkpoint_ns: str = "",
    ) -> str:
        return self._storage.executions.execution_for_turn(
            session_id,
            turn_id=turn_id,
            thread_id=thread_id,
            checkpoint_ns=checkpoint_ns,
        )

    def execution_admission_for_job(
        self,
        session_id: str,
        *,
        thread_id: str,
        job_id: str,
        checkpoint_ns: str = "",
    ) -> ExecutionAdmission:
        return self._storage.executions.execution_admission_for_job(
            session_id,
            thread_id=thread_id,
            job_id=job_id,
            checkpoint_ns=checkpoint_ns,
        )

    def read_resumable_model_call(self, admission: ExecutionAdmission, model_call_id: str, *, carrier_items: tuple[CanonicalItemRecord, ...]) -> tuple[ModelCallRecord, str] | None:
        return self._storage.executions.read_resumable_model_call(admission, model_call_id, carrier_items=carrier_items)

    def execution_admission(
        self,
        session_id: str,
        *,
        thread_id: str,
        execution_id: str,
        checkpoint_ns: str = "",
    ) -> ExecutionAdmission:
        return self._storage.executions.execution_admission(
            session_id,
            thread_id=thread_id,
            execution_id=execution_id,
            checkpoint_ns=checkpoint_ns,
        )

    def dispatch_replay(
        self,
        session_id: str,
        *,
        thread_id: str,
        turn_id: str,
        checkpoint_ns: str = "",
    ) -> str:
        """通过 Saver 绑定原 Turn dispatch，不创建新的 Turn。"""
        return self._storage.executions.dispatch_replay(
            session_id,
            thread_id=thread_id,
            turn_id=turn_id,
            checkpoint_ns=checkpoint_ns,
        )

    def register_model_call(
        self,
        session_id: str,
        *,
        thread_id: str,
        execution_id: str,
        model_call_id: str,
        attempt: int,
        provider: str,
        provider_request_id: str | None = None,
        previous_model_call_id: str | None = None,
        assembly_id: str | None = None,
        dispatch_state: str = "ready",
        checkpoint_ns: str = "",
        writer_connection: sqlite3.Connection | None = None,
    ) -> bool | None:
        return self._storage.executions.register_model_call(
            session_id,
            thread_id=thread_id,
            execution_id=execution_id,
            model_call_id=model_call_id,
            attempt=attempt,
            provider=provider,
            provider_request_id=provider_request_id,
            previous_model_call_id=previous_model_call_id,
            assembly_id=assembly_id,
            dispatch_state=dispatch_state,
            checkpoint_ns=checkpoint_ns, writer_connection=writer_connection,
        )

    def update_model_call_outcome(
        self,
        session_id: str,
        *,
        thread_id: str,
        model_call_id: str,
        outcome: str,
        dispatch_state: str | None = None,
        provider_received: bool | None = None,
        checkpoint_ns: str = "",
        exclude_output: bool = False,
        writer_connection: sqlite3.Connection | None = None,
    ) -> None:
        self._storage.executions.update_model_call_outcome(
            session_id,
            thread_id=thread_id,
            model_call_id=model_call_id,
            outcome=outcome,
            dispatch_state=dispatch_state,
            provider_received=provider_received,
            checkpoint_ns=checkpoint_ns, writer_connection=writer_connection,
            exclude_output=exclude_output,
        )

    def job_settlement(
        self, session_id: str, *, thread_id: str, job_id: str,
    ) -> tuple[ExecutionAdmission, ExecutionTerminalResult | None]:
        return self._storage.executions.job_settlement(session_id, thread_id=thread_id, job_id=job_id)

    def execution_terminal_result(
        self, admission: ExecutionAdmission, *, checkpoint_ns: str = "",
    ) -> ExecutionTerminalResult | None:
        """读取精确准入已提交的执行终态，不触发恢复或写入。"""
        return self._storage.executions.execution_terminal_result(admission, checkpoint_ns=checkpoint_ns)

    def converge_execution(
        self,
        session_id: str,
        *,
        thread_id: str,
        turn_id: str | None,
        execution_id: str,
        outcome: str,
        turn_status: str | None,
        items: Sequence[CanonicalItemRecord] = (),
        final_item_id: str | None = None,
        assembly_id: str | None = None,
        checkpoint_ns: str = "",
        loss_reason: str | None = None,
        failure: Mapping[str, object] | None = None,
        completion_deadline: datetime | None = None,
        interrupt_request_id: str | None = None,
    ) -> int:
        """通过 Saver 原子收敛 execution、output item、assembly 与 Turn。"""
        return self._storage.executions.converge_execution(
            session_id,
            thread_id=thread_id,
            turn_id=turn_id,
            execution_id=execution_id,
            outcome=outcome,
            turn_status=turn_status,
            items=items,
            final_item_id=final_item_id,
            assembly_id=assembly_id,
            checkpoint_ns=checkpoint_ns,
            loss_reason=loss_reason,
            failure=failure,
            completion_deadline=completion_deadline,
            interrupt_request_id=interrupt_request_id,
        )

    def resume_turn(
        self,
        session_id: str,
        *,
        turn_id: str,
        thread_id: str,
        job_id: str,
        checkpoint_ns: str = "",
        pause_id: str | None = None,
        expected_execution_id: str | None = None,
        resume_notice: ApplySourceLifecycleDecision | None = None,
    ) -> dict[str, object]:
        return self._storage.executions.resume_turn(
            session_id,
            turn_id=turn_id,
            thread_id=thread_id,
            job_id=job_id,
            checkpoint_ns=checkpoint_ns, pause_id=pause_id,
            expected_execution_id=expected_execution_id, resume_notice=resume_notice,
        )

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
        """通过 Saver 记录 provider dispatch 后丢失的 execution。"""
        return self._storage.executions.mark_execution_lost(
            session_id,
            turn_id=turn_id,
            thread_id=thread_id,
            execution_id=execution_id,
            checkpoint_ns=checkpoint_ns,
            reason=reason,
            failure=failure,
        )
