from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from app.core.gateway_credentials import get_gateway_local_token
from app.core.workspace_identity import load_or_create_workspace_id
from app.gateway.config import GatewayConfig
from app.gateway.main import app
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from app.gateway.routes._shared import get_registry
from app.gateway.runtime.managed_backend import ManagedBackendOwner
from app.gateway.runtime.workspace import WorkspaceRuntime
from app.gateway.server import bootstrap
from tests.support.gateway_managed_backends import ProcessProbe

_WORKSPACE_ID = "00000000-0000-4000-8000-000000000001"
_OTHER_WORKSPACE_ID = "00000000-0000-4000-8000-000000000002"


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


def _local_target(gateway_id: str) -> WorkspaceTarget:
    return WorkspaceTarget(
        gateway_id=gateway_id,
        workspace_id=_WORKSPACE_ID,
        name="Old name",
        root_path="/workspace/local",
        backend_url="http://127.0.0.1:18010",
        connection_kind="local",
    )


def test_registry_rename_persists_across_reload(tmp_path: Path) -> None:
    storage_path = tmp_path / "workspaces.json"
    registry = GatewayWorkspaceRegistry(storage_path=storage_path)
    registry.upsert(_local_target(registry.gateway_id))

    renamed = registry.rename(_WORKSPACE_ID, "  New name  ")
    restored = GatewayWorkspaceRegistry(storage_path=storage_path)

    assert renamed.name == "New name"
    assert renamed.name_customized is True
    assert restored.resolve(_WORKSPACE_ID).name == "New name"
    assert restored.resolve(_WORKSPACE_ID).name_customized is True
    assert restored.resolve(_WORKSPACE_ID).key == (registry.gateway_id, _WORKSPACE_ID)


@pytest.mark.asyncio
async def test_rename_workspace_endpoint_returns_complete_workspace_list(
    tmp_path: Path,
) -> None:
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "workspaces.json")
    registry.upsert(_local_target(registry.gateway_id))
    app.dependency_overrides[get_registry] = lambda: registry
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://gateway.test",
        ) as client:
            response = await client.patch(
                f"/api/gateway/workspaces/{_WORKSPACE_ID}",
                headers={"X-Local-Token": get_gateway_local_token()},
                json={"name": "Renamed workspace"},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["data"]["active_workspace"] == {
        "gateway_id": registry.gateway_id, "workspace_id": _WORKSPACE_ID,
    }
    assert response.json()["data"]["items"][0]["gateway_id"] == registry.gateway_id
    assert response.json()["data"]["items"][0]["workspace_id"] == _WORKSPACE_ID
    assert response.json()["data"]["items"][0]["name"] == "Renamed workspace"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["", "   "])
async def test_rename_workspace_endpoint_rejects_empty_name(
    tmp_path: Path,
    name: str,
) -> None:
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "workspaces.json")
    registry.upsert(_local_target(registry.gateway_id))
    app.dependency_overrides[get_registry] = lambda: registry
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://gateway.test",
        ) as client:
            response = await client.patch(
                f"/api/gateway/workspaces/{_WORKSPACE_ID}",
                headers={"X-Local-Token": get_gateway_local_token()},
                json={"name": name},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 400
    assert response.json()["detail"] == "Gateway 工作区名称不能为空"


@pytest.mark.asyncio
async def test_rename_workspace_endpoint_returns_not_found_for_unknown_workspace(
    tmp_path: Path,
) -> None:
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "workspaces.json")
    app.dependency_overrides[get_registry] = lambda: registry
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://gateway.test",
        ) as client:
            response = await client.patch(
                f"/api/gateway/workspaces/{_OTHER_WORKSPACE_ID}",
                headers={"X-Local-Token": get_gateway_local_token()},
                json={"name": "Renamed workspace"},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 404
    assert "Gateway 工作区不存在" in response.json()["detail"]


@pytest.mark.asyncio
async def test_rename_workspace_endpoint_rejects_extra_fields(
    tmp_path: Path,
) -> None:
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "workspaces.json")
    registry.upsert(_local_target(registry.gateway_id))
    app.dependency_overrides[get_registry] = lambda: registry
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://gateway.test",
        ) as client:
            response = await client.patch(
                f"/api/gateway/workspaces/{_WORKSPACE_ID}",
                headers={"X-Local-Token": get_gateway_local_token()},
                json={
                    "name": "Renamed workspace",
                    "root_path": "/workspace/other",
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 422
    assert registry.resolve(_WORKSPACE_ID).name == "Old name"


@pytest.mark.asyncio
async def test_default_workspace_starts_as_home_and_keeps_renamed_value(
    tmp_path: Path, managed_backend_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway_root = tmp_path / "gateway"
    default_root = tmp_path / "default-workspace"
    default_root.mkdir()
    backend_url = "http://127.0.0.1:18010"
    default_workspace_id = load_or_create_workspace_id(default_root)
    persisted = GatewayWorkspaceRegistry(
        storage_path=gateway_root / "workspaces.json"
    )
    persisted.upsert(
        WorkspaceTarget(
            gateway_id=persisted.gateway_id,
            workspace_id=default_workspace_id,
            name="boxteam_workspace",
            root_path=str(default_root),
            backend_url=backend_url,
            connection_kind="local",
            owner="system",
            removable=False,
            system_default=True,
        )
    )
    optional_root = tmp_path / "optional-workspace"
    optional_root.mkdir()
    optional_workspace_id = load_or_create_workspace_id(optional_root)
    persisted.upsert(
        WorkspaceTarget(
            gateway_id=persisted.gateway_id,
            workspace_id=optional_workspace_id,
            name="Optional",
            root_path=str(optional_root),
            backend_url="http://127.0.0.1:18110",
            connection_kind="local",
            managed=True,
        ),
        activate=False,
    )
    optional = persisted.resolve(optional_workspace_id)
    graph = managed_backend_factory((optional,), backend_url=optional.backend_url)
    persisted.register_backend_owner(graph.owner)
    gateway_id = persisted.gateway_id
    persisted.close()
    monkeypatch.delenv("BOXTEAM_DEFAULT_WORKSPACE_NAME", raising=False)
    monkeypatch.setattr(bootstrap, "get_gateway_root", lambda: gateway_root)
    monkeypatch.setattr(bootstrap, "_default_workspace_root", lambda: default_root)
    monkeypatch.setattr(bootstrap, "load_gateway_config", lambda: GatewayConfig())

    async def start_default_runtime(*, owner: ManagedBackendOwner, **_: object):
        owner.set_process(ProcessProbe("default"))
        runtime = WorkspaceRuntime(
            service_urls={"workspace_api": backend_url},
            workspace_id=owner.contract.members[0].workspace_id,
            backend_owner=owner,
        )
        contract = replace(owner.contract, backend_url=backend_url)
        owner.unpublished_runtimes[owner.contract.workspace_ids[0]] = runtime
        return contract, {owner.contract.workspace_ids[0]: runtime}

    monkeypatch.setattr(bootstrap, "start_managed_backend_runtime", start_default_runtime)

    initial = await bootstrap.create_registry()
    assert initial.gateway_id == gateway_id
    assert initial.active_workspace == (gateway_id, default_workspace_id)
    assert initial.resolve(default_workspace_id).name == "home"
    assert initial.resolve(default_workspace_id).managed is True
    assert initial.has_runtime(optional_workspace_id) is False
    other = GatewayWorkspaceRegistry(storage_path=tmp_path / "other-gateway/workspaces.json")
    other.upsert(WorkspaceTarget(
        gateway_id=other.gateway_id, workspace_id=default_workspace_id,
        name="Independent home", root_path=str(default_root), backend_url=backend_url,
        connection_kind="local",
    ))
    assert other.gateway_id != gateway_id
    initial.rename(default_workspace_id, "My home")
    assert other.resolve(default_workspace_id).name == "Independent home"
    initial.close()

    restored = await bootstrap.create_registry()
    assert restored.gateway_id == gateway_id
    assert restored.resolve(default_workspace_id).key == (gateway_id, default_workspace_id)
    assert restored.resolve(default_workspace_id).name == "My home"
    assert restored.resolve(default_workspace_id).name_customized is True
    assert other.resolve(default_workspace_id).key == (other.gateway_id, default_workspace_id)
    other.close()
    restored.close()
