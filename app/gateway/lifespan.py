"""Gateway 生命周期（lifespan）实现（自 app/gateway/main.py 纯搬迁）。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from functools import partial
from typing import Literal, cast
from uuid import uuid4

import httpx
from backyard_plugin_sdk.lifecycle import LifetimeScope
from backyard_plugin_sdk.logging import (
    configure_application_logging,
    runtime_logging_state,
)
from backyard_plugin_sdk.observation import (
    RuntimeObservation,
    RuntimeObservationSettings,
)
from fastapi import FastAPI

from app.core.distribution_identity import load_bundled_plugin_versions
from app.core.env import (
    get_project_root,
    load_backyard_env,
)
from app.core.gateway_credentials import get_gateway_local_token
from app.core.logging_layout import get_runtime_log_root
from app.core.path_utils import (
    get_backyard_home,
    get_user_gateway_config_path,
    get_user_gateway_local_config_path,
)
from app.core.process_exit import wait_process_exit
from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.channels.configuration import ChannelAccountConfigurationOwner
from app.gateway.channels.runtime import ChannelPluginRuntimeBridge
from app.gateway.channels.service import ChannelService
from app.gateway.channels.state import ChannelStateOwner
from app.gateway.channels.workspace import ChannelWorkspaceBridge
from app.gateway.config import (
    GatewayConfig,
    GatewayConfigReloadService,
    load_gateway_config,
)
from app.gateway.control.catalog_search import GatewaySessionCatalogSearchService
from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.control.gateway_state.user_data_writes import UserDataWrites
from app.gateway.control.navigation import WorkspaceNavigationStore
from app.gateway.control.resource_catalog import GatewayResourceCatalogService
from app.gateway.control.user_data import GatewayUserDataManagement
from app.gateway.credentials import (
    FederationCredentialStore,
    load_or_create_gateway_id,
)
from app.gateway.federation.channel_owner import (
    FederationChannelOwner,
    registered_spokes,
)
from app.gateway.federation.identity import load_or_create_signing_key
from app.gateway.federation.policy import FederationPolicyStore
from app.gateway.federation.rpc import FederationRpcService
from app.gateway.federation.skill_sources import (
    GatewaySkillSourcePort,
    GatewayUserSkillLink,
)
from app.gateway.federation.store import (
    FederationControlStore,
    federation_control_database,
)
from app.gateway.federation.workspace_port import (
    FederationSpokeDirectory,
    WorkspaceSessionMainPort,
)
from app.gateway.plugins.installation import PluginInstallations
from app.gateway.plugins.package_retention import BundledPackageRetention
from app.gateway.plugins.workspaces import WorkspacePluginBindings
from app.gateway.routes._shared import (
    _gateway_root,
)
from app.gateway.runtime.consumer_protocol import (
    GatewayRuntimeConsumerApplyResult,
    GatewayRuntimeConsumerTransaction,
    runtime_fencing_token_digest,
)
from app.gateway.runtime.controller import GatewayWorkspaceRuntimeController
from app.gateway.runtime.diagnostic_history import DiagnosticHistory
from app.gateway.runtime.external_http import GatewayExternalHTTPTransport
from app.gateway.runtime.instance_resources import GatewayInstanceResources
from app.gateway.runtime.log_stream import RuntimeLogStreams
from app.gateway.runtime.logging_consumer import (
    RuntimeLoggingConsumer,
    logging_progress_recorder,
)
from app.gateway.runtime.port_forwarding import PortForwardManager
from app.gateway.runtime.process_logs import ProcessLogStore
from app.gateway.runtime.service_plugins.runtime import plugin_runtime_lifespan
from app.gateway.runtime.skill_sources import GatewaySkillSourceOwner
from app.gateway.runtime.user_data_observation import start_personal_observations
from app.gateway.runtime.user_files import GatewayUserFiles
from app.gateway.runtime.workspace_uploads import WorkspaceUploadProcesses
from app.gateway.runtime_proof import (
    GatewayRuntimeConfigConsumers,
    _gateway_federation_policy_payload,
    _gateway_pending_consumer_health_digests,
    _gateway_pending_runtime_consumer_stages,
    _record_owned_gateway_startup_failure,
    _refresh_federation_workspace_ports,
    _should_preserve_gateway_generation_for_handoff,
)
from app.gateway.search.service import GatewaySearchService
from app.gateway.secrets.vault import SecretVault
from app.gateway.server.bootstrap import (
    _restore_managed_local_runtimes,
    create_registry,
)
from app.gateway.server.client_actions import ClientActions
from app.gateway.server.gateway_update_units import build_gateway_update_registry
from app.gateway.server.maintenance_coordinator import (
    MaintenanceCoordinator,
    MaintenanceUnit,
)
from app.gateway.server.reverse_desktop import serve_reverse_desktop
from app.gateway.user_data import GatewayUserData, validate_user_data_source
from app.schemas.gateway.channels import ChannelNetworkProxy
from app.schemas.gateway.workspaces import GatewayWorkspaceListDTO
from app.services.business.agent_memory_receiver import MemoryReceiver
from app.services.infrastructure.agent_memory.store import AgentMemoryStore
from app.services.infrastructure.config.source_uri import installed_upgrade_inline_uri
from app.services.infrastructure.config.state import build_secret_binding_summary

logger = logging.getLogger(__name__)


async def _close_gateway_scope(scope: LifetimeScope, error: BaseException | None) -> None:
    try:
        await scope.close()
    except BaseException as close_error:
        if error is not None:
            raise BaseExceptionGroup(
                "Gateway 生命周期及关闭均失败", [error, close_error],
            ) from None
        raise


@asynccontextmanager
async def _gateway_scope_guard(scope: LifetimeScope) -> AsyncIterator[None]:
    try:
        yield
    except BaseException as error:
        await _close_gateway_scope(scope, error)
        raise
    else:
        await _close_gateway_scope(scope, None)


def _raise_shutdown_errors(errors: list[BaseException]) -> None:
    if len(errors) == 1:
        raise errors[0]
    if errors:
        raise BaseExceptionGroup("Gateway lifespan 清理失败", errors)


async def _prune_process_logs_periodically(config: Callable[[], GatewayConfig], history: DiagnosticHistory) -> None:
    store = ProcessLogStore(get_runtime_log_root())
    while True:
        logging_config = cast(dict[str, object], config().payload["logging"])
        retention = cast(dict[str, int], logging_config.get("retention", {}))
        removed = await run_sync_shielded(
            store.prune_inactive,
            max_bytes=retention.get("inactive_max_bytes", store.contract.inactive_max_bytes),
        )
        if removed:
            logger.info("清理已停止实例日志: removed=%s", removed)
        await history.prune()
        await asyncio.sleep(3600)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[dict[str, Callable[[], Awaitable[None]] | None]]:
    lifetime_scope = LifetimeScope("gateway-process")
    try:
        async with _lifespan_owned(app, lifetime_scope) as state:
            yield state
    except BaseException as error:
        if lifetime_scope.state == "open":
            await _close_gateway_scope(lifetime_scope, error)
        raise
    else:
        if lifetime_scope.state == "open":
            await _close_gateway_scope(lifetime_scope, None)


@asynccontextmanager
async def _lifespan_owned(
    app: FastAPI,
    lifetime_scope: LifetimeScope,
) -> AsyncIterator[dict[str, Callable[[], Awaitable[None]] | None]]:
    configure_application_logging(service="gateway")
    load_backyard_env()
    get_gateway_local_token()
    logger.info("Gateway 日志已初始化: gateway_root=%s", _gateway_root())
    startup_candidate_ref = os.environ.get("BACKYARD_CONFIG_CANDIDATE_REF")
    startup_handoff = bool(startup_candidate_ref)
    gateway_state = GatewayStateStore(
        path=_gateway_root() / "gateway.sqlite",
        allow_shared_processes=bool(
            startup_candidate_ref and startup_candidate_ref.strip()
        ),
    )
    lifetime_scope.register(gateway_state.close, label="gateway-state")
    gateway_id = load_or_create_gateway_id(_gateway_root() / "identity.json")
    app.state.gateway_state = gateway_state
    app.state.gateway_id = gateway_id
    app.state.client_actions = ClientActions()
    personal_store = AgentMemoryStore.personal(get_backyard_home(), gateway_id)
    lifetime_scope.register(personal_store.close, label="personal-memory")
    app.state.personal_memory = MemoryReceiver(personal_store)
    runtime_instance_id = runtime_logging_state().runtime_instance_id
    history = DiagnosticHistory(get_backyard_home(), gateway_id, runtime_instance_id)
    app.state.diagnostic_history = history
    app.state.update_registry = build_gateway_update_registry(gateway_state=gateway_state)
    app.state.secret_vault = SecretVault(_gateway_root() / "credentials" / "secrets", gateway_id=gateway_id)
    startup_generation = (
        os.environ.get("BACKYARD_CONFIG_GENERATION") or f"gateway_runtime_{uuid4().hex}"
    )
    startup_fencing_token = os.environ.get("BACKYARD_CONFIG_FENCING_TOKEN")
    try:
        gateway_config = load_gateway_config(
            state_store=gateway_state,
            startup=True,
            gateway_id=gateway_id,
        )
        upgrade_inline_uri = None if startup_handoff else installed_upgrade_inline_uri(
            gateway_config.source_details, logical_name="gateway_inline",
        )
        if upgrade_inline_uri is not None:
            upgrader = GatewayConfigReloadService(
                state_store=gateway_state, config=gateway_config, gateway_id=gateway_id,
                config_path=get_user_gateway_config_path(), local_config_path=get_user_gateway_local_config_path(),
            )
            upgrade = await upgrader.prepare_installed_upgrade_restart(inline_uri=upgrade_inline_uri)
            gateway_config = upgrader.config
            if upgrade is not None:
                startup_candidate_ref = upgrade.candidate_ref
                startup_generation = upgrade.target_generation
                startup_fencing_token = upgrade.fencing_token
                gateway_config = load_gateway_config(
                    state_store=gateway_state, startup=True, startup_restart=upgrade, gateway_id=gateway_id,
                )
        runtime_logging = cast(dict[str, object], cast(dict[str, object], gateway_config.payload["logging"])["runtime"])
        configure_application_logging(
            service="gateway", level=cast(str, runtime_logging["level"]), pretty=cast(bool, runtime_logging["pretty"]),
            revision=gateway_config.revision,
        )
    except Exception as error:
        recovery_error: Exception | None = None
        if startup_candidate_ref:
            try:
                _record_owned_gateway_startup_failure(
                    gateway_state=gateway_state,
                    gateway_id=gateway_id,
                    candidate_ref=startup_candidate_ref,
                    target_generation=startup_generation,
                    fencing_token=startup_fencing_token,
                    error=error,
                )
            except Exception as failure_error:  # noqa: BLE001 - 启动原错与失败回执原错都须保留。
                recovery_error = failure_error
        if recovery_error is not None:
            raise BaseExceptionGroup(
                "Gateway pending generation 启动失败且早期恢复状态写入失败",
                [error, recovery_error],
            ) from None
        raise
    def read_runtime_snapshot() -> GatewayConfig:
        return app.state.gateway_config

    def write_runtime_snapshot(config: GatewayConfig) -> None:
        app.state.gateway_config = config

    write_runtime_snapshot(gateway_config)
    registry = await create_registry(
        gateway_config,
        state_store=gateway_state,
        preserve_existing_managed_runtimes=startup_handoff,
        runtime_config_provider=read_runtime_snapshot,
    )
    runtime_generation_record = None
    pending_promotion_committed = False
    preserve_runtime_for_handoff: Callable[[], bool] = lambda: startup_handoff

    def runtime_preservation() -> Literal["none", "adopted", "all"]:
        if not preserve_runtime_for_handoff():
            return "none"
        return "adopted" if startup_handoff and not pending_promotion_committed else "all"

    async def close_registry() -> None:
        preserve = runtime_preservation()
        await run_sync_shielded(
            registry.close,
            preserve_workspace_backends=preserve == "all",
            detach_adopted_managed_processes=preserve == "adopted",
        )
        if (
            preserve == "all"
            and runtime_generation_record is not None
            and runtime_generation_record.state == "active"
        ):
            gateway_state.update_gateway_runtime_generation(
                generation_id=startup_generation,
                expected_state="active",
                state="closed",
                listener_state="closed",
            )

    lifetime_scope.register(close_registry, label="registry")
    app.state.registry = registry
    user_data = GatewayUserData(registry, gateway_config.user_data)
    app.state.user_data = user_data
    app.state.user_data_management = GatewayUserDataManagement(
        gateway_id, user_data, personal_store, GatewayUserFiles(get_backyard_home(), gateway_id), UserDataWrites(gateway_state),
    )
    lifetime_scope.register(user_data.close, label="user-data")
    registry.diagnostic_events = history.events
    lifetime_scope.register(history.events.scope.close, label="diagnostic-event-watchers")
    upload_processes = WorkspaceUploadProcesses(_gateway_root() / "file-receivers")
    lifetime_scope.register(upload_processes.close, label="workspace-upload-processes")
    app.state.workspace_upload_processes = upload_processes

    async def apply_committed_config(config: GatewayConfig) -> None:
        user_data.apply(config.user_data)
        settings = RuntimeObservationSettings.from_gateway_config(config.payload)
        await instance_resources.pause()
        await runtime_observation.apply(settings, config.revision)
        await instance_resources.apply(settings.statistics)
        await service_plugins.apply(config.payload, config.revision)
        channel_service.on_bindings_applied()
        maintenance.schedule("bundled_plugin_retention")

    def apply_source_config(candidate: GatewayConfig, previous: GatewayConfig) -> None:
        if read_runtime_snapshot() is not previous:
            raise RuntimeError("Gateway 运行快照已变化，拒绝覆盖来源定义")
        write_runtime_snapshot(candidate)

    gateway_config_reload = GatewayConfigReloadService(
        state_store=gateway_state,
        config=gateway_config,
        config_path=get_user_gateway_config_path(),
        local_config_path=get_user_gateway_local_config_path(),
        on_runtime_config=lambda candidate, previous, fencing_token, fence_check: (
            runtime_config_consumers.apply(candidate, previous, fencing_token, fence_check)
        ),
        gateway_id=gateway_id,
        on_committed_config=apply_committed_config,
        validate_user_data_source=lambda source: validate_user_data_source(registry, source),
        on_source_config=apply_source_config,
    )
    from app.services.infrastructure.config.plugin_private_inputs import (
        private_input_references,
    )

    def remove_released_gateway_plugin_inputs(candidates: object) -> None:
        references = private_input_references(candidates)
        if not references:
            return
        source_payloads: dict[str, dict[str, object]] = {}
        gateway_config_reload._source_config(payloads=source_payloads)
        active = gateway_state.get_active_config_snapshot("gateway")
        pending = gateway_state.list_pending_config_candidates(config_domain="gateway")
        retained_values: list[object] = [gateway_config_reload.config.payload]
        retained_values.extend(source_payloads.values())
        if active is not None:
            retained_values.append(active.payload)
        retained_values.extend(record.payload for record in pending)
        owner = service_plugins.private_inputs
        owner.remove_unreferenced(candidates=references, retained=tuple(
            reference for value in retained_values for reference in private_input_references(value)
        ))

    gateway_config_reload._remove_released_plugin_private_inputs = remove_released_gateway_plugin_inputs
    app.state.gateway_config_reload = gateway_config_reload
    federation_policy = FederationPolicyStore(
        initial=_gateway_federation_policy_payload(gateway_config)
    )
    federation_control = FederationControlStore(
        database=federation_control_database(gateway_root=_gateway_root())
    )
    lifetime_scope.register(federation_control.close, label="federation-control-store")
    app.state.federation_credential_store = FederationCredentialStore(
        storage_path=_gateway_root() / "credentials" / "federation.json"
    )
    app.state.federation_gateway_root = _gateway_root()
    app.state.federation_control_store = federation_control
    async def federation_inventory() -> GatewayWorkspaceListDTO:
        return await registry.workspace_directory(check_health=False)

    preserve_handoff: bool | None = None

    def should_preserve_for_handoff() -> bool:
        nonlocal preserve_handoff
        if preserve_handoff is None:
            preserve_handoff = _should_preserve_gateway_generation_for_handoff(
                gateway_state=gateway_state,
                gateway_config_reload=gateway_config_reload,
                startup_candidate_ref=startup_candidate_ref if startup_handoff else None,
                generation_id=startup_generation,
            )
        return preserve_handoff

    preserve_runtime_for_handoff = should_preserve_for_handoff

    def observation_processes() -> Iterator[tuple[str, int]]:
        yield "gateway", os.getpid()
        for owner in registry.backend_owners():
            if owner.process is not None and owner.process.is_alive():
                yield "backend", owner.process.pid
        for slot in service_plugins.slots.values():
            if slot.process is not None and slot.process.is_alive():
                yield "plugin", slot.process.pid

    # Gateway 代理本机工作区时必须直连，不能把本地后端请求送入用户的 HTTP 代理。
    external_http = GatewayExternalHTTPTransport(app.state.secret_vault)
    runtime_settings = RuntimeObservationSettings.from_gateway_config(gateway_config.payload)
    async with (
        RuntimeLogStreams().lifespan() as log_streams,
        httpx.AsyncClient(timeout=None, trust_env=False) as http_client,
        httpx.AsyncClient(timeout=60, trust_env=False,
                          transport=external_http) as external_http_client,
        GatewaySkillSourceOwner(
            gateway_id=gateway_id, skills_root=get_backyard_home() / "skills",
            update_policy=gateway_config.local_skill_updates,
            sources=gateway_config.skill_sources,
            external_http_client=external_http_client,
        ).lifespan() as skill_source_owner,
        plugin_runtime_lifespan(
            secret_vault=app.state.secret_vault,
            home=get_backyard_home(), gateway_id=gateway_id,
            skill_sources=skill_source_owner,
            workspace_root=registry.local_workspace_root,
            payload=lambda: gateway_config_reload.config.payload,
            revision=lambda: gateway_config_reload.config.revision,
            preserve=runtime_preservation,
        ) as service_plugins,
        RuntimeObservation(
            instance_id=runtime_instance_id,
            revision=gateway_config.revision,
            settings=runtime_settings,
            processes=observation_processes, sink=history,
        ) as runtime_observation,
        GatewayInstanceResources(
            runtime_instance_id, runtime_settings.statistics, process_roots=observation_processes,
            on_sample=history.instance_sample,
        ) as instance_resources,
        _gateway_scope_guard(lifetime_scope),
    ):
        await external_http.start(gateway_config.payload["network"])
        listener_scope = lifetime_scope.child("gateway-listener")
        app.state.realtime_subscriptions = listener_scope.child("gateway-realtime-subscriptions")
        app.state.runtime_observation = runtime_observation
        app.state.gateway_instance_resources = instance_resources
        app.state.runtime_log_streams = log_streams
        app.state.external_http_transport = external_http
        app.state.skill_source_owner = skill_source_owner
        app.state.http_client = http_client
        app.state.service_plugins = service_plugins
        service_plugins.diagnostic_events = history.events
        plugin_installations = PluginInstallations(gateway_id, service_plugins.packages, gateway_state,
            external_http_client, configuration=lambda: gateway_config_reload.config.payload)
        lifetime_scope.register(plugin_installations.close, label="plugin-installations")
        app.state.plugin_installations = plugin_installations
        app.state.external_http_client = external_http_client
        workspace_plugin_bindings = WorkspacePluginBindings(registry, service_plugins)
        app.state.workspace_plugin_bindings = workspace_plugin_bindings
        retention = BundledPackageRetention(
            load_bundled_plugin_versions(), config_reload=gateway_config_reload, registry=registry,
            state_store=gateway_state, workspace_bindings=workspace_plugin_bindings,
            runtime=service_plugins, skill_sources=skill_source_owner,
        )
        app.state.plugin_package_retention = retention
        maintenance = MaintenanceCoordinator()
        # 无内置清单时 collect(automatic=True) 立即返回空结果，保留唯一调度路径。
        maintenance.register(MaintenanceUnit("bundled_plugin_retention", retention.run_once))
        app.state.maintenance_coordinator = maintenance
        workspace_plugin_bindings.on_references_changed = partial(
            maintenance.schedule, "bundled_plugin_retention",
        )
        app.state.workspace_navigation_store = WorkspaceNavigationStore(
            storage_path=_gateway_root() / "navigation" / "workspace-tree.json"
        )
        catalog_search = GatewaySessionCatalogSearchService(
            registry=registry,
            http_client=http_client,
            cache_dir=_gateway_root() / "indexes" / "session-catalogs",
            refresh_interval_seconds=(
                gateway_config.session_catalog_refresh_interval_seconds
            ),
            max_concurrency=gateway_config.session_catalog_max_concurrency,
            request_timeout_seconds=(
                gateway_config.session_catalog_request_timeout_seconds
            ),
        )
        app.state.session_catalog_search_service = catalog_search
        app.state.search_service = GatewaySearchService(
            registry, app.state.workspace_navigation_store, http_client, gateway_id=gateway_id,
            catalog_mirror=catalog_search,
        )
        skill_port = GatewaySkillSourcePort(owner=skill_source_owner, registry=registry,
                                            workspace_bindings=workspace_plugin_bindings.current_snapshot)
        app.state.skill_source_port = skill_port
        app.state.federation_rpc_service = FederationRpcService(
            gateway_id=gateway_id,
            policy_store=federation_policy,
            control_store=federation_control,
            signing_key=load_or_create_signing_key(_gateway_root()),
            session_main=WorkspaceSessionMainPort(
                http_client=app.state.http_client, inventory_provider=federation_inventory,
                skill_source_owner=skill_source_owner, search_service=app.state.search_service,
                registry=registry,
            ),
            credential_store=app.state.federation_credential_store,
            spoke_directory=FederationSpokeDirectory(provider=lambda: registered_spokes(registry)),
            gateway_skill_sources=skill_port,
            reverse_access=registry.authorize_reverse_access,
            admit_rpc=registry.admit_rpc,
            desktop_handler=partial(serve_reverse_desktop, app),
        )
        app.state.federation_channel_owner = FederationChannelOwner(
            registry=registry, credentials=app.state.federation_credential_store,
            gateway_root=_gateway_root(), service=app.state.federation_rpc_service,
            log_dir=get_runtime_log_root(),
            health_request_timeout_seconds=gateway_config.gateway_process_health_request_timeout_seconds,
            health_poll_interval_seconds=gateway_config.gateway_process_health_poll_interval_seconds,
        )
        # 工作区注册/注销必须让联邦只读端口随之更新；接在 registry 的单点 commit
        # 观察者上，任一注册/注销入口（新建、删除、远程投影、配置 batch）都立即生效。
        registry.add_commit_observer(
            lambda: _refresh_federation_workspace_ports(
                app.state.federation_rpc_service, registry
            )
        )
        _refresh_federation_workspace_ports(app.state.federation_rpc_service, registry)
        async def reconcile_runtime_dependents() -> None:
            await upload_processes.reconcile({
                target.workspace_id for target in registry.targets()
                if target.connection_kind == "local"
            })
            await workspace_plugin_bindings.reconcile()

        runtime_controller = GatewayWorkspaceRuntimeController(
            registry=registry,
            project_root=get_project_root(),
            log_dir=get_runtime_log_root(),
            on_registry_reconciled=reconcile_runtime_dependents,
            health_request_timeout_seconds=(
                gateway_config.gateway_process_health_request_timeout_seconds
            ),
            health_poll_interval_seconds=(
                gateway_config.gateway_process_health_poll_interval_seconds
            ),
            connection_drain_timeout_seconds=(
                gateway_config.gateway_process_connection_drain_timeout_seconds
            ),
        )
        app.state.workspace_runtime_controller = runtime_controller
        runtime_config_consumers = GatewayRuntimeConfigConsumers(
            registry=registry, state_store=gateway_state, external_http=external_http,
            service_plugins=service_plugins, skill_sources=skill_source_owner,
            catalog=catalog_search, controller=runtime_controller, federation_policy=federation_policy,
            read_snapshot=read_runtime_snapshot, write_snapshot=write_runtime_snapshot,
        )
        # 事件流会长期占用到工作区后端的连接。单独使用一个连接池，避免大量
        # 会话事件流耗尽普通 API 请求的连接额度，导致 bootstrap 等请求排队。
        app.state.streaming_http_client = httpx.AsyncClient(
            timeout=None,
            trust_env=False,
            limits=httpx.Limits(
                max_connections=1000,
                max_keepalive_connections=100,
            ),
        )
        lifetime_scope.register(app.state.streaming_http_client.aclose, label="streaming-http-client")
        app.state.personal_observations = await start_personal_observations(
            gateway_id, get_backyard_home(), personal_store, user_data, listener_scope.child("personal-observations"),
        )
        channel_state = ChannelStateOwner(gateway_state)
        channel_configuration = ChannelAccountConfigurationOwner(
            reload=gateway_config_reload,
            runtime=service_plugins,
        )
        channel_workspace = ChannelWorkspaceBridge(
            registry=registry,
            client=app.state.streaming_http_client,
        )

        def channel_network_proxy() -> ChannelNetworkProxy | None:
            network = gateway_config_reload.config.payload.get("network")
            if not isinstance(network, dict):
                raise TypeError("Gateway active 配置缺少 network 对象")
            proxy = network.get("proxy")
            if not isinstance(proxy, dict):
                raise TypeError("Gateway active 配置缺少 network.proxy 对象")
            mode = proxy.get("mode")
            if mode in {"direct", "environment"}:
                return None
            if mode != "explicit" or not isinstance(proxy.get("url"), str):
                raise ValueError("Gateway active 代理配置模式或 URL 无效")
            return ChannelNetworkProxy(proxy_url=proxy["url"])

        channel_service = ChannelService(
            gateway_id=gateway_id,
            state=channel_state,
            configuration=channel_configuration,
            workspace=channel_workspace,
            network_proxy=channel_network_proxy,
        )
        channel_runtime = ChannelPluginRuntimeBridge(
            runtime=service_plugins,
            network_proxy=channel_network_proxy,
            on_event=channel_service.on_event,
            on_statuses=channel_service.on_statuses,
            on_runtime_change=channel_service.on_runtime_change,
            preserve_for_handoff=should_preserve_for_handoff,
        )
        channel_service.bind_runtime(channel_runtime)
        service_plugins.contribution_hooks = channel_runtime
        app.state.channel_service = channel_service

        async def close_channels() -> None:
            errors: list[Exception] = []
            try:
                await channel_runtime.close()
            except Exception as error:  # noqa: BLE001 — 回复观察仍须继续释放。
                errors.append(error)
            try:
                await channel_service.close()
            except Exception as error:  # noqa: BLE001 — 两个 owner 的失败都须保留。
                errors.append(error)
            if errors:
                raise ExceptionGroup("Gateway 通道 owner 未完整关闭", errors)

        listener_scope.register(close_channels, label="channels")
        # 交接会使用通道贡献入口，结清后才关闭通道观察。
        listener_scope.register(workspace_plugin_bindings.close, label="workspace-plugin-bindings")
        listener_scope.register(app.state.federation_channel_owner.stop, label="federation-channels")
        skill_port.user_skills = GatewayUserSkillLink(skill_source_owner, app.state.federation_rpc_service, user_data)
        listener_scope.register(skill_port.user_skills.close, label="user-skills")
        listener_scope.register(catalog_search.stop, label="catalog-search")
        # 配置应用会验收目录消费者，须在目录关闭之前排空。
        listener_scope.register(gateway_config_reload.stop, label="config-reload")

        app.state.gateway_resource_catalog_service = GatewayResourceCatalogService(
            registry=registry,
            http_client=app.state.http_client,
        )
        default_target = registry.local_default_workspace()
        default_workspace_id = default_target.workspace_id if default_target is not None else ""
        active_workspace_key = registry.active_workspace
        active_workspace_target = (
            registry.resolve(active_workspace_key)
            if active_workspace_key is not None and registry.has_target(active_workspace_key)
            else None
        )
        logger.info(
            "Gateway 启动恢复计划: active_workspace_key=%s, workspace_id=%s, managed=%s, "
            "desired_running=%s, has_runtime=%s",
            active_workspace_key,
            active_workspace_target.workspace_id if active_workspace_target else None,
            active_workspace_target.managed if active_workspace_target else None,
            active_workspace_target.desired_running if active_workspace_target else None,
            (
                registry.has_runtime(active_workspace_target.key)
                if active_workspace_target is not None
                else None
            ),
        )
        listener_ready = asyncio.Event()
        startup_ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        startup_ready.add_done_callback(lambda result: None if result.cancelled() else result.exception())
        app.state.http_startup_ready = startup_ready

        active_ids = (
            {active_workspace_target.workspace_id}
            if active_workspace_target is not None and active_workspace_target.connection_kind == "local"
            and (active_workspace_target.desired_running or not active_workspace_target.managed)
            and not registry.has_runtime(active_workspace_target.key)
            else set()
        )
        remaining_ids: set[str] = set()
        for owner in registry.backend_owners():
            members = set(owner.contract.workspace_ids)
            if not all(registry.resolve(member).desired_running for member in members):
                continue
            if owner.process is not None and owner.process.is_alive() and owner.error is None:
                continue
            (active_ids if members & active_ids else remaining_ids).update(members)
        bootstrap = registry.bootstrap_workspace()
        if bootstrap is not None and not bootstrap.managed and not bootstrap.connection_error:
            (active_ids if bootstrap.workspace_id in active_ids else remaining_ids).add(bootstrap.workspace_id)
        registry.begin_workspace_startup(active_ids | remaining_ids)

        async def restore_after_listener(*, selected: set[str] | None, pending: set[str]) -> None:
            def settled(workspace_ids: set[str]) -> None:
                finished = pending & workspace_ids
                pending.difference_update(finished)
                registry.finish_workspace_startup(finished)

            try:
                await listener_ready.wait()
                await _restore_managed_local_runtimes(
                    registry=registry, default_workspace_id=default_workspace_id,
                    gateway_config=gateway_config, only_workspace_ids=selected,
                    exclude_workspace_ids=active_ids if selected is None else None,
                    preserve_existing_managed_runtimes=startup_handoff,
                    on_settled=settled,
                )
            finally:
                settled(set(pending))

        active_runtime_restore_task = listener_scope.start_task(
            lambda: restore_after_listener(selected=active_ids, pending=set(active_ids)),
            label="active-workspace-restore",
        ) if active_ids else None
        managed_runtime_restore_task = listener_scope.start_task(
            lambda: restore_after_listener(selected=None, pending=set(remaining_ids)),
            label="managed-workspace-restore",
        )
        app.state.managed_runtime_restore_task = managed_runtime_restore_task
        pending = None
        pending_consumer_result: GatewayRuntimeConsumerApplyResult | None = None
        try:
            await catalog_search.start()
            if not startup_candidate_ref:
                await gateway_config_reload.start()
            lifetime_scope.start_task(
                lambda: _prune_process_logs_periodically(lambda: gateway_config_reload.config, history),
                label="process-log-prune",
            )
            app.state.attach_frontend_urls = {}
            active_snapshot = gateway_state.get_active_config_snapshot("gateway")
            if active_snapshot is None:
                raise RuntimeError("Gateway 启动后缺少 active config snapshot")
            secret_bindings = build_secret_binding_summary(gateway_config.payload)
            secret_binding_digest = hashlib.sha256(
                json.dumps(
                    secret_bindings,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            pending_candidate_id = None
            pending_revision = None
            loaded_source = "active"
            pending_apply_claim = None
            pending_apply_journal = None
            intent = None
            if startup_candidate_ref:
                intent = gateway_state.get_gateway_restart_intent(
                    candidate_ref=startup_candidate_ref
                )
                if intent is None:
                    raise RuntimeError(
                        f"Gateway pending 启动缺少 restart intent: {startup_candidate_ref}"
                    )
                pending_candidate_id = intent.candidate_id
                pending = gateway_state.get_pending_config_candidate(
                    config_domain="gateway",
                    candidate_id=intent.candidate_id,
                )
                if pending is None:
                    raise RuntimeError(
                        f"Gateway pending 启动缺少 candidate: {intent.candidate_id}"
                    )
                pending = gateway_config_reload.begin_pending_restart(
                    candidate_ref=startup_candidate_ref
                )
                pending_apply_claim = gateway_state.get_config_apply_claim(
                    config_domain="gateway"
                )
                if pending_apply_claim is None:
                    raise RuntimeError("Gateway pending 启动缺少 apply claim")
                pending_apply_journal = gateway_state.get_config_apply_journal(
                    apply_id=pending_apply_claim.apply_id
                )
                if (
                    pending_apply_journal is None
                    or pending_apply_journal.registry_revision is None
                ):
                    raise RuntimeError("Gateway pending 启动缺少 registry CAS 基线")
                pending_revision = pending.pending_revision
                loaded_source = "pending"
            wait_for_previous_gateway = None
            if startup_handoff and intent is not None and intent.old_generation is not None:
                previous_gateway = gateway_state.get_gateway_runtime_generation(generation_id=intent.old_generation)
                if previous_gateway is None or previous_gateway.process_id in {None, os.getpid()}:
                    raise RuntimeError("Gateway 换代缺少旧端口转发 owner 的进程身份")
                assert previous_gateway.process_id is not None
                wait_for_previous_gateway = partial(
                    wait_process_exit, previous_gateway.process_id, started_by=previous_gateway.created_at.timestamp(),
                )
            port_forward_manager = PortForwardManager(
                registry=registry,
                storage_path=_gateway_root() / "port-forwards.json",
                log_dir=get_runtime_log_root(),
                wait_for_previous_owner=wait_for_previous_gateway,
            )
            listener_scope.register(port_forward_manager.close, label="port-forward-manager")
            app.state.port_forward_manager = port_forward_manager
            if wait_for_previous_gateway is None:
                await port_forward_manager.restore()
            runtime_generation_record = gateway_state.record_gateway_runtime_generation(
                generation_id=startup_generation,
                process_id=os.getpid(),
                loaded_source=loaded_source,
                candidate_id=pending_candidate_id,
                active_revision=active_snapshot.active_revision,
                pending_revision=pending_revision,
                candidate_digest=(
                    pending.candidate_digest
                    if startup_candidate_ref and pending is not None
                    else None
                ),
                effective_digest=gateway_config.revision,
                secret_binding_digest=secret_binding_digest,
                fencing_token=None,
                listener_state="reserved",
                state="starting",
            )
            await service_plugins.adopt()
            startup_error: BaseException | None = None
            shutdown_requested = False
            startup_callback_task: asyncio.Task[None] | None = None
            startup_phase = "not-started"
            cancellable_startup_phases = {
                "service-plugins",
                "channels",
                "runtime-restore",
            }

            async def after_http_startup() -> None:
                nonlocal startup_callback_task, startup_error
                if shutdown_requested:
                    if not startup_ready.done():
                        startup_ready.set_exception(
                            RuntimeError("Gateway 在 listener 启动完成前关闭")
                        )
                    return
                current = asyncio.current_task()
                if current is None:
                    raise RuntimeError("Gateway listener 启动回调缺少当前任务")
                startup_callback_task = current
                try:
                    await finish_startup()
                    await history.events.resume_gateway()
                except asyncio.CancelledError:
                    if shutdown_requested:
                        if not startup_ready.done():
                            startup_ready.set_exception(
                                RuntimeError("Gateway 在 listener 启动完成前关闭")
                            )
                        return
                    raise
                except BaseException as error:
                    startup_error = error
                    if not startup_ready.done():
                        startup_ready.set_exception(error)
                    raise
                else:
                    if not startup_ready.done():
                        startup_ready.set_result(None)
                    # 工作区按实际交接另行触发；不可达的 Backend 不阻塞 Gateway 作用域回收。
                    maintenance.schedule("bundled_plugin_retention")
                    listener_scope.start_task(maintenance.run, label="maintenance-coordinator")
                finally:
                    startup_callback_task = None

            async def finish_startup() -> None:
                nonlocal pending_consumer_result, pending_promotion_committed
                nonlocal runtime_generation_record, startup_phase
                startup_phase = "service-plugins"
                await service_plugins.apply(gateway_config_reload.config.payload, gateway_config_reload.config.revision)
                if shutdown_requested:
                    raise asyncio.CancelledError
                startup_phase = "channels"
                await channel_service.start()
                if shutdown_requested:
                    raise asyncio.CancelledError
                workspace_plugin_bindings.start()
                if startup_candidate_ref:
                    listener_ready.set()
                    startup_phase = "runtime-restore"
                    async with asyncio.timeout(120):
                        await asyncio.gather(*(asyncio.shield(task) for task in
                            (active_runtime_restore_task, managed_runtime_restore_task) if task is not None))
                    if shutdown_requested:
                        raise asyncio.CancelledError
                    # consumer apply 可能已产生外部提交，进入此阶段后只能等待原 owner 结算。
                    startup_phase = "runtime-settlement"
                    if pending_apply_claim is None or intent is None:
                        raise RuntimeError("Gateway pending 启动缺少已验证的 owner 与 claim")
                    claim = pending_apply_claim
                    if pending_apply_journal is None:
                        raise RuntimeError("Gateway pending 启动缺少 apply journal")
                    if pending_apply_journal.registry_revision is None:
                        raise RuntimeError("Gateway pending 启动缺少 registry CAS 基线")
                    registry_baseline = gateway_state.rebase_config_apply_registry_revision(
                        apply_id=pending_apply_claim.apply_id,
                        expected_registry_revision=pending_apply_journal.registry_revision,
                    )
                    def assert_pending_apply_claim() -> None:
                        gateway_state.assert_config_apply_claim(
                            config_domain="gateway",
                            apply_id=claim.apply_id,
                            fencing_token=claim.fencing_token,
                        )

                    pending_consumer_transaction = GatewayRuntimeConsumerTransaction(
                        (RuntimeLoggingConsumer(
                            registry=registry, candidate=gateway_config, generation=startup_generation,
                            fencing_token_digest=runtime_fencing_token_digest(claim.fencing_token),
                            fence_check=assert_pending_apply_claim,
                            record=logging_progress_recorder(gateway_state, claim.fencing_token),
                            service_plugins=service_plugins,
                        ).stage(), *_gateway_pending_runtime_consumer_stages(
                            registry=registry, port_forward_manager=port_forward_manager,
                            generation=startup_generation,
                            fencing_token_digest=runtime_fencing_token_digest(pending_apply_claim.fencing_token) or "",
                            fence_check=assert_pending_apply_claim,
                        ))
                    )
                    pending_consumer_result = await pending_consumer_transaction.apply()
                    await pending_consumer_result.promote()
                    for consumer_id in ("registry-batch", "ssh-tunnel-proxy", "workspace-process", "remote-projection"):
                        gateway_state.append_config_apply_side_effect(
                            apply_id=claim.apply_id,
                            side_effect={"resource": consumer_id, "action": "generation_handoff",
                                         "status": "succeeded", "generation": startup_generation},
                        )
                    gateway_state.rebase_config_apply_registry_revision(
                        apply_id=claim.apply_id,
                        expected_registry_revision=registry_baseline,
                    )
                    registry.assert_runtime_consumers_healthy()
                    port_forward_manager.assert_healthy()
                    catalog_search.assert_healthy()
                    runtime_controller.assert_health_controller_healthy()
                    consumer_health_digests = _gateway_pending_consumer_health_digests(
                        registry=registry, port_forward_manager=port_forward_manager,
                        catalog=catalog_search, controller=runtime_controller,
                        generation=startup_generation,
                        fencing_token_digest=(
                            runtime_fencing_token_digest(claim.fencing_token) or ""
                        ),
                    )
                    health_proof = gateway_config_reload.build_pending_restart_health_proof(
                        candidate_ref=startup_candidate_ref,
                        generation=startup_generation,
                        consumer_health_digests=consumer_health_digests,
                    )
                    runtime_generation_record = gateway_state.record_gateway_runtime_generation(
                        generation_id=startup_generation,
                        process_id=os.getpid(),
                        loaded_source="pending",
                        candidate_id=pending_candidate_id,
                        active_revision=active_snapshot.active_revision,
                        pending_revision=pending_revision,
                        candidate_digest=(
                            pending.candidate_digest if pending is not None else None
                        ),
                        effective_digest=gateway_config.revision,
                        secret_binding_digest=secret_binding_digest,
                        fencing_token=claim.fencing_token,
                        listener_state="reserved",
                        state="healthy",
                        health_proof=health_proof,
                    )
                    try:
                        gateway_config_reload.record_pending_restart_proof(
                            candidate_ref=startup_candidate_ref,
                            health_proof=health_proof,
                            runtime_generation_id=startup_generation,
                            old_generation_id=intent.old_generation,
                        )
                        pending_promotion_committed = True
                        runtime_generation_record = (
                            gateway_state.get_gateway_runtime_generation(
                                generation_id=startup_generation
                            )
                        )
                        if runtime_generation_record is None:
                            raise RuntimeError(
                                "Gateway pending promotion 后缺少 runtime generation"
                            )
                    except Exception as promotion_error:
                        if pending_promotion_committed:
                            raise
                        if runtime_generation_record is not None:
                            try:
                                gateway_state.close_gateway_runtime_generation(
                                    generation_id=startup_generation,
                                    expected_states=("starting", "healthy"),
                                    fencing_token=claim.fencing_token,
                                )
                            except Exception as rollback_error:  # noqa: BLE001 - 提升原错与关闭原错都须保留。
                                raise ExceptionGroup(
                                    "Gateway pending generation 提升及关闭均失败",
                                    [promotion_error, rollback_error],
                                ) from None
                        raise
                else:
                    startup_phase = "runtime-settlement"
                    startup_logging_result = await GatewayRuntimeConsumerTransaction((RuntimeLoggingConsumer(
                        registry=registry, candidate=gateway_config, generation=startup_generation,
                        fencing_token_digest=None, fence_check=None, record=lambda detail: None,
                        service_plugins=service_plugins,
                    ).stage(),)).apply()
                    await startup_logging_result.finalize()
                    runtime_generation_record = gateway_state.update_gateway_runtime_generation(
                        generation_id=startup_generation,
                        expected_state="starting",
                        state="active",
                        listener_state="serving",
                    )
                if pending_consumer_result is not None:
                    await pending_consumer_result.finalize()
                    pending_consumer_result = None
                if startup_candidate_ref:
                    await gateway_config_reload.start()
                if wait_for_previous_gateway is not None:
                    # Launcher 先切换入口再关闭前代；候选就绪不能等前代退出。
                    listener_scope.start_task(port_forward_manager.restore, label="port-forward-handoff")
                listener_ready.set()
                await app.state.federation_channel_owner.start()
                startup_phase = "finished"

            async def before_http_shutdown() -> None:
                nonlocal shutdown_requested
                shutdown_requested = True
                # Launcher 等待 Gateway 正常退出 150 秒，预留最后 5 秒给剩余资源和解释器。
                service_plugins.begin_shutdown(time.monotonic() + 145)
                startup_task = startup_callback_task
                if (
                    startup_task is not None
                    and not startup_task.done()
                    and startup_phase in cancellable_startup_phases
                ):
                    startup_task.cancel()
                if startup_task is not None and startup_task is not asyncio.current_task():
                    await asyncio.shield(
                        asyncio.gather(startup_task, return_exceptions=True)
                    )
                errors: list[BaseException] = []
                try:
                    await listener_scope.close()
                except BaseException as error:  # noqa: BLE001 - Backend 原 owner 仍须继续退出。
                    errors.append(error)
                try:
                    preserve = runtime_preservation()
                    if preserve != "all":
                        # Backend 清理资源仍经 Gateway；监听与插件必须存活到实际退出。
                        async with registry.backend_topology_lock:
                            for owner in registry.backend_owners():
                                async with owner.lock:
                                    if preserve == "adopted" and owner.adopted:
                                        continue
                                    try:
                                        await run_sync_shielded(owner.close)
                                    except BaseException as error:  # noqa: BLE001 — 全部原 owner 退出后汇总清理失败。
                                        errors.append(error)
                finally:
                    # 客户端断开不会取消普通 HTTP 长轮询；交回等待但不提前关闭 Skill 文件 owner。
                    skill_source_owner.stop_publication_waits()
                _raise_shutdown_errors(errors)

            yield {"after_http_startup": after_http_startup, "before_http_shutdown": before_http_shutdown}
            if startup_error is not None:
                raise startup_error
        except BaseException as error:
            recovery_errors: list[BaseException] = []
            if pending_consumer_result is not None and not pending_promotion_committed:
                try:
                    await pending_consumer_result.rollback()
                except BaseException as rollback_error:  # noqa: BLE001 — 补偿失败仍须继续结算并保留原异常。
                    recovery_errors.append(rollback_error)
                finally:
                    try:
                        await pending_consumer_result.finalize()
                    except BaseException as finalize_error:  # noqa: BLE001 — 独立保留释放失败，不能覆盖应用或补偿错误。
                        recovery_errors.append(finalize_error)
                    finally:
                        pending_consumer_result = None
            if startup_candidate_ref and not pending_promotion_committed:
                try:
                    gateway_config_reload.record_pending_restart_failure(
                        candidate_ref=startup_candidate_ref,
                        target_generation=startup_generation,
                        fencing_token=startup_fencing_token or "",
                        error=error,
                    )
                except BaseException as failure_error:  # noqa: BLE001 - 启动原错与结算原错都须保留。
                    recovery_errors.append(failure_error)
            if runtime_generation_record is not None:
                try:
                    runtime_generation_record = gateway_state.update_gateway_runtime_generation(
                        generation_id=startup_generation,
                        expected_state=runtime_generation_record.state,
                        state="failed",
                        listener_state="closed",
                    )
                except BaseException as generation_error:  # noqa: BLE001 - 启动原错与状态结算原错都须保留。
                    recovery_errors.append(generation_error)
            if recovery_errors:
                raise BaseExceptionGroup("Gateway 启动失败且恢复不完整", [error, *recovery_errors]) from None
            raise
        finally:
            active_error = sys.exception()
            shutdown_errors: list[BaseException] = []
            if pending_consumer_result is not None:
                try:
                    await pending_consumer_result.finalize()
                except BaseException as finalize_error:  # noqa: BLE001 - 继续结算 generation 状态。
                    shutdown_errors.append(finalize_error)
                pending_consumer_result = None
            if (
                runtime_generation_record is not None
                and runtime_generation_record.state
                in {
                    "starting",
                    "healthy",
                    "active",
                }
            ):
                try:
                    if (
                        runtime_generation_record.state == "active"
                        and should_preserve_for_handoff()
                    ):
                        runtime_generation_record = gateway_state.update_gateway_runtime_generation(
                            generation_id=startup_generation,
                            expected_state="active",
                            state="active",
                            listener_state="draining",
                        )
                    else:
                        gateway_state.update_gateway_runtime_generation(
                            generation_id=startup_generation,
                            expected_state=runtime_generation_record.state,
                            state="closed",
                            listener_state="closed",
                        )
                except BaseException as generation_error:  # noqa: BLE001 - 与其它收尾错误共同返回。
                    shutdown_errors.append(generation_error)
            if active_error is not None and shutdown_errors:
                raise BaseExceptionGroup(
                    "Gateway lifespan 失败且结算不完整",
                    [active_error, *shutdown_errors],
                ) from None
            _raise_shutdown_errors(shutdown_errors)
