"""双端 fork 的冻结 operation 与有界 artifact 分块合同。"""

from __future__ import annotations

from dataclasses import asdict
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.resource_uri import parse_resource_uri
from app.domain.session_catalog import (
    ForkCapturedPoint,
    ForkSourceCaptureRecord,
    fork_source_capture_relative_locator,
)
from app.schemas.gateway.federation_targets import ForkGrantTarget
from app.schemas.internal_v2.session import SessionForkRequest, SessionForkResultDTO

FORK_TRANSFER_CHUNK_BYTES = 64 * 1024
FORK_TRANSFER_FILE_BATCH = 128
FORK_TRANSFER_INLINE_BYTES = 512 * 1024
FORK_OWNER_RESPONSE_TIMEOUT_SECONDS = 60.0
ForkReadAction = Literal["intent", "files", "chunk"]
ForkTransferAction = Literal[ForkReadAction, "capture", "release", "create"]
ForkExportReleaseState = Literal["committed", "aborted"]


def is_fork_rollout_body(relative: str) -> bool:
    """识别 rollout 根或已冻结继承段中的 canonical 正文。"""
    parts = relative.split("/")
    return relative == "rollout.jsonl" or (
        len(parts) == 4 and parts[0] == "frozen-prefix" and parts[2:] == ["rollout", "rollout.jsonl"]
        and parts[1] not in {"", ".", ".."}
    )


class ForkSourceCaptureDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    copy_operation_id: str
    creation_key: str | None
    source_session_id: str
    source_thread_id: str
    target_session_id: str
    target_thread_id: str
    snapshot_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    fork_id: str
    materialization_id: str
    request_json: str
    preimage_hash: str
    state: str
    snapshot_sha256: str | None
    marker_sha256: str | None
    abort_reason: str | None
    source_point: ForkCapturedPoint | None = None

    @classmethod
    def from_record(cls, record: ForkSourceCaptureRecord) -> ForkSourceCaptureDTO:
        payload = asdict(record)
        point = payload.pop("source_point_json")
        payload["source_point"] = record.captured_point if point is not None else None
        if payload.pop("snapshot_relative_locator") != fork_source_capture_relative_locator(record.snapshot_id):
            raise RuntimeError("fork capture 内部 locator 与预分配 identity 不一致")
        return cls.model_validate(payload)

    def to_record(self) -> ForkSourceCaptureRecord:
        return ForkSourceCaptureRecord(
            **self.model_dump(exclude={"source_point"}),
            source_point_json=self.source_point.frozen_json(
                preimage_hash=self.preimage_hash, snapshot_sha256=self.snapshot_sha256, marker_sha256=self.marker_sha256,
            ) if self.source_point is not None else None,
            snapshot_relative_locator=fork_source_capture_relative_locator(self.snapshot_id),
        )


class SessionForkTransferRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_gateway_id: str
    fork_target: ForkGrantTarget
    action: ForkTransferAction
    request: SessionForkRequest
    capture: ForkSourceCaptureDTO | None = None
    cursor: int = Field(default=0, ge=0)
    file_name: str | None = None
    offset: int = Field(default=0, ge=0, description="分块起点，单位 bytes；相对 file_name 冻结文件")
    release_state: ForkExportReleaseState | None = None

    @property
    def is_read(self) -> bool:
        return self.action in get_args(ForkReadAction)

    @property
    def waits_for_owner(self) -> bool:
        return self.action in {"capture", "create"}

    @model_validator(mode="after")
    def validate_scope(self) -> SessionForkTransferRequest:
        role = "target" if self.action == "create" else "source"
        if self.fork_target.fork_role != role:
            raise ValueError("fork transfer action 与授权 role 不一致")
        uri = self.request.target_container_uri if role == "target" else self.request.source_uri
        expected = parse_resource_uri(uri, local_gateway_id=self.fork_target.gateway_id)
        actual = parse_resource_uri(self.fork_target.uri, local_gateway_id=self.fork_target.gateway_id)
        if expected != actual:
            raise ValueError("fork transfer 固定 URI 与 request 不一致")
        if self.action in {"capture", "files", "chunk", "release"} and self.capture is None:
            raise ValueError("fork artifact 操作必须绑定完整冻结 capture")
        if self.action == "chunk" and self.file_name is None:
            raise ValueError("fork chunk 必须指定冻结 artifact 文件")
        if self.action == "release" and self.release_state is None:
            raise ValueError("fork export 释放必须携带目标 commit/abort 回执")
        return self


class ForkTransferFileDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    size_bytes: int = Field(ge=0)
    content_base64: str | None = Field(default=None, max_length=4 * ((FORK_TRANSFER_CHUNK_BYTES + 2) // 3))


class SessionForkTransferResultDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    capture: ForkSourceCaptureDTO | None = None
    intent: dict[str, object] | None = None
    files: list[ForkTransferFileDTO] = Field(default_factory=list, max_length=FORK_TRANSFER_FILE_BATCH)
    next_cursor: int | None = Field(default=None, ge=0)
    chunk_base64: str | None = Field(default=None, max_length=4 * ((FORK_TRANSFER_CHUNK_BYTES + 2) // 3))
    chunk_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    offset: int | None = Field(default=None, ge=0, description="响应块起点，单位 bytes；基准与请求的 file_name 冻结文件相同，下一位置为它加实际块长度")
    result: SessionForkResultDTO | None = None

    def validate_for_request(self, request: SessionForkTransferRequest) -> SessionForkTransferResultDTO:
        """按真实 action 核回执形状，拒绝其它阶段的伪成功结果。"""
        if request.action in {"create", "intent"}:
            required = {"result" if request.action == "create" else "intent"}
            allowed = required
        elif request.action in {"capture", "release"}:
            required = allowed = {"capture"}
        elif request.action == "files":
            required = {"capture"}
            allowed = required | {"files", "next_cursor"}
        else:
            required = {"capture", "chunk_base64", "offset"}
            allowed = required | {"chunk_sha256"}
            if (
                request.capture is None
                or not request.file_name
                or not request.file_name.startswith(f"{request.capture.source_session_id}/rollout/")
                or not is_fork_rollout_body(request.file_name.removeprefix(f"{request.capture.source_session_id}/rollout/"))
                or request.request.mode == "full_rollout_copy"
            ):
                required = allowed
        present = {name for name in type(self).model_fields if getattr(self, name) is not None
                   and (name != "files" or self.files)}
        if not required <= present or not present <= allowed:
            raise ValueError(f"fork transfer 回执字段与 action 不一致: action={request.action}, fields={sorted(present)}")
        if request.action == "chunk" and self.offset != request.offset:
            raise ValueError("fork transfer 回执 offset 与冻结请求不一致")
        return self
