from __future__ import annotations

import asyncio
from contextlib import aclosing, suppress
from typing import Annotated

from backyard_plugin_sdk.http import (
    get_request_id,
    verify_local_control_request,
    verify_runtime_control_token,
)
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse

from app.api.deps import (
    get_config_service,
    get_provider_usage,
    get_workspace_container,
    verify_local_token,
)
from app.api.errors import state_conflict_http_error
from app.container import AppContainer
from app.core.execution_identity import require_current_gateway_id
from app.core.shielded_cleanup import run_sync_shielded
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.protocol.http_operations import http_operation
from app.protocol.sse_heartbeat import (
    SSE_HEARTBEAT_INTERVAL_SECONDS,
    SSE_NO_CACHE_HEADERS,
    stream_sse_with_heartbeat,
)
from app.schemas.config_nodes import ConfigFieldPageDTO
from app.schemas.gateway.plugin_private_inputs import (
    PluginPrivateInputReference,
    PluginPrivateInputWriteRequest,
)
from app.schemas.gateway.service_plugin import PluginBinding
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.config import (
    ConfigActiveOptionsInspectionDTO,
    ConfigDefinitionCopyDTO,
    ConfigDefinitionSourcesDTO,
    ConfigDefinitionSyncExportDTO,
    ConfigDefinitionSyncPreviewDTO,
    ConfigDefinitionSyncRequest,
    ConfigDTO,
    ConfigEventDTO,
    ConfigEventsDTO,
    ConfigPendingDiscardRequest,
    ConfigPendingHealthProofRequest,
    ConfigPlanModelOptionsDTO,
    ConfigReloadStatusDTO,
    ConfigRestartCandidateDTO,
    ConfigRestartFailureRequest,
    ConfigRestartPreparationDTO,
    ConfigRestartReceiptDTO,
    ConfigSourceDocumentDTO,
    ConfigSourceDTO,
    ConfigSourceEditRequest,
    ConfigSourcePreflightDTO,
    ConfigSourcesDTO,
    ConfigStartupContractDTO,
    ConfigUpdateRequest,
)
from app.schemas.internal_v2.llm_probe import (
    LlmDiscoverRequest,
    LlmDiscoverResultDTO,
    LlmModelCatalogDTO,
    LlmProvidersDTO,
    LlmTestDeltaDTO,
    LlmTestRequest,
    LlmTestResultDTO,
    LlmTestStartDTO,
    ModelTestHistoryDTO,
)
from app.schemas.internal_v2.model_reference import ModelReferenceDTO
from app.schemas.internal_v2.sse import SseErrorDTO, event_responses, sse_responses
from app.services.infrastructure.config.llm_catalog import (
    list_catalog_models,
    list_catalog_providers,
)
from app.services.infrastructure.config.plugin_private_inputs import (
    PluginPrivateInputStore,
    validate_private_input,
)
from app.services.infrastructure.config.policy import workspace_config_policy
from app.services.infrastructure.config.setting_fields import search_source_fields
from app.services.infrastructure.config.source_document import (
    source_validation_error_detail,
)
from app.services.infrastructure.config.state import (
    ConfigConflictError,
    ConfigEventCursorGoneError,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.provider_usage.capture import model_test_scope
from app.services.infrastructure.provider_usage.history import model_test_history
from app.services.infrastructure.provider_usage.service import ProviderUsage
from configs.plugin_parameters import plugin_parameters

router = APIRouter(prefix="/config", tags=["config"])
managed_restart_router = APIRouter(
    prefix="/config/managed-restart", include_in_schema=False,
    dependencies=[Depends(verify_local_control_request), Depends(verify_runtime_control_token)],
)


@router.get("/llm/inspection", response_model=APIResponse[ConfigActiveOptionsInspectionDTO], summary="读取已发布模型选项及冻结来源")
@http_operation("workspace", "read")
async def get_active_llm_options_inspection(
    provider_id: Annotated[str, Query(min_length=1)],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    config_service: Annotated[ConfigService, Depends(get_config_service)],
    response: Response,
    model_id: Annotated[str | None, Query(min_length=1)] = None,
) -> APIResponse[ConfigActiveOptionsInspectionDTO]:
    try:
        result = await asyncio.to_thread(config_service.get_active_options_inspection,
            gateway_id=require_current_gateway_id("已发布模型选项检查"), provider_id=provider_id, model_id=model_id,
        )
    except ConfigConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (ValueError, TypeError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    response.headers["Cache-Control"] = "no-store"
    return APIResponse(data=result, request_id=request_id)


@router.get("/llm/providers", response_model=APIResponse[LlmProvidersDTO], summary="读取 LiteLLM 完整 Provider 目录及现有连接模板")
@http_operation("workspace", "read")
async def get_llm_providers(
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    config_service: Annotated[ConfigService, Depends(get_config_service)],
) -> APIResponse[LlmProvidersDTO]:
    return APIResponse(data=await asyncio.to_thread(list_catalog_providers, owner_key=config_service.get_snapshot().graph.owner_id), request_id=request_id)


@router.get("/llm/catalog", response_model=APIResponse[LlmModelCatalogDTO], summary="读取 LiteLLM 本地模型能力目录")
@http_operation("workspace", "read")
async def get_llm_catalog(
    provider: Annotated[str, Query(min_length=1, max_length=64)],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    config_service: Annotated[ConfigService, Depends(get_config_service)],
) -> APIResponse[LlmModelCatalogDTO]:
    return APIResponse(data=await asyncio.to_thread(list_catalog_models, provider, owner_key=config_service.get_snapshot().graph.owner_id), request_id=request_id)


@router.post("/llm/discover", response_model=APIResponse[LlmDiscoverResultDTO], summary="发现当前模型连接的上游目录")
@http_operation("workspace", "write")
async def discover_llm_models(
    payload: LlmDiscoverRequest,
    request: Request,
    response: Response,
    config_service: Annotated[ConfigService, Depends(get_config_service)],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> APIResponse[LlmDiscoverResultDTO]:
    request_task = asyncio.current_task()
    assert request_task is not None

    async def cancel_disconnected() -> None:
        while True:
            if (await request.receive())["type"] == "http.disconnect":
                request_task.cancel()
                return

    disconnected = asyncio.create_task(cancel_disconnected())
    try:
        result = await config_service.discover_llm_models(
            payload, gateway_id=require_current_gateway_id("模型目录发现"),
        )
    except ConfigConflictError as error:
        raise HTTPException(409, str(error)) from error
    except (ValueError, TypeError) as error:
        raise HTTPException(422, str(error)) from error
    except TimeoutError as error:
        raise HTTPException(504, "模型目录发现达到 15 秒绝对期限") from error
    finally:
        disconnected.cancel()
        with suppress(asyncio.CancelledError):
            await disconnected
    response.headers["Cache-Control"] = "no-store"
    return APIResponse(data=result, request_id=request_id)


@router.get("/llm/test/history", response_model=APIResponse[ModelTestHistoryDTO], summary="读取模型最近五次已派发测试")
@http_operation("workspace", "read")
def get_model_test_history(
    response: Response,
    model: Annotated[ModelReferenceDTO, Query()],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    usage: Annotated[ProviderUsage, Depends(get_provider_usage)],
):
    rows = usage.model_tests(provider_id=model.provider_id, model_id=model.model_id)
    response.headers["Cache-Control"] = "no-store"
    return APIResponse(data=model_test_history(rows), request_id=request_id)


@router.post("/llm/test", response_class=StreamingResponse, summary="单次模型文本试运行",
    responses=sse_responses("模型试运行的开始、内容和唯一终态", {
        "start": LlmTestStartDTO, "delta": LlmTestDeltaDTO, "result": LlmTestResultDTO,
    }))
@http_operation("workspace", "write")
async def test_llm_model(
    payload: LlmTestRequest,
    request: Request,
    config_service: Annotated[ConfigService, Depends(get_config_service)],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> StreamingResponse:
    loop = asyncio.get_running_loop()
    started_at = loop.time()
    deadline = started_at + payload.timeout_seconds
    request_task = asyncio.current_task()
    assert request_task is not None

    async def cancel_disconnected() -> None:
        while True:
            if (await request.receive())["type"] == "http.disconnect":
                request_task.cancel()
                return

    disconnected = asyncio.create_task(cancel_disconnected())
    try:
        invocation = await config_service.prepare_llm_test(payload,
            gateway_id=require_current_gateway_id("模型试运行"), deadline=deadline)
    except ConfigConflictError as error:
        raise HTTPException(409, str(error)) from error
    except (ValueError, TypeError) as error:
        raise HTTPException(422, str(error)) from error
    except TimeoutError as error:
        raise HTTPException(504, "模型试运行准备阶段已达到绝对期限") from error
    finally:
        disconnected.cancel()
        with suppress(asyncio.CancelledError):
            await disconnected

    async def events():
        source = config_service.stream_llm_test(invocation, request_id=request_id, started_at=started_at, deadline=deadline)
        # 心跳器每次读取使用独立 Task，在外层绑定同一个操作。先结算再把终态送给客户端。
        async with (
            model_test_scope(deadline=deadline) as result,
            aclosing(stream_sse_with_heartbeat(source,
                heartbeat_interval_seconds=SSE_HEARTBEAT_INTERVAL_SECONDS, close_source_on_exit=True)) as stream,
        ):
            async for item in stream:
                if isinstance(item, LlmTestResultDTO):
                    result.finish(item)
                    break
                if isinstance(item, str):
                    yield item
                else:
                    name = "start" if isinstance(item, LlmTestStartDTO) else "delta"
                    yield f"event: {name}\ndata: {item.model_dump_json()}\n\n"
            else:
                raise RuntimeError("模型测试流缺少终态")
        yield f"event: result\ndata: {item.model_dump_json()}\n\n"

    return StreamingResponse(events(), media_type="text/event-stream", headers=SSE_NO_CACHE_HEADERS)


@router.post("/plugin-private-inputs", response_model=APIResponse[PluginPrivateInputReference])
@http_operation("workspace", "write")
async def write_plugin_private_input(
    payload: PluginPrivateInputWriteRequest,
    response: Response,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    container: Annotated[AppContainer, Depends(get_workspace_container)],
) -> APIResponse[PluginPrivateInputReference]:
    gateway_id = require_current_gateway_id("插件私有参数写入")
    if payload.gateway_id != gateway_id or payload.workspace_id != container.workspace_id:
        raise HTTPException(409, "插件私有输入目标与原配置 owner 不一致")
    service = container.config_service
    try:
        document = await run_sync_shielded(service.get_source_document, source_key=payload.source_key, gateway_id=gateway_id)
        if not document.writable:
            raise ValueError("插件私有参数所选配置来源只读")
        binding = PluginBinding(package_id=payload.package_id, plugin_id=payload.plugin_id,
            package_version=payload.package_version, workspace_id=container.workspace_id, enabled=False)
        declarations = await service.get_workspace_plugin_schemas([binding], gateway_id=gateway_id)
        values = plugin_parameters(document.source_effective).get(payload.package_id, {}).get(payload.plugin_id, {})
        validate_private_input(declarations.plugins[0].configuration_schema, values,
            payload.parameter_pointer, payload.value.get_secret_value())
        store = PluginPrivateInputStore.workspace(service, gateway_id=gateway_id, workspace_id=container.workspace_id)
        reference = await run_sync_shielded(store.write, package_id=payload.package_id, plugin_id=payload.plugin_id,
            package_version=payload.package_version, source_key=payload.source_key,
            parameter_pointer=payload.parameter_pointer, value=payload.value)
    except (ValueError, LookupError, FileNotFoundError, ConfigConflictError) as error:
        raise HTTPException(409, str(error)) from error
    response.headers["Cache-Control"] = "no-store"
    return APIResponse(data=reference, request_id=request_id)


@router.get("", response_model=APIResponse[ConfigDTO], summary="获取配置")
@http_operation("workspace", "read")
async def get_config(
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    config_service: Annotated[ConfigService, Depends(get_config_service)],
):
    result = await config_service.get()
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/reload-status",
    response_model=APIResponse[ConfigReloadStatusDTO],
    summary="获取配置热重载状态",
)
@http_operation("workspace", "read")
async def get_config_reload_status(
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    config_service: Annotated[ConfigService, Depends(get_config_service)],
):
    return APIResponse(
        data=config_service.get_reload_status_dto(),
        request_id=request_id,
    )


@router.get(
    "/sources",
    response_model=APIResponse[ConfigSourcesDTO],
    summary="获取配置来源",
)
@http_operation("workspace", "read")
async def get_config_sources(
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    config_service: Annotated[ConfigService, Depends(get_config_service)],
):
    revision, _schema_path, sources = config_service.get_source_diagnostics()
    return APIResponse(
        data=ConfigSourcesDTO(
            revision=revision,
            schema_uri=config_service.get_schema_source_uri(),
            sources=[
                ConfigSourceDTO(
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
                for source in sources
            ],
            runtime_overrides=list(config_service.get_runtime_override_keys()),
            policy_manifest=list(workspace_config_policy().policy_manifest()),
        ),
        request_id=request_id,
    )


@router.get("/sources/{source_key}/fields", response_model=APIResponse[ConfigFieldPageDTO], summary="查找来源设置")
@http_operation("workspace", "read", reread=True)
async def find_source_fields(
    source_key: str, config_service: Annotated[ConfigService, Depends(get_config_service)],
    query: str = Query(max_length=128), offset: int = Query(default=0, ge=0), limit: int = Query(default=20, ge=1, le=50),
    _: str = Depends(verify_local_token), request_id: str = Depends(get_request_id),
):
    gateway_id = require_current_gateway_id("查找设置")

    def find() -> ConfigFieldPageDTO:
        document = config_service.get_source_document(source_key=source_key, gateway_id=gateway_id)
        return search_source_fields(document, query, offset=offset, limit=limit)

    try:
        return APIResponse(data=await run_sync_shielded(find), request_id=request_id)
    except ConfigConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.get("/sources/{source_key}", response_model=APIResponse[ConfigSourceDocumentDTO], summary="读取配置来源正文")
@http_operation("workspace", "read", reread=True)
async def get_config_source_document(
    source_key: str,
    config_service: Annotated[ConfigService, Depends(get_config_service)],
    idempotency_key: str | None = Query(default=None),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
):
    try:
        result = await run_sync_shielded(config_service.get_source_document, source_key=source_key,
            gateway_id=require_current_gateway_id("配置来源读取"), idempotency_key=idempotency_key)
    except ConfigConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.post("/sources/{source_key}/preflight", response_model=APIResponse[ConfigSourcePreflightDTO], summary="预检配置来源修改")
@http_operation("workspace", "write")
async def preflight_config_source(
    source_key: str,
    payload: ConfigSourceEditRequest,
    config_service: Annotated[ConfigService, Depends(get_config_service)],
    provider_id: str | None = Query(default=None),
    model_id: str | None = Query(default=None),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
):
    try:
        if model_id is not None and provider_id is None:
            raise ValueError("模型选项预检须提供所属 provider_id")
        model_ref = ModelReferenceDTO(provider_id=provider_id, model_id=model_id) if model_id is not None else None
        result = await config_service.preflight_source_edit(source_key=source_key,
            gateway_id=require_current_gateway_id("配置来源预检"), request=payload, model_ref=model_ref,
            provider_id=provider_id)
    except ConfigConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (ValueError, TypeError) as error:
        raise HTTPException(status_code=422, detail=source_validation_error_detail(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.post("/sources/{source_key}/definition-copy", response_model=APIResponse[ConfigDefinitionCopyDTO], summary="准备配置定义副本")
@http_operation("workspace", "write")
def prepare_config_definition_copy(
    source_key: str,
    payload: ConfigSourceEditRequest,
    config_service: Annotated[ConfigService, Depends(get_config_service)],
    provider_id: str = Query(min_length=1),
    model_id: str | None = Query(default=None, min_length=1),
    name: str = Query(min_length=1),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
):
    try:
        result = config_service.prepare_definition_copy(
            source_key=source_key, gateway_id=require_current_gateway_id("配置定义复制"),
            request=payload, provider_id=provider_id, model_id=model_id, name=name,
        )
    except ConfigConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (ValueError, TypeError) as error:
        raise HTTPException(status_code=422, detail=source_validation_error_detail(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/definition-sync/sources", response_model=APIResponse[ConfigDefinitionSourcesDTO], summary="列出可导入配置的已保存来源")
@http_operation("workspace", "read")
def list_config_definition_sources(
    config_service: Annotated[ConfigService, Depends(get_config_service)],
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
):
    try:
        result = config_service.list_definition_sources(gateway_id=require_current_gateway_id("列出可导入来源"))
    except (ValueError, TypeError) as error:
        raise HTTPException(status_code=422, detail=source_validation_error_detail(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/sources/{source_key}/definition-sync", response_model=APIResponse[ConfigDefinitionSyncExportDTO], summary="读取可同步的已保存配置")
@http_operation("workspace", "read")
def read_config_definition_sync(
    source_key: str,
    config_service: Annotated[ConfigService, Depends(get_config_service)],
    item: Annotated[list[str] | None, Query()] = None,
    source_revision: str | None = None,
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
):
    try:
        result = config_service.read_definition_sync(
            source_key=source_key, gateway_id=require_current_gateway_id("读取可导入配置"),
            selections=item or [], expected_revision=source_revision,
        )
    except ConfigConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (ValueError, TypeError) as error:
        raise HTTPException(status_code=422, detail=source_validation_error_detail(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.post("/sources/{source_key}/definition-sync", response_model=APIResponse[ConfigDefinitionSyncPreviewDTO], summary="预检所选配置在目标来源的导入")
@http_operation("workspace", "write")
async def preview_config_definition_sync(
    source_key: str,
    payload: ConfigDefinitionSyncRequest,
    config_service: Annotated[ConfigService, Depends(get_config_service)],
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
):
    try:
        result = await config_service.preview_definition_sync(
            source_key=source_key, gateway_id=require_current_gateway_id("配置同步预检"), request=payload,
        )
    except ConfigConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (KeyError, AttributeError, TypeError) as error:
        raise HTTPException(status_code=422, detail="待同步的配置结构无效") from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=source_validation_error_detail(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/sources/{source_key}/model-options", response_model=APIResponse[list[ConfigPlanModelOptionsDTO]], summary="读取已保存方案的成员模型参数")
@http_operation("workspace", "read", reread=True)
def get_source_plan_model_options(
    source_key: str,
    config_service: Annotated[ConfigService, Depends(get_config_service)],
    plan_id: str = Query(min_length=1),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
):
    return _inspect_source_plan_models(config_service, source_key, plan_id, request_id, None)


@router.post("/sources/{source_key}/model-options", response_model=APIResponse[list[ConfigPlanModelOptionsDTO]], summary="预览草稿方案的成员模型参数")
@http_operation("workspace", "read", reread=True)
def preview_source_plan_model_options(
    source_key: str,
    payload: ConfigSourceEditRequest,
    config_service: Annotated[ConfigService, Depends(get_config_service)],
    plan_id: str = Query(min_length=1),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
):
    return _inspect_source_plan_models(config_service, source_key, plan_id, request_id, payload)


def _inspect_source_plan_models(
    config_service: ConfigService, source_key: str, plan_id: str, request_id: str, payload: ConfigSourceEditRequest | None,
):
    try:
        result = config_service.inspect_source_plan_models(source_key=source_key, plan_id=plan_id,
            gateway_id=require_current_gateway_id("方案成员参数检查"), request=payload)
    except ConfigConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (ValueError, TypeError) as error:
        raise HTTPException(status_code=422, detail=source_validation_error_detail(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.put("/sources/{source_key}", response_model=APIResponse[ConfigSourceDocumentDTO], summary="保存指定配置来源文件")
@http_operation("workspace", "write")
async def save_config_source(
    source_key: str,
    payload: ConfigSourceEditRequest,
    request: Request,
    config_service: Annotated[ConfigService, Depends(get_config_service)],
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
):
    try:
        result = await config_service.save_source_edit(source_key=source_key,
            gateway_id=require_current_gateway_id("配置来源保存"), request=payload)
    except ConfigConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except (ValueError, TypeError) as error:
        raise HTTPException(status_code=422, detail=source_validation_error_detail(error)) from error
    return APIResponse(data=result, request_id=request_id)


@managed_restart_router.get("", response_model=APIResponse[ConfigRestartPreparationDTO])
@http_operation("local", "write")
async def prepare_managed_restart(
    config_service: Annotated[ConfigService, Depends(get_config_service)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> APIResponse[ConfigRestartPreparationDTO]:
    try:
        candidate = config_service.prepare_managed_restart()
    except (ConfigConflictError, ValueError) as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=ConfigRestartPreparationDTO(candidate=candidate), request_id=request_id)


@managed_restart_router.post("", response_model=APIResponse[ConfigStartupContractDTO])
@http_operation("local", "write")
async def start_managed_restart(
    candidate: ConfigRestartCandidateDTO,
    config_service: Annotated[ConfigService, Depends(get_config_service)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> APIResponse[ConfigStartupContractDTO]:
    try:
        contract = config_service.start_managed_restart(candidate)
    except (ConfigConflictError, ValueError) as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=contract, request_id=request_id)


@managed_restart_router.post("/receipt", response_model=APIResponse[ConfigRestartReceiptDTO])
@http_operation("local", "receipt")
async def read_managed_restart_receipt(
    proof: ConfigPendingHealthProofRequest,
    candidate_ref: Annotated[str, Query(min_length=1)],
    config_service: Annotated[ConfigService, Depends(get_config_service)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> APIResponse[ConfigRestartReceiptDTO]:
    try:
        committed = config_service.managed_restart_committed(candidate_ref=candidate_ref, proof=proof)
    except ConfigConflictError as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=ConfigRestartReceiptDTO(committed=committed), request_id=request_id)


@router.post(
    "/pending/restart-failed",
    response_model=APIResponse[ConfigReloadStatusDTO],
    summary="记录 Workspace pending 重启失败",
)
@http_operation("workspace", "write")
async def record_pending_restart_failure(
    payload: ConfigRestartFailureRequest,
    candidate_ref: Annotated[str, Query(min_length=1)],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    config_service: Annotated[ConfigService, Depends(get_config_service)],
):
    try:
        config_service.record_pending_restart_failure(
            candidate_ref=candidate_ref,
            error=payload.error,
            old_runtime_recovered=payload.old_runtime_recovered,
        )
    except (ConfigConflictError, ValueError) as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=config_service.get_reload_status_dto(), request_id=request_id)


@router.post(
    "/pending/retry",
    response_model=APIResponse[ConfigReloadStatusDTO],
    summary="重试 Workspace pending 重启",
)
@http_operation("workspace", "write")
async def retry_pending_restart(
    candidate_ref: Annotated[str, Query(min_length=1)],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    config_service: Annotated[ConfigService, Depends(get_config_service)],
):
    try:
        config_service.retry_pending_restart(candidate_ref=candidate_ref)
    except (ConfigConflictError, ValueError) as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=config_service.get_reload_status_dto(), request_id=request_id)


@router.post(
    "/pending/resolve",
    response_model=APIResponse[ConfigReloadStatusDTO],
    summary="用匹配的健康证明恢复 Workspace pending",
)
@http_operation("workspace", "write")
async def resolve_pending_restart(
    payload: ConfigPendingHealthProofRequest,
    candidate_ref: Annotated[str, Query(min_length=1)],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    config_service: Annotated[ConfigService, Depends(get_config_service)],
):
    try:
        await run_sync_shielded(
            config_service.resolve_pending_restart,
            candidate_ref=candidate_ref,
            health_proof=payload.model_dump(exclude_none=True),
        )
    except (ConfigConflictError, ValueError) as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=config_service.get_reload_status_dto(), request_id=request_id)


@router.post(
    "/pending/discard",
    response_model=APIResponse[ConfigReloadStatusDTO],
    summary="在安全基线下丢弃 Workspace pending",
)
@http_operation("workspace", "write")
async def discard_pending_restart(
    payload: ConfigPendingDiscardRequest,
    candidate_ref: Annotated[str, Query(min_length=1)],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    config_service: Annotated[ConfigService, Depends(get_config_service)],
):
    try:
        await run_sync_shielded(
            config_service.discard_pending_restart,
            candidate_ref=candidate_ref,
            expected_active_revision=payload.expected_active_revision,
            expected_active_digest=payload.expected_active_digest,
        )
    except (ConfigConflictError, ValueError) as error:
        raise state_conflict_http_error(error) from error
    return APIResponse(data=config_service.get_reload_status_dto(), request_id=request_id)


@router.patch("", response_model=APIResponse[ConfigDTO], summary="更新配置")
@http_operation("workspace", "write")
async def update_config(
    payload: ConfigUpdateRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    config_service: Annotated[ConfigService, Depends(get_config_service)],
):
    try:
        result = await config_service.update(payload)
    except ConfigConflictError as error:
        revision, _schema_path, sources = config_service.get_source_diagnostics()
        status = config_service.get_reload_status_dto()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "conflict",
                "message": str(error),
                "current_revision": revision,
                "current_active_revision": status.active_revision,
                "current_active_digest": revision,
                "sources": [
                    {
                        "source_key": source.source_key,
                        "presence": source.presence,
                        "layer_revision": source.layer_revision,
                        "layer_digest": source.layer_digest,
                        "source_generation": source.source_generation,
                    }
                    for source in sources
                ],
            },
        ) from error
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/events",
    response_model=APIResponse[ConfigEventsDTO],
    summary="重放配置变化事件",
)
@http_operation("workspace", "read")
async def get_config_events(
    after: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=2000)] = 100,
    *,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    config_service: Annotated[ConfigService, Depends(get_config_service)],
):
    try:
        events = config_service.list_config_events(after=after, limit=limit)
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
        data=ConfigEventsDTO(
            cursor=events[-1].event_seq if events else after,
            events=[
                ConfigEventDTO(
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
                for event in events
            ],
            has_more=len(events) == limit,
        ),
        request_id=request_id,
    )


@router.get(
    "/events/stream",
    response_class=StreamingResponse,
    summary="订阅配置变化事件",
    responses=event_responses("工作区配置事件与明确读取拒绝", {"config": ConfigEventDTO, "error": SseErrorDTO}),
)
@http_operation("workspace", "subscribe")
async def stream_config_events(
    request: Request,
    after: Annotated[int, Query(ge=0)] = 0,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
    *,
    _: Annotated[str, Depends(verify_local_token)],
    config_service: Annotated[ConfigService, Depends(get_config_service)],
):
    if last_event_id is not None:
        try:
            header_cursor = int(last_event_id)
        except ValueError as error:
            raise HTTPException(
                status_code=400,
                detail="Last-Event-ID 必须是整数配置事件游标",
            ) from error
        if after and after != header_cursor:
            raise HTTPException(status_code=409, detail="after 与 Last-Event-ID 不一致")
        after = header_cursor
    try:
        config_service.ensure_config_event_cursor(after=after)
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
            config_service.stream_config_events(after=after),
            heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS, close_source_on_exit=True,
        )) as events:
            async for event in events:
                if isinstance(event, str):
                    yield event
                    continue
                dto = ConfigEventDTO(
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
                yield encode_event("config", dto, id=event.event_seq)

    return StreamingResponse(
        event_generator(),
        media_type="application/x-ndjson",
        headers=EVENT_NO_CACHE_HEADERS,
    )
