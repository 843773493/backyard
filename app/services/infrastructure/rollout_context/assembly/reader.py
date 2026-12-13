"""sealed assembly snapshot 的读取 owner。"""

from __future__ import annotations

import json
import sqlite3
from typing import TYPE_CHECKING

from app.abstractions.session_context import SessionContextAssemblySummary
from app.core.execution_admission_context import current_execution_admission
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.runtime_wakeup import RuntimeInputConsumption
from app.services.infrastructure.rollout_context.assembly.content_store import (
    read_snapshot_manifest,
)
from app.services.infrastructure.rollout_context.assembly.detail_identity import (
    detail_ref_from_key,
    optional_detail_ref_key,
)
from app.services.infrastructure.rollout_context.assembly.manifest import (
    _frozen_source_refs,
)
from app.services.infrastructure.rollout_context.assembly.plans.registry import (
    _ValidatedPredecessors,
    read_registration,
)
from app.services.infrastructure.rollout_context.assembly.plans.types import (
    ContextPlanRegistration,
)
from app.services.infrastructure.rollout_context.assembly.validation import (
    exact_row,
    non_negative_int,
    optional_text,
    required_text,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_sequences import (
    ProviderPreflightPrefix,
    ProviderPreflightTail,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutReadSnapshot,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    load_committed_storage_commit,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )


class ContextAssemblyReaderMixin:
    """只读取已提交 assembly，不读取当前 middleware 或实时 ledger。"""

    _storage: RolloutStorage

    def runtime_input_consumption(
        self, session_id: str, thread_id: str, *, item_id: str,
        source_id: str, source_revision: str | None = None, model_call_id: str | None = None,
        snapshot: RolloutReadSnapshot | None = None,
    ) -> RuntimeInputConsumption | None:
        """按精确 item 或来源版本查派发证据，候选索引仍须通过原 assembly 校验。"""
        if source_revision is None:
            selection_source = "context_assembly_selections selection"
            predicate = "selection.ref_type='canonical_item' AND selection.ref_id=? AND selection.ref_thread_id=?"
            values = (item_id, thread_id)
        else:
            selection_source = (
                "context_assembly_contributions contribution JOIN context_assembly_selections selection "
                "ON selection.assembly_id=contribution.assembly_id AND selection.contribution_id=contribution.contribution_id"
            )
            predicate = "json_extract(contribution.binding_manifest_json,'$.source_binding.source_ref')=? AND contribution.source_revision=?"
            values = (source_id, source_revision)
        with self._storage.read_connection(session_id, thread_id, snapshot=snapshot) as connection:
            call_filter = "AND call.model_call_id=? " if model_call_id is not None else ""
            call_values = (model_call_id,) if model_call_id is not None else ()
            selection_scope = (
                "AND selection.assembly_id=(SELECT assembly_id FROM model_calls WHERE model_call_id=?) "
                if model_call_id is not None else ""
            )
            row = connection.execute(
                "SELECT assembly.assembly_id,call.model_call_id,call.execution_id FROM context_assemblies assembly "
                "JOIN model_calls call ON call.assembly_id=assembly.assembly_id "
                "AND call.session_id=assembly.session_id AND call.thread_id=assembly.thread_id "
                "AND call.execution_id=assembly.execution_id "
                "WHERE assembly.session_id=? AND assembly.thread_id=? AND call.dispatch_state IN ('dispatched','completed') "
                "AND assembly.status IN ('sealed','terminal') " + call_filter +
                # 先按输入身份定位 selection，再核封存和派发状态；不能逐个历史请求重查同一输入。
                # 保留 assembly/attempt 原序，失败重试可复用同一 assembly，不能只查其最新 call 指针。
                "AND json_extract(assembly.snapshot_json,'$.selection_policy')<>'derived_request' AND assembly.assembly_id IN ("
                "SELECT selection.assembly_id FROM " + selection_source +
                " WHERE selection.included=1 " + selection_scope + "AND " + predicate + ") "
                "ORDER BY assembly.rowid,call.attempt LIMIT 1", (session_id, thread_id, *call_values, *call_values, *values),
            ).fetchone()
            if row is None:
                return None
            assembly, _ = self._read_context_assembly_connection(
                connection, session_id, thread_id, assembly_id=row[0], checkpoint_ns="",
            )
            if source_revision is None:
                included = any(entry.included and entry.ref.ref_type == "canonical_item"
                               and entry.ref.ref_id == item_id and entry.ref.thread_id == thread_id for entry in assembly.selection)
            else:
                # source_revisions 只是本次新增应用回执，续用前缀时没有回执，
                # 但冻结 wire frame 仍实际携带该版本。与原 source-cut 共用真值。
                sources, _roots = _frozen_source_refs(assembly)
                included = (source_id, source_revision) in sources.values()
            if not included:
                raise RuntimeError("输入消费索引与封存 assembly 不一致")
            return RuntimeInputConsumption(row[2], row[1], row[0], assembly.request_hash)

    def get_context_assembly(
        self,
        session_id: str,
        thread_id: str,
        *,
        assembly_id: str,
        checkpoint_ns: str = "",
    ) -> ContextAssemblySnapshot:
        """读取已 sealed 的不可变 assembly snapshot。"""
        return self.read_context_assembly(
            session_id, thread_id, assembly_id=assembly_id, checkpoint_ns=checkpoint_ns,
        )[0]

    def read_context_assembly(
        self,
        session_id: str,
        thread_id: str,
        *,
        assembly_id: str,
        checkpoint_ns: str = "",
        snapshot: RolloutReadSnapshot | None = None,
    ) -> tuple[ContextAssemblySnapshot, DetailRef | None]:
        """同次读取返回 assembly 与审计详情引用，可借用调用方的冻结快照。"""
        required_text(assembly_id, field="assembly_id")
        with self._storage.read_connection(
            session_id, thread_id, checkpoint_ns, snapshot=snapshot,
        ) as connection:
            return self._read_context_assembly_connection(
                connection, session_id, thread_id,
                assembly_id=assembly_id, checkpoint_ns=checkpoint_ns,
            )

    def latest_context_assembly(
        self, snapshot: RolloutReadSnapshot,
        *, validated_predecessors: _ValidatedPredecessors | None = None,
    ) -> ContextAssemblySnapshot | None:
        """在 caller 的同一 SQLite snapshot 中读取并验证唯一 applied predecessor。"""
        return self._latest_context_assembly_connection(
            snapshot.connection, snapshot.session_id, snapshot.thread_id,
            checkpoint_ns=snapshot.checkpoint_ns,
            validated_predecessors=validated_predecessors,
        )

    @staticmethod
    def provider_preflight_record(
        snapshot: RolloutReadSnapshot, *, assembly_id: str,
    ) -> ProviderPreflightPrefix | None:
        """只读取已封存的逻辑范围信息。旧记录缺少此信息时由调用方精确检查。"""
        row = snapshot.connection.execute(
            "SELECT assembly.plan_hash,assembly.request_hash,commit_record.commit_id,assembly.execution_id,assembly.turn_id "
            "FROM context_assemblies assembly "
            "CROSS JOIN storage_commits commit_record ON commit_record.commit_kind='assembly_sealed' "
            "AND commit_record.subject_id=assembly.assembly_id AND commit_record.idempotency_key=? "
            "LEFT JOIN turn_records turn ON turn.turn_id=assembly.turn_id "
            "LEFT JOIN context_assembly_selections root ON root.assembly_id=assembly.assembly_id "
            "AND root.ref_type='canonical_item' AND root.ref_id=turn.root_input_item_id AND root.ref_thread_id=? "
            "WHERE assembly.assembly_id=? AND assembly.session_id=? AND assembly.thread_id=? "
            "AND (assembly.turn_id IS NULL OR root.included=1) AND commit_record.status='committed'",
            (f"assembly:{assembly_id}", snapshot.thread_id, assembly_id, snapshot.session_id, snapshot.thread_id),
        ).fetchone()
        if row is None:
            return None
        commit = load_committed_storage_commit(snapshot.connection, commit_id=row[2])
        metadata = json.loads(commit.metadata_json)
        tail = metadata.get("provider_preflight_tail")
        if tail is None:
            return None
        if (metadata["session_id"], metadata["thread_id"], metadata["assembly_id"],
                metadata["plan_hash"], metadata["request_hash"]) != (
            snapshot.session_id, snapshot.thread_id, assembly_id, row[0], row[1],
        ):
            raise RuntimeError(f"Provider 预检坐标与旧 assembly 不一致: {assembly_id}")
        return ProviderPreflightPrefix(
            assembly_id=assembly_id, execution_id=required_text(row[3], field="assembly.execution_id"),
            turn_id=optional_text(row[4], field="assembly.turn_id"),
            view_id=required_text(tail["view_id"], field="provider_preflight_tail.view_id"),
            tail=ProviderPreflightTail(*(
                non_negative_int(tail[field], field=f"provider_preflight_tail.{field}")
                for field in ProviderPreflightTail._fields
            )),
        )

    def _latest_context_assembly_connection(
        self,
        connection: sqlite3.Connection,
        session_id: str,
        thread_id: str,
        *,
        checkpoint_ns: str,
        excluding_assembly_id: str | None = None,
        validated_predecessors: _ValidatedPredecessors | None = None,
    ) -> ContextAssemblySnapshot | None:
        """同一读或 seal 事务共用精确可见的历史 predecessor。"""
        assembly_id = self._latest_context_assembly_id_connection(
            connection, session_id, thread_id, checkpoint_ns=checkpoint_ns,
            excluding_assembly_id=excluding_assembly_id,
        )
        if assembly_id is None:
            return None
        return self._read_context_assembly_connection(
            connection, session_id, thread_id,
            assembly_id=assembly_id, checkpoint_ns=checkpoint_ns,
            validated_predecessors=validated_predecessors,
        )[0]

    def _latest_context_assembly_id_connection(
        self,
        connection: sqlite3.Connection,
        session_id: str,
        thread_id: str,
        *,
        checkpoint_ns: str,
        excluding_assembly_id: str | None = None,
    ) -> str | None:
        """只判定当前 snapshot 的前驱身份；调用方负责完整校验。"""
        admission = current_execution_admission(langgraph_thread_id=thread_id)
        execution_id = None if admission is None else admission.execution_id
        # 导入请求只有真实输出在当前 view 可见时才能继承，正文 backing 不扩大前缀。
        # 同一快照的可见 call 集合只查询一次，避免每个历史 assembly 都重扫 view。
        row = connection.execute(
            "SELECT assembly.assembly_id FROM context_assemblies assembly "
            "WHERE assembly.status IN ('sealed','terminal') "
            "AND json_extract(assembly.snapshot_json,'$.selection_policy') <> 'derived_request' "
            "AND (? IS NULL OR assembly.assembly_id<>?) "
            # 已结束执行的无调用封存可继续审计；只有含控制来源时，不能把该请求整段继承。
            # 有原调用时沿原派发／恢复合同，不从失败状态推断发送结果。
            "AND NOT (? IS NOT NULL AND assembly.execution_id<>? "
            "AND COALESCE(assembly.outcome,'') IN ('cancelled','failed','interrupted') "
            "AND NOT EXISTS (SELECT 1 FROM model_calls call WHERE call.assembly_id=assembly.assembly_id) "
            "AND EXISTS (SELECT 1 FROM item_catalog item INDEXED BY item_catalog_semantic_index "
            "CROSS JOIN context_assembly_selections selected "
            "ON selected.ref_type='canonical_item' AND selected.ref_id=item.item_id "
            "AND selected.assembly_id=assembly.assembly_id WHERE item.semantic_kind='runtime_notice' "
            "AND selected.included=1 AND (item.execution_id=assembly.execution_id "
            "OR item.turn_scope='pending_next_turn'))) "
            "AND ((assembly.session_id=? AND assembly.thread_id=?) OR assembly.model_call_id IN ("
            "SELECT json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id') "
            "FROM context_view_items member JOIN item_catalog item ON item.item_id=member.item_id "
            "JOIN branches branch ON branch.head_view_id=member.view_id "
            "JOIN checkpoint_namespace_state namespace ON namespace.active_branch_id=branch.branch_id "
            "WHERE namespace.checkpoint_ns=? AND member.visible=1)) "
            "ORDER BY assembly.rowid DESC LIMIT 1",
            (excluding_assembly_id, excluding_assembly_id, execution_id, execution_id,
             session_id, thread_id, checkpoint_ns),
        ).fetchone()
        return None if row is None else required_text(row[0], field="assembly_id")

    def _read_context_assembly_connection(
        self, connection: sqlite3.Connection, session_id: str, thread_id: str,
        *, assembly_id: str, checkpoint_ns: str,
        registration: ContextPlanRegistration | None = None,
        validated_predecessors: _ValidatedPredecessors | None = None,
    ) -> tuple[ContextAssemblySnapshot, DetailRef | None]:
        snapshot, header_ref, registration = self._read_context_assembly_header(
            connection, session_id, thread_id, assembly_id=assembly_id,
            registration=registration,
            validated_predecessors=validated_predecessors,
        )
        self._validate_context_assembly_manifest(
            connection,
            snapshot,
            registration=registration,
            header_detail_ref=optional_detail_ref_key(header_ref),
            checkpoint_ns=checkpoint_ns,
        )
        return snapshot, header_ref

    def _read_context_assembly_header(
        self, connection: sqlite3.Connection, session_id: str, thread_id: str,
        *, assembly_id: str,
        registration: ContextPlanRegistration | None = None,
        validated_predecessors: _ValidatedPredecessors | None = None,
    ) -> tuple[ContextAssemblySnapshot, DetailRef | None, ContextPlanRegistration]:
        """精确校验封存前驱的身份和 registry hash，不递归展开历史前驱链。

        session_id/thread_id 是当前目标物理存储 owner，historical_owner 是
        snapshot 保留的原执行 scope；binding 仅核准历史 scope，不定位源库。
        """
        self._storage._require_current_rollout_format(connection)
        # header 只核标量身份；完整 snapshot 正文由下方 registry 唯一读取和校验，
        # 避免冷读或前驱检查把随历史增长的同一份 manifest 重复取回 Python。
        row = connection.execute(
            "SELECT status, plan_id, plan_hash, request_hash, turn_id, execution_id, history_view_revision, source_overlay_epoch, detail_ref, session_id, thread_id FROM context_assemblies WHERE assembly_id = ?",
            (assembly_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"context assembly 不存在: {assembly_id}")
        historical_owner = (
            required_text(row[9], field="context_assemblies.session_id"),
            required_text(row[10], field="context_assemblies.thread_id"),
        )
        require_historical_scope(
            connection, *historical_owner, current_owner=(session_id, thread_id),
        )
        status = required_text(row[0], field="status")
        if status not in {"sealed", "terminal"}:
            raise RuntimeError(
                f"context assembly manifest status 非法或未封存: {assembly_id}"
            )
        # 只允许同一 SQLite 读快照的 caller 传入刚完成冷校验的 registry；
        # header/detail/selection 的完整 reader 校验仍在本次连接内完成。
        if registration is None:
            registration = read_registration(
                connection, *historical_owner, required_text(row[1], field="plan_id"),
                validated_predecessors=validated_predecessors,
            )
        if (registration.session_id, registration.thread_id, registration.draft.plan_id) != (
            *historical_owner, row[1],
        ):
            raise RuntimeError(f"source-mismatch: context assembly registry owner 不一致: {assembly_id}")
        snapshot = registration.sealed_snapshot
        if snapshot is None:
            raise RuntimeError(f"source-mismatch: context assembly 的 plan 尚未 sealed: {assembly_id}")
        if (snapshot.assembly_id, snapshot.session_id, snapshot.thread_id) != (
            assembly_id,
            *historical_owner,
        ):
            raise RuntimeError(f"context assembly identity 不一致: {assembly_id}")
        persisted_identity = (
            required_text(row[1], field="plan_id"),
            required_text(row[2], field="plan_hash"),
            required_text(row[3], field="request_hash"),
            optional_text(row[4], field="turn_id"),
            required_text(row[5], field="execution_id"),
            non_negative_int(row[6], field="history_view_revision"),
            non_negative_int(row[7], field="source_overlay_epoch"),
        )
        if persisted_identity != (
            snapshot.plan_id,
            snapshot.plan_hash,
            snapshot.request_hash,
            snapshot.turn_id,
            snapshot.execution_id,
            snapshot.history_view_revision,
            snapshot.source_overlay_epoch,
        ):
            raise RuntimeError(
                f"context assembly header 与 snapshot 不一致: {assembly_id}"
            )
        header_key = optional_text(row[8], field="detail_ref")
        header_ref = detail_ref_from_key(header_key) if header_key is not None else None
        if header_ref is not None:
            header_ref.require_owner(*historical_owner, assembly_id)
        return snapshot, header_ref, registration


    @staticmethod
    def _list_context_assembly_ids_connection(
        connection: sqlite3.Connection, *, turn_id: str | None,
    ) -> tuple[str, ...]:
        query = (
            "SELECT assembly_id FROM context_assemblies "
            "WHERE status IN ('sealed','terminal')"
        )
        params: tuple[object, ...] = ()
        if turn_id is not None:
            query += " AND turn_id = ?"
            params = (turn_id,)
        query += " ORDER BY rowid"
        return tuple(
            required_text(row[0], field="assembly_id")
            for row in connection.execute(query, params)
        )

    def list_context_assembly_ids(
        self,
        session_id: str,
        thread_id: str,
        *,
        turn_id: str | None = None,
        checkpoint_ns: str = "",
    ) -> tuple[str, ...]:
        """在当前提交边界内列 ID；命中后由完整 reader 校验正文及 manifest。"""
        with self._storage.open_read_snapshot(session_id, thread_id, checkpoint_ns) as snapshot:
            return self._list_context_assembly_ids_connection(snapshot.connection, turn_id=turn_id)

    def list_context_assemblies(
        self,
        session_id: str,
        thread_id: str,
        *,
        turn_id: str | None = None,
        checkpoint_ns: str = "",
    ) -> tuple[ContextAssemblySnapshot, ...]:
        """按 immutable creation order 返回已提交 assembly。"""
        with self._storage.open_read_snapshot(session_id, thread_id, checkpoint_ns) as snapshot:
            return tuple(
                self._read_context_assembly_connection(
                    snapshot.connection, session_id, thread_id,
                    assembly_id=assembly_id,
                    checkpoint_ns=checkpoint_ns,
                )[0]
                for assembly_id in self._list_context_assembly_ids_connection(snapshot.connection, turn_id=turn_id)
            )

    def list_context_assembly_summaries(
        self, session_id: str, thread_id: str,
    ) -> tuple[SessionContextAssemblySummary, ...]:
        """列表仅核封存清单及归属；完整正文由详情和完整读取校验。"""
        summaries = []
        fields = (
            "assembly_id", "session_id", "thread_id", "plan_id", "plan_hash",
            "request_hash", "turn_id", "execution_id", "history_view_revision",
            "source_overlay_epoch",
        )
        with self._storage.open_read_snapshot(session_id, thread_id, "") as snapshot:
            connection = snapshot.connection
            for row in connection.execute(
                "SELECT snapshot_json,assembly_id,session_id,thread_id,plan_id,plan_hash,"
                "request_hash,turn_id,execution_id,history_view_revision,source_overlay_epoch "
                "FROM context_assemblies WHERE status IN ('sealed','terminal') ORDER BY rowid",
            ):
                manifest = read_snapshot_manifest(row[0])
                require_historical_scope(connection, row[2], row[3], current_owner=(session_id, thread_id))
                exact_row(
                    (*row[1:], manifest["format_version"], manifest["sealed"], manifest["plan_state"]),
                    (*(manifest[field] for field in fields), 2, True, "sealed"),
                    field="context assembly summary header",
                )
                selection = manifest["selection"]
                if not isinstance(selection, list):
                    raise TypeError("context assembly summary selection 必须是 array")
                summaries.append(SessionContextAssemblySummary(
                    assembly_id=required_text(row[1], field="assembly_id"),
                    session_id=required_text(row[2], field="session_id"),
                    plan_id=required_text(row[4], field="plan_id"),
                    history_view_revision=non_negative_int(row[9], field="history_view_revision"),
                    source_overlay_epoch=non_negative_int(row[10], field="source_overlay_epoch"),
                    selection_count=len(selection),
                    target_format=required_text(manifest["target_format"], field="target_format"),
                ))
        return tuple(summaries)


__all__ = ["ContextAssemblyReaderMixin"]
