"""受 owner 约束的详情 manifest registry；正文仅由 runtime detail store 持有。"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from app.core.filesystem import native_io_path
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.selection import ContextSelectionEntry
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
from app.services.infrastructure.rollout_context.runtime.detail_files import DetailFiles
from app.services.infrastructure.rollout_context.runtime.detail_manifest import (
    DetailRecord,
    detail_record_from_mapping,
    detail_relative_path,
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
    "availability", "required", "sensitive", "status", "created_at", "expires_at",
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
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
) -> None:
    """seal preflight 与恢复共用同一份详情完整性合同，不在提交后补查。"""
    selected: dict[str, ContextSelectionEntry | None] = {
        detail_ref_key(entry.detail_ref): entry
        for entry in snapshot.selection
        if entry.included and entry.detail_ref is not None
    }
    if header_detail_key is not None:
        detail_ref_from_key(header_detail_key).require_owner(
            snapshot.session_id, snapshot.thread_id, snapshot.assembly_id
        )
        selected.setdefault(header_detail_key, None)
    rows = connection.execute(
        f"SELECT {','.join(_COLUMNS)} FROM context_plan_details "
        "WHERE session_id = ? AND thread_id = ? AND assembly_id = ?",
        (snapshot.session_id, snapshot.thread_id, snapshot.assembly_id),
    ).fetchall()
    records = {row[0]: _detail_record(tuple(row)) for row in rows}
    if set(records) != set(selected):
        raise RuntimeError("detail-unavailable: sealed assembly detail manifest 集合不一致")
    for key, record in records.items():
        ref = record.detail_ref
        ref.require_owner(snapshot.session_id, snapshot.thread_id, snapshot.assembly_id)
        entry = selected[key]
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
    ) -> tuple[DetailRecord, str, str]:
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
                "JOIN context_assembly_selections selected ON selected.assembly_id=source.assembly_id "
                "AND selected.contribution_id=source.contribution_id "
                "WHERE assembly.assembly_id=? AND source.contribution_id=? "
                "AND selected.ref_type='request_only' AND selected.included=1",
                (assembly_id, contribution_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"detail-unavailable: assembly 没有选入该贡献: {assembly_id}/{contribution_id}")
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
        *, choices: Mapping[str, ResourceTargetAction], selected_only: bool, captured_node: Path,
    ) -> None:
        """只处理冻结 manifest 的 backing 正文，不把历史 DetailRef 改绑到目标。"""
        selection = " JOIN fork_selected_details selected ON selected.detail_ref=detail.detail_ref" if selected_only else ""
        for key, session_id, thread_id, assembly_id, relative_path, revision, digest, length, availability, required in connection.execute(
            "SELECT detail.detail_ref,detail.session_id,detail.thread_id,detail.assembly_id,detail.relative_path,"
            "detail.source_revision,detail.content_hash,detail.content_length,detail.availability,detail.required "
            "FROM context_plan_details detail" + selection,
        ):
            ref = detail_ref_from_key(key)
            ref.require_owner(session_id, thread_id, assembly_id)
            require_historical_scope(connection, session_id, thread_id)
            if relative_path != detail_relative_path(ref).as_posix():
                raise ValueError("source-mismatch: 冻结 detail locator 不属于精确历史 owner")
            available = availability == "available"
            decision = check_resource_target(
                replace(source, available=available, required_for_context=available or bool(required),
                        revision=revision, content_hash=digest, content_length=length),
                target, choice=choices.get(source.resource_uri),
            )
            if decision.available and decision.action != "copy_snapshot":
                raise ValueError("detail owner 只支持冻结快照导入")
            if decision.available:
                path = native_io_path(captured_node / detail_relative_path(ref))
                if path.is_symlink() or not path.is_file():
                    raise FileNotFoundError(f"context_required_resource_unavailable: 冻结 detail 正文缺失: {ref}")

    def register_context_plan_details(self, details: Sequence[DetailRecord]) -> None:
        """同一 owner 的正文 manifest 共用一次初始化和发布事务。"""
        if not details:
            return
        detail = details[0]
        if not isinstance(detail, DetailRecord):
            raise TypeError("detail registry 只接受完整 DetailRecord")
        ref = detail.detail_ref
        with self._storage.write_connection(ref.session_id, ref.thread_id, detail.checkpoint_ns) as connection:
            connection.execute("BEGIN IMMEDIATE")
            for record in details:
                self._register_context_plan_detail(
                    connection, record, session_id=ref.session_id,
                    thread_id=ref.thread_id, checkpoint_ns=detail.checkpoint_ns,
                )
            connection.commit()

    def _register_context_plan_detail(
        self, connection: sqlite3.Connection, detail: DetailRecord, *,
        session_id: str, thread_id: str, checkpoint_ns: str,
    ) -> None:
        """唯一 manifest writer；不初始化、不另开 connection、不提交事务。"""
        if not connection.in_transaction:
            raise RuntimeError("detail manifest 登记需要调用方的活动事务")
        self._storage._require_current_rollout_format(connection)
        if not isinstance(detail, DetailRecord):
            raise TypeError("detail registry 只接受完整 DetailRecord")
        ref = detail.detail_ref
        ref.require_owner(session_id, thread_id)
        if detail.checkpoint_ns != checkpoint_ns:
            raise ValueError("source-mismatch: detail manifest namespace 不一致")
        key = detail_ref_key(ref)
        # 使用正文唯一 path owner 校验既存路径；尚未发布的父目录可不存在。
        DetailFiles(self._storage._path_resolver).path(
            ref, creation_record=(
                target.creation_record if (target := self._storage.fork_paths.prepared_target(ref.session_id)) is not None else None
            ),
        )
        values = (
            key, ref.session_id, ref.thread_id, detail.checkpoint_ns, ref.assembly_id, ref.detail_id,
            detail.detail_kind, detail.retention_class, detail.visibility,
            detail.relative_path, detail.content_hash, detail.source_revision,
            detail.length, detail.protection,
            detail.availability, int(detail.required), int(detail.sensitive),
            detail.status, datetime.now(UTC).isoformat(), detail.expires_at,
        )
        existing = connection.execute(
            f"SELECT {','.join(_COLUMNS)} FROM context_plan_details WHERE detail_ref = ?",
            (key,),
        ).fetchone()
        if existing is not None:
            _detail_record(tuple(existing))
            # created_at 属于首次 registry 提交；其余 manifest 均不可覆盖。
            if tuple(existing[:18]) != values[:18] or tuple(existing[19:]) != values[19:]:
                raise ValueError("source-mismatch: detail_ref 已存在但 manifest 冲突")
            return
        result = connection.execute(
            f"INSERT INTO context_plan_details ({','.join(_COLUMNS)}) "
            f"VALUES ({','.join('?' for _ in _COLUMNS)})", values,
        )
        if result.rowcount != 1:
            raise RuntimeError("context detail manifest 未写入")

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
