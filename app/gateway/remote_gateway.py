from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

import httpx

from app.core.path_utils import get_gateway_root
from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.config import (
    ConfiguredRemoteGateway,
    GatewayConfig,
    resolve_gateway_path,
)
from app.gateway.credentials import (
    FederationCredentialStore,
    load_or_create_gateway_id,
)
from app.gateway.federation import (
    FEDERATION_PROTOCOL_VERSION,
    RemoteGatewayConnection,
    RemoteIdentityError,
    RemotePairingRequired,
    build_remote_gateway_connection_id,
    discover_remote_gateway,
    obtain_pairing_credential_over_ssh,
    start_remote_gateway_tunnel,
)
from app.gateway.registry import (
    GatewayRegistryBatchHandle,
    GatewayWorkspaceRegistry,
    RemoteProjectionPublishedError,
    WorkspaceTarget,
)
from app.gateway.runtime.consumer_protocol import (
    GatewayRuntimeConsumerStage,
    GatewayRuntimeConsumerTransaction,
    GatewayRuntimeHealthProof,
)
from app.gateway.runtime.workspace import WorkspaceRuntime
from app.gateway.ssh_connections import resolve_ssh_connection_request

if TYPE_CHECKING:
    from app.gateway.runtime.port_forwarding import PortForwardManager
    from app.schemas.gateway.ssh import UpdateRemoteGatewayRequest

logger = logging.getLogger(__name__)


def _synchronize_projected_workspaces(
    *,
    registry: GatewayWorkspaceRegistry,
    connection: RemoteGatewayConnection,
    gateway_url: str,
    remote_workspaces: list[dict[str, object]],
    remote_config_event_cursor: int | None,
    activate: bool,
    preserve_custom_names: bool,
    runtime: WorkspaceRuntime | None = None,
) -> tuple[WorkspaceTarget, ...]:
    registry.validate_remote_projection_cursor(
        connection.connection_id,
        remote_config_event_cursor,
    )
    projected = _projected_workspace_targets(
        registry=registry,
        connection=connection,
        gateway_url=gateway_url,
        remote_workspaces=remote_workspaces,
        remote_config_event_cursor=remote_config_event_cursor,
        preserve_custom_names=preserve_custom_names,
    )
    publication = registry.apply_remote_projection_snapshot(
        connection=connection,
        projections=projected,
        runtime=runtime,
        activate=activate,
    )
    return publication.targets


def _projected_workspace_targets(
    *,
    registry: GatewayWorkspaceRegistry,
    connection: RemoteGatewayConnection,
    gateway_url: str,
    remote_workspaces: list[dict[str, object]],
    remote_config_event_cursor: int | None,
    preserve_custom_names: bool,
) -> tuple[WorkspaceTarget, ...]:
    """只构造投影 target，不修改 registry，供 config batch 做原子提交。"""

    projected: list[WorkspaceTarget] = []
    remote_ids = {str(item["workspace_id"]) for item in remote_workspaces}
    for remote in remote_workspaces:
        if "root_path" in remote:
            raise ValueError("远端 workspace projection 不得包含物理 root")
        backend_id = remote.get("backend_id")
        if backend_id is not None:
            from app.core.backend_identity import validate_backend_id
            backend_id = validate_backend_id(backend_id)
        generation = remote.get("backend_generation")
        affected = remote.get("affected_workspace_ids", [])
        if generation is not None and (
            not isinstance(generation, str) or not generation or not isinstance(affected, list)
            or not affected or len(affected) != len(set(affected))
            or str(remote["workspace_id"]) not in affected or not set(affected).issubset(remote_ids)
        ):
            raise ValueError("远程 Gateway 完整 Backend generation/成员合同非法")
        workspace_id = str(remote["workspace_id"])
        key = (connection.remote_gateway_id, workspace_id)
        existing = registry.resolve(key) if registry.has_target(key) else None
        keep_existing_name = bool(
            preserve_custom_names and existing is not None and existing.name_customized
        )
        projected.append(
            WorkspaceTarget(
                workspace_id=workspace_id,
                gateway_id=connection.remote_gateway_id,
                name=(
                    existing.name
                    if keep_existing_name and existing is not None
                    else str(remote["name"])
                ),
                name_customized=(
                    existing.name_customized
                    if keep_existing_name and existing is not None
                    else False
                ),
                root_path=None,
                backend_url=gateway_url,
                connection_kind="remote_gateway",
                owner="remote_projection",
                managed=bool(remote.get("managed", False)),
                remote_gateway_connection_ids=(connection.connection_id,),
                backend_id=backend_id,
                remote_backend_generation=generation,
                remote_affected_workspace_ids=tuple(
                    str(member_id) for member_id in affected
                ),
                remote_service_names=tuple(
                    str(service)
                    for service in remote.get("services", ("workspace_api",))
                ),
                connection_error=None,
            )
        )
    return tuple(projected)


async def _prepare_remote_gateway(
    *,
    log_dir: Path,
    configured: ConfiguredRemoteGateway,
    health_request_timeout_seconds: float,
    health_poll_interval_seconds: float,
    source_owner: Literal["config", "manual"] = "config",
    expected_remote_gateway_id: str | None = None,
) -> tuple[RemoteGatewayConnection, WorkspaceRuntime, list[dict[str, object]]]:
    """建立并验证远程 tunnel；成功前不触碰本地 registry。"""

    resolved_private_key_path = (
        resolve_gateway_path(configured.private_key_path)
        if configured.private_key_path
        else None
    )
    if (
        resolved_private_key_path is not None
        and not resolved_private_key_path.is_file()
    ):
        logger.error(
            "SSH 私钥预检失败: connection_id=%s stage=private_key_preflight path=%s",
            configured.connection_id, resolved_private_key_path,
        )
        raise FileNotFoundError(
            "SSH 私钥不存在或不是普通文件: "
            f"connection_id={configured.connection_id}, stage=private_key_preflight"
        )
    if resolved_private_key_path is None and not configured.ssh_config_host:
        raise ValueError("显式 SSH 连接必须提供 private_key_path")
    connection_id = configured.connection_id
    if not connection_id:
        raise ValueError("已校验的 Gateway 远程配置缺少 connection_id")
    gateway_root = get_gateway_root()
    local_gateway_id = load_or_create_gateway_id(gateway_root / "identity.json")
    credential_store = FederationCredentialStore(
        storage_path=gateway_root / "credentials" / "federation.json"
    )
    if expected_remote_gateway_id is not None:
        # 编辑已有连接沿原授权验证对端身份，不在新地址上悄悄建立另一份授权。
        credential = credential_store.get(connection_id)
    else:
        credential = await run_sync_shielded(
            obtain_pairing_credential_over_ssh,
            connection_id=connection_id,
            local_gateway_id=local_gateway_id,
            host=configured.host,
            port=configured.port,
            remote_gateway_port=configured.remote_gateway_port,
            username=configured.username,
            private_key_path=resolved_private_key_path,
            ssh_config_host=configured.ssh_config_host,
            remote_pair_command=configured.remote_pair_command,
        )
    provisional = RemoteGatewayConnection(
        connection_id=connection_id,
        name=configured.name or configured.host,
        host=configured.host,
        port=configured.port,
        username=configured.username,
        private_key_path=(
            str(resolved_private_key_path)
            if resolved_private_key_path is not None
            else None
        ),
        ssh_config_host=configured.ssh_config_host,
        remote_gateway_port=configured.remote_gateway_port,
        remote_gateway_id="pending",
        protocol_version=FEDERATION_PROTOCOL_VERSION,
        remote_pair_command=configured.remote_pair_command,
        source_owner=source_owner,
    )
    runtime = await start_remote_gateway_tunnel(
        connection=provisional,
        log_dir=log_dir,
        health_request_timeout_seconds=health_request_timeout_seconds,
        health_poll_interval_seconds=health_poll_interval_seconds,
    )
    try:
        manifest, remote_workspaces = await discover_remote_gateway(
            gateway_url=runtime.service_urls["workspace_api"],
            credential=credential,
            expected_remote_gateway_id=expected_remote_gateway_id,
        )
        if int(manifest["protocol_version"]) != FEDERATION_PROTOCOL_VERSION:
            raise RuntimeError("远程 Gateway 联邦协议版本不匹配")
        if expected_remote_gateway_id is None:
            credential_store.put(credential)
        connection = RemoteGatewayConnection(
            connection_id=provisional.connection_id,
            name=provisional.name,
            host=provisional.host,
            port=provisional.port,
            username=provisional.username,
            private_key_path=provisional.private_key_path,
            ssh_config_host=provisional.ssh_config_host,
            remote_gateway_port=provisional.remote_gateway_port,
            remote_gateway_id=str(manifest["gateway_id"]),
            protocol_version=provisional.protocol_version,
            remote_pair_command=provisional.remote_pair_command,
            source_owner=provisional.source_owner,
            remote_config_event_cursor=_manifest_config_event_cursor(manifest),
            remote_config_state=_manifest_config_state(manifest),
            remote_restart_required=_manifest_restart_required(manifest),
            remote_candidate_ref=_manifest_candidate_ref(manifest),
        )
        return connection, runtime, remote_workspaces
    except BaseException:
        await run_sync_shielded(runtime.close)
        raise


async def register_remote_gateway(
    *,
    registry: GatewayWorkspaceRegistry,
    log_dir: Path,
    name: str | None,
    host: str,
    port: int,
    username: str,
    private_key_path: str | None,
    ssh_config_host: str | None,
    remote_gateway_port: int,
    connection_id: str | None = None,
    remote_pair_command: str | None = None,
    activate: bool = False,
    health_request_timeout_seconds: float = 2,
    health_poll_interval_seconds: float = 0.5,
    expected_revision: str | None = None,
) -> tuple[WorkspaceTarget, ...]:
    configured = ConfiguredRemoteGateway(
        name=name,
        host=host,
        port=port,
        username=username,
        private_key_path=private_key_path or "",
        connection_id=connection_id
        or build_remote_gateway_connection_id(
            host=host,
            port=port,
            username=username,
            remote_gateway_port=remote_gateway_port,
        ),
        ssh_config_host=ssh_config_host,
        remote_pair_command=remote_pair_command,
        remote_gateway_port=remote_gateway_port,
        activate=activate,
    )
    existing = registry.assert_remote_connection_revision(configured.connection_id, expected_revision) if expected_revision is not None else None
    if existing is None and any(item.connection_id == configured.connection_id for item in registry.remote_gateway_connections()):
        raise ValueError("连接已登记，请从连接列表编辑或重连")
    if existing is not None:
        registry.assert_connection_requests_drained(configured.connection_id)
    with registry.reserve_pairing(configured.connection_id):
        connection, runtime, remote_workspaces = await _prepare_remote_gateway(
            log_dir=log_dir,
            configured=configured,
            health_request_timeout_seconds=health_request_timeout_seconds,
            health_poll_interval_seconds=health_poll_interval_seconds,
            source_owner="manual",
            expected_remote_gateway_id=existing.remote_gateway_id if existing is not None else None,
        )
    try:
        if expected_revision is not None:
            registry.assert_remote_connection_revision(connection.connection_id, expected_revision)
            registry.assert_connection_requests_drained(connection.connection_id)
        elif any(item.connection_id == connection.connection_id for item in registry.remote_gateway_connections()):
            raise ValueError("连接已被其它请求登记，请使用已有连接")
        gateway_url = runtime.service_urls["workspace_api"]
        return _synchronize_projected_workspaces(
            registry=registry,
            connection=connection,
            gateway_url=gateway_url,
            remote_workspaces=remote_workspaces,
            remote_config_event_cursor=connection.remote_config_event_cursor,
            activate=activate,
            preserve_custom_names=existing is not None,
            runtime=runtime,
        )
    except RemoteProjectionPublishedError:
        raise
    except BaseException:
        runtime.close()
        raise


async def reconcile_configured_remote_gateways(
    *,
    registry: GatewayWorkspaceRegistry,
    configured_workspaces: tuple[ConfiguredRemoteGateway, ...],
    log_dir: Path,
    health_request_timeout_seconds: float,
    health_poll_interval_seconds: float,
) -> int:
    """准备全部 remote projection 后，以一个 registry CAS batch 切换。"""

    if not configured_workspaces and not any(
        connection.source_owner == "config"
        for connection in registry.remote_gateway_connections()
    ):
        return 0
    if len({item.connection_id for item in configured_workspaces}) != len(
        configured_workspaces
    ):
        raise ValueError("Gateway 配置 batch 包含重复 connection_id")
    staged_connections: list[RemoteGatewayConnection] = []
    staged_runtimes: dict[str, WorkspaceRuntime] = {}
    staged_projections: dict[str, tuple[WorkspaceTarget, ...]] = {}
    activate_connection_ids: list[str] = []
    registry_batch_handle: GatewayRegistryBatchHandle | None = None
    registry_batch_published = False
    # 连接快照更新原 registry，不替换已经绑定的 Gateway 运行代次。
    generation = registry.runtime_generation or f"gateway-remote-projection:{uuid4().hex}"

    async def prepare_remote_projection() -> None:
        try:
            existing = {item.connection_id: item for item in registry.remote_gateway_connections()}
            for configured in configured_workspaces:
                current = existing.get(configured.connection_id)
                if current is not None and current.source_owner != "config":
                    raise ValueError("Gateway 配置 batch 的 connection_id 与人工远程连接冲突")
                connection, runtime, remote_workspaces = await _prepare_remote_gateway(
                    log_dir=log_dir,
                    configured=configured,
                    expected_remote_gateway_id=current.remote_gateway_id if current else None,
                    health_request_timeout_seconds=health_request_timeout_seconds,
                    health_poll_interval_seconds=health_poll_interval_seconds,
                )
                staged_connections.append(connection)
                staged_runtimes[connection.connection_id] = runtime
                staged_projections[connection.connection_id] = (
                    _projected_workspace_targets(
                        registry=registry,
                        connection=connection,
                        gateway_url=runtime.service_urls["workspace_api"],
                        remote_workspaces=remote_workspaces,
                        remote_config_event_cursor=connection.remote_config_event_cursor,
                        preserve_custom_names=True,
                    )
                )
                if configured.activate:
                    activate_connection_ids.append(connection.connection_id)
        except BaseException:
            for runtime in staged_runtimes.values():
                runtime.close()
            staged_connections.clear()
            staged_runtimes.clear()
            staged_projections.clear()
            activate_connection_ids.clear()
            raise

    def assert_staged_runtime_healthy(runtime: object) -> None:
        assert_healthy = getattr(runtime, "assert_healthy", None)
        if callable(assert_healthy):
            assert_healthy()
            return
        service_urls = getattr(runtime, "service_urls", None)
        if not isinstance(service_urls, dict) or not service_urls:
            raise RuntimeError("远程 projection staged runtime 缺少服务地址")
        if any(
            not isinstance(url, str) or not url.strip() for url in service_urls.values()
        ):
            raise RuntimeError("远程 projection staged runtime 服务地址为空")

    def remote_projection_proof() -> GatewayRuntimeHealthProof:
        for runtime in staged_runtimes.values():
            assert_staged_runtime_healthy(runtime)
        return GatewayRuntimeHealthProof(
            consumer_id="remote-projection",
            generation=generation,
            state="healthy",
            details={"staged_connection_count": len(staged_connections)},
        )

    def apply_remote_projection() -> None:
        # prepare 阶段建立私有 tunnel；apply 阶段再次确认它们仍然可用，
        # 在 registry CAS 前不向任何投影路由暴露未验证的 runtime。
        for runtime in staged_runtimes.values():
            assert_staged_runtime_healthy(runtime)

    def rollback_remote_projection() -> None:
        if not registry_batch_published:
            for runtime in staged_runtimes.values():
                runtime.close()

    def prepare_registry_batch() -> None:
        if len(staged_connections) != len(staged_runtimes):
            raise RuntimeError("Gateway remote projection staged runtime 集合不完整")
        if {connection.connection_id for connection in staged_connections} != set(
            staged_projections
        ):
            raise RuntimeError("Gateway remote projection staged projection 集合不完整")

    def apply_registry_batch() -> None:
        nonlocal registry_batch_handle, registry_batch_published
        try:
            registry_batch_handle = registry.apply_remote_projection_batch(
                connections=tuple(staged_connections),
                runtimes=staged_runtimes,
                projections=staged_projections,
                activate_connection_ids=tuple(activate_connection_ids),
                defer_retiring_runtimes=True,
            )
        except RemoteProjectionPublishedError:
            registry_batch_published = True
            raise
        registry_batch_published = True

    def registry_batch_proof() -> GatewayRuntimeHealthProof:
        return registry.runtime_health_proof(
            consumer_id="registry-batch",
            generation=generation,
        )

    def promote_registry_batch() -> None:
        if registry_batch_handle is None:
            raise RuntimeError("Gateway registry batch promotion 缺少 batch handle")
        registry_batch_handle.promote()

    def rollback_registry_batch() -> None:
        if registry_batch_handle is not None:
            registry_batch_handle.rollback()

    transaction = GatewayRuntimeConsumerTransaction(
        (
            GatewayRuntimeConsumerStage(
                consumer_id="remote-projection",
                generation=generation,
                prepare=prepare_remote_projection,
                apply=apply_remote_projection,
                health=remote_projection_proof,
                promote=lambda: None,
                rollback=rollback_remote_projection,
            ),
            GatewayRuntimeConsumerStage(
                consumer_id="registry-batch",
                generation=generation,
                prepare=prepare_registry_batch,
                apply=apply_registry_batch,
                health=registry_batch_proof,
                promote=promote_registry_batch,
                rollback=rollback_registry_batch,
            ),
        )
    )
    with registry.reserve_pairing(*(item.connection_id for item in configured_workspaces)):
        result = await transaction.apply()
        try:
            await result.promote()
        except BaseException:
            await result.rollback()
            raise
    return len(staged_connections)


async def disconnect_remote_gateway_connection(
    *, registry: GatewayWorkspaceRegistry, connection_id: str, expected_revision: str,
    config: GatewayConfig, port_forwards: PortForwardManager,
) -> None:
    """关闭准入并结清本入口观察，再回收隧道；停用与删除共用此生命周期。"""
    registry.disable_remote_gateway(connection_id, expected_revision)
    disabled_revision = registry.remote_connection_revision(connection_id)
    deadline = asyncio.get_running_loop().time() + config.gateway_process_connection_drain_timeout_seconds
    try:
        # 只在显式关闭操作期间等待现有引用，不增加空闲轮询或远端诊断。
        while registry._has_route_references_for_connection(connection_id):
            if asyncio.get_running_loop().time() >= deadline:
                raise RuntimeError(f"连接观察未在关闭期限内释放，连接已停用: {connection_id}")
            await asyncio.sleep(0.05)
        registry.assert_remote_connection_revision(connection_id, disabled_revision)
        await port_forwards.disconnect_host(connection_id)
        registry.assert_remote_connection_revision(connection_id, disabled_revision)
    finally:
        await run_sync_shielded(registry._close_retired_remote_gateway_runtimes, connection_id)


async def update_remote_gateway_connection(
    *, registry: GatewayWorkspaceRegistry, connection_id: str, payload: UpdateRemoteGatewayRequest,
    config: GatewayConfig, port_forwards: PortForwardManager, log_dir: Path,
) -> None:
    """连接编辑、启停共用原注册／重连 owner；HTTP 层只负责合同和错误映射。"""
    current = registry.assert_remote_connection_revision(connection_id, payload.expected_revision)
    if payload.enabled is not None:
        if payload.connection is not None or payload.name != current.name:
            raise ValueError("启停连接与编辑参数必须分别提交")
        if payload.enabled:
            await reconnect_remote_gateway(registry=registry, connection_id=connection_id, log_dir=log_dir,
                health_request_timeout_seconds=config.gateway_process_health_request_timeout_seconds,
                health_poll_interval_seconds=config.gateway_process_health_poll_interval_seconds, expected_revision=payload.expected_revision)
        else:
            await disconnect_remote_gateway_connection(registry=registry, connection_id=connection_id,
                expected_revision=payload.expected_revision, config=config, port_forwards=port_forwards)
    elif payload.connection is None:
        registry.update_remote_gateway_metadata(replace(current, name=payload.name), payload.expected_revision)
    else:
        if payload.connection.connection_id:
            raise ValueError("编辑连接必须选择 SSH 别名或填写 SSH 参数")
        resolved = await run_sync_shielded(resolve_ssh_connection_request, payload.connection, registry, config.workspaces)
        pairing_command = resolved.remote_pair_command
        if pairing_command is None and (
            resolved.host, resolved.port, resolved.username, resolved.ssh_config_host, resolved.remote_gateway_port,
        ) == (current.host, current.port, current.username, current.ssh_config_host, current.remote_gateway_port):
            pairing_command = current.remote_pair_command
        if not current.enabled:
            registry.update_remote_gateway_metadata(replace(current, name=payload.name, host=resolved.host, port=resolved.port,
                username=resolved.username, private_key_path=resolved.private_key_path, ssh_config_host=resolved.ssh_config_host,
                remote_gateway_port=resolved.remote_gateway_port,
                remote_pair_command=pairing_command), payload.expected_revision)
            return
        await register_remote_gateway(registry=registry, log_dir=log_dir, name=payload.name,
            host=resolved.host, port=resolved.port, username=resolved.username, private_key_path=resolved.private_key_path,
            ssh_config_host=resolved.ssh_config_host, remote_gateway_port=resolved.remote_gateway_port, connection_id=current.connection_id,
            remote_pair_command=pairing_command, expected_revision=payload.expected_revision,
            health_request_timeout_seconds=config.gateway_process_health_request_timeout_seconds,
            health_poll_interval_seconds=config.gateway_process_health_poll_interval_seconds)


async def reconnect_remote_gateway(
    *,
    registry: GatewayWorkspaceRegistry,
    connection_id: str,
    log_dir: Path,
    health_request_timeout_seconds: float = 2,
    health_poll_interval_seconds: float = 0.5,
    expected_revision: str | None = None,
    re_pair_revision: str | None = None,
) -> tuple[WorkspaceTarget, ...]:
    connection = registry.remote_gateway_connection(connection_id)
    if not connection.enabled and expected_revision is None:
        raise PermissionError("远端连接已停用，请先启用")
    if registry.connection_owner is not None and expected_revision is None:
        return await registry.connection_owner.reconnect(connection_id, re_pair_revision=re_pair_revision)
    if re_pair_revision is not None:
        raise ValueError("只有运行中的连接管理器可以重新配对")
    return await restore_remote_gateway(
        registry=registry, connection_id=connection_id, log_dir=log_dir, expected_revision=expected_revision,
        health_request_timeout_seconds=health_request_timeout_seconds,
        health_poll_interval_seconds=health_poll_interval_seconds,
    )


async def restore_remote_gateway(
    *, registry: GatewayWorkspaceRegistry, connection_id: str, log_dir: Path,
    health_request_timeout_seconds: float, health_poll_interval_seconds: float,
    expected_revision: str | None = None, re_pair_revision: str | None = None,
) -> tuple[WorkspaceTarget, ...]:
    """先核实原凭据，只有已确认的显式重新配对才可建立新授权。"""
    generation = registry.connection_generation(connection_id)
    connection = registry.remote_gateway_connection(connection_id)
    if not connection.enabled and expected_revision is None:
        raise PermissionError("远端连接已停用，请先启用")
    store = FederationCredentialStore(storage_path=get_gateway_root() / "credentials" / "federation.json")
    original = next((item for item in store.list_all() if item.connection_id == connection_id), None)
    local_id = load_or_create_gateway_id(get_gateway_root() / "identity.json")
    if original is not None and original.peer_gateway_id != local_id:
        raise RemoteIdentityError("原配对凭据不属于当前入口 Gateway")
    if original is None and re_pair_revision is None:
        raise RemotePairingRequired("远端连接缺少配对凭据，请重新配对")

    def check_registration() -> None:
        if registry.connection_generation(connection_id) != generation:
            raise ValueError("连接在重连期间已变化，请按最新连接重新读取")
        if expected_revision is not None:
            registry.assert_remote_connection_revision(connection_id, expected_revision)
        if re_pair_revision is not None and registry.remote_connection_revision(connection_id) != re_pair_revision:
            raise ValueError("连接参数已变化，请核对后重新配对")

    existing = registry.reusable_tunnel(connection_id)
    runtime = existing or await start_remote_gateway_tunnel(
        connection=connection, log_dir=log_dir, health_request_timeout_seconds=health_request_timeout_seconds,
        health_poll_interval_seconds=health_poll_interval_seconds,
    )
    try:
        credential = original
        refresh = re_pair_revision is not None or original is None or original.expired
        while True:
            if refresh:
                check_registration()
                with registry.reserve_pairing(connection_id):
                    credential = await run_sync_shielded(
                        obtain_pairing_credential_over_ssh, connection_id=connection_id,
                        local_gateway_id=local_id, host=connection.host, port=connection.port,
                        remote_gateway_port=connection.remote_gateway_port, username=connection.username,
                        private_key_path=Path(connection.private_key_path) if connection.private_key_path else None,
                        ssh_config_host=connection.ssh_config_host, remote_pair_command=connection.remote_pair_command,
                        expected_gateway_id=connection.remote_gateway_id, re_pair=re_pair_revision is not None,
                    )
            assert credential is not None
            try:
                manifest, remote_workspaces = await discover_remote_gateway(
                    gateway_url=runtime.service_urls["workspace_api"], credential=credential,
                    expected_remote_gateway_id=connection.remote_gateway_id,
                )
                break
            except httpx.HTTPStatusError as error:
                if error.response.status_code == 403:
                    raise PermissionError("目标 Gateway 拒绝访问，请检查对端授权（403）") from error
                if error.response.status_code != 401:
                    raise
                if refresh:
                    raise RemotePairingRequired("目标 Gateway 仍拒绝配对凭据（401），请核对目标后重新配对") from error
                # 只对联邦发现做一次原授权核验，绝不重发业务请求。
                refresh = True
        if manifest["protocol_version"] != connection.protocol_version or manifest["gateway_id"] != connection.remote_gateway_id:
            raise RemoteIdentityError("远程 Gateway 身份或协议版本与登记不一致")
        check_registration()
        if credential is original and original not in store.list_all():
            raise PermissionError("重连期间原配对凭据已变化，请重新核验")
        runtime.assert_healthy()
        if credential is not original:
            registry.validate_remote_projection_cursor(connection_id, _manifest_config_event_cursor(manifest))
            store.put(credential, expected=original)
        connection = _connection_with_manifest_state(registry.remote_gateway_connection(connection_id), manifest)
        connection = replace(connection, enabled=True, connection_error=None)
        return _synchronize_projected_workspaces(
            registry=registry, connection=connection, gateway_url=runtime.service_urls["workspace_api"],
            remote_workspaces=remote_workspaces, remote_config_event_cursor=connection.remote_config_event_cursor,
            activate=False, preserve_custom_names=True, runtime=runtime,
        )
    except RemoteProjectionPublishedError:
        raise
    except BaseException:
        if existing is None:
            await run_sync_shielded(runtime.close)
        raise


async def refresh_remote_gateway_projections(
    *,
    registry: GatewayWorkspaceRegistry,
    connection_id: str,
) -> tuple[WorkspaceTarget, ...]:
    route = registry.remote_gateway_route(connection_id)
    connection = route.connection
    credential = FederationCredentialStore(
        storage_path=get_gateway_root() / "credentials" / "federation.json"
    ).get(connection_id)
    gateway_url = route.base_url
    manifest, remote_workspaces = await discover_remote_gateway(
        gateway_url=gateway_url,
        credential=credential,
        expected_remote_gateway_id=connection.remote_gateway_id,
    )
    if int(manifest["protocol_version"]) != connection.protocol_version:
        raise RuntimeError("远程 Gateway 持久化协议版本与当前响应不一致")
    # 只接受当前连接代的响应，避免迟到的发现结果复活已停用或已替换的连接。
    try:
        current = registry.remote_gateway_route(connection_id)
    except LookupError as error:
        raise ValueError("连接在刷新期间已变化，请按最新连接重新读取") from error
    if current.generation is not route.generation:
        raise ValueError("连接在刷新期间已变化，请按最新连接重新读取")
    connection = _connection_with_manifest_state(current.connection, manifest)
    return _synchronize_projected_workspaces(
        registry=registry,
        connection=connection,
        gateway_url=gateway_url,
        remote_workspaces=remote_workspaces,
        remote_config_event_cursor=connection.remote_config_event_cursor,
        activate=False,
        preserve_custom_names=True,
    )


def _manifest_config_event_cursor(manifest: dict[str, object]) -> int | None:
    value = manifest.get("config_event_cursor")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise RuntimeError("远程 Gateway manifest config_event_cursor 无效")
    return value


def _manifest_config_state(manifest: dict[str, object]) -> str | None:
    value = manifest.get("config_reload_state")
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise RuntimeError("远程 Gateway manifest config_reload_state 无效")
    return value


def _manifest_restart_required(manifest: dict[str, object]) -> bool:
    value = manifest.get("config_reload_restart_required", False)
    if not isinstance(value, bool):
        raise RuntimeError("远程 Gateway manifest config_reload_restart_required 无效")
    return value


def _manifest_candidate_ref(manifest: dict[str, object]) -> str | None:
    value = manifest.get("config_reload_candidate_ref")
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise RuntimeError("远程 Gateway manifest config_reload_candidate_ref 无效")
    return value


def _connection_with_manifest_state(
    connection: RemoteGatewayConnection,
    manifest: dict[str, object],
) -> RemoteGatewayConnection:
    return replace(
        connection,
        remote_config_event_cursor=_manifest_config_event_cursor(manifest),
        remote_config_state=_manifest_config_state(manifest),
        remote_restart_required=_manifest_restart_required(manifest),
        remote_candidate_ref=_manifest_candidate_ref(manifest),
    )
