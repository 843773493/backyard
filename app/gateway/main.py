"""Backyard Workspace Gateway 应用装配（路由实现见 app/gateway/routes/）。"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from backyard_plugin_sdk.commands import PluginCommandEventDTO
from backyard_plugin_sdk.http import get_request_id
from backyard_plugin_sdk.logging import configure_application_logging
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.routing import compile_path
from starlette.types import Scope

from app.core.http_cache import NoStoreErrorsMiddleware
from app.core.trace_middleware import TraceMiddleware, http_failure_headers
from app.gateway.lifespan import lifespan
from app.gateway.route_registry import register_gateway_routes
from app.gateway.server.service_plugins import WORKSPACE_PLUGIN_REFRESH_PATH
from app.gateway.server.static_ui import install_static_web_ui
from app.protocol.codecs.http_validation import request_validation_error_response
from app.schemas.gateway.config import GatewayConfigEventDTO
from app.schemas.gateway.plugin_commands import (
    PluginCommandSnapshotDTO,
)
from app.schemas.gateway.service_plugin import PluginConfigurationSchemasDTO
from app.schemas.internal_v2.sse import (
    SseErrorDTO,
    install_sse_openapi_components,
)
from app.schemas.search_federation import (
    FederatedSearchEventDTO,
    GatewayContextSearchRequest,
    GatewayContextSearchResultDTO,
)

configure_application_logging(service="gateway")
# 日志文件本身可能是 Gateway 的输出去向，观察通知不能写回被观察文件。
logging.getLogger("watchfiles").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


app = FastAPI(
    title="Backyard Workspace Gateway",
    version="1.0.0",
    docs_url="/api/gateway/docs",
    openapi_url="/api/gateway/openapi.json",
    redoc_url="/api/gateway/redoc",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

_windows_trial_file = os.environ.get("BACKYARD_WINDOWS_INSTALLATION_TRIAL")
if _windows_trial_file:
    _trial_marker: Path | None = Path(_windows_trial_file)
    _workspace_plugin_refresh, _, _ = compile_path(WORKSPACE_PLUGIN_REFRESH_PATH)

    @app.middleware("http")
    async def hold_trial_writes(request: Request, call_next):
        global _trial_marker
        if _trial_marker is not None and request.method not in {"GET", "HEAD", "OPTIONS"}:
            if _trial_marker.exists():
                # 原 Backend 的启动交接恢复已提交的插件绑定，仍须通过路由原有的本机认证和代次校验。
                if (request.method == "POST"
                    and request.query_params.get("wait_for_handoff") == "true"
                    and _workspace_plugin_refresh.fullmatch(request.url.path)):
                    return await call_next(request)
                request_id = get_request_id(request)
                return JSONResponse(
                    status_code=423,
                    headers={"X-Request-ID": request_id},
                    content={"detail": "Windows 更新试启动期间暂停业务写入", "request_id": request_id},
                )
            _trial_marker = None
        return await call_next(request)


def _observe_request(scope: Scope, status_code: int, duration_ms: float, failed: bool) -> None:
    observation = getattr(scope["app"].state, "runtime_observation", None)
    if observation is not None:
        observation.record_request(status_code=status_code, duration_ms=duration_ms, failed=failed,
                                   proxy=scope["state"].get("proxy_request", False))


app.add_middleware(TraceMiddleware, component="gateway", on_request_complete=_observe_request)
app.add_middleware(NoStoreErrorsMiddleware, paths=(
    "/api/v1/workspace/files/raw", "/api/v1/workspaces/{workspace_id}/workspace/files/raw",
))


@app.exception_handler(HTTPException)
async def gateway_http_exception_handler(
    request: Request,
    error: HTTPException,
) -> JSONResponse:
    """让依赖注入阶段的错误也遵守 Gateway request_id 响应约定。"""
    request_id = get_request_id(request)
    return JSONResponse(
        status_code=error.status_code,
        headers={**http_failure_headers(request, error), **(error.headers or {})},
        content={
            "detail": error.detail,
            "request_id": request_id,
        },
    )


app.add_exception_handler(RequestValidationError, request_validation_error_response)


register_gateway_routes(app)
install_sse_openapi_components(app, models={"FederatedSearchEventDTO": FederatedSearchEventDTO,
                                           "GatewayContextSearchRequest": GatewayContextSearchRequest,
                                           "GatewayContextSearchResultDTO": GatewayContextSearchResultDTO,
                                           "GatewayConfigEventDTO": GatewayConfigEventDTO,
                                           "SseErrorDTO": SseErrorDTO,
                                           "PluginCommandSnapshotDTO": PluginCommandSnapshotDTO,
                                           "PluginCommandEventDTO": PluginCommandEventDTO,
                                           "PluginConfigurationSchemasDTO": PluginConfigurationSchemasDTO})

# 静态 UI 必须最后挂载，确保 Gateway API、工作区代理、SSE 和 WebSocket
# 路由优先匹配；源码开发未声明 BACKYARD_WEB_ASSETS 时由 Vite 提供页面。
install_static_web_ui(app)
