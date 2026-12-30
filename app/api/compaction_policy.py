from __future__ import annotations

import asyncio
from typing import Annotated

from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException

from app.api.deps import (
    get_compaction_policy_catalog_service,
    verify_local_token,
)
from app.protocol.http_operations import http_operation
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.compaction_policy import (
    CompactionCatalogAdoptRequest,
    CompactionCatalogFetchDTO,
    CompactionCatalogFetchRequest,
    CompactionCatalogMutationDTO,
    CompactionCatalogPreviewDTO,
    CompactionCatalogPreviewRequest,
    CompactionCatalogStatusDTO,
)
from app.services.business.compaction_policy_catalog_service import (
    CompactionCatalogRemoteError,
    CompactionCatalogSourceUnavailableError,
    CompactionPolicyCatalogService,
)
from app.services.infrastructure.compaction_policy import CatalogConflictError

router = APIRouter(prefix="/config/compaction/catalog", tags=["config"])


@router.get(
    "",
    response_model=APIResponse[CompactionCatalogStatusDTO],
    summary="读取压缩策略目录状态",
)
@http_operation("workspace", "read")
async def get_compaction_catalog_status(
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[
        CompactionPolicyCatalogService,
        Depends(get_compaction_policy_catalog_service),
    ],
) -> APIResponse[CompactionCatalogStatusDTO]:
    return APIResponse(
        data=await asyncio.to_thread(service.status),
        request_id=request_id,
    )


@router.post(
    "/fetch",
    response_model=APIResponse[CompactionCatalogFetchDTO],
    summary="主动获取受信压缩策略目录",
)
@http_operation("workspace", "write")
async def fetch_compaction_catalog(
    payload: CompactionCatalogFetchRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[
        CompactionPolicyCatalogService,
        Depends(get_compaction_policy_catalog_service),
    ],
) -> APIResponse[CompactionCatalogFetchDTO]:
    try:
        result = await service.fetch(payload.source_id)
    except CompactionCatalogSourceUnavailableError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except KeyError as error:
        raise HTTPException(status_code=404, detail=error.args[0]) from error
    except CatalogConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except CompactionCatalogRemoteError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/preview",
    response_model=APIResponse[CompactionCatalogPreviewDTO],
    summary="预览压缩策略目录匹配",
)
@http_operation("workspace", "write")
async def preview_compaction_catalog(
    payload: CompactionCatalogPreviewRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[
        CompactionPolicyCatalogService,
        Depends(get_compaction_policy_catalog_service),
    ],
) -> APIResponse[CompactionCatalogPreviewDTO]:
    try:
        result = await asyncio.to_thread(service.preview, payload.preview_id)
    except CatalogConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/adopt",
    response_model=APIResponse[CompactionCatalogMutationDTO],
    summary="采用已确认的压缩策略目录匹配",
)
@http_operation("workspace", "write")
async def adopt_compaction_catalog(
    payload: CompactionCatalogAdoptRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[
        CompactionPolicyCatalogService,
        Depends(get_compaction_policy_catalog_service),
    ],
) -> APIResponse[CompactionCatalogMutationDTO]:
    try:
        result = await asyncio.to_thread(service.adopt, payload)
    except CatalogConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/restore",
    response_model=APIResponse[CompactionCatalogMutationDTO],
    summary="恢复内置压缩策略目录",
)
@http_operation("workspace", "write")
async def restore_builtin_compaction_catalog(
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[
        CompactionPolicyCatalogService,
        Depends(get_compaction_policy_catalog_service),
    ],
) -> APIResponse[CompactionCatalogMutationDTO]:
    try:
        result = await asyncio.to_thread(service.restore_builtin)
    except CatalogConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)


__all__ = ["router"]
