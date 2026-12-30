"""Workspace 所属插件配置影响、私有参数和候选的 Gateway 交接。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, cast

import httpx
from backyard_plugin_sdk.request_context import get_current_request_id

from app.core.identifier import create_uuid_hex
from app.core.shielded_cleanup import run_sync_shielded
from app.core.workspace_identity import read_workspace_id
from app.schemas.gateway.plugin_private_inputs import WorkspacePluginSchemas
from app.schemas.gateway.service_plugin import PluginBinding
from app.schemas.gateway.service_plugin_workspace import (
    WorkspacePluginApplyIdentity,
    WorkspacePluginApplyReceipt,
    WorkspacePluginPrepareAuthorization,
)
from app.schemas.internal_v2.common import APIResponse
from app.services.infrastructure.config import ConfigSnapshot
from app.services.infrastructure.config.contracts import ConfigPublication
from app.services.infrastructure.config.plugin_private_inputs import (
    PluginPrivateInputStore,
    has_parameter_references,
    private_input_references,
)
from app.services.infrastructure.config.state import ConfigConflictError
from app.services.infrastructure.config.workspace_plugins import (
    gateway_workspace_bindings,
    verified_workspace_plugin_entrypoint,
    workspace_host_binding_for,
    workspace_plugin_bindings_for_root,
)
from app.services.infrastructure.gateway_client_common import GatewayCall
from app.services.infrastructure.mcp.config import mcp_plugin_bindings
from configs.plugin_parameters import PluginParameters, plugin_parameters

if TYPE_CHECKING:
    from app.services.infrastructure.config_service import ConfigService
    from app.services.infrastructure.workspace_state_store import WorkspaceStateStore


class ConfigWorkspacePluginsMixin:
    if TYPE_CHECKING:
        _workspace_root: Path | None
        _workspace_state_store: WorkspaceStateStore | None
        _CONFIG_DOMAIN: str
        _mcp_plugin_preparation: tuple[asyncio.Task[ConfigPublication], tuple[PluginBinding, ...]] | None

    @property
    def workspace_plugin_handoff_pending(self) -> bool:
        """候选占用实际槽位时，旧配置不能驱动该槽位重新休眠或切版。"""
        return self._mcp_plugin_preparation is not None

    async def _prepare_workspace_plugin_candidates(
        self, *, previous: ConfigSnapshot, candidate: ConfigSnapshot, candidate_id: str,
        gateway_id: str | None, apply_id: str, attempt_id: str, fencing_token: str | None,
        record: Callable[[dict[str, object]], None], prepare: Callable[[], Awaitable[ConfigPublication]],
    ) -> ConfigPublication:
        """只把实际变更的 MCP 插件纳入可撤销准备。"""
        previous_config, candidate_config = previous.to_dict(), candidate.to_dict()
        bindings = workspace_plugin_bindings_for_root(candidate_config, workspace_root=self._workspace_root)
        dependencies = mcp_plugin_bindings(candidate_config, workspace_root=self._workspace_root, bindings=bindings)
        if not dependencies:
            return await prepare()
        old_by_key = {
            (item.package_id, item.plugin_id): item
            for item in mcp_plugin_bindings(previous_config, workspace_root=self._workspace_root)
        }
        old_parameters, new_parameters = plugin_parameters(previous_config), plugin_parameters(candidate_config)
        changed = []
        for binding in dependencies:
            package, plugin = binding.package_id, binding.plugin_id
            original = old_by_key.get((package, plugin))
            parameters = new_parameters.get(package, {}).get(plugin, {})
            if (original is not None and original.same_execution(binding)
                    and old_parameters.get(package, {}).get(plugin, {}) == parameters):
                continue
            changed.append((binding, parameters))
        if not changed:
            return await prepare()
        if fencing_token is None:
            raise ConfigConflictError("插件参数替换需要原配置应用权")

        async def prepare_changed() -> ConfigPublication:
            for binding, parameters in changed:
                operation = WorkspacePluginApplyIdentity(
                    apply_id=apply_id, attempt_id=attempt_id, candidate_id=candidate_id,
                    candidate_revision=candidate.revision, binding=binding,
                )
                await self._apply_gateway_workspace_plugin_candidate(
                    operation=operation, fencing_token=fencing_token,
                    parameters={binding.package_id: {binding.plugin_id: parameters}}, gateway_id=gateway_id, record=record,
                )
            return await prepare()

        task = asyncio.create_task(prepare_changed(), name="workspace-mcp-plugin-candidate")
        self._mcp_plugin_preparation = (task, tuple(binding for binding, _ in changed))
        try:
            return await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and not current.cancelling():
                raise ConfigConflictError("MCP 插件候选已被关闭操作撤销") from None
            raise
        finally:
            self._mcp_plugin_preparation = None

    def authorize_workspace_plugin_preparation(self, authority: WorkspacePluginPrepareAuthorization) -> None:
        store = self._workspace_state_store
        if store is None:
            raise ConfigConflictError("插件候选准备需要原配置存储")
        operation = authority.operation
        effects = store.read_authorized_apply_effects(
            config_domain=self._CONFIG_DOMAIN, apply_id=operation.apply_id,
            candidate_id=operation.candidate_id, attempt_id=operation.attempt_id,
            fencing_token=authority.fencing_token.get_secret_value(),
        )
        identity = operation.model_dump(mode="json")
        latest = next((effect for effect in reversed(effects)
                       if effect.get("resource") == "workspace-plugin-runtime"
                       and effect.get("operation") == identity), None)
        if latest is None or latest.get("action") != "candidate-start-intent":
            raise ConfigConflictError("插件候选没有待执行的原准备意图")

    def _cancel_disabled_plugin_preparation(self, candidate: ConfigSnapshot) -> None:
        """关闭只撤销涉及该绑定的未发布准备，结算仍走原 reload／journal。"""
        preparing = self._mcp_plugin_preparation
        if preparing is None:
            return
        task, bindings = preparing
        enabled = {(binding.package_id, binding.plugin_id, binding.workspace_id)
            for binding in workspace_plugin_bindings_for_root(candidate.to_dict(), workspace_root=self._workspace_root)
            if binding.enabled}
        if any((binding.package_id, binding.plugin_id, binding.workspace_id) not in enabled for binding in bindings):
            task.cancel()

    def _remove_released_plugin_private_inputs(self, candidates: object) -> None:
        candidate_references = private_input_references(candidates)
        if not candidate_references:
            return
        if self._workspace_root is None or self._workspace_state_store is None:
            return
        workspace_id = read_workspace_id(self._workspace_root)
        references = tuple(reference for reference in candidate_references
                           if reference.workspace_id == workspace_id)
        if not references:
            return
        layers: dict[str, dict[str, object]] = {}
        self._read_effective_config(mode="candidate", source_payloads=layers)
        active = self._workspace_state_store.get_active_config_snapshot(self._CONFIG_DOMAIN)
        pending = self._workspace_state_store.list_pending_config_candidates(config_domain=self._CONFIG_DOMAIN)
        retained_values: list[object] = list(layers.values())
        if active is not None:
            retained_values.append(active.payload)
        retained_values.extend(record.payload for record in pending)
        retained = tuple(reference for value in retained_values for reference in private_input_references(value))
        for gateway_id in {ref.gateway_id for ref in references}:
            store = PluginPrivateInputStore.workspace(cast("ConfigService", self), gateway_id=gateway_id, workspace_id=workspace_id)
            store.remove_unreferenced(candidates=references, retained=retained)

    async def get_workspace_plugin_schemas(self, bindings: list[PluginBinding], *,
                                           gateway_id: str | None = None) -> WorkspacePluginSchemas:
        service = cast("ConfigService", self)
        workspace_id = bindings[0].workspace_id
        if not workspace_id or any(binding.workspace_id != workspace_id for binding in bindings):
            raise ConfigConflictError("插件参数声明缺少唯一工作区归属")
        request_id = get_current_request_id() or f"plugin-schemas-{create_uuid_hex()}"
        response, _ = await service.gateway_requests.request(
            GatewayCall.QUERY, f"/api/internal/service-plugins/workspaces/{workspace_id}/schemas",
            json_body=[binding.model_dump(mode="json") for binding in bindings], request_id=request_id,
        )
        if response.status_code == 409:
            raise ConfigConflictError("Gateway 拒绝确切版本的插件参数声明")
        response.raise_for_status()
        result = APIResponse[WorkspacePluginSchemas].model_validate_json(response.content)
        data = result.data
        if (result.code != 0 or result.request_id != request_id or data is None
            or data.workspace_id != workspace_id or [plugin.binding for plugin in data.plugins] != bindings
            or (gateway_id is not None and data.gateway_id != gateway_id)):
            raise ConfigConflictError("插件参数声明回执与原生目标或确切绑定不一致")
        return data

    async def _validate_gateway_workspace_plugin_bindings(
        self,
        *,
        previous: ConfigSnapshot,
        candidate: ConfigSnapshot,
        candidate_id: str,
        gateway_id: str | None = None,
    ) -> None:
        previous_bindings = workspace_plugin_bindings_for_root(
            previous.to_dict(), workspace_root=self._workspace_root,
        )
        bindings = workspace_plugin_bindings_for_root(
            candidate.to_dict(), workspace_root=self._workspace_root,
        )
        parameters = plugin_parameters(candidate.to_dict())
        host_binding = workspace_host_binding_for(bindings)
        old_host_binding = workspace_host_binding_for(previous_bindings)
        if old_host_binding is not None and host_binding is None:
            raise ConfigConflictError("团队插件随应用发行，可停用但不可解绑")
        if host_binding is not None:
            if parameters.get(host_binding.package_id, {}).get(host_binding.plugin_id):
                raise ConfigConflictError("团队插件不接收独立插件参数")
            if host_binding != old_host_binding and (host_binding.enabled or old_host_binding is None):
                await asyncio.to_thread(verified_workspace_plugin_entrypoint, host_binding)
        bindings = gateway_workspace_bindings(bindings)
        previous_bindings = gateway_workspace_bindings(previous_bindings)
        previous_parameters = plugin_parameters(previous.to_dict())
        if not bindings or (bindings == previous_bindings and all(
            parameters.get(binding.package_id, {}).get(binding.plugin_id, {}) ==
            previous_parameters.get(binding.package_id, {}).get(binding.plugin_id, {})
            for binding in bindings
        )):
            return
        if self._workspace_state_store is None:
            raise ConfigConflictError(
                "Workspace 插件候选校验需要已绑定的配置存储 owner"
            )
        workspace_id = bindings[0].workspace_id
        if not workspace_id or any(
            binding.workspace_id != workspace_id for binding in bindings
        ):
            raise ConfigConflictError("Workspace 插件绑定缺少唯一真实 workspace_id")

        service = cast("ConfigService", self)
        if self._workspace_root is None:
            raise ConfigConflictError("Workspace 插件私有参数缺少工作区配置 owner")
        selected: PluginParameters = {}
        for binding in bindings:
            selected.setdefault(binding.package_id, {})[binding.plugin_id] = parameters.get(
                binding.package_id, {}).get(binding.plugin_id, {})
        deadline = service.gateway_requests.deadline()
        async with asyncio.timeout_at(deadline):
            resolved = await self._resolve_workspace_plugin_parameters(bindings, selected, gateway_id)
        request_id = get_current_request_id() or f"config-{candidate_id}"
        response, _ = await service.gateway_requests.request(
            GatewayCall.QUERY, f"/api/internal/service-plugins/workspaces/{workspace_id}/validate",
            json_body={"bindings": [binding.model_dump(mode="json") for binding in bindings],
                       "parameters": selected, "delivery": {"values": resolved}},
            request_id=request_id, deadline=deadline,
        )
        if response.status_code == 409:
            raise ConfigConflictError(
                f"Gateway 拒绝 Workspace 插件绑定 candidate (HTTP 409): {response.json()['detail']}"
            )
        response.raise_for_status()
        result = APIResponse[bool].model_validate_json(response.content)
        if (
            result.code != 0
            or result.request_id != request_id
            or result.data is not True
        ):
            raise ConfigConflictError(
                "Gateway Workspace 插件绑定校验回执无效或拒绝 candidate"
            )

    async def _resolve_workspace_plugin_parameters(
        self, bindings: list[PluginBinding], selected: PluginParameters, gateway_id: str | None,
    ) -> PluginParameters:
        if not has_parameter_references(selected):
            return selected
        if self._workspace_root is None:
            raise ConfigConflictError("Workspace 插件私有参数缺少原配置 owner")
        declarations = await self.get_workspace_plugin_schemas(bindings, gateway_id=gateway_id)
        store = PluginPrivateInputStore.workspace(
            cast("ConfigService", self),
            gateway_id=declarations.gateway_id, workspace_id=declarations.workspace_id,
        )
        resolved: PluginParameters = {}
        try:
            for declaration in declarations.plugins:
                binding = declaration.binding
                resolved.setdefault(binding.package_id, {})[binding.plugin_id] = await run_sync_shielded(
                    store.resolve, selected[binding.package_id][binding.plugin_id], package_id=binding.package_id,
                    plugin_id=binding.plugin_id, package_version=binding.package_version, schema=declaration.configuration_schema,
                )
        except ValueError as error:
            raise ConfigConflictError(str(error)) from error
        return resolved

    @staticmethod
    def _plugin_candidate_receipt(
        response: httpx.Response, *, operation: WorkspacePluginApplyIdentity, request_id: str, gateway_id: str | None,
    ) -> WorkspacePluginApplyReceipt:
        response.raise_for_status()
        result = APIResponse[WorkspacePluginApplyReceipt].model_validate_json(response.content)
        data = result.data
        if (result.code != 0 or response.headers.get("X-Request-ID") != request_id
                or result.request_id != request_id or data is None or data.operation != operation or data.status.binding != operation.binding
                or data.status.revision != operation.candidate_revision
                or (gateway_id is not None and data.status.gateway_id != gateway_id)):
            raise ConfigConflictError("Gateway 返回的插件候选回执与原 apply、绑定或目标不一致")
        return data

    @staticmethod
    def _plugin_preparation_outcome(receipt: WorkspacePluginApplyReceipt) -> dict[str, object]:
        status = receipt.status
        ready = status.state == "ready" and status.instance is not None and status.error is None
        return {
            "action": "candidate-ready" if ready else "candidate-failed",
            "gateway_id": status.gateway_id,
            "instance_id": status.instance.instance_id if status.instance is not None else None,
            "state": status.state,
        }

    async def _read_gateway_plugin_preparation(
        self, *, operation: WorkspacePluginApplyIdentity, gateway_id: str | None,
        request_id: str, deadline: float | None = None,
    ) -> WorkspacePluginApplyReceipt | None:
        response, _ = await cast("ConfigService", self).gateway_requests.request(
            GatewayCall.QUERY_RECEIPT,
            f"/api/internal/service-plugins/workspaces/{operation.binding.workspace_id}/candidate-receipt",
            json_body=operation.model_dump(mode="json"), request_id=request_id, deadline=deadline,
        )
        if response.status_code == 404 and response.headers.get("X-Request-ID") == request_id:
            return None
        return self._plugin_candidate_receipt(
            response, operation=operation, gateway_id=gateway_id, request_id=request_id,
        )

    async def _apply_gateway_workspace_plugin_candidate(
        self, *, operation: WorkspacePluginApplyIdentity, fencing_token: str, parameters: PluginParameters,
        gateway_id: str | None, record: Callable[[dict[str, object]], None],
    ) -> None:
        binding = operation.binding
        workspace_id = binding.workspace_id
        if workspace_id is None or self._workspace_root is None:
            raise ConfigConflictError("插件参数替换缺少真实 Workspace owner")
        requests = cast("ConfigService", self).gateway_requests
        deadline = requests.deadline()
        await self._recover_workspace_plugin_preparations(binding=binding, deadline=deadline)
        async with asyncio.timeout_at(deadline):
            resolved = await self._resolve_workspace_plugin_parameters([binding], parameters, gateway_id)
        request_id = get_current_request_id() or f"config-{operation.candidate_id}"
        identity = {"resource": "workspace-plugin-runtime", "operation": operation.model_dump(mode="json"),
                    "gateway_id": gateway_id, "request_id": request_id}
        record({**identity, "action": "candidate-start-intent"})
        try:
            response, _ = await requests.request(
                GatewayCall.WRITE, f"/api/internal/service-plugins/workspaces/{workspace_id}/apply-candidate",
                json_body={"operation": identity["operation"], "fencing_token": fencing_token,
                           "parameters": parameters, "delivery": {"values": resolved}},
                request_id=request_id, deadline=deadline,
            )
        except httpx.TransportError as error:
            receipt = await self._read_gateway_plugin_preparation(
                operation=operation, gateway_id=gateway_id, request_id=request_id, deadline=deadline,
            )
            if receipt is None:
                raise ConfigConflictError(f"插件候选准备结果待核实: apply_id={operation.apply_id}") from error
        else:
            if response.status_code == 409 and response.headers.get("X-Request-ID") == request_id:
                body = response.json()
                detail = body.get("detail") if isinstance(body, dict) else None
                if (isinstance(detail, dict) and detail.get("code") == "workspace_plugin_candidate_rejected"
                        and detail.get("operation") == identity["operation"] and isinstance(detail.get("message"), str)):
                    record({**identity, "action": "candidate-rejected"})
                    raise ConfigConflictError(f"Gateway 拒绝插件参数候选应用 (HTTP 409): {detail['message']}")
            receipt = self._plugin_candidate_receipt(
                response, operation=operation, gateway_id=gateway_id, request_id=request_id,
            )
        outcome = self._plugin_preparation_outcome(receipt)
        record({**identity, **outcome})
        if outcome["action"] != "candidate-ready":
            raise ConfigConflictError(receipt.status.error or "Gateway 插件参数候选没有返回精确 ready 回执")

    async def _recover_workspace_plugin_preparations(
        self, *, binding: PluginBinding | None = None, deadline: float | None = None,
    ) -> bool:
        """原 journal 仍待恢复时，只读核对原准备。无结果禁止替同一绑定重新启动。"""
        store = self._workspace_state_store
        if store is None:
            return False
        found = False
        for journal in store.list_config_apply_journals(config_domain=self._CONFIG_DOMAIN, states=("recovery_required",)):
            unresolved: dict[tuple[str | None, str, str], tuple[WorkspacePluginApplyIdentity, dict[str, object]]] = {}
            for effect in journal.side_effects:
                if effect.get("resource") != "workspace-plugin-runtime":
                    continue
                found = True
                operation = WorkspacePluginApplyIdentity.model_validate(effect["operation"])
                if (operation.apply_id, operation.attempt_id, operation.candidate_id) != (
                    journal.apply_id, journal.attempt_id, journal.candidate_id,
                ):
                    raise ConfigConflictError("插件准备 journal 与原 apply 身份不一致")
                target = operation.binding
                key = (target.workspace_id, target.package_id, target.plugin_id)
                if effect["action"] == "candidate-start-intent":
                    unresolved[key] = (operation, effect)
                else:
                    unresolved.pop(key, None)
            for key, (operation, effect) in unresolved.items():
                if binding is not None and key != (binding.workspace_id, binding.package_id, binding.plugin_id):
                    continue
                request_id = str(effect["request_id"])
                expected_gateway = cast(str | None, effect["gateway_id"])
                receipt = await self._read_gateway_plugin_preparation(
                    operation=operation, gateway_id=expected_gateway, request_id=request_id, deadline=deadline,
                )
                if receipt is None:
                    if binding is not None:
                        raise ConfigConflictError(f"插件候选准备结果待核实: apply_id={operation.apply_id}")
                    continue
                store.append_config_apply_side_effect(
                    apply_id=operation.apply_id, side_effect={**effect, **self._plugin_preparation_outcome(receipt)},
                    expected_state="recovery_required",
                )
        return found

    async def notify_gateway_workspace_plugins(
        self, *, workspace_id: str | None, change_id: str,
    ) -> None:
        if not workspace_id:
            raise RuntimeError("Workspace 插件绑定提交缺少真实 workspace_id")
        service = cast("ConfigService", self)
        from app.schemas.gateway.service_plugin import WorkspacePluginConfigurationDTO

        request_id = get_current_request_id() or f"workspace-plugins-{change_id}"
        response, _ = await service.gateway_requests.request(
            GatewayCall.WRITE, f"/api/internal/service-plugins/workspaces/{workspace_id}/refresh",
            request_id=request_id,
            json_body={"bindings": [binding.model_dump(mode="json") for binding in service.get_workspace_plugin_binding_snapshot()[0]]},
        )
        response.raise_for_status()
        result = APIResponse[WorkspacePluginConfigurationDTO].model_validate_json(response.content)
        state = result.data
        if result.code != 0 or result.request_id != request_id or state is None or state.workspace_id != workspace_id:
            raise RuntimeError("Gateway 插件交接缺少当前工作区回执")
        service.set_plugin_service_ui(state.service_ui)

    async def _notify_workspace_plugin_binding_change(
        self, *, previous: ConfigSnapshot, candidate: ConfigSnapshot,
        candidate_id: str,
    ) -> None:
        old, new = previous.to_dict(), candidate.to_dict()
        root = self._workspace_root
        previous_bindings = workspace_plugin_bindings_for_root(old, workspace_root=root)
        candidate_bindings = workspace_plugin_bindings_for_root(new, workspace_root=root)
        if (previous_bindings or candidate_bindings) and (
            previous_bindings != candidate_bindings or plugin_parameters(old) != plugin_parameters(new)
            or mcp_plugin_bindings(old, workspace_root=root, bindings=previous_bindings)
            != mcp_plugin_bindings(new, workspace_root=root, bindings=candidate_bindings)
        ):
            await self.notify_gateway_workspace_plugins(
                workspace_id=(previous_bindings or candidate_bindings)[0].workspace_id,
                change_id=candidate_id,
            )
