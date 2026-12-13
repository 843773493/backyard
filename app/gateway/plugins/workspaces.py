"""从原 Workspace 配置 owner 交接已提交绑定；只保留当前运行投影。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

import httpx
from boxteam_plugin_sdk.request_context import get_current_request_id
from pydantic import JsonValue

from app.core.gateway_credentials import get_gateway_local_token
from app.core.identifier import create_uuid_hex
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from app.gateway.runtime.service_plugins.runtime import GatewayPluginRuntime
from app.schemas.gateway.plugin_private_inputs import (
    PluginParameterDelivery,
    PluginParameterDeliveryRequest,
)
from app.schemas.gateway.service_plugin import (
    PluginBinding,
    PluginSlotStatusDTO,
    WorkspacePluginConfigurationDTO,
)
from app.schemas.gateway.service_plugin_workspace import (
    WorkspacePluginApplyIdentity,
    WorkspacePluginApplyReceipt,
    WorkspacePluginCreation,
    WorkspacePluginSnapshot,
)
from app.schemas.internal_v2.common import APIResponse

logger = logging.getLogger(__name__)


class WorkspacePluginPrepareUnknown(RuntimeError):
    """已越过准备提交边界，调用方只能读取同一次的实际回执。"""


class WorkspacePluginBindings:
    """沿 registry 提交触发交接；无轮询、持久 enabled 副本或隐式启动。"""

    def __init__(self, registry: GatewayWorkspaceRegistry, runtime: GatewayPluginRuntime) -> None:
        self.registry, self.runtime = registry, runtime
        self.runtime.workspace_parameters = self.deliver_parameters
        self.snapshots: dict[str, WorkspacePluginSnapshot] = {}
        self.states: dict[str, WorkspacePluginConfigurationDTO] = {}
        self.on_references_changed: Callable[[], None] | None = None
        self._signatures: dict[str, tuple[object, ...]] = {}
        self._changed = asyncio.Event()
        self._handoff_lock = asyncio.Lock()
        self._preparations: dict[
            tuple[str, str, str | None], tuple[WorkspacePluginApplyIdentity, WorkspacePluginApplyReceipt | None]
        ] = {}
        self._pending: set[str] = set()
        self._task: asyncio.Task[None] | None = None

    def _targets(self) -> dict[str, WorkspaceTarget]:
        return {target.workspace_id: target for target in self.registry.targets()
                if target.gateway_id == self.registry.gateway_id and target.connection_kind == "local"}

    def _signature(self, target: WorkspaceTarget) -> tuple[object, ...]:
        owner = self.registry.backend_owner(target.key)
        return (target.backend_url, target.desired_running, target.connection_error,
                owner.contract.generation if owner else None,
                owner.process.pid if owner and owner.process else None, owner.error if owner else None)

    def _on_commit(self) -> None:
        if {key: self._signature(target) for key, target in self._targets().items()} != self._signatures:
            self._changed.set()

    def _set_state(self, state: WorkspacePluginConfigurationDTO) -> None:
        if self.states.get(state.workspace_id) != state:
            self.states[state.workspace_id] = state
            self.runtime._publish()

    def request_refresh(self, workspace_id: str) -> WorkspacePluginConfigurationDTO:
        target = self.registry.resolve((self.registry.gateway_id, workspace_id))
        if target.connection_kind != "local":
            raise ValueError("配置通知必须属于原生工作区")
        self._pending.add(workspace_id)
        self._changed.set()
        previous = self.snapshots.get(workspace_id)
        state = WorkspacePluginConfigurationDTO(workspace_id=workspace_id, state="waiting",
            revision=previous.revision if previous else None)
        self._set_state(state)
        return state

    async def refresh_startup(self, workspace_id: str, backend_generation: str) -> WorkspacePluginConfigurationDTO:
        """原 Backend 开放内部入口后交接；不等待它尚未就绪的 MCP 业务。"""
        target = self.registry.resolve((self.registry.gateway_id, workspace_id))
        if target.connection_kind != "local" or not backend_generation:
            raise ValueError("启动交接必须指定原生 Backend generation")
        await self._refresh(target, startup_generation=backend_generation)
        return self.states[workspace_id]

    def candidate_receipt(self, operation: WorkspacePluginApplyIdentity) -> WorkspacePluginApplyReceipt | None:
        result = self._preparations.get(self.runtime.key(operation.binding))
        return result[1] if result is not None and result[0] == operation else None

    async def apply_candidate(
        self, *, operation: WorkspacePluginApplyIdentity, expected_revision: str,
        expected_binding: PluginBinding | None, parameters: dict[str, JsonValue],
        delivered_parameters: dict[str, JsonValue],
    ) -> WorkspacePluginApplyReceipt | None:
        """串行交接；每个绑定只保留最近一次原配置准备结果。"""
        binding = operation.binding
        if binding.workspace_id is None:
            raise ValueError("插件参数候选缺少原生 Workspace 身份")
        key = self.runtime.key(binding)
        async with self._handoff_lock:
            original = self._preparations.get(key)
            if original is not None and original[0] == operation:
                return original[1]
            async with self.registry.backend_topology_lock:
                target = self.registry.resolve((self.registry.gateway_id, binding.workspace_id))
                if target.connection_kind != "local":
                    raise ValueError("插件参数候选必须属于原生 Workspace")
                snapshot = await self.read(target)
                active_binding = next((item for item in snapshot.bindings if self.runtime.key(item) == key), None)
                if snapshot.revision != expected_revision or active_binding != expected_binding:
                    raise ValueError("插件候选的原绑定或 Workspace revision 已失效")
                if not binding.enabled:
                    raise ValueError("插件候选必须是已开启的精确绑定")
            self._preparations[key] = (operation, None)
            # 这里以后的异常不能报告为无副作用拒绝。
            try:
                status = await self.runtime.apply_binding(
                    binding, revision=operation.candidate_revision, parameters=parameters,
                    delivered_parameters=delivered_parameters,
                )
            except (OSError, LookupError, ValueError, RuntimeError, httpx.HTTPError) as error:
                raise WorkspacePluginPrepareUnknown("插件候选在运行准备期间异常，实际结果待核实") from error
            receipt = WorkspacePluginApplyReceipt(operation=operation, status=PluginSlotStatusDTO.model_validate(status))
            self._preparations[key] = (operation, receipt)
            return receipt

    def start(self) -> None:
        self.registry.add_commit_observer(self._on_commit)
        self._task = asyncio.create_task(self._observe(), name="workspace-plugin-bindings")
        self._task.add_done_callback(self._report_failure)
        self._changed.set()

    @staticmethod
    def _report_failure(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("Workspace 插件交接观察者失败", exc_info=(type(error), error, error.__traceback__))

    async def close(self) -> None:
        self.registry.remove_commit_observer(self._on_commit)
        # 已发给 Backend 的配置写入仍可能回调 Gateway 校验。先让原交接结清，
        # 再取消空闲观察者，否则 Backend 排空时会等被关停占住的拓扑锁。
        async with self._handoff_lock:
            task = self._task
            self._task = None
            if task is not None:
                task.cancel()
        if task is not None:
            results = await asyncio.gather(task, return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                    raise result

    async def reconcile(self) -> None:
        """显式 owner 交接用于重试；普通状态读取不进行网络发现。"""
        # 启动恢复也会调用 controller 回调；先完成旧实例接管，才处理绑定。
        async with self._handoff_lock:
            if self._task is None:
                return
            # 初始化经过 Workspace 的原候选验证，会回到 Gateway 核包；不能持拓扑锁等待它。
            # 冻结创建 intent 在此期间保护包版本，验证后由工作区 active/pending 接替。
            async with self.registry.backend_topology_lock:
                targets = self._targets()
                observed_signatures = {key: self._signature(target) for key, target in targets.items()}
            incomplete_initializations: set[str] = set()
            for workspace_id, target in targets.items():
                if (target.plugin_creation is None or not target.desired_running
                    or (self._signatures.get(workspace_id) == self._signature(target)
                        and workspace_id not in self._pending)):
                    continue
                if target.managed and not self.registry.has_runtime(target.key):
                    self._set_state(WorkspacePluginConfigurationDTO(workspace_id=workspace_id, state="waiting"))
                    incomplete_initializations.add(workspace_id)
                    continue
                try:
                    await self._initialize_creation(target, WorkspacePluginCreation.model_validate(target.plugin_creation))
                except (httpx.HTTPError, LookupError, ValueError, RuntimeError) as error:
                    self._set_state(WorkspacePluginConfigurationDTO(
                        workspace_id=workspace_id, state="failed", error=str(error)))
                    incomplete_initializations.add(workspace_id)
                    logger.exception("新建工作区插件初始化失败: workspace_id=%s", workspace_id)
            async with self.registry.backend_topology_lock:
                targets = self._targets()
                removed = (set(self._signatures) | set(self.snapshots)
                           | {slot.binding.workspace_id for slot in self.runtime.slots.values()
                              if slot.binding.workspace_id is not None}) - targets.keys()
                for key in tuple(self._preparations):
                    if key[2] not in targets:
                        del self._preparations[key]
                for workspace_id in removed:
                    await self.runtime.apply_scope([], revision="workspace-removed", workspace_id=workspace_id)
                    if self._stop_failure(workspace_id, revision="workspace-removed"):
                        continue
                    if self.snapshots.pop(workspace_id, None) is not None and self.on_references_changed:
                        self.on_references_changed()
                    if self.states.pop(workspace_id, None) is not None:
                        self.runtime._publish()
                    self._pending.discard(workspace_id)
                signatures = {key: self._signature(target) for key, target in targets.items()}
                for workspace_id, signature in signatures.items():
                    # 等待初始化／拓扑锁时原启动可能完成；新输入留给下一次交接，不能误记为已处理。
                    if observed_signatures.get(workspace_id) != signature:
                        self._changed.set()
                        continue
                    if self._signatures.get(workspace_id) != signature or workspace_id in self._pending:
                        self._pending.discard(workspace_id)
                        if workspace_id not in incomplete_initializations:
                            await self._refresh(targets[workspace_id])
                self._signatures = {key: signature for key, signature in observed_signatures.items() if key in targets}

    async def _observe(self) -> None:
        while True:
            await self._changed.wait()
            self._changed.clear()
            await self.reconcile()

    async def _refresh(self, target: WorkspaceTarget, *, startup_generation: str | None = None) -> None:
        workspace_id = target.workspace_id
        previous = self.snapshots.get(workspace_id)
        revision = previous.revision if previous else None
        if startup_generation is None and target.managed and not target.desired_running:
            await self.runtime.apply_scope([], revision=revision or "workspace-stopped", workspace_id=workspace_id)
            if self._stop_failure(workspace_id, revision=revision):
                return
            self._set_state(WorkspacePluginConfigurationDTO(
                workspace_id=workspace_id, state="stopped", revision=revision))
            return
        try:
            snapshot = await self.read(target, startup_generation=startup_generation)
        except (httpx.RequestError, LookupError) as error:
            # owner 暂不可达不代表停用；保留已接管实例，等原提交／显式交接。
            self._set_state(WorkspacePluginConfigurationDTO(
                workspace_id=workspace_id, state="waiting", revision=revision, error=str(error)))
            logger.warning("Workspace 插件等待配置交接: workspace_id=%s error=%s", workspace_id, error)
            if startup_generation is not None:
                raise
            return
        except (httpx.HTTPStatusError, ValueError, RuntimeError) as error:
            self._set_state(WorkspacePluginConfigurationDTO(
                workspace_id=workspace_id, state="failed", revision=revision, error=str(error)))
            logger.exception("Workspace 插件配置交接失败: workspace_id=%s", workspace_id)
            if startup_generation is not None:
                raise
            return
        # 已提交期望与运行状态分开：非法包／启动失败不得修改原 enabled。
        self.snapshots[workspace_id] = snapshot
        if self.on_references_changed and (
            previous is None or previous.referenced_bindings != snapshot.referenced_bindings
        ):
            self.on_references_changed()
        try:
            await self.runtime.apply_scope(snapshot.bindings, revision=snapshot.revision, workspace_id=workspace_id,
                                           parameters=snapshot.parameters)
        except (ValueError, RuntimeError) as error:
            self._set_state(WorkspacePluginConfigurationDTO(
                workspace_id=workspace_id, state="failed", revision=snapshot.revision, error=str(error)))
            logger.exception("Workspace 插件绑定应用失败: workspace_id=%s", workspace_id)
            if startup_generation is not None:
                raise
            return
        if startup_generation is not None:
            failures = []
            for slot in self.runtime.slots.values():
                if slot.binding.workspace_id != workspace_id:
                    continue
                status = slot.describe()
                state = status["state"]
                requires_process = slot.binding.enabled and (slot.declaration is None or slot.declaration.runtime is not None)
                ready = (
                    state == "ready" and slot.process is not None
                    if requires_process
                    else state in ("stopped", "ready")
                )
                if not ready:
                    failures.append(
                        f"{slot.binding.package_id}/{slot.binding.plugin_id}: {slot.error or state}"
                    )
            if failures:
                error = "; ".join(failures)
                self._set_state(WorkspacePluginConfigurationDTO(
                    workspace_id=workspace_id, state="failed", revision=snapshot.revision, error=error))
                logger.error("Workspace 插件启动交接未就绪: workspace_id=%s error=%s", workspace_id, error)
                return
        self._set_state(WorkspacePluginConfigurationDTO(
            workspace_id=workspace_id, state="ready", revision=snapshot.revision))

    def _stop_failure(self, workspace_id: str, *, revision: str | None) -> bool:
        errors = [slot.error or slot.state for slot in self.runtime.slots.values()
                  if slot.binding.workspace_id == workspace_id]
        if errors:
            self._set_state(WorkspacePluginConfigurationDTO(workspace_id=workspace_id,
                state="failed", revision=revision, error="; ".join(errors)))
        return bool(errors)

    async def _initialize_creation(self, target: WorkspaceTarget, creation: WorkspacePluginCreation) -> None:
        """创建通知只调用原工作区 writer；失败保留冻结模板供显式重试。"""
        request_id = get_current_request_id() or creation.intent_id
        with self.registry.backend_management_routes(workspace_ids=(target.workspace_id,)) as routes:
            route, = routes
            response = await self.runtime.client.post(route.base_url + "/api/internal/service-plugins/initialize",
                json=creation.model_dump(mode="json"),
                headers={"X-Local-Token": get_gateway_local_token(), "X-Request-ID": request_id,
                         "X-BoxTeam-Workspace-Id": target.workspace_id,
                         "X-BoxTeam-Gateway-Id": self.registry.gateway_id})
            response.raise_for_status()
            result = APIResponse[bool].model_validate_json(response.content)
            if result.code != 0 or result.data is not True or result.request_id != request_id:
                raise ValueError("工作区默认插件初始化未获得原 writer 的提交回执")
        async with self.registry.backend_topology_lock:
            current = self.registry.resolve(target.key)
            snapshot = await self.read(current)
            self.snapshots[target.workspace_id] = snapshot
            self.registry.complete_plugin_creation(target.workspace_id, creation.intent_id)

    async def read(self, target: WorkspaceTarget, *, startup_generation: str | None = None) -> WorkspacePluginSnapshot:
        if target.connection_kind != "local" or target.gateway_id != self.registry.gateway_id:
            raise ValueError("工作区插件配置只能从原生 owner 交接")
        request_id = get_current_request_id() or f"workspace-plugin-handoff-{create_uuid_hex()}"
        with self.registry.backend_management_routes(workspace_ids=(target.workspace_id,),
                allow_starting=startup_generation is not None) as routes:
            if len(routes) != 1:
                raise ValueError("工作区插件交接必须有唯一原配置 owner")
            route = routes[0]
            response = await self.runtime.client.get(route.base_url + "/api/internal/service-plugins/bindings",
                headers={"X-Local-Token": get_gateway_local_token(), "X-Request-ID": request_id,
                         "X-BoxTeam-Workspace-Id": target.workspace_id,
                         "X-BoxTeam-Gateway-Id": self.registry.gateway_id})
            response.raise_for_status()
            result = APIResponse[WorkspacePluginSnapshot].model_validate_json(response.content)
            snapshot = result.data
            if (result.code != 0 or result.request_id != request_id or snapshot is None
                or snapshot.workspace_id != target.workspace_id):
                raise ValueError("工作区配置交接回执与原目标／请求不符")
            expected_generation = startup_generation or route.backend_generation
            if expected_generation is not None and snapshot.backend_generation != expected_generation:
                raise ValueError("工作区配置交接来自已失效 Backend generation")
            self.registry.confirm_backend_management_identity(route, snapshot.backend_id)
            return snapshot

    async def deliver_parameters(self, binding: PluginBinding, revision: str) -> dict[str, JsonValue]:
        """只在新实例启动时读取原 owner；不缓存或写入接管材料。"""
        assert binding.workspace_id is not None
        request_id = get_current_request_id() or f"plugin-parameters-{create_uuid_hex()}"
        with self.registry.backend_management_routes(workspace_ids=(binding.workspace_id,), allow_starting=True) as routes:
            route, = routes
            response = await self.runtime.client.post(route.base_url + "/api/internal/service-plugins/parameters",
                json=PluginParameterDeliveryRequest(binding=binding, revision=revision,
                    configuration_schema=self.runtime.declaration(binding).contributes.configuration).model_dump(mode="json"),
                headers={"X-Local-Token": get_gateway_local_token(), "X-Request-ID": request_id,
                         "X-BoxTeam-Workspace-Id": binding.workspace_id,
                         "X-BoxTeam-Gateway-Id": self.registry.gateway_id})
            if response.status_code == 409:
                try:
                    body = response.json()
                except ValueError:
                    body = None
                detail = body.get("detail") if isinstance(body, dict) else None
                if isinstance(detail, str) and detail:
                    raise ValueError(detail) from None
            response.raise_for_status()
            result = APIResponse[PluginParameterDelivery].model_validate_json(response.content)
            if result.code != 0 or result.request_id != request_id or result.data is None:
                raise ValueError("插件私有参数交付未获得原配置 owner 回执")
            return result.data.values.get_secret_value()[binding.package_id][binding.plugin_id]

    def configured_bindings(self) -> list[PluginBinding]:
        return [binding for snapshot in self.snapshots.values() for binding in snapshot.bindings]

    def referenced_bindings(self) -> list[PluginBinding]:
        return [binding for snapshot in self.snapshots.values() for binding in snapshot.referenced_bindings]

    async def read_references(self) -> list[PluginBinding]:
        """显式卸载前读取当前引用；普通业务请求不审计配置。调用方持拓扑锁。"""
        for workspace_id, target in self._targets().items():
            if target.managed and not target.desired_running:
                if workspace_id not in self.snapshots:
                    raise ValueError(f"工作区安装引用尚未交接，不能卸载: {workspace_id}")
                continue
            # 当前 active 或 pending 在上次通知之后仍可能变化，不能凭缓存删除版本。
            try:
                self.snapshots[workspace_id] = await self.read(target)
            except httpx.HTTPError as error:
                raise RuntimeError(
                    f"卸载前读取工作区插件引用失败: workspace_id={workspace_id}, error={type(error).__name__}"
                ) from error
        return self.referenced_bindings()
