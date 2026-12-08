"""Backend 列表健康投影、并发快照与原生错误边界。"""

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from app.core import failures
from app.core.mounted_workspaces import (
    MountedWorkspace,
    mounted_workspace_manifest_digest,
)
from app.core.trace_middleware import TraceMiddleware
from app.gateway.auth import verify_gateway_token
from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from app.gateway.routes import workspaces
from tests.support.gateway_managed_backends import ManagedBackendGraph, ProcessProbe

LOCAL_GATEWAY_ID = "gateway_" + "1" * 32


@pytest.fixture
def health_registry_state(tmp_path: Path) -> Iterator[GatewayStateStore]:
    with GatewayStateStore(path=tmp_path / "gateway.sqlite") as state:
        yield state


@pytest.fixture
def backend_dto_case(
    tmp_path: Path, managed_backend_factory: Callable[..., ManagedBackendGraph],
    health_registry_state: GatewayStateStore,
) -> Iterator[tuple[GatewayWorkspaceRegistry, ManagedBackendGraph]]:
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "dto-gateway.json", state_store=health_registry_state, gateway_id=LOCAL_GATEWAY_ID)
    targets = tuple(WorkspaceTarget(
        gateway_id=registry.gateway_id,
        workspace_id=f"00000000-0000-4000-8000-{index + 1:012d}", name=f"DTO {index}",
        root_path=str(tmp_path / str(index)), backend_url="http://127.0.0.1:41000",
        connection_kind="local", managed=True,
    ) for index in range(2))
    for target in targets:
        registry.upsert(target, activate=False)
    graph = managed_backend_factory(targets, backend_url=targets[0].backend_url, process=ProcessProbe())
    graph.publish(registry)
    try:
        yield registry, graph
    finally:
        registry.close()


def test_starting_management_route_uses_new_contract_despite_previous_connection_error(
    backend_dto_case: tuple[GatewayWorkspaceRegistry, ManagedBackendGraph],
) -> None:
    registry, graph = backend_dto_case
    target = registry.resolve(graph.targets[0].key)
    registry.upsert(replace(target, connection_error="上次启动失败"), activate=False)
    selector = (target.workspace_id,)
    with pytest.raises(LookupError, match="管理路由不可用"), registry.backend_management_routes(workspace_ids=selector):
        pass
    graph.owner.starting_contract = replace(graph.owner.contract, generation="backend_generation_new")
    with registry.backend_management_routes(workspace_ids=selector, allow_starting=True) as routes:
        route, = routes
        assert route.owner is graph.owner
        assert route.backend_generation == "backend_generation_new"
        assert registry.resolve(target.key).connection_error == "上次启动失败"
    graph.owner.starting_contract = None
    with pytest.raises(LookupError, match="管理路由不可用"), registry.backend_management_routes(
        workspace_ids=selector, allow_starting=True,
    ):
        pass


@pytest.mark.asyncio
async def test_external_registered_route_is_discoverable_without_health_requests(
    tmp_path: Path, health_registry_state: GatewayStateStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "external-gateway.json", state_store=health_registry_state, gateway_id=LOCAL_GATEWAY_ID)
    def unexpected_client(**_options):
        raise AssertionError("不检查健康的列表不应初始化 HTTP/TLS 客户端")

    monkeypatch.setattr("app.gateway.registry.httpx.AsyncClient", unexpected_client)
    try:
        external_id = "00000000-0000-4000-8000-000000000001"
        unconnected_id = "00000000-0000-4000-8000-000000000002"
        for workspace_id, name, backend in (
            (external_id, "external", "http://127.0.0.1:41000"),
            (unconnected_id, "unconnected", ""),
        ):
            registry.upsert(WorkspaceTarget(
                gateway_id=registry.gateway_id, workspace_id=workspace_id,
                name=name, root_path=str(tmp_path / name),
                connection_kind="local", managed=False, backend_url=backend,
            ), activate=False)
        before = health_registry_state.load_workspace_registry()
        targets = [asdict(target) for target in registry.targets()]
        revision, active = registry.registry_revision, registry.active_workspace
        leases = [registry.route_lease(target.key) for target in registry.targets()]
        items = {(item.gateway_id, item.workspace_id): item for item in await registry.list_dtos(check_health=False)}
        external = items[(registry.gateway_id, external_id)]
        assert external.status == external.services["workspace_api"].status == "ready"
        assert registry.resolve_service_url(external_id, "workspace_api") == "http://127.0.0.1:41000"
        assert items[(registry.gateway_id, unconnected_id)].status == "offline"
        assert health_registry_state.load_workspace_registry() == before
        assert [asdict(target) for target in registry.targets()] == targets
        assert (registry.registry_revision, registry.active_workspace) == (revision, active)
        for lease in leases:
            assert not lease.invalidated.is_set()
            assert registry.route_lease((lease.gateway_id, lease.workspace_id)) == lease
    finally:
        registry.close()


@pytest.mark.asyncio
async def test_backend_dtos_probe_published_contract_inside_lifecycle_lock(
    backend_dto_case: tuple[GatewayWorkspaceRegistry, ManagedBackendGraph], monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, graph = backend_dto_case
    client_type = httpx.AsyncClient
    requests: list[httpx.Request] = []

    def response(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        payload: dict[str, object] = {"data": {"healthy": True}}
        if request.url.path == "/api/v1/health":
            payload = {
                "status": "ok",
                "workspace_id": request.headers["X-BoxTeam-Workspace-Id"],
                "backend_generation": graph.owner.contract.generation,
                "mount_manifest_digest": mounted_workspace_manifest_digest(registry.resolve_backend_mounts(graph.owner.contract)),
            }
        return httpx.Response(200, json=payload)

    monkeypatch.setattr("app.gateway.registry.httpx.AsyncClient", lambda **options: client_type(
        **options, transport=httpx.MockTransport(response),
    ))
    async with graph.owner.lock:
        with pytest.raises(LookupError, match="正在切换路由"):
            registry.resolve_service_url(graph.targets[0].key, "workspace_api")
        items = await registry.list_dtos()
        assert all(item.status == "ready" and item.connection_error is None for item in items)
        assert all(item.backend_generation == graph.owner.contract.generation for item in items)
        assert all(item.affected_workspace_ids == list(graph.owner.contract.workspace_ids) for item in items)
        assert graph.owner.error is None
    assert registry.resolve_service_url(graph.targets[0].key, "workspace_api") == graph.owner.contract.backend_url
    assert len([request for request in requests if request.url.path == "/api/v1/health"]) == 2
    assert all(registry.resolve(member_id).connection_error is None for member_id in graph.owner.contract.workspace_ids)


@pytest.mark.asyncio
async def test_member_mount_rollback_does_not_poison_health_of_published_siblings(
    backend_dto_case: tuple[GatewayWorkspaceRegistry, ManagedBackendGraph],
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    registry, graph = backend_dto_case
    owner = graph.owner
    admitted, mounting, sampled, rolled_back = (asyncio.Event() for _ in range(4))
    client_type = httpx.AsyncClient
    candidate = MountedWorkspace("00000000-0000-4000-8000-000000000003", tmp_path / "candidate")
    mounted = registry.resolve_backend_mounts(owner.contract)

    async def response(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/api/v1/health":
            return httpx.Response(200, json={"data": {"healthy": True}})
        admitted.set()
        await mounting.wait()
        payload = {
            "status": "ok",
            "workspace_id": request.headers["X-BoxTeam-Workspace-Id"],
            "backend_generation": owner.contract.generation,
            "mount_manifest_digest": mounted_workspace_manifest_digest((*mounted, candidate)),
        }
        sampled.set()
        await rolled_back.wait()
        return httpx.Response(200, json=payload)

    monkeypatch.setattr("app.gateway.registry.httpx.AsyncClient", lambda **options: client_type(
        **options, transport=httpx.MockTransport(response),
    ))
    pending = asyncio.create_task(registry.list_dtos())
    try:
        await asyncio.wait_for(admitted.wait(), 2)
        async with owner.lock:
            owner.editing_member = candidate.workspace_id
            mounting.set()
            await asyncio.wait_for(sampled.wait(), 2)
            owner.editing_member = None
        rolled_back.set()
        items = await asyncio.wait_for(pending, 2)
        assert all(item.status == "ready" and item.connection_error is None for item in items)
        assert owner.error is None
        assert registry.resolve_service_url(graph.targets[0].key, "workspace_api") == owner.contract.backend_url
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("during_transition", [True, False])
async def test_backend_dto_probe_failure_is_visible_and_only_stable_owner_persists_it(
    backend_dto_case: tuple[GatewayWorkspaceRegistry, ManagedBackendGraph], monkeypatch: pytest.MonkeyPatch, during_transition: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    registry, graph = backend_dto_case
    client_type = httpx.AsyncClient

    def response(request: httpx.Request) -> httpx.Response:
        payload: dict[str, object] = {"data": {"healthy": True}}
        if request.url.path == "/api/v1/health":
            payload = {
                "status": "ok", "workspace_id": request.headers["X-BoxTeam-Workspace-Id"],
                "backend_generation": "wrong-generation",
                "mount_manifest_digest": mounted_workspace_manifest_digest(registry.resolve_backend_mounts(graph.owner.contract)),
            }
        return httpx.Response(200, json=payload)

    monkeypatch.setattr("app.gateway.registry.httpx.AsyncClient", lambda **options: client_type(
        **options, transport=httpx.MockTransport(response),
    ))
    if during_transition:
        await graph.owner.lock.acquire()
    try:
        items = await registry.list_dtos()
        assert all(item.status == "offline" and item.connection_error is not None and "stage=workspace_health, error=RuntimeError" in item.connection_error for item in items)
        assert "managed Backend 健康状态或 generation 不匹配" in caplog.text
        if during_transition:
            assert graph.owner.error is None
            assert all(registry.resolve(member_id).connection_error is None for member_id in graph.owner.contract.workspace_ids)
        else:
            original_error = graph.owner.error
            assert original_error is not None
            await registry.list_dtos()
            assert graph.owner.error == original_error
    finally:
        if during_transition:
            graph.owner.lock.release()


@pytest.mark.asyncio
async def test_old_dto_probe_cannot_mark_newly_published_owner_failed(
    backend_dto_case: tuple[GatewayWorkspaceRegistry, ManagedBackendGraph], monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, graph = backend_dto_case
    old_contract = graph.owner.contract
    entered, release = asyncio.Event(), asyncio.Event()
    client_type = httpx.AsyncClient

    async def response(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/api/v1/health":
            return httpx.Response(200, json={"data": {"healthy": True}})
        entered.set()
        await release.wait()
        return httpx.Response(200, json={
            "status": "ok", "workspace_id": request.headers["X-BoxTeam-Workspace-Id"],
            "backend_generation": "bad-old-proof",
            "mount_manifest_digest": mounted_workspace_manifest_digest(registry.resolve_backend_mounts(old_contract)),
        })

    monkeypatch.setattr("app.gateway.registry.httpx.AsyncClient", lambda **options: client_type(
        **options, transport=httpx.MockTransport(response),
    ))
    pending = asyncio.create_task(registry.list_dtos())
    await asyncio.wait_for(entered.wait(), 2)
    candidate = replace(old_contract, generation="newly-published", backend_url="http://127.0.0.1:41020")
    registry.publish_backend_runtime(graph.owner, candidate, graph.runtimes)
    release.set()
    items = await asyncio.wait_for(pending, 2)
    assert all(item.status == "offline" and item.backend_generation == old_contract.generation for item in items)
    assert graph.owner.contract is candidate
    assert graph.owner.error is None
    assert all(registry.resolve(member_id).connection_error is None for member_id in candidate.workspace_ids)


@pytest.mark.asyncio
async def test_dto_active_state_uses_snapshot_from_list_entry_during_health_probe(
    backend_dto_case: tuple[GatewayWorkspaceRegistry, ManagedBackendGraph], monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, graph = backend_dto_case
    entry_active_workspace = registry.active_workspace
    assert entry_active_workspace is not None
    activated_workspace = next(
        target.key for target in graph.targets
        if target.key != entry_active_workspace
    )
    entered, release = asyncio.Event(), asyncio.Event()
    client_type = httpx.AsyncClient

    async def response(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/api/v1/health":
            return httpx.Response(200, json={"data": {"healthy": True}})
        entered.set()
        await release.wait()
        return httpx.Response(200, json={
            "status": "ok",
            "workspace_id": request.headers["X-BoxTeam-Workspace-Id"],
            "backend_generation": graph.owner.contract.generation,
            "mount_manifest_digest": mounted_workspace_manifest_digest(registry.resolve_backend_mounts(graph.owner.contract)),
        })

    monkeypatch.setattr("app.gateway.registry.httpx.AsyncClient", lambda **options: client_type(
        **options, transport=httpx.MockTransport(response),
    ))
    pending = asyncio.create_task(registry.list_dtos())
    await asyncio.wait_for(entered.wait(), 2)
    registry.activate(activated_workspace)
    release.set()

    items = await asyncio.wait_for(pending, 2)
    assert {
        (item.gateway_id, item.workspace_id) for item in items if item.active
    } == {entry_active_workspace}

    later_items = await asyncio.wait_for(registry.list_dtos(), 2)
    assert {
        (item.gateway_id, item.workspace_id) for item in later_items if item.active
    } == {activated_workspace}


@pytest.fixture(params=["/private/health-source", r"C:\private\health-source", r"\\server\private\health-source"])
def health_error(request: pytest.FixtureRequest) -> RuntimeError:
    return RuntimeError(f"native health rejected: {request.param}")


@pytest.fixture(params=[False, True], ids=["log", "failed-log"])
def health_sink_error(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> OSError | None:
    if not request.param:
        return None
    error = OSError(5, "diagnostic sink rejected", "/private/health-log-sink")

    def reject(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(failures.logger, "error", reject)
    return error


@pytest.fixture
def health_list_http() -> Callable[..., Awaitable[httpx.Response]]:
    original_client = httpx.AsyncClient

    async def listed(registry: GatewayWorkspaceRegistry, *, check_health: bool = True) -> httpx.Response:
        app = FastAPI()
        app.add_middleware(TraceMiddleware)
        app.include_router(workspaces.router)
        app.dependency_overrides[verify_gateway_token] = lambda: "test-token"
        app.dependency_overrides[workspaces.get_registry] = lambda: registry
        async with original_client(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
            response = await client.get("/api/gateway/workspaces", params={"check_health": check_health}, headers={"X-Request-ID": "health-facts-01"})
        assert response.status_code == 200, response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"] == "health-facts-01"
        return response

    return listed


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout_type", [httpx.ReadTimeout, httpx.ConnectTimeout, httpx.WriteTimeout, httpx.PoolTimeout])
async def test_health_timeout_keeps_published_routes_and_recovers_on_next_check(
    backend_dto_case: tuple[GatewayWorkspaceRegistry, ManagedBackendGraph], health_registry_state: GatewayStateStore,
    health_list_http: Callable[..., Awaitable[httpx.Response]], monkeypatch: pytest.MonkeyPatch,
    timeout_type: type[httpx.TimeoutException],
) -> None:
    registry, graph = backend_dto_case
    client_type = httpx.AsyncClient
    target = graph.targets[0]
    timed_out = True
    requests: list[httpx.Request] = []
    before = health_registry_state.load_workspace_registry()
    revision = registry.registry_revision
    leases = [registry.route_lease(member.key) for member in graph.targets]

    def response(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        workspace_id = request.headers["X-BoxTeam-Workspace-Id"]
        if request.url.path == "/api/v1/health":
            if timed_out and workspace_id == target.workspace_id:
                raise timeout_type("probe deadline exceeded", request=request)
            return httpx.Response(200, json={
                "status": "ok", "workspace_id": workspace_id,
                "backend_generation": graph.owner.contract.generation,
                "mount_manifest_digest": mounted_workspace_manifest_digest(registry.resolve_backend_mounts(graph.owner.contract)),
            })
        return httpx.Response(200, json={"data": {"healthy": True}})

    monkeypatch.setattr("app.gateway.registry.httpx.AsyncClient", lambda **options: client_type(
        **options, transport=httpx.MockTransport(response),
    ))
    listed = (await health_list_http(registry)).json()["data"]["items"]
    by_id = {item["workspace_id"]: item for item in listed}
    uncertain = by_id[target.workspace_id]
    assert uncertain["status"] == "ready", "探针超时不能撤销已发布的存活进程与路由"
    assert uncertain["connection_error"] is None
    service = uncertain["services"]["workspace_api"]
    assert service["status"] == "unavailable"
    assert "未确认当前健康状态" in service["error"] and timeout_type.__name__ in service["error"]
    assert not uncertain["config_reload"]["available"]
    assert not any(request.url.path == "/api/v1/config/reload-status"
        and request.headers["X-BoxTeam-Workspace-Id"] == target.workspace_id for request in requests)
    assert by_id[graph.targets[1].workspace_id]["services"]["workspace_api"]["status"] == "ready"
    assert graph.owner.error is None
    assert all(registry.resolve(member.key).connection_error is None for member in graph.targets)
    assert health_registry_state.load_workspace_registry() == before
    assert registry.registry_revision == revision
    for lease in leases:
        assert not lease.invalidated.is_set()
        assert registry.route_lease((lease.gateway_id, lease.workspace_id)) == lease
        assert registry.resolve_service_url((lease.gateway_id, lease.workspace_id), "workspace_api") == graph.owner.contract.backend_url
    assert graph.owner.process is not None and graph.owner.process.is_alive()

    # 后端下一次恢复响应即可确认健康，不需要重启、重新发布或清除持久错误。
    timed_out = False
    recovered = (await health_list_http(registry)).json()["data"]["items"]
    assert all(item["status"] == "ready" and item["connection_error"] is None for item in recovered)
    assert all(item["services"]["workspace_api"]["status"] == "ready"
        and item["services"]["workspace_api"]["error"] is None and item["config_reload"]["available"] for item in recovered)
    assert graph.owner.error is None
    assert health_registry_state.load_workspace_registry() == before


@pytest.mark.asyncio
async def test_workspace_health_http_failure_does_not_retire_shared_backend(
    backend_dto_case: tuple[GatewayWorkspaceRegistry, ManagedBackendGraph],
    health_registry_state: GatewayStateStore,
    health_list_http: Callable[..., Awaitable[httpx.Response]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, graph = backend_dto_case
    failing, healthy = graph.targets
    client_type = httpx.AsyncClient
    before = health_registry_state.load_workspace_registry()
    leases = [registry.route_lease(member.key) for member in graph.targets]
    rejected = True

    def response(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/config/reload-status":
            return httpx.Response(200, json={"data": {"healthy": True}})
        workspace_id = request.headers["X-BoxTeam-Workspace-Id"]
        if rejected and workspace_id == failing.workspace_id:
            return httpx.Response(500, json={"detail": "工作区自己的运行任务失败"})
        return httpx.Response(200, json={
            "status": "ok", "workspace_id": workspace_id,
            "backend_generation": graph.owner.contract.generation,
            "mount_manifest_digest": mounted_workspace_manifest_digest(registry.resolve_backend_mounts(graph.owner.contract)),
        })

    monkeypatch.setattr("app.gateway.registry.httpx.AsyncClient", lambda **options: client_type(
        **options, transport=httpx.MockTransport(response),
    ))
    items = (await health_list_http(registry)).json()["data"]["items"]
    by_id = {item["workspace_id"]: item for item in items}
    assert by_id[failing.workspace_id]["status"] == "offline"
    assert by_id[failing.workspace_id]["connection_error"] == (
        by_id[failing.workspace_id]["services"]["workspace_api"]["error"]
    ) == "健康检查返回 HTTP 500"
    assert by_id[healthy.workspace_id]["status"] == "ready" and by_id[healthy.workspace_id]["connection_error"] is None
    assert graph.owner.error is None and health_registry_state.load_workspace_registry() == before
    for lease in leases:
        key = (lease.gateway_id, lease.workspace_id)
        assert not lease.invalidated.is_set()
        assert registry.resolve_service_url(key, "workspace_api") == graph.owner.contract.backend_url

    rejected = False
    items = await registry.list_dtos(workspace_keys={failing.key})
    assert [(item.workspace_id, item.status, item.connection_error) for item in items] == [
        (failing.workspace_id, "ready", None),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["process-exit", "connection-refused"])
async def test_confirmed_backend_failure_still_invalidates_group_routes(
    backend_dto_case: tuple[GatewayWorkspaceRegistry, ManagedBackendGraph],
    health_list_http: Callable[..., Awaitable[httpx.Response]], monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    registry, graph = backend_dto_case
    client_type = httpx.AsyncClient
    leases = [registry.route_lease(member.key) for member in graph.targets]
    requests: list[httpx.Request] = []
    if fault == "process-exit":
        process = graph.owner.process
        assert isinstance(process, ProcessProbe)
        process.alive = False

    def response(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise httpx.ConnectError("connection refused", request=request)

    monkeypatch.setattr("app.gateway.registry.httpx.AsyncClient", lambda **options: client_type(
        **options, transport=httpx.MockTransport(response),
    ))
    items = (await health_list_http(registry)).json()["data"]["items"]
    assert graph.owner.error is not None
    assert all(item["status"] == "offline" and item["services"]["workspace_api"]["status"] == "offline"
        and item["connection_error"] == graph.owner.error for item in items)
    assert all(registry.resolve(member.key).connection_error == graph.owner.error for member in graph.targets)
    assert all(lease.invalidated.is_set() for lease in leases)
    for member in graph.targets:
        with pytest.raises(RuntimeError):
            registry.resolve_service_url(member.key, "workspace_api")
    assert bool(requests) == (fault == "connection-refused")


@pytest.mark.asyncio
@pytest.mark.parametrize(("fault", "stage"), [
    ("backend", "backend_runtime_health"), ("workspace", "workspace_health"),
    ("config", "config_status"),
])
async def test_health_failure_facts_cross_http_persistence_and_cold_read(
    backend_dto_case: tuple[GatewayWorkspaceRegistry, ManagedBackendGraph], health_registry_state: GatewayStateStore,
    health_error: RuntimeError, health_sink_error: OSError | None,
    health_list_http: Callable[..., Awaitable[httpx.Response]], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    fault: str, stage: str,
) -> None:
    registry, graph = backend_dto_case
    original_client = httpx.AsyncClient
    original_assert_healthy = graph.owner.assert_healthy
    fault_enabled = True
    before = health_registry_state.load_workspace_registry()
    bad_urls: set[str] = set()

    def assert_healthy() -> None:
        if fault == "backend" and fault_enabled:
            raise health_error
        original_assert_healthy()

    def response(request: httpx.Request) -> httpx.Response:
        if fault_enabled and (
            fault == "workspace" and request.url.path == "/api/v1/health"
            or fault == "config" and request.url.path == "/api/v1/config/reload-status"
            or str(request.url) in bad_urls
        ):
            raise health_error
        payload: dict[str, object] = {"data": {"healthy": True}}
        if request.url.path == "/api/v1/health":
            payload = {
                "status": "ok", "workspace_id": request.headers["X-BoxTeam-Workspace-Id"],
                "backend_generation": graph.owner.contract.generation,
                "mount_manifest_digest": mounted_workspace_manifest_digest(registry.resolve_backend_mounts(graph.owner.contract)),
            }
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(graph.owner, "assert_healthy", assert_healthy)
    monkeypatch.setattr("app.gateway.registry.httpx.AsyncClient", lambda **options: original_client(**options, transport=httpx.MockTransport(response)))
    listed = await health_list_http(registry, check_health=fault != "backend")
    assert "health-log-sink" not in listed.text
    items = listed.json()["data"]["items"]
    assert len(items) == 2
    for item in items:
        detail = item["config_reload"]["error"] if fault == "config" else item["services"]["workspace_api"]["error"]
        assert f"stage={stage}, error=RuntimeError" in detail
        assert f"reason={health_error}" in detail
        assert ("diagnostic_sink_error=OSError" in detail) == (health_sink_error is not None)
        assert item["backend_generation"] == graph.owner.contract.generation
        assert item["affected_workspace_ids"] == list(graph.owner.contract.workspace_ids)
        if fault == "config":
            assert item["status"] == "ready" and item["connection_error"] is None
            assert not item["config_reload"]["available"]
        else:
            assert item["status"] == "offline" and item["connection_error"] == graph.owner.error
            assert registry.resolve(item["workspace_id"]).connection_error == item["connection_error"]
    if health_sink_error is None:
        assert any(
            f"\nRuntimeError: {health_error}\n" in record.getMessage()
            for record in caplog.records if record.name == "app.core.failures"
        )
    else:
        assert any(str(health_sink_error) in note for note in health_error.__notes__)
    if fault == "config":
        assert health_registry_state.load_workspace_registry() == before
    else:
        assert graph.owner.error and str(health_error) in graph.owner.error

    # 原探针故障消失不代表完整组已恢复，必须继续保留原错误直到生命周期owner发布恢复。
    fault_enabled = False
    if fault != "config":
        assert all(item["status"] == "offline" for item in (await health_list_http(registry, check_health=False)).json()["data"]["items"])
    else:
        repaired = await health_list_http(registry)
        assert all(item["config_reload"]["available"] and item["config_reload"]["error"] is None for item in repaired.json()["data"]["items"])
        assert health_registry_state.load_workspace_registry() == before
    persisted_failure = health_registry_state.load_workspace_registry()
    path = registry._storage_path
    registry.close()
    health_registry_state.close()
    with (
        GatewayStateStore(path=health_registry_state.path) as cold_state,
        closing(GatewayWorkspaceRegistry(storage_path=path, state_store=cold_state, gateway_id=registry.gateway_id)) as cold,
    ):
        assert cold_state.load_workspace_registry() == persisted_failure
        cold_response = await health_list_http(cold, check_health=False)
        assert "health-log-sink" not in cold_response.text
        if fault != "config":
            # 冷registry尚无进程，列表报告当前未运行；持久原故障不能因此被改写。
            for item in cold_response.json()["data"]["items"]:
                assert item["status"] == "offline"
                assert "stage=backend_runtime_health, error=RuntimeError" in item["connection_error"]
                assert cold.resolve(item["workspace_id"]).connection_error == items[0]["connection_error"]
        assert cold_state.load_workspace_registry() == persisted_failure
