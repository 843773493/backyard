"""Gateway 路由注册顺序（顺序即契约）。"""

from __future__ import annotations

from backyard_plugin_sdk.logging import runtime_logging_router
from fastapi import FastAPI

from app.gateway.auth import verify_gateway_token
from app.gateway.control.router import router as gateway_control_router
from app.gateway.device_connections import router as device_connections_router
from app.gateway.federation.router import router as federation_router
from app.gateway.routes import (
    agent_memory,
    channels,
    client_actions,
    diagnostic_history,
    diagnostic_logs,
    federation,
    health_config,
    maintenance,
    native_directories,
    provider_usage,
    remote_connections,
    resource_addresses,
    search,
    secrets,
    skill_sources,
    ui_assets,
    user_data,
    website_fill,
    workspace_migration,
    workspaces,
    workspaces_lifecycle,
    workspaces_managed,
)
from app.gateway.server.attach_assets import router as attach_assets_router
from app.gateway.server.developer_tools_proxy_policy import (
    DEVELOPER_TOOLS_PROXY_POLICIES,
)
from app.gateway.server.mcp_upstream_proxy import router as mcp_upstream_proxy_router
from app.gateway.server.plugin_commands import router as plugin_commands_router
from app.gateway.server.port_forwarding import router as port_forwards_router
from app.gateway.server.realtime import router as realtime_router
from app.gateway.server.resource_navigation import router as resource_navigation_router
from app.gateway.server.service_plugin_proxy import register_service_plugin_proxy
from app.gateway.server.service_plugins import router as service_plugins_router
from app.gateway.server.session_catalog import router as session_catalog_router
from app.gateway.server.text_mutation import router as text_mutation_router
from app.gateway.server.workspace_proxy import (
    native_download_bindings,
)
from app.gateway.server.workspace_proxy import (
    router as workspace_proxy_router,
)

# Gateway 自有路由组保持拆分前的定义顺序，避免 openapi 路径与路由匹配顺序漂移。
ROUTE_MODULES = (
    agent_memory,
    health_config,
    workspaces,
    workspace_migration,
    federation,
    workspaces_managed,
    ui_assets,
    user_data,
    workspaces_lifecycle,
    remote_connections,
    skill_sources,
    native_directories,
    provider_usage,
    resource_addresses,
    search,
    diagnostic_history,
    diagnostic_logs,
    secrets,
    website_fill,
    channels,
    client_actions,
    maintenance,
)


def register_gateway_routes(app: FastAPI) -> None:
    app.state.native_download_bindings = native_download_bindings()
    app.include_router(runtime_logging_router(
        prefix="/api/gateway/internal/runtime-logging", verify_token=verify_gateway_token,
    ))
    for module in ROUTE_MODULES:
        app.include_router(module.router)
    # 两个代理 Router 含通配路由，必须晚于 Gateway 自有接口注册，否则会吞掉
    # `/api/gateway/workspaces/{id}/runtime/*` 等更具体的控制面路由。
    app.include_router(gateway_control_router)
    app.include_router(device_connections_router)
    app.include_router(port_forwards_router)
    app.include_router(mcp_upstream_proxy_router)
    app.include_router(service_plugins_router)
    app.include_router(plugin_commands_router)
    register_service_plugin_proxy(app, DEVELOPER_TOOLS_PROXY_POLICIES)
    app.include_router(federation_router)
    app.include_router(resource_navigation_router)
    app.include_router(realtime_router)
    app.include_router(text_mutation_router)
    app.include_router(attach_assets_router)
    app.include_router(session_catalog_router)
    app.include_router(workspace_proxy_router)
