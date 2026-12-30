"""assembly detail 与 request contribution registry owner。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from typing import TYPE_CHECKING

from app.core.sqlite_state import utc_now_text as _now
from app.domain.itemized.plans.contributions import (
    ContextContribution,
    SourceBinding,
    parse_contribution_binding_manifest,
)
from app.services.infrastructure.rollout_context.assembly.detail_registry import (
    DetailRegistryMixin,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text as _json,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
    strict_optional_non_negative_int,
    strict_optional_text,
    strict_text,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.primitives import (
        RolloutReadSnapshot,
    )


def _strict_bool(value: object, *, field: str) -> bool:
    if not isinstance(value, int) or isinstance(value, bool) or value not in {0, 1}:
        raise RuntimeError(f"{field} 必须是 SQLite 0/1")
    return value == 1


def _canonical_json_object(value: object, *, field: str) -> dict[str, object]:
    if not isinstance(value, str) or not value:
        raise RuntimeError(f"{field} 必须是非空 JSON object 文本")
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"{field} JSON 非法") from error
    if not isinstance(decoded, Mapping) or _json(decoded) != value:
        raise RuntimeError(f"{field} 必须是 canonical JSON object")
    return decoded


class AssemblyRegistryMixin(DetailRegistryMixin):
    """只维护 assembly detail locator 与 request contribution manifest。"""


    def register_context_contribution(
        self,
        session_id: str,
        thread_id: str,
        contribution: ContextContribution,
        *,
        checkpoint_ns: str = "",
        expected_source_revision: str | None = None,
    ) -> int:
        ordinal, = self.register_context_contributions(
            session_id, thread_id, ((contribution, expected_source_revision),), checkpoint_ns=checkpoint_ns,
        )
        return ordinal

    def register_context_contributions(
        self, session_id: str, thread_id: str,
        entries: tuple[tuple[ContextContribution, str | None], ...], *, checkpoint_ns: str = "",
    ) -> tuple[int, ...]:
        """同一批来源按输入顺序登记。任一身份或 CAS 冲突时整批回滚。"""
        if not entries:
            return ()
        rows = [
            (*self._context_contribution_values(
                session_id, thread_id, contribution, checkpoint_ns=checkpoint_ns,
            ), revision)
            for contribution, revision in entries
        ]
        with self._storage.write_connection(session_id, thread_id, checkpoint_ns) as connection:
            connection.execute("BEGIN IMMEDIATE")
            return tuple(
                self._write_context_contribution(
                    connection, contribution_id, expected, expected_source_revision=revision,
                )
                for contribution_id, expected, revision in rows
            )

    def _register_context_contribution(
        self, connection: sqlite3.Connection, *, session_id: str, thread_id: str,
        contribution: ContextContribution, checkpoint_ns: str,
    ) -> None:
        """fork 复用同一 registry writer；不另开连接、不提交调用方事务。"""
        if connection.execute("SELECT session_id,thread_id FROM database_meta WHERE singleton_id=1").fetchone() != (session_id, thread_id):
            raise ValueError("source-mismatch: contribution registry 与 fork target owner 不一致")
        contribution_id, expected = self._context_contribution_values(
            session_id, thread_id, contribution, checkpoint_ns=checkpoint_ns,
        )
        self._write_context_contribution(connection, contribution_id, expected, expected_source_revision=None)

    def _context_contribution_values(
        self, session_id: str, thread_id: str, contribution: ContextContribution,
        *, checkpoint_ns: str,
    ) -> tuple[str, tuple[object, ...]]:
        session_id = strict_text(session_id, field="context_contribution.session_id")
        thread_id = strict_text(thread_id, field="context_contribution.thread_id")
        if not isinstance(checkpoint_ns, str):
            raise TypeError("context_contribution.checkpoint_ns 必须是字符串")
        if not isinstance(contribution, ContextContribution):
            raise TypeError("context registry 必须接收 typed ContextContribution")
        # ContextContribution 已在构造时校验闭合字段并冻结正文/扩展快照。
        # 写入只投影该 typed manifest，不再额外复制和校验扩展；SQLite 旧行、
        # owner、幂等及 CAS 仍在唯一 writer 中逐次核验。
        return contribution.contribution_id, (
            contribution.source_kind,
            contribution.source_revision,
            contribution.content_hash,
            contribution.content_length,
            int(contribution.request_only),
            contribution.contribution_kind,
            contribution.visibility,
            contribution.protection,
            contribution.selection_role,
            contribution.replacement_policy,
            _json(contribution.binding_manifest()),
        )

    @staticmethod
    def _next_source_ordinal(connection: sqlite3.Connection) -> int:
        # 显式匹配现有部分索引，取末尾序号不扫描全部来源。
        row = connection.execute(
            "SELECT COALESCE(MAX(source_ordinal), -1) + 1 FROM context_contributions WHERE source_ordinal IS NOT NULL"
        ).fetchone()
        return strict_non_negative_int(row[0], field="context_contributions.source_ordinal")

    def preview_source_ordinals(self, connection: sqlite3.Connection, ids: tuple[str, ...]) -> dict[str, int]:
        """只读试算沿用登记顺序，不为未采用的摘要建立持久来源。"""
        ordinals = dict(connection.execute(
            "SELECT contribution_id,source_ordinal FROM context_contributions "
            "WHERE contribution_id IN (SELECT value FROM json_each(?))", (_json(ids),),
        ))
        next_ordinal = self._next_source_ordinal(connection)
        for identity in ids:
            if identity not in ordinals:
                ordinals[identity] = next_ordinal
                next_ordinal += 1
        return ordinals

    def _write_context_contribution(
        self, connection: sqlite3.Connection, contribution_id: str, expected: tuple[object, ...],
        *, expected_source_revision: str | None,
    ) -> int:
        """唯一 contribution manifest writer；调用方持有活动事务。"""
        if not connection.in_transaction:
            raise RuntimeError("contribution registry 写入需要调用方活动事务")
        self._storage._require_current_rollout_format(connection)
        source_revision, replacement_policy = expected[1], expected[9]
        existing = connection.execute(
            'SELECT source_kind, source_revision, content_hash, content_length, request_only, contribution_kind, visibility, protection, selection_role, replacement_policy, binding_manifest_json, source_ordinal FROM context_contributions WHERE contribution_id = ?',
            (contribution_id,),
        ).fetchone()
        if existing is not None:
            if len(existing) != 12:
                raise RuntimeError("context contribution 行字段数非法")
            source_ordinal = strict_non_negative_int(
                existing[11], field="context_contributions.source_ordinal",
            )
            stored = (
                strict_text(
                    existing[0], field="context_contributions.source_kind"
                ),
                strict_text(
                    existing[1], field="context_contributions.source_revision"
                ),
                strict_optional_text(
                    existing[2], field="context_contributions.content_hash"
                ),
                strict_non_negative_int(
                    existing[3], field="context_contributions.content_length"
                ),
                int(
                    _strict_bool(
                        existing[4], field="context_contributions.request_only"
                    )
                ),
                strict_text(
                    existing[5], field="context_contributions.contribution_kind"
                ),
                strict_text(
                    existing[6], field="context_contributions.visibility"
                ),
                strict_text(
                    existing[7], field="context_contributions.protection"
                ),
                strict_text(
                    existing[8],
                    field="context_contributions.selection_role",
                ),
                strict_text(
                    existing[9],
                    field="context_contributions.replacement_policy",
                ),
                existing[10],
            )
            _canonical_json_object(stored[10], field="context_contributions.binding_manifest_json")
            if expected_source_revision is not None and expected_source_revision != stored[1]:
                raise ValueError("context contribution revision CAS 冲突")
            if stored == expected:
                return source_ordinal
            if stored[9] != "replaceable" or replacement_policy != "replaceable":
                raise ValueError("context contribution immutable identity/hash 冲突")
            if expected_source_revision is None or expected_source_revision != stored[1]:
                raise ValueError("context contribution replacement 缺少匹配的 expected source revision CAS")
            if source_revision == stored[1]:
                raise ValueError("context contribution 同 revision 正文/核心字段冲突")
            sealed = connection.execute(
                "SELECT 1 FROM context_assembly_contributions WHERE contribution_id = ? AND source_revision = ? LIMIT 1",
                (contribution_id, stored[1]),
            ).fetchone()
            if sealed is not None:
                raise ValueError("context contribution 已封存，禁止更新原 registry slot")
            cursor = connection.execute(
                "UPDATE context_contributions SET source_kind = ?, source_revision = ?, content_hash = ?, content_length = ?, request_only = ?, contribution_kind = ?, visibility = ?, protection = ?, selection_role = ?, replacement_policy = ?, binding_manifest_json = ? WHERE contribution_id = ? AND source_revision = ? AND replacement_policy = 'replaceable' AND assembly_id IS NULL",
                (*expected, contribution_id, expected_source_revision),
            )
            if cursor.rowcount != 1:
                raise ValueError("context contribution revision CAS 冲突或 registry 已封存")
            return source_ordinal
        if expected_source_revision is not None:
            raise ValueError("context contribution revision CAS 冲突：slot 不存在")
        source_ordinal = self._next_source_ordinal(connection)
        cursor = connection.execute(
            'INSERT INTO context_contributions(contribution_id, source_kind, source_revision, content_hash, content_length, request_only, contribution_kind, visibility, protection, selection_role, replacement_policy, assembly_id, contribution_ordinal, source_ordinal, binding_manifest_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?)',
            (
                contribution_id,
                *expected[:-1],
                source_ordinal,
                expected[-1],
                _now(),
            ),
        )
        if cursor.rowcount != 1:
            raise RuntimeError(
                f"context contribution 未写入: {contribution_id}"
            )
        return source_ordinal

    def list_context_contributions(
        self,
        session_id: str,
        thread_id: str,
        *,
        checkpoint_ns: str = "",
        overlay_contribution_ids: set[str] | None = None,
        source_ids: set[str] | None = None,
        snapshot: RolloutReadSnapshot | None = None,
    ) -> tuple[ContextContribution, ...]:
        session_id = strict_text(session_id, field="list_context_contributions.session_id")
        thread_id = strict_text(thread_id, field="list_context_contributions.thread_id")
        if not isinstance(checkpoint_ns, str):
            raise TypeError("list_context_contributions.checkpoint_ns 必须是字符串")
        if snapshot is not None and (
            snapshot.session_id != session_id
            or snapshot.thread_id != thread_id
            or snapshot.checkpoint_ns != checkpoint_ns
        ):
            raise ValueError("context contribution snapshot 与目标 rollout 不一致")
        try:
            with self._storage.read_connection(
                session_id, thread_id, checkpoint_ns, snapshot=snapshot,
            ) as connection:
                query = 'SELECT contribution_id, source_kind, source_revision, content_hash, content_length, request_only, contribution_kind, visibility, protection, selection_role, replacement_policy, assembly_id, contribution_ordinal, source_ordinal, binding_manifest_json, created_at FROM context_contributions'
                params: tuple[str, ...] = ()
                if source_ids is not None:
                    # 由已验证前驱和本次来源按主键取清单，避免扫描历次登记的旧版本。
                    query += " WHERE contribution_id IN (SELECT value FROM json_each(?))"
                    params = (_json(sorted(source_ids.union(overlay_contribution_ids or ()))),)
                elif overlay_contribution_ids is not None:
                    # 冷建按 typed binding 排除已停用的 overlay，显式全量读取不筛选。
                    query += " WHERE json_extract(binding_manifest_json, '$.source_binding.overlay_id') IS NULL OR contribution_id IN (SELECT value FROM json_each(?))"
                    params = (_json(sorted(overlay_contribution_ids)),)
                rows = connection.execute(query + ' ORDER BY source_ordinal, contribution_id', params).fetchall()
        except RolloutNotMaterializedError:
            return ()
        result: list[ContextContribution] = []
        for row in rows:
            if len(row) != 16:
                raise RuntimeError("context_contributions 行字段数非法")
            manifest = parse_contribution_binding_manifest(_canonical_json_object(
                row[14], field="context_contributions.binding_manifest_json",
            ))
            binding = manifest["source_binding"]
            # SQLite 边界统一恢复 typed manifest；组合器只校验来源之间的关系，
            # 不再把同一份字典逐字段检查后重建。正文仍归 cache/detail owner。
            result.append(
                ContextContribution(
                    contribution_id=strict_text(
                        row[0], field="context_contributions.contribution_id"
                    ),
                    source_kind=strict_text(
                        row[1], field="context_contributions.source_kind"
                    ),
                    source_revision=strict_text(
                        row[2], field="context_contributions.source_revision"
                    ),
                    content_hash=strict_optional_text(
                        row[3], field="context_contributions.content_hash"
                    ),
                    content_length=strict_non_negative_int(
                        row[4], field="context_contributions.content_length"
                    ),
                    request_only=_strict_bool(row[5], field="context_contributions.request_only"),
                    contribution_kind=strict_text(
                        row[6], field="context_contributions.contribution_kind"
                    ),
                    visibility=strict_text(
                        row[7], field="context_contributions.visibility"
                    ),
                    protection=strict_text(
                        row[8], field="context_contributions.protection"
                    ),
                    assembly_id=strict_optional_text(
                        row[11], field="context_contributions.assembly_id"
                    ),
                    contribution_ordinal=strict_optional_non_negative_int(
                        row[12], field="context_contributions.contribution_ordinal"
                    ),
                    source_ordinal=strict_non_negative_int(
                        row[13], field="context_contributions.source_ordinal"
                    ),
                    selection_role=strict_text(
                        row[9], field="context_contributions.selection_role"
                    ),
                    replacement_policy=strict_text(
                        row[10], field="context_contributions.replacement_policy"
                    ),
                    source_binding=SourceBinding.from_dict(binding) if binding is not None else None,
                    root_placement=manifest["root_placement"],
                    extensions=manifest["extensions"],
                )
            )
            strict_text(row[15], field="context_contributions.created_at")
        return tuple(result)




__all__ = ["AssemblyRegistryMixin"]
