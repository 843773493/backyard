"""聚合 Thread rollout 执行队列、协调领取与持有权，并投影待处理请求。"""
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from app.abstractions.execution_queue import ExecutionQueueLoad, ExecutionQueueOwner
from app.core.path_utils import get_session_path_resolver
from app.core.phase_observer import observe_phase
from app.core.session_lifecycle_gate import (
    NavigationTopologyGate,
    SessionLifecycleGate,
    ThreadExecutionHolderGate,
)
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.execution_admission import TurnExecutionIdentity
from app.domain.itemized.execution_queue import (
    ComposerPendingRecord,
    ComposerQueuePage,
    ExecutionQueueDispatch,
    ExecutionQueueInput,
    ExecutionQueuePause,
    ExecutionQueueRecord,
    ExecutionQueueSnapshot,
    ExecutionQueueStart,
    QueueOrderConflictError,
    QueueWithdrawal,
    QueueWithdrawalScope,
)
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.records import RuntimeNoticePayload, task_input_notice
from app.domain.session_stop import ThreadInterruptBinding
from app.schemas.internal_v2.attachment import AttachmentRef
from app.schemas.internal_v2.message import MessageDTO
from app.schemas.internal_v2.pending_request import (
    PendingRequestControl,
    PendingRequestDTO,
    PendingRequestListDTO,
    PendingRequestSummaryListDTO,
)
from app.services.business.message_display import project_message_for_display
from app.services.mapping.message_content import accepted_message_to_dto
from app.services.mapping.user_message_content_projection import (
    user_content_projection,
)


class ExecutionQueueClaim:
    """持有精确 Thread 的 OS 执行权，直到所有写入与终态结算完成。"""

    def __init__(self, record: ExecutionQueueRecord, holder, owner: ExecutionQueueOwner,
                 first_user_input: Callable[[str, str, str, str | None, tuple[str, int, str]], None] | None,
                 composer_input: PendingRequestDTO | None) -> None:
        self._composer_input = composer_input
        self.record = record
        self._holder = holder
        self._owner = owner
        self._closed = False
        self._first_user_input = first_user_input

    def take_composer_input(self) -> PendingRequestDTO:
        if self._composer_input is None:
            raise RuntimeError("该领取不存在尚未消费的 Composer 输入")
        value, self._composer_input = self._composer_input, None
        return value

    async def start(self, *, completed_execution_id: str | None = None) -> ExecutionQueueStart:
        if self._closed:
            raise RuntimeError("执行 holder 已释放")
        record = self.record
        admission = record.cursor.admission
        started = await asyncio.to_thread(
            self._owner.start_execution_queue, admission.session_id, admission.thread_id,
            job_id=admission.job_id, claim_owner=record.claim_owner, claim_generation=record.claim_generation,
            completed_execution_id=completed_execution_id,
        )
        if started.first_input is not None and self._first_user_input is not None:
            self._first_user_input(admission.session_id, admission.thread_id, record.input.agent_id,
                                   record.input.gateway_id, started.first_input)
        await observe_phase(admission.job_id, "execution.queue.started", details={
            "session_id": admission.session_id, "thread_id": admission.thread_id,
            "execution_id": admission.execution_id, "claim_generation": record.claim_generation,
        })
        return started

    async def close(self) -> None:
        if not self._closed:
            self._closed = True
            await self._holder.__aexit__(None, None, None)


class ExecutionQueueService:
    """执行事实始终归 rollout owner，本服务不另存队列或消息正文。"""

    def __init__(self, *, sessions_dir: Path, owner: ExecutionQueueOwner,
                 input_reader: Callable[[PendingRequestControl], MessageDTO],
                 first_user_input: Callable[[str, str, str, str | None, tuple[str, int, str]], None] | None = None) -> None:
        self._path_resolver = get_session_path_resolver(sessions_dir)
        self._owner = owner
        self._input_reader = input_reader
        self._first_user_input = first_user_input
        self._holder = ThreadExecutionHolderGate(sessions_dir)
        self._topology_gate = NavigationTopologyGate(sessions_dir)
        self._session_gate = SessionLifecycleGate(sessions_dir)
        self._claim_owner = uuid4().hex

    def _legacy_path(self, session_id: str) -> Path:
        return self._path_resolver.resolve_session_node_for_runtime(session_id) / "pending_requests.json"

    def _require_current_input(self, session_id: str) -> None:
        if self._legacy_path(session_id).exists():
            raise RuntimeError(
                f"pending-migration-required: session_id={session_id}; "
                "当前版本未登记旧 pending 输入转换，原件保持不变"
            )

    def _scope(self, session_id: str) -> tuple[int, tuple[MutationIntentOwner, ...]]:
        self._require_current_input(session_id)
        return self._owner.execution_queue_scope(session_id)

    def _snapshots(
        self, owners: tuple[MutationIntentOwner, ...], *, include_composer_payloads: bool = False,
    ) -> tuple[tuple[MutationIntentOwner, ExecutionQueueSnapshot], ...]:
        snapshots = []
        for owner in owners:
            with self._access(owner.session_id, owner.thread_id, "read_control"):
                snapshots.append((owner, self._owner.execution_queue_snapshot(
                    owner.session_id, owner.thread_id, validate_inputs=True, include_composer_payloads=include_composer_payloads,
                )))
        return tuple(snapshots)

    def _read_scope(
        self, session_id: str, thread_id: str | None = None, *, include_composer_payloads: bool = False,
    ) -> tuple[int, tuple[tuple[MutationIntentOwner, ExecutionQueueSnapshot], ...]]:
        base, owners = (self._scope(session_id) if thread_id is None
                        else (0, (MutationIntentOwner(session_id, thread_id),)))
        snapshots = self._snapshots(owners, include_composer_payloads=include_composer_payloads)
        return base + sum(snapshot.revision for _, snapshot in snapshots), snapshots

    @staticmethod
    @contextmanager
    def _access(session_id: str, thread_id: str, stage: str) -> Iterator[None]:
        """API 诊断按逻辑 owner 定位；原生路径与未校验正文只保留在原因链。"""
        try:
            yield
        except QueueOrderConflictError:
            raise
        except Exception as error:
            detail = (f"session_id={session_id}, thread_id={thread_id}, artifact=execution_queue, "
                      f"stage={stage}, error={type(error).__name__}")
            if isinstance(error, OSError):
                raise type(error)(error.errno, f"{detail}, errno={error.errno}") from error
            if isinstance(error, json.JSONDecodeError):
                detail += f", line={error.lineno}, column={error.colno}"
            raise RuntimeError(detail) from error

    async def record(self, session_id: str, thread_id: str, job_id: str) -> ExecutionQueueRecord:
        return await asyncio.to_thread(self._owner.execution_queue_record, session_id, thread_id, job_id)

    async def dispatch(self, session_id: str, thread_id: str, job_id: str) -> tuple[ExecutionQueueDispatch, int]:
        def read() -> tuple[ExecutionQueueDispatch, int]:
            target = self._owner.execution_queue_dispatch(session_id, thread_id, job_id)
            return target, target.revision

        return await run_sync_shielded(read)

    async def _workspace_snapshots(self) -> tuple[tuple[MutationIntentOwner, ExecutionQueueSnapshot], ...]:
        snapshots = []
        nodes = await run_sync_shielded(self._path_resolver.list_nodes)
        for candidate in nodes:
            if candidate.kind != "session" or candidate.state != "active":
                continue
            async with AsyncExitStack() as admission:
                async with self._topology_gate.shared():
                    await admission.enter_async_context(self._session_gate.shared(candidate.node_id))
                    try:
                        current = await run_sync_shielded(self._path_resolver.get_node, candidate.node_id)
                    except KeyError:
                        # 枚举后删除已提交；不能再打开该 owner 的物理目录。
                        continue
                    if current.state != "active":
                        continue
                # 删除必须等原 worker 关闭全部读取句柄；取消也不能提前归还 guard。
                _, current = await run_sync_shielded(self._read_scope, candidate.node_id)
                snapshots.extend(current)
        return tuple(snapshots)

    async def records(self, session_id: str | None = None) -> tuple[ExecutionQueueRecord, ...]:
        if session_id is None:
            snapshots = await self._workspace_snapshots()
        else:
            _, snapshots = await run_sync_shielded(self._read_scope, session_id)
        return tuple(record for _owner, snapshot in snapshots for record in snapshot.records)

    async def unpaused_composer_inputs(self) -> tuple[ComposerPendingRecord, ...]:
        return tuple(
            entry for _, snapshot in await self._workspace_snapshots() if snapshot.pause is None
            for entry in snapshot.entries if isinstance(entry, ComposerPendingRecord)
        )

    async def blocks_idle(self, session_id: str, thread_id: str) -> bool:
        return await run_sync_shielded(self._owner.execution_queue_blocks_idle, session_id, thread_id)

    async def head(self, session_id: str, thread_id: str) -> ComposerPendingRecord | ExecutionQueueRecord | None:
        return await run_sync_shielded(self._owner.execution_queue_head, session_id, thread_id)

    async def editable_attachments(self, session_id: str, thread_id: str, message_id: str) -> list[AttachmentRef] | None:
        with self._access(session_id, thread_id, "read_control"):
            frozen = await run_sync_shielded(self._owner.editable_composer_input, session_id, thread_id, message_id)
        if frozen is None:
            return None
        payload = frozen.payload
        display = (user_content_projection(payload["content"], payload)
                   if isinstance(payload, dict) else user_content_projection(payload))
        return [AttachmentRef.model_validate(reference) for reference in display.attachments]

    async def withdraw_composer_inputs(
        self, session_id: str, thread_id: str, message_ids: tuple[str, ...], *, for_edit: bool = False, scope: QueueWithdrawalScope = "owner",
    ) -> QueueWithdrawal:
        return await run_sync_shielded(
            self._owner.withdraw_composer_inputs, session_id, thread_id, message_ids, for_edit=for_edit, scope=scope,
        )

    async def withdraw_composer(self, entry: ComposerPendingRecord) -> None:
        results = await self.withdraw_composer_inputs(entry.session_id, entry.thread_id, (entry.message_id,))
        if results.outcomes.get(entry.message_id) != "withdrawn":
            raise QueueOrderConflictError("Composer 输入已不再等待")

    async def startup_state(self, session_id: str, thread_id: str) -> tuple[tuple[ExecutionQueuePause, ...], tuple[ExecutionQueueRecord, ...]]:
        """只取本次恢复对象的一致快照，不因兄弟 Thread 的故障阻塞本项。"""
        async with self._session_gate.shared(session_id):
            self._require_current_input(session_id)
            _, snapshots = await run_sync_shielded(self._read_scope, session_id, thread_id)
        pauses = tuple(snapshot.pause for _, snapshot in snapshots if snapshot.pause is not None)
        records = tuple(record for _, snapshot in snapshots for record in snapshot.records)
        return pauses, records

    async def pause_state(self, session_id: str, thread_id: str) -> ExecutionQueuePause | None:
        return await run_sync_shielded(self._owner.execution_queue_pause, session_id, thread_id)

    async def bind_thread_interrupt(self, session_id: str, thread_id: str, *,
                                    operation_id: str, binding: ThreadInterruptBinding) -> ThreadInterruptBinding:
        return await run_sync_shielded(
            self._owner.bind_thread_interrupt, session_id, thread_id, operation_id=operation_id, binding=binding,
        )

    async def pause(
        self, session_id: str, thread_id: str, *, execution_id: str | None, operation_id: str | None = None,
        expected_head: str | None = None, completed_execution_id: str | None = None,
    ) -> ExecutionQueuePause | None:
        return await run_sync_shielded(
            self._owner.pause_execution_queue, session_id, thread_id, execution_id=execution_id, operation_id=operation_id,
            expected_head=expected_head, completed_execution_id=completed_execution_id,
        )

    async def resume(self, session_id: str, thread_id: str, *, pause_id: str, continuation_job_id: str | None = None) -> None:
        await run_sync_shielded(self._owner.resume_execution_queue, session_id, thread_id,
                                pause_id=pause_id, continuation_job_id=continuation_job_id)

    async def snapshot_version(self, session_id: str, *, thread_id: str | None = None) -> int:
        if thread_id is not None:
            with self._access(session_id, thread_id, "read_revision"):
                return await asyncio.to_thread(self._owner.execution_queue_revision, session_id, thread_id)
        return await asyncio.to_thread(self._revision_sum, session_id)

    def _revision_sum(self, session_id: str) -> int:
        revision, owners = self._scope(session_id)
        for owner in owners:
            with self._access(owner.session_id, owner.thread_id, "read_revision"):
                revision += self._owner.execution_queue_revision(owner.session_id, owner.thread_id)
        return revision

    @staticmethod
    def _control(record: ExecutionQueueRecord, *, position: int, snapshot_version: int) -> PendingRequestControl:
        admission = record.cursor.admission
        frozen = record.input
        binding = frozen.execution_binding
        return PendingRequestControl(
            job_id=admission.job_id, execution_binding=binding, message_id=frozen.message_id,
            session_id=admission.session_id, thread_id=admission.thread_id,
            turn_id=binding.turn_id if isinstance(binding, TurnExecutionIdentity) else None,
            agent_id=frozen.agent_id, gateway_id=frozen.gateway_id, request_id=frozen.request_id,
            queue_dispatch_policy=record.queue_dispatch_policy, enqueue_sequence=record.cursor.commit_id,
            position=position, status="queued", snapshot_version=snapshot_version,
            created_at=datetime.fromisoformat(frozen.created_at), updated_at=datetime.fromisoformat(record.updated_at),
        )

    async def read_input(self, record: ExecutionQueueRecord, *, position: int, snapshot_version: int) -> PendingRequestDTO:
        reference = self._control(record, position=position, snapshot_version=snapshot_version)
        with self._access(reference.session_id, reference.thread_id, "project_input"):
            message = await run_sync_shielded(self._input_reader, reference)
        return self._project_input(record, reference, message)

    @staticmethod
    def _project_input(record: ExecutionQueueRecord, reference: PendingRequestControl, message: MessageDTO) -> PendingRequestDTO:
        if (message.session_id, message.thread_id, message.message_id) != (
            reference.session_id, reference.thread_id, reference.message_id,
        ):
            raise RuntimeError("canonical 输入与执行队列 owner 不一致")
        return PendingRequestDTO(
            **reference.model_dump(), content=message.content, attachments=message.attachments,
            reorderable=record.reorderable, withdrawable=isinstance(reference.execution_binding, TurnExecutionIdentity),
            execution_id=record.cursor.admission.execution_id,
            task_trigger=record.task_trigger,
            message_created_at=message.created_at.isoformat(),
            message_metadata={**message.metadata, "backyard_model_plan_id": record.input.model_plan_id},
        )

    async def project(self, record: ExecutionQueueRecord, *, position: int, snapshot_version: int) -> PendingRequestDTO:
        request = await self.read_input(record, position=position, snapshot_version=snapshot_version)
        display = project_message_for_display(request.content, request.message_metadata)
        return request.model_copy(update={
            "content": display.content,
            "attachments": request.attachments if display.visible else [],
            "message_metadata": display.metadata,
        })

    def _project_composer(self, entry: ComposerPendingRecord, *, position: int, version: int,
                          waiting_reason: str | None = None, paused: bool = False, idle_pause: bool = False) -> PendingRequestDTO:
        frozen = entry.projection_input
        assert frozen is not None  # 只有完整展示快照读取待发正文。
        payload = frozen.payload
        source = "follow_up" if entry.background_result else {
            "user": None, "collaboration": "communication", "persistent_task": "persistent_task",
        }[entry.source]
        if source is not None:
            notice = task_input_notice(payload)
            display_part = None if isinstance(notice, str) else RuntimeNoticePayload.from_dict(notice).display_part
            display = user_content_projection(display_part.text if display_part else {
                "communication": "协作消息", "persistent_task": "持久任务", "follow_up": "后台结果",
            }[source])
        else:
            display = (user_content_projection(payload["content"], payload)
                       if isinstance(payload, dict) else user_content_projection(payload))
        user_input = source is None
        ordinary = not (entry.pending_steering or entry.steering_not_applied)
        return PendingRequestDTO(
            job_id=None, turn_id=None, execution_binding=None, operation_id=entry.operation_id,
            session_id=entry.session_id, thread_id=entry.thread_id, message_id=entry.message_id,
            queue_dispatch_policy=entry.queue_dispatch_policy, enqueue_sequence=entry.received_commit_id,
            reorderable=ordinary and not entry.background_result,
            withdrawable=user_input or entry.source == "persistent_task" or (entry.source == "collaboration" and ordinary),
            editable=user_input and (not entry.pending_steering or idle_pause),
            steerable=(user_input or entry.source_steerable) and ordinary and not paused,
            pending_steering=entry.pending_steering, steering_not_applied=entry.steering_not_applied,
            position=position, snapshot_version=version, agent_id=frozen.agent_id,
            waiting_reason=waiting_reason,
            gateway_id=frozen.gateway_id, request_id=frozen.request_id, created_at=datetime.fromisoformat(entry.created_at),
            updated_at=datetime.fromisoformat(entry.updated_at), content=display.visible_text,
            task_trigger=source,
            attachments=[AttachmentRef.model_validate(ref) for ref in display.attachments],
            message_created_at=frozen.created_at,
            message_metadata={"updated_at": frozen.created_at, "backyard_model_plan_id": frozen.model_plan_id,
                              **({"message_skills": list(display.skills)} if display.skills else {}),
                              **({"message_plugins": list(display.plugins)} if display.plugins else {})},
        )

    @staticmethod
    def _pending(entry: ExecutionQueueRecord | ComposerPendingRecord) -> bool:
        return isinstance(entry, ComposerPendingRecord) or entry.phase == "queued"

    async def load(self, session_id: str, *, thread_id: str | None = None, include_composer_payloads: bool = False) -> ExecutionQueueLoad:
        version, snapshots = await run_sync_shielded(
            self._read_scope, session_id, thread_id, include_composer_payloads=include_composer_payloads,
        )
        return ExecutionQueueLoad(
            tuple(entry for _owner, snapshot in snapshots for entry in snapshot.entries if self._pending(entry)),
            version,
        )

    async def source_entries(
        self, session_id: str, source_owner: str,
    ) -> AsyncIterator[ExecutionQueueRecord | ComposerPendingRecord]:
        _, owners = await run_sync_shielded(self._scope, session_id)
        for owner in owners:
            after = 0
            while page := await run_sync_shielded(
                self._owner.execution_queue_source_page, session_id, owner.thread_id, source_owner,
                after=after, limit=32,
            ):
                for after, entry in page:
                    yield entry

    @asynccontextmanager
    async def deleting_thread_entries(
        self, session_id: str, thread_id: str,
    ) -> AsyncIterator[tuple[ExecutionQueueRecord | ComposerPendingRecord, ...]]:
        # 删除已关闭新派发。旧执行仍持有原生锁时保留原件，允许同一删除重试。
        async with self._holder.lock_for(session_id, thread_id) as holder:
            if not holder.acquired:
                raise RuntimeError(f"Thread 删除仍有执行 owner: session_id={session_id}, thread_id={thread_id}")
            with self._access(session_id, thread_id, "delete_settlement"):
                snapshot = await run_sync_shielded(
                    self._owner.execution_queue_snapshot, session_id, thread_id, validate_inputs=True,
                )
            yield snapshot.entries

    async def load_summaries(self, session_id: str, *, limit: int, thread_id: str) -> PendingRequestSummaryListDTO:
        if not 1 <= limit <= 8:
            raise ValueError("待处理摘要 limit 必须在 1..8 范围内")
        with self._access(session_id, thread_id, "read_job_summary"):
            return await run_sync_shielded(self._owner.execution_queue_job_summary, session_id, thread_id, limit=limit)

    @staticmethod
    def _active_job(entries: tuple[ExecutionQueueRecord | ComposerPendingRecord, ...]) -> str | None:
        return next((entry.cursor.admission.job_id for entry in entries if isinstance(entry, ExecutionQueueRecord)
                     and entry.phase in {"claimed", "started"}), None)

    async def snapshot(
        self, session_id: str, thread_id: str | None, *, after_commit: int | None = None,
        expected_revision: int | None = None,
    ) -> PendingRequestListDTO:
        page: ComposerQueuePage | None = None
        if thread_id is None:
            version, snapshots = await run_sync_shielded(self._read_scope, session_id, include_composer_payloads=True)
            entries = tuple(entry for _owner, snapshot in snapshots for entry in snapshot.entries)
            recoverable = tuple(entry for _owner, snapshot in snapshots for entry in snapshot.recoverable_inputs)
            pauses = {owner.thread_id: snapshot.pause for owner, snapshot in snapshots if snapshot.pause is not None}
            revision = None
            active_job_id = self._active_job(entries)
        else:
            with self._access(session_id, thread_id, "read_control"):
                page = await run_sync_shielded(
                    self._owner.composer_queue_page, session_id, thread_id, limit=32,
                    after_commit=after_commit, expected_revision=expected_revision,
                )
            entries = page.snapshot.entries
            recoverable = page.snapshot.recoverable_inputs
            version = revision = page.snapshot.revision
            pauses = {thread_id: page.snapshot.pause} if page.snapshot.pause is not None else {}
            active_job_id = page.active_job_id
        active = ({thread_id} if active_job_id is not None else set()) if thread_id is not None else {
            entry.cursor.admission.thread_id for entry in entries
            if isinstance(entry, ExecutionQueueRecord) and entry.phase in {"claimed", "started"}
        }
        queued_threads = {thread_id} if thread_id is not None and after_commit is not None else set()
        requests = []
        visible = (entry for entry in entries if self._pending(entry))
        for position, entry in enumerate(visible):
            if isinstance(entry, ComposerPendingRecord):
                pause = pauses.get(entry.thread_id)
                paused = pause is not None
                reason = ("Thread 已暂停" if paused else
                          "等待可用的请求准备点" if entry.pending_steering and entry.thread_id in active else
                          "等待前方队首" if entry.thread_id in queued_threads else
                          "等待当前执行结清" if entry.thread_id in active else None)
                request = self._project_composer(
                    entry, position=position, version=version, waiting_reason=reason, paused=paused,
                    idle_pause=pause is not None and pause.execution_id is None and entry.thread_id not in active,
                )
            else:
                request = await self.project(entry, position=position, snapshot_version=version)
            requests.append(request)
            queued_threads.add(request.thread_id)
        return PendingRequestListDTO(
            session_id=session_id, thread_id=thread_id, thread_revision=revision, snapshot_version=version,
            active_job_id=active_job_id,
            requests=requests,
            recoverable_inputs=[
                self._project_composer(entry, position=position, version=version)
                for position, entry in enumerate(recoverable)
            ],
            request_count=page.pending_count if page is not None else None,
            next_after_commit=page.next_after_commit if page is not None else None,
        )

    async def reorder(self, session_id: str, thread_id: str, *, message_ids: tuple[str, ...],
                      expected_revision: int) -> ExecutionQueueSnapshot:
        return await run_sync_shielded(self._owner.reorder_execution_queue, session_id, thread_id,
                                      message_ids=message_ids, expected_revision=expected_revision)

    async def before_dispatch(self, record: ExecutionQueueRecord) -> bool:
        return await asyncio.to_thread(self._owner.execution_queue_before_dispatch, record)

    async def claim(
        self, record: ExecutionQueueRecord | ComposerPendingRecord, *, completed_execution_id: str | None = None,
    ) -> ExecutionQueueClaim | None:
        if isinstance(record, ComposerPendingRecord):
            session_id, thread_id = record.session_id, record.thread_id
        else:
            admission = record.cursor.admission
            session_id, thread_id = admission.session_id, admission.thread_id
        holder = self._holder.lock_for(session_id, thread_id)
        await holder.__aenter__()
        if not holder.acquired:
            return None
        projected = None
        try:
            if isinstance(record, ComposerPendingRecord):
                claimed, message, revision = await run_sync_shielded(
                    self._owner.claim_composer_root, session_id, thread_id, operation_id=record.operation_id,
                    claim_owner=self._claim_owner, completed_execution_id=completed_execution_id,
                )
                projected = self._project_input(
                    claimed, self._control(claimed, position=0, snapshot_version=revision),
                    accepted_message_to_dto(session_id, thread_id, message, turn=True),
                )
            else:
                claimed = await run_sync_shielded(
                    self._owner.claim_execution_queue, session_id, thread_id, job_id=record.cursor.admission.job_id,
                    previous_generation=record.claim_generation, claim_owner=self._claim_owner,
                    completed_execution_id=completed_execution_id,
                )
            admission = claimed.cursor.admission
            await observe_phase(admission.job_id, "execution.queue.claimed", details={
                "session_id": session_id, "thread_id": thread_id,
                "execution_id": admission.execution_id, "claim_generation": claimed.claim_generation,
            })
        except QueueOrderConflictError:
            await holder.__aexit__(None, None, None)
            return None
        except BaseException:
            await holder.__aexit__(None, None, None)
            raise
        return ExecutionQueueClaim(claimed, holder, self._owner, self._first_user_input, projected)

    async def migrate_schema(self, session_id: str, *, source_model_plan_id: str | None = None) -> None:
        """只接受已登记 v5 控制引用；逐 Thread 原子导入，全部成功才删除输入。"""
        from app.services.infrastructure.pending_queue_migration import (
            PendingQueueV5Migration,
        )

        path = self._legacy_path(session_id)
        if not path.exists():
            return
        from app.services.infrastructure.rollout_context.storage.schema import (
            ROLLOUT_SCHEMA_VERSION,
        )

        PendingQueueV5Migration.require_target(target_version=ROLLOUT_SCHEMA_VERSION)
        original = path.read_bytes()
        _header, references = PendingQueueV5Migration._read_control_snapshot(session_id, path)
        groups: dict[str, list[tuple[str, ExecutionQueueInput]]] = {}
        for reference in references:
            if reference.provider_id is not None:
                raise ValueError(
                    f"pending v5 缺少完整模型引用，无法迁移 Provider 选择: "
                    f"session_id={session_id}, job_id={reference.job_id}, provider_id={reference.provider_id}"
                )
            # 原 canonical reader 同时校验正文和 typed admission，不从旧 JSON 补正文。
            await asyncio.to_thread(self._input_reader, reference)
            if source_model_plan_id is None:
                raise ValueError("pending v5 转换需要停写备份中的原 Session 模型方案")
            groups.setdefault(reference.thread_id, []).append((reference.job_id, ExecutionQueueInput(
                execution_binding=reference.execution_binding, message_id=reference.message_id,
                agent_id=reference.agent_id, model_plan_id=source_model_plan_id,
                queue_dispatch_policy=reference.delivery_policy, gateway_id=reference.gateway_id,
                request_id=reference.request_id, created_at=reference.created_at.isoformat(),
            )))
        for thread_id, inputs in groups.items():
            await asyncio.to_thread(self._owner.import_execution_queue, session_id, thread_id, tuple(inputs))
        if path.read_bytes() != original:
            raise RuntimeError("迁移期间 pending v5 原件已变化，保留原件")
        path.unlink()

    async def migrate_all(self, *, source_model_plans: dict[str, str] | None = None) -> int:
        migrated = 0
        for node in self._path_resolver.list_nodes(kind="session"):
            if self._legacy_path(node.node_id).exists():
                await self.migrate_schema(node.node_id, source_model_plan_id=(source_model_plans or {}).get(node.node_id))
                migrated += 1
        return migrated

    async def check_legacy_inputs(self) -> None:
        """启动只检查旧输入，离线转换不能由工作区启动隐式执行。"""
        for node in self._path_resolver.list_nodes(kind="session"):
            self._require_current_input(node.node_id)
