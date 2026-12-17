"""独立副本的冻结前缀目录及原始坐标。"""

import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.core.filesystem import native_io_path
from app.domain.session_catalog import SharedForkSegment

FROZEN_PREFIX_NAME = "frozen-prefix.json"


class FrozenPrefixManifest(BaseModel):
    """随完整 Rollout 制品原子发布的前缀选集。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    format_version: Literal[1] = 1
    segments: tuple[SharedForkSegment, ...]


def frozen_segment_node(rollout_root: Path, segment: SharedForkSegment) -> Path:
    rollout_id = segment.rollout_id
    if re.fullmatch(r"(?:rollout-[0-9a-f]{24}|[0-9a-f]{32})", rollout_id) is None:
        raise ValueError("冻结前缀的 Rollout 身份无效")
    return rollout_root / "frozen-prefix" / rollout_id


def read_frozen_prefix(rollout_root: Path, *, thread_id: str) -> tuple[SharedForkSegment, ...]:
    path = native_io_path(rollout_root / FROZEN_PREFIX_NAME)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return ()
    segments = FrozenPrefixManifest.model_validate_json(raw).segments
    if any(segment.original_session_id is None or segment.copy_thread_id is not None for segment in segments):
        raise ValueError("独立副本的冻结前缀缺少原始归属或包含外部副本")
    return tuple(segment.model_copy(update={"copy_thread_id": thread_id}) for segment in segments)
