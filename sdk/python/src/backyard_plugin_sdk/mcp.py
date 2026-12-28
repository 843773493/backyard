"""受管 MCP 的原请求身份。仅在验证本机交付通道后消费，绝不转发到外部驱动。"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping
from typing import Literal

import psutil
from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict

from backyard_plugin_sdk.http import (
    verify_local_control_request,
    verify_runtime_control_token,
)

_INVOCATION = "backyard.dev/invocation"
_RELEASE = "backyard.dev/execution-release"


class McpInvocation(BaseModel):
    """对应 backyard.workspace.v2.McpInvocation，身份由原执行资格提供。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, str_min_length=1)

    contract_version: Literal[1]
    source_gateway_id: str
    workspace_id: str
    session_id: str
    thread_id: str
    execution_id: str
    model_call_id: str
    operation_id: str
    request_id: str
    target_gateway_id: str
    instance_id: str
    service_id: str

    def metadata(self, *, release: bool = False) -> dict[str, object]:
        return {_RELEASE if release else _INVOCATION: self.model_dump()}


def _metadata(meta: object) -> Mapping[str, object]:
    if isinstance(meta, BaseModel):
        meta = meta.model_dump(by_alias=True, exclude_none=True)
    if not isinstance(meta, Mapping):
        raise TypeError("受管 MCP 请求缺少元数据")
    if _INVOCATION in meta and _RELEASE in meta:
        raise ValueError("受管 MCP 调用和执行释放身份冲突")
    return meta


def require_mcp_invocation(meta: object) -> McpInvocation:
    return McpInvocation.model_validate(_metadata(meta).get(_INVOCATION))


def mcp_execution_release(meta: object) -> McpInvocation | None:
    if meta is None:
        return None
    values = _metadata(meta)
    return McpInvocation.model_validate(values[_RELEASE]) if _RELEASE in values else None


def mcp_request_invocation(message: object) -> McpInvocation | None:
    """读取当前 JSON-RPC 帧。握手与目录请求不要求执行身份。"""
    if not isinstance(message, dict):
        raise TypeError("受管 MCP 只接受单个 JSON-RPC 对象")
    method = message.get("method")
    params = message.get("params", {})
    if not isinstance(params, dict):
        raise TypeError("受管 MCP 请求参数必须是对象")
    meta = params.get("_meta")
    if method in {"tools/call", "notifications/cancelled"}:
        return require_mcp_invocation(meta)
    if method == "ping":
        return mcp_execution_release(meta)
    return None


async def verify_mcp_sender(request: Request, process_id: int) -> None:
    """控制令牌不能证明执行归属。核对本条回环 TCP 连接两端和受管发送进程。"""
    verify_local_control_request(request)
    client, server = request.client, request.scope.get("server")
    if client is None or not server:
        raise HTTPException(403, "无法核实受管 MCP 连接端点")

    def owns_connection() -> bool:
        return any(
            connection.status == psutil.CONN_ESTABLISHED
            and connection.laddr == client and connection.raddr == tuple(server)
            for connection in psutil.Process(process_id).net_connections(kind="tcp")
        )

    try:
        if not await asyncio.to_thread(owns_connection):
            raise HTTPException(403, "MCP 连接不属于原受管进程")
    except psutil.Error as error:
        raise HTTPException(403, "无法核实 MCP 原受管进程") from error


async def verify_mcp_gateway_request(request: Request) -> None:
    """供受管插件在把 HTTP 交给 Streamable HTTP Server 前调用，不消耗请求体。"""
    verify_runtime_control_token(request.headers.get("x-local-token"))
    await verify_mcp_sender(request, int(os.environ["BACKYARD_PLUGIN_GATEWAY_PID"]))
