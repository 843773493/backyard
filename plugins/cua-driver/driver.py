"""同一插件实例只启动一个私有 Cua 服务，按执行隔离 MCP 上下文。"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

import anyio
from backyard_plugin_sdk.lifecycle import LifetimeScope, run_cleanup_shielded
from backyard_process_runtime import (
    OwnedProcess,
    process_supervisor_path,
    spawn_owned_process,
)
from jsonschema import Draft202012Validator
from mcp import ClientSession, types
from mcp.shared.exceptions import McpError
from mcp.shared.message import SessionMessage
from pydantic import ValidationError

_WINDOW = ("pid", "window_id")
_VERSION = json.loads(Path(__file__).with_name("upstream.lock.json").read_bytes())["version"]
_ELEMENT = (*_WINDOW, "element_token", "ui_tree_revision")
_INPUT = (*_ELEMENT, "delivery_mode")
_FIELDS = {
    "list_windows": ("app", "pid", "on_screen_only"),
    "get_window_state": (*_WINDOW, "include_screenshot", "max_depth", "max_elements", "query"),
    "set_value": (*_INPUT, "value"),
    "type_text": (*_INPUT, "text"),
    "click": (*_INPUT, "button", "scope", "x", "y"),
}
_DESCRIPTIONS = {
    "list_windows": "列出目标电脑的窗口，取得 pid 和 window_id。",
    "get_window_state": "读取指定窗口的控件、完整元素令牌和版本，默认附截图。再次读取后使用最新引用。",
    "set_value": "用最近一次观察的完整控件引用设置值，默认后台操作。",
    "type_text": "用最近一次观察的完整控件引用输入文本，默认后台操作。",
    "click": "用最近一次观察的完整控件引用点击。效果未核实时先观察，不要重复点击。"
    "仅在用户允许时可用 scope=desktop、delivery_mode=foreground、button=none 和 x/y 移动系统指针。",
}


def _catalog(entries: list[types.Tool]) -> dict[str, types.Tool]:
    upstream = {entry.name: entry for entry in entries}
    result = {}
    for name, fields in _FIELDS.items():
        tool = upstream[name]
        # 保留原字段约束，去掉允许省略窗口或使用其他定位入口的说明。
        properties = {
            key: {k: v for k, v in tool.inputSchema["properties"][key].items() if k != "description"}
            for key in fields
        }
        schema = {"type": "object", "properties": properties, "additionalProperties": False}
        if name == "get_window_state":
            if "both" not in tool.inputSchema["properties"]["tree_format"]["enum"]:
                raise ValueError("Cua 不支持同时返回结构化控件及文本")
            schema["required"] = list(_WINDOW)
        elif name == "click":
            schema["if"] = {"required": ["scope"], "properties": {"scope": {"const": "desktop"}}}
            schema["then"] = {"required": ["button", "delivery_mode", "x", "y"], "properties": {
                "button": {"const": "none"}, "delivery_mode": {"const": "foreground"},
                **dict.fromkeys(_ELEMENT, False),
            }}
            schema["else"] = {"required": list(_ELEMENT), "properties": {
                "x": False, "y": False, "button": {"enum": ["left", "middle", "right"]},
            }}
        elif name in {"set_value", "type_text"}:
            schema["required"] = [*_ELEMENT, *tool.inputSchema["required"]]
        Draft202012Validator.check_schema(schema)
        result[name] = types.Tool(name=name, description=_DESCRIPTIONS[name], inputSchema=schema,
                                  annotations=tool.annotations, outputSchema=tool.outputSchema)
    return result


def _disconnect() -> McpError:
    return McpError(types.ErrorData(code=types.CONNECTION_CLOSED, message="Cua 连接已失效，未收到的操作结果未知"))


def _invalid_params(reason: str) -> McpError:
    return McpError(types.ErrorData(code=types.INVALID_PARAMS, message=reason))


def _denied(reason: str) -> types.CallToolResult:
    # 交付前已确定拒绝，原调用可以立即结算并把原因交还模型。
    return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text=reason)])


class DesktopUnavailable(RuntimeError):
    """目标没有受支持的交互桌面。"""


def _environment(home: Path) -> dict[str, str]:
    keys = ("PATH", "LANG", "LC_ALL", "DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS",
            "AT_SPI_BUS_ADDRESS", "XDG_RUNTIME_DIR", "XDG_SESSION_TYPE", "SYSTEMROOT", "TEMP", "TMP")
    env = {key: os.environ[key] for key in keys if os.environ.get(key)}
    if sys.platform == "linux" and (
        not env.get("DISPLAY") or not env.get("DBUS_SESSION_BUS_ADDRESS")
        or env.get("XDG_SESSION_TYPE", "x11") != "x11" or os.environ.get("WAYLAND_DISPLAY")
    ):
        raise DesktopUnavailable("目标电脑缺少受支持的 X11 交互桌面或会话总线")
    return {
        **env, "HOME": str(home), "USERPROFILE": str(home),
        "CUA_DRIVER_MCP_ENVELOPES": "1", "CUA_DRIVER_RS_TELEMETRY_ENABLED": "false",
        "CUA_DRIVER_RS_UPDATE_CHECK": "false",
    }


def _stop(process: OwnedProcess) -> None:
    process.close_owner()
    try:
        process.wait(timeout=10)
    finally:
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                stream.close()


@asynccontextmanager
async def _connect(process: OwnedProcess, desktop: Desktop) -> AsyncIterator[ClientSession]:
    """进程树由宿主持有，管道只做逐行编解码，请求配对和 EOF 结算均交给 MCP。"""
    incoming, read = anyio.create_memory_object_stream[SessionMessage | Exception]()
    write, outgoing = anyio.create_memory_object_stream[SessionMessage]()

    async def receive() -> None:
        assert process.stdout
        async with incoming:
            # 一个长期挂起的读取不能占满其它代理的写入和收尾线程池。
            limiter = anyio.CapacityLimiter(1)
            while line := await anyio.to_thread.run_sync(
                process.stdout.readline, abandon_on_cancel=True, limiter=limiter,
            ):
                try:
                    message = types.JSONRPCMessage.model_validate_json(line)
                except ValidationError:
                    # 不能把含桌面内容的坏帧交给日志；关闭传输让所有未结算操作得到未知结果。
                    process.close_owner()
                    return
                await incoming.send(SessionMessage(message))

    def send(message: SessionMessage) -> None:
        assert process.stdin
        data = message.message.model_dump_json(by_alias=True, exclude_none=True)
        if not desktop.accepting:
            process.close_owner()
            return
        process.stdin.write((data + "\n").encode())
        process.stdin.flush()

    async def transmit() -> None:
        async with outgoing:
            async for message in outgoing:
                try:
                    await asyncio.to_thread(send, message)
                except BrokenPipeError:
                    process.close_owner()
                    return

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(receive)
        tasks.start_soon(transmit)
        try:
            async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=120)) as client:
                with anyio.fail_after(10):
                    info = await client.initialize()
                envelopes = (info.capabilities.experimental or {}).get("ai.cua.driver.envelopes")
                if (info.serverInfo.name != "cua-driver" or info.serverInfo.version != _VERSION
                        or info.protocolVersion != "2025-06-18" or not isinstance(envelopes, dict)
                        or envelopes.get("version") != 1):
                    raise RuntimeError("Cua 版本、协议或禁止自动重连的传输能力不匹配")
                yield client
        finally:
            tasks.cancel_scope.cancel()


class Desktop:
    def __init__(self, executable: Path, *, foreground: bool, shutdown: Callable[[], None]) -> None:
        self.executable = executable
        self.foreground = foreground
        self.shutdown = shutdown
        self.scope = LifetimeScope("cua")
        self.process: OwnedProcess | None = None
        self.tools: dict[str, types.Tool] = {}
        self._lock = asyncio.Lock()
        self.accepting = True

    async def _spawn(self, scope: LifetimeScope, mode: str, *args: str) -> OwnedProcess:
        root = Path(os.environ["BACKYARD_PROJECT_ROOT"])
        if not root.is_absolute() or not self.executable.is_absolute():
            raise ValueError("Cua 与运行时必须指定已安装的绝对路径")
        pipe = subprocess.PIPE if mode == "mcp" else subprocess.DEVNULL
        process: OwnedProcess

        async def launch() -> None:
            nonlocal process
            process = await anyio.to_thread.run_sync(partial(
                spawn_owned_process, process_supervisor_path(root),
                [str(self.executable), mode, "--socket", self.endpoint, *args],
                env=self.environment, cwd=self.home, stdin=pipe, stdout=pipe,
            ))
            scope.register(partial(asyncio.to_thread, _stop, process), label=mode)

        # asyncio 取消不能让已启动的进程错过退出登记。
        with anyio.CancelScope(shield=True):
            await run_cleanup_shielded(launch, propagate_cancel=True)
        return process

    def check(self) -> None:
        if not self.accepting or self.process is None or self.process.poll() is not None:
            raise _disconnect()

    async def prepare(self) -> None:
        async with self._lock:
            if self.tools:
                self.check()
                return
            if not self.accepting or self.process is not None:
                raise _disconnect()
            try:
                directory = TemporaryDirectory(prefix="cua-")
                self.scope.register(directory.cleanup, label="private-endpoint")
                self.home = Path(directory.name)
                self.environment = _environment(self.home)
                self.endpoint = str(self.home / "driver.sock")
                if os.name == "nt":
                    self.endpoint = rf"\\.\pipe\{self.home.name}"
                self.process = await self._spawn(
                    self.scope, "serve", "--pid-file", str(self.home / "driver.pid"), "--no-overlay",
                )
                self.scope.start_task(self._watch, label="serve-exit")
                async with asyncio.timeout(10):
                    while not Path(self.endpoint).exists():
                        self.check()
                        await asyncio.sleep(0.025)
                    async with self.connect() as client:
                        page = await client.list_tools()
                        if page.nextCursor is not None:
                            raise ValueError("Cua 目录与固定版本不匹配")
                        self.tools = _catalog(page.tools)
            except BaseException:
                self.accepting = False
                self.shutdown()
                raise

    async def _watch(self) -> None:
        assert self.process
        try:
            await asyncio.to_thread(self.process.wait)
        finally:
            if self.accepting:
                self.accepting = False
                self.shutdown()

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[ClientSession]:
        self.check()
        scope = LifetimeScope("mcp")
        try:
            async with _connect(await self._spawn(scope, "mcp"), self) as client:
                yield client
        finally:
            with anyio.CancelScope(shield=True):
                await scope.close()


@dataclass(frozen=True)
class _Observation:
    snapshot: str
    revision: int
    tokens: frozenset[str]
    expires_at: float


class Execution:
    def __init__(self, desktop: Desktop, scope: LifetimeScope) -> None:
        self.desktop = desktop
        self.scope = scope.child("execution")
        self.client: ClientSession | None = None
        self.ready = asyncio.Event()
        self.observations: dict[tuple[int, int], _Observation] = {}
        task = self.scope.start_task(self._run, label="mcp-session")
        task.add_done_callback(lambda _: self.ready.set())

    async def _run(self) -> None:
        async with self.desktop.connect() as client:
            self.client = client
            self.ready.set()
            await asyncio.Event().wait()

    async def call(self, name: str, arguments: dict) -> types.CallToolResult:
        desktop = self.desktop
        tool = desktop.tools.get(name)
        if not desktop.foreground and (
            arguments.get("delivery_mode") == "foreground" or arguments.get("scope") == "desktop"
            or arguments.get("foreground_fallback") or name in {"drag", "bring_to_front", "press_key"}
        ):
            return _denied("目标电脑已关闭「允许控制系统鼠标及前台窗口」")
        if not tool or not Draft202012Validator(tool.inputSchema).is_valid(arguments):
            raise _invalid_params("未开放的 Cua 操作或参数与受限工具目录不匹配")
        params = arguments.copy()
        await self.ready.wait()
        client = self.client
        if client is None or self.scope.state != "open":
            raise _invalid_params("本次执行的 Cua 代理未能就绪或已释放")
        if name == "get_window_state":
            window = params["pid"], params["window_id"]
            self.observations.pop(window, None)
            params["tree_format"] = "both"
        elif name != "list_windows" and params.get("scope") != "desktop":
            observation = self.observations.get((params["pid"], params["window_id"]))
            if (not observation or params["element_token"] not in observation.tokens
                    or params["ui_tree_revision"] != observation.revision):
                return _denied("控件不属于本次执行的最新观察，请重新读取目标窗口")
            if monotonic() >= observation.expires_at:
                return _denied("控件观察已过期，请重新读取目标窗口")
            params.setdefault("delivery_mode", "background")
        desktop.check()

        async def request(tool_name: str, values: dict) -> types.CallToolResult:
            # 使用 SDK 原请求配对。整代共享一次目录核验，无需按执行再次列工具。
            try:
                return await client.send_request(types.ClientRequest(types.CallToolRequest(
                    params=types.CallToolRequestParams(name=tool_name, arguments=values),
                )), types.CallToolResult)
            except (OSError, anyio.BrokenResourceError, anyio.ClosedResourceError, anyio.EndOfStream,
                    ValidationError) as error:
                raise _disconnect() from error

        result = await request(name, params)
        data = result.structuredContent or {}
        if name == "get_window_state" and not result.isError:
            for key, observation in tuple(self.observations.items()):
                if observation.snapshot in data.get("invalidated_snapshot_ids", []):
                    del self.observations[key]
            snapshot, revision = data.get("snapshot_id"), data.get("ui_tree_revision")
            if (data.get("pid"), data.get("window_id")) == window and isinstance(snapshot, str) and type(revision) is int:
                tokens = frozenset(
                    token for row in data.get("elements", []) if isinstance(row, dict)
                    and isinstance(token := row.get("element_token"), str) and token.startswith(snapshot + ":")
                )
                # 上游超时后仍可能接受旧控件。只在观察时冻结声明期限，审批后不发探测续期。
                observed = monotonic()
                session = await request("get_session", {})
                status = session.structuredContent or {}
                remaining = status.get("expires_in_seconds")
                if (session.isError or status.get("state") != "active" or status.get("implicit") is not True
                        or type(remaining) is not int or remaining <= 0):
                    raise _invalid_params("无法确认 Cua 观察会话的有效期，请重新读取目标窗口")
                self.observations[window] = _Observation(snapshot, revision, tokens, observed + remaining)
                # 无视觉模型也能直接复制完整令牌，不从 Markdown 行号拼接。
                if tokens:
                    result.content.append(types.TextContent(type="text", text="element_token: " + ", ".join(sorted(tokens))))
        elif "effect" in data:
            result.content.append(types.TextContent(type="text", text=f"effect: {data['effect']}"))
        return result
