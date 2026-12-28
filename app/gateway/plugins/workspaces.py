"""从原 Workspace 配置 owner 交接已提交绑定；只保留当前运行投影。"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterator
from contextlib import ExitStack, contextmanager
from typing import TypeVar

import httpx
from backyard_plugin_sdk.request_context import get_current_request_id
from pydantic import JsonValue

from app.core.gateway_credentials import get_gateway_local_token
from app.core.identifier import create_uuid_hex
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from app.gateway.registry.routes import BackendManagementRoute
from app.gateway.runtime.managed_backend import ManagedBackendUnavailableError
from app.gateway.runtime.service_plugins.runtime import GatewayPluginRuntime
from app.schemas.gateway.plugin_installation import PluginCleanupVersion
from app.schemas.gateway.plugin_private_inputs import (
    PluginParameterDelivery,
    PluginParameterDeliveryRequest,
)
from app.schemas.gateway.service_plugin import (
    PluginBinding,
    PluginSlotStatusDTO,
    RestartPluginRequest,
    WorkspacePluginConfigurationDTO,
)
from app.schemas.gateway.service_plugin_workspace import (
    WorkspacePluginApplyIdentity,
    WorkspacePluginApplyReceipt,
    WorkspacePluginCandidateApply,
    WorkspacePluginCreation,
    WorkspacePluginOwnerIdentity,
    WorkspacePluginPackageReferences,
    WorkspacePluginPrepareApproval,
    WorkspacePluginRecoveryReceipt,
    WorkspacePluginSnapshot,
)
from app.schemas.internal_v2.common import APIResponse
from app.services.infrastructure.config.workspace_plugins import (
    gateway_workspace_bindings,
)

logger = logging.getLogger(__name__)
_OwnerReceipt = TypeVar("_OwnerReceipt", bound=WorkspacePluginOwnerIdentity)


class WorkspacePluginPrepareUnknown(RuntimeError):
    """已越过准备提交边界，调用方只能读取同一次的实际回执。"""


class WorkspacePluginBindings:
    """沿 registry 提交触发交接；无轮询、持久 enabled 副本或隐式启动。"""

    def __init__(self, registry: GatewayWorkspaceRegistry, runtime: GatewayPluginRuntime) -> None:
        self.registry, self.runtime = registry, runtime
        self.runtime.workspace_parameters = self.deliver_parameters
        self.snapshots: dict[str, WorkspacePluginSnapshot] = {}
        self._external_snapshot_routes: dict[str, tuple[str, str]] = {}
        self.states: dict[str, WorkspacePluginConfigurationDTO] = {}
        self.on_references_changed: Callable[[], None] | None = None
        self._signatures: dict[str, tuple[object, ...]] = {}
        self._changed = asyncio.Event()
        self._handoff_lock = asyncio.Lock()
        self._startup_handoffs: set[asyncio.Event] = set()
        self._preparations: dict[
            tuple[str, str, str | None], tuple[WorkspacePluginApplyIdentity, WorkspacePluginApplyReceipt | None]
        ] = {}
        self._pending: set[str] = set()
        self._task: asyncio.Task[None] | None = None
        self._closed = False

    def _targets(self) -> dict[str, WorkspaceTarget]:
        return {target.workspace_id: target for target in self.registry.targets()
                if target.gateway_id == self.registry.gateway_id and target.connection_kind == "local"}

    def _signature(self, target: WorkspaceTarget) -> tuple[object, ...]:
        owner = self.registry.backend_owner(target.key)
        return (target.target_generation, target.backend_url, target.desired_running, target.connection_error,
                owner.contract.generation if owner else None,
                owner.process.pid if owner and owner.process else None, owner.error if owner else None)

    def _on_commit(self) -> None:
        if {key: self._signature(target) for key, target in self._targets().items()} != self._signatures:
            self._changed.set()

    def _set_state(self, state: WorkspacePluginConfigurationDTO) -> None:
        if self.states.get(state.workspace_id) != state:
            self.states[state.workspace_id] = state
            self.runtime._publish()

    def host_plugin_statuses(self) -> list[PluginSlotStatusDTO]:
        slots: list[PluginSlotStatusDTO] = []
        for workspace_id, target in self._targets().items():
            snapshot = self.snapshots.get(workspace_id)
            state = self.states.get(workspace_id)
            if snapshot is None or state is None or state.state == "stopped" or target.connection_error is not None:
                continue
            owner = self.registry.backend_owner(target.key)
            if owner is not None:
                current = target.desired_running and owner.contract.generation == snapshot.backend_generation
            else:
                current = (not target.managed and target.backend_id == snapshot.backend_id
                           and self._external_snapshot_routes.get(workspace_id) == (target.target_generation, target.backend_url))
            if current:
                slots.extend(snapshot.host_plugins)
        return slots

    def request_refresh(self, workspace_id: str) -> WorkspacePluginConfigurationDTO:
        self._require_accepting_handoffs()
        target = self.registry.resolve((self.registry.gateway_id, workspace_id))
        if target.connection_kind != "local":
            raise ValueError("配置通知必须属于原生工作区")
        self._pending.add(workspace_id)
        self._changed.set()
        state = self.states.get(workspace_id) or WorkspacePluginConfigurationDTO(workspace_id=workspace_id, state="waiting")
        self._set_state(state)
        return state

    async def refresh_startup(self, workspace_id: str, backend_generation: str) -> WorkspacePluginConfigurationDTO:
        """原 Backend 开放内部入口后交接；不等待它尚未就绪的 MCP 业务。"""
        self._require_accepting_handoffs()
        target = self.registry.resolve((self.registry.gateway_id, workspace_id))
        if target.connection_kind != "local" or not backend_generation:
            raise ValueError("启动交接必须指定原生 Backend generation")
        # Backend 启动可持有拓扑锁。等待已接受的交接退出，但不参与观察者的加锁顺序。
        settled = asyncio.Event()
        self._startup_handoffs.add(settled)
        try:
            await self._refresh(target, startup_generation=backend_generation)
            return self.states[workspace_id]
        finally:
            self._startup_handoffs.remove(settled)
            settled.set()

    def _require_accepting_handoffs(self) -> None:
        if self._closed:
            raise RuntimeError("Workspace 插件交接服务正在关闭")

    def candidate_receipt(self, operation: WorkspacePluginApplyIdentity) -> WorkspacePluginApplyReceipt | None:
        result = self._preparations.get(self.runtime.key(operation.binding))
        return result[1] if result is not None and result[0] == operation else None

    async def apply_candidate(self, candidate: WorkspacePluginCandidateApply) -> WorkspacePluginApplyReceipt | None:
        """串行交接；每个绑定只保留最近一次原配置准备结果。"""
        operation = candidate.operation
        binding = operation.binding
        if binding.workspace_id is None:
            raise ValueError("插件参数候选缺少原生 Workspace 身份")
        key = self.runtime.key(binding)
        async with self._handoff_lock:
            original = self._preparations.get(key)
            if original is not None and original[0] == operation:
                return original[1]
            self._require_accepting_handoffs()
            if not binding.enabled:
                raise ValueError("插件候选必须是已开启的精确绑定")
            delivered = candidate.delivery.values.get_secret_value()
            async with self.registry.backend_topology_lock:
                self.runtime.validate_bindings(
                    [binding], workspace_id=binding.workspace_id, parameters=candidate.parameters, delivered=delivered,
                )
                await self._authorize_preparation(binding.workspace_id, candidate)
            self._preparations[key] = (operation, None)
            # 这里以后的异常不能报告为无副作用拒绝。
            try:
                status = await self.runtime.apply_binding(
                    binding, revision=operation.candidate_revision,
                    parameters=candidate.parameters.get(binding.package_id, {}).get(binding.plugin_id, {}),
                    delivered_parameters=delivered.get(binding.package_id, {}).get(binding.plugin_id, {}),
                )
                receipt = WorkspacePluginApplyReceipt(operation=operation, status=PluginSlotStatusDTO.model_validate(status))
            except (OSError, LookupError, ValueError, RuntimeError, httpx.HTTPError) as error:
                raise WorkspacePluginPrepareUnknown("插件候选在运行准备期间异常，实际结果待核实") from error
            self._preparations[key] = (operation, receipt)
            return receipt

    async def _authorize_preparation(self, workspace_id: str, candidate: WorkspacePluginCandidateApply) -> None:
        request_id = get_current_request_id() or f"config-{candidate.operation.candidate_id}"
        with self.registry.backend_management_routes(workspace_ids=(workspace_id,)) as routes:
            route, = routes
            response = await self.runtime.client.post(
                route.base_url + "/api/internal/service-plugins/authorize-preparation",
                json={"operation": candidate.operation.model_dump(mode="json"),
                      "fencing_token": candidate.fencing_token.get_secret_value()},
                headers={"X-Local-Token": get_gateway_local_token(), "X-Request-ID": request_id,
                         "X-Backyard-Workspace-Id": workspace_id, "X-Backyard-Gateway-Id": self.registry.gateway_id},
            )
            if response.status_code == 409:
                raise ValueError(str(response.json()["detail"]))
            response.raise_for_status()
            result = APIResponse[WorkspacePluginPrepareApproval].model_validate_json(response.content)
            if result.data is not None and result.data.operation != candidate.operation:
                raise ValueError("插件候选准备准入与原尝试不符")
            self._confirm_owner_receipt(route, result, workspace_id=workspace_id, request_id=request_id)

    def start(self) -> None:
        self._require_accepting_handoffs()
        self.registry.add_commit_observer(self._on_commit)
        self._task = asyncio.create_task(self._observe(), name="workspace-plugin-bindings")
        self._task.add_done_callback(self._report_failure)
        self._changed.set()

    @staticmethod
    def _report_failure(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("Workspace 插件交接观察者失败", exc_info=(type(error), error, error.__traceback__))

    async def close(self) -> None:
        self._closed = True
        self.registry.remove_commit_observer(self._on_commit)
        # 已发给 Backend 的配置写入仍可能回调 Gateway 校验。先让原交接结清，
        # 再取消空闲观察者，否则 Backend 排空时会等被关停占住的拓扑锁。
        async with self._handoff_lock:
            task, self._task = self._task, None
            if task is not None:
                task.cancel()
        await asyncio.gather(*(settled.wait() for settled in self._startup_handoffs))
        if task is not None:
            results = await asyncio.gather(task, return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                    raise result

    async def reconcile(self) -> None:
        """显式 owner 交接用于重试；普通状态读取不进行网络发现。"""
        # 启动恢复也会调用 controller 回调；先完成旧实例接管，才处理绑定。
        async with self._handoff_lock:
            if self._closed or self._task is None:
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
                removed = (set(self._signatures) | set(self.snapshots) | self.runtime.workspace_scopes()) - targets.keys()
                for key in tuple(self._preparations):
                    if key[2] not in targets:
                        del self._preparations[key]
                for workspace_id in removed:
                    results = await self.runtime.apply_scope([], revision="workspace-removed", workspace_id=workspace_id)
                    if self._publish_scope_failure(workspace_id, results, revision="workspace-removed"):
                        continue
                    if self.snapshots.pop(workspace_id, None) is not None and self.on_references_changed:
                        self.on_references_changed()
                    self._external_snapshot_routes.pop(workspace_id, None)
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
            results = await self.runtime.apply_scope([], revision=revision or "workspace-stopped", workspace_id=workspace_id)
            if self._publish_scope_failure(workspace_id, results, revision=revision):
                return
            self._set_state(WorkspacePluginConfigurationDTO(
                workspace_id=workspace_id, state="stopped", revision=revision))
            return
        try:
            snapshot = await self.read(target, startup_generation=startup_generation)
        except (httpx.RequestError, LookupError, ManagedBackendUnavailableError) as error:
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
        if self.registry.backend_owner(target.key) is None and not target.managed:
            self._external_snapshot_routes[workspace_id] = target.target_generation, target.backend_url
        else:
            self._external_snapshot_routes.pop(workspace_id, None)
        if snapshot.host_plugins != (previous.host_plugins if previous is not None else []):
            self.runtime._publish()
        if self.on_references_changed and (
            previous is None or previous.referenced_bindings != snapshot.referenced_bindings
        ):
            self.on_references_changed()
        bindings = gateway_workspace_bindings(snapshot.bindings)
        current_state = self.states.get(workspace_id)
        if (startup_generation is None and previous is not None
                and (previous.backend_id, previous.backend_generation) == (snapshot.backend_id, snapshot.backend_generation)
                and current_state is not None and current_state.state in {"ready", "failed"}
                and previous.parameters == snapshot.parameters and gateway_workspace_bindings(previous.bindings) == bindings):
            self._set_state(current_state.model_copy(update={"revision": snapshot.revision}))
            return
        try:
            results = await self.runtime.apply_scope(bindings, revision=snapshot.revision, workspace_id=workspace_id,
                                                     parameters=snapshot.parameters)
        except (ValueError, RuntimeError) as error:
            self._set_state(WorkspacePluginConfigurationDTO(
                workspace_id=workspace_id, state="failed", revision=snapshot.revision, error=str(error)))
            logger.exception("Workspace 插件绑定应用失败: workspace_id=%s", workspace_id)
            if startup_generation is not None:
                raise
            return
        if self._publish_scope_failure(workspace_id, results, revision=snapshot.revision):
            return
        self._set_state(WorkspacePluginConfigurationDTO(
            workspace_id=workspace_id, state="ready", revision=snapshot.revision))

    def _publish_scope_failure(self, workspace_id: str, results: list[PluginSlotStatusDTO], *, revision: str | None) -> bool:
        errors = [f"{result.binding.package_id}/{result.binding.plugin_id}: {result.error or result.state}"
                  for result in results if result.state == "failed"]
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
                         "X-Backyard-Workspace-Id": target.workspace_id,
                         "X-Backyard-Gateway-Id": self.registry.gateway_id})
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
                         "X-Backyard-Workspace-Id": target.workspace_id,
                         "X-Backyard-Gateway-Id": self.registry.gateway_id})
            response.raise_for_status()
            result = APIResponse[WorkspacePluginSnapshot].model_validate_json(response.content)
            return self._confirm_owner_receipt(route, result, workspace_id=target.workspace_id,
                                               request_id=request_id, startup_generation=startup_generation)

    def _confirm_owner_receipt(
        self, route: BackendManagementRoute, result: APIResponse[_OwnerReceipt], *,
        workspace_id: str, request_id: str, startup_generation: str | None = None,
    ) -> _OwnerReceipt:
        receipt = result.data
        if (result.code != 0 or result.request_id != request_id or receipt is None
                or receipt.workspace_id != workspace_id):
            raise ValueError("工作区插件配置回执与原目标／请求不符")
        expected_generation = startup_generation or route.backend_generation
        if expected_generation is not None and receipt.backend_generation != expected_generation:
            raise ValueError("工作区插件配置回执来自已失效 Backend generation")
        self.registry.confirm_backend_management_identity(route, receipt.backend_id)
        return receipt

    async def recover_host_plugin(self, payload: RestartPluginRequest, request_id: str) -> PluginSlotStatusDTO:
        workspace_id = payload.workspace_id
        if workspace_id is None:
            raise ValueError("进程内插件恢复缺少 Workspace 身份")
        with self.registry.backend_management_routes(workspace_ids=(workspace_id,)) as routes:
            route, = routes
            response = await self.runtime.client.post(
                route.base_url + "/api/internal/service-plugins/recover",
                json=payload.model_dump(mode="json", exclude={"gateway_connection_id"}),
                headers={"X-Local-Token": get_gateway_local_token(), "X-Request-ID": request_id,
                         "X-Backyard-Workspace-Id": workspace_id, "X-Backyard-Gateway-Id": self.registry.gateway_id},
            )
            if response.status_code == 409:
                raise ValueError(str(response.json()["detail"]))
            response.raise_for_status()
            result = APIResponse[WorkspacePluginRecoveryReceipt].model_validate_json(response.content)
            status = self._confirm_owner_receipt(route, result, workspace_id=workspace_id, request_id=request_id).status
            if (status.gateway_id, status.binding.workspace_id, status.binding.package_id,
                    status.binding.plugin_id, status.binding.package_version) != (
                    payload.gateway_id, workspace_id, payload.package_id, payload.plugin_id, payload.package_version):
                raise ValueError("Workspace 插件恢复回执归属不符")
        return status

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
                         "X-Backyard-Workspace-Id": binding.workspace_id,
                         "X-Backyard-Gateway-Id": self.registry.gateway_id})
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

    async def read_references(self, versions: list[PluginCleanupVersion]) -> dict[tuple[str, str], list[str]]:
        with self.reference_query(versions) as query:
            return await query()

    @contextmanager
    def reference_query(self, versions: list[PluginCleanupVersion]) -> Iterator[
        Callable[[], Awaitable[dict[tuple[str, str], list[str]]]]
    ]:
        """拓扑锁内冻结本批路由，准备和提交共用原引用，任一阶段退出均归还。"""
        targets = self._targets()
        signatures = {key: self._signature(target) for key, target in targets.items()}
        with ExitStack() as stack:
            routes: dict[str, BackendManagementRoute] = {}
            for key, target in targets.items():
                if not target.managed or target.desired_running:
                    route, = stack.enter_context(self.registry.backend_management_routes(workspace_ids=(key,)))
                    routes[key] = route

            def check_targets() -> None:
                if signatures != {key: self._signature(target) for key, target in self._targets().items()} or any(
                    lease.invalidated.is_set() for route in routes.values() for lease in route.leases
                ):
                    raise LookupError("插件引用查询期间工作区或 Backend 已换代，请重新预览")

            async def query() -> dict[tuple[str, str], list[str]]:
                check_targets()
                result = await self._query_references(versions, targets, routes)
                check_targets()
                return result

            yield query

    async def _query_references(
        self, versions: list[PluginCleanupVersion], targets: dict[str, WorkspaceTarget],
        routes: dict[str, BackendManagementRoute],
    ) -> dict[tuple[str, str], list[str]]:
        requested = {(item.package_id, item.package_version) for item in versions}
        references: dict[tuple[str, str], list[str]] = defaultdict(list)
        request_id = get_current_request_id() or f"workspace-plugin-references-{create_uuid_hex()}"
        payload = [item.model_dump(mode="json") for item in versions]
        for workspace_id, target in targets.items():
            if target.managed and not target.desired_running:
                snapshot = self.snapshots.get(workspace_id)
                known = set()
                for binding in snapshot.referenced_bindings if snapshot is not None else ():
                    key = binding.package_id, binding.package_version
                    if key in requested:
                        known.add(key)
                        references[key].append(f"workspace-configuration:{workspace_id}:{binding.plugin_id}")
                # 运行交接之后仍可保存 pending；旧快照只能证明其中已有的引用。
                for key in requested - known:
                    references[key].append(f"references-unavailable:workspace-stopped:{workspace_id}")
                continue
            try:
                route = routes[workspace_id]
                response = await self.runtime.client.post(
                    route.base_url + "/api/internal/service-plugins/package-references", json=payload,
                    headers={"X-Local-Token": get_gateway_local_token(), "X-Request-ID": request_id,
                             "X-Backyard-Workspace-Id": workspace_id, "X-Backyard-Gateway-Id": self.registry.gateway_id},
                )
                response.raise_for_status()
                result = APIResponse[WorkspacePluginPackageReferences].model_validate_json(response.content)
                receipt = self._confirm_owner_receipt(route, result, workspace_id=workspace_id, request_id=request_id)
                for item in receipt.references:
                    key = item.package_id, item.package_version
                    if key not in requested:
                        raise ValueError("工作区返回了本次未查询的包版本")
                    source = f"workspace-configuration:{workspace_id}:{item.plugin_id}"
                    if item.candidate_id is not None:
                        source += f":candidate:{item.candidate_id}"
                    references[key].append(source)
            except (httpx.HTTPError, LookupError, OSError, RuntimeError, ValueError) as error:
                raise RuntimeError(
                    f"读取工作区插件引用失败: workspace_id={workspace_id}, error={type(error).__name__}, {error}"
                ) from error
        return references
