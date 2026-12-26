import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest

from app.gateway.control.provider_usage import (
    UsageLedger,
    UsageQuery,
    UsageSync,
    UsageSyncConflict,
)
from app.services.infrastructure.provider_usage.models import (
    BUCKETS_MS,
    UsageGroup,
    UsageMetrics,
)

A = "00000000-0000-4000-8000-000000000001"
B = "00000000-0000-4000-8000-000000000002"
GATEWAY = "gateway_" + "1" * 32
QUERY = UsageQuery(start_day=date(2025, 1, 1), end_day=date(2025, 12, 31))


@pytest.fixture
def ledger(tmp_path: Path) -> UsageLedger:
    return UsageLedger(GATEWAY, tmp_path / "provider-usage.sqlite")


def _group(day: str, revision: int, count: int, amount: str, *, slow: bool = False,
           source: str = "shared", credential_version: str = "1") -> UsageGroup:
    metrics = UsageMetrics(attempts=count, succeeded=count, upstream_samples=count,
                           upstream={"USD": amount}, reference={"EUR": amount}, reference_samples=count,
                           quantities={"input_tokens": count * 10}, quantity_samples={"input_tokens": count},
                           cache_samples=count, cache_read_tokens=count, cache_input_tokens=count * 10,
                           speed_samples=count, speed_output_tokens=count * 50, speed_elapsed_ms=count * 1000)
    metrics.first_output_ms[BUCKETS_MS.index(10000 if slow else 100)] = count
    metrics.elapsed_ms[-1 if slow else BUCKETS_MS.index(500)] = count
    return UsageGroup(day=day, revision=revision, provider_id="alias", provider_source=source,
                      model="past-model", purpose="dialogue", credential_ref="historical-ref",
                      credential_version=credential_version, metrics=metrics)


def _page(*groups: UsageGroup, after: int = 0, latest: int | None = None, epoch: int = 1,
          open_id: str | None = None, closed: bool = False, generation: str = "original") -> UsageSync:
    revision = groups[-1].revision if groups else after
    return UsageSync(gateway_id=GATEWAY, generation=generation, open_epoch=epoch, open_id=open_id or f"{epoch:032x}",
                     started_at="2025-01-01T00:00:00+00:00", closed=closed, has_gap=False,
                     after_revision=after, revision=revision, latest_revision=revision if latest is None else latest,
                     groups=list(groups))


async def test_acknowledges_actual_pages_after_loss_and_rejects_conflicting_replay(ledger: UsageLedger) -> None:
    past = _group("2025-12-30", 1, 1, "6")
    revised = _group("2025-12-30", 3, 2, "13")
    other = _group("2025-12-31", 2, 1, "4", source="workspace", credential_version="2")
    await ledger.receive(A, _page(past, latest=3))
    with pytest.raises(UsageSyncConflict, match="缺页"):
        await ledger.receive(A, _page(revised, after=2))
    halfway = ledger.query(QUERY, {A}, {A})
    assert halfway.sources[0].pending
    assert halfway.metrics.upstream == {"USD": "6"}

    reloaded = UsageLedger(GATEWAY, ledger.path)
    assert await reloaded.receive(A, _page(past, latest=3)) == 1
    assert await reloaded.receive(A, _page(other, revised, after=1)) == 3
    revision_token = reloaded.revision
    assert await reloaded.receive(A, _page(past, latest=3)) == 1
    assert reloaded.revision == revision_token
    changed = other.model_copy(update={"metrics": UsageMetrics(attempts=9)})
    with pytest.raises(UsageSyncConflict, match="同修订"):
        await reloaded.receive(A, _page(changed, after=1, latest=3))
    assert reloaded.query(QUERY, {A}, {A}).metrics.upstream == {"USD": "17"}
    with pytest.raises(UsageSyncConflict, match="回退"):
        await reloaded.receive(A, _page(past, epoch=2))
    with pytest.raises(UsageSyncConflict, match="世代冲突"):
        await reloaded.receive(A, _page(epoch=2, generation="rebuilt"))
    detail = reloaded.query(QUERY.model_copy(update={"provider_source": "workspace", "credential_version": "2"}), set(), set())
    assert detail.sources[0].removed and detail.sources[0].pending
    assert detail.metrics.attempts == 1
    assert detail.metrics.upstream == {"USD": "4"}


async def test_close_is_bound_to_open_interval_and_force_leaves_pending(ledger: UsageLedger) -> None:
    await ledger.require_settled(A, False)
    with pytest.raises(UsageSyncConflict, match="未登记"):
        await ledger.receive(A, _page(closed=True))
    await ledger.receive(A, _page())
    with pytest.raises(ValueError, match="未结清"):
        await ledger.require_settled(A, False)
    await ledger.require_settled(A, True)
    assert ledger.query(QUERY, set(), set()).sources[0].pending
    await ledger.receive(A, _page(closed=True))
    await ledger.receive(A, _page())
    await ledger.require_settled(A, False)

    await ledger.receive(A, _page(epoch=2))
    with pytest.raises(UsageSyncConflict, match="区间冲突"):
        await ledger.receive(A, _page(closed=True))
    with pytest.raises(UsageSyncConflict, match="区间冲突"):
        await ledger.receive(A, _page(epoch=2, open_id="f" * 32))
    with pytest.raises(ValueError, match="未结清"):
        await ledger.require_settled(A, False)

    await ledger.receive(A, _page(epoch=2, closed=True))
    with pytest.raises(UsageSyncConflict, match="已结清"):
        await ledger.receive(A, _page(_group("2025-12-31", 1, 1, "2"), epoch=2))
    await ledger.receive(A, _page(epoch=2, closed=True))
    await ledger.require_settled(A, False)


async def test_retired_cross_year_source_keeps_buckets_amount_and_dimensions(ledger: UsageLedger) -> None:
    await ledger.receive(A, _page(_group("2025-12-30", 1, 99, "13")))
    old = _group("2025-12-31", 1, 1, "1", slow=True, credential_version="2")
    await ledger.receive(B, _page(old))
    revised = _group("2025-12-31", 2, 10, "6", slow=True, credential_version="2")
    await ledger.receive(B, _page(revised, after=1, closed=True))
    await ledger.receive(B, _page(old))
    await ledger.require_settled(B, False)
    reloaded = UsageLedger(GATEWAY, ledger.path)
    report = reloaded.query(QUERY, {A}, {A})
    assert report.metrics.attempts == 109
    assert report.metrics.upstream == {"USD": "19"}
    assert report.metrics.reference == {"EUR": "19"}
    assert report.metrics.quantities == {"input_tokens": 1090}
    assert report.metrics.cache_read_tokens / report.metrics.cache_input_tokens == 0.1
    assert report.metrics.speed_output_tokens * 1000 / report.metrics.speed_elapsed_ms == 50
    for fraction, expected in [(50, 100), (95, 10000)]:
        rank = (fraction * sum(report.metrics.first_output_ms) + 99) // 100
        for boundary, count in zip(BUCKETS_MS, report.metrics.first_output_ms, strict=False):
            rank -= count
            if rank <= 0:
                assert boundary == expected
                break
        else:
            pytest.fail("未找到分位数所在桶")
    assert report.metrics.elapsed_ms[-1] == 10
    assert report.sources[1].removed and not report.sources[1].pending
    only_b = reloaded.query(QUERY.model_copy(update={"workspace_id": B}), {A}, {A})
    assert only_b.metrics.upstream == {"USD": "6"}
    assert only_b.metrics.attempts == 10
    assert reloaded.query(QUERY.model_copy(update={"preview": True}), {A}, {A}).metrics == report.metrics

    bad = _group("2025-12-31", 2, 10, "6")
    bad.metrics.bucket_version = 2
    with pytest.raises(ValueError, match="分桶版本"):
        _page(bad, after=1)


async def test_rollup_tracks_shared_sources_retractions_and_confirmed_zero(ledger: UsageLedger) -> None:
    day = "2025-12-30"
    await ledger.receive(A, _page(_group(day, 1, 1, "3")))
    await ledger.receive(B, _page(_group(day, 1, 1, "0"), _group(day, 2, 1, "9", source="workspace")))
    replaced = _group(day, 2, 1, "0")
    replaced.metrics = UsageMetrics(attempts=1, failed=1)
    await ledger.receive(A, _page(replaced, after=1))
    shared = ledger.query(QUERY.model_copy(update={"provider_source": "shared"}), set(), set())
    assert shared.metrics.upstream == {"USD": "0"}
    assert shared.metrics.upstream_samples == 1
    assert shared.metrics.attempts == 2
    assert shared.metrics.quantities == {"input_tokens": 10}
    await ledger.receive(B, _page(replaced.model_copy(update={"revision": 3}), after=2))
    summary = ledger.query(QUERY, set(), set())
    detailed = ledger.query(QUERY.model_copy(update={"model": "past-model"}), set(), set())
    assert summary == detailed
    assert summary.metrics.upstream == {"USD": "9"}
    assert summary.providers[0].metrics.upstream == {}
    assert summary.providers[0].metrics.quantity_samples == {}


async def test_rejected_schema_and_interrupted_commit_keep_original_ledger(ledger: UsageLedger) -> None:
    await ledger.receive(A, _page())
    changed = _page(_group("2025-12-31", 1, 1, "19"), closed=True)
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.execute("""CREATE TRIGGER fail_source BEFORE UPDATE ON usage_sources
                      BEGIN SELECT RAISE(ABORT, '登记中断'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="登记中断"):
        await ledger.receive(A, changed)
    assert ledger.query(QUERY, set(), set()).metrics.attempts == 0
    assert ledger.query(QUERY.model_copy(update={"workspace_id": A}), set(), set()).metrics.attempts == 0
    with pytest.raises(ValueError, match="未结清"):
        await ledger.require_settled(A, False)
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.execute("DROP TRIGGER fail_source")
    await ledger.receive(A, changed)
    await ledger.require_settled(A, False)
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.execute("INSERT INTO schema_migrations VALUES (2, CURRENT_TIMESTAMP)")
    before = ledger.path.read_bytes()
    with pytest.raises(RuntimeError, match="版本未知"):
        ledger.query(QUERY, set(), set())
    with pytest.raises(RuntimeError, match="版本未知"):
        await ledger.receive(A, changed)
    assert before == ledger.path.read_bytes()
