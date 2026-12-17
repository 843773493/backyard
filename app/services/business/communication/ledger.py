"""跨 Session 通信 ledger facade：唯一 gate → lease → store 链路。

每个 facade 实例绑定一个 Session（该 session-control.sqlite 的唯一 owner
连接 + 该 session 的 SessionLifecycleGate）。source outbox 与 target inbox
分别由各自 Session 的 facade 在各自 gate 内建立 communication-side lease；
任何方法内绝不获取第二个 Session gate（design.md 锁序固定，双端是两次
独立的 gate 进入，组成可恢复 saga，不构成分布式事务）。
冲突裁决由 SessionControlStore 的 communication API 在同一事务内完成
（create-or-get / preimage fail closed / main binding fresh 校验 / reply
因果证明），本层只做 typed 入参校验、lease 建立与 sha256 前缀互转，
不复制第二套幂等逻辑。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime

from app.abstractions.state_conflict import SessionArchiveConflictError
from app.core.session_control_store import (
    CommunicationInboxRecord,
    SessionControlStore,
)
from app.core.session_lifecycle_gate import SessionOperationLease
from app.domain.background_work import BackgroundMessageDTO, BackgroundMessageKind
from app.domain.itemized.hashing import canonical_json_bytes
from app.services.business.communication.addresses import GlobalThreadAddress
from app.services.business.communication.admission import (
    CollaborationDelivery,
    CommunicationAdmissionDecision,
    CommunicationPayload,
    CommunicationSendRequest,
    communication_preimage_hash,
    resolve_request_preimage_hash,
)

__all__ = ["CommunicationLedgerService", "strip_sha256_prefix"]

SessionLeaseSettlement = Callable[
    [str, SessionControlStore, SessionOperationLease], AbstractAsyncContextManager[bool]
]


def strip_sha256_prefix(prefixed_digest: str) -> str:
    """typed 合同的 sha256: 前缀形式转为数据库内的裸 hex 形态。"""
    if not prefixed_digest.startswith("sha256:"):
        raise ValueError(f"摘要必须是 sha256 前缀形式: {prefixed_digest!r}")
    return prefixed_digest.removeprefix("sha256:")


class CommunicationLedgerService:
    """单 Session 的通信 ledger 门面：gate 内短事务建立 lease 并落库。"""

    def __init__(
        self,
        *,
        session_id: str,
        store: SessionControlStore,
        write_admission: Callable[[str], AbstractAsyncContextManager[None]],
        lease_settlement: SessionLeaseSettlement,
        assert_new_work: Callable[[str, str], None] | None = None,
    ) -> None:
        self._session_id = session_id
        self._store = store
        self._write_admission = write_admission
        self._lease_settlement = lease_settlement
        self._assert_new_work = assert_new_work

    async def admit_outgoing_send(
        self,
        *,
        request: CommunicationSendRequest,
        communication_id: str,
        request_id: str,
        target_ref: str,
    ) -> CommunicationAdmissionDecision:
        """source 侧 admission：gate 内建立 communication_source lease 并
        create-or-get outbox；同 operation 不同 preimage 或同
        communication_id 不同 payload/target 在 store 层 fail closed。
        """
        request_preimage_hash = resolve_request_preimage_hash(request)
        prior_lease = self._store.find_lease_by_operation(f"communication-source|{request.send_operation_id}")
        scope = self.settlement(prior_lease) if prior_lease is not None and prior_lease.state in {"settling", "completed"} else self._write_admission(self._session_id)
        async with scope:
            existing = self._store.get_communication_outbox(request.send_operation_id)
            if existing is None and self._assert_new_work is not None:
                self._assert_new_work(self._session_id, request.source.thread_id)
            lease = self._store.create_or_get_lease(
                operation_kind="communication_source",
                operation_identity=(
                    f"communication-source|{request.send_operation_id}"
                ),
                preimage_hash=strip_sha256_prefix(request_preimage_hash),
            )
            if lease.state != "cancelled":
                self._begin_settlement(lease)
            record, created = self._store.create_or_get_communication_outbox(
                session_id=self._session_id,
                send_operation_id=request.send_operation_id,
                communication_id=communication_id,
                source_gateway_id=request.source.gateway_id,
                source_workspace_id=request.source.workspace_id,
                source_thread_id=request.source.thread_id,
                target_gateway_id=request.target.gateway_id,
                target_workspace_id=request.target.workspace_id,
                target_session_id=request.target.session_id,
                target_thread_id=request.target.thread_id,
                kind=request.payload.kind,
                reply_to_communication_id=(
                    request.payload.reply_to_communication_id
                ),
                payload_hash=strip_sha256_prefix(request_preimage_hash),
                content=request.payload.content, queue_dispatch_policy=request.payload.queue_dispatch_policy,
                request_id=request_id, target_ref=target_ref,
                collaboration_json=(None if request.delivery is None else canonical_json_bytes(request.delivery.preimage()).decode()),
            )
            if record.state == "cancelled" and record.abort_reason in {"source-archived", "target-archived"}:
                raise SessionArchiveConflictError(
                    "communication_cancelled_by_archive", self._session_id, record.source_thread_id,
                    "原发送已在归档时停止，请发起新的发送",
                )
            if not created and record.state in {"accepted", "routing"} and self._assert_new_work is not None:
                self._assert_new_work(self._session_id, request.source.thread_id)
            if lease.state == "cancelled":
                raise RuntimeError("通信 lifecycle lease 已失效")
        return CommunicationAdmissionDecision(
            communication_id=record.communication_id,
            payload_hash=request_preimage_hash,
            is_duplicate=not created,
        )

    async def accept_incoming_send(
        self,
        *,
        communication_id: str,
        source: GlobalThreadAddress,
        target: GlobalThreadAddress,
        payload: CommunicationPayload,
        request_id: str,
        delivery: CollaborationDelivery | None = None,
        select_delivery: Callable[[], CollaborationDelivery | None] | None = None,
        authorize: Callable[[sqlite3.Connection], None] | None = None,
    ) -> CommunicationInboxRecord:
        """target 侧 acceptance：gate 内建立 communication_target lease 并
        create-or-get inbox。

        首次受理由原生命周期准入核对完整地址，随后与本 Session 的
        Thread 目录在同一写事务提交。重试复用原受理身份和正文摘要。
        """
        if target.session_id != self._session_id:
            raise ValueError(
                "accept_incoming_send 的 target.session_id 必须等于 facade "
                f"绑定的 Session: {target.session_id!r} != {self._session_id!r}"
            )
        payload_hash = communication_preimage_hash(target=target, payload=payload, collaboration=delivery)
        identity = f"communication-target|{communication_id}"
        prior_lease = self._store.find_lease_by_operation(identity)
        scope = self.settlement(prior_lease) if prior_lease is not None and prior_lease.state in {"settling", "completed"} else self._write_admission(self._session_id)
        async with scope:
            try:
                original = self._store.get_communication_inbox(communication_id)
            except KeyError:
                if self._assert_new_work is not None:
                    self._assert_new_work(self._session_id, target.thread_id)
                if authorize is not None:
                    with self._store.read_transaction() as connection:
                        authorize(connection)
                selected = delivery if select_delivery is None else select_delivery()
                collaboration_json = None if selected is None else canonical_json_bytes(selected.preimage()).decode()
            else:
                # 预像验证仍用请求方式，实际方式则沿用首次受理冻结的选择。
                collaboration_json = original.collaboration_json
            lease = self._store.create_or_get_lease(
                operation_kind="communication_target",
                operation_identity=identity,
                preimage_hash=strip_sha256_prefix(payload_hash),
            )
            if lease.state != "cancelled":
                self._begin_settlement(lease)
            mailbox = delivery is not None and delivery.mailbox
            mailbox_message = BackgroundMessageDTO(
                message_id=communication_id, session_id=self._session_id, thread_id=target.thread_id,
                source_id=communication_id, kind=BackgroundMessageKind.normal,
                content=payload.content, timestamp=datetime.now(UTC),
                payload={"communication_id": communication_id, "kind": payload.kind,
                         "source": {"gateway_id": source.gateway_id, "workspace_id": source.workspace_id,
                                    "session_id": source.session_id, "thread_id": source.thread_id},
                         "reply_to_communication_id": payload.reply_to_communication_id},
            ) if mailbox else None

            record, _created = self._store.create_or_get_communication_inbox(
                session_id=self._session_id,
                communication_id=communication_id,
                source_gateway_id=source.gateway_id,
                source_workspace_id=source.workspace_id,
                source_session_id=source.session_id,
                source_thread_id=source.thread_id,
                target_gateway_id=target.gateway_id,
                target_workspace_id=target.workspace_id,
                target_thread_id=target.thread_id,
                kind=payload.kind,
                reply_to_communication_id=payload.reply_to_communication_id,
                payload_hash=strip_sha256_prefix(payload_hash),
                content=communication_id if mailbox else payload.content,
                queue_dispatch_policy=payload.queue_dispatch_policy, request_id=request_id,
                collaboration_json=collaboration_json,
                authorize=authorize,
                mailbox_delivery=None if mailbox_message is None else (mailbox_message, lease),
            )
        return record

    def list_unbound_inboxes(self) -> tuple[CommunicationInboxRecord, ...]:
        """startup 恢复用只读状态索引（不扫目录、不依赖内存 future）。"""
        return self._store.list_target_accepted_communication_inboxes()

    def get_inbox(self, communication_id: str) -> CommunicationInboxRecord:
        """读取单条 inbox 投影。"""
        return self._store.get_communication_inbox(communication_id)

    def _begin_settlement(self, lease: SessionOperationLease) -> None:
        if lease.state == "active":
            self._store.mark_lease_settling(lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token)
        elif lease.state not in {"settling", "completed"}:
            raise RuntimeError("通信 lifecycle lease 已失效")

    def settlement(self, lease: SessionOperationLease) -> AbstractAsyncContextManager[bool]:
        """后续短写只结算原租约；不重新准入 communication 或 Job。"""
        return self._lease_settlement(self._session_id, self._store, lease)

    def settle_lease(self, lease: SessionOperationLease, *, outcome: str = "completed") -> None:
        """主体已提交后以原 token 终结；调用方仍持有本端短 gate。"""
        if lease.state == "active":
            self._begin_settlement(lease)
        current = self._store.assert_lease_current(lease)
        if current.state == outcome:
            return
        self._store.settle_lease(lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token, outcome=outcome)
