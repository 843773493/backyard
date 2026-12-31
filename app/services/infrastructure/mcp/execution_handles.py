"""原 Owner 的有界短期 handle；持久占用只写 ExternalResourceLeaseLedger。"""

from __future__ import annotations

import asyncio
from _thread import RLock
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from backyard_plugin_sdk.lifecycle import LifetimeScope, run_cleanup_shielded
from langchain_core.messages import ToolCall
from langchain_core.tools import BaseTool

from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.itemized.identity.tool_call_identity import (
    provider_tool_call_id,
    software_tool_operation_id,
)
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)
from app.services.infrastructure.mcp.extension_catalog import (
    ExtensionCatalogBindingRef,
    ExtensionTargetBinding,
    ExtensionTargetResolutionError,
    member_readiness,
    payload_digest,
)
from app.services.infrastructure.mcp.invocation import (
    ExtensionExecutionTarget,
    McpExecutionOwner,
    McpResourceUse,
)
from app.services.infrastructure.mcp.session_runtime import McpServerRuntime

CallRetention = Callable[[Sequence[ToolCall]], None]
ReservationKey = tuple[str, ...]


@dataclass(frozen=True, slots=True)
class McpExecutionHandle:
    binding: ExtensionTargetBinding
    tool: BaseTool
    runtime: McpServerRuntime


@dataclass(slots=True)
class _Reservation:
    handles: dict[str, McpExecutionHandle]
    lease_ids: tuple[str, ...]
    deadline: datetime
    pending_operations: dict[str, bool] | None = None
    receiving: bool = True
    programmatic_parent_call_ids: set[str] | None = None
    timer: asyncio.TimerHandle | None = None
    binding_ref: ExtensionCatalogBindingRef | None = None
    execution_owner: McpExecutionOwner | None = None


class McpExecutionHandles:
    """只保留已获准的原对象引用，不持久化目录或复制 canonical 调用正文。"""

    def __init__(
        self, *, leases: ExternalResourceLeaseLedger, lock: RLock,
        resolve_active: Callable[[ExtensionTargetBinding], McpExecutionHandle], timeout_seconds: int,
        retention_error: Callable[[ExtensionTargetBinding], str | None],
    ) -> None:
        self._leases = leases
        self._lock = lock
        self._resolve_active = resolve_active
        self._retention_error = retention_error
        self._timeout_seconds = timeout_seconds
        self._reservations: dict[ReservationKey, _Reservation] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()

    async def reconcile_lost_handles(self) -> None:
        """重启失去原 handle，只撤销未来资格；实际外部操作继续独立对账。"""
        # 原内存清理可能撤销asyncio定时器，仍在调用方事件循环执行。
        self.close()

        def reconcile() -> None:
            # 冷账本回收不持目录publication锁。
            resource_ids = [resource.resource_id for resource in self._leases.records_by_kind("mcp_connection")]
            for leases in self._leases.leases_for_resources(resource_ids).values():
                for lease in leases:
                    if lease.lease_id.startswith(("mcp-prepared:v1:", "mcp-execution:v1:")):
                        self._leases.release(lease.lease_id)

        # 取消等同一原writer结算，不能把已提交的资格释放当作外部操作停止。
        # TODO(5.4)：同实例close仍可能持publication锁写盘，完整关闭期限须单独收口。
        preparing = asyncio.create_task(run_sync_shielded(reconcile))
        try:
            await asyncio.shield(preparing)
        except asyncio.CancelledError as original:
            try:
                await run_cleanup_shielded(lambda: preparing)
            except BaseException as failure:
                raise original from failure
            raise

    def _register_qualification(
        self, key: ReservationKey, reservation: _Reservation, *, prefix: str,
        operation_id: str, session_id: str, thread_id: str,
    ) -> None:
        self._reservations[key] = reservation
        lease_ids: list[str] = []
        try:
            connection_refs = {handle.binding.connection_ref for handle in reservation.handles.values()}
            for connection_ref in sorted(ref for ref in connection_refs if ref is not None):
                lease_id = prefix + payload_digest([*key, connection_ref], context="MCP 封存资格", error_type=ValueError)
                if self._leases.get_lease(lease_id) is not None:
                    raise ExtensionTargetResolutionError("MCP 原封存资格已结算或失去 handle，不能重新发放")
                self._leases.acquire_operation(
                    resource_id=connection_ref, holder_id=lease_id, operation_id=operation_id,
                    lease_id=lease_id, holder_session_id=session_id, holder_thread_id=thread_id,
                    expires_at=reservation.deadline.isoformat(),
                )
                lease_ids.append(lease_id)
                reservation.lease_ids = tuple(lease_ids)
        except BaseException:
            self._release(key, reservation)
            raise
        if reservation.handles:
            assert self._loop is not None
            self._loop.call_soon_threadsafe(self._schedule_expiry, key, reservation)

    def _execution_qualification(
        self, binding: ExtensionCatalogBindingRef, *, session_id: str, thread_id: str,
        execution_id: str, scope: LifetimeScope,
    ) -> _Reservation:
        """turn-bound 目录在原执行内保留；后继模型调用只继承，不延长期限。"""
        key = ("execution", session_id, thread_id, execution_id)
        reservation = self._reservations.get(key)
        if reservation is not None:
            if (reservation.execution_owner is None or reservation.execution_owner.scope is not scope or scope.state != "open"
                    or reservation.binding_ref is None or reservation.binding_ref.binding_hash != binding.binding_hash):
                raise ExtensionTargetResolutionError("MCP 原执行 scope 已关闭或冻结目录不一致")
            return reservation
        if scope.state != "open":
            raise ExtensionTargetResolutionError("MCP 原执行 scope 已关闭")
        # 继承资格直接复用原 handle；只有首次发放才展开冻结目录。
        reservation = _Reservation(
            self._resolve_handles(binding), (),
            datetime.now(UTC) + timedelta(seconds=self._timeout_seconds), binding_ref=binding,
            execution_owner=McpExecutionOwner(execution_id, scope),
        )
        self._register_qualification(key, reservation, prefix="mcp-execution:v1:",
                                     operation_id=execution_id, session_id=session_id, thread_id=thread_id)

        def release() -> None:
            with self._lock:
                for owned_key, owned in tuple(self._reservations.items()):
                    if owned.execution_owner is reservation.execution_owner:
                        self._release(owned_key, owned)

        scope.register(release, label=f"mcp-execution:{execution_id}")
        return reservation

    def _resolve_handles(self, binding: ExtensionCatalogBindingRef) -> dict[str, McpExecutionHandle]:
        return {member.member_id: self._resolve_active(binding.resolve(member.member_id))
                for member in binding.members if member.member_kind == "mcp" and member_readiness(member) == "ready"}

    @contextmanager
    def reserve_model_call(
        self, binding: ExtensionCatalogBindingRef, *, session_id: str, thread_id: str, model_call_id: str,
        execution_id: str | None = None, execution_scope: LifetimeScope | None = None,
    ) -> Iterator[CallRetention]:
        """发请求前保留精确连接；返回时收窄到真实模型输出，包含后续 HITL。"""
        key = (session_id, thread_id, model_call_id)
        if not all(key):
            raise ValueError("MCP 封存资格缺少精确 model-call owner")
        with self._lock:
            if self._loop is None or key in self._reservations:
                raise ExtensionTargetResolutionError("MCP 原 model-call 资格不可重复发放")
            if (execution_id is None) != (execution_scope is None):
                raise ValueError("MCP 执行资格需要完整 execution owner 和 scope")
            if execution_id is not None and execution_scope is not None:
                inherited = self._execution_qualification(binding, session_id=session_id, thread_id=thread_id,
                                                          execution_id=execution_id, scope=execution_scope)
                owner = inherited.execution_owner
                assert owner is not None
                if model_call_id in owner.issued_model_calls:
                    raise ExtensionTargetResolutionError("MCP 原封存资格已结算，不能重新发放")
                # 同一冻结目录由执行级租约和定时器保护。模型调用只收窄自己的可用目标与操作。
                handles = {name: handle for name, handle in inherited.handles.items()
                           if self._retention_error(handle.binding) is None} if datetime.now(UTC) < inherited.deadline else {}
                reservation = _Reservation(handles, (), inherited.deadline, execution_owner=owner)
                owner.issued_model_calls.add(model_call_id)
                self._reservations[key] = reservation
            else:
                handles = self._resolve_handles(binding)
                reservation = _Reservation(handles, (), datetime.now(UTC) + timedelta(seconds=self._timeout_seconds))
                self._register_qualification(key, reservation, prefix="mcp-prepared:v1:",
                                             operation_id=model_call_id, session_id=session_id, thread_id=thread_id)

        def retain(calls: Sequence[ToolCall]) -> None:
            with self._lock:
                if not reservation.receiving:
                    raise RuntimeError("MCP 模型输出资格已关闭")
                # 生成期间到期仍交付真实响应；ToolNode 随后返回原调用的配对失败。
                if self._reservations.get(key) is not reservation:
                    return
                identity = ItemProjectionIdentity(model_call_id=model_call_id)
                operations: dict[str, bool] = {}
                programmatic_parent_call_ids: set[str] = set()
                for call in calls:
                    if call["name"] == "run_code":
                        call_id = call["id"]
                        if not isinstance(call_id, str) or not call_id:
                            raise ValueError("run_code 模型输出缺少稳定 tool_call_id")
                        programmatic_parent_call_ids.add(provider_tool_call_id(identity, call_id))
                        continue
                    if call["name"] != "invoke_extension_tool":
                        continue
                    call_id = call["id"]
                    if not isinstance(call_id, str) or not call_id:
                        raise ValueError("MCP 模型输出缺少稳定 tool_call_id")
                    target_name = call["args"].get("tool_name")
                    if not isinstance(target_name, str):
                        continue
                    member = binding.find_member(target_name.strip())
                    if member is None or member_readiness(member) != "ready":
                        continue
                    operations[software_tool_operation_id(
                        "mcp_call", session_id, thread_id, model_call_id,
                        provider_tool_call_id(identity, call_id),
                    )] = False
                if reservation.pending_operations is None:
                    reservation.pending_operations = {}
                    reservation.programmatic_parent_call_ids = set()
                for operation in operations:
                    reservation.pending_operations.setdefault(operation, False)
                assert reservation.programmatic_parent_call_ids is not None
                reservation.programmatic_parent_call_ids.update(programmatic_parent_call_ids)
                # HITL 的显式 edit 可改为原封存目录内其它目标；不能只保留模型
                # 初选目标。未进入 MCP 的调用在 canonical 结果提交后结算。

        try:
            yield retain
        finally:
            with self._lock:
                reservation.receiving = False
                if not handles or (not reservation.pending_operations and not reservation.programmatic_parent_call_ids):
                    self._release(key, reservation)

    def acknowledge_tool_results(
        self, session_id: str, thread_id: str, items: Sequence[CanonicalItemRecord],
    ) -> None:
        """只消费已提交结果，释放未来资格；不代替实际 operation 的结果核实。"""
        with self._lock:
            for item in items:
                identity = item.projection_identity
                if (item.semantic_kind != "tool_result" or item.status in {"partial", "incomplete"} or identity is None
                        or identity.model_call_id is None or item.tool_call_id is None):
                    continue
                key = (session_id, thread_id, identity.model_call_id)
                reservation = self._reservations.get(key)
                if reservation is None or reservation.pending_operations is None:
                    continue
                parent_call_ids = reservation.programmatic_parent_call_ids
                provider_call_id = provider_tool_call_id(identity, item.tool_call_id)
                if parent_call_ids is not None and provider_call_id in parent_call_ids:
                    parent_call_ids.remove(provider_call_id)
                    if not reservation.receiving and not reservation.pending_operations and not parent_call_ids:
                        self._release(key, reservation)
                    continue
                operation_id = software_tool_operation_id(
                    "mcp_call", session_id, thread_id, identity.model_call_id,
                    provider_tool_call_id(identity, item.tool_call_id),
                )
                reservation.pending_operations.pop(operation_id, None)
                if not reservation.receiving and not reservation.pending_operations and not parent_call_ids:
                    self._release(key, reservation)

    @contextmanager
    def execution_target(
        self, binding: ExtensionTargetBinding, use: McpResourceUse | None,
    ) -> Iterator[ExtensionExecutionTarget]:
        with self._lock:
            if use is None or not all((use.holder_id, use.operation_id, use.session_id, use.thread_id, use.model_call_id)):
                raise ExtensionTargetResolutionError("MCP 执行缺少受信 typed resource-use")
            lease_id = "mcp-invocation:v1:" + payload_digest(
                [binding.connection_ref, use.operation_id], context="MCP operation lease", error_type=ValueError,
            )
            if self._leases.get_lease(lease_id) is not None:
                raise ExtensionTargetResolutionError("MCP 原 operation 已执行或待核实，禁止自动重放")
            key = (use.session_id, use.thread_id, use.model_call_id)
            reservation = self._reservations.get(key)
            if reservation is None:
                raise ExtensionTargetResolutionError("MCP 原连接的封存执行资格已失效或不可恢复")
            if datetime.now(UTC) >= reservation.deadline:
                self._release(key, reservation)
                raise ExtensionTargetResolutionError("MCP 原连接的封存执行资格已到期")
            if error := self._retention_error(binding):
                raise ExtensionTargetResolutionError(error)
            handle = reservation.handles.get(binding.target_id)
            parent_call_id = use.programmatic_parent_call_id
            programmatic_child = (
                parent_call_id is not None
                and reservation.programmatic_parent_call_ids is not None
                and parent_call_id in reservation.programmatic_parent_call_ids
                and use.operation_id not in reservation.pending_operations
            )
            if parent_call_id is not None and not programmatic_child:
                raise ExtensionTargetResolutionError("MCP run_code 子调用的父资格已撤销或不匹配")
            if (handle is None or handle.binding != binding or not handle.runtime.running
                    or reservation.pending_operations is None
                    or (reservation.pending_operations.get(use.operation_id) is not False and not programmatic_child)):
                raise ExtensionTargetResolutionError("MCP 原连接的执行 handle 或调用资格不匹配")
            assert binding.connection_ref is not None
            self._leases.acquire_operation(
                resource_id=binding.connection_ref, holder_id=use.holder_id,
                operation_id=use.operation_id, lease_id=lease_id,
                holder_session_id=use.session_id, holder_thread_id=use.thread_id,
            )
            # 租约按连接登记，审批编辑可切换连接；同一调用取得占用后即不可再选第二个目标。
            reservation.pending_operations[use.operation_id] = True
        execution = ExtensionExecutionTarget(handle.tool, use=use, owner=reservation.execution_owner)
        try:
            yield execution
        finally:
            with self._lock:
                if not execution.started or execution.result_confirmed:
                    self._leases.release(lease_id)
                else:
                    record = self._leases.get(binding.connection_ref)
                    assert record is not None
                    self._leases.update_external_state(
                        binding.connection_ref, lifetime_scope="workspace", status=record.status,
                        unresolved_lease_id=lease_id,
                    )
                reservation.pending_operations.pop(use.operation_id, None)
                if not reservation.receiving and not reservation.pending_operations and not reservation.programmatic_parent_call_ids:
                    self._release(key, reservation)

    def close(self) -> None:
        with self._lock:
            self._loop = None
            for key, reservation in tuple(self._reservations.items()):
                self._release(key, reservation)

    def _schedule_expiry(self, key: ReservationKey, reservation: _Reservation) -> None:
        with self._lock:
            if self._reservations.get(key) is not reservation:
                return
            assert self._loop is not None
            remaining = max(0, (reservation.deadline - datetime.now(UTC)).total_seconds())
            reservation.timer = self._loop.call_later(remaining, self._expire, key, reservation)

    def _expire(self, key: ReservationKey, reservation: _Reservation) -> None:
        with self._lock:
            if self._reservations.get(key) is not reservation:
                return
            self._release(key, reservation)
            owner = reservation.execution_owner
            if owner is not None and owner.scope.state == "open" and reservation.binding_ref is not None:
                # 已输出、仍待审批的调用只保留原期限和身份，迟到决定能区分到期与冷启动丢失。
                for child in self._reservations.values():
                    if child.execution_owner is owner:
                        child.handles.clear()
                for release in owner.sessions.values():
                    owner.scope.start_task(release.revoke, label=release.label)
                # 原 execution 活着时保留到期身份，不能在下一轮重新计时发放。
                # 释放所有原工具／runtime 引用，scope 关闭时移除这份短期标记。
                reservation.handles = {}
                reservation.lease_ids = ()
                reservation.timer = None
                self._reservations[key] = reservation

    def _release(self, key: ReservationKey, reservation: _Reservation) -> None:
        if self._reservations.get(key) is not reservation:
            return
        # 只释放未来执行资格，不结清正在执行／结果未知的 operation。
        for lease_id in reservation.lease_ids:
            self._leases.release(lease_id)
        if reservation.timer is not None:
            reservation.timer.cancel()
        del self._reservations[key]
