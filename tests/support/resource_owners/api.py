"""真实资源 API 的共同 ASGI 装具。"""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from app.api.deps import (
    get_browser_resource_owner,
    get_terminal_resource_owner,
    get_workspace_resource_owner,
    get_workspace_service,
    verify_local_token,
)
from app.api.resources import router
from app.core.trace_middleware import TraceMiddleware
from app.main import workspace_http_exception_handler


@pytest.fixture
def resource_api():
    def client(container, kind: str) -> httpx.AsyncClient:
        app = FastAPI()
        app.add_middleware(TraceMiddleware)
        app.exception_handler(HTTPException)(workspace_http_exception_handler)
        app.include_router(router, prefix="/api/v1")
        app.dependency_overrides[verify_local_token] = lambda: "authenticated-test"
        app.dependency_overrides[get_workspace_service] = lambda: container.workspace_service
        app.dependency_overrides[get_terminal_resource_owner] = lambda: container.terminal_resource_owner
        app.dependency_overrides[get_browser_resource_owner] = lambda: container.browser_resource_owner
        app.dependency_overrides[get_workspace_resource_owner] = lambda: (
            container.terminal_resource_owner if kind == "terminal" else container.browser_resource_owner
        )
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://workspace.test")
    return client
