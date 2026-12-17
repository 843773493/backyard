import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request

from app.core.resource_uri import parse_resource_uri, resource_display_uri
from app.core.trace_middleware import TraceMiddleware
from app.gateway.auth import (
    GatewayAuthContext,
    verify_federation_token,
    verify_gateway_token,
)
from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.federation.policy import FederationPolicyStore
from app.gateway.federation.ports import principal_ref_for_gateway
from app.gateway.managed_workspaces import create_direct_managed_workspace
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.routes import _shared, federation, workspaces_lifecycle
from app.gateway.routes._shared import (
    _directory_listing,
    _scan_local_directories,
    get_registry,
    get_workspace_runtime_controller,
    resolve_management_directory,
)
from app.gateway.routes.workspaces_lifecycle import list_local_directories
from app.schemas.gateway.directory import GatewayDirectoryListDTO

_DIRECTORY_PEER_ID = "gateway_00000000000070008000000000000002"


@pytest.fixture
def gateway_directory_request(tmp_path: Path):
    app = FastAPI()
    app.state.gateway_id = "gateway_00000000000070008000000000000001"
    app.state.gateway_state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    yield Request({"type": "http", "app": app})
    app.state.gateway_state.close()


@pytest.fixture
def directory_registration_request(gateway_directory_request: Request) -> Request:
    # HTTP 测试只验证路径解析和注册交接，实际后端启动由对应浏览器用例验证。
    gateway_directory_request.app.state.gateway_config_reload = object()
    gateway_directory_request.app.state.service_plugins = object()
    gateway_directory_request.app.dependency_overrides[get_workspace_runtime_controller] = object
    return gateway_directory_request


@pytest.fixture
def directory_root(tmp_path: Path) -> Path:
    root = tmp_path / "目录 % Ω"
    root.mkdir()
    (root / "Zulu").mkdir()
    (root / "alpha").mkdir()
    (root / "README.md").write_text("not a directory", encoding="utf-8")
    return root


@pytest.fixture
def directory_http_app(gateway_directory_request: Request, tmp_path: Path):
    from app.gateway.main import gateway_http_exception_handler

    app = gateway_directory_request.app
    app.add_middleware(TraceMiddleware)
    app.exception_handler(HTTPException)(gateway_http_exception_handler)
    app.include_router(workspaces_lifecycle.router)
    app.include_router(federation.router)
    app.dependency_overrides[verify_gateway_token] = lambda: "local-token"
    app.dependency_overrides[verify_federation_token] = lambda: GatewayAuthContext(
        kind="federation", peer_gateway_id=_DIRECTORY_PEER_ID,
    )
    app.state.federation_policy_store = FederationPolicyStore()
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "workspaces.json")
    app.dependency_overrides[get_registry] = lambda: registry
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["local-directories", "federation/directories"])
@pytest.mark.parametrize("sink_fails", [False, True])
@pytest.mark.parametrize(("phase", "error_type", "error_number", "native_location", "status"), [
    ("resolve", ValueError, None, "/private/directory-failure", 400),
    ("resolve", FileNotFoundError, 2, r"C:\private\directory-failure", 404),
    ("resolve", PermissionError, 13, r"\\server\private\directory-failure", 403),
    ("resolve", OSError, 5, "/private/directory-failure", 400),
    ("scan", PermissionError, 13, r"C:\private\directory-failure", 403),
    ("scan", OSError, 5, r"\\server\private\directory-failure", 400),
])
async def test_directory_failure_keeps_status_original_diagnostic_and_same_target_retry(
    directory_http_app: FastAPI, directory_root: Path, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, endpoint: str, sink_fails: bool, phase: str,
    error_type: type[Exception], error_number: int | None, native_location: str, status: int,
) -> None:
    primary = (
        error_type(error_number, "directory failed", native_location)
        if error_number is not None else error_type(f"directory failed: {native_location}")
    )
    name = "resolve_native_file_path" if phase == "resolve" else "_scan_local_directories"
    original = getattr(_shared, name)

    def fail(*_, **__):
        raise primary

    monkeypatch.setattr(_shared, name, fail)
    if sink_fails:
        def fail_log(*_, **__):
            raise RuntimeError("directory diagnostic sink failed")
        monkeypatch.setattr("app.core.failures.logger.error", fail_log)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=directory_http_app), base_url="http://gateway") as client:
        response = await client.get(
            f"/api/gateway/{endpoint}", params={"path": str(directory_root)}, headers={"X-Request-ID": "req_directory_failure"},
        )
        assert response.status_code == status, response.text
        assert response.json()["request_id"] == response.headers["X-Request-ID"] == "req_directory_failure"
        assert "directory-failure" not in response.text and str(directory_root) not in response.text
        stage = "directory_browse" if phase == "resolve" else "directory_scan"
        assert f"stage={stage}, error={error_type.__name__}" in response.json()["detail"]
        if error_number is not None:
            assert f"errno={error_number}" in response.json()["detail"]
        if sink_fails:
            assert "diagnostic_sink_error=RuntimeError" in response.json()["detail"]
            assert any("directory diagnostic sink failed" in note for note in primary.__notes__)
        else:
            assert any(
                record.name == "app.core.failures"
                and (native_location in record.getMessage() or repr(native_location) in record.getMessage())
                for record in caplog.records
            )
        monkeypatch.setattr(_shared, name, original)
        recovered = await client.get(
            f"/api/gateway/{endpoint}", params={"path": str(directory_root)}, headers={"X-Request-ID": "req_directory_retry"},
        )
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["request_id"] == recovered.headers["X-Request-ID"] == "req_directory_retry"
        listing = GatewayDirectoryListDTO.model_validate(recovered.json()["data"])
        assert [entry.name for entry in listing.entries] == ["alpha", "Zulu"]
        assert resolve_management_directory(Request({"type": "http", "app": directory_http_app}), listing.path) == directory_root
        assert str(directory_root) not in recovered.text
    assert (directory_root / "README.md").read_text() == "not a directory"
    assert not (directory_root / ".boxteam").exists()


def test_scan_local_directories_only_returns_sorted_directories(directory_root: Path) -> None:
    entries, truncated = _scan_local_directories(directory_root, limit=120)
    assert [entry.name for entry in entries] == ["alpha", "Zulu"]
    assert truncated is False


def test_scan_local_directories_preserves_sorted_prefix_after_truncation(
    directory_root: Path,
) -> None:
    for name in ("Beta", "charlie", "delta"):
        (directory_root / name).mkdir()
    for index in range(1024):
        (directory_root / f"entry-{index:04d}").mkdir()

    entries, truncated = _scan_local_directories(directory_root, limit=2)
    assert [entry.name for entry in entries] == ["alpha", "Beta"]
    assert truncated is True


@pytest.mark.asyncio
async def test_directory_uri_native_and_relative_input_share_target_owner(
    gateway_directory_request: Request, directory_root: Path,
) -> None:
    listing = await _directory_listing(gateway_directory_request, str(directory_root), limit=120)
    assert listing.name == directory_root.name
    assert str(directory_root.parent) not in listing.model_dump_json()
    for uri in [listing.path, listing.home_path, listing.parent_path, *(entry.path for entry in listing.entries)]:
        parsed = parse_resource_uri(uri)
        assert parsed.kind == "files" and parsed.scope_id == gateway_directory_request.app.state.gateway_id
    reopened = await _directory_listing(gateway_directory_request, listing.path, limit=120)
    relative = await _directory_listing(gateway_directory_request, "alpha", base_path=listing.path, limit=120)
    absolute = await _directory_listing(gateway_directory_request, str(directory_root / "alpha"), limit=120)
    assert reopened == listing
    assert relative == absolute
    assert resolve_management_directory(gateway_directory_request, relative.path) == directory_root / "alpha"
    parent = await _directory_listing(gateway_directory_request, listing.parent_path, limit=120)
    assert next(entry.path for entry in parent.entries if entry.name == listing.name) == listing.path
    assert not (directory_root / ".boxteam").exists()
    state = gateway_directory_request.app.state.gateway_state
    state_path = state.path
    state.close()
    gateway_directory_request.app.state.gateway_state = GatewayStateStore(path=state_path)
    assert resolve_management_directory(gateway_directory_request, listing.path) == directory_root


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["local-directories", "federation/directories"])
async def test_directory_browser_returns_system_root_and_filters_hidden_before_limit(
    directory_http_app: FastAPI, gateway_directory_request: Request, directory_root: Path, endpoint: str,
) -> None:
    (directory_root / ".hidden").mkdir()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=directory_http_app), base_url="http://gateway") as client:
        url = f"/api/gateway/{endpoint}"
        response = await client.get(url, params={"path": str(directory_root), "show_hidden": "false", "limit": 2})
        assert response.status_code == 200, response.text
        folder = response.json()["data"]
        assert [entry["name"] for entry in folder["entries"]] == ["alpha", "Zulu"]
        assert not folder["truncated"]

        response = await client.get(url, params={"filesystem_root": "true", "base_path": folder["path"], "limit": 1})
        assert response.status_code == 200, response.text
        root = response.json()["data"]
        assert root["parent_path"] is None
        assert resolve_management_directory(gateway_directory_request, root["path"]) == Path(directory_root.anchor)
        assert str(directory_root) not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["local-directories", "federation/directories"])
async def test_workspace_picker_resolves_missing_address_without_creating_it(
    directory_http_app: FastAPI, gateway_directory_request: Request, directory_root: Path, endpoint: str,
) -> None:
    target = directory_root / "alpha" / "新目录 %" / "work"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=directory_http_app), base_url="http://gateway") as client:
        url = f"/api/gateway/{endpoint}"
        params = {"path": str(target), "workspace_add": "true"}
        if endpoint == "federation/directories":
            denied = await client.get(url, params=params)
            assert denied.status_code == 403
            assert str(directory_root) not in denied.text
            directory_http_app.state.federation_policy_store.publish({
                "rules": [{
                    "capability": "managed_workspace_admin",
                    "effect": "allow",
                    "principal_ref": principal_ref_for_gateway(_DIRECTORY_PEER_ID),
                }],
            })
        response = await client.get(url, params=params)
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["display_path"] == str(target.parent.parent)
        assert data["missing"]["display_path"] == str(target)
        assert resolve_management_directory(gateway_directory_request, data["path"]) == target.parent.parent
        assert resolve_management_directory(gateway_directory_request, data["missing"]["path"]) == target
        assert not target.parent.exists()

        ordinary = await client.get(url, params={"path": str(target)})
        assert ordinary.status_code == 400
        file = directory_root / "README.md"
        for path in (file, file / "child"):
            denied = await client.get(url, params={"path": str(path), "workspace_add": "true"})
            assert denied.status_code == 400
            assert str(directory_root) not in denied.text


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX 原生路径允许冒号")
@pytest.mark.parametrize("absolute", [False, True])
async def test_native_colon_directory_selection_uses_selected_gateway(
    gateway_directory_request: Request, directory_root: Path, absolute: bool,
) -> None:
    selected = directory_root / "build:" / "debug"
    selected.mkdir(parents=True)
    (selected / "child").mkdir()
    base = await _directory_listing(gateway_directory_request, str(directory_root), limit=120)
    native = str(directory_root) + "/build://debug" if absolute else "./build://debug"
    result = await _directory_listing(gateway_directory_request, native, base_path=base.path, limit=120)
    reopened = await _directory_listing(gateway_directory_request, result.path, limit=120)
    assert result == reopened
    assert [entry.name for entry in result.entries] == ["child"]
    assert resolve_management_directory(gateway_directory_request, result.path) == selected
    assert str(directory_root) not in result.model_dump_json()
    assert not (selected / ".boxteam").exists()


@pytest.mark.asyncio
async def test_absolute_input_is_never_reinterpreted_as_workspace_relative(
    gateway_directory_request: Request, directory_root: Path,
) -> None:
    external = directory_root.parent / "outside"
    external.mkdir()
    (external / "real-target").mkdir()
    decoy = directory_root / str(external).lstrip("/")
    decoy.mkdir(parents=True)
    (decoy / "wrong-target").mkdir()
    base = await _directory_listing(gateway_directory_request, str(directory_root), limit=120)
    result = await _directory_listing(gateway_directory_request, str(external), base_path=base.path, limit=120)
    assert [entry.name for entry in result.entries] == ["real-target"]
    assert resolve_management_directory(gateway_directory_request, result.path) == external


@pytest.mark.asyncio
async def test_directory_selection_rejects_foreign_owner_and_implicit_relative_base(
    gateway_directory_request: Request, directory_root: Path,
) -> None:
    listing = await _directory_listing(gateway_directory_request, str(directory_root), limit=120)
    foreign = listing.path.replace(gateway_directory_request.app.state.gateway_id, "gateway_00000000000070008000000000000002")
    with pytest.raises(ValueError, match="不属于"):
        resolve_management_directory(gateway_directory_request, foreign)
    with pytest.raises(ValueError, match="相对路径"):
        resolve_management_directory(gateway_directory_request, "alpha")
    if os.name != "nt":
        with pytest.raises(ValueError):
            resolve_management_directory(gateway_directory_request, r"C:\projects\alpha", base_path=listing.path)
    with pytest.raises(HTTPException) as error:
        await _directory_listing(gateway_directory_request, str(directory_root / "missing"), limit=120)
    assert str(directory_root) not in str(error.value.detail)


@pytest.mark.asyncio
async def test_remote_gateway_directory_browser_delegates_to_federation_api(
    monkeypatch: pytest.MonkeyPatch, gateway_directory_request: Request,
) -> None:
    class FakeRegistry:
        def remote_gateway_url(self, connection_id: str) -> str:
            assert connection_id == "rgw_remote"
            return "http://remote-gateway.test"

    uri = resource_display_uri(scope="gateway", scope_id="gateway_00000000000070008000000000000002",
                               kind="files", tail_segments=("00000000000070008000000000000003",))
    data = {"name": "projects", "path": uri, "parent_path": uri, "home_path": uri,
            "entries": [{"name": "alpha project", "path": uri + "/alpha%20project"}],
            "truncated": False, "limit": 25}
    request_remote = AsyncMock(return_value=data)
    monkeypatch.setattr("app.gateway.routes.workspaces_lifecycle.request_remote_gateway_management", request_remote)
    monkeypatch.setattr("app.gateway.routes.workspaces_lifecycle._remote_gateway_credential",
                        lambda connection_id: f"token-for-{connection_id}")
    response = await list_local_directories(
        request=gateway_directory_request, path=r"C:\projects", base_path=uri, limit=25,
        gateway_connection_id="rgw_remote", _="local-token", request_id="req_remote_directory",
        show_hidden=False, filesystem_root=True, workspace_add=True,
        registry=FakeRegistry(),  # type: ignore[arg-type]
    )
    assert response.data == GatewayDirectoryListDTO.model_validate(data)
    assert request_remote.await_args.kwargs["path"].startswith("/api/gateway/federation/directories?")
    assert parse_qs(urlsplit(request_remote.await_args.kwargs["path"]).query) == {
        "path": [r"C:\projects"], "base_path": [uri], "limit": ["25"],
        "filesystem_root": ["true"], "show_hidden": ["false"], "workspace_add": ["true"],
    }
    assert request_remote.await_args.kwargs["request_id"] == "req_remote_directory"


def test_directory_receipt_rejects_native_response_paths() -> None:
    with pytest.raises(ValueError):
        GatewayDirectoryListDTO(name="legacy", path="/srv/projects", home_path="/home/user", entries=[], limit=25)


@pytest.mark.asyncio
async def test_registration_http_consumes_selected_directory_uri(
    directory_registration_request: Request, directory_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx
    from boxteam_plugin_sdk.http import get_request_id

    from app.gateway.auth import verify_gateway_token
    from app.gateway.routes._shared import get_registry
    from app.gateway.routes.workspaces_lifecycle import router

    listing = await _directory_listing(directory_registration_request, str(directory_root), limit=120)
    app = directory_registration_request.app
    registry = AsyncMock()
    registry.active_workspace_dto = None
    registry.list_dtos.return_value = []
    app.include_router(router)
    app.dependency_overrides[verify_gateway_token] = lambda: "local-token"
    app.dependency_overrides[get_request_id] = lambda: "req-register-uri"
    app.dependency_overrides[get_registry] = lambda: registry
    create = AsyncMock()
    monkeypatch.setattr("app.gateway.routes.workspaces_lifecycle.create_direct_managed_workspace", create)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway.test") as client:
        response = await client.post("/api/gateway/workspaces/local", json={"root_path": listing.path})
        assert response.status_code == 200, response.text
        assert create.await_args is not None
        assert create.await_args.kwargs["root_path"] == str(directory_root)
        assert create.await_args.kwargs["create_directory"] is False
        assert create.await_args.kwargs["request_id"] == "req-register-uri"
        foreign = listing.path.replace(app.state.gateway_id, "gateway_00000000000070008000000000000002")
        rejected = await client.post("/api/gateway/workspaces/local", json={"root_path": foreign})
        assert rejected.status_code == 400
        assert create.await_count == 1
        gone = directory_root / "gone"
        gone.mkdir()
        selected = await _directory_listing(directory_registration_request, str(gone), limit=120)
        gone.rmdir()
        failed = await client.post("/api/gateway/workspaces/local", json={"root_path": selected.path})
        assert failed.status_code == 400 and str(directory_root) not in failed.text
        assert create.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("federated", [False, True])
async def test_managed_registration_http_uses_target_directory_binding(
    directory_registration_request: Request, directory_root: Path, monkeypatch: pytest.MonkeyPatch, federated: bool,
) -> None:
    import httpx
    from boxteam_plugin_sdk.http import get_request_id

    from app.gateway.auth import verify_federation_token, verify_gateway_token
    from app.gateway.routes import federation, workspaces_managed
    from app.gateway.routes._shared import get_registry
    from app.gateway.server.port_forwarding import get_port_forward_manager
    from app.schemas.gateway.workspaces import GatewayManagedWorkspaceListDTO

    listing = await _directory_listing(directory_registration_request, str(directory_root), limit=120)
    module = federation if federated else workspaces_managed
    app = directory_registration_request.app
    app.include_router(module.router)
    app.dependency_overrides[verify_gateway_token] = lambda: "local-token"
    app.dependency_overrides[verify_federation_token] = lambda: "federation-token"
    app.dependency_overrides[federation.require_managed_workspace_admin] = lambda: None
    app.dependency_overrides[get_request_id] = lambda: "req-managed-uri"
    app.dependency_overrides[get_registry] = lambda: AsyncMock()
    app.dependency_overrides[get_port_forward_manager] = lambda: AsyncMock()
    create = AsyncMock(return_value=SimpleNamespace(workspace_id="00000000-0000-4000-8000-000000000001"))
    monkeypatch.setattr(module, "create_direct_managed_workspace", create)
    monkeypatch.setattr(module, "_managed_workspace_list", AsyncMock(return_value=GatewayManagedWorkspaceListDTO(
        gateway_id=app.state.gateway_id, gateway_name="target", connection_kind="local", items=[],
    )))
    path = "/api/gateway/federation/managed-workspaces" if federated else "/api/gateway/managed-workspaces"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway.test") as client:
        for value in [listing.path, str(directory_root)]:
            response = await client.post(path, json={"root_path": value, "create_directory": False})
            assert response.status_code == 200, response.text
            assert response.json()["data"]["created_workspace_id"] == create.return_value.workspace_id
            assert create.await_args is not None
            assert create.await_args.kwargs["root_path"] == str(directory_root)
            assert create.await_args.kwargs["request_id"] == "req-managed-uri"
        foreign = listing.path.replace(app.state.gateway_id, "gateway_00000000000070008000000000000002")
        rejected = await client.post(path, json={"root_path": foreign})
        assert rejected.status_code == 400 and create.await_count == 2
        monkeypatch.setattr(module, "create_direct_managed_workspace", create_direct_managed_workspace)
        gone = directory_root / "gone"
        gone.mkdir()
        selected = await _directory_listing(directory_registration_request, str(gone), limit=120)
        gone.rmdir()
        for value in (str(gone), selected.path):
            failed = await client.post(path, json={"root_path": value, "create_directory": False})
            assert failed.status_code == 400, failed.text
            assert failed.json()["detail"] == (
                "工作区创建失败: stage=workspace_create, error=FileNotFoundError, errno=None, reason=所选工作区目录不存在"
            )
            assert str(directory_root) not in failed.text
        gone.write_text("目录在选中后被替换为文件", encoding="utf-8")
        failed = await client.post(path, json={"root_path": selected.path, "create_directory": False})
        assert failed.status_code == 400, failed.text
        assert failed.json()["detail"] == "工作区创建失败: stage=workspace_create, error=ValueError, reason=所选工作区资源不是目录"
        assert str(directory_root) not in failed.text
