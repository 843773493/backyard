"""Gateway 会话目录入口，权威读写仍交原 Workspace。"""

from typing import Annotated

import httpx
from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from app.gateway.auth import (
    GatewayAuthContext,
    verify_gateway_access,
)
from app.gateway.control.catalog_search import GatewaySessionCatalogSearchService
from app.gateway.registry import WorkspaceTarget
from app.gateway.server.workspace_proxy import _proxy_workspace_request
from app.protocol.http_operations import http_operation
from app.schemas.internal_v2.common import APIResponse
from app.services.business.session_navigation.catalog_query import CatalogCursorError

router = APIRouter()


@router.get("/api/v1/session-catalog/{catalog_path:path}", include_in_schema=False)
@router.get("/api/v1/workspaces/{workspace_id}/session-catalog/{catalog_path:path}", include_in_schema=False)
@http_operation("proxy", "dispatch")
async def read_session_catalog(
    request: Request, catalog_path: str,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)], workspace_id: str | None = None,
) -> Response:
    catalog = getattr(request.app.state, "session_catalog_search_service", None)
    segments = catalog_path.split("/")
    supports_mirror = segments in (["children"], ["roots"], ["export"]) or (
        len(segments) == 2 and segments[0] == "breadcrumb"
    )
    query = httpx.QueryParams(request.query_params.multi_items())

    def read_mirror(target: WorkspaceTarget) -> Response | None:
        request_id = get_request_id(request)
        try:
            result = catalog.browse_mirror(
                target, path=["session-catalog", *segments], query=query, request_id=request_id,
                known_catalog_view_revision=request.headers.get("X-Backyard-Catalog-Revision"),
            )
        except CatalogCursorError as error:
            raise HTTPException(409, detail=error.detail()) from error
        except ValueError as error:
            raise HTTPException(422, detail=str(error)) from error
        if result is None:
            return None
        return JSONResponse(APIResponse(data=result, request_id=request_id).model_dump(mode="json"))

    cache_directives = {part.strip().lower() for part in request.headers.get("cache-control", "").split(",")}
    # 正版本下限与明确要求刷新时走原权威读。
    use_mirror = (
        supports_mirror and isinstance(catalog, GatewaySessionCatalogSearchService)
        and "no-cache" not in cache_directives
        and query.get_list("minimum_catalog_revision") in ([], ["0"])
    )
    path = f"session-catalog/{catalog_path}"
    return await _proxy_workspace_request(
        path if workspace_id is None else f"workspaces/{workspace_id}/{path}", request,
        auth=auth, include_credentials=True, read_projection=read_mirror if use_mirror else None,
        bind_navigation_actor=catalog_path == "operations",
    )


@router.post("/api/v1/session-catalog/operations:enqueue", include_in_schema=False)
@http_operation("workspace", "write")
async def enqueue_session_catalog_operation(
    request: Request, auth: Annotated[GatewayAuthContext, Depends(verify_gateway_access)],
) -> Response:
    return await _proxy_workspace_request(
        "session-catalog/operations:enqueue", request, auth=auth, include_credentials=True, bind_navigation_actor=True,
    )
