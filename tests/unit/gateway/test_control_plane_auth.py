"""Gateway 控制面自有 API 的本地凭据 fail-closed 契约。

控制面会向调用方暴露工作区路径、会话目录组织与生成器定义等 Gateway 私密控制面
数据。这些数据只允许携带本机 Gateway 本地凭据的调用方读取；缺失或错误凭据必须
在依赖注入阶段就 fail-closed 返回 401，MUST NOT 静默返回 200 与业务数据。
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.trace_middleware import TraceMiddleware
from app.gateway.control.navigation import WorkspaceNavigationStore
from app.gateway.control.router import router as control_router
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.routes.health_config import router as health_router
from app.gateway.routes.maintenance import router as maintenance_router


def _build_app(tmp_path: Path) -> FastAPI:
    application = FastAPI()
    # 与真实 Gateway 一致：request_id 由 TraceMiddleware 注入，生产端点依赖它。
    application.add_middleware(TraceMiddleware)
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "workspaces.json")
    application.state.registry = registry
    application.state.workspace_navigation_store = WorkspaceNavigationStore(
        storage_path=tmp_path / "navigation.json"
    )
    application.include_router(control_router)
    application.include_router(health_router)
    application.include_router(maintenance_router)
    return application


@pytest.fixture
def gateway_app(tmp_path: Path) -> Iterator[FastAPI]:
    yield _build_app(tmp_path)


def test_workspace_navigation_requires_local_token(gateway_app: FastAPI) -> None:
    """控制面导航树暴露工作区路径与目录组织，缺凭据必须 401。"""

    with TestClient(gateway_app) as client:
        response = client.get("/api/gateway/workspace-navigation")

    assert response.status_code == 401
    assert response.json()["detail"] == "invalid local token"


def test_workspace_navigation_rejects_wrong_local_token(gateway_app: FastAPI) -> None:
    with TestClient(gateway_app) as client:
        response = client.get(
            "/api/gateway/workspace-navigation",
            headers={"X-Local-Token": "wrong-token"},
        )

    assert response.status_code == 401


def test_first_browser_uses_local_credential_without_user_session(gateway_app: FastAPI) -> None:
    with TestClient(gateway_app) as client:
        credential = client.get("/api/gateway/auth/local-credential", headers={"Sec-Fetch-Site": "same-origin"})
        assert credential.status_code == 200
        assert credential.headers["Cache-Control"] == "no-store"
        cookie = credential.headers["Set-Cookie"]
        assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Path=/api/gateway" in cookie
        token = credential.json()["data"]["token"]
        response = client.get("/api/gateway/workspace-navigation", headers={"X-Local-Token": token})
        assert response.status_code == 200, response.text
        # Cookie 仅用于同源原生资源，不能让普通控制面绕过显式凭据。
        assert client.get("/api/gateway/workspace-navigation").status_code == 401
        assert client.get("/api/gateway/auth/local-credential", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403


def test_installation_updates_are_bound_to_local_origin(
    gateway_app: FastAPI, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BACKYARD_LINUX_NPM_UPDATE", "1")
    monkeypatch.delenv("BACKYARD_LAUNCHER_CONTROL", raising=False)
    endpoint = "/api/gateway/maintenance/installation-update"
    credential = "/api/gateway/auth/local-credential"
    with TestClient(gateway_app, base_url="http://127.0.0.1:18881", client=("127.0.0.1", 32000)) as client:
        token = client.get(credential).json()["data"]["token"]
        auth = {"X-Local-Token": token}
        assert client.get(endpoint, headers=auth).json()["data"]["status"] == "unsupported"
        assert client.get(endpoint, headers={"X-Backyard-Federation-Token": token}).status_code == 401
        for route in (endpoint, endpoint + "/events", credential):
            for headers in ({"Origin": "http://localhost:18881"}, {"Sec-Fetch-Site": "same-site"},
                            {"Host": "other:18881"}, {"Host": "127.0.0.1:18882"},
                            {"X-Backyard-Target-Gateway-Id": "other"}):
                assert client.get(route, headers={**auth, **headers}).status_code == 403
        assert client.get(endpoint + "?home=other", headers=auth).status_code == 403
        assert client.post(endpoint, headers=auth, json={
            "action": "start", "operation": None, "home": "other",
        }).status_code == 422


def test_retired_user_and_settings_routes_are_not_registered() -> None:
    from app.gateway.main import app

    assert not [route.path for route in app.routes if getattr(route, "path", "").startswith("/api/gateway/users")]
    assert not [route for route in app.routes if getattr(route, "path", "") == "/api/gateway/ui-settings"]


# 同族收口：以下端点与导航树属同一失败模式（控制面私有数据未挂本地凭据依赖），
# 缺凭据必须在依赖注入阶段 fail-closed 返回 401，MUST NOT 返回 200 与业务数据。
_UNPROTECTED_CONTROL_PLANE_REQUESTS: tuple[tuple[str, str, dict[str, object] | None], ...] = (
    ("GET", "/api/gateway/search/workspaces?query=a", None),
    ("GET", "/api/gateway/maintenance/installation-update", None),
    ("POST", "/api/gateway/maintenance/installation-update", {"json": {"action": "start", "operation": None}}),
    ("GET", "/api/gateway/workspace-navigation/nodes/node-1/breadcrumb", None),
)


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    _UNPROTECTED_CONTROL_PLANE_REQUESTS,
    ids=[f"{method} {path.split('?')[0]}" for method, path, _ in _UNPROTECTED_CONTROL_PLANE_REQUESTS],
)
def test_control_plane_read_endpoints_require_local_token(
    gateway_app: FastAPI,
    method: str,
    path: str,
    kwargs: dict[str, object] | None,
) -> None:
    with TestClient(gateway_app) as client:
        response = client.request(method, path, **(kwargs or {}))

    assert response.status_code == 401, response.text
    assert response.json()["detail"] == "invalid local token"


def _dependant_dependency_names(route: object) -> set[str]:
    """递归收集路由依赖处理函数名，用于机械化审计凭据依赖是否挂全。"""

    names: set[str] = set()
    stack = [getattr(route, "dependant", None)]
    while stack:
        dependant = stack.pop()
        if dependant is None:
            continue
        call = getattr(dependant, "call", None)
        if call is not None:
            names.add(getattr(call, "__name__", repr(call)))
        stack.extend(getattr(dependant, "dependencies", []) or [])
    return names


def test_every_control_plane_route_mounts_gateway_credential_dependency() -> None:
    """机械化收口：本 router 下任何端点都必须挂本地/联邦凭据依赖。

    该断言是防止控制面端点再次漏挂凭据依赖的护栏；新增端点若忘记挂依赖会
    在此红掉，而非在真实部署里静默泄漏控制面数据。
    """

    unprotected: list[str] = []
    for route in control_router.routes:
        names = _dependant_dependency_names(route)
        if not (names & {"verify_gateway_token", "verify_gateway_access"}):
            methods = ",".join(sorted(getattr(route, "methods", []) or []))
            unprotected.append(f"{methods} {getattr(route, 'path', '?')}")

    assert unprotected == []
