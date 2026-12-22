from __future__ import annotations

import asyncio
import logging
import zlib
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal

import httpx

from app.core.failures import failure_detail, mark_public_failure
from app.core.gateway_credentials import get_gateway_local_token
from app.core.identifier import create_uuid_hex
from app.gateway.auth import LOCAL_TOKEN
from app.gateway.registry import (
    GatewayWorkspaceRegistry,
    RemoteProjectionPublishedError,
    WorkspaceSelector,
    WorkspaceTarget,
)
from app.gateway.remote_gateway import (
    reconnect_remote_gateway,
    refresh_remote_gateway_projections,
)
from app.gateway.runtime.consumer_protocol import GatewayRuntimeHealthProof
from app.gateway.runtime.group_actions import ManagedBackendGroupActions
from app.gateway.runtime.local_workspace import wait_for_workspace_health
from app.gateway.runtime.workspace import WorkspaceRuntime
from app.gateway.runtime.workspace_process import resolve_backend_workspace_id
from app.schemas.gateway.lifecycle import (
    GatewayRuntimeBlockerDTO,
    GatewayRuntimeGroupRequest,
    GatewayRuntimeRestartResultDTO,
    GatewayRuntimeStateResultDTO,
)
from app.schemas.internal_v2.config import (
    ConfigPendingHealthProofRequest,
    ConfigRestartCandidateDTO,
    ConfigRestartPreparationDTO,
    ConfigRestartReceiptDTO,
    ConfigStartupContractDTO,
)

_LOCK_SHARDS = 64
logger = logging.getLogger(__name__)


class GatewayWorkspaceRuntimeController(ManagedBackendGroupActions):
    def __init__(
        self,
        *,
        registry: GatewayWorkspaceRegistry,
        project_root: Path,
        log_dir: Path,
        on_registry_reconciled: Callable[[], Awaitable[None]] | None = None,
        drain_timeout_seconds: float = 30,
        drain_poll_interval_seconds: float = 0.25,
        health_request_timeout_seconds: float = 2,
        health_poll_interval_seconds: float = 0.5,
        connection_drain_timeout_seconds: float = 2,
    ) -> None:
        self._registry = registry
        self._installation_stopping = False
        self._project_root = project_root
        self._log_dir = log_dir
        self._on_registry_reconciled = on_registry_reconciled
        self._drain_timeout_seconds = drain_timeout_seconds
        self._drain_poll_interval_seconds = drain_poll_interval_seconds
        self._health_request_timeout_seconds = health_request_timeout_seconds
        self._health_poll_interval_seconds = health_poll_interval_seconds
        self._connection_drain_timeout_seconds = connection_drain_timeout_seconds
        # 固定分片锁池：workspace_id 来自路由路径参数，长驻单例若按 id 建锁会随
        # 历史/探针 id 无界增长。同族缺陷（eade5389/bdd6ecd1）统一用固定分片池，
        # crc32 而非 hash() 以保证跨进程确定；同 id 恒得同一把锁，互斥语义不变。
        self._locks: tuple[asyncio.Lock, ...] = tuple(
            asyncio.Lock() for _ in range(_LOCK_SHARDS)
        )

    async def stop_when_idle(
        self, request_shutdown: Callable[[], Awaitable[None]], *, request_id: str,
    ) -> bool:
        async with self._registry.backend_topology_lock:
            if self._installation_stopping:
                return True
            owner = self._registry.shared_backend_owner()
            targets = [] if owner is None or owner.process is None else [
                self._registry.resolve(member.workspace_id) for member in owner.contract.members
            ]
            draining: list[WorkspaceTarget] = []
            try:
                async with asyncio.timeout(self._drain_timeout_seconds):
                    for target in targets:
                        status = await self._runtime_status(target, request_id=request_id)
                        if status["lifecycle_state"] != "ready" or self._parse_blockers(status["blockers"], target):
                            return False
                    for target in targets:
                        draining.append(target)
                        status = await self._runtime_action(target, "/api/v1/runtime/drain", request_id=request_id)
                        if self._parse_blockers(status["blockers"], target):
                            return False
                    loop = asyncio.get_running_loop()
                    deadline = loop.time() + self._connection_drain_timeout_seconds
                    while any(any(self._registry.route_reference_counts(target.key, include_observations=False))
                              for target in targets):
                        if loop.time() >= deadline:
                            return False
                        await asyncio.sleep(self._drain_poll_interval_seconds)
                # 已确认业务空闲。终止实时观察，让页面在新 Gateway 上从原游标重连。
                for target in targets:
                    self._registry.invalidate_route(target.key)
                # 由同一进程交付退出意图，响应丢失时也不会暂停接单后继续运行。
                await request_shutdown()
                self._installation_stopping = True
                return True
            finally:
                if not self._installation_stopping and draining:
                    await self._cancel_group_drain(draining, request_id=request_id)

    async def start_managed_backend(
        self, workspace_id: WorkspaceSelector, *, request_id: str,
        group_request: GatewayRuntimeGroupRequest | None = None,
        gateway_connection_id: str | None = None,
    ) -> GatewayRuntimeStateResultDTO:
        result = await self._managed_group_action(
            workspace_id, "start", request_id=request_id,
            group_request=group_request, gateway_connection_id=gateway_connection_id,
        )
        await self.reconcile_registry_dependents()
        return result

    async def stop_managed_backend(
        self, workspace_id: WorkspaceSelector, *, request_id: str,
        group_request: GatewayRuntimeGroupRequest | None = None,
        gateway_connection_id: str | None = None,
    ) -> GatewayRuntimeStateResultDTO:
        result = await self._managed_group_action(
            workspace_id, "stop", request_id=request_id,
            group_request=group_request, gateway_connection_id=gateway_connection_id,
        )
        await self.reconcile_registry_dependents()
        return result

    async def safe_restart_managed_backend(
        self, workspace_id: WorkspaceSelector, *, request_id: str,
        group_request: GatewayRuntimeGroupRequest | None = None,
        gateway_connection_id: str | None = None,
        authorize_configuration_write: Callable[[], None] | None = None,
    ) -> GatewayRuntimeRestartResultDTO:
        result = await self._managed_group_action(
            workspace_id, "restart-safe", request_id=request_id,
            group_request=group_request, gateway_connection_id=gateway_connection_id,
            authorize_configuration_write=authorize_configuration_write,
        )
        await self.reconcile_registry_dependents()
        return result

    async def force_restart_managed_backend(
        self, workspace_id: WorkspaceSelector, *, request_id: str,
        group_request: GatewayRuntimeGroupRequest | None = None,
        gateway_connection_id: str | None = None,
        authorize_configuration_write: Callable[[], None] | None = None,
    ) -> GatewayRuntimeRestartResultDTO:
        result = await self._managed_group_action(
            workspace_id, "restart-force", request_id=request_id,
            group_request=group_request, gateway_connection_id=gateway_connection_id,
            authorize_configuration_write=authorize_configuration_write,
        )
        await self.reconcile_registry_dependents()
        return result

    async def remove_managed_workspace(
        self, workspace_id: WorkspaceSelector, *, request_id: str,
        group_request: GatewayRuntimeGroupRequest | None = None, force: bool = False,
    ) -> GatewayRuntimeRestartResultDTO:
        result = await self._managed_group_action(
            workspace_id, "restart-force" if force else "restart-safe",
            request_id=request_id, group_request=group_request, remove_target=True,
        )
        await self.reconcile_registry_dependents()
        return result

    def update_health_controller_config(
        self,
        *,
        request_timeout_seconds: float,
        poll_interval_seconds: float,
    ) -> None:
        """切换下一轮 Gateway 健康探测使用的 controller 参数。"""

        self.prepare_health_controller_config(
            request_timeout_seconds=request_timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
        )
        self._health_request_timeout_seconds = request_timeout_seconds
        self._health_poll_interval_seconds = poll_interval_seconds

    def prepare_health_controller_config(
        self,
        *,
        request_timeout_seconds: float,
        poll_interval_seconds: float,
    ) -> None:
        """只校验 health controller 参数，不改变当前探测窗口。"""

        if request_timeout_seconds <= 0:
            raise ValueError("Gateway 健康探测 request_timeout_seconds 必须大于 0")
        if poll_interval_seconds <= 0:
            raise ValueError("Gateway 健康探测 poll_interval_seconds 必须大于 0")

    def runtime_health_proof(
        self,
        *,
        generation: str,
        fencing_token_digest: str | None = None,
    ) -> GatewayRuntimeHealthProof:
        self.assert_health_controller_healthy()
        return GatewayRuntimeHealthProof(
            consumer_id="health-controller",
            generation=generation,
            state="healthy",
            details={
                "request_timeout_seconds": self._health_request_timeout_seconds,
                "poll_interval_seconds": self._health_poll_interval_seconds,
            },
            fencing_token_digest=fencing_token_digest,
        )

    def assert_health_controller_healthy(self) -> None:
        """确认健康控制器当前参数仍满足探测边界。"""

        if self._health_request_timeout_seconds <= 0:
            raise RuntimeError("Gateway 健康控制器 request_timeout_seconds 无效")
        if self._health_poll_interval_seconds <= 0:
            raise RuntimeError("Gateway 健康控制器 poll_interval_seconds 无效")

    async def _record_pending_restart_failure(
        self,
        target: WorkspaceTarget,
        *,
        candidate_ref: str,
        error: BaseException,
        old_runtime_recovered: bool,
        request_id: str,
    ) -> None:
        detail = failure_detail(error, stage="workspace_restart", label="Workspace 配置应用失败")
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            response = await client.post(
                f"{target.backend_url.rstrip('/')}/api/v1/config/pending/restart-failed",
                params={"candidate_ref": candidate_ref},
                json={
                    "error": detail,
                    "old_runtime_recovered": old_runtime_recovered,
                },
                headers=self._backend_headers(
                    request_id,
                    target.workspace_id,
                ),
            )
            response.raise_for_status()

    async def _resolve_pending_restart(
        self,
        target: WorkspaceTarget,
        *,
        candidate_ref: str,
        health_proof: ConfigPendingHealthProofRequest,
        request_id: str,
    ) -> None:
        """用候选后端的健康证明提交已成功启动的 Workspace 配置。"""

        base_url = target.backend_url.rstrip("/")
        params = {"candidate_ref": candidate_ref}
        headers = self._backend_headers(request_id, target.workspace_id)
        proof = health_proof.model_dump(mode="json")
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            try:
                response = await client.post(f"{base_url}/api/v1/config/pending/resolve", params=params, json=proof, headers=headers)
                response.raise_for_status()
            except (httpx.RequestError, httpx.HTTPStatusError) as error:
                if isinstance(error, httpx.HTTPStatusError) and error.response.status_code < 500:
                    raise
                # 仅核实原提交的 journal，不重新发送提升请求。
                try:
                    receipt = await client.post(
                        f"{base_url}/api/internal/workspaces/{target.workspace_id}/config/managed-restart/receipt",
                        params=params, json=proof, headers={**headers, "X-Local-Token": get_gateway_local_token()},
                    )
                    receipt.raise_for_status()
                    if ConfigRestartReceiptDTO.model_validate(self._response_data(receipt)).committed:
                        return
                except (httpx.HTTPError, TypeError, ValueError) as receipt_error:
                    error.add_note(f"无法核实原配置提交回执: {type(receipt_error).__name__}")
                raise

    async def _runtime_status(
        self,
        target: WorkspaceTarget,
        *,
        request_id: str,
    ) -> dict[str, object]:
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            response = await client.get(
                f"{target.backend_url.rstrip('/')}/api/v1/runtime/status",
                headers=self._backend_headers(
                    request_id,
                    target.workspace_id,
                ),
            )
            response.raise_for_status()
        return self._response_data(response)

    async def _prepare_config_restart(
        self,
        target: WorkspaceTarget,
        *,
        request_id: str,
    ) -> ConfigRestartCandidateDTO | None:
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            response = await client.get(
                f"{target.backend_url.rstrip('/')}/api/internal/workspaces/{target.workspace_id}/config/managed-restart",
                headers={**self._backend_headers(request_id, target.workspace_id), "X-Local-Token": get_gateway_local_token()},
            )
            if response.status_code == 409:
                detail = response.json().get("detail")
                if isinstance(detail, str):
                    # 只沿已认证的原配置 owner 传递已公开的预检原因。
                    raise mark_public_failure(ValueError(detail), detail)
            response.raise_for_status()
        return ConfigRestartPreparationDTO.model_validate(self._response_data(response)).candidate

    async def _start_config_restart(
        self, target: WorkspaceTarget, candidate: ConfigRestartCandidateDTO, *, request_id: str,
    ) -> ConfigStartupContractDTO:
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            response = await client.post(
                f"{target.backend_url.rstrip('/')}/api/internal/workspaces/{target.workspace_id}/config/managed-restart",
                json=candidate.model_dump(mode="json"),
                headers={**self._backend_headers(request_id, target.workspace_id), "X-Local-Token": get_gateway_local_token()},
            )
            response.raise_for_status()
        contract = ConfigStartupContractDTO.model_validate(self._response_data(response))
        if contract.candidate_ref != candidate.candidate_ref:
            raise RuntimeError("Workspace 启动契约 candidate_ref 回显不匹配")
        return contract

    async def _runtime_action(
        self,
        target: WorkspaceTarget,
        path: str,
        *,
        request_id: str,
    ) -> dict[str, object]:
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            response = await client.post(
                f"{target.backend_url.rstrip('/')}{path}",
                headers=self._backend_headers(
                    request_id,
                    target.workspace_id,
                ),
            )
            response.raise_for_status()
        return self._response_data(response)

    def _backend_headers(
        self,
        request_id: str,
        workspace_id: str,
    ) -> dict[str, str]:
        return {
            "X-Local-Token": LOCAL_TOKEN,
            "X-Request-ID": request_id,
            "X-Backyard-Workspace-Id": workspace_id,
            "X-Backyard-Gateway-Id": self._registry.gateway_id,
        }

    @staticmethod
    def _response_data(response: httpx.Response) -> dict[str, object]:
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            logger.error(
                "Workspace API 生命周期响应缺少 data 对象: status=%s, request_id=%s, path=%s",
                response.status_code,
                response.request.headers.get("X-Request-ID"),
                response.request.url.path,
            )
            raise TypeError(
                f"Workspace API 生命周期响应缺少 data 对象: status={response.status_code}"
            )
        return data

    @staticmethod
    def _parse_blockers(value: object, target: WorkspaceTarget) -> list[GatewayRuntimeBlockerDTO]:
        if not isinstance(value, list):
            raise TypeError("Workspace API 生命周期响应缺少 blockers 数组")
        return [GatewayRuntimeBlockerDTO.model_validate({
            **item, "gateway_id": target.gateway_id, "workspace_id": target.workspace_id,
        }) for item in value]

    def _route_reference_blockers(
        self,
        workspace_id: str,
    ) -> list[GatewayRuntimeBlockerDTO]:
        request_count, stream_count = self._registry.route_reference_counts(
            workspace_id
        )
        blockers: list[GatewayRuntimeBlockerDTO] = []
        if request_count:
            blockers.append(
                GatewayRuntimeBlockerDTO(
                    gateway_id=self._registry.gateway_id,
                    workspace_id=workspace_id,
                    kind="proxy_request",
                    resource_id=f"{workspace_id}:requests",
                    session_id="gateway-proxy",
                    status="active",
                    detail=f"{request_count} 个代理请求仍在使用旧路由",
                )
            )
        if stream_count:
            blockers.append(
                GatewayRuntimeBlockerDTO(
                    gateway_id=self._registry.gateway_id,
                    workspace_id=workspace_id,
                    kind="proxy_stream",
                    resource_id=f"{workspace_id}:streams",
                    session_id="gateway-proxy",
                    status="active",
                    detail=f"{stream_count} 个 SSE/WebSocket/流响应仍在使用旧路由",
                )
            )
        return blockers

    async def _delegated_result(
        self, target: WorkspaceTarget, data: dict[str, object], *, connection_id: str,
        restart: bool = False, forced: bool = False,
    ) -> GatewayRuntimeStateResultDTO | GatewayRuntimeRestartResultDTO:
        if data.get("gateway_id") != target.gateway_id or data.get("workspace_id") != target.workspace_id:
            raise RuntimeError("远程生命周期响应的工作区归属不匹配")
        await refresh_remote_gateway_projections(registry=self._registry, connection_id=connection_id)
        await self.reconcile_registry_dependents()

        def validate_member(workspace_id: object) -> str:
            if not isinstance(workspace_id, str):
                raise TypeError(f"远程完整组成员 UUID 非法: {workspace_id!r}")
            member = self._registry.resolve((target.gateway_id, workspace_id))
            self._registry.remote_connection_for_target(member, connection_id=connection_id)
            return member.workspace_id

        raw_affected = data.get("affected_workspace_ids")
        if not isinstance(raw_affected, list):
            raise TypeError("远程完整组响应缺少 affected_workspace_ids")
        affected = [validate_member(member_id) for member_id in raw_affected]
        raw_blockers = data.get("blockers")
        if not isinstance(raw_blockers, list):
            raise TypeError("远程完整组响应缺少 blockers 数组")
        blockers = [GatewayRuntimeBlockerDTO.model_validate(item) for item in raw_blockers]
        for blocker in blockers:
            if blocker.gateway_id != target.gateway_id:
                raise RuntimeError("远程完整组阻塞项的 Gateway 归属不匹配")
            validate_member(blocker.workspace_id)
        result = {
            "gateway_id": target.gateway_id, "workspace_id": target.workspace_id, "status": data["status"],
            "backend_generation": data.get("backend_generation"), "affected_workspace_ids": affected,
            "blockers": blockers,
            "workspaces": await self._registry.workspace_directory(),
        }
        return GatewayRuntimeRestartResultDTO.model_validate({**result, "forced": forced}) if restart else GatewayRuntimeStateResultDTO.model_validate(result)

    async def reconnect_ssh(self, workspace_id: WorkspaceSelector) -> None:
        async with self._lock(workspace_id):
            target = self._registry.resolve(workspace_id)
            if target.connection_kind != "remote_gateway":
                raise ValueError("只有远程 Gateway 工作区可以重新连接 SSH 隧道")
            connection_id = self._registry.remote_connection_for_target(target).connection_id
            try:
                await reconnect_remote_gateway(
                    registry=self._registry,
                    connection_id=connection_id,
                    log_dir=self._log_dir,
                    health_request_timeout_seconds=self._health_request_timeout_seconds,
                    health_poll_interval_seconds=self._health_poll_interval_seconds,
                )
            except RemoteProjectionPublishedError as error:
                try:
                    await self.reconcile_registry_dependents()
                # 异步对账普通失败附加原错；取消必须传播给请求调用方。
                except Exception as secondary_error:  # noqa: BLE001
                    note = (
                        "远程 Gateway 新 URL 已提交，但依赖资源对账失败: "
                        f"{secondary_error}"
                    )
                    error.original_error.add_note(note)
                    error.add_note(note)
                raise
            await self.reconcile_registry_dependents()

    async def probe_external_backend(self, workspace_id: WorkspaceSelector) -> None:
        async with self._lock(workspace_id):
            target = self._registry.resolve(workspace_id)
            if target.connection_kind == "remote_gateway":
                await self._delegated_probe(target)
                return
            if target.connection_kind != "local" or target.managed:
                raise ValueError(
                    "只有外部本地后端可以执行重新探测"
                )
            actual_workspace_id = await asyncio.to_thread(
                resolve_backend_workspace_id,
                self._project_root,
                self._registry.local_workspace_root(target.workspace_id), initialize=False,
            )
            if target.workspace_id != actual_workspace_id:
                raise RuntimeError(
                    "外部 Workspace UUID 与 Gateway registry 不一致: "
                    f"expected={target.workspace_id}, actual={actual_workspace_id}"
                )
            await wait_for_workspace_health(
                f"{target.backend_url.rstrip('/')}/api/v1/health",
                target.workspace_id,
                request_timeout_seconds=self._health_request_timeout_seconds,
                poll_interval_seconds=self._health_poll_interval_seconds,
            )
            target.connection_error = None
            self._registry.upsert(target, activate=False)

    def _lock(self, workspace_id: WorkspaceSelector) -> asyncio.Lock:
        gateway_id, native_workspace_id = self._registry.workspace_key(workspace_id)
        shard = zlib.crc32(f"{gateway_id}/{native_workspace_id}".encode()) % _LOCK_SHARDS
        return self._locks[shard]

    async def _delegated_probe(self, target: WorkspaceTarget) -> None:
        connection_id = self._registry.remote_connection_for_target(target).connection_id
        async with httpx.AsyncClient(timeout=10, trust_env=False, verify=httpx.create_ssl_context(trust_env=True)) as client:
            response = await client.post(
                (
                    f"{self._registry.remote_gateway_url(connection_id)}"
                    f"/api/gateway/workspaces/{target.workspace_id}/probe"
                ),
                headers={
                    **self._registry.target_request_headers(target),
                    "X-Backyard-Gateway-Id": self._registry.gateway_id,
                },
            )
            response.raise_for_status()
        target.connection_error = None
        self._registry.upsert(target, activate=False)

    async def _delegated_restart(
        self,
        target: WorkspaceTarget,
        *,
        connection_id: str,
        request_id: str,
        forced: bool,
        group_request: GatewayRuntimeGroupRequest | None = None,
    ) -> GatewayRuntimeRestartResultDTO:
        if not target.managed:
            raise ValueError("远程 Gateway 报告该后端不是托管目标，只能重新探测")
        gateway_url = self._registry.remote_gateway_url(connection_id)
        path = "restart-force" if forced else "restart-safe"
        async with httpx.AsyncClient(timeout=40, trust_env=False, verify=httpx.create_ssl_context(trust_env=True)) as client:
            response = await client.post(
                (
                    f"{gateway_url}/api/gateway/workspaces/"
                    f"{target.workspace_id}/runtime/{path}"
                ),
                json=self._remote_group_request(target, group_request, connection_id=connection_id),
                headers={
                    **self._registry.target_request_headers(target, gateway_connection_id=connection_id),
                    "X-Backyard-Gateway-Id": self._registry.gateway_id,
                    "X-Request-ID": request_id,
                },
            )
            response.raise_for_status()
        data = self._response_data(response)
        status = data.get("status")
        if status not in {"restarted", "stopped", "blocked"}:
            raise RuntimeError(f"远程 Gateway 返回未知重启状态: {status}")
        return await self._delegated_result(target, data, connection_id=connection_id, restart=True, forced=forced)

    async def _delegated_runtime_state(
        self,
        target: WorkspaceTarget,
        action: Literal["start", "stop"],
        *,
        connection_id: str,
        request_id: str,
        group_request: GatewayRuntimeGroupRequest | None = None,
    ) -> GatewayRuntimeStateResultDTO:
        if not target.managed:
            raise ValueError("远程 Gateway 报告该工作区不是托管目标")
        async with httpx.AsyncClient(timeout=45, trust_env=False, verify=httpx.create_ssl_context(trust_env=True)) as client:
            response = await client.post(
                (
                    f"{self._registry.remote_gateway_url(connection_id)}"
                    f"/api/gateway/workspaces/{target.workspace_id}/runtime/{action}"
                ),
                json=self._remote_group_request(target, group_request, connection_id=connection_id),
                headers={
                    **self._registry.target_request_headers(target, gateway_connection_id=connection_id),
                    "X-Backyard-Gateway-Id": self._registry.gateway_id,
                    "X-Request-ID": request_id,
                },
            )
            response.raise_for_status()
        data = self._response_data(response)
        status = data.get("status")
        if status not in {"started", "stopped", "blocked"}:
            raise RuntimeError(
                f"远程 Gateway 返回未知工作区状态: {status}"
            )
        return await self._delegated_result(target, data, connection_id=connection_id)

    def _remote_group_request(
        self, target: WorkspaceTarget, request: GatewayRuntimeGroupRequest | None, *, connection_id: str,
    ) -> dict[str, object] | None:
        if request is None:
            return None
        for workspace_ids in (request.expected_workspace_ids, request.desired_workspace_ids):
            for workspace_id in workspace_ids or ():
                member = self._registry.resolve((target.gateway_id, workspace_id))
                self._registry.remote_connection_for_target(member, connection_id=connection_id)
        return request.model_dump()

    async def reconcile_registry_dependents(self) -> None:
        if self._on_registry_reconciled is not None:
            await self._on_registry_reconciled()


async def reconnect_gateway_workspace(
    *,
    registry: GatewayWorkspaceRegistry,
    workspace_id: WorkspaceSelector,
    project_root: Path,
    log_dir: Path,
    health_request_timeout_seconds: float = 2,
    health_poll_interval_seconds: float = 0.5,
    connection_drain_timeout_seconds: float = 2,
) -> None:
    """按注册信息重建工作区运行时，不改变稳定的 workspace_id。"""
    target = registry.resolve(workspace_id)

    if target.connection_kind == "remote_gateway":
        connection_id = registry.remote_connection_for_target(target).connection_id
        await reconnect_remote_gateway(
            registry=registry,
            connection_id=connection_id,
            log_dir=log_dir,
            health_request_timeout_seconds=health_request_timeout_seconds,
            health_poll_interval_seconds=health_poll_interval_seconds,
        )
        return

    if target.managed:
        controller = GatewayWorkspaceRuntimeController(
            registry=registry, project_root=project_root, log_dir=log_dir,
            health_request_timeout_seconds=health_request_timeout_seconds,
            health_poll_interval_seconds=health_poll_interval_seconds,
            connection_drain_timeout_seconds=connection_drain_timeout_seconds,
        )
        owner = registry.backend_owner(target.key)
        request = GatewayRuntimeGroupRequest(
            expected_backend_generation=owner.contract.generation,
            expected_workspace_ids=list(owner.contract.workspace_ids),
        ) if owner is not None else None
        await controller.start_managed_backend(target.key, request_id=f"reconnect_{create_uuid_hex()}", group_request=request)
        return
    actual_workspace_id = await asyncio.to_thread(
        resolve_backend_workspace_id,
        project_root,
        registry.local_workspace_root(target.workspace_id), initialize=False,
    )
    if target.workspace_id != actual_workspace_id:
        raise RuntimeError(
            "外部 Workspace UUID 与 Gateway registry 不一致: "
            f"expected={target.workspace_id}, actual={actual_workspace_id}"
        )
    await wait_for_workspace_health(
        f"{target.backend_url.rstrip('/')}/api/v1/health",
        target.workspace_id,
        request_timeout_seconds=health_request_timeout_seconds,
        poll_interval_seconds=health_poll_interval_seconds,
    )
    runtime = WorkspaceRuntime(
        service_urls={"workspace_api": target.backend_url},
        workspace_id=target.workspace_id,
    )

    target.connection_error = None
    registry.upsert(target, runtime=runtime, activate=False)
