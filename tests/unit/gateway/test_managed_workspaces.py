import asyncio
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Event
from unittest.mock import Mock
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from app.core.trace_middleware import TraceMiddleware
from app.core.workspace_identity import (
    load_or_create_workspace_id,
    read_workspace_id,
    workspace_identity_path,
)
from app.gateway.auth import (
    GatewayAuthContext,
    verify_federation_token,
    verify_gateway_access,
    verify_gateway_token,
)
from app.gateway.config import GatewayConfig, GatewayConfigReloadService
from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.credentials import FederationCredentialStore
from app.gateway.federation import request_remote_gateway_management
from app.gateway.managed_workspaces import (
    create_direct_managed_workspace,
    remove_direct_managed_workspace,
)
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from app.gateway.routes import federation, workspaces_lifecycle, workspaces_managed
from app.gateway.routes._shared import get_registry, get_workspace_runtime_controller
from app.gateway.runtime.controller import GatewayWorkspaceRuntimeController
from app.gateway.runtime.local_workspace import ManagedBackendStartup
from app.gateway.runtime.managed_backend import ManagedBackendOwner
from app.gateway.runtime.service_plugins.runtime import GatewayPluginRuntime
from app.gateway.runtime.workspace import WorkspaceRuntime
from app.gateway.server.port_forwarding import get_port_forward_manager
from tests.support.gateway_managed_backends import ProcessProbe

GATEWAY_ID = "gateway_00000000000040008000000000000001"


@dataclass
class CreationBoundary:
    error: BaseException | None = None
    fail_validation: bool = False
    processes: list[ProcessProbe] = field(default_factory=list)
    request_ids: list[str] = field(default_factory=list)


@pytest.fixture
def creation_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """只替换工作区身份 CLI 和进程启动，保留原创建、发布及失败结算。"""
    boundary = CreationBoundary()
    backend_id = "00000000-0000-4000-8000-000000000001"
    monkeypatch.setattr("app.gateway.registry.runtime.resolve_backend_workspace_id", lambda *_, **__: backend_id)
    monkeypatch.setattr("app.gateway.registry.runtime.find_backend_workspace_id",
        lambda _, root: read_workspace_id(root) if workspace_identity_path(root).is_file() else None)

    async def validate(*_, **__):
        if boundary.fail_validation and boundary.error is not None:
            raise boundary.error

    async def start(*, owner: ManagedBackendOwner, **_):
        await validate()
        process = ProcessProbe("backend")
        boundary.processes.append(process)
        owner.set_process(process)
        member = owner.contract.members[0]
        runtime = WorkspaceRuntime(
            service_urls={"workspace_api": "http://127.0.0.1:42000"},
            backend_owner=owner, workspace_id=backend_id,
        )
        owner.unpublished_runtimes[member.workspace_id] = runtime
        if boundary.error is not None:
            raise boundary.error
        return ManagedBackendStartup(replace(owner.contract, backend_url="http://127.0.0.1:42000"), {member.workspace_id: runtime}, {})

    original_start = GatewayWorkspaceRuntimeController.start_managed_backend

    async def record_request(controller, workspace_id, **options):
        request_id = options["request_id"]
        boundary.request_ids.append(request_id)
        return await original_start(controller, workspace_id, **options)

    monkeypatch.setattr("app.gateway.runtime.group_actions.validate_managed_backend_bindings", validate)
    monkeypatch.setattr("app.gateway.runtime.group_actions.start_managed_backend_runtime", start)
    monkeypatch.setattr(GatewayWorkspaceRuntimeController, "start_managed_backend", record_request)
    monkeypatch.setenv("BACKYARD_HOME", str(tmp_path / "home"))
    return boundary


@pytest.fixture
def creation_registry(tmp_path: Path):
    with GatewayStateStore(path=tmp_path / "gateway.sqlite") as store:
        yield GatewayWorkspaceRegistry(gateway_id=GATEWAY_ID, storage_path=tmp_path / "workspaces.json", state_store=store)


@pytest.fixture
def creation_inputs():
    config = Mock(spec=GatewayConfigReloadService)
    config.config = GatewayConfig(revision="template-empty", payload={})
    lock = asyncio.Lock()
    config.mutation_guard = lambda: lock
    plugins = Mock(spec=GatewayPluginRuntime)
    return config, plugins


@pytest.fixture
def creation_app(creation_registry: GatewayWorkspaceRegistry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, creation_inputs):
    from app.gateway.main import gateway_http_exception_handler

    application = FastAPI()
    application.state.gateway_id = creation_registry.gateway_id
    application.state.registry = creation_registry
    application.state.gateway_config_reload, application.state.service_plugins = creation_inputs
    application.add_middleware(TraceMiddleware)
    application.exception_handler(HTTPException)(gateway_http_exception_handler)
    application.dependency_overrides[verify_gateway_token] = lambda: "local-token"
    application.dependency_overrides[verify_gateway_access] = lambda: GatewayAuthContext(kind="local")
    application.dependency_overrides[verify_federation_token] = lambda: GatewayAuthContext(
        kind="federation", peer_gateway_id="paired-gateway",
    )
    application.dependency_overrides[get_registry] = lambda: creation_registry
    application.dependency_overrides[get_port_forward_manager] = lambda: None
    application.dependency_overrides[get_workspace_runtime_controller] = lambda: GatewayWorkspaceRuntimeController(
        registry=creation_registry, project_root=tmp_path, log_dir=tmp_path / "logs",
    )
    original_list = creation_registry.list_dtos

    async def list_without_network(**_):
        return await original_list(check_health=False)

    monkeypatch.setattr(creation_registry, "list_dtos", list_without_network)
    for module in (workspaces_lifecycle, workspaces_managed, federation):
        application.include_router(module.router)
        monkeypatch.setattr(module, "get_project_root", lambda: tmp_path)
    return application


@pytest.mark.asyncio
@pytest.mark.parametrize("federated", [False, True], ids=["local", "federation"])
async def test_duplicate_managed_workspace_explains_existing_target_without_mutation(
    creation_app: FastAPI, creation_registry: GatewayWorkspaceRegistry,
    creation_boundary: CreationBoundary, tmp_path: Path, federated: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "registered"
    root.mkdir()
    workspace_id = load_or_create_workspace_id(root)
    monkeypatch.setattr("app.gateway.registry.runtime.resolve_backend_workspace_id", lambda *_, **__: workspace_id)
    target = creation_registry.upsert(WorkspaceTarget(gateway_id=GATEWAY_ID,
        workspace_id=workspace_id, name="已添加工作区", root_path=str(root),
        backend_url="http://127.0.0.1:43001", connection_kind="local", managed=True,
    ))
    revision = creation_registry.registry_revision
    original_identity = workspace_identity_path(root).read_bytes()
    path = "/api/gateway/federation/managed-workspaces" if federated else "/api/gateway/managed-workspaces"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=creation_app), base_url="http://gateway") as client:
        response = await client.post(path, json={"root_path": str(root)}, headers={"X-Request-ID": "duplicate-workspace"})
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "所选工作区已添加，请从资源管理器打开已有工作区。"
    assert response.headers["X-Request-ID"] == "duplicate-workspace"
    assert str(root) not in response.text
    assert creation_registry.resolve(target.key) is target
    assert creation_registry.registry_revision == revision
    assert workspace_identity_path(root).read_bytes() == original_identity
    assert creation_boundary.processes == []
    assert creation_boundary.request_ids == []


@pytest.mark.asyncio
async def test_external_registration_confirms_health_installation_domain_without_rebinding(
    creation_app: FastAPI, creation_registry: GatewayWorkspaceRegistry, creation_boundary: CreationBoundary,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "external"
    root.mkdir()
    creation_app.state.gateway_config = GatewayConfig()
    installation_domain = "00000000-0000-4000-8000-000000000099"
    health_requests: list[str] = []

    async def health(url: str, workspace_id: str, **_):
        health_requests.append(url)
        return {"workspace_id": workspace_id, "backend_id": installation_domain}

    monkeypatch.setattr(workspaces_lifecycle, "wait_for_workspace_health", health)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=creation_app), base_url="http://gateway") as client:
        payload = {"root_path": str(root), "backend_url": "http://127.0.0.1:43001"}
        accepted = await client.post("/api/gateway/workspaces/local", json=payload)
        assert accepted.status_code == 200, accepted.text
        [target] = creation_registry.targets()
        assert target.backend_id == installation_domain and not target.managed
        installation_domain = "00000000-0000-4000-8000-000000000098"
        rejected = await client.post("/api/gateway/workspaces/local", json=payload)
        assert rejected.status_code == 400, rejected.text
        assert creation_registry.resolve(target.key) is target
        assert target.backend_id == "00000000-0000-4000-8000-000000000099"
    assert health_requests == ["http://127.0.0.1:43001/api/v1/health"] * 2
    assert creation_boundary.processes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("external", [False, True], ids=["managed", "external"])
@pytest.mark.parametrize("damage", ["missing", "mismatch", "root_missing"])
async def test_reregister_known_root_never_reinitializes_or_rebinds_identity(
    creation_app: FastAPI, creation_registry: GatewayWorkspaceRegistry,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, external: bool, damage: str, creation_inputs, controlled_controller_factory,
) -> None:
    root = tmp_path / "registered"
    root.mkdir()
    original_id = load_or_create_workspace_id(root)
    target = creation_registry.upsert(WorkspaceTarget(gateway_id=GATEWAY_ID,
        workspace_id=original_id, name="原登记",
        root_path=str(root), backend_url="http://127.0.0.1:43001",
         connection_kind="local", managed=False,
    ))
    identity = workspace_identity_path(root)
    if damage in {"missing", "root_missing"}:
        identity.unlink()
        if damage == "root_missing":
            identity.parent.rmdir()
            root.rmdir()
    else:
        identity.write_text('{"workspace_id":"00000000-0000-4000-8000-000000000099"}\n')
    before = identity.read_bytes() if identity.exists() else None
    state = creation_registry._state_store
    assert state is not None
    saved, revision = state.load_workspace_registry(), creation_registry.registry_revision
    later_calls: list[str] = []

    async def unexpected_health(*_args: object, **_kwargs: object) -> None:
        later_calls.append("health")
        raise AssertionError("身份核验失败后不能访问后端")

    async def unexpected_start(*_args: object, **_kwargs: object) -> None:
        later_calls.append("start")
        raise AssertionError("身份核验失败后不能启动后端")

    creation_app.state.gateway_config = GatewayConfig()
    monkeypatch.setattr(workspaces_lifecycle, "get_project_root", Path.cwd)
    monkeypatch.setattr(workspaces_lifecycle, "wait_for_workspace_health", unexpected_health)
    monkeypatch.setattr(GatewayWorkspaceRuntimeController, "start_managed_backend", unexpected_start)
    if external:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=creation_app, raise_app_exceptions=False), base_url="http://gateway",
        ) as client:
            response = await client.post("/api/gateway/workspaces/local", json={
                "root_path": str(root), "backend_url": target.backend_url,
            })
        assert response.status_code == (500 if damage == "missing" else 400), response.text
    else:
        with pytest.raises((RuntimeError, ValueError, FileNotFoundError)):
            await create_direct_managed_workspace(
                config=creation_inputs[0], plugins=creation_inputs[1],
                registry=creation_registry, project_root=Path.cwd(), controller=controlled_controller_factory(creation_registry),
                root_path=str(root), name=None, create_directory=True, request_id="known-root-reregister",
            )
    assert (identity.read_bytes() if identity.exists() else None) == before
    assert state.load_workspace_registry() == saved and creation_registry.registry_revision == revision
    assert creation_registry.resolve(target.workspace_id).workspace_id == original_id
    assert later_calls == []
    assert root.exists() is (damage != "root_missing")


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["workspaces/local", "managed-workspaces", "federation/managed-workspaces"])
@pytest.mark.parametrize("fail_validation", [False, True])
@pytest.mark.parametrize(("error_type", "native_location"), [
    (PermissionError, "/private/create-failure"), (ValueError, r"C:\private\create-failure"),
    (RuntimeError, r"\\server\private\create-failure"),
])
async def test_creation_http_keeps_owner_failure_facts_and_recovers_by_original_start(
    creation_app: FastAPI, creation_registry: GatewayWorkspaceRegistry, creation_boundary: CreationBoundary,
    tmp_path: Path, endpoint: str, error_type: type[Exception], native_location: str, fail_validation: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    registry = creation_registry
    root = tmp_path / "selected"
    root.mkdir()
    primary = error_type(f"startup failed: {native_location}, token=test-create-credential")
    creation_boundary.error = primary
    creation_boundary.fail_validation = fail_validation
    request_id = "req_creation_failure"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=creation_app), base_url="http://gateway") as client:
        response = await client.post(f"/api/gateway/{endpoint}", json={"root_path": str(root)}, headers={"X-Request-ID": request_id})
        expected_status = 400 if error_type is ValueError else (500 if endpoint == "workspaces/local" else 502)
        assert response.status_code == expected_status, response.text
        assert response.json()["request_id"] == response.headers["X-Request-ID"] == request_id
        assert "startup failed:" in response.text and "test-create-credential" not in response.text
        target, = registry.targets()
        owner = registry.backend_owner(target.workspace_id)
        assert owner is not None and owner.process is None and not owner.unpublished_runtimes
        expected = f"Backend 启动失败: owner={owner.contract.owner_id}: stage=backend_start, error={error_type.__name__}"
        if error_type is PermissionError:
            expected += ", errno=None"
        assert owner.error == target.connection_error
        assert owner.error.startswith(f"{expected}, reason=startup failed:")
        assert "test-create-credential" not in owner.error
        assert creation_boundary.request_ids == [request_id]
        if fail_validation:
            assert not creation_boundary.processes
        else:
            assert creation_boundary.processes[0].closed
        diagnostic, = (
            record for record in caplog.records if record.name == "app.core.failures"
            and "stage=backend_start" in record.getMessage()
        )
        assert diagnostic.exc_info is None
        assert f"{error_type.__name__}: startup failed:" in diagnostic.getMessage()
        assert "test-create-credential" not in diagnostic.getMessage()
        cold = GatewayWorkspaceRegistry(gateway_id=GATEWAY_ID, storage_path=registry._storage_path, state_store=registry._state_store)
        assert cold.resolve(target.workspace_id).connection_error == owner.error
        cold_owner = cold.backend_owner(target.workspace_id)
        assert cold_owner is not None and cold_owner.contract == owner.contract
        generation = owner.contract.generation
        creation_boundary.error = None
        retry = await client.post(f"/api/gateway/workspaces/{target.workspace_id}/runtime/start", headers={"X-Request-ID": "req_creation_retry"})
        assert retry.status_code == 200, retry.text
        assert registry.backend_owner(target.workspace_id) is owner and owner.contract.generation == generation
        assert registry.resolve(target.workspace_id).connection_error is None and owner.error is None
        assert registry.managed_runtime(target.workspace_id).backend_owner is owner
        process = creation_boundary.processes[-1]
        assert owner.process is process and not process.closed
        assert root.is_dir()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["workspaces/local", "managed-workspaces", "federation/managed-workspaces"])
async def test_creation_observer_failure_keeps_published_runtime_and_original_exception(
    creation_app: FastAPI, creation_registry: GatewayWorkspaceRegistry, creation_boundary: CreationBoundary,
    tmp_path: Path, endpoint: str, caplog: pytest.LogCaptureFixture,
) -> None:
    registry = creation_registry
    root = tmp_path / "selected"
    root.mkdir()
    primary = RuntimeError("observer failed, token=test-observer-credential")

    def observer():
        if any(registry.has_runtime(target.workspace_id) for target in registry.targets()):
            raise primary

    registry.add_commit_observer(observer)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=creation_app), base_url="http://gateway") as client:
            response = await client.post(f"/api/gateway/{endpoint}", json={"root_path": str(root)}, headers={"X-Request-ID": "req_creation_observer"})
        assert response.status_code == (500 if endpoint == "workspaces/local" else 502), response.text
        assert "observer failed" in response.text and "test-observer-credential" not in response.text
        assert response.json()["request_id"] == response.headers["X-Request-ID"] == "req_creation_observer"
        target, = registry.targets()
        owner = registry.backend_owner(target.workspace_id)
        assert owner is not None and owner.error is None and target.connection_error is None
        assert registry.managed_runtime(target.workspace_id).backend_owner is owner
        process = creation_boundary.processes[0]
        assert owner.process is process and not process.closed
        assert not owner.unpublished_runtimes
        diagnostic, = (record for record in caplog.records if record.name == "app.core.failures")
        assert diagnostic.exc_info is None
        assert "RuntimeError: observer failed" in diagnostic.getMessage()
        assert "test-observer-credential" not in diagnostic.getMessage()
        cold = GatewayWorkspaceRegistry(gateway_id=GATEWAY_ID, storage_path=registry._storage_path, state_store=registry._state_store)
        assert cold.resolve(target.workspace_id).connection_error is None
        cold_owner = cold.backend_owner(target.workspace_id)
        assert cold_owner is not None and cold_owner.contract == owner.contract
    finally:
        registry.remove_commit_observer(observer)


@pytest.mark.asyncio
@pytest.mark.parametrize("sink_fails", [False, True])
async def test_creation_cancellation_preserves_identity_and_owner_cleanup(
    creation_app: FastAPI, creation_registry: GatewayWorkspaceRegistry, creation_boundary: CreationBoundary,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sink_fails: bool,
) -> None:
    primary = asyncio.CancelledError("cancelled by caller, token=test-cancel-credential")
    creation_boundary.error = primary
    if sink_fails:
        def fail_log(*_, **__):
            raise RuntimeError("diagnostic sink failed")
        monkeypatch.setattr("app.core.failures.logger.error", fail_log)
    root = tmp_path / "selected"
    root.mkdir()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=creation_app), base_url="http://gateway") as client:
        with pytest.raises(asyncio.CancelledError) as raised:
            await client.post("/api/gateway/managed-workspaces", json={"root_path": str(root)}, headers={"X-Request-ID": "req_creation_cancel"})
    assert raised.value is primary
    target, = creation_registry.targets()
    owner = creation_registry.backend_owner(target.workspace_id)
    assert owner is not None and owner.process is None and not owner.unpublished_runtimes
    assert owner.error is not None and owner.error == target.connection_error
    assert "error=CancelledError" in owner.error
    assert "reason=cancelled by caller" in owner.error and "test-cancel-credential" not in owner.error
    assert creation_boundary.processes[0].closed
    assert creation_boundary.request_ids == ["req_creation_cancel"]
    assert ("diagnostic_sink_error=RuntimeError" in owner.error) is sink_fails


@pytest.mark.asyncio
async def test_creation_recording_failure_does_not_replace_original_start_error(
    creation_app: FastAPI, creation_registry: GatewayWorkspaceRegistry, creation_boundary: CreationBoundary,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    primary = RuntimeError("start failed, token=test-primary-credential")
    secondary = OSError(5, "record failed", str(tmp_path / "private-record"))
    creation_boundary.error = primary

    def fail_record(*_):
        raise secondary

    monkeypatch.setattr(creation_registry, "mark_backend_error", fail_record)
    root = tmp_path / "selected"
    root.mkdir()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=creation_app), base_url="http://gateway") as client:
        response = await client.post("/api/gateway/managed-workspaces", json={"root_path": str(root)})
    assert response.status_code == 502
    assert "private-record" not in response.text and "test-primary-credential" not in response.text
    assert response.json()["detail"].startswith(
        "工作区创建失败: stage=workspace_create, error=RuntimeError, reason=start failed"
    )
    diagnostic, = (
        record for record in caplog.records if record.name == "app.core.failures"
        and "stage=workspace_create" in record.getMessage()
    )
    assert diagnostic.exc_info is None
    assert "RuntimeError: start failed" in diagnostic.getMessage()
    assert "test-primary-credential" not in diagnostic.getMessage()
    assert any("记录Backend启动失败状态出错" in note and "private-record" in note for note in primary.__notes__)
    assert creation_boundary.processes[0].closed


@pytest.fixture(autouse=True)
def _hermetic_proxy_env(monkeypatch: pytest.MonkeyPatch):
    """R19 测试内 hermetic 修复：清掉本机代理环境变量。

    本文件用例不经外部网络；而环境的 NO_PROXY 含 IPv6 字面量（``::1``/
    ``[::1]``）会让用例内（或被测 gateway 代码内）构造的 httpx 客户端在
    代理解析时直接抛 ``InvalidURL: Invalid port: ':1]'``——属外部环境噪
    声混入测试。与 R18 对 gateway 会话上下文客户端的同类修复一致（任务
    书许可的 monkeypatch 清 ``*_proxy`` 做法）；清掉后客户端不取代理，
    与用例意图一致。
    """
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def controlled_controller_factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def build(registry: GatewayWorkspaceRegistry) -> GatewayWorkspaceRuntimeController:
        controller = GatewayWorkspaceRuntimeController(
            registry=registry, project_root=tmp_path, log_dir=tmp_path / "logs",
            drain_timeout_seconds=0,
        )
        async def action(*_, **__):
            return {}
        async def status(*_, **__):
            return {"lifecycle_state": "ready", "accepting_jobs": True, "blockers": []}
        monkeypatch.setattr(controller, "_runtime_action", action)
        monkeypatch.setattr(controller, "_runtime_status", status)
        return controller
    return build


@pytest.mark.asyncio
async def test_create_and_remove_direct_managed_workspace_preserves_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_controller_factory, creation_inputs,
) -> None:
    registry = GatewayWorkspaceRegistry(gateway_id=GATEWAY_ID, storage_path=tmp_path / "workspaces.json")
    workspace_root = tmp_path / "created" / "workspace"
    monkeypatch.setattr(
        "app.gateway.registry.runtime.resolve_backend_workspace_id",
        lambda *_, **__: "00000000-0000-4000-8000-000000000001",
    )

    backend = ProcessProbe("backend")
    async def start_runtime(*, owner, **_):
        owner.set_process(backend)
        member = owner.contract.members[0]
        contract = replace(owner.contract, backend_url="http://127.0.0.1:42000")
        runtime = WorkspaceRuntime(
            service_urls={"workspace_api": "http://127.0.0.1:42000"},
            backend_owner=owner, workspace_id=member.workspace_id,
        )
        owner.unpublished_runtimes[member.workspace_id] = runtime
        return ManagedBackendStartup(contract, {member.workspace_id: runtime}, {})
    async def listed(**_):
        return []
    async def bindings_valid(*_, **__):
        return None
    monkeypatch.setattr("app.gateway.runtime.group_actions.validate_managed_backend_bindings", bindings_valid)
    monkeypatch.setattr("app.gateway.runtime.group_actions.start_managed_backend_runtime", start_runtime)
    monkeypatch.setattr(registry, "list_dtos", listed)
    controller = controlled_controller_factory(registry)

    target = await create_direct_managed_workspace(
        config=creation_inputs[0], plugins=creation_inputs[1],
        registry=registry,
        project_root=tmp_path,
        controller=controller,
        root_path=str(workspace_root),
        name="Remote project",
        create_directory=True,
        request_id="req_create_direct",
    )

    assert workspace_root.is_dir()
    assert target.name == "Remote project"
    assert target.managed is True
    assert target.backend_url == "http://127.0.0.1:42000"
    assert registry.has_runtime(target.workspace_id) is True
    owner = registry.backend_owner(target.workspace_id)
    assert owner is not None and owner.process is backend
    assert owner.contract.workspace_ids == (target.workspace_id,)
    assert registry.resolve(target.workspace_id).root_path == str(workspace_root)

    with pytest.raises(ValueError, match="已经由当前 Gateway 托管") as duplicate:
        await create_direct_managed_workspace(
            config=creation_inputs[0], plugins=creation_inputs[1],
            registry=registry, project_root=tmp_path, controller=controller,
            root_path=str(workspace_root), name=None, create_directory=False,
            request_id="req_create_duplicate",
        )
    assert str(workspace_root) not in str(duplicate.value)

    registry.upsert(
        WorkspaceTarget(gateway_id=GATEWAY_ID,
            workspace_id='00000000-0000-4000-8000-000000000002',
            name="Kept",
            root_path=str(tmp_path / "kept"),
            backend_url="http://127.0.0.1:41235",
            connection_kind="local",

            managed=True,
        ),
        activate=False,
    )

    result = await remove_direct_managed_workspace(
        registry, target.workspace_id, controller=controller, request_id="remove",
    )
    assert result.status == "stopped"

    assert workspace_root.is_dir()
    assert backend.closed
    with pytest.raises(LookupError, match="不存在"):
        registry.resolve(target.workspace_id)


@pytest.mark.asyncio
async def test_create_direct_managed_workspace_requires_existing_directory_when_disabled(
    tmp_path: Path, creation_inputs, controlled_controller_factory,
) -> None:
    registry = GatewayWorkspaceRegistry(gateway_id=GATEWAY_ID, storage_path=tmp_path / "workspaces.json")
    controller = controlled_controller_factory(registry)

    with pytest.raises(FileNotFoundError, match="目录不存在"):
        await create_direct_managed_workspace(
            config=creation_inputs[0], plugins=creation_inputs[1],
            registry=registry,
            project_root=tmp_path,
            controller=controller,
            root_path=str(tmp_path / "missing"),
            name=None,
            create_directory=False,
            request_id="req_create_missing",
        )

    with pytest.raises(ValueError, match="绝对路径"):
        await create_direct_managed_workspace(
            config=creation_inputs[0], plugins=creation_inputs[1],
            registry=registry,
            project_root=tmp_path,
            controller=controller,
            root_path="relative/workspace",
            name=None,
            create_directory=True,
            request_id="req_create_relative",
        )


@pytest.mark.asyncio
async def test_remove_direct_managed_workspace_rejects_default_and_external_targets(
    tmp_path: Path, controlled_controller_factory,
) -> None:
    registry = GatewayWorkspaceRegistry(gateway_id=GATEWAY_ID, storage_path=tmp_path / "workspaces.json")
    registry.upsert(
        WorkspaceTarget(gateway_id=GATEWAY_ID,
            workspace_id='00000000-0000-4000-8000-000000000001',
            name="Default",
            root_path=str(tmp_path / "default"),
            backend_url="http://127.0.0.1:41000",
            connection_kind="local",

            managed=True,
            removable=False,
            system_default=True,
        )
    )
    registry.upsert(
        WorkspaceTarget(gateway_id=GATEWAY_ID,
            workspace_id='00000000-0000-4000-8000-000000000002',
            name="External",
            root_path=str(tmp_path / "external"),
            backend_url="http://127.0.0.1:41001",
            connection_kind="local",

            managed=False,
        ),
        activate=False,
    )

    with pytest.raises(PermissionError, match="请先将其他工作区设为默认"):
        await remove_direct_managed_workspace(registry, "00000000-0000-4000-8000-000000000001", controller=controlled_controller_factory(registry), request_id="default")
    with pytest.raises(ValueError, match="直接托管"):
        await remove_direct_managed_workspace(registry, "00000000-0000-4000-8000-000000000002", controller=controlled_controller_factory(registry), request_id="external")


@pytest.mark.asyncio
async def test_remove_direct_managed_workspace_keeps_last_target(tmp_path: Path, controlled_controller_factory) -> None:
    registry = GatewayWorkspaceRegistry(gateway_id=GATEWAY_ID, storage_path=tmp_path / "workspaces.json")
    registry.upsert(
        WorkspaceTarget(gateway_id=GATEWAY_ID,
            workspace_id='00000000-0000-4000-8000-000000000001',
            name="Only",
            root_path=str(tmp_path / "only"),
            backend_url="http://127.0.0.1:41000",
            connection_kind="local",

            managed=True,
        )
    )

    with pytest.raises(ValueError, match="至少需要保留"):
        await remove_direct_managed_workspace(registry, "00000000-0000-4000-8000-000000000001", controller=controlled_controller_factory(registry), request_id="only")


@pytest.mark.asyncio
async def test_remote_management_request_forwards_federation_and_request_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    credential = FederationCredentialStore(
        storage_path=tmp_path / "federation.json"
    ).issue(
        connection_id="rgw_test",
        peer_gateway_id="gateway_remote",
    )

    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"data": {"items": []}})

    client_class = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **options: client_class(
        **options, transport=httpx.MockTransport(respond),
    ))

    result = await request_remote_gateway_management(
        gateway_url="http://127.0.0.1:41000/",
        credential=credential,
        method="POST",
        path="/api/gateway/federation/managed-workspaces",
        request_id="request-test",
        payload={"root_path": "/srv/project"},
    )

    assert result == {"items": []}
    assert len(requests) == 1
    request = requests[0]
    assert request.method == "POST"
    assert str(request.url) == "http://127.0.0.1:41000/api/gateway/federation/managed-workspaces"
    assert request.headers["X-Backyard-Federation-Token"] == credential.token
    assert request.headers["X-Request-ID"] == "request-test"
    assert request.content == b'{"root_path":"/srv/project"}'
    assert request.extensions["timeout"] == {"connect": 45, "read": 45, "write": 45, "pool": 45}


@pytest.mark.asyncio
@pytest.mark.parametrize("directory_exists", [False, True], ids=["new-directory", "existing-directory"])
async def test_creation_keeps_frozen_template_after_failed_start_and_cold_reload(
    creation_registry, creation_boundary, creation_inputs, tmp_path, controlled_controller_factory, directory_exists,
):
    config, plugins = creation_inputs
    binding = {"package_id": "probe.frozen", "plugin_id": "debug", "package_version": "1", "enabled": False}
    config.config = GatewayConfig(revision="revision-v1", payload={"plugins": {"workspace_defaults": {"entries": [binding]}}})
    creation_boundary.error = RuntimeError("controlled start failure")
    root = tmp_path / "frozen-project"
    if directory_exists:
        root.mkdir()
    with pytest.raises(RuntimeError, match="controlled start failure"):
        await create_direct_managed_workspace(registry=creation_registry, project_root=tmp_path,
            controller=controlled_controller_factory(creation_registry), root_path=str(root), name=None, create_directory=not directory_exists,
            request_id="create-frozen", config=config, plugins=plugins)
    target, = creation_registry.targets()
    frozen = target.plugin_creation
    assert frozen is not None and frozen["revision"] == "revision-v1"
    assert UUID(hex=frozen["intent_id"].removeprefix("workspace-create-")).version == 7
    assert frozen["bindings"] == [{**binding, "workspace_id": None}]
    config.config = GatewayConfig(revision="revision-v2", payload={})
    cold = GatewayWorkspaceRegistry(gateway_id=GATEWAY_ID, storage_path=tmp_path / "workspaces.json",
        state_store=creation_registry._state_store)
    assert cold.resolve(target.workspace_id).plugin_creation == frozen
    with pytest.raises(ValueError, match="intent"):
        cold.complete_plugin_creation(target.workspace_id, "other-intent")
    assert cold.resolve(target.workspace_id).plugin_creation == frozen


@pytest.mark.asyncio
async def test_cancelled_identity_creation_finishes_registration_with_original_template(
    creation_registry, creation_inputs, tmp_path, monkeypatch, controlled_controller_factory,
):
    config, plugins = creation_inputs
    binding = {"package_id": "probe.frozen", "plugin_id": "debug", "package_version": "1", "enabled": False}
    config.config = GatewayConfig(revision="original-template", payload={
        "plugins": {"workspace_defaults": {"entries": [binding]}},
    })
    entered, release = Event(), Event()
    root = tmp_path / "cancelled-create"

    def identity(*_, prepare_new, **__):
        prepare_new()
        root.mkdir()
        entered.set()
        if not release.wait(5):
            raise TimeoutError("测试未释放身份创建")
        return "00000000-0000-4000-8000-000000000001"

    monkeypatch.setattr(creation_registry, "resolve_local_workspace_identity", identity)
    creation = asyncio.create_task(create_direct_managed_workspace(registry=creation_registry,
        project_root=tmp_path, controller=controlled_controller_factory(creation_registry), root_path=str(root), name=None,
        create_directory=True, request_id="cancel-identity", config=config, plugins=plugins))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        creation.cancel()
        await asyncio.sleep(0)
        assert not creation.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await creation
    target, = creation_registry.targets()
    assert target.root_path == str(root) and not target.desired_running
    assert target.plugin_creation is not None
    assert target.plugin_creation["revision"] == "original-template"
