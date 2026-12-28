from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

import app.gateway.lifespan as gateway_lifespan
from app.gateway.config import GatewayConfig
from app.gateway.runtime.consumer_protocol import (
    GatewayRuntimeConsumerStage,
    GatewayRuntimeHealthProof,
)


class _TrackedTransport(httpx.MockTransport):
    def __init__(self, events: list[str], index: int) -> None:
        def unexpected_request(request: httpx.Request) -> httpx.Response:
            raise AssertionError(f"生命周期测试不应发送 HTTP 请求: {request.url}")

        super().__init__(unexpected_request)
        self.events = events
        self.index = index
        self.close_calls = 0

    async def aclose(self) -> None:
        self.close_calls += 1
        self.events.append(f"pool-close-{self.index}")
        await super().aclose()


class _ControlStore:
    def __init__(self, *, database: object) -> None:
        self.database = database

    def close(self) -> None:
        pass


@dataclass
class _LifespanCase:
    app: FastAPI
    gateway_state: Mock
    registry: Mock
    clients: list[httpx.AsyncClient]
    transports: list[_TrackedTransport]
    events: list[str]
    channel_owner: Mock
    retired_log: Path


@pytest.fixture
def lifespan_case(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _LifespanCase:
    clients: list[httpx.AsyncClient] = []
    transports: list[_TrackedTransport] = []
    events: list[str] = []
    original_client = httpx.AsyncClient

    def client_factory(**kwargs: object) -> httpx.AsyncClient:
        if "transport" in kwargs or "mounts" in kwargs:
            return original_client(**kwargs)
        transport = _TrackedTransport(events, len(clients))
        client = original_client(transport=transport, **kwargs)
        clients.append(client)
        transports.append(transport)
        return client

    def drain(name: str) -> None:
        if clients:
            assert not clients[0].is_closed
        events.append(name)

    def service(name: str) -> Mock:
        return Mock(start=AsyncMock(), stop=AsyncMock(side_effect=lambda: drain(name)))

    state = Mock()
    state.get_active_config_snapshot.return_value = SimpleNamespace(active_revision=1)
    state.record_gateway_runtime_generation.return_value = SimpleNamespace(state="starting")
    state.update_gateway_runtime_generation.side_effect = lambda **kwargs: SimpleNamespace(state=kwargs["state"])
    state.close.side_effect = lambda: drain("state")
    registry = Mock(gateway_id="gateway_" + "a" * 32, active_workspace=None, active_workspace_dto=None)
    registry.targets.return_value = ()
    registry.backend_owners.return_value = ()
    registry.bootstrap_workspace.return_value = None
    registry.backend_topology_lock = asyncio.Lock()
    registry.close.side_effect = lambda **kwargs: drain("registry")
    config = GatewayConfig(
        payload={"logging": {"runtime": {"level": "info", "pretty": True}, "retention": {"inactive_max_bytes": 0}}, "plugins": {},
            "telemetry": {"runtime": {"enabled": False, "sample_ratio": 1, "sample_buffer_limit": 256}},
            "statistics": {"runtime": {"enabled": False, "collection_interval_ms": 5000}},
            "network": {"proxy": {"mode": "direct"}}},
        revision="pool-lifecycle-config",
        gateway_process_health_poll_interval_seconds=1,
        gateway_process_health_request_timeout_seconds=1,
        gateway_process_connection_drain_timeout_seconds=1,
        session_catalog_refresh_interval_seconds=1, session_catalog_max_concurrency=1,
        session_catalog_request_timeout_seconds=1,
    )
    channel_owner = service("channel")
    port_forward = Mock(
        restore=AsyncMock(),
        close=AsyncMock(side_effect=lambda: drain("ssh")),
    )
    for name in ("configure_application_logging", "load_backyard_env", "get_gateway_local_token"):
        monkeypatch.setattr(gateway_lifespan, name, Mock())
    monkeypatch.setattr(gateway_lifespan, "runtime_logging_state",
        lambda: SimpleNamespace(runtime_instance_id="pool-runtime"))
    monkeypatch.setattr(gateway_lifespan, "_gateway_root", lambda: tmp_path)
    monkeypatch.setattr(gateway_lifespan, "get_runtime_log_root", lambda: tmp_path / "logs")
    store = gateway_lifespan.ProcessLogStore(tmp_path / "logs")
    with store.open("backend", 1) as stream:
        stream.write("retired instance")
    monkeypatch.setattr(gateway_lifespan, "GatewayStateStore", Mock(return_value=state))
    monkeypatch.setattr(gateway_lifespan, "load_or_create_gateway_id", Mock(return_value=registry.gateway_id))
    monkeypatch.setattr(gateway_lifespan, "load_gateway_config", Mock(return_value=config))
    monkeypatch.setattr(gateway_lifespan, "create_registry", AsyncMock(return_value=registry))
    logging_stage = GatewayRuntimeConsumerStage(
        consumer_id="runtime-logging", generation="pool-generation", prepare=lambda: None,
        apply=lambda: None, health=lambda: GatewayRuntimeHealthProof("runtime-logging", "pool-generation", "healthy", {}),
        promote=lambda: None, rollback=lambda: None,
    )
    monkeypatch.setattr(gateway_lifespan, "RuntimeLoggingConsumer", Mock(return_value=SimpleNamespace(stage=lambda: logging_stage)))
    config_reload = service("config")
    config_reload.config = config
    monkeypatch.setattr(gateway_lifespan, "GatewayConfigReloadService", Mock(return_value=config_reload))
    monkeypatch.setattr(gateway_lifespan, "_gateway_federation_policy_payload", Mock(return_value={}))
    monkeypatch.setattr(gateway_lifespan, "FederationControlStore", _ControlStore)
    monkeypatch.setattr(gateway_lifespan, "federation_control_database", Mock(return_value=object()))
    monkeypatch.setattr(gateway_lifespan, "load_or_create_signing_key", Mock(return_value=object()))
    monkeypatch.setattr(gateway_lifespan, "FederationRpcService", lambda **kwargs: SimpleNamespace(session_main=kwargs["session_main"]))
    monkeypatch.setattr(gateway_lifespan, "FederationChannelOwner", Mock(return_value=channel_owner))
    channel_service = Mock(
        bind_runtime=Mock(),
        start=AsyncMock(),
        close=AsyncMock(side_effect=lambda: drain("channel-service")),
    )
    channel_runtime = Mock(
        close=AsyncMock(side_effect=lambda: drain("channel-runtime")),
    )
    monkeypatch.setattr(gateway_lifespan, "ChannelStateOwner", Mock(return_value=Mock()))
    monkeypatch.setattr(
        gateway_lifespan,
        "ChannelAccountConfigurationOwner",
        Mock(return_value=Mock()),
    )
    monkeypatch.setattr(
        gateway_lifespan,
        "ChannelWorkspaceBridge",
        Mock(return_value=Mock()),
    )
    monkeypatch.setattr(gateway_lifespan, "ChannelService", Mock(return_value=channel_service))
    monkeypatch.setattr(
        gateway_lifespan,
        "ChannelPluginRuntimeBridge",
        Mock(return_value=channel_runtime),
    )
    monkeypatch.setattr(gateway_lifespan, "_refresh_federation_workspace_ports", Mock())
    monkeypatch.setattr(gateway_lifespan, "PortForwardManager", Mock(return_value=port_forward))
    for name in (
        "FederationCredentialStore",
        "GatewayWorkspaceRuntimeController", "WorkspaceNavigationStore",
        "GatewayResourceCatalogService",
    ):
        monkeypatch.setattr(gateway_lifespan, name, Mock())
    for name, label in (
        ("GatewaySessionCatalogSearchService", "catalog"),
    ):
        monkeypatch.setattr(gateway_lifespan, name, Mock(return_value=service(label)))
    workspace_plugin_bindings = Mock(
        start=Mock(),
        close=AsyncMock(side_effect=lambda: drain("workspace-bindings")),
        reconcile=AsyncMock(),
    )
    monkeypatch.setattr(
        gateway_lifespan, "WorkspacePluginBindings", Mock(return_value=workspace_plugin_bindings),
    )
    monkeypatch.setattr(gateway_lifespan, "_restore_managed_local_runtimes", AsyncMock())
    monkeypatch.setattr(gateway_lifespan, "_should_preserve_gateway_generation_for_handoff", Mock(return_value=False))
    monkeypatch.setattr(gateway_lifespan.httpx, "AsyncClient", client_factory)
    return _LifespanCase(
        app=FastAPI(),
        gateway_state=state,
        registry=registry,
        clients=clients,
        transports=transports,
        events=events,
        channel_owner=channel_owner,
        retired_log=store.path_for("backend", 1),
    )


def _causes(
    error: BaseException,
    seen: set[int] | None = None,
) -> list[BaseException]:
    visited = set() if seen is None else seen
    if id(error) in visited:
        return []
    visited.add(id(error))
    causes = [error]
    if isinstance(error, BaseExceptionGroup):
        for nested in error.exceptions:
            causes.extend(_causes(nested, visited))
    if error.__cause__ is not None:
        causes.extend(_causes(error.__cause__, visited))
    elif error.__context__ is not None:
        causes.extend(_causes(error.__context__, visited))
    return causes


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["rpc_constructor", "channel_start"])
async def test_gateway_pool_closes_once_on_startup_failure(
    lifespan_case: _LifespanCase, monkeypatch: pytest.MonkeyPatch, failure_stage: str,
) -> None:
    failure = RuntimeError("确定性 Gateway 启动失败")
    if failure_stage == "rpc_constructor":
        monkeypatch.setattr(gateway_lifespan, "FederationRpcService", Mock(side_effect=failure))
    else:
        lifespan_case.channel_owner.start.side_effect = failure
    with pytest.raises(RuntimeError) as raised:
        async with gateway_lifespan.lifespan(lifespan_case.app) as state:
            await state["after_http_startup"]()
            pytest.fail("启动失败不能进入就绪状态")
    assert raised.value is failure
    assert lifespan_case.clients
    assert all(client.is_closed for client in lifespan_case.clients)
    assert all(transport.close_calls == 1 for transport in lifespan_case.transports)


@pytest.mark.asyncio
async def test_gateway_pool_stays_open_until_all_consumers_drain(lifespan_case: _LifespanCase) -> None:
    async with gateway_lifespan.lifespan(lifespan_case.app) as state:
        assert lifespan_case.app.state.http_client is lifespan_case.clients[0]
        assert lifespan_case.app.state.federation_rpc_service.session_main._http_client is lifespan_case.clients[0]
        assert not lifespan_case.app.state.external_http_client.is_closed
        after_http_startup = state["after_http_startup"]
        assert after_http_startup is not None
        await after_http_startup()
        async with asyncio.timeout(2):
            while lifespan_case.retired_log.exists():
                await asyncio.sleep(0.01)
        assert not lifespan_case.clients[0].is_closed
    assert all(client.is_closed for client in lifespan_case.clients)
    assert lifespan_case.app.state.external_http_client.is_closed
    assert all(transport.close_calls == 1 for transport in lifespan_case.transports)
    assert lifespan_case.events[-1] == "pool-close-0"
    assert lifespan_case.events.count("pool-close-0") == 1
    assert {"catalog", "channel", "ssh", "registry", "config", "state"} <= set(lifespan_case.events)
    assert lifespan_case.events.index("config") < lifespan_case.events.index("catalog")


@pytest.mark.asyncio
async def test_early_startup_and_scope_cleanup_failures_are_both_preserved(
    lifespan_case: _LifespanCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    startup_error = RuntimeError("Gateway config reload 构造失败")
    cleanup_error = OSError("registry 清理失败")
    monkeypatch.setattr(
        gateway_lifespan,
        "GatewayConfigReloadService",
        Mock(side_effect=startup_error),
    )

    def fail_registry_close(**_kwargs: object) -> None:
        lifespan_case.events.append("registry")
        raise cleanup_error

    lifespan_case.registry.close.side_effect = fail_registry_close

    with pytest.raises(BaseExceptionGroup) as caught:
        async with gateway_lifespan.lifespan(lifespan_case.app):
            pytest.fail("早期启动失败不能进入 lifespan body")

    causes = _causes(caught.value)
    assert startup_error in causes and cleanup_error in causes
    assert lifespan_case.gateway_state.close.call_count == 1
    assert lifespan_case.events[-2:] == ["registry", "state"]


@pytest.mark.asyncio
async def test_restore_task_is_drained_without_any_managed_workspaces(
    lifespan_case: _LifespanCase,
) -> None:
    lifetime = gateway_lifespan.lifespan(lifespan_case.app)
    await lifetime.__aenter__()
    restore_task = lifespan_case.app.state.managed_runtime_restore_task
    lifespan_case.registry.begin_workspace_startup.assert_called_once_with(set())
    assert isinstance(restore_task, asyncio.Task) and not restore_task.done()

    await lifetime.__aexit__(None, None, None)

    assert restore_task.cancelled()
    assert lifespan_case.gateway_state.close.call_count == 1
    assert lifespan_case.registry.close.call_count == 1


@pytest.mark.asyncio
async def test_shutdown_before_listener_callback_prevents_resource_restart(
    lifespan_case: _LifespanCase,
) -> None:
    async with gateway_lifespan.lifespan(lifespan_case.app) as callbacks:
        restore_task = lifespan_case.app.state.managed_runtime_restore_task
        await callbacks["before_http_shutdown"]()
        await callbacks["after_http_startup"]()

        assert restore_task.cancelled()
        lifespan_case.app.state.channel_service.start.assert_not_awaited()
        lifespan_case.app.state.workspace_plugin_bindings.start.assert_not_called()


@pytest.mark.asyncio
async def test_shutdown_cancels_blocked_cancellable_listener_startup(
    lifespan_case: _LifespanCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def blocked_apply(*_args: object) -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async with gateway_lifespan.lifespan(lifespan_case.app) as callbacks:
        monkeypatch.setattr(lifespan_case.app.state.service_plugins, "apply", blocked_apply)
        starting = asyncio.create_task(callbacks["after_http_startup"]())
        await asyncio.wait_for(entered.wait(), timeout=2)

        await asyncio.wait_for(callbacks["before_http_shutdown"](), timeout=2)
        await asyncio.wait_for(starting, timeout=2)

        assert cancelled.is_set()
        lifespan_case.app.state.channel_service.start.assert_not_awaited()
        lifespan_case.app.state.workspace_plugin_bindings.start.assert_not_called()


@pytest.mark.asyncio
async def test_startup_and_generation_failure_are_both_preserved(
    lifespan_case: _LifespanCase,
) -> None:
    startup_error = RuntimeError("listener 启动失败")
    generation_error = OSError("generation 失败状态写入失败")

    def update_generation(**kwargs: object) -> SimpleNamespace:
        if kwargs["state"] == "failed":
            raise generation_error
        return SimpleNamespace(state=kwargs["state"])

    lifespan_case.gateway_state.update_gateway_runtime_generation.side_effect = update_generation

    with pytest.raises(BaseExceptionGroup) as caught:
        async with gateway_lifespan.lifespan(lifespan_case.app) as callbacks:
            lifespan_case.app.state.channel_service.start.side_effect = startup_error
            await callbacks["after_http_startup"]()

    causes = _causes(caught.value)
    assert startup_error in causes and generation_error in causes


@pytest.mark.asyncio
async def test_body_and_final_generation_settlement_failure_are_both_preserved(
    lifespan_case: _LifespanCase,
) -> None:
    body_error = RuntimeError("lifespan body 原失败")
    recovery_error = OSError("generation 失败状态写入失败")
    settlement_error = OSError("generation 关闭状态写入失败")

    def update_generation(**kwargs: object) -> SimpleNamespace:
        if kwargs["state"] == "failed":
            raise recovery_error
        if kwargs["state"] == "closed":
            raise settlement_error
        return SimpleNamespace(state=kwargs["state"])

    lifespan_case.gateway_state.update_gateway_runtime_generation.side_effect = update_generation

    with pytest.raises(BaseExceptionGroup) as caught:
        async with gateway_lifespan.lifespan(lifespan_case.app) as callbacks:
            await callbacks["after_http_startup"]()
            raise body_error

    causes = _causes(caught.value)
    assert body_error in causes and recovery_error in causes and settlement_error in causes


@pytest.mark.asyncio
async def test_backend_exits_while_gateway_dependencies_are_still_open(
    lifespan_case: _LifespanCase,
) -> None:
    backend_closed: list[str] = []

    def close_backend() -> None:
        assert lifespan_case.app.state.realtime_subscriptions.state == "closed"
        assert not lifespan_case.clients[0].is_closed
        assert lifespan_case.gateway_state.close.call_count == 0
        assert lifespan_case.registry.close.call_count == 0
        backend_closed.append("backend")

    owner = SimpleNamespace(lock=asyncio.Lock(), close=close_backend, process=None)
    async with gateway_lifespan.lifespan(lifespan_case.app) as callbacks:
        await callbacks["after_http_startup"]()
        lifespan_case.registry.backend_owners.return_value = (owner,)
        await callbacks["before_http_shutdown"]()
        assert backend_closed == ["backend"]
        assert not lifespan_case.clients[0].is_closed
        assert lifespan_case.gateway_state.close.call_count == 0
        assert lifespan_case.registry.close.call_count == 0

    assert lifespan_case.clients[0].is_closed
    assert lifespan_case.gateway_state.close.call_count == 1
    assert lifespan_case.registry.close.call_count == 1


@pytest.mark.asyncio
async def test_catalog_failure_does_not_skip_independent_gateway_cleanup(
    lifespan_case: _LifespanCase,
) -> None:
    catalog_error = RuntimeError("目录同步主循环原失败")
    attempts = 0

    async def stop_catalog() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise catalog_error

    async with gateway_lifespan.lifespan(lifespan_case.app) as callbacks:
        await callbacks["after_http_startup"]()
        lifespan_case.app.state.session_catalog_search_service.stop.side_effect = stop_catalog
        with pytest.raises(BaseExceptionGroup) as caught:
            await callbacks["before_http_shutdown"]()
        assert catalog_error in _causes(caught.value)
        assert {"channel", "channel-runtime", "channel-service", "workspace-bindings"} <= set(
            lifespan_case.events
        )

    assert attempts == 2
    assert all(client.is_closed for client in lifespan_case.clients)
    assert {"ssh", "registry", "state"} <= set(lifespan_case.events)


@pytest.mark.asyncio
async def test_handoff_keeps_backend_under_original_owner(
    lifespan_case: _LifespanCase,
) -> None:
    gateway_lifespan._should_preserve_gateway_generation_for_handoff.return_value = True
    backend = Mock(lock=asyncio.Lock(), process=None)

    async with gateway_lifespan.lifespan(lifespan_case.app) as callbacks:
        await callbacks["after_http_startup"]()
        lifespan_case.registry.backend_owners.return_value = (backend,)
        await callbacks["before_http_shutdown"]()
        backend.close.assert_not_called()

    backend.close.assert_not_called()
    assert lifespan_case.registry.close.call_args.kwargs == {
        "preserve_workspace_backends": True,
        "detach_adopted_managed_processes": False,
    }


@pytest.mark.asyncio
async def test_unpromoted_gateway_closes_only_its_own_backend_before_http_drain(
    lifespan_case: _LifespanCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BACKYARD_CONFIG_CANDIDATE_REF", "test-handoff")
    lifespan_case.gateway_state.get_gateway_restart_intent.return_value = SimpleNamespace(
        candidate_id="test-candidate", old_generation=None,
    )
    gateway_lifespan._should_preserve_gateway_generation_for_handoff.return_value = True
    adopted = Mock(lock=asyncio.Lock(), adopted=True)
    created = Mock(lock=asyncio.Lock(), adopted=False)

    async with gateway_lifespan.lifespan(lifespan_case.app) as callbacks:
        lifespan_case.registry.backend_owners.return_value = (adopted, created)
        await callbacks["before_http_shutdown"]()
        adopted.close.assert_not_called()
        created.close.assert_called_once_with()
        assert not lifespan_case.clients[0].is_closed

    assert lifespan_case.registry.close.call_args.kwargs == {
        "preserve_workspace_backends": False,
        "detach_adopted_managed_processes": True,
    }
