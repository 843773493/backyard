"""受 owner 约束的详情 manifest registry；正文仅由 runtime detail store 持有。"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.selection import ContextSelectionEntry, explicit_entries
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    check_resource_target,
)
from app.services.infrastructure.resource_platform.virtual_resources.values import (
    ResourceTargetAction,
    ResourceTargetContext,
    ResourceTargetFacts,
)
from app.services.infrastructure.rollout_context.assembly.detail_identity import (
    detail_ref_from_key,
    detail_ref_key,
)
from app.services.infrastructure.rollout_context.assembly.detail_retention import (
    DetailRetentionMixin,
)
from app.services.infrastructure.rollout_context.assembly.validation import exact_row
from app.services.infrastructure.rollout_context.runtime.detail_manifest import (
    RESOURCE_BODY_OWNER,
    DetailRecord,
    detail_record_from_mapping,
    detail_relative_path,
)
from app.services.infrastructure.rollout_context.runtime.detail_store import (
    PreparedDetail,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutReadSnapshot,
)
from app.services.infrastructure.rollout_context.storage.transaction import strict_text

_COLUMNS = (
    "detail_ref", "session_id", "thread_id", "checkpoint_ns", "assembly_id", "detail_id",
    "detail_kind", "retention_class", "visibility", "relative_path", "content_hash",
    "source_revision", "content_length", "protection",
    "availability", "required", "sensitive", "status", "expires_at",
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )


def _detail_values(key: str, detail: DetailRecord) -> tuple[object, ...]:
    """登记和提交复核使用同一组冻结字段，首次登记时间只由写入方生成。"""
    return (
        key, detail.session_id, detail.thread_id, detail.checkpoint_ns, detail.assembly_id, detail.detail_id,
        detail.detail_kind, detail.retention_class, detail.visibility,
        detail.relative_path, detail.content_hash, detail.source_revision,
        detail.length, detail.protection, detail.availability, int(detail.required), int(detail.sensitive),
        detail.status, detail.expires_at,
    )


def _detail_record(row: tuple[object, ...]) -> DetailRecord:
    value = dict(zip(_COLUMNS, row, strict=True))
    value["detail_ref"] = detail_ref_from_key(value["detail_ref"])
    value["length"] = value.pop("content_length")
    # 构造时核对 typed identity、locator 和 manifest；调用方直接消费本次校验结果。
    return detail_record_from_mapping(value)


def validate_assembly_details(
    connection: sqlite3.Connection, snapshot: ContextAssemblySnapshot,
    checkpoint_ns: str, header_detail_key: str | None,
    prepared: Mapping[DetailRef, DetailRecord] | None,
) -> None:
    """seal preflight 与恢复共用同一份详情完整性合同，不在提交后补查。"""
    selected: dict[str, ContextSelectionEntry | None] = {
        detail_ref_key(entry.detail_ref): entry
        for entry in explicit_entries(snapshot.selection)
        if entry.included and entry.detail_ref is not None
    }
    header = detail_ref_from_key(header_detail_key) if header_detail_key is not None else None
    if header_detail_key is not None:
        selected.setdefault(header_detail_key, None)
    rows = connection.execute(
        f"SELECT {','.join(_COLUMNS)} FROM context_plan_details "
        "WHERE session_id = ? AND thread_id = ? AND assembly_id = ?",
        (snapshot.session_id, snapshot.thread_id, snapshot.assembly_id),
    ).fetchall()
    if {row[0] for row in rows} != selected.keys():
        raise RuntimeError("detail-unavailable: sealed assembly detail manifest 集合不一致")
    for row in rows:
        key = row[0]
        entry = selected[key]
        ref = entry.detail_ref if entry is not None else header
        assert ref is not None
        ref.require_owner(snapshot.session_id, snapshot.thread_id, snapshot.assembly_id)
        record = prepared.get(ref) if prepared else None
        if record is None:
            record = _detail_record(tuple(row))
        else:
            # 事务参与者可能改写登记结果。核对实际行后才复用已验证的冻结对象。
            exact_row(tuple(row), _detail_values(key, record),
                      field="source-mismatch: sealed assembly detail source manifest 不一致")
        # optional header 是审计附件，不是进入请求的正文。fork/GC 可以保留
        # 它的 unavailable manifest；included source 和 required header 仍必须可读。
        needs_body = entry is not None or record.required
        if record.checkpoint_ns != checkpoint_ns or (
            needs_body and record.availability != "available"
        ):
            raise RuntimeError("detail-unavailable: sealed assembly detail 状态或 namespace 不一致")
        if entry is not None and (
            entry.source_revision != record.source_revision
            or entry.content_length != record.length
            or entry.protection != record.protection
            or entry.visibility != record.visibility
            or entry.availability != record.availability
            or record.detail_kind != "request_source"
            or record.retention_class != "request_replay"
        ):
            raise RuntimeError("source-mismatch: sealed assembly detail source manifest 不一致")
        if entry is None and (
            record.detail_kind != "assembly_snapshot"
            or record.retention_class != "assembly_audit"
        ):
            raise RuntimeError("source-mismatch: assembly header detail 用途不一致")


class DetailRegistryMixin(DetailRetentionMixin):
    if TYPE_CHECKING:
        _storage: RolloutStorage

    def get_context_contribution_detail(
        self, snapshot: RolloutReadSnapshot, *, historical_owner: tuple[str, str],
        assembly_id: str, contribution_id: str,
    ) -> tuple[DetailRecord, str, str] | None:
        """按选入贡献定位原 request detail；不展开 assembly 或其它来源正文。"""
        assembly_id = strict_text(assembly_id, field="assembly_id")
        contribution_id = strict_text(contribution_id, field="contribution_id")
        with self._storage.read_connection(
            snapshot.session_id, snapshot.thread_id, snapshot.checkpoint_ns, snapshot=snapshot,
        ) as connection:
            row = connection.execute(
                "SELECT assembly.session_id,assembly.thread_id,assembly.status,"
                "source.contribution_kind,source.content_hash,source.source_revision,"
                "source.content_length,source.visibility,source.protection,"
                "selected.detail_ref,selected.source_revision,selected.content_length,"
                "selected.visibility,selected.protection,selected.availability,selected.content_hash "
                "FROM context_assemblies assembly "
                "JOIN context_assembly_contributions source ON source.assembly_id=assembly.assembly_id "
                "JOIN context_assembly_explicit_selections selected ON selected.assembly_id=source.assembly_id "
                "AND selected.contribution_id=source.contribution_id "
                "WHERE assembly.assembly_id=? AND source.contribution_id=? "
                "AND selected.ref_type='request_only' AND selected.included=1",
                (assembly_id, contribution_id),
            ).fetchone()
            if row is None:
                return None
            if tuple(row[:2]) != historical_owner or row[2] not in {"sealed", "terminal"}:
                raise ValueError("source-mismatch: contribution 历史 owner 或封存状态不一致")
            require_historical_scope(
                connection, *historical_owner, current_owner=(snapshot.session_id, snapshot.thread_id),
            )
            if tuple(row[5:9]) != tuple(row[10:14]) or row[4] != row[15]:
                raise ValueError("source-mismatch: contribution 与 selection 版本不一致")
            if row[14] != "available" or row[9] is None:
                raise ValueError("detail-unavailable: contribution 正文不可用")
            ref = detail_ref_from_key(row[9])
            ref.require_owner(*historical_owner, assembly_id)
            record = self.get_context_plan_detail(
                snapshot.session_id, snapshot.thread_id, detail_ref=ref,
                checkpoint_ns=snapshot.checkpoint_ns, snapshot=snapshot,
            )
            if (record.detail_kind, record.retention_class, record.source_revision,
                record.length, record.visibility, record.protection) != (
                "request_source", "request_replay", *row[5:9],
            ):
                raise ValueError("source-mismatch: contribution 与 detail manifest 不一致")
            return record, row[3], row[4]

    @staticmethod
    def check_fork_target_resources(
        connection: sqlite3.Connection, source: ResourceTargetFacts, target: ResourceTargetContext,
        *, choices: Mapping[str, ResourceTargetAction],
    ) -> None:
        """只处理冻结 manifest 的 backing 正文，不把历史 DetailRef 改绑到目标。"""
        validated_owners = set()
        choice = choices.get(source.resource_uri)
        for key, session_id, thread_id, assembly_id, relative_path, revision, digest, length, availability, required, has_payload in connection.execute(
            "SELECT detail.detail_ref,detail.session_id,detail.thread_id,detail.assembly_id,detail.relative_path,"
            "detail.source_revision,detail.content_hash,detail.content_length,detail.availability,detail.required,typeof(detail.payload)='blob' "
            "FROM context_plan_details detail",
        ):
            ref = detail_ref_from_key(key)
            ref.require_owner(session_id, thread_id, assembly_id)
            owner = (session_id, thread_id)
            if owner not in validated_owners:
                require_historical_scope(connection, *owner)
                validated_owners.add(owner)
            locator = detail_relative_path(ref)
            if relative_path != locator.as_posix():
                raise ValueError("source-mismatch: 冻结 detail locator 不属于精确历史 owner")
            available = availability == "available"
            decision = check_resource_target(
                replace(source, available=available, required_for_context=available or bool(required),
                        revision=revision, content_hash=digest, content_length=length),
                target, choice=choice,
            )
            if decision.available and decision.action != "copy_snapshot":
                raise ValueError("detail owner 只支持冻结快照导入")
            if decision.available and not has_payload:
                raise FileNotFoundError(f"context_required_resource_unavailable: 冻结 detail 正文缺失: {ref}")

    def register_context_plan_details(self, details: Sequence[PreparedDetail]) -> None:
        """同一 owner 的正文 manifest 共用一次初始化和发布事务。"""
        if not details:
            return
        detail = details[0].record
        ref = detail.detail_ref
        with self._storage.write_connection(ref.session_id, ref.thread_id, detail.checkpoint_ns, history_prune=True) as connection:
            connection.execute("BEGIN IMMEDIATE")
            for record in details:
                self._register_context_plan_detail(
                    connection, record, session_id=ref.session_id,
                    thread_id=ref.thread_id, checkpoint_ns=detail.checkpoint_ns,
                )
            connection.commit()

    def _register_context_plan_detail(
        self, connection: sqlite3.Connection, prepared: PreparedDetail, *,
        session_id: str, thread_id: str, checkpoint_ns: str,
    ) -> None:
        """调用方的 write_connection 已核对格式，批内逐条核验归属和不可变内容。"""
        if not connection.in_transaction:
            raise RuntimeError("detail manifest 登记需要调用方的活动事务")
        detail = prepared.record
        ref = detail.detail_ref
        ref.require_owner(session_id, thread_id)
        if detail.checkpoint_ns != checkpoint_ns:
            raise ValueError("source-mismatch: detail manifest namespace 不一致")
        key = detail_ref_key(ref)
        # 首次登记不需要回读正文。只有同一逻辑身份重试时才核对首次写入的内容。
        result = connection.execute(
            f"INSERT INTO context_plan_details ({','.join(_COLUMNS)}, created_at, payload) "
            f"VALUES ({','.join('?' for _ in _COLUMNS)}, ?, ?) ON CONFLICT(detail_ref) DO NOTHING",
            (*_detail_values(key, detail), datetime.now(UTC).isoformat(), prepared.raw),
        )
        if result.rowcount == 1:
            return
        shared_body = ref.assembly_id == RESOURCE_BODY_OWNER
        payload_column = "typeof(payload)" if shared_body else "payload"
        existing = connection.execute(
            f"SELECT {','.join(_COLUMNS)}, {payload_column} FROM context_plan_details WHERE detail_ref = ?",
            (key,),
        ).fetchone()
        if existing is None:
            raise RuntimeError("context detail manifest 未写入")
        record = _detail_record(tuple(existing[:-1]))
        if shared_body:
            # 共享正文的 envelope 有首次写入时间；后来的 Turn 只比较不可变正文事实。
            if replace(record, content_hash=detail.content_hash) != detail or existing[-1] != "blob":
                raise ValueError("source-mismatch: 共享资源正文 manifest 冲突")
        elif record != detail or existing[-1] != prepared.raw:
            raise ValueError("source-mismatch: detail_ref 已存在但 manifest 冲突")

    def get_context_plan_detail(
        self,
        session_id: str,
        thread_id: str,
        *,
        detail_ref: DetailRef,
        checkpoint_ns: str = "",
        snapshot: RolloutReadSnapshot | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> DetailRecord:
        """读取并完整校验 SQLite manifest，直接返回 typed record，不读取正文。"""
        session_id = strict_text(session_id, field="get_context_plan_detail.session_id")
        thread_id = strict_text(thread_id, field="get_context_plan_detail.thread_id")
        checkpoint_ns = strict_text(checkpoint_ns, field="checkpoint_ns", allow_empty=True)
        key = detail_ref_key(detail_ref)
        with self._storage.read_connection(
            session_id, thread_id, checkpoint_ns, snapshot=snapshot, connection=connection,
        ) as reader:
            require_historical_scope(
                reader, detail_ref.session_id, detail_ref.thread_id,
                current_owner=(session_id, thread_id),
            )
            row = reader.execute(
                f"SELECT {','.join(_COLUMNS)} FROM context_plan_details "
                "WHERE detail_ref = ? AND session_id = ? AND thread_id = ? AND checkpoint_ns = ?",
                (key, detail_ref.session_id, detail_ref.thread_id, checkpoint_ns),
            ).fetchone()
        if row is None:
            raise KeyError(f"detail-unavailable: context detail 不存在: {detail_ref}")
        return _detail_record(tuple(row))
