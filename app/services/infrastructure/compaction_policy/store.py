"""压缩策略 SQLite 的唯一事务 owner。"""

from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter
from collections.abc import Iterable, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Self

from app.core.sqlite_state import SQLiteStateDatabase, load_sql

from .catalog import LoadedCatalog, load_builtin_catalog, load_catalog_bytes
from .models import (
    AdoptionDiagnostics,
    AdoptionObservation,
    AdoptionSettlement,
    CatalogFetchResult,
    CatalogMatchPreview,
    CatalogPreview,
    CatalogState,
    EndpointIdentity,
    OutputDiagnostics,
    OutputObservation,
    OutputSettlement,
    OutputStagePolicySnapshot,
    PolicyDiagnostics,
    TimingDiagnostics,
    TimingObservation,
    TimingPolicySnapshot,
    TimingSettlement,
    stable_digest,
)

_MIGRATION_FILES: Annotated[
    tuple[str, ...],
    "backyard.version:compaction-policy.sqlite",
    "backyard.contract-files:migrations/*.sql",
] = ("migrations/001.sql",)
COMPACTION_POLICY_SCHEMA_VERSION = len(_MIGRATION_FILES)

RETENTION_DAYS = 30
MAX_OBSERVATIONS_PER_GROUP = 64
MAX_OBSERVATIONS_WORKSPACE = 4096
MAX_CATALOG_PREVIEWS = 8
MAX_MATCH_PREVIEWS = 16


def preview_schema_version(workspace_root: Path) -> int | None:
    """只读预检：库缺失返回 None；不创建、不迁移、不加锁。"""
    return SQLiteStateDatabase.preview_upgrade(
        workspace_root.expanduser().resolve() / ".bkyd" / "state" / "compaction-policy.sqlite",
        _migrations(),
    )


class CatalogConflictError(RuntimeError):
    """目录预览或采用的 CAS 基线已失效。"""


class ObservationConflictError(RuntimeError):
    """同一稳定结算身份提交了不同事实。"""


@dataclass(frozen=True, slots=True)
class AdoptedCatalogMatch:
    entry_id: str
    prepare_fraction: float
    apply_fraction: float
    output_reservation_tokens: int


@dataclass(frozen=True, slots=True)
class LearnedOutputState:
    reservation_tokens: int
    comparable_sample_count: int


def _migrations() -> tuple[str, ...]:
    return tuple(load_sql(__package__, name) for name in _MIGRATION_FILES)


def _to_ms(value: datetime) -> int:
    return int(value.astimezone(UTC).timestamp() * 1000)


def _from_ms(value: int) -> datetime:
    return datetime.fromtimestamp(value / 1000, UTC)


def _now_ms() -> int:
    return _to_ms(datetime.now(UTC))


def _quantile_nearest_rank(values: Sequence[float], fraction: float) -> float:
    if not values:
        raise ValueError("分位数输入不能为空")
    ordered = sorted(values)
    index = max(0, math.ceil(len(ordered) * fraction) - 1)
    return ordered[index]


def prepare_bounds(apply_fraction: float) -> tuple[float, float]:
    lower = max(0.56, min(0.60, apply_fraction - 0.02))
    upper = apply_fraction - 0.02
    if upper < lower:
        raise ValueError(
            "最晚压缩比例无法为准备线保留 0.02 间隔: "
            f"apply_fraction={apply_fraction:g}"
        )
    return lower, upper


def clamp_prepare(value: float, apply_fraction: float) -> float:
    lower, upper = prepare_bounds(apply_fraction)
    return min(max(value, lower), upper)


def _require_recent_observation(observed_at: datetime, *, now_ms: int) -> int:
    observed_at_ms = _to_ms(observed_at)
    cutoff_ms = now_ms - int(timedelta(days=RETENTION_DAYS).total_seconds() * 1000)
    if observed_at_ms < cutoff_ms:
        raise ValueError("压缩策略观测已超过 30 天保留窗口，不能进入学习")
    return observed_at_ms


class CompactionPolicyStore:
    def __init__(self, workspace_root: Path) -> None:
        root = workspace_root.expanduser().resolve()
        self.path = root / ".bkyd/state/compaction-policy.sqlite"
        self._database = SQLiteStateDatabase(
            path=self.path,
            schema_version=COMPACTION_POLICY_SCHEMA_VERSION,
            migrations=_migrations(),
        )

    def close(self) -> None:
        self._database.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @staticmethod
    def timing_group_key(
        foreground: EndpointIdentity,
        summarizer: EndpointIdentity,
    ) -> str:
        return stable_digest(
            "backyard.compaction.timing-group.v1",
            {
                "foreground": foreground.stable_key,
                "summarizer": summarizer.stable_key,
            },
        )

    @staticmethod
    def output_group_key(
        summarizer: EndpointIdentity,
        stage: str,
    ) -> str:
        return stable_digest(
            "backyard.compaction.output-group.v1",
            {"summarizer": summarizer.stable_key, "stage": stage},
        )

    def catalog_state(self, *, builtin: LoadedCatalog | None = None) -> CatalogState:
        builtin_catalog = builtin or load_builtin_catalog()
        with closing(self._database.connection()) as connection:
            row = connection.execute(
                """
                SELECT generation, source_id, catalog_revision, content_hash,
                       match_hash, adopted_at_ms
                FROM catalog_state WHERE id = 1
                """
            ).fetchone()
        if row is None:
            raise RuntimeError("压缩策略目录状态缺失")
        if row[1] is None:
            return CatalogState(
                generation=int(row[0]),
                source="builtin",
                source_id="builtin",
                revision=builtin_catalog.document.revision,
                content_hash=builtin_catalog.content_hash,
            )
        return CatalogState(
            generation=int(row[0]),
            source="catalog",
            source_id=str(row[1]),
            revision=str(row[2]),
            content_hash=str(row[3]),
            match_hash=str(row[4]),
            adopted_at=_from_ms(int(row[5])),
        )

    def save_catalog_preview(
        self,
        *,
        source_id: str,
        catalog: LoadedCatalog,
        fetched_at: datetime,
    ) -> CatalogFetchResult:
        preview_id = stable_digest(
            "backyard.compaction.catalog-preview.v1",
            {
                "source_id": source_id,
                "revision": catalog.document.revision,
                "content_hash": catalog.content_hash,
            },
        )
        fetched_at_ms = _to_ms(fetched_at)
        with closing(self._database.connection()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                conflicting = connection.execute(
                    """
                    SELECT content_hash FROM catalog_previews
                    WHERE source_id = ? AND catalog_revision = ?
                      AND content_hash <> ?
                    UNION ALL
                    SELECT content_hash FROM catalog_state
                    WHERE id = 1 AND source_id = ? AND catalog_revision = ?
                      AND content_hash <> ?
                    LIMIT 1
                    """,
                    (
                        source_id,
                        catalog.document.revision,
                        catalog.content_hash,
                        source_id,
                        catalog.document.revision,
                        catalog.content_hash,
                    ),
                ).fetchone()
                if conflicting is not None:
                    raise CatalogConflictError(
                        "压缩策略目录同一来源与 revision 返回了不同内容"
                    )
                connection.execute(
                    """
                    INSERT INTO catalog_previews(
                        preview_id, source_id, catalog_revision, content_hash,
                        payload_json, fetched_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(preview_id) DO UPDATE SET
                        fetched_at_ms = excluded.fetched_at_ms
                    """,
                    (
                        preview_id,
                        source_id,
                        catalog.document.revision,
                        catalog.content_hash,
                        catalog.canonical_json,
                        fetched_at_ms,
                    ),
                )
                self._trim_catalog_previews(connection)
                connection.execute("COMMIT")
            except BaseException:
                connection.rollback()
                raise
        return CatalogFetchResult(
            preview_id=preview_id,
            source_id=source_id,
            revision=catalog.document.revision,
            content_hash=catalog.content_hash,
            fetched_at=fetched_at,
        )

    def _load_catalog_preview(
        self,
        connection: sqlite3.Connection,
        preview_id: str,
    ) -> tuple[str, LoadedCatalog, int]:
        row = connection.execute(
            """
            SELECT source_id, payload_json, content_hash, fetched_at_ms
            FROM catalog_previews WHERE preview_id = ?
            """,
            (preview_id,),
        ).fetchone()
        if row is None:
            raise CatalogConflictError(
                "压缩策略目录预览不存在或已被有界裁剪，请重新获取"
            )
        payload = str(row[1])
        document = load_catalog_bytes(payload.encode("utf-8"))
        if document.content_hash != str(row[2]):
            raise RuntimeError("压缩策略目录预览正文与 content_hash 不一致")
        return str(row[0]), document, int(row[3])

    def preview_catalog(
        self,
        *,
        preview_id: str,
        endpoints: Iterable[EndpointIdentity],
        explicit_apply: float | None,
    ) -> CatalogPreview:
        identities = tuple(sorted(endpoints, key=lambda item: item.stable_key))
        if len({identity.stable_key for identity in identities}) != len(identities):
            raise ValueError("目录预览端点身份不能重复")
        matches: list[CatalogMatchPreview] = []
        with closing(self._database.connection()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                source_id, catalog, fetched_at_ms = self._load_catalog_preview(
                    connection,
                    preview_id,
                )
                for endpoint in identities:
                    entry = catalog.document.matching_entry(endpoint)
                    if entry is None:
                        continue
                    apply_fraction = (
                        explicit_apply
                        if explicit_apply is not None
                        else entry.policy.apply_fraction
                    )
                    prepare_fraction = clamp_prepare(
                        entry.policy.prepare_fraction,
                        apply_fraction,
                    )
                    matches.append(
                        CatalogMatchPreview(
                            endpoint_key=endpoint.stable_key,
                            entry_id=entry.entry_id,
                            prepare_fraction=prepare_fraction,
                            catalog_apply_fraction=entry.policy.apply_fraction,
                            effective_apply_fraction=apply_fraction,
                            output_reservation_tokens=entry.policy.output_reservation_tokens,
                        )
                    )
                match_payload = [value.model_dump(mode="json") for value in matches]
                match_hash = stable_digest(
                    "backyard.compaction.catalog-match-preview.v1",
                    {
                        "preview_id": preview_id,
                        "explicit_apply": explicit_apply,
                        "matches": match_payload,
                    },
                )
                connection.execute(
                    """
                    INSERT INTO catalog_match_previews(
                        match_hash, preview_id, explicit_apply_fraction,
                        matches_json, created_at_ms
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(match_hash) DO UPDATE SET
                        created_at_ms = excluded.created_at_ms
                    """,
                    (
                        match_hash,
                        preview_id,
                        explicit_apply,
                        json.dumps(
                            match_payload,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                            allow_nan=False,
                        ),
                        _now_ms(),
                    ),
                )
                self._trim_catalog_previews(connection)
                connection.execute("COMMIT")
            except BaseException:
                connection.rollback()
                raise
        return CatalogPreview(
            preview_id=preview_id,
            source_id=source_id,
            revision=catalog.document.revision,
            content_hash=catalog.content_hash,
            match_hash=match_hash,
            explicit_apply_fraction=explicit_apply,
            matches=tuple(matches),
            fetched_at=_from_ms(fetched_at_ms),
        )

    def adopt_catalog(
        self,
        *,
        preview_id: str,
        expected_revision: str,
        expected_content_hash: str,
        expected_match_hash: str,
    ) -> CatalogState:
        now_ms = _now_ms()
        with closing(self._database.connection()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                source_id, catalog, _ = self._load_catalog_preview(
                    connection,
                    preview_id,
                )
                if (
                    catalog.document.revision != expected_revision
                    or catalog.content_hash != expected_content_hash
                ):
                    raise CatalogConflictError(
                        "压缩策略目录预览 revision 或内容 hash 已失效"
                    )
                row = connection.execute(
                    """
                    SELECT matches_json FROM catalog_match_previews
                    WHERE match_hash = ? AND preview_id = ?
                    """,
                    (expected_match_hash, preview_id),
                ).fetchone()
                if row is None:
                    raise CatalogConflictError(
                        "压缩策略目录匹配预览不存在或已失效，请刷新匹配"
                    )
                matches = tuple(
                    CatalogMatchPreview.model_validate(value, strict=True)
                    for value in json.loads(str(row[0]))
                )
                current = connection.execute(
                    """
                    SELECT generation, source_id, catalog_revision,
                           content_hash, match_hash
                    FROM catalog_state WHERE id = 1
                    """
                ).fetchone()
                if current is None:
                    raise RuntimeError("压缩策略目录状态缺失")
                if (
                    current[1] == source_id
                    and current[2] == expected_revision
                    and current[3] == expected_content_hash
                    and current[4] == expected_match_hash
                ):
                    connection.execute("COMMIT")
                    return self.catalog_state()
                generation = int(current[0]) + 1
                connection.execute("DELETE FROM adopted_catalog_matches")
                connection.executemany(
                    """
                    INSERT INTO adopted_catalog_matches(
                        endpoint_hash, entry_id, prepare_fraction,
                        apply_fraction, output_reservation_tokens
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            value.endpoint_key,
                            value.entry_id,
                            value.prepare_fraction,
                            value.catalog_apply_fraction,
                            value.output_reservation_tokens,
                        )
                        for value in matches
                    ],
                )
                updated = connection.execute(
                    """
                    UPDATE catalog_state
                    SET generation = ?, source_id = ?, catalog_revision = ?,
                        content_hash = ?, match_hash = ?, adopted_at_ms = ?
                    WHERE id = 1 AND generation = ?
                    """,
                    (
                        generation,
                        source_id,
                        expected_revision,
                        expected_content_hash,
                        expected_match_hash,
                        now_ms,
                        int(current[0]),
                    ),
                )
                if updated.rowcount != 1:
                    raise CatalogConflictError("压缩策略目录采用 CAS 失败")
                connection.execute("COMMIT")
            except BaseException:
                connection.rollback()
                raise
        return self.catalog_state()

    def restore_builtin(self) -> CatalogState:
        with closing(self._database.connection()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT generation, source_id FROM catalog_state WHERE id = 1"
                ).fetchone()
                if row is None:
                    raise RuntimeError("压缩策略目录状态缺失")
                if row[1] is None:
                    connection.execute("COMMIT")
                    return self.catalog_state()
                generation = int(row[0]) + 1
                connection.execute("DELETE FROM adopted_catalog_matches")
                updated = connection.execute(
                    """
                    UPDATE catalog_state
                    SET generation = ?, source_id = NULL, catalog_revision = NULL,
                        content_hash = NULL, match_hash = NULL, adopted_at_ms = NULL
                    WHERE id = 1 AND generation = ?
                    """,
                    (generation, int(row[0])),
                )
                if updated.rowcount != 1:
                    raise CatalogConflictError("恢复内置目录 CAS 失败")
                connection.execute("COMMIT")
            except BaseException:
                connection.rollback()
                raise
        return self.catalog_state()

    def adopted_match(
        self,
        endpoint: EndpointIdentity,
    ) -> tuple[str, float, float, int] | None:
        with closing(self._database.connection()) as connection:
            row = connection.execute(
                """
                SELECT entry_id, prepare_fraction, apply_fraction,
                       output_reservation_tokens
                FROM adopted_catalog_matches WHERE endpoint_hash = ?
                """,
                (endpoint.stable_key,),
            ).fetchone()
        if row is None:
            return None
        return str(row[0]), float(row[1]), float(row[2]), int(row[3])

    def load_adopted_matches(self) -> dict[str, AdoptedCatalogMatch]:
        with closing(self._database.connection()) as connection:
            rows = connection.execute(
                """
                SELECT endpoint_hash, entry_id, prepare_fraction,
                       apply_fraction, output_reservation_tokens
                FROM adopted_catalog_matches
                """
            ).fetchall()
        return {
            str(row[0]): AdoptedCatalogMatch(
                entry_id=str(row[1]),
                prepare_fraction=float(row[2]),
                apply_fraction=float(row[3]),
                output_reservation_tokens=int(row[4]),
            )
            for row in rows
        }

    def load_timing_states(self) -> dict[str, TimingPolicySnapshot]:
        with closing(self._database.connection()) as connection:
            rows = connection.execute(
                """
                SELECT group_hash, baseline_prepare_fraction, apply_fraction,
                       prepare_fraction, qualified_sample_count,
                       last_evaluated_sample_count
                FROM timing_policy_state
                """
            ).fetchall()
        return {
            str(row[0]): TimingPolicySnapshot(
                group_key=str(row[0]),
                baseline_prepare_fraction=float(row[1]),
                prepare_fraction=float(row[3]),
                apply_fraction=float(row[2]),
                qualified_sample_count=int(row[4]),
                last_evaluated_sample_count=int(row[5]),
            )
            for row in rows
        }

    def load_output_states(self) -> dict[str, LearnedOutputState]:
        with closing(self._database.connection()) as connection:
            rows = connection.execute(
                """
                SELECT group_hash, reservation_tokens, comparable_sample_count
                FROM output_policy_state
                """
            ).fetchall()
        return {
            str(row[0]): LearnedOutputState(
                reservation_tokens=int(row[1]),
                comparable_sample_count=int(row[2]),
            )
            for row in rows
        }

    def timing_policy(
        self,
        *,
        group_key: str,
        baseline_prepare: float,
        apply_fraction: float,
    ) -> TimingPolicySnapshot:
        baseline = clamp_prepare(baseline_prepare, apply_fraction)
        with closing(self._database.connection()) as connection:
            row = connection.execute(
                """
                SELECT baseline_prepare_fraction, apply_fraction, prepare_fraction,
                       qualified_sample_count, last_evaluated_sample_count
                FROM timing_policy_state WHERE group_hash = ?
                """,
                (group_key,),
            ).fetchone()
        if row is None:
            return TimingPolicySnapshot(
                group_key=group_key,
                baseline_prepare_fraction=baseline,
                prepare_fraction=baseline,
                apply_fraction=apply_fraction,
                qualified_sample_count=0,
                last_evaluated_sample_count=0,
            )
        # 目录或显式 A 换代后，旧建议只能作为相对学习值重新裁剪，
        # 不把旧基线／A 当成当前事实。
        prepare = clamp_prepare(float(row[2]), apply_fraction)
        return TimingPolicySnapshot(
            group_key=group_key,
            baseline_prepare_fraction=baseline,
            prepare_fraction=prepare,
            apply_fraction=apply_fraction,
            qualified_sample_count=int(row[3]),
            last_evaluated_sample_count=int(row[4]),
        )

    def output_policy(
        self,
        *,
        group_key: str,
        stage: str,
        baseline_reservation: int,
        hard_limit_tokens: int | None,
        legal_tiers: tuple[int, ...],
    ) -> OutputStagePolicySnapshot:
        if baseline_reservation not in legal_tiers:
            raise ValueError("输出基线必须属于真实端点合法档位")
        with closing(self._database.connection()) as connection:
            row = connection.execute(
                """
                SELECT reservation_tokens, comparable_sample_count
                FROM output_policy_state WHERE group_hash = ?
                """,
                (group_key,),
            ).fetchone()
        reservation = baseline_reservation
        comparable = 0
        if row is not None:
            stored = int(row[0])
            reservation = stored if stored in legal_tiers else baseline_reservation
            comparable = int(row[1])
        return OutputStagePolicySnapshot(
            stage=stage,
            group_key=group_key,
            baseline_reservation_tokens=baseline_reservation,
            reservation_tokens=reservation,
            hard_limit_tokens=hard_limit_tokens,
            legal_tiers=legal_tiers,
            comparable_sample_count=comparable,
        )

    @staticmethod
    def _receipt(
        connection: sqlite3.Connection,
        *,
        kind: str,
        settlement_id: str,
        payload: object,
        settled_at_ms: int,
    ) -> tuple[str, bool]:
        settlement_hash = stable_digest(
            f"backyard.compaction.{kind}-settlement.v1",
            settlement_id,
        )
        payload_hash = stable_digest(
            f"backyard.compaction.{kind}-payload.v1",
            payload,
        )
        existing = connection.execute(
            """
            SELECT kind, payload_hash FROM observation_receipts
            WHERE settlement_hash = ?
            """,
            (settlement_hash,),
        ).fetchone()
        if existing is not None:
            if str(existing[0]) != kind or str(existing[1]) != payload_hash:
                raise ObservationConflictError(
                    "压缩策略稳定结算身份重复但事实不同"
                )
            return settlement_hash, False
        connection.execute(
            """
            INSERT INTO observation_receipts(
                settlement_hash, kind, payload_hash, settled_at_ms
            ) VALUES (?, ?, ?, ?)
            """,
            (settlement_hash, kind, payload_hash, settled_at_ms),
        )
        return settlement_hash, True

    @staticmethod
    def _insert_event(
        connection: sqlite3.Connection,
        *,
        observation_hash: str,
        kind: str,
        group_key: str,
        observed_at_ms: int,
    ) -> None:
        connection.execute(
            """
            INSERT INTO observation_events(
                observation_hash, kind, group_hash, observed_at_ms
            ) VALUES (?, ?, ?, ?)
            """,
            (observation_hash, kind, group_key, observed_at_ms),
        )

    def settle_timing(self, observation: TimingObservation) -> TimingSettlement:
        now_ms = _now_ms()
        observed_at_ms = _require_recent_observation(
            observation.observed_at,
            now_ms=now_ms,
        )
        payload = observation.model_dump(
            mode="json",
            exclude={"settlement_id"},
        )
        with closing(self._database.connection()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                observation_hash, inserted = self._receipt(
                    connection,
                    kind="timing",
                    settlement_id=observation.settlement_id,
                    payload=payload,
                    settled_at_ms=now_ms,
                )
                if not inserted:
                    connection.execute("COMMIT")
                    current = self.timing_policy(
                        group_key=observation.basis.group_key,
                        baseline_prepare=observation.basis.baseline_prepare_fraction,
                        apply_fraction=observation.basis.apply_fraction,
                    )
                    return TimingSettlement(
                        inserted=False,
                        policy_changed=False,
                        prepare_fraction=current.prepare_fraction,
                        qualified_sample_count=current.qualified_sample_count,
                        last_evaluated_sample_count=current.last_evaluated_sample_count,
                    )
                self._insert_event(
                    connection,
                    observation_hash=observation_hash,
                    kind="timing",
                    group_key=observation.basis.group_key,
                    observed_at_ms=observed_at_ms,
                )
                exclusion = observation.derived_exclusion_reason
                connection.execute(
                    """
                    INSERT INTO timing_observations(
                        observation_hash, eligible, exclusion_reason,
                        growth_fraction, growth_tokens, effective_budget_tokens,
                        idle_fraction, foreground_dispatches, blocked,
                        preparation_duration_ms, generation_duration_ms,
                        foreground_blocked_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        observation_hash,
                        int(observation.eligible),
                        exclusion,
                        observation.growth_fraction,
                        observation.growth_tokens,
                        observation.effective_budget_tokens,
                        observation.idle_fraction,
                        observation.foreground_dispatches,
                        int(observation.blocked),
                        observation.preparation_duration_ms,
                        observation.generation_duration_ms,
                        observation.foreground_blocked_ms,
                    ),
                )
                current, changed = self._evaluate_timing(
                    connection,
                    observation.basis,
                    eligible=observation.eligible,
                )
                self._prune(connection, now_ms=now_ms)
                connection.execute("COMMIT")
            except BaseException:
                connection.rollback()
                raise
        return TimingSettlement(
            inserted=True,
            policy_changed=changed,
            prepare_fraction=current.prepare_fraction,
            qualified_sample_count=current.qualified_sample_count,
            last_evaluated_sample_count=current.last_evaluated_sample_count,
        )

    def _evaluate_timing(
        self,
        connection: sqlite3.Connection,
        basis: TimingPolicySnapshot,
        *,
        eligible: bool,
    ) -> tuple[TimingPolicySnapshot, bool]:
        rows = connection.execute(
            """
            SELECT timing.growth_fraction, timing.blocked
            FROM observation_events AS event
            JOIN timing_observations AS timing
              ON timing.observation_hash = event.observation_hash
            WHERE event.group_hash = ? AND timing.eligible = 1
            ORDER BY event.observed_at_ms DESC, event.observation_hash DESC
            LIMIT ?
            """,
            (basis.group_key, MAX_OBSERVATIONS_PER_GROUP),
        ).fetchall()
        row = connection.execute(
            """
            SELECT prepare_fraction, qualified_sample_count,
                   last_evaluated_sample_count
            FROM timing_policy_state WHERE group_hash = ?
            """,
            (basis.group_key,),
        ).fetchone()
        current = basis.prepare_fraction if row is None else clamp_prepare(
            float(row[0]),
            basis.apply_fraction,
        )
        qualified_count = (0 if row is None else int(row[1])) + int(eligible)
        last_evaluated = 0 if row is None else int(row[2])
        changed = False
        next_prepare = current
        next_evaluated = last_evaluated
        if (
            qualified_count >= 20
            and (
                last_evaluated == 0
                or qualified_count - last_evaluated >= 10
            )
        ):
            growth_p90 = _quantile_nearest_rank(
                [float(value[0]) for value in rows],
                0.90,
            )
            proposed = clamp_prepare(
                basis.apply_fraction - growth_p90 - 0.02,
                basis.apply_fraction,
            )
            # 被阻断样本只能支持提前，不能支持回升。
            has_blocked = any(bool(value[1]) for value in rows)
            if proposed > current and has_blocked:
                proposed = current
            delta = proposed - current
            if abs(delta) >= 0.02:
                next_prepare = clamp_prepare(
                    current + max(-0.02, min(0.02, delta)),
                    basis.apply_fraction,
                )
                changed = next_prepare != current
            next_evaluated = qualified_count
        now_ms = _now_ms()
        connection.execute(
            """
            INSERT INTO timing_policy_state(
                group_hash, baseline_prepare_fraction, apply_fraction,
                prepare_fraction, qualified_sample_count,
                last_evaluated_sample_count, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(group_hash) DO UPDATE SET
                baseline_prepare_fraction=excluded.baseline_prepare_fraction,
                apply_fraction=excluded.apply_fraction,
                prepare_fraction=excluded.prepare_fraction,
                qualified_sample_count=excluded.qualified_sample_count,
                last_evaluated_sample_count=excluded.last_evaluated_sample_count,
                updated_at_ms=excluded.updated_at_ms
            """,
            (
                basis.group_key,
                basis.baseline_prepare_fraction,
                basis.apply_fraction,
                next_prepare,
                qualified_count,
                next_evaluated,
                now_ms,
            ),
        )
        return (
            TimingPolicySnapshot(
                group_key=basis.group_key,
                baseline_prepare_fraction=basis.baseline_prepare_fraction,
                prepare_fraction=next_prepare,
                apply_fraction=basis.apply_fraction,
                qualified_sample_count=qualified_count,
                last_evaluated_sample_count=next_evaluated,
            ),
            changed,
        )

    def settle_output(self, observation: OutputObservation) -> OutputSettlement:
        now_ms = _now_ms()
        observed_at_ms = _require_recent_observation(
            observation.observed_at,
            now_ms=now_ms,
        )
        payload = observation.model_dump(
            mode="json",
            exclude={"settlement_id"},
        )
        with closing(self._database.connection()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                observation_hash, inserted = self._receipt(
                    connection,
                    kind="output",
                    settlement_id=observation.settlement_id,
                    payload=payload,
                    settled_at_ms=now_ms,
                )
                if not inserted:
                    connection.execute("COMMIT")
                    current = self.output_policy(
                        group_key=observation.basis.group_key,
                        stage=observation.basis.stage,
                        baseline_reservation=(
                            observation.basis.baseline_reservation_tokens
                        ),
                        hard_limit_tokens=observation.basis.hard_limit_tokens,
                        legal_tiers=observation.basis.legal_tiers,
                    )
                    return OutputSettlement(
                        inserted=False,
                        policy_changed=False,
                        reservation_tokens=current.reservation_tokens,
                        comparable_sample_count=current.comparable_sample_count,
                    )
                self._insert_event(
                    connection,
                    observation_hash=observation_hash,
                    kind="output",
                    group_key=observation.basis.group_key,
                    observed_at_ms=observed_at_ms,
                )
                connection.execute(
                    """
                    INSERT INTO output_observations(
                        observation_hash, stage, planned_reservation_tokens,
                        completion, comparable, total_output_tokens,
                        visible_output_tokens, reasoning_output_tokens
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        observation_hash,
                        observation.basis.stage,
                        observation.basis.reservation_tokens,
                        observation.completion,
                        int(observation.comparable),
                        observation.total_output_tokens,
                        observation.visible_output_tokens,
                        observation.reasoning_output_tokens,
                    ),
                )
                current, changed = self._evaluate_output(
                    connection,
                    observation.basis,
                    eligible=observation.eligible,
                )
                self._prune(connection, now_ms=now_ms)
                connection.execute("COMMIT")
            except BaseException:
                connection.rollback()
                raise
        return OutputSettlement(
            inserted=True,
            policy_changed=changed,
            reservation_tokens=current.reservation_tokens,
            comparable_sample_count=current.comparable_sample_count,
        )

    def _evaluate_output(
        self,
        connection: sqlite3.Connection,
        basis: OutputStagePolicySnapshot,
        *,
        eligible: bool,
    ) -> tuple[OutputStagePolicySnapshot, bool]:
        rows = connection.execute(
            """
            SELECT output.completion, output.total_output_tokens,
                   output.planned_reservation_tokens
            FROM observation_events AS event
            JOIN output_observations AS output
              ON output.observation_hash = event.observation_hash
            WHERE event.group_hash = ? AND output.comparable = 1
              AND output.completion IN (
                  'complete', 'output_limit', 'reasoning_exhausted'
              )
            ORDER BY event.observed_at_ms DESC, event.observation_hash DESC
            LIMIT ?
            """,
            (basis.group_key, MAX_OBSERVATIONS_PER_GROUP),
        ).fetchall()
        state = connection.execute(
            """
            SELECT reservation_tokens, comparable_sample_count
            FROM output_policy_state WHERE group_hash = ?
            """,
            (basis.group_key,),
        ).fetchone()
        current = basis.reservation_tokens
        comparable_count = 0
        if state is not None:
            stored = int(state[0])
            if stored in basis.legal_tiers:
                current = stored
            comparable_count = int(state[1])
        comparable_count += int(eligible)
        tier_index = basis.legal_tiers.index(current)
        changed = False
        exhaustions = [
            row
            for row in rows
            if row[0] in {"output_limit", "reasoning_exhausted"}
            and int(row[2]) == current
        ]
        # 两次可归因耗尽才升一个合法档；单次错误不改变预算。
        if len(exhaustions) >= 2 and tier_index < len(basis.legal_tiers) - 1:
            current = basis.legal_tiers[tier_index + 1]
            changed = True
        elif tier_index > 0 and not exhaustions:
            successes = [
                int(row[1])
                for row in rows
                if row[0] == "complete"
                and row[1] is not None
                and int(row[2]) == current
            ]
            lower = basis.legal_tiers[tier_index - 1]
            # 至少 10 次完整成功，且近期 p90 在低档保留 10% 余量，才降一档。
            if (
                len(successes) >= 10
                and _quantile_nearest_rank(successes, 0.90) <= lower * 0.90
            ):
                current = lower
                changed = True
        connection.execute(
            """
            INSERT INTO output_policy_state(
                group_hash, stage, baseline_reservation_tokens,
                reservation_tokens, legal_tiers_json,
                comparable_sample_count, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(group_hash) DO UPDATE SET
                stage=excluded.stage,
                baseline_reservation_tokens=excluded.baseline_reservation_tokens,
                reservation_tokens=excluded.reservation_tokens,
                legal_tiers_json=excluded.legal_tiers_json,
                comparable_sample_count=excluded.comparable_sample_count,
                updated_at_ms=excluded.updated_at_ms
            """,
            (
                basis.group_key,
                basis.stage,
                basis.baseline_reservation_tokens,
                current,
                json.dumps(basis.legal_tiers),
                comparable_count,
                _now_ms(),
            ),
        )
        return (
            OutputStagePolicySnapshot(
                stage=basis.stage,
                group_key=basis.group_key,
                baseline_reservation_tokens=basis.baseline_reservation_tokens,
                reservation_tokens=current,
                hard_limit_tokens=basis.hard_limit_tokens,
                legal_tiers=basis.legal_tiers,
                comparable_sample_count=comparable_count,
            ),
            changed,
        )

    def settle_adoption(
        self,
        observation: AdoptionObservation,
    ) -> AdoptionSettlement:
        now_ms = _now_ms()
        observed_at_ms = _require_recent_observation(
            observation.observed_at,
            now_ms=now_ms,
        )
        payload = observation.model_dump(
            mode="json",
            exclude={"settlement_id"},
        )
        with closing(self._database.connection()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                observation_hash, inserted = self._receipt(
                    connection,
                    kind="adoption",
                    settlement_id=observation.settlement_id,
                    payload=payload,
                    settled_at_ms=now_ms,
                )
                if not inserted:
                    connection.execute("COMMIT")
                    return AdoptionSettlement(inserted=False)
                self._insert_event(
                    connection,
                    observation_hash=observation_hash,
                    kind="adoption",
                    group_key=observation.group_key,
                    observed_at_ms=observed_at_ms,
                )
                before = observation.before_usage
                after = observation.after_usage
                connection.execute(
                    """
                    INSERT INTO adoption_observations(
                        observation_hash, policy_snapshot_hash,
                        repeated_tail_tokens, before_input_tokens,
                        before_cache_read_tokens,
                        before_cache_creation_tokens, after_input_tokens,
                        after_cache_read_tokens,
                        after_cache_creation_tokens, summary_input_tokens,
                        summary_output_tokens, applied_input_fraction
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        observation_hash,
                        observation.policy_snapshot_id,
                        observation.repeated_tail_tokens,
                        before.input_tokens,
                        before.cache_read_input_tokens,
                        before.cache_creation_input_tokens,
                        after.input_tokens,
                        after.cache_read_input_tokens,
                        after.cache_creation_input_tokens,
                        observation.summary_input_tokens,
                        observation.summary_output_tokens,
                        observation.applied_input_fraction,
                    ),
                )
                self._prune(connection, now_ms=now_ms)
                connection.execute("COMMIT")
            except BaseException:
                connection.rollback()
                raise
        return AdoptionSettlement(inserted=True)

    def settle_batch(
        self,
        observations: Sequence[
            TimingObservation | OutputObservation | AdoptionObservation
        ],
    ) -> tuple[TimingSettlement | OutputSettlement | AdoptionSettlement, ...]:
        # worker 只需一个有界批量入口；逐项结算仍各自原子且可幂等重放，
        # 某项规则拒绝不会回滚已明确提交的前序事实。
        results = []
        for observation in observations:
            if isinstance(observation, TimingObservation):
                results.append(self.settle_timing(observation))
            elif isinstance(observation, OutputObservation):
                results.append(self.settle_output(observation))
            else:
                results.append(self.settle_adoption(observation))
        return tuple(results)

    def prune(self, *, now: datetime | None = None) -> int:
        with closing(self._database.connection()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                deleted = self._prune(
                    connection,
                    now_ms=_to_ms(now or datetime.now(UTC)),
                )
                connection.execute("COMMIT")
            except BaseException:
                connection.rollback()
                raise
        return deleted

    @staticmethod
    def _prune(connection: sqlite3.Connection, *, now_ms: int) -> int:
        before = connection.total_changes
        cutoff_ms = now_ms - int(timedelta(days=RETENTION_DAYS).total_seconds() * 1000)
        connection.execute(
            "DELETE FROM observation_events WHERE observed_at_ms < ?",
            (cutoff_ms,),
        )
        connection.execute(
            """
            DELETE FROM observation_events
            WHERE observation_hash IN (
                SELECT observation_hash FROM (
                    SELECT observation_hash,
                           row_number() OVER (
                               PARTITION BY group_hash
                               ORDER BY observed_at_ms DESC, observation_hash DESC
                           ) AS ordinal
                    FROM observation_events
                ) WHERE ordinal > ?
            )
            """,
            (MAX_OBSERVATIONS_PER_GROUP,),
        )
        connection.execute(
            """
            DELETE FROM observation_events
            WHERE observation_hash IN (
                SELECT observation_hash FROM observation_events
                ORDER BY observed_at_ms DESC, observation_hash DESC
                LIMIT -1 OFFSET ?
            )
            """,
            (MAX_OBSERVATIONS_WORKSPACE,),
        )
        # 已裁剪正文的幂等收据按同一时间窗口回收，防止 receipts 无界增长。
        connection.execute(
            """
            DELETE FROM observation_receipts
            WHERE settled_at_ms < ?
              AND settlement_hash NOT IN (
                  SELECT observation_hash FROM observation_events
              )
            """,
            (cutoff_ms,),
        )
        connection.execute(
            """
            DELETE FROM observation_receipts
            WHERE settlement_hash IN (
                SELECT settlement_hash FROM observation_receipts
                WHERE settlement_hash NOT IN (
                    SELECT observation_hash FROM observation_events
                )
                ORDER BY settled_at_ms DESC, settlement_hash DESC
                LIMIT -1 OFFSET ?
            )
            """,
            (MAX_OBSERVATIONS_WORKSPACE,),
        )
        connection.execute(
            """
            DELETE FROM timing_policy_state
            WHERE group_hash NOT IN (
                SELECT DISTINCT group_hash FROM observation_events
                WHERE kind = 'timing'
            )
            """
        )
        connection.execute(
            """
            DELETE FROM output_policy_state
            WHERE group_hash NOT IN (
                SELECT DISTINCT group_hash FROM observation_events
                WHERE kind = 'output'
            )
            """
        )
        return connection.total_changes - before

    @staticmethod
    def _trim_catalog_previews(connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            DELETE FROM catalog_match_previews
            WHERE match_hash IN (
                SELECT match_hash FROM catalog_match_previews
                ORDER BY created_at_ms DESC, match_hash DESC
                LIMIT -1 OFFSET ?
            )
              AND match_hash <> COALESCE(
                  (SELECT match_hash FROM catalog_state WHERE id = 1), ''
              )
            """,
            (MAX_MATCH_PREVIEWS,),
        )
        connection.execute(
            """
            DELETE FROM catalog_previews
            WHERE preview_id IN (
                SELECT preview_id FROM catalog_previews
                ORDER BY fetched_at_ms DESC, preview_id DESC
                LIMIT -1 OFFSET ?
            )
              AND content_hash <> COALESCE(
                  (SELECT content_hash FROM catalog_state WHERE id = 1), ''
              )
            """,
            (MAX_CATALOG_PREVIEWS,),
        )

    def diagnostics(
        self,
        *,
        timing_group_key: str,
        output_group_keys: Sequence[tuple[str, str]],
        adoption_group_key: str,
    ) -> PolicyDiagnostics:
        with closing(self._database.connection()) as connection:
            timing_rows = connection.execute(
                """
                SELECT timing.eligible, timing.exclusion_reason,
                       timing.growth_fraction, timing.blocked,
                       timing.preparation_duration_ms,
                       timing.generation_duration_ms,
                       timing.foreground_blocked_ms
                FROM observation_events AS event
                JOIN timing_observations AS timing
                  ON timing.observation_hash = event.observation_hash
                WHERE event.group_hash = ?
                ORDER BY event.observed_at_ms DESC, event.observation_hash DESC
                LIMIT ?
                """,
                (timing_group_key, MAX_OBSERVATIONS_PER_GROUP),
            ).fetchall()
            output_values = []
            for stage, group_key in output_group_keys:
                rows = connection.execute(
                    """
                    SELECT output.comparable, output.completion,
                           output.total_output_tokens
                    FROM observation_events AS event
                    JOIN output_observations AS output
                      ON output.observation_hash = event.observation_hash
                    WHERE event.group_hash = ?
                    ORDER BY event.observed_at_ms DESC,
                             event.observation_hash DESC
                    LIMIT ?
                    """,
                    (group_key, MAX_OBSERVATIONS_PER_GROUP),
                ).fetchall()
                comparable = [
                    row for row in rows
                    if bool(row[0]) and row[1] in {
                        "complete", "output_limit", "reasoning_exhausted"
                    }
                ]
                complete_tokens = [
                    float(row[2])
                    for row in comparable
                    if row[1] == "complete" and row[2] is not None
                ]
                output_values.append(
                    OutputDiagnostics(
                        stage=stage,
                        retained_count=len(rows),
                        comparable_count=len(comparable),
                        complete_count=sum(row[1] == "complete" for row in comparable),
                        exhausted_count=sum(
                            row[1] in {"output_limit", "reasoning_exhausted"}
                            for row in comparable
                        ),
                        p90_total_output_tokens=(
                            int(_quantile_nearest_rank(complete_tokens, 0.90))
                            if complete_tokens
                            else None
                        ),
                    )
                )
            adoption_rows = connection.execute(
                """
                SELECT adoption.repeated_tail_tokens,
                       adoption.before_cache_read_tokens,
                       adoption.after_cache_read_tokens
                FROM observation_events AS event
                JOIN adoption_observations AS adoption
                  ON adoption.observation_hash = event.observation_hash
                WHERE event.group_hash = ?
                ORDER BY event.observed_at_ms DESC,
                         event.observation_hash DESC
                LIMIT ?
                """,
                (adoption_group_key, MAX_OBSERVATIONS_PER_GROUP),
            ).fetchall()
        growth = [float(row[2]) for row in timing_rows if bool(row[0])]
        exclusions = Counter(
            str(row[1])
            for row in timing_rows
            if not bool(row[0]) and row[1] is not None
        )
        return PolicyDiagnostics(
            timing=TimingDiagnostics(
                retained_count=len(timing_rows),
                eligible_count=len(growth),
                blocked_count=sum(bool(row[3]) for row in timing_rows),
                p90_growth_fraction=(
                    _quantile_nearest_rank(growth, 0.90) if growth else None
                ),
                preparation_duration_ms=sum(int(row[4]) for row in timing_rows),
                generation_duration_ms=sum(int(row[5]) for row in timing_rows),
                foreground_blocked_ms=sum(int(row[6]) for row in timing_rows),
                exclusions=tuple(sorted(exclusions.items())),
            ),
            outputs=tuple(output_values),
            adoption=AdoptionDiagnostics(
                retained_count=len(adoption_rows),
                repeated_tail_known_count=sum(row[0] is not None for row in adoption_rows),
                repeated_tail_unknown_count=sum(row[0] is None for row in adoption_rows),
                repeated_tail_tokens=sum(int(row[0] or 0) for row in adoption_rows),
                before_cache_read_tokens=sum(int(row[1] or 0) for row in adoption_rows),
                after_cache_read_tokens=sum(int(row[2] or 0) for row in adoption_rows),
                cache_read_unknown_count=sum(
                    row[1] is None or row[2] is None for row in adoption_rows
                ),
            ),
        )


__all__ = [
    "MAX_OBSERVATIONS_PER_GROUP",
    "MAX_OBSERVATIONS_WORKSPACE",
    "RETENTION_DAYS",
    "AdoptedCatalogMatch",
    "CatalogConflictError",
    "CompactionPolicyStore",
    "LearnedOutputState",
    "ObservationConflictError",
    "clamp_prepare",
    "prepare_bounds",
]
