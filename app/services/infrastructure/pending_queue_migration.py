"""v5 pending 控制引用的显式一次性解码；正常 runtime 不读取此文件。"""
from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.itemized.execution_admission import (
    ExecutionBinding,
    InternalExecutionIntent,
)

_PENDING_HEADER_VERSION = 5
_PENDING_HEADER_MAX_BYTES = 64 * 1024
_PENDING_SUMMARY_LIMIT = 8

class _V5Summary(BaseModel):
    job_id: str
    message_id: str
    thread_id: str
    enqueue_sequence: int = Field(ge=1)
    delivery_policy: Literal["after_turn", "after_tool_result", "after_interrupt"]
    status: Literal["queued"]
    updated_at: datetime


class _PendingRequestHeader(BaseModel):
    version: int = _PENDING_HEADER_VERSION
    request_count: int = Field(ge=0)
    snapshot_version: int = Field(default=0, ge=0)
    summaries: list[_V5Summary] = Field(default_factory=list)


class _StoredPendingRequest(BaseModel):
    """来源5的冻结字段；不得继承当前运行协议改变旧数据含义。"""

    model_config = ConfigDict(extra="forbid")
    job_id: str
    execution_binding: ExecutionBinding
    message_id: str
    session_id: str
    thread_id: str
    turn_id: str | None
    delivery_policy: Literal["after_turn", "after_tool_result", "after_interrupt"]
    enqueue_sequence: int = Field(ge=1)
    position: int = Field(ge=0)
    status: Literal["queued"] = "queued"
    waiting_reason: str | None = None
    last_boundary: Literal["idle", "after_turn", "after_tool_result", "after_interrupt"] | None = None
    agent_id: str
    created_at: datetime
    updated_at: datetime
    snapshot_version: int = Field(ge=0)
    gateway_id: str | None
    request_id: str | None
    provider_id: str | None = None

    @model_validator(mode="after")
    def validate_binding(self) -> _StoredPendingRequest:
        binding = self.execution_binding
        if isinstance(binding, InternalExecutionIntent):
            if binding.message_id != self.message_id or self.turn_id is not None:
                raise ValueError("v5 internal 输入引用与执行身份不一致")
        elif binding.job_id != self.job_id or binding.turn_id != self.turn_id:
            raise ValueError("v5 user 输入引用与执行身份不一致")
        return self


class _PendingControlError(RuntimeError):
    """本 owner 格式检查的固定规则，不携带磁盘位置或未校验输入。"""

    def __init__(self, rule: str) -> None:
        self.rule = rule
        super().__init__(rule)


class PendingQueueV5Migration:
    @staticmethod
    def require_target(*, target_version: int) -> None:
        # TODO：取得发布基线后，在本 owner 登记来源5到确切目标的离线转换。
        # 原导入依赖旧 delivery policy，不能让当前队列写入方猜测其语义。
        raise RuntimeError(
            f"pending-migration-unsupported: source=5/json, target={target_version}/sqlite; "
            "未登记此转换，原件保持不变"
        )

    @staticmethod
    def _validate_records(
        session_id: str,
        requests: Sequence[_StoredPendingRequest],
    ) -> None:
        if any(request.session_id != session_id for request in requests):
            raise RuntimeError(f"待处理队列引用不属于当前 Session: {session_id}")
        sequences = [request.enqueue_sequence for request in requests]
        if len(sequences) != len(set(sequences)):
            raise RuntimeError(
                f"待处理队列存在重复入队序号: session_id={session_id}, sequences={sequences}"
            )
        if sequences != sorted(sequences):
            raise RuntimeError(
                f"待处理队列入队序号未严格递增: session_id={session_id}, sequences={sequences}"
            )

    @classmethod
    def _read_header(cls, path: Path) -> _PendingRequestHeader:
        with path.open("rb") as stream:
            line = stream.readline(_PENDING_HEADER_MAX_BYTES + 1)
        return cls._parse_header(line)

    @staticmethod
    def _parse_header(line: bytes) -> _PendingRequestHeader:
        if not line.endswith(b"\n") or len(line) > _PENDING_HEADER_MAX_BYTES:
            raise _PendingControlError("header_incomplete_or_oversized")
        header = _PendingRequestHeader.model_validate_json(line)
        if header.version != _PENDING_HEADER_VERSION:
            raise _PendingControlError("header_version_unsupported")
        if len(header.summaries) > _PENDING_SUMMARY_LIMIT:
            raise _PendingControlError("header_summary_limit_exceeded")
        return header

    @classmethod
    def _read_control_snapshot(
        cls, session_id: str, path: Path,
    ) -> tuple[_PendingRequestHeader, list[_StoredPendingRequest]]:
        # 同一个文件 handle 冻结原子发布版本，避免旧 header 与新 detail 混版。
        with path.open("rb") as stream:
            header = cls._parse_header(stream.readline(_PENDING_HEADER_MAX_BYTES + 1))
            raw = stream.read()
        if not raw.endswith(b"\n"):
            raise _PendingControlError("detail_incomplete")
        payload = json.loads(raw)
        if not isinstance(payload, list):
            raise TypeError("待处理消息文件必须是 JSON 数组")
        references = [_StoredPendingRequest.model_validate(item) for item in payload]
        cls._validate_records(session_id, references)
        if header.request_count != len(references):
            raise _PendingControlError("request_count_mismatch")
        return header, references
