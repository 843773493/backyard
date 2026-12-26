"""通过 Gateway 诊断 owner 验证采集、结算和各精度的保留窗口。"""

import asyncio
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Event

import pytest
from backyard_plugin_sdk.observation import (
    RuntimeProcessResources,
    StatisticsRuntimeSettings,
)

from app.core.sqlite_state import SQLiteStateDatabase
from app.gateway.runtime import diagnostic_history as diagnostics
from app.gateway.runtime import instance_resources
from app.gateway.runtime.diagnostic_history import (
    DAY,
    HOUR,
    MINUTE,
    DiagnosticHistory,
    history_path,
    open_history,
)


@dataclass
class ObservationClock:
    now: int = 100 * DAY

    def step(self, milliseconds: int) -> None:
        self.now += milliseconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ObservationClock:
    clock = ObservationClock()
    monkeypatch.setattr(diagnostics, "_now", lambda: clock.now)
    monkeypatch.setattr(diagnostics, "_monotonic", lambda: clock.now / 1000)
    return clock


@pytest.fixture
def history(tmp_path: Path) -> DiagnosticHistory:
    return DiagnosticHistory(tmp_path, "gateway", "original")


@pytest.fixture
def enabled() -> StatisticsRuntimeSettings:
    return StatisticsRuntimeSettings(enabled=True)


def process(cpu: float, memory: int, *, creation: float = 1.0) -> tuple[RuntimeProcessResources, float]:
    return RuntimeProcessResources(service="backend", pid=911, rss_bytes=memory, cpu_seconds=cpu), creation


async def test_read_only_empty_history_and_unknown_schema_is_preserved(
    history: DiagnosticHistory, clock: ObservationClock, enabled: StatisticsRuntimeSettings, caplog: pytest.LogCaptureFixture,
) -> None:
    path = history_path(history.home)
    start, end = clock.now - DAY, clock.now
    empty = await history.query(kind="http", start_ms=start, end_ms=end)
    assert empty["items"] == empty["http_totals"] == [] and empty["error"] is None
    assert not path.exists()
    await history.configure(enabled, "first")
    assert path.is_file()
    with open_history(history.home, read_only=True) as db:
        assert db.execute("SELECT version FROM schema_migrations").fetchall()[0][0] == 1
        assert db.execute("SELECT revision, closed FROM collection_coverage").fetchone()[:] == ("first", 0)
    with open_history(history.home) as db:
        db.execute("UPDATE schema_migrations SET version = 99")
    original = path.read_bytes()
    await history.close()
    assert "诊断批次未保存" in caplog.text
    broken = await history.query(kind="http", start_ms=start, end_ms=end)
    assert broken["items"] == [] and "诊断历史不可读" in broken["error"]
    assert path.read_bytes() == original
    with pytest.raises(RuntimeError, match="schema 版本高于"):
        SQLiteStateDatabase.preview_upgrade(path, diagnostics.HISTORY_MIGRATIONS)


async def test_http_distribution_persists_only_batches_and_merges_weighted_hours(
    history: DiagnosticHistory, clock: ObservationClock, enabled: StatisticsRuntimeSettings,
) -> None:
    start = clock.now
    await history.configure(enabled, "revision")
    for index in range(100):
        history.request(1.25, index < 2, index < 20)
    with open_history(history.home, read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM http_history").fetchone()[0] == 0
    clock.step(HOUR)
    for _ in range(10):
        history.request(61_000, False, True)
    await history.resources([])
    clock.step(MINUTE)
    await history.resources([])
    await history.close()
    restarted = DiagnosticHistory(history.home, history.gateway_id, "restarted")
    page = await restarted.query(kind="http", start_ms=start, end_ms=clock.now + 1, limit=1)
    assert page["has_more"] and not page["enabled"] and not page["error"]
    assert page["items"][0]["p95_ms"] is None
    assert page["http_totals"] == [
        {"scope": "all", "requests": 110, "failures": 2, "duration_ms": 610125, "p50_ms": 2, "p95_ms": None},
        {"scope": "proxy", "requests": 30, "failures": 2, "duration_ms": 610025, "p50_ms": 2, "p95_ms": None},
    ]
    with open_history(history.home, read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM http_history").fetchone()[0] == 4
        assert db.execute("SELECT closed FROM collection_coverage").fetchone()[0] == 1


async def test_pid_reuse_gap_weighting_and_three_retention_boundaries(
    history: DiagnosticHistory, clock: ObservationClock, enabled: StatisticsRuntimeSettings,
) -> None:
    started = clock.now
    async def page():
        return await history.query(kind="resources", start_ms=started, end_ms=clock.now + 1)

    assert enabled.collection_interval_ms == 5000
    await history.configure(enabled, "original")
    await history.resources([process(25, 100)])
    clock.step(10_000)
    await history.resources([process(40, 300)])
    clock.step(5_000)
    await history.resources([process(43, 900)])
    clock.step(5_000)
    await history.resources([process(3, 200, creation=2.0)])
    clock.step(5_000)
    denied = RuntimeProcessResources(service="backend", pid=911, error="AccessDenied")
    await history.resources([(denied, None)])
    clock.step(5_000)
    await history.resources([process(8, 100, creation=2.0)])
    clock.step(5_000)
    await history.resources([process(6, 110, creation=2.0)])
    raw = (await page())["items"]
    assert [item["cpu_percent"] for item in reversed(raw)] == [None, 150, 60, None, None, None]
    assert all(item["source"] == "backend" and item["precision"] == "sample" for item in raw)
    await history.close()

    clock.step(HOUR)
    items = (await page())["items"]
    first = next(item for item in items if item["generation"] == "911@1.0")
    assert first["precision"] == "minute" and first["samples"] == 3
    assert (first["cpu_percent"], first["memory_bytes"], first["peak_bytes"], first["observed_ms"]) == (120, 500, 900, 15000)
    assert sum(item["samples"] for item in items) == 6
    clock.now = started + DAY + 1
    await history.prune()
    hours = (await page())["items"]
    assert sum(item["samples"] for item in hours) == 6 and {item["precision"] for item in hours} == {"hour"}
    clock.now = started + 30 * DAY + 1
    assert (await page())["items"] == []
    await history.prune()
    with open_history(history.home, read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM resource_history").fetchone()[0] == 0


async def test_hot_switch_admits_concurrent_completions_to_new_collection(
    history: DiagnosticHistory, clock: ObservationClock, enabled: StatisticsRuntimeSettings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = clock.now
    await history.configure(enabled, "old")
    history.request(10, False, False)
    entered, release = Event(), Event()

    @contextmanager
    def hold_write(*args, **kwargs):
        with open_history(*args, **kwargs) as db:
            if not kwargs.get("read_only"):
                entered.set()
                assert release.wait(5)
            yield db

    monkeypatch.setattr(diagnostics, "open_history", hold_write)
    reconfigure = asyncio.create_task(history.configure(StatisticsRuntimeSettings(enabled=True, collection_interval_ms=1000), "new"))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        history.request(20, True, True)
    finally:
        release.set()
        await reconfigure
    await history.close()
    page = await history.query(kind="http", start_ms=started, end_ms=clock.now + 1)
    assert [(item["requests"], item["failures"]) for item in page["http_totals"]] == [(2, 1), (1, 1)]
    with open_history(history.home, read_only=True) as db:
        assert [tuple(row) for row in db.execute("SELECT revision, closed FROM collection_coverage ORDER BY revision")] == [
            ("new", 1), ("old", 1),
        ]


async def test_restart_reports_unsettled_interval_without_inventing_unflushed_counts(
    history: DiagnosticHistory, clock: ObservationClock, enabled: StatisticsRuntimeSettings,
) -> None:
    started = clock.now
    await history.configure(enabled, "crashed")
    history.request(10, False, False)
    clock.step(MINUTE)
    await history.resources([])
    history.request(20, False, False)
    clock.step(5000)
    restarted = DiagnosticHistory(history.home, history.gateway_id, "restarted")
    page = await restarted.query(kind="http", start_ms=started, end_ms=clock.now)
    assert page["http_totals"][0]["requests"] == 1
    assert "可能缺少" in page["error"]


async def test_sqlite_write_error_is_visible_and_absolute_bucket_can_retry(
    history: DiagnosticHistory, clock: ObservationClock, enabled: StatisticsRuntimeSettings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = clock.now
    await history.configure(enabled, "revision")
    history.request(10, False, False)
    clock.step(MINUTE)

    @contextmanager
    def disk_full(*args, **kwargs):
        if not kwargs.get("read_only"):
            raise sqlite3.OperationalError("database or disk is full")
        with open_history(*args, **kwargs) as db:
            yield db

    with monkeypatch.context() as broken:
        broken.setattr(diagnostics, "open_history", disk_full)
        await history.resources([])
        page = await history.query(kind="http", start_ms=started, end_ms=clock.now)
        assert "诊断批次未保存" in page["error"]
        assert page["http_totals"][0]["requests"] == 1
    clock.step(MINUTE)
    await history.resources([])
    page = await history.query(kind="http", start_ms=started, end_ms=clock.now)
    assert page["error"] is None and page["http_totals"][0]["requests"] == 1


async def test_whole_instance_uses_verified_group_and_breaks_continuity_when_a_root_moves(
    history: DiagnosticHistory, clock: ObservationClock, enabled: StatisticsRuntimeSettings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    group = history.home / "runtime.scope"
    group.mkdir()
    attached = True
    monkeypatch.setattr(instance_resources, "_owned_cgroup", lambda: group)
    monkeypatch.setattr(instance_resources, "_process_cgroup", lambda _: group if attached else group.parent)

    def counters(cpu_us: int, memory_bytes: int) -> None:
        (group / "cpu.stat").write_text(f"usage_usec {cpu_us}\n", encoding="utf-8")
        (group / "memory.current").write_text(str(memory_bytes), encoding="utf-8")

    counters(1_000_000, 100)
    await history.configure(enabled, "group")
    collector = instance_resources.GatewayInstanceResources("original", enabled, process_roots=lambda: [("gateway", 911)],
        on_sample=history.instance_sample)
    async with collector:
        clock.step(5000)
        counters(8_500_000, 200)
        collector._sample(group)
        clock.step(1000)
        attached = False
        collector._sample(group)
        assert collector._snapshot.status == "unavailable"
        attached = True
        clock.step(1000)
        counters(9_500_000, 300)
        collector._sample(group)
    page = await history.query(kind="resources", start_ms=clock.now - MINUTE, end_ms=clock.now + 1)
    assert [[row["cpu_percent"], row["memory_bytes"], row["process_count"]] for row in page["items"]] == [
        [None, 300, None], [150, 200, None], [None, 100, None],
    ]


async def test_instance_generation_and_sampling_gap_restart_cpu_baseline(
    history: DiagnosticHistory, clock: ObservationClock, enabled: StatisticsRuntimeSettings,
) -> None:
    start = clock.now
    await history.configure(enabled, "group")
    history.instance_sample(100, 2, 100, False)
    clock.step(5000)
    history.instance_sample(100, 3, 150, True)
    clock.step(5000)
    history.instance_sample(200, 5000, 200, False)
    clock.step(10_001)
    history.instance_sample(200, 6000, 300, True)
    clock.step(5000)
    history.instance_sample(200, 6003, 400, True)
    await history.close()
    page = await history.query(kind="resources", start_ms=start, end_ms=clock.now + 1)
    assert [(item["generation"], item["cpu_percent"]) for item in reversed(page["items"])] == [
        ("100", None), ("100", 20), ("200", None), ("200", None), ("200", 60),
    ]


@pytest.mark.parametrize("unavailable", ["platform", "permission"])
async def test_unverified_group_never_replaces_process_observations(
    history: DiagnosticHistory, clock: ObservationClock, enabled: StatisticsRuntimeSettings,
    monkeypatch: pytest.MonkeyPatch, unavailable: str,
) -> None:
    def owned_group() -> None:
        if unavailable == "permission":
            raise PermissionError("无权读取受管进程组")

    monkeypatch.setattr(instance_resources, "_owned_cgroup", owned_group)
    await history.configure(enabled, "without-group")
    async with instance_resources.GatewayInstanceResources(
        "original", enabled, process_roots=list, on_sample=history.instance_sample,
    ) as collector:
        snapshots = collector.snapshots()
        snapshot = await anext(snapshots)
        await snapshots.aclose()
        assert snapshot.status == ("failed" if unavailable == "permission" else "unavailable")
        assert snapshot.cpu_percent is snapshot.cpu_seconds is snapshot.memory_bytes is None
        await history.resources([process(10, 100)])
        clock.step(5000)
        await history.resources([process(11, 120)])
    await history.close()
    page = await history.query(kind="resources", start_ms=clock.now - MINUTE, end_ms=clock.now + 1)
    assert [(item["source"], item["process_count"], item["memory_bytes"]) for item in page["items"]] == [
        ("backend", 1, 120), ("backend", 1, 100),
    ]
