from __future__ import annotations

import asyncio
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast
from urllib.parse import urlparse

import httpx

from app.core.failures import failure_detail
from app.gateway.runtime.local_workspace import validate_workspace_health_identity
from app.schemas.gateway.config import GatewayConfigReloadStatusDTO
from app.schemas.gateway.search import GatewaySearchWorkspaceOwnerDTO
from app.schemas.gateway.workspaces import (
    GatewayRemoteConnectionSummaryDTO,
    GatewayServiceStatus,
    GatewayServiceStatusDTO,
    GatewayWorkspaceDTO,
)

from .core import WorkspaceKey, WorkspaceTarget

if TYPE_CHECKING:
    from . import GatewayWorkspaceRegistry


class RegistryDtosMixin:
    @property
    def active_workspace_dto(self) -> GatewaySearchWorkspaceOwnerDTO | None:
        key = self._active_workspace
        return GatewaySearchWorkspaceOwnerDTO(gateway_id=key[0], workspace_id=key[1]) if key is not None else None

    async def list_dtos(
        self, *, check_health: bool = True, workspace_keys: set[WorkspaceKey] | None = None,
    ) -> list[GatewayWorkspaceDTO]:
        registry = cast("GatewayWorkspaceRegistry", self)
        active_workspace = self._active_workspace
        targets = [target for key, target in self._targets.items() if workspace_keys is None or key in workspace_keys]
        if not targets:
            return []
        backend_owners = tuple((owner, owner.contract) for owner in self._backend_owners.values())
        backend_by_workspace_id = {
            (contract.gateway_id, workspace_id): (owner, contract)
            for owner, contract in backend_owners
            for workspace_id in contract.workspace_ids
        }
        workspace_health_rejected: set[WorkspaceKey] = set()

        # 纯登记读取不创建 HTTP/TLS 客户端；健康检查的同步 TLS 初始化也不阻塞事件循环。
        async with (
            await asyncio.to_thread(httpx.AsyncClient, timeout=2, trust_env=False)
            if check_health else nullcontext()
        ) as client:
            async def build_dto(target: WorkspaceTarget) -> GatewayWorkspaceDTO:
                backend_owner, backend_contract = backend_by_workspace_id.get(
                    target.key, (None, None)
                )
                runtime = self._runtimes.get(target.workspace_id) if target.gateway_id == self.gateway_id else None
                runtime_service_urls = (
                    dict(runtime.service_urls) if runtime is not None else {}
                )
                if target.connection_kind == "local" and not target.managed and target.backend_url:
                    # 外部编排没有 Gateway runtime，列表与原代理复用已登记路由。
                    runtime_service_urls["workspace_api"] = self.resolve_service_url(target.key, "workspace_api")
                needs_route = target.connection_kind == "remote_gateway" and len(target.remote_gateway_connection_ids) > 1
                has_selected_route = False
                if target.connection_kind == "remote_gateway":
                    routes = target.remote_gateway_connection_ids if needs_route else (None,)
                    for connection_id in routes:
                        try:
                            url = self.resolve_service_url(
                                target.key, "workspace_api", gateway_connection_id=connection_id,
                            )
                        except LookupError:
                            continue
                        if needs_route:
                            has_selected_route = True
                        else:
                            runtime_service_urls["workspace_api"] = url
                        break
                status = "ready" if "workspace_api" in runtime_service_urls else "offline"
                workspace_service_status: GatewayServiceStatus = (
                    "ready" if status == "ready" else "offline"
                )
                workspace_service_error: str | None = (
                    None
                    if status == "ready"
                    else target.connection_error
                    or f"工作区运行时尚未连接: {target.workspace_id}"
                )
                if has_selected_route:
                    # 目录描述工作区，具体探测与请求仍需明确选择连接。
                    status = "ready"
                    workspace_service_status = "unavailable"
                    workspace_service_error = "工作区有多个 Gateway 连接，请选择连接"
                backend_url: str | None = None
                if backend_owner is not None and backend_owner.sealed_member == target.workspace_id:
                    status = "offline"
                    workspace_service_status = "unavailable"
                    workspace_service_error = "工作区正在卸载，尚未结算"
                    backend_url = None
                if backend_owner is not None and (not check_health or backend_owner.editing_member is not None):
                    try:
                        backend_owner.assert_healthy()
                    except RuntimeError as error:
                        status = "offline"
                        workspace_service_status = "offline"
                        workspace_service_error = failure_detail(
                            error, stage="backend_runtime_health",
                            label=f"Backend 运行检查失败: owner={backend_contract.owner_id}",
                        )
                if client is not None and not needs_route and (
                    backend_owner is None or (
                        backend_owner.editing_member is None and backend_owner.sealed_member != target.workspace_id
                    )
                ):
                    try:
                        if backend_owner is not None:
                            backend_owner.assert_healthy()
                            # 控制面读取已公布合同，不经过业务代理的生命周期暂拒入口。
                            backend_url = backend_contract.backend_url
                        else:
                            backend_url = self.resolve_service_url(
                                target.key,
                                "workspace_api",
                            )
                        response = await client.get(
                            f"{backend_url.rstrip('/')}/api/v1/health",
                            headers=registry.target_request_headers(target),
                        )
                        if response.status_code == 200:
                            health_payload = validate_workspace_health_identity(
                                response.json(), target.workspace_id,
                            )
                            # 完整集合证明只在原 owner 的变更回执和进程切换中校验。
                            # 普通健康响应可能采到已撤销、未发布的成员。
                            if backend_contract is not None and (
                                health_payload.get("backend_generation")
                                != backend_contract.generation
                                or health_payload.get("status") != "ok"
                            ):
                                raise RuntimeError(
                                    "managed Backend 健康状态或 generation 不匹配"
                                )
                            status = "ready"
                            workspace_service_status = "ready"
                            workspace_service_error = None
                        else:
                            # 后端已经响应；工作区自己的检查失败不能使共享进程及其它路由退役。
                            workspace_health_rejected.add(target.key)
                            status = "offline"
                            workspace_service_status = "offline"
                            workspace_service_error = (
                                f"健康检查返回 HTTP {response.status_code}"
                            )
                    except httpx.TimeoutException as error:
                        # 单次探针超时不能撤销已发布的路由或写成进程生命周期故障。
                        workspace_service_status = "unavailable"
                        workspace_service_error = failure_detail(
                            error, stage="workspace_health",
                            label=f"工作区健康检查超时，未确认当前健康状态: workspace_id={target.workspace_id}",
                        )
                    except Exception as error:  # noqa: BLE001 — 列表逐项收集真实故障并返回明确错误状态。
                        status = "offline"
                        workspace_service_status = "offline"
                        workspace_service_error = failure_detail(
                            error, stage="workspace_health",
                            label=f"工作区健康检查失败: workspace_id={target.workspace_id}",
                        )
                config_reload = GatewayConfigReloadStatusDTO()
                if client is not None and backend_url is not None and workspace_service_status == "ready":
                    try:
                        config_response = await client.get(
                            f"{backend_url.rstrip('/')}/api/v1/config/reload-status",
                            headers=registry.target_request_headers(target),
                        )
                        if config_response.status_code != 200:
                            raise RuntimeError(
                                "配置状态接口返回 HTTP "
                                f"{config_response.status_code}"
                            )
                        config_payload = config_response.json()
                        config_data = config_payload.get("data")
                        if not isinstance(config_data, dict):
                            raise ValueError("配置状态接口缺少 data 对象")  # noqa: TRY004 — 保留配置健康协议既有拒绝类型。
                        config_reload = GatewayConfigReloadStatusDTO(
                            available=True,
                            healthy=config_data.get("healthy"),
                            revision=config_data.get("revision"),
                            restart_required=bool(
                                config_data.get("restart_required", False)
                            ),
                            reason=config_data.get("reason"),
                            changed_sections=list(
                                config_data.get("changed_sections", [])
                            ),
                            last_error=config_data.get("last_error"),
                        )
                    except Exception as error:  # noqa: BLE001 — 列表逐项收集真实故障并返回明确错误状态。
                        config_reload = GatewayConfigReloadStatusDTO(
                            available=False,
                            error=failure_detail(
                                error, stage="config_status",
                                label=f"工作区配置状态检查失败: workspace_id={target.workspace_id}",
                            ),
                        )
                service_url = runtime_service_urls.get("workspace_api")
                service_port = urlparse(service_url).port if service_url is not None else None
                service_statuses: dict[str, GatewayServiceStatusDTO] = {
                    "workspace_api": GatewayServiceStatusDTO(
                        status=workspace_service_status,
                        health_path="/api/v1/health",
                        local_url=service_url,
                        local_port=service_port,
                        error=workspace_service_error,
                    ),
                }
                return GatewayWorkspaceDTO(
                    workspace_id=target.workspace_id,
                    gateway_id=target.gateway_id,
                    backend_id=backend_owner.backend_id if backend_owner is not None else target.backend_id,
                    backend_generation=backend_contract.generation if backend_contract is not None else target.remote_backend_generation,
                    affected_workspace_ids=list(backend_contract.workspace_ids) if backend_contract is not None else list(target.remote_affected_workspace_ids) if target.remote_backend_generation is not None else [target.workspace_id],
                    parent_workspace=GatewaySearchWorkspaceOwnerDTO(gateway_id=target.parent_workspace[0], workspace_id=target.parent_workspace[1]) if target.parent_workspace is not None else None,
                    name=target.name,
                    backend_url=target.backend_url,
                    connection_kind=target.connection_kind,
                    status=status,
                    active=target.key == active_workspace,
                    managed=target.managed,
                    removable=target.removable and not target.system_default,
                    system_default=target.system_default,
                    runtime_action=(
                        (
                            "reconnect_remote_gateway"
                            if target.connection_error
                            else (
                                "safe_restart_managed_backend"
                                if target.managed
                                else "probe_external_backend"
                            )
                        )
                        if target.connection_kind == "remote_gateway"
                        else (
                            (
                                "safe_restart_managed_backend"
                                if runtime is not None
                                else "start_managed_backend"
                            )
                            if target.managed
                            else "probe_external_backend"
                        )
                    ),
                    config_reload=config_reload,
                    remote_gateways=[
                        GatewayRemoteConnectionSummaryDTO(
                            gateway_connection_id=remote_connection.connection_id,
                            gateway_id=remote_connection.remote_gateway_id,
                            name=remote_connection.name,
                            host=remote_connection.host,
                            port=remote_connection.port,
                            username=remote_connection.username,
                            ssh_config_host=remote_connection.ssh_config_host,
                            remote_gateway_port=remote_connection.remote_gateway_port,
                            config_event_cursor=(
                                remote_connection.remote_config_event_cursor
                            ),
                            config_reload_state=remote_connection.remote_config_state,
                            restart_required=remote_connection.remote_restart_required,
                            candidate_ref=remote_connection.remote_candidate_ref,
                        )
                        for connection_id in target.remote_gateway_connection_ids
                        for remote_connection in (self.remote_gateway_connection(connection_id),)
                    ],
                    connection_error=workspace_service_error if target.key in workspace_health_rejected else target.connection_error,
                    services=service_statuses,
                    checked_at=datetime.now(UTC).isoformat(),
                )

            items = list(await asyncio.gather(*(build_dto(target) for target in targets)))
            by_id = {(item.gateway_id, item.workspace_id): item for item in items}
            for owner, contract in backend_owners:
                members = [
                    by_id[key] for workspace_id in contract.workspace_ids
                    if (key := (contract.gateway_id, workspace_id)) in by_id
                ]
                failed = [
                    item for item in members
                    if (item.gateway_id, item.workspace_id) not in workspace_health_rejected
                    and item.services["workspace_api"].status == "offline"
                ]
                if failed:
                    error = owner.error or "; ".join(
                        f"{item.workspace_id}/{name}: {service.error}"
                        for item in failed for name, service in item.services.items() if service.status == "offline"
                    )
                    # 切换期间的探针失败只作为本次响应事实；旧快照也不能污染新合同。
                    if (
                        owner.contract is contract and not owner.lock.locked()
                        and owner.sealed_member is None and owner.unsettled_mount is None
                        and owner.process is not None and owner.error != error
                    ):
                        self.mark_backend_error(owner, error)
                    for item in members:
                        item.status = "offline"
                        item.connection_error = error
                        item.services["workspace_api"].status = "offline"
                        item.services["workspace_api"].error = error
            return items
