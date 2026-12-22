"""会话公开元数据与 Fork 来源捕获的冻结值；不读写 catalog 或文件。"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

SessionKind = Literal["normal", "context_fork"]
NavigationDeleteSettlement = Literal["pending", "repair_required", "settled"]
SESSION_TITLE_MAX_COLUMNS = 40


class SessionTitleWidthError(ValueError):
    """会话名超过产品固定显示列上限。"""


def validate_session_title_width(title: str) -> str:
    """统一计算 Unicode 宽度，返回校验后的去首尾空白标题。"""
    title = title.strip()
    columns = 0
    for character in title:
        category = unicodedata.category(character)
        if category not in {"Mn", "Me"}:
            wide = category != "Cn" and unicodedata.east_asian_width(character) in {"W", "F"}
            columns += 2 if wide else 1
        if columns > SESSION_TITLE_MAX_COLUMNS:
            raise SessionTitleWidthError(f"会话名称不能超过 {SESSION_TITLE_MAX_COLUMNS} 显示列")
    return title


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


class SharedForkSegment(BaseModel):
    """冻结选集中的一段物理 Rollout，保留原 view 和上下文坐标。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    thread_id: str = Field(min_length=1)
    rollout_id: str = Field(min_length=1)
    view_id: str = Field(min_length=1)
    context_cutoff: int = Field(ge=0)
    commit_cutoff: int = Field(ge=1)
    checkpoint_id: str | None = Field(default=None, min_length=1)
    missing_tool_item_ids: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    original_session_id: str | None = Field(default=None, min_length=1, exclude_if=lambda value: value is None)
    copy_thread_id: str | None = Field(default=None, min_length=1, exclude_if=lambda value: value is None)


class SharedForkPrefix(ForkCapturedPoint):
    """同一 Session 内由 Rollout 冻结的前缀依赖，随子 Thread 创建回执发布。"""

    source_thread_id: str = Field(min_length=1)
    source_rollout_id: str = Field(min_length=1)
    anchor_mode: Literal["inclusive", "before"]
    has_dependencies: bool
    segments: tuple[SharedForkSegment, ...]


class ThreadForkCompletion(BaseModel):
    """子 Thread 创建发布及恢复共用的落盘证明。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    fork_id: str | None = Field(default=None, min_length=1)
    materialization_id: str | None = Field(default=None, min_length=1)
    source_snapshot_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    target_session_id: str = Field(min_length=1)
    target_thread_id: str = Field(min_length=1)
    shared_prefix: SharedForkPrefix | None = None

    @model_validator(mode="after")
    def validate_completion_kind(self) -> ThreadForkCompletion:
        artifact = (self.fork_id, self.materialization_id, self.source_snapshot_sha256)
        if self.shared_prefix is None and None not in artifact:
            return self
        if self.shared_prefix is not None and artifact == (None, None, None):
            return self
        raise ValueError("Fork 完成证明必须包含冻结前缀或独立制品坐标")

    def frozen_json(self) -> str:
        omitted = {"shared_prefix"} if self.shared_prefix is None else {
            "fork_id", "materialization_id", "source_snapshot_sha256",
        }
        fields = self.model_dump(mode="json", exclude=omitted)
        return json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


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
