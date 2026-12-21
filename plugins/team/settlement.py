"""仅在 Workspace 停用修订提交后结算原团队的待领取输入。"""

import json
from collections.abc import AsyncIterator
from functools import partial

from app.core.exceptions import NotFoundError
from app.core.session_control_store.collaboration_fanout import (
    CollaborationFanoutRecord,
)
from app.core.session_lifecycle_gate import (
    OperationHolderGate,
    SessionDeletionPendingError,
)
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.execution_queue import ComposerPendingRecord
from app.schemas.internal_v2.message import MessageRunAccepted
from app.services.business.job.service import JobService
from app.services.business.resource_derivations.team import TEAM_LEDGER_SOURCE_ID
from app.services.business.session_service import SessionService
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.orchestration.execution_queue import ExecutionQueueService
from app.services.orchestration.runtime_source_dispatcher import RuntimeSourceDispatcher

from .board_manager import TeamBoardManager
from .store import TeamStore, deliver_recipient

_DISABLED = "workspace_team_disabled"


async def _sessions(sessions: SessionService) -> AsyncIterator[str]:
    after = ""
    while page := await run_sync_shielded(
        sessions.path_resolver.catalog_store.maintenance_node_range, after=after, limit=32,
    ):
        for after, active in page:
            if active:
                yield after


async def _pending_fanouts(
    sessions: SessionService, store: TeamStore, session_id: str,
) -> AsyncIterator[CollaborationFanoutRecord]:
    def read_page(after: int) -> tuple[CollaborationFanoutRecord, ...]:
        with store.control(session_id, read_only=True) as control, control.read_transaction():
            return control.pending_collaboration_fanout_page(after=after, limit=32)

    after = 0
    while True:
        async with sessions.session_read_admission(session_id):
            page = await run_sync_shielded(read_page, after)
        if not page:
            return
        for fanout in page:
            after = fanout.ledger_revision
            yield fanout


async def settle_disabled(
    *,
    sessions: SessionService,
    queue: ExecutionQueueService,
    jobs: JobService,
    saver: RolloutCheckpointSaver,
    dispatcher: RuntimeSourceDispatcher,
) -> None:
    resolver = sessions.path_resolver
    holder = OperationHolderGate(resolver.sessions_root, namespace="collaboration")
    store = TeamStore(
        open_control=resolver.control_access.open,
        write_admission=sessions.session_write_admission,
        read_session_archive=sessions.latest_session_archive_sequence,
    )
    boards = TeamBoardManager(store=store)
    withdraw = partial(jobs.withdraw_collaboration_job, reason=_DISABLED, message="工作区已停用团队协作，原输入在领取前取消")

    def read_assignments(session_id: str, after: tuple[str, str]) -> tuple[tuple[str, str, str, str], ...]:
        with store.control(session_id, read_only=True) as control, control.read_transaction():
            # 已完成的 outbox 也可能有队列撤回成功、任务面板尚未收据的窗口。
            return control.collaboration_settlement_assignments(after=after, limit=32)

    async for session_id in _sessions(sessions):
        try:
            # 已领取执行可能还在退出一个持有团队锁的调用。等原 Job 时不占用它的锁。
            async for entry in queue.source_entries(session_id, TEAM_LEDGER_SOURCE_ID):
                if isinstance(entry, ComposerPendingRecord):
                    async with sessions.session_write_admission(session_id):
                        await queue.withdraw_composer_inputs(session_id, entry.thread_id, (entry.message_id,))
                    await jobs.dispatch_composer_input(session_id, entry.thread_id)
                elif not await withdraw(entry):
                    admission = entry.cursor.admission
                    if await run_sync_shielded(saver.execution_terminal_result, admission) is None:
                        await jobs.settle_jobs([admission.job_id])
                        if await run_sync_shielded(saver.execution_terminal_result, admission) is None:
                            raise RuntimeError(f"原团队 Job 缺少结算终态: {admission.job_id}")

            async with holder.lock_for(session_id):
                after = "", ""
                while True:
                    async with sessions.session_read_admission(session_id):
                        assignments = await run_sync_shielded(read_assignments, session_id, after)
                    if not assignments:
                        break
                    for team_id, task_id, thread_id, wakeup_key in assignments:
                        after = team_id, task_id
                        submitted = await run_sync_shielded(
                            dispatcher.submitted, session_id, thread_id, idempotency_key=wakeup_key,
                        )
                        if submitted is None:
                            await boards.record_task_cancelled(session_id, team_id, task_id, None, reason=_DISABLED)
                            continue
                        record = await queue.record(session_id, submitted.thread_id, submitted.job_id)
                        if await withdraw(record):
                            await boards.record_task_cancelled(
                                session_id, team_id, task_id, (submitted.job_id, record.cursor.admission.turn_id), reason=_DISABLED,
                            )

                # 任务面板提交的取消也会产生一个原 fanout，一并结清。
                async for fanout in _pending_fanouts(sessions, store, session_id):
                    receipt, cancelled = await _settle_wakeup(fanout, dispatcher=dispatcher, saver=saver)
                    if (receipt is not None and not cancelled and fanout.wakeup_json is not None
                            and json.loads(fanout.wakeup_json)["metadata"]["source"] == "team_task_assignment"):
                        await boards.finalize_wakeup(fanout, MessageRunAccepted.model_validate_json(receipt))
                    async with sessions.session_write_admission(session_id):
                        with store.control(session_id) as control:
                            lease = control.get_lease(fanout.lease_id)
                            lease = control.takeover_lease(lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token)
                            for recipient in fanout.recipients:
                                if recipient.state == "pending":
                                    deliver_recipient(
                                        sessions, control, fanout, lease, recipient.thread_id, wakeup_target=None,
                                    )
                            if receipt is not None and fanout.wakeup_receipt_json is None:
                                control.record_collaboration_wakeup_receipt(
                                    fanout.ledger_revision, fencing_token=lease.fencing_token, receipt_json=receipt,
                                )
                            control.finish_collaboration_fanout(
                                fanout.ledger_revision, fencing_token=lease.fencing_token, cancelled=cancelled,
                            )
        except SessionDeletionPendingError:
            # 目录删除 owner 已取得准入，继续由它回收原 Session。
            continue
        except NotFoundError:
            # 并发完成的 Session 删除可以略过；活跃 Session 缺少记录时保留原错误。
            try:
                resolver.require_active_session(session_id)
            except (NotFoundError, SessionDeletionPendingError):
                continue
            raise


async def _settle_wakeup(
    fanout: CollaborationFanoutRecord, *, dispatcher: RuntimeSourceDispatcher, saver: RolloutCheckpointSaver,
) -> tuple[str | None, bool]:
    if fanout.wakeup_json is None:
        return None, False
    wakeup = json.loads(fanout.wakeup_json)
    thread_id, key = wakeup["target_thread_id"], wakeup["idempotency_key"]
    if wakeup["metadata"]["source"] == "team_task_update":
        result = dispatcher.background_result_receipt(fanout.session_id, thread_id, idempotency_key=key)
        if result is None:
            return None, True
        return json.dumps({"operation_id": result.operation_id}), result.disposition == "withdrawn"
    submitted = dispatcher.submitted(fanout.session_id, thread_id, idempotency_key=key)
    if submitted is None:
        return None, True
    record = await run_sync_shielded(saver.execution_queue_record, fanout.session_id, thread_id, submitted.job_id)
    receipt = fanout.wakeup_receipt_json or saver.runtime_wakeup_dispatch_receipt(submitted)
    if receipt is None:
        receipt = (await dispatcher.settle_terminal_wakeup(submitted)).model_dump_json()
    accepted = MessageRunAccepted.model_validate_json(receipt)
    if accepted.job_id != submitted.job_id:
        raise RuntimeError("团队 outbox 回执与原队列身份不一致")
    cancelled = False
    if record.phase == "terminal" and record.outcome == "cancelled":
        terminal = saver.execution_terminal_result(record.cursor.admission)
        cancelled = terminal is not None and terminal.failure is not None and terminal.failure.get("code") == _DISABLED
    return receipt, cancelled
