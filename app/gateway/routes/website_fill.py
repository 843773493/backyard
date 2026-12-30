"""本机原生浏览器中的一次性网站凭据确认。"""

import json
from typing import Annotated, Literal

import httpx
from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.auth import verify_gateway_token
from app.gateway.routes.secrets import get_secret_vault
from app.gateway.secrets.vault import SecretVault
from app.protocol.gateway_http import TARGET_GATEWAY_ID_HEADER
from app.protocol.http_operations import http_operation
from app.schemas.canonical_params import CanonicalWorkspaceId
from app.schemas.gateway.secrets import SecretBinding, SecretId, SecretUse
from app.schemas.gateway.service_plugin import PluginBinding
from app.schemas.internal_v2.common import APIResponse

router = APIRouter()


class WebsiteFillRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    gateway_id: str = Field(min_length=1)
    workspace_id: CanonicalWorkspaceId
    instance_id: str = Field(min_length=1)
    package_version: str = Field(min_length=1)
    browser_id: str = Field(pattern=r"^browser_[0-9a-f]{32}$")
    grant_token: SecretStr = Field(min_length=32, max_length=128)
    action: Literal["preview", "cancel", "confirm"]
    confirmation_id: str | None = None
    origin: str | None = None
    secret_id: SecretId | None = None
    expected_revision: int | None = Field(default=None, ge=1)


@router.post("/api/gateway/website-fill", dependencies=[Depends(verify_gateway_token)])
@http_operation("gateway", "write")
async def website_fill(request: Request, response: Response, payload: WebsiteFillRequest,
                       vault: Annotated[SecretVault, Depends(get_secret_vault)]) -> APIResponse[dict[str, str]]:
    response.headers["Cache-Control"] = "no-store"
    state = request.app.state
    if (payload.gateway_id != state.gateway_id
            or request.headers.get(TARGET_GATEWAY_ID_HEADER, state.gateway_id) != state.gateway_id
            or "x-backyard-gateway-connection-id" in request.headers or request.query_params):
        raise HTTPException(403, "网站凭据只允许本机原生窗口使用，请手动接管")
    try:
        workspace = state.registry.resolve((state.gateway_id, payload.workspace_id))
        if workspace.connection_kind != "local":
            raise HTTPException(403, "请在目标机手动接管浏览器")
        binding = PluginBinding(package_id="backyard.developer-tools", plugin_id="browser",
            package_version=payload.package_version, workspace_id=payload.workspace_id, enabled=True)
        endpoint = state.service_plugins.service_endpoint(binding, service_id="http", instance_id=payload.instance_id)
    except (LookupError, ValueError) as error:
        raise HTTPException(409, "原工作区或浏览器实例已失效，请重新打开原生窗口") from error
    request_id = get_request_id(request)
    body = {"action": payload.action, "grant_token": payload.grant_token.get_secret_value(),
            "confirmation_id": payload.confirmation_id, "origin": payload.origin}
    if payload.action == "confirm":
        if not all((payload.origin, payload.confirmation_id, payload.secret_id, payload.expected_revision)):
            raise HTTPException(422, "缺少网站、账号或确认身份")
        try:
            use = SecretUse(id=payload.secret_id, expected_revision=payload.expected_revision,
                            binding=SecretBinding(purpose="website", target=payload.origin, workspace_id=payload.workspace_id))
            resolved = await run_sync_shielded(vault.resolve, [use])
        except (LookupError, ValueError, PermissionError):
            raise HTTPException(409, "账号已变更或未绑定此站点和工作区，请重新确认") from None

    async def send(command):
        if endpoint.stopped.is_set():
            raise HTTPException(409, "原浏览器实例已停止")
        result = await state.http_client.post(
            f"{endpoint.url}/api/browsers/{payload.browser_id}/website-fill",
            headers={"X-Request-ID": request_id, "X-Local-Token": endpoint.token,
                     "X-Backyard-Workspace-Id": payload.workspace_id, "X-Backyard-Resource-Owner": "gateway-website-fill"},
            json=command, timeout=6, follow_redirects=False)
        if result.status_code != 200:
            raise HTTPException(409, "页面、证书或独占条件不满足。请在原生窗口手动接管，勿自动重试")
        if endpoint.stopped.is_set():
            raise HTTPException(409, "原浏览器实例已停止，请核对实际填充状态")
        return result.json()["data"]

    try:
        if payload.action == "confirm":
            async with state.service_plugins.website_fill_delivery():
                # 先让原插件确认已切断所有观察路径，未核实前不向插件交付任何表单内容。
                if (await send({**body, "action": "isolate"}))["status"] != "isolated":
                    raise ValueError("浏览器尚未隔离")
                body["account"] = json.loads(resolved[use.id].value.get_secret_value())
                data = await send(body)
        else:
            data = await send(body)
        if payload.action == "preview":
            public = {key: data[key] for key in ("origin", "page_id", "submission_url", "confirmation_id")}
        else:
            status = "filled" if payload.action == "confirm" else "cancelled"
            if data["status"] != status:
                raise ValueError("操作状态不一致")
            public = {"status": status}
        return APIResponse(data=public, request_id=request_id)
    except PermissionError as error:
        raise HTTPException(409, str(error)) from error
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise HTTPException(502, "浏览器回执未核实，请检查原生窗口，勿自动重试") from None
