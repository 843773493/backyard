"""ContextRequestPlan 哈希范围的共享投影。"""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.identity.refs import ContextRef, selection_ref_identity

if TYPE_CHECKING:
    from app.domain.itemized.plans.contributions import ContextContribution
    from app.domain.itemized.plans.request import ContextRequestPlan


# TODO(1.0.23-insiders): 旧精确请求及其历史引用退出支持后移除原摘要的证明投影。
class FrozenRefEvidence(NamedTuple):
    """原精确请求中的独立证据，仅用于复核旧摘要，不能作为当前 Item 身份。"""

    thread_id: str
    ref_id: str
    revision: str | None
    digest: str | None
    selected_revision: str | None
    selected_digest: str | None


def original_preimage(
    value: dict[str, object], evidence: tuple[FrozenRefEvidence, ...] | None,
    *, generated_wire: bool = False,
) -> dict[str, object]:
    """从新清单投影原签名覆盖的字段，不重签、不改写任何历史正文。"""
    if evidence is None:
        return value
    by_ref = {(row.thread_id, row.ref_id): row for row in evidence}

    def restore(ref: dict[str, object]) -> FrozenRefEvidence:
        row = by_ref.get((ref["thread_id"], ref["ref_id"]))
        if row is None:
            raise ItemSchemaError("source-mismatch: 缺少原封存引用证据")
        return row

    def source(raw: dict[str, object], revision: str | None, digest: str | None) -> dict[str, object]:
        return {**raw, "source_revision": revision, "content_hash": digest}

    result = value.copy()
    result.pop("v2_evidence", None)
    if "format_version" in result:
        result["format_version"] = 2
    refs = []
    for ref in value["refs"]:
        if ref["ref_type"] == "canonical_item":
            proof = restore(ref)
            ref = source(ref, proof.revision, proof.digest)
        refs.append(ref)
    result["refs"] = refs
    selection = []
    wire = [*value["wire_request"]["selection"]] if generated_wire else None
    for entry in value["selection"]:
        ref = entry["ref"]
        if ref["ref_type"] == "canonical_item":
            proof = restore(ref)
            entry = source(entry, proof.selected_revision, proof.selected_digest)
            entry["ref"] = source(ref, proof.revision, proof.digest)
            if wire is not None:
                ordinal = entry["plan_ordinal"]
                wire[ordinal] = source(wire[ordinal], proof.selected_revision, proof.selected_digest)
        if "format_version" in entry:
            entry = {**entry, "format_version": 2}
        selection.append(entry)
    result["selection"] = selection
    if wire is not None:
        result["wire_request"] = {**value["wire_request"], "selection": wire}
    return result


def hash_scope_for_plan(
    plan: ContextRequestPlan,
) -> tuple[
    tuple[object, ...],
    tuple[object, ...],
    tuple[ContextContribution, ...],
]:
    """按 plan 状态返回哈希范围内的 refs、工具 refs 和 contributions。"""
    if plan.plan_state == "sealed":
        selected_keys = {
            selection_ref_identity(entry.ref) for entry in plan.selection
        }
        refs_for_hash = tuple(
            ref
            for ref in plan.refs
            if selection_ref_identity(ref) in selected_keys
        )
        included_keys = {
            selection_ref_identity(entry.ref)
            for entry in plan.selection if entry.included
        }
        tool_set_refs_for_hash = tuple(
            ref
            for ref in plan.tool_set_refs
            if selection_ref_identity(ref) in included_keys
        )
        contribution_ids = {
            entry.contribution_id
            for entry in plan.selection
            if isinstance(entry.ref, ContextRef)
            and entry.ref.ref_type == "request_only"
            and entry.contribution_id is not None
        }
        contributions_for_hash = tuple(
            contribution
            for contribution in plan.contributions
            if contribution.contribution_id in contribution_ids
        )
    else:
        refs_for_hash = plan.refs
        tool_set_refs_for_hash = plan.tool_set_refs
        contributions_for_hash = plan.contributions
    return refs_for_hash, tool_set_refs_for_hash, contributions_for_hash
