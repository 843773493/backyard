"""目标 Gateway 的运行诊断。进程内保留短样本，按分钟提交绝对计数。"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from bisect import bisect_left
from collections import deque
from collections.abc import AsyncIterator, Iterator
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from typing import Literal
from uuid import uuid4

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from backyard_plugin_sdk.observation import (
    RuntimeProcessResources,
    StatisticsRuntimeSettings,
)

from app.core.shielded_cleanup import run_sync_shielded
from app.core.sqlite_state import SQLiteStateDatabase, load_sql, sqlite_file_uri
from app.gateway.runtime import diagnostic_events
from app.services.infrastructure.events.event_channel_service import (
    EventChannel,
    EventChannelSpec,
    channel_name,
)

logger = logging.getLogger(__name__)
MINUTE = 60_000
HOUR = 60 * MINUTE
DAY = 24 * HOUR
BOUNDS = (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 30000, 60000)
HISTORY_MIGRATIONS = (
    load_sql(__package__, "diagnostic_history.sql") + "\n" + load_sql(__package__, "diagnostic_events.sql"),
)
HistoryKind = Literal["events", "resources", "http"]
ResourceKey = tuple[str, str, Literal["minute", "hour"], int]
_monotonic = time.monotonic


def _now() -> int:
    return time.time_ns() // 1_000_000


def history_path(home: Path) -> Path:
    return home / "state" / "gateway" / "runtime-diagnostics.sqlite"


@contextmanager
def open_history(home: Path, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
    path = history_path(home)
    if not read_only and not path.exists():
        with SQLiteStateDatabase(path=path, schema_version=len(HISTORY_MIGRATIONS),
                                 migrations=HISTORY_MIGRATIONS, allow_shared_processes=True):
            pass
    uri = sqlite_file_uri(path) + ("?mode=ro" if read_only else "?mode=rw")
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
        if SQLiteStateDatabase.read_registered_schema_version(db, path=path, target=len(HISTORY_MIGRATIONS)) != 1:
            raise RuntimeError("诊断库版本未登记，保留原件")
        yield db


@dataclass(slots=True)
class _Http:
    last_ms: int = 0
    failures: int = 0
    duration_ms: float = 0
    bins: list[int] = field(default_factory=lambda: [0] * (len(BOUNDS) + 1))

    def merge(self, other: _Http) -> None:
        self.last_ms = max(self.last_ms, other.last_ms)
        self.failures += other.failures
        self.duration_ms += other.duration_ms
        for index, count in enumerate(other.bins):
            self.bins[index] += count

    def view(self, scope: str) -> dict:
        count = sum(self.bins)

        def percentile(rank: int) -> int | None:
            if not count:
                return None
            remaining = (rank * count + 99) // 100
            for bound, hits in zip(BOUNDS, self.bins, strict=False):
                remaining -= hits
                if remaining <= 0:
                    return bound
            return None

        return {"scope": scope, "requests": count, "failures": self.failures, "duration_ms": self.duration_ms,
                    "p50_ms": percentile(50), "p95_ms": percentile(95)}


@dataclass(slots=True)
class _Resource:
    last_ms: int = 0
    samples: int = 0
    observed_ms: float = 0
    cpu_ms: float = 0
    memory_ms: float = 0
    peak_bytes: int = 0
    process_count: int | None = None

    def add(self, now: int, elapsed: float, cpu: float, memory: int, count: int | None) -> None:
        self.last_ms = now
        self.samples += 1
        self.observed_ms += elapsed
        self.cpu_ms += cpu
        self.memory_ms += elapsed * memory
        self.peak_bytes = max(self.peak_bytes, memory)
        self.process_count = count


@dataclass(slots=True)
class _Collection:
    settings: StatisticsRuntimeSettings
    revision: str
    started: int
    flushed: int
    identity: str = field(default_factory=lambda: uuid4().hex)
    previous: dict[tuple[str, str], tuple[float, float]] = field(default_factory=dict)
    http: dict[tuple[int, str], _Http] = field(default_factory=dict)
    resources: dict[ResourceKey, _Resource] = field(default_factory=dict)
    gap_ms: int | None = None


class DiagnosticHistory:
    def __init__(self, home: Path, gateway_id: str, instance_id: str) -> None:
        self.home, self.gateway_id, self.instance_id = home, gateway_id, instance_id
        self.events = diagnostic_events.DiagnosticEvents(home, gateway_id, self.changed)
        self._updates = {kind: EventChannel[bool](spec=EventChannelSpec(
            name=channel_name("resource.observe", f"runtime-history-{kind}"), max_queue_size=1,
        )) for kind in ("events", "resources", "http")}
        self._active: _Collection | None = None
        self._raw: deque[dict] = deque(maxlen=100_000)
        self._raw_truncated = False
        self._error: str | None = None
        self._lock = asyncio.Lock()

    def changed(self, kind: str = "events") -> None:
        self._updates[kind].publish(True)

    async def updates(self, kind: str) -> AsyncIterator[None]:
        subscription = self._updates[kind].subscribe(label="runtime-history")
        try:
            while True:
                yield None
                await subscription.next()
                subscription.pending()
        finally:
            self._updates[kind].unsubscribe(subscription)

    async def configure(self, settings: StatisticsRuntimeSettings, revision: str) -> None:
        previous = self._active
        if previous is not None and previous.settings == settings and previous.revision == revision:
            return
        now = _now()
        # 先交接请求准入，再结算旧代。等待 SQLite 的请求完成记录归入新代。
        active = _Collection(settings, revision, now, now) if settings.enabled else None
        self._active = active
        if previous is not None or active is not None:
            await self._flush(previous, active, now)
        self.changed("resources")
        self.changed("http")

    async def close(self) -> None:
        await self.configure(StatisticsRuntimeSettings(), "")

    def request(self, duration_ms: float, failed: bool, proxy: bool) -> None:
        if (active := self._active) is None:
            return
        now = _now()
        hour = now // HOUR * HOUR
        bucket = bisect_left(BOUNDS, duration_ms)
        for scope in (("all", "proxy") if proxy else ("all",)):
            key = hour, scope
            if key not in active.http:
                active.http[key] = _Http()
            counter = active.http[key]
            counter.last_ms = now
            counter.duration_ms += duration_ms
            counter.failures += int(failed)
            counter.bins[bucket] += 1

    def instance_sample(self, generation: int, cpu: float, memory: int, continuous: bool) -> None:
        if (active := self._active) is None:
            return
        if not continuous:
            active.previous = {key: value for key, value in active.previous.items() if key[0] != "instance"}
        self._record(active, "instance", str(generation), cpu, memory, None)

    async def resources(self, samples: list[tuple[RuntimeProcessResources, float | None]]) -> None:
        if (active := self._active) is None:
            return
        observed: set[tuple[str, str]] = set()
        for sample, created in samples:
            if created is None or sample.cpu_seconds is None or sample.rss_bytes is None:
                continue
            generation = f"{sample.pid}@{created}"
            observed.add((sample.service, generation))
            self._record(active, sample.service, generation, sample.cpu_seconds, sample.rss_bytes, 1)
        active.previous = {k: v for k, v in active.previous.items() if k in observed or k[0] == "instance"}
        now = _now()
        self._expire_raw(now)
        if now // MINUTE != active.flushed // MINUTE:
            await self._flush(None, active, now)
            self.changed("http")
        self.changed("resources")

    def _expire_raw(self, now: int) -> None:
        while self._raw and self._raw[0]["at_ms"] < now - HOUR:
            self._raw.popleft()
        if not self._raw:
            self._raw_truncated = False

    def _record(self, active: _Collection, source: str, generation: str, cpu: float, memory: int,
                count: int | None) -> None:
        now, tick = _now(), _monotonic()
        key = source, generation
        previous = active.previous.get(key)
        active.previous[key] = tick, cpu
        elapsed = used = 0.0
        if previous and cpu >= previous[1]:
            delta = (tick - previous[0]) * 1000
            if 0 < delta <= active.settings.collection_interval_ms * 2:
                elapsed, used = delta, (cpu - previous[1]) * 1000
        if len(self._raw) == self._raw.maxlen:
            self._raw_truncated = True
        self._raw.append({
            "instance_id": self.instance_id, "source": source, "generation": generation, "at_ms": now,
            "precision": "sample", "samples": 1, "observed_ms": elapsed,
            "cpu_percent": used * 100 / elapsed if elapsed else None, "memory_bytes": memory,
            "peak_bytes": memory, "process_count": count,
        })
        for precision, width in (("minute", MINUTE), ("hour", HOUR)):
            bucket = source, generation, precision, now // width * width
            active.resources.setdefault(bucket, _Resource()).add(now, elapsed, used, memory, count)

    async def _flush(self, previous: _Collection | None, active: _Collection | None, now: int) -> None:
        async def settle() -> None:
            async with self._lock:
                collections = [(collection, collection is previous) for collection in (previous, active)
                               if collection is not None]
                resources = []
                http = []
                coverage = []
                for collection, closed in collections:
                    prefix = self.gateway_id, self.instance_id, collection.identity
                    resources.extend((*prefix, *key, value.last_ms, value.samples, value.observed_ms, value.cpu_ms,
                                      value.memory_ms, value.peak_bytes, value.process_count)
                                     for key, value in collection.resources.items())
                    http.extend((*prefix, *key, value.last_ms, value.failures, value.duration_ms, json.dumps(value.bins))
                                for key, value in collection.http.items())
                    coverage.append((*prefix, collection.revision, collection.started, now, closed, collection.gap_ms))

                def write() -> None:
                    with open_history(self.home) as db:
                        db.executemany("INSERT OR REPLACE INTO resource_history VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                       resources)
                        db.executemany("INSERT OR REPLACE INTO http_history VALUES (?,?,?,?,?,?,?,?,?)", http)
                        db.executemany("INSERT OR REPLACE INTO collection_coverage VALUES (?,?,?,?,?,?,?,?)", coverage)

                try:
                    await run_sync_shielded(write)
                    self._error = None
                except (RuntimeError, OSError, sqlite3.Error) as exc:
                    self._error = f"诊断批次未保存（{type(exc).__name__}），请查看 Gateway 日志"
                    logger.exception("诊断批次未保存")
                if active is None:
                    return
                # 保留活跃桶及失败时仍可重试的一小时，避免长期磁盘故障耗尽内存。
                cutoff = now - HOUR if self._error else now
                active.flushed = now
                if self._error and (any(at + HOUR <= cutoff for at, _ in active.http)
                                    or any(at + (MINUTE if precision == "minute" else HOUR) <= cutoff
                                           for _, _, precision, at in active.resources)):
                    active.gap_ms = active.gap_ms or cutoff
                active.http = {key: value for key, value in active.http.items()
                               if key[0] + HOUR > cutoff or value.last_ms >= now}
                active.resources = {key: value for key, value in active.resources.items()
                                    if key[3] + (MINUTE if key[2] == "minute" else HOUR) > cutoff
                                    or value.last_ms >= now}

        await run_cleanup_shielded(settle, propagate_cancel=True)

    async def prune(self) -> None:
        now = _now()
        self._expire_raw(now)

        def run() -> None:
            if not history_path(self.home).exists():
                return
            with open_history(self.home) as db:
                for precision, age in (("minute", DAY), ("hour", 30 * DAY)):
                    db.execute("""DELETE FROM resource_history WHERE rowid IN (
                        SELECT rowid FROM resource_history WHERE precision=? AND at_ms<? LIMIT 4096)""",
                               (precision, now - age))
                db.execute("""DELETE FROM http_history WHERE rowid IN (
                    SELECT rowid FROM http_history WHERE at_ms<? LIMIT 4096)""", (now - 30 * DAY,))
                db.execute("""DELETE FROM collection_coverage WHERE rowid IN (
                    SELECT rowid FROM collection_coverage WHERE through_ms<? LIMIT 4096)""", (now - 30 * DAY,))
                diagnostic_events.prune(db, now)
        try:
            await run_sync_shielded(run)
        except (RuntimeError, OSError, sqlite3.Error):
            logger.exception("诊断历史清理失败")

    async def query(self, *, kind: HistoryKind, start_ms: int, end_ms: int, instance_id: str | None = None,
                    limit: int = 100, offset: int = 0) -> dict:
        now = _now()
        self._expire_raw(now)
        raw = self._raw.copy() if kind == "resources" and instance_id in (None, self.instance_id) else ()
        active = self._active
        start = max(start_ms, now - 30 * DAY)
        http_start = max(start // HOUR * HOUR, now - 30 * DAY)
        http = active.http if kind == "http" and active and instance_id in (None, self.instance_id) else {}
        live = {(at, self.instance_id, scope, active.identity): _Http(
            value.last_ms, value.failures, value.duration_ms, value.bins.copy())
                for (at, scope), value in http.items()
                if active and http_start <= at < end_ms}
        result = {"items": [], "enabled": active is not None, "has_more": False, "coverage_start_ms": None,
                      "last_sample_ms": None, "error": self._error, "http_totals": []}
        raw_truncated = self._raw_truncated

        def read() -> None:
            path = history_path(self.home)
            # 空历史查询保持只读；首次持久化由实际采集或异常事件创建。
            with (open_history(self.home, read_only=True) if path.exists() else nullcontext()) as db:
                if kind == "events":
                    if db is None:
                        return
                    result.update(diagnostic_events.query(
                        db, home=self.home, gateway_id=self.gateway_id, now_ms=now, start_ms=start_ms,
                        end_ms=end_ms, instance_id=instance_id, limit=limit, offset=offset))
                    if result["items"]:
                        result["last_sample_ms"] = result["items"][0]["at_ms"]
                    return
                where = "gateway_id=?"
                params: list[str | int] = [self.gateway_id]
                if instance_id is not None:
                    where += " AND instance_id=?"
                    params.append(instance_id)
                if db is not None and result["error"] is None:
                    gap = db.execute(f"""SELECT MAX(COALESCE(gap_ms, through_ms)) FROM collection_coverage
                        WHERE {where} AND start_ms < ? AND through_ms >= ?
                        AND (gap_ms IS NOT NULL OR (closed=0 AND instance_id<>?))""",
                                     (*params, end_ms, start - MINUTE, self.instance_id)).fetchone()[0]
                    if gap:
                        result["error"] = f"UTC 时间戳 {gap} 毫秒附近可能缺少未结算诊断批次"
                if kind == "http":
                    persisted = db.execute(f"""SELECT at_ms,instance_id,scope,collection_id,last_ms,failures,
                        duration_ms,histogram FROM http_history WHERE {where} AND at_ms>=? AND at_ms<?""",
                                           (*params, http_start, end_ms)) if db is not None else ()
                    counters = {(at, instance, scope, collection): _Http(last, failures, duration, json.loads(bins))
                                for at, instance, scope, collection, last, failures, duration, bins in persisted}
                    counters.update(live)
                    hours: dict[tuple[int, str, str], _Http] = {}
                    totals: dict[str, _Http] = {}
                    for (at, instance, scope, _), counter in counters.items():
                        hours.setdefault((at, instance, scope), _Http()).merge(counter)
                        totals.setdefault(scope, _Http()).merge(counter)
                    keys = sorted(hours, reverse=True)
                    result["http_totals"] = [totals[scope].view(scope) for scope in sorted(totals)]
                    result["items"] = [dict(at_ms=at, instance_id=instance, **hours[at, instance, scope].view(scope))
                                       for at, instance, scope in keys[offset:offset + limit]]
                    result["has_more"] = len(keys) > offset + limit
                    if keys:
                        result["coverage_start_ms"] = keys[-1][0]
                        result["last_sample_ms"] = max(counter.last_ms for counter in totals.values())
                    return

                # 切换点对齐较粗的桶。重启后的旧实例没有原始样本，仍读其分钟汇总。
                minute_start = (now - DAY + HOUR - 1) // HOUR * HOUR
                if not raw:
                    raw_start = end_ms
                else:
                    raw_start = max((now - HOUR + MINUTE - 1) // MINUTE * MINUTE,
                                    (raw[0]["at_ms"] // MINUTE + int(raw_truncated)) * MINUTE)
                raw_bound = max(raw_start, start)
                newest = (row for row in reversed(raw) if raw_bound <= row["at_ms"] < end_ms)
                rows = list(islice(newest, offset + limit + 1))
                sql = f"""FROM resource_history WHERE {where} AND at_ms>=? AND at_ms<?
                         AND ((precision='hour' AND at_ms<?) OR
                              (precision='minute' AND at_ms>=? AND (instance_id<>? OR at_ms<?)))"""
                args = (*params, start, end_ms, minute_start, minute_start, self.instance_id, raw_start)
                first, last = db.execute("SELECT MIN(at_ms),MAX(last_ms) " + sql, args).fetchone() if db else (None, None)
                if rows:
                    raw_first = next(row["at_ms"] for row in raw if row["at_ms"] >= raw_bound)
                    first = min(first, raw_first) if first is not None else raw_first
                    last = max(last or 0, rows[0]["at_ms"])
                result.update(coverage_start_ms=first, last_sample_ms=last)
                if db is not None:
                    rows.extend(dict(row) for row in db.execute("""SELECT instance_id,source,generation,precision,at_ms,
                        SUM(samples) AS samples,SUM(observed_ms) AS observed_ms,
                        SUM(cpu_ms)*100/NULLIF(SUM(observed_ms),0) AS cpu_percent,
                        CAST(ROUND(SUM(memory_ms)/NULLIF(SUM(observed_ms),0)) AS INTEGER) AS memory_bytes,
                        MAX(peak_bytes) AS peak_bytes,MAX(process_count) AS process_count """ + sql + """
                        GROUP BY precision,at_ms,instance_id,source,generation
                        ORDER BY at_ms DESC,instance_id,source,generation LIMIT ?""",
                        (*args, offset + limit + 1)))
                rows.sort(key=lambda row: row["at_ms"], reverse=True)
                result.update(items=rows[offset:offset + limit], has_more=len(rows) > offset + limit)

        try:
            await run_sync_shielded(read)
        except (RuntimeError, OSError, sqlite3.Error) as exc:
            logger.exception("无法读取诊断历史")
            result["error"] = f"诊断历史不可读（{type(exc).__name__}），请查看 Gateway 日志"
        return result
