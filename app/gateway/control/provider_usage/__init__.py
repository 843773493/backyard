"""仅保存所属 Gateway 的工作区日汇总。每个来源单独确认连续水位。"""
from __future__ import annotations

import asyncio
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated, Self
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.core.config_migration_guard import require_settled_config_migration
from app.core.path_utils import get_backyard_home
from app.core.shielded_cleanup import run_sync_shielded
from app.core.sqlite_state import (
    SQLITE_BUSY_TIMEOUT_MS,
    SQLiteStateDatabase,
    load_sql,
    sqlite_file_uri,
    utc_now_text,
)
from app.schemas.canonical_params import CanonicalWorkspaceId
from app.services.infrastructure.provider_usage.models import (
    BUCKETS_MS,
    UsageGroup,
    UsageMetrics,
)

MIGRATIONS: Annotated[tuple[str, ...], "backyard.version:gateway-provider-usage.sqlite", "backyard.contract-files:migrations/*.sql"] = (load_sql(__package__, "migrations/001.sql"),)
Revision = Annotated[int, Field(ge=0, le=2**63 - 1, strict=True)]


def usage_path() -> Path:
    return get_backyard_home() / "state" / "provider-usage.sqlite"


class UsageSync(BaseModel, extra="forbid"):
    gateway_id: str
    generation: str = Field(min_length=1)
    after_revision: Revision
    revision: Revision
    latest_revision: Revision
    started_at: AwareDatetime
    open_epoch: Revision = Field(gt=0)
    open_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    has_gap: bool
    closed: bool
    groups: list[UsageGroup] = Field(max_length=512)

    @model_validator(mode="after")
    def validate_page(self) -> Self:
        if not self.after_revision <= self.revision <= self.latest_revision:
            raise ValueError("计量批次修订范围无效")
        if self.closed and self.revision != self.latest_revision:
            raise ValueError("未交接全部计量，不能确认关闭")
        if (self.groups[-1].revision if self.groups else self.after_revision) != self.revision:
            raise ValueError("计量页末修订缺失")
        if self.revision == self.after_revision and self.latest_revision != self.revision:
            raise ValueError("计量页没有推进未完成的修订")
        previous = self.after_revision
        keys = set()
        for group in self.groups:
            if not previous < group.revision <= self.revision:
                raise ValueError("日汇总须按修订顺序交付，且修订不能重复")
            previous = group.revision
            key = _group_key(group)
            if key in keys:
                raise ValueError("一个计量页只能交付同一日分组的最新绝对值")
            keys.add(key)
            if date.fromisoformat(group.day).isoformat() != group.day:
                raise ValueError("日汇总日期无效")
            metrics = group.metrics
            if metrics.bucket_version != 1 or any(len(b) != len(BUCKETS_MS) + 1 for b in
                                                  (metrics.first_output_ms, metrics.elapsed_ms)):
                raise ValueError(f"{group.day} 首输出和总耗时分桶版本或长度不兼容")
            for value in metrics.model_dump().values():
                entries = value.values() if isinstance(value, dict) else value if isinstance(value, list) else (value,)
                for entry in entries:
                    if isinstance(entry, str):
                        try:
                            amount = Decimal(entry)
                        except InvalidOperation as error:
                            raise ValueError("计量金额必须是十进制文本") from error
                        if not amount.is_finite() or amount < 0 or abs(amount.as_tuple().exponent) > 60 or amount.adjusted() > 60:
                            raise ValueError("计量金额必须是有界的非负十进制值")
                    elif entry < 0:
                        raise ValueError("日汇总计数不得为负")
        return self


class UsageQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start_day: date
    end_day: date
    preview: bool = False
    workspace_id: CanonicalWorkspaceId | None = None
    provider_id: str | None = None
    provider_source: str | None = None
    model: str | None = None
    purpose: str | None = None
    credential_ref: str | None = None
    credential_version: str | None = None
    gateway_connection_id: str | None = None

    @model_validator(mode="after")
    def validate_range(self) -> Self:
        if self.end_day < self.start_day:
            raise ValueError("结束日期不能早于开始日期")
        return self


class UsageSource(BaseModel):
    workspace_id: str
    started_at: str
    synced_at: str
    has_gap: bool
    closed: bool
    removed: bool
    pending: bool


class UsageDay(BaseModel):
    day: str
    metrics: UsageMetrics


class UsageProvider(BaseModel):
    provider_id: str
    provider_source: str
    metrics: UsageMetrics


class UsageCredential(BaseModel):
    credential_ref: str | None
    credential_version: str | None


class UsageReport(BaseModel):
    gateway_id: str
    sources: list[UsageSource] = []
    metrics: UsageMetrics = Field(default_factory=UsageMetrics)
    days: list[UsageDay] = []
    providers: list[UsageProvider] = []
    models: list[str] = []
    purposes: list[str] = []
    credentials: list[UsageCredential] = []


def _group_key(group: UsageGroup) -> tuple[str, ...]:
    return (group.day, group.provider_id, group.provider_source, group.model, group.purpose,
            group.credential_ref or "", group.credential_version or "")


class UsageSyncConflict(ValueError):
    """接收冲突保留原账；调用方可以看到实际修订、世代或关闭证据拒绝。"""


class UsageLedger:
    def __init__(self, gateway_id: str, path: Path):
        self.gateway_id = gateway_id
        self.path = path
        self.changed = asyncio.Event()
        self.revision = uuid4().hex

    def notify(self) -> None:
        self.revision = uuid4().hex
        self.changed.set()
        self.changed = asyncio.Event()

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        if write and not self.path.exists():
            with SQLiteStateDatabase(path=self.path, schema_version=len(MIGRATIONS), migrations=MIGRATIONS,
                                     allow_shared_processes=True):
                pass
        require_settled_config_migration(self.path)
        uri = sqlite_file_uri(self.path) + ("?mode=rw" if write else "?mode=ro")
        with closing(sqlite3.connect(uri, uri=True, timeout=SQLITE_BUSY_TIMEOUT_MS / 1000, isolation_level=None)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            version = SQLiteStateDatabase.read_registered_schema_version(conn, path=self.path, target=len(MIGRATIONS))
            if version != len(MIGRATIONS):
                raise RuntimeError("Gateway 计量库结构需要离线升级，保留原件")
            SQLiteStateDatabase.require_migrated_tables(conn, version, path=self.path, migrations=MIGRATIONS)
            yield conn

    async def receive(self, workspace_id: str, page: UsageSync) -> int:
        try:
            changed = await run_sync_shielded(self._accept, workspace_id, page)
        except UsageSyncConflict:
            self.notify()
            raise
        if changed:
            self.notify()
        return page.revision

    def _accept(self, workspace_id: str, page: UsageSync) -> bool:
        if page.gateway_id != self.gateway_id:
            raise UsageSyncConflict("计量批次不属于当前 Gateway")
        key = (self.gateway_id, workspace_id)
        with self._transaction(write=True) as conn:
            source = conn.execute("SELECT * FROM usage_sources WHERE gateway_id=? AND workspace_id=?", key).fetchone()
            current = source["revision"] if source else 0
            conflict = self._source_conflict(source, page, current)
            writes = []
            deltas: dict[tuple[str, str, str], list[tuple[UsageMetrics | None, UsageMetrics]]] = defaultdict(list)
            if not conflict:
                for group in page.groups:
                    dimensions = (*key, *_group_key(group))
                    old = conn.execute(
                        """SELECT revision, metrics FROM usage_days WHERE gateway_id=? AND workspace_id=?
                           AND day=? AND provider_id=? AND provider_source=? AND model=? AND purpose=?
                           AND credential_ref=? AND credential_version=?""", dimensions,
                    ).fetchone()
                    if group.revision <= current:
                        if not old or old["revision"] < group.revision:
                            conflict = "计量已确认区间出现不同分组"
                            break
                        if old["revision"] == group.revision and UsageMetrics.model_validate_json(old["metrics"]) != group.metrics:
                            conflict = f"{group.day} 计量同修订内容冲突"
                            break
                    else:
                        writes.append((*dimensions, group.revision, group.metrics.model_dump_json()))
                        previous = UsageMetrics.model_validate_json(old["metrics"]) if old else None
                        deltas[dimensions[2:5]].append((previous, group.metrics))
            if conflict:
                if not source or page.open_epoch >= source["open_epoch"]:
                    conn.execute("UPDATE usage_sources SET conflict=1 WHERE gateway_id=? AND workspace_id=?", key)
            else:
                conn.executemany("INSERT OR REPLACE INTO usage_days VALUES (?,?,?,?,?,?,?,?,?,?,?)", writes)
                epoch_advanced = source is None or page.open_epoch > source["open_epoch"]
                latest = max(page.latest_revision, source["latest_revision"] if source else 0)
                revision = max(current, page.revision)
                # 同一开区间只允许单向关闭。迟到 open 的确认不能撤销关闭，旧页也不能覆盖较新的积压水位。
                closed = bool(source and not epoch_advanced and source["closed"]) or page.closed
                has_gap = page.has_gap or bool(source and source["has_gap"])
                if source and not (epoch_advanced or writes or source["closed"] != closed or source["has_gap"] != has_gap
                                   or source["conflict"] or source["latest_revision"] != latest):
                    return False
                self._update_provider_days(conn, deltas)
                conn.execute(
                    """INSERT INTO usage_sources VALUES (?,?,?,?,?,?,?,?,?,0,?,?)
                       ON CONFLICT(gateway_id,workspace_id) DO UPDATE SET revision=excluded.revision,
                       latest_revision=excluded.latest_revision,synced_at=excluded.synced_at,
                       has_gap=excluded.has_gap,closed=excluded.closed,conflict=0,
                       open_epoch=excluded.open_epoch,open_id=excluded.open_id""",
                    (*key, page.generation, revision, latest, page.started_at.astimezone(UTC).isoformat(),
                     utc_now_text(), has_gap, closed, page.open_epoch, page.open_id),
                )
        if conflict:
            raise UsageSyncConflict(conflict)
        return True

    def _update_provider_days(self, conn: sqlite3.Connection,
                              deltas: dict[tuple[str, str, str], list[tuple[UsageMetrics | None, UsageMetrics]]]) -> None:
        for key, changes in deltas.items():
            dimensions = (self.gateway_id, *key)
            row = conn.execute(
                "SELECT metrics FROM usage_provider_days WHERE gateway_id=? AND day=? AND provider_id=? AND provider_source=?",
                dimensions,
            ).fetchone()
            metrics = UsageMetrics.model_validate_json(row[0]) if row else UsageMetrics()
            # 字段撤回后仍须区分“有确认的零”和“从未报告”。只对该日／Provider 从权威分组重算。
            if any(previous is not None and (
                previous.upstream.keys() - replacement.upstream.keys()
                or previous.reference.keys() - replacement.reference.keys()
                or previous.quantities.keys() - replacement.quantities.keys()
                or previous.quantity_samples.keys() - replacement.quantity_samples.keys()
            ) for previous, replacement in changes):
                day, provider, source = key
                metrics = UsageMetrics()
                for saved in conn.execute(
                    """SELECT metrics FROM usage_days WHERE gateway_id=? AND provider_id=? AND provider_source=? AND day=?""",
                    (self.gateway_id, provider, source, day),
                ):
                    metrics.merge(UsageMetrics.model_validate_json(saved[0]))
            else:
                for previous, replacement in changes:
                    if previous is not None:
                        metrics.merge(previous, sign=-1)
                    metrics.merge(replacement)
            conn.execute("INSERT OR REPLACE INTO usage_provider_days VALUES (?,?,?,?,?)",
                         (*dimensions, metrics.model_dump_json()))

    @staticmethod
    def _source_conflict(source: sqlite3.Row | None, page: UsageSync, current: int) -> str | None:
        if source and source["generation"] != page.generation:
            return "计量库世代冲突，请核对原工作区及备份"
        if source and page.started_at.astimezone(UTC).isoformat() != source["started_at"]:
            return "计量来源起点与首次登记不符"
        if page.after_revision > current:
            return f"计量同步缺页，请从修订 {current} 续交"
        if source is None or page.open_epoch > source["open_epoch"]:
            if page.closed:
                return "当前计量收集区间未登记，不能结清"
            if source and page.latest_revision < source["latest_revision"]:
                return "计量库修订回退，请核对原工作区及备份"
            return None
        if page.open_epoch != source["open_epoch"] or page.open_id != source["open_id"]:
            return "计量收集区间冲突，请核对原工作区及备份"
        if source["closed"] and page.latest_revision > current:
            return "当前计量收集区间已结清，不能追加修订"
        if page.closed and page.revision < source["latest_revision"]:
            return "关闭证明未覆盖已知的计量修订"
        return None

    async def require_settled(self, workspace_id: str, force: bool) -> None:
        changed = await run_sync_shielded(self._require_settled, workspace_id, force)
        if changed:
            self.notify()

    def _require_settled(self, workspace_id: str, force: bool) -> bool:
        if not self.path.exists():
            return False
        with self._transaction(write=force) as conn:
            key = (self.gateway_id, workspace_id)
            source = conn.execute("SELECT * FROM usage_sources WHERE gateway_id=? AND workspace_id=?", key).fetchone()
            if not source or (source["closed"] and not source["conflict"]):
                return False
            if not force:
                raise ValueError("Provider 用量未结清，请重新启动原工作区并等待同步后重试移除。强制移除可能遗漏尾数。")
            return bool(conn.execute("UPDATE usage_sources SET conflict=1 WHERE gateway_id=? AND workspace_id=? AND conflict=0", key).rowcount)

    def query(self, query: UsageQuery, registered: set[str], running: set[str]) -> UsageReport:
        result = UsageReport(gateway_id=self.gateway_id)
        if not self.path.exists():
            return result
        with self._transaction() as conn:
            params = (self.gateway_id, query.start_day.isoformat(), query.end_day.isoformat())
            window = " WHERE gateway_id=? AND day BETWEEN ? AND ?"
            if not query.preview:
                for row in conn.execute("SELECT * FROM usage_sources WHERE gateway_id=? ORDER BY workspace_id", (self.gateway_id,)):
                    workspace_id = row["workspace_id"]
                    result.sources.append(UsageSource(
                        workspace_id=workspace_id, started_at=row["started_at"], synced_at=row["synced_at"],
                        has_gap=row["has_gap"], closed=row["closed"], removed=workspace_id not in registered,
                        pending=bool(row["conflict"] or row["latest_revision"] > row["revision"]
                                     or (workspace_id not in running and not row["closed"]))))
                choices = conn.execute(
                    "SELECT DISTINCT model,purpose,credential_ref,credential_version"
                    " FROM usage_days INDEXED BY usage_choices_by_date" + window, params,
                ).fetchall()
                result.models = sorted({row[0] for row in choices})
                result.purposes = sorted({row[1] for row in choices})
                result.credentials = [UsageCredential(credential_ref=ref or None, credential_version=version or None)
                                      for ref, version in sorted({(row[2], row[3]) for row in choices})]
            filters = query.model_dump(exclude={"start_day", "end_day", "preview", "gateway_connection_id"}, exclude_none=True)
            table = "usage_provider_days" if filters.keys() <= {"provider_id", "provider_source"} else "usage_days"
            sql = (f"SELECT day,provider_id,provider_source,metrics FROM {table}" + window
                   + "".join(f" AND {key}=?" for key in filters))
            days = defaultdict(UsageMetrics)
            providers = defaultdict(UsageMetrics)
            for day, provider, source, raw in conn.execute(sql, (*params, *filters.values())):
                metrics = UsageMetrics.model_validate_json(raw)
                providers[provider, source].merge(metrics)
                if not query.preview:
                    days[day].merge(metrics)
            for day, metrics in sorted(days.items()):
                result.days.append(UsageDay(day=day, metrics=metrics))
            result.providers = [UsageProvider(provider_id=p, provider_source=s, metrics=m)
                                for (p, s), m in sorted(providers.items())]
            for provider in result.providers:
                result.metrics.merge(provider.metrics)
        return result
