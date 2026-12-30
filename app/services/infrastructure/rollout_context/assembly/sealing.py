"""v2 sealed context assembly manifest persistence owner。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import replace

from app.core.sqlite_state import utc_now_text as _now
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.enums import CommitKind, CommitMode, TurnStatus
from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.hashing import canonical_json_bytes
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.itemized.selection import AdoptedSelection
from app.services.infrastructure.rollout_context.assembly.content_store import (
    load_snapshot,
    store_snapshot,
)
from app.services.infrastructure.rollout_context.assembly.detail_identity import (
    optional_detail_ref_key,
)
from app.services.infrastructure.rollout_context.assembly.manifest import (
    ContextAssemblyManifestMixin,
)
from app.services.infrastructure.rollout_context.assembly.plans.registry import (
    _ValidatedPredecessors,
)
from app.services.infrastructure.rollout_context.assembly.plans.sealing import (
    bind_sealed_registration,
    preflight_seal,
)
from app.services.infrastructure.rollout_context.assembly.plans.types import (
    ContextAssemblySealReceipt,
    ContextPlanAdoption,
)
from app.services.infrastructure.rollout_context.assembly.selection_ranges import (
    adopted_frames,
    inherited_layout,
    selection_page,
)
from app.services.infrastructure.rollout_context.assembly.validation import (
    non_negative_int,
    required_text,
)
from app.services.infrastructure.rollout_context.runtime.detail_store import (
    PreparedDetail,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_ancestry import (
    is_view_ancestor,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_optional_text,
    strict_text,
)


def _assert_one_row(cursor, *, context: str) -> None:
    if cursor.rowcount != 1:
        raise RuntimeError(f"{context} 影响行数异常: {cursor.rowcount}")


def _bind_item_positions(
    connection: sqlite3.Connection, snapshot: ContextAssemblySnapshot, committed: dict[str, int],
    provisional: dict[str, int] | None, predecessor: ContextAssemblySnapshot | None,
) -> tuple[ContextAssemblySnapshot, ContextAssemblySnapshot | None]:
    """窗口外的通知可以先落库。只结算原尾部和确已采用的相同引用。"""
    shifted = {
        ref: committed[ref.ref_id] for ref in snapshot.refs
        if ref.ref_type == "canonical_item" and (ref.session_id, ref.thread_id) == (snapshot.session_id, snapshot.thread_id)
        and ref.item_sequence is not None and ref.ref_id in committed and ref.item_sequence != committed[ref.ref_id]
    }
    if not shifted:
        return snapshot, predecessor
    inherited = {ref for ref in shifted if not provisional or provisional.get(ref.ref_id) != ref.item_sequence}
    if inherited:
        # 同一前缀可能在首笔提交前已被连续采用。原索引和目录必须各自证明最终位置。
        if predecessor is None or not inherited.issubset(predecessor.refs):
            raise RuntimeError("source-mismatch: 已提交 Item 位置不一致")
        rows = dict(connection.execute(
            "SELECT ref_id,ref_item_sequence FROM context_assembly_selections "
            "WHERE assembly_id=? AND ref_type='canonical_item' AND ref_thread_id=? "
            "AND ref_id IN (SELECT value FROM json_each(?))",
            (predecessor.assembly_id, snapshot.thread_id, json.dumps([ref.ref_id for ref in inherited])),
        ))
        if any(rows.get(ref.ref_id) != shifted[ref] for ref in inherited):
            raise RuntimeError("source-mismatch: 前驱 Item 位置不一致")

    changes = {ref: replace(ref, item_sequence=sequence) for ref, sequence in shifted.items()}

    def bind(source: ContextAssemblySnapshot) -> ContextAssemblySnapshot:
        return replace(
            source, refs=tuple(changes.get(ref, ref) for ref in source.refs),
            tool_snapshot=object.__getattribute__(source, "tool_snapshot"),
            selection=tuple(
                replace(entry, ref=changes[entry.ref]) if entry.ref.ref_type == "canonical_item" and entry.ref in changes
                else entry for entry in source.selection
            ),
        )

    return bind(snapshot), bind(predecessor) if inherited else predecessor


class ContextAssemblySealMixin(ContextAssemblyManifestMixin):
    def close_unsent_assembly(self, snapshot: ContextAssemblySnapshot, *, checkpoint_ns: str = "") -> None:
        """尚未登记实际模型调用的封存请求只结算 assembly，不伪造 Provider 事实。"""
        with self._storage.write_connection(snapshot.session_id, snapshot.thread_id, checkpoint_ns, history_prune=True) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if self._latest_context_assembly_id_connection(
                connection, snapshot.session_id, snapshot.thread_id, checkpoint_ns=checkpoint_ns,
            ) != snapshot.assembly_id:
                raise ValueError("未发送请求已不是当前前驱，不能撤销来源")
            updated = connection.execute(
                "UPDATE context_assemblies SET status='terminal',outcome='interrupted',terminal_at=? "
                "WHERE session_id=? AND thread_id=? AND execution_id=? AND assembly_id=? "
                "AND model_call_id=? AND status='sealed' AND outcome IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM model_calls WHERE assembly_id=?)",
                (_now(), snapshot.session_id, snapshot.thread_id, snapshot.execution_id,
                 snapshot.assembly_id, snapshot.model_call_id, snapshot.assembly_id),
            )
            if updated.rowcount != 1:
                raise ValueError("未发送请求的 assembly 已变化或已有模型调用，无法单独收尾")
            self._context.checkpoints.discard_unconfirmed_sources(connection, snapshot)
            connection.commit()

    def seal_context_assembly(
        self,
        session_id: str,
        thread_id: str,
        snapshot: ContextAssemblySnapshot,
        *,
        seal_idempotency_key: str,
        seal_input_hash: str | None,
        adopted: ContextPlanAdoption | None = None,
        adopted_checkpoint: str | None = None,
        selection_origin: tuple[str, int] | None = None,
        active_predecessor: ContextAssemblySnapshot | None = None,
        provisional_positions: dict[str, int] | None = None,
        deferred_observations: frozenset[str] = frozenset(),
        detail_ref: DetailRef | None = None,
        checkpoint_ns: str = "",
        activation_binding: Callable[[sqlite3.Connection], None] | None = None,
        prepared_details: tuple[PreparedDetail, ...] = (),
        validated_predecessors: _ValidatedPredecessors | None = None,
        provider_preflight: bool = False,
        boundary_inputs: tuple[CanonicalItemRecord, ...] = (),
        preceding_writes: Callable[[sqlite3.Connection], None] | None = None,
    ) -> ContextAssemblySealReceipt:
        """在同一事务提交选集、来源及绑定。普通请求可异步提交，精确重放须在派发前提交。

        ``activation_binding`` 是 activation coordinator 冻结 snapshot 的显式
        事务参与者：它只在同一个 ``assembly_sealed`` 事务内写入 activation
        snapshot/binding 行，不重读当前资源、不做源 I/O。为 None 时（尚未接入
        activation 的调用方）不写 activation 行，行为与接入前一致。
        """
        detail_key = optional_detail_ref_key(detail_ref)
        if (snapshot.session_id, snapshot.thread_id) != (session_id, thread_id):
            raise ValueError("source-mismatch: assembly seal owner 不一致")
        if detail_ref is not None:
            detail_ref.require_owner(
                snapshot.session_id, snapshot.thread_id, snapshot.assembly_id
            )
        if not isinstance(checkpoint_ns, str):
            raise TypeError("assembly.checkpoint_ns 必须是字符串")
        if not snapshot.sealed:
            raise ValueError("ContextAssemblySnapshot 必须先 seal 再持久化")
        with (
            self._storage.write_connection(
                session_id, thread_id, checkpoint_ns, history_prune=True,
                append_only=adopted_checkpoint is not None and not boundary_inputs,
            ) as connection,
            ExitStack() as background_admission,
        ):
            # 同一个写事务覆盖注册核验、快照/selection 和最终 plan 绑定。
            # 普通采用核对本次登记，精确封存核对已注册的 draft。
            connection.execute("BEGIN IMMEDIATE")
            if preceding_writes is not None:
                preceding_writes(connection)
            if selection_origin is not None:
                # 重写可能正好发生在待绑定的检查点，必须与准备时冻结的分支和重写位置相同。
                current = connection.execute(
                    "SELECT b.branch_id,b.last_context_rewrite_sequence FROM checkpoint_namespace_state n "
                    "JOIN branches b ON b.branch_id=n.active_branch_id WHERE n.checkpoint_ns=? AND b.status='active'",
                    (checkpoint_ns,),
                ).fetchone()
                if current != selection_origin:
                    raise RuntimeError("source-mismatch: 请求冻结后活动分支或选集已变化")
            if adopted_checkpoint is not None:
                # 并行工具的实际结果可能晚于图消息入队。它们追加到检查点的活动后继，
                # 不能用视图 ID 相等判断图是否换代。只认原检查点、分支和未重写的选集。
                manifest = self._storage._manifest_from_connection(connection, checkpoint_ns)
                row = connection.execute(
                    "SELECT c.view_id,b.head_view_id FROM checkpoints c JOIN branches b ON b.branch_id=c.branch_id "
                    "WHERE c.checkpoint_id=? AND c.checkpoint_ns=? AND c.branch_id=? AND c.status='active' "
                    "AND b.head_checkpoint_id=c.checkpoint_id AND b.status='active'",
                    (adopted_checkpoint, checkpoint_ns, manifest.active_branch_id),
                ).fetchone()
                if (row is None or adopted is None or selection_origin is None or snapshot.active_view_id is None
                        or not is_view_ancestor(connection, snapshot.active_view_id, row[1])
                        or (row[0] != row[1] and not is_view_ancestor(connection, row[0], row[1]))):
                    raise RuntimeError("source-mismatch: 排队请求的检查点已不在原活动视图")
                snapshot = snapshot.with_history_view(row[1], manifest.history_view_revision)
            # 哈希准入、当前 draft 和 CAS 版本在唯一写事务内核验一次。
            try:
                seal = preflight_seal(
                    connection, snapshot,
                    seal_idempotency_key=seal_idempotency_key,
                    seal_input_hash=seal_input_hash, detail_key=detail_key, adopted=adopted,
                )
            except ItemSchemaError as error:
                raise ValueError(
                    f"context assembly hash 校验失败，拒绝 seal: {snapshot.assembly_id}: {error}"
                ) from error
            registration = seal.registered
            existing = connection.execute(
                "SELECT plan_hash, request_hash, status, detail_ref, snapshot_json FROM context_assemblies WHERE session_id = ? AND thread_id = ? AND assembly_id = ?",
                (session_id, thread_id, snapshot.assembly_id),
            ).fetchone()
            if existing is not None:
                if adopted is not None:
                    raise ValueError("assembly-idempotency-conflict: 普通请求不能重复采用")
                if prepared_details:
                    raise ValueError("assembly-idempotency-conflict: 已提交重试不能发布新 detail")
                # 损坏快照必须暴露解析错误，不能伪装成普通幂等键冲突。
                existing_snapshot_matches = canonical_json_bytes(
                    load_snapshot(connection, existing[4])
                ) == canonical_json_bytes(seal.projection)
                existing_plan_hash = strict_text(
                    existing[0], field="context_assemblies.plan_hash"
                )
                existing_request_hash = strict_text(
                    existing[1], field="context_assemblies.request_hash"
                )
                existing_status = strict_text(
                    existing[2], field="context_assemblies.status"
                )
                existing_detail_ref = strict_optional_text(
                    existing[3], field="context_assemblies.detail_ref"
                )
                if (
                    existing_plan_hash == snapshot.plan_hash
                    and existing_request_hash == snapshot.request_hash
                    and existing_status in {"sealed", "terminal"}
                    and existing_detail_ref == detail_key
                    and existing_snapshot_matches
                ):
                    commit_row = connection.execute(
                        "SELECT commit_id, status FROM storage_commits WHERE commit_kind = 'assembly_sealed' AND subject_id = ? AND idempotency_key = ? ORDER BY commit_id LIMIT 1",
                        (
                            snapshot.assembly_id,
                            f"assembly:{snapshot.assembly_id}",
                        ),
                    ).fetchone()
                    if commit_row is None:
                        raise RuntimeError("assembly 已存在但 sealed commit 缺失")
                    if (
                        required_text(commit_row[1], field="commit.status")
                        != "committed"
                    ):
                        raise RuntimeError(
                            "assembly 已存在但 sealed commit 尚未 committed: "
                            f"assembly_id={snapshot.assembly_id} status={commit_row[1]}"
                        )
                    self._validate_context_assembly_manifest(
                        connection, snapshot, registration=registration,
                        header_detail_ref=detail_key, checkpoint_ns=checkpoint_ns,
                    )
                    return ContextAssemblySealReceipt(
                        non_negative_int(commit_row[0], field="commit_id"),
                        seal.snapshot,
                    )
                raise ValueError("assembly-idempotency-conflict: assembly_id 已存在但输入不一致")
            turn = connection.execute(
                "SELECT status FROM turn_records WHERE session_id = ? AND thread_id = ? AND turn_id = ?",
                (snapshot.session_id, snapshot.thread_id, snapshot.turn_id),
            ).fetchone() if snapshot.turn_id is not None else None
            if snapshot.turn_id is not None:
                if turn is None:
                    raise KeyError(f"assembly Turn 不存在: {snapshot.turn_id}")
                if required_text(turn[0], field="turn.status") not in {
                    TurnStatus.OPEN.value,
                    TurnStatus.ACTIVE.value,
                }:
                    raise ValueError(
                        "turn_not_resumable: sealed assembly 只能绑定可 dispatch Turn: "
                        f"{snapshot.turn_id} status={turn[0]}"
                    )
            execution = connection.execute(
                "SELECT turn_id FROM executions "
                "WHERE session_id = ? AND thread_id = ? AND execution_id = ?",
                (snapshot.session_id, snapshot.thread_id, snapshot.execution_id),
            ).fetchone()
            if execution is None or execution[0] != snapshot.turn_id:
                raise ValueError(
                    "assembly execution 不存在或不属于 snapshot session/thread/Turn"
                )
            collaboration_eligible = self._context.executions.require_first_source_input_seal(
                connection, snapshot, checkpoint_ns=checkpoint_ns, admission=background_admission,
            )
            prepared_records = {}
            for prepared in prepared_details:
                if not isinstance(prepared, PreparedDetail):
                    raise TypeError("assembly detail 必须是 PreparedDetail")
                ref = prepared.record.detail_ref
                ref.require_owner(session_id, thread_id, snapshot.assembly_id)
                if ref in prepared_records:
                    raise ValueError("source-mismatch: prepared detail identity 重复")
                prepared_records[ref] = prepared.record
                self._register_context_plan_detail(
                    connection, prepared, session_id=session_id,
                    thread_id=thread_id, checkpoint_ns=checkpoint_ns,
                )
            metadata: dict[str, object] = {}
            if provider_preflight and snapshot.active_view_id is not None:
                tail = self._storage.provider_preflight_tail(
                    connection, checkpoint_ns=checkpoint_ns, view_id=snapshot.active_view_id,
                    history_view_revision=snapshot.history_view_revision,
                )
                if tail is not None:
                    metadata["provider_preflight_tail"] = tail._asdict() | {"view_id": snapshot.active_view_id}
            commit_id, _offset = self._storage._append_records_transaction(
                connection,
                thread_id,
                checkpoint_ns,
                (),
                session_id=session_id,
                commit_kind=CommitKind.ASSEMBLY_SEALED.value,
                commit_mode=CommitMode.METADATA_ONLY.value,
                subject_id=snapshot.assembly_id,
                idempotency_key=f"assembly:{snapshot.assembly_id}",
                begin_transaction=False,
                metadata=metadata,
            )
            timestamp = _now()
            # 同一事务先写 Canonical Item，再封存与其关联的请求。
            # 队列引用的 assembly 外键在同一提交末尾检查。
            settled = self._context.executions.apply_boundary_inputs(
                connection, snapshot, boundary_inputs, checkpoint_ns=checkpoint_ns, admission=background_admission,
                collaboration_eligible=collaboration_eligible,
            )
            frames = None
            projection = seal.projection
            fully_indexed = False
            # 继承判定和新增选段必须使用同一页。写入全部来源后仍从库中独立复核。
            local = snapshot.selection.local_index if isinstance(snapshot.selection, AdoptedSelection) else None
            page = selection_page(connection, snapshot.active_view_id) if local is not None and local.canonical else None
            inherited = inherited_layout(connection, local, page, active_predecessor)
            if projection is None:
                # 边界输入随本事务追加。仅本地已有目录的引用可省去完整清单，Fork 引用仍自带来源。
                offset = len(inherited.index.refs) if inherited is not None else 0
                candidates = {
                    ref.ref_id: ref.item_sequence for ref in snapshot.refs[offset:]
                    if ref.ref_type == "canonical_item" and (ref.session_id, ref.thread_id) == (session_id, thread_id)
                }
                indexed = dict(connection.execute(
                    "SELECT item_id,item_sequence FROM item_catalog WHERE item_id IN (SELECT value FROM json_each(?))",
                    (json.dumps(tuple(candidates)),),
                ))
                fully_indexed = local is not None and indexed == candidates
                if fully_indexed:
                    indexed_ids = local.positions
                else:
                    if inherited is not None:
                        inherited = None
                        indexed = dict(connection.execute(
                            "SELECT item_id,item_sequence FROM item_catalog WHERE item_id IN (SELECT value FROM json_each(?))",
                            (json.dumps(tuple(local.positions)),),
                        ))
                    snapshot, active_predecessor = _bind_item_positions(
                        connection, snapshot, indexed, provisional_positions, active_predecessor,
                    )
                    indexed_ids = frozenset(indexed)
                frames = adopted_frames(snapshot, inherited)
                projection = snapshot.adoption_manifest(
                    indexed_ids, frame_index=frames.encode(snapshot) if frames is not None else None,
                )
            snapshot_blob = store_snapshot(connection, projection)
            cursor = connection.execute(
                "INSERT INTO context_assemblies(assembly_id, session_id, thread_id, turn_id, execution_id, plan_id, plan_hash, request_hash, history_view_revision, source_overlay_epoch, snapshot_json, snapshot_selection_policy, snapshot_view_id, model_call_id, status, detail_ref, created_at, sealed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'sealed', ?, ?, ?)",
                (
                    snapshot.assembly_id,
                    session_id,
                    thread_id,
                    snapshot.turn_id,
                    snapshot.execution_id,
                    snapshot.plan_id,
                    snapshot.plan_hash,
                    snapshot.request_hash,
                    snapshot.history_view_revision,
                    snapshot.source_overlay_epoch,
                    snapshot_blob,
                    snapshot.selection_policy,
                    snapshot.active_view_id,
                    snapshot.model_call_id,
                    detail_key,
                    timestamp,
                    timestamp,
                ),
            )
            _assert_one_row(cursor, context="context assembly 写入")
            frozen = self._write_context_assembly_manifest(
                connection, snapshot, checkpoint_ns=checkpoint_ns, predecessor=active_predecessor,
                page=page, inherited=inherited,
            )
            root_adopted = self._context.executions.record_first_root_adoption(
                connection, snapshot, checkpoint_ns=checkpoint_ns,
            )
            registration = bind_sealed_registration(connection, seal, snapshot_blob=snapshot_blob)
            if activation_binding is not None:
                # activation 行与 assembly 行必须原子提交：任何一侧失败都在
                # 同一回滚边界内，已提交的 assembly 必须有对应来源证据。
                activation_binding(connection)
            if snapshot.selection_policy != "derived_request":
                if active_predecessor is None:
                    previous = self._latest_context_assembly_connection(
                        connection, session_id, thread_id, checkpoint_ns=checkpoint_ns,
                        excluding_assembly_id=snapshot.assembly_id,
                        validated_predecessors=validated_predecessors,
                    )
                else:
                    # 按原前驱核对持久位置，不能用后续 head 的坐标替代，或重放其全部历史。
                    previous_id = self._latest_context_assembly_id_connection(
                        connection, session_id, thread_id, checkpoint_ns=checkpoint_ns,
                        excluding_assembly_id=snapshot.assembly_id,
                    )
                    row = connection.execute(
                        "SELECT snapshot_view_id,history_view_revision FROM context_assemblies "
                        "WHERE assembly_id=? AND session_id=? AND thread_id=? AND execution_id=? AND plan_id=?",
                        (previous_id, session_id, thread_id, active_predecessor.execution_id, active_predecessor.plan_id),
                    ).fetchone()
                    if row is None or active_predecessor.assembly_id != previous_id:
                        raise RuntimeError("context-seal-predecessor-conflict: 活动前驱与已提交请求不一致")
                    # 两个来源提交入口只消费前驱身份和已采用的 binding，无需再次构造历史选集。
                    strict_optional_text(row[0], field="predecessor.snapshot_view_id")
                    non_negative_int(row[1], field="predecessor.history_view_revision")
                    previous = active_predecessor
                self._context.checkpoints._apply_sealed_context_sources(
                    connection, snapshot, previous=previous, deferred_observations=deferred_observations,
                )
                self._context.checkpoints._consume_context_epoch_transition(
                    connection, snapshot, checkpoint_ns, previous=previous,
                )
            # 事务参与者全部完成后，统一核验选集、贡献与详情，再发布提交。
            self._validate_context_assembly_manifest(
                connection, snapshot, registration=registration, frozen=frozen,
                header_detail_ref=detail_key, checkpoint_ns=checkpoint_ns, prepared_details=prepared_records,
            )
            if boundary_inputs:
                self._context.executions.commit_execution(connection, session_id, thread_id)
            else:
                self._storage._commit_connection(connection)
            if getattr(connection, "execution", None) is not None:
                # 共享 Fork 的历史可绑定到当前 Thread，却没有本地目录行。
                # 仅完整核实过本地索引的前缀，才允许下次只校验尾部。
                connection.execution.selection_layout = (
                    frozen.layout._replace(
                        frames=frames, snapshot_blob=snapshot_blob, view_revision=snapshot.history_view_revision,
                        index_identity=connection.identity, jsonl_prefix=self._storage.observe_jsonl_prefix(session_id, thread_id),
                    ) if fully_indexed and frozen.layout else None
                )
        # 根输入和引导可在同一事务采用。释放写锁后只唤醒一次原 Thread 观察者。
        if settled and self._context.executions.on_collaboration_settled is not None:
            self._context.executions.on_collaboration_settled(session_id, settled)
        notify = self._context.executions.on_composer_adopted
        if (root_adopted or boundary_inputs) and notify is not None:
            notify(session_id, thread_id)
        return ContextAssemblySealReceipt(commit_id, seal.snapshot)
