"""Saver 的低层 snapshot seal 边界；只接受真实 runtime registration。"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import replace
from typing import Protocol

from app.agents.providers.wire_finalize import (
    WIRE_PROJECTOR_ID,
    WIRE_PROJECTOR_VERSION,
    ChatWireProfile,
    ResponsesWireProfile,
)
from app.domain.context_compaction import ModelCapacity
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.hash.request_hash import _context_request_hash_preimage
from app.domain.itemized.hashing import (
    canonical_json_bytes,
    canonical_json_bytes_and_hash,
    sha256_jcs,
)
from app.domain.itemized.identity.refs import ContextRef, ref_identity
from app.domain.itemized.plans.request import ContextRequestPlan
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.itemized.resource_activation import ResourceActivationSnapshotRef
from app.domain.itemized.selection import AdoptedSelection
from app.services.infrastructure.rollout_context.assembly.plans.registry import (
    _ValidatedPredecessors,
)
from app.services.infrastructure.rollout_context.assembly.plans.types import (
    ContextAssemblySealReceipt,
    ContextPlanRegistration,
)
from app.services.infrastructure.rollout_context.assembly.seal_preflight import (
    canonical_tool_pairings,
    validate_seal_dispatch_invariants,
    validate_tool_append,
)
from app.services.infrastructure.rollout_context.checkpoint.owner.context_projection import (
    ContextProjectionInput,
    ContextProjectionResult,
    ProviderContextRequest,
)
from app.services.infrastructure.rollout_context.checkpoint.seal.cleanup import (
    record_failed_seal,
)
from app.services.infrastructure.rollout_context.checkpoint.seal.retry import (
    require_key,
)
from app.services.infrastructure.rollout_context.runtime.detail_store import (
    DetailUnavailableError,
    PreparedDetail,
)


class ActivationSealBinding(Protocol):
    """assembly 事务内的 activation 绑定参与者（唯一 Saver 提供）。

    只在既有 ``assembly_sealed`` 事务内写 activation snapshot/binding 行；
    不读取当前资源、不做源 I/O。
    """

    @property
    def snapshot(self) -> ResourceActivationSnapshotRef: ...

    def bind_assembly(
        self,
        connection,
        *,
        assembly_id: str,
    ) -> None: ...


def _project_wire_snapshot(
    owner,
    snapshot: ContextAssemblySnapshot,
    sealed_plan: ContextRequestPlan,
    items: dict[tuple[str, str, str], CanonicalItemRecord],
    prepared_details: tuple[PreparedDetail, ...],
    wire_profile: ChatWireProfile | ResponsesWireProfile,
    wire_params: Mapping[str, object],
    checkpoint_ns: str,
    activation: ResourceActivationSnapshotRef | None,
    model_capacity: ModelCapacity | None,
    prepared_request: ProviderContextRequest | None,
) -> tuple[ContextAssemblySnapshot, ContextProjectionResult]:
    """在 authority 读取已关闭后生成本次 wire；不重读 canonical 正文。"""
    bodies = owner._request_content_for_plan(
        snapshot.session_id, snapshot.thread_id, checkpoint_ns, sealed_plan, None,
        prepared_details=prepared_details,
    )
    request = owner.project_frozen_context_request(
        ContextProjectionInput(snapshot, sealed_plan, activation), items, bodies,
        wire_profile=wire_profile, wire_params=wire_params,
        prepared_request=prepared_request,
    )
    request.input_requirements.require_encodable()
    preimage = request.wire_request
    # 已登记的计划在原失败审计范围内检查实测前缀和独立重投影，不能用偏小的估算放行。
    if prepared_request is not None and prepared_request.input_estimate is not None:
        prepared_request.require_capacity(model_capacity)
    request.require_capacity(model_capacity)
    if prepared_request is not None:
        return snapshot, request.projection
    # 直接封存不经过预算预览，首次投影时才有实际请求。
    snapshot = replace(
        snapshot, request_hash_preimage=preimage,
        request_hash=sha256_jcs(_context_request_hash_preimage(
            sealed_plan, snapshot.provider_version,
            projector_id=snapshot.projector_id, projector_version=snapshot.projector_version,
            target_format=snapshot.target_format, normalized_wire_request=preimage,
            recomputed_plan_hash=snapshot.plan_hash,
        )),
    )
    return snapshot, replace(request.projection, assembly=snapshot)


def _activation_binding_callable(
    activation_binding: ActivationSealBinding | None,
    snapshot: ContextAssemblySnapshot,
):
    """把 activation 绑定加入原 assembly 事务。"""

    if activation_binding is None:
        return None

    def _bind(connection) -> None:
        activation_binding.bind_assembly(
            connection,
            assembly_id=snapshot.assembly_id,
        )

    return _bind


def _canonical_refs(snapshot: ContextAssemblySnapshot, *, include_omitted: bool = False) -> Iterator[ContextRef]:
    if isinstance(snapshot.selection, AdoptedSelection):
        return (ref for ref in snapshot.selection.refs if ref.ref_type == "canonical_item")
    return (entry.ref for entry in snapshot.selection if isinstance(entry.ref, ContextRef)
            and entry.ref.ref_type == "canonical_item" and (entry.included or include_omitted))


def selected_tool_refs(snapshot: ContextAssemblySnapshot) -> Iterator[ContextRef]:
    return (ref for ref in _canonical_refs(snapshot) if ref.semantic_kind in {"tool_call", "tool_result"})


def validate_adopted_tools(
    snapshot: ContextAssemblySnapshot,
    items: Sequence[CanonicalItemRecord],
    *,
    previous: ContextAssemblySnapshot | None = None,
    tail: tuple[CanonicalItemRecord, ...] | None = None,
    prefix_model_calls: AbstractSet[str] | None = None,
) -> None:
    """仅由活动选集交付已核验的直接前驱及其模型调用索引。"""
    if previous is not None and tail is not None and prefix_model_calls is not None:
        offset = len(items) - len(tail)
        if (offset >= 0 and all(items[offset + i] is item for i, item in enumerate(tail))
                and validate_tool_append(snapshot, previous, tail, prefix_model_calls, offset)):
            return
    tools = {item.item_id: item for item in items if item.semantic_kind in {"tool_call", "tool_result"}}
    validate_selected_tools(snapshot, {ref_identity(ref): tools[ref.ref_id] for ref in selected_tool_refs(snapshot)})


def validate_selected_tools(
    snapshot: ContextAssemblySnapshot, items: Mapping[tuple[str, str, str], CanonicalItemRecord],
) -> None:
    # seal 与已提交 retry 都必须先通过唯一 preflight；冲突 fail closed，
    # 不进入字节比对或 detail 写入。
    tool_receipt_ids = {source.contribution_id for source in snapshot.contributions
                        if source.is_tool_receipt}
    tool_receipts = {}
    if tool_receipt_ids and snapshot.seal_binding is not None:
        # 正式 wire projector 已核验专用正文、冻结依据及帧内调用归属。
        tool_receipts = {frame.content["call_item_id"]: frame.item_refs[0].ref_id
                         for frame in snapshot.seal_binding.prefix.state.frames
                         if frame.item_refs[0].ref_id in tool_receipt_ids}
    validate_seal_dispatch_invariants(
        snapshot,
        tool_pairings=canonical_tool_pairings(
            items, tool_receipts=tool_receipts,
        ),
    )


def seal_snapshot(
    owner,
    session_id: str,
    thread_id: str,
    snapshot: ContextAssemblySnapshot,
    *,
    registered: ContextPlanRegistration,
    seal_idempotency_key: str,
    seal_input_hash: str,
    detail: Mapping[str, object] | None,
    required_detail: bool,
    sensitive_detail: bool,
    checkpoint_ns: str,
    wire: tuple[ChatWireProfile | ResponsesWireProfile, Mapping[str, object]] | None,
    activation_binding: ActivationSealBinding | None = None,
    prepared_details: tuple[PreparedDetail, ...] = (),
    validated_predecessors: _ValidatedPredecessors | None = None,
    model_capacity: ModelCapacity | None = None,
    prepared_request: ProviderContextRequest | None = None,
    boundary_inputs: tuple[CanonicalItemRecord, ...] = (),
) -> tuple[ContextAssemblySealReceipt, ContextProjectionResult | None]:
    source_refs = tuple(_canonical_refs(snapshot, include_omitted=snapshot.selection_policy == "derived_request"))
    items: dict[tuple[str, str, str], CanonicalItemRecord] = {}
    projection = None
    if wire is not None:
        try:
            sealed_plan = snapshot.as_sealed_plan()
            if snapshot.seal_binding is None:
                raise ValueError("source-mismatch: wire seal 缺少已绑定 prefix")
            # wire 首次投影、tool preflight 与 source 验证只消费本次 fresh 读。
            # read_ref_items 返回前已关闭读 snapshot，后续 projector 不持有读锁。
            transient = {
                ref_identity(ContextRef.canonical_item(item, session_id=session_id, thread_id=thread_id)): item
                for item in boundary_inputs
            }
            items = owner._storage.storage.read_ref_items(
                session_id, thread_id, refs=tuple(ref for ref in source_refs if ref_identity(ref) not in transient),
                checkpoint_ns=checkpoint_ns,
            )
            items.update(transient)
            snapshot, projection = _project_wire_snapshot(
                owner, snapshot, sealed_plan, items, prepared_details, wire[0], wire[1], checkpoint_ns,
                activation_binding.snapshot if activation_binding is not None else None,
                model_capacity,
                prepared_request,
            )
        except BaseException as error:
            record_failed_seal(
                owner, session_id, thread_id, snapshot.plan_id,
                seal_idempotency_key, checkpoint_ns, error,
            )
            raise
    if (snapshot.session_id, snapshot.thread_id) != (session_id, thread_id):
        raise ValueError("source-mismatch: assembly seal owner 不一致")
    if (snapshot.projector_id, snapshot.projector_version) == (
        WIRE_PROJECTOR_ID, WIRE_PROJECTOR_VERSION,
    ) and activation_binding is None:
        raise ValueError("resource-activation-unavailable: wire assembly seal 缺少冻结 activation 绑定")
    require_key(seal_idempotency_key, field="seal_idempotency_key")
    require_key(seal_input_hash, field="seal_input_hash")
    # 已提交 assembly 的幂等重试不重新绑定 activation：旧 assembly 若在接入前
    # 封存，其 activation 事实必须由显式迁移 quarantine 表达，不得在重试时补造。
    bind_activation = _activation_binding_callable(activation_binding, snapshot)
    if wire is None:
        # 直接封存先只读工具。原 registry 也作为下方读取其余正文时的排除集合。
        if tool_refs := tuple(selected_tool_refs(snapshot)):
            items = owner._storage.storage.read_ref_items(
                session_id, thread_id, refs=tool_refs, checkpoint_ns=checkpoint_ns,
            )
        tool_items = items
    else:
        tool_keys = {ref_identity(ref) for ref in selected_tool_refs(snapshot)}
        tool_items = {key: item for key, item in items.items() if key in tool_keys}
    validate_selected_tools(snapshot, tool_items)
    if (registered.session_id, registered.thread_id, registered.draft.plan_id) != (
        snapshot.session_id, snapshot.thread_id, snapshot.plan_id,
    ):
        raise ValueError("source-mismatch: snapshot 与已注册 draft owner 不一致")
    if registered.plan_state == "sealed":
        if prepared_details:
            raise ValueError("assembly-idempotency-conflict: sealed retry 不能准备新 detail")
        if (
            registered.seal_idempotency_key != seal_idempotency_key
            or registered.seal_input_hash != seal_input_hash
        ):
            raise ValueError(
                "assembly-idempotency-conflict: snapshot seal key/input 不一致"
            )
        # assembly、审计引用与 detail manifest 共用本次 fresh 快照，避免为同一
        # 重试逐层重开快照、反复全扫历史；正文仍实际读取并检查权限及 manifest。
        with owner._storage.storage.open_read_snapshot(
            session_id, thread_id, checkpoint_ns,
        ) as read_snapshot:
            committed, detail_ref = owner._storage.assemblies.read_context_assembly(
                session_id, thread_id, assembly_id=registered.assembly_id,
                checkpoint_ns=checkpoint_ns, snapshot=read_snapshot,
            )
            if canonical_json_bytes(committed.to_dict()) != canonical_json_bytes(
                snapshot.to_dict()
            ):
                raise ValueError(
                    "assembly-idempotency-conflict: snapshot 与已提交 assembly 不一致"
                )
            if (detail is None) != (detail_ref is None):
                raise ValueError(
                    "assembly-idempotency-conflict: 重试 header detail 存在性不一致"
                )
            if detail_ref is not None:
                record = owner._storage.assemblies.get_context_plan_detail(
                    session_id, thread_id, detail_ref=detail_ref,
                    checkpoint_ns=checkpoint_ns, snapshot=read_snapshot,
                )
                if record.required != required_detail or record.sensitive != sensitive_detail:
                    raise ValueError(
                        "assembly-idempotency-conflict: 重试 header detail manifest 不一致"
                    )
                canonical_detail_bytes, detail_hash = canonical_json_bytes_and_hash(detail)
                if (
                    record.source_revision != detail_hash
                    or record.length != len(canonical_detail_bytes)
                ):
                    raise ValueError(
                        "assembly-idempotency-conflict: 重试 header detail manifest 不一致"
                    )
                owner._detail_store.read(
                    session_id=session_id, thread_id=thread_id, record=record,
                    snapshot=read_snapshot,
                )
            elif required_detail or sensitive_detail:
                raise ValueError(
                    "assembly-idempotency-conflict: 无正文的 header detail flags 不一致"
                )
        # 释放读锁后再进入既有 seal 写事务；写入方仍独立核验当前提交事实。
        return owner._storage.assemblies.seal_context_assembly(
            session_id,
            thread_id,
            committed,
            seal_idempotency_key=seal_idempotency_key,
            seal_input_hash=seal_input_hash,
            detail_ref=detail_ref,
            checkpoint_ns=checkpoint_ns,
        ), None
    try:
        if wire is None:
            # tool 读取后至此只有纯 preflight；同次局部值不重复解码。
            # 空补集仍经过 fresh reader，保留原 source authority 边界。
            items.update(owner._storage.storage.read_ref_items(
                session_id, thread_id, checkpoint_ns=checkpoint_ns,
                refs=tuple(ref for ref in source_refs if ref_identity(ref) not in items),
            ))
        owner._validate_snapshot_sources(
            snapshot, checkpoint_ns, items=items, prepared_details=prepared_details,
        )
        if required_detail and detail is None:
            raise DetailUnavailableError(
                "detail-unavailable: required assembly detail missing"
            )
        if sensitive_detail and detail is None:
            raise ValueError("detail-unavailable: sensitive detail 必须提供正文")
        header = None
        if detail is not None:
            header = owner._detail_store.prepare(
                session_id=session_id,
                thread_id=thread_id,
                assembly_id=snapshot.assembly_id,
                detail_kind="assembly_snapshot",
                retention_class="assembly_audit",
                visibility="internal",
                detail=detail,
                required=required_detail,
                sensitive=sensitive_detail,
                checkpoint_ns=checkpoint_ns,
            )
        receipt = owner._storage.assemblies.seal_context_assembly(
            session_id,
            thread_id,
            snapshot,
            seal_idempotency_key=seal_idempotency_key,
            seal_input_hash=seal_input_hash,
            detail_ref=header.record.detail_ref if header is not None else None,
            checkpoint_ns=checkpoint_ns,
            activation_binding=bind_activation,
            prepared_details=prepared_details + ((header,) if header is not None else ()),
            validated_predecessors=validated_predecessors,
            provider_preflight=prepared_request is not None and snapshot.selection_policy != "derived_request",
            boundary_inputs=boundary_inputs,
        )
        return receipt, projection
    except BaseException as error:
        record_failed_seal(
            owner,
            session_id,
            thread_id,
            snapshot.plan_id,
            seal_idempotency_key,
            checkpoint_ns,
            error,
        )
        raise
