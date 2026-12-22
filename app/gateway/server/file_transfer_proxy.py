"""工作区文件传输的 Gateway 授权及本机接收服务接线。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from backyard_plugin_sdk.http import verify_local_control_request
from fastapi import APIRouter, Depends, HTTPException, Request, Response

from app.core.gateway_credentials import get_gateway_local_token
from app.core.path_utils import get_gateway_root
from app.domain.file_transfer import UPLOAD_LONG_REQUEST_SECONDS
from app.gateway.auth import (
    GatewayAuthContext,
    require_federation_capability,
    verify_gateway_token,
)
from app.gateway.credentials import FederationCredentialStore
from app.gateway.federation.policy import Capability
from app.gateway.proxy_upstream import UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS
from app.gateway.registry import WorkspaceTarget
from app.gateway.routes._shared import get_registry
from app.gateway.runtime.workspace_uploads import WorkspaceUploadProcesses
from app.schemas.canonical_params import CanonicalWorkspaceId
from app.schemas.internal_v2.workspace_file_transfers import (
    COPY_PARTY_PASSWORD_HEADER,
    COPY_PARTY_URL_HEADER,
    UPLOAD_PUBLICATION_AUTH_PATH,
)

router = APIRouter()
logger = logging.getLogger(__name__)
RECEIVER_HEADERS = {COPY_PARTY_URL_HEADER, COPY_PARTY_PASSWORD_HEADER}


@dataclass(frozen=True, slots=True)
class FileTransferProxyPolicy:
    capabilities: tuple[Capability, ...]
    stream_request_capability: Capability | None
    streaming_client: bool
    timeout_seconds: float
    receiver: Literal["ensure", "running"] | None

    async def native_headers(
        self, request: Request, target: WorkspaceTarget, forwarded: dict[str, str],
    ) -> dict[str, str]:
        headers = {name: value for name, value in forwarded.items()
                   if name.lower() not in {"x-local-token", "origin", "sec-fetch-site"}}
        headers["X-Local-Token"] = get_gateway_local_token()
        if self.receiver is None:
            return headers
        processes: WorkspaceUploadProcesses = request.app.state.workspace_upload_processes
        if self.receiver == "running":
            endpoint = await processes.running_endpoint(target.workspace_id)
        else:
            if target.root_path is None:
                raise HTTPException(503, "工作区没有可用的本机上传卷")
            try:
                endpoint = await processes.endpoint(target.workspace_id, Path(target.root_path))
            except (OSError, RuntimeError, TimeoutError) as error:
                logger.exception("私有文件接收服务未就绪: workspace_id=%s", target.workspace_id)
                raise HTTPException(503, "目标 Gateway 的私有文件接收服务不可用") from error
        if endpoint is not None:
            headers[COPY_PARTY_URL_HEADER], headers[COPY_PARTY_PASSWORD_HEADER] = endpoint
        return headers


def file_transfer_policy(request: Request, segments: list[str]) -> FileTransferProxyPolicy | None:
    if segments[:3] != ["workspace", "files", "transfers"]:
        return None
    operation = segments[3:]
    capabilities: list[Capability] = ["read" if request.method == "GET" else "file_write"]
    if operation == ["attachments", "from-file"]:
        capabilities.append("read")
    if "x-backyard-attachment-result-key" in request.headers:
        capabilities.append("file_write")
    receiver: Literal["ensure", "running"] | None = None
    chunk = complete = False
    if request.method == "POST":
        if len(operation) == 4 and operation[1] == "parts" and operation[3] in {"handshake", "chunk"}:
            receiver = "ensure"
            chunk = operation[3] == "chunk"
        elif len(operation) == 2:
            complete = operation[1] == "complete"
            if operation[1] == "cancel":
                receiver = "running"
    streaming = chunk or complete
    return FileTransferProxyPolicy(
        capabilities=tuple(dict.fromkeys(capabilities)),
        stream_request_capability="file_write" if chunk else None,
        streaming_client=streaming,
        timeout_seconds=UPLOAD_LONG_REQUEST_SECONDS if streaming else UPSTREAM_RESPONSE_HEADERS_TIMEOUT_SECONDS,
        receiver=receiver,
    )


@router.get(UPLOAD_PUBLICATION_AUTH_PATH, status_code=204, include_in_schema=False,
            dependencies=[Depends(verify_gateway_token), Depends(verify_local_control_request)])
def authorize_file_transfer_publication(
    request: Request, workspace_id: CanonicalWorkspaceId, gateway_id: str, peer_gateway_id: str,
    require_source_read: bool = False,
) -> Response:
    registry = get_registry(request)
    if registry.gateway_id != gateway_id:
        raise HTTPException(403, "文件发布必须交给原目标 Gateway 核验")
    try:
        target = registry.resolve_request_target(workspace_id, gateway_id)
    except LookupError as error:
        raise HTTPException(404, "原目标工作区已注销") from error
    if target.connection_kind != "local":
        raise HTTPException(403, "文件发布只能由目标工作区核验")
    credentials = FederationCredentialStore(storage_path=get_gateway_root() / "credentials/federation.json")
    if not any(value.peer_gateway_id == peer_gateway_id for value in credentials.list_valid()):
        raise HTTPException(403, "文件上传主体的联邦凭据已撤销或过期")
    actor = GatewayAuthContext(kind="federation", peer_gateway_id=peer_gateway_id)
    require_federation_capability(request, actor, "file_write")
    if require_source_read:
        require_federation_capability(request, actor, "read")
    return Response(status_code=204)
