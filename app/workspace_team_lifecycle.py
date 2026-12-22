"""管理当前 Workspace 的团队实例与切换，不持有团队业务账本。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextvars import Context, copy_context
from pathlib import Path
from threading import RLock
from uuid import uuid4

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded

from app.abstractions.team import WorkspaceTeamProtocol
from app.core.shielded_cleanup import run_sync_shielded
from app.schemas.gateway.service_plugin import (
    PluginBinding,
    PluginSlotStatusDTO,
    PluginState,
    RestartPluginRequest,
)
from app.services.infrastructure.config.state import ConfigConflictError
from app.services.infrastructure.config.workspace_plugins import (
    verified_workspace_plugin_entrypoint,
)

logger = logging.getLogger(__name__)


class WorkspaceTeamLifecycle:
    def __init__(self, binding: PluginBinding | None, publication_lock: RLock) -> None:
        self.binding = binding
        self._publication_lock = publication_lock
        self.instance: WorkspaceTeamProtocol | None = None
        self.instance_id: str | None = None
        self.attempt_id: str | None = None
        self._error: str | None = None
        self._settled = binding is None
        self._closing = False
        self._transition_lock = asyncio.Lock()
        self._transition: asyncio.Task[None] | None = None
        self._on_change: Callable[[], None] | None = None
        self._context: Context | None = None
        self._settle_instance: Callable[[], Awaitable[None]] | None = None
        self._recoveries: dict[str, tuple[RestartPluginRequest, PluginSlotStatusDTO]] = {}
        self._recovering: tuple[str, str, PluginSlotStatusDTO] | None = None

    def wire(
        self, mount: Callable[[Path, str], tuple[WorkspaceTeamProtocol, Callable[[], Awaitable[None]]]],
        settle_disabled: Callable[[PluginBinding], Awaitable[None]],
        resume_dispatches: Callable[[], Awaitable[None]],
    ) -> None:
        self._mount = mount
        self._settle_disabled = settle_disabled
        self._resume_dispatches = resume_dispatches

    @property
    def ready(self) -> WorkspaceTeamProtocol | None:
        with self._publication_lock:
            if self.binding is not None and self.binding.enabled and not self._closing and self.status()[0] == "ready":
                return self.instance
            return None

    def status(self) -> tuple[PluginState, str | None]:
        if self._error is not None:
            return "failed", self._error
        if self.binding is None or not self.binding.enabled:
            return ("stopped" if self._settled else "stopping"), None
        if self.instance is None or self.instance_id != self.attempt_id:
            return "starting", None
        return self.instance.fanout.status()

    def slot(self, gateway_id: str, revision: str, commit_revision: int) -> PluginSlotStatusDTO:
        assert self.binding is not None
        state, error = self.status()
        return PluginSlotStatusDTO(
            gateway_id=gateway_id, binding=self.binding, error=error, state=state,
            revision=revision, instance_scope="workspace", declarative=False,
            workspace_instance_id=self.instance_id if not self.binding.enabled or self.instance_id == self.attempt_id else None,
            workspace_attempt_id=self.attempt_id,
            workspace_config_revision=str(commit_revision),
        )

    def recover(self, request: RestartPluginRequest, revision: str, commit_revision: int) -> PluginSlotStatusDTO:
        operation = request.operation_id
        if operation is None:
            raise ConfigConflictError("团队恢复请求缺少原操作身份")
        if (original := self._recoveries.get(operation)) is not None:
            if request != original[0]:
                raise ConfigConflictError("团队恢复操作身份已用于不同的请求")
            return original[1]
        binding = self.binding
        if (self._closing or self._on_change is None or binding is None
                or (request.workspace_id, request.package_id, request.plugin_id, request.package_version)
                != (binding.workspace_id, binding.package_id, binding.plugin_id, binding.package_version)
                or request.revision != revision or request.workspace_config_revision != str(commit_revision)
                or request.workspace_attempt_id is None):
            raise ConfigConflictError("团队恢复所依据的绑定或配置已变化")
        if (self._transition is not None and not self._transition.done()
                and (running := self._recovering) is not None
                and running[:2] == (request.workspace_attempt_id, request.workspace_config_revision)):
            self._recoveries[operation] = request, running[2]
            return running[2]
        if request.workspace_attempt_id != self.attempt_id or self.status()[0] != "failed":
            raise ConfigConflictError("团队失败尝试已变化，请刷新后重试")
        self._error = None
        self._schedule()
        result = self.slot(request.gateway_id, revision, commit_revision)
        self._recovering = request.workspace_attempt_id, str(commit_revision), result
        self._recoveries[operation] = request, result
        return result

    def validate_change(self, binding: PluginBinding | None) -> None:
        if binding is None or binding == self.binding:
            return
        if self._closing:
            raise ConfigConflictError("Workspace 正在退出，无法切换团队插件")
        if binding.enabled and self.binding is not None and not self.binding.enabled and not self._settled:
            raise ConfigConflictError("团队停用尚未结算，请先完成原停用操作")

    def publish(self, binding: PluginBinding | None) -> None:
        if binding == self.binding:
            return
        self.binding = binding
        self._settled = False
        self._error = None
        if self.instance is not None:
            self.instance.revoke_admission()
        if self._on_change is not None:
            self._schedule()

    def start(self, on_change: Callable[[], None]) -> asyncio.Task[None] | None:
        if self._closing:
            return None
        self._on_change = on_change
        self._context = copy_context()
        if self.binding is not None:
            self._schedule()
        return self._transition

    def _schedule(self) -> None:
        self.attempt_id = uuid4().hex
        self._recovering = None
        previous = self._transition
        if previous is not None and not previous.done():
            previous.cancel()
        assert self._context is not None
        self._transition = asyncio.create_task(
            self._run_transition(), name="workspace-team-transition", context=self._context.copy(),
        )

    def _notify(self) -> None:
        if self._on_change is not None and not self._closing:
            self._on_change()

    async def _run_transition(self) -> None:
        async with self._transition_lock:
            await self._apply()

    async def _apply(self) -> None:
        binding = self.binding
        if self._closing or binding is None:
            return
        attempt = self.attempt_id
        self._notify()
        try:
            if binding.enabled:
                if self.instance is not None:
                    await self._stop_instance()
                assert attempt is not None
                entrypoint = await run_sync_shielded(verified_workspace_plugin_entrypoint, binding)
                self.instance, self._settle_instance = self._mount(entrypoint, attempt)
                self.instance_id = attempt
                await asyncio.shield(self.instance.fanout.start(self._notify))
            else:
                if self.instance is not None:
                    await self.instance.close_admission()
                try:
                    async with asyncio.timeout(30):
                        if self._settle_instance is not None:
                            await self._settle_instance()
                        else:
                            await self._settle_disabled(binding)
                except TimeoutError as error:
                    raise RuntimeError("团队停用结算超时，原任务仍由执行 owner 管理，可继续停用") from error
                await self._stop_instance()
            await self._resume_dispatches()
            if not binding.enabled:
                self._settled = True
        except asyncio.CancelledError:
            if not self._closing and attempt == self.attempt_id:
                self._error = "团队插件切换意外取消，可重试原操作"
                if binding.enabled:
                    await self._stop_instance()
            raise
        except Exception as error:
            self._error = str(error)
            logger.exception("Workspace 团队插件切换失败: %s", binding.workspace_id)
            if binding.enabled:
                await self._stop_instance()
        finally:
            self._notify()

    async def close_admission(self) -> None:
        with self._publication_lock:
            self._closing = True
            if self.instance is not None:
                self.instance.revoke_admission()
        if (task := self._transition) is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        # 当前调度可能尚未取得锁，退出仍须等先前代次收完实际持有的实例。
        async with self._transition_lock:
            if self.instance is not None:
                await self.instance.close_admission()

    async def _stop_instance(self) -> None:
        if (instance := self.instance) is None:
            return

        async def release() -> None:
            await instance.stop()
            self.instance = None
            self.instance_id = None
            self._settle_instance = None

        await run_cleanup_shielded(release, propagate_cancel=True)

    async def stop(self) -> None:
        await self.close_admission()
        await self._stop_instance()
