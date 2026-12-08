"""有界观测、独立学习、持久化和不可变热路径。"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.core.sqlite_state import sqlite_file_uri
from app.services.infrastructure.compaction_policy import (
    AdoptionObservation,
    CacheUsage,
    CompactionPolicyOwner,
    EndpointIdentity,
    ObservationConflictError,
    OutputObservation,
    TailTokenEvidence,
    TimingObservation,
)


def _timing(
    snapshot,
    identity: str,
    *,
    growth_fraction: float,
    blocked: bool = False,
    exclusion_reason: str | None = None,
) -> TimingObservation:
    budget = 100_000
    return TimingObservation(
        settlement_id=identity,
        basis=snapshot.timing,
        observed_at=datetime.now(UTC),
        automatic_background=True,
        complete_applicable_result=True,
        foreground_dispatches=1,
        growth_tokens=round(budget * growth_fraction),
        effective_budget_tokens=budget,
        idle_fraction=0.01,
        blocked=blocked,
        preparation_duration_ms=10,
        generation_duration_ms=20,
        foreground_blocked_ms=5 if blocked else 0,
        exclusion_reason=exclusion_reason,
    )


def test_resolve_is_lock_free_immutable_and_keeps_unknown_output_limit(
    policy_owner: CompactionPolicyOwner,
    endpoint: EndpointIdentity,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = policy_owner.resolve(
        foreground=endpoint,
        summarizer=endpoint,
        explicit_apply=None,
        output_hard_limit_tokens=None,
    )
    assert first.policy.model_dump() == {
        "prepare_fraction": 0.8,
        "apply_fraction": 0.9,
        "target_fraction": 0.55,
    }
    assert first.source.source == "builtin"
    assert first.output_for("chunk").reservation_tokens == 16_384
    assert first.output_for("chunk").hard_limit_tokens is None
    assert first.output_for("chunk").legal_tiers == (16_384,)

    def reject_database_read():
        raise AssertionError("resolve 不得读取 SQLite")

    monkeypatch.setattr(
        policy_owner._store._database,
        "connection",
        reject_database_read,
    )
    second = policy_owner.resolve(
        foreground=endpoint,
        summarizer=endpoint,
        explicit_apply=0.60,
        output_hard_limit_tokens=None,
    )
    assert second.policy.prepare_fraction == pytest.approx(0.58)
    assert second.policy.apply_fraction == 0.60
    assert first.policy.prepare_fraction == 0.8


def test_endpoint_identity_rejects_ambiguous_query_and_isolates_real_api_base(
    endpoint: EndpointIdentity,
) -> None:
    with pytest.raises(ValueError, match="无法证明部署身份"):
        EndpointIdentity.from_api_base(
            provider_id="provider-a",
            model_id="model-a",
            protocol="responses",
            api_base="https://api.example.test/v1?deployment=other",
            capability_generation="profile-v1",
            prompt_contract_version="summary-v1",
        )
    other = EndpointIdentity.from_api_base(
        provider_id=endpoint.provider_id,
        model_id=endpoint.model_id,
        protocol=endpoint.protocol,
        api_base="https://other.example.test/v1",
        capability_generation=endpoint.capability_generation,
        prompt_contract_version=endpoint.prompt_contract_version,
        deployment_id=endpoint.deployment_id,
    )
    assert endpoint.stable_key != other.stable_key


def test_timing_learning_uses_twenty_samples_p90_and_idempotent_settlement(
    policy_owner: CompactionPolicyOwner,
    endpoint: EndpointIdentity,
) -> None:
    frozen = policy_owner.resolve(
        foreground=endpoint,
        summarizer=endpoint,
        explicit_apply=None,
        output_hard_limit_tokens=65_536,
    )
    observations = [
        _timing(frozen, f"cycle-{index}", growth_fraction=0.20)
        for index in range(20)
    ]
    results = policy_owner.settle_batch(observations)
    assert results[-1].policy_changed is True
    assert results[-1].prepare_fraction == pytest.approx(0.78)
    assert frozen.policy.prepare_fraction == 0.8

    repeated = policy_owner.settle_timing(observations[-1])
    assert repeated.inserted is False
    with pytest.raises(ObservationConflictError):
        policy_owner.settle_timing(
            _timing(frozen, "cycle-19", growth_fraction=0.19)
        )
    learned = policy_owner.resolve(
        foreground=endpoint,
        summarizer=endpoint,
        explicit_apply=None,
        output_hard_limit_tokens=65_536,
    )
    assert learned.policy.prepare_fraction == pytest.approx(0.78)
    assert learned.timing.qualified_sample_count == 20
    assert learned.timing.last_evaluated_sample_count == 20


def test_ineligible_failures_do_not_learn_and_blocked_sample_prevents_recovery(
    policy_owner: CompactionPolicyOwner,
    endpoint: EndpointIdentity,
) -> None:
    frozen = policy_owner.resolve(
        foreground=endpoint,
        summarizer=endpoint,
        explicit_apply=None,
        output_hard_limit_tokens=65_536,
    )
    for index in range(25):
        policy_owner.settle_timing(
            _timing(
                frozen,
                f"queued-{index}",
                growth_fraction=0.04,
                exclusion_reason="queued",
            )
        )
    for index in range(20):
        policy_owner.settle_timing(
            _timing(
                frozen,
                f"active-{index}",
                growth_fraction=0.04,
                blocked=index == 0,
            )
        )
    current = policy_owner.resolve(
        foreground=endpoint,
        summarizer=endpoint,
        explicit_apply=None,
        output_hard_limit_tokens=65_536,
    )
    assert current.policy.prepare_fraction == 0.8
    assert current.timing.qualified_sample_count == 20
    diagnostics = policy_owner.diagnostics(current)
    assert diagnostics.timing.eligible_count == 20
    assert diagnostics.timing.blocked_count == 1
    assert dict(diagnostics.timing.exclusions) == {"queued": 25}


def test_foreground_dispatch_without_context_growth_is_not_qualified(
    policy_owner: CompactionPolicyOwner,
    endpoint: EndpointIdentity,
) -> None:
    frozen = policy_owner.resolve(
        foreground=endpoint,
        summarizer=endpoint,
        explicit_apply=None,
        output_hard_limit_tokens=65_536,
    )

    result = policy_owner.settle_timing(
        _timing(frozen, "zero-growth", growth_fraction=0)
    )

    assert result.qualified_sample_count == 0
    diagnostics = policy_owner.diagnostics(frozen).timing
    assert diagnostics.eligible_count == 0
    assert dict(diagnostics.exclusions) == {"no_growth": 1}


def test_timing_reestimates_after_each_ten_new_samples_beyond_retained_window(
    policy_owner: CompactionPolicyOwner,
    endpoint: EndpointIdentity,
) -> None:
    frozen = policy_owner.resolve(
        foreground=endpoint,
        summarizer=endpoint,
        explicit_apply=None,
        output_hard_limit_tokens=65_536,
    )
    for index in range(20):
        policy_owner.settle_timing(
            _timing(frozen, f"early-{index}", growth_fraction=0.20)
        )
    for index in range(60):
        current = policy_owner.resolve(
            foreground=endpoint,
            summarizer=endpoint,
            explicit_apply=None,
            output_hard_limit_tokens=65_536,
        )
        policy_owner.settle_timing(
            _timing(current, f"spare-{index}", growth_fraction=0.04)
        )
    learned = policy_owner.resolve(
        foreground=endpoint,
        summarizer=endpoint,
        explicit_apply=None,
        output_hard_limit_tokens=65_536,
    )
    assert learned.timing.qualified_sample_count == 80
    assert learned.timing.last_evaluated_sample_count == 80
    # 前 20 个高增长样本先每 10 个样本各提前 0.02；第 80 个样本时
    # 近期 64 条已由低增长主导，因此只允许单步回升到 0.70。
    assert learned.policy.prepare_fraction == pytest.approx(0.70)
    assert policy_owner.diagnostics(learned).timing.retained_count == 64


def test_output_learning_is_stage_local_and_ignores_general_failures(
    policy_owner: CompactionPolicyOwner,
    endpoint: EndpointIdentity,
) -> None:
    frozen = policy_owner.resolve(
        foreground=endpoint,
        summarizer=endpoint,
        explicit_apply=None,
        output_hard_limit_tokens=65_536,
    )
    chunk = frozen.output_for("chunk")
    for index in range(8):
        policy_owner.settle_output(
            OutputObservation(
                settlement_id=f"network-{index}",
                basis=chunk,
                completion="network_error",
                comparable=True,
            )
        )
    for index in range(2):
        result = policy_owner.settle_output(
            OutputObservation(
                settlement_id=f"exhausted-{index}",
                basis=chunk,
                completion="output_limit",
                comparable=True,
                total_output_tokens=16_384,
            )
        )
    assert result.policy_changed is True
    raised = policy_owner.resolve(
        foreground=endpoint,
        summarizer=endpoint,
        explicit_apply=None,
        output_hard_limit_tokens=65_536,
    )
    assert raised.output_for("chunk").reservation_tokens == 32_768
    assert raised.output_for("merge").reservation_tokens == 16_384
    assert raised.output_for("chunk").comparable_sample_count == 2

    raised_chunk = raised.output_for("chunk")
    for index in range(10):
        policy_owner.settle_output(
            OutputObservation(
                settlement_id=f"complete-{index}",
                basis=raised_chunk,
                completion="complete",
                comparable=True,
                total_output_tokens=14_000,
                visible_output_tokens=13_000,
                reasoning_output_tokens=1_000,
            )
        )
    lowered = policy_owner.resolve(
        foreground=endpoint,
        summarizer=endpoint,
        explicit_apply=None,
        output_hard_limit_tokens=65_536,
    )
    assert lowered.output_for("chunk").reservation_tokens == 16_384


def test_adoption_observation_deduplicates_tail_and_preserves_unknown_cache_usage(
    policy_owner: CompactionPolicyOwner,
    endpoint: EndpointIdentity,
) -> None:
    frozen = policy_owner.resolve(
        foreground=endpoint,
        summarizer=endpoint,
        explicit_apply=None,
        output_hard_limit_tokens=65_536,
    )
    tail_hash = "sha256:jcs:v1:" + "a" * 64
    known = AdoptionObservation(
        settlement_id="adoption-known",
        policy_snapshot_id=frozen.snapshot_id,
        foreground_endpoint=endpoint,
        summarizer_endpoint=endpoint,
        repeated_tail=(
            TailTokenEvidence(projection_hash=tail_hash, tokens=120),
            TailTokenEvidence(projection_hash=tail_hash, tokens=120),
        ),
        before_usage=CacheUsage(cache_read_input_tokens=80),
        after_usage=CacheUsage(cache_read_input_tokens=50),
    )
    policy_owner.settle_adoption(known)
    policy_owner.settle_timing(
        _timing(frozen, "adoption-snapshot-refresh", growth_fraction=0.20)
    )
    refreshed = policy_owner.resolve(
        foreground=endpoint,
        summarizer=endpoint,
        explicit_apply=None,
        output_hard_limit_tokens=65_536,
    )
    assert refreshed.snapshot_id != frozen.snapshot_id
    assert refreshed.adoption_group_key == frozen.adoption_group_key
    assert known.group_key == refreshed.adoption_group_key
    policy_owner.settle_adoption(
        AdoptionObservation(
            settlement_id="adoption-unknown",
            policy_snapshot_id=refreshed.snapshot_id,
            foreground_endpoint=endpoint,
            summarizer_endpoint=endpoint,
        )
    )
    diagnostics = policy_owner.diagnostics(refreshed).adoption
    assert diagnostics.retained_count == 2
    assert diagnostics.repeated_tail_known_count == 1
    assert diagnostics.repeated_tail_unknown_count == 1
    assert diagnostics.repeated_tail_tokens == 120
    assert (
        diagnostics.repeated_tail_token_source
        == "langchain-approximate-final-wire:v1"
    )
    assert diagnostics.before_cache_read_tokens == 80
    assert diagnostics.after_cache_read_tokens == 50
    assert diagnostics.cache_read_unknown_count == 1


def test_learning_survives_restart_without_persisting_raw_identity(
    policy_workspace: Path,
    endpoint: EndpointIdentity,
) -> None:
    with CompactionPolicyOwner(policy_workspace) as owner:
        frozen = owner.resolve(
            foreground=endpoint,
            summarizer=endpoint,
            explicit_apply=None,
            output_hard_limit_tokens=65_536,
        )
        for index in range(20):
            owner.settle_timing(
                _timing(frozen, f"private-session/thread-{index}", growth_fraction=0.20)
            )
        database = owner._store.path
    with CompactionPolicyOwner(policy_workspace) as reopened:
        restored = reopened.resolve(
            foreground=endpoint,
            summarizer=endpoint,
            explicit_apply=None,
            output_hard_limit_tokens=65_536,
        )
        assert restored.policy.prepare_fraction == pytest.approx(0.78)
    sqlite_bytes = database.read_bytes()
    assert b"private-session/thread" not in sqlite_bytes
    assert endpoint.provider_id.encode() not in sqlite_bytes
    assert endpoint.model_id.encode() not in sqlite_bytes


def test_expired_observation_is_rejected_and_prune_keeps_global_bound(
    policy_workspace: Path,
    endpoint: EndpointIdentity,
) -> None:
    with CompactionPolicyOwner(policy_workspace) as owner:
        frozen = owner.resolve(
            foreground=endpoint,
            summarizer=endpoint,
            explicit_apply=None,
            output_hard_limit_tokens=65_536,
        )
        expired = _timing(frozen, "expired", growth_fraction=0.2).model_copy(
            update={"observed_at": datetime.now(UTC) - timedelta(days=31)}
        )
        with pytest.raises(ValueError, match="超过 30 天"):
            owner.settle_timing(expired)
        database = owner._store.path
    with sqlite3.connect(sqlite_file_uri(database), uri=True) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        rows = []
        details = []
        for index in range(4_120):
            identity = f"{index:064x}"
            rows.append((identity, "adoption", identity, now_ms + index))
            details.append((identity, "0" * 64))
        connection.executemany(
            "INSERT INTO observation_receipts VALUES (?, ?, ?, ?)",
            [(row[0], row[1], "f" * 64, row[3]) for row in rows],
        )
        connection.executemany(
            "INSERT INTO observation_events VALUES (?, ?, ?, ?)",
            rows,
        )
        connection.executemany(
            """
            INSERT INTO adoption_observations(
                observation_hash, policy_snapshot_hash
            ) VALUES (?, ?)
            """,
            details,
        )
        connection.commit()
    with CompactionPolicyOwner(policy_workspace) as owner:
        assert owner.prune() >= 0
    with sqlite3.connect(sqlite_file_uri(database), uri=True) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM observation_events"
        ).fetchone() == (4_096,)
