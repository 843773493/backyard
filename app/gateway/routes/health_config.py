"""Gateway 健康检查与配置重载路由。"""

from __future__ import annotations

import asyncio
import os
from contextlib import ExitStack, aclosing
from dataclasses import dataclass
from datetime import (
    UTC,
    datetime,
)
from typing import Annotated, Literal
from urllib.parse import quote, urlencode

import httpx
from backyard_plugin_sdk.http import get_request_id
from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
)
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel

from app.core.failures import failure_detail
from app.core.gateway_credentials import get_gateway_local_token
from app.core.logging_layout import get_runtime_log_root
from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.auth import (
    LOCAL_TOKEN_COOKIE_NAME,
    GatewayAuthContext,
    verify_gateway_access,
)
from app.gateway.config import (
    GatewayConfigReloadService,
    load_gateway_config,
)
from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.federation import send_remote_gateway_management
from app.gateway.proxy_upstream import (
    ProxyStreamingResponse,
    UpstreamResponseBody,
    budgeted_realtime_response,
    forward_realtime_body,
    parse_target_gateway_id,
)
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.routes._shared import (
    get_gateway_config_reload_service,
    get_registry,
    require_installation_origin,
)
from app.gateway.routes.workspaces import management_directory
from app.gateway.runtime.development_restart import (
    RESTART_DELAY_MS,
    resolve_development_restart_command,
    start_development_restart,
)
from app.gateway.server.management_routes import management_gateway_route
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.protocol.gateway_http import (
    GATEWAY_READ_DEADLINE_HEADER,
    TARGET_GATEWAY_ID_HEADER,
)
from app.protocol.http_operations import http_operation
from app.schemas.config_nodes import ConfigFieldPageDTO
from app.schemas.gateway.config import (
    GatewayConfigEventDTO,
    GatewayConfigEventsDTO,
    GatewayConfigPendingDiscardRequest,
    GatewayConfigPendingHealthProofRequest,
    GatewayConfigReloadStatusDTO,
    GatewayConfigSourceDocumentDTO,
    GatewayConfigSourceDTO,
    GatewayConfigSourceEditRequest,
    GatewayConfigSourcePreflightDTO,
    GatewayConfigSourcesDTO,
)
from app.schemas.gateway.diagnostics import (
    DevelopmentRuntimeRestartDTO,
    GatewayHealthDTO,
)
from app.schemas.gateway.management_targets import GatewayUserDataStatusDTO
from app.schemas.gateway.ui_settings import GatewayAuxiliaryWindowsDTO
from app.schemas.gateway.user_data import (
    GatewayUserDataFilesDTO,
    GatewayUserDataImportPreviewDTO,
)
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.sse import SseErrorDTO, event_responses
from app.services.infrastructure.config.policy import gateway_config_policy
from app.services.infrastructure.config.setting_fields import search_source_fields
from app.services.infrastructure.config.source_document import (
    source_validation_error_detail,
)
from app.services.infrastructure.config.source_uri import (
    release_inline_config_uri_for_file,
)
from app.services.infrastructure.config.state import (
    ConfigConflictError,
    ConfigEventCursorGoneError,
)

router = APIRouter()


@dataclass(frozen=True, slots=True)
class _GatewayConfigTarget:
    gateway_id: str
    connection_id: str | None


def _gateway_config_target(
    request: Request,
    target_gateway_id: Annotated[str | None, Header(alias=TARGET_GATEWAY_ID_HEADER)] = None,
    gateway_connection_id: str | None = Query(default=None, min_length=1),
) -> _GatewayConfigTarget | None:
    target = parse_target_gateway_id(target_gateway_id)
    if gateway_connection_id is not None and target is None:
        raise HTTPException(status_code=400, detail="gateway_connection_id 必须同时指定稳定目标 Gateway")
    if target is None:
        return None
    if target == request.app.state.gateway_id:
        if gateway_connection_id is not None:
            raise HTTPException(status_code=409, detail="本机 Gateway 目标不能指定远端连接")
        return None
    return _GatewayConfigTarget(gateway_id=target, connection_id=gateway_connection_id)


def _require_native_gateway_config_target(
    target: Annotated[_GatewayConfigTarget | None, Depends(_gateway_config_target)],
) -> None:
    if target is not None:
        raise HTTPException(status_code=409, detail="此配置操作只支持当前原生 Gateway，尚未提供远端 Relay")


async def _relay_gateway_config(
    request: Request,
    *,
    auth: GatewayAuthContext,
    target: _GatewayConfigTarget | None,
    method: Literal["GET", "POST", "PUT"],
    endpoint: str,
    request_id: str,
    response_model: type[BaseModel] = GatewayConfigSourcesDTO,
    source_key: str | None = None,
    stream: bool = False,
) -> Response | None:
    if target is None:
        return None
    if auth.kind != "local":
        raise HTTPException(status_code=403, detail="联邦入站请求不能借本机凭据再次 Relay 到其它 Gateway")
    references = ExitStack()
    response: httpx.Response | None = None
    body: UpstreamResponseBody | None = None
    handed_off = False
    # 准入后沿原登记取得凭据，换代、拒绝或超时均不重放请求。
    try:
        try:
            route = await management_gateway_route(
                references, request, gateway_id=target.gateway_id, gateway_connection_id=target.connection_id, auth=auth
            )
            if route is None:
                raise RuntimeError("远端配置 Relay 不能解析为本机路由")
        except LookupError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except (PermissionError, RuntimeError) as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        path = "/api/gateway/config/" + endpoint
        query = urlencode([(key, value) for key, value in request.query_params.multi_items()
                           if key != "gateway_connection_id"])
        if query:
            path += "?" + query
        async with route.response_budget():
            response = await send_remote_gateway_management(
                gateway_url=route.base_url,
                credential=route.credential,
                read_deadline=route.headers.get(GATEWAY_READ_DEADLINE_HEADER),
                method=method,
                path=path,
                request_id=request_id,
                content=await request.body(),
                content_type=request.headers.get("content-type"),
                target_gateway_id=target.gateway_id,
                sender_gateway_id=get_registry(request).gateway_id,
                last_event_id=request.headers.get("last-event-id") if stream else None,
                stream=stream,
            )
        body = UpstreamResponseBody(response, on_close=references.close)
        if stream:
            response = await budgeted_realtime_response(response)
        headers = {name: response.headers[name] for name in ("content-type", "x-request-id", "cache-control", "x-accel-buffering")
                   if name in response.headers}
        if stream and response.is_success:
            if (response.headers.get("x-request-id") != request_id
                    or response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/x-ndjson"):
                raise HTTPException(status_code=502, detail="远端配置事件流的 request_id 或媒体类型不匹配")
            result = ProxyStreamingResponse(forward_realtime_body(body), media_type="application/x-ndjson",
                headers=headers, stopped=route.stopped, close=body.aclose)
            handed_off = True
            return result
        if response.is_success:
            try:
                envelope = response.json()
                if not isinstance(envelope, dict) or envelope.get("request_id") != request_id:
                    raise ValueError("远端来源响应 request_id 不匹配")
                data = response_model.model_validate(envelope.get("data"))
                if isinstance(data, GatewayUserDataStatusDTO) and data.directory.local_gateway_id != target.gateway_id:
                    raise ValueError("远端用户数据目录不属于配置目标")
                if isinstance(data, (GatewayUserDataFilesDTO, GatewayUserDataImportPreviewDTO)) and data.gateway_id != target.gateway_id:
                    raise ValueError("远端用户数据响应不属于配置目标")
                document = data.document if isinstance(data, GatewayConfigSourcePreflightDTO) else data
                if isinstance(document, (GatewayConfigSourceDocumentDTO, ConfigFieldPageDTO)) and (
                    document.gateway_id, document.source_key
                ) != (target.gateway_id, source_key):
                    raise ValueError("远端来源响应归属不匹配")
            except (TypeError, ValueError) as error:
                raise HTTPException(status_code=502, detail="远端配置成功响应的归属或协议不匹配") from error
        return Response(content=response.content, status_code=response.status_code, headers=headers)
    except (httpx.RequestError, TimeoutError) as error:
        raise HTTPException(status_code=502, detail=failure_detail(
            error, stage="gateway-config-relay",
            label=("远端来源请求传输失败，请用原幂等键查询结果" if source_key is not None
                   else "远端配置请求传输失败，请查询原候选或游标，不自动重放"),
        )) from error
    finally:
        if not handed_off:
            if body is not None:
                await body.aclose()
            else:
                references.close()


def _gateway_config_event_dto(event) -> GatewayConfigEventDTO:
    return GatewayConfigEventDTO(
        event_seq=event.event_seq,
        event_id=event.event_id,
        config_domain=event.config_domain,
        candidate_id=event.candidate_id,
        attempt_id=event.attempt_id,
        apply_id=event.apply_id,
        idempotency_key=event.idempotency_key,
        commit_revision=event.commit_revision,
        active_revision=event.active_revision,
        pending_revision=event.pending_revision,
        source=event.source,
        result=event.result,
        activation_scope=event.activation_scope,
        changed_paths=list(event.changed_paths),
        applied_paths=list(event.applied_paths),
        deferred_paths=list(event.deferred_paths),
        error=event.error,
        occurred_at=event.occurred_at.isoformat(),
    )


@router.get("/api/gateway/health", response_model=APIResponse[GatewayHealthDTO])
@http_operation("local", "read")
async def health(
    request: Request,
    response: Response,
    request_id: Annotated[str, Depends(get_request_id)],
    registry: Annotated[GatewayWorkspaceRegistry, Depends(get_registry)],
):
    startup_ready = getattr(request.app.state, "http_startup_ready", None)
    if isinstance(startup_ready, asyncio.Future):
        await asyncio.shield(startup_ready)
    request.app.state.federation_channel_owner.assert_healthy()
    response.headers["X-Gateway-Runtime-Instance-ID"] = request.app.state.diagnostic_history.instance_id
    return APIResponse(
        data=GatewayHealthDTO(
            gateway_id=request.app.state.gateway_id,
            active_workspace=registry.active_workspace_dto,
            process_id=os.getpid(),
            development_restart_available=(
                resolve_development_restart_command() is not None
            ),
        ),
        request_id=request_id,
    )


@router.post(
    "/api/gateway/runtime/restart-development",
    response_model=APIResponse[DevelopmentRuntimeRestartDTO],
    dependencies=[Depends(_require_native_gateway_config_target)],
)
@http_operation("local", "write")
async def restart_development_runtime(
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    request_id: Annotated[str, Depends(get_request_id)],
):
    if auth.kind != "local":
        raise HTTPException(status_code=403, detail="远程 Gateway 无权重启本机开发服务")
    command = resolve_development_restart_command()
    if command is None:
        raise HTTPException(status_code=409, detail="当前不是可重启的源码开发环境")
    restart_environment: dict[str, str] = {}
    gateway_state = getattr(request.app.state, "gateway_state", None)
    gateway_reload = getattr(request.app.state, "gateway_config_reload", None)
    if isinstance(gateway_state, GatewayStateStore) and isinstance(
        gateway_reload, GatewayConfigReloadService
    ):
        candidate_ref = gateway_reload.status().candidate_ref
        if candidate_ref:
            intent = gateway_state.get_gateway_restart_intent(
                candidate_ref=candidate_ref
            )
            if intent is None or intent.state not in {"pending", "applying"}:
                raise HTTPException(
                    status_code=409,
                    detail="Gateway pending restart intent 已不可恢复",
                )
            if intent.expires_at is None or intent.expires_at <= datetime.now(UTC):
                raise HTTPException(
                    status_code=409,
                    detail="Gateway pending restart intent 已过期，请先显式 retry",
                )
            restart_environment = {
                "BACKYARD_CONFIG_CANDIDATE_REF": intent.candidate_ref,
                "BACKYARD_CONFIG_GENERATION": intent.target_generation,
                "BACKYARD_CONFIG_FENCING_TOKEN": intent.fencing_token,
            }
    helper_process_id = start_development_restart(
        command,
        log_dir=get_runtime_log_root(),
        environment=restart_environment,
    )
    return APIResponse(
        data=DevelopmentRuntimeRestartDTO(
            previous_process_id=os.getpid(),
            helper_process_id=helper_process_id,
            delay_ms=RESTART_DELAY_MS,
        ),
        request_id=request_id,
    )


@router.get("/api/gateway/config/user-data/status", response_model=APIResponse[GatewayUserDataStatusDTO])
@http_operation("gateway", "read")
async def user_data_status(
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    target: Annotated[_GatewayConfigTarget | None, Depends(_gateway_config_target)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> APIResponse[GatewayUserDataStatusDTO] | Response:
    relayed = await _relay_gateway_config(
        request, auth=auth, target=target, method="GET", endpoint="user-data/status",
        request_id=request_id, response_model=GatewayUserDataStatusDTO,
    )
    if relayed is not None:
        return relayed
    return APIResponse(data=_user_data_snapshot(request, auth), request_id=request_id)


def _user_data_snapshot(request: Request, auth: GatewayAuthContext) -> GatewayUserDataStatusDTO:
    directory = management_directory(get_registry(request))
    # 配置目标的候选列表只需要连接身份与状态，不向远端设置页公开 SSH 细节。
    if auth.kind == "federation":
        directory = directory.model_copy(update={"items": [
            item.model_copy(update=dict.fromkeys(("host", "username", "ssh_config_host", "private_key_path",
                                                  "port", "remote_gateway_port", "connection_error")))
            for item in directory.items
        ]})
    return request.app.state.user_data.status(directory)


@router.get("/api/gateway/config/user-data/events", response_class=StreamingResponse, responses=event_responses(
    "用户数据有效来源、连接目录和各项资源的当前可用性",
    {"snapshot": GatewayUserDataStatusDTO}, models={"GatewayUserDataStatusDTO": GatewayUserDataStatusDTO},
))
@http_operation("gateway", "subscribe")
async def watch_user_data_status(
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    target: Annotated[_GatewayConfigTarget | None, Depends(_gateway_config_target)],
    request_id: Annotated[str, Depends(get_request_id)],
):
    relayed = await _relay_gateway_config(
        request, auth=auth, target=target, method="GET", endpoint="user-data/events", request_id=request_id, stream=True,
    )
    if relayed is not None:
        return relayed

    async def snapshots():
        changed = asyncio.Event()
        registry = get_registry(request)
        with ExitStack() as subscriptions:
            for owner in request.app.state.personal_observations.values():
                subscriptions.enter_context(owner.observe_selection(request, auth))
            registry.add_directory_observer(changed.set)
            subscriptions.callback(registry.remove_directory_observer, changed.set)
            subscriptions.callback(request.app.state.user_data.subscribe_status(changed.set))
            while True:
                changed.clear()
                current = verify_gateway_access(
                    request.headers.get("X-Local-Token"), request.headers.get("X-Backyard-Federation-Token"),
                )
                if current != auth:
                    raise HTTPException(403, "用户数据观察授权已变化")
                yield encode_event("snapshot", _user_data_snapshot(request, auth))
                await changed.wait()

    return StreamingResponse(stream_events_with_heartbeat(
        snapshots(), heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS, close_source_on_exit=True,
    ), media_type="application/x-ndjson", headers=EVENT_NO_CACHE_HEADERS)


@router.get(
    "/api/gateway/config/sources",
    response_model=APIResponse[GatewayConfigSourcesDTO],
)
@http_operation("gateway", "read")
async def gateway_config_sources(
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    target: Annotated[_GatewayConfigTarget | None, Depends(_gateway_config_target)],
    request_id: str = Depends(get_request_id),
):
    relayed = await _relay_gateway_config(request, auth=auth, target=target, method="GET", endpoint="sources", request_id=request_id)
    if relayed is not None:
        return relayed
    try:
        gateway_state = getattr(request.app.state, "gateway_state", None)
        config = (
            load_gateway_config(
                state_store=gateway_state,
                persist_migrations=False,
                gateway_id=getattr(request.app.state, "gateway_id", None),
            )
            if isinstance(gateway_state, GatewayStateStore)
            else load_gateway_config()
        )
    except (FileNotFoundError, TypeError, ValueError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    if config.schema_path is None:
        raise RuntimeError("Gateway 配置快照缺少 schema 来源")
    return APIResponse(
        data=GatewayConfigSourcesDTO(
            revision=config.revision,
            schema_uri=release_inline_config_uri_for_file(
                config.schema_path,
                release_config_name="gateway_schema.jsonc",
            ),
            sources=[
                GatewayConfigSourceDTO(
                    uri=source.uri,
                    layer=source.layer,
                    precedence=source.precedence,
                    loaded=source.loaded,
                    source_key=source.source_key,
                    presence=source.presence,
                    layer_revision=source.layer_revision,
                    layer_digest=source.layer_digest,
                    source_generation=source.source_generation,
                )
                for source in config.source_details
            ],
            policy_manifest=list(gateway_config_policy().policy_manifest()),
        ),
        request_id=request_id,
    )


@router.get(
    "/api/gateway/config/auxiliary-windows",
    response_model=APIResponse[GatewayAuxiliaryWindowsDTO],
    response_model_exclude_none=True,
    dependencies=[Depends(_require_native_gateway_config_target)],
)
@http_operation("gateway", "read")
def gateway_auxiliary_windows(
    request: Request,
    response: Response,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    request_id: Annotated[str, Depends(get_request_id)],
):
    if auth.kind != "local":
        raise HTTPException(status_code=403, detail="扩展窗口配置只供当前入口 Gateway 的客户端使用")
    # 事件随 active 快照提交；不要在事件送达与运行时收尾之间读到上一版内存配置。
    active = request.app.state.gateway_state.get_active_config_snapshot("gateway")
    if active is None or active.state != "active":
        raise HTTPException(status_code=409, detail="Gateway 没有可读取的已发布配置")
    response.headers["Cache-Control"] = "no-store"
    return APIResponse(
        data=GatewayAuxiliaryWindowsDTO(
            gateway_id=request.app.state.gateway_id,
            windows=active.payload.get("auxiliary_windows", {}),
        ),
        request_id=request_id,
    )


@router.get("/api/gateway/config/sources/{source_key}/fields", response_model=APIResponse[ConfigFieldPageDTO])
@http_operation("gateway", "read", reread=True)
async def gateway_config_fields(
    request: Request, source_key: str, auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    service: Annotated[GatewayConfigReloadService, Depends(get_gateway_config_reload_service)],
    target: Annotated[_GatewayConfigTarget | None, Depends(_gateway_config_target)],
    query: str = Query(max_length=128), offset: int = Query(default=0, ge=0), limit: int = Query(default=20, ge=1, le=50),
    request_id: str = Depends(get_request_id),
):
    relayed = await _relay_gateway_config(
        request, auth=auth, target=target, method="GET", endpoint=f"sources/{quote(source_key, safe='')}/fields",
        request_id=request_id, source_key=source_key, response_model=ConfigFieldPageDTO,
    )
    if relayed is not None:
        return relayed

    def find() -> ConfigFieldPageDTO:
        return search_source_fields(service.get_source_document(source_key=source_key), query, offset=offset, limit=limit)

    try:
        return APIResponse(data=await run_sync_shielded(find), request_id=request_id)
    except (ConfigConflictError, FileNotFoundError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.get(
    "/api/gateway/config/sources/{source_key}",
    response_model=APIResponse[GatewayConfigSourceDocumentDTO],
)
@http_operation("gateway", "read", reread=True)
async def gateway_config_source_document(
    request: Request,
    source_key: str,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    service: Annotated[GatewayConfigReloadService, Depends(get_gateway_config_reload_service)],
    target: Annotated[_GatewayConfigTarget | None, Depends(_gateway_config_target)],
    idempotency_key: str | None = Query(default=None),
    request_id: str = Depends(get_request_id),
):
    relayed = await _relay_gateway_config(
        request, auth=auth, target=target, method="GET", endpoint=f"sources/{quote(source_key, safe='')}",
        request_id=request_id, source_key=source_key, response_model=GatewayConfigSourceDocumentDTO,
    )
    if relayed is not None:
        return relayed
    try:
        result = service.get_source_document(source_key=source_key, idempotency_key=idempotency_key)
    except (ConfigConflictError, FileNotFoundError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/api/gateway/config/sources/{source_key}/preflight",
    response_model=APIResponse[GatewayConfigSourcePreflightDTO],
)
@http_operation("gateway", "write")
async def preflight_gateway_config_source(
    request: Request,
    source_key: str,
    payload: GatewayConfigSourceEditRequest,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    service: Annotated[GatewayConfigReloadService, Depends(get_gateway_config_reload_service)],
    target: Annotated[_GatewayConfigTarget | None, Depends(_gateway_config_target)],
    request_id: str = Depends(get_request_id),
):
    relayed = await _relay_gateway_config(
        request, auth=auth, target=target, method="POST", endpoint=f"sources/{quote(source_key, safe='')}/preflight",
        request_id=request_id, source_key=source_key, response_model=GatewayConfigSourcePreflightDTO,
    )
    if relayed is not None:
        return relayed
    try:
        result = service.preflight_source_edit(source_key=source_key, request=payload)
        if result.candidate.get("plugins") != service.config.payload.get("plugins"):
            request.app.state.service_plugins.validate(result.candidate)
    except ConfigConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (TypeError, ValueError, FileNotFoundError) as error:
        raise HTTPException(status_code=422, detail=source_validation_error_detail(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.put(
    "/api/gateway/config/sources/{source_key}",
    response_model=APIResponse[GatewayConfigSourceDocumentDTO],
)
@http_operation("gateway", "write")
async def save_gateway_config_source(
    request: Request,
    source_key: str,
    payload: GatewayConfigSourceEditRequest,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    service: Annotated[GatewayConfigReloadService, Depends(get_gateway_config_reload_service)],
    target: Annotated[_GatewayConfigTarget | None, Depends(_gateway_config_target)],
    request_id: str = Depends(get_request_id),
):
    relayed = await _relay_gateway_config(
        request, auth=auth, target=target, method="PUT", endpoint=f"sources/{quote(source_key, safe='')}",
        request_id=request_id, source_key=source_key, response_model=GatewayConfigSourceDocumentDTO,
    )
    if relayed is not None:
        return relayed
    try:
        def validate_plugins(candidate) -> None:
            if candidate.payload.get("plugins") != service.config.payload.get("plugins"):
                request.app.state.service_plugins.validate(candidate.payload)

        result = await service.save_source_edit(source_key=source_key, request=payload,
            validate_candidate=validate_plugins)
    except ConfigConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (TypeError, ValueError, FileNotFoundError) as error:
        raise HTTPException(status_code=422, detail=source_validation_error_detail(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/api/gateway/config/reload-status",
    response_model=APIResponse[GatewayConfigReloadStatusDTO],
)
@http_operation("gateway", "read")
async def gateway_config_reload_status(
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    target: Annotated[_GatewayConfigTarget | None, Depends(_gateway_config_target)],
    request_id: str = Depends(get_request_id),
):
    relayed = await _relay_gateway_config(
        request, auth=auth, target=target, method="GET", endpoint="reload-status",
        request_id=request_id, response_model=GatewayConfigReloadStatusDTO,
    )
    if relayed is not None:
        return relayed
    status = get_gateway_config_reload_service(request).get_reload_status_dto()
    return APIResponse(
        data=status,
        request_id=request_id,
    )


@router.post(
    "/api/gateway/config/retry-restart",
    response_model=APIResponse[GatewayConfigReloadStatusDTO],
)
@http_operation("gateway", "write")
async def retry_gateway_config_restart(
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    target: Annotated[_GatewayConfigTarget | None, Depends(_gateway_config_target)],
    candidate_ref: str = Query(..., min_length=1),
    request_id: str = Depends(get_request_id),
):
    relayed = await _relay_gateway_config(
        request, auth=auth, target=target, method="POST", endpoint="retry-restart",
        request_id=request_id, response_model=GatewayConfigReloadStatusDTO,
    )
    if relayed is not None:
        return relayed
    try:
        status = get_gateway_config_reload_service(request).retry_pending_restart(
            candidate_ref=candidate_ref,
            requested_by=f"gateway-api:{request_id}",
        )
    except (ConfigConflictError, ValueError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return APIResponse(
        data=GatewayConfigReloadStatusDTO(
            available=True,
            healthy=status.healthy,
            revision=status.revision,
            restart_required=status.restart_required,
            reason=status.reason,
            changed_sections=list(status.changed_sections),
            last_error=status.last_error,
            state=status.state,
            active_revision=status.active_revision,
            pending_revision=status.pending_revision,
            candidate_id=status.candidate_id,
            candidate_ref=status.candidate_ref,
            attempt_id=status.attempt_id,
            apply_id=status.apply_id,
            layer_digests=status.layer_digests or {},
            applied_paths=list(status.applied_paths),
            deferred_paths=list(status.deferred_paths),
        ),
        request_id=request_id,
    )


@router.post(
    "/api/gateway/config/resolve-restart",
    response_model=APIResponse[GatewayConfigReloadStatusDTO],
)
@http_operation("gateway", "write")
async def resolve_gateway_config_restart(
    request: Request,
    payload: GatewayConfigPendingHealthProofRequest,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    target: Annotated[_GatewayConfigTarget | None, Depends(_gateway_config_target)],
    candidate_ref: str = Query(..., min_length=1),
    request_id: str = Depends(get_request_id),
):
    relayed = await _relay_gateway_config(
        request, auth=auth, target=target, method="POST", endpoint="resolve-restart",
        request_id=request_id, response_model=GatewayConfigReloadStatusDTO,
    )
    if relayed is not None:
        return relayed
    try:
        status = get_gateway_config_reload_service(request).resolve_pending_restart(
            candidate_ref=candidate_ref,
            health_proof=payload.model_dump(exclude_none=True),
        )
    except (ConfigConflictError, ValueError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return APIResponse(
        data=GatewayConfigReloadStatusDTO(
            available=True,
            healthy=status.healthy,
            revision=status.revision,
            restart_required=status.restart_required,
            reason=status.reason,
            changed_sections=list(status.changed_sections),
            last_error=status.last_error,
            state=status.state,
            active_revision=status.active_revision,
            pending_revision=status.pending_revision,
            candidate_id=status.candidate_id,
            candidate_ref=status.candidate_ref,
            attempt_id=status.attempt_id,
            apply_id=status.apply_id,
            layer_digests=status.layer_digests or {},
            applied_paths=list(status.applied_paths),
            deferred_paths=list(status.deferred_paths),
        ),
        request_id=request_id,
    )


@router.post(
    "/api/gateway/config/discard-restart",
    response_model=APIResponse[GatewayConfigReloadStatusDTO],
)
@http_operation("gateway", "write")
async def discard_gateway_config_restart(
    request: Request,
    payload: GatewayConfigPendingDiscardRequest,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    target: Annotated[_GatewayConfigTarget | None, Depends(_gateway_config_target)],
    candidate_ref: str = Query(..., min_length=1),
    request_id: str = Depends(get_request_id),
):
    relayed = await _relay_gateway_config(
        request, auth=auth, target=target, method="POST", endpoint="discard-restart",
        request_id=request_id, response_model=GatewayConfigReloadStatusDTO,
    )
    if relayed is not None:
        return relayed
    try:
        status = get_gateway_config_reload_service(request).discard_pending_restart(
            candidate_ref=candidate_ref,
            expected_active_revision=payload.expected_active_revision,
            expected_active_digest=payload.expected_active_digest,
        )
    except (ConfigConflictError, ValueError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return APIResponse(
        data=GatewayConfigReloadStatusDTO(
            available=True,
            healthy=status.healthy,
            revision=status.revision,
            restart_required=status.restart_required,
            reason=status.reason,
            changed_sections=list(status.changed_sections),
            last_error=status.last_error,
            state=status.state,
            active_revision=status.active_revision,
            pending_revision=status.pending_revision,
            candidate_id=status.candidate_id,
            candidate_ref=status.candidate_ref,
            attempt_id=status.attempt_id,
            apply_id=status.apply_id,
            layer_digests=status.layer_digests or {},
            applied_paths=list(status.applied_paths),
            deferred_paths=list(status.deferred_paths),
        ),
        request_id=request_id,
    )


@router.get(
    "/api/gateway/config/events",
    response_model=APIResponse[GatewayConfigEventsDTO],
)
@http_operation("gateway", "read")
async def gateway_config_events(
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    target: Annotated[_GatewayConfigTarget | None, Depends(_gateway_config_target)],
    after: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=2000),
    request_id: str = Depends(get_request_id),
):
    relayed = await _relay_gateway_config(
        request, auth=auth, target=target, method="GET", endpoint="events",
        request_id=request_id, response_model=GatewayConfigEventsDTO,
    )
    if relayed is not None:
        return relayed
    service = get_gateway_config_reload_service(request)
    try:
        events = service.list_events(after=after, limit=limit)
    except ConfigEventCursorGoneError as error:
        raise HTTPException(
            status_code=410,
            detail={
                "code": "snapshot_required",
                "message": str(error),
                "first_available": error.first_available,
            },
        ) from error
    return APIResponse(
        data=GatewayConfigEventsDTO(
            cursor=events[-1].event_seq if events else after,
            events=[_gateway_config_event_dto(event) for event in events],
            has_more=len(events) == limit,
        ),
        request_id=request_id,
    )


@router.get(
    "/api/gateway/config/events/stream",
    response_class=StreamingResponse,
    responses=event_responses(
        "Gateway 配置事件流",
        {"config": GatewayConfigEventDTO, "error": SseErrorDTO},
        models={"GatewayConfigEventDTO": GatewayConfigEventDTO, "SseErrorDTO": SseErrorDTO},
    ),
)
@http_operation("gateway", "subscribe")
async def gateway_config_event_stream(
    request: Request,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
    target: Annotated[_GatewayConfigTarget | None, Depends(_gateway_config_target)],
    request_id: Annotated[str, Depends(get_request_id)],
    after: int = Query(default=0, ge=0),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
):
    relayed = await _relay_gateway_config(
        request, auth=auth, target=target, method="GET", endpoint="events/stream", request_id=request_id, stream=True,
    )
    if relayed is not None:
        return relayed
    if last_event_id is not None:
        try:
            header_cursor = int(last_event_id)
        except ValueError as error:
            raise HTTPException(
                status_code=400, detail="Last-Event-ID 必须是整数游标"
            ) from error
        if after and after != header_cursor:
            raise HTTPException(status_code=409, detail="after 与 Last-Event-ID 不一致")
        after = header_cursor
    service = get_gateway_config_reload_service(request)
    try:
        service.ensure_event_cursor(after=after)
    except ConfigEventCursorGoneError as error:
        raise HTTPException(
            status_code=410,
            detail={
                "code": "snapshot_required",
                "message": str(error),
                "first_available": error.first_available,
            },
        ) from error

    async def event_generator():
        async with aclosing(stream_events_with_heartbeat(
            service.stream_events(after=after),
            heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS, close_source_on_exit=True,
        )) as events:
            async for event in events:
                frame = event if isinstance(event, str) else encode_event(
                    "config", _gateway_config_event_dto(event), id=event.event_seq,
                )
                yield frame

    return StreamingResponse(
        event_generator(),
        media_type="application/x-ndjson",
        headers=EVENT_NO_CACHE_HEADERS,
    )


@router.get("/api/gateway/auth/local-credential")
@http_operation("local", "read")
async def local_credential(request: Request, response: Response, request_id: Annotated[str, Depends(get_request_id)]):
    if os.environ.get("BACKYARD_LINUX_NPM_UPDATE") == "1":
        require_installation_origin(request)
    elif request.headers.get("sec-fetch-site") not in {None, "same-origin", "same-site"}:
        raise HTTPException(403, "Gateway 本地凭据只允许同站点 Web UI 获取")
    token = get_gateway_local_token()
    response.set_cookie(LOCAL_TOKEN_COOKIE_NAME, token, httponly=True, samesite="strict",
                        secure=request.url.scheme == "https", path="/api/gateway")
    response.headers["Cache-Control"] = "no-store"
    return APIResponse(data={"token": token}, request_id=request_id)
