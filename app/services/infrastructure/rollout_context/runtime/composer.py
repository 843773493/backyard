"""ContextRequestPlan 的实时组装与 hash 计算。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from itertools import chain
from typing import cast

from app.domain.itemized.assembly_snapshot import (
    ContextAssemblySnapshot,
)
from app.domain.itemized.enums import (
    BaseDeltaRole,
    PayloadKind,
    SelectionKind,
    SemanticKind,
)
from app.domain.itemized.epoch.seal_binding import ContextSealBinding
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.hash.request_hash import _context_request_hash_preimage
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.history_pages import HistoryPages
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.identity.refs import (
    ContextRef,
    ToolSetRef,
    selection_ref_identity,
)
from app.domain.itemized.plans.contributions import (
    ContextContribution,
    ContributionResolver,
)
from app.domain.itemized.plans.request import ContextRequestPlan
from app.domain.itemized.selection import (
    AdoptedSelection,
    ContextSelectionEntry,
    LocalRefIndex,
    explicit_entries,
)
from app.services.infrastructure.rollout_context.runtime.detail_store import (
    DetailUnavailableError,
)


class ContextPlanComposer:
    """只消费调用方传入的已提交 refs，不旁路扫描 storage/context reader。"""

    def compose(
        self,
        *,
        session_id: str,
        thread_id: str,
        plan_id: str,
        refs: Sequence[ContextRef],
        contributions: tuple[ContextContribution, ...],
        tool_set: ToolSetSnapshot,
        history_view_revision: int = 0,
        source_overlay_epoch: int = 0,
        compiler_version: str = "itemized-context-v1",
        active_view_id: str | None = None,
        selection_policy: str = "active_view",
        committed: tuple[ContextRef, ...] | HistoryPages[ContextRef] | None = None,
        previous: LocalRefIndex | None = None,
        appended: tuple[ContextRef, ...] = (),
    ) -> ContextRequestPlan:
        # composer 不持有 storage/resolver，不能自行从 session 推断 thread；
        # thread identity 必须由唯一 owner（Saver composition）解析后显式传入，
        # 保证 request-only ref 的 (session_id, thread_id) 定位与其它 ref 一致。
        if not isinstance(thread_id, str) or not thread_id:
            raise ValueError("ContextPlanComposer.compose 缺少非空 thread_id")
        contribution_refs: list[ContextRef] = []
        for contribution in contributions:
            # backing_only contribution 只作为其它显式 selection ref 的 source
            # backing，不得自行产生一个 request-only candidate；overlay
            # base/delta 是 overlay ref 的 manifest backing record，同样不能
            # 变成第二个 request-only selection entry。角色只由 typed
            # selection_role / contribution_kind 承载，metadata 中的
            # selection_only 历史 flag 不再拥有解释权。
            if contribution.selection_role == "backing_only" or (
                contribution.contribution_kind in {"overlay_base", "overlay_delta"}
            ):
                continue
            if contribution.content_length is None:
                raise DetailUnavailableError(
                    f"context contribution 缺少 content_length: {contribution.contribution_id}"
                )
            contribution_refs.append(
                ContextRef.request_only_ref(
                    contribution.contribution_id,
                    session_id=session_id,
                    thread_id=thread_id,
                    plan_id=plan_id,
                    source_revision=contribution.source_revision,
                    semantic_kind=SemanticKind.RUNTIME_NOTICE.value
                    if contribution.contribution_kind in {"notice", "csm_protocol_update"}
                    else SemanticKind.EXTENSION.value,
                    payload_kind=PayloadKind.STRUCTURED_CONTENT.value,
                    content_length=contribution.content_length,
                    content_hash_value=contribution.content_hash,
                    source_ref=contribution.contribution_id,
                    protection=contribution.protection,
                    visibility=contribution.visibility,
                )
            )
        known = {selection_ref_identity(ref) for ref in refs}
        leading = tuple(ref for ref in contribution_refs if selection_ref_identity(ref) not in known)
        index = None
        if appended and committed is None:
            raise ValueError("追加本地历史需要已提交前缀")
        if committed is not None:
            index = LocalRefIndex(
                session_id, thread_id, committed,
                (*enumerate(leading), *enumerate(refs, len(leading) + len(committed) + len(appended))), previous, appended,
            )
            normalized_refs = index.refs
        else:
            normalized_refs = leading + tuple(refs)
        if not isinstance(tool_set, ToolSetSnapshot):
            raise TypeError("ContextPlanComposer.compose 需要正向 ToolSetSnapshot")
        tool_set_refs = (tool_set.bind(
            session_id=session_id, thread_id=thread_id, plan_id=plan_id,
        ),)
        return ContextRequestPlan(
            session_id=session_id,
            thread_id=thread_id,
            plan_id=plan_id,
            refs=normalized_refs, local_index=index,
            contributions=contributions,
            tool_snapshot=tool_set_refs[0].snapshot_tools(),
            history_view_revision=history_view_revision,
            source_overlay_epoch=source_overlay_epoch,
            compiler_version=compiler_version,
            active_view_id=active_view_id,
            selection_policy=selection_policy,
            tool_set_refs=tool_set_refs,
        )

    @staticmethod
    def select_plan(
        *, plan: ContextRequestPlan, assembly_id: str, session_id: str, thread_id: str,
        omitted_ref_identities: Iterable[tuple[str, ...]] = (),
        request_detail_refs: Mapping[tuple[str, ...], DetailRef] | None = None,
        preview_start: int | None = None,
        additional_refs: Sequence[ContextRef] = (),
        additional_contributions: Sequence[ContextContribution] = (),
        include_body: bool = True,
    ) -> ContextRequestPlan:
        """预览和封存共用选集校验。预览没有派发身份，不生成请求摘要。"""
        if (plan.session_id, plan.thread_id) != (session_id, thread_id):
            raise ValueError("source-mismatch: plan 与 assembly session/thread 不一致")
        if preview_start is not None:
            if (not assembly_id.startswith("preview:") or request_detail_refs is not None
                    or not include_body or not 0 <= preview_start <= len(plan.refs)):
                raise ValueError("只有预算预览可以按偏移生成临时选集")
        elif plan.plan_state == "sealed" or additional_refs or additional_contributions:
            raise ValueError("sealed 计划与未登记来源只允许进入纯内存预算 preview")
        # source_ordinal 是 context_contributions 表的独立 registry 排序列，
        # 不是 contribution provenance metadata。它只在读取已登记来源时参与
        # 排序，不能复制进 sealed snapshot；否则 snapshot 与 registry 的
        # metadata_json 会发生虚假的 source-mismatch。
        omitted_identities = frozenset(omitted_ref_identities)
        index = plan.local_index if not include_body and not omitted_identities and not additional_refs else None
        # 预览在原计划上直接选择尾部。选集序号从零开始，临时详情沿用原计划的绝对位置。
        members = plan.source_refs if index is not None else plan.refs
        if preview_start:
            members = members[preview_start:]
        registry = {selection_ref_identity(ref): ref for ref in chain(members, additional_refs)}
        detail_refs = dict(request_detail_refs) if request_detail_refs is not None else {}
        source_contributions = tuple({source.contribution_id: source for source in
                                     (*plan.contributions, *additional_contributions)}.values())
        unknown_omitted_identities = omitted_identities.difference(registry).difference(
            selection_ref_identity(ref) for ref in plan.tool_set_refs
        )
        if unknown_omitted_identities:
            raise ValueError(
                "plan-order-integrity: omitted ref identity 不在当前 plan registry: "
                + ", ".join(sorted(map(repr, unknown_omitted_identities)))
            )
        for identity, detail_ref in detail_refs.items():
            ref = registry.get(identity)
            if (ref is None or ref.ref_type != "request_only"
                    or identity in omitted_identities or ref.availability != "available"):
                raise ValueError(
                    "plan-order-integrity: final detail 只能绑定 included request-only ref"
                )
            if not isinstance(detail_ref, DetailRef):
                raise TypeError("source-mismatch: final detail 必须是 typed DetailRef")
            detail_ref.require_owner(session_id, thread_id, assembly_id)

        contribution_resolver = ContributionResolver(source_contributions)
        # 同一选集只解析一次来源。即使省略该项，也必须拒绝有歧义的绑定。
        contribution_by_ref = {
            identity: contribution
            for identity, ref in registry.items()
            if ref.ref_type == "request_only" and (contribution := contribution_resolver.resolve(ref)) is not None
        }
        selected_contribution_ids = {
            contribution.contribution_id
            for identity, contribution in contribution_by_ref.items()
            if identity not in omitted_identities and registry[identity].availability == "available"
        }
        assembly_contributions = tuple(
            contribution
            for contribution in source_contributions
            if contribution.contribution_id in selected_contribution_ids
        )
        contributions = tuple(
            ContextContribution(
                contribution_id=contribution.contribution_id,
                source_kind=contribution.source_kind,
                source_revision=contribution.source_revision,
                content_hash=contribution.content_hash,
                request_only=contribution.request_only,
                extensions=contribution.extensions,
                source_binding=contribution.source_binding,
                contribution_kind=contribution.contribution_kind,
                # 普通采用已把正文绑定到 detail，热快照与冷读仅保留同一份来源清单。
                body=contribution.body if include_body else None,
                content_length=contribution.content_length,
                visibility=contribution.visibility,
                protection=contribution.protection,
                root_placement=contribution.root_placement,
                assembly_id=assembly_id,
                contribution_ordinal=ordinal,
            )
            for ordinal, contribution in enumerate(assembly_contributions)
        )
        contribution_by_id = {
            item.contribution_id: item for item in contributions
        }
        compact = index is not None or (not include_body and not omitted_identities and all(
            ref.ref_type != "canonical_item" or ref.availability == "available" for ref in plan.refs
        ))
        selection_refs: list[ContextSelectionEntry] = []
        for position, (identity, ref) in enumerate(registry.items()):
            ordinal = index.sources[position][0] if index is not None else position
            omitted = identity in omitted_identities
            if ref.ref_type == "canonical_item":
                if compact:
                    continue
                selection_kind = SelectionKind.CANONICAL_HISTORY.value
                base_delta_role = BaseDeltaRole.NONE.value
            elif ref.base_delta_role == BaseDeltaRole.BASE.value:
                selection_kind = SelectionKind.OVERLAY_BASE.value
                base_delta_role = BaseDeltaRole.BASE.value
            elif ref.base_delta_role == BaseDeltaRole.DELTA.value:
                selection_kind = SelectionKind.OVERLAY_DELTA.value
                base_delta_role = BaseDeltaRole.DELTA.value
            else:
                selection_kind = SelectionKind.REQUEST_ONLY.value
                base_delta_role = BaseDeltaRole.NONE.value
            contribution = (
                contribution_by_ref.get(identity)
                if not omitted
                else None
            )
            if contribution is not None:
                contribution = contribution_by_id.get(contribution.contribution_id)
            included = ref.availability == "available" and not omitted
            detail = detail_refs.get(identity)
            if preview_start is not None and included and ref.ref_type == "request_only":
                detail = DetailRef(session_id, thread_id, assembly_id, f"source-{preview_start + position}")
            selection_refs.append(
                ContextSelectionEntry(
                    assembly_id=assembly_id,
                    plan_ordinal=ordinal,
                    ref=ref,
                    selection_kind=selection_kind,
                    included=included,
                    omission_reason=(
                        None
                        if included
                        else (
                            "selection_omitted"
                            if omitted
                            else f"source_{ref.availability}"
                        )
                    ),
                    loss=(
                        ()
                        if included
                        else (
                            "selection_omitted",
                        )
                        if omitted
                        else (f"source_{ref.availability}",)
                    ),
                    visibility=ref.visibility,
                    protection=ref.protection,
                    availability=ref.availability,
                    source_revision=ref.source_revision,
                    content_length=ref.content_length,
                    content_hash=ref.content_hash,
                    detail_ref=detail,
                    contribution_id=(
                        contribution.contribution_id
                        if contribution is not None
                        else None
                    ),
                    base_delta_role=base_delta_role,
                    source_overlay_epoch=ref.source_overlay_epoch,
                    overlay_from_revision=ref.overlay_from_revision,
                    overlay_to_revision=ref.overlay_to_revision,
                    overlay_diff_hash=ref.overlay_diff_hash,
                    contribution_ordinal=(
                        contribution.contribution_ordinal
                        if contribution is not None
                        else None
                    ),
                )
            )
        next_ordinal = len(plan.refs) if index is not None else len(registry)
        bound_tools = []
        for tool_ref in plan.tool_set_refs:
            omitted = selection_ref_identity(tool_ref) in omitted_identities
            included = tool_ref.availability == "available" and not omitted
            bound = tool_ref.bind_assembly(assembly_id)
            bound_tools.append(bound)
            selection_refs.append(
                ContextSelectionEntry(
                    assembly_id=assembly_id,
                    plan_ordinal=next_ordinal,
                    ref=bound,
                    selection_kind=SelectionKind.TOOL_SET.value,
                    included=included,
                    omission_reason=(
                        None
                        if included
                        else (
                            "selection_omitted"
                            if omitted
                            else f"source_{bound.availability}"
                        )
                    ),
                    loss=(
                        ()
                        if included
                        else (
                            "selection_omitted",
                        )
                        if omitted
                        else (f"source_{bound.availability}",)
                    ),
                    visibility="internal",
                    protection=bound.protection,
                    availability=bound.availability,
                    source_revision=bound.source_revision,
                    content_length=bound.content_length,
                    content_hash=bound.content_hash,
                    detail_ref=None,
                    contribution_id=None,
                )
            )
            next_ordinal += 1
        # 本方法已经完成全部 source/selection 绑定；直接校验同一个 sealed 值，
        # 预算预览也无需为尚未登记的来源补造 registry ordinal。
        # 只有普通采用保留原索引。精确重放、显式省略和追加来源按实际登记顺序冻结完整引用。
        refs = plan.refs if index is not None else tuple(registry.values())
        entries = tuple(selection_refs)
        return replace(plan, refs=refs, local_index=index, contributions=contributions,
            # 临时 sealed plan 的哈希只使用 manifest，快照正文随后从已选引用生成。
            tool_set_refs=tuple(bound_tools), tool_snapshot=(),
            plan_state="sealed", assembly_id=assembly_id,
            selection=AdoptedSelection(assembly_id, refs, entries, index) if compact else entries)

    def assembly(
        self,
        *,
        plan: ContextRequestPlan,
        assembly_id: str,
        session_id: str,
        thread_id: str,
        turn_id: str | None,
        execution_id: str,
        provider_version: str,
        model_call_id: str | None = None,
        loss: Iterable[str] = (),
        projector_id: str = "itemized-context-provider",
        projector_version: str = "v1",
        target_format: str = "unknown",
        exact_replay: bool = True,
        wire_request: object | None = None,
        request_input_hash: str | None = None,
        omitted_ref_identities: Iterable[tuple[str, ...]] = (),
        request_detail_refs: Mapping[tuple[str, ...], DetailRef] | None = None,
        seal_binding: ContextSealBinding | None = None,
    ) -> ContextAssemblySnapshot:
        sealed_plan = self.select_plan(
            plan=plan, assembly_id=assembly_id, session_id=session_id, thread_id=thread_id,
            omitted_ref_identities=omitted_ref_identities, request_detail_refs=request_detail_refs,
            include_body=exact_replay,
        )
        # 同次组装直接使用唯一 preimage 已算出的 plan 摘要；恢复仍独立重算。
        hash_preimage = None if not exact_replay else _context_request_hash_preimage(
            sealed_plan,
            provider_version,
            projector_id=projector_id,
            projector_version=projector_version,
            target_format=target_format,
            normalized_wire_request=wire_request,
        )
        # 首次返回与冷恢复使用同一工具 manifest 形态；omitted 只留 selection identity。
        selected_tool_refs = tuple(sorted(
            (entry.ref for entry in explicit_entries(sealed_plan.selection) if entry.included and isinstance(entry.ref, ToolSetRef)),
            key=lambda ref: ref.ref_id,
        ))
        return ContextAssemblySnapshot(
            assembly_id=assembly_id,
            session_id=session_id,
            thread_id=thread_id,
            turn_id=turn_id,
            execution_id=execution_id,
            plan_id=plan.plan_id,
            plan_hash=cast(str, hash_preimage["plan_hash"]) if hash_preimage is not None else None,
            request_hash=sha256_jcs(hash_preimage) if hash_preimage is not None else None,
            history_view_revision=sealed_plan.history_view_revision,
            source_overlay_epoch=sealed_plan.source_overlay_epoch,
            refs=sealed_plan.refs,
            contributions=sealed_plan.contributions,
            tool_snapshot=tuple(tool for ref in selected_tool_refs for tool in ref.snapshot_tools()),
            compiler_version=sealed_plan.compiler_version,
            provider_version=provider_version,
            active_view_id=sealed_plan.active_view_id,
            selection_policy=sealed_plan.selection_policy,
            model_call_id=model_call_id,
            loss=tuple(loss),
            sealed=True,
            tool_set_refs=selected_tool_refs,
            selection=sealed_plan.selection,
            projector_id=projector_id,
            projector_version=projector_version,
            target_format=target_format,
            request_hash_preimage=hash_preimage["wire_request"] if hash_preimage is not None and wire_request is not None else None,
            request_input_hash=request_input_hash,
            seal_binding=seal_binding,
        )

__all__ = ["ContextPlanComposer"]
