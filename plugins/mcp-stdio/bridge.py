"""用官方 MCP transport 将插件持有的 stdio Server 暴露为 Streamable HTTP。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, BinaryIO, TypeAlias, cast
from uuid import uuid4

import anyio
import uvicorn
from anyio.abc import (
    ByteReceiveStream,
    ObjectReceiveStream,
    ObjectSendStream,
    TaskStatus,
)
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from anyio.streams.text import TextReceiveStream
from backyard_plugin_sdk.http import (
    verify_local_control_request,
    verify_runtime_control_token,
)
from backyard_plugin_sdk.logging import require_runtime_log_sink
from backyard_plugin_sdk.management import (
    PluginRuntimeIdentity,
    plugin_management_router,
)
from backyard_process_runtime import (
    OwnedProcess,
    process_supervisor_path,
    spawn_owned_process,
)
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from mcp import StdioServerParameters, types
from mcp.client.stdio import get_default_environment
from mcp.os.win32.utilities import get_windows_executable_command
from mcp.server.streamable_http import StreamableHTTPServerTransport
from mcp.shared.message import ServerMessageMetadata, SessionMessage
from mcp.types import CONNECTION_CLOSED, METHOD_NOT_FOUND
from pydantic import ValidationError


class _StdioOutput(ByteReceiveStream):
    def __init__(self, pipe: BinaryIO) -> None:
        self._pipe = pipe

    async def receive(self, max_bytes: int = 65536) -> bytes:
        data = await anyio.to_thread.run_sync(os.read, self._pipe.fileno(), max_bytes, abandon_on_cancel=True)
        if not data:
            raise anyio.EndOfStream
        return data

    async def aclose(self) -> None:
        self._pipe.close()


def _close_stdio_process(process: OwnedProcess, stdin: BinaryIO, stdout: BinaryIO) -> None:
    try:
        stdin.close()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
    finally:
        process.close_owner()
        stdout.close()


@asynccontextmanager
async def mcp_stdio_transport(parameters: StdioServerParameters,
                              on_started: Callable[[], Awaitable[None]]) -> AsyncIterator[
                                  tuple[MemoryObjectReceiveStream[SessionMessage | Exception],
                                        MemoryObjectSendStream[SessionMessage]]]:
    incoming, read = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    write, outgoing = anyio.create_memory_object_stream[SessionMessage](0)
    root = os.environ.get("BACKYARD_PROJECT_ROOT")
    if not root or not Path(root).is_absolute():
        raise RuntimeError("MCP stdio 插件缺少本机产品运行时根目录")
    command = get_windows_executable_command(parameters.command) if sys.platform == "win32" else parameters.command
    environment = {**get_default_environment(), **(parameters.env or {})}

    async def receive(stdout: BinaryIO) -> None:
        async with incoming:
            pending = ""
            async for chunk in TextReceiveStream(_StdioOutput(stdout), encoding=parameters.encoding,
                                                  errors=parameters.encoding_error_handler):
                lines = (pending + chunk).split("\n")
                pending = lines.pop()
                for line in lines:
                    try:
                        message = SessionMessage(types.JSONRPCMessage.model_validate_json(line))
                    except ValidationError as error:
                        raise ValueError(f"MCP JSON-RPC 类型校验失败: count={error.error_count()}") from None
                    await incoming.send(message)

    def send_bytes(stdin: BinaryIO, data: bytes) -> None:
        stdin.write(data)
        stdin.flush()

    async def send(process: OwnedProcess, stdin: BinaryIO) -> None:
        async with outgoing:
            async for message in outgoing:
                payload = message.message.model_dump_json(by_alias=True, exclude_none=True)
                try:
                    await anyio.to_thread.run_sync(
                        send_bytes, stdin, (payload + "\n").encode(parameters.encoding, parameters.encoding_error_handler),
                        abandon_on_cancel=True,
                    )
                except asyncio.CancelledError:
                    # 写入可能堵在管道上，先回收原命令再关闭写端。
                    process.close_owner()
                    raise

    try:
        with anyio.CancelScope(shield=True):
            process = await anyio.to_thread.run_sync(partial(
                spawn_owned_process, process_supervisor_path(Path(root)), [command, *parameters.args],
                cwd=Path(parameters.cwd) if parameters.cwd is not None else None, env=environment,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            ))
        stdin, stdout = process.stdin, process.stdout
        assert stdin is not None and stdout is not None
        try:
            async with anyio.create_task_group() as group:
                try:
                    await on_started()
                    group.start_soon(receive, stdout)
                    group.start_soon(send, process, stdin)
                    yield read, write
                finally:
                    group.cancel_scope.cancel()
        finally:
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(_close_stdio_process, process, stdin, stdout)
    finally:
        read.close()
        write.close()
        incoming.close()
        outgoing.close()


@dataclass(slots=True)
class _RequestRoute:
    client_id: str | int
    generation: int
    method: str


_JSONRPCMessageRoot: TypeAlias = (
    types.JSONRPCRequest
    | types.JSONRPCNotification
    | types.JSONRPCResponse
    | types.JSONRPCError
)


@dataclass(slots=True)
class _HttpSession:
    bridge: _Bridge
    transport: StreamableHTTPServerTransport
    session_id: str
    incoming: ObjectReceiveStream[SessionMessage | Exception] | None = None
    outgoing: ObjectSendStream[SessionMessage] | None = None
    task: asyncio.Task[None] | None = None
    closed: bool = False
    post_requests: set[asyncio.Task[None]] = field(default_factory=set)

    async def run(
        self, task_status: TaskStatus[None] = anyio.TASK_STATUS_IGNORED
    ) -> None:
        try:
            async with self.transport.connect() as (incoming, outgoing):
                self.incoming, self.outgoing = incoming, outgoing
                async with anyio.create_task_group() as group:
                    group.start_soon(self.bridge._http_to_stdio, self)
                    task_status.started()
                    await anyio.sleep_forever()
        finally:
            self.closed = True

    async def stop(self) -> None:
        if self.closed:
            return
        self.closed = True
        await self.transport.terminate()
        if self.task is not None and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


class _Bridge:
    def __init__(self) -> None:
        self._stdio_read: (
            ObjectReceiveStream[SessionMessage | Exception] | None
        ) = None
        self._stdio_write: ObjectSendStream[SessionMessage] | None = None
        self._lock = asyncio.Lock()
        self._active: _HttpSession | None = None
        self._generation = 0
        self._next_request_id = 1
        self._routes: dict[str, _RequestRoute] = {}
        self._client_requests: dict[tuple[int, str], str] = {}
        self._progress_routes: dict[str, tuple[_RequestRoute, str | int]] = {}
        self._init_result: dict[str, Any] | None = None
        self._client_capabilities: object | None = None
        self._initialized = False

    @asynccontextmanager
    async def run(self, parameters: StdioServerParameters) -> AsyncIterator[None]:
        async with (
            anyio.create_task_group() as task_group,
            mcp_stdio_transport(parameters, _started) as streams,
        ):
            self._stdio_read, self._stdio_write = streams
            task_group.start_soon(self._stdio_to_http)
            try:
                yield
            finally:
                active = self._active
                if active is not None:
                    await active.stop()
                task_group.cancel_scope.cancel()
                self._active = None
                self._stdio_read = None
                self._stdio_write = None

    async def route(self, scope, receive, send) -> None:
        request = Request(scope, receive)
        verify_local_control_request(request)
        verify_runtime_control_token(request.headers.get("x-local-token"))
        session_id = request.headers.get("mcp-session-id")
        async with self._lock:
            if request.method == "POST" and session_id is None:
                transport = StreamableHTTPServerTransport(uuid4().hex)
                current = _HttpSession(self, transport, transport.mcp_session_id or "")
                current.task = asyncio.create_task(current.run())
                await _wait_session_started(current)
                previous, self._active = self._active, current
                if previous is not None:
                    await previous.stop()
            else:
                current = self._active
                if (
                    current is None
                    or session_id != current.transport.mcp_session_id
                    or current.closed
                ):
                    raise HTTPException(404, "MCP Streamable HTTP session 已失效")
        request_task = asyncio.current_task()
        if request.method == "POST" and request_task is not None:
            current.post_requests.add(request_task)
        try:
            await current.transport.handle_request(scope, receive, send)
        finally:
            if request_task is not None:
                current.post_requests.discard(request_task)
        if request.method == "DELETE":
            async with self._lock:
                if self._active is current:
                    self._active = None
            await current.stop()

    async def _http_to_stdio(self, session: _HttpSession) -> None:
        assert session.incoming is not None and self._stdio_write is not None
        async for message in session.incoming:
            if isinstance(message, Exception):
                raise message
            root = message.message.root
            if isinstance(root, types.JSONRPCRequest) and root.method == "initialize":
                await self._initialize(session, message)
                continue
            if session is not self._active or session.closed:
                continue
            if isinstance(root, types.JSONRPCNotification):
                if root.method == "notifications/initialized":
                    if self._initialized:
                        continue
                    self._initialized = True
                elif root.method == "notifications/cancelled":
                    params = dict(root.params or {})
                    original_id = params.get("requestId")
                    mapped = self._client_requests.get(
                        (self._generation, str(original_id))
                    )
                    if mapped is None:
                        continue
                    params["requestId"] = int(mapped)
                    message = _replace_message(
                        message, root.model_copy(update={"params": params})
                    )
                elif root.method == "notifications/progress":
                    params = dict(root.params or {})
                    token = str(params.get("progressToken"))
                    route = self._progress_routes.get(token)
                    if route is None or route[0].generation != self._generation:
                        continue
                    params["progressToken"] = route[1]
                    message = _replace_message(
                        message, root.model_copy(update={"params": params})
                    )
            elif isinstance(root, types.JSONRPCRequest):
                internal_id = str(self._next_request_id)
                self._next_request_id += 1
                params = dict(root.params or {})
                self._routes[internal_id] = _RequestRoute(
                    root.id, self._generation, root.method
                )
                self._client_requests[(self._generation, str(root.id))] = internal_id
                metadata = params.get("_meta")
                if isinstance(metadata, dict) and "progressToken" in metadata:
                    token = f"mcp-plugin:{self._generation}:{internal_id}"
                    self._progress_routes[token] = (
                        self._routes[internal_id],
                        metadata["progressToken"],
                    )
                    params["_meta"] = {**metadata, "progressToken": token}
                    root = root.model_copy(update={"id": int(internal_id), "params": params})
                else:
                    root = root.model_copy(update={"id": int(internal_id)})
                message = _replace_message(message, root)
            elif isinstance(root, (types.JSONRPCResponse, types.JSONRPCError)):
                raise TypeError(
                    "MCP bridge 首版不支持上游 Server 发起的 Client Request"
                )
            await self._stdio_write.send(message)

    async def _initialize(self, session: _HttpSession, message: SessionMessage) -> None:
        assert session.outgoing is not None and self._stdio_write is not None
        request = cast(types.JSONRPCRequest, message.message.root)
        params = request.params or {}
        capabilities = params.get("capabilities")
        if capabilities is not None and not isinstance(capabilities, dict):
            await session.outgoing.send(
                SessionMessage(
                    types.JSONRPCMessage(
                        types.JSONRPCError(
                            jsonrpc="2.0",
                            id=request.id,
                            error=types.ErrorData(
                                code=-32602,
                                message="MCP Client capabilities 必须是对象",
                            ),
                        )
                    )
                )
            )
            return
        if capabilities:
            await session.outgoing.send(
                SessionMessage(
                    types.JSONRPCMessage(
                        types.JSONRPCError(
                            jsonrpc="2.0",
                            id=request.id,
                            error=types.ErrorData(
                                code=-32600,
                                message="MCP bridge 不支持 Client capabilities",
                            ),
                        )
                    )
                )
            )
            return
        self._generation += 1
        self._client_requests.clear()
        if self._init_result is not None:
            if capabilities != self._client_capabilities:
                await session.outgoing.send(
                    SessionMessage(
                        types.JSONRPCMessage(
                            types.JSONRPCError(
                                jsonrpc="2.0",
                                id=request.id,
                                error=types.ErrorData(
                                    code=-32600,
                                    message="重连时 MCP client capabilities 发生变化；需重新配置插件实例",
                                ),
                            )
                        )
                    )
                )
                return
            await session.outgoing.send(
                SessionMessage(
                    types.JSONRPCMessage(
                        types.JSONRPCResponse(
                            jsonrpc="2.0",
                            id=request.id,
                            result=self._init_result,
                        )
                    )
                )
            )
            return
        internal_id = str(self._next_request_id)
        self._next_request_id += 1
        self._routes[internal_id] = _RequestRoute(
            request.id, self._generation, "initialize"
        )
        self._client_requests[(self._generation, str(request.id))] = internal_id
        self._client_capabilities = capabilities
        await self._stdio_write.send(
            _replace_message(
                message, request.model_copy(update={"id": int(internal_id)})
            )
        )

    async def _stdio_to_http(self) -> None:
        assert self._stdio_read is not None
        async for message in self._stdio_read:
            if isinstance(message, Exception):
                raise message
            root = message.message.root
            if isinstance(root, (types.JSONRPCResponse, types.JSONRPCError)):
                route = self._routes.pop(str(root.id), None)
                session = self._active
                if (
                    route is None
                    or session is None
                    or session.outgoing is None
                    or route.generation != self._generation
                ):
                    continue
                self._client_requests.pop((route.generation, str(route.client_id)), None)
                self._progress_routes.pop(
                    f"mcp-plugin:{route.generation}:{root.id}", None
                )
                if route.method == "initialize" and isinstance(
                    root, types.JSONRPCResponse
                ):
                    self._init_result = dict(root.result)
                await session.outgoing.send(
                    _replace_message(
                        message, root.model_copy(update={"id": route.client_id})
                    )
                )
                continue
            session = self._active
            if session is None or session.closed or session.outgoing is None:
                continue
            if isinstance(root, types.JSONRPCRequest):
                assert self._stdio_write is not None
                await self._stdio_write.send(
                    _replace_message(
                        message,
                        types.JSONRPCError(
                            jsonrpc="2.0",
                            id=root.id,
                            error=types.ErrorData(
                                code=METHOD_NOT_FOUND,
                                message="MCP bridge 未声明或实现 Server 发起的 Client Request 能力",
                            ),
                        ),
                    )
                )
                continue
            if (
                isinstance(root, types.JSONRPCNotification)
                and root.method == "notifications/progress"
            ):
                params = dict(root.params or {})
                token = str(params.get("progressToken"))
                route = self._progress_routes.get(token)
                if route is None or route[0].generation != self._generation:
                    continue
                params["progressToken"] = route[1]
                # 进度必须先于结果进入同一 POST 流，不能借独立 GET 流竞争交付。
                message = SessionMessage(
                    types.JSONRPCMessage(root.model_copy(update={"params": params})),
                    metadata=ServerMessageMetadata(related_request_id=route[0].client_id),
                )
            await session.outgoing.send(message)
        active = self._active
        if active is not None:
            assert active.outgoing is not None
            for route in tuple(self._routes.values()):
                if route.generation == self._generation:
                    await active.outgoing.send(
                        SessionMessage(
                            types.JSONRPCMessage(
                                types.JSONRPCError(
                                    jsonrpc="2.0",
                                    id=route.client_id,
                                    error=types.ErrorData(
                                        code=CONNECTION_CLOSED,
                                        message="MCP stdio Server 在响应前关闭了协议流",
                                    ),
                                )
                            )
                        )
                    )
            self._routes.clear()
            self._client_requests.clear()
            self._progress_routes.clear()
            requests = tuple(active.post_requests)
            if requests:
                # TODO：stdio 提前 EOF 时，已接收的 HTTP POST 完成较慢会延长错误响应。
                await asyncio.gather(*requests, return_exceptions=True)
            await active.stop()
        raise RuntimeError("MCP stdio Server 在插件正常停止前关闭了协议流")


def _replace_message(
    message: SessionMessage, root: _JSONRPCMessageRoot
) -> SessionMessage:
    return SessionMessage(types.JSONRPCMessage(root), metadata=message.metadata)


async def _started() -> None:
    return None


async def _wait_session_started(session: _HttpSession) -> None:
    deadline = asyncio.get_running_loop().time() + 5
    while session.incoming is None:
        if session.task is None or session.task.done():
            if session.task is not None:
                await session.task
            raise RuntimeError("MCP HTTP session 启动失败")
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("MCP HTTP session 启动超时")
        await asyncio.sleep(0)


def _stdio_parameters(parameters: dict) -> StdioServerParameters:
    command, args = parameters.get("command"), parameters.get("args", [])
    if (
        not isinstance(command, str)
        or not command
        or not isinstance(args, list)
        or any(not isinstance(arg, str) for arg in args)
    ):
        raise ValueError("MCP 插件参数必须包含 command 字符串和 args 字符串数组")
    cwd = parameters.get("cwd")
    env = parameters.get("env", {})
    if cwd is not None and not isinstance(cwd, str):
        raise TypeError("MCP 插件 cwd 必须是字符串")
    if not isinstance(env, dict) or any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in env.items()
    ):
        raise TypeError("MCP 插件 env 必须是字符串字典")
    return StdioServerParameters(command=command, args=args, cwd=cwd, env=env)


@dataclass
class _Command:
    lease: str
    bridge: _Bridge = field(default_factory=_Bridge)
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    closed: asyncio.Event = field(default_factory=asyncio.Event)
    verified: bool = False


def create_app() -> FastAPI:
    identity = PluginRuntimeIdentity.from_environment()
    commands: dict[str, _Command] = {}
    parameters = json.loads(os.environ.get("BACKYARD_PLUGIN_PARAMETERS", "{}"))
    bridge = _Bridge() if parameters else None

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if bridge is None:
            yield
        else:
            # stdio 提前 EOF 会使 lifespan 任务退出，Uvicorn 主循环仍需显式停止。
            try:
                async with bridge.run(_stdio_parameters(parameters)):
                    yield
            finally:
                await shutdown()

    async def shutdown() -> None:
        if app.state.server is not None:
            app.state.server.should_exit = True

    app = FastAPI(lifespan=lifespan)
    app.state.server = None
    app.include_router(plugin_management_router(
        identity, shutdown=shutdown,
        log_sink=partial(require_runtime_log_sink, role="service-plugin"),
    ))
    app.mount("/services/mcp", _McpServiceApp(bridge, commands, identity.workspace_id))
    return app


def main() -> None:
    app = create_app()
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=int(os.environ["BACKYARD_PLUGIN_PORT"]),
        lifespan="on",
    )
    server = uvicorn.Server(config)
    app.state.server = server
    server.run()
    if not server.started or server.lifespan.shutdown_failed or server.lifespan.error_occurred:
        raise SystemExit(3)


class _McpServiceApp:
    def __init__(self, bridge: _Bridge | None, commands: dict[str, _Command], workspace_id: str | None) -> None:
        self.bridge = bridge
        self.commands = commands
        self.workspace_id = workspace_id

    async def _managed(self, request: Request, send, server_id: str, lease: str, control: str | None) -> None:
        verify_local_control_request(request)
        verify_runtime_control_token(request.headers.get("x-local-token"))
        if (not self.workspace_id or request.headers.get("x-backyard-workspace-id") != self.workspace_id
                or request.headers.get("x-backyard-resource-owner") != "workspace-mcp"):
            raise HTTPException(403, "托管命令必须由所属工作区 MCP 服务管理")
        if control and request.method == "POST":
            payload = await request.json()
            if not isinstance(payload, dict) or set(payload) - {"command", "args", "cwd", "env"}:
                raise HTTPException(422, "无效的 stdio 命令定义")
            parameters = _stdio_parameters(payload)
            env = {}
            for key, value in (parameters.env or {}).items():
                match = re.fullmatch(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", value)
                if not match or match[1] not in os.environ or match[1].startswith("BACKYARD_"):
                    raise HTTPException(422, "未获准或不存在的 stdio 环境引用")
                env[key] = os.environ[match[1]]
            if server_id in self.commands:
                raise HTTPException(409, "此 Server 已有托管命令，请先核实原进程退出")
            command = self.commands[server_id] = _Command(lease)
            try:
                async with command.bridge.run(parameters.model_copy(update={"env": env})):
                    await send({"type": "http.response.start", "status": 200,
                                "headers": [(b"content-type", b"application/octet-stream")]})
                    await send({"type": "http.response.body", "body": b"ready\n", "more_body": True})
                    # 原 Backend 连接断开即释放对应命令，迟到的旧 lease 不得停止后继实例。
                    async with anyio.create_task_group() as group:
                        async def disconnected():
                            while (await request.receive())["type"] != "http.disconnect":
                                pass
                            command.stop.set()
                        group.start_soon(disconnected)
                        await command.stop.wait()
                        group.cancel_scope.cancel()
                command.verified = True
            finally:
                del self.commands[server_id]
                command.closed.set()
            await send({"type": "http.response.body", "body": b"stopped\n"})
            return
        command = self.commands.get(server_id)
        if command is None or command.lease != lease:
            raise HTTPException(404, "托管命令实例已失效")
        if control:
            if request.method != "DELETE":
                raise HTTPException(405, "托管命令只接受启动与停止")
            command.stop.set()
            await command.closed.wait()
            if not command.verified:
                raise HTTPException(503, "托管命令退出未核实")
            await Response(status_code=204)(request.scope, request.receive, send)
            return
        await command.bridge.route(request.scope, request.receive, send)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        try:
            path = scope["path"].removeprefix(scope.get("root_path", "")).strip("/")
            managed = re.fullmatch(r"managed/([a-zA-Z][a-zA-Z0-9._-]{1,63})/([0-9a-f]{32})(/lease)?", path)
            if managed:
                await self._managed(Request(scope, receive), send, *managed.groups())
            elif path or self.bridge is None:
                raise HTTPException(404, "没有对应的 MCP stdio 服务，请在工作区添加命令")
            else:
                await self.bridge.route(scope, receive, send)
        except HTTPException as error:
            await JSONResponse(
                status_code=error.status_code, content={"detail": error.detail}
            )(scope, receive, send)


if __name__ == "__main__":
    main()
