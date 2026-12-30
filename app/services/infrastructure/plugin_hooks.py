"""按工作区持有 Hook 授权。观察任务仅存活于本次挂载，不重放。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from threading import BoundedSemaphore
from typing import TYPE_CHECKING, Literal

import httpx
from backyard_plugin_sdk.lifecycle import LifetimeScope
from pydantic import ConfigDict

from app.core.filesystem import atomic_write_private
from app.schemas.gateway.plugin_hooks import (
    HookEvent,
    PluginHookAuthorization,
    PluginHookAuthorizations,
    PluginHookReply,
)
from app.schemas.gateway.service_plugin import PluginBinding
from app.services.infrastructure.config.workspace_plugins import (
    workspace_plugin_bindings,
)
from app.services.infrastructure.gateway_client_common import GatewayCall
from app.services.infrastructure.gateway_plugin_transport import (
    plugin_headers,
    plugin_http_path,
    plugin_reply_service,
    plugin_request_id,
)

if TYPE_CHECKING:
    from app.services.infrastructure.config_service import ConfigService

logger = logging.getLogger(__name__)
CHECK_TIMEOUT = 3.0
MAX_OBSERVATIONS = 32


class _Grants(PluginHookAuthorizations):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal[1]
    workspace_id: str


class WorkspacePluginHooks:
    def __init__(
        self,
        workspace_id: str,
        root: Path,
        config: ConfigService,
        workspace_activity: Callable[[str], AbstractAsyncContextManager[None]],
    ) -> None:
        self._workspace_id = workspace_id
        self._path = root / ".bkyd/credentials/plugin-hooks.json"
        self._config = config
        self._workspace_activity = workspace_activity
        self._loop: asyncio.AbstractEventLoop | None = None
        self._capacity = BoundedSemaphore(MAX_OBSERVATIONS)
        self._scope = LifetimeScope("workspace-plugin-hooks")
        self._pending: dict[asyncio.Future[object], PluginHookAuthorization] = {}
        self._grants: tuple[PluginHookAuthorization, ...] = ()
        if self._path.exists():
            saved = _Grants.model_validate_json(self._path.read_bytes())
            if saved.workspace_id != workspace_id:
                raise ValueError("插件 Hook 授权工作区不匹配")
            self._grants = tuple(saved.items)

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()

    async def close(self) -> None:
        self._loop = None
        await self._scope.close()

    def list(self) -> PluginHookAuthorizations:
        return PluginHookAuthorizations(items=list(self._grants))

    def _binding(self, grant: PluginHookAuthorization) -> PluginBinding | None:
        snapshot = self._config.get_active_snapshot()
        return next((item for item in workspace_plugin_bindings(snapshot.read_only, workspace_id=self._workspace_id)
                     if item.enabled and (item.package_id, item.plugin_id, item.package_version) == grant.key[:3]), None)

    async def update(self, grant: PluginHookAuthorization) -> PluginHookAuthorizations:
        if grant.state == "enabled":
            original = next((item for item in self._grants if item.key == grant.key), None)
            binding = self._binding(grant)
            if binding is None:
                raise ValueError("请先在当前工作区启用该版本的插件")
            result = await self._config.get_workspace_plugin_schemas([binding])
            declaration = result.plugins[0]
            if (declaration.package_digest != grant.package_digest or grant.hook not in declaration.hooks
                    or binding != self._binding(grant)
                    or next((item for item in self._grants if item.key == grant.key), None) is not original):
                raise ValueError("插件版本或 Hook 声明已变化，请重新查看后授权")
        elif not any(item.key == grant.key and item.package_digest == grant.package_digest
                     and item.hook == grant.hook for item in self._grants):
            raise ValueError("原 Hook 授权不存在或声明已变化")
        current = [item for item in self._grants if item.key != grant.key]
        if grant.state != "revoked":
            current.append(grant)
        current.sort(key=lambda item: item.key)
        saved = _Grants(version=1, workspace_id=self._workspace_id, items=current)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_private(self._path, saved.model_dump_json())
        self._grants = tuple(current)
        for task, item in self._pending.items():
            if item.key == grant.key:
                task.cancel()
        return self.list()

    def observes_tool(self, tool_id: str) -> bool:
        return any(grant.state == "enabled" and grant.hook.event in ("tool.before", "tool.finished")
                   and (not grant.hook.tool_ids or tool_id in grant.hook.tool_ids) for grant in self._grants)

    def _matches(self, event: HookEvent, tool_id: str | None):
        for grant in self._grants:
            hook = grant.hook
            if (grant.state == "enabled" and hook.event == event
                    and (not hook.tool_ids or tool_id in hook.tool_ids)
                    and (binding := self._binding(grant)) is not None):
                yield grant, binding

    def _current(self, grant: PluginHookAuthorization, binding: PluginBinding) -> bool:
        return self._loop is not None and any(item is grant for item in self._grants) and self._binding(grant) == binding

    async def _send(self, grant: PluginHookAuthorization, binding: PluginBinding, session_id: str, thread_id: str,
                    operation_id: str, *, status: str | None = None, tool_id: str | None = None,
                    source: str | None = None) -> PluginHookReply:
        hook = grant.hook
        data = {
            "version": 1, "hook_id": hook.id, "event": hook.event, "workspace_id": self._workspace_id,
            "session_id": session_id, "thread_id": thread_id, "operation_id": operation_id,
            "status": status, "tool_id": tool_id, "source": source,
        }
        path = plugin_http_path(binding, "/api/hooks/v1", service_id=hook.service_id)
        response, _ = await self._config.gateway_requests.request(
            GatewayCall.WRITE, path, json_body={k: v for k, v in data.items() if v is not None},
            target_headers={**plugin_headers(binding), "X-Backyard-Plugin-Package-Digest": grant.package_digest},
            request_id=plugin_request_id(), max_response_bytes=4096,
        )
        response.raise_for_status()
        plugin_reply_service(binding, response.headers, service_id=hook.service_id)
        return PluginHookReply.model_validate_json(response.content)

    async def check_tool(self, session_id: str, thread_id: str, operation_id: str, tool_id: str) -> str | None:
        checks = tuple(self._matches("tool.before", tool_id))
        if not checks:
            return None
        snapshot = self._config.get_active_snapshot()
        try:
            async with asyncio.timeout(CHECK_TIMEOUT):
                for grant, binding in checks:
                    reply = await self._send(grant, binding, session_id, thread_id, operation_id, tool_id=tool_id)
                    if reply.decision == "deny":
                        return f"{grant.plugin_id}/{grant.hook.id} 拒绝执行：{reply.reason}"
                    if (self._config.get_active_snapshot() is not snapshot
                            or not all(self._current(item, target) for item, target in checks)):
                        return "工具检查期间插件版本或授权已变化，请确认后重试"
        except (TimeoutError, httpx.HTTPError, ValueError, RuntimeError) as error:
            return f"工具检查 {grant.plugin_id}/{grant.hook.id} 不可用（{type(error).__name__}），请检查插件或停用该检查后重试"
        return None

    def notify(self, event: HookEvent, session_id: str, thread_id: str, operation_id: str, *,
               status: str | None = None, tool_id: str | None = None, source: str | None = None) -> None:
        loop = self._loop
        if loop is None:
            return
        for grant, binding in self._matches(event, tool_id):
            if not self._capacity.acquire(blocking=False):
                logger.warning("插件 Hook 观察过载，已跳过：%s %s", grant.key, operation_id)
                continue
            def schedule(item=grant, target=binding) -> None:
                if not self._current(item, target):
                    self._capacity.release()
                    return

                async def deliver() -> None:
                    try:
                        async with self._workspace_activity(f"plugin-hook:{item.hook.id}"):
                            async with asyncio.timeout(5):
                                reply = await self._send(item, target, session_id, thread_id, operation_id,
                                                         status=status, tool_id=tool_id, source=source)
                                if reply.decision != "continue":
                                    raise ValueError("观察事件不可拒绝")
                    except (TimeoutError, httpx.HTTPError, ValueError, RuntimeError) as error:
                        logger.warning("插件 Hook 观察失败：%s %s %s", item.key, operation_id, type(error).__name__)

                task = self._scope.start_task(deliver, label=item.hook.id)
                self._pending[task] = item
                task.add_done_callback(self._finished)

            loop.call_soon_threadsafe(schedule)

    def _finished(self, task: asyncio.Future[object]) -> None:
        del self._pending[task]
        self._capacity.release()
