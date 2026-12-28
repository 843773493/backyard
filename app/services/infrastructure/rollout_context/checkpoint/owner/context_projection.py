"""Saver context projection 的 source/detail 校验 owner。"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass, replace

from langchain_core.messages import BaseMessage

from app.abstractions.session_context import SessionContextHistoryProjection
from app.agents.provider_capabilities import (
    ProviderCapability,
    ProviderInputRequirements,
)
from app.agents.providers.wire_finalize import ResponsesWireProfile
from app.core.failures import mark_public_failure
from app.domain.context_compaction import (
    ContextBudget,
    ContextCapacityError,
    InputTokenEstimate,
    ModelCapacity,
)
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.dispatch_ref import SealedContextDispatchRef
from app.domain.itemized.epoch.seal_binding import ContextSealBinding
from app.domain.itemized.hashing import (
    contribution_content_hash,
    contribution_content_hash_and_length,
    freeze_item_value,
    payload_content_length,
    sha256_jcs,
)
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.identity.refs import ContextRef, selection_ref_identity
from app.domain.itemized.plans.contributions import (
    ContextContribution,
    ContributionResolver,
)
from app.domain.itemized.plans.request import ContextRequestPlan
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.itemized.resource_activation import ResourceActivationSnapshotRef
from app.domain.itemized.serde.assembly import parse_context_selection_entry
from app.schemas.internal_v2.session_context import SessionContextResourceDTO
from app.services.infrastructure.rollout_context.assembly.reader import (
    read_committed_assembly_manifest,
)
from app.services.infrastructure.rollout_context.assembly.validation import (
    required_text,
)
from app.services.infrastructure.rollout_context.execution.terminal_helpers import (
    interrupted_tool_receipt,
)
from app.services.infrastructure.rollout_context.provider.target_projection import (
    ProjectionPrefix,
)
from app.services.infrastructure.rollout_context.runtime.composer import (
    ContextPlanComposer,
)
from app.services.infrastructure.rollout_context.runtime.detail_store import (
    DetailRecord,
    DetailUnavailableError,
    PreparedDetail,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
    RolloutReadSnapshot,
)
from app.services.mapping.itemized.projection import (
    ProjectionEvidence,
    build_projection_evidence,
)
from app.services.mapping.itemized.resource_activation import (
    project_sealed_resource_refs,
)


@dataclass(frozen=True, slots=True)
class ContextProjectionInput:
    """正式投影消费原快照，预算预览只需本次选集和前缀绑定。"""

    source: ContextAssemblySnapshot | ContextSealBinding
    plan: ContextRequestPlan
    resource_activation: ResourceActivationSnapshotRef | None
    omitted: tuple[tuple[str, ...], ...] = ()

    def projection_start(self, prefix: ProjectionPrefix | None) -> int:
        if prefix is None:
            return 0
        if prefix.selection_count > len(self.plan.refs):
            raise ValueError("目标选集短于投影前驱")
        # overlay 增量须与原 base 一起投影，不能把孤立 delta 当成独立计划。
        if any(ref.base_delta_role == "delta" for ref in self.plan.refs[prefix.selection_count:]):
            return 0
        return prefix.selection_count

    def select_preview(self, start: int) -> ContextProjectionInput:
        """预览只为尚未投影的部分分配临时选集。正式采用仍绑定完整计划。"""
        if isinstance(self.source, ContextAssemblySnapshot):
            return self
        plan = self.plan
        selected = ContextPlanComposer.select_plan(
            plan=plan, assembly_id=self.source.prefix.assembly_id, session_id=plan.session_id, thread_id=plan.thread_id,
            preview_start=start, omitted_ref_identities=self.omitted,
        )
        return replace(self, plan=selected)

    @property
    def assembly(self) -> ContextAssemblySnapshot:
        if not isinstance(self.source, ContextAssemblySnapshot):
            raise TypeError("预算预览没有正式封存记录")
        return self.source

    @property
    def seal_binding(self) -> ContextSealBinding | None:
        return self.source.seal_binding if isinstance(self.source, ContextAssemblySnapshot) else self.source


def native_with_evidence(
    native: dict[str, object], snapshot: ContextAssemblySnapshot,
    resource_refs: tuple[SessionContextResourceDTO, ...],
) -> dict[str, object]:
    """选集含正式 detail 身份，只在采用或读取快照时附加，复用已编码正文。"""
    return {
        **native,
        "assembly_id": snapshot.assembly_id,
        "session_id": snapshot.session_id,
        "plan_hash": snapshot.plan_hash,
        "selection": [entry.to_dict() for entry in snapshot.selection],
        "resource_refs": [ref.model_dump(mode="json") for ref in resource_refs],
    }


@dataclass(frozen=True, slots=True)
class ContextProjectionResult:
    """同一封存材料生成的请求、诊断和安全资源摘要；不新增历史成员。"""

    assembly: ContextAssemblySnapshot | None
    messages: list[BaseMessage]
    tools: list[dict[str, object]]
    losses: tuple[str, ...]
    native: dict[str, object] | None
    resource_refs: tuple[SessionContextResourceDTO, ...]
    plan: ContextRequestPlan
    has_attachment_projection: bool = False

    def evidence(self, projection: str) -> ProjectionEvidence:
        if self.assembly is None:
            raise ValueError("预算预览不能生成正式派发证据")
        return build_projection_evidence(
            self.assembly, projection=projection,
            losses=self.losses, resource_refs=self.resource_refs,
        )


@dataclass(frozen=True, slots=True)
class ProviderContextRequest:
    """封存前的同一次投影与最终发送正文；只在当前准备中使用。"""

    projection: ContextProjectionResult
    wire_request: dict[str, object]
    input_requirements: ProviderInputRequirements
    input_estimate: InputTokenEstimate | None = None
    projected_prefix: ProjectionPrefix | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "wire_request", freeze_item_value(self.wire_request))

    def require_capacity(self, capacity: ModelCapacity | None) -> None:
        if capacity is not None and capacity.capacity_known:
            budget = self.budget(capacity)
            if budget.exceeds_capacity:
                raise mark_public_failure(ContextCapacityError(budget))

    def budget(self, capacity: ModelCapacity) -> ContextBudget:
        """计数只消费本次最终正文；调用方提供与模型实例同快照的容量。"""
        from app.agents.providers.request_budget import estimate_wire_input
        from app.agents.providers.request_parameters import output_token_reservation

        reservation = output_token_reservation(
            self.wire_request, protocol="responses" if "input" in self.wire_request else "chat_completions",
        )
        # 派生摘要另有端点规划预留。普通请求只按最终发送的输出参数扣减窗口。
        if reservation is None and self.projection.plan.selection_policy == "derived_request":
            reservation = capacity.output_reservation_tokens
        if reservation != capacity.output_reservation_tokens:
            capacity = ModelCapacity(
                max_input_tokens=capacity.max_input_tokens, context_window=capacity.context_window,
                output_reservation_tokens=reservation,
            )
        return ContextBudget(capacity=capacity, estimate=self.input_estimate or estimate_wire_input(self.wire_request))


class ContextProjectionOwnerMixin:
    """负责已 seal plan 的正文来源校验和 assembly detail locator 绑定。"""

    @staticmethod
    def _require_context_plan_owner(
        session_id: str, thread_id: str, plan: ContextRequestPlan
    ) -> None:
        """先验证调用方的完整 SessionThread owner。"""
        if (plan.session_id, plan.thread_id) != (session_id, thread_id):
            raise ValueError(
                "source-mismatch: context plan session/thread owner 不一致: "
                f"plan=({plan.session_id},{plan.thread_id}), "
                f"requested=({session_id},{thread_id})"
            )

    def _require_context_plan_read_owner(
        self, session_id: str, thread_id: str, plan: ContextRequestPlan,
        checkpoint_ns: str, *, snapshot: RolloutReadSnapshot | None = None,
    ) -> None:
        """新计划必须属于当前 owner；封存历史只授权目标本地冻结 scope。"""
        if (plan.session_id, plan.thread_id) == (session_id, thread_id):
            return
        if plan.plan_state != "sealed":
            self._require_context_plan_owner(session_id, thread_id, plan)
        try:
            with self._storage.storage.read_connection(
                session_id, thread_id, checkpoint_ns, snapshot=snapshot,
            ) as connection:
                require_historical_scope(
                    connection, plan.session_id, plan.thread_id,
                    current_owner=(session_id, thread_id),
                )
        except RolloutNotMaterializedError as error:
            raise ValueError(
                "source-mismatch: target rollout is not materialized; "
                "frozen history scope cannot be authorized"
            ) from error

    def _validate_snapshot_sources(
        self, snapshot: ContextAssemblySnapshot, checkpoint_ns: str, *,
        items: Mapping[tuple[str, str, str], CanonicalItemRecord],
        prepared_details: tuple[PreparedDetail, ...] = (),
    ) -> None:
        """校验已选正文；摘要候选同时核对冻结的 canonical 来源。"""
        from app.services.mapping.itemized.selection import resolve_selected_item

        entries = tuple(
            entry
            for entry in snapshot.selection
            if entry.ref.ref_type == "canonical_item" and (
                entry.included or snapshot.selection_policy == "derived_request"
            )
        )
        for entry in entries:
            resolve_selected_item(entry, items)
        self._request_content_for_plan(
            snapshot.session_id,
            snapshot.thread_id,
            checkpoint_ns,
            snapshot.as_sealed_plan(),
            None,
            prepared_details=prepared_details,
        )

    def project_context_plan_to_native(
        self,
        session_id: str,
        thread_id: str,
        plan: ContextRequestPlan,
        *,
        checkpoint_ns: str = "",
    ) -> dict[str, object]:
        """按已提交 selection 编码当前目标 Responses input；历史 wire 使用专用读取入口。"""
        snapshot, items, request_content = self._read_committed_context_projection(
            session_id, thread_id, plan,
            checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
        )
        _, native = self._project_native_context(
            session_id, thread_id, snapshot, items, request_content,
            resource_refs=(project_sealed_resource_refs(snapshot.resource_activation)
                           if snapshot.resource_activation is not None else ()),
        )
        return native

    def _read_committed_context_projection(
        self,
        session_id: str,
        thread_id: str,
        expected: ContextRequestPlan | SealedContextDispatchRef | str,
        *,
        checkpoint_ns: str,
        request_only_content: Mapping[str, object] | None = None,
        include_request_only: bool = True,
    ) -> tuple[ContextProjectionInput, dict[tuple[str, str, str], CanonicalItemRecord], dict[str, object]]:
        """一次 fresh authority 读取冻结投影材料，关闭连接后才运行各 projector。"""
        if isinstance(expected, ContextRequestPlan) and (expected.plan_state != "sealed" or expected.assembly_id is None):
            self._require_context_plan_owner(session_id, thread_id, expected)
            raise ValueError("context plan 未 sealed，不能进入 projector")
        with ExitStack() as cleanup:
            try:
                read_snapshot = cleanup.enter_context(self._storage.storage.open_read_snapshot(
                    session_id, thread_id, checkpoint_ns,
                ))
            except RolloutNotMaterializedError as error:
                if not isinstance(expected, str) and (expected.session_id, expected.thread_id) != (session_id, thread_id):
                    raise ValueError(
                        "source-mismatch: target rollout is not materialized; "
                        "frozen history scope cannot be authorized"
                    ) from error
                raise
            # 历史 owner 的准入与 assembly/正文共用下面这一个冻结快照；
            # 提前另开快照只做归属预检，会重复读取和校验同一份冻结材料。
            committed_snapshot = self._committed_context_snapshot(
                expected,
                snapshot=read_snapshot,
            )
            committed = committed_snapshot.plan
            refs = [
                entry.ref
                for entry in committed.selection
                if (entry.included or committed.selection_policy == "derived_request")
                and isinstance(entry.ref, ContextRef)
                and entry.ref.ref_type == "canonical_item"
            ]
            request_content = (
                self._request_content_for_plan(
                    session_id, thread_id, checkpoint_ns, committed, request_only_content,
                    snapshot=read_snapshot,
                )
                if include_request_only else {}
            )
            items = self._storage.storage.read_ref_items(
                session_id, thread_id, checkpoint_ns=checkpoint_ns, refs=refs,
                snapshot=read_snapshot,
            )
        return committed_snapshot, items, request_content

    def _project_native_context(
        self,
        session_id: str,
        thread_id: str,
        context: ContextProjectionInput,
        items: Mapping[tuple[str, str, str], CanonicalItemRecord],
        request_content: Mapping[str, object],
        *, resource_refs: tuple[SessionContextResourceDTO, ...],
        wire_profile: ResponsesWireProfile | None = None,
        projected_prefix: ProjectionPrefix | None = None,
        omitted_required: set[ProviderCapability] | None = None,
    ) -> tuple[list[BaseMessage] | None, dict[str, object]]:
        """只消费本次读取的材料，不自行重读或重新选择 context。"""
        from app.services.infrastructure.rollout_context.provider.native_request import (
            project_native_context,
        )

        messages, native = project_native_context(
            context.plan, items, request_content,
            seal_binding=context.seal_binding, projected_prefix=projected_prefix,
            attachment_projector=lambda payload: self._storage.attachment_projection.project_attachment_payload(session_id, thread_id, payload),
            target_source=wire_profile.model_source if wire_profile is not None else None,
            target_capabilities=wire_profile.replay_capabilities() if wire_profile is not None else frozenset(),
            omitted_required=omitted_required,
        )
        # 仅正式投影公开封存证据，预览只消费 native request 和损失。
        if isinstance(context.source, ContextAssemblySnapshot):
            native = native_with_evidence(native, context.source, resource_refs)
        return messages, native

    def read_context_assembly_history(
        self,
        session_id: str,
        thread_id: str,
        assembly_id: str,
        *,
        checkpoint_ns: str = "",
    ) -> SessionContextHistoryProjection:
        """按 ID 从一次权威读取返回 assembly、history、loss 与封存资源。"""
        committed, items, content = self._read_committed_context_projection(
            session_id, thread_id, required_text(assembly_id, field="assembly_id"),
            checkpoint_ns=self.context_owner_namespace(checkpoint_ns),
            include_request_only=False,
        )
        projection = self._project_context_projection(
            session_id, thread_id, committed, items, content,
            include_runtime_notices=False, include_summaries=False, target_format=None,
            include_request_only=False, collect_capability_losses=True,
        )
        return SessionContextHistoryProjection(
            assembly=committed.assembly, messages=projection.messages, losses=projection.losses,
            resource_activation=committed.resource_activation,
        )

    def _request_content_for_plan(
        self,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str,
        plan: ContextRequestPlan,
        explicit_content: Mapping[str, object] | None,
        *,
        prepared_details: tuple[PreparedDetail, ...] = (),
        snapshot: RolloutReadSnapshot | None = None,
    ) -> dict[str, object]:
        """从 assembly-bound detail 恢复正文；seal 只读显式冻结的内存值。"""
        self._require_context_plan_read_owner(
            session_id, thread_id, plan, checkpoint_ns, snapshot=snapshot,
        )
        if plan.plan_state != "sealed" or plan.assembly_id is None:
            raise ValueError("context plan 未 sealed，不能解析 request-only 正文")
        # sealed identity 不再读取可能属于其它 plan/revision 的实时 source cache。
        # 显式正文仅用于相等性校验，不能替代已提交或本次待提交的 detail。
        prepared_by_ref = {}
        for prepared in prepared_details:
            prepared.record.detail_ref.require_owner(session_id, thread_id, plan.assembly_id)
            if prepared.record.checkpoint_ns != checkpoint_ns:
                raise ValueError("source-mismatch: prepared detail namespace 不一致")
            if prepared.record.detail_ref in prepared_by_ref:
                raise ValueError("source-mismatch: prepared detail identity 重复")
            prepared_by_ref[prepared.record.detail_ref] = prepared
        result: dict[str, object] = {}
        # plan 已保证 contribution_id 唯一；同次恢复先索引，避免逐份 source 全表查找。
        contributions_by_id = {}
        for contribution in plan.contributions:
            contribution_id = contribution.contribution_id
            contributions_by_id[contribution_id] = contribution
            if contribution.body is not None:
                result.setdefault(contribution_id, contribution.body)
        if explicit_content is not None:
            result.update(explicit_content)
        selected_request_entries = {
            entry.ref.ref_id: entry
            for entry in plan.selection
            if entry.included
            and isinstance(entry.ref, ContextRef)
            and entry.ref.ref_type == "request_only"
        }
        selected_contribution_ids = {
            entry.contribution_id
            for entry in selected_request_entries.values()
            if entry.contribution_id is not None
        }
        # excluded/loss entry 只需保留 omission/loss，不应因为正文不可用而
        # 阻塞整个 plan；真正进入 wire 的 entry 才必须完成 source 校验。
        refs = {
            ref.ref_id: ref
            for ref in plan.refs
            if ref.ref_type == "request_only" and ref.ref_id in selected_request_entries
        }
        with ExitStack() as reads:
            fork_call_ids: list[str] = []
            historical_receipts = {}
            for ref_id, ref in refs.items():
                selection_entry = selected_request_entries[ref_id]
                body_key = selection_entry.contribution_id or ref_id
                if ref.availability != "available":
                    raise DetailUnavailableError(
                        f"detail-unavailable: request-only source unavailable: {ref_id}"
                    )
                detail_ref = selection_entry.detail_ref
                if not isinstance(detail_ref, DetailRef):
                    raise DetailUnavailableError(
                        f"detail-unavailable: sealed request-only 缺少 typed detail: {ref_id}"
                    )
                detail_ref.require_owner(plan.session_id, plan.thread_id, plan.assembly_id)
                prepared = prepared_by_ref.get(detail_ref)
                # 同一次正文恢复和合并来源核验只打开一个只读事务。
                # caller 提供的 snapshot 仅借用，自己的连接在成功或异常退出时统一释放。
                if prepared is None and snapshot is None:
                    snapshot = reads.enter_context(self._storage.storage.open_read_snapshot(
                        session_id, thread_id, checkpoint_ns,
                    ))
                detail_record = self._request_source_record(
                    session_id, thread_id, checkpoint_ns, detail_ref, ref,
                    prepared=prepared, snapshot=snapshot,
                )
                detail_envelope = (
                    self._detail_store.read_prepared(
                        prepared, include_sensitive=ref.protection != "public",
                    ) if prepared is not None else self._detail_store.read(
                        session_id=session_id, thread_id=thread_id, record=detail_record,
                        include_sensitive=ref.protection != "public",
                        snapshot=snapshot,
                    )
                )
                detail_body = detail_envelope.get("detail")
                if (
                    detail_body is None
                    or detail_envelope.get("protection") != ref.protection
                ):
                    raise DetailUnavailableError(
                        f"detail-unavailable: detail has no permitted body: {ref_id}"
                    )
                # 最终正文只从 sealed selection 的 detail 读取；source_ref 可以
                # 指向旧 assembly，但绝不能覆盖本 assembly 的最终 binding。
                if any(
                    key in result and result[key] != detail_body
                    for key in {ref_id, body_key}
                ):
                    raise ValueError(f"source-mismatch: request-only detail body: {ref_id}")
                result[ref_id] = detail_body
                result[body_key] = detail_body
                if ref.content_hash is None:
                    raise ValueError(f"source-mismatch: local request source 缺少 content_hash: {ref_id}")
                body = result[ref_id]
                # parser 已逐字节核验结构化长度和正文摘要；只比对同次读取的结果。
                # text 仍按原始 UTF-8 计长，不能拿 detail 的 JCS 长度替代。
                body_length = (
                    payload_content_length("text", body)
                    if ref.payload_kind == "text" else detail_record.length
                )
                contribution = (
                    contributions_by_id.get(selection_entry.contribution_id)
                    if selection_entry.contribution_id is not None else None
                )
                if (
                    contribution is not None
                    and contribution.source_revision != ref.source_revision
                ):
                    raise ValueError(
                        f"source-mismatch: request-only contribution source_revision: {ref_id}"
                    )
                body_hash = (
                    contribution_content_hash(contribution.contribution_kind, body)
                    if contribution is not None
                    else detail_envelope["detail_content_hash"]
                )
                expected_token = ref.content_hash
                actual_token = body_hash
                if body_length != ref.content_length or actual_token != expected_token:
                    raise ValueError(f"source-mismatch: request-only ref: {ref_id}")
                if contribution is not None and contribution.contribution_kind == "model_message":
                    if contribution.source_binding is None or contribution.source_binding.summary_result_ref != DetailRef.from_dict(body["result_ref"]):
                        raise ValueError("summary-source-mismatch: 合并结果与 typed source binding 不一致")
                    if snapshot is None:
                        snapshot = reads.enter_context(self._storage.storage.open_read_snapshot(
                            session_id, thread_id, checkpoint_ns,
                        ))
                    self.validate_summary_result_source(snapshot, body)
                if contribution is not None and contribution.is_tool_receipt:
                    call_id = contribution.tool_receipt_call_id(body)
                    if contribution.contribution_kind == "fork_tool_receipt":
                        fork_call_ids.append(call_id)
                    elif call_id in historical_receipts:
                        raise ValueError("source-mismatch: 历史工具回执缺少唯一声明身份")
                    else:
                        historical_receipts[call_id] = body
            if fork_call_ids or historical_receipts:
                if snapshot is None:
                    snapshot = reads.enter_context(self._storage.storage.open_read_snapshot(
                        session_id, thread_id, checkpoint_ns,
                    ))
                if fork_call_ids and (len(set(fork_call_ids)) != len(fork_call_ids)
                                      or self._context_reader.frozen_missing_tool_calls(snapshot, fork_call_ids) != set(fork_call_ids)):
                    raise ValueError("source-mismatch: 分支工具回执没有唯一冻结依据")
                damaged = {}
                for call, receipt in historical_receipts.items():
                    proof = {key: value for key, value in receipt.items() if key not in {"operation_id", "wait_result"}}
                    if "terminal_commit_id" in proof:
                        commit = int(proof["terminal_commit_id"])
                        if interrupted_tool_receipt(snapshot.connection, call, through_commit=commit) != proof:
                            raise ValueError("source-mismatch: 中断工具回执缺少原终态提交")
                    else:
                        damaged[call] = proof
                if damaged and damaged != self._storage.checkpoints.validate_selected_tool_boundary(
                    snapshot, item_ids=tuple(damaged),
                    history_gaps={receipt["result_item_id"] for receipt in damaged.values()},
                ):
                    raise ValueError("source-mismatch: 历史工具回执没有唯一结算依据")
        for contribution in plan.contributions:
            if not contribution.request_only:
                continue
            contribution_id = contribution.contribution_id
            if contribution_id not in selected_contribution_ids:
                continue
            if contribution_id not in result:
                raise DetailUnavailableError(
                    f"detail-unavailable: contribution source missing: {contribution_id}"
                )
            # typed plan 已保证 contribution/ref 的长度与 hash 相同；上方逐 ref
            # 已用 contribution_kind 计算并核对摘要，此处不再重复编码同一正文。
        return result

    def _request_source_record(
        self,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str,
        detail_ref: DetailRef,
        ref: ContextRef,
        *,
        prepared: PreparedDetail | None = None,
        snapshot: RolloutReadSnapshot | None = None,
    ) -> DetailRecord:
        """request source 的 typed owner 与用途必须在读取正文前一致。"""
        if prepared is not None:
            detail_ref.require_owner(session_id, thread_id)
            record = prepared.record
        else:
            try:
                record = self._storage.assemblies.get_context_plan_detail(
                    session_id,
                    thread_id,
                    detail_ref=detail_ref,
                    checkpoint_ns=checkpoint_ns,
                    snapshot=snapshot,
                )
            except KeyError as error:
                raise DetailUnavailableError(
                    f"detail-unavailable: request source detail missing: {ref.ref_id}"
                ) from error
        if (
            record.detail_ref != detail_ref
            or record.checkpoint_ns != checkpoint_ns
            or record.detail_kind != "request_source"
            or record.retention_class != "request_replay"
            or record.visibility != ref.visibility
            or record.source_revision != ref.source_revision
            or record.length != ref.content_length
            or record.protection != ref.protection
        ):
            raise ValueError(
                f"source-mismatch: request source detail manifest: {ref.ref_id}"
            )
        if record.availability != "available":
            raise DetailUnavailableError(
                f"detail-unavailable: detail manifest unavailable: {ref.ref_id}"
            )
        return record

    def _recover_request_source(
        self, session_id: str, thread_id: str, checkpoint_ns: str,
        ref: ContextRef, contribution_id: str | None,
    ) -> object:
        """先按 typed locator 冷读；旧封存选择仅查询匹配来源的索引事实。"""
        # 一次恢复从候选查询到 manifest、正文共用快照，避免各层重开连接和解析节点。
        # locator 与正文仅在当前调用内复用；新 seal 仍重读并校验实际消费的来源。
        with self._storage.storage.open_read_snapshot(
            session_id, thread_id, checkpoint_ns,
        ) as read_snapshot:
            if isinstance(ref.source_ref, DetailRef):
                record = self._request_source_record(
                    session_id, thread_id, checkpoint_ns, ref.source_ref, ref,
                    snapshot=read_snapshot,
                )
                return self._detail_store.read(
                    session_id=session_id, thread_id=thread_id, record=record,
                    include_sensitive=ref.protection != "public", snapshot=read_snapshot,
                )["detail"]
            connection = read_snapshot.connection
            candidates = connection.execute(
                "SELECT DISTINCT assembly.assembly_id FROM context_assembly_explicit_selections selected "
                "JOIN context_assemblies assembly ON assembly.assembly_id=selected.assembly_id "
                "WHERE selected.ref_type='request_only' AND selected.included=1 "
                "AND ((? IS NOT NULL AND selected.contribution_id=?) "
                "OR (? IS NULL AND selected.ref_id=?)) ORDER BY assembly.rowid DESC",
                (contribution_id, contribution_id, contribution_id, ref.ref_id),
            )
            for (assembly_id,) in candidates:
                manifest = read_committed_assembly_manifest(connection, session_id, thread_id, assembly_id=assembly_id)
                for raw in manifest["selection"]:
                    if not raw["included"] or raw["ref"]["ref_type"] != "request_only":
                        continue
                    entry = parse_context_selection_entry(raw)
                    previous = entry.ref
                    matches = entry.contribution_id == contribution_id if contribution_id is not None else (
                        entry.contribution_id is None and (
                            previous.source_ref == ref.source_ref if ref.source_ref is not None
                            else previous.ref_id == ref.ref_id and previous.plan_id == ref.plan_id
                        )
                    )
                    if not matches or any(
                        getattr(previous, field) != getattr(ref, field)
                        for field in (
                            "source_revision", "content_length", "content_hash", "protection",
                            "visibility", "base_delta_role", "source_overlay_epoch",
                            "overlay_from_revision", "overlay_to_revision", "overlay_diff_hash",
                        )
                    ):
                        continue
                    if not isinstance(entry.detail_ref, DetailRef):
                        raise DetailUnavailableError(f"detail-unavailable: recovered source 缺少 typed detail: {ref.ref_id}")
                    entry.detail_ref.require_owner(manifest["session_id"], manifest["thread_id"], assembly_id)
                    record = self._request_source_record(
                        session_id, thread_id, checkpoint_ns, entry.detail_ref, ref,
                        snapshot=read_snapshot,
                    )
                    return self._detail_store.read(
                        session_id=session_id, thread_id=thread_id, record=record,
                        include_sensitive=ref.protection != "public", snapshot=read_snapshot,
                    )["detail"]
        raise DetailUnavailableError(f"detail-unavailable: no committed request-only source: {ref.ref_id}")

    def _draft_request_body(
        self,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str,
        plan: ContextRequestPlan,
        ref: ContextRef,
        *,
        contribution: ContextContribution | None,
        request_only_content: Mapping[str, object] | None = None,
    ) -> object:
        """编译与 detail binding 共用正向 draft 正文解析和 manifest 校验。"""
        if ref.availability != "available":
            raise DetailUnavailableError(
                f"detail-unavailable: request-only source unavailable: {ref.ref_id}"
            )
        content_key = (
            contribution.contribution_id if contribution is not None else ref.ref_id
        )
        # 请求里已有冻结正文时，不再读取 contribution 的防御性副本或查询草稿缓存。
        if request_only_content is not None and content_key in request_only_content:
            body = request_only_content[content_key]
        else:
            body = contribution.body if contribution is not None else None
            if body is None:
                body = self._plan_request_content.get(
                    (session_id, thread_id, checkpoint_ns, plan.plan_id, content_key),
                    self._request_only_content.get((session_id, thread_id, checkpoint_ns, content_key)),
                )
        if body is None:
            body = self._recover_request_source(
                session_id,
                thread_id,
                checkpoint_ns,
                ref,
                contribution.contribution_id if contribution is not None else None,
            )
        # 在创建 detail manifest 之前完成 source identity 校验。否则一个
        # 错误正文会先被写入并参与 seal，错误只会在后续 dispatch projection
        # 才暴露，留下一个看似 sealed 但不可重放的 assembly。
        if contribution is not None and ref.payload_kind != "text":
            body_hash, body_length = contribution_content_hash_and_length(contribution.contribution_kind, body)
        else:
            body_length = payload_content_length(ref.payload_kind or "structured_content", body)
            body_hash = (
                contribution_content_hash(contribution.contribution_kind, body)
                if contribution is not None else sha256_jcs(body)
            )
        if body_length != ref.content_length:
            raise ValueError(f"source-mismatch: request-only content_length: {ref.ref_id}")
        if contribution is not None and contribution.source_revision != ref.source_revision:
            raise ValueError(f"source-mismatch: request-only contribution source_revision: {ref.ref_id}")
        if ref.content_hash is not None and body_hash != ref.content_hash:
            raise ValueError(
                f"source-mismatch: request-only content_hash: {ref.ref_id}"
            )
        return body

    def _bind_request_detail_refs(
        self,
        session_id: str,
        thread_id: str,
        checkpoint_ns: str,
        plan: ContextRequestPlan,
        *,
        assembly_id: str,
        omitted_ref_identities: frozenset[tuple[str, ...]] = frozenset(),
        request_only_content: Mapping[str, object] | None = None,
    ) -> tuple[ContextRequestPlan, tuple[PreparedDetail, ...], dict[tuple[str, ...], DetailRef]]:
        """为本次 sealed assembly 建立 target-local request detail binding。

        omission 和 detail mapping 都以 selection_ref_identity(ref) 为键，
        不把裸 ref_id 当作完整 source identity 或 detail path。每个 included
        request-only entry 都必须拥有同一 assembly 下的 detail_ref；
        contribution-backed entry 另外通过显式
        `contribution_id` 关联 manifest。正文来自当前已登记的实时 body 或
        同一 source identity 的旧 sealed detail，不读取当前源文件，
        也不把正文写入 canonical item。
        """
        self._require_context_plan_owner(session_id, thread_id, plan)
        if plan.plan_state != "unsealed" or plan.assembly_id is not None:
            raise ValueError(
                "plan-order-integrity: 只能为 unsealed plan 分配 detail binding"
            )
        prepared_details: list[PreparedDetail] = []
        detail_by_ref: dict[tuple[str, ...], DetailRef] = {}
        contribution_resolver = ContributionResolver(plan.contributions)
        for ordinal, ref in enumerate(plan.source_refs):
            identity = selection_ref_identity(ref)
            if identity in omitted_ref_identities:
                # omitted entry 只保留 source identity，由 assembly composer
                # 创建 tagged selection；不能为了未发送的 source 生成 detail。
                continue
            if ref.availability != "available":
                # optional omission 由 sealed selection 表达，不分配 detail
                # binding，也不触发正文读取或生成替代详情。
                continue
            body = self._draft_request_body(
                session_id, thread_id, checkpoint_ns, plan, ref,
                contribution=contribution_resolver.resolve(ref),
                request_only_content=request_only_content,
            )
            prepared = self._detail_store.prepare(
                session_id=session_id,
                thread_id=thread_id,
                assembly_id=assembly_id,
                detail_kind="request_source",
                source_ordinal=ordinal,
                retention_class="request_replay",
                visibility=ref.visibility,
                detail=body,
                required=True,
                sensitive=ref.protection != "public",
                protection=ref.protection,
                checkpoint_ns=checkpoint_ns,
                source_revision=ref.source_revision,
            )
            prepared_details.append(prepared)
            detail_by_ref[identity] = prepared.record.detail_ref
        return plan, tuple(prepared_details), detail_by_ref


__all__ = ["ContextProjectionInput", "ContextProjectionOwnerMixin", "ContextProjectionResult", "ProviderContextRequest"]
