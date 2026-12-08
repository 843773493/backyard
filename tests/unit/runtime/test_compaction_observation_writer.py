"""压缩观测 writer 的有界、失败报告与关闭排空合同。"""

from __future__ import annotations

from unittest.mock import Mock

from app.runtime.compaction_observation import CompactionObservationWriter
from app.services.infrastructure.compaction_policy.models import (
    TimingObservation,
    TimingPolicySnapshot,
    stable_digest,
)


class _Owner:
    def __init__(self, *, fail_identity: str | None = None) -> None:
        self.fail_identity = fail_identity
        self.batches: list[tuple[TimingObservation, ...]] = []
        self.closed = False

    def settle_batch(self, batch) -> tuple[object, ...]:
        self.batches.append(tuple(batch))
        if batch[0].settlement_id == self.fail_identity:
            raise RuntimeError("settlement-failed")
        return ()

    def close(self) -> None:
        self.closed = True


def _observation(identity: str) -> TimingObservation:
    return TimingObservation(
        settlement_id=identity,
        basis=TimingPolicySnapshot(
            group_key=stable_digest("writer-test", "group"),
            baseline_prepare_fraction=0.8,
            prepare_fraction=0.8,
            apply_fraction=0.9,
            qualified_sample_count=0,
            last_evaluated_sample_count=0,
        ),
        automatic_background=True,
        complete_applicable_result=True,
        foreground_dispatches=1,
        growth_tokens=100,
        effective_budget_tokens=1_000,
        idle_fraction=0.01,
        blocked=False,
        preparation_duration_ms=1,
        generation_duration_ms=2,
        foreground_blocked_ms=0,
    )


async def test_bind_flushes_prebound_queue_and_close_drains_worker() -> None:
    owner = _Owner()
    writer = CompactionObservationWriter(owner)
    writer.submit(_observation("before-bind"))
    writer.bind()
    writer.submit(_observation("after-bind"))

    await writer.close()

    assert [item.settlement_id for batch in owner.batches for item in batch] == [
        "before-bind",
        "after-bind",
    ]
    assert owner.closed


async def test_queue_limit_and_failed_item_are_reported_while_unrelated_items_continue(monkeypatch) -> None:
    owner = _Owner(fail_identity="bounded-7")
    writer = CompactionObservationWriter(owner)
    report = Mock()
    monkeypatch.setattr("app.runtime.compaction_observation.report_failure", report)
    for index in range(257):
        writer.submit(_observation(f"bounded-{index}"))

    await writer.close()

    assert [batch[0].settlement_id for batch in owner.batches] == [
        f"bounded-{index}" for index in range(256)
    ]
    assert all(len(batch) == 1 for batch in owner.batches)
    assert report.call_count == 2
    assert "队列已满" in report.call_args_list[0].kwargs["detail"]
    assert "持久化失败" in report.call_args_list[1].kwargs["detail"]
    assert owner.closed
