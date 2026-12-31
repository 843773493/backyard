"""ResourceActivation 资源载荷的敏感 detail body owner。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from contextlib import nullcontext
from functools import lru_cache
from typing import TYPE_CHECKING

from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.resource_activation import (
    FrozenResourceBody,
    ResourceActivationSnapshotRef,
    ResourceProvenanceRef,
)
from app.services.infrastructure.rollout_context.activation.common import (
    HASH_MISMATCH_CODE,
    ResourceActivationStoreError,
)
from app.services.infrastructure.rollout_context.activation.lineage import (
    ActivationLineageBodyStore,
)
from app.services.infrastructure.rollout_context.activation.reads import (
    binding_assembly_id,
    require_activation_read_schema,
)
from app.services.infrastructure.rollout_context.assembly.detail_identity import (
    detail_ref_key,
)
from app.services.infrastructure.rollout_context.runtime.detail_manifest import (
    RESOURCE_BODY_OWNER,
    DetailRecord,
    DetailUnavailableError,
    resource_body_detail_id,
)
from app.services.infrastructure.rollout_context.runtime.detail_store import (
    ContextPlanDetailStore,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
    RolloutReadSnapshot,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.assembly.reader import (
        AppliedSourceVersion,
    )
    from app.services.infrastructure.rollout_context.store import (
        RolloutContextStore,
    )

PAYLOAD_DETAIL_KIND = "resource_activation_payload"
PAYLOAD_RETENTION_CLASS = "resource_activation_payload"
BODY_UNAVAILABLE_CODE = "resource-activation-body-unavailable"


class MissingActivationBody(ResourceActivationStoreError):
    """冻结引用及其 owner 有效，但该版本的正文记录已丢失。"""


@lru_cache(maxsize=512)
def _body_identity(session_id: str, thread_id: str, namespace: str, revision: str) -> tuple[DetailRef, str]:
    # 只缓存固定大小的内容寻址键。当前存储是否仍有这份正文，每次必须重新确认。
    ref = DetailRef(session_id, thread_id, RESOURCE_BODY_OWNER, resource_body_detail_id(namespace, revision))
    return ref, detail_ref_key(ref)


class ResourceActivationBodyStore:
    """只管理 payload 正文；resource/ordinal/ref 关联仍由 activation catalog 持有。"""

    def __init__(
        self, storage: RolloutContextStore, detail_store: ContextPlanDetailStore
    ) -> None:
        self._storage = storage
        self._detail_store = detail_store

    def write_resource_bodies(
        self,
        *,
        owner_session_id: str,
        owner_thread_id: str,
        payloads: Sequence[FrozenResourceBody],
        checkpoint_ns: str,
    ) -> tuple[tuple[DetailRef, str, int], ...]:
        """按当前 Thread、namespace 和正文摘要共享冻结正文。"""
        if not payloads:
            return ()
        # 共享正文按内容寻址。直接批查当前 catalog，避免回收后沿用旧的内存引用。
        owner = owner_session_id, owner_thread_id
        bodies = []
        unique = {}
        for payload in payloads:
            ref, key = _body_identity(*owner, checkpoint_ns, payload.revision)
            body = ref, payload.revision, payload.length
            bodies.append(body)
            unique[key] = body, payload.value
        try:
            with self._storage.storage.read_connection(*owner, checkpoint_ns) as connection:
                existing = connection.execute(
                    # 按本轮发布键逐个主键定位。IN 子查询会让 SQLite 从 owner 索引扫描所有旧请求正文。
                    "SELECT detail_ref,source_revision,content_length FROM json_each(?) requested "
                    "CROSS JOIN context_plan_details ON detail_ref=requested.value WHERE session_id=? AND thread_id=? "
                    "AND checkpoint_ns=? AND status='available' AND availability='available' AND typeof(payload)='blob'",
                    (json.dumps(list(unique)), *owner, checkpoint_ns),
                ).fetchall()
        except RolloutNotMaterializedError:
            existing = ()
        for key, revision, length in existing:
            body, _ = unique.pop(key)
            if body[1:] != (revision, length):
                raise ResourceActivationStoreError(HASH_MISMATCH_CODE, "共享资源正文与已登记 manifest 不一致")
        prepared = []
        for body, payload in unique.values():
            item = self._detail_store.prepare(
                session_id=owner_session_id, thread_id=owner_thread_id, assembly_id=RESOURCE_BODY_OWNER,
                detail_kind=PAYLOAD_DETAIL_KIND, retention_class=PAYLOAD_RETENTION_CLASS, visibility="internal",
                detail=payload, required=True, sensitive=True, checkpoint_ns=checkpoint_ns,
            )
            if (item.record.detail_ref, item.record.source_revision, item.record.length) != body:
                raise ResourceActivationStoreError(HASH_MISMATCH_CODE, "资源正文在冻结期间发生变化")
            prepared.append(item)
        if prepared:
            self._storage.assemblies.register_context_plan_details(prepared)
        return tuple(bodies)

    def read_applied_sources(
        self, session_id: str, thread_id: str, *, checkpoint_ns: str, source_id: str,
        source_kind: str, assembly_id: str | None, inherited_only: bool, include_history: bool,
        visible_refs: frozenset[tuple[str, str]] | None = None,
    ) -> tuple[tuple[AppliedSourceVersion, object], ...]:
        """版本与正文同一快照读取，不恢复完整请求、资源目录或后继版本。"""
        with self._storage.assemblies.open_source_cut(
            session_id, thread_id, checkpoint_ns=checkpoint_ns, assembly_id=assembly_id,
        ) as cut:
            if cut is None:
                return ()
            current, cut_id = cut
            versions = self._storage.assemblies.applied_source_versions(
                current.connection, (current.session_id, current.thread_id), assembly_id=cut_id,
                source_id=source_id, source_kind=source_kind,
                inherited_by=(session_id, thread_id) if inherited_only else None, include_history=include_history,
            )
            if visible_refs is not None:
                versions = tuple(v for v in versions if (v.contribution_id, v.revision) in visible_refs)
                # Rewind 可回到尚未派发的检查点；此时按原重建合同安装当前获准来源。
                if versions and not self._storage.executions.has_confirmed_dispatch(
                    current.connection, assembly_id=cut_id, session_id=versions[0].session_id,
                    thread_id=versions[0].thread_id,
                ):
                    return ()
            return self.read_versions(
                current.connection, (current.session_id, current.thread_id), checkpoint_ns, source_id, cut_id,
                versions, history=include_history,
            )

    def read_versions(
        self, connection: sqlite3.Connection, scope: tuple[str, str], checkpoint_ns: str,
        source_id: str, cut_id: str, versions: tuple[AppliedSourceVersion, ...], *, history: bool,
    ) -> tuple[tuple[AppliedSourceVersion, object], ...]:
        """沿采用位置读取原版本，在摘要写事务中复用同一连接。"""
        if not versions:
            return ()
        if not history:
            return tuple((v, self._read_version(connection, scope, checkpoint_ns, source_id, v)) for v in versions)
        if not self._storage.executions.has_confirmed_dispatch(
            connection, assembly_id=cut_id, session_id=versions[0].session_id, thread_id=versions[0].thread_id,
        ):
            raise RuntimeError("source-cut-frontier-conflict: 历史来源缺少原请求接收回执")
        # 同一来源可跨越多段冻结历史。按原采用锚点找归属，不从派生 Thread 猜测正文所有者。
        anchors = {v.after_item_id for v in versions if v.after_item_id is not None}
        local = {key: (session, thread) for key, session, thread in connection.execute(
            "SELECT item_id,execution.session_id,execution.thread_id FROM item_catalog item "
            "LEFT JOIN executions execution USING(execution_id) WHERE item_id IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted(anchors)),),
        )}
        payloads = {}

        def read_owned(
            reader: sqlite3.Connection, owner: tuple[str, str],
            owners: dict[str | None, tuple[str | None, str | None]],
        ) -> None:
            for version in versions:
                if version.after_item_id not in owners:
                    continue
                session, thread = owners[version.after_item_id]
                origin = version._replace(session_id=session, thread_id=thread) if thread else version
                payloads[version] = self._read_version(reader, owner, checkpoint_ns, source_id, origin)

        local[None] = (None, None)
        read_owned(connection, scope, local)
        missing = anchors.difference(local)
        if missing:
            for segment in self._storage.storage.fork_history_segments(*scope):
                with self._storage.storage.open_frozen_fork_snapshot(scope[0], segment) as (frozen, _):
                    owners = {key: (session, thread) for key, session, thread
                              in self._storage.storage.shared_fork_members(frozen, segment, missing)}
                    read_owned(frozen.connection, (frozen.session_id, frozen.thread_id), owners)
                    missing.difference_update(owners)
                if not missing:
                    break
            if missing:
                raise RuntimeError("source-cut-frontier-conflict: 继承的来源位置不在冻结历史中")
        return tuple((version, payloads[version]) for version in versions)

    def _read_version(
        self, connection: sqlite3.Connection, scope: tuple[str, str], checkpoint_ns: str,
        source_id: str, version: AppliedSourceVersion,
    ) -> object:
        owner_session, owner_thread, revision = version.session_id, version.thread_id, version.rendered_revision or version.revision
        ref = DetailRef(owner_session, owner_thread, RESOURCE_BODY_OWNER,
                        resource_body_detail_id(checkpoint_ns, revision))
        try:
            record = self._storage.assemblies.get_context_plan_detail(
                *scope, detail_ref=ref, checkpoint_ns=checkpoint_ns, connection=connection,
            )
        except KeyError as error:
            raise MissingActivationBody(BODY_UNAVAILABLE_CODE, f"切点资源正文缺失: {source_id}") from error
        if (record.detail_kind != PAYLOAD_DETAIL_KIND or record.retention_class != PAYLOAD_RETENTION_CLASS
                or not record.sensitive or not record.required or record.source_revision != revision):
            raise ResourceActivationStoreError(HASH_MISMATCH_CODE, f"切点资源引用不一致: {source_id}")
        value = self._detail_store.read(
            session_id=scope[0], thread_id=scope[1], record=record, include_sensitive=True,
            connection=connection,
        )
        if value["detail_content_hash"] != revision:
            raise ResourceActivationStoreError(HASH_MISMATCH_CODE, f"切点资源正文不一致: {source_id}")
        return value["detail"]

    def read_payload(
        self,
        *,
        snapshot: ResourceActivationSnapshotRef,
        binding: ResourceProvenanceRef,
        storage_owner: tuple[str, str],
        checkpoint_ns: str = "",
        read_snapshot: RolloutReadSnapshot | None = None,
    ) -> object:
        """按 catalog 恢复出的 snapshot binding 校验并读取 payload。"""

        lineage_body = ActivationLineageBodyStore(self._storage, self._detail_store)
        # binding、重试 lineage、manifest 与正文共用当前读取快照，避免各层重开连接。
        with (
            self._storage.storage.open_read_snapshot(*storage_owner, checkpoint_ns)
            if read_snapshot is None else nullcontext(read_snapshot)
        ) as current, self._storage.storage.read_connection(
            *storage_owner, checkpoint_ns, snapshot=current,
        ) as connection:
            require_activation_read_schema(current)
            expected_assembly_id = binding_assembly_id(
                connection, snapshot, binding, storage_owner=storage_owner, checkpoint_ns=checkpoint_ns,
                read_lineage=lambda ref: lineage_body.read_indexed_lineage(
                    detail_ref=ref, checkpoint_ns=checkpoint_ns, storage_owner=storage_owner,
                    snapshot=current,
                ),
            )
            detail_ref = binding.detail_ref
            if detail_ref is None:
                raise ResourceActivationStoreError(
                    HASH_MISMATCH_CODE,
                    f"resource 没有 payload detail_ref: {binding.resource_id}",
                )
            detail_ref.require_owner(
                snapshot.owner_session_id,
                snapshot.owner_thread_id,
                expected_assembly_id,
            )
            if binding.content_hash is None:
                raise ResourceActivationStoreError(
                    BODY_UNAVAILABLE_CODE,
                    f"resource payload 没有可校验的 canonical content hash: {binding.resource_id}",
                )
            try:
                record = self._storage.assemblies.get_context_plan_detail(
                    storage_owner[0],
                    storage_owner[1],
                    detail_ref=detail_ref,
                    checkpoint_ns=checkpoint_ns,
                    snapshot=current,
                )
            except KeyError as error:
                raise MissingActivationBody(
                    BODY_UNAVAILABLE_CODE, f"敏感 activation payload 正文缺失: {binding.resource_id}",
                ) from error
            try:
                self._validate_record(
                    record,
                    detail_ref=detail_ref,
                    owner_session_id=snapshot.owner_session_id,
                    owner_thread_id=snapshot.owner_thread_id,
                    activation_snapshot_id=expected_assembly_id,
                    content_hash=binding.content_hash,
                    content_length=binding.content_length,
                    resource_id=binding.resource_id,
                    activation_ordinal=binding.activation_ordinal,
                )
                value = self._detail_store.read(
                    session_id=storage_owner[0],
                    thread_id=storage_owner[1],
                    record=record,
                    include_sensitive=True,
                    snapshot=current,
                )
            except DetailUnavailableError as error:
                raise ResourceActivationStoreError(
                    BODY_UNAVAILABLE_CODE,
                    f"敏感 activation payload 正文不可用: {binding.resource_id}",
                ) from error

            # detail parser 已逐字节核验正文摘要、长度及 envelope 与 SQL manifest；
            # 长度已与 binding 对齐，直接比对已验证摘要，避免再次编码同一正文。
            if value["detail_content_hash"] != binding.content_hash:
                raise ResourceActivationStoreError(
                    HASH_MISMATCH_CODE,
                    "activation payload hash/length 与 catalog binding 不一致: "
                    f"{binding.resource_id}#{binding.activation_ordinal}",
                )
            return value["detail"]

    @staticmethod
    def _validate_record(
        record: DetailRecord,
        *,
        detail_ref: DetailRef,
        owner_session_id: str,
        owner_thread_id: str,
        activation_snapshot_id: str,
        content_hash: str,
        content_length: int,
        resource_id: str,
        activation_ordinal: int,
    ) -> None:
        detail_ref.require_owner(
            owner_session_id, owner_thread_id, activation_snapshot_id
        )
        if record.detail_ref != detail_ref:
            raise ResourceActivationStoreError(
                HASH_MISMATCH_CODE,
                f"payload detail ref 与 binding 不一致: {resource_id}#{activation_ordinal}",
            )
        if record.status != "available" or record.availability != "available":
            raise ResourceActivationStoreError(
                BODY_UNAVAILABLE_CODE,
                f"activation payload detail 已不可用: {resource_id}#{activation_ordinal}",
            )
        if (
            record.session_id != owner_session_id
            or record.thread_id != owner_thread_id
            or record.assembly_id != activation_snapshot_id
            or record.detail_kind != PAYLOAD_DETAIL_KIND
            or record.retention_class != PAYLOAD_RETENTION_CLASS
            or record.required is not True
            or record.sensitive is not True
            or record.source_revision != content_hash
            or record.length != content_length
        ):
            raise ResourceActivationStoreError(
                HASH_MISMATCH_CODE,
                "payload detail owner/hash/length manifest 与 catalog binding 不一致: "
                f"{resource_id}#{activation_ordinal}",
            )


__all__ = [
    "BODY_UNAVAILABLE_CODE",
    "PAYLOAD_DETAIL_KIND",
    "PAYLOAD_RETENTION_CLASS",
    "ResourceActivationBodyStore",
]
