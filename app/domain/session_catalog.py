"""会话公开元数据与 Fork 来源捕获的冻结值；不读写 catalog 或文件。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

SessionKind = Literal["normal", "context_fork"]


class SessionGenerationOriginDTO(BaseModel):
    """nodes 与 API 共用的不可变生成来源合同，不依赖业务 schema 聚合出口。"""

    model_config = ConfigDict(extra="forbid")

    generator_id: str
    run_id: str
    idempotency_key: str
    generator_type_id: str
    generator_type_version: str


def fork_source_capture_relative_locator(snapshot_id: str) -> str:
    """私有存储坐标只在本地由冻结快照身份定位，不进入跨 owner 合同。"""
    if len(snapshot_id) != 32 or any(char not in "0123456789abcdef" for char in snapshot_id):
        raise RuntimeError("fork capture 内部 snapshot identity 非法")
    return f"fork-source-captures/{snapshot_id}"


class ForkCapturedPoint(BaseModel):
    """实际 capture 的来源坐标；与创建请求中的观察值分开封存。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    source_view_id: str = Field(min_length=1)
    source_view_revision: int = Field(ge=0)
    anchor_item_id: str | None = Field(min_length=1)

    def frozen_json(self, *, preimage_hash: str, snapshot_sha256: str | None, marker_sha256: str | None) -> str:
        """原 journal 的固定 hash 绑定坐标，marker 清理后仍可校验持久事实。"""
        point = self.model_dump()
        binding = json.dumps({"point": point, "preimage_hash": preimage_hash,
                              "snapshot_sha256": snapshot_sha256, "marker_sha256": marker_sha256},
                             ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return json.dumps({"point": point, "binding_hash": hashlib.sha256(binding.encode()).hexdigest()},
                          ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_frozen_json(cls, encoded: str, *, preimage_hash: str,
                         snapshot_sha256: str | None, marker_sha256: str | None) -> ForkCapturedPoint:
        raw = json.loads(encoded)
        if not isinstance(raw, dict) or set(raw) != {"point", "binding_hash"}:
            raise ValueError("fork captured point 的冻结 envelope 形状无效")
        point = cls.model_validate(raw["point"])
        if point.frozen_json(preimage_hash=preimage_hash, snapshot_sha256=snapshot_sha256, marker_sha256=marker_sha256) != encoded:
            raise RuntimeError("fork captured point 的 canonical 编码或 journal 绑定 hash 冲突")
        return point


@dataclass(frozen=True, slots=True)
class ForkSourceCaptureRecord:
    """创建 journal 预分配的 source capture；私有 locator 由存储 owner 核验。"""

    copy_operation_id: str
    creation_key: str | None
    source_session_id: str
    source_thread_id: str
    target_session_id: str
    target_thread_id: str
    # 创建 journal 冻结的 fork capture 内部快照身份；跨端由目标分配、来源 export 原样复用，不是 Session/Thread ID。
    snapshot_id: str
    # fork-source-captures/{snapshot_id} 内部 locator，普通会话 resolver 不可见。
    snapshot_relative_locator: str
    fork_id: str
    materialization_id: str
    request_json: str
    preimage_hash: str
    state: str
    snapshot_sha256: str | None
    marker_sha256: str | None
    abort_reason: str | None
    source_point_json: str | None = None

    @property
    def captured_point(self) -> ForkCapturedPoint:
        if self.source_point_json is None:
            raise RuntimeError("fork capture 尚无实际冻结 source point")
        return ForkCapturedPoint.from_frozen_json(
            self.source_point_json, preimage_hash=self.preimage_hash,
            snapshot_sha256=self.snapshot_sha256, marker_sha256=self.marker_sha256,
        )
