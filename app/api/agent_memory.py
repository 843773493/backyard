"""由 Gateway 向目标 Workspace 交付记忆操作。"""

from typing import Annotated

from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, Header, HTTPException, Path

from app.api.deps import get_agent_memory_service, verify_local_token
from app.protocol.gateway_http import MEMORY_ACTOR_HEADER
from app.schemas.canonical_params import CanonicalGatewayId
from app.schemas.internal_v2.agent_memory import (
    HistoryMemoryPublication,
    HistoryMemoryWithdrawal,
    MemoryMutation,
    MemoryRead,
    MemoryResult,
    MemoryWriteReceipt,
)
from app.schemas.internal_v2.common import APIResponse
from app.services.business.agent_memory_service import AgentMemoryService
from app.services.infrastructure.agent_memory.store import MemoryWriteConflict

router = APIRouter(prefix="/agent-memory", tags=["agent-memory"])
_AuthenticatedActor = Annotated[CanonicalGatewayId, Header(alias=MEMORY_ACTOR_HEADER)]
_OperationId = Annotated[str, Path(pattern=r"^[a-zA-Z0-9_-]{1,128}$")]


@router.post("/read")
async def read_memory(
    payload: MemoryRead, _: Annotated[str, Depends(verify_local_token)], _actor: _AuthenticatedActor,
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[AgentMemoryService, Depends(get_agent_memory_service)],
) -> APIResponse[MemoryResult]:
    try:
        result = await service.read(payload.memory_id)
    except KeyError as error:
        raise HTTPException(404, detail=str(error)) from error
    return APIResponse(data=MemoryResult(result), request_id=request_id)


@router.post("/writes/{operation_id}", response_model_exclude_unset=True)
async def apply_memory_write(
    operation_id: _OperationId, payload: MemoryMutation, _: Annotated[str, Depends(verify_local_token)],
    actor: _AuthenticatedActor, request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[AgentMemoryService, Depends(get_agent_memory_service)],
) -> APIResponse[MemoryWriteReceipt]:
    try:
        result = await service.accept_write(actor, operation_id, payload)
    except MemoryWriteConflict as error:
        raise HTTPException(409, detail=str(error)) from error
    except (KeyError, ValueError) as error:
        raise HTTPException(400, detail=str(error)) from error
    return APIResponse(data=MemoryWriteReceipt.model_validate(result), request_id=request_id)


@router.get("/writes/{operation_id}", response_model_exclude_unset=True)
async def get_memory_write_receipt(
    operation_id: _OperationId, _: Annotated[str, Depends(verify_local_token)], actor: _AuthenticatedActor,
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[AgentMemoryService, Depends(get_agent_memory_service)],
) -> APIResponse[MemoryWriteReceipt]:
    result = await service.write_receipt(actor, operation_id)
    receipt = MemoryWriteReceipt.model_validate(result) if result is not None else MemoryWriteReceipt(status="unknown")
    return APIResponse(data=receipt, request_id=request_id)


@router.post("/publications/{action_id}")
async def apply_history_publication(
    action_id: _OperationId, payload: HistoryMemoryPublication, _: Annotated[str, Depends(verify_local_token)],
    actor: _AuthenticatedActor, request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[AgentMemoryService, Depends(get_agent_memory_service)],
) -> APIResponse[MemoryResult]:
    try:
        revision = await service.receive_publication(actor, action_id, payload)
    except MemoryWriteConflict as error:
        raise HTTPException(409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from error
    return APIResponse(data=MemoryResult({"revision": revision}), request_id=request_id)


@router.get("/publications/{action_id}")
async def get_history_publication_receipt(
    action_id: _OperationId, _: Annotated[str, Depends(verify_local_token)], actor: _AuthenticatedActor,
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[AgentMemoryService, Depends(get_agent_memory_service)],
) -> APIResponse[MemoryResult]:
    revision = await service.receive_publication_revision(actor, action_id)
    return APIResponse(data=MemoryResult({"revision": revision}), request_id=request_id)


@router.post("/publications/{action_id}/withdraw")
async def withdraw_history_publication(
    action_id: _OperationId, payload: HistoryMemoryWithdrawal, _: Annotated[str, Depends(verify_local_token)],
    actor: _AuthenticatedActor, request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[AgentMemoryService, Depends(get_agent_memory_service)],
) -> APIResponse[MemoryResult]:
    try:
        await service.receive_withdrawal(actor, action_id, payload.source)
    except MemoryWriteConflict as error:
        raise HTTPException(409, detail=str(error)) from error
    return APIResponse(data=MemoryResult({"status": "committed"}), request_id=request_id)
