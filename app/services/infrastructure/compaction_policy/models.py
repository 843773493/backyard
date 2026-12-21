"""压缩策略 owner 的不可变输入、快照与目录合同。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from hashlib import sha256
from typing import Annotated, Literal, Self

import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.domain.context_compaction import CompactionPolicy

CATALOG_FORMAT_VERSION = 1
POLICY_CONTRACT_VERSION = "context-compaction-v1"
OUTPUT_RESERVATION_TIERS = (16_384, 32_768, 65_536)

NonEmptyString = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
NamespacedDigest = Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]
JcsDigest = Annotated[
    str,
    StringConstraints(pattern=r"^sha256:jcs:v1:[0-9a-f]{64}$"),
]
SummaryStage = Literal["chunk", "merge"]


def stable_digest(domain: str, payload: object) -> str:
    """生成不可逆、域隔离且跨进程稳定的本地键。"""

    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return sha256(domain.encode("utf-8") + b"\0" + encoded).hexdigest()


def api_base_fingerprint(api_base: str) -> str:
    """只接受可明确归因的无凭据 API base，并返回不可逆指纹。"""

    try:
        parsed = httpx.URL(api_base)
    except httpx.InvalidURL as error:
        raise ValueError("模型 api_base 不是有效 URL") from error
    if parsed.scheme not in {"http", "https"} or not parsed.host:
        raise ValueError("模型 api_base 必须是绝对 HTTP(S) URL")
    if parsed.userinfo or parsed.query or parsed.fragment:
        raise ValueError(
            "模型 api_base 含凭据、query 或 fragment，无法证明部署身份"
        )
    path = parsed.path.rstrip("/") or "/"
    public = parsed.copy_with(
        path=path,
    )
    return "sha256:" + stable_digest("backyard.compaction.api-base.v1", str(public))


class FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class EndpointIdentity(FrozenModel):
    """真实派发端点的可比较身份；持久化层只保存其 hash。"""

    provider_id: NonEmptyString
    model_id: NonEmptyString
    protocol: NonEmptyString
    api_base_fingerprint: NamespacedDigest
    capability_generation: NonEmptyString
    prompt_contract_version: NonEmptyString
    deployment_id: NonEmptyString | None = None

    @classmethod
    def from_api_base(
        cls,
        *,
        provider_id: str,
        model_id: str,
        protocol: str,
        api_base: str,
        capability_generation: str,
        prompt_contract_version: str,
        deployment_id: str | None = None,
    ) -> Self:
        return cls(
            provider_id=provider_id,
            model_id=model_id,
            protocol=protocol,
            api_base_fingerprint=api_base_fingerprint(api_base),
            capability_generation=capability_generation,
            prompt_contract_version=prompt_contract_version,
            deployment_id=deployment_id,
        )

    @property
    def stable_key(self) -> str:
        return stable_digest(
            "backyard.compaction.endpoint.v1",
            self.model_dump(mode="json"),
        )


def adoption_group_key(
    foreground: EndpointIdentity,
    summarizer: EndpointIdentity,
) -> str:
    """按真实端点组合聚合同代采用证据。"""

    return stable_digest(
        "backyard.compaction.adoption-group.v1",
        {
            "foreground": foreground.stable_key,
            "summarizer": summarizer.stable_key,
        },
    )


class CatalogEndpointSelector(FrozenModel):
    provider_id: NonEmptyString
    model_id: NonEmptyString
    protocol: NonEmptyString
    api_base_fingerprint: NamespacedDigest
    capability_generation: NonEmptyString
    prompt_contract_version: NonEmptyString
    deployment_id: NonEmptyString | None = None

    def matches(self, endpoint: EndpointIdentity) -> bool:
        expected = self.model_dump(mode="json", exclude={"deployment_id"})
        actual = endpoint.model_dump(mode="json", exclude={"deployment_id"})
        return expected == actual and (
            self.deployment_id is None
            or self.deployment_id == endpoint.deployment_id
        )


class CatalogPolicyDefaults(FrozenModel):
    prepare_fraction: float = Field(ge=0.56, le=0.97, allow_inf_nan=False)
    apply_fraction: float = Field(ge=0.60, le=0.99, allow_inf_nan=False)
    output_reservation_tokens: Literal[16_384, 32_768, 65_536]

    @model_validator(mode="after")
    def validate_spacing(self) -> Self:
        if self.prepare_fraction > self.apply_fraction - 0.02:
            raise ValueError("目录准备线与最晚线至少相隔 0.02")
        return self


class CatalogEntry(FrozenModel):
    entry_id: NonEmptyString
    match: CatalogEndpointSelector
    policy: CatalogPolicyDefaults


class CatalogDocument(FrozenModel):
    format_version: Literal[1]
    policy_contract_version: Literal["context-compaction-v1"]
    revision: NonEmptyString
    defaults: CatalogPolicyDefaults
    entries: tuple[CatalogEntry, ...] = ()

    @model_validator(mode="after")
    def validate_unique_entries(self) -> Self:
        entry_ids = [entry.entry_id for entry in self.entries]
        if len(entry_ids) != len(set(entry_ids)):
            raise ValueError("压缩策略目录 entry_id 必须唯一")
        selectors = [
            stable_digest(
                "backyard.compaction.catalog-selector.v1",
                entry.match.model_dump(mode="json"),
            )
            for entry in self.entries
        ]
        if len(selectors) != len(set(selectors)):
            raise ValueError("压缩策略目录匹配身份必须唯一")
        return self

    def matching_entry(self, endpoint: EndpointIdentity) -> CatalogEntry | None:
        matches = [entry for entry in self.entries if entry.match.matches(endpoint)]
        if len(matches) > 1:
            raise RuntimeError("压缩策略目录出现多个匹配项")
        return matches[0] if matches else None


class TrustedCatalogSource(FrozenModel):
    source_id: NonEmptyString
    url: str
    timeout_seconds: float = Field(default=15.0, gt=0, le=60, allow_inf_nan=False)
    max_bytes: int = Field(default=262_144, ge=1, le=2_097_152, strict=True)

    @field_validator("url")
    @classmethod
    def validate_https_url(cls, value: str) -> str:
        try:
            parsed = httpx.URL(value)
        except httpx.InvalidURL as error:
            raise ValueError("压缩策略目录来源不是有效 URL") from error
        if (
            parsed.scheme != "https"
            or not parsed.host
            or parsed.userinfo
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "压缩策略目录来源必须是无凭据、query 和 fragment 的绝对 HTTPS URL"
            )
        return str(parsed)


def parse_trusted_catalog_sources(value: object) -> tuple[TrustedCatalogSource, ...]:
    if not isinstance(value, list):
        raise TypeError("runtime.compaction.catalog.trusted_sources 必须是数组")
    sources = tuple(TrustedCatalogSource.model_validate(item) for item in value)
    source_ids = [source.source_id for source in sources]
    if len(source_ids) != len(set(source_ids)):
        raise ValueError("压缩策略受信目录 source_id 必须唯一")
    return sources


class CatalogFetchResult(FrozenModel):
    preview_id: Digest
    source_id: NonEmptyString
    revision: NonEmptyString
    content_hash: Digest
    fetched_at: datetime


class CatalogMatchPreview(FrozenModel):
    endpoint_key: Digest
    entry_id: NonEmptyString
    prepare_fraction: float
    catalog_apply_fraction: float
    effective_apply_fraction: float
    output_reservation_tokens: int


class CatalogPreview(FrozenModel):
    preview_id: Digest
    source_id: NonEmptyString
    revision: NonEmptyString
    content_hash: Digest
    match_hash: Digest
    explicit_apply_fraction: float | None
    matches: tuple[CatalogMatchPreview, ...]
    fetched_at: datetime


class CatalogState(FrozenModel):
    generation: int = Field(ge=0, strict=True)
    source: Literal["builtin", "catalog"]
    source_id: str
    revision: str
    content_hash: Digest
    match_hash: Digest | None = None
    adopted_at: datetime | None = None


class PolicySourceSnapshot(FrozenModel):
    source: Literal["builtin", "catalog"]
    source_id: str
    revision: str
    content_hash: Digest
    catalog_generation: int = Field(ge=0, strict=True)
    entry_id: str | None = None


class TimingPolicySnapshot(FrozenModel):
    group_key: Digest
    baseline_prepare_fraction: float
    prepare_fraction: float
    apply_fraction: float
    qualified_sample_count: int = Field(ge=0, strict=True)
    last_evaluated_sample_count: int = Field(ge=0, strict=True)


class OutputStagePolicySnapshot(FrozenModel):
    stage: SummaryStage
    group_key: Digest
    baseline_reservation_tokens: int = Field(gt=0, strict=True)
    reservation_tokens: int = Field(gt=0, strict=True)
    hard_limit_tokens: int | None = Field(default=None, gt=0, strict=True)
    legal_tiers: tuple[int, ...]
    comparable_sample_count: int = Field(ge=0, strict=True)

    @model_validator(mode="after")
    def validate_tiers(self) -> Self:
        if (
            not self.legal_tiers
            or tuple(sorted(set(self.legal_tiers))) != self.legal_tiers
            or any(value <= 0 for value in self.legal_tiers)
            or self.baseline_reservation_tokens not in self.legal_tiers
            or self.reservation_tokens not in self.legal_tiers
            or (
                self.hard_limit_tokens is not None
                and any(value > self.hard_limit_tokens for value in self.legal_tiers)
            )
        ):
            raise ValueError("摘要输出合法档位必须递增且包含基线与当前值")
        return self


class ResolvedPolicySnapshot(FrozenModel):
    snapshot_id: Digest
    policy: CompactionPolicy
    source: PolicySourceSnapshot
    timing: TimingPolicySnapshot
    output_stages: tuple[OutputStagePolicySnapshot, ...]
    adoption_group_key: Digest

    def output_for(self, stage: SummaryStage) -> OutputStagePolicySnapshot:
        for value in self.output_stages:
            if value.stage == stage:
                return value
        raise KeyError(stage)


TimingExclusionReason = Literal[
    "manual",
    "queued",
    "rate_limited",
    "cancelled",
    "range_invalid",
    "burst_injection",
    "window_change",
    "manual_wait",
    "tool_stall",
    "no_foreground_progress",
    "no_growth",
    "unknown_capacity",
    "incomplete_result",
    "endpoint_unattributed",
    "other_failure",
]


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("观测时间必须包含时区")
    return value.astimezone(UTC)


class TimingObservation(FrozenModel):
    settlement_id: NonEmptyString
    basis: TimingPolicySnapshot
    observed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    automatic_background: bool
    complete_applicable_result: bool
    foreground_dispatches: int = Field(ge=0, strict=True)
    growth_tokens: int = Field(ge=0, strict=True)
    effective_budget_tokens: int | None = Field(default=None, gt=0, strict=True)
    idle_fraction: float = Field(ge=0, le=1, allow_inf_nan=False)
    blocked: bool
    preparation_duration_ms: int = Field(ge=0, strict=True)
    generation_duration_ms: int = Field(ge=0, strict=True)
    foreground_blocked_ms: int = Field(ge=0, strict=True)
    exclusion_reason: TimingExclusionReason | None = None

    _normalize_time = field_validator("observed_at")(_aware_utc)

    @property
    def derived_exclusion_reason(self) -> TimingExclusionReason | None:
        if self.exclusion_reason is not None:
            return self.exclusion_reason
        if not self.automatic_background:
            return "manual"
        if not self.complete_applicable_result:
            return "incomplete_result"
        if self.foreground_dispatches == 0:
            return "no_foreground_progress"
        if self.growth_tokens == 0:
            return "no_growth"
        if self.effective_budget_tokens is None:
            return "unknown_capacity"
        if self.idle_fraction >= 0.1:
            return "manual_wait"
        return None

    @property
    def growth_fraction(self) -> float | None:
        if self.effective_budget_tokens is None:
            return None
        return self.growth_tokens / self.effective_budget_tokens

    @property
    def eligible(self) -> bool:
        return self.derived_exclusion_reason is None


OutputCompletion = Literal[
    "complete",
    "output_limit",
    "reasoning_exhausted",
    "network_error",
    "rate_limited",
    "tool_wait",
    "cancelled",
    "invalid_result",
    "other_failure",
    "unknown",
]


class OutputObservation(FrozenModel):
    settlement_id: NonEmptyString
    basis: OutputStagePolicySnapshot
    observed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    completion: OutputCompletion
    comparable: bool
    input_tokens: int | None = Field(default=None, ge=0, strict=True)
    total_output_tokens: int | None = Field(default=None, ge=0, strict=True)
    visible_output_tokens: int | None = Field(default=None, ge=0, strict=True)
    reasoning_output_tokens: int | None = Field(default=None, ge=0, strict=True)

    _normalize_time = field_validator("observed_at")(_aware_utc)

    @model_validator(mode="after")
    def validate_output_parts(self) -> Self:
        if (
            self.total_output_tokens is not None
            and self.visible_output_tokens is not None
            and self.reasoning_output_tokens is not None
            and self.visible_output_tokens + self.reasoning_output_tokens
            > self.total_output_tokens
        ):
            raise ValueError("摘要可见与推理输出不能超过总输出")
        return self

    @property
    def eligible(self) -> bool:
        return self.comparable and self.completion in {
            "complete",
            "output_limit",
            "reasoning_exhausted",
        }


class TailTokenEvidence(FrozenModel):
    projection_hash: JcsDigest
    tokens: int = Field(ge=0, strict=True)
    token_source: Literal["langchain-approximate-final-wire:v1"] = (
        "langchain-approximate-final-wire:v1"
    )


class CacheUsage(FrozenModel):
    input_tokens: int | None = Field(default=None, ge=0, strict=True)
    cache_read_input_tokens: int | None = Field(default=None, ge=0, strict=True)
    cache_creation_input_tokens: int | None = Field(default=None, ge=0, strict=True)


class AdoptionObservation(FrozenModel):
    settlement_id: NonEmptyString
    policy_snapshot_id: Digest
    foreground_endpoint: EndpointIdentity
    summarizer_endpoint: EndpointIdentity
    observed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    repeated_tail: tuple[TailTokenEvidence, ...] | None = None
    before_usage: CacheUsage = Field(default_factory=CacheUsage)
    after_usage: CacheUsage = Field(default_factory=CacheUsage)
    summary_input_tokens: int | None = Field(default=None, ge=0, strict=True)
    summary_output_tokens: int | None = Field(default=None, ge=0, strict=True)
    applied_input_fraction: float | None = Field(
        default=None,
        ge=0,
        allow_inf_nan=False,
    )

    _normalize_time = field_validator("observed_at")(_aware_utc)

    @model_validator(mode="after")
    def validate_tail_evidence(self) -> Self:
        if self.repeated_tail is None:
            return self
        seen: dict[str, int] = {}
        for item in self.repeated_tail:
            previous = seen.setdefault(item.projection_hash, item.tokens)
            if previous != item.tokens:
                raise ValueError("同一尾部投影 hash 的 Token 证据冲突")
        return self

    @property
    def repeated_tail_tokens(self) -> int | None:
        if self.repeated_tail is None:
            return None
        return sum({item.projection_hash: item.tokens for item in self.repeated_tail}.values())

    @property
    def group_key(self) -> str:
        return adoption_group_key(
            self.foreground_endpoint,
            self.summarizer_endpoint,
        )


class TimingSettlement(FrozenModel):
    inserted: bool
    policy_changed: bool
    prepare_fraction: float
    qualified_sample_count: int = Field(ge=0, strict=True)
    last_evaluated_sample_count: int = Field(ge=0, strict=True)


class OutputSettlement(FrozenModel):
    inserted: bool
    policy_changed: bool
    reservation_tokens: int = Field(gt=0, strict=True)
    comparable_sample_count: int = Field(ge=0, strict=True)


class AdoptionSettlement(FrozenModel):
    inserted: bool


class TimingDiagnostics(FrozenModel):
    retained_count: int = Field(ge=0, strict=True)
    eligible_count: int = Field(ge=0, strict=True)
    blocked_count: int = Field(ge=0, strict=True)
    p90_growth_fraction: float | None = None
    preparation_duration_ms: int = Field(ge=0, strict=True)
    generation_duration_ms: int = Field(ge=0, strict=True)
    foreground_blocked_ms: int = Field(ge=0, strict=True)
    exclusions: tuple[tuple[str, int], ...] = ()


class OutputDiagnostics(FrozenModel):
    stage: SummaryStage
    retained_count: int = Field(ge=0, strict=True)
    comparable_count: int = Field(ge=0, strict=True)
    complete_count: int = Field(ge=0, strict=True)
    exhausted_count: int = Field(ge=0, strict=True)
    p90_total_output_tokens: int | None = None


class AdoptionDiagnostics(FrozenModel):
    retained_count: int = Field(ge=0, strict=True)
    repeated_tail_known_count: int = Field(ge=0, strict=True)
    repeated_tail_unknown_count: int = Field(ge=0, strict=True)
    repeated_tail_tokens: int = Field(ge=0, strict=True)
    repeated_tail_token_source: Literal[
        "langchain-approximate-final-wire:v1"
    ] = "langchain-approximate-final-wire:v1"
    before_cache_read_tokens: int = Field(ge=0, strict=True)
    after_cache_read_tokens: int = Field(ge=0, strict=True)
    cache_read_unknown_count: int = Field(ge=0, strict=True)


class PolicyDiagnostics(FrozenModel):
    timing: TimingDiagnostics
    outputs: tuple[OutputDiagnostics, ...]
    adoption: AdoptionDiagnostics


__all__ = [
    "OUTPUT_RESERVATION_TIERS",
    "POLICY_CONTRACT_VERSION",
    "AdoptionDiagnostics",
    "AdoptionObservation",
    "AdoptionSettlement",
    "CacheUsage",
    "CatalogDocument",
    "CatalogFetchResult",
    "CatalogMatchPreview",
    "CatalogPolicyDefaults",
    "CatalogPreview",
    "CatalogState",
    "EndpointIdentity",
    "OutputDiagnostics",
    "OutputObservation",
    "OutputSettlement",
    "OutputStagePolicySnapshot",
    "PolicyDiagnostics",
    "PolicySourceSnapshot",
    "ResolvedPolicySnapshot",
    "SummaryStage",
    "TailTokenEvidence",
    "TimingDiagnostics",
    "TimingObservation",
    "TimingPolicySnapshot",
    "TimingSettlement",
    "TrustedCatalogSource",
    "api_base_fingerprint",
    "parse_trusted_catalog_sources",
    "stable_digest",
]
