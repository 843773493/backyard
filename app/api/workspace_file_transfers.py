"""统一文件传输的 HTTP 适配。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import aclosing
from hmac import compare_digest
from typing import Annotated

import httpx
from backyard_plugin_sdk.http import (
    get_request_id,
    verify_local_control_request,
    verify_runtime_control_token,
)
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.api.deps import get_workspace_service
from app.api.workspace_file_response import file_operation_http_error
from app.core.exceptions import ForbiddenError
from app.core.execution_identity import (
    require_current_gateway_id,
    require_current_navigation_actor,
)
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.core.shielded_cleanup import run_sync_shielded
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_MEDIA_TYPE,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.protocol.http_operations import http_operation
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.workspace import WorkspaceFileScope
from app.schemas.internal_v2.workspace_file_operations import (
    WorkspaceFileOperationReceiptDTO,
)
from app.schemas.internal_v2.workspace_file_transfers import (
    COPY_PARTY_PASSWORD_HEADER,
    COPY_PARTY_URL_HEADER,
    AttachmentTransferFromFile,
    AttachmentUploadReceipt,
    AttachmentUploadStart,
    TransferClient,
    UploadHash,
    WorkspaceServerCopy,
    WorkspaceServerTransferStart,
    WorkspaceUploadClaim,
    WorkspaceUploadStart,
    server_file_source,
)
from app.services.infrastructure.file_transfers.content import (
    UploadIntegrityError,
)
from app.services.infrastructure.file_transfers.reception import ReceptionConflictError
from app.services.infrastructure.file_transfers.up2k import (
    Up2kEndpoint,
    UploadUpstreamError,
)
from app.services.infrastructure.workspace_files.store import (
    AttachmentTransferRecord,
    WorkspaceFileOperationConflictError,
    digest,
)
from app.services.infrastructure.workspace_service import WorkspaceService

router = APIRouter(
    prefix="/workspace/files/transfers", tags=["workspace"],
    dependencies=[Depends(verify_local_control_request), Depends(verify_runtime_control_token)],
)


def _file_transfer_actor() -> str:
    return require_current_navigation_actor("工作区文件传输")


def _up2k_endpoint(
    url: Annotated[str, Header(alias=COPY_PARTY_URL_HEADER)],
    password: Annotated[str, Header(alias=COPY_PARTY_PASSWORD_HEADER)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> Up2kEndpoint:
    return Up2kEndpoint(url, password, request_id)


TransferWorkspace = Annotated[WorkspaceService, Depends(get_workspace_service)]
TransferActor = Annotated[str, Depends(_file_transfer_actor)]
TransferRequestId = Annotated[str, Depends(get_request_id)]
TransferEndpoint = Annotated[Up2kEndpoint, Depends(_up2k_endpoint)]
TransferSender = Annotated[TransferClient, Header(alias="X-Backyard-Upload-Sender")]
_TRANSFER_ERRORS = (ForbiddenError, OSError, ValueError, KeyError, WorkspaceFileOperationConflictError,
                    ReceptionConflictError, SessionDeletionPendingError, UploadIntegrityError, UploadUpstreamError)
TransferReceipt = APIResponse[WorkspaceFileOperationReceiptDTO | AttachmentUploadReceipt]
AttachmentResultKey = Annotated[TransferClient | None, Header(alias="X-Backyard-Attachment-Result-Key")]


def _public_receipt(receipt: WorkspaceFileOperationReceiptDTO | AttachmentUploadReceipt):
    if isinstance(receipt, AttachmentUploadReceipt):
        return receipt.model_copy(update={"result": None})
    return receipt


@router.post("", status_code=202, response_model=APIResponse[WorkspaceFileOperationReceiptDTO])
@http_operation("workspace", "write")
async def begin_file_transfer(
    payload: WorkspaceUploadStart, workspace: TransferWorkspace, actor: TransferActor, request_id: TransferRequestId,
    path: str = "", scope: WorkspaceFileScope = "workspace",
):
    try:
        if payload.server_source is not None:
            source = server_file_source(payload.server_source)
            owner = (require_current_gateway_id("服务器源注册") if actor == "local"
                     else actor.removeprefix("federation:"))
            if source.gateway_authority != owner:
                raise ForbiddenError("服务器源的 Gateway 与已认证主体不一致")
        result = await workspace.file_operations.upload_receiver.begin(path, scope, payload, actor)
    except _TRANSFER_ERRORS as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post("/attachments", status_code=202, response_model=APIResponse[AttachmentUploadReceipt])
@http_operation("workspace", "write")
async def begin_attachment_transfer(
    payload: AttachmentUploadStart, workspace: TransferWorkspace, actor: TransferActor, request_id: TransferRequestId,
):
    try:
        result = await workspace.file_operations.upload_receiver.attachment_transfers.begin(payload, actor)
    except _TRANSFER_ERRORS as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=_public_receipt(result), request_id=request_id)


@router.post("/attachments/from-file", response_model=APIResponse[AttachmentUploadReceipt])
@http_operation("workspace", "write")
async def begin_attachment_from_file(
    payload: AttachmentTransferFromFile, workspace: TransferWorkspace, actor: TransferActor, request_id: TransferRequestId,
):
    try:
        result = await workspace.file_operations.upload_receiver.attachment_transfers.begin_from_file(
            payload, lambda: workspace.prepare_file_download(path=payload.source, archive_directory=False),
            actor, require_current_gateway_id("工作区文件附件交付"), request_id,
        )
    except _TRANSFER_ERRORS as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=_public_receipt(result), request_id=request_id)


@router.post("/server", status_code=202, response_model=APIResponse[WorkspaceFileOperationReceiptDTO])
@http_operation("workspace", "write")
async def begin_server_file_transfer(
    payload: WorkspaceServerTransferStart, workspace: TransferWorkspace, actor: TransferActor, request_id: TransferRequestId,
):
    if actor != "local":
        raise HTTPException(403, "服务器源提交必须使用源 Gateway 的本地身份")
    try:
        result = await workspace.file_operations.server_sender.begin(
            payload, local_gateway=require_current_gateway_id("服务器文件传输"), request_id=request_id,
        )
    except httpx.HTTPStatusError as error:
        status = error.response.status_code
        if status not in {400, 401, 403, 404, 409, 422, 503}:
            status = 502
        raise HTTPException(status, f"目标 Gateway 拒绝服务器源传输（HTTP {error.response.status_code}）") from error
    except httpx.RequestError as error:
        raise HTTPException(502, "无法访问服务器源传输的固定目标 Gateway") from error
    except _TRANSFER_ERRORS as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post("/server-copy", status_code=202, response_model=APIResponse[WorkspaceFileOperationReceiptDTO])
@http_operation("workspace", "write")
async def begin_same_host_file_copy(
    payload: WorkspaceServerCopy, workspace: TransferWorkspace, actor: TransferActor, request_id: TransferRequestId,
):
    gateway = require_current_gateway_id("同主机文件复制")
    if actor != "local" or payload.target_gateway != gateway or server_file_source(payload.source_uri).gateway_authority != gateway:
        raise HTTPException(403, "同主机文件复制只接受原 Gateway 两端的本地身份")
    key = payload.intent.directory_key
    try:
        result = await workspace.file_operations.enqueue(
            kind="copy", directory_path=key.path, scope=key.scope, intent=payload.intent, actor=actor, data={
                "source_path": payload.native_source, "source_scope": "filesystem",
                "transfer": {"client_id": payload.client_id, "files": [], "progress": {},
                             "server_source": payload.source_uri, "source_version": payload.source_version},
            },
        )
    except _TRANSFER_ERRORS as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post("/{operation_id}/claim")
@http_operation("workspace", "write")
async def claim_file_transfer(
    operation_id: str, payload: WorkspaceUploadClaim, workspace: TransferWorkspace,
    actor: TransferActor, request_id: TransferRequestId,
):
    receiver = workspace.file_operations.upload_receiver
    try:
        async with receiver.lock(operation_id):
            record = receiver.get(operation_id, actor)
            await receiver.attachment_transfers.admit(record)
            sender = await run_sync_shielded(receiver.claim, record, payload.files, actor,
                                             resume=payload.resume, retry_path=payload.retry_path)
    except _TRANSFER_ERRORS as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data={"sender": sender}, request_id=request_id)


@router.post("/{operation_id}/parts/{index}/handshake")
@http_operation("workspace", "write")
async def handshake_file_transfer(
    operation_id: str, index: int, workspace: TransferWorkspace, actor: TransferActor,
    sender: TransferSender, endpoint: TransferEndpoint, request_id: TransferRequestId,
):
    receiver = workspace.file_operations.upload_receiver
    try:
        async with receiver.lock(operation_id):
            record = receiver.get(operation_id, actor)
            await run_sync_shielded(receiver.require_receiving, record, sender, actor)
            await receiver.attachment_transfers.admit(record)
            missing = await receiver.handshake(record, index, endpoint)
    except _TRANSFER_ERRORS as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data={"missing": missing}, request_id=request_id)


@router.post("/{operation_id}/parts/{index}/chunk")
@http_operation("workspace", "write")
async def upload_file_transfer_chunk(
    operation_id: str, index: int, request: Request, workspace: TransferWorkspace, actor: TransferActor,
    sender: TransferSender, endpoint: TransferEndpoint, request_id: TransferRequestId,
    chunk_hash: Annotated[UploadHash, Header(alias="X-Backyard-Upload-Hash")],
    length: Annotated[int, Header(alias="Content-Length", ge=1)],
):
    receiver = workspace.file_operations.upload_receiver
    try:
        async with receiver.lock(operation_id):
            record = receiver.get(operation_id, actor)
            await run_sync_shielded(receiver.require_receiving, record, sender, actor)
            await receiver.attachment_transfers.admit(record)
            await receiver.chunk(record, index, chunk_hash, length, request.stream(), endpoint)
    except _TRANSFER_ERRORS as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data={"confirmed": chunk_hash}, request_id=request_id)


@router.post("/{operation_id}/complete", response_model=TransferReceipt)
@http_operation("workspace", "write")
async def complete_file_transfer(
    operation_id: str, workspace: TransferWorkspace, actor: TransferActor,
    sender: TransferSender, request_id: TransferRequestId,
):
    receiver = workspace.file_operations.upload_receiver
    try:
        async with receiver.lock(operation_id):
            record = receiver.get(operation_id, actor)
            if record.state in ("receiving", "paused"):
                await receiver.attachment_transfers.admit(record)
                await run_sync_shielded(receiver.require_receiving, record, sender, actor)
                result = await receiver.ready(record, require_current_gateway_id("文件传输发布"), request_id)
            elif record.state == "processing":
                result = await receiver.ready(record, require_current_gateway_id("文件传输交付"), request_id)
            else:
                result = record.receipt
    except _TRANSFER_ERRORS as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=_public_receipt(result), request_id=request_id)


@router.get("")
@http_operation("workspace", "read")
async def list_file_transfers(workspace: TransferWorkspace, actor: TransferActor, request_id: TransferRequestId,
                              before: Annotated[int | None, Query(gt=0)] = None):
    result = await workspace.file_operations.upload_receiver.observation_snapshot(actor, before)
    return APIResponse(data=result, request_id=request_id)


@router.get("/events", response_class=StreamingResponse)
@http_operation("workspace", "subscribe")
async def file_transfer_events(workspace: TransferWorkspace, actor: TransferActor):
    owner = workspace.file_operations
    receiver = owner.upload_receiver

    async def events() -> AsyncIterator[str]:
        try:
            async with aclosing(owner.transfer_changes.subscribe()) as source:
                async for sequence, operation_ids in source:
                    owner.require_ready()
                    batch = None if operation_ids is None else await receiver.observed_changes(sequence, operation_ids)
                    if batch is None:
                        snapshot = await receiver.observation_snapshot(actor)
                        yield encode_event("snapshot_begin", None)
                        for item in snapshot["items"]:
                            yield encode_event("snapshot_item", item)
                        yield encode_event("snapshot_end", {"before": snapshot["before"]})
                        continue
                    for record_actor, view in batch:
                        if actor == "local" or record_actor == actor:
                            yield encode_event("transfer", view)
        finally:
            receiver.release_observation()

    return StreamingResponse(
        stream_events_with_heartbeat(events(), heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS,
                                     close_source_on_exit=True),
        media_type=EVENT_MEDIA_TYPE, headers=EVENT_NO_CACHE_HEADERS,
    )


@router.get("/{operation_id}", response_model=TransferReceipt)
@http_operation("workspace", "read")
async def get_file_transfer(
    operation_id: str, workspace: TransferWorkspace, actor: TransferActor, request_id: TransferRequestId,
    result_key: AttachmentResultKey = None,
):
    receiver = workspace.file_operations.upload_receiver
    try:
        record = await receiver.observe_transfer(operation_id, actor)
        result = _public_receipt(record.receipt)
        if isinstance(record, AttachmentTransferRecord) and result_key is not None:
            if not compare_digest(record.payload["result_key_hash"], digest(result_key)):
                raise ForbiddenError("附件传输结果不属于当前草稿")
            await receiver.attachment_transfers.admit(record)
            if record.state == "committed":
                outcome, reference = await run_sync_shielded(receiver.attachment_transfers.outcome, record)
                if outcome == "published" and reference is None:
                    raise FileNotFoundError("该上传的草稿附件已经释放")
                if reference is None:
                    raise RuntimeError("已完成的附件传输缺少原件发布记录")
                result = result.model_copy(update={"result": reference})
    except _TRANSFER_ERRORS as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/{operation_id}/details")
@http_operation("workspace", "read")
async def get_file_transfer_details(
    operation_id: str, workspace: TransferWorkspace, actor: TransferActor, request_id: TransferRequestId,
):
    owner = workspace.file_operations
    try:
        record = await owner.upload_receiver.observe_transfer(operation_id, actor)
        result = owner.store.transfer_view(record.payload, record.receipt)
        if "intent" in record.payload:
            result["intent"] = record.payload["intent"]
    except _TRANSFER_ERRORS as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post("/{operation_id}/pause", response_model=TransferReceipt)
@http_operation("workspace", "write")
async def pause_file_transfer(
    operation_id: str, workspace: TransferWorkspace,
    actor: TransferActor, request_id: TransferRequestId,
):
    receiver = workspace.file_operations.upload_receiver
    try:
        async with receiver.lock(operation_id):
            record = receiver.get(operation_id, actor)
            result = await run_sync_shielded(receiver.request_pause, record)
    except _TRANSFER_ERRORS as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=_public_receipt(result), request_id=request_id)


@router.post("/{operation_id}/source-stopped", response_model=TransferReceipt)
@http_operation("workspace", "write")
async def stop_server_file_source(
    operation_id: str, workspace: TransferWorkspace, actor: TransferActor, sender: TransferSender,
    request_id: TransferRequestId,
):
    receiver = workspace.file_operations.upload_receiver
    try:
        async with receiver.lock(operation_id):
            record = receiver.get(operation_id, actor)
            result = await run_sync_shielded(receiver.sender_stopped, record, sender, actor)
    except _TRANSFER_ERRORS as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=_public_receipt(result), request_id=request_id)


@router.post("/{operation_id}/cancel", response_model=TransferReceipt)
@http_operation("workspace", "write")
async def cancel_file_transfer(
    operation_id: str, request: Request, workspace: TransferWorkspace, actor: TransferActor,
    request_id: TransferRequestId,
):
    receiver = workspace.file_operations.upload_receiver
    url, password = request.headers.get(COPY_PARTY_URL_HEADER), request.headers.get(COPY_PARTY_PASSWORD_HEADER)
    endpoint = _up2k_endpoint(url, password, request_id) if url and password else None
    try:
        async with receiver.lock(operation_id):
            result = await receiver.cancel(receiver.get(operation_id, actor), endpoint)
    except _TRANSFER_ERRORS as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=_public_receipt(result), request_id=request_id)
