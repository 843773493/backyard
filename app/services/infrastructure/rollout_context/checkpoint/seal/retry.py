"""仅从已注册来源和已提交 detail identity 比较重试，不分配或写入正文。"""

from __future__ import annotations

from collections.abc import Mapping

from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.hash.hash_projection import original_preimage
from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs
from app.domain.itemized.identity.refs import selection_ref_identity
from app.domain.itemized.plans.request import ContextRequestPlan
from app.services.infrastructure.rollout_context.assembly.plans.manifest import (
    draft_manifest,
)
from app.services.infrastructure.rollout_context.assembly.plans.types import (
    ContextPlanRegistration,
)


def require_key(value: str, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"assembly-idempotency-conflict: {field} 必须非空")
    return value


def seal_input_hash(
    registered_manifest: Mapping[str, object],
    checkpoint_ns: str,
    assembly_options: Mapping[str, object],
    request_input_hash: str | None,
    activation_bindings_hash: str | None = None,
    *,
    wire_configuration: Mapping[str, object] | None,
    context_preparation_hash: str | None = None,
) -> str:
    """仅消费本次核验过的 draft manifest，不重新投影或跨调用缓存。"""
    preimage = {
        "schema": "saver-context-seal-input:v3",
        "session_id": registered_manifest["session_id"],
        "checkpoint_ns": checkpoint_ns,
        "draft_manifest": registered_manifest,
        "assembly_options": {
            **assembly_options,
            "omitted_ref_identities": sorted(assembly_options["omitted_ref_identities"]),
            "loss": list(assembly_options["loss"]),
        },
        "request_input_hash": request_input_hash,
        "activation_bindings_hash": activation_bindings_hash,
        "context_preparation_hash": context_preparation_hash,
        "wire_configuration": wire_configuration,
    }
    return sha256_jcs(preimage)


def require_registered_draft(
    owner,
    session_id: str,
    thread_id: str,
    plan: ContextRequestPlan,
    checkpoint_ns: str,
    *,
    registered: ContextPlanRegistration | None = None,
) -> tuple[ContextPlanRegistration, dict[str, object]]:
    owner._require_context_plan_owner(session_id, thread_id, plan)
    if plan.plan_state != "unsealed" or plan.assembly_id is not None:
        raise ValueError("plan-order-integrity: seal 输入必须是已注册 unsealed plan")
    if registered is None:
        registered = owner.get_context_plan_registration(
            session_id,
            thread_id=thread_id,
            plan_id=plan.plan_id,
            checkpoint_ns=checkpoint_ns,
        )
    if (registered.session_id, registered.thread_id, registered.draft.plan_id) != (
        session_id, thread_id, plan.plan_id,
    ):
        raise ValueError("source-mismatch: seal registration owner/plan 不一致")
    # 同对象也先完整投影，保留 creation key 与规范 JSON 的首次校验。
    input_manifest = draft_manifest(plan)
    registered_manifest = (
        input_manifest if plan is registered.draft else draft_manifest(registered.draft)
    )
    if input_manifest != registered_manifest:
        raise ValueError(
            "assembly-idempotency-conflict: seal 输入与当前注册 draft 不一致"
        )
    if registered.sealed_snapshot is not None and registered.sealed_snapshot.v2_evidence is not None:
        # 原 seal 输入覆盖旧草稿的 plan_hash，必须从已核验的原草稿还原。
        registered_manifest = original_preimage(
            registered.draft.to_dict(include_contribution_bodies=False), registered.draft.v2_evidence,
        )
    return registered, registered_manifest


def committed_retry(
    owner,
    registered,
    *,
    session_id: str,
    thread_id: str,
    seal_idempotency_key: str,
    input_hash: str,
    checkpoint_ns: str,
    assembly_options: Mapping[str, object],
    request_only_content: Mapping[str, object] | None,
) -> ContextAssemblySnapshot | None:
    draft = registered.draft
    if registered.plan_state == "unsealed":
        return None
    if (
        registered.seal_idempotency_key != seal_idempotency_key
        or registered.seal_input_hash != input_hash
    ):
        raise ValueError("assembly-idempotency-conflict: plan 已绑定另一个 seal key")
    committed = owner._storage.assemblies.get_context_assembly(
        draft.session_id,
        thread_id,
        assembly_id=registered.assembly_id,
        checkpoint_ns=checkpoint_ns,
    )
    # 只复用已经存在的 included detail mapping。omission 改变时由 composer
    # 严格拒绝多余/缺失 binding，不能为重试临时补造 locator 或读取当前 source。
    detail_refs = {
        selection_ref_identity(entry.ref): entry.detail_ref
        for entry in committed.selection
        if entry.included and entry.ref.ref_type == "request_only"
    }
    try:
        retry_options = dict(assembly_options)
        # 重试只读取已提交 wire 事实，不以当前参数或能力重新猜封存正文。
        retry_options["wire_request"] = committed.request_hash_preimage
        candidate = owner._context_plan_composer.assembly(
            plan=draft,
            assembly_id=committed.assembly_id,
            session_id=draft.session_id,
            thread_id=draft.thread_id,
            request_detail_refs=detail_refs,
            seal_binding=committed.seal_binding,
            request_input_hash=committed.request_input_hash,
            **retry_options,
        )
    except (ValueError, TypeError) as error:
        raise ValueError(
            "assembly-idempotency-conflict: 重试 selection/preimage 不一致"
        ) from error
    expected = committed.to_dict()
    candidate_value = candidate.to_dict()
    if committed.v2_evidence is not None:
        # 原摘要已由读取方按旧证明复核。跨版本时比较完整业务内容，排除版本派生的两个摘要。
        expected.pop("v2_evidence")
        for key in ("plan_hash", "request_hash"):
            expected.pop(key)
            candidate_value.pop(key)
    if canonical_json_bytes(candidate_value) != canonical_json_bytes(expected):
        raise ValueError("assembly-idempotency-conflict: 重试请求 preimage 不一致")
    included_body_keys = {
        key
        for entry in committed.selection
        if entry.included and entry.ref.ref_type == "request_only"
        for key in (entry.ref.ref_id, entry.contribution_id)
        if key is not None
    }
    explicit_included = {
        key: value
        for key, value in (request_only_content or {}).items()
        if key in included_body_keys
    }
    if explicit_included:
        # 调用者正文只能用于等值验证；从 committed detail 读取的值才是权威。
        persisted = owner._request_content_for_plan(
            session_id,
            thread_id,
            checkpoint_ns,
            committed.as_sealed_plan(),
            None,
        )
        for key, value in explicit_included.items():
            body = persisted.get(key)
            if key not in persisted or canonical_json_bytes(
                value
            ) != canonical_json_bytes(body):
                raise ValueError(
                    "assembly-idempotency-conflict: 重试 request-only 正文不一致"
                )
    return committed
