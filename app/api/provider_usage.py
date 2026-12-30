"""当前工作区的近期 Provider 请求明细。"""

from datetime import date
from typing import Annotated

from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException, Query, Response

from app.api.deps import get_provider_usage, verify_local_token
from app.protocol.http_operations import http_operation
from app.schemas.internal_v2.common import APIResponse
from app.services.infrastructure.provider_usage.models import ProviderUsageDetailsDTO
from app.services.infrastructure.provider_usage.service import ProviderUsage

router = APIRouter(prefix="/provider-usage", tags=["provider-usage"])


@router.get("/details", response_model=APIResponse[ProviderUsageDetailsDTO], summary="读取当前工作区近期模型请求")
@http_operation("workspace", "read")
def provider_usage_details(
    response: Response,
    start_day: date,
    end_day: date,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    usage: Annotated[ProviderUsage, Depends(get_provider_usage)],
    provider_id: str | None = None,
    provider_source: str | None = None,
    model: str | None = None,
    purpose: str | None = None,
    credential_ref: str | None = None,
    credential_version: str | None = None,
    cursor: Annotated[str | None, Query(max_length=256, pattern=r"^[^|]+[|][^|]+$")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
):
    if start_day > end_day:
        raise HTTPException(422, "开始日期晚于结束日期")
    before = None
    if cursor is not None:
        timestamp, attempt_id = cursor.split("|")
        before = (timestamp, attempt_id)
    rows = usage.details(
        start_day=start_day.isoformat(), end_day=end_day.isoformat(),
        provider_id=provider_id, provider_source=provider_source, model=model,
        purpose=purpose, credential_ref=credential_ref, credential_version=credential_version,
        before=before, limit=limit + 1,
    )
    next_cursor = None
    if len(rows) > limit:
        last = rows[limit - 1]
        next_cursor = f"{last.started_at}|{last.attempt_id}"
    response.headers["Cache-Control"] = "no-store"
    return APIResponse(data=ProviderUsageDetailsDTO(items=rows[:limit], next_cursor=next_cursor), request_id=request_id)
