"""受当前工作区和执行准入约束的入口 Gateway 工作台调用。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from app.core.execution_admission_context import require_current_execution_admission
from app.core.execution_identity import require_current_gateway_id
from app.core.identifier import create_uuid_hex
from app.schemas.gateway.client_actions import ClientActionDispatchDTO
from app.schemas.internal_v2.common import APIResponse
from app.services.infrastructure.gateway_client_common import GatewayCall

if TYPE_CHECKING:
    from app.services.infrastructure.config_service import ConfigService


def client_action_required(reason: str, entry: str) -> dict:
    """本人办理指引与窗口在线情况无关，不发起远程操作。"""
    return {"state": "user_action_required", "reason": reason, "entry": entry}


async def request_client_action(service: ConfigService, kind: Literal["settings", "ui"], payload: dict,
                                *, client_ref: str | None, operation_id: str, cleanup_gateway: str | None = None) -> dict:
    # Turn 结束时执行上下文已释放，清理回调只可关闭原窗口的临时视图。
    if cleanup_gateway is not None:
        if not client_ref or kind != "ui" or payload.get("action") != "close" or set(payload) != {"action", "view_ref"}:
            raise PermissionError("清理仅可释放原工作台视图")
        gateway_id = cleanup_gateway
    else:
        if require_current_execution_admission().execution_origin != "turn":
            raise PermissionError("后台执行不能接管工作台")
        gateway_id = require_current_gateway_id("工作台操作")
    command = ClientActionDispatchDTO(
        gateway_id=gateway_id, workspace_id=service.get_active_snapshot().graph.owner_id,
        operation_id=operation_id, kind=kind, client_ref=client_ref, payload=payload,
    )
    response, request_id = await service.gateway_requests.request(
        GatewayCall.POST, "/api/gateway/client-actions/dispatch", json_body=command.model_dump(mode="json"),
        request_id=create_uuid_hex(), max_request_bytes=64 * 1024, max_response_bytes=128 * 1024,
    )
    response.raise_for_status()
    envelope = APIResponse[dict].model_validate_json(response.content)
    if response.headers.get("X-Request-ID") != request_id or envelope.request_id != request_id or envelope.data is None:
        raise ValueError("客户端动作回执缺少原请求身份或结果")
    return envelope.data
