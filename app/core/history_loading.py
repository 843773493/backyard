"""Workspace 会话历史加载策略。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import get_args

from app.schemas.internal_v2.turn import TurnInclude

DEFAULT_INITIAL_INCLUDE: tuple[str, ...] = (
    "user",
    "metadata",
    "reasoning_summary",
    "tool_summary",
    "final_response",
    "internal",
)
DEFAULT_ANCHOR_INCLUDE: tuple[str, ...] = ("user", "metadata", "final_response", "internal")
DEFAULT_INITIAL_TURNS = 5
DEFAULT_ANCHOR_BEFORE_TURNS = 3
DEFAULT_ANCHOR_AFTER_TURNS = 3
# 合法投影字段集直接从 ``TurnInclude`` 派生，避免在同一模块内维护
# 第二份逐字重复的字段清单（两份清单一旦漂移，校验口径就与类型声明分叉）。
_VALID_INCLUDES = frozenset(get_args(TurnInclude))


@dataclass(frozen=True, slots=True)
class HistoryLoadingConfig:
    """会话首次加载和锚点窗口策略。"""

    initial_turns: int = DEFAULT_INITIAL_TURNS
    initial_include: tuple[str, ...] = DEFAULT_INITIAL_INCLUDE
    anchor_before_turns: int = DEFAULT_ANCHOR_BEFORE_TURNS
    anchor_after_turns: int = DEFAULT_ANCHOR_AFTER_TURNS
    anchor_include: tuple[str, ...] = DEFAULT_ANCHOR_INCLUDE

    def __post_init__(self) -> None:
        if self.initial_turns < 1:
            raise ValueError("历史初始批次必须大于 0")
        if self.anchor_before_turns < 1 or self.anchor_after_turns < 1:
            raise ValueError("锚点两侧 Turn 数必须大于 0")
        _validate_includes(self.initial_include, "initial.include")
        _validate_includes(self.anchor_include, "anchor.include")


def default_history_loading_config() -> HistoryLoadingConfig:
    return HistoryLoadingConfig()


def _validate_includes(values: tuple[str, ...], field: str) -> None:
    if not values:
        raise ValueError(f"{field} 不能为空")
    unknown = [item for item in values if item not in _VALID_INCLUDES]
    if unknown:
        raise ValueError(f"{field} 包含未知投影字段: {unknown}")
