"""工作区搜索与能力发现；取消、分页和领域状态由搜索服务负责。"""

import asyncio
from typing import Annotated

from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError

from app.abstractions.session_context import (
    SessionContextCursorError,
    SessionContextRevisionChangedError,
    SessionContextSearchBudgetError,
    SessionContextSearchPatternError,
)
from app.api.deps import (
    get_workspace_search_service,
    verify_local_token,
)
from app.api.errors import (
    not_found_http_error,
    session_context_revision_http_error,
    state_conflict_http_error,
)
from app.core.exceptions import NotFoundError
from app.core.execution_identity import require_current_gateway_id
from app.core.resource_uri import ResourceUriGrammarError
from app.core.session_control_thread_catalog.search import (
    ThreadCatalogRevisionChangedError,
)
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.protocol.federation import FederationError
from app.protocol.http_operations import http_operation
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.search import (
    WorkspaceSearchCapabilitiesDTO,
    WorkspaceSearchRequest,
    WorkspaceSearchResultDTO,
)
from app.services.business.search.service import (
    SearchContractError,
    SearchProviderReadError,
    WorkspaceSearchService,
)
from app.services.business.session_navigation.catalog_query import CatalogCursorError
from app.services.business.session_navigation.thread_search import (
    ThreadSearchCursorError,
)
from app.services.business.session_turn_history.workspace_search import (
    WorkspaceMessageSearchCursorError,
)
from app.services.infrastructure.llm_request_log_reader import (
    LLMRequestLogError,
    LLMRequestLogUnavailable,
)
from app.services.infrastructure.resource_platform.navigation_contract import (
    ResourceFileOperationError,
)
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    ResourceUriResolveError,
)
from app.services.infrastructure.rollout_history.errors import (
    InvalidTurnCursorError,
    StaleTurnCursorError,
    StaleTurnReferenceError,
)
from app.services.infrastructure.session_trace.trace_search import TraceSearchError

router = APIRouter(prefix="/search", tags=["search"])


@router.get("/capabilities", response_model=APIResponse[WorkspaceSearchCapabilitiesDTO])
@http_operation("workspace", "read")
async def search_capabilities(
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[WorkspaceSearchService, Depends(get_workspace_search_service)],
):
    return APIResponse(data=service.capabilities(), request_id=request_id)


@router.post("", response_model=APIResponse[WorkspaceSearchResultDTO])
@http_operation("workspace", "read")
async def search_workspace(
    payload: WorkspaceSearchRequest,
    request: Request,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[WorkspaceSearchService, Depends(get_workspace_search_service)],
):
    request_task = asyncio.current_task()
    assert request_task is not None

    async def cancel_disconnected() -> None:
        # 请求体已由 FastAPI 消费；只监听此连接的断开，不轮询业务状态。
        while True:
            if (await request.receive())["type"] == "http.disconnect":
                request_task.cancel()
                return

    disconnected = asyncio.create_task(cancel_disconnected())
    try:
        result = await service.search(payload, gateway_id=require_current_gateway_id("工作区搜索"))
    except asyncio.CancelledError:
        if disconnected.done() and not disconnected.cancelled():
            disconnected.result()
            raise HTTPException(status_code=499, detail={"code": "client_disconnected", "message": "搜索连接已断开，查询已取消"}) from None
        raise
    except SearchContractError as error:
        raise HTTPException(status_code=400, detail={"code": error.code, "message": str(error)}) from error
    except (SessionContextSearchPatternError, SessionContextSearchBudgetError) as error:
        raise HTTPException(status_code=400, detail=error.detail()) from error
    except SessionContextCursorError as error:
        raise HTTPException(status_code=400, detail={**error.detail(), "requery": True}) from error
    except (CatalogCursorError, ThreadSearchCursorError, ThreadCatalogRevisionChangedError) as error:
        raise HTTPException(status_code=409, detail={**error.detail(), "requery": True}) from error
    except WorkspaceMessageSearchCursorError as error:
        raise HTTPException(status_code=400 if error.code == "invalid_turn_cursor" else 409,
                            detail=error.detail()) from error
    except LLMRequestLogUnavailable as error:
        raise HTTPException(status_code=409, detail=error.detail()) from error
    except LLMRequestLogError as error:
        raise HTTPException(status_code=400 if error.code == "invalid_request_log_cursor" else 409,
                            detail={**error.detail(), "requery": error.cursor_rejected}) from error
    except TraceSearchError as error:
        raise HTTPException(status_code=400 if error.code == "invalid_trace_search_cursor" else 409,
                            detail={**error.detail(), "requery": error.cursor_rejected}) from error
    except SearchProviderReadError as error:
        raise HTTPException(status_code=500, detail=error.detail()) from error
    except SessionContextRevisionChangedError as error:
        raise session_context_revision_http_error(error, search=True) from error
    except ResourceUriGrammarError as error:
        raise HTTPException(400, detail={"owner": "resource_uri_grammar", "code": error.reason_code, "message": str(error)}) from error
    except ResourceUriResolveError as error:
        status = 404 if error.reason_code == "unknown_resource" else 403
        raise HTTPException(status, detail={"owner": "resource_uri_resolver", "code": error.reason_code, "message": str(error)}) from error
    except ResourceFileOperationError as error:
        raise HTTPException(400, detail=error.search_detail()) from error
    except FederationError as error:
        raise HTTPException(409, detail=error.to_wire()) from error
    except NotFoundError as error:
        raise not_found_http_error(error) from error
    except InvalidTurnCursorError as error:
        raise HTTPException(status_code=400, detail={"code": "invalid_turn_cursor", "message": str(error), "requery": True}) from error
    except StaleTurnCursorError as error:
        raise HTTPException(status_code=409, detail={**error.detail.model_dump(mode="json"), "requery": True}) from error
    except StaleTurnReferenceError as error:
        raise HTTPException(status_code=409, detail=error.detail.model_dump(mode="json")) from error
    except SessionDeletionPendingError as error:
        raise state_conflict_http_error(error) from error
    except ValidationError:
        raise
    except TimeoutError as error:
        raise HTTPException(status_code=409, detail={"code": "deadline", "message": str(error), "retryable": True}) from error
    finally:
        disconnected.cancel()
        await asyncio.gather(disconnected, return_exceptions=True)
        if not disconnected.cancelled():
            disconnected.result()
    # TODO：16.18 迁齐其余原 owner 的具名异常与信息／警告合同。
    return APIResponse(data=result, request_id=request_id)
