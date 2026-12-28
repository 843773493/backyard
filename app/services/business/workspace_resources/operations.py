"""单次受信调用的 lease 引用；不创建、操作或停止外部实例。"""

from __future__ import annotations

import asyncio
import logging
from asyncio import timeout
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from threading import Event
from types import TracebackType
from typing import TYPE_CHECKING, Self

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded

from app.abstractions.workspace_resources import (
    ResourceAdmissionTimeout,
    ResourceAssociationMissing,
    ResourceRequestNotDispatched,
    ResourceSnapshot,
)
from app.core.shielded_cleanup import run_sync_shielded
from app.services.business.workspace_resources.records import (
    OwnedResourceRecord,
    ThreadRef,
)

if TYPE_CHECKING:
    from app.services.business.workspace_resources.owner import WorkspaceResourceOwner

OPERATION_CLOSE_WAIT_SECONDS = 30.0
OPERATION_ADMISSION_WAIT_SECONDS = 30.0
logger = logging.getLogger(__name__)


@asynccontextmanager
async def resource_operation_dispatch(
    owner: WorkspaceResourceOwner, record: OwnedResourceRecord, lease_id: str,
    *, operation: ResourceOperations | None, single_request: bool = False, creating: bool = False,
) -> AsyncIterator[None]:
    """同一原lease覆盖派发、正式回执提交及失败写盘，不能靠finally猜测成功。"""
    # TODO(5.2)：完整旧代接管仍须沿原owner核实，不能据此声明全部接管完成。
    cancelled = Event()

    def prepare() -> None:
        if not cancelled.is_set() and (operation is None or not operation._closed):
            owner._leases.record_operation_dispatch_intent(lease_id)

    preparing = asyncio.create_task(run_sync_shielded(prepare))

    async def settle_unstarted() -> None:
        await preparing
        lease = owner._leases.get_lease(lease_id)
        # 原调用尚未进入外部回调，可沿原账本撤销自己已完成的准备。
        if lease is not None and lease.status == "dispatching":
            await run_sync_shielded(owner._leases.finish_operation_dispatch, lease_id)

    try:
        await asyncio.shield(preparing)
    except asyncio.CancelledError as original:
        cancelled.set()

        try:
            await run_cleanup_shielded(settle_unstarted)
        except BaseException as failure:
            raise original from failure
        raise
    if operation is not None:
        try:
            operation._assert_open()
        except RuntimeError as original:
            # close可能在原写盘期间开始；未进入外部回调的准备不能继续派发。
            try:
                await run_cleanup_shielded(settle_unstarted)
            except BaseException as failure:
                raise original from failure
            raise
    try:
        yield
    except BaseException as error:
        if single_request and isinstance(error, ResourceRequestNotDispatched):
            # 一个请求明确未发出才可撤回准备；多步操作可能已执行先前的请求。
            await run_cleanup_shielded(settle_unstarted)
            raise
        saved = owner._store.get(record.resource_id)
        if saved is not None and any(
            receipt.state == "committed" and receipt.lease_id == lease_id
            for receipt in saved.fork_attachments.values()
        ):
            async def confirm_committed() -> None:
                # 原writer可能已提交fork回执、await尚未返回；只有精确原lease可消费此证明。
                await owner._sync_ledger(saved)
                await run_sync_shielded(owner._release_committed_fork_leases, saved)

            try:
                await run_cleanup_shielded(confirm_committed)
            except BaseException as failure:
                raise error from failure
        else:
            await owner._unknown(record, error, lease_id=lease_id, creating=creating)
        raise
    else:
        confirming = asyncio.create_task(run_sync_shielded(owner._leases.finish_operation_dispatch, lease_id))
        try:
            await asyncio.shield(confirming)
        except asyncio.CancelledError as original:
            try:
                await run_cleanup_shielded(lambda: confirming)
            except BaseException as failure:
                raise original from failure
            raise


class ResourceOperations:
    def __init__(
        self, owner: WorkspaceResourceOwner, thread: ThreadRef | None,
        holder_id: str, operation_id: str, created_by_turn_id: str | None,
        *, admission: AsyncExitStack,
    ) -> None:
        if not holder_id or not operation_id:
            raise ValueError("外部资源 operation 缺少真实 holder 或 operation identity")
        self._owner = owner
        self._thread = thread
        self._holder_id = holder_id
        self._operation_id = operation_id
        self._created_by_turn_id = created_by_turn_id
        self._lease_refs: dict[str, str] = {}
        self._pending_resources: set[str] = set()
        self._closed = False
        self._admission = admission.pop_all()
        self._exited = False
        self._close_task: asyncio.Task[list[BaseException | None]] | None = None
        self._close_tasks: dict[str, asyncio.Task[None]] = {}
        self._close_started: set[str] = set()

    async def __aenter__(self) -> Self:
        self._assert_open()
        return self

    async def __aexit__(
        self, _error_type: type[BaseException] | None,
        error: BaseException | None, _traceback: TracebackType | None,
    ) -> None:
        try:
            if error is None:
                await self.close()
            else:
                try:
                    await run_cleanup_shielded(self.close)
                except BaseException as failure:
                    raise error from failure
        finally:
            self._exited = True
            # 观察已结束仍不能让 Session 删除越过原写盘；原 batch 接管同一 holder。
            if self._close_task is None or self._close_task.done():
                await self._admission.aclose()

    async def promote(self, resource_id: str) -> ResourceSnapshot:
        async with self._resource(resource_id) as record:
            return await self._owner._command_record(
                record, "promote", record.owner_revision, self._thread,
                self._holder_id, self._operation_id, self._lease_refs[resource_id],
            )

    @asynccontextmanager
    async def _resource(self, resource_id: str, *, source_only: bool = False) -> AsyncIterator[OwnedResourceRecord]:
        self._assert_open()
        # 只限制本次资源准入；锁继续覆盖真实调用，不能把准入到期当作外部终止。
        # TODO(5.4)：其它同步 writer、不合作取消与整个工具operation总期限仍须原owner核实。
        async with AsyncExitStack() as access:
            budget = timeout(OPERATION_ADMISSION_WAIT_SECONDS)
            try:
                async with budget:
                    try:
                        lock = self._owner._resource_lock(resource_id)
                    except KeyError as error:
                        raise ResourceRequestNotDispatched("找不到指定资源；请核对目标工作区和资源 ID。") from error
                    await self._owner.recover((resource_id,))
                    await access.enter_async_context(lock)
                    self._assert_open()
                    record = self._owner._require_owned_resource_record(resource_id)
                    self._owner._verified(record, before_dispatch=True)
                    if source_only and (record.source_thread != self._thread or self._thread not in record.thread_associations):
                        raise ResourceAssociationMissing(f"终端回执不属于当前来源 Thread: {resource_id}")
                    if self._thread is None or record.status in {"deleted", "deleting", "stopping", "creating"}:
                        raise ResourceRequestNotDispatched(f"资源当前不能操作: {resource_id}, status={record.status}")
                    if resource_id not in self._lease_refs:
                        await self._acquire_lease(record, creating=False)
                        self._assert_open()
            except TimeoutError as error:
                if not budget.expired():
                    raise
                raise ResourceAdmissionTimeout(
                    "外部资源 operation 准入等待超过 30 秒: "
                    f"operation_id={self._operation_id}, holder_id={self._holder_id}, resource_id={resource_id}"
                ) from error
            yield record

    async def _acquire_lease(self, record: OwnedResourceRecord, *, creating: bool) -> None:
        cancelled = Event()

        def acquire() -> None:
            # 排队时取消或关闭不再开始新写入；开始后的原生调用必须真实结算。
            if cancelled.is_set() or self._closed:
                return
            if creating:
                self._owner._leases.register_external(
                    resource_id=record.resource_id, kind=self._owner.lease_kind,
                    lifetime_scope=record.retention_scope, created_by_turn_id=self._created_by_turn_id,
                )
                if cancelled.is_set() or self._closed:
                    return
            self._lease_refs[record.resource_id] = self._owner._acquire(
                record, self._thread, self._holder_id, self._operation_id,
                existing_resource_tool=not creating,
            )

        acquiring = asyncio.create_task(run_sync_shielded(acquire))
        already_pending = record.resource_id in self._pending_resources
        self._pending_resources.add(record.resource_id)
        try:
            await asyncio.shield(acquiring)
        except asyncio.CancelledError as original:
            cancelled.set()
            try:
                await run_cleanup_shielded(lambda: acquiring)
            except BaseException as failure:  # 保留原取消及迟到写盘失败。
                raise original from failure
            raise
        finally:
            if not already_pending:
                self._pending_resources.remove(record.resource_id)

    async def _release(self, resource_id: str, lock: asyncio.Lock, started: set[str]) -> None:
        # 首条intent尚未发布时也等待创建者登记的原锁，不要求已有业务记录。
        async with lock:
            started.add(resource_id)
            lease_id = self._lease_refs.get(resource_id)
            if lease_id is not None:
                def release() -> None:
                    self._owner._release_operation_lease(lease_id)
                    # 原账本持久释放成功后才遗忘引用，失败沿同一 operation 重试。
                    del self._lease_refs[resource_id]

                await run_sync_shielded(release)

    async def _settle_close(self, tasks: dict[str, asyncio.Task[None]]) -> list[BaseException | None]:
        try:
            return await asyncio.gather(*tasks.values(), return_exceptions=True)
        finally:
            if self._exited:
                await self._admission.aclose()

    def _observe_close(self, batch: asyncio.Task[list[BaseException | None]]) -> None:
        # 观察者可能已因到期或取消离开，迟到失败仍须保留原异常诊断。
        if batch.cancelled():
            return
        error = batch.exception()
        errors = [error] if error is not None else batch.result()
        for failure in errors:
            if failure is not None and not isinstance(failure, asyncio.CancelledError):
                logger.error("外部资源 operation 原关闭批次失败: operation_id=%s holder_id=%s",
                             self._operation_id, self._holder_id,
                             exc_info=(type(failure), failure, failure.__traceback__))

    async def close(self) -> None:
        self._closed = True
        # 重叠观察复用唯一原 batch，实际结算后才可显式重试未释放项。
        # TODO(5.4)：本预算只限制观察，不能抢占原生 I/O 或核实整个 operation/shutdown 终止。
        budget = asyncio.timeout(OPERATION_CLOSE_WAIT_SECONDS)
        if self._close_task is None or self._close_task.done():
            resources = dict.fromkeys((*self._lease_refs, *sorted(self._pending_resources)))
            # 在让出事件循环前冻结原锁；未发布intent失败后会删除其锁登记。
            self._close_started = set()
            self._close_tasks = {
                resource_id: asyncio.create_task(self._release(
                    resource_id, self._owner._resource_locks[resource_id], self._close_started,
                )) for resource_id in resources
            }
            self._close_task = asyncio.create_task(self._settle_close(self._close_tasks))
            self._close_task.add_done_callback(self._observe_close)
        batch, tasks, started = self._close_task, self._close_tasks, self._close_started

        try:
            async with budget:
                results = await asyncio.shield(batch)
            errors = [result for result in results
                      if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError)]
            if any(task.cancelled() and resource_id not in started for resource_id, task in tasks.items()):
                errors.append(TimeoutError(
                    "外部资源 operation 原关闭批次锁等待已中断；保留未释放占用: "
                    f"operation_id={self._operation_id}, holder_id={self._holder_id}, "
                    f"resource_ids={','.join(self._lease_refs)}"
                ))
        except (TimeoutError, asyncio.CancelledError) as failure:
            if isinstance(failure, TimeoutError) and not budget.expired():
                raise
            waiting = [task for resource_id, task in tasks.items()
                       if resource_id not in started and not task.done()]
            for task in waiting:
                task.cancel()

            async def settle_waiters() -> None:
                await asyncio.gather(*waiting, return_exceptions=True)

            # 这里只排空 asyncio 锁等待，绝不取消或等待已取得锁的原 worker。
            await run_cleanup_shielded(settle_waiters)
            errors = [error for task in tasks.values()
                      if task.done() and not task.cancelled() and (error := task.exception()) is not None]
            if isinstance(failure, asyncio.CancelledError):
                if errors:
                    raise failure from BaseExceptionGroup("外部资源 operation 关闭失败", errors)
                raise
            errors.append(TimeoutError(
                "外部资源 operation 关闭等待已达总截止时间；保留未释放占用: "
                f"operation_id={self._operation_id}, holder_id={self._holder_id}, "
                f"resource_ids={','.join(self._lease_refs)}"
            ))
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("外部资源 operation 关闭失败", errors)

    def _assert_open(self) -> None:
        if self._closed:
            raise RuntimeError("外部资源 operation 已关闭，拒绝迟到副作用")
