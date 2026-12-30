"""Backend关闭等待有界；原owner继续排空并保留未完成的依赖步骤。"""

from __future__ import annotations

import asyncio
import inspect
import logging
from asyncio import timeout
from collections import deque
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from typing import TYPE_CHECKING

from app.core.mounted_workspaces import MountedWorkspace, MountedWorkspaceRegistry
from app.core.path_utils import catalog_provider_scope, initialize_directories
from app.core.shielded_cleanup import run_sync_shielded
from app.schemas.gateway.service_plugin_workspace import WorkspacePluginCreation
from app.services.infrastructure.attachment_blob_catalog.maintenance import (
    AttachmentMaintenanceLock,
)
from app.services.infrastructure.attachment_blob_catalog.store import (
    ATTACHMENT_ROOT_DIRECTORY_NAME,
)
from app.workspace_lifecycle import CloseAction, WorkspaceLifespan
from configs.installer import install_workspace_configuration
from configs.plugin_versions import is_workspace_host_plugin

if TYPE_CHECKING:
    from fastapi import FastAPI

    from app.container import WorkspaceContainerRegistry
    from app.runtime.model_stream import ModelStreamTransportController

logger = logging.getLogger(__name__)

BACKEND_LIFESPAN_CLOSE_TIMEOUT_SECONDS = 30


class WorkspaceMembershipRejected(ValueError):
    """操作未开始关闭，或启动失败已完成回滚。"""


class BackendLifespan:
    """先回收Node宿主，再排空挂载并依次关闭catalog、维护锁和模型传输。"""

    def __init__(self, model_stream: ModelStreamTransportController | None, application: FastAPI) -> None:
        self._application = application
        self.registry: WorkspaceContainerRegistry | None = None
        self.workspaces: dict[str, WorkspaceLifespan] = {}
        self._access: dict[str, AttachmentMaintenanceLock] = {}
        self._membership_lock = asyncio.Lock()
        self._sealed: set[str] = set()
        self._starting_workspace: str | None = None
        self._requests: dict[str, tuple[int, asyncio.Event]] = {}
        self._model_stream = model_stream
        self._close_owner: asyncio.Task[None] | None = None
        self._steps: deque[tuple[str, CloseAction]] = deque([
            ("workspaces", self._close_workspaces),
            ("catalog", self._close_registry),
            ("maintenance", self._close_access),
            ("model_stream", self._close_model_stream),
        ])

    @property
    def closed(self) -> bool:
        return not self._steps

    def acquire_access(self) -> None:
        if self.registry is None:
            raise RuntimeError("Backend未装配registry，不能取得维护锁")
        for mount in self.registry.mounted_workspaces.mounts:
            self._acquire_workspace_access(mount)

    def _acquire_workspace_access(self, mount: MountedWorkspace) -> None:
        lock = AttachmentMaintenanceLock(
            mount.workspace_root / ".bkyd" / ATTACHMENT_ROOT_DIRECTORY_NAME, exclusive=False,
        )
        lock.acquire()
        self._access[mount.workspace_id] = lock

    async def prepare_workspace(self, mount: MountedWorkspace, *, start_drained: bool = False) -> WorkspaceLifespan:
        registry = self.registry
        if registry is None:
            raise RuntimeError("Backend未装配registry")

        def build():
            with catalog_provider_scope(registry):
                creation = (
                    WorkspacePluginCreation.model_validate(mount.plugin_creation)
                    if mount.plugin_creation is not None else None
                )
                seed = ()
                if creation is not None and any(
                    not binding.enabled and is_workspace_host_plugin(binding.package_id, binding.plugin_id)
                    for binding in creation.bindings
                ):
                    # 显式停用的创建模板必须先于团队装配。默认启用与普通插件保持原创建交接。
                    seed = creation.config_entries()
                install_workspace_configuration(workspace_root=mount.workspace_root, initial_plugin_entries=seed)
                initialize_directories(mount.workspace_id, mount.workspace_root)
                return registry.get(mount.workspace_id)

        container = await run_sync_shielded(build)
        workspace = WorkspaceLifespan(container)
        self.workspaces[mount.workspace_id] = workspace
        if start_drained:
            container.runtime_service.hold_startup_execution()
        await workspace.start()
        return workspace

    def assert_workspace_admission(self, workspace_id: str, *, allow_starting: bool = False) -> None:
        if workspace_id in self._sealed and not (allow_starting and workspace_id == self._starting_workspace):
            raise KeyError(f"工作区已停止准入: {workspace_id}")

    @contextmanager
    def hold_workspace_request(self, workspace_id: str, *, allow_starting: bool = False) -> Iterator[None]:
        self.assert_workspace_admission(workspace_id, allow_starting=allow_starting)
        active = self._requests.get(workspace_id)
        count, drained = active if active is not None else (0, asyncio.Event())
        self._requests[workspace_id] = count + 1, drained
        try:
            yield
        finally:
            count, _ = self._requests[workspace_id]
            if count == 1:
                del self._requests[workspace_id]
                drained.set()
            else:
                self._requests[workspace_id] = count - 1, drained

    async def mount_workspace(self, mount: MountedWorkspace) -> None:
        async with self._membership_lock:
            if self._close_owner is not None or self.registry is None:
                raise RuntimeError("Backend 正在关闭，不能挂载工作区")
            try:
                mount = await run_sync_shielded(MountedWorkspaceRegistry.normalize, mount, require_identity=True)
            except (OSError, ValueError, RuntimeError) as error:
                raise WorkspaceMembershipRejected(str(error)) from error
            mounted = self.registry.mounted_workspaces
            if mount.workspace_id in mounted.workspace_ids:
                if mounted.resolve(mount.workspace_id) != mount:
                    raise WorkspaceMembershipRejected("已有不同的工作区挂载根")
                if mount.workspace_id not in self._sealed:
                    await self.wait_business_ready(mount.workspace_id)
                    return
                # 先从同一 owner 接续之前未结清的关闭；不再装配第二份容器。
                await self._dispose_workspace(mount.workspace_id)
            try:
                mounted.add(mount)
            except ValueError as error:
                raise WorkspaceMembershipRejected(str(error)) from error
            self._sealed.add(mount.workspace_id)
            try:
                await run_sync_shielded(self._acquire_workspace_access, mount)
                workspace = await self.prepare_workspace(mount)
                self._starting_workspace = mount.workspace_id
                workspace.activate_after_http_startup()
                await workspace.wait_business_ready()
            except BaseException as error:
                try:
                    self._starting_workspace = None
                    await self._dispose_workspace(mount.workspace_id)
                except BaseException as close_error:  # noqa: BLE001 - 保留清理与原启动错误。
                    raise BaseExceptionGroup("挂载失败且工作区关闭未结算", [error, close_error]) from None
                if isinstance(error, Exception):
                    raise WorkspaceMembershipRejected(str(error)) from error
                raise
            finally:
                self._starting_workspace = None
            self._sealed.remove(mount.workspace_id)

    async def unmount_workspace(self, workspace_id: str) -> None:
        async with self._membership_lock:
            if self._close_owner is not None or self.registry is None:
                raise RuntimeError("Backend 正在关闭，不能卸载工作区")
            mounted = self.registry.mounted_workspaces
            if workspace_id not in mounted.workspace_ids:
                return
            if len(mounted.workspace_ids) == 1:
                raise WorkspaceMembershipRejected("不能卸载 Backend 最后一个工作区")
            if workspace_id not in self._sealed:
                workspace = self.workspaces[workspace_id]
                runtime = workspace.container.runtime_service
                self._sealed.add(workspace_id)
                try:
                    active = self._requests.get(workspace_id)
                    if active is not None:
                        async with timeout(2):
                            await active[1].wait()
                    state = await runtime.status()
                    if state.lifecycle_state not in {"draining", "stopping"} or state.blockers:
                        raise WorkspaceMembershipRejected("工作区尚未排空，不能卸载")
                except TimeoutError as error:
                    self._sealed.remove(workspace_id)
                    raise WorkspaceMembershipRejected("工作区仍有活动请求，未卸载") from error
                except BaseException:
                    self._sealed.remove(workspace_id)
                    raise
            await self._dispose_workspace(workspace_id)

    async def _dispose_workspace(self, workspace_id: str) -> None:
        assert self.registry is not None
        if (active := self._requests.get(workspace_id)) is not None:
            async with timeout(2):
                await active[1].wait()
        workspace = self.workspaces.get(workspace_id)
        if workspace is not None:
            await workspace.close()
        await run_sync_shielded(self.registry.close_workspace, workspace_id)
        lock = self._access.get(workspace_id)
        if lock is not None:
            await run_sync_shielded(lock.release)
            del self._access[workspace_id]
        self.registry.mounted_workspaces.remove(workspace_id)
        self.workspaces.pop(workspace_id, None)
        self._sealed.discard(workspace_id)

    async def close(self) -> None:
        if self.closed:
            return
        if self._close_owner is None or self._close_owner.done():
            self._close_owner = asyncio.create_task(self._close(), name="backend-lifespan:close")
            self._close_owner.add_done_callback(self._report_close_failure)
        close_owner = self._close_owner
        # 只限制本次观察；取消或到期不能取消仍在写入/核实的原关闭owner。
        deadline = timeout(BACKEND_LIFESPAN_CLOSE_TIMEOUT_SECONDS)
        try:
            async with deadline:
                await asyncio.shield(close_owner)
        except TimeoutError as error:
            if not deadline.expired():
                raise
            if close_owner.done():
                await close_owner
                return
            pending = ",".join(
                f"{workspace.container.workspace_id}:{workspace.pending_close_stage}"
                for workspace in self.workspaces.values() if not workspace.closed
            )
            raise TimeoutError(
                f"Backend关闭等待超过{BACKEND_LIFESPAN_CLOSE_TIMEOUT_SECONDS}秒: stage={self._steps[0][0]} "
                f"pending_workspaces=[{pending}]；原关闭owner与未释放依赖继续保留"
            ) from error

    def activate_after_http_startup(self, workspace_id: str | None = None) -> None:
        selected = self.workspaces.values() if workspace_id is None else (self.workspaces[workspace_id],)
        if not selected:
            raise LookupError(f"Backend 尚未挂载 Workspace: {workspace_id}")
        for workspace in selected:
            workspace.activate_after_http_startup()

    async def wait_business_ready(self, workspace_id: str | None = None) -> None:
        if workspace_id is not None:
            await self.workspaces[workspace_id].wait_business_ready()
            return
        if not self.workspaces:
            raise LookupError(f"Backend 尚未挂载 Workspace: {workspace_id}")
        await asyncio.gather(*(workspace.wait_business_ready() for workspace in self.workspaces.values()))

    def _report_close_failure(self, task: asyncio.Task[None]) -> None:
        try:
            task.result()
        except BaseException as error:
            # 等待者可能已经到期；迟到失败仍必须明确记录并由同入口重试。
            logger.error("Backend关闭owner失败，保留原步骤及依赖",
                         exc_info=(type(error), error, error.__traceback__))

    async def _close(self) -> None:
        async with self._membership_lock:
            while self._steps:
                _stage, action = self._steps[0]
                result = action()
                if inspect.isawaitable(result):
                    await result
                self._steps.popleft()
        self._application.state.workspace_container_registry = None
        self._application.state.workspace_lifespan = None

    async def _close_workspaces(self) -> None:
        # 按挂载逆序发起，各自的依赖链仍由创建它的原Workspace任务串行关闭。
        results = await asyncio.gather(
            *(workspace.close() for workspace in reversed(self.workspaces.values())),
            return_exceptions=True,
        )
        errors = [result for result in results if isinstance(result, BaseException)]
        if errors:
            raise BaseExceptionGroup("Backend关闭未完成，保留catalog与维护锁", errors)

    async def _close_registry(self) -> None:
        # 原关闭owner持有同步执行及线程池排队；等待者到期不归还后续依赖。
        # TODO(5.4)：原生线程终止、其它同步关闭及生产进程退出仍须单独核实。
        if self.registry is not None:
            self.registry.close_admission()
            await self.registry.program_pool.close()
            await run_sync_shielded(self.registry.close)

    async def _close_model_stream(self) -> None:
        if self._model_stream is not None:
            await self._model_stream.aclose()

    async def _close_access(self) -> None:
        def release(workspace_id: str, lock: AttachmentMaintenanceLock) -> None:
            lock.release()
            del self._access[workspace_id]

        def release_all() -> None:
            with ExitStack() as closing:
                for workspace_id, lock in self._access.items():
                    closing.callback(release, workspace_id, lock)

        await run_sync_shielded(release_all)
