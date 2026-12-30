"""上下文压缩的不可变策略与容量；不读取模型、配置来源或执行状态。"""

from __future__ import annotations

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

UTF8_BYTES_PER_ESTIMATED_TOKEN = 4


def estimate_utf8_text_tokens(text: str, *, additional_bytes: int = 0) -> int:
    """沿最终请求的 UTF-8 字节口径向上取整。"""
    return (len(text.encode("utf-8")) + additional_bytes + UTF8_BYTES_PER_ESTIMATED_TOKEN - 1) // UTF8_BYTES_PER_ESTIMATED_TOKEN


class CompactionPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    prepare_fraction: float = Field(default=0.80, gt=0, lt=1)
    apply_fraction: float = Field(default=0.90, ge=0.60, le=0.99)
    target_fraction: float = Field(default=0.55, gt=0, lt=1)

    @classmethod
    def from_override(cls, apply_fraction: float | None = None) -> Self:
        """配置只指定最晚位置，其余阈值由同一策略计算。"""
        apply = 0.90 if apply_fraction is None else apply_fraction
        return cls(apply_fraction=apply, prepare_fraction=min(0.80, apply - 0.02))

    @model_validator(mode="after")
    def validate_threshold_order(self) -> Self:
        if not self.target_fraction < self.prepare_fraction < self.apply_fraction:
            raise ValueError(
                "context.compaction 必须满足 0 < target_fraction < prepare_fraction < apply_fraction < 1"
            )
        return self


class ModelCapacity(BaseModel):
    """I、C 和真实输出预留 R；未知值保留为 None，不代表零。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_input_tokens: int | None = Field(default=None, gt=0, strict=True)
    context_window: int | None = Field(default=None, gt=0, strict=True)
    output_reservation_tokens: int | None = Field(default=None, gt=0, strict=True)

    @property
    def input_budget_tokens(self) -> int | None:
        """R 未知时只返回比例参照，不能据此声称输入输出合计已适配。"""
        window = self.context_window
        if window is not None and self.output_reservation_tokens is not None:
            window -= self.output_reservation_tokens
        known = [value for value in (self.max_input_tokens, window) if value is not None]
        return min(known) if known else None

    @property
    def capacity_known(self) -> bool:
        return self.max_input_tokens is not None or self.context_window is not None

    @property
    def output_reservation_known(self) -> bool:
        return self.output_reservation_tokens is not None

    @property
    def cannot_fit(self) -> bool:
        budget = self.input_budget_tokens
        return budget is not None and budget <= 0


class InputTokenEstimate(BaseModel):
    """完整计数和已知部分分开；未知媒体不能被当作零开销。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    known_tokens: int = Field(ge=0, strict=True)
    unknown_parts: tuple[str, ...] = ()
    source: str

    @property
    def input_tokens(self) -> int | None:
        return None if self.unknown_parts else self.known_tokens

    @property
    def quality(self) -> Literal["estimated", "unknown"]:
        return "unknown" if self.unknown_parts else "estimated"


class ContextBudget(BaseModel):
    """只读准备证据；策略判断不修改 view，也不声明上游精确适配。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    capacity: ModelCapacity
    estimate: InputTokenEstimate

    @property
    def exceeds_capacity(self) -> bool:
        budget = self.capacity.input_budget_tokens
        return budget is not None and (budget <= 0 or self.estimate.known_tokens > budget)

    @property
    def input_fraction(self) -> float | None:
        budget = self.capacity.input_budget_tokens
        tokens = self.estimate.input_tokens
        return tokens / budget if tokens is not None and budget is not None and budget > 0 else None

    def decision(
        self, policy: CompactionPolicy, *, auto_summarize: bool,
    ) -> Literal["unknown", "continue", "prepare", "compact", "cannot_fit"]:
        budget = self.capacity.input_budget_tokens
        if self.exceeds_capacity:
            return "compact" if auto_summarize and budget > 0 else "cannot_fit"
        fraction = self.input_fraction
        if fraction is None:
            return "unknown"
        if auto_summarize:
            if fraction >= policy.apply_fraction:
                return "compact"
            if fraction >= policy.prepare_fraction:
                return "prepare"
        return "continue"


class CompactionSourceChanged(ValueError):
    """候选冻结前，实际上下文已经切换到另一个视图。"""


class ContextCapacityError(ValueError):
    """本地容量拒绝，不能归因于上游服务失败。"""

    def __init__(self, budget: ContextBudget, *, apply_fraction: float | None = None, retained_only: bool = False) -> None:
        self.budget = budget
        self.apply_fraction = apply_fraction
        self.retained_only = retained_only
        reason = ("完整 Provider 输入超出本次模型预算" if apply_fraction is None
                  else f"完整请求没有满足压缩应用阈值 {apply_fraction:g}")
        super().__init__(
            f"context-capacity-exceeded: {reason}; "
            f"input_estimate={budget.estimate.known_tokens}, "
            f"input_budget={budget.capacity.input_budget_tokens}, "
            f"count_quality={budget.estimate.quality}"
        )

    def public_budget_details(self) -> dict[str, int | float | str | None]:
        return {
            "scope": "retained" if self.retained_only else "request",
            "input_tokens": self.budget.estimate.known_tokens,
            "input_budget_tokens": self.budget.capacity.input_budget_tokens,
            "count_quality": self.budget.estimate.quality,
            "output_reservation_tokens": self.budget.capacity.output_reservation_tokens,
            "blocking_limit": "capacity" if self.budget.exceeds_capacity or self.apply_fraction is None else "compaction",
            "apply_fraction": self.apply_fraction,
        }
