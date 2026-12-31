"""创建intent、原operation派发与正式回执结算；资源事实仍由原owner持有。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Literal

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded

from app.abstractions.terminal.execution_monitor import TerminalCommandSource
from app.abstractions.terminal.resources import completed_on_create
from app.abstractions.workspace_resources import (
    ResourceRequestError,
    ResourceRequestNotDispatched,
    ResourceSnapshot,
    RetentionScope,
)
from app.core.failures import report_failure
from app.core.identifier import create_uuid_hex
from app.core.shielded_cleanup import run_sync_shielded
from app.services.business.workspace_resources.facts import (
    observe_resource,
    resource_projection,
)
from app.services.business.workspace_resources.operations import (
    resource_operation_dispatch,
)
from app.services.business.workspace_resources.records import (
    OwnedResourceRecord,
)

if TYPE_CHECKING:
    from app.services.business.workspace_resources.operations import ResourceOperations
    from app.services.business.workspace_resources.owner import WorkspaceResourceOwner


async def cancel_pending_creation(
    owner: WorkspaceResourceOwner, record: OwnedResourceRecord, lease_id: str,
) -> ResourceSnapshot | None:
    """只接受原生owner已发布的取消证明；已登记实例仍交原停止链。"""
    async with resource_operation_dispatch(owner, record, lease_id, operation=None):
        receipt = await owner._transport.cancel_creation(record.resource_id, owner_revision=record.owner_revision)
        if (receipt.get("resource_id"), receipt.get("workspace_id"), receipt.get("owner_revision")) != (
            record.resource_id, owner.workspace_id, record.owner_revision,
        ) or type(receipt.get("owner_revision")) is not int:
            raise ValueError("取消创建回执的身份或版本不匹配")
        if receipt.get("outcome") == "present":
            runtime = receipt.get("resource")
            if not isinstance(runtime, dict):
                raise TypeError("已登记创建缺少原生资源快照")
            observe_resource(record, runtime, owner.kind)
            if runtime["transport_owner_revision"] != record.owner_revision:
                raise ValueError("取消创建观察版本与当前owner不一致")
            return None
        if receipt.get("outcome") != "not_created" or receipt.get("resource") is not None:
            raise ValueError("取消创建未取得明确的未创建证明")
        record.status = "deleted"
        record.reconciliation_status = "verified"
        record.pending_creation_lease_id = None
        record.error = None
        record.updated_at = owner._now()
        await owner._store.save(record)
        await owner._sync_ledger(record)
        for pending in owner._leases.leases_for_resource(record.resource_id):
            if pending.lease_id != lease_id and pending.status in {"dispatching", "reconcile_required"}:
                await owner._leases.settle(pending.lease_id)
        return resource_projection(record, None, owner.kind)


async def create_resource(
    owner: WorkspaceResourceOwner, *, operation: ResourceOperations, retention_scope: RetentionScope, title: str,
    create: Callable[[OwnedResourceRecord], Awaitable[ResourceSnapshot]],
    prepare: Callable[[OwnedResourceRecord], Awaitable[None]] | None = None,
    command_source: TerminalCommandSource | None = None,
    persistent_browser: bool = False,
    creator_kind: Literal["user", "agent"] | None = None,
) -> ResourceSnapshot:
    operation._assert_open()
    ref = operation._thread
    stamp = owner._now()
    prefix = "term" if owner.kind == "terminal" else "browser"
    record = OwnedResourceRecord(
        resource_id=f"{prefix}_{create_uuid_hex()}",
        workspace_id=owner.workspace_id, source_thread=ref,
        retention_scope=retention_scope, title=title,
        created_at=stamp, updated_at=stamp,
        creator_kind=creator_kind, command_source=command_source,
        browser_profile=("persistent" if persistent_browser else "isolated") if owner.kind == "browser" else None,
    )
    lock = asyncio.Lock()
    owner._resource_locks[record.resource_id] = lock
    operation._pending_resources.add(record.resource_id)
    try:
        async with lock:
            callback_entered = False
            try:
                await owner._store.save(record)
                operation._assert_open()
                await operation._acquire_lease(record, creating=True)
                operation._assert_open()
                if prepare is not None:
                    # 本地目录与占用准备尚未调用外部owner；失败沿原未派发证明收尾。
                    await prepare(record)
                    operation._assert_open()
                lease_id = operation._lease_refs[record.resource_id]
                async with resource_operation_dispatch(
                    owner, record, lease_id, operation=operation, single_request=True, creating=True,
                ):
                    callback_entered = True
                    runtime = await create(record)
                    observe_resource(record, runtime, owner.kind, creation_receipt=True)
                    owner._verified(record)
                    await owner._store.save(record)
                    await owner._sync_ledger(record)
                    projection = resource_projection(record, runtime, owner.kind)
                return projection
            except BaseException as error:
                lease_id = operation._lease_refs.get(record.resource_id)
                if callback_entered and not isinstance(error, ResourceRequestNotDispatched):
                    if isinstance(error, ResourceRequestError):
                        assert lease_id is not None
                        error.resource_id = record.resource_id
                        error.operation_confirmed = await _record_creation_failure(
                            owner, record, error.creation_receipt, lease_id, error,
                        )
                elif (saved := owner._store.get(record.resource_id)) is None:
                    del owner._resource_locks[record.resource_id]
                else:
                    # 原调用在本地准备阶段退出，或传输明确拒绝派发，沿相同路径结清。
                    await run_cleanup_shielded(lambda: _close_unstarted_creation(
                        owner, saved, operation._created_by_turn_id, lease_id=lease_id,
                    ))
                raise
    finally:
        operation._pending_resources.remove(record.resource_id)


async def reconcile_terminal_creation(
    owner: WorkspaceResourceOwner, record: OwnedResourceRecord, runtime: ResourceSnapshot | None,
) -> bool:
    lease_id = record.pending_creation_lease_id
    if runtime is None:
        return False
    started = runtime.get("status") == "running" or (
        record.retention_scope == "thread" and completed_on_create(runtime)
    ) or (
        runtime.get("status") == "completed" and (
            runtime.get("lifetime") == "independent"
            or (runtime.get("last_command_status") == "completed" and type(runtime.get("last_command_exit_code")) is int)
        )
    )
    if (lease_id is None or record.owner_revision != 1 or record.status not in {"creating", "running"}
            or not started or runtime.get("creation_receipt") is not True
            or (runtime.get("terminal_id"), runtime.get("workspace_id"), runtime.get("transport_owner_revision"),
                runtime.get("reconciliation_status"))
            != (record.resource_id, record.workspace_id, record.owner_revision, "verified")):
        return False
    lease = owner._leases.get_lease(lease_id)
    if (lease is None or lease.resource_id != record.resource_id
            or lease.status not in {"reconcile_required", "released"}
            or any(pending.lease_id != lease_id for pending in owner._leases.leases_for_resource(record.resource_id))):
        return False
    # 先释放已核实的原操作；若 owner 写盘失败，同一回执可重试发布。
    if lease.status != "released":
        await run_sync_shielded(owner._leases.release, lease_id)
    record.pending_creation_lease_id = None
    return True


async def _close_unstarted_creation(
    owner: WorkspaceResourceOwner, record: OwnedResourceRecord, created_by_turn_id: str | None, *, lease_id: str | None,
) -> None:
    """只关闭原调用确认从未派发的 intent，不补造 operation lease。"""
    # TODO(5.2)：原调用已随 Backend 退出的旧 intent 仍须接管；清单缺失不能证明未创建。
    await run_sync_shielded(owner._leases.register_external,
        resource_id=record.resource_id, kind=owner.lease_kind,
        lifetime_scope=record.retention_scope, created_by_turn_id=created_by_turn_id,
    )
    record.status = "deleted"
    record.reconciliation_status = "verified"
    record.error = None
    record.updated_at = owner._now()
    await owner._store.save(record)
    await owner._sync_ledger(record)
    if lease_id is not None:
        await owner._leases.settle(lease_id)


async def _record_creation_failure(
    owner: WorkspaceResourceOwner, record: OwnedResourceRecord, receipt: object, lease_id: str, error: BaseException,
) -> bool:
    if receipt is None:
        return False
    record = owner._require_owned_resource_record(record.resource_id)
    # 正式拒绝必须绑定本次创建 intent；HTTP 状态或任意资源快照都不能替代它。
    if not isinstance(receipt, dict) or type(receipt.get("owner_revision")) is not int or (
        receipt.get("resource_id"), receipt.get("workspace_id"), receipt.get("owner_revision")
    ) != (record.resource_id, record.workspace_id, record.owner_revision):
        report_failure(error, detail=f"外部资源创建失败回执身份冲突: resource_id={record.resource_id}")
        return False
    outcome = receipt.get("outcome")
    if outcome == "not_created" and receipt.get("resource") is None:
        record.status = "deleted"
    elif outcome == "failed":
        runtime = receipt.get("resource")
        expected_status = "failed" if owner.kind == "browser" else "terminated"
        if not isinstance(runtime, dict) or type(runtime.get("transport_owner_revision")) is not int or (
            runtime.get(f"{owner.kind}_id"), runtime.get("workspace_id"),
            runtime.get("transport_owner_revision"), runtime.get("status"),
            runtime.get("reconciliation_status"),
        ) != (record.resource_id, record.workspace_id, record.owner_revision, expected_status, "verified"):
            report_failure(error, detail=f"外部资源创建失败回执未核实: resource_id={record.resource_id}")
            return False
        observe_resource(record, runtime, owner.kind)
    else:
        report_failure(error, detail=f"外部资源创建失败回执无效: resource_id={record.resource_id}")
        return False
    record.reconciliation_status = "verified"
    record.error = None
    record.updated_at = owner._now()
    await owner._store.save(record)
    await owner._leases.settle(lease_id)
    await owner._sync_ledger(record)
    return True
