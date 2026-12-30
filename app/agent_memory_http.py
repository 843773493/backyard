"""两种记忆库共用请求和回执合同，选路、身份核验及实例装配归宿主。"""

from collections.abc import Callable
from typing import Annotated

from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException, Path, Response

from app.protocol.http_operations import http_operation
from app.schemas.internal_v2.agent_memory import (
    MEMORY_CONTRIBUTION_ID_PATTERN,
    MEMORY_OPERATION_ID_PATTERN,
    HistoryMemoryPublication,
    HistoryMemoryWithdrawal,
    MemoryMutation,
    MemoryRead,
    MemoryResult,
    MemoryWriteReceipt,
)
from app.schemas.internal_v2.common import APIResponse
from app.services.business.agent_memory_receiver import MemoryReceiver
from app.services.infrastructure.agent_memory.store import MemoryWriteConflict

MemoryEndpoint = tuple[MemoryReceiver, str] | Response
_OperationId = Annotated[str, Path(pattern=MEMORY_OPERATION_ID_PATTERN)]
_RequestId = Annotated[str, Depends(get_request_id)]


def _rejected(error: ValueError | KeyError) -> HTTPException:
    if isinstance(error, MemoryWriteConflict):
        status, reason = 409, "conflict"
    elif isinstance(error, KeyError):
        status, reason = 404, "missing"
    else:
        status, reason = 400, "invalid"
    return HTTPException(status, {"owner": "agent_memory", "reason": reason, "message": str(error)})


def memory_router(endpoint: Callable, *, prefix: str) -> APIRouter:
    router = APIRouter(prefix=prefix, tags=["agent-memory"])
    Endpoint = Annotated[MemoryEndpoint, Depends(endpoint)]

    @router.post("/read")
    @http_operation("owner", "read")
    async def read_memory(payload: MemoryRead, target: Endpoint, request_id: _RequestId) -> APIResponse[MemoryResult]:
        if isinstance(target, Response):
            return target
        receiver, _ = target
        try:
            result = await receiver.read(payload.memory_id)
        except KeyError as error:
            raise _rejected(error) from error
        return APIResponse(data=MemoryResult(result), request_id=request_id)

    @router.post("/writes/{operation_id}", response_model_exclude_unset=True)
    @http_operation("owner", "write")
    async def apply_memory_write(
        operation_id: _OperationId, payload: MemoryMutation, target: Endpoint, request_id: _RequestId,
    ) -> APIResponse[MemoryWriteReceipt]:
        if isinstance(target, Response):
            return target
        receiver, actor = target
        try:
            result = await receiver.accept_write(actor, operation_id, payload)
        except (KeyError, ValueError) as error:
            raise _rejected(error) from error
        return APIResponse(data=MemoryWriteReceipt.model_validate(result), request_id=request_id)

    @router.get("/writes/{operation_id}", response_model_exclude_unset=True)
    @http_operation("owner", "receipt")
    async def get_memory_write_receipt(
        operation_id: _OperationId, target: Endpoint, request_id: _RequestId,
    ) -> APIResponse[MemoryWriteReceipt]:
        if isinstance(target, Response):
            return target
        receiver, actor = target
        result = await receiver.write_receipt(actor, operation_id)
        receipt = MemoryWriteReceipt.model_validate(result) if result is not None else MemoryWriteReceipt(status="unknown")
        return APIResponse(data=receipt, request_id=request_id)

    @router.post("/publications/{action_id}")
    @http_operation("owner", "write")
    async def apply_history_publication(
        action_id: _OperationId, payload: HistoryMemoryPublication, target: Endpoint, request_id: _RequestId,
    ) -> APIResponse[MemoryResult]:
        if isinstance(target, Response):
            return target
        receiver, actor = target
        try:
            revision = await receiver.receive_publication(actor, action_id, payload)
        except ValueError as error:
            raise _rejected(error) from error
        return APIResponse(data=MemoryResult({"revision": revision}), request_id=request_id)

    @router.get("/publications/{action_id}")
    @http_operation("owner", "receipt")
    async def get_history_publication_receipt(
        action_id: _OperationId, target: Endpoint, request_id: _RequestId,
    ) -> APIResponse[MemoryResult]:
        if isinstance(target, Response):
            return target
        receiver, actor = target
        revision = await receiver.receive_publication_revision(actor, action_id)
        return APIResponse(data=MemoryResult({"revision": revision}), request_id=request_id)

    @router.post("/publications/{action_id}/withdraw")
    @http_operation("owner", "write")
    async def withdraw_history_publication(
        action_id: _OperationId, payload: HistoryMemoryWithdrawal, target: Endpoint, request_id: _RequestId,
    ) -> APIResponse[MemoryResult]:
        if isinstance(target, Response):
            return target
        receiver, actor = target
        try:
            await receiver.receive_withdrawal(actor, action_id, payload.contribution_id)
        except ValueError as error:
            raise _rejected(error) from error
        return APIResponse(data=MemoryResult({"status": "committed"}), request_id=request_id)

    @router.get("/publications/{action_id}/withdraw/{contribution_id}")
    @http_operation("owner", "receipt")
    async def get_history_withdrawal_receipt(
        action_id: _OperationId, contribution_id: Annotated[str, Path(pattern=MEMORY_CONTRIBUTION_ID_PATTERN)], target: Endpoint, request_id: _RequestId,
    ) -> APIResponse[MemoryResult]:
        if isinstance(target, Response):
            return target
        receiver, actor = target
        committed = await receiver.withdrawal_receipt(actor, action_id, contribution_id)
        return APIResponse(data=MemoryResult({"status": "committed" if committed else "unknown"}), request_id=request_id)

    return router
