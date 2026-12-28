"""将尚未结算的通信收件按原 admission_id 提交给 Thread。

收件租约在队列持久受理后结清。是否已领取、由哪个执行采用，由 Thread 队列回答。
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from app.abstractions.state_conflict import SessionArchiveConflictError
from app.core.phase_observer import observe_phase
from app.core.session_control_store import (
    CommunicationInboxRecord,
    SessionControlStore,
)
from app.core.session_lifecycle_gate import (
    SessionDeletionPendingError,
    SessionOperationLease,
)
from app.domain.itemized.execution_queue import ComposerQueueReceipt

if TYPE_CHECKING:
    from app.services.business.communication.ledger import SessionLeaseSettlement

logger = logging.getLogger(__name__)

__all__ = [
    "InboxAdmissionAttempt",
    "InboxAdmissionError",
    "InboxAdmissionRejected",
    "InboxAdmissionWorker",
]


@dataclass(frozen=True, slots=True)
class InboxAdmissionAttempt:
    """accepted 表示 Thread 已受理输入，即使此时还没有 Job。"""

    communication_id: str
    outcome: Literal["accepted", "skipped_claim_held", "skipped_already_accepted", "cancelled", "error"]
    inbox: CommunicationInboxRecord | None = None
    error: str | None = None


class InboxAdmissionRejected(ValueError):
    """目标准入确定拒绝；不可将原操作重试到新的执行。"""


class InboxAdmissionError(RuntimeError):
    """单轮消费存在显式失败（输入提交异常或身份不符 / store 拒绝）。

    失败事实写入 inbox last_error；记录本身失败也经本异常显式暴露。
    """

    def __init__(self, failures: Sequence[str]) -> None:
        super().__init__(
            "inbox admission 单轮消费存在显式失败（原 admission 保留待恢复）: "
            f"{'; '.join(failures)}"
        )


class InboxAdmissionWorker:
    """按原身份结算一批收件。Session 锁及消费任务由通信服务持有。"""

    def __init__(
        self,
        *,
        store: SessionControlStore,
        session_id: str,
        lease_settlement: SessionLeaseSettlement,
        claim_owner: str,
        submit_input: Callable[[CommunicationInboxRecord], Awaitable[ComposerQueueReceipt]],
    ) -> None:
        if not isinstance(store, SessionControlStore):
            raise TypeError(f"store 必须是 SessionControlStore: {store!r}")
        if not callable(submit_input):
            raise TypeError("InboxAdmissionWorker 必须注入可调用的 submit_input")
        self._store = store
        self._session_id = session_id
        self._lease_settlement = lease_settlement
        self._claim_owner = claim_owner
        self._submit_input = submit_input

    async def admit_pending(
        self, *, communication_id: str | None = None,
    ) -> AsyncIterator[InboxAdmissionAttempt]:
        """逐条交付已结算结果，避免同批失败掩盖成功回报。失败在轮末汇总抛出。"""
        failures: list[str] = []
        records = (self._store.list_target_accepted_communication_inboxes() if communication_id is None
                   else (self._store.get_communication_inbox(communication_id),))
        for inbox in records:
            if inbox.state != "target_accepted":
                continue
            attempt = await self._consume_one(inbox)
            if attempt.error is not None:
                failures.append(f"{inbox.communication_id}: {attempt.error}")
            else:
                yield attempt
        if failures:
            raise InboxAdmissionError(failures)

    async def _consume_one(self, inbox: CommunicationInboxRecord) -> InboxAdmissionAttempt:
        communication_id = inbox.communication_id
        # 领取代次只在当前收件内递增。定点处理无需读取其它收件。
        claim_generation = (inbox.admission_claim_generation or 0) + 1
        lease = self._store.find_lease_by_operation("communication-target|" + communication_id)
        if lease is None or lease.operation_kind != "communication_target" or lease.preimage_hash != inbox.payload_hash:
            raise RuntimeError("通信 inbox 缺少同 identity/hash 的原 lifecycle lease")
        if lease.state == "completed" and inbox.state == "target_accepted":
            return InboxAdmissionAttempt(communication_id, "skipped_already_accepted", inbox=inbox)
        try:
            async with self._lease_settlement(self._session_id, self._store, lease) as active:
                if not active:
                    return self._cancel_inbox(inbox, lease)
                self._store.claim_communication_inbox_admission(
                    communication_id,
                    claim_owner=self._claim_owner,
                    claim_generation=claim_generation,
                )
        except RuntimeError:
            current = self._store.get_communication_inbox(communication_id)
            if current.state in {"terminal", "cancelled", "failed"}:
                return InboxAdmissionAttempt(communication_id, "cancelled", inbox=current)
            if current.state == "execution_bound":
                return InboxAdmissionAttempt(
                    communication_id=communication_id,
                    outcome="skipped_already_accepted",
                )
            if (
                current.state == "target_accepted"
                and current.admission_claim_owner is not None
                and current.admission_claim_owner != self._claim_owner
            ):
                return InboxAdmissionAttempt(
                    communication_id=communication_id,
                    outcome="skipped_claim_held",
                )
            raise
        try:
            await observe_phase(communication_id, "communication.inbox.claimed", details={
                "session_id": inbox.session_id, "thread_id": inbox.target_thread_id,
            })
            receipt = await self._submit_input(inbox)
            if not isinstance(receipt, ComposerQueueReceipt):
                raise TypeError(f"submit_input 返回类型非法: {type(receipt).__name__}")
            await observe_phase(communication_id, "communication.inbox.before_ack")
            async with self._lease_settlement(self._session_id, self._store, lease):
                current = self._store.get_communication_inbox(communication_id)
                if current.terminal_outcome == "withdrawn":
                    return InboxAdmissionAttempt(communication_id, "cancelled", inbox=current)
                if receipt.operation_id != current.admission_id or receipt.submission_hash != current.payload_hash:
                    raise RuntimeError("Thread 输入回执与原 inbox 身份不一致")
                if (current.admission_claim_owner, current.admission_claim_generation) != (self._claim_owner, claim_generation):
                    raise RuntimeError("收件已由其他代次接管")
                if current.last_error is not None:
                    current = self._store.update_communication_inbox_admission_error(
                        communication_id, claim_owner=self._claim_owner, claim_generation=claim_generation, last_error=None,
                    )
                current_lease = self._store.assert_lease_current(lease)
                if current_lease.state == "settling":
                    self._store.settle_lease(lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token, outcome="completed")
        except InboxAdmissionRejected as error:
            try:
                async with self._lease_settlement(self._session_id, self._store, lease):
                    return self._cancel_inbox(inbox, lease, reason=str(error))
            except RuntimeError:
                if (withdrawn := self._withdrawn_attempt(communication_id)) is not None:
                    return withdrawn
                raise
        except (SessionDeletionPendingError, SessionArchiveConflictError) as error:
            # 生命周期门拒绝迟到的 Thread 输入；原 inbox 必须在原 gate
            # 明确落下取消事实，再把 holder 交给删除 owner。
            async with self._lease_settlement(self._session_id, self._store, lease) as active:
                if active and not isinstance(error, SessionArchiveConflictError):
                    raise
                reason = "target-archived" if isinstance(error, SessionArchiveConflictError) else "target-deleted"
                return self._cancel_inbox(inbox, lease, reason=reason)
        except asyncio.CancelledError:
            await self._record_failure(
                communication_id, lease, claim_generation, "inbox worker 已停止，原 admission 保留待恢复",
            )
            raise
        except Exception as error:
            if isinstance(error, RuntimeError) and (withdrawn := self._withdrawn_attempt(communication_id)) is not None:
                # 输入受理与回执结算之间，原发送者可以先赢得撤回。
                return withdrawn
            message = (
                f"inbox admission 失败: session_id={self._session_id}, communication_id={communication_id}, "
                f"stage=thread_input_admission, error_type={type(error).__name__}"
            )
            for name in ("errno", "winerror", "sqlite_errorcode"):
                if isinstance(system_code := getattr(error, name, None), int):
                    message += f", {name}={system_code}"
            logger.error("%s；完整诊断见异常链", message, exc_info=error)
            return await self._record_failure(communication_id, lease, claim_generation, message)
        return InboxAdmissionAttempt(
            communication_id=communication_id,
            outcome="accepted",
            inbox=current,
        )

    def _withdrawn_attempt(self, communication_id: str) -> InboxAdmissionAttempt | None:
        current = self._store.get_communication_inbox(communication_id)
        if current.terminal_outcome == "withdrawn":
            return InboxAdmissionAttempt(communication_id, "cancelled", inbox=current)
        return None

    def _cancel_inbox(
        self, inbox: CommunicationInboxRecord, lease: SessionOperationLease, *, reason: str = "target-deleted",
    ) -> InboxAdmissionAttempt:
        """调用方持原 lease 结算 gate；只取消这一条原通信，不提交新输入。"""
        self._store.drain_communication_inboxes(communication_id=inbox.communication_id, reason=reason)
        current = self._store.assert_lease_current(lease)
        if current.state == "settling":
            self._store.settle_lease(lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token, outcome="cancelled")
        return InboxAdmissionAttempt(communication_id=inbox.communication_id, outcome="cancelled", inbox=self._store.get_communication_inbox(inbox.communication_id))

    async def _record_failure(
        self,
        communication_id: str,
        lease: SessionOperationLease,
        claim_generation: int,
        message: str,
    ) -> InboxAdmissionAttempt:
        """记录 last_error 并保持 target_accepted 可恢复；返回失败 attempt。"""
        try:
            async with self._lease_settlement(self._session_id, self._store, lease):
                self._store.update_communication_inbox_admission_error(
                    communication_id,
                    claim_owner=self._claim_owner,
                    claim_generation=claim_generation,
                    last_error=message,
                )
        except (RuntimeError, KeyError, OSError, sqlite3.Error) as record_error:
            detail = f"stage=failure_record, record_error_type={type(record_error).__name__}"
            logger.error(
                "inbox 失败记录未提交: session_id=%s, communication_id=%s, %s；完整诊断见异常链",
                self._session_id, communication_id, detail, exc_info=record_error,
            )
            message = f"{message}（失败记录未提交: {detail}）"
        return InboxAdmissionAttempt(
            communication_id=communication_id,
            outcome="error",
            error=message,
        )
