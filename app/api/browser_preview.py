"""Browser 同机能力只读取原 Workspace 文件 owner，公开 Gateway 不路由此入口。"""

from __future__ import annotations

import asyncio
from typing import Annotated

from backyard_plugin_sdk.http import verify_local_control_request
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request

from app.api.deps import get_browser_resource_owner, get_workspace_service
from app.api.workspace_file_response import (
    WorkspaceFileResponse,
    file_operation_http_error,
)
from app.core.exceptions import ForbiddenError
from app.protocol.http_operations import http_operation
from app.services.business.browser_resources.html_preview import (
    prepare_preview_file,
    verify_preview_grant,
)
from app.services.business.browser_resources.owner import BrowserResourceOwner
from app.services.infrastructure.workspace_service import WorkspaceService

router = APIRouter(include_in_schema=False, dependencies=[Depends(verify_local_control_request)])


def preview_callback(request: Request, workspace_id: str) -> str:
    server = request.scope.get("server")
    if not server or not server[1]:
        raise HTTPException(503, detail="当前 Backend 无同机 Browser 文件读取入口")
    host = "[::1]" if ":" in server[0] else "127.0.0.1"
    return f"http://{host}:{server[1]}/api/internal/workspaces/{workspace_id}/browser-preview"


@router.get("/browser-preview")
@http_operation("local", "read")
async def read_preview_file(
    workspace: Annotated[WorkspaceService, Depends(get_workspace_service)],
    owner: Annotated[BrowserResourceOwner, Depends(get_browser_resource_owner)],
    grant: Annotated[str, Header(alias="X-Backyard-Browser-Preview", max_length=8192)],
    path: Annotated[str, Query(min_length=1, max_length=4096)],
):
    try:
        scope = verify_preview_grant(grant)
        if scope.workspace_id != workspace.workspace_id:
            raise ForbiddenError("HTML 预览不属于当前工作区")
        owner.assert_preview_revision(scope.resource_id, scope.revision)
        download = await asyncio.to_thread(prepare_preview_file, workspace, scope, tuple(path.split("/")))
        owner.assert_preview_revision(scope.resource_id, scope.revision)
        return WorkspaceFileResponse(download, disposition="inline")
    except (OSError, ValueError, ForbiddenError) as error:
        raise file_operation_http_error(error) from error
