"""用户文件管理和从本机向生效来源逐项复制的公开合同。"""

from typing import Annotated, Literal

from pydantic import BaseModel, Field

from app.schemas.canonical_params import CanonicalGatewayId

Resource = Literal["memory", "skills", "instructions"]
FileKind = Literal["skills", "instructions"]
OperationId = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")]


class GatewayUserDataImportItemDTO(BaseModel, extra="forbid", frozen=True):
    operation_id: OperationId
    kind: Resource
    name: str
    source_text: str | None
    target_text: str | None
    preview_token: str | None
    state: Literal["create", "conflict", "excluded", "readonly", "committed", "unknown", "unchanged"]
    reason: str | None = None


class GatewayUserDataImportPreviewDTO(BaseModel, extra="forbid", frozen=True):
    gateway_id: CanonicalGatewayId
    target_gateway_id: CanonicalGatewayId
    connection_id: str
    items: list[GatewayUserDataImportItemDTO]


class GatewayUserDataImportConfirmRequest(BaseModel, extra="forbid", frozen=True, strict=True):
    operation_id: OperationId
    preview_token: str = Field(min_length=1, max_length=256)
    replace: bool


class GatewayUserDataImportResultDTO(BaseModel, extra="forbid", frozen=True):
    operation_id: OperationId
    state: Literal["committed", "skipped", "conflict", "failed", "unknown"]
    reason: str | None = None
    target_id: str | None = None


class GatewayUserDataFileDTO(BaseModel, extra="forbid", frozen=True):
    name: str
    text: str | None
    revision: str
    writable: bool
    reason: str | None = None


class GatewayUserDataFilesDTO(BaseModel, extra="forbid", frozen=True):
    gateway_id: CanonicalGatewayId
    target_gateway_id: CanonicalGatewayId
    kind: Resource
    files: list[GatewayUserDataFileDTO]


class GatewayUserDataFileSaveRequest(BaseModel, extra="forbid", frozen=True, strict=True):
    kind: FileKind
    name: str = Field(min_length=1, max_length=64)
    text: str = Field(max_length=524288)
    revision: str = Field(min_length=1, max_length=256)
    operation_id: OperationId
