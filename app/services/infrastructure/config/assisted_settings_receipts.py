"""设置原目标、来源请求和未完成工具的只读对账。"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlencode

import httpx
from backyard_plugin_sdk.request_context import get_current_request_id
from pydantic import BaseModel, ConfigDict, Field

from app.core.identifier import create_uuid_hex
from app.core.shielded_cleanup import run_sync_shielded
from app.protocol.gateway_http import TARGET_GATEWAY_ID_HEADER
from app.schemas.gateway.config import (
    GatewayConfigSourceDocumentDTO,
    GatewayConfigSourcePreflightDTO,
)
from app.schemas.gateway.plugin_installation import PluginInstallOperationRequest
from app.schemas.gateway.service_plugin import PluginTarget
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.config import (
    ConfigSourceDocumentDTO,
    ConfigSourcePreflightDTO,
)
from app.services.infrastructure.config.state import ConfigConflictError
from app.services.infrastructure.gateway_client_common import GatewayCall

if TYPE_CHECKING:
    from app.services.infrastructure.config_service import ConfigService


class SettingsTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    gateway_id: str = Field(min_length=1, max_length=160)
    gateway_connection_id: str | None = Field(default=None, min_length=1, max_length=160)
    workspace_id: str | None = Field(default=None, min_length=1, max_length=160)
    scope: Literal["workspace", "gateway", "template"] = "workspace"
    source_key: str | None = Field(default=None, min_length=1, max_length=160,
        description="工作区来源按查询结果选择。workspace_local_mutable_override 为所有继承它的工作区，workspace_root_mutable_override 为当前项目。")


class SettingsOperation(SettingsTarget):
    """仅保留原业务操作的查询键，不能从这里还原写请求。"""

    action: Literal["client", "local", "source", "install", "uninstall", "restart"]
    operation_id: str = Field(min_length=1, max_length=128)
    identity: str | None = Field(default=None, min_length=1, max_length=256)


async def request_settings_owner(
    service: ConfigService, target: SettingsTarget, path: str, call: GatewayCall, model: type,
    payload: BaseModel | None = None,
):
    query = ("&" if "?" in path else "?") + urlencode({"gateway_connection_id": target.gateway_connection_id}) if target.gateway_connection_id else ""
    headers = {TARGET_GATEWAY_ID_HEADER: target.gateway_id}
    if target.gateway_connection_id:
        headers["X-Backyard-Gateway-Connection-Id"] = target.gateway_connection_id
    if target.scope == "workspace" and target.workspace_id:
        headers["X-Backyard-Workspace-Id"] = target.workspace_id
    body = payload.model_dump(mode="json") if payload is not None else None
    response, request_id = await service.gateway_requests.request(
        call, path + query, json_body=body, target_headers=headers,
        request_id=get_current_request_id() or create_uuid_hex(),
    )
    if call == GatewayCall.PUT and (response.status_code == 408 or response.status_code >= 500):
        raise OSError(f"插件设置提交回执不可用，HTTP {response.status_code}")
    response.raise_for_status()
    envelope = APIResponse[model].model_validate_json(response.content)
    if response.headers.get("X-Request-ID") != request_id or envelope.request_id != request_id or envelope.data is None:
        raise ValueError("设置来源 owner 回执缺少原 request_id 或数据")
    document = envelope.data
    if isinstance(document, (ConfigSourcePreflightDTO, GatewayConfigSourcePreflightDTO)):
        document = document.document
    if isinstance(document, (ConfigSourceDocumentDTO, GatewayConfigSourceDocumentDTO)) and (
        document.gateway_id != target.gateway_id
        or isinstance(document, ConfigSourceDocumentDTO) and document.workspace_id != target.workspace_id
        or document.source_key != path.split("?")[0].removesuffix("/preflight").rsplit("/", 1)[-1]
    ):
        raise ValueError("配置回执不属于请求的 Gateway、工作区或来源")
    return envelope.data


async def recover_settings_receipt(service: ConfigService, raw: str, ack: str | None) -> dict[str, object]:
    operation = SettingsOperation.model_validate_json(raw)
    key = operation.operation_id
    result = operation.model_dump(exclude_none=True, exclude={"gateway_connection_id"})
    result["state"] = "unknown"
    if ack:
        receipt = json.loads(ack)
        if receipt.get("operation_id") != key:
            raise ValueError("子调用回执与原设置操作身份不一致")
        if receipt.get("state") not in {None, "unknown", "pending", "running", "starting"}:
            result.update({name: receipt[name] for name in ("state", "saved", "restart_required") if name in receipt})
            return result
    try:
        if operation.action == "local":
            if not operation.source_key:
                raise ValueError("原工作区操作缺少来源")
            return {**result, **await run_sync_shielded(service.settings_receipt, operation.gateway_id, key, operation.source_key)}
        if operation.action == "source":
            workspace = operation.scope == "workspace"
            if not operation.source_key or workspace != bool(operation.workspace_id):
                raise ValueError("原设置操作缺少精确配置来源")
            prefix = "/api/v1/config/sources/" if workspace else "/api/gateway/config/sources/"
            document = await request_settings_owner(
                service, operation, prefix + operation.source_key + "?" + urlencode({"idempotency_key": key}),
                GatewayCall.GET, ConfigSourceDocumentDTO if workspace else GatewayConfigSourceDocumentDTO,
            )
            edit = document.edit
            if edit is not None and edit.idempotency_key == key:
                result.update(state=edit.state, saved=edit.source_saved, imported=edit.layer_imported,
                              restart_required=document.status.restart_required)
            return result
        # 卸载没有可归因的只读查询。当前库存缺失不能证明本次卸载成功。
        if operation.action in {"uninstall", "client"}:
            return result
        client = service.gateway_plugin_management_client
        if client is None or not operation.identity:
            raise ValueError("缺少原插件管理入口或目标身份")
        target = PluginTarget(gateway_id=operation.gateway_id, gateway_connection_id=operation.gateway_connection_id)
        package, version, plugin = operation.identity.split("/")
        if operation.action == "install":
            installation = await client.installation(PluginInstallOperationRequest(**target.model_dump(), operation_id=key))
            if (installation.artifact.package_id, installation.artifact.package_version) == (package, version):
                result["state"] = installation.status
        else:
            runtime = await client.status(target)
            for slot in runtime.plugins:
                binding = slot.binding
                if (slot.gateway_id, slot.operation_id, binding.package_id, binding.package_version,
                    binding.plugin_id, binding.workspace_id) == (
                    target.gateway_id, key, package, version, plugin, operation.workspace_id,
                ):
                    result["state"] = slot.state
                    break
    except (OSError, ValueError, ConfigConflictError, httpx.HTTPError) as error:
        result["lookup_error"] = type(error).__name__
    return result
