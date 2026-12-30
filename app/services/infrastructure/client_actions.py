"""受当前工作区和执行准入约束的入口 Gateway 工作台调用。"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Literal

import httpx

from app.core.execution_admission_context import require_current_execution_admission
from app.core.execution_identity import require_current_gateway_id
from app.core.identifier import create_uuid_hex
from app.core.turn_execution_scope import (
    TurnExecutionScope,
    get_current_turn_execution_scope,
)
from app.schemas.gateway.client_actions import ClientActionDispatchDTO
from app.schemas.internal_v2.common import APIResponse
from app.services.infrastructure.gateway_client_common import GatewayCall

if TYPE_CHECKING:
    from app.abstractions.job_service import JobServiceProtocol
    from app.services.infrastructure.config_service import ConfigService


def existing_window_request(content: str) -> str | None:
    """仅接受原输入首行的定向声明，不从引用内容或模型参数提取意图。"""
    line = content.partition("\n")[0].removesuffix("\r")
    match = re.fullmatch(r"/workbench existing ([0-9a-f]{32})", line)
    return match[1] if match else None


def client_action_required(reason: str, entry: str) -> dict:
    """本人办理指引与窗口在线情况无关，不发起远程操作。"""
    return {"state": "user_action_required", "reason": reason, "entry": entry}


def client_turn_scope() -> TurnExecutionScope:
    """工具与编排子调用先于 Turn 结束，临时视图必须绑定外层执行。"""
    scope = get_current_turn_execution_scope()
    if scope is None:
        raise PermissionError("工作台操作缺少活动执行")
    while scope.parent and scope.admission is None:
        scope.raise_if_cancelled()
        scope = scope.parent
    scope.raise_if_cancelled()
    return scope


async def request_client_action(service: ConfigService, jobs: JobServiceProtocol | None, kind: Literal["settings", "ui"], payload: dict,
                                *, client_ref: str | None, operation_id: str, cleanup_gateway: str | None = None,
                                task_instructions: Callable[[str, str], Awaitable[str]] | None = None) -> dict:
    # Turn 结束时执行上下文已释放，清理回调只可关闭原窗口的临时视图。
    if cleanup_gateway is not None:
        if not client_ref or kind != "ui" or payload.get("action") != "close" or set(payload) != {"action", "view_ref"}:
            raise PermissionError("清理仅可释放原工作台视图")
        gateway_id = cleanup_gateway
    else:
        admission = require_current_execution_admission()
        gateway_id = require_current_gateway_id("工作台操作")

        def active_input() -> str | tuple[str, str] | None:
            scope = client_turn_scope()
            if not jobs or scope.admission != admission or scope.is_closed:
                raise PermissionError("工作台操作与当前执行身份不一致")
            return jobs.active_execution_input(admission, gateway_id)

        existing = kind == "ui" and payload.get("mode") == "existing"
        try:
            intent = active_input()
            if existing and isinstance(intent, tuple) and task_instructions is not None:
                content = await task_instructions(*intent)
                if active_input() != intent:
                    raise PermissionError("原任务执行已变化")
                intent = content
        except PermissionError:
            return {"state": "denied", "reason": "execution_not_authorized", "operation_id": operation_id}
        if existing and (not client_ref or not isinstance(intent, str) or existing_window_request(intent) != client_ref):
            return {"state": "denied", "reason": "existing_view_not_requested"}

    command = ClientActionDispatchDTO(
        gateway_id=gateway_id, workspace_id=service.get_active_snapshot().graph.owner_id,
        operation_id=operation_id, kind=kind, client_ref=client_ref, payload=payload,
    )
    try:
        response, request_id = await service.gateway_requests.request(
            GatewayCall.POST, "/api/gateway/client-actions/dispatch", json_body=command.model_dump(mode="json"),
            request_id=create_uuid_hex(), max_request_bytes=64 * 1024, max_response_bytes=128 * 1024,
        )
        response.raise_for_status()
    except httpx.HTTPStatusError as error:
        status = error.response.status_code
        state = "denied" if status in (401, 403) else "unavailable" if status == 404 else "unknown"
        return {"state": state, "http_status": status, "operation_id": operation_id}
    except (OSError, TimeoutError, httpx.TransportError):
        return {"state": "unknown", "operation_id": operation_id}
    envelope = APIResponse[dict].model_validate_json(response.content)
    if response.headers.get("X-Request-ID") != request_id or envelope.request_id != request_id or envelope.data is None:
        raise ValueError("客户端动作回执缺少原请求身份或结果")
    return envelope.data
