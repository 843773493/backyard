"""两个领域 owner 共用的真实保留、关联、lease 与释放规则。"""

from __future__ import annotations

import asyncio
import re
from asyncio import timeout
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import Literal

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded

from app.abstractions.workspace_resources import (
    ResourceAdmissionTimeout,
    ResourceChanges,
    ResourceKind,
    ResourceRequestNotDispatched,
    ResourceSessionAccess,
    ResourceSnapshot,
    ResourceThreadResolver,
    ResourceTransport,
    ResourceTransportGrantRejected,
    RetentionScope,
)
from app.core.failures import mark_public_failure, report_failure
from app.core.identifier import create_uuid_hex
from app.core.phase_observer import observe_phase
from app.core.resource_uri import ParsedResourceUri
from app.core.session_lifecycle_gate import OperationHolderGate
from app.core.shielded_cleanup import run_sync_shielded
from app.schemas.internal_v2.session import (
    SessionForkOwnerReference,
    SessionForkResourceAction,
    SessionForkResourceResult,
)
from app.schemas.internal_v2.workspace_resource import (
    ResourceThreadRef,
    WorkspaceResourceDTO,
)
from app.services.business.workspace_resources.creation import (
    cancel_pending_creation,
    reconcile_terminal_creation,
)
from app.services.business.workspace_resources.facts import (
    ORPHAN_GRACE_SECONDS,
    STOPPED_STATUSES,
    index_resources,
    lease_status,
    observe_resource,
    public_error,
    resource_projection,
    resource_target_facts,
)
from app.services.business.workspace_resources.operations import (
    resource_operation_dispatch,
)
from app.services.business.workspace_resources.records import (
    ForkAttachReceipt,
    OwnedResourceRecord,
    ResourceRecordStore,
    ThreadRef,
)
from app.services.business.workspace_resources.recovery import ResourceRecovery
from app.services.infrastructure.events.event_channel_service import (
    EventChannel,
    EventChannelService,
    EventChannelSpec,
    channel_name,
)
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
    ResourceLease,
)
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    check_resource_target,
)
from app.services.infrastructure.resource_platform.virtual_resources.values import (
    ResourceTargetContext,
)


class ResourceConflict(ValueError):
    """版本、关联或 operation lease 阻断；没有修改资源事实。"""

class WorkspaceResourceOwner:
    kind: ResourceKind
    lease_kind: str
    guarded_tool_lease_prefix: str | None = None

    def __init__(
        self,
        *,
        workspace_root: Path,
        workspace_id: str,
        sessions: ResourceSessionAccess,
        threads: ResourceThreadResolver,
        transport: ResourceTransport,
        leases: ExternalResourceLeaseLedger,
        thread_release_fence: Callable[[str, str, int], bool],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if sessions.workspace_id != workspace_id:
            raise ValueError("外部资源 owner 与 Session owner 工作区不一致")
        self.workspace_id = workspace_id
        self.workspace_root = workspace_root.resolve()
        self._sessions = sessions
        self._threads = threads
        self._transport = transport
        self._leases = leases
        self._clock = clock
        self._thread_release_fence = thread_release_fence
        self._observations: EventChannel[frozenset[str]] = EventChannelService().ensure_channel(EventChannelSpec(
            name=channel_name("workspace.resources", self.kind), overflow_policy="gap", max_queue_size=64, history_size=0,
        ))
        self._store = ResourceRecordStore(
            workspace_root=workspace_root, workspace_id=workspace_id, kind=self.kind, on_changed=self.notify_changed,
        )
        self._resource_locks = {resource_id: asyncio.Lock() for resource_id in self._store.ids()}
        self._recovery = ResourceRecovery(self)
        # 两个领域共用同一Session holder；只保护真实持有期，原lease仍是唯一持久事实。
        self.deletion_holder = OperationHolderGate(
            workspace_root / ".bkyd" / "sessions", namespace="workspace_resources",
        )

    def notify_changed(self, resource_ids: ResourceChanges = None) -> None:
        # EventChannel 的 None 专用于 gap；空集在本通道表示整个范围失效。
        self._observations.publish(resource_ids or frozenset())

    async def changes(self) -> AsyncIterator[ResourceChanges]:
        subscription = self._observations.subscribe(label=f"workspace-{self.kind}")
        try:
            # 先订阅再触发首次读取；建连/重连期间发生的变化不会丢失。
            yield None
            while True:
                changes = (await subscription.next(), *subscription.pending())
                yield None if any(item.gap or not item.event for item in changes) else frozenset(
                    resource_id for item in changes if item.event is not None for resource_id in item.event
                )
        finally:
            self._observations.unsubscribe(subscription)

    @asynccontextmanager
    async def admit_thread(
        self,
        session_id: str,
        thread_id: str | None,
        *,
        releasing: bool = False,
    ) -> AsyncIterator[ThreadRef]:
        """短锁核定来源，长操作只持原OS holder，删除沿同一holder等待。"""
        # TODO(5.4)：worker 结算不能抢占原生 I/O；不合作取消及整个operation/shutdown期限仍须核实。
        async with AsyncExitStack() as lifetime:
            budget = asyncio.timeout(30)
            try:
                async with budget:
                    # 锁序与删除一致：先holder，后Session；禁止网络等待长期持Session独占锁。
                    await lifetime.enter_async_context(self.deletion_holder.lock_for(session_id, exclusive=False))
                    async with self._sessions.session_write_admission(session_id, new_operation=True):
                        session = await self._sessions.get(session_id)
                        if session.workspace_id != self.workspace_id:
                            raise ValueError("外部资源 来源 Session 不属于当前工作区")
                        target = session.thread_id if thread_id is None else thread_id
                        if not target:
                            raise ValueError(f"外部资源缺少目标 Thread: session_id={session_id}")
                        ref = ThreadRef(session_id, target)

                        def check_thread() -> None:
                            # 已归档的 Thread 仍可解除原关联，不能取得新资源。
                            if not releasing:
                                self._sessions.assert_new_work(ref.session_id, ref.thread_id)
                            self._threads.resolve_thread_node(ref.session_id, ref.thread_id)

                        await run_sync_shielded(check_thread)
            except TimeoutError as error:
                if not budget.expired():
                    raise
                raise ResourceAdmissionTimeout(
                    "外部资源 Thread 准入等待超过 30 秒: "
                    f"workspace_id={self.workspace_id}, session_id={session_id}, thread_id={thread_id}"
                ) from error
            yield ref

    async def recover(self, resource_ids: Iterable[str] | None = None) -> None:
        await self._recovery.recover(resource_ids)

    @asynccontextmanager
    async def admit_resource_source(
        self, session_id: str | None, thread_id: str | None, created_by_turn_id: str | None,
    ) -> AsyncIterator[ThreadRef | None]:
        async with AsyncExitStack() as admission:
            if session_id is None and (thread_id is not None or created_by_turn_id is not None):
                raise ValueError("资源的 Thread 或 Turn 来源必须属于明确 Session")
            source = None if session_id is None else await admission.enter_async_context(
                self.admit_thread(session_id, thread_id),
            )
            # 原 Session 准入和启用绑定已核实后才等待激活；先于首次外部清单及创建。
            await admission.enter_async_context(self._transport.use_runtime())
            await self.recover(())
            yield source

    def has_session_records(self, session_id: str) -> bool:
        return any(
            any(ref.session_id == session_id for ref in record.thread_associations)
            or (record.retention_scope == "thread" and record.source_thread is not None and record.source_thread.session_id == session_id)
            for record in self._store.all()
        )

    async def _list_runtime_resources(self, resource_ids: frozenset[str] | None = None) -> list[ResourceSnapshot]:
        return (await self._transport.list_resources() if resource_ids is None else
                await self._transport.list_resources(resource_ids=resource_ids))

    async def list_resources(
        self,
        *,
        session_id: str | None = None,
        thread_id: str | None = None,
        retention_scope: RetentionScope | None = None,
        source_session_id: str | None = None,
        source_thread_id: str | None = None,
        resource_ids: frozenset[str] | None = None,
    ) -> list[ResourceSnapshot]:
        # 一次领域列表的恢复、清单和各资源锁共同消耗入口预算。
        # TODO(5.4)：同步存储与不合作取消仍须由原执行owner核实收敛。
        deadline = timeout(30)
        try:
            async with deadline:
                def matches(record: OwnedResourceRecord) -> bool:
                    refs = record.thread_associations
                    source = record.source_thread
                    if record.retention_scope == "thread" and not refs and source is not None:
                        refs = [source]
                    return (
                        (retention_scope is None or record.retention_scope == retention_scope)
                        and (source_session_id is None or (source is not None and source.session_id == source_session_id))
                        and (source_thread_id is None or (source is not None and source.thread_id == source_thread_id))
                        and ((session_id is None and thread_id is None) or any(
                            (session_id is None or ref.session_id == session_id)
                            and (thread_id is None or ref.thread_id == thread_id)
                            for ref in refs
                        ))
                    )

                candidates = self._store.all() if resource_ids is None else (
                    record for resource_id in resource_ids if (record := self._store.get(resource_id)) is not None
                )
                records = tuple(record for record in candidates if matches(record))
                # 冷恢复仍核实完整外部清单；没有匹配的权威资源时，无需再次查询外设。
                if not records:
                    return []
                await self.recover(record.resource_id for record in records)
                # 一次清单请求不占任何资源锁；合并观察时只持有当前小批次的锁。
                records = tuple(self._require_owned_resource_record(record.resource_id) for record in records)
                observed = None
                if retention_scope is None:
                    observed = index_resources(
                        await self._list_runtime_resources(resource_ids), self.workspace_id, self._store.ids(), self.kind,
                    )
                result: list[ResourceSnapshot] = []
                async def publish(batch: list[OwnedResourceRecord], snapshots: dict[str, ResourceSnapshot]) -> None:
                    # 两个 owner 按原顺序持久化；取消等待本批结算，不在解锁后补账。
                    for record in batch:
                        runtime = snapshots.get(record.resource_id)
                        confirmed = await reconcile_terminal_creation(self, record, runtime)
                        observe_resource(record, runtime, self.kind, creation_receipt=confirmed)
                    await self._store.save(*batch)
                    await self._sync_ledger(*batch)

                for offset in range(0, len(records), 32):
                    batch = records[offset:offset + 32]
                    batch_observed = observed
                    if batch_observed is None:
                        batch_ids = frozenset(record.resource_id for record in batch)
                        batch_observed = index_resources(
                            await self._list_runtime_resources(batch_ids), self.workspace_id, batch_ids, self.kind,
                        )
                    async with AsyncExitStack() as locks:
                        # 与整组释放保持同一取锁顺序，结果仍沿原记录顺序生成。
                        for resource_id in sorted(record.resource_id for record in batch):
                            await locks.enter_async_context(self._resource_lock(resource_id))
                        current: list[OwnedResourceRecord] = []
                        for before in batch:
                            record = self._require_owned_resource_record(before.resource_id)
                            if not matches(record) or (record.status == "deleted" and record.reconciliation_status == "verified"):
                                continue
                            # 整批先核冲突，不能在本批其它资源冲突前发布部分观察。
                            if record != before:
                                raise ResourceConflict(f"外部资源列表读取期间状态已改变；请刷新: {record.resource_id}")
                            current.append(record)
                        if not current:
                            continue

                        publishing = asyncio.create_task(publish(current, batch_observed))
                        try:
                            await asyncio.shield(publishing)
                        except asyncio.CancelledError as original:
                            try:
                                await run_cleanup_shielded(lambda publishing=publishing: publishing)
                            except BaseException as failure:
                                raise original from failure
                            raise
                        result.extend(resource_projection(record, batch_observed.get(record.resource_id), self.kind) for record in current)
                return sorted(result, key=lambda item: str(item["updated_at"]), reverse=True)
        except TimeoutError as error:
            if not deadline.expired():
                raise
            raise TimeoutError(
                f"外部资源列表等待超过 30 秒: workspace_id={self.workspace_id} "
                f"kind={self.kind}；保留已提交观察与原占用，未取得完整清单"
            ) from error

    async def get_resource(self, resource_id: str, *, include_output: bool = True) -> ResourceSnapshot:
        # 详情的恢复、资源锁和清单共用一次预算，不在阶段切换时重新计时。
        # TODO(5.4)：同步存储与不合作取消仍须由原执行owner核实收敛。
        deadline = timeout(30)
        try:
            async with deadline:
                await self.recover((resource_id,))
                async with self._resource_lock(resource_id):
                    record = self._require_owned_resource_record(resource_id)
                    observed = index_resources(await self._list_runtime_resources(frozenset({resource_id})), self.workspace_id, self._store.ids(), self.kind)
                    runtime = observed.get(resource_id)
                    summary = runtime
                    # Terminal 清单只含摘要；保留清单缺失语义，正文仅向所选资源读取。
                    if runtime is not None and self.kind == "terminal" and include_output:
                        runtime = await self._transport.get_resource(resource_id)
                    # 原写入已发布的创建回执在摘要内，完整输出仍沿原详情读取。
                    if await reconcile_terminal_creation(self, record, summary):
                        observe_resource(record, summary, self.kind, creation_receipt=True)
                    observe_resource(record, runtime, self.kind)
                    await self._store.save(record)
                    await self._sync_ledger(record)
                    return resource_projection(record, runtime, self.kind)
        except TimeoutError as error:
            if not deadline.expired():
                raise
            raise TimeoutError(
                f"外部资源详情等待超过 30 秒: workspace_id={self.workspace_id} "
                f"kind={self.kind}；保留已提交恢复与原占用，未取得本次观察"
            ) from error

    async def command(
        self,
        resource_id: str,
        *,
        action: str,
        expected_revision: int,
        holder_id: str,
        operation_id: str,
        thread: ThreadRef | None = None,
    ) -> ResourceSnapshot:
        # 管理入口只取得一次预算，恢复、准入、锁及多次传输不重新计时。
        # TODO(5.4)：同步写盘与不合作取消不能由异步预算抢占，外部终态仍须原owner核实。
        deadline = timeout(30)
        try:
            async with deadline, AsyncExitStack() as access:
                if action in {"attach", "detach"}:
                    if thread is None:
                        raise ValueError(f"外部资源 {action} 缺少精确 Thread")
                    await access.enter_async_context(self.admit_thread(
                        thread.session_id, thread.thread_id, releasing=action == "detach",
                    ))
                await self.recover(() if action in {"stop", "delete"} else (resource_id,))
                return await self._command(
                    resource_id, action, expected_revision, thread, holder_id, operation_id,
                )
        except TimeoutError as error:
            if not deadline.expired():
                raise
            raise TimeoutError(
                f"外部资源管理命令等待超过 30 秒: workspace_id={self.workspace_id} "
                f"kind={self.kind}, resource_id={resource_id}, action={action}, "
                f"holder_id={holder_id}, operation_id={operation_id}；"
                "保留未核实状态与原占用，未确认外部操作停止"
            ) from error

    def validate_fork_attachment_scope(
        self, reference: SessionForkOwnerReference, source: ParsedResourceUri, target: ParsedResourceUri,
        *, gateway_id: str | None,
    ) -> None:
        if (source.scope_id != target.scope_id
                or (source.gateway_authority or gateway_id) != (target.gateway_authority or gateway_id)):
            raise ValueError("fork_live_cross_workspace_unsupported: live Terminal/Browser 身份与实例不可跨工作区复制")
        self._verify_fork_reference(reference)

    def _verify_fork_reference(self, reference: SessionForkOwnerReference) -> None:
        if reference.workspace_id != self.workspace_id:
            raise ValueError("fork_live_cross_workspace_unsupported: live 资源必须属于原 owner 的同一工作区")
        if reference.kind != self.kind:
            raise ValueError("fork live 资源类型与原 owner 不一致")

    async def preflight_fork_attachment(self, reference: SessionForkOwnerReference, action: SessionForkResourceAction) -> None:
        self._verify_fork_reference(reference)
        snapshot = await self.get_resource(reference.resource_id)
        if snapshot["owner_revision"] != reference.expected_revision:
            raise ValueError("fork_live_revision_conflict: 用户选择的 owner_revision 已变化，请重新读取资源")
        decision = check_resource_target(
            resource_target_facts(snapshot),
            ResourceTargetContext(storage_domain_id=self.workspace_id, workspace_id=self.workspace_id),
            choice=action,
        )
        if not decision.available:
            raise ValueError(f"fork_live_resource_rejected: {decision.reason}")

    async def settle_fork_attachment(
        self, reference: SessionForkOwnerReference, *, action: SessionForkResourceAction,
        creation_key: str, thread: ThreadRef,
    ) -> SessionForkResourceResult:
        result = SessionForkResourceResult(
            owner_reference=reference, action=action, availability="unavailable",
            operation_state="not_dispatched", reason="用户未继承该运行资源",
        )
        if action == "omit":
            return result
        self._verify_fork_reference(reference)
        resource_id = reference.resource_id
        await observe_phase(creation_key, f"fork.live.before_attach.{self.kind}", details={
            "resource_id": resource_id, "session_id": thread.session_id, "thread_id": thread.thread_id,
        })
        try:
            _, receipt = await self.attach_for_fork(
                resource_id, creation_key=creation_key, expected_revision=reference.expected_revision, thread=thread,
            )
            current = WorkspaceResourceDTO.from_owner(await self.get_resource(resource_id))
            result.owner_resource = current
            associated = ResourceThreadRef(session_id=thread.session_id, thread_id=thread.thread_id) in current.thread_associations
            if receipt.state == "committed" and current.reconciliation_status == "verified" and associated:
                result.availability = "available"
                result.reason = None
            elif receipt.state == "committed" and not associated:
                result.reason = "原 attach 已提交；当前 owner 已解除目标关联，不自动重新关联"
            else:
                result.reason = current.error or receipt.error or "原 owner 尚未核实本次资源关联"
        except Exception as error:  # noqa: BLE001 — 目标已经发布，资源失败沿本 owner 的原回执结算。
            result.reason = public_error(
                error, stage="fork_live_settlement",
                label=(f"fork 已发布目标的 live 资源结算失败: key={creation_key} kind={self.kind} "
                       f"resource_id={resource_id} session_id={thread.session_id} thread_id={thread.thread_id}"
                       + (f"；{error}" if isinstance(error, ResourceConflict) else "")),
            )
            receipt = self.fork_attach_receipt(
                resource_id, creation_key=creation_key, expected_revision=reference.expected_revision, thread=thread,
            )
        if receipt is not None:
            result.operation_state = receipt.state
            result.committed_revision = receipt.committed_revision
        await observe_phase(creation_key, f"fork.live.after_attach.{self.kind}")
        return result

    def fork_attach_receipt(
        self, resource_id: str, *, creation_key: str, thread: ThreadRef, expected_revision: int,
    ) -> ForkAttachReceipt | None:
        """只读原 operation 历史，不将当前关联误认为本次提交证明。"""
        record = self._store.get(resource_id)
        receipt = None if record is None else record.fork_attachments.get(creation_key)
        if receipt is not None and (receipt.target_thread, receipt.expected_revision) != (thread, expected_revision):
            raise ResourceConflict("fork attach operation 的冻结目标或 expected_revision 冲突")
        return None if receipt is None else replace(receipt)

    def _fork_attach_operation_id(self, resource_id: str, creation_key: str) -> str:
        return f"fork-attach:{creation_key}:{self.kind}:{resource_id}"

    def _release_committed_fork_leases(self, record: OwnedResourceRecord) -> None:
        for receipt in record.fork_attachments.values():
            if receipt.state != "committed":
                continue
            if receipt.lease_id is None:
                raise RuntimeError("已提交 fork attach 回执缺少精确 operation lease 身份")
            lease = self._leases.get_lease(receipt.lease_id)
            if lease is None:
                raise RuntimeError("已提交 fork attach 回执缺少原 operation lease")
            if (lease.resource_id, lease.turn_stream_id, lease.operation_id, lease.holder_session_id, lease.holder_thread_id) != (
                record.resource_id, f"fork:{receipt.creation_key}",
                self._fork_attach_operation_id(record.resource_id, receipt.creation_key),
                receipt.target_thread.session_id, receipt.target_thread.thread_id,
            ):
                raise RuntimeError("fork attach 回执与原 operation lease 身份冲突")
            if lease.status == "dispatching":
                # 原持久回执核完完整身份后才解除派发保护，损坏回执不得触发普通finally释放。
                self._leases.finish_operation_dispatch(lease.lease_id, release_lease=True)
            elif lease.status in {"active", "reconcile_required"}:
                # 只完成这一条已提交的操作；资源本身仍存活，不使用资源终态 settle。
                self._leases.release(lease.lease_id)

    async def attach_for_fork(
        self, resource_id: str, *, creation_key: str, expected_revision: int, thread: ThreadRef,
    ) -> tuple[ResourceSnapshot, ForkAttachReceipt]:
        """仅为 fork 的发布后恢复保留最小回执，实际 attach 共用原命令写入方。"""
        # TODO(5.4)：同步写盘与不合作取消仍须原owner核实；此预算不证明外部停止。
        budget = timeout(30)
        try:
            async with budget:
                await self.recover((resource_id,))
                async with self._resource_lock(resource_id):
                    existing = self.fork_attach_receipt(
                        resource_id, creation_key=creation_key, thread=thread, expected_revision=expected_revision,
                    )
                if existing is not None:
                    return await self.get_resource(resource_id), existing
                async with self.admit_thread(thread.session_id, thread.thread_id), self._resource_lock(resource_id):
                    record = self._require_owned_resource_record(resource_id)
                    existing = self.fork_attach_receipt(
                        resource_id, creation_key=creation_key, thread=thread, expected_revision=expected_revision,
                    )
                    if existing is not None:
                        return resource_projection(record, None, self.kind), existing
                    receipt = ForkAttachReceipt(creation_key, thread, expected_revision, "rejected")
                    try:
                        decision = check_resource_target(
                            resource_target_facts(resource_projection(record, None, self.kind)),
                            ResourceTargetContext(storage_domain_id=self.workspace_id, workspace_id=self.workspace_id,
                                                  owner_session_id=thread.session_id, owner_thread_id=thread.thread_id),
                            choice="reuse_reference",
                        )
                        if not decision.available:
                            raise ResourceConflict(decision.reason)
                        snapshot = await self._command_record(
                            record, "attach", expected_revision, thread, f"fork:{creation_key}",
                            self._fork_attach_operation_id(resource_id, creation_key), fork_attachment=receipt,
                        )
                    except Exception as error:  # noqa: BLE001 — 原异常进入统一诊断，已派发回执仍由原 owner 结算。
                        # 已派发的失败保持 dispatching/unknown；绝不因存活快照自动重发。
                        record = self._require_owned_resource_record(resource_id)
                        receipt = record.fork_attachments.get(creation_key) or ForkAttachReceipt(
                            creation_key, thread, expected_revision, "rejected",
                        )
                        receipt.error = public_error(
                            error, stage="fork_live_attach",
                            label=(f"fork attach 未完成: workspace_id={self.workspace_id} kind={self.kind} "
                                   f"resource_id={resource_id} creation_key={creation_key}"
                                   + (f"；{error}" if isinstance(error, ResourceConflict) else "")),
                        )
                        record.fork_attachments[creation_key] = receipt
                        await self._store.save(record)
                        snapshot = resource_projection(record, None, self.kind)
                    return snapshot, replace(receipt)
        except TimeoutError as error:
            if not budget.expired():
                raise
            raise TimeoutError(
                "外部资源 fork 关联等待超过 30 秒: "
                f"workspace_id={self.workspace_id}, kind={self.kind}, resource_id={resource_id}, "
                f"creation_key={creation_key}；保留原回执与占用，未确认外部操作停止"
            ) from error

    async def _command(
        self,
        resource_id: str,
        action: str,
        expected_revision: int,
        thread: ThreadRef | None,
        holder_id: str,
        operation_id: str,
    ) -> ResourceSnapshot:
        async with self._resource_lock(resource_id):
            record = self._require_owned_resource_record(resource_id)
            return await self._command_record(
                record, action, expected_revision, thread, holder_id, operation_id
            )

    async def _command_record(
        self,
        record: OwnedResourceRecord,
        action: str,
        expected_revision: int,
        thread: ThreadRef | None,
        holder_id: str,
        operation_id: str,
        lease_id: str | None = None,
        stop_reason: str | None = None,
        fork_attachment: ForkAttachReceipt | None = None,
    ) -> ResourceSnapshot:
        resource_id = record.resource_id
        if record.status == "deleted" and record.reconciliation_status == "verified":
            raise ResourceConflict("外部资源 已删除")
        if record.owner_revision != expected_revision:
            raise ResourceConflict(
                f"外部资源 版本冲突: expected={expected_revision}, actual={record.owner_revision}"
            )
        if action == "delete" and record.thread_associations:
            raise ResourceConflict("外部资源 仍有关联；请先解除关联")
        if action in {"stop", "delete"}:
            return await self._stop_record(
                record, delete=action == "delete", thread=thread, holder_id=holder_id,
                operation_id=operation_id, lease_id=lease_id, reason=stop_reason,
            )
        self._verified(record)
        if action == "detach" and any(
            lease.lease_id != lease_id
            and (lease.holder_session_id, lease.holder_thread_id) == (thread.session_id, thread.thread_id)
            for lease in self._leases.leases_for_resource(resource_id)
        ):
            raise ResourceConflict("目标 Thread 仍持有有效或待核实 operation lease")
        if (
            action == "attach"
            and record.retention_scope == "thread"
            and thread != record.source_thread
        ):
            raise ResourceConflict(
                "临时 外部资源 只能关联来源 Thread；请先提升为 workspace"
            )
        if action not in {"promote", "attach", "detach"}:
            raise ValueError(f"外部资源 不支持操作: {action}")
        async with (
            self._management_lease(record, thread, holder_id, operation_id, lease_id) as acquired_lease_id,
            resource_operation_dispatch(self, record, acquired_lease_id, operation=None),
        ):
            if fork_attachment is not None:
                fork_attachment.state = "dispatching"
                fork_attachment.lease_id = acquired_lease_id
                record.fork_attachments[fork_attachment.creation_key] = fork_attachment
                await self._store.save(record)
            if fork_attachment is not None:
                await observe_phase(fork_attachment.creation_key, f"fork.live.dispatched.{self.kind}")
            retained_associations: list[str | None] = [
                f"{ref.session_id}/{ref.thread_id}" for ref in record.thread_associations
                if action != "detach" or ref != thread
            ]
            if record.retention_scope == "workspace":
                retained_associations.append(None)
            await self._advance_revision(record, retained_associations=retained_associations)
            runtime = await self._transport.get_resource(resource_id)
            observe_resource(record, runtime, self.kind)
            self._verified(record)
            if action == "promote":
                record.retention_scope = "workspace"
                record.unattached_since = None
            elif action == "attach":
                if thread not in record.thread_associations:
                    record.thread_associations.append(thread)
                record.unattached_since = None
            else:
                record.thread_associations = [
                    ref for ref in record.thread_associations if ref != thread
                ]
                if (
                    record.retention_scope == "thread"
                    and not record.thread_associations
                ):
                    record.unattached_since = record.unattached_since or self._now()
            record.updated_at = self._now()
            if fork_attachment is not None:
                fork_attachment.state = "committed"
                fork_attachment.committed_revision = record.owner_revision
            await self._store.save(record)
            if fork_attachment is not None:
                await observe_phase(fork_attachment.creation_key, f"fork.live.committed.{self.kind}")
            await self._sync_ledger(record)
            return resource_projection(record, runtime, self.kind)

    async def _stop_record(
        self, record: OwnedResourceRecord, *, delete: bool, thread: ThreadRef | None,
        holder_id: str, operation_id: str, lease_id: str | None = None, reason: str | None = None,
    ) -> ResourceSnapshot:
        """管理命令与生命周期清理共用停止准入；未知状态交由原进程 owner 核实。"""
        resource_id = record.resource_id
        if any(
            lease.status == "active" and lease.lease_id != lease_id
            for lease in self._leases.leases_for_resource(resource_id)
        ):
            raise ResourceConflict("外部资源 仍有有效 operation lease")
        failure = await self._recovery.recover_locked(resource_id, for_stop=True)
        if failure is not None:
            raise failure
        record = self._require_owned_resource_record(resource_id)
        takeover = False
        pending_creation = record.status == "creating" and record.reconciliation_status != "verified"
        if record.reconciliation_status != "verified":
            if not pending_creation:
                runtime = await self._transport.get_resource(resource_id)
                await self._reconcile_stopped_record(record, runtime)
                if record.reconciliation_status == "verified" and (
                    record.status == "deleted" or (not delete and record.status in STOPPED_STATUSES)
                ):
                    return resource_projection(record, runtime, self.kind)
                if record.reconciliation_status != "verified":
                    observe_resource(record, runtime, self.kind)
                    if runtime["transport_owner_revision"] != record.owner_revision:
                        raise ResourceConflict("外部资源 接管观察版本与当前 owner 不一致；请刷新资源")
            if record.reconciliation_status != "verified":
                if lease_id is not None:
                    raise ResourceConflict("外部资源 接管必须取得新的管理 operation 身份")
                if not delete and record.status in {"deleted", "deleting"}:
                    raise ResourceConflict("外部资源 删除尚未核实；请显式完成 delete")
                takeover = True
        if not takeover:
            self._verified(record)
        leases = [lease for lease in self._leases.leases_for_resource(resource_id) if lease.lease_id != lease_id]
        if leases and not takeover:
            raise ResourceConflict("外部资源 仍有有效或待核实 operation lease")
        if any((lease.turn_stream_id, lease.operation_id) == (holder_id, operation_id) for lease in leases):
            raise ResourceConflict("外部资源 原 operation 结果尚未核实；请发起新的管理操作")
        async with self._management_lease(
            record, thread, holder_id, operation_id, lease_id, allow_unverified=takeover,
        ) as acquired_lease_id:
            if pending_creation:
                cancelled = await cancel_pending_creation(self, record, acquired_lease_id)
                if cancelled is not None:
                    return cancelled
            if delete:
                record.thread_associations = []
            return await self._stop_or_delete(record, delete=delete, reason=reason, lease_id=acquired_lease_id)

    async def _advance_revision(
        self, record: OwnedResourceRecord, *, for_stop: bool = False,
        retained_associations: list[str | None] | None = None,
    ) -> None:
        record.owner_revision += 1
        record.updated_at = self._now()
        try:
            await self._store.save(record)
            await self._transport.sync_owner_revision(
                record.resource_id, record.owner_revision, for_stop=for_stop,
                retained_associations=retained_associations,
            )
        except BaseException:
            saved = self._store.get(record.resource_id)
            if saved is not None and saved.owner_revision == record.owner_revision:
                # 写盘结算后取消仍可能尚未派发同步；不能回退版本或遗失原管理恢复入口。
                self._recovery.retain_revision(record.resource_id, record.owner_revision)
            raise

    async def _stop_or_delete(
        self, record: OwnedResourceRecord, *, delete: bool, lease_id: str, reason: str | None = None,
    ) -> ResourceSnapshot:
        async with resource_operation_dispatch(self, record, lease_id, operation=None):
            record.status = "deleting" if delete else "stopping"
            record.updated_at = self._now()
            await self._store.save(record)
            # 停止先撤销旧授权；真实执行的排空由外部owner在关闭运行时后核实。
            await self._advance_revision(record, for_stop=True)
            details = {"workspace_id": self.workspace_id, "resource_id": record.resource_id,
                       "kind": self.kind, "delete": delete, "owner_revision": record.owner_revision}
            await observe_phase(lease_id, "resource.stop.before_dispatch", details=details)
            result = await (
                self._transport.delete_resource(record.resource_id)
                if delete
                else self._transport.stop_resource(record.resource_id, reason=reason)
            )
            await observe_phase(lease_id, "resource.stop.after_receipt", details=details)
            runtime = result.get(self.kind)
            if not isinstance(runtime, dict):
                raise TypeError("外部资源 owner 未收到停止/删除的完整外部回执")
            if type(runtime.get("transport_owner_revision")) is not int or runtime["transport_owner_revision"] != record.owner_revision:
                raise ResourceConflict("外部资源 停止/删除回执版本与本次操作不一致")
            observe_resource(record, runtime, self.kind)
            if runtime.get("reconciliation_status") != "verified" or record.status not in STOPPED_STATUSES or (delete and record.status != "deleted"):
                raise RuntimeError(
                    f"外部资源 停止/删除结果尚未核实: status={record.status}"
                )
            record.reconciliation_status = "verified"
            record.pending_creation_lease_id = None
            record.error = None
            record.unattached_since = None if delete else record.unattached_since
            await self._store.save(record)
            await self._sync_ledger(record)
            for pending in self._leases.leases_for_resource(record.resource_id):
                if pending.lease_id != lease_id and pending.status in {"dispatching", "reconcile_required"}:
                    await self._leases.settle(pending.lease_id)
            return resource_projection(record, runtime, self.kind)

    async def cleanup_resources_for_thread_unload(
        self, session_id: str, thread_id: str, generation: int
    ) -> None:
        """Runtime lease 排空后的同代通知；临时孤儿也按不可变来源立即清理。"""
        ref = ThreadRef(session_id, thread_id)
        if not self._thread_release_fence(session_id, thread_id, generation):
            raise ResourceConflict(
                "外部资源 Thread 释放不属于当前卸载中的 runtime generation"
            )
        if not self._store.ids():
            return
        await self._apply_resource_cleanup(
            lambda item: item == ref,
            holder_id=f"thread-unload:{session_id}/{thread_id}:{generation}",
            operation_id=f"unload:{generation}",
        )

    async def cleanup_session(
        self, session_id: str, *,
        action: Literal["release", "stop", "delete"] = "release",
        thread_id: str | None = None,
    ) -> int:
        """准入关闭后按策略停止或释放资源，不重入调用方的 Session gate。"""
        if not self._store.ids():
            return 0
        return await self._apply_resource_cleanup(
            lambda ref: ref.session_id == session_id and (thread_id is None or ref.thread_id == thread_id),
            holder_id=f"session-{action}:{session_id}",
            operation_id=f"{action}:{session_id}:{thread_id or 'all'}",
            action=action,
        )

    async def _apply_resource_cleanup(
        self,
        matches: Callable[[ThreadRef], bool],
        *,
        holder_id: str,
        operation_id: str,
        action: Literal["release", "stop", "delete"] = "release",
    ) -> int:
        # 每次生命周期清理是新的管理尝试；旧未知占用只在核实终态后结清。
        operation_id = f"{operation_id}:{create_uuid_hex()}"
        locked: dict[str, asyncio.Lock] = {}
        tasks: list[asyncio.Task[None]] = []
        failure: BaseException | None = None

        def matches_record(record: OwnedResourceRecord) -> bool:
            return (
                any(matches(ref) for ref in record.thread_associations)
                or (record.retention_scope == "thread" and record.source_thread is not None and matches(record.source_thread))
            )

        def stops_resource(record: OwnedResourceRecord) -> bool:
            if record.retention_scope == "thread" or action == "delete":
                return True
            return action == "stop" and all(matches(ref) for ref in record.thread_associations)

        async def release(record: OwnedResourceRecord, stopping: bool) -> None:
            try:
                if record.status == "deleted" and record.reconciliation_status == "verified":
                    return
                if stopping:
                    await self._stop_record(
                        record, delete=action == "delete" or action == "release", thread=None,
                        holder_id=holder_id, operation_id=operation_id,
                    )
                else:
                    async with (
                        self._management_lease(record, None, holder_id, operation_id) as lease_id,
                        resource_operation_dispatch(self, record, lease_id, operation=None),
                    ):
                        remaining = [ref for ref in record.thread_associations if not matches(ref)]
                        await self._advance_revision(record, retained_associations=[
                            None, *(f"{ref.session_id}/{ref.thread_id}" for ref in remaining),
                        ])
                        record.thread_associations = remaining
                        record.updated_at = self._now()
                        await self._store.save(record)
            finally:
                # 完整preflight后各任务接管自己的原锁，成功项不等其它网络回执。
                locked.pop(record.resource_id).release()

        # 准备、全量检查与各资源释放共用一次预算；超时不是停止证明。
        # TODO：同步写盘、不合作取消及外部终止仍须沿原owner核实。
        deadline = timeout(30)
        try:
            async with deadline:
                await self.recover(())
                affected = [
                    record
                    for record in self._store.all()
                    if (record.status != "deleted" or record.reconciliation_status != "verified")
                    and matches_record(record)
                ]
                # 需要销毁的资源在停止链按 for_stop 恢复，不能先等待依赖停止的旧操作。
                await self.recover(
                    record.resource_id for record in affected
                    if not stops_resource(record)
                )
                # 先核原终态；仍未知的停止交给同一管理链，网络观察不持有其它资源锁。
                for record in affected:
                    if record.reconciliation_status != "verified":
                        async with self._resource_lock(record.resource_id):
                            current = self._require_owned_resource_record(record.resource_id)
                            if current.reconciliation_status != "verified":
                                runtime = await self._transport.get_resource(record.resource_id)
                                await self._reconcile_stopped_record(current, runtime)
                for resource_id in sorted(record.resource_id for record in affected):
                    lock = self._resource_lock(resource_id)
                    await lock.acquire()
                    locked[resource_id] = lock
                current_records = [self._require_owned_resource_record(record.resource_id) for record in affected]
                cleanup = [(record, stops_resource(record)) for record in current_records if matches_record(record)]
                # 从全量preflight到任务接管之间不让出事件循环，避免新lease插入。
                for record, stopping in cleanup:
                    if not stopping:
                        self._verified(record)
                    if action == "delete" and any(not matches(ref) for ref in record.thread_associations):
                        raise ResourceConflict(f"资源仍被其它 Thread 关联，不能随当前目标删除: {record.resource_id}")
                    if any(
                        (lease.status == "active" if stopping else (
                            lease.holder_session_id is None
                            or matches(ThreadRef(lease.holder_session_id, lease.holder_thread_id))
                        ))
                        for lease in self._leases.leases_for_resource(record.resource_id)
                    ):
                        raise ResourceConflict(
                            f"Thread 释放仍有未结清 外部资源 operation: {record.resource_id}"
                        )
                tasks = [asyncio.create_task(release(record, stopping)) for record, stopping in cleanup]
                if tasks:
                    # 等待者保留原取消；各资源结果统一在排空后收集。
                    await asyncio.wait(tasks)
        except BaseException as error:  # noqa: BLE001 - 排空本批后连同原资源错误重新抛出。
            failure = error
        finally:
            for task in tasks:
                task.cancel()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for lock in locked.values():
                lock.release()
        # 到期或取消不能覆盖此前已返回的失败；本次取消产生的子任务取消只归属入口。
        errors = [result for result in results if isinstance(result, BaseException)
                  and (failure is None or not isinstance(result, asyncio.CancelledError))]
        if isinstance(failure, asyncio.CancelledError):
            if errors:
                raise failure from BaseExceptionGroup("外部资源关联释放存在未收敛资源", errors)
            raise failure
        if isinstance(failure, TimeoutError) and deadline.expired():
            deadline_error = TimeoutError(
                f"外部资源关联释放等待超过 30 秒: workspace_id={self.workspace_id} kind={self.kind} "
                f"holder_id={holder_id}；保留未核实记录与原占用，未确认外部操作停止"
            )
            deadline_error.__cause__ = failure
            failure = deadline_error
        if failure is not None:
            errors.append(failure)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("外部资源关联释放存在未收敛资源", errors)
        return len(tasks)

    async def sweep_orphans(self) -> list[ResourceSnapshot]:
        if not self._store.ids():
            return []

        async def reclaim(resource_id: str) -> ResourceSnapshot | Exception | None:
            try:
                # 冷恢复与删除均按原资源锁推进，单项同步或回执等待不占住整批。
                await self.recover((resource_id,))
                async with self._resource_lock(resource_id):
                    record = self._require_owned_resource_record(resource_id)
                    if (
                        record.status == "deleted"
                        or record.retention_scope != "thread"
                        or record.thread_associations
                        or record.unattached_since is None
                        or (
                            self._clock() - datetime.fromisoformat(record.unattached_since)
                        ).total_seconds()
                        < ORPHAN_GRACE_SECONDS
                        or self._leases.leases_for_resource(record.resource_id)
                    ):
                        return None
                    self._verified(record)
                    async with self._management_lease(
                        record, None, f"orphan-reclaim:{record.resource_id}",
                        f"reclaim:{record.unattached_since}",
                    ) as lease_id:
                        return await self._stop_or_delete(record, delete=True, lease_id=lease_id)
            except Exception as error:  # noqa: BLE001 - 同批其它资源收敛后按原顺序汇总。
                return error

        # 一次回收的准备、恢复、锁及删除共用入口预算；取消不等于终止证明。
        # TODO：同步阻塞与不响应取消的外部操作仍须原owner终止核实。
        deadline = timeout(30)
        errors: list[Exception] = []
        try:
            async with deadline:
                await self.recover(())
                tasks = [asyncio.create_task(reclaim(resource_id)) for resource_id in self._store.ids()]
                try:
                    results = await asyncio.gather(*tasks)
                except BaseException:
                    for task in tasks:
                        task.cancel()
                    settled = await asyncio.gather(*tasks, return_exceptions=True)
                    # 已完成的回收错误不能被另一项的超时或取消覆盖。
                    errors = [result for result in settled if isinstance(result, Exception)]
                    raise
                errors = [result for result in results if isinstance(result, Exception)]
                if errors:
                    raise ExceptionGroup("外部资源 孤儿回收存在未收敛资源", errors)
                return [result for result in results if isinstance(result, dict)]
        except asyncio.CancelledError as error:
            if errors:
                raise error from ExceptionGroup("外部资源 孤儿回收存在未收敛资源", errors)
            raise
        except TimeoutError as error:
            if not deadline.expired():
                raise
            expired = TimeoutError(
                f"外部资源孤儿回收等待超过 30 秒: workspace_id={self.workspace_id} kind={self.kind}；"
                "保留未核实记录与原占用，未确认外部操作停止"
            )
            expired.__cause__ = error
            if errors:
                raise ExceptionGroup("外部资源 孤儿回收存在未收敛资源", [*errors, expired]) from error
            raise expired from error

    async def transport_grant(
        self,
        resource_id: str,
        *,
        expected_revision: int,
        thread: ThreadRef | None = None,
        holder_id: str,
        operation_id: str,
    ) -> ResourceSnapshot:
        # 原预检、恢复、准入和签发共用预算，派发后的未知结果仍由原lease链保留。
        # TODO(5.4)：同步写盘与不合作取消不能由此预算抢占，外部终态仍须原owner核实。
        deadline = timeout(30)
        try:
            async with deadline:
                # 已核实的非运行资源不再请求外部服务，终态也不因晚到授权变成 unknown。
                async with self._resource_lock(resource_id):
                    record = self._require_owned_resource_record(resource_id)
                    if record.reconciliation_status == "verified" and record.status != "running":
                        raise ResourceConflict("外部资源 不在运行状态，不能签发传输授权")
                await self.recover((resource_id,))
                if thread is not None:
                    async with self.admit_thread(thread.session_id, thread.thread_id):
                        return await self._grant(
                            resource_id, expected_revision, thread, holder_id, operation_id
                        )
                return await self._grant(
                    resource_id, expected_revision, None, holder_id, operation_id
                )
        except TimeoutError as error:
            if not deadline.expired():
                raise
            raise TimeoutError(
                f"外部资源传输授权等待超过 30 秒: resource_id={resource_id}；"
                "保留未核实记录与原占用，未确认外部授权或资源已经停止"
            ) from error

    async def _grant(
        self,
        resource_id: str,
        revision: int,
        thread: ThreadRef | None,
        holder_id: str,
        operation_id: str,
    ) -> ResourceSnapshot:
        async with self._resource_lock(resource_id):
            record = self._require_owned_resource_record(resource_id)
            self._verified(record)
            if record.status != "running":
                raise ResourceConflict("外部资源 不在运行状态，不能签发传输授权")
            if record.owner_revision != revision:
                raise ResourceConflict(
                    "外部资源 传输授权版本已过期，请刷新资源"
                )
            if thread is None and record.retention_scope != "workspace":
                raise ResourceConflict(
                    "临时 外部资源 传输必须绑定有效关联 Thread"
                )
            if thread is not None and thread not in record.thread_associations:
                raise ResourceConflict("Thread 尚未关联 外部资源")
            async with self._management_lease(record, thread, holder_id, operation_id) as lease_id:
                result: ResourceSnapshot | None = None
                rejection: ResourceTransportGrantRejected | None = None
                async with resource_operation_dispatch(self, record, lease_id, operation=None):
                    runtime = await self._transport.get_resource(resource_id)
                    await self._observe_grant_snapshot(record, runtime)
                    if record.status == "running" and record.owner_revision == revision:
                        try:
                            grant = await self._transport.issue_transport_grant(
                                resource_id, owner_revision=revision,
                                association=None if thread is None else f"{thread.session_id}/{thread.thread_id}",
                            )
                        except ResourceTransportGrantRejected as error:
                            snapshot = error.snapshot
                            if snapshot.get("status") == "running" and snapshot.get("transport_owner_revision") == revision:
                                raise ValueError("外部资源 传输拒绝快照没有状态或版本冲突") from error
                            await self._observe_grant_snapshot(record, snapshot)
                            rejection = error
                        else:
                            if (
                                grant.get("resource_id") != resource_id
                                or type(grant.get("owner_revision")) is not int
                                or grant["owner_revision"] != revision
                                or any(not isinstance(grant.get(key), str) or not grant[key]
                                       for key in ("grant_token", "expires_at"))
                            ):
                                error = TypeError(
                                    f"外部资源传输授权回执无效: stage=grant.receipt, resource_id={resource_id}"
                                )
                                report_failure(error, detail=str(error))
                                raise mark_public_failure(error)
                            result = {**grant, "resource": resource_projection(record, runtime, self.kind)}
                # 核实未签发的冲突先提交同一原lease回执，不按未知授权保活。
                if result is None:
                    raise ResourceConflict("外部资源 运行状态或传输授权版本已改变，请刷新资源") from rejection
                return result

    async def _observe_grant_snapshot(
        self, record: OwnedResourceRecord, runtime: ResourceSnapshot,
    ) -> None:
        revision = runtime.get("transport_owner_revision")
        if (
            runtime.get("reconciliation_status") != "verified"
            or not isinstance(runtime.get("status"), str)
            or not runtime["status"]
            or not isinstance(revision, int)
            or isinstance(revision, bool)
            or revision < record.owner_revision
        ):
            raise ValueError("外部资源 传输授权快照未核实或版本已经过期")
        # 先由同一事实边界核对资源与工作区身份，再接受当前版本；绝不回退 owner。
        observe_resource(record, runtime, self.kind)
        record.owner_revision = revision
        await self._store.save(record)
        await self._sync_ledger(record)

    async def _reconcile_stopped_record(
        self,
        record: OwnedResourceRecord,
        runtime: ResourceSnapshot | None,
        *,
        pending_leases: list[ResourceLease] | None = None,
    ) -> list[ResourceLease]:
        pending = (
            self._leases.leases_for_resource(record.resource_id)
            if pending_leases is None
            else pending_leases
        )
        if any(lease.status not in {"dispatching", "reconcile_required"} for lease in pending):
            return pending
        # 只接受当前身份、非旧版本且已核实停止的外部事实；不声称旧操作成功。
        if runtime is None or runtime.get("reconciliation_status") != "verified" or runtime.get("status") not in STOPPED_STATUSES:
            return pending
        revision = runtime.get("transport_owner_revision")
        if type(revision) is not int or revision < record.owner_revision:
            return pending
        observe_resource(record, runtime, self.kind)
        record.reconciliation_status = "verified"
        record.pending_creation_lease_id = None
        record.owner_revision = revision
        record.error = None
        await self._store.save(record)
        for lease in pending:
            await self._leases.settle(lease.lease_id)
        await self._sync_ledger(record)
        return []

    def _resource_lock(self, resource_id: str) -> asyncio.Lock:
        # 创建意图先于租约登记发布；先取得原锁，再检查租约和资源状态。
        if resource_id not in self._store.ids():
            raise KeyError(f"外部资源 owner 资源不存在: {resource_id}")
        return self._resource_locks[resource_id]

    def _require_owned_resource_record(self, resource_id: str) -> OwnedResourceRecord:
        record = self._store.get(resource_id)
        if record is None:
            raise KeyError(f"外部资源 owner 资源不存在: {resource_id}")
        # owner 的 unknown 写盘可能失败；原账本的未核实事实不能被普通读取消除。
        external = self._leases.get(resource_id)
        unconfirmed_dispatch = any(
            lease.status == "dispatching" for lease in self._leases.leases_for_resource(resource_id)
        )
        if record.reconciliation_status == "verified" and (
            unconfirmed_dispatch or (external is not None and external.status in {"unknown", "orphaned"})
        ):
            record.reconciliation_status = "reconcile_required"
            record.error = record.error or "原资源账本的运行事实或 operation 尚未核实"
        return record

    def _acquire(
        self,
        record: OwnedResourceRecord,
        ref: ThreadRef | None,
        holder_id: str,
        operation_id: str,
        *,
        allow_unverified: bool = False,
        existing_resource_tool: bool = False,
    ) -> str:
        prefix = self.guarded_tool_lease_prefix if existing_resource_tool else None
        return self._leases.acquire_operation(
            resource_id=record.resource_id,
            holder_id=holder_id,
            operation_id=operation_id,
            holder_session_id=None if ref is None else ref.session_id,
            holder_thread_id=None if ref is None else ref.thread_id,
            lease_id=f"{prefix or self.kind}:{create_uuid_hex()}",
            allow_stopped=True,
            allow_unverified=allow_unverified,
        ).lease_id

    def _can_release_idle_tool_lease(self, lease: ResourceLease) -> bool:
        # 前缀由 owner 独占分配，不从外部 holder 或模型提供的 operation_id 推导。
        prefix, _, identity = lease.lease_id.rpartition(":")
        return (
            prefix == self.guarded_tool_lease_prefix
            and re.fullmatch(r"[0-9a-f]{32}", identity) is not None
            and lease.holder_session_id is not None and lease.holder_thread_id is not None
        )

    @asynccontextmanager
    async def _management_lease(
        self,
        record: OwnedResourceRecord,
        ref: ThreadRef | None,
        holder_id: str,
        operation_id: str,
        lease_id: str | None = None,
        *,
        allow_unverified: bool = False,
    ) -> AsyncIterator[str]:
        if lease_id is not None:
            lease = self._leases.get_lease(lease_id)
            if (
                lease is None
                or lease.status != "active"
                or (lease.resource_id, lease.turn_stream_id, lease.operation_id)
                != (record.resource_id, holder_id, operation_id)
            ):
                raise ResourceConflict("外部资源 操作引用不是当前有效 lease")
            # 连续工具沿自己的原operation收尾，管理入口不重新取得或释放。
            yield lease_id
            return
        cancelled = Event()
        acquired: str | None = None

        def acquire() -> None:
            nonlocal acquired
            if not cancelled.is_set():
                acquired = self._acquire(
                    record, ref, holder_id, operation_id, allow_unverified=allow_unverified,
                )

        async def release() -> None:
            if acquired is not None:
                await run_sync_shielded(self._release_operation_lease, acquired)

        acquiring = asyncio.create_task(run_sync_shielded(acquire))
        try:
            await asyncio.shield(acquiring)
        except asyncio.CancelledError as original:
            cancelled.set()

            async def settle_unstarted() -> None:
                await acquiring
                # 原调用尚未派发；已开始的获取须先结算，再释放精确原占用。
                await release()

            try:
                await run_cleanup_shielded(settle_unstarted)
            except BaseException as failure:
                raise original from failure
            raise
        assert acquired is not None
        try:
            yield acquired
        except BaseException as original:
            try:
                await run_cleanup_shielded(release)
            except BaseException as failure:
                raise original from failure
            raise
        else:
            releasing = asyncio.create_task(release())
            try:
                await asyncio.shield(releasing)
            except asyncio.CancelledError as original:
                try:
                    await run_cleanup_shielded(lambda: releasing)
                except BaseException as failure:
                    raise original from failure
                raise

    def _release_operation_lease(self, lease_id: str) -> None:
        lease = self._leases.get_lease(lease_id)
        if lease is None:
            raise KeyError(f"外部资源 operation 缺少原 lease: {lease_id}")
        # 未知占用交给终态对账；迟到收尾也不能把 settled 回写成普通 released。
        if lease.status == "active":
            self._leases.release(lease_id)

    @staticmethod
    def _verified(record: OwnedResourceRecord, *, before_dispatch: bool = False) -> None:
        if record.reconciliation_status != "verified":
            if before_dispatch:
                raise ResourceRequestNotDispatched(
                    f"原资源 {record.resource_id} 的状态尚未核实；先读取该资源，不要重发原操作。"
                )
            raise ResourceConflict(
                f"外部资源 尚待 owner 核实: {record.resource_id}, {record.error}"
            )

    async def _unknown(
        self, record: OwnedResourceRecord, error: BaseException, *, lease_id: str | None = None, creating: bool = False,
    ) -> None:
        # 丢弃未发布草稿，失败的关联、scope、版本与终态不能混入 unknown 回执。
        record = self._require_owned_resource_record(record.resource_id)
        record.reconciliation_status = "unknown"
        if (creating and self.kind == "terminal" and record.status == "creating"
                and isinstance(error, (TimeoutError, ConnectionError, asyncio.CancelledError))):
            record.pending_creation_lease_id = lease_id
        record.error = public_error(
            error, stage="resource_operation_unknown",
            label=(f"外部资源操作结果未核实: workspace_id={self.workspace_id} kind={self.kind} "
                   f"resource_id={record.resource_id}"
                   + (f"；{error}" if isinstance(error, ResourceConflict) else "")),
        )
        record.updated_at = self._now()
        async def persist() -> None:
            # TODO(5.2)：派发已有原dispatching保护；失败不能视为unknown持久成功，完整旧代接管仍须核实。
            # 先保护本次占用；unknown 记录再次写盘失败也不能由普通 finally 释放。
            await run_sync_shielded(
                self._leases.update_external_state,
                record.resource_id, lifetime_scope=record.retention_scope,
                status="unknown", unresolved_lease_id=lease_id,
            )
            await self._store.save(record)

        # 原错误的两步收尾共用一次保护；排队和写盘期间的新取消不能跳过记录保存。
        await run_cleanup_shielded(persist)

    async def _sync_ledger(self, *records: OwnedResourceRecord) -> None:
        syncing = asyncio.create_task(run_sync_shielded(
            self._leases.update_external_states,
            [(record.resource_id, record.retention_scope, lease_status(record)) for record in records],
        ))
        try:
            await asyncio.shield(syncing)
        except asyncio.CancelledError as original:
            try:
                await run_cleanup_shielded(lambda: syncing)
            except BaseException as failure:
                raise original from failure
            raise

    def _now(self) -> str:
        return self._clock().isoformat()
