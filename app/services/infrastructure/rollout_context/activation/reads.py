"""activation snapshot 的只读恢复路径（9.2）。

本 mixin 只按稳定 identity 读取 catalog + 受保护 lineage manifest 并逐字节重算
hash；不写任何事实、不读取当前资源、不回退旧 schema。任何篡改、版本不符或
lineage 缺失都必须 fail closed。
"""

from __future__ import annotations

import json
import sqlite3
from bisect import bisect_left
from collections.abc import Mapping
from contextlib import nullcontext

from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.resource_activation import (
    ResourceActivationContractError,
    ResourceActivationPolicySnapshot,
    ResourceActivationSnapshotRef,
    ResourceProvenanceRef,
)
from app.domain.itemized.resource_activation.shared_contract import (
    _CODE_PARENT_INVALID,
)
from app.services.infrastructure.rollout_context.activation.common import (
    ASSEMBLY_BINDING_COLUMNS,
    BINDING_COLUMNS,
    HASH_MISMATCH_CODE,
    LINEAGE_BODY_UNAVAILABLE_CODE,
    SNAPSHOT_COLUMNS,
    SNAPSHOT_CONFLICT_CODE,
    LineageIndex,
    ReadIndexedLineage,
    ResourceActivationStoreError,
    _detail_ref_from_key,
    _detail_ref_key,
    _optional_detail_ref_from_key,
)
from app.services.infrastructure.rollout_context.activation.schema import (
    require_resource_activation_schema,
)
from app.services.infrastructure.rollout_context.assembly.validation import (
    sealed_model_call_id,
)
from app.services.infrastructure.rollout_context.runtime.detail_manifest import (
    RESOURCE_BODY_OWNER,
    DetailUnavailableError,
    resource_body_detail_id,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    current_scope,
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutReadSnapshot,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
    strict_optional_text,
    strict_text,
)


def require_activation_read_schema(snapshot: RolloutReadSnapshot) -> None:
    """只读事务固定了 DDL 和版本行，逐份正文仍核验实际 binding 和摘要。"""
    if not snapshot.activation_schema_verified:
        require_resource_activation_schema(snapshot.connection)
        snapshot.activation_schema_verified = True


def validate_view_activation_owners(
    connection: sqlite3.Connection,
    *,
    session_id: str,
    thread_id: str,
    view_id: str,
) -> None:
    """在分支和压缩提交时校验冻结来源的归属。assembly binding 持有引用的权威事实。"""
    require_resource_activation_schema(connection)
    storage_owner = (session_id, thread_id)
    if current_scope(connection) != storage_owner:
        raise ValueError("source-mismatch: activation ref 读取方与目标 rollout owner 不一致")
    turn_owners = {
        strict_text(row[0], field="activation_ref.turn_id"): (
            strict_text(row[1], field="turn_records.session_id"),
            strict_text(row[2], field="turn_records.thread_id"),
        )
        for row in connection.execute(
            "SELECT membership.turn_id, record.session_id, record.thread_id "
            "FROM context_view_turns membership LEFT JOIN turn_records record "
            "ON record.turn_id=membership.turn_id WHERE membership.view_id=?",
            (view_id,),
        )
    }
    owners = set(turn_owners.values())
    for turn_id, execution_turn, expected_execution, snapshot_execution, snapshot_turn, *scopes in connection.execute(
        "SELECT DISTINCT a.turn_id, e.turn_id, a.execution_id, snapshot.execution_id, snapshot.turn_id, "
        "e.session_id, e.thread_id, "
        "a.session_id, a.thread_id, snapshot.session_id, snapshot.thread_id "
        "FROM context_assemblies a "
        "LEFT JOIN executions e ON e.execution_id=a.execution_id "
        "LEFT JOIN resource_activation_snapshots snapshot ON snapshot.session_id=a.session_id "
        "AND snapshot.thread_id=a.thread_id AND snapshot.activation_snapshot_id=a.activation_snapshot_id "
        "WHERE (a.turn_id IN (SELECT turn_id FROM context_view_turns WHERE view_id=?) "
        "OR (a.turn_id IS NULL AND EXISTS ("
        "SELECT 1 FROM context_view_items membership JOIN item_catalog item ON item.item_id=membership.item_id "
        "WHERE membership.view_id=? AND membership.visible=1 AND item.turn_id IS NULL "
        "AND item.execution_id=a.execution_id))) "
        "AND a.activation_snapshot_id IS NOT NULL AND a.status IN ('sealed','terminal')",
        (view_id, view_id),
    ):
        execution_owner = tuple(scopes[:2])
        if (
            any(not isinstance(value, str) or not value for value in execution_owner)
            or execution_turn != turn_id
            or snapshot_execution != expected_execution
            or snapshot_turn != turn_id
            or (turn_id is not None and execution_owner != turn_owners[turn_id])
            or tuple(scopes[2:4]) != execution_owner
            or tuple(scopes[4:]) != execution_owner
        ):
            raise ValueError("source-mismatch: activation ref 的 assembly/binding 与 execution owner 不一致")
        owners.add(execution_owner)
    for owner in owners:
        require_historical_scope(connection, *owner, current_owner=storage_owner)


def binding_assembly_id(
    connection: sqlite3.Connection,
    snapshot: ResourceActivationSnapshotRef,
    binding: ResourceProvenanceRef,
    *,
    storage_owner: tuple[str, str],
    checkpoint_ns: str,
    read_lineage: ReadIndexedLineage,
) -> str:
    """当前 catalog 验证历史正文归属；继承和重试不改写原 DetailRef。"""
    if not isinstance(snapshot, ResourceActivationSnapshotRef) or not isinstance(
        binding, ResourceProvenanceRef
    ):
        raise TypeError("payload 读取需要 typed activation snapshot 与 binding")
    # snapshot 已校验 resource/ordinal 唯一并排序，不对每份正文重扫全部绑定。
    position = bisect_left(snapshot.bindings, binding.activation_ordinal, key=lambda item: item.activation_ordinal)
    if position == len(snapshot.bindings) or snapshot.bindings[position] != binding:
        raise ResourceActivationStoreError(
            HASH_MISMATCH_CODE,
            "payload binding 的 resource_id/activation_ordinal 不属于 snapshot: "
            f"{binding.resource_id}#{binding.activation_ordinal}",
        )
    root = (
        snapshot.parent
        if snapshot.snapshot_kind == "model_call" and snapshot.parent is not None
        and position < len(snapshot.parent.bindings) else snapshot
    )
    require_historical_scope(
        connection, root.owner_session_id, root.owner_thread_id, current_owner=storage_owner,
    )
    ref = binding.detail_ref
    if ref is not None:
        ref.require_owner(root.owner_session_id, root.owner_thread_id)
        if ref.assembly_id == RESOURCE_BODY_OWNER:
            if binding.content_hash is None or ref.detail_id != resource_body_detail_id(checkpoint_ns, binding.content_hash):
                raise ResourceActivationStoreError(HASH_MISMATCH_CODE, "共享资源正文 identity 与 binding 摘要不一致")
            return RESOURCE_BODY_OWNER
    if ref is None or ref.assembly_id == root.activation_snapshot_id:
        return root.activation_snapshot_id
    # TODO: 0.0.90 等已发行快照的正文归属原 execution。待支持来源不再包含该格式后移除旧 retry 校验。
    if root.turn_id is None or root.snapshot_kind != "execution":
        raise ResourceActivationStoreError(
            HASH_MISMATCH_CODE, "internal/model_call binding 不得借用其它冻结 snapshot 正文",
        )
    # 同真实用户 Turn 的新 execution 只能复用完整相同的旧 binding/lineage。
    row = connection.execute(
        "SELECT b.resource_id, b.activation_ordinal, b.display_uri, b.resource_kind, b.owner_scope, b.facet, "
        "b.revision, b.availability, b.content_length, b.content_hash, b.effective_boundary, "
        "b.captured_registry_generation, b.source_lineage_digest, b.detail_ref, "
        "s.lineage_detail_ref, s.lineage_manifest_digest "
        "FROM resource_activation_snapshot_headers s JOIN resource_activation_bindings b "
        "ON b.session_id=s.session_id AND b.thread_id=s.thread_id "
        "AND b.activation_snapshot_id=s.activation_snapshot_id "
        "WHERE s.session_id=? AND s.thread_id=? AND s.snapshot_kind='execution' "
        "AND s.activation_snapshot_id=? AND s.turn_id=? AND b.resource_id=? AND b.activation_ordinal=?",
        (root.owner_session_id, root.owner_thread_id, ref.assembly_id, root.turn_id,
         binding.resource_id, binding.activation_ordinal),
    ).fetchone()
    expected = (
        binding.resource_id, binding.activation_ordinal, binding.display_uri,
        binding.resource_kind, binding.owner_scope, binding.facet, binding.revision,
        binding.availability, binding.content_length, binding.content_hash,
        binding.effective_boundary, binding.captured_registry_generation,
        binding.source_lineage_digest, _detail_ref_key(ref, field="detail_ref"),
    )
    if row is None or row[:-2] != expected:
        raise ResourceActivationStoreError(
            HASH_MISMATCH_CODE, "retry binding 的原冻结正文关系不一致",
        )
    lineage_ref = _detail_ref_from_key(row[-2], field="lineage_detail_ref")
    lineage_ref.require_owner(root.owner_session_id, root.owner_thread_id)
    lineages, manifest_digest = read_lineage(lineage_ref)
    if manifest_digest != row[-1]:
        raise ResourceActivationStoreError(
            HASH_MISMATCH_CODE, "retry 原冻结 lineage manifest digest 不一致",
        )
    lineage = lineages.require_binding(
        resource_id=binding.resource_id, ordinal=binding.activation_ordinal,
        digest=binding.source_lineage_digest,
    )
    if lineage.source != binding.source_lineage_ref or lineage.members != binding.members:
        raise ResourceActivationStoreError(
            HASH_MISMATCH_CODE, "retry binding 的完整 protected 成员/lineage 事实不一致",
        )
    return ref.assembly_id


class ResourceActivationReadMixin:
    """按稳定 identity 只读恢复 snapshot / assembly binding；不写事实。"""

    def read_snapshot(
        self,
        session_id: str,
        *,
        thread_id: str,
        activation_snapshot_id: str,
        checkpoint_ns: str = "",
    ) -> ResourceActivationSnapshotRef:
        """按稳定 identity 读取并重算 hash；篡改 fail closed。"""

        # catalog、父级与当前 lineage 共用一次快照，避免每份正文重开连接和解析节点。
        # 复用只限本次读取；每份正文仍核摘要，下一次调用重新建立提交边界。
        with self._storage.storage.open_read_snapshot(
            session_id, thread_id, checkpoint_ns,
        ) as snapshot:
            connection = snapshot.connection
            require_activation_read_schema(snapshot)
            raw = self._read_raw_snapshot(
                connection,
                session_id=session_id,
                thread_id=thread_id,
                activation_snapshot_id=activation_snapshot_id,
            )
            return self._build_snapshot(
                raw, read_lineage=lambda ref: self._lineage_body.read_indexed_lineage(
                    detail_ref=ref, checkpoint_ns=checkpoint_ns,
                    storage_owner=(session_id, thread_id), snapshot=snapshot,
                ),
            )

    def frozen_for_model_call(
        self,
        session_id: str,
        *,
        thread_id: str,
        model_call_id: str,
        checkpoint_ns: str = "",
    ) -> ResourceActivationSnapshotRef | None:
        """按模型调用的唯一 owner 找回原 ID，不从命名规则重算历史身份。"""

        with self._storage.storage.open_read_snapshot(
            session_id, thread_id, checkpoint_ns,
        ) as snapshot:
            connection = snapshot.connection
            require_activation_read_schema(snapshot)
            row = connection.execute(
                "SELECT activation_snapshot_id FROM resource_activation_snapshots "
                "WHERE session_id = ? AND thread_id = ? "
                "AND snapshot_kind = 'model_call' AND model_call_id = ?",
                (session_id, thread_id, model_call_id),
            ).fetchone()
            if row is None:
                return None
            raw = self._read_raw_snapshot(
                connection, session_id=session_id, thread_id=thread_id,
                activation_snapshot_id=strict_text(row[0], field="activation_snapshot_id"),
            )
            return self._build_snapshot(
                raw, read_lineage=lambda ref: self._lineage_body.read_indexed_lineage(
                    detail_ref=ref, checkpoint_ns=checkpoint_ns,
                    storage_owner=(session_id, thread_id), snapshot=snapshot,
                ),
            )

    def frozen_for_admission(
        self, admission: ExecutionAdmission, *, checkpoint_ns: str = ""
    ) -> ResourceActivationSnapshotRef | None:
        """唯一冻结 owner 查询本 execution，或同真实用户 Turn 的首次冻结事实。"""

        with self._storage.storage.open_read_snapshot(
            admission.session_id, admission.thread_id, checkpoint_ns,
        ) as snapshot:
            connection = snapshot.connection
            require_activation_read_schema(snapshot)
            execution = connection.execute(
                "SELECT turn_id, execution_origin, job_id, admission_idempotency_key, "
                "attempt, resumed_from_execution_id, replay_of_execution_id "
                "FROM executions WHERE session_id = ? AND thread_id = ? AND execution_id = ?",
                (admission.session_id, admission.thread_id, admission.execution_id),
            ).fetchone()
            if execution is None or tuple(execution[:4]) != (
                admission.turn_id, admission.execution_origin, admission.job_id,
                admission.admission_idempotency_key,
            ):
                raise ResourceActivationStoreError(
                    SNAPSHOT_CONFLICT_CODE, "activation 查询与持久 admission 不一致"
                )
            row = connection.execute(
                "SELECT activation_snapshot_id FROM resource_activation_snapshots "
                "WHERE session_id = ? AND thread_id = ? AND snapshot_kind = 'execution' "
                "AND execution_id = ?",
                (admission.session_id, admission.thread_id, admission.execution_id),
            ).fetchone()
            if row is None and admission.turn_id is not None:
                row = connection.execute(
                    "SELECT s.activation_snapshot_id,s.payload_retired FROM resource_activation_snapshots s "
                    "JOIN executions e ON e.execution_id = s.execution_id "
                    "AND e.session_id = s.session_id AND e.thread_id = s.thread_id "
                    "WHERE s.session_id = ? AND s.thread_id = ? AND s.turn_id = ? "
                    "AND s.snapshot_kind = 'execution' ORDER BY s.payload_retired,e.attempt LIMIT 1",
                    (admission.session_id, admission.thread_id, admission.turn_id),
                ).fetchone()
                if row is not None and row[1]:
                    # 历史 Turn 重放可冻结本次资源；同 execution 恢复仍读取原快照。
                    return None
            if row is None:
                if execution[4] > 1 or any(value is not None for value in execution[5:]):
                    raise ResourceActivationStoreError(
                        SNAPSHOT_CONFLICT_CODE, "retry/resume 缺失原 execution 冻结事实"
                    )
                return None
            raw = self._read_raw_snapshot(
                connection,
                session_id=admission.session_id, thread_id=admission.thread_id,
                activation_snapshot_id=strict_text(row[0], field="activation_snapshot_id"),
            )
            return self._build_snapshot(
                raw, read_lineage=lambda ref: self._lineage_body.read_indexed_lineage(
                    detail_ref=ref, checkpoint_ns=checkpoint_ns,
                    storage_owner=(admission.session_id, admission.thread_id), snapshot=snapshot,
                ),
            )

    def read_assembly_binding(
        self,
        session_id: str,
        *,
        thread_id: str,
        assembly_id: str,
        checkpoint_ns: str = "",
    ) -> Mapping[str, object]:
        """读取 assembly 绑定的 activation identity/hash 与 snapshot。"""

        binding = self.find_assembly_binding(
            session_id, thread_id=thread_id, assembly_id=assembly_id, checkpoint_ns=checkpoint_ns
        )
        if binding is None:
            raise KeyError(
                "resource-activation-unavailable: assembly 未绑定 activation "
                f"snapshot: {assembly_id}"
            )
        return binding

    def find_assembly_binding(
        self,
        session_id: str,
        *,
        thread_id: str,
        assembly_id: str,
        checkpoint_ns: str = "",
        snapshot: RolloutReadSnapshot | None = None,
    ) -> Mapping[str, object] | None:
        """只读查找 assembly activation 绑定；无 activation 事实时返回 None。

        退役请求的绑定已回收时报告正文不可用。无绑定的未退役请求返回 None。
        """

        thread_id = self._storage.storage.fork_paths.thread_identity(session_id, thread_id)
        with (
            self._storage.storage.open_read_snapshot(session_id, thread_id, checkpoint_ns)
            if snapshot is None else nullcontext(snapshot)
        ) as read_snapshot, self._storage.storage.read_connection(
            session_id, thread_id, checkpoint_ns, snapshot=read_snapshot,
        ) as connection:
            require_activation_read_schema(read_snapshot)
            row = connection.execute(
                f"SELECT {','.join(ASSEMBLY_BINDING_COLUMNS)}, "
                "execution_id,turn_id,model_call_id,replay_retired_at FROM context_assemblies "
                "WHERE assembly_id = ?",
                (assembly_id,),
            ).fetchone()
            if row is None:
                return None
            _, owner_session, owner_thread, activation_id, execution_id, turn_id, latest_call_id, retired_at = row
            if activation_id is None and retired_at is None:
                return None
            historical_owner = (strict_text(owner_session, field="session_id"), strict_text(owner_thread, field="thread_id"))
            require_historical_scope(
                connection, *historical_owner, current_owner=(session_id, thread_id),
            )
            if activation_id is None:
                raise ResourceActivationStoreError(
                    LINEAGE_BODY_UNAVAILABLE_CODE, f"请求已退役，资源激活正文不可用: {assembly_id}",
                )
            model_call_id = sealed_model_call_id(
                connection, assembly_id=assembly_id, session_id=owner_session, thread_id=owner_thread,
                execution_id=execution_id, latest_call_id=latest_call_id,
            )
            raw = self._read_raw_snapshot(
                connection,
                session_id=historical_owner[0],
                thread_id=historical_owner[1],
                activation_snapshot_id=strict_text(activation_id, field="activation_snapshot_id"),
            )
            activation = self._build_snapshot(
                raw, read_lineage=lambda ref: self._lineage_body.read_indexed_lineage(
                    detail_ref=ref, checkpoint_ns=checkpoint_ns,
                    storage_owner=(session_id, thread_id), snapshot=read_snapshot,
                ),
            )
        if activation.snapshot_kind == "model_call" and activation.model_call_id != model_call_id:
            raise ResourceActivationStoreError(
                SNAPSHOT_CONFLICT_CODE, f"assembly 与 activation 模型调用不一致: {assembly_id}"
            )
        if (*historical_owner, execution_id, turn_id) != (
            activation.owner_session_id, activation.owner_thread_id,
            activation.execution_id, activation.turn_id,
        ):
            raise ResourceActivationStoreError(
                SNAPSHOT_CONFLICT_CODE, f"assembly 与 activation 真实 owner 不一致: {assembly_id}"
            )
        record = dict(zip(ASSEMBLY_BINDING_COLUMNS, row[:4], strict=True))
        return {**record, "model_call_id": model_call_id, "snapshot": activation}

    def _read_raw_snapshot(
        self,
        connection: sqlite3.Connection,
        *,
        session_id: str,
        thread_id: str,
        activation_snapshot_id: str,
    ) -> dict[str, object]:
        """在单个只读连接内读取 snapshot 行 + binding 行 + parent 链原始事实。"""

        require_historical_scope(connection, session_id, thread_id)
        row = connection.execute(
            f"SELECT {','.join(SNAPSHOT_COLUMNS)},payload_retired "
            "FROM resource_activation_snapshot_headers WHERE session_id = ? "
            "AND thread_id = ? AND activation_snapshot_id = ?",
            (session_id, thread_id, activation_snapshot_id),
        ).fetchone()
        if row is None:
            raise KeyError(
                "resource-activation-unavailable: activation snapshot 不存在: "
                f"{activation_snapshot_id}"
            )
        if row[-1]:
            raise ResourceActivationStoreError(
                LINEAGE_BODY_UNAVAILABLE_CODE, f"旧 activation 正文已回收: {activation_snapshot_id}",
            )
        record = dict(zip(SNAPSHOT_COLUMNS, row[:-1], strict=True))
        execution = connection.execute(
            "SELECT turn_id FROM executions WHERE session_id = ? AND thread_id = ? "
            "AND execution_id = ?",
            (session_id, thread_id, record["execution_id"]),
        ).fetchone()
        if execution != (record["turn_id"],):
            raise ResourceActivationStoreError(
                SNAPSHOT_CONFLICT_CODE, "activation catalog 与真实 execution admission 不一致"
            )
        parent_key = strict_optional_text(
            record["parent_execution_snapshot_id"], field="parent_execution_snapshot_id"
        )
        parent = (
            self._read_raw_snapshot(
                connection,
                session_id=session_id,
                thread_id=thread_id,
                activation_snapshot_id=parent_key,
            )
            if parent_key is not None
            else None
        )
        binding_rows = tuple(
            tuple(binding_row)
            for binding_row in connection.execute(
                f"SELECT {','.join(BINDING_COLUMNS)} "
                "FROM resource_activation_bindings WHERE session_id = ? "
                "AND thread_id = ? AND activation_snapshot_id = ? "
                "ORDER BY activation_ordinal",
                (session_id, thread_id, activation_snapshot_id),
            ).fetchall()
        )
        return {
            "record": record,
            "binding_rows": binding_rows,
            "parent": parent,
        }

    def _build_snapshot(
        self, raw: Mapping[str, object], *,
        read_lineage: ReadIndexedLineage,
    ) -> ResourceActivationSnapshotRef:
        record = raw["record"]
        assert isinstance(record, dict)
        parent_raw = raw["parent"]
        parent = (
            self._build_snapshot(
                parent_raw, read_lineage=read_lineage,
            )
            if isinstance(parent_raw, dict)
            else None
        )
        session_id = strict_text(record["session_id"], field="session_id")
        activation_snapshot_id = strict_text(
            record["activation_snapshot_id"], field="activation_snapshot_id"
        )
        body_ref = _detail_ref_from_key(
            record["lineage_detail_ref"], field="lineage_detail_ref"
        )
        thread_id = strict_text(record["thread_id"], field="thread_id")
        body_ref.require_owner(session_id, thread_id)
        try:
            lineages, manifest_digest = read_lineage(body_ref)
        except (KeyError, DetailUnavailableError) as error:
            # retention/权限/篡改导致正文不可用时必须显式 loss，绝不按同名新资源
            # 或空 manifest 重建 lineage。
            raise ResourceActivationStoreError(
                LINEAGE_BODY_UNAVAILABLE_CODE,
                f"受保护 activation lineage 正文不可用: {activation_snapshot_id}",
            ) from error
        if record["lineage_manifest_digest"] != manifest_digest:
            raise ResourceActivationStoreError(
                HASH_MISMATCH_CODE,
                "受保护 lineage manifest digest 与 catalog 不一致: "
                f"{activation_snapshot_id}",
            )
        binding_rows = raw["binding_rows"]
        assert isinstance(binding_rows, tuple)
        bindings = tuple(
            self._binding_from_row(row, lineages=lineages) for row in binding_rows
        )
        if lineages.entries.keys() != {binding.resource_id for binding in bindings}:
            raise ResourceActivationStoreError(
                HASH_MISMATCH_CODE, "受保护 lineage manifest 与 binding 资源集合不一致",
            )
        declared_count = strict_non_negative_int(
            record["binding_count"], field="binding_count"
        )
        if declared_count != len(bindings):
            raise ResourceActivationStoreError(
                HASH_MISMATCH_CODE,
                "binding_count 与实际 binding 行数不一致: "
                f"{activation_snapshot_id}",
            )
        try:
            if record["snapshot_kind"] == "model_call" and parent is None:
                raise ResourceActivationContractError(
                    _CODE_PARENT_INVALID, "恢复 model_call snapshot 必须提供 typed parent execution snapshot",
                )
            if record["snapshot_kind"] != "model_call" and parent is not None:
                raise ResourceActivationContractError(
                    _CODE_PARENT_INVALID, "execution snapshot 的 parent_execution_snapshot_id 必须是 null",
                )
            # SQL 行及 protected lineage 已恢复成 typed 值；直接构造，避免再经 dict 重建整批 bindings。
            snapshot = ResourceActivationSnapshotRef(
                activation_snapshot_id=activation_snapshot_id,
                snapshot_kind=record["snapshot_kind"],
                activation_policy_revision=record["activation_policy_revision"],
                activation_policy_hash=record["activation_policy_hash"],
                activation_policy=ResourceActivationPolicySnapshot.from_dict(
                    json.loads(strict_text(record["activation_policy_json"], field="activation_policy_json"))
                ),
                registry_generation=record["registry_generation"],
                owner_session_id=session_id, owner_thread_id=record["thread_id"],
                execution_id=record["execution_id"], turn_id=record["turn_id"],
                captured_at=record["captured_at"], model_call_id=record["model_call_id"],
                bindings=bindings, parent=parent,
            )
            for name in ("bindings_hash", "activation_provenance_hash"):
                if record[name] != getattr(snapshot, name):
                    raise ResourceActivationContractError(
                        HASH_MISMATCH_CODE, f"恢复的 {name} 与重算结果不一致",
                    )
        except (ResourceActivationContractError, TypeError, ValueError) as error:
            raise ResourceActivationStoreError(
                HASH_MISMATCH_CODE,
                f"恢复 activation snapshot 失败: {error}",
            ) from error
        return snapshot

    @staticmethod
    def _binding_from_row(
        row: tuple[object, ...], *, lineages: LineageIndex
    ) -> ResourceProvenanceRef:
        record = dict(zip(BINDING_COLUMNS, row, strict=True))
        resource_id = strict_text(record["resource_id"], field="resource_id")
        ordinal = strict_non_negative_int(
            record["activation_ordinal"], field="activation_ordinal"
        )
        expected_digest = strict_text(
            record["source_lineage_digest"], field="source_lineage_digest"
        )
        lineage = lineages.require_binding(resource_id=resource_id, ordinal=ordinal, digest=expected_digest)
        return ResourceProvenanceRef(
            resource_id=resource_id,
            display_uri=strict_optional_text(record["display_uri"], field="display_uri"),
            resource_kind=strict_text(record["resource_kind"], field="resource_kind"),
            owner_scope=strict_text(record["owner_scope"], field="owner_scope"),
            facet=strict_text(record["facet"], field="facet"),
            revision=strict_text(record["revision"], field="revision"),
            availability=strict_text(record["availability"], field="availability"),
            content_length=strict_non_negative_int(
                record["content_length"], field="content_length"
            ),
            content_hash=strict_optional_text(
                record["content_hash"], field="content_hash"
            ),
            source_lineage_ref=lineage.source,
            source_lineage_digest=expected_digest,
            activation_ordinal=ordinal,
            effective_boundary=strict_text(
                record["effective_boundary"], field="effective_boundary"
            ),
            captured_registry_generation=strict_non_negative_int(
                record["captured_registry_generation"],
                field="captured_registry_generation",
            ),
            snapshot_ref=_optional_detail_ref_from_key(
                record["snapshot_ref"], field="snapshot_ref"
            ),
            detail_ref=_optional_detail_ref_from_key(
                record["detail_ref"], field="detail_ref"
            ),
            members=lineage.members,
        )


__all__ = [
    "ResourceActivationReadMixin",
    "validate_view_activation_owners",
]
