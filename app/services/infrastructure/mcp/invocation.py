"""SDK 调用、受信资源使用与结果未知合同，不保存第二份调用历史。"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Literal, TypeVar

import anyio
from backyard_plugin_sdk.lifecycle import (
    LifetimeHandle,
    LifetimeScope,
    run_cleanup_shielded,
)
from backyard_plugin_sdk.mcp import McpInvocation
from backyard_plugin_sdk.request_context import require_current_request_id
from langchain_core.tools import BaseTool
from pydantic import BaseModel

from app.protocol.gateway_http import EXECUTION_BOUND_MCP_SERVICE
from app.schemas.internal_v2.mcp import McpInvocationReceipt
from app.services.infrastructure.mcp.extension_catalog import (
    ExtensionTargetResolutionError,
)
from app.services.infrastructure.mcp.tool_definitions import PluginToolSource
from mcp import types
from mcp.client.session import ClientSession
from mcp.shared.exceptions import McpError
from mcp.shared.message import MessageMetadata
from mcp.shared.session import ProgressFnT

logger = logging.getLogger(__name__)
McpProgressCallback = Callable[[float, float | None], Awaitable[None]]
_PROGRESS: ContextVar[McpProgressCallback | None] = ContextVar("mcp_progress", default=None)
_Result = TypeVar("_Result", bound=BaseModel)


@dataclass(frozen=True, slots=True)
class McpResourceUse:
    """由执行上下文声明的精确占用，不能从模型参数推测。"""

    # TODO(工具发现10.1)：主动跨 execution 持有／释放延期；本次调用占用不保证远端会话可恢复。
    holder_id: str
    operation_id: str
    session_id: str
    thread_id: str
    model_call_id: str
    programmatic_parent_call_id: str | None = None


@dataclass(slots=True)
class McpExecutionOwner:
    """同一原执行内共享释放登记；不保留调用记录或业务参数。"""

    execution_id: str
    scope: LifetimeScope
    sessions: dict[ClientSession, LifetimeHandle] = field(default_factory=dict)
    issued_model_calls: set[str] = field(default_factory=set)


@dataclass(slots=True)
class ExtensionExecutionTarget:
    """单次准入的短期 handle；持久占用仍归原资源账本。"""

    tool: BaseTool
    started: bool = False
    result_confirmed: bool = False
    use: McpResourceUse | None = None
    owner: McpExecutionOwner | None = None


_EXECUTION: ContextVar[ExtensionExecutionTarget | None] = ContextVar("extension_execution", default=None)


@contextmanager
def extension_execution_scope(execution: ExtensionExecutionTarget) -> Iterator[None]:
    token = _EXECUTION.set(execution)
    try:
        yield
    finally:
        _EXECUTION.reset(token)


def confirm_mcp_result() -> None:
    """只有 SDK 收到真实结果／协议错误，才能确认本次远端等待。"""
    execution = _EXECUTION.get()
    if execution is not None:
        execution.result_confirmed = True


def invocation_metadata(
    session: ClientSession, source: PluginToolSource | None, workspace_id: str | None,
) -> dict[str, object] | None:
    if source is None or (source.package_id, source.plugin_id, source.service_id) != EXECUTION_BOUND_MCP_SERVICE:
        return None
    execution = _EXECUTION.get()
    if execution is not None:
        # 本机拒绝尚未发给 SDK 的请求，无需留作远端效果待核实。
        execution.started = False
    if execution is None or execution.use is None or execution.owner is None:
        raise ExtensionTargetResolutionError("受管 MCP 缺少原执行资格和调用占用")
    use, owner = execution.use, execution.owner
    gateway_id = os.environ.get("BACKYARD_GATEWAY_ID")
    if (owner.scope.state != "open" or not workspace_id or not gateway_id
            or not source.instance_id or not source.gateway_id):
        raise ExtensionTargetResolutionError("受管 MCP 原执行或目标插件实例已不可用")
    invocation = McpInvocation(
        contract_version=1, source_gateway_id=gateway_id, workspace_id=workspace_id,
        session_id=use.session_id, thread_id=use.thread_id, execution_id=owner.execution_id,
        model_call_id=use.model_call_id, operation_id=use.operation_id,
        request_id=require_current_request_id("受管 MCP 调用"), target_gateway_id=source.gateway_id,
        instance_id=source.instance_id, service_id=source.service_id,
    )
    if session not in owner.sessions:
        async def release() -> None:
            # 原 session 关闭时由插件随连接清理；不可将迟到释放发给同名新实例。
            if isinstance(session, CancellableMcpClientSession) and session.closed:
                return
            params = types.RequestParams.model_validate({"_meta": invocation.metadata(release=True)})
            try:
                await session.send_request(types.ClientRequest(types.PingRequest(params=params)), types.EmptyResult,
                                           request_read_timeout_seconds=timedelta(seconds=5))
            except (anyio.EndOfStream, anyio.ClosedResourceError, anyio.BrokenResourceError, McpError) as error:
                # Ping 在途时读循环也可能退出。仅原连接确认关闭才由连接收尾，不确认任何工具结果。
                if not isinstance(session, CancellableMcpClientSession) or not session.closed:
                    raise
                if isinstance(error, McpError) and error.error.code != types.CONNECTION_CLOSED:
                    raise
                logger.warning("受管 MCP 释放期间原连接已关闭: execution_id=%s instance_id=%s error=%s",
                               owner.execution_id, source.instance_id, type(error).__name__)

        owner.sessions[session] = owner.scope.register(release, label=f"mcp-plugin:{source.instance_id}:{owner.execution_id}")
    execution.started = True
    return invocation.metadata()


@dataclass(slots=True)
class McpCallState:
    cancellation_delivery: Literal["not_requested", "sent", "failed"] = "not_requested"
    metadata: dict[str, object] | None = None


_CALL: ContextVar[McpCallState | None] = ContextVar("mcp_call", default=None)


@contextmanager
def mcp_call_scope(state: McpCallState) -> Iterator[McpProgressCallback | None]:
    token = _CALL.set(state)
    try:
        # SDK 在接收 task 调用进度闭包，必须在原调用 task 捕获它。
        yield _PROGRESS.get()
    finally:
        _CALL.reset(token)


@contextmanager
def mcp_progress_scope(callback: McpProgressCallback | None) -> Iterator[None]:
    token = _PROGRESS.set(callback)
    try:
        yield
    finally:
        _PROGRESS.reset(token)


def mcp_cancelled_receipt(error: BaseException | None) -> McpInvocationReceipt | None:
    if isinstance(error, asyncio.CancelledError) and len(error.args) == 1 and isinstance(error.args[0], McpInvocationReceipt):
        return error.args[0]
    return None


class CancellableMcpClientSession(ClientSession):
    """复用 SDK 请求分配／读写，仅补原请求的取消通知。"""

    closed: bool = False

    async def _receive_loop(self) -> None:
        try:
            await super()._receive_loop()
        finally:
            self.closed = True
            # SDK 在已取消的 scope 中发送 Connection closed 可能再次被取消。
            # 同步关闭原响应通道，让外部等待者收到 EOF；已缓冲结果仍可读取。
            # TODO: 上游保证取消时结清 pending requests 后，删除此生命周期补齐。
            for stream in tuple(self._response_streams.values()):
                stream.close()

    async def send_request(
        self, request: types.ClientRequest, result_type: type[_Result],
        request_read_timeout_seconds: timedelta | None = None,
        metadata: MessageMetadata = None, progress_callback: ProgressFnT | None = None,
    ) -> _Result:
        state = _CALL.get() if isinstance(request.root, types.CallToolRequest) else None
        # TODO: SDK 公开请求 handle 后移除对 _request_id 的读取；分配与 super
        # 首个 await 之间没有让出点，故并发调用各自取得原请求 ID，绝不按工具名取消。
        request_id = self._request_id
        try:
            return await super().send_request(
                request, result_type, request_read_timeout_seconds, metadata, progress_callback,
            )
        except (asyncio.CancelledError, McpError) as error:
            if state is not None and (isinstance(error, asyncio.CancelledError) or error.error.code == 408):
                async def notify() -> None:
                    state.cancellation_delivery = "failed"
                    try:
                        with anyio.fail_after(2):
                            await self.send_notification(types.ClientNotification(types.CancelledNotification(
                                params=types.CancelledNotificationParams(
                                    requestId=request_id, reason="caller_wait_ended",
                                    _meta=types.NotificationParams.Meta.model_validate(state.metadata)
                                    if state.metadata is not None else None,
                                ),
                            )))
                    except (OSError, TimeoutError, anyio.BrokenResourceError, anyio.ClosedResourceError):
                        # 原调用仍交付结果未知回执；取消投递失败不能覆盖其身份或伪报已停止。
                        logger.exception("MCP 取消通知投递失败: request_id=%s", request_id)
                    else:
                        state.cancellation_delivery = "sent"

                await run_cleanup_shielded(notify)
            raise
