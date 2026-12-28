"""派生输入及完整结果沿原 rollout／detail／retention owner 保存和读取。"""

from __future__ import annotations

import sqlite3
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from datetime import datetime

from app.core.sqlite_state import utc_now_text
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.compaction import FrozenSummaryResult, summary_output_text
from app.domain.itemized.derived_execution import (
    DEFAULT_COMPOSER_PREDICTION_HISTORY,
    BoundedDerivedText,
    ComposerPredictionHistoryPolicy,
    ComposerPredictionSource,
    DerivedUsage,
    FrozenDerivedInput,
)
from app.domain.itemized.dispatch_ref import SealedContextDispatchRef
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.execution_admission import DerivedExecutionReference
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.identity.refs import ContextRef, ref_identity
from app.domain.itemized.plans.contributions import ContextContribution
from app.domain.itemized.serde.registry import parse_frozen_context_ref
from app.services.infrastructure.rollout_context.assembly.detail_identity import (
    detail_ref_from_key,
    detail_ref_key,
)
from app.services.infrastructure.rollout_context.assembly.manifest import (
    _frozen_source_refs,
)
from app.services.infrastructure.rollout_context.assembly.reader import (
    read_committed_assembly_manifest,
)
from app.services.infrastructure.rollout_context.runtime.derived_compiler import (
    closed_source_boundaries,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutReadSnapshot,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text,
)


class DerivedExecutionOwnerMixin:
    def read_composer_prediction_source(
        self, session_id: str, thread_id: str, *, turn_id: str, job_id: str,
        policy: ComposerPredictionHistoryPolicy = DEFAULT_COMPOSER_PREDICTION_HISTORY,
    ) -> ComposerPredictionSource | None:
        return self._storage.storage.read_composer_prediction_source(
            session_id, thread_id, turn_id=turn_id, job_id=job_id, policy=policy,
        )

    def derived_source_positions(
        self, read: RolloutReadSnapshot, assembly: ContextAssemblySnapshot, *, view_id: str, refs: Sequence[ContextRef],
    ) -> dict[str, int]:
        """按冻结 view 的实际 cut 筛选已封存来源，并计算其在派生正文中的插入点。"""
        _, root_ids = _frozen_source_refs(assembly)
        # 调用方已在同一快照核验封存 manifest；此处只取已核验的来源位置字段。
        frontiers = read.connection.execute(
            "SELECT ref_id,source_cut_position_kind,source_cut_item_id FROM context_assembly_explicit_selections "
            "WHERE assembly_id=? AND ref_type='request_only' AND source_cut_position_kind IS NOT NULL",
            (assembly.assembly_id,),
        ).fetchall()
        item_ids = [ref.ref_id for ref in refs]
        lookup = dict.fromkeys((*item_ids, *(item_id for _, _, item_id in frontiers if item_id is not None)))
        positions = {
            item_id: (logical, context) for item_id, logical, context in read.connection.execute(
                "SELECT member.item_id,member.logical_item_ordinal,member.context_ordinal "
                "FROM json_each(?) target CROSS JOIN context_membership_item_ids member ON member.item_id=target.value "
                "CROSS JOIN context_view_item_blocks blocks ON blocks.block_id=member.block_id "
                "WHERE blocks.view_id=? AND member.visible=1 AND member.source_kind='canonical'",
                (canonical_json_text(list(lookup)), view_id),
            )
        }
        context_ordinals = [positions[item_id][1] for item_id in item_ids]
        if any(ordinal is None for ordinal in context_ordinals) or context_ordinals != sorted(context_ordinals):
            raise ValueError("derived-source-mismatch: 冻结派生范围不属于源 view 的有效顺序")
        cutoff_logical, cutoff_context = positions[item_ids[-1]]
        selected = {}
        for ref_id, kind, item_id in frontiers:
            if kind == "start":
                selected[ref_id] = 0
                continue
            if item_id not in positions:
                continue
            logical, ordinal = positions[item_id]
            if ordinal is None:
                # 压缩已覆盖的来源锚点仍有逻辑历史位置，根指令可以继续追溯。
                if ref_id in root_ids and refs[-1].semantic_kind != "compaction_summary" and logical < cutoff_logical:
                    selected[ref_id] = 0
                continue
            if ordinal < cutoff_context or ordinal == cutoff_context and ref_id in root_ids:
                selected[ref_id] = bisect_right(context_ordinals, ordinal)
        return selected

    def freeze_derived_input(
        self, session_id: str, thread_id: str, *, task_id: str, plan_id: str,
        instruction: str, allowed_tool_ids: tuple[str, ...], deadline: datetime,
        max_model_calls: int, submission_hash: str, model_plan: Mapping[str, object],
        item_ids: Sequence[str] | None = None, checkpoint_ns: str = "",
        initial_sources: tuple[ContextContribution, ...] = (),
        gateway_id: str | None = None,
        initial_tool_set: ToolSetSnapshot | None = None,
        bounded_text: BoundedDerivedText | None = None,
    ) -> DetailRef:
        """同键只冻结一次；后续父 append、默认值及当前时间不改写已受理输入。"""
        retention_id = f"derived-input:{plan_id}"
        shared_text = bounded_text is not None and self._storage.storage.fork_source_view_is_inherited(
            session_id, thread_id, bounded_text.view_id,
        )
        if item_ids is None and (bounded_text is None or bounded_text.view_id is None or shared_text):
            self._storage.storage.initialize_empty_source(session_id, thread_id, checkpoint_ns)
        with self._context_reader.open_snapshot(session_id, thread_id, checkpoint_ns) as read:
            existing = read.connection.execute(
                "SELECT reference_id FROM retention_refs WHERE retention_id=?", (retention_id,),
            ).fetchone()
            if existing is None and bounded_text is not None:
                source_view_id = bounded_text.view_id or self._storage.checkpoints.active_view_id(read)
                source_assembly_id, summary, refs = None, None, ()
                if not shared_text and read.connection.execute(
                    "SELECT 1 FROM context_views WHERE view_id=?", (source_view_id,),
                ).fetchone() is None:
                    raise ValueError("有界派生来源视图不可用")
            elif existing is None:
                source_view_id = self._storage.checkpoints.active_view_id(read)
                source_assembly_id = self._storage.assemblies._latest_context_assembly_id_connection(
                    read.connection, session_id, thread_id, checkpoint_ns=checkpoint_ns,
                )
                shared_owners: dict[str, tuple[str, str]] = {}
                items = self._storage.checkpoints.committed_context_items(
                    read, predecessor=None, include_pending_notices=False, shared_owners=shared_owners,
                )
                if item_ids is not None:
                    wanted = tuple(item_ids)
                    wanted_ids = set(wanted)
                    selected = tuple(item for item in items if item.item_id in wanted_ids)
                    if tuple(item.item_id for item in selected) != wanted:
                        raise ValueError("derived-source-mismatch: 显式来源不是当前 view 的有序 selection")
                    items = selected
                boundaries = closed_source_boundaries(items)
                source_size = boundaries[-1] if boundaries else 0
                if (source_size == 0 and (items or item_ids is not None)
                        or item_ids is not None and source_size != len(item_ids)):
                    raise ValueError("derived-source-unavailable: 来源没有合法闭合前缀")
                items = items[:source_size]
                if not items:
                    source_assembly_id = None
                owners = {row[0]: row[1:] for row in read.connection.execute(
                    "SELECT item.item_id,COALESCE(execution.session_id,turn.session_id,?),"
                    "COALESCE(execution.thread_id,turn.thread_id,?) FROM item_catalog item "
                    "LEFT JOIN executions execution ON execution.execution_id=item.execution_id "
                    "LEFT JOIN turn_records turn ON turn.turn_id=item.turn_id "
                    "WHERE item.item_id IN (SELECT value FROM json_each(?))",
                    (session_id, thread_id, canonical_json_text([item.item_id for item in items])),
                )}
                owners.update(shared_owners)
                refs = tuple(ContextRef.canonical_item(item, session_id=owners[item.item_id][0],
                                                       thread_id=owners[item.item_id][1]) for item in items)
                summary = self._storage.compactions.select_ready_for_refs(
                    read.connection, session_id, thread_id, refs, checkpoint_ns=checkpoint_ns,
                ) if refs else None
        if existing is not None:
            ref = detail_ref_from_key(existing[0])
            frozen = self.read_derived_input(session_id, thread_id, ref, checkpoint_ns=checkpoint_ns)
            if (frozen.task_id, frozen.submission_hash) != (task_id, submission_hash):
                raise ValueError("derived-input-conflict: 幂等身份已绑定不同显式输入")
            return ref
        frozen = FrozenDerivedInput(
            task_id, plan_id, session_id, thread_id, checkpoint_ns, source_view_id, source_assembly_id,
            refs, instruction, allowed_tool_ids, deadline, max_model_calls, submission_hash, model_plan,
            initial_sources=initial_sources if source_assembly_id is None else (),
            summary_result_ref=None if summary is None else summary.result_ref,
            gateway_id=gateway_id,
            initial_tool_set=initial_tool_set if source_assembly_id is None else None,
            bounded_text=bounded_text,
        )
        # 详情 store 会用 assembly_id 作目录名。带冒号的保留键只用于 SQLite。
        prepared = self._detail_store.prepare(
            session_id=session_id, thread_id=thread_id, assembly_id=f"derived-input-{plan_id}",
            detail_kind="derived_input", retention_class="request_replay", visibility="internal",
            detail=frozen.to_dict(), required=True, sensitive=True, checkpoint_ns=checkpoint_ns,
        )
        with self._storage.storage.write_connection(session_id, thread_id, checkpoint_ns, history_prune=True) as connection:
            connection.execute("BEGIN IMMEDIATE")
            # 同键并发只发布一个赢家；其它请求不发布临时正文或补造另一份计划。
            existing = connection.execute(
                "SELECT reference_id FROM retention_refs WHERE retention_id=?", (retention_id,),
            ).fetchone()
            if existing is not None:
                ref = detail_ref_from_key(existing[0])
            else:
                if frozen.source_assembly_id is not None and connection.execute(
                    "SELECT 1 FROM context_assemblies WHERE assembly_id=? AND replay_retired_at IS NULL",
                    (frozen.source_assembly_id,),
                ).fetchone() is None:
                    raise ValueError("derived-source-unavailable: 冻结派生输入的请求已退役")
                self._storage.assemblies._register_context_plan_detail(
                    connection, prepared, session_id=session_id, thread_id=thread_id, checkpoint_ns=checkpoint_ns,
                )
                ref = prepared.record.detail_ref
                connection.execute(
                    "INSERT INTO retention_refs(retention_id,reference_kind,reference_id,target_view_id,owner_session_id,status,created_at) "
                    "VALUES (?,'derived_input',?,?,?,'active',?)",
                    (retention_id, detail_ref_key(ref), None if shared_text else source_view_id, session_id, utc_now_text()),
                )
                if frozen.summary_result_ref is not None:
                    connection.execute(
                        "INSERT INTO retention_refs(retention_id,reference_kind,reference_id,target_view_id,owner_session_id,status,created_at) "
                        "VALUES (?,'derived_summary',?,?,?,'active',?)",
                        (f"{retention_id}:summary", detail_ref_key(frozen.summary_result_ref), source_view_id, session_id, utc_now_text()),
                    )
                self._storage.storage._commit_connection(connection)
        stored = self.read_derived_input(session_id, thread_id, ref, checkpoint_ns=checkpoint_ns)
        if (stored.task_id, stored.submission_hash) != (task_id, submission_hash):
            raise ValueError("derived-input-conflict: 幂等身份已绑定不同显式输入")
        return ref

    def read_derived_input(
        self, session_id: str, thread_id: str, detail_ref: DetailRef, *, checkpoint_ns: str = "",
        connection: sqlite3.Connection | None = None,
    ) -> FrozenDerivedInput:
        detail_ref.require_owner(session_id, thread_id)
        with self._storage.storage.read_connection(session_id, thread_id, checkpoint_ns, connection=connection) as reader:
            record = self._storage.assemblies.get_context_plan_detail(
                session_id, thread_id, detail_ref=detail_ref, checkpoint_ns=checkpoint_ns, connection=reader,
            )
            if (record.detail_kind, record.retention_class) != ("derived_input", "request_replay"):
                raise ValueError("source-mismatch: 引用不是派生输入")
            value = self._detail_store.read(
                session_id=session_id, thread_id=thread_id, record=record, include_sensitive=True, connection=reader,
            )
        frozen = FrozenDerivedInput.from_dict(value["detail"])
        if (frozen.session_id, frozen.thread_id, frozen.checkpoint_ns) != (session_id, thread_id, checkpoint_ns):
            raise ValueError("source-mismatch: 冻结派生输入归属不符")
        return frozen

    def _active_derived_source_assemblies(
        self, connection: sqlite3.Connection, session_id: str, thread_id: str,
    ) -> set[str]:
        """只保护冻结输入实际引用的请求，缺失或错绑的输入不能作为释放依据。"""
        sources: set[str] = set()
        for retention_id, owner, key, namespace in connection.execute(
            "SELECT ref.retention_id,ref.owner_session_id,ref.reference_id,detail.checkpoint_ns "
            "FROM retention_refs ref LEFT JOIN context_plan_details detail ON detail.detail_ref=ref.reference_id "
            "WHERE ref.status='active' AND ref.reference_kind='derived_input'",
        ):
            if owner != session_id or namespace is None:
                raise ValueError(f"source-mismatch: 派生输入保留引用缺失或归属不符: {retention_id}")
            ref = detail_ref_from_key(key)
            frozen = self.read_derived_input(
                session_id, thread_id, ref, checkpoint_ns=namespace, connection=connection,
            )
            if retention_id != f"derived-input:{frozen.plan_id}":
                raise ValueError(f"source-mismatch: 派生输入保留引用与计划不符: {retention_id}")
            if frozen.source_assembly_id is not None:
                sources.add(frozen.source_assembly_id)
        return sources

    def release_derived_input(self, session_id: str, thread_id: str, *, plan_id: str, checkpoint_ns: str = "") -> None:
        """终态解除来源 view 占用；不可变输入引用仍服务原任务查询和对账。"""
        with self._storage.storage.write_connection(session_id, thread_id, checkpoint_ns, history_prune=True) as connection:
            connection.execute("UPDATE retention_refs SET status='released' WHERE retention_id IN (?,?) AND reference_kind IN ('derived_input','derived_summary')",
                               (f"derived-input:{plan_id}", f"derived-input:{plan_id}:summary"))
            self._storage.storage._commit_connection(connection)

    def discard_derived_input(self, session_id: str, thread_id: str, *, plan_id: str, checkpoint_ns: str = "") -> None:
        """尚未登记任务时撤销临时引用，详情沿原 GC 回收，同键可重新准入。"""
        with self._storage.storage.write_connection(session_id, thread_id, checkpoint_ns, history_prune=True) as connection:
            connection.execute("DELETE FROM retention_refs WHERE retention_id IN (?,?) AND reference_kind IN ('derived_input','derived_summary')",
                               (f"derived-input:{plan_id}", f"derived-input:{plan_id}:summary"))
            self._storage.storage._commit_connection(connection)

    def read_derived_summary(self, frozen: FrozenDerivedInput) -> FrozenSummaryResult | None:
        """读取首次选中的不可变结果，不再询问当前 ready 候选或猜测历史正文。"""
        ref = frozen.summary_result_ref
        if ref is None:
            return None
        session, thread, namespace = frozen.session_id, frozen.thread_id, frozen.checkpoint_ns
        with self._storage.storage.open_read_snapshot(session, thread, namespace) as snapshot:
            record = self._storage.assemblies.get_context_plan_detail(
                session, thread, detail_ref=ref, checkpoint_ns=namespace, snapshot=snapshot,
            )
            if (record.detail_kind, record.retention_class) != ("compaction_result", "compaction_candidate"):
                raise ValueError("source-mismatch: 派生冻结摘要不是原候选结果")
            body = self._detail_store.read(
                session_id=session, thread_id=thread, record=record, include_sensitive=True, snapshot=snapshot,
            )["detail"]
            outputs = tuple(parse_frozen_context_ref(value) for value in body["output_refs"])
            items = self._storage.storage.read_ref_items(
                session, thread, refs=outputs, checkpoint_ns=namespace, snapshot=snapshot,
            )
        if any(ContextRef.canonical_item(items[ref_identity(ref)], session_id=ref.session_id, thread_id=ref.thread_id) != ref
               for ref in outputs):
            raise ValueError("source-mismatch: 派生冻结摘要的输出内容已改变")
        text = "".join(summary_output_text(items[ref_identity(ref)]) for ref in outputs)
        return FrozenSummaryResult(text=text, dispatch_ref=SealedContextDispatchRef.from_dict(body["dispatch_ref"]),
                                   result_ref=ref, output_refs=outputs,
                                   coverage=tuple(parse_frozen_context_ref(value) for value in body["coverage"]))

    def derived_usage(self, frozen: FrozenDerivedInput, execution_id: str) -> DerivedUsage | None:
        with self._storage.storage.read_connection(frozen.session_id, frozen.thread_id, frozen.checkpoint_ns) as connection:
            row = connection.execute(
                "SELECT job_id, COALESCE(started_at,created_at) FROM executions WHERE session_id=? AND thread_id=? AND execution_id=?",
                (frozen.session_id, frozen.thread_id, execution_id),
            ).fetchone()
            if row is None:
                return None
            tokens = self._storage.executions.execution_tokens(connection, execution_id)
        reference = self.derived_execution_reference(frozen.session_id, thread_id=frozen.thread_id, execution_id=execution_id)
        if reference != DerivedExecutionReference(frozen.task_id, frozen.plan_id):
            raise RuntimeError("派生用量与原执行准入不一致")
        return DerivedUsage(execution_id, row[0], datetime.fromisoformat(row[1]), tokens)

    def _derived_result_dispatch_for_retirement(
        self, connection: sqlite3.Connection, session_id: str, thread_id: str, *,
        assembly_id: str, execution_id: str,
    ) -> SealedContextDispatchRef | None:
        """只保留原派生任务最终输出所需的派发回执。"""
        result = connection.execute(
            "SELECT call.model_call_id, detail.checkpoint_ns "
            "FROM executions owner JOIN model_calls call ON call.model_call_id=owner.last_model_call_id "
            "JOIN storage_commits admission ON admission.subject_id=owner.execution_id "
            "AND admission.commit_kind='execution_admission' AND admission.status='committed' "
            "AND admission.idempotency_key='internal-admission:'||owner.admission_idempotency_key "
            "JOIN retention_refs input ON input.retention_id='derived-input:'||"
            "json_extract(admission.metadata_json,'$.request_input.reference.plan_id') "
            "JOIN context_plan_details detail ON detail.detail_ref=input.reference_id "
            "WHERE owner.execution_id=? AND owner.outcome='completed' "
            "AND call.assembly_id=? AND call.outcome='completed'",
            (execution_id, assembly_id),
        ).fetchone()
        if result is None:
            return None
        model_call_id, checkpoint_ns = result
        snapshot, _ = self._storage.assemblies._read_context_assembly_connection(
            connection, session_id, thread_id, assembly_id=assembly_id, checkpoint_ns=checkpoint_ns,
        )
        return self.issue_context_dispatch_ref(
            snapshot, attempt_key=snapshot.plan_id, callback_model_call_id=model_call_id, checkpoint_ns=checkpoint_ns,
        )

    def completed_derived_result(
        self, session_id: str, thread_id: str, execution_id: str, *, checkpoint_ns: str = "",
    ) -> dict[str, object] | None:
        """只有 execution 完整收敛才是任务答案；单次工具或模型输出不冒充完整结果。"""
        with self._storage.storage.read_connection(session_id, thread_id, checkpoint_ns) as connection:
            row = connection.execute(
                "SELECT outcome,last_model_call_id FROM executions WHERE session_id=? AND thread_id=? AND execution_id=?",
                (session_id, thread_id, execution_id),
            ).fetchone()
            if row is None or row[0] != "completed":
                return None
            if row[1] is None:
                raise RuntimeError("已完成派生 execution 缺少最终模型调用")
            model_call_id = row[1]
            assembly = connection.execute(
                "SELECT call.assembly_id,assembly.replay_retired_at FROM model_calls call "
                "JOIN context_assemblies assembly ON assembly.assembly_id=call.assembly_id "
                "AND assembly.execution_id=call.execution_id AND assembly.session_id=call.session_id AND assembly.thread_id=call.thread_id "
                "WHERE call.model_call_id=? AND call.execution_id=? AND call.outcome='completed'",
                (model_call_id, execution_id),
            ).fetchone()
            if assembly is None:
                raise RuntimeError("派生完整输出缺少原模型调用")
            assembly_id, retired_at = assembly
            if retired_at is None:
                snapshot, _ = self._storage.assemblies._read_context_assembly_connection(
                    connection, session_id, thread_id, assembly_id=assembly_id, checkpoint_ns=checkpoint_ns,
                )
                dispatch = self.issue_context_dispatch_ref(snapshot, attempt_key=snapshot.plan_id,
                                                           callback_model_call_id=model_call_id, checkpoint_ns=checkpoint_ns)
            else:
                manifest = read_committed_assembly_manifest(connection, session_id, thread_id, assembly_id=assembly_id)
                dispatch = SealedContextDispatchRef.from_dict(manifest["retired_result_dispatch"])
                if (dispatch.session_id, dispatch.thread_id, dispatch.execution_id, dispatch.checkpoint_ns,
                        dispatch.turn_id, dispatch.assembly_id, dispatch.callback_model_call_id, dispatch.sealed_model_call_id,
                        dispatch.attempt_key, dispatch.plan_hash, dispatch.request_hash) != (
                    manifest["session_id"], manifest["thread_id"], execution_id, checkpoint_ns, manifest["turn_id"],
                    assembly_id, model_call_id, manifest["model_call_id"],
                    manifest["plan_id"], manifest["plan_hash"], manifest["request_hash"],
                ):
                    raise ValueError("source-mismatch: 退役派生结果的派发引用与原封存不一致")
            ids = tuple(row[0] for row in connection.execute(
                "SELECT item_id FROM item_catalog WHERE execution_id=? AND semantic_kind='assistant_output' "
                "AND status='completed' AND json_extract(projection_manifest_json,'$.projection_identity.model_call_id')=? "
                "ORDER BY item_sequence", (execution_id, model_call_id),
            ))
            outputs = self._storage.storage.read_items(session_id, thread_id, item_ids=ids,
                                                       checkpoint_ns=checkpoint_ns, connection=connection)
            if not outputs:
                raise RuntimeError("已完成派生 execution 缺少最终 canonical 文本结果")
        self.derived_execution_reference(session_id, thread_id=thread_id, execution_id=execution_id)
        return {"execution_id": execution_id, "dispatch_ref": dispatch.to_dict(),
                "output_refs": [ContextRef.canonical_item(output, session_id=session_id, thread_id=thread_id).to_dict() for output in outputs]}
