"""自有包管理及精确插件实例路由；不保存工作区业务事实。"""

from __future__ import annotations

import asyncio
import logging
import zipfile
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated

import httpx
from backyard_plugin_sdk.http import get_request_id, verify_local_control_request
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from app.core.config_sources import config_revision
from app.core.failures import HTTP_FAILURE_HEADER
from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.auth import (
    GatewayAuthContext,
    verify_gateway_access,
    verify_gateway_token,
)
from app.gateway.plugins.dependencies import compatible_package_target
from app.gateway.plugins.package_retention import BundledPackageRetention
from app.gateway.plugins.sharing import (
    prepare_export,
    require_grant,
    share_catalog,
    shared_template,
)
from app.gateway.plugins.sources import enabled_source, read_catalog, source_status
from app.gateway.plugins.workspaces import WorkspacePluginPrepareUnknown
from app.gateway.proxy_upstream import (
    UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS,
    UpstreamResponseBody,
    budgeted_realtime_response,
    forward_realtime_body,
    parse_target_gateway_id,
    send_upstream_request,
)
from app.gateway.runtime.service_plugins.runtime import (
    GatewayPluginRuntime,
    gateway_plugin_bindings,
)
from app.gateway.server.management_routes import (
    check_management_route,
    management_gateway_route,
)
from app.gateway.server.service_plugin_proxy import (
    plugin_events_response,
    plugin_gateway_route,
)
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.protocol.federation import FederationError
from app.protocol.gateway_http import TARGET_GATEWAY_ID_HEADER
from app.protocol.http_operations import http_operation
from app.schemas.canonical_params import CanonicalWorkspaceId
from app.schemas.config_nodes import ConfigFieldMatchDTO, ConfigFieldPageDTO
from app.schemas.gateway.plugin_installation import (
    InstallPluginRequest,
    PluginCleanupRequest,
    PluginCleanupResult,
    PluginInstallOperationDTO,
    PluginInstallOperationRequest,
    PluginInventoryRequest,
    PluginInventoryResultDTO,
    PluginShareCatalogDTO,
    PluginShareCatalogRequest,
    PluginShareItem,
    PluginShareSelection,
    PluginShareTemplateDTO,
    PluginSourceCatalogDTO,
    PluginSourceCatalogRequest,
)
from app.schemas.gateway.plugin_private_inputs import (
    PluginParameterSchema,
    PluginPrivateInputReference,
    PluginPrivateInputWriteRequest,
    WorkspacePluginSchemas,
)
from app.schemas.gateway.service_plugin import (
    InstalledPluginPackageDTO,
    PluginBinding,
    PluginBindingUi,
    PluginConfigurationFieldsRequest,
    PluginConfigurationSchemaDTO,
    PluginConfigurationSchemasDTO,
    PluginConfigurationSchemasRequest,
    PluginPresentationImageRequest,
    PluginRuntimeStatusDTO,
    PluginSlotStatusDTO,
    PluginTarget,
    PluginUninstallRequest,
    PluginUninstallResultDTO,
    RestartPluginRequest,
    ReverseDesktopBindingDTO,
    ReverseDesktopChannelDTO,
    ReverseDesktopDirectoryDTO,
    WorkspacePluginActivityRequest,
    WorkspacePluginConfigurationDTO,
    WorkspacePluginRefreshRequest,
)
from app.schemas.gateway.service_plugin_workspace import (
    WorkspacePluginApplyIdentity,
    WorkspacePluginApplyReceipt,
    WorkspacePluginCandidateApply,
    WorkspacePluginValidation,
)
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.sse import event_responses
from app.services.infrastructure.config.plugin_private_inputs import (
    validate_private_input,
)
from app.services.infrastructure.config.setting_fields import (
    declared_fields,
    match_fields,
    parts,
    plugin_identity,
)
from configs.plugin_parameters import plugin_parameters
from configs.plugin_versions import is_workspace_host_plugin

router = APIRouter()
logger = logging.getLogger(__name__)
WORKSPACE_PLUGIN_REFRESH_PATH = "/api/internal/service-plugins/workspaces/{workspace_id}/refresh"


@router.get("/api/gateway/service-plugins/reverse-desktops", dependencies=[Depends(verify_gateway_token)])
@http_operation("gateway", "read")
async def reverse_desktops(request: Request) -> APIResponse[ReverseDesktopDirectoryDTO]:
    items = request.app.state.federation_rpc_service.desktop_sources()
    return APIResponse(data=ReverseDesktopDirectoryDTO(items=items), request_id=get_request_id(request))


@router.post("/api/gateway/service-plugins/reverse-desktop", dependencies=[Depends(verify_gateway_token)])
@http_operation("gateway", "write")
async def reverse_desktop(payload: ReverseDesktopChannelDTO, request: Request) -> APIResponse[ReverseDesktopBindingDTO]:
    rpc = request.app.state.federation_rpc_service
    request_id = get_request_id(request)
    try:
        session = rpc.desktop_channel(payload)
        async with asyncio.timeout(30):
            response = await session.desktop.open({"method": "DISCOVER", "request_id": request_id})
            try:
                await response.aread()
                if response.status_code != 200:
                    raise HTTPException(409, "目标 Gateway 的桌面插件尚未就绪")
                binding = ReverseDesktopBindingDTO(channel=payload, **response.json())
            finally:
                await response.aclose()
        rpc.desktop_channel(payload)
    except (LookupError, FederationError, httpx.HTTPError) as error:
        raise HTTPException(409, str(error)) from error
    except TimeoutError as error:
        raise HTTPException(504, "反向桌面服务发现超时") from error
    return APIResponse(data=binding, request_id=request_id)


@router.post("/api/internal/service-plugins/workspaces/{workspace_id}/schemas", include_in_schema=False,
    dependencies=[Depends(verify_gateway_token), Depends(verify_local_control_request)])
@http_operation("local", "read")
async def workspace_parameter_schemas(workspace_id: CanonicalWorkspaceId, bindings: list[PluginBinding],
    request: Request,
) -> APIResponse[WorkspacePluginSchemas]:
    registry = request.app.state.registry
    try:
        target = registry.resolve((registry.gateway_id, workspace_id))
        if target.connection_kind != "local" or any(binding.workspace_id != workspace_id for binding in bindings):
            raise ValueError("插件参数声明必须属于认证交付的原生工作区")
        owner = request.app.state.service_plugins
        plugins = []
        for binding in bindings:
            declaration, digest = owner.declaration_with_digest(binding)
            contributes = declaration.contributes
            plugins.append(PluginParameterSchema(binding=binding, package_digest=digest, configuration_schema=contributes.configuration,
                                                 hooks=contributes.hooks))
    except (ValueError, LookupError, FileNotFoundError) as error:
        raise HTTPException(409, str(error)) from error
    return APIResponse(data=WorkspacePluginSchemas(gateway_id=registry.gateway_id,
        workspace_id=workspace_id, plugins=plugins), request_id=get_request_id(request))


@router.post(WORKSPACE_PLUGIN_REFRESH_PATH, include_in_schema=False,
    dependencies=[Depends(verify_gateway_token), Depends(verify_local_control_request)])
@http_operation("local", "write")
async def refresh_workspace(workspace_id: CanonicalWorkspaceId, candidate: WorkspacePluginRefreshRequest, request: Request,
    wait_for_handoff: bool = False,
) -> APIResponse[WorkspacePluginConfigurationDTO]:
    try:
        if any(binding.workspace_id != workspace_id for binding in candidate.bindings):
            raise ValueError("插件展示声明必须属于认证交付的工作区")
        owner = request.app.state.service_plugins
        service_ui = []
        for binding in candidate.bindings:
            try:
                declaration = owner.declaration(binding)
            except (FileNotFoundError, ValueError):
                # 原运行 owner 负责报告不可用绑定；辅助文案不能阻止失败回执。
                continue
            service_ui.append(PluginBindingUi(binding=binding, services={
                service.service_id: service.ui
                for service in declaration.contributes.services if service.ui is not None
            }))
        if wait_for_handoff:
            state = await request.app.state.workspace_plugin_bindings.refresh_startup(
                workspace_id, request.headers.get("X-Backyard-Backend-Generation", ""),
            )
        else:
            state = request.app.state.workspace_plugin_bindings.request_refresh(workspace_id)
    except (ValueError, LookupError, RuntimeError, httpx.HTTPError) as error:
        raise HTTPException(409, str(error)) from error
    return APIResponse(data=state.model_copy(update={"service_ui": service_ui}), request_id=get_request_id(request))


@router.post("/api/internal/service-plugins/workspaces/{workspace_id}/activity", include_in_schema=False,
    dependencies=[Depends(verify_gateway_token), Depends(verify_local_control_request)])
@http_operation("local", "write")
async def update_workspace_activity(
    workspace_id: CanonicalWorkspaceId, activity: WorkspacePluginActivityRequest, request: Request,
) -> APIResponse[bool]:
    generation = request.headers.get("X-Backyard-Backend-Generation", "")
    try:
        state = await request.app.state.workspace_plugin_bindings.update_activity(workspace_id, generation, activity)
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except (ValueError, LookupError, RuntimeError, httpx.HTTPError) as error:
        raise HTTPException(409, str(error)) from error
    return APIResponse(data=state, request_id=get_request_id(request))


@router.post("/api/internal/service-plugins/workspaces/{workspace_id}/validate", include_in_schema=False,
    dependencies=[Depends(verify_gateway_token), Depends(verify_local_control_request)])
@http_operation("local", "write")
async def validate_workspace_bindings(workspace_id: CanonicalWorkspaceId, candidate: WorkspacePluginValidation,
    request: Request,
) -> APIResponse[bool]:
    # Workspace 已登记原 pending 引用；与卸载串行核安装存在后才允许发布 active。
    registry = request.app.state.registry
    bindings = candidate.bindings
    try:
        async with registry.backend_topology_lock:
            target = registry.resolve((registry.gateway_id, workspace_id))
            if target.connection_kind != "local":
                raise ValueError("插件绑定验证必须属于原生工作区")
            keys = {(binding.package_id, binding.plugin_id) for binding in bindings}
            if len(keys) != len(bindings) or any(binding.workspace_id != workspace_id for binding in bindings):
                raise ValueError("插件绑定必须唯一且属于认证交付的工作区")
            request.app.state.service_plugins.validate_bindings(bindings, workspace_id=workspace_id,
                parameters=candidate.parameters, delivered=candidate.delivery.values.get_secret_value())
    except (ValueError, LookupError, FileNotFoundError) as error:
        raise HTTPException(409, str(error)) from error
    return APIResponse(data=True, request_id=get_request_id(request))


@router.post("/api/internal/service-plugins/workspaces/{workspace_id}/apply-candidate", include_in_schema=False,
    dependencies=[Depends(verify_gateway_token), Depends(verify_local_control_request)])
@http_operation("local", "write")
async def apply_workspace_candidate(workspace_id: CanonicalWorkspaceId, candidate: WorkspacePluginCandidateApply,
    request: Request,
) -> APIResponse[WorkspacePluginApplyReceipt]:
    operation = candidate.operation
    binding = operation.binding
    try:
        if binding.workspace_id != workspace_id:
            raise ValueError("插件参数候选必须属于认证交付的原生工作区")
        result = await request.app.state.workspace_plugin_bindings.apply_candidate(candidate)
    except WorkspacePluginPrepareUnknown as error:
        raise HTTPException(503, str(error)) from error
    except (ValueError, LookupError, RuntimeError, FileNotFoundError) as error:
        raise HTTPException(409, detail={
            "code": "workspace_plugin_candidate_rejected", "operation": operation.model_dump(mode="json"),
            "message": str(error),
        }) from error
    if result is None:
        raise HTTPException(503, "同一插件候选的准备结果待核实")
    return APIResponse(data=result, request_id=get_request_id(request))


@router.post("/api/internal/service-plugins/workspaces/{workspace_id}/candidate-receipt", include_in_schema=False,
    dependencies=[Depends(verify_gateway_token), Depends(verify_local_control_request)])
@http_operation("local", "receipt")
async def read_workspace_candidate_receipt(
    workspace_id: CanonicalWorkspaceId, operation: WorkspacePluginApplyIdentity, request: Request,
) -> APIResponse[WorkspacePluginApplyReceipt]:
    registry = request.app.state.registry
    if operation.binding.workspace_id != workspace_id:
        raise HTTPException(409, "候选回执工作区归属不一致")
    try:
        target = registry.resolve((registry.gateway_id, workspace_id))
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    if target.connection_kind != "local":
        raise HTTPException(409, "候选回执必须属于原生工作区")
    result = request.app.state.workspace_plugin_bindings.candidate_receipt(operation)
    if result is None:
        raise HTTPException(404, "原插件候选的准备结果待核实")
    return APIResponse(data=result, request_id=get_request_id(request))


def plugin_owner(request: Request) -> GatewayPluginRuntime:
    return request.app.state.service_plugins


async def relay(request: Request, target: PluginTarget, auth: GatewayAuthContext) -> httpx.Response | None:
    try:
        with ExitStack() as references:
            route = await management_gateway_route(
                references,
                request,
                gateway_id=target.gateway_id,
                gateway_connection_id=target.gateway_connection_id,
                auth=auth,
            )
            if route is None:
                return None
            body = await request.json()
            body.pop("gateway_connection_id", None)
            async with asyncio.timeout(60 if isinstance(target, RestartPluginRequest) else None):
                async with route.response_budget():
                    response = await request.app.state.http_client.post(route.base_url + request.url.path,
                        json=body, headers=route.headers, **({"timeout": None} if isinstance(target, RestartPluginRequest) else {}))
            check_management_route(request, route)
            return response
    except TimeoutError as error:
        raise HTTPException(504, "远端插件操作等待到期，结果未知，请按原目标核实") from error
    except LookupError as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error


def relay_http_error(response: httpx.Response, *, gateway_id: str, request_id: str) -> HTTPException:
    try:
        body = response.json()
    except ValueError:
        body = None
    detail = body.get("detail") if isinstance(body, dict) else None
    if detail is None:
        raw_body = response.text.strip()
        detail = (f"远端 Gateway {gateway_id} 返回 HTTP {response.status_code}，原始错误响应：{raw_body}"
            if raw_body else f"远端 Gateway {gateway_id} 返回 HTTP {response.status_code}，错误响应为空")
    upstream_request_id = response.headers.get("X-Request-ID")
    if upstream_request_id != request_id:
        detail = (f"远端 Gateway {gateway_id} 的错误响应 request_id 不匹配（本地 {request_id}，"
            f"远端 {upstream_request_id or '未提供'}）；原错误：{detail}")
    context = response.headers.get(HTTP_FAILURE_HEADER)
    return HTTPException(status_code=response.status_code, detail=detail,
                         headers={HTTP_FAILURE_HEADER: context} if context is not None else None)


@router.post("/api/gateway/service-plugins/private-inputs", response_model=APIResponse[PluginPrivateInputReference])
@http_operation("gateway", "write")
async def write_gateway_private_input(payload: PluginPrivateInputWriteRequest, request: Request, response: Response,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    owner: Annotated[GatewayPluginRuntime, Depends(plugin_owner)],
) -> APIResponse[PluginPrivateInputReference]:
    remote = await relay(request, payload, auth)
    if remote is not None:
        if remote.is_error:
            raise relay_http_error(remote, gateway_id=payload.gateway_id, request_id=get_request_id(request))
        response.headers["Cache-Control"] = "no-store"
        return APIResponse[PluginPrivateInputReference].model_validate_json(remote.content)
    if payload.gateway_id != owner.gateway_id or payload.workspace_id is not None:
        raise HTTPException(409, "Gateway 私有输入必须属于当前原生配置 owner")
    try:
        document = request.app.state.gateway_config_reload.get_source_document(source_key=payload.source_key)
        if not document.writable:
            raise ValueError("插件私有参数所选配置来源只读")
        binding = PluginBinding(package_id=payload.package_id, plugin_id=payload.plugin_id,
            package_version=payload.package_version, enabled=False)
        schema = owner.declaration(binding).contributes.configuration
        values = plugin_parameters(document.source_effective).get(payload.package_id, {}).get(payload.plugin_id, {})
        validate_private_input(schema, values, payload.parameter_pointer, payload.value.get_secret_value())
        reference = await run_sync_shielded(lambda: owner.private_inputs.write(package_id=payload.package_id,
            source_key=payload.source_key, package_version=payload.package_version,
            plugin_id=payload.plugin_id, parameter_pointer=payload.parameter_pointer, value=payload.value))
    except (ValueError, LookupError, FileNotFoundError) as error:
        raise HTTPException(409, str(error)) from error
    response.headers["Cache-Control"] = "no-store"
    return APIResponse(data=reference, request_id=get_request_id(request))


@router.post("/api/gateway/service-plugins/configuration-schemas")
@http_operation("gateway", "read")
async def configuration_schemas(payload: PluginConfigurationSchemasRequest, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    owner: Annotated[GatewayPluginRuntime, Depends(plugin_owner)],
) -> APIResponse[PluginConfigurationSchemasDTO]:
    response = await relay(request, payload, auth)
    if response is not None:
        if response.is_error:
            raise relay_http_error(response, gateway_id=payload.gateway_id, request_id=get_request_id(request))
        return APIResponse[PluginConfigurationSchemasDTO].model_validate_json(response.content)
    _configuration_schema_access(payload, request, auth)
    return APIResponse(data=await _configuration_schema_snapshot(payload, request, auth, owner),
                       request_id=get_request_id(request))


def _configuration_schema_access(payload: PluginConfigurationSchemasRequest, request: Request,
                                 auth: GatewayAuthContext) -> None:
    if payload.workspace_id is not None:
        try:
            target = request.app.state.registry.resolve((payload.gateway_id, payload.workspace_id))
        except LookupError as error:
            raise HTTPException(409, "配置 schema 所属工作区未登记在当前 Gateway") from error
        if target.connection_kind != "local":
            raise HTTPException(409, "配置 schema 必须由工作区所属的原生 Gateway 提供")


def _installed_schemas(owner: GatewayPluginRuntime, workspace_id: str | None) -> list[PluginConfigurationSchemaDTO]:
    scope = "workspace" if workspace_id is not None else "gateway"
    return [PluginConfigurationSchemaDTO(installation_id=package.installation_id,
        package_id=package.manifest.package_id, package_version=package.manifest.version,
        plugin_id=plugin.id, name=plugin.name, instance_scope=plugin.instance_scope,
        configuration_schema=plugin.contributes.configuration)
        for package in owner.packages.inventory() for plugin in package.manifest.plugins
        if plugin.instance_scope == scope and plugin.contributes.configuration is not None]


async def _configuration_schema_snapshot(payload: PluginConfigurationSchemasRequest, request: Request,
                                         auth: GatewayAuthContext, owner: GatewayPluginRuntime,
) -> PluginConfigurationSchemasDTO:
    plugins = await asyncio.to_thread(_installed_schemas, owner, payload.workspace_id)
    _configuration_schema_access(payload, request, auth)
    return PluginConfigurationSchemasDTO(gateway_id=owner.gateway_id,
        workspace_id=payload.workspace_id, plugins=plugins)


@router.post("/api/gateway/service-plugins/configuration-schemas/fields")
@http_operation("gateway", "read", reread=True)
async def configuration_fields(payload: PluginConfigurationFieldsRequest, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    owner: Annotated[GatewayPluginRuntime, Depends(plugin_owner)],
) -> APIResponse[ConfigFieldPageDTO]:
    response = await relay(request, payload, auth)
    if response is not None:
        if response.is_error:
            raise relay_http_error(response, gateway_id=payload.gateway_id, request_id=get_request_id(request))
        return APIResponse[ConfigFieldPageDTO].model_validate_json(response.content)
    _configuration_schema_access(payload, request, auth)

    def search() -> ConfigFieldPageDTO:
        installations = {}
        fields = []
        for plugin in _installed_schemas(owner, payload.workspace_id):
            identity = (plugin.package_id, plugin.package_version, plugin.plugin_id)
            installations[identity] = plugin.installation_id
            for field, node in declared_fields(plugin.configuration_schema).items():
                fields.append(((*identity, *parts("/" + field)), node))
        page = match_fields(fields, payload.query, offset=payload.offset, limit=payload.limit, writable=False)
        return ConfigFieldPageDTO(gateway_id=owner.gateway_id, workspace_id=payload.workspace_id,
            source_key="installed_plugins", revision=config_revision({"/".join(k): v for k, v in installations.items()}),
            items=[ConfigFieldMatchDTO(**item, installation_id=installations[plugin_identity(item["id"])])
                   for item in page["items"]], next_offset=page["next_offset"])

    result = await asyncio.to_thread(search)
    _configuration_schema_access(payload, request, auth)
    return APIResponse(data=result, request_id=get_request_id(request))


@router.post("/api/gateway/service-plugins/configuration-schemas/events", response_class=StreamingResponse,
    responses=event_responses("目标安装域的完整配置声明快照", {"snapshot": PluginConfigurationSchemasDTO}))
@http_operation("gateway", "subscribe")
async def configuration_schema_events(payload: PluginConfigurationSchemasRequest, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    owner: Annotated[GatewayPluginRuntime, Depends(plugin_owner)],
) -> StreamingResponse:
    return await _installed_package_events(payload, request, auth, owner)


@router.post("/api/gateway/service-plugins/inventory/events", response_class=StreamingResponse,
    responses=event_responses("目标安装域的完整插件库存", {"snapshot": PluginInventoryResultDTO}))
@http_operation("gateway", "subscribe")
async def inventory_events(payload: PluginTarget, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    owner: Annotated[GatewayPluginRuntime, Depends(plugin_owner)],
) -> StreamingResponse:
    return await _installed_package_events(payload, request, auth, owner)


async def _installed_package_events(payload: PluginConfigurationSchemasRequest | PluginTarget,
    request: Request, auth: GatewayAuthContext, owner: GatewayPluginRuntime,
) -> StreamingResponse:
    def check_access() -> None:
        if isinstance(payload, PluginConfigurationSchemasRequest):
            _configuration_schema_access(payload, request, auth)

    references = ExitStack()
    body: UpstreamResponseBody | None = None
    handed_off = False
    try:
        remote = await plugin_gateway_route(references, request, payload, auth)
        if remote is None:
            check_access()
            stopped, changed = asyncio.Event(), asyncio.Event()
            loop = asyncio.get_running_loop()

            def installed() -> None:
                loop.call_soon_threadsafe(changed.set)

            def registered() -> None:
                try:
                    check_access()
                except (HTTPException, LookupError):
                    loop.call_soon_threadsafe(stopped.set)

            owner.packages.add_change_observer(installed)
            references.callback(owner.packages.remove_change_observer, installed)
            registry = request.app.state.registry
            registry.add_commit_observer(registered)
            references.callback(registry.remove_commit_observer, registered)

            async def frames() -> AsyncIterator[str]:
                while not stopped.is_set():
                    # 先清唤醒再读原库存，读取期间提交的发布不会丢失。
                    changed.clear()
                    snapshot = (await _configuration_schema_snapshot(payload, request, auth, owner)
                                if isinstance(payload, PluginConfigurationSchemasRequest)
                                else await _inventory_snapshot(request, auth, owner))
                    if stopped.is_set():
                        return
                    yield encode_event('snapshot', snapshot)
                    await changed.wait()

            source = stream_events_with_heartbeat(frames(), heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS,
                                               close_source_on_exit=True)
        else:
            client = request.app.state.streaming_http_client
            upstream = client.build_request("POST", remote.url, headers={**remote.headers, "Accept-Encoding": "identity"},
                json=payload.model_dump(mode="json", exclude={"gateway_connection_id"}), timeout=None)
            response = await send_upstream_request(client, upstream,
                response_headers_timeout_seconds=UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS)
            body = UpstreamResponseBody(response)
            response = await budgeted_realtime_response(response)
            if not response.is_success:
                raise relay_http_error(response, gateway_id=payload.gateway_id, request_id=get_request_id(request))
            if (response.headers.get("X-Request-ID") != get_request_id(request)
                or response.headers.get("content-type", "").split(";", 1)[0] != "application/x-ndjson"):
                raise ValueError("插件安装事件的请求身份或协议不符")
            source, stopped = forward_realtime_body(body), remote.stopped
        result = plugin_events_response(source, stopped=stopped,
            close=references.close, body=body)
        handed_off = True
        return result
    except LookupError as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    finally:
        if not handed_off:
            try:
                if body is not None:
                    await body.aclose()
            finally:
                references.close()


@router.post("/api/gateway/service-plugins/presentation-image", response_class=Response)
@http_operation("gateway", "read")
async def presentation_image(payload: PluginPresentationImageRequest, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    owner: Annotated[GatewayPluginRuntime, Depends(plugin_owner)],
) -> Response:
    response = await relay(request, payload, auth)
    if response is not None:
        if response.is_error:
            raise relay_http_error(response, gateway_id=payload.gateway_id, request_id=get_request_id(request))
        content, media_type = response.content, response.headers["content-type"]
        if media_type not in {"image/png", "image/webp", "image/jpeg", "image/gif"}:
            raise HTTPException(502, "目标 Gateway 返回的插件图片格式不受支持")
    else:
        try:
            content, media_type = await asyncio.to_thread(owner.packages.presentation_image, payload)
        except FileNotFoundError as error:
            raise HTTPException(404, str(error)) from error
        except (OSError, ValueError) as error:
            raise HTTPException(409, str(error)) from error
    return Response(content, media_type=media_type, headers={"X-Content-Type-Options": "nosniff"})


@router.post("/api/gateway/service-plugins/inventory")
@http_operation("gateway", "read")
async def inventory(payload: PluginInventoryRequest, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    owner: Annotated[GatewayPluginRuntime, Depends(plugin_owner)],
) -> APIResponse[PluginInventoryResultDTO]:
    response = await relay(request, payload, auth)
    if response is not None:
        if response.is_error:
            raise relay_http_error(response, gateway_id=payload.gateway_id, request_id=get_request_id(request))
        return APIResponse[PluginInventoryResultDTO].model_validate(response.json())
    data = await _inventory_snapshot(request, auth, owner, compatible_only=payload.compatible_only)
    return APIResponse[PluginInventoryResultDTO](data=data, request_id=get_request_id(request))


async def _inventory_snapshot(request: Request, auth: GatewayAuthContext,
    owner: GatewayPluginRuntime, *, compatible_only: bool = False,
) -> PluginInventoryResultDTO:
    packages = await asyncio.to_thread(owner.packages.inventory, compatible_only=compatible_only)
    retention = request.app.state.plugin_package_retention
    data = PluginInventoryResultDTO(gateway_id=owner.gateway_id, packages=[InstalledPluginPackageDTO.model_validate({
        **package.model_dump(), "installation_id": package.installation_id,
        "bundled_state": retention.bundled_state(package),
    }) for package in packages],
        runtime_catalog=await asyncio.to_thread(owner.packages.runtime_catalog),
        sources=source_status(request.app.state.gateway_config_reload.config.payload))
    return data


@router.post("/api/gateway/service-plugins/install")
@http_operation("gateway", "write")
async def install(payload: InstallPluginRequest, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    owner: Annotated[GatewayPluginRuntime, Depends(plugin_owner)],
) -> APIResponse[PluginInstallOperationDTO]:
    if payload.shared and (auth.kind != "local" or payload.gateway_id != owner.gateway_id):
        raise HTTPException(403, "共享安装须在目标 Gateway 直接选择已授权的来源连接，禁止第三端中继")
    # 原生路径是明确目标机器参数；联邦调用不能借本跳路径安装。
    response = await relay(request, payload, auth)
    if response is not None:
        if response.is_error:
            raise relay_http_error(response, gateway_id=payload.gateway_id, request_id=get_request_id(request))
        return APIResponse[PluginInstallOperationDTO].model_validate(response.json())
    if payload.path and auth.kind != "local":
        raise HTTPException(422, "远端安装必须选择自有来源制品，不接受远端原生路径安装")
    if payload.path and not Path(payload.path).is_absolute():
        raise HTTPException(422, "本地包入口必须是目标机器的明确绝对路径")
    try:
        selection = payload.shared
        operation = await request.app.state.plugin_installations.start(payload,
            shared_stream=(lambda: _shared_archive_stream(request, auth, selection)) if selection else None)
    except httpx.HTTPError as error:
        raise HTTPException(502, "插件来源目录暂不可用，安装未提交") from error
    except (ValueError, FileNotFoundError, zipfile.BadZipFile) as error:
        raise HTTPException(422, str(error)) from error
    except RuntimeError as error:
        raise HTTPException(409, str(error)) from error
    return APIResponse(data=operation, request_id=get_request_id(request))


@router.post("/api/gateway/service-plugins/install-operation")
@http_operation("gateway", "receipt")
async def installation_operation(payload: PluginInstallOperationRequest, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
) -> APIResponse[PluginInstallOperationDTO]:
    response = await relay(request, payload, auth)
    if response is not None:
        if response.is_error:
            raise relay_http_error(response, gateway_id=payload.gateway_id, request_id=get_request_id(request))
        return APIResponse[PluginInstallOperationDTO].model_validate_json(response.content)
    try:
        operation = request.app.state.plugin_installations.get(payload.operation_id)
    except KeyError as error:
        raise HTTPException(404, str(error)) from error
    return APIResponse(data=operation, request_id=get_request_id(request))


@router.post("/api/gateway/service-plugins/cancel-install")
@http_operation("gateway", "write")
async def cancel_installation(payload: PluginInstallOperationRequest, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
) -> APIResponse[PluginInstallOperationDTO]:
    response = await relay(request, payload, auth)
    if response is not None:
        if response.is_error:
            raise relay_http_error(response, gateway_id=payload.gateway_id, request_id=get_request_id(request))
        return APIResponse[PluginInstallOperationDTO].model_validate_json(response.content)
    try:
        operation = request.app.state.plugin_installations.cancel(payload.operation_id)
    except KeyError as error:
        raise HTTPException(404, str(error)) from error
    return APIResponse(data=operation, request_id=get_request_id(request))


@router.post("/api/gateway/service-plugins/source-catalog")
@http_operation("gateway", "read")
async def source_catalog(payload: PluginSourceCatalogRequest, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
) -> APIResponse[PluginSourceCatalogDTO]:
    response = await relay(request, payload, auth)
    if response is not None:
        if response.is_error:
            raise relay_http_error(response, gateway_id=payload.gateway_id, request_id=get_request_id(request))
        return APIResponse[PluginSourceCatalogDTO].model_validate_json(response.content)
    try:
        source = enabled_source(request.app.state.gateway_config_reload.config.payload, payload.source_id)
        catalog = await read_catalog(request.app.state.external_http_client,
            gateway_id=request.app.state.registry.gateway_id, source=source, request=payload)
        if payload.compatible_only:
            compatible = await asyncio.to_thread(lambda: [
                item for item in catalog.items if compatible_package_target(item.target)])
            catalog = catalog.model_copy(update={"items": compatible})
        if enabled_source(request.app.state.gateway_config_reload.config.payload, payload.source_id) != source:
            raise HTTPException(409, "插件来源已变化，请重新查询目录")
    except (ValueError, LookupError) as error:
        raise HTTPException(422, str(error)) from error
    except httpx.HTTPError as error:
        detail = (f"HTTP {error.response.status_code}" if isinstance(error, httpx.HTTPStatusError)
            else type(error).__name__)
        raise HTTPException(502, f"插件来源目录请求失败: {detail}") from error
    return APIResponse(data=catalog, request_id=get_request_id(request))


@router.post("/api/gateway/service-plugins/cleanup-bundled")
@http_operation("gateway", "write")
async def cleanup_bundled(payload: PluginCleanupRequest, request: Request,
                          auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
                          ) -> APIResponse[PluginCleanupResult]:
    response = await relay(request, payload, auth)
    if response is not None:
        if response.is_error:
            raise relay_http_error(response, gateway_id=payload.gateway_id, request_id=get_request_id(request))
        return APIResponse[PluginCleanupResult].model_validate(response.json())

    def check_access() -> None:
        try:
            current = verify_gateway_access(request.headers.get("X-Local-Token"),
                                            request.headers.get("X-Backyard-Federation-Token"))
        except HTTPException as error:
            raise HTTPException(403, "插件清理期间原授权已失效，请重新预览") from error
        if current != auth or request.app.state.registry.gateway_id != payload.gateway_id:
            raise HTTPException(403, "插件清理期间原授权或目标已变化，请重新预览")

    entries = await request.app.state.plugin_package_retention.collect(
        confirmed=payload.confirmed, check_access=check_access,
    )
    return APIResponse(data=PluginCleanupResult(entries=entries), request_id=get_request_id(request))


@router.post("/api/gateway/service-plugins/uninstall")
@http_operation("gateway", "write")
async def uninstall(payload: PluginUninstallRequest, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
) -> APIResponse[PluginUninstallResultDTO]:
    response = await relay(request, payload, auth)
    if response is not None:
        if response.is_error:
            raise relay_http_error(response, gateway_id=payload.gateway_id, request_id=get_request_id(request))
        return APIResponse[PluginUninstallResultDTO].model_validate(response.json())
    retention: BundledPackageRetention = request.app.state.plugin_package_retention
    try:
        await retention.uninstall(payload.package_id, payload.package_version,
                                  installation_id=payload.installation_id)
    except (ValueError, RuntimeError, LookupError, FileNotFoundError, httpx.HTTPError) as error:
        raise HTTPException(409, str(error)) from error
    data = PluginUninstallResultDTO(gateway_id=payload.gateway_id, operation_id=payload.operation_id,
        package_id=payload.package_id, package_version=payload.package_version, uninstalled=True)
    return APIResponse[PluginUninstallResultDTO](data=data, request_id=get_request_id(request))


@router.post("/api/gateway/service-plugins/uninstall/preflight")
@http_operation("gateway", "read")
async def preflight_uninstall(payload: PluginUninstallRequest, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
) -> APIResponse[None]:
    response = await relay(request, payload, auth)
    if response is not None:
        if response.is_error:
            raise relay_http_error(response, gateway_id=payload.gateway_id, request_id=get_request_id(request))
        return APIResponse[None].model_validate(response.json())
    try:
        await request.app.state.plugin_package_retention.preflight_uninstall(
            payload.package_id, payload.package_version, installation_id=payload.installation_id,
        )
    except (ValueError, RuntimeError, LookupError, FileNotFoundError, httpx.HTTPError) as error:
        raise HTTPException(409, str(error)) from error
    return APIResponse[None](data=None, request_id=get_request_id(request))


def _plugin_runtime_status_snapshot(request: Request, owner: GatewayPluginRuntime) -> PluginRuntimeStatusDTO:
    bindings = request.app.state.workspace_plugin_bindings
    return PluginRuntimeStatusDTO.model_validate({"plugins": [slot.describe() for slot in owner.slots.values()]
        + [slot.model_dump(mode="json") for slot in bindings.host_plugin_statuses()],
        "configured_bindings": [binding.model_dump(mode="json") for binding in gateway_plugin_bindings(
            request.app.state.gateway_config_reload.config.payload)]
            + [binding.model_dump(mode="json") for binding in bindings.configured_bindings()],
        "workspace_configurations": [state.model_dump(mode="json")
            for state in request.app.state.workspace_plugin_bindings.states.values()]})


@router.post("/api/gateway/service-plugins/status/events", response_class=StreamingResponse,
    responses=event_responses("目标 Gateway 的完整插件运行状态快照", {"snapshot": PluginRuntimeStatusDTO}))
@http_operation("gateway", "subscribe")
async def runtime_status_events(payload: PluginTarget, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    owner: Annotated[GatewayPluginRuntime, Depends(plugin_owner)],
) -> StreamingResponse:
    references = ExitStack()
    body: UpstreamResponseBody | None = None
    handed_off = False
    try:
        remote = await plugin_gateway_route(references, request, payload, auth)
        if remote is None:
            stopped = asyncio.Event()

            async def frames() -> AsyncIterator[str]:
                while not stopped.is_set():
                    changed = owner.changed
                    snapshot = _plugin_runtime_status_snapshot(request, owner)
                    yield encode_event('snapshot', snapshot)
                    await changed.wait()

            source = stream_events_with_heartbeat(frames(), heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS,
                close_source_on_exit=True)
        else:
            client = request.app.state.streaming_http_client
            upstream = client.build_request("POST", remote.url, headers={**remote.headers, "Accept-Encoding": "identity"},
                json=payload.model_dump(mode="json", exclude={"gateway_connection_id"}), timeout=None)
            response = await send_upstream_request(client, upstream,
                response_headers_timeout_seconds=UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS)
            body = UpstreamResponseBody(response)
            response = await budgeted_realtime_response(response)
            if not response.is_success:
                raise relay_http_error(response, gateway_id=payload.gateway_id, request_id=get_request_id(request))
            if (response.headers.get("X-Request-ID") != get_request_id(request)
                or response.headers.get("content-type", "").split(";", 1)[0] != "application/x-ndjson"):
                raise ValueError("插件运行状态流的请求身份或协议不符")
            source, stopped = forward_realtime_body(body), remote.stopped
        result = plugin_events_response(source, stopped=stopped,
            close=references.close, body=body)
        handed_off = True
        return result
    except LookupError as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    finally:
        if not handed_off:
            try:
                if body is not None:
                    await body.aclose()
            finally:
                references.close()


@router.post("/api/gateway/service-plugins/status")
@http_operation("gateway", "read")
async def status(payload: PluginTarget, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    owner: Annotated[GatewayPluginRuntime, Depends(plugin_owner)],
) -> APIResponse[PluginRuntimeStatusDTO]:
    response = await relay(request, payload, auth)
    if response is not None:
        if response.is_error:
            raise relay_http_error(response, gateway_id=payload.gateway_id, request_id=get_request_id(request))
        return APIResponse[PluginRuntimeStatusDTO].model_validate(response.json())
    data = _plugin_runtime_status_snapshot(request, owner)
    return APIResponse[PluginRuntimeStatusDTO](data=data, request_id=get_request_id(request))


@router.get("/api/gateway/service-plugins/debugger-contributions", include_in_schema=False)
@http_operation("gateway", "read")
async def debugger_contributions(
    workspace_id: CanonicalWorkspaceId,
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    owner: Annotated[GatewayPluginRuntime, Depends(plugin_owner)],
) -> APIResponse[dict[str, object]]:
    """读取本机 Workspace 当前 ready 的 Debug 插件声明，不走管理状态接口。"""

    verify_local_control_request(request)
    if auth.kind != "local":
        raise HTTPException(403, "调试器发现只接受本机 Workspace Backend")
    if request.headers.get("X-Backyard-Workspace-Id") != workspace_id:
        raise HTTPException(403, "调试器发现的 Workspace 身份不匹配")
    gateway_id = request.app.state.registry.gateway_id
    if parse_target_gateway_id(request.headers.get(TARGET_GATEWAY_ID_HEADER)) != gateway_id:
        raise HTTPException(409, "调试器发现必须指向当前原生 Gateway")
    try:
        target = request.app.state.registry.resolve((gateway_id, workspace_id))
    except LookupError as error:
        raise HTTPException(409, "调试器发现的 Workspace 未登记在当前 Gateway") from error
    if target.connection_kind != "local":
        raise HTTPException(409, "调试器发现只支持当前 Gateway 的原生 Workspace")

    data = {"gateway_id": gateway_id, "workspace_id": workspace_id,
            "debuggers": owner.debugger_contributions(workspace_id)}
    return APIResponse[dict[str, object]](data=data, request_id=get_request_id(request))


@router.post("/api/gateway/service-plugins/restart")
@http_operation("gateway", "write")
async def restart(payload: RestartPluginRequest, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    owner: Annotated[GatewayPluginRuntime, Depends(plugin_owner)],
) -> APIResponse[PluginSlotStatusDTO]:
    response = await relay(request, payload, auth)
    if response is not None:
        if response.is_error:
            raise relay_http_error(response, gateway_id=payload.gateway_id, request_id=get_request_id(request))
        forwarded = APIResponse[PluginSlotStatusDTO].model_validate(response.json())
        if forwarded.data is None:
            raise HTTPException(502, "远端插件重启缺少实例回执")
        _verify_restart_receipt(payload, forwarded.data)
        return forwarded
    if is_workspace_host_plugin(payload.package_id, payload.plugin_id):
        if payload.expected_attempt_id is None:
            raise HTTPException(409, "Workspace 插件恢复必须指定失败尝试身份")
        try:
            async with asyncio.timeout(60):
                status = await request.app.state.workspace_plugin_bindings.recover_host_plugin(payload, get_request_id(request))
        except TimeoutError as error:
            raise HTTPException(504, "Workspace 插件恢复等待到期，结果未知，请按原目标核实") from error
        except (ValueError, LookupError) as error:
            raise HTTPException(409, str(error)) from error
        except httpx.HTTPError as error:
            raise HTTPException(503, "当前 Workspace 插件 owner 不可达") from error
        status = status.model_copy(update={"operation_id": payload.operation_id})
        _verify_restart_receipt(payload, status)
        return APIResponse(data=status, request_id=get_request_id(request))
    binding = PluginBinding(package_id=payload.package_id, plugin_id=payload.plugin_id,
        package_version=payload.package_version, enabled=True, workspace_id=payload.workspace_id)
    try:
        if payload.workspace_id is not None:
            async with request.app.state.registry.backend_topology_lock:
                coordinator = request.app.state.workspace_plugin_bindings
                target = request.app.state.registry.resolve((payload.gateway_id, payload.workspace_id))
                slot = owner.slots.get(owner.key(binding))
                if slot is None or payload.revision != slot.revision or not slot.binding.same_execution(binding):
                    raise ValueError("插件实例 revision 已变化，拒绝重启")
                snapshot = await coordinator.read(target)
                key = (binding.package_id, binding.plugin_id, binding.workspace_id)
                current_binding = next((item for item in snapshot.bindings if (
                    item.package_id, item.plugin_id, item.workspace_id,
                ) == key), None)
                if (current_binding is None or not current_binding.enabled
                        or (current_binding.package_id, current_binding.plugin_id,
                            current_binding.package_version, current_binding.workspace_id)
                        != (binding.package_id, binding.plugin_id, binding.package_version, binding.workspace_id)):
                    raise ValueError("插件实例 revision 已变化或 Workspace 原配置绑定已停用，拒绝重启")
            async def verify_workspace() -> None:
                current = request.app.state.registry.resolve(target.key)
                latest = await coordinator.read(current)
                if (latest.backend_id, latest.backend_generation, latest.revision) != (
                        snapshot.backend_id, snapshot.backend_generation, snapshot.revision):
                    raise ValueError("Workspace 原配置或 Backend 已变化，未启动替换实例")

            result = await owner.apply_binding(current_binding, revision=snapshot.revision, restart=payload,
                parameters=snapshot.parameters.get(binding.package_id, {}).get(binding.plugin_id, {}),
                verify_restart=verify_workspace)
            status = PluginSlotStatusDTO.model_validate(result)
            _verify_restart_receipt(payload, status)
            return APIResponse(data=status, request_id=get_request_id(request))
        async with request.app.state.gateway_config_reload.mutation_guard():
            config = request.app.state.gateway_config_reload.config
            slot = owner.slots.get(owner.key(binding))
            current_bindings = gateway_plugin_bindings(config.payload)
            current_binding = next((item for item in current_bindings if (
                item.package_id, item.plugin_id, item.workspace_id,
            ) == (binding.package_id, binding.plugin_id, binding.workspace_id)), None)
            if (slot is None or slot.revision != payload.revision or not slot.binding.same_execution(binding)
                    or current_binding is None or not current_binding.same_execution(binding)):
                raise ValueError("原配置绑定已停用或版本／revision 已变化，拒绝重启")
        async def verify_gateway() -> None:
            if request.app.state.gateway_config_reload.config.revision != config.revision:
                raise ValueError("Gateway 原配置已变化，未启动替换实例")

        result = await owner.apply_binding(current_binding, revision=config.revision, restart=payload,
            parameters=plugin_parameters(config.payload).get(binding.package_id, {}).get(binding.plugin_id, {}),
            verify_restart=verify_gateway)
    except (ValueError, LookupError, FileNotFoundError) as error:
        raise HTTPException(409, str(error)) from error
    data = PluginSlotStatusDTO.model_validate(result)
    _verify_restart_receipt(payload, data)
    return APIResponse[PluginSlotStatusDTO](data=data, request_id=get_request_id(request))


def _verify_restart_receipt(payload: RestartPluginRequest, status: PluginSlotStatusDTO) -> None:
    if (status.gateway_id != payload.gateway_id or status.binding.package_id != payload.package_id
            or status.binding.package_version != payload.package_version or status.binding.plugin_id != payload.plugin_id
            or status.binding.workspace_id != payload.workspace_id or status.operation_id != payload.operation_id):
        raise HTTPException(502, "插件重启回执与原操作或目标不符")
    if status.state == "ready":
        if payload.expected_instance_id is not None:
            if status.instance is None or status.instance.instance_id == payload.expected_instance_id:
                raise HTTPException(502, "插件重启回执未证明实例已替换")
        elif status.attempt_id == payload.expected_attempt_id or status.workspace_attempt_id == payload.expected_attempt_id:
            raise HTTPException(502, "插件恢复回执仍指向失败尝试")


def _recipient(auth: GatewayAuthContext, gateway_id: str) -> str:
    if auth.kind == "local":
        return gateway_id
    if not auth.peer_gateway_id:
        raise HTTPException(403, "共享读取需要已认证的接收 Gateway 身份")
    return auth.peer_gateway_id


@router.post("/api/gateway/service-plugins/shared-catalog")
@http_operation("gateway", "read")
async def shared_catalog(payload: PluginShareCatalogRequest, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    owner: Annotated[GatewayPluginRuntime, Depends(plugin_owner)],
) -> APIResponse[PluginShareCatalogDTO]:
    remote = await relay(request, payload, auth)
    request_id = get_request_id(request)
    if remote is not None:
        if remote.is_error:
            raise relay_http_error(remote, gateway_id=payload.gateway_id, request_id=request_id)
        result = APIResponse[PluginShareCatalogDTO].model_validate_json(remote.content)
        page = result.data
        if (result.request_id != request_id or page is None or page.gateway_id != payload.gateway_id
                or page.recipient_gateway_id != owner.gateway_id):
            raise HTTPException(409, "共享目录请求、来源或接收方不匹配")
        def compatible_items() -> list[PluginShareItem]:
            return [item.model_copy(update={"compatible": compatible_package_target(item.target)})
                    for item in page.items]
        page.items[:] = await run_sync_shielded(compatible_items)
        return result
    config = request.app.state.gateway_config_reload
    snapshot = config.config
    page = await run_sync_shielded(share_catalog, owner.packages, snapshot.payload,
        owner.gateway_id, _recipient(auth, owner.gateway_id), payload.cursor or 0)
    if snapshot is not config.config:
        raise HTTPException(409, "共享配置已变化，请刷新目录")
    return APIResponse(data=page, request_id=request_id)


@router.post("/api/gateway/service-plugins/shared-template")
@http_operation("gateway", "read")
async def read_shared_template(payload: PluginShareSelection, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    owner: Annotated[GatewayPluginRuntime, Depends(plugin_owner)],
) -> APIResponse[PluginShareTemplateDTO]:
    remote = await relay(request, payload, auth)
    request_id = get_request_id(request)
    if remote is not None:
        if remote.is_error:
            raise relay_http_error(remote, gateway_id=payload.gateway_id, request_id=request_id)
        result = APIResponse[PluginShareTemplateDTO].model_validate_json(remote.content)
        data = result.data
        if (result.request_id != request_id or data is None or data.gateway_id != payload.gateway_id
                or data.recipient_gateway_id != owner.gateway_id or data.item != payload.item
                or not data.template.shareable or data.template.id != payload.item.template_id):
            raise HTTPException(409, "共享模板来源、接收方或声明不匹配")
        return result
    recipient = _recipient(auth, owner.gateway_id)
    config = request.app.state.gateway_config_reload
    try:
        require_grant(config.config.payload, recipient, payload.item)
        template = await run_sync_shielded(shared_template, owner.packages, payload.item)
        require_grant(config.config.payload, recipient, payload.item)
    except (PermissionError, FileNotFoundError, ValueError) as error:
        raise HTTPException(403, "模板未授权、已变化或不可分享") from error
    return APIResponse(data=PluginShareTemplateDTO(gateway_id=owner.gateway_id,
        recipient_gateway_id=recipient, item=payload.item, template=template), request_id=request_id)


@router.post("/api/gateway/service-plugins/shared-archive")
@http_operation("gateway", "write")
async def export_shared_archive(payload: PluginShareSelection, request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    owner: Annotated[GatewayPluginRuntime, Depends(plugin_owner)],
) -> StreamingResponse:
    if payload.gateway_id != owner.gateway_id or payload.gateway_connection_id or payload.item.template_id:
        raise HTTPException(403, "只能从原生 Gateway 下载所选完整制品")
    recipient = _recipient(auth, owner.gateway_id)
    config = request.app.state.gateway_config_reload
    item = payload.item
    try:
        grant = require_grant(config.config.payload, recipient, item)
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    directory = TemporaryDirectory(dir=owner.packages.root, prefix=".share-")
    copy = Path(directory.name) / "archive.zip"
    try:
        await run_sync_shielded(prepare_export, owner.packages, grant, item, copy)
        snapshot = config.config
        require_grant(snapshot.payload, recipient, item)
        length = copy.stat().st_size
    except BaseException as error:
        directory.cleanup()
        if isinstance(error, (ValueError, OSError, zipfile.BadZipFile, KeyError)):
            raise HTTPException(409, "共享已撤销、原件不可用、禁止再分发或制品校验失败") from error
        raise

    async def stream() -> AsyncIterator[bytes]:
        nonlocal snapshot
        try:
            with copy.open("rb") as source:
                while chunk := await run_sync_shielded(source.read, 256 * 1024):
                    if snapshot is not config.config:
                        snapshot = config.config
                        require_grant(snapshot.payload, recipient, item)
                    yield chunk
        finally:
            directory.cleanup()

    return StreamingResponse(stream(), media_type="application/zip", headers={
        "Cache-Control": "no-store", "Content-Length": str(length),
        "Content-Disposition": f'attachment; filename="{item.package_id}-{item.package_version}.zip"',
    })


async def _shared_archive_stream(request: Request, auth: GatewayAuthContext,
                                 selection: PluginShareSelection) -> AsyncGenerator[bytes]:
    with ExitStack() as references:
        route = await management_gateway_route(
            references,
            request,
            gateway_id=selection.gateway_id,
            gateway_connection_id=selection.gateway_connection_id,
            auth=auth,
            streaming=True,
        )
        if route is None:
            raise ValueError("共享来源必须是另一 Gateway")
        client = request.app.state.streaming_http_client
        async with client.stream("POST", route.base_url + "/api/gateway/service-plugins/shared-archive",
                headers=route.headers, json=selection.model_dump(mode="json", exclude={"gateway_connection_id"}),
                timeout=UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS, follow_redirects=False) as response:
            if (response.status_code != 200 or response.headers.get("content-type") != "application/zip"
                    or response.headers.get("X-Request-ID") != get_request_id(request)):
                raise ValueError(f"来源 Gateway 拒绝共享或完整制品响应不匹配，HTTP {response.status_code}")
            async for chunk in response.aiter_bytes(256 * 1024):
                check_management_route(request, route)
                yield chunk
            check_management_route(request, route)
