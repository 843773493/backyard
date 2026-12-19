"""Adapter 读取与登记冻结的 activation lineage 正文。"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from typing import cast

from app.domain.itemized.identity.detail_ref import DetailRef
from app.services.infrastructure.rollout_context.activation.common import (
    LineageIndex,
    index_lineage_manifest,
)
from app.services.infrastructure.rollout_context.assembly.detail_identity import (
    detail_ref_key,
)
from app.services.infrastructure.rollout_context.assembly.detail_registry import (
    _COLUMNS,
    _detail_record,
)
from app.services.infrastructure.rollout_context.runtime.detail_manifest import (
    DetailUnavailableError,
)
from app.services.infrastructure.rollout_context.runtime.detail_payload import (
    parse_detail_payload,
)
from app.services.infrastructure.rollout_context.runtime.detail_store import (
    ContextPlanDetailStore,
    read_detail_payload,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutReadSnapshot,
)

LINEAGE_DETAIL_KIND = "resource_activation_lineage"
LINEAGE_RETENTION_CLASS = "resource_activation_provenance"


def _lineage_payload(value: Mapping[str, object], detail_kind: str) -> tuple[Mapping[str, object], str]:
    if detail_kind != LINEAGE_DETAIL_KIND:
        raise RuntimeError("source-mismatch: lineage detail kind 不属于 activation provenance")
    body = value.get("detail")
    if not isinstance(body, Mapping):
        raise TypeError("source-mismatch: lineage detail 正文不是 object")
    # detail parser 已核验实际正文摘要；随正文交给 catalog 比对，不再重复编码、哈希。
    return body, cast(str, value["detail_content_hash"])


def read_captured_lineage_manifest(
    connection: sqlite3.Connection, detail_ref: DetailRef,
) -> tuple[Mapping[str, object], str]:
    """只读 caller 捕获的 catalog 和正文，不经运行时路径解析器回读 live。"""
    require_historical_scope(connection, detail_ref.session_id, detail_ref.thread_id)
    row = connection.execute(
        f"SELECT {','.join(_COLUMNS)} FROM context_plan_details WHERE detail_ref=?",
        (detail_ref_key(detail_ref),),
    ).fetchone()
    if row is None:
        raise KeyError(f"detail-unavailable: captured lineage manifest 不存在: {detail_ref}")
    record = _detail_record(tuple(row))
    value, parsed = parse_detail_payload(
        read_detail_payload(connection, detail_ref), detail_ref=detail_ref, committed_hash=record.content_hash,
    )
    if parsed != record:
        raise DetailUnavailableError(f"source-mismatch: captured lineage manifest/hash 不一致: {detail_ref}")
    return _lineage_payload(value, record.detail_kind)


class ActivationLineageBodyStore:
    """以精确 detail 保存/读取 activation lineage manifest 的唯一适配。"""

    def __init__(self, storage, detail_store: ContextPlanDetailStore) -> None:
        self._storage = storage
        self._detail_store = detail_store

    def write_lineage_manifest(
        self,
        *,
        owner_session_id: str,
        owner_thread_id: str,
        activation_snapshot_id: str,
        checkpoint_ns: str,
        manifest: Mapping[str, object],
    ) -> DetailRef:
        if not isinstance(manifest, Mapping):
            raise TypeError("lineage manifest 必须是 mapping")
        prepared = self._detail_store.prepare(
            session_id=owner_session_id,
            thread_id=owner_thread_id,
            assembly_id=activation_snapshot_id,
            detail_kind=LINEAGE_DETAIL_KIND,
            retention_class=LINEAGE_RETENTION_CLASS,
            visibility="internal",
            detail=dict(manifest),
            required=True,
            sensitive=True,
            checkpoint_ns=checkpoint_ns,
        )
        self._storage.assemblies.register_context_plan_details((prepared,))
        return prepared.record.detail_ref

    def read_lineage_manifest(
        self,
        *,
        detail_ref: DetailRef,
        checkpoint_ns: str,
        storage_owner: tuple[str, str],
        snapshot: RolloutReadSnapshot | None = None,
    ) -> tuple[Mapping[str, object], str]:
        record = self._storage.assemblies.get_context_plan_detail(
            storage_owner[0],
            storage_owner[1],
            detail_ref=detail_ref,
            checkpoint_ns=checkpoint_ns,
            snapshot=snapshot,
        )
        if record.detail_kind != LINEAGE_DETAIL_KIND:
            raise RuntimeError("source-mismatch: lineage detail kind 不属于 activation provenance")
        payload = self._detail_store.read(
            session_id=storage_owner[0],
            thread_id=storage_owner[1],
            record=record,
            include_sensitive=True,
            snapshot=snapshot,
        )
        return _lineage_payload(payload, record.detail_kind)

    def read_indexed_lineage(
        self, *, detail_ref: DetailRef, checkpoint_ns: str, storage_owner: tuple[str, str],
        snapshot: RolloutReadSnapshot | None = None,
    ) -> tuple[LineageIndex, str]:
        return index_lineage_manifest(*self.read_lineage_manifest(
            detail_ref=detail_ref, checkpoint_ns=checkpoint_ns, storage_owner=storage_owner, snapshot=snapshot,
        ))


__all__ = [
    "LINEAGE_DETAIL_KIND",
    "LINEAGE_RETENTION_CLASS",
    "ActivationLineageBodyStore",
]
