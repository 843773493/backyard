"""每个新执行边界批量解析明确授权的目标，不在单次模型调用中轮询。"""

from collections.abc import Iterable

import httpx
from backyard_plugin_sdk.request_context import (
    get_current_request_id,
    require_current_request_id,
)
from pydantic import SecretStr

from app.core.execution_identity import (
    get_current_gateway_id,
    require_current_gateway_id,
)
from app.core.gateway_credentials import get_gateway_local_token
from app.schemas.gateway.secrets import (
    CreateSecretRequest,
    GatewaySecretDTO,
    ResolvedSecret,
    ResolveSecretsRequest,
    SecretMetadataDTO,
    SecretUse,
)
from app.services.infrastructure.gateway_client_common import GatewayTransportConnection


class GatewaySecretsClient:
    def __init__(self, connection: GatewayTransportConnection) -> None:
        self._connection = connection

    async def _post(self, action: str, gateway_id: str, payload: dict, ids: list[str]) -> dict:
        headers = _headers(gateway_id)
        async with httpx.AsyncClient(trust_env=False, timeout=self._connection.resolve_timeout_seconds()) as client:
            response = await client.post(self._connection.resolve_gateway_url() + "/api/gateway/internal/secrets/" + action,
                                         json=payload, headers=headers)
        return _receipt(response, headers, action, gateway_id, ids)

    async def resolve(self, uses: Iterable[SecretUse]) -> dict[str, ResolvedSecret]:
        selected = list(dict.fromkeys(uses))
        if not selected:
            return {}
        gateway_id = require_current_gateway_id("命名密钥解析")
        require_current_request_id("命名密钥解析")
        return await self._resolve(selected, gateway_id)

    async def _resolve(self, uses: list[SecretUse], gateway_id: str) -> dict[str, ResolvedSecret]:
        request = ResolveSecretsRequest(gateway_id=gateway_id, uses=uses)
        ids = list(dict.fromkeys(use.id for use in uses))
        data = await self._post("resolve", gateway_id, request.model_dump(exclude_none=True), ids)
        if set(data["items"]) != set(ids):
            raise RuntimeError("凭据解析回执与请求引用不匹配")
        resolved = {key: ResolvedSecret.model_validate(value) for key, value in data["items"].items()}
        if any(use.expected_revision is not None and resolved[use.id].revision != use.expected_revision for use in uses):
            raise RuntimeError("凭据回执与请求修订不匹配")
        return resolved

    async def resolve_bound(self, use: SecretUse, *, gateway_id: str) -> ResolvedSecret:
        return (await self._resolve([use], gateway_id))[use.id]

    async def create_bound(self, use: SecretUse, *, gateway_id: str, name: str, value: SecretStr) -> SecretMetadataDTO:
        request = CreateSecretRequest(id=use.id, name=name, purpose=use.binding.purpose, bindings=(use.binding,), value=value)
        data = await self._post("create", gateway_id, {"gateway_id": gateway_id, **request.model_dump(exclude_none=True),
                                                       "value": value.get_secret_value()}, [use.id])
        item = GatewaySecretDTO.model_validate(data).item
        if item.id != use.id or item.bindings != (use.binding,) or item.revision != 1:
            raise RuntimeError("新建凭据回执与原请求不匹配，请核实原目标")
        return item


def _headers(gateway_id: str) -> dict[str, str]:
    current = get_current_gateway_id()
    if current is not None and current != gateway_id:
        raise RuntimeError("凭据目标与本次 Gateway 不一致")
    # 冷启动恢复没有原 HTTP 请求时，由入口 Gateway 首次分配 request_id。
    request_id = get_current_request_id()
    headers = {"X-Local-Token": get_gateway_local_token()}
    if request_id:
        headers["X-Request-ID"] = request_id
    return headers


def _receipt(response: httpx.Response, headers: dict[str, str], action: str, gateway_id: str, ids: list[str]) -> dict:
    request_id = headers.get("X-Request-ID")
    receipt = response.headers.get("X-Request-ID")
    if not response.is_success:
        raise RuntimeError(f"凭据{action}失败: status={response.status_code}, ids={','.join(ids)}, request_id={receipt}")
    body = response.json()
    if not receipt or (request_id and request_id != receipt) or body.get("request_id") != receipt:
        raise RuntimeError("凭据回执的 request_id 不匹配")
    data = body["data"]
    if data["gateway_id"] != gateway_id:
        raise RuntimeError("凭据回执不属于当前 Gateway")
    return data


class WorkspacePluginSecrets:
    """同步配置 writer 与插件校验 worker 共用原生 Gateway 受信凭据通道。"""

    def __init__(self, connection: GatewayTransportConnection, gateway_id: str) -> None:
        self._connection = connection
        self.gateway_id = gateway_id

    def _post(self, action: str, payload: dict, ids: list[str]) -> dict:
        headers = _headers(self.gateway_id)
        with httpx.Client(trust_env=False, timeout=self._connection.resolve_timeout_seconds()) as client:
            response = client.post(self._connection.resolve_gateway_url() + "/api/gateway/internal/secrets/" + action,
                                   json={"gateway_id": self.gateway_id, **payload}, headers=headers)
        if response.status_code == 404 and action == "resolve":
            raise KeyError(ids[0])
        if response.status_code == 403:
            raise PermissionError("插件凭据未获原目标授权")
        return _receipt(response, headers, action, self.gateway_id, ids)

    def create(self, request: CreateSecretRequest) -> SecretMetadataDTO:
        data = self._post("create", {**request.model_dump(exclude_none=True),
                                     "value": request.value.get_secret_value()}, [request.id])
        item = GatewaySecretDTO.model_validate(data).item
        if item.id != request.id or item.bindings != request.bindings or item.revision != 1:
            raise RuntimeError("插件凭据创建回执与原目标不匹配")
        return item

    def resolve(self, uses: list[SecretUse]) -> dict[str, ResolvedSecret]:
        ids = [use.id for use in uses]
        data = self._post("resolve", {"uses": [use.model_dump(exclude_none=True) for use in uses]}, ids)
        if set(data["items"]) != set(ids):
            raise RuntimeError("插件凭据回执与请求不一致")
        return {key: ResolvedSecret.model_validate(value) for key, value in data["items"].items()}

    def release_plugin_versions(self, uses: list[SecretUse]) -> list[str]:
        ids = [use.id for use in uses]
        data = self._post("release-plugin", {"uses": [use.model_dump(exclude_none=True) for use in uses]}, ids)
        if not set(data["removed"]).issubset(ids):
            raise RuntimeError("插件凭据释放回执与请求不一致")
        return data["removed"]
