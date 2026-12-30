"""跨 Turn 外部资源的持久 operation lease 账本。

本模块只回答「哪个 holder 以哪次 operation 占用了哪个已登记资源」，
并把占用状态持久化到工作区 .bkyd/resources.sqlite，供进程重启后的
owner 恢复与对账。它不猜测工具参数、不保存 cleanup_policy、不持有任何
内存 stopper：资源是否真的停止、何时停止，只由实际 owner 验证身份与
状态后写入结清结果（settle），账本绝不代替 owner 宣称资源已停止。
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections import deque
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import Literal, TypeVar

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded

from app.core.child_process_state import ChildProcessState
from app.core.failures import failure_detail
from app.core.shielded_cleanup import run_sync_shielded
from app.services.infrastructure.events.channel_events import (
    RESOURCE_STATE_STATES,
    ResourceStateEventPublisher,
)

from .database import LeaseDatabase
from .models import ResourceLease, ResourceRecord

_UNSETTLED_LEASE_STATUSES = frozenset({"active", "dispatching", "reconcile_required"})
_ResultT = TypeVar("_ResultT")


class ExternalResourceLeaseLedger:
    """外部资源身份登记与 operation lease 的唯一持久账本。"""

    EXTERNAL_RESOURCE_KINDS = frozenset(
        {
            "terminal",
            "browser_context",
            "mcp_connection",
            "development_server",
            # Node 调试进程由 debug owner 以精确 (session_id, thread_id) 持有，
            # 每次启动的占用 identity 是唯一的 process_instance_id，而不是
            # 发起本次操作的 tool_call / Web request 或其短期 operation lease。
            "node_debug_process",
        }
    )

    def __init__(
        self,
        *,
        state_path: Path | None = None,
        state_events: ResourceStateEventPublisher | None = None,
    ) -> None:
        self._state_path = state_path
        self._database = LeaseDatabase(state_path) if state_path is not None else None
        #: owner 已核实状态变化的轻量通知出口（resource.state/{owner_domain}）。
        #: 账本只在语义上等价于「owner 已核实资源终态」的转换点发布（settle、
        #: reconcile），lease 释放/获取不发布，避免把 Turn 收尾虚报为资源终态。
        self._state_events = state_events
        #: 通知失败时显式记录的错误摘要（有界）；durable 事实已先行落盘，不回滚。
        self._notification_errors: deque[str] = deque(maxlen=64)
        # 各领域线程共用同一读改写锁；查询仍读取最后持久成功的快照。
        # 终态写盘由worker执行，通知交回原循环；其它同步writer仍复用此锁。
        # TODO(5.4)：其它同步入口和原生I/O抢占仍须分别处理。
        self._write_lock = RLock()
        self._records: dict[str, ResourceRecord] = {}
        self._leases: dict[str, ResourceLease] = {}
        self._activity_listeners: list[Callable[[frozenset[str]], None]] = []
        self._active_kind_counts: dict[str, int] = {}
        self._load()
        for record in self._records.values():
            if record.status != "stopped":
                self._active_kind_counts[record.kind] = self._active_kind_counts.get(record.kind, 0) + 1
        for lease in self._leases.values():
            if lease.status in _UNSETTLED_LEASE_STATUSES:
                kind = self._records[lease.resource_id].kind
                self._active_kind_counts[kind] = self._active_kind_counts.get(kind, 0) + 1

    @property
    def active_kinds(self) -> frozenset[str]:
        """返回仍有非停止资源或未结 operation 的资源类型。"""
        with self._write_lock:
            return frozenset(self._active_kind_counts)

    def add_activity_listener(
        self, listener: Callable[[frozenset[str]], None],
    ) -> Callable[[], None]:
        """在活动资源类型改变时通知 Workspace 生命周期；立即交付当前集合。"""
        with self._write_lock:
            self._activity_listeners.append(listener)
            listener(frozenset(self._active_kind_counts))

        def unregister() -> None:
            with self._write_lock:
                if listener in self._activity_listeners:
                    self._activity_listeners.remove(listener)

        return unregister

    def register(
        self,
        *,
        resource_id: str,
        kind: str,
        lifetime_scope: str,
        created_by_turn_id: str | None = None,
        initial_status: Literal["running", "unknown"] = "running",
        process: ChildProcessState | None = None,
        mcp_server_id: str | None = None,
    ) -> ResourceRecord:
        """幂等登记身份；已有资源的状态与保留范围由实际 owner 发布。"""
        with self._write_lock:
            if not resource_id or not kind:
                raise ValueError("lease 账本登记缺少 resource_id 或 kind")
            if lifetime_scope not in {"turn", "thread", "session", "workspace", "global"}:
                raise ValueError(f"未知资源生命周期范围: {lifetime_scope}")
            record = self._records.get(resource_id)
            if record is None:
                record = ResourceRecord(
                    resource_id=resource_id,
                    kind=kind,
                    lifetime_scope=lifetime_scope,
                    created_by_turn_id=created_by_turn_id,
                    status=initial_status,
                    process=process,
                    mcp_server_id=mcp_server_id,
                    updated_at=self._now(),
                )
            else:
                if record.kind != kind:
                    raise RuntimeError(
                        f"资源类型发生冲突: resource_id={resource_id} "
                        f"existing={record.kind} incoming={kind}"
                    )
                if record.mcp_server_id != mcp_server_id:
                    raise RuntimeError(f"资源的原 MCP Server 绑定不可改变: resource_id={resource_id}")
                # 重复登记不是续期或运行观察，不重写时间戳及整个持久账本。
                return replace(record)
            self._commit(records=(record,))
            return replace(record)

    def acquire(
        self,
        *,
        resource_id: str,
        turn_stream_id: str,
        lease_id: str,
        operation_id: str,
        holder_session_id: str | None = None,
        holder_thread_id: str | None = None,
        allow_stopped: bool = False,
        allow_unverified: bool = False,
        expires_at: str | None = None,
    ) -> ResourceLease:
        with self._write_lock:
            record = self._require_record(resource_id)
            allowed_statuses = {"running", "recovered"}
            if allow_stopped:
                allowed_statuses.add("stopped")
            if allow_unverified:
                # 原 owner 的新管理操作可占用未知资源；不改变资源事实或结清旧占用。
                allowed_statuses.update({"unknown", "orphaned"})
            if record.status not in allowed_statuses:
                raise RuntimeError(
                    f"资源当前不可获取 lease: resource_id={resource_id} status={record.status}"
                )
            if not turn_stream_id or not lease_id or not operation_id:
                raise ValueError("资源 lease 缺少 turn_stream_id、lease_id 或 operation_id")
            existing = self._leases.get(lease_id)
            if existing is not None:
                if (
                    existing.resource_id != resource_id
                    or existing.turn_stream_id != turn_stream_id
                    or existing.operation_id != operation_id
                    or existing.holder_session_id != holder_session_id
                    or existing.holder_thread_id != holder_thread_id
                    or existing.expires_at != expires_at
                ):
                    raise RuntimeError(f"资源 lease 重复但关联键不一致: lease_id={lease_id}")
                return replace(existing)
            lease = ResourceLease(
                lease_id=lease_id,
                resource_id=resource_id,
                turn_stream_id=turn_stream_id,
                operation_id=operation_id,
                updated_at=self._now(),
                holder_session_id=holder_session_id,
                holder_thread_id=holder_thread_id,
                expires_at=expires_at,
            )
            self._commit(leases=(lease,))
            return replace(lease)

    def register_external(
        self,
        *,
        resource_id: str,
        kind: str,
        lifetime_scope: str = "session",
        created_by_turn_id: str | None = None,
        initial_status: Literal["running", "unknown"] = "running",
        process: ChildProcessState | None = None,
        mcp_server_id: str | None = None,
    ) -> ResourceRecord:
        """登记外部 owner 已核实的资源身份，不创建或停止资源。"""
        if kind not in self.EXTERNAL_RESOURCE_KINDS:
            raise ValueError(f"不支持的外部持久资源 kind: {kind}")
        return self.register(
            resource_id=resource_id,
            kind=kind,
            lifetime_scope=lifetime_scope,
            created_by_turn_id=created_by_turn_id,
            initial_status=initial_status,
            process=process,
            mcp_server_id=mcp_server_id,
        )

    def acquire_operation(
        self,
        *,
        resource_id: str,
        holder_id: str,
        operation_id: str,
        lease_id: str | None = None,
        holder_session_id: str | None = None,
        holder_thread_id: str | None = None,
        allow_stopped: bool = False,
        allow_unverified: bool = False,
        expires_at: str | None = None,
    ) -> ResourceLease:
        """为一次 Tool/Activity 操作取得 lease；不自动重放操作。"""
        resolved_lease_id = lease_id or f"{holder_id}:{operation_id}:{resource_id}"
        return self.acquire(
            resource_id=resource_id,
            turn_stream_id=holder_id,
            lease_id=resolved_lease_id,
            operation_id=operation_id,
            holder_session_id=holder_session_id,
            holder_thread_id=holder_thread_id,
            allow_stopped=allow_stopped,
            allow_unverified=allow_unverified,
            expires_at=expires_at,
        )

    def record_operation_dispatch_intent(self, lease_id: str) -> None:
        """先持久保护本次派发；回执未核实前，普通收尾不能释放占用。"""
        with self._write_lock:
            lease = self._leases.get(lease_id)
            if lease is None:
                raise KeyError(f"资源 lease 不存在: lease_id={lease_id}")
            if lease.status != "active":
                raise RuntimeError(f"原 operation 尚未核实或已结束，拒绝再次派发: lease_id={lease_id} status={lease.status}")
            self._commit(leases=(replace(lease, status="dispatching", updated_at=self._now()),))

    def finish_operation_dispatch(self, lease_id: str, *, release_lease: bool = False) -> None:
        """核实回执后恢复连续占用；已完成的独立操作直接原子释放。"""
        with self._write_lock:
            lease = self._leases.get(lease_id)
            if lease is None:
                raise KeyError(f"资源 lease 不存在: lease_id={lease_id}")
            if lease.status != "dispatching":
                raise RuntimeError(f"operation 缺少本次待核实派发: lease_id={lease_id} status={lease.status}")
            self._commit(leases=(replace(lease, status="released" if release_lease else "active", updated_at=self._now()),))

    def release(self, lease_id: str) -> ResourceLease:
        with self._write_lock:
            lease = self._leases.get(lease_id)
            if lease is None:
                raise KeyError(f"资源 lease 不存在: lease_id={lease_id}")
            if lease.status == "dispatching":
                raise RuntimeError(f"operation 尚未取得核实回执，不能普通释放: lease_id={lease_id}")
            lease = replace(lease, status="released", updated_at=self._now())
            self._commit(leases=(lease,))
            return replace(lease)

    async def settle(self, lease_id: str) -> ResourceLease:
        """结清由资源 owner 核实终态后释放的跨 Turn 占用 lease。

        与 release 的区别：release 表达“某次 Turn/操作结束”，settle 表达
        “资源 owner 已核实资源终态并结清占用”。两者在账本里保留不同状态，
        后续消费方不能把一次 Turn 取消当成资源已终结，也不能把 owner 的结清
        当成普通操作完成。lease 不存在时显式抛错，绝不静默当作已结清。
        """
        def commit() -> tuple[ResourceLease, list[tuple[str, str]]]:
            lease = self._leases.get(lease_id)
            if lease is None:
                raise KeyError(f"资源 lease 不存在: lease_id={lease_id}")
            lease = replace(lease, status="settled", updated_at=self._now())
            self._commit(leases=(lease,))
            return replace(lease), [(lease.resource_id, "released")]

        return await self._commit_notified(commit)

    def get_lease(self, lease_id: str) -> ResourceLease | None:
        """按 lease_id 读取占用状态；不存在时返回 None。"""
        lease = self._leases.get(lease_id)
        return replace(lease) if lease is not None else None

    def release_turn_leases(self, turn_stream_id: str) -> list[ResourceLease]:
        """释放 Turn 对资源的占用；不改变资源实际状态。"""
        with self._write_lock:
            released = [
                replace(lease, status="released", updated_at=self._now())
                for lease in self._leases.values()
                if lease.turn_stream_id == turn_stream_id and lease.status == "active"
            ]
            if released:
                self._commit(leases=released)
            return [replace(lease) for lease in released]

    async def reconcile(
        self,
        observed_status: Mapping[str, str],
        *,
        kind: str | None = None,
        can_release_active: Callable[[ResourceLease], bool] | None = None,
    ) -> list[ResourceRecord]:
        """用外部资源清单对崩溃后的 record/lease 做保守对账。

        observed_status 只能来自实际 owner 核实过的身份/状态证据；缺失证据
        的资源标记为 orphaned，其 active lease 进入 reconcile_required，
        绝不虚报为已停止。
        """
        def commit() -> tuple[list[ResourceRecord], list[tuple[str, str]]]:
            reconciled: list[ResourceRecord] = []
            for record in self._records.values():
                if kind is not None and record.kind != kind:
                    continue
                observed = observed_status.get(record.resource_id)
                if observed in {"running", "stopped"}:
                    status = "recovered" if observed == "running" else "stopped"
                elif observed is None:
                    status = "orphaned"
                else:
                    status = "unknown"
                reconciled.append(replace(record, status=status, updated_at=self._now()))
            changed_leases = []
            for lease in self._leases.values():
                record = self._require_record(lease.resource_id)
                if lease.status in {"active", "dispatching"} and (kind is None or record.kind == kind):
                    # 仅原 owner 能证明旧进程没有待核实派发；未核实资源和 dispatching 继续保留。
                    release = (
                        lease.status == "active" and observed_status.get(lease.resource_id) in {"running", "stopped"}
                        and can_release_active is not None and can_release_active(lease)
                    )
                    changed_leases.append(replace(
                        lease, status="released" if release else "reconcile_required", updated_at=self._now(),
                    ))
            self._commit(records=reconciled, leases=changed_leases)
            notifications: list[tuple[str, str]] = []
            for record in reconciled:
                if record.status == "stopped":
                    state = "released"
                elif record.status == "orphaned":
                    # 登记存在但外部清单无证据：资源不可证实，绝不发布 released。
                    state = "unavailable"
                else:
                    state = "unknown"
                notifications.append((record.resource_id, state))
            return [replace(record) for record in reconciled], notifications

        return await self._commit_notified(commit)

    async def _commit_notified(
        self, change: Callable[[], tuple[_ResultT, list[tuple[str, str]]]],
    ) -> _ResultT:
        """原writer提交后按提交顺序交回原事件循环；取消等待整次写入及通知。"""
        loop = asyncio.get_running_loop()
        notified: asyncio.Future[None] = loop.create_future()

        def notify(events: list[tuple[str, str]]) -> None:
            try:
                for resource_id, state in events:
                    self._notify(resource_id=resource_id, state=state)
            except BaseException as error:  # noqa: BLE001 - 仅搬运原通知错误，不改变已提交事实。
                notified.set_exception(error)
            else:
                notified.set_result(None)

        def commit() -> _ResultT:
            with self._write_lock:
                result, events = change()
                # 在原writer锁内排入原循环，跨资源提交也不能交换通知顺序。
                loop.call_soon_threadsafe(notify, events)
                return result

        async def finish() -> _ResultT:
            result = await run_sync_shielded(commit)
            await notified
            return result

        committing = asyncio.create_task(finish())
        try:
            return await asyncio.shield(committing)
        except asyncio.CancelledError as original:
            async def settle() -> None:
                await committing

            try:
                await run_cleanup_shielded(settle)
            except BaseException as failure:
                raise original from failure
            raise

    @property
    def notification_errors(self) -> tuple[str, ...]:
        """最近的有界通知失败摘要；空元组表示所有通知都成功。"""
        return tuple(self._notification_errors)

    def _notify(self, *, resource_id: str, state: str) -> None:
        """发布 owner 已核实的轻量状态；失败显式记录，绝不回滚 durable 事实。"""
        if self._state_events is None:
            return
        if state not in RESOURCE_STATE_STATES:
            raise ValueError(f"resource.state 状态越界: {state!r}")
        try:
            self._state_events.publish(resource_id=resource_id, state=state)
        except (RuntimeError, ValueError) as error:
            summary = failure_detail(
                error, stage="resource-state-notify",
                label=f"resource.state 事件发布失败: resource_id={resource_id}, state={state}",
                include_reason=False,
            )
            self._notification_errors.append(summary)

    def get(self, resource_id: str) -> ResourceRecord | None:
        record = self._records.get(resource_id)
        return replace(record) if record is not None else None

    def records_by_kind(self, kind: str) -> list[ResourceRecord]:
        """向实际 owner 提供本领域登记，供冷启动核对旧实例。"""
        return [replace(record) for record in self._records.values() if record.kind == kind]

    def leases_for_turn(self, turn_stream_id: str) -> list[ResourceLease]:
        return [
            replace(lease)
            for lease in self._leases.values()
            if lease.turn_stream_id == turn_stream_id
        ]

    def leases_for_resource(self, resource_id: str) -> list[ResourceLease]:
        """包括崩溃后未结清占用；owner 不能把未知 operation 当作已完成。"""
        self._require_record(resource_id)
        return [
            replace(lease)
            for lease in self._leases.values()
            if lease.resource_id == resource_id
            and lease.status in _UNSETTLED_LEASE_STATUSES
        ]

    def leases_for_resources(
        self, resource_ids: Collection[str]
    ) -> dict[str, list[ResourceLease]]:
        """单次扫描多个资源的未结清 lease，保持资源及 lease 的原有迭代顺序。"""
        resource_order = tuple(dict.fromkeys(resource_ids))
        for resource_id in resource_order:
            self._require_record(resource_id)
        result = {resource_id: [] for resource_id in resource_order}
        for lease in self._leases.values():
            if (
                lease.resource_id in result
                and lease.status in _UNSETTLED_LEASE_STATUSES
            ):
                result[lease.resource_id].append(replace(lease))
        return result

    def update_external_state(
        self, resource_id: str, *, lifetime_scope: str, status: str,
        unresolved_lease_id: str | None = None,
        process: ChildProcessState | None = None,
        cleanup_failed: bool | None = None,
    ) -> None:
        """只有实际 owner 已核实的范围与运行事实能更新登记投影。"""
        with self._write_lock:
            records, leases = self._external_state_changes(
                resource_id, lifetime_scope=lifetime_scope, status=status,
                unresolved_lease_id=unresolved_lease_id, process=process, cleanup_failed=cleanup_failed,
            )
            if records or leases:
                self._commit(records=records, leases=leases)

    def update_external_states(self, states: Iterable[tuple[str, str, str]]) -> None:
        """一批被动观察完整核验后一次提交，不改变原 operation 占用。"""
        with self._write_lock:
            records: list[ResourceRecord] = []
            for resource_id, lifetime_scope, status in states:
                changed, _ = self._external_state_changes(resource_id, lifetime_scope=lifetime_scope, status=status)
                records.extend(changed)
            if records:
                self._commit(records=records)

    def _external_state_changes(
        self, resource_id: str, *, lifetime_scope: str, status: str,
        unresolved_lease_id: str | None = None,
        process: ChildProcessState | None = None,
        cleanup_failed: bool | None = None,
    ) -> tuple[tuple[ResourceRecord, ...], tuple[ResourceLease, ...]]:
        if lifetime_scope not in {"thread", "workspace"}:
            raise ValueError(f"外部资源保留范围无效: {lifetime_scope}")
        if status not in {"running", "stopped", "unknown", "orphaned"}:
            raise ValueError(f"外部资源核实状态无效: {status}")
        record = self._require_record(resource_id)
        lease = None if unresolved_lease_id is None else self._leases.get(unresolved_lease_id)
        if unresolved_lease_id is not None and (lease is None or lease.resource_id != resource_id):
            raise ValueError(f"未知 operation 不属于此资源的原 lease: {unresolved_lease_id}")
        if (record.lifetime_scope == lifetime_scope and record.status == status
                and (process is None or process == record.process)
                and (cleanup_failed is None or cleanup_failed == record.cleanup_failed)
                and (lease is None or lease.status not in {"active", "dispatching"})):
            return (), ()
        record = replace(record, lifetime_scope=lifetime_scope, status=status, updated_at=self._now(),
            process=process if process is not None else record.process,
            cleanup_failed=cleanup_failed if cleanup_failed is not None else record.cleanup_failed)
        changed_leases = ()
        if lease is not None and lease.status in {"active", "dispatching"}:
            # 只保留本次未核实操作；同资源其它已返回的操作仍正常收尾。
            changed_leases = (replace(lease, status="reconcile_required", updated_at=record.updated_at),)
        return (record,), changed_leases

    def _require_record(self, resource_id: str) -> ResourceRecord:
        record = self._records.get(resource_id)
        if record is None:
            raise KeyError(f"持久资源不存在: resource_id={resource_id}")
        return record

    def _load(self) -> None:
        if self._database is not None:
            with self._io("read"):
                self._records, self._leases = self._database.read()

    @contextmanager
    def _io(self, stage: str) -> Iterator[None]:
        """保留原错误类别、代码和诊断位置，不发布失败的草稿。"""
        try:
            yield
        except (OSError, sqlite3.Error) as error:
            error.add_note(f"资源账本位置: {self._state_path}")
            detail = failure_detail(
                error, stage=stage, label="资源账本文件访问失败: artifact=external_resource_leases",
                include_reason=False,
            )
            if isinstance(error, OSError):
                raise type(error)(error.errno, detail, None, getattr(error, "winerror", None)) from error
            projected = type(error)(detail)
            for name in ("sqlite_errorcode", "sqlite_errorname"):
                if hasattr(error, name):
                    setattr(projected, name, getattr(error, name))
            raise projected from error

    def _commit(
        self, *, records: Iterable[ResourceRecord] = (), leases: Iterable[ResourceLease] = (),
    ) -> None:
        """同一事务只写本次变化；持久成功后再发布内存快照。"""
        records, leases = tuple(records), tuple(leases)
        changed_records = {record.resource_id: record for record in records}
        changed_leases = {lease.lease_id: lease for lease in leases}
        next_records = self._records | changed_records
        next_leases = self._leases | changed_leases
        previous_active_kinds = frozenset(self._active_kind_counts)
        active_kind_counts = self._active_kind_counts.copy()
        for resource_id, record in changed_records.items():
            previous = self._records.get(resource_id)
            if previous is not None and previous.status != "stopped":
                active_kind_counts[previous.kind] -= 1
            if record.status != "stopped":
                active_kind_counts[record.kind] = active_kind_counts.get(record.kind, 0) + 1
        for lease_id, lease in changed_leases.items():
            previous = self._leases.get(lease_id)
            kind = next_records[lease.resource_id].kind
            if previous is not None and previous.status in _UNSETTLED_LEASE_STATUSES:
                active_kind_counts[next_records[previous.resource_id].kind] -= 1
            if lease.status in _UNSETTLED_LEASE_STATUSES:
                active_kind_counts[kind] = active_kind_counts.get(kind, 0) + 1
        if self._database is not None:
            with self._io("write"):
                self._database.commit(records=records, leases=leases)
        self._records, self._leases = next_records, next_leases
        self._active_kind_counts = {kind: count for kind, count in active_kind_counts.items() if count}
        active_kinds = frozenset(self._active_kind_counts)
        if active_kinds != previous_active_kinds:
            for listener in tuple(self._activity_listeners):
                listener(active_kinds)

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat().replace("+00:00", "Z")


__all__ = [
    "ExternalResourceLeaseLedger",
    "ResourceLease",
    "ResourceRecord",
]
