"""activation snapshot 的唯一 SQLite writer/catalog owner（9.2）。

只接受 domain 已冻结的 :class:`ResourceActivationSnapshotRef`；正文与 source
lineage manifest 不进 SQLite，由受保护 detail/snapshot body store 持有。正常
runtime 只打开当前 activation schema，否则 fail closed。

组合而非继承：本类包装既有 ``RolloutContextStore`` 的连接、锁、路径与 v2 校验，
不成为第二个 ContextStore owner；只读恢复路径在 ``resource_activation_reads``。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from functools import lru_cache

from app.core.sqlite_state import utc_now_text as _now
from app.domain.itemized.hashing import canonical_json_bytes
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.resource_activation import (
    ResourceActivationSnapshotRef,
)
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    check_resource_target,
)
from app.services.infrastructure.resource_platform.virtual_resources.values import (
    ResourceTargetAction,
    ResourceTargetContext,
    ResourceTargetFacts,
)
from app.services.infrastructure.rollout_context.activation.common import (
    ASSEMBLY_BINDING_COLUMNS,
    BINDING_COLUMNS,
    HASH_MISMATCH_CODE,
    LINEAGE_MANIFEST_SCHEMA,
    SCHEMA_CONFLICT_CODE,
    SCHEMA_INVALID_CODE,
    SCHEMA_UNAVAILABLE_CODE,
    SNAPSHOT_COLUMNS,
    SNAPSHOT_CONFLICT_CODE,
    SNAPSHOT_FACT_COLUMNS,
    LineageIndex,
    ResourceActivationLineageBodyStore,
    ResourceActivationStoreError,
    _detail_ref_from_key,
    _detail_ref_key,
    index_lineage_manifest,
    lineage_manifest,
    lineage_manifest_digest,
)
from app.services.infrastructure.rollout_context.activation.lineage import (
    LINEAGE_DETAIL_KIND,
    read_captured_lineage_manifest,
)
from app.services.infrastructure.rollout_context.activation.reads import (
    ResourceActivationReadMixin,
    binding_assembly_id,
    require_activation_read_schema,
)
from app.services.infrastructure.rollout_context.activation.schema import (
    require_resource_activation_schema,
)
from app.services.infrastructure.rollout_context.runtime.detail_manifest import (
    RESOURCE_BODY_OWNER,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_text,
)


class ResourceActivationStore(ResourceActivationReadMixin):
    """activation snapshot catalog / resource binding manifest / assembly binding。"""

    def check_fork_target_resources(
        self, connection: sqlite3.Connection, source: ResourceTargetFacts, target: ResourceTargetContext,
        *, choices: Mapping[str, ResourceTargetAction], selected_only: bool,
    ) -> None:
        """技能等资源只导入历史 activation backing，不激活当前 registry 的新修订。"""
        selection = (
            " JOIN fork_selected_activations selected ON selected.session_id=snapshot.session_id "
            "AND selected.thread_id=snapshot.thread_id AND selected.activation_snapshot_id=snapshot.activation_snapshot_id"
            if selected_only else ""
        )
        storage_owner = connection.execute(
            "SELECT session_id,thread_id FROM database_meta WHERE singleton_id=1",
        ).fetchone()
        if storage_owner != (source.owner_session_id, source.owner_thread_id):
            raise ValueError("source-mismatch: captured activation catalog 不属于 source 存储 owner")
        require_resource_activation_schema(connection)

        # captured catalog 与正文在本次校验中已冻结；父、当前及重试来源清单最多保留三份，
        # 避免每个 binding 重读整份清单。结果仅活到本次调用结束，下次仍重新读取并验摘要。
        @lru_cache(maxsize=3)
        def read_lineage(ref: DetailRef) -> tuple[LineageIndex, str]:
            return index_lineage_manifest(*read_captured_lineage_manifest(connection, ref))

        for session_id, thread_id, snapshot_id in connection.execute(
            "SELECT snapshot.session_id,snapshot.thread_id,snapshot.activation_snapshot_id "
            "FROM resource_activation_snapshots snapshot" + selection + " WHERE snapshot.payload_retired=0",
        ):
            snapshot = self._build_snapshot(
                self._read_raw_snapshot(
                    connection, session_id=session_id, thread_id=thread_id,
                    activation_snapshot_id=snapshot_id,
                ), read_lineage=read_lineage,
            )
            # 按恢复 snapshot 的 binding 顺序批量读取正文 manifest；缺失行仍参与逐项校验。
            bodies = connection.execute(
                "SELECT detail.source_revision,detail.content_length,detail.availability,detail.required,detail.checkpoint_ns "
                "FROM resource_activation_bindings binding LEFT JOIN context_plan_details detail USING(detail_ref) "
                "WHERE binding.session_id=? AND binding.thread_id=? AND binding.activation_snapshot_id=? "
                "ORDER BY binding.activation_ordinal",
                (session_id, thread_id, snapshot_id),
            )
            for binding, body in zip(snapshot.bindings, bodies, strict=True):
                available = binding.availability == "available"
                if available:
                    if binding.detail_ref is None:
                        raise ValueError("resource-activation-unavailable: 冻结资源正文缺少 typed detail")
                    if body[:-1] != (binding.content_hash, binding.content_length, "available", 1):
                        raise ValueError("source-mismatch: activation 正文与冻结 detail manifest 不一致")
                    assembly_id = binding_assembly_id(
                        connection, snapshot, binding, storage_owner=storage_owner,
                        checkpoint_ns=body[-1], read_lineage=read_lineage,
                    )
                    binding.detail_ref.require_owner(session_id, thread_id, assembly_id)
                resource_uri = source.resource_uri if binding.display_uri is None else binding.display_uri
                decision = check_resource_target(
                    replace(source, resource_uri=resource_uri, available=available, required_for_context=available,
                            revision=binding.revision, content_hash=binding.content_hash,
                            content_length=binding.content_length),
                    target, choice=choices.get(resource_uri),
                )
                if decision.available and decision.action != "copy_snapshot":
                    raise ValueError("activation owner 只支持冻结快照导入")

    def __init__(
        self, storage, lineage_body: ResourceActivationLineageBodyStore
    ) -> None:
        self._storage = storage
        self._lineage_body = lineage_body

    # ---- schema 生命周期 -------------------------------------------------

    def require_schema(self, connection: sqlite3.Connection) -> None:
        """当前 schema 是唯一读写入口；缺失/旧 marker 不会隐式修复。"""

        require_resource_activation_schema(connection)

    # ---- 写入 -----------------------------------------------------------

    def prepare_lineage(
        self,
        snapshot: ResourceActivationSnapshotRef,
        *,
        checkpoint_ns: str = "",
    ) -> tuple[DetailRef, bool]:
        """取得 lineage 正文引用及该快照是否已发布。

        正文是内容寻址的不可变文件；catalog 事务失败不会提交半绑定。parent 由独立冻结入口先提交。
        """

        session_id, thread_id = snapshot.owner_session_id, snapshot.owner_thread_id
        with self._storage.storage._lock(
            thread_id, checkpoint_ns, session_id=session_id,
        ), self._storage.storage._connect(
            thread_id, checkpoint_ns, session_id=session_id, read_only=True,
        ) as connection:
            self._storage.storage._require_current_rollout_format(connection)
            self.require_schema(connection)
            existing = self._registered_lineage(connection, snapshot, checkpoint_ns)
            if existing is not None:
                return existing
        return self._write_lineage(snapshot, checkpoint_ns), False

    def _registered_lineage(
        self, connection: sqlite3.Connection, snapshot: ResourceActivationSnapshotRef, checkpoint_ns: str,
    ) -> tuple[DetailRef, bool] | None:
        session_id, thread_id = snapshot.owner_session_id, snapshot.owner_thread_id
        self._require_execution(connection, snapshot)
        existing = self._select_existing(
            connection, session_id=session_id, thread_id=thread_id,
            activation_snapshot_id=snapshot.activation_snapshot_id,
        )
        if existing is not None:
            return self._reuse_existing(
                existing, snapshot=snapshot, digest=lineage_manifest_digest(snapshot),
            ), True
        # 同一 Thread 连续激活可共用原样相同的来源清单。只查最近一次，避免搜索历史。
        previous = connection.execute(
            "SELECT detail.detail_ref, facts.lineage_manifest_digest "
            "FROM resource_activation_snapshots snapshot "
            "JOIN resource_activation_snapshot_facts facts USING(facts_id) "
            "JOIN context_plan_details detail ON detail.detail_ref=snapshot.lineage_detail_ref "
            "WHERE snapshot.rowid=(SELECT rowid "
            "FROM resource_activation_snapshots ORDER BY rowid DESC LIMIT 1) "
            "AND snapshot.session_id=? AND snapshot.thread_id=? AND snapshot.payload_retired=0 "
            "AND detail.checkpoint_ns=? AND detail.detail_kind=? "
            "AND detail.source_revision=facts.lineage_manifest_digest AND detail.status='available'",
            (session_id, thread_id, checkpoint_ns, LINEAGE_DETAIL_KIND),
        ).fetchone()
        if previous is not None and previous[1] == lineage_manifest_digest(snapshot):
            return _detail_ref_from_key(previous[0], field="lineage_detail_ref"), False
        return None

    def _write_lineage(self, snapshot: ResourceActivationSnapshotRef, checkpoint_ns: str) -> DetailRef:
        body_ref = self._lineage_body.write_lineage_manifest(
            owner_session_id=snapshot.owner_session_id,
            owner_thread_id=snapshot.owner_thread_id,
            activation_snapshot_id=snapshot.activation_snapshot_id,
            checkpoint_ns=checkpoint_ns,
            manifest=lineage_manifest(snapshot),
        )
        if (body_ref.session_id, body_ref.thread_id) != (
            snapshot.owner_session_id,
            snapshot.owner_thread_id,
        ):
            raise ResourceActivationStoreError(
                HASH_MISMATCH_CODE,
                "lineage detail ref 与 snapshot owner session 不一致",
            )
        return body_ref

    def persist_snapshot(
        self,
        connection: sqlite3.Connection,
        snapshot: ResourceActivationSnapshotRef,
        *,
        lineage_detail_ref: DetailRef,
    ) -> None:
        """在既有 catalog 事务内写入 snapshot + binding 行（不提交）。

        调用方持有 rollout owner 写锁与 ``BEGIN IMMEDIATE`` 事务；本方法先核对
        已持久化的 execution parent，再写自身，保证真实 owner 与 FK。已提交的同 identity 快照按 hash
        幂等复用，不覆盖任何已冻结事实。
        """

        if not connection.in_transaction:
            raise ResourceActivationStoreError(
                SCHEMA_INVALID_CODE,
                "persist_snapshot 必须在既有事务内执行",
            )
        if not isinstance(lineage_detail_ref, DetailRef):
            raise ResourceActivationStoreError(
                SCHEMA_INVALID_CODE,
                "lineage_detail_ref 必须是 typed DetailRef",
            )
        lineage_detail_ref.require_owner(snapshot.owner_session_id, snapshot.owner_thread_id)
        self._require_execution(connection, snapshot)
        if snapshot.parent is not None:
            parent_row = self._select_existing(
                connection,
                session_id=snapshot.owner_session_id,
                thread_id=snapshot.owner_thread_id,
                activation_snapshot_id=snapshot.parent.activation_snapshot_id,
            )
            if parent_row is None:
                raise ResourceActivationStoreError(
                    SNAPSHOT_CONFLICT_CODE, "model_call 的 execution parent 尚未冻结"
                )
            self._reuse_existing(
                parent_row,
                snapshot=snapshot.parent,
                digest=lineage_manifest_digest(snapshot.parent),
            )
        digest = lineage_manifest_digest(snapshot)
        existing = self._select_existing(
            connection,
            session_id=snapshot.owner_session_id,
            thread_id=snapshot.owner_thread_id,
            activation_snapshot_id=snapshot.activation_snapshot_id,
        )
        if existing is not None:
            self._reuse_existing(existing, snapshot=snapshot, digest=digest)
            return
        lineage_key = _detail_ref_key(lineage_detail_ref, field="lineage_detail_ref")
        if lineage_detail_ref.assembly_id != snapshot.activation_snapshot_id and connection.execute(
            "SELECT 1 FROM context_plan_details WHERE detail_ref=? AND detail_kind=? "
            "AND source_revision=? AND status='available'",
            (lineage_key, LINEAGE_DETAIL_KIND, digest),
        ).fetchone() is None:
            raise ResourceActivationStoreError(
                HASH_MISMATCH_CODE, "共享的 activation lineage 已失效或摘要不一致",
            )
        timestamp = _now()
        facts = (
            snapshot.activation_policy_revision,
            snapshot.activation_policy_hash,
            canonical_json_bytes(snapshot.activation_policy.to_dict()).decode("utf-8"),
            snapshot.registry_generation,
            snapshot.bindings_hash,
            snapshot.activation_provenance_hash,
            len(snapshot.bindings),
            digest,
        )
        fact_columns = ",".join(SNAPSHOT_FACT_COLUMNS)
        fact_values = ",".join("?" for _ in SNAPSHOT_FACT_COLUMNS)
        connection.execute(
            f"INSERT INTO resource_activation_snapshot_facts({fact_columns}) VALUES ({fact_values}) "
            "ON CONFLICT DO NOTHING", facts,
        )
        facts_id, = connection.execute(
            f"SELECT facts_id FROM resource_activation_snapshot_facts WHERE ({fact_columns})=({fact_values})",
            facts,
        ).fetchone()
        connection.execute(
            "INSERT INTO resource_activation_snapshots(session_id,thread_id,activation_snapshot_id,snapshot_kind,"
            "parent_execution_snapshot_id,execution_id,turn_id,model_call_id,captured_at,lineage_detail_ref,created_at,facts_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                snapshot.owner_session_id,
                snapshot.owner_thread_id,
                snapshot.activation_snapshot_id,
                snapshot.snapshot_kind,
                snapshot.parent_execution_snapshot_id,
                snapshot.execution_id,
                snapshot.turn_id,
                snapshot.model_call_id,
                snapshot.captured_at,
                lineage_key,
                timestamp,
                facts_id,
            ),
        )
        connection.executemany(
            "INSERT INTO resource_activation_bindings "
            f"({','.join(BINDING_COLUMNS)}) VALUES ({','.join('?' for _ in BINDING_COLUMNS)})",
            self._binding_rows(snapshot),
        )
        if connection.execute(
            "SELECT 1 FROM resource_activation_bindings binding "
            "LEFT JOIN context_plan_details detail USING(detail_ref) "
            "WHERE binding.session_id=? AND binding.thread_id=? AND binding.activation_snapshot_id=? "
            "AND json_extract(binding.detail_ref,'$.assembly_id')=? "
            "AND (detail.status IS NOT 'available' OR detail.source_revision IS NOT binding.content_hash "
            "OR detail.content_length IS NOT binding.content_length OR typeof(detail.payload)<>'blob' "
            "OR detail.session_id<>binding.session_id OR detail.thread_id<>binding.thread_id "
            "OR detail.checkpoint_ns IS NOT (SELECT checkpoint_ns FROM context_plan_details WHERE detail_ref=?) "
            "OR detail.detail_kind<>'resource_activation_payload' "
            "OR detail.protection<>'protected' OR detail.required<>1 OR detail.sensitive<>1) LIMIT 1",
            (snapshot.owner_session_id, snapshot.owner_thread_id, snapshot.activation_snapshot_id, RESOURCE_BODY_OWNER, lineage_key),
        ).fetchone():
            raise ResourceActivationStoreError(HASH_MISMATCH_CODE, "共享资源正文缺失或与冻结 binding 不一致")

    @staticmethod
    def _binding_rows(snapshot: ResourceActivationSnapshotRef) -> tuple[tuple[object, ...], ...]:
        return tuple((
            snapshot.owner_session_id, snapshot.owner_thread_id, snapshot.activation_snapshot_id,
            binding.activation_ordinal, binding.resource_id, binding.display_uri, binding.resource_kind,
            binding.owner_scope, binding.facet, binding.revision, binding.availability, binding.content_length,
            binding.content_hash, binding.effective_boundary, binding.captured_registry_generation,
            binding.source_lineage_digest,
            _detail_ref_key(binding.snapshot_ref, field="snapshot_ref") if binding.snapshot_ref else None,
            _detail_ref_key(binding.detail_ref, field="detail_ref") if binding.detail_ref else None,
        ) for binding in snapshot.bindings)

    def require_execution_snapshot(self, expected: ResourceActivationSnapshotRef, *, checkpoint_ns: str) -> None:
        """热执行已有完整的冻结对象，按写入时的同一行编码核对，不重建第二套对象。"""
        owner = expected.owner_session_id, expected.owner_thread_id
        with self._storage.storage.open_read_snapshot(*owner, checkpoint_ns) as read:
            require_activation_read_schema(read)
            raw = self._read_raw_snapshot(
                read.connection, session_id=owner[0], thread_id=owner[1],
                activation_snapshot_id=expected.activation_snapshot_id,
            )
            record = raw["record"]
            assert isinstance(record, dict)
            digest = lineage_manifest_digest(expected)
            ref = self._reuse_existing(record, snapshot=expected, digest=digest)
            ref.require_owner(*owner)
            if raw["parent"] is not None or raw["binding_rows"] != self._binding_rows(expected):
                raise ResourceActivationStoreError(SNAPSHOT_CONFLICT_CODE, "Provider snapshot 与已冻结的来源行不一致")
            _, stored_digest = self._lineage_body.read_indexed_lineage(
                detail_ref=ref, checkpoint_ns=checkpoint_ns, storage_owner=owner, snapshot=read,
            )
            if stored_digest != digest:
                raise ResourceActivationStoreError(HASH_MISMATCH_CODE, "Provider snapshot 与已冻结的 lineage 不一致")

    def save_snapshot(
        self,
        snapshot: ResourceActivationSnapshotRef,
        *,
        checkpoint_ns: str = "",
    ) -> DetailRef:
        """独立事务写入 snapshot + 全部 binding，返回受保护 lineage detail ref。

        seal 路径应改用 :meth:`prepare_lineage` + :meth:`persist_snapshot`，把
        activation 行与 assembly 行放在同一个 ``assembly_sealed`` 事务里。本方法
        只服务需要独立提交的调用方（如 coordinator 的显式保存 port）。
        """

        if not isinstance(snapshot, ResourceActivationSnapshotRef):
            raise TypeError("save_snapshot 只接受 domain ResourceActivationSnapshotRef")
        with self._storage.storage._path_resolver.thread_resolution_scope():
            return self._save_resolved(snapshot, checkpoint_ns)

    def _save_resolved(self, snapshot: ResourceActivationSnapshotRef, checkpoint_ns: str) -> DetailRef:
        session_id, thread_id = snapshot.owner_session_id, snapshot.owner_thread_id
        storage = self._storage.storage

        @contextmanager
        def transaction() -> Iterator[sqlite3.Connection]:
            with (
                storage._lock(thread_id, checkpoint_ns, session_id=session_id),
                storage._connect(thread_id, checkpoint_ns, session_id=session_id) as connection,
            ):
                storage._require_current_rollout_format(connection)
                self.require_schema(connection)
                connection.execute("BEGIN IMMEDIATE")
                yield connection

        def publish(connection: sqlite3.Connection, body: DetailRef) -> DetailRef:
            self.persist_snapshot(connection, snapshot, lineage_detail_ref=body)
            connection.commit()
            # 仅同一执行刚写入的不可变对象可直接交给图；冷恢复与重复登记仍需读库核对。
            if (not checkpoint_ns and snapshot.snapshot_kind == "execution"
                    and connection.execution is not None and connection.execution.owner == (session_id, thread_id)):
                connection.execution.committed_activation = snapshot
            return body

        # 常规续聊在同一写事务核验并提交。重复登记子快照不重新发布其父快照。
        with transaction() as connection:
            registered = self._registered_lineage(connection, snapshot, checkpoint_ns)
            if registered is not None:
                body_ref, published = registered
                if published:
                    return body_ref
                if snapshot.parent is None:
                    return publish(connection, body_ref)
        # 首次保存来源正文和父快照都必须在原锁外完成，重新取得事务后再核对身份。
        if snapshot.parent is not None:
            self.save_snapshot(snapshot.parent, checkpoint_ns=checkpoint_ns)
        body_ref = registered[0] if registered is not None else self._write_lineage(snapshot, checkpoint_ns)
        with transaction() as connection:
            return publish(connection, body_ref)

    @staticmethod
    def _require_execution(
        connection: sqlite3.Connection, snapshot: ResourceActivationSnapshotRef
    ) -> None:
        row = connection.execute(
            "SELECT turn_id FROM executions WHERE session_id = ? "
            "AND thread_id = ? AND execution_id = ?",
            (snapshot.owner_session_id, snapshot.owner_thread_id, snapshot.execution_id),
        ).fetchone()
        if row != (snapshot.turn_id,):
            raise ResourceActivationStoreError(
                SNAPSHOT_CONFLICT_CODE,
                f"activation 与真实 execution admission 不一致: {snapshot.execution_id}",
            )

    @staticmethod
    def _select_existing(
        connection: sqlite3.Connection,
        *,
        session_id: str,
        thread_id: str,
        activation_snapshot_id: str,
    ) -> dict[str, object] | None:
        row = connection.execute(
            f"SELECT {','.join(SNAPSHOT_COLUMNS)} FROM resource_activation_snapshot_headers "
            "WHERE session_id = ? AND thread_id = ? AND activation_snapshot_id = ?",
            (session_id, thread_id, activation_snapshot_id),
        ).fetchone()
        return None if row is None else dict(zip(SNAPSHOT_COLUMNS, row, strict=True))

    @staticmethod
    def _reuse_existing(
        existing: dict[str, object],
        *,
        snapshot: ResourceActivationSnapshotRef,
        digest: str,
    ) -> DetailRef:
        expected = {
            "snapshot_kind": snapshot.snapshot_kind,
            "parent_execution_snapshot_id": snapshot.parent_execution_snapshot_id,
            "execution_id": snapshot.execution_id,
            "turn_id": snapshot.turn_id,
            "model_call_id": snapshot.model_call_id,
            "activation_policy_revision": snapshot.activation_policy_revision,
            "activation_policy_hash": snapshot.activation_policy_hash,
            "activation_policy_json": canonical_json_bytes(
                snapshot.activation_policy.to_dict()
            ).decode("utf-8"),
            "registry_generation": snapshot.registry_generation,
            "captured_at": snapshot.captured_at,
            "binding_count": len(snapshot.bindings),
            "bindings_hash": snapshot.bindings_hash,
            "activation_provenance_hash": snapshot.activation_provenance_hash,
        }
        if any(existing[key] != entry for key, entry in expected.items()):
            raise ResourceActivationStoreError(
                SNAPSHOT_CONFLICT_CODE,
                f"activation_snapshot_id 已存在但冻结事实不一致: {snapshot.activation_snapshot_id}",
            )
        if existing["lineage_manifest_digest"] != digest:
            raise ResourceActivationStoreError(
                HASH_MISMATCH_CODE,
                f"已提交 lineage digest 与重算结果不一致: {snapshot.activation_snapshot_id}",
            )
        return _detail_ref_from_key(existing["lineage_detail_ref"], field="lineage_detail_ref")

    def bind_assembly(
        self,
        connection: sqlite3.Connection,
        *,
        snapshot: ResourceActivationSnapshotRef,
        assembly_id: str,
    ) -> None:
        """在既有 assembly 事务内绑定原 activation。

        调用方持有 rollout owner 写锁与 ``BEGIN IMMEDIATE`` 事务。
        """

        if not connection.in_transaction:
            raise ResourceActivationStoreError(
                SCHEMA_INVALID_CODE,
                "bind_assembly 必须在既有 assembly 事务内执行",
            )
        strict_text(assembly_id, field="assembly binding.assembly_id")
        row = connection.execute(
            "SELECT bindings_hash, activation_provenance_hash "
            "FROM resource_activation_snapshot_headers WHERE session_id = ? "
            "AND thread_id = ? AND activation_snapshot_id = ?",
            (
                snapshot.owner_session_id,
                snapshot.owner_thread_id,
                snapshot.activation_snapshot_id,
            ),
        ).fetchone()
        if row != (
            snapshot.bindings_hash,
            snapshot.activation_provenance_hash,
        ):
            raise ResourceActivationStoreError(
                HASH_MISMATCH_CODE,
                "assembly binding 的 activation snapshot 未提交或 hash 不一致: "
                f"{snapshot.activation_snapshot_id}",
            )
        assembly = connection.execute(
            "SELECT session_id, thread_id, execution_id, turn_id, activation_snapshot_id FROM context_assemblies "
            "WHERE assembly_id = ?",
            (assembly_id,),
        ).fetchone()
        if assembly is None or assembly[:4] != (
            snapshot.owner_session_id, snapshot.owner_thread_id,
            snapshot.execution_id, snapshot.turn_id,
        ):
            raise ResourceActivationStoreError(
                SNAPSHOT_CONFLICT_CODE, f"assembly 与真实 activation owner 不一致: {assembly_id}"
            )
        existing = assembly[4]
        if existing is not None:
            if existing != snapshot.activation_snapshot_id:
                raise ResourceActivationStoreError(
                    SNAPSHOT_CONFLICT_CODE,
                    f"assembly 已绑定其它 activation snapshot: {assembly_id}",
                )
            return
        connection.execute(
            "UPDATE context_assemblies SET activation_snapshot_id=? WHERE assembly_id=?",
            (snapshot.activation_snapshot_id, assembly_id),
        )


__all__ = [
    "ASSEMBLY_BINDING_COLUMNS",
    "BINDING_COLUMNS",
    "HASH_MISMATCH_CODE",
    "LINEAGE_MANIFEST_SCHEMA",
    "SCHEMA_CONFLICT_CODE",
    "SCHEMA_INVALID_CODE",
    "SCHEMA_UNAVAILABLE_CODE",
    "SNAPSHOT_COLUMNS",
    "SNAPSHOT_CONFLICT_CODE",
    "ResourceActivationLineageBodyStore",
    "ResourceActivationStore",
    "ResourceActivationStoreError",
    "lineage_manifest",
    "lineage_manifest_digest",
]
