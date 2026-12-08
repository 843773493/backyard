"""压缩策略目录的公开请求与响应合同。"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
NonEmptyString = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=256),
]


class _StrictDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CompactionCatalogStateDTO(_StrictDTO):
    generation: int = Field(ge=0)
    source: Literal["builtin", "catalog"]
    source_id: str
    revision: str
    content_hash: Digest
    match_hash: Digest | None = None
    adopted_at: datetime | None = None


class CompactionCatalogStatusDTO(_StrictDTO):
    state: CompactionCatalogStateDTO
    trusted_source_ids: list[str]
    remote_available: bool
    explicit_apply_fraction: float | None = Field(default=None, ge=0.60, le=0.99)
    verifiable_endpoint_count: int = Field(ge=0)


class CompactionCatalogFetchRequest(_StrictDTO):
    source_id: NonEmptyString


class CompactionCatalogFetchDTO(_StrictDTO):
    preview_id: Digest
    source_id: str
    revision: str
    content_hash: Digest
    fetched_at: datetime


class CompactionCatalogPreviewRequest(_StrictDTO):
    preview_id: Digest


class CompactionCatalogMatchDTO(_StrictDTO):
    provider_id: str
    model_id: str
    protocol: str
    deployment_id: str | None = None
    entry_id: str
    prepare_fraction: float
    catalog_apply_fraction: float
    effective_apply_fraction: float
    output_reservation_tokens: int = Field(gt=0)


class CompactionCatalogPreviewDTO(_StrictDTO):
    preview_id: Digest
    source_id: str
    revision: str
    content_hash: Digest
    match_hash: Digest
    explicit_apply_fraction: float | None = Field(default=None, ge=0.60, le=0.99)
    matches: list[CompactionCatalogMatchDTO]
    fetched_at: datetime


class CompactionCatalogAdoptRequest(_StrictDTO):
    preview_id: Digest
    expected_revision: NonEmptyString
    expected_content_hash: Digest
    expected_match_hash: Digest


class CompactionCatalogMutationDTO(_StrictDTO):
    status: CompactionCatalogStatusDTO
    changed: bool


__all__ = [
    "CompactionCatalogAdoptRequest",
    "CompactionCatalogFetchDTO",
    "CompactionCatalogFetchRequest",
    "CompactionCatalogMatchDTO",
    "CompactionCatalogMutationDTO",
    "CompactionCatalogPreviewDTO",
    "CompactionCatalogPreviewRequest",
    "CompactionCatalogStateDTO",
    "CompactionCatalogStatusDTO",
]
