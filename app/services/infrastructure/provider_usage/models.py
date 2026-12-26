"""工作区请求明细和可独立交接的每日计量事实。"""

from bisect import bisect_left
from decimal import Decimal, localcontext
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.runtime.provider_errors import FailureKind

BUCKETS_MS = (50, 100, 200, 500, 1000, 2000, 5000, 10000, 30000, 60000, 120000, 300000)


class UsageDimensions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider_id: str
    provider_source: str
    model: str
    purpose: str
    credential_ref: str | None = None
    credential_version: str | None = None


class UsageAttempt(UsageDimensions):
    attempt_id: str
    model_id: str
    started_at: str
    status: Literal["succeeded", "failed", "cancelled", "unknown", "pending"]
    elapsed_ms: int | None = None
    first_output_ms: int | None = None
    quantities: dict[str, int] = Field(default_factory=dict)
    upstream: dict[str, str] = Field(default_factory=dict)
    reference: dict[str, str] = Field(default_factory=dict)
    reference_source: str | None = None
    retry: bool = False
    fallback: bool = False
    session_id: str | None = None
    thread_id: str | None = None
    operation_id: str | None = None
    test_status: str | None = None
    test_elapsed_ms: int | None = None
    test_first_text_ms: int | None = None
    error_kind: FailureKind | None = None


class ProviderUsageDetailsDTO(BaseModel):
    items: list[UsageAttempt]
    next_cursor: str | None


def _buckets() -> list[int]:
    return [0] * (len(BUCKETS_MS) + 1)


class UsageMetrics(BaseModel):
    model_config = ConfigDict(extra="forbid")
    attempts: int = 0
    succeeded: int = 0
    failed: int = 0
    cancelled: int = 0
    unknown: int = 0
    pending: int = 0
    retries: int = 0
    fallbacks: int = 0
    cache_samples: int = 0
    cache_read_tokens: int = 0
    cache_input_tokens: int = 0
    speed_samples: int = 0
    speed_output_tokens: int = 0
    speed_elapsed_ms: int = 0
    upstream_samples: int = 0
    reference_samples: int = 0
    quantities: dict[str, int] = Field(default_factory=dict)
    quantity_samples: dict[str, int] = Field(default_factory=dict)
    upstream: dict[str, str] = Field(default_factory=dict)
    reference: dict[str, str] = Field(default_factory=dict)
    first_output_ms: list[int] = Field(default_factory=_buckets)
    elapsed_ms: list[int] = Field(default_factory=_buckets)
    bucket_version: int = 1

    @classmethod
    def from_attempt(cls, row: UsageAttempt) -> "UsageMetrics":
        q = row.quantities
        metrics = cls(
            attempts=1,
            retries=int(row.retry),
            fallbacks=int(row.fallback),
            quantities=q,
            quantity_samples=dict.fromkeys(q, 1),
            upstream=row.upstream,
            reference=row.reference,
            upstream_samples=int(bool(row.upstream)),
            reference_samples=int(bool(row.reference)),
        )
        setattr(metrics, row.status, 1)
        if (
            "cache_read_tokens" in q
            and "input_tokens" in q
            and q["cache_read_tokens"] <= q["input_tokens"]
        ):
            metrics.cache_samples = 1
            metrics.cache_read_tokens = q["cache_read_tokens"]
            metrics.cache_input_tokens = q["input_tokens"]
        if (
            row.status == "succeeded"
            and row.elapsed_ms is not None
            and "output_tokens" in q
            and row.purpose not in {"embedding", "audio", "image"}
            and not (q.get("output_audio_tokens") or q.get("output_image_tokens"))
        ):
            metrics.speed_samples = 1
            metrics.speed_output_tokens = q["output_tokens"]
            metrics.speed_elapsed_ms = row.elapsed_ms
        for field in ("first_output_ms", "elapsed_ms"):
            value = getattr(row, field)
            if value is not None:
                getattr(metrics, field)[bisect_left(BUCKETS_MS, value)] = 1
        return metrics

    def merge(self, other: "UsageMetrics", *, sign: int = 1) -> None:
        if self.bucket_version != other.bucket_version:
            raise ValueError("耗时分桶版本不可合并")
        for field in type(self).model_fields:
            if field == "bucket_version":
                continue
            value, delta = getattr(self, field), getattr(other, field)
            if isinstance(value, list):
                for index, (a, b) in enumerate(zip(value, delta, strict=True)):
                    value[index] = a + sign * b
            elif isinstance(value, dict):
                for key, count in delta.items():
                    if isinstance(count, str):
                        with localcontext() as ctx:
                            ctx.prec = 80
                            value[key] = format(
                                Decimal(value.get(key, "0")) + sign * Decimal(count),
                                "f",
                            )
                    else:
                        value[key] = value.get(key, 0) + sign * count
            else:
                setattr(self, field, value + sign * delta)


class UsageGroup(UsageDimensions):
    day: str
    revision: int
    metrics: UsageMetrics
