"""连接设置通过原注册表及 HTTP 入口保存，观察与测试不创建第二份业务状态。"""
from __future__ import annotations

import asyncio
import json
import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI
from starlette.requests import Request

from app.core.trace_middleware import TraceMiddleware
from app.gateway import remote_connection_test, remote_gateway
from app.gateway.auth import (
    GatewayAuthContext,
    verify_gateway_access,
    verify_gateway_token,
)
from app.gateway.config import ConfiguredRemoteGateway, GatewayConfig
from app.gateway.credentials import FederationCredential, FederationCredentialStore
from app.gateway.federation import RemoteGatewayConnection
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.routes import (
    diagnostic_history,
    remote_connections,
    workspaces,
    workspaces_lifecycle,
    workspaces_managed,
)
from app.gateway.routes._shared import get_registry
from app.gateway.routes.diagnostic_logs import stream_log
from app.gateway.runtime.port_forwarding import PortForwardManager
from app.gateway.runtime.port_forwarding.hosts import list_hosts, resolve_host
from app.gateway.runtime.workspace import WorkspaceRuntime
from app.gateway.server import plugin_commands, service_plugins
from app.gateway.ssh_config import list_user_ssh_hosts
from app.gateway.ssh_connections import ResolvedSshConnection
from app.schemas.gateway.diagnostics import GatewayDiagnosticHistoryQuery
from app.schemas.gateway.plugin_commands import PluginContributionTarget
from app.schemas.gateway.service_plugin import (
    PluginConfigurationSchemasRequest,
    PluginTarget,
)
from app.schemas.gateway.ssh import AddRemoteGatewayRequest, RemoteGatewayTestRequest


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['disable', 'remove'])
@pytest.mark.parametrize('feed', ['logs', 'history', 'configuration-schemas', 'status', 'commands'])
async def test_remote_observer_does_not_block_disable_or_stop_other_entry(
    registry: GatewayWorkspaceRegistry, connection: RemoteGatewayConnection, credential: FederationCredential,
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, action: str, feed: str,
) -> None:
    """两入口的真实日志代理响应独立持有引用，停用只结清原入口的观察。"""
    other = GatewayWorkspaceRegistry(storage_path=tmp_path / 'other-registry.json', gateway_id='gateway_' + '3' * 32)
    other.upsert_remote_gateway(connection, runtime=WorkspaceRuntime(service_urls={'workspace_api': 'http://existing'}))
    monkeypatch.setattr(FederationCredentialStore, 'get', lambda *_: credential)
    bodies = []

    class LogBody(httpx.AsyncByteStream):
        def __init__(self):
            self.closed = asyncio.Event()
            self.read = asyncio.Event()

        async def __aiter__(self):
            yield b'{"type":"heartbeat"}\n'
            self.read.set()
            await asyncio.Event().wait()

        async def aclose(self):
            self.closed.set()

    def respond(request: httpx.Request):
        body = LogBody()
        bodies.append(body)
        assert 'gateway_connection_id' not in request.url.params
        assert request.headers['X-Request-ID'] == 'req_remote_log_lifecycle'
        return httpx.Response(200, headers={'content-type': 'application/x-ndjson', 'X-Request-ID': request.headers['X-Request-ID']}, stream=body)

    def ordinary(request: httpx.Request):
        raise AssertionError('日志常驻订阅不能占用普通 API 连接池')

    async with (httpx.AsyncClient(transport=httpx.MockTransport(respond)) as streaming,
                httpx.AsyncClient(transport=httpx.MockTransport(ordinary)) as normal):
        tasks, apps = [], []
        try:
            for owner in (registry, other):
                app = FastAPI()
                apps.append(app)
                app.add_middleware(TraceMiddleware)
                app.include_router(workspaces_managed.router)
                app.state.registry = owner
                app.state.gateway_config = GatewayConfig()
                app.state.port_forward_manager = Mock(spec=PortForwardManager)
                app.dependency_overrides[verify_gateway_token] = lambda: 'test-token'
                app.state.streaming_http_client = streaming
                app.state.http_client = normal
                app.state.service_plugins = SimpleNamespace(client=normal)
                diagnostic = feed in ('logs', 'history')
                args = b'kind=resources&window_ms=60000' if feed == 'history' else b'log_id=gateway'
                scope = {'type': 'http', 'asgi': {'spec_version': '2.4'}, 'method': 'GET' if diagnostic else 'POST',
                    'path': f'/api/gateway/diagnostics/{feed}/stream' if diagnostic else f'/api/gateway/service-plugins/{feed}/events',
                    'scheme': 'http', 'headers': [], 'query_string': args + b'&gateway_connection_id=rgw_settings', 'app': app}
                request = Request(scope)
                request.state.request_id = 'req_remote_log_lifecycle'
                target = {'gateway_id': connection.remote_gateway_id, 'gateway_connection_id': connection.connection_id}
                auth = GatewayAuthContext(kind='local')
                if feed == 'logs':
                    response = await stream_log(request, auth, owner, 'gateway',
                                                target_gateway_id=connection.remote_gateway_id, gateway_connection_id=connection.connection_id)
                elif feed == 'history':
                    response = await diagnostic_history.stream_diagnostic_history(request, GatewayDiagnosticHistoryQuery(
                        kind='resources', window_ms=60000, gateway_connection_id=connection.connection_id,
                    ), connection.remote_gateway_id, auth)
                elif feed == 'configuration-schemas':
                    response = await service_plugins.configuration_schema_events(PluginConfigurationSchemasRequest(**target), request, auth, app.state.service_plugins)
                elif feed == 'status':
                    response = await service_plugins.runtime_status_events(PluginTarget(**target), request, auth, app.state.service_plugins)
                else:
                    response = await plugin_commands.publication_events(PluginContributionTarget(**target), request, auth)
                async def receive():
                    await asyncio.Event().wait()
                async def send(_):
                    pass
                tasks.append(asyncio.create_task(response(scope, receive, send)))
                await asyncio.wait_for(bodies[-1].read.wait(), 1)
                runtime = owner._remote_gateway_runtimes['rgw_settings']
                assert owner._remote_gateway_reference_counts == {('rgw_settings', id(runtime)): (0, 1)}
            registry.update_remote_gateway_metadata(replace(connection, name='只改显示名称'),
                registry.remote_connection_revision(connection.connection_id))
            assert not bodies[0].closed.is_set()
            if action == 'disable':
                await remote_gateway.disconnect_remote_gateway_connection(registry=registry, connection_id=connection.connection_id,
                    expected_revision=registry.remote_connection_revision(connection.connection_id), config=GatewayConfig(),
                    port_forwards=apps[0].state.port_forward_manager)
            else:
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=apps[0]), base_url='http://test') as client:
                    response = await client.delete('/api/gateway/remote-gateways/' + connection.connection_id)
                assert response.status_code == 200, response.text
                assert registry.remote_gateway_connections() == ()
            await asyncio.wait_for(tasks[0], 1)
            assert bodies[0].closed.is_set() and not bodies[1].closed.is_set()
            assert registry._remote_gateway_reference_counts == {} and registry._directory_observers == set()
            assert registry._retired_remote_gateway_runtimes == {}
            assert other.remote_gateway_url(connection.connection_id) == 'http://existing'
            assert not tasks[1].done()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            other.close()
    assert all(body.closed.is_set() for body in bodies)
    assert other._remote_gateway_reference_counts == {} and other._directory_observers == set()


@pytest.fixture
def connection() -> RemoteGatewayConnection:
    return RemoteGatewayConnection(connection_id='rgw_settings', name='开发机', host='dev.example.invalid', port=22,
        username='developer', private_key_path=None, ssh_config_host='dev', remote_gateway_port=8014,
        remote_gateway_id='gateway_' + '2' * 32, protocol_version=2, source_owner='manual')


@pytest.fixture
def registry(tmp_path: Path, connection: RemoteGatewayConnection) -> GatewayWorkspaceRegistry:
    owner = GatewayWorkspaceRegistry(storage_path=tmp_path / 'workspaces.json', gateway_id='gateway_' + '1' * 32)
    owner.upsert_remote_gateway(connection, runtime=WorkspaceRuntime(service_urls={'workspace_api': 'http://existing'}))
    return owner


@pytest.fixture
def application(registry: GatewayWorkspaceRegistry) -> FastAPI:
    app = FastAPI()
    app.add_middleware(TraceMiddleware)
    app.include_router(workspaces.router)
    app.include_router(workspaces_lifecycle.router)
    app.include_router(remote_connections.router)
    app.state.port_forward_manager = Mock(spec=PortForwardManager)
    app.dependency_overrides[get_registry] = lambda: registry
    app.dependency_overrides[verify_gateway_token] = lambda: 'test-token'
    app.state.gateway_config = GatewayConfig()
    return app


@pytest.fixture
def credential(registry: GatewayWorkspaceRegistry) -> FederationCredential:
    return FederationCredential(connection_id='rgw_settings', peer_gateway_id=registry.gateway_id, token='test-only', expires_at=datetime.now(UTC) + timedelta(days=1))


@pytest.mark.asyncio
async def test_history_routes_only_to_selected_gateway(
    application: FastAPI, registry: GatewayWorkspaceRegistry, connection: RemoteGatewayConnection,
    credential: FederationCredential, monkeypatch: pytest.MonkeyPatch,
) -> None:
    application.include_router(diagnostic_history.router)
    application.state.registry = registry
    application.dependency_overrides[verify_gateway_access] = lambda: GatewayAuthContext(kind='local')
    monkeypatch.setattr(FederationCredentialStore, 'get', lambda *_: credential)
    returned_gateway = connection.remote_gateway_id

    def upstream(request: httpx.Request) -> httpx.Response:
        assert request.headers['X-Backyard-Target-Gateway-Id'] == connection.remote_gateway_id
        assert request.headers['X-Backyard-Federation-Token'] == credential.token
        assert 'gateway_connection_id' not in request.url.params
        assert request.url.params['instance_id'] == 'worker'
        return httpx.Response(200, json={'request_id': request.headers['X-Request-ID'], 'data': {
            'gateway_id': returned_gateway, 'start_ms': 10, 'end_ms': 20,
            'resources': [], 'http': [], 'http_totals': [], 'events': [], 'has_more': False,
            'enabled': False, 'coverage_start_ms': None, 'last_sample_ms': None, 'error': None,
        }})

    async with (httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as transport,
                httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url='http://test') as client):
        application.state.http_client = transport
        params = {'kind': 'events', 'window_ms': 10, 'end_ms': 20, 'instance_id': 'worker',
                  'gateway_connection_id': connection.connection_id}
        path = '/api/gateway/diagnostics/history'
        headers = {'X-Backyard-Target-Gateway-Id': connection.remote_gateway_id}
        page = await client.get(path, headers=headers, params=params)
        assert page.status_code == 200, page.text
        assert page.json()['request_id'] == page.headers['X-Request-ID']
        returned_gateway = registry.gateway_id
        assert (await client.get(path, headers=headers, params=params)).status_code == 502
        assert (await client.get(path, headers=headers, params=params | {'gateway_connection_id': 'other'})).status_code == 404


def test_alias_listing_never_resolves_all_hosts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / 'config'
    config.write_text('Host dev broken *.template\nHost dev gpu\n', encoding='utf-8')
    process = Mock(side_effect=AssertionError('枚举别名不能执行 SSH'))
    monkeypatch.setattr('app.gateway.ssh_config.capture_ssh_command', process)
    assert list_user_ssh_hosts(config) == ['dev', 'broken', 'gpu']
    process.assert_not_called()


def test_forward_hosts_use_aliases_and_respect_disabled_connection(registry: GatewayWorkspaceRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr('app.gateway.ssh_connections.list_user_ssh_hosts', lambda: ['unresolved-dev'])
    candidates = list_hosts(registry)
    assert candidates[-1].host_id == 'ssh-config:unresolved-dev'
    assert candidates[-1].description == 'unresolved-dev'
    registry.disable_remote_gateway('rgw_settings', registry.remote_connection_revision('rgw_settings'))
    with pytest.raises(ValueError, match='停用'):
        resolve_host(registry, 'rgw_settings')


@pytest.mark.asyncio
async def test_name_patch_keeps_tunnel_and_rejects_stale_draft(application: FastAPI, registry: GatewayWorkspaceRegistry) -> None:
    runtime = registry._remote_gateway_runtimes['rgw_settings']
    baseline = registry.remote_connection_revision('rgw_settings')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url='http://test') as client:
        response = await client.patch('/api/gateway/remote-gateways/rgw_settings', json={'name': '新名称', 'expected_revision': baseline})
        assert response.status_code == 200, response.text
        item = response.json()['data']['items'][1]
        assert item['name'] == '新名称' and item['host'] == 'dev.example.invalid'
        assert item['configuration_revision'] != baseline
        assert response.headers['x-request-id'] == response.json()['request_id']
        assert registry._remote_gateway_runtimes['rgw_settings'] is runtime
        conflict = await client.patch('/api/gateway/remote-gateways/rgw_settings', json={'name': '旧草稿', 'expected_revision': baseline})
        assert conflict.status_code == 409
        assert registry.remote_gateway_connection('rgw_settings').name == '新名称'


@pytest.mark.asyncio
async def test_disabled_connection_survives_reopen_and_does_not_delete_remote_data(application: FastAPI, registry: GatewayWorkspaceRegistry) -> None:
    async def disconnect(_):
        assert not registry.remote_gateway_connection('rgw_settings').enabled
        with pytest.raises(LookupError, match='停用'):
            registry.remote_gateway_url('rgw_settings')
    application.state.port_forward_manager.disconnect_host.side_effect = disconnect
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url='http://test') as client:
        response = await client.patch('/api/gateway/remote-gateways/rgw_settings', json={'name': '开发机', 'enabled': False,
            'expected_revision': registry.remote_connection_revision('rgw_settings')})
        assert response.status_code == 200, response.text
    reopened = GatewayWorkspaceRegistry(storage_path=registry._storage_path, gateway_id=registry.gateway_id)
    assert reopened.remote_gateway_connection('rgw_settings').enabled is False
    assert 'rgw_settings' not in registry._remote_gateway_runtimes
    with pytest.raises(LookupError, match='停用'):
        registry.remote_gateway_url('rgw_settings')
    assert len(reopened.remote_gateway_connections()) == 1


@pytest.mark.asyncio
async def test_edit_disabled_connection_does_not_start_or_pair(application: FastAPI, registry: GatewayWorkspaceRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    registry.disable_remote_gateway('rgw_settings', registry.remote_connection_revision('rgw_settings'))
    start = AsyncMock(side_effect=AssertionError('停用连接保存参数不得启动进程'))
    monkeypatch.setattr(remote_gateway, 'register_remote_gateway', start)
    monkeypatch.setattr(remote_gateway, 'resolve_ssh_connection_request', lambda *_: ResolvedSshConnection(
        host='new.invalid', port=2222, username='new-user', private_key_path=None, ssh_config_host='new', remote_gateway_port=9000))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url='http://test') as client:
        response = await client.patch('/api/gateway/remote-gateways/rgw_settings', json={'name': '新参数',
            'expected_revision': registry.remote_connection_revision('rgw_settings'), 'connection': {'ssh_config_host': 'new', 'remote_gateway_port': 9000}})
    assert response.status_code == 200, response.text
    saved = registry.remote_gateway_connection('rgw_settings')
    assert (saved.host, saved.remote_gateway_port, saved.enabled) == ('new.invalid', 9000, False)
    start.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('blocked_by', ['config', 'active-request'])
async def test_connection_owner_and_active_request_block_changes(application: FastAPI, registry: GatewayWorkspaceRegistry, blocked_by: str) -> None:
    original = registry.remote_gateway_connection('rgw_settings')
    runtime = registry._remote_gateway_runtimes['rgw_settings']
    if blocked_by == 'config':
        registry._remote_gateway_connections['rgw_settings'] = replace(original, source_owner='config')
    else:
        registry.acquire_remote_gateway_reference('rgw_settings')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url='http://test') as client:
        response = await client.patch('/api/gateway/remote-gateways/rgw_settings', json={'name': original.name, 'enabled': False,
            'expected_revision': registry.remote_connection_revision('rgw_settings')})
    assert response.status_code == 409
    assert registry.remote_gateway_connection('rgw_settings').enabled
    assert registry._remote_gateway_runtimes['rgw_settings'] is runtime
    application.state.port_forward_manager.disconnect_host.assert_not_awaited()


def test_failed_metadata_commit_keeps_original_connection(registry: GatewayWorkspaceRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    original = registry.remote_gateway_connection('rgw_settings')
    revision = registry.registry_revision
    monkeypatch.setattr('app.core.filesystem._atomic.os.replace', Mock(side_effect=OSError('磁盘写入失败')))
    with pytest.raises(OSError, match='磁盘写入失败'):
        registry.update_remote_gateway_metadata(replace(original, name='未保存名称'), registry.remote_connection_revision('rgw_settings'))
    assert registry.remote_gateway_connection('rgw_settings') == original
    assert registry.registry_revision == revision
    reopened = GatewayWorkspaceRegistry(storage_path=registry._storage_path, gateway_id=registry.gateway_id)
    assert reopened.remote_gateway_connection('rgw_settings') == original


@pytest.mark.asyncio
async def test_two_observers_share_commits_and_close_independently(registry: GatewayWorkspaceRegistry) -> None:
    first = await workspaces.watch_management_gateways('token', registry)
    second = await workspaces.watch_management_gateways('token', registry)
    left, right = first.body_iterator, second.body_iterator
    try:
        assert json.loads(await anext(left))['data']['items'][1]['name'] == '开发机'
        assert json.loads(await anext(right))['data']['items'][1]['name'] == '开发机'
        registry.update_remote_gateway_metadata(replace(registry.remote_gateway_connection('rgw_settings'), name='共享状态'), registry.remote_connection_revision('rgw_settings'))
        assert json.loads(await anext(left))['data'] == json.loads(await anext(right))['data']
        await left.aclose()
        assert len(registry._directory_observers) == 1
        registry.update_remote_gateway_metadata(replace(registry.remote_gateway_connection('rgw_settings'), name='第二端继续'), registry.remote_connection_revision('rgw_settings'))
        assert json.loads(await anext(right))['data']['items'][1]['name'] == '第二端继续'
    finally:
        await left.aclose()
        await right.aclose()
    assert registry._directory_observers == set()


@pytest.fixture
def test_resources(monkeypatch: pytest.MonkeyPatch, credential: FederationCredential):
    runtime = WorkspaceRuntime(service_urls={'workspace_api': 'http://temporary'})
    close = Mock()
    monkeypatch.setattr(runtime.__class__, 'close', lambda _: close())
    monkeypatch.setattr(remote_connection_test, 'start_remote_gateway_tunnel', AsyncMock(return_value=runtime))
    monkeypatch.setattr(remote_connection_test, 'capture_ssh_command', Mock(return_value=subprocess.CompletedProcess(['ssh'], 0, '', '')))
    monkeypatch.setattr(FederationCredentialStore, 'put', Mock(side_effect=AssertionError('测试不能保存凭据')))
    monkeypatch.setattr(FederationCredentialStore, 'get', lambda *_: credential)
    return runtime, close


@pytest.mark.asyncio
async def test_new_connection_probe_does_not_pair_or_publish(registry: GatewayWorkspaceRegistry, tmp_path: Path, test_resources) -> None:
    runtime, close = test_resources
    result = await remote_connection_test.test_remote_connection(RemoteGatewayTestRequest(connection=AddRemoteGatewayRequest(
        host='host.invalid', username='developer', private_key_path=str(tmp_path / 'key'))), registry, tmp_path / 'logs', ())
    assert [(stage.stage, stage.status) for stage in result.stages] == [('ssh', 'passed'), ('gateway', 'passed'), ('authorization', 'not_tested')]
    assert '-n' in remote_connection_test.capture_ssh_command.call_args.args[0]
    close.assert_called_once()
    assert runtime not in registry._remote_gateway_runtimes.values()
    assert len(registry.remote_gateway_connections()) == 1


@pytest.mark.asyncio
async def test_cancelled_probe_closes_only_its_tunnel(registry: GatewayWorkspaceRegistry, tmp_path: Path, test_resources, monkeypatch: pytest.MonkeyPatch) -> None:
    _, close = test_resources
    checking = asyncio.Event()
    async def discover(**_):
        checking.set()
        await asyncio.Future()
    monkeypatch.setattr(remote_connection_test, 'discover_remote_gateway', discover)
    existing_runtime = registry._remote_gateway_runtimes['rgw_settings']
    operation = asyncio.create_task(remote_connection_test.test_remote_connection(RemoteGatewayTestRequest(
        connection=AddRemoteGatewayRequest(connection_id='rgw_settings')), registry, tmp_path / 'logs', ()))
    await asyncio.wait_for(checking.wait(), 2)
    operation.cancel()
    with pytest.raises(asyncio.CancelledError):
        await operation
    close.assert_called_once()
    assert registry._remote_gateway_runtimes['rgw_settings'] is existing_runtime


@pytest.mark.asyncio
async def test_empty_gateway_is_valid_and_keeps_registered_tunnel(registry: GatewayWorkspaceRegistry, connection: RemoteGatewayConnection,
    tmp_path: Path, credential: FederationCredential, monkeypatch: pytest.MonkeyPatch) -> None:
    provisional = replace(connection, connection_id='rgw_empty', remote_gateway_id='gateway_' + '3' * 32)
    runtime = WorkspaceRuntime(service_urls={'workspace_api': 'http://empty'})
    monkeypatch.setattr(remote_gateway, 'obtain_pairing_credential_over_ssh', lambda **_: credential)
    monkeypatch.setattr(FederationCredentialStore, 'put', lambda *_: None)
    monkeypatch.setattr(remote_gateway, 'start_remote_gateway_tunnel', AsyncMock(return_value=runtime))
    monkeypatch.setattr(remote_gateway, 'discover_remote_gateway', AsyncMock(return_value=({'gateway_id': provisional.remote_gateway_id, 'protocol_version': 2}, [])))
    prepared, actual_runtime, projection = await remote_gateway._prepare_remote_gateway(log_dir=tmp_path / 'logs',
        configured=ConfiguredRemoteGateway(host=provisional.host, username=provisional.username, ssh_config_host='dev', connection_id='rgw_empty'),
        health_request_timeout_seconds=1, health_poll_interval_seconds=.1, source_owner='manual')
    registry.apply_remote_projection_snapshot(connection=prepared, projections=(), runtime=actual_runtime)
    registry._cleanup_remote_gateway_if_unused('rgw_empty')
    assert projection == []
    assert registry.remote_gateway_url('rgw_empty') == 'http://empty'
    assert workspaces.management_directory(registry).items[-1].host == provisional.host


def test_metadata_edit_preserves_runtime_facts(registry: GatewayWorkspaceRegistry) -> None:
    draft = registry.remote_gateway_connection('rgw_settings')
    revision = registry.remote_connection_revision('rgw_settings')
    registry._remote_gateway_connections[draft.connection_id] = replace(draft,
        connection_error='远端断开', remote_config_event_cursor=17, remote_config_state='pending')
    registry.update_remote_gateway_metadata(replace(draft, name='只改名称'), revision)
    saved = registry.remote_gateway_connection(draft.connection_id)
    assert (saved.name, saved.connection_error, saved.remote_config_event_cursor, saved.remote_config_state) == ('只改名称', '远端断开', 17, 'pending')


def test_same_ssh_address_does_not_hide_distinct_gateway_connections(registry: GatewayWorkspaceRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.gateway.ssh_connections import list_ssh_connection_options

    original = registry.remote_gateway_connection('rgw_settings')
    registry.upsert_remote_gateway(replace(original, connection_id='rgw_other', remote_gateway_port=9014, remote_gateway_id='gateway_' + '3' * 32))
    monkeypatch.setattr('app.gateway.ssh_connections.list_user_ssh_hosts', list)
    assert [item.connection_id for item in list_ssh_connection_options(registry)] == ['rgw_settings', 'rgw_other']


@pytest.mark.asyncio
@pytest.mark.parametrize('concurrent_change', ['disable', 'rename', 'replace-runtime'])
async def test_late_discovery_cannot_restore_obsolete_connection(registry: GatewayWorkspaceRegistry,
    credential: FederationCredential, monkeypatch: pytest.MonkeyPatch, concurrent_change: str) -> None:
    discovery_started, release = asyncio.Event(), asyncio.Event()
    original = registry.remote_gateway_connection('rgw_settings')
    async def discover(**_):
        discovery_started.set()
        await release.wait()
        return {'protocol_version': original.protocol_version, 'config_event_cursor': 1}, []
    monkeypatch.setattr(remote_gateway, 'discover_remote_gateway', discover)
    monkeypatch.setattr(FederationCredentialStore, 'get', lambda *_: credential)
    operation = asyncio.create_task(remote_gateway.refresh_remote_gateway_projections(registry=registry, connection_id=original.connection_id))
    await asyncio.wait_for(discovery_started.wait(), 2)
    if concurrent_change == 'disable':
        registry.disable_remote_gateway(original.connection_id, registry.remote_connection_revision(original.connection_id))
    elif concurrent_change == 'rename':
        registry.update_remote_gateway_metadata(replace(original, name='新名称'), registry.remote_connection_revision(original.connection_id))
    else:
        registry._remote_gateway_runtimes[original.connection_id] = WorkspaceRuntime(service_urls={'workspace_api': 'http://existing'})
    expected = registry.remote_gateway_connection(original.connection_id)
    release.set()
    if concurrent_change == 'rename':
        await operation
        expected = replace(expected, remote_config_event_cursor=1)
    else:
        with pytest.raises(ValueError, match='刷新期间已变化'):
            await operation
    assert registry.remote_gateway_connection(original.connection_id) == expected
