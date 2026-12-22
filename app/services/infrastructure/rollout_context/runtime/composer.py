"""ContextRequestPlan 的实时组装与 hash 计算。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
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
from app.domain.itemized.hash.request_hash import context_request_hash_preimage
from app.domain.itemized.hashing import sha256_jcs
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
from app.domain.itemized.selection import ContextSelectionEntry
from app.domain.itemized.serialization import normalize_wire_request
from app.services.infrastructure.rollout_context.assembly.manifest import (
    validate_sealed_selection,
)
from app.services.infrastructure.rollout_context.runtime.detail_store import (
    DetailUnavailableError,
)
from app.services.infrastructure.rollout_context.runtime.ledger import (
    RuntimeContextLedger,
)


class ContextPlanComposer:
    """只消费调用方传入的已提交 refs，不旁路扫描 storage/context reader。"""

    def __init__(self, ledger: RuntimeContextLedger | None = None) -> None:
        self.ledger = ledger or RuntimeContextLedger()

    def compose(
        self,
        *,
        session_id: str,
        thread_id: str,
        plan_id: str,
        refs: Sequence[ContextRef],
        tool_set: ToolSetSnapshot,
        history_view_revision: int = 0,
        source_overlay_epoch: int = 0,
        compiler_version: str = "itemized-context-v1",
        active_view_id: str | None = None,
        selection_policy: str = "active_view",
    ) -> ContextRequestPlan:
        # composer 不持有 storage/resolver，不能自行从 session 推断 thread；
        # thread identity 必须由唯一 owner（Saver composition）解析后显式传入，
        # 保证 request-only ref 的 (session_id, thread_id) 定位与其它 ref 一致。
        if not isinstance(thread_id, str) or not thread_id:
            raise ValueError("ContextPlanComposer.compose 缺少非空 thread_id")
        contribution_refs: list[ContextRef] = []
        for contribution in self.ledger.snapshot_contributions():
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
        normalized_refs = tuple(
            [ref for ref in contribution_refs if selection_ref_identity(ref) not in known]
            + list(refs)
        )
        if not isinstance(tool_set, ToolSetSnapshot):
            raise TypeError("ContextPlanComposer.compose 需要正向 ToolSetSnapshot")
        tool_set_refs = (tool_set.bind(
            session_id=session_id, thread_id=thread_id, plan_id=plan_id,
        ),)
        return ContextRequestPlan(
            session_id=session_id,
            thread_id=thread_id,
            plan_id=plan_id,
            refs=normalized_refs,
            contributions=self.ledger.snapshot_contributions(),
            tool_snapshot=tool_set.tools,
            history_view_revision=history_view_revision,
            source_overlay_epoch=source_overlay_epoch,
            compiler_version=compiler_version,
            active_view_id=active_view_id,
            selection_policy=selection_policy,
            tool_set_refs=tool_set_refs,
        )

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
        wire_request: object | None = None,
        request_input_hash: str | None = None,
        omitted_ref_identities: Iterable[tuple[str, ...]] = (),
        request_detail_refs: Mapping[tuple[str, ...], DetailRef] | None = None,
        seal_binding: ContextSealBinding | None = None,
        additional_refs: Sequence[ContextRef] = (),
        additional_contributions: Sequence[ContextContribution] = (),
    ) -> ContextAssemblySnapshot:
        if (plan.session_id, plan.thread_id) != (session_id, thread_id):
            raise ValueError("source-mismatch: plan 与 assembly session/thread 不一致")
        if (plan.plan_state == "sealed" or additional_refs or additional_contributions) and not assembly_id.startswith("preview:"):
            raise ValueError("sealed 计划与未登记来源只允许进入纯内存预算 preview")
        # source_ordinal 是 context_contributions 表的独立 registry 排序列，
        # 不是 contribution provenance metadata。它只在 ledger 重建时参与
        # 排序，不能复制进 sealed snapshot；否则 snapshot 与 registry 的
        # metadata_json 会发生虚假的 source-mismatch。
        registry_refs = tuple({selection_ref_identity(ref): ref for ref in (*plan.refs, *additional_refs)}.values())
        source_contributions = tuple({source.contribution_id: source for source in
                                     (*plan.contributions, *additional_contributions)}.values())
        detail_refs = dict(request_detail_refs) if request_detail_refs is not None else {}
        omitted_identities = frozenset(omitted_ref_identities)
        known_identities = {
            selection_ref_identity(ref)
            for ref in (*registry_refs, *plan.tool_set_refs)
        }
        unknown_omitted_identities = omitted_identities - known_identities
        if unknown_omitted_identities:
            raise ValueError(
                "plan-order-integrity: omitted ref identity 不在当前 plan registry: "
                + ", ".join(sorted(map(repr, unknown_omitted_identities)))
            )
        request_source_identities = {
            selection_ref_identity(ref) for ref in registry_refs
            if ref.ref_type == "request_only"
            and selection_ref_identity(ref) not in omitted_identities
            and ref.availability == "available"
        }
        for identity, detail_ref in detail_refs.items():
            if identity not in request_source_identities:
                raise ValueError(
                    "plan-order-integrity: final detail 只能绑定 included request-only ref"
                )
            if not isinstance(detail_ref, DetailRef):
                raise TypeError("source-mismatch: final detail 必须是 typed DetailRef")
            detail_ref.require_owner(session_id, thread_id, assembly_id)

        contribution_resolver = ContributionResolver(source_contributions)
        selected_contribution_ids = {
            contribution.contribution_id
            for ref in registry_refs
            if ref.availability == "available"
            and selection_ref_identity(ref) not in omitted_identities
            for contribution in (contribution_resolver.resolve(ref),)
            if contribution is not None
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
                body=contribution.body,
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
        contribution_by_ref = {
            selection_ref_identity(ref): contribution_resolver.resolve(ref)
            for ref in registry_refs
        }
        selection_refs: list[ContextSelectionEntry] = []
        for ordinal, ref in enumerate(registry_refs):
            identity = selection_ref_identity(ref)
            omitted = identity in omitted_identities
            if ref.ref_type == "canonical_item":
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
                    detail_ref=(
                        detail_refs.get(identity)
                        if ref.ref_type == "request_only" and included else None
                    ),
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
        next_ordinal = len(selection_refs)
        for tool_ref in plan.tool_set_refs:
            omitted = selection_ref_identity(tool_ref) in omitted_identities
            included = tool_ref.availability == "available" and not omitted
            bound = ToolSetRef(
                session_id=tool_ref.session_id,
                thread_id=tool_ref.thread_id,
                ref_id=tool_ref.ref_id,
                plan_id=tool_ref.plan_id,
                source_revision=tool_ref.source_revision,
                tool_set_schema=tool_ref.tool_set_schema,
                tool_set_schema_version=tool_ref.tool_set_schema_version,
                tool_policy_version=tool_ref.tool_policy_version,
                content_length=tool_ref.content_length,
                content_hash=tool_ref.content_hash,
                protection=tool_ref.protection,
                availability=tool_ref.availability,
                tool_policy=tool_ref.tool_policy,
                tools=tool_ref.tools,
                assembly_id=assembly_id,
            )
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
        validate_sealed_selection(selection_refs)
        # 本方法已经完成全部 source/selection 绑定；直接校验同一个 sealed 值，
        # 预算预览也无需为尚未登记的来源补造 registry ordinal。
        sealed_plan = replace(plan, refs=registry_refs, contributions=contributions,
            tool_set_refs=tuple(replace(ref, assembly_id=assembly_id) for ref in plan.tool_set_refs),
            plan_state="sealed", assembly_id=assembly_id, selection=tuple(selection_refs))
        # 同次组装直接使用唯一 preimage 已算出的 plan 摘要；恢复仍独立重算。
        hash_preimage = context_request_hash_preimage(
            sealed_plan,
            provider_version,
            projector_id=projector_id,
            projector_version=projector_version,
            target_format=target_format,
            wire_request=wire_request,
        )
        # 首次返回与冷恢复使用同一工具 manifest 形态；omitted 只留 selection identity。
        selected_tool_refs = tuple(sorted(
            (entry.ref for entry in selection_refs if entry.included and isinstance(entry.ref, ToolSetRef)),
            key=lambda ref: ref.ref_id,
        ))
        return ContextAssemblySnapshot(
            assembly_id=assembly_id,
            session_id=session_id,
            thread_id=thread_id,
            turn_id=turn_id,
            execution_id=execution_id,
            plan_id=plan.plan_id,
            plan_hash=cast(str, hash_preimage["plan_hash"]),
            request_hash=sha256_jcs(hash_preimage),
            history_view_revision=sealed_plan.history_view_revision,
            source_overlay_epoch=sealed_plan.source_overlay_epoch,
            refs=sealed_plan.refs,
            contributions=contributions,
            tool_snapshot=tuple(tool for ref in selected_tool_refs for tool in ref.tools),
            compiler_version=sealed_plan.compiler_version,
            provider_version=provider_version,
            active_view_id=sealed_plan.active_view_id,
            selection_policy=sealed_plan.selection_policy,
            model_call_id=model_call_id,
            loss=tuple(loss),
            sealed=True,
            tool_set_refs=selected_tool_refs,
            selection=tuple(selection_refs),
            projector_id=projector_id,
            projector_version=projector_version,
            target_format=target_format,
            request_hash_preimage=(
                normalize_wire_request(wire_request)
                if wire_request is not None
                else None
            ),
            request_input_hash=request_input_hash,
            seal_binding=seal_binding,
        )

__all__ = ["ContextPlanComposer"]
