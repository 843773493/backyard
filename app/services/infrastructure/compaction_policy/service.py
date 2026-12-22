"""压缩策略 owner：热路径只读不可变内存快照，写入交后台 worker。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from types import MappingProxyType
from typing import Self

import httpx

from app.domain.context_compaction import CompactionPolicy

from .catalog import LoadedCatalog, fetch_catalog, load_builtin_catalog
from .models import (
    OUTPUT_RESERVATION_TIERS,
    AdoptionObservation,
    AdoptionSettlement,
    CatalogFetchResult,
    CatalogPreview,
    CatalogState,
    EndpointIdentity,
    OutputObservation,
    OutputSettlement,
    OutputStagePolicySnapshot,
    PolicyDiagnostics,
    PolicySourceSnapshot,
    ResolvedPolicySnapshot,
    TimingObservation,
    TimingPolicySnapshot,
    TimingSettlement,
    TrustedCatalogSource,
    adoption_group_key,
    stable_digest,
)
from .store import (
    AdoptedCatalogMatch,
    CompactionPolicyStore,
    LearnedOutputState,
    clamp_prepare,
)


@dataclass(frozen=True, slots=True)
class _PolicyCache:
    catalog_state: CatalogState
    adopted_matches: Mapping[str, AdoptedCatalogMatch]
    timing: Mapping[str, TimingPolicySnapshot]
    output: Mapping[str, LearnedOutputState]


class CompactionPolicyOwner:
    """工作区级压缩策略 owner。

    `resolve` 只读取 `_PolicyCache`；它不获取锁、不打开 SQLite、不联网，也不
    扫描观测。后台结算和目录动作提交后以整体替换发布新 cache，已经返回的
    Pydantic 快照保持不可变。
    """

    def __init__(
        self,
        workspace_root: Path,
        *,
        trusted_sources: Sequence[TrustedCatalogSource] = (),
    ) -> None:
        source_map = {source.source_id: source for source in trusted_sources}
        if len(source_map) != len(trusted_sources):
            raise ValueError("压缩策略受信目录 source_id 必须唯一")
        self._trusted_sources = MappingProxyType(source_map)
        self._builtin: LoadedCatalog = load_builtin_catalog()
        self._store = CompactionPolicyStore(workspace_root)
        self._cache_lock = RLock()
        self._store.prune()
        self._cache = self._load_cache()

    def _load_cache(self) -> _PolicyCache:
        return _PolicyCache(
            catalog_state=self._store.catalog_state(builtin=self._builtin),
            adopted_matches=MappingProxyType(self._store.load_adopted_matches()),
            timing=MappingProxyType(self._store.load_timing_states()),
            output=MappingProxyType(self._store.load_output_states()),
        )

    def _refresh_cache(self) -> None:
        replacement = self._load_cache()
        with self._cache_lock:
            self._cache = replacement

    @staticmethod
    def _validate_explicit_apply(explicit_apply: float | None) -> float | None:
        if explicit_apply is None:
            return None
        if isinstance(explicit_apply, bool) or not isinstance(
            explicit_apply,
            (int, float),
        ):
            raise TypeError("最晚压缩比例必须是数值或 None")
        value = float(explicit_apply)
        if not 0.60 <= value <= 0.99:
            raise ValueError("最晚压缩比例必须位于 [0.60, 0.99]")
        return value

    @staticmethod
    def _legal_output_tiers(
        baseline: int,
        hard_limit_tokens: int | None,
    ) -> tuple[int, ...]:
        if hard_limit_tokens is not None:
            if type(hard_limit_tokens) is not int or hard_limit_tokens <= 0:
                raise ValueError("摘要真实输出硬上限必须是正整数或 None")
            tiers = tuple(
                value
                for value in OUTPUT_RESERVATION_TIERS
                if value <= hard_limit_tokens
            )
            if not tiers:
                return (hard_limit_tokens,)
            return tiers
        # 未核实硬上限时只允许当前有据基线，不能把目录建议当作能力授权。
        return (baseline,)

    def resolve(
        self,
        *,
        foreground: EndpointIdentity,
        summarizer: EndpointIdentity,
        explicit_apply: float | None,
        output_hard_limit_tokens: int | None,
    ) -> ResolvedPolicySnapshot:
        """解析新任务的冻结策略；常规请求路径不会访问 SQLite。"""

        explicit_apply = self._validate_explicit_apply(explicit_apply)
        cache = self._cache
        adopted = cache.adopted_matches.get(summarizer.stable_key)
        if adopted is None:
            builtin_entry = self._builtin.document.matching_entry(summarizer)
            if builtin_entry is None:
                entry_id = None
                defaults = self._builtin.document.defaults
            else:
                entry_id = builtin_entry.entry_id
                defaults = builtin_entry.policy
            baseline_prepare = defaults.prepare_fraction
            catalog_apply = defaults.apply_fraction
            baseline_output = defaults.output_reservation_tokens
            source_kind = "builtin"
            source_id = "builtin"
            source_revision = self._builtin.document.revision
            source_content_hash = self._builtin.content_hash
        else:
            entry_id = adopted.entry_id
            baseline_prepare = adopted.prepare_fraction
            catalog_apply = adopted.apply_fraction
            baseline_output = adopted.output_reservation_tokens
            source_kind = "catalog"
            source_id = cache.catalog_state.source_id
            source_revision = cache.catalog_state.revision
            source_content_hash = cache.catalog_state.content_hash
        apply_fraction = explicit_apply if explicit_apply is not None else catalog_apply
        baseline_prepare = clamp_prepare(baseline_prepare, apply_fraction)

        timing_group = self._store.timing_group_key(foreground, summarizer)
        learned_timing = cache.timing.get(timing_group)
        prepare_fraction = (
            baseline_prepare
            if learned_timing is None
            else clamp_prepare(learned_timing.prepare_fraction, apply_fraction)
        )
        timing = TimingPolicySnapshot(
            group_key=timing_group,
            baseline_prepare_fraction=baseline_prepare,
            prepare_fraction=prepare_fraction,
            apply_fraction=apply_fraction,
            qualified_sample_count=(
                learned_timing.qualified_sample_count
                if learned_timing is not None
                else 0
            ),
            last_evaluated_sample_count=(
                learned_timing.last_evaluated_sample_count
                if learned_timing is not None
                else 0
            ),
        )
        legal_tiers = self._legal_output_tiers(
            baseline_output,
            output_hard_limit_tokens,
        )
        # 若真实硬上限小于目录基线，使用唯一有据的小上限；若上限更大，
        # 目录基线裁到合法档而不是从总窗口推导新的请求参数。
        effective_baseline = min(baseline_output, max(legal_tiers))
        if effective_baseline not in legal_tiers:
            effective_baseline = min(
                legal_tiers,
                key=lambda value: abs(value - effective_baseline),
            )
        outputs = []
        for stage in ("chunk", "merge"):
            group_key = self._store.output_group_key(summarizer, stage)
            learned = cache.output.get(group_key)
            reservation = effective_baseline
            comparable = 0
            if learned is not None:
                comparable = learned.comparable_sample_count
                if learned.reservation_tokens in legal_tiers:
                    reservation = learned.reservation_tokens
            outputs.append(
                OutputStagePolicySnapshot(
                    stage=stage,
                    group_key=group_key,
                    baseline_reservation_tokens=effective_baseline,
                    reservation_tokens=reservation,
                    hard_limit_tokens=output_hard_limit_tokens,
                    legal_tiers=legal_tiers,
                    comparable_sample_count=comparable,
                )
            )
        source = PolicySourceSnapshot(
            source=source_kind,
            source_id=source_id,
            revision=source_revision,
            content_hash=source_content_hash,
            catalog_generation=cache.catalog_state.generation,
            entry_id=entry_id,
        )
        policy = CompactionPolicy(
            prepare_fraction=prepare_fraction,
            apply_fraction=apply_fraction,
            target_fraction=0.55,
        )
        identity = {
            "policy": policy.model_dump(mode="json"),
            "source": source.model_dump(mode="json"),
            "timing": timing.model_dump(mode="json"),
            "outputs": [value.model_dump(mode="json") for value in outputs],
        }
        snapshot_id = stable_digest(
            "backyard.compaction.resolved-policy.v1",
            identity,
        )
        return ResolvedPolicySnapshot(
            snapshot_id=snapshot_id,
            policy=policy,
            source=source,
            timing=timing,
            output_stages=tuple(outputs),
            adoption_group_key=adoption_group_key(foreground, summarizer),
        )

    def catalog_state(self) -> CatalogState:
        return self._cache.catalog_state

    @property
    def trusted_catalog_available(self) -> bool:
        return bool(self._trusted_sources)

    @property
    def trusted_source_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._trusted_sources))

    async def fetch_catalog(
        self,
        source_id: str,
        *,
        client: httpx.AsyncClient,
    ) -> CatalogFetchResult:
        source = self._trusted_sources.get(source_id)
        if source is None:
            if not self._trusted_sources:
                raise ValueError("当前工作区未配置受信压缩策略目录；内置策略仍可用")
            raise KeyError(f"压缩策略目录来源不受信: source_id={source_id}")
        catalog = await fetch_catalog(source, client=client)
        with self._cache_lock:
            return self._store.save_catalog_preview(
                source_id=source_id,
                catalog=catalog,
                fetched_at=datetime.now(UTC),
            )

    def preview_catalog(
        self,
        preview_id: str,
        *,
        endpoints: Iterable[EndpointIdentity],
        explicit_apply: float | None,
    ) -> CatalogPreview:
        explicit_apply = self._validate_explicit_apply(explicit_apply)
        with self._cache_lock:
            return self._store.preview_catalog(
                preview_id=preview_id,
                endpoints=endpoints,
                explicit_apply=explicit_apply,
            )

    def adopt_catalog(
        self,
        preview_id: str,
        *,
        expected_revision: str,
        expected_content_hash: str,
        expected_match_hash: str,
    ) -> CatalogState:
        with self._cache_lock:
            state = self._store.adopt_catalog(
                preview_id=preview_id,
                expected_revision=expected_revision,
                expected_content_hash=expected_content_hash,
                expected_match_hash=expected_match_hash,
            )
            self._refresh_cache()
            return state

    def restore_builtin(self) -> CatalogState:
        with self._cache_lock:
            state = self._store.restore_builtin()
            self._refresh_cache()
            return state

    def settle_timing(self, observation: TimingObservation) -> TimingSettlement:
        with self._cache_lock:
            result = self._store.settle_timing(observation)
            self._refresh_cache()
            return result

    def settle_output(self, observation: OutputObservation) -> OutputSettlement:
        with self._cache_lock:
            result = self._store.settle_output(observation)
            self._refresh_cache()
            return result

    def settle_adoption(
        self,
        observation: AdoptionObservation,
    ) -> AdoptionSettlement:
        with self._cache_lock:
            result = self._store.settle_adoption(observation)
            self._refresh_cache()
            return result

    def settle_batch(
        self,
        observations: Sequence[
            TimingObservation | OutputObservation | AdoptionObservation
        ],
    ) -> tuple[TimingSettlement | OutputSettlement | AdoptionSettlement, ...]:
        with self._cache_lock:
            result = self._store.settle_batch(observations)
            self._refresh_cache()
            return result

    def diagnostics(self, snapshot: ResolvedPolicySnapshot) -> PolicyDiagnostics:
        return self._store.diagnostics(
            timing_group_key=snapshot.timing.group_key,
            output_group_keys=tuple(
                (value.stage, value.group_key)
                for value in snapshot.output_stages
            ),
            adoption_group_key=snapshot.adoption_group_key,
        )

    def prune(self, *, now: datetime | None = None) -> int:
        with self._cache_lock:
            deleted = self._store.prune(now=now)
            if deleted:
                self._refresh_cache()
            return deleted

    def close(self) -> None:
        with self._cache_lock:
            self._store.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


__all__ = ["CompactionPolicyOwner"]
