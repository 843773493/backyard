from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from dataclasses import replace
from typing import cast
from uuid import uuid4

from app.core.backend_identity import validate_backend_id
from app.core.env import get_project_root
from app.core.failures import failure_detail
from app.core.logging_layout import get_runtime_log_root
from app.core.path_utils import (
    get_backyard_home,
    get_gateway_root,
    resolve_default_workspace_root,
)
from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.config import (
    ConfiguredRemoteGateway,
    GatewayConfig,
    load_gateway_config,
    resolve_gateway_path,
)
from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.federation import build_remote_gateway_connection_id
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceKey, WorkspaceTarget
from app.gateway.remote_gateway import (
    reconcile_configured_remote_gateways,
    reconnect_remote_gateway,
)
from app.gateway.runtime.local_workspace import (
    settle_backend_before_consolidation,
    start_managed_backend_runtime,
    wait_for_workspace_health,
)
from app.gateway.runtime.managed_backend import (
    ManagedBackendContract,
    ManagedBackendMember,
    ManagedBackendOwner,
)
from app.gateway.runtime.service_plugins.runtime import freeze_workspace_plugin_defaults

logger = logging.getLogger(__name__)


def _default_backend_debug_port() -> int | None:
    raw_value = os.environ.get("BACKYARD_DEFAULT_BACKEND_DEBUG_PORT")
    if raw_value is None or raw_value.strip() == "":
        return None
    value = int(raw_value)
    if value < 1 or value > 65535:
        raise ValueError(
            f"BACKYARD_DEFAULT_BACKEND_DEBUG_PORT 必须是 1-65535: {raw_value}"
        )
    return value


def _default_backend_port() -> int | None:
    raw_value = os.environ.get("BACKYARD_DEFAULT_BACKEND_PORT")
    if raw_value is None or raw_value.strip() == "":
        return None
    value = int(raw_value)
    if value < 1 or value > 65535:
        raise ValueError(f"BACKYARD_DEFAULT_BACKEND_PORT 必须是 1-65535: {raw_value}")
    return value


def _external_default_backend_url() -> str | None:
    configured_url = os.environ.get("BACKYARD_DEFAULT_BACKEND_URL")
    if configured_url is None or configured_url.strip() == "":
        return None
    normalized_url = configured_url.strip().rstrip("/")
    if not normalized_url.startswith(("http://", "https://")):
        raise ValueError(
            "BACKYARD_DEFAULT_BACKEND_URL 必须是 http:// 或 https:// 地址: "
            f"{configured_url}"
        )
    return normalized_url


def _configured_remote_connections_unchanged(
    registry: GatewayWorkspaceRegistry,
    configured: dict[str, ConfiguredRemoteGateway],
) -> bool:
    persisted = {
        connection.connection_id: connection
        for connection in registry.remote_gateway_connections()
        if connection.source_owner == "config"
    }
    if not configured or configured.keys() != persisted.keys():
        return False
    return all(
        item.enabled and persisted[connection_id] == replace(
            persisted[connection_id],
            name=item.name or item.host,
            host=item.host,
            port=item.port,
            username=item.username,
            private_key_path=(str(resolve_gateway_path(item.private_key_path)) if item.private_key_path else None),
            ssh_config_host=item.ssh_config_host,
            remote_pair_command=item.remote_pair_command,
            remote_gateway_port=item.remote_gateway_port,
        )
        for connection_id, item in configured.items()
    )


async def _restore_managed_local_runtimes(
    *, registry: GatewayWorkspaceRegistry, default_workspace_id: str,
    gateway_config: GatewayConfig | None = None, only_workspace_ids: set[str] | None = None,
    exclude_workspace_ids: set[str] | None = None, preserve_existing_managed_runtimes: bool = False,
    on_settled: Callable[[set[str]], None] | None = None,
) -> None:
    resolved = gateway_config or load_gateway_config()
    # Launcher 绑定属于首次登记的本机目标，不随业务默认角色变更。
    registry.validate_backend_membership()
    bootstrap_target = registry.bootstrap_workspace()
    bootstrap_id = bootstrap_target.workspace_id if bootstrap_target is not None else None
    if (bootstrap_target is not None and not bootstrap_target.managed and not bootstrap_target.connection_error
            and (only_workspace_ids is None or bootstrap_id in only_workspace_ids)
            and (exclude_workspace_ids is None or bootstrap_id not in exclude_workspace_ids)):
        try:
            health = await wait_for_workspace_health(
                f"{bootstrap_target.backend_url}/api/v1/health", bootstrap_target.workspace_id,
                request_timeout_seconds=resolved.gateway_process_health_request_timeout_seconds,
                poll_interval_seconds=resolved.gateway_process_health_poll_interval_seconds,
            )
            backend_id = validate_backend_id(health.get("backend_id"))
            if bootstrap_target.backend_id is not None and bootstrap_target.backend_id != backend_id:
                raise ValueError("外部 Backend 安装域与原登记不匹配，不能隐式改绑")
            bootstrap_target.backend_id = backend_id
        except (OSError, RuntimeError, ValueError) as error:
            registry.mark_connection_error(bootstrap_target.key, failure_detail(
                error, stage="backend_restore", label="外部 Backend 启动恢复失败",
            ))
            if preserve_existing_managed_runtimes:
                raise
        finally:
            if on_settled is not None:
                on_settled({bootstrap_target.workspace_id})
    for owner in registry.backend_owners():
        ids = set(owner.contract.workspace_ids)
        if (only_workspace_ids is not None and not ids.intersection(only_workspace_ids)) or (
            exclude_workspace_ids is not None and ids.intersection(exclude_workspace_ids)
        ) or not all(registry.resolve(member_id).desired_running for member_id in ids):
            continue
        async with registry.backend_topology_lock, owner.lock:
            if owner.process is not None and owner.process.is_alive() and owner.error is None:
                if on_settled is not None:
                    on_settled(ids)
                continue
            contract: ManagedBackendContract | None = None
            try:
                await run_sync_shielded(owner.close)
                unavailable = {}
                if not preserve_existing_managed_runtimes:
                    for member_id in ids:
                        root = registry.local_workspace_root(member_id)
                        try:
                            await asyncio.to_thread(root.stat)
                        except FileNotFoundError as error:
                            unavailable[member_id] = failure_detail(
                                error, stage="backend_restore", label=f"工作区根目录不存在: {root}",
                            )
                restoring = replace(owner.contract, members=tuple(
                    member for member in owner.contract.members if member.workspace_id not in unavailable
                )) if unavailable.keys() < ids else owner.contract
                reusable = {member_id: registry.managed_runtime(member_id) for member_id in ids if registry.has_runtime(member_id)}
                startup = await start_managed_backend_runtime(
                    owner=owner, registry=registry, project_root=get_project_root(), log_dir=get_runtime_log_root(),
                    reusable_runtimes=reusable, mount_contract=restoring,
                    preferred_backend_port=_default_backend_port() if bootstrap_id in ids else None,
                    adopt_existing_backend=preserve_existing_managed_runtimes,
                    health_request_timeout_seconds=resolved.gateway_process_health_request_timeout_seconds,
                    health_poll_interval_seconds=resolved.gateway_process_health_poll_interval_seconds,
                    connection_drain_timeout_seconds=resolved.gateway_process_connection_drain_timeout_seconds,
                    preserve_adopted_processes_on_failure=preserve_existing_managed_runtimes,
                )
                contract = startup.contract
                registry.publish_backend_runtime(owner, contract, startup.runtimes, unavailable_members=unavailable)
            except Exception as error:
                if contract is not None and owner.contract is contract:
                    raise
                registry.mark_backend_error(owner, failure_detail(
                    error, stage="backend_restore",
                    label=f"Gateway 启动恢复完整 Backend 失败: owner={owner.contract.owner_id}",
                ))
                current_default = registry.local_default_workspace()
                fallback_id = current_default.workspace_id if current_default else default_workspace_id
                if fallback_id in ids:
                    if preserve_existing_managed_runtimes:
                        # 候选换代仍不得在默认 Backend 未就绪时接管原运行代。
                        raise
                    # 正常冷启动仍发布 Gateway 管理入口，其它独立 Backend 继续恢复。
                    continue
                if registry.active_workspace in {(registry.gateway_id, member_id) for member_id in ids} and registry.has_target(fallback_id):
                    registry.activate(fallback_id)
                    logger.warning("Gateway 完整组恢复失败，已回退到默认工作区: owner=%s", owner.contract.owner_id)
            finally:
                if on_settled is not None:
                    on_settled(ids)



async def create_registry(
    gateway_config: GatewayConfig | None = None,
    state_store: GatewayStateStore | None = None,
    preserve_existing_managed_runtimes: bool = False,
    runtime_config_provider: Callable[[], GatewayConfig] | None = None,
) -> GatewayWorkspaceRegistry:
    gateway_root = get_gateway_root()
    resolved_gateway_config = gateway_config or load_gateway_config()

    def current_logging_config() -> dict[str, object]:
        current = runtime_config_provider() if runtime_config_provider is not None else resolved_gateway_config
        settings = cast(dict[str, object], cast(dict[str, object], current.payload["logging"])["runtime"])
        return {"revision": current.revision, "level": settings["level"], "pretty": settings["pretty"]}

    registry = GatewayWorkspaceRegistry(
        storage_path=gateway_root / "workspaces.json",
        state_store=state_store,
        runtime_logging_config=current_logging_config,
    )
    try:
        persisted_default = registry.local_default_workspace()
        persisted_active_workspace_key = registry.active_workspace
        missing = await asyncio.to_thread(
            registry.validate_local_root_bindings, get_project_root(), allow_missing=True,
        )
        if len(registry.backend_owners()) > 1:
            if preserve_existing_managed_runtimes:
                raise RuntimeError("旧独立 Backend 需完整停机后再合并，不能在线接管半组")
            for owner in registry.backend_owners():
                await settle_backend_before_consolidation(owner, registry=registry, log_dir=get_runtime_log_root())
            registry.consolidate_stopped_backend_owners()
        for workspace_id, error in missing.items():
            registry.mark_workspace_connection_error(workspace_id, error)

        if persisted_default is None:
            persisted_default = await _register_initial_workspace(registry, resolved_gateway_config)
        elif (external_url := _external_default_backend_url()) is not None:
            bootstrap_target = registry.bootstrap_workspace()
            if bootstrap_target is not None and bootstrap_target.workspace_id not in missing:
                owner = registry.backend_owner(bootstrap_target.key)
                if owner is not None:
                    if not bootstrap_target.system_default:
                        raise ValueError("外部启动 Backend 不可替换已退任默认的本机工作区")
                    if len(owner.contract.members) != 1:
                        raise ValueError("外部启动 Backend 不能替换共享 managed Backend 组")
                    registry.discard_stopped_backend_owner(owner)
                if bootstrap_target.backend_url != external_url or bootstrap_target.managed:
                    registry.upsert(replace(bootstrap_target, backend_url=external_url, managed=False,
                                            desired_running=False, removable=False, plugin_creation=None), activate=False)
        return await _complete_registry_startup(
            resolved_gateway_config=resolved_gateway_config,
            registry=registry,
            persisted_active_workspace_key=persisted_active_workspace_key,
            default_workspace_id=persisted_default.workspace_id,
            preserve_existing_managed_runtimes=preserve_existing_managed_runtimes,
        )
    except BaseException as startup_error:
        try:
            await run_sync_shielded(
                registry.close, detach_adopted_managed_processes=preserve_existing_managed_runtimes,
            )
        except BaseException as cleanup_error:  # noqa: BLE001 - 取消与清理错误必须完整保留
            raise BaseExceptionGroup(
                "Gateway registry 构造失败且已创建运行时清理失败",
                [startup_error, cleanup_error],
            ) from None
        raise


async def _register_initial_workspace(
    registry: GatewayWorkspaceRegistry, gateway_config: GatewayConfig,
) -> WorkspaceTarget:
    root = resolve_default_workspace_root(get_backyard_home())
    workspace_id = await asyncio.to_thread(
        registry.resolve_local_workspace_identity, get_project_root(), root, create_directory=True,
    )
    external_url = _external_default_backend_url()
    plugin_creation = freeze_workspace_plugin_defaults(gateway_config.payload,
        intent_id=f"workspace-create-{uuid4().hex}", revision=gateway_config.revision,
    ) if external_url is None else None
    owner = ManagedBackendOwner(ManagedBackendContract(
        gateway_id=registry.gateway_id, owner_id=f"backend_owner_{uuid4().hex}",
        generation=f"backend_generation_{uuid4().hex}", members=(ManagedBackendMember(workspace_id=workspace_id),),
        backend_url="", debug_port=_default_backend_debug_port(),
    )) if external_url is None else None
    return registry.upsert(WorkspaceTarget(
        gateway_id=registry.gateway_id, workspace_id=workspace_id,
        name=os.environ.get("BACKYARD_DEFAULT_WORKSPACE_NAME") or "home",
        root_path=str(root), backend_url=external_url or "", connection_kind="local",
        owner="system", managed=external_url is None, removable=external_url is None,
        system_default=True, desired_running=external_url is None,
        plugin_creation=plugin_creation.model_dump(mode="json") if plugin_creation is not None else None,
    ), activate=registry.active_workspace is None, initial_owner=owner)


async def _complete_registry_startup(
    *,
    resolved_gateway_config: GatewayConfig,
    registry: GatewayWorkspaceRegistry,
    persisted_active_workspace_key: WorkspaceKey | None,
    default_workspace_id: str,
    preserve_existing_managed_runtimes: bool,
) -> GatewayWorkspaceRegistry:
    configured_active_workspace_key: WorkspaceKey | None = None
    configured_connections = {
        (item.connection_id or build_remote_gateway_connection_id(
            host=item.host,
            port=item.port,
            username=item.username,
            remote_gateway_port=item.remote_gateway_port,
        )): item
        for item in resolved_gateway_config.workspaces
    }
    # 普通冷启动复用原连接恢复链；候选与配置增删改仍须完整 batch 验证。
    restore_configured_connections = (
        not preserve_existing_managed_runtimes
        and len(configured_connections) == len(resolved_gateway_config.workspaces)
        and _configured_remote_connections_unchanged(registry, configured_connections)
    )
    if not restore_configured_connections:
        await reconcile_configured_remote_gateways(
            registry=registry,
            configured_workspaces=resolved_gateway_config.workspaces,
            log_dir=get_runtime_log_root(),
            health_request_timeout_seconds=(
                resolved_gateway_config.gateway_process_health_request_timeout_seconds
            ),
            health_poll_interval_seconds=(
                resolved_gateway_config.gateway_process_health_poll_interval_seconds
            ),
        )
    configured_active_connection_ids = {
        connection_id for connection_id, item in configured_connections.items()
        if item.activate and not restore_configured_connections
    }
    for target in registry.targets():
        if set(target.remote_gateway_connection_ids) & configured_active_connection_ids:
            configured_active_workspace_key = target.key
            break

    for connection in registry.remote_gateway_connections():
        if not connection.enabled:
            continue
        if connection.connection_id in configured_connections and not restore_configured_connections:
            continue
        try:
            await reconnect_remote_gateway(
                registry=registry,
                connection_id=connection.connection_id,
                log_dir=get_runtime_log_root(),
                health_request_timeout_seconds=(
                    resolved_gateway_config.gateway_process_health_request_timeout_seconds
                ),
                health_poll_interval_seconds=(
                    resolved_gateway_config.gateway_process_health_poll_interval_seconds
                ),
            )
        except Exception as error:  # noqa: BLE001 — 独立记录各远端恢复失败，继续其它连接。
            message = failure_detail(
                error, stage="remote_gateway_restore",
                label=f"恢复远程 Gateway 失败: connection_id={connection.connection_id}",
            )
            registry.mark_remote_gateway_error(connection.connection_id, message)
            for target in registry.targets():
                if connection.connection_id in target.remote_gateway_connection_ids:
                    registry.mark_connection_error(target.key, message)

    requested_active_workspace_key = (
        configured_active_workspace_key
        or persisted_active_workspace_key
        or (registry.gateway_id, default_workspace_id)
    )
    if requested_active_workspace_key and registry.has_target(
        requested_active_workspace_key
    ):
        requested_target = registry.resolve(requested_active_workspace_key)
        if (
            requested_target.connection_kind == "local"
            and requested_target.managed
            and not registry.has_runtime(requested_active_workspace_key)
        ):
            if requested_target.desired_running:
                # 托管工作区会在 Gateway 就绪后异步恢复；保留用户上次选择的
                # 工作区，避免冷启动时把会话树切回默认工作区。
                registry.activate(requested_active_workspace_key)
            else:
                # 上次激活的托管工作区已被标记为不期望运行，启动时无法恢复它，
                # 必须回退到默认工作区；该回退用户可见，不能静默发生。
                registry.activate(default_workspace_id)
                logger.warning(
                    "Gateway 启动时上次激活的托管工作区不期望运行，已回退到默认工作区: "
                    "requested_workspace_key=%s, fallback_workspace_id=%s",
                    requested_active_workspace_key,
                    default_workspace_id,
                )
        else:
            registry.activate(requested_active_workspace_key)
    elif default_workspace_id:
        registry.activate(default_workspace_id)
    return registry
