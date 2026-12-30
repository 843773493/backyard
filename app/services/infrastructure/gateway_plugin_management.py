"""经入口 Gateway 管理插件包与运行实例；请求未知时不重发。"""

from __future__ import annotations

from typing import TypeVar

import httpx
from backyard_plugin_sdk.request_context import get_current_request_id
from pydantic import BaseModel

from app.core.identifier import create_uuid_hex
from app.schemas.config_nodes import ConfigFieldPageDTO
from app.schemas.gateway.plugin_installation import (
    InstallPluginRequest,
    PluginInstallOperationDTO,
    PluginInstallOperationRequest,
    PluginInventoryRequest,
    PluginInventoryResultDTO,
    PluginSourceCatalogDTO,
    PluginSourceCatalogRequest,
)
from app.schemas.gateway.service_plugin import (
    PluginConfigurationFieldsRequest,
    PluginConfigurationSchemasDTO,
    PluginConfigurationSchemasRequest,
    PluginRuntimeStatusDTO,
    PluginSlotStatusDTO,
    PluginTarget,
    PluginUninstallRequest,
    PluginUninstallResultDTO,
    RestartPluginRequest,
)
from app.schemas.internal_v2.common import APIResponse
from app.services.infrastructure.gateway_client_common import (
    GatewayCall,
    GatewayRequests,
)

_Result = TypeVar("_Result", bound=BaseModel)


class PluginOperationUnknown(RuntimeError):
    """已尝试提交插件动作，但 Gateway 未返回可归因的业务回执。"""

    def __init__(self, action: str, gateway_id: str, operation_id: str, cause: Exception) -> None:
        super().__init__(
            f"插件 {action} 结果未知；不会自动重发: gateway_id={gateway_id}, operation_id={operation_id}: {cause}"
        )
        self.action = action
        self.gateway_id = gateway_id
        self.operation_id = operation_id


class GatewayPluginManagementClient:
    """只调用 Gateway 公共插件管理 API，不读取其私有状态或配置文件。"""

    def __init__(self, requests: GatewayRequests) -> None:
        self._requests = requests

    async def _request(self, call: GatewayCall, path: str, payload: BaseModel, model: type[_Result],
                       *, action: str | None = None, operation_id: str | None = None) -> _Result:
        data = payload.model_dump(mode="json", exclude_none=True)
        request_id = get_current_request_id() or create_uuid_hex()
        try:
            response, sent_request_id = await self._requests.request(
                call, path, json_body=data, request_id=request_id,
            )
        except (httpx.HTTPError, TimeoutError, OSError) as error:
            if action is None or operation_id is None:
                raise
            raise PluginOperationUnknown(action, str(data["gateway_id"]), operation_id, error) from error
        if action is not None and operation_id is not None and (response.status_code == 408 or response.status_code >= 500):
            raise PluginOperationUnknown(action, str(data["gateway_id"]), operation_id,
                                         RuntimeError(f"Gateway HTTP {response.status_code}"))
        response.raise_for_status()
        try:
            result = APIResponse[model].model_validate_json(response.content)
            if (sent_request_id != request_id or response.headers.get("X-Request-ID") != request_id
                    or result.request_id != request_id or result.data is None):
                raise ValueError("回执缺少原 request_id 或业务数据")
        except ValueError as error:
            if action is not None and operation_id is not None:
                raise PluginOperationUnknown(action, str(data["gateway_id"]), operation_id, error) from error
            raise ValueError(f"插件 {action or '读取'} 回执缺少原 request_id 或业务数据") from error
        return result.data

    async def inventory(self, target: PluginTarget, *, compatible_only: bool = False) -> PluginInventoryResultDTO:
        request = PluginInventoryRequest(**target.model_dump(), compatible_only=compatible_only)
        result = await self._request(GatewayCall.POST, "/api/gateway/service-plugins/inventory",
                                     request, PluginInventoryResultDTO)
        if result.gateway_id != target.gateway_id:
            raise ValueError("插件库存快照不属于原 Gateway")
        return result

    async def status(self, target: PluginTarget) -> PluginRuntimeStatusDTO:
        result = await self._request(GatewayCall.POST, "/api/gateway/service-plugins/status",
                                     target, PluginRuntimeStatusDTO)
        if any(plugin.gateway_id != target.gateway_id for plugin in result.plugins):
            raise ValueError("插件状态快照包含其它 Gateway 的实例")
        return result

    async def configuration_fields(self, request: PluginConfigurationFieldsRequest) -> ConfigFieldPageDTO:
        return await self._request(GatewayCall.POST, "/api/gateway/service-plugins/configuration-schemas/fields",
                                   request, ConfigFieldPageDTO)

    async def configuration_schemas(
        self, target: PluginTarget, workspace_id: str | None = None,
    ) -> PluginConfigurationSchemasDTO:
        request = PluginConfigurationSchemasRequest(**target.model_dump(), workspace_id=workspace_id)
        result = await self._request(GatewayCall.POST,
                                     "/api/gateway/service-plugins/configuration-schemas",
                                     request, PluginConfigurationSchemasDTO)
        if result.gateway_id != target.gateway_id or result.workspace_id != workspace_id:
            raise ValueError("插件配置声明不属于原 Gateway 或工作区")
        return result

    async def source_catalog(
        self, target: PluginTarget, source_id: str, query: str = "", cursor: str | None = None,
        *, compatible_only: bool = False,
    ) -> PluginSourceCatalogDTO:
        request = PluginSourceCatalogRequest(**target.model_dump(), source_id=source_id, query=query,
                                             cursor=cursor, compatible_only=compatible_only)
        result = await self._request(GatewayCall.POST, "/api/gateway/service-plugins/source-catalog",
                                     request, PluginSourceCatalogDTO)
        if result.gateway_id != target.gateway_id or result.source_id != source_id or not result.catalog_revision:
            raise ValueError("插件制品目录不属于原 Gateway 或来源")
        return result

    async def install(self, request: InstallPluginRequest) -> PluginInstallOperationDTO:
        result = await self._request(GatewayCall.POST, "/api/gateway/service-plugins/install", request,
                                     PluginInstallOperationDTO, action="安装", operation_id=request.operation_id)
        try:
            self._require_install_receipt(request, result)
        except ValueError as error:
            raise PluginOperationUnknown("安装", request.gateway_id, request.operation_id, error) from error
        return result

    async def installation(self, request: PluginInstallOperationRequest) -> PluginInstallOperationDTO:
        result = await self._request(GatewayCall.POST,
                                     "/api/gateway/service-plugins/install-operation", request,
                                     PluginInstallOperationDTO)
        self._require_install_receipt(request, result)
        return result

    async def restart(self, request: RestartPluginRequest) -> PluginSlotStatusDTO:
        if request.operation_id is None:
            raise ValueError("插件重启必须携带稳定 operation_id")
        result = await self._request(GatewayCall.POST, "/api/gateway/service-plugins/restart", request,
                                     PluginSlotStatusDTO, action="重启", operation_id=request.operation_id)
        if (result.gateway_id != request.gateway_id or result.binding.package_id != request.package_id
                or result.binding.package_version != request.package_version or result.binding.plugin_id != request.plugin_id
                or result.binding.workspace_id != request.workspace_id or result.operation_id != request.operation_id):
            raise PluginOperationUnknown("重启", request.gateway_id, request.operation_id,
                                         ValueError("回执不属于原 Gateway、实例或操作"))
        return result

    async def uninstall(self, request: PluginUninstallRequest) -> PluginUninstallResultDTO:
        result = await self._request(GatewayCall.POST, "/api/gateway/service-plugins/uninstall", request,
                                     PluginUninstallResultDTO, action="卸载", operation_id=request.operation_id)
        if (result.gateway_id != request.gateway_id or result.operation_id != request.operation_id
                or result.package_id != request.package_id or result.package_version != request.package_version):
            raise PluginOperationUnknown("卸载", request.gateway_id, request.operation_id,
                                         ValueError("回执不属于原 Gateway、制品或操作"))
        return result

    async def preflight_uninstall(self, request: PluginUninstallRequest) -> None:
        request_id = get_current_request_id() or create_uuid_hex()
        response, sent_request_id = await self._requests.request(
            GatewayCall.POST, "/api/gateway/service-plugins/uninstall/preflight",
            json_body=request.model_dump(mode="json", exclude_none=True), request_id=request_id,
        )
        response.raise_for_status()
        result = APIResponse[None].model_validate_json(response.content)
        if (sent_request_id != request_id or response.headers.get("X-Request-ID") != request_id
                or result.request_id != request_id or result.data is not None):
            raise ValueError("插件卸载预检缺少原 request_id 或返回了非空数据")

    @staticmethod
    def _require_install_receipt(
        request: InstallPluginRequest | PluginInstallOperationRequest, result: PluginInstallOperationDTO,
    ) -> None:
        if result.gateway_id != request.gateway_id or result.operation_id != request.operation_id:
            raise ValueError("插件安装回执不属于原 Gateway 或 operation_id")
