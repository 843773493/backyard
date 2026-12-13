"""验证领域异常在 Workspace HTTP 边界保留状态码、脱敏文本与请求 ID。"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient

from app.api.errors import (
    client_error_message,
    forbidden_http_error,
    workspace_error_status,
)
from app.core.exceptions import ForbiddenError, NotFoundError, WorkspaceError
from app.main import app, workspace_domain_exception_handler


def test_workspace_error_status_is_mapped_at_http_boundary() -> None:
    assert not isinstance(ForbiddenError("x"), HTTPException)
    assert workspace_error_status(ForbiddenError("x")) == 403
    assert workspace_error_status(NotFoundError("x")) == 404
    assert workspace_error_status(WorkspaceError("x")) == 500


def test_forbidden_http_error_preserves_the_message() -> None:
    error = ForbiddenError("Path traversal detected")
    assert client_error_message(error) == "Path traversal detected"
    assert forbidden_http_error(error).detail == "Path traversal detected"


def test_workspace_error_handler_is_registered() -> None:
    """收口点必须注册在 ``WorkspaceError`` 这一具体类型上。"""
    assert app.exception_handlers[WorkspaceError] is (
        workspace_domain_exception_handler
    )


@pytest.mark.parametrize(
    ("path", "raised", "expected_status", "expected_detail"),
    [
        (
            "/api/v1/__probe_forbidden",
            lambda: ForbiddenError("Path traversal detected"),
            403,
            "Path traversal detected",
        ),
        (
            "/api/v1/__probe_missing",
            lambda: NotFoundError("Session ses_x not found"),
            404,
            "Session ses_x not found",
        ),
        (
            "/api/v1/__probe_credential",
            lambda: ForbiddenError("上游拒绝 api_key=private-key-marker"),
            403,
            "上游拒绝 api_key=[redacted]",
        ),
    ],
)
def test_bubbling_workspace_error_keeps_its_http_contract(
    path: str,
    raised: Callable[[], WorkspaceError],
    expected_status: int,
    expected_detail: str,
) -> None:
    """路由刻意不写任何 except，异常必须由全局收口成 4xx + 纯文本。"""

    async def handler(request: Request):
        raise raised()

    app.add_api_route(path, handler, methods=["GET"])
    route = app.router.routes[-1]
    try:
        response = TestClient(app, raise_server_exceptions=False).get(
            path,
            headers={"X-Request-ID": "req_base_api_boundary"},
        )
    finally:
        app.router.routes.remove(route)

    assert response.status_code == expected_status
    assert response.headers["X-Request-ID"] == "req_base_api_boundary"
    assert response.json() == {
        "detail": expected_detail,
        "request_id": "req_base_api_boundary",
    }


def test_plain_http_exception_is_unaffected_by_base_handler() -> None:
    """非 ``WorkspaceError`` 的普通 ``HTTPException`` 仍走通用处理器。"""
    path = "/api/v1/__probe_plain_http"

    async def handler(request: Request):
        raise HTTPException(status_code=418, detail="teapot")

    app.add_api_route(path, handler, methods=["GET"])
    route = app.router.routes[-1]
    try:
        response = TestClient(app, raise_server_exceptions=False).get(path)
    finally:
        app.router.routes.remove(route)

    assert response.status_code == 418
    assert response.json()["detail"] == "teapot"
