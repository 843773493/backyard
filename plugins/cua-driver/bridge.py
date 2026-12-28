"""通过受管的 Streamable HTTP 服务交付 Cua 工具。"""

from __future__ import annotations

import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import uvicorn
from backyard_plugin_sdk.logging import configure_application_logging
from backyard_plugin_sdk.management import (
    PluginRuntimeIdentity,
    plugin_management_router,
)
from backyard_plugin_sdk.mcp import (
    McpInvocation,
    mcp_execution_release,
    require_mcp_invocation,
    verify_mcp_gateway_request,
)
from driver import Desktop, DesktopUnavailable, Execution
from fastapi import FastAPI, HTTPException, Request
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.shared.exceptions import McpError
from starlette.types import Receive, Scope, Send


class _Connection:
    def __init__(self, desktop: Desktop) -> None:
        self.desktop = desktop
        self.scope = desktop.scope.child("connection")
        self.executions: dict[tuple[str, ...], Execution] = {}

    def acquire(self, key: tuple[str, ...]) -> Execution:
        if key not in self.executions:
            self.executions[key] = Execution(self.desktop, self.scope)
        return self.executions[key]

    async def release(self, key: tuple[str, ...]) -> None:
        execution = self.executions.pop(key, None)
        if execution:
            await execution.scope.close()


def _service(desktop: Desktop, identity: PluginRuntimeIdentity) -> StreamableHTTPSessionManager:
    @asynccontextmanager
    async def connection(_: Server):
        current = _Connection(desktop)
        try:
            yield current
        finally:
            with anyio.CancelScope(shield=True):
                await current.scope.close()

    server = Server("cua-driver", version=identity.package_version, lifespan=connection)

    def owner(invocation: McpInvocation) -> tuple[str, ...]:
        if (invocation.target_gateway_id != identity.gateway_id or invocation.instance_id != identity.instance_id
                or invocation.service_id != "mcp"):
            raise McpError(types.ErrorData(code=types.INVALID_REQUEST, message="Cua 调用不属于当前服务实例"))
        return (invocation.source_gateway_id, invocation.workspace_id, invocation.session_id,
                invocation.thread_id, invocation.execution_id)

    @server.list_tools()
    async def tools() -> list[types.Tool]:
        desktop.check()
        return list(desktop.tools.values())

    async def call(request: types.CallToolRequest) -> types.ServerResult:
        context = server.request_context
        try:
            key = owner(require_mcp_invocation(request.params.meta))
        except (TypeError, ValueError):
            raise McpError(types.ErrorData(code=types.INVALID_REQUEST, message="缺少有效的受管 MCP 调用身份")) from None
        execution = context.lifespan_context.acquire(key)
        result = await execution.call(request.params.name, request.params.arguments or {})
        return types.ServerResult(result)

    async def ping(request: types.PingRequest) -> types.ServerResult:
        try:
            invocation = mcp_execution_release(request.params.meta if request.params else None)
        except (TypeError, ValueError):
            raise McpError(types.ErrorData(code=types.INVALID_REQUEST, message="受管 MCP 释放身份无效")) from None
        if invocation:
            await server.request_context.lifespan_context.release(owner(invocation))
        return types.ServerResult(types.EmptyResult())

    # MCP 的 call_tool 装饰器会把连接丢失也包装为已确认的 isError。
    server.request_handlers[types.CallToolRequest] = call
    server.request_handlers[types.PingRequest] = ping
    return StreamableHTTPSessionManager(server, session_idle_timeout=1800)


def create_app() -> FastAPI:
    identity = PluginRuntimeIdentity.from_environment()
    parameters = json.loads(os.environ["BACKYARD_PLUGIN_PARAMETERS"])
    foreground = parameters.get("allow_foreground_control", False)
    if type(foreground) is not bool:
        raise ValueError("allow_foreground_control 必须为布尔值")
    binary = {"darwin": "CuaDriver.app/Contents/MacOS/cua-driver", "win32": "cua-driver.exe"}.get(
        sys.platform, "cua-driver",
    )

    def stop() -> None:
        desktop.accepting = False
        if app.state.server is not None:
            app.state.server.should_exit = True

    def failed() -> None:
        app.state.driver_failed = True
        stop()

    desktop = Desktop(Path(__file__).with_name("bin") / binary, foreground=foreground, shutdown=failed)
    service = _service(desktop, identity)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            async with service.run():
                yield
        finally:
            stop()
            await desktop.scope.close()

    async def shutdown() -> None:
        stop()

    async def mcp(scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        if request.url.path.rstrip("/") != "/services/mcp":
            raise HTTPException(404, "未知的 Cua 服务路径")
        await verify_mcp_gateway_request(request)
        if request.method == "POST" and "mcp-session-id" not in request.headers:
            try:
                await desktop.prepare()
            except DesktopUnavailable as error:
                raise HTTPException(503, {"code": "desktop_unavailable", "message": str(error)}) from error
            except (OSError, McpError) as error:
                if isinstance(error, McpError) and error.error.code != types.CONNECTION_CLOSED:
                    raise
                raise HTTPException(503, {"code": "driver_unavailable", "message": "桌面驱动未就绪"}) from error
        elif not desktop.accepting:
            raise HTTPException(503, "目标电脑的 Cua 驱动已退出")
        await service.handle_request(scope, receive, send)

    app = FastAPI(lifespan=lifespan)
    app.state.server = None
    app.state.driver_failed = False
    app.include_router(plugin_management_router(identity, shutdown=shutdown))
    app.mount("/services/mcp", mcp)
    return app


def main() -> None:
    configure_application_logging(service="cua-driver")
    app = create_app()
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=int(os.environ["BACKYARD_PLUGIN_PORT"]), lifespan="on",
        timeout_graceful_shutdown=2, log_config=None,
    ))
    app.state.server = server
    server.run()
    if not server.started or server.lifespan.shutdown_failed or app.state.driver_failed:
        raise SystemExit(3)


if __name__ == "__main__":
    main()
