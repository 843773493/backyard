"""Workspace 升级/维护只读状态入口；迁移执行仍归各数据 owner。"""

from __future__ import annotations

from dataclasses import asdict
from typing import Annotated

from boxteam_plugin_sdk.http import (
    get_request_id,
    verify_local_control_request,
    verify_runtime_control_token,
)
from fastapi import APIRouter, Depends

from app.api.deps import workspace_control_scope
from app.container import AppContainer
from app.schemas.internal_v2.common import APIResponse
from app.schemas.update_status import MaintenanceStatusDTO, MaintenanceUnitDTO
from app.services.infrastructure.update_status import build_workspace_update_registry

router = APIRouter(
    prefix="/api/internal/update-status",
    include_in_schema=False,
    dependencies=[Depends(verify_local_control_request), Depends(verify_runtime_control_token)],
)


@router.get("", response_model=APIResponse[MaintenanceStatusDTO])
def workspace_update_status(
    container: Annotated[AppContainer, Depends(workspace_control_scope)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> APIResponse[MaintenanceStatusDTO]:
    registry = build_workspace_update_registry(
        workspace_root=container.workspace_root,
        sessions_root=container.session_catalog.sessions_root,
        config_paths=container.config_service.get_snapshot().source_paths,
    )
    units = [
        MaintenanceUnitDTO(**asdict(status), workspace_id=container.workspace_id)
        for status in registry.statuses()
    ]
    return APIResponse(data=MaintenanceStatusDTO(units=units), request_id=request_id)
