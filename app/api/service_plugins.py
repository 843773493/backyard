"""Workspace 插件绑定的内部 owner 交付入口。"""

from __future__ import annotations

import os
from typing import Annotated, cast

from backyard_plugin_sdk.http import (
    get_request_id,
    verify_local_control_request,
    verify_runtime_control_token,
)
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import Secret

from app.api.deps import (
    get_workspace_container,
    verify_local_token,
    workspace_control_scope,
)
from app.container import AppContainer
from app.core.execution_identity import require_current_gateway_id
from app.core.shielded_cleanup import run_sync_shielded
from app.protocol.http_operations import http_operation
from app.schemas.gateway.plugin_hooks import (
    PluginHookAuthorization,
    PluginHookAuthorizations,
)
from app.schemas.gateway.plugin_installation import PluginCleanupVersion
from app.schemas.gateway.plugin_private_inputs import (
    PluginParameterDelivery,
    PluginParameterDeliveryRequest,
)
from app.schemas.gateway.service_plugin import (
    RestartPluginRequest,
    WorkspacePluginActivityRequest,
)
from app.schemas.gateway.service_plugin_workspace import (
    WorkspacePluginCreation,
    WorkspacePluginOwnerIdentity,
    WorkspacePluginPackageReferences,
    WorkspacePluginPrepareApproval,
    WorkspacePluginPrepareAuthorization,
    WorkspacePluginRecoveryReceipt,
    WorkspacePluginSnapshot,
)
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.config import ConfigSourceEditRequest
from app.services.infrastructure.config.plugin_private_inputs import (
    PluginPrivateInputStore,
)
from app.services.infrastructure.config.source_document import (
    parse_source_text,
    set_source_value,
)
from app.services.infrastructure.config.state import ConfigConflictError
from app.services.infrastructure.config.workspace_plugins import (
    resource_plugin_bindings,
)
from app.services.infrastructure.mcp.config import mcp_plugin_bindings
from configs.plugin_parameters import plugin_parameters

router = APIRouter(
    prefix="/api/internal/service-plugins",
    include_in_schema=False,
    dependencies=[Depends(verify_local_control_request), Depends(verify_runtime_control_token)],
)


hooks_router = APIRouter(prefix="/plugin-hooks", dependencies=[Depends(verify_local_token)])


@hooks_router.get("")
@http_operation("workspace", "read")
async def plugin_hook_authorizations(
    container: Annotated[AppContainer, Depends(get_workspace_container)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> APIResponse[PluginHookAuthorizations]:
    return APIResponse(data=container.plugin_hooks.list(), request_id=request_id)


@hooks_router.post("")
@http_operation("workspace", "write")
async def update_plugin_hook_authorization(
    payload: PluginHookAuthorization,
    container: Annotated[AppContainer, Depends(get_workspace_container)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> APIResponse[PluginHookAuthorizations]:
    try:
        data = await container.plugin_hooks.update(payload)
    except (ValueError, ConfigConflictError) as error:
        raise HTTPException(409, str(error)) from error
    return APIResponse(data=data, request_id=request_id)


def workspace_plugin_owner_identity(
    request: Request, container: Annotated[AppContainer, Depends(workspace_control_scope)],
) -> WorkspacePluginOwnerIdentity:
    require_current_gateway_id("Workspace 插件配置交付")
    backend_id = getattr(request.app.state, "backend_id", None)
    backend_generation = os.environ.get("BACKYARD_BACKEND_GENERATION")
    if not isinstance(backend_id, str) or not backend_id or not backend_generation:
        raise HTTPException(503, "Backend 插件配置 owner 身份尚未就绪")
    return WorkspacePluginOwnerIdentity(workspace_id=container.workspace_id, backend_id=backend_id,
                                        backend_generation=backend_generation)


@router.post("/parameters", response_model=APIResponse[PluginParameterDelivery])
@http_operation("local", "read")
async def workspace_plugin_parameters(
    payload: PluginParameterDeliveryRequest,
    response: Response,
    request_id: Annotated[str, Depends(get_request_id)],
    container: Annotated[AppContainer, Depends(workspace_control_scope)],
) -> APIResponse[PluginParameterDelivery]:
    gateway_id = require_current_gateway_id("Workspace 插件启动参数交付")
    service = container.config_service
    with service.publication_lock:
        active = service.get_snapshot()
        bindings, _ = service.get_workspace_plugin_binding_snapshot()
        if active.revision != payload.revision or payload.binding not in bindings:
            raise HTTPException(409, "插件参数交付的原绑定或配置 revision 已失效")
        binding = payload.binding
        values = plugin_parameters(active.to_dict()).get(binding.package_id, {}).get(binding.plugin_id, {})
        store = PluginPrivateInputStore.workspace(service, gateway_id=gateway_id, workspace_id=container.workspace_id)
    try:
        resolved = await run_sync_shielded(store.resolve, values, package_id=binding.package_id, plugin_id=binding.plugin_id,
            package_version=binding.package_version, schema=payload.configuration_schema)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    with service.publication_lock:
        if service.get_snapshot().revision != active.revision:
            raise HTTPException(409, "插件参数交付期间配置已变化")
    response.headers["Cache-Control"] = "no-store"
    return APIResponse(data=PluginParameterDelivery(values=Secret({binding.package_id: {binding.plugin_id: resolved}})),
        request_id=request_id)


@router.get("/bindings", response_model=APIResponse[WorkspacePluginSnapshot])
@http_operation("local", "read")
async def workspace_plugin_bindings(
    request_id: Annotated[str, Depends(get_request_id)],
    container: Annotated[AppContainer, Depends(workspace_control_scope)],
    identity: Annotated[WorkspacePluginOwnerIdentity, Depends(workspace_plugin_owner_identity)],
) -> APIResponse[WorkspacePluginSnapshot]:
    config_service = container.config_service
    with config_service.publication_lock:
        if config_service.workspace_plugin_handoff_pending:
            raise HTTPException(409, "插件配置候选正在准备，需在原配置结算后重新交接")
        active = config_service.get_snapshot()
        bindings, referenced_bindings = config_service.get_workspace_plugin_binding_snapshot()
        host_plugins = []
        binding = container.team_lifecycle.binding
        if (binding is not None and binding in bindings and container.workspace_config_committed.is_set()
                and (revision := config_service.get_active_commit_revision()) is not None):
            host_plugins.append(container.team_lifecycle.slot(
                require_current_gateway_id("Workspace 插件状态"), active.revision, revision,
            ))
        usage = container.workspace_residency.snapshot()
        config = active.to_dict()
        dependencies = mcp_plugin_bindings(config, workspace_root=container.workspace_root, bindings=bindings)
        snapshot = WorkspacePluginSnapshot(
            activity=WorkspacePluginActivityRequest(
                activity_revision=usage.activity_revision, active=usage.gateway_active,
            ),
            retained_bindings=resource_plugin_bindings(bindings, usage.active_kinds, dependencies),
            parameters=plugin_parameters(config),
            **identity.model_dump(),
            revision=active.revision,
            bindings=bindings,
            referenced_bindings=referenced_bindings,
            host_plugins=host_plugins,
        )
    return APIResponse(data=snapshot, request_id=request_id)


@router.post("/recover", response_model=APIResponse[WorkspacePluginRecoveryReceipt])
@http_operation("local", "write")
async def recover_workspace_plugin(
    payload: RestartPluginRequest,
    request_id: Annotated[str, Depends(get_request_id)],
    container: Annotated[AppContainer, Depends(workspace_control_scope)],
    identity: Annotated[WorkspacePluginOwnerIdentity, Depends(workspace_plugin_owner_identity)],
) -> APIResponse[WorkspacePluginRecoveryReceipt]:
    if payload.gateway_id != require_current_gateway_id("Workspace 插件恢复"):
        raise HTTPException(409, "Workspace 插件恢复目标不符")
    config = container.config_service
    with config.publication_lock:
        revision = config.get_active_commit_revision()
        if revision is None or not container.workspace_config_committed.is_set():
            raise HTTPException(409, "Workspace 尚无已提交的插件配置")
        try:
            slot = container.team_lifecycle.recover(payload, config.get_active_snapshot().revision, revision)
        except ConfigConflictError as error:
            raise HTTPException(409, str(error)) from error
    return APIResponse(data=WorkspacePluginRecoveryReceipt(**identity.model_dump(), status=slot), request_id=request_id)


@router.post("/authorize-preparation", response_model=APIResponse[WorkspacePluginPrepareApproval])
@http_operation("local", "write")
def authorize_workspace_plugin_preparation(
    payload: WorkspacePluginPrepareAuthorization,
    request_id: Annotated[str, Depends(get_request_id)],
    container: Annotated[AppContainer, Depends(workspace_control_scope)],
    identity: Annotated[WorkspacePluginOwnerIdentity, Depends(workspace_plugin_owner_identity)],
) -> APIResponse[WorkspacePluginPrepareApproval]:
    if payload.operation.binding.workspace_id != container.workspace_id:
        raise HTTPException(409, "插件候选准备与工作区归属不符")
    try:
        container.config_service.authorize_workspace_plugin_preparation(payload)
    except ConfigConflictError as error:
        raise HTTPException(409, str(error)) from error
    return APIResponse(data=WorkspacePluginPrepareApproval(**identity.model_dump(), operation=payload.operation),
                       request_id=request_id)


@router.post("/package-references", response_model=APIResponse[WorkspacePluginPackageReferences])
@http_operation("local", "read")
def workspace_plugin_package_references(
    versions: list[PluginCleanupVersion],
    request_id: Annotated[str, Depends(get_request_id)],
    container: Annotated[AppContainer, Depends(workspace_control_scope)],
    identity: Annotated[WorkspacePluginOwnerIdentity, Depends(workspace_plugin_owner_identity)],
) -> APIResponse[WorkspacePluginPackageReferences]:
    references = container.config_service.get_workspace_plugin_package_references(versions)
    return APIResponse(data=WorkspacePluginPackageReferences(**identity.model_dump(), references=references),
                       request_id=request_id)


@router.post("/initialize", response_model=APIResponse[bool])
@http_operation("local", "write")
async def initialize_workspace_plugins(
    payload: WorkspacePluginCreation,
    request_id: Annotated[str, Depends(get_request_id)],
    container: Annotated[AppContainer, Depends(workspace_control_scope)],
) -> APIResponse[bool]:
    """只在创建交接中初始化；同一 intent 复用原候选链，绝不覆盖后续编辑。"""
    gateway_id = require_current_gateway_id("Workspace 创建默认插件")
    service = container.config_service
    source_key = "workspace_root_mutable_override"
    document = await run_sync_shielded(service.get_source_document, source_key=source_key, gateway_id=gateway_id,
        idempotency_key=payload.intent_id)
    if document.edit is not None:
        if document.edit.state == "active":
            return APIResponse(data=True, request_id=request_id)
        if document.edit.state not in {"rejected", "candidate_validated"}:
            raise HTTPException(409, "工作区创建默认插件尚未提交，沿原配置候选处理后重试")
        saved = await service.retry_source_edit(source_key=source_key, gateway_id=gateway_id,
            idempotency_key=payload.intent_id)
    else:
        # 首次接入已有默认工作区时，保留其显式开关（包括空数组）；不覆盖用户选择。
        source = parse_source_text(document.jsonc)
        workspace = source.get("settings", {}).get("workspace", {})
        plugins = cast(dict[str, dict[str, object]], workspace.get("plugins", {}))
        if "entries" in plugins.get("runtime", {}):
            return APIResponse(data=True, request_id=request_id)
        try:
            entries = payload.config_entries()
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        text = set_source_value(document.jsonc, ("config_version",), service.get_snapshot().to_dict()["config_version"])
        text = set_source_value(text, ("settings", "workspace", "plugins", "runtime", "entries"), entries)
        saved = await service.save_source_edit(source_key=source_key, gateway_id=gateway_id,
            request=ConfigSourceEditRequest(
                gateway_id=gateway_id, workspace_id=container.workspace_id, source_key=source_key,
                jsonc=text, base_file_digest=document.file_digest,
                base_layer_revision=document.layer_revision, base_layer_digest=document.layer_digest,
                expected_active_revision=document.active_revision, expected_active_digest=document.active_digest,
                idempotency_key=payload.intent_id,
            ))
    if saved.edit is None or saved.edit.state != "active":
        raise HTTPException(409, "工作区创建默认插件未完成 active 提交")
    return APIResponse(data=True, request_id=request_id)
