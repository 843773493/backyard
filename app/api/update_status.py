"""Workspace 升级/维护只读状态入口；迁移执行仍归各数据 owner。"""

from __future__ import annotations

from dataclasses import asdict
from typing import Annotated

from backyard_plugin_sdk.http import (
    get_request_id,
    verify_local_control_request,
    verify_runtime_control_token,
)
from fastapi import APIRouter, Depends

from app.api.deps import workspace_control_scope
from app.container import AppContainer
from app.protocol.http_operations import http_operation
from app.schemas.internal_v2.common import APIResponse
from app.schemas.update_status import MaintenanceUnitDTO, WorkspaceUpdateStatusDTO
from app.services.infrastructure.update_status import build_workspace_update_registry

router = APIRouter(
    prefix="/api/internal/update-status",
    include_in_schema=False,
    dependencies=[Depends(verify_local_control_request), Depends(verify_runtime_control_token)],
)


@router.get("", response_model=APIResponse[WorkspaceUpdateStatusDTO])
@http_operation("local", "read")
def workspace_update_status(
    container: Annotated[AppContainer, Depends(workspace_control_scope)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> APIResponse[WorkspaceUpdateStatusDTO]:
    registry = build_workspace_update_registry(
        workspace_root=container.workspace_root,
        sessions_root=container.session_catalog.sessions_root,
        config_paths=container.config_service.get_snapshot().source_paths,
        preview_message_stream_activity=container.message_stream_store.preview_stream_index_upgrade,
    )
    units = [
        MaintenanceUnitDTO(**asdict(status), workspace_id=container.workspace_id)
        for status in registry.statuses()
    ]
    return APIResponse(data=WorkspaceUpdateStatusDTO(workspace_id=container.workspace_id, units=units),
                       request_id=request_id)
