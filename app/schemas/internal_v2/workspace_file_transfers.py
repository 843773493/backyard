"""普通文件的固定 up2k 接收清单与送达确认。"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.core.resource_uri import parse_resource_uri
from app.schemas.canonical_params import (
    CanonicalGatewayId,
    CanonicalSessionId,
    CanonicalThreadId,
)
from app.schemas.internal_v2.message import AttachmentRef
from app.schemas.internal_v2.session_navigation.operations import validate_operation_id
from app.schemas.internal_v2.workspace_file_operations import (
    WorkspaceFileMutationIntentDTO,
)
from app.services.infrastructure.file_transfers.up2k import upload_chunk_size

COPY_PARTY_URL_HEADER = "x-boxteam-internal-upload-url"
COPY_PARTY_PASSWORD_HEADER = "x-boxteam-internal-upload-password"
UPLOAD_PUBLICATION_AUTH_PATH = "/api/gateway/files/authorize-publication"
UploadHash = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{44}$")]
TransferClient = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{16,80}$")]
UploadPath = Annotated[str, StringConstraints(max_length=4096)]
SourceVersion = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class WorkspaceUploadFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: UploadPath
    size: int = Field(ge=0, le=2**40)
    hashes: list[UploadHash] = Field(max_length=4096)

    @model_validator(mode="after")
    def check_chunk_count(self):
        size = upload_chunk_size(self.size)
        if len(self.hashes) != (self.size + size - 1) // size:
            raise ValueError("分片清单与文件长度不符")
        return self


class WorkspaceUploadStart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: WorkspaceFileMutationIntentDTO
    client_id: TransferClient
    files: list[WorkspaceUploadFile] = Field(max_length=100)
    empty_directories: list[UploadPath] = Field(default_factory=list, max_length=100)
    server_source: str | None = None
    source_version: SourceVersion | None = None

    @model_validator(mode="after")
    def check_entry_count(self):
        if not 1 <= len(self.files) + len(self.empty_directories) <= 100:
            raise ValueError("传输应包含 1 至 100 个文件或空目录")
        if self.server_source is not None:
            server_file_source(self.server_source)
        if (self.server_source is None) != (self.source_version is None):
            raise ValueError("服务器源及其版本必须同时登记")
        return self


class WorkspaceUploadClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_id: TransferClient
    files: list[WorkspaceUploadFile] = Field(max_length=100)
    resume: bool = False
    retry_path: str | None = None


class AttachmentTransferIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation_id: str
    client_id: TransferClient
    result_key: TransferClient
    session_id: CanonicalSessionId
    thread_id: CanonicalThreadId
    @model_validator(mode="after")
    def check_operation_id(self):
        validate_operation_id(self.operation_id)
        return self


class AttachmentUploadStart(AttachmentTransferIntent):
    file: WorkspaceUploadFile
    content_type: str = Field(min_length=1, max_length=255)


class AttachmentTransferFromFile(AttachmentTransferIntent):
    source: str = Field(min_length=1, max_length=4096)
    name: str = Field(min_length=1, max_length=255)
    content_type: str | None = Field(default=None, min_length=1, max_length=255)


class AttachmentUploadReceipt(BaseModel):
    operation_id: str
    kind: Literal["attachment"] = "attachment"
    state: Literal["receiving", "paused", "processing", "committed", "cancelled", "rejected"]
    receipt_revision: int
    queue_seq: int
    result: AttachmentRef | None = None
    error_code: str | None = None
    error_detail: str | None = None


def server_file_source(uri: str):
    source = parse_resource_uri(uri)
    if source.kind != "files" or source.scope != "workspace" or source.gateway_authority is None:
        raise ValueError("服务器源必须使用带 Gateway 身份的普通工作区文件 URI")
    if len(source.tail_segments) < 2:
        raise ValueError("服务器源必须指向工作区内的文件或目录")
    return source


class WorkspaceServerTransferStart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: WorkspaceFileMutationIntentDTO
    client_id: TransferClient
    source_uri: str
    target_gateway: CanonicalGatewayId
    resume: bool = False
    retry_path: str | None = None

    @model_validator(mode="after")
    def check_source(self):
        server_file_source(self.source_uri)
        return self


class WorkspaceServerCopy(WorkspaceServerTransferStart):
    native_source: str
    source_version: SourceVersion
