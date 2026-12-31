"""正向来源准备、唯一 assembly seal 与封存后确认的 Provider 边界。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field, replace
from types import EllipsisType
from typing import Literal, cast

from langchain_core.messages import BaseMessage

from app.agents.channel_context import install_channel_context
from app.agents.provider_capabilities import (
    ProviderInputRequirements,
    detect_wire_input_capabilities,
)
from app.agents.providers.request_budget import estimate_wire_input_suffix
from app.agents.providers.wire_finalize import (
    WIRE_PROJECTOR_ID,
    WIRE_PROJECTOR_VERSION,
    ChatWireProfile,
    ResponsesWireProfile,
    finalize_provider_wire,
)
from app.agents.skill_context import (
    install_frozen_skill_catalog,
)
from app.core.execution_admission_context import require_current_execution_admission
from app.core.failures import mark_public_failure
from app.core.identifier import create_uuid_hex
from app.domain.context_compaction import ModelCapacity
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.compaction import (
    FrozenCompactionRange,
    FrozenSummaryResult,
    ReadyCompactionCandidate,
    compaction_selection_ids,
)
from app.domain.itemized.epoch.prefix_epoch import (
    EpochReason,
    PendingPrefixEpochTransition,
)
from app.domain.itemized.epoch.seal_binding import ContextSealPreparation
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.execution_queue import BoundaryInputsChanged
from app.domain.itemized.hashing import (
    canonical_json_bytes,
    contribution_content_hash,
    freeze_item_value,
    sha256_jcs,
)
from app.domain.itemized.history_pages import HistoryPages
from app.domain.itemized.identity.refs import (
    ContextRef,
    ref_identity,
    selection_ref_identity,
)
from app.domain.itemized.identity.tool_call_identity import software_tool_operation_id
from app.domain.itemized.plans.contributions import (
    ContextContribution,
    ContributionResolver,
)
from app.domain.itemized.plans.request import ContextRequestPlan
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.itemized.resource_activation import (
    ResourceActivationSnapshotRef,
    ResourceProvenanceRef,
)
from app.domain.itemized.selection import AdoptedSelection
from app.domain.itemized.serde.registry import parse_frozen_context_ref
from app.domain.itemized.serialization import normalize_wire_request
from app.services.infrastructure.mcp.extension_catalog import (
    MCP_TOOL_CATALOG_RESOURCE_ID,
)
from app.services.infrastructure.rollout_context.activation.body import (
    MissingActivationBody,
)
from app.services.infrastructure.rollout_context.assembly.manifest import (
    _frozen_source_refs,
)
from app.services.infrastructure.rollout_context.assembly.plans.registry import (
    _ValidatedPredecessors,
    restored_items,
)
from app.services.infrastructure.rollout_context.assembly.plans.types import (
    ContextPlanAdoption,
    ContextPlanRegistration,
)
from app.services.infrastructure.rollout_context.checkpoint.active_selection import (
    SelectedItems,
    activation_payload_key,
)
from app.services.infrastructure.rollout_context.checkpoint.boundary.tool_protocol_boundary import (
    ToolProtocolBoundary,
)
from app.services.infrastructure.rollout_context.checkpoint.message_commit.compaction import (
    build_candidate_summary_item,
)
from app.services.infrastructure.rollout_context.checkpoint.owner.context_projection import (
    ContextProjectionInput,
    ContextProjectionResult,
    ProviderContextRequest,
)
from app.services.infrastructure.rollout_context.checkpoint.seal.assembly import (
    validate_adopted_tools,
)
from app.services.infrastructure.rollout_context.checkpoint.seal.lifecycle import (
    seal_registered_plan,
)
from app.services.infrastructure.rollout_context.checkpoint.seal.retry import (
    require_key,
)
from app.services.infrastructure.rollout_context.provider.target_projection import (
    ProjectionPrefix,
)
from app.services.infrastructure.rollout_context.runtime.composer import (
    ContextPlanComposer,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.activation_context import (
    ABSENT_SOURCE,
    contributed_resource_ids,
    install_frozen_resource_sources,
    sealed_resource_revisions,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.agent_memory import (
    MEMORY_CONTEXT_SOURCE,
    install_memory_context_source,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.agents_md_context import (
    USER_INSTRUCTIONS_KIND,
    install_frozen_agents_md_chain,
    install_user_instructions,
    read_frozen_agents_md_chain,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceManager,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.mcp_context import (
    MCP_GUIDANCE_CONTEXT_SOURCE,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
    ContextSourceDescriptor,
    ContextSourceSnapshot,
    PendingContextSourceBatch,
    SkillCatalogActivationSnapshot,
    rendered_content,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.skill_catalog import (
    skill_catalog_from_activation,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.source_history import (
    reconcile_source_cut,
    recover_source_history,
)
from app.services.infrastructure.rollout_context.runtime.derived_compiler import (
    request_ref,
)
from app.services.infrastructure.rollout_context.runtime.prefix_compiler import (
    compile_prefix_context,
    source_contributions,
)
from app.services.infrastructure.rollout_context.runtime.summary_compiler import (
    compaction_history_items,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutReadSnapshot,
)
from app.services.mapping.itemized.carrier_dedup import normalized_tool_call_ids
from app.services.mapping.itemized.selection import committed_context_refs


def _cut_sources(batch: PendingContextSourceBatch) -> tuple[ContextSourceDescriptor, ...]:
    return tuple(source.descriptor for source in batch.sources
                 if source.tracked and callable(source.descriptor.read_frozen)
                 and source.descriptor.inherit_cut and source.descriptor.root_placement == "root_eligible"
                 and not source.descriptor.replaces_retained_history)


def _check_plugin_mentions(
    items: Sequence[CanonicalItemRecord], previous: ContextAssemblySnapshot | None,
    catalog: SkillCatalogActivationSnapshot | None, turn_id: str | None,
) -> None:
    """只核对本次首次采用的用户输入。历史、Fork 和已封存重试不重新选择。"""
    for item in items:
        if item.semantic_kind != "user_input" or item.turn_id != turn_id:
            continue
        content = item.payload.get("content") if isinstance(item.payload, Mapping) else item.payload
        if not isinstance(content, list):
            continue
        for block in content:
            metadata = block.get("metadata") if isinstance(block, Mapping) else None
            if not isinstance(metadata, Mapping) or metadata.get("kind") != "message_plugin" or metadata.get("origin") != "generated":
                continue
            if previous is not None and any(ref.ref_id == item.item_id for ref in previous.refs):
                break
            if catalog is None or metadata["id"] not in catalog.plugin_refs or any(
                name not in catalog.entries or catalog.entries[name].entry_identity != identity
                for name, identity in metadata["skill_entries"].items()
            ):
                raise mark_public_failure(ValueError("所选插件或关联技能已失效，请移除或重新选择插件后发送"))


@dataclass(frozen=True, slots=True)
class PreparedProviderContext:
    """本次冻结组装结果；预算和封存共用，不进入跨请求缓存或持久账本。"""

    session_id: str
    thread_id: str
    turn_id: str | None
    execution_id: str
    checkpoint_ns: str
    model_call_id: str
    provider_version: str
    target_format: str
    creation_key: str
    seal_key: str
    input_hash: str | None
    plan: ContextRequestPlan
    preparation: ContextSealPreparation
    bodies: Mapping[str, object]
    omitted: tuple[tuple[str, ...], ...]
    validated_predecessors: _ValidatedPredecessors
    activation: ResourceActivationSnapshotRef
    wire_profile: ChatWireProfile | ResponsesWireProfile
    wire_params: Mapping[str, object]
    capacity: ModelCapacity | None
    source_manager: ContextSourceManager | None
    source_batch: PendingContextSourceBatch | None
    request: ProviderContextRequest
    simulate_candidate: Callable[[FrozenCompactionRange, FrozenSummaryResult], ProviderContextRequest] | None
    item_sequence: int = 0
    reassess_sources: Callable[[ContextAssemblySnapshot, Sequence[CanonicalItemRecord]], tuple[ProviderContextRequest, tuple[ContextContribution, ...], ToolSetSnapshot]] | None = None
    project_retained_input: Callable[[FrozenCompactionRange | None], ProviderContextRequest] | None = None
    boundary_inputs: tuple[CanonicalItemRecord, ...] = ()
    compaction_item_ids: Callable[[], tuple[str, ...]] | None = None
    selected_items: Sequence[CanonicalItemRecord] = ()
    canonical_refs: tuple[ContextRef, ...] | HistoryPages[ContextRef] = ()
    selection_origin: tuple[str, int] | None = None
    notice_sequence: int | None = None
    reused_selection: bool = False
    inherited_snapshot: ContextAssemblySnapshot | None = None
    ready_candidate: ReadyCompactionCandidate | None = None
    activation_payloads: dict[tuple[object, ...], object] = field(default_factory=dict)
    skill_catalog: SkillCatalogActivationSnapshot | None = None


class ProviderPreparationConflict(RuntimeError):
    """来源冻结期间事实推进；调用方至多重新冻结一次。"""


def _require_sealed_wire(
    snapshot: ContextAssemblySnapshot, projection: ContextProjectionResult, *,
    wire_profile: ChatWireProfile | ResponsesWireProfile, wire_params: Mapping[str, object],
) -> dict[str, object]:
    """冷恢复重新核对最终 wire，不信任后来漂移的 Provider 配置。"""
    preimage = normalize_wire_request(finalize_provider_wire(
        messages=projection.messages, tools=projection.tools,
        native_request=None if projection.native is None else projection.native["request"],
        profile=wire_profile, params=wire_params,
    ))
    if canonical_json_bytes(snapshot.request_hash_preimage) != canonical_json_bytes(preimage):
        raise ValueError("source-mismatch: 最终 Provider request 与封存 request hash preimage 不一致")
    return preimage


def _project_prepared_context(
    owner, *, plan: ContextRequestPlan, preparation: ContextSealPreparation,
    items: Sequence[CanonicalItemRecord], bodies: Mapping[str, object],
    activation: ResourceActivationSnapshotRef,
    wire_profile: ChatWireProfile | ResponsesWireProfile, wire_params: Mapping[str, object],
    omitted: tuple[tuple[str, ...], ...] = (),
    projected_prefix: ProjectionPrefix | None = None, collect_prefix: bool = False,
) -> ProviderContextRequest:
    """沿正式 composer 和 projector 计算完整请求，不注册 draft 或分配正文。"""
    assembly_id = f"preview:{plan.plan_id}"
    return owner.project_frozen_context_request(
        ContextProjectionInput(preparation.bind(assembly_id), plan, activation, omitted), items, bodies,
        wire_profile=wire_profile, wire_params=wire_params,
        projected_prefix=projected_prefix, collect_prefix=collect_prefix,
    )


def prepared_context_plan_id(creation_key: str) -> str:
    """创建与只读恢复共用唯一 plan identity 算法。"""

    require_key(creation_key, field="plan_creation_idempotency_key")
    return "plan-prepared:" + sha256_jcs({"creation_key": creation_key})


def _validate_provider_tool_boundary(
    owner, snapshot: RolloutReadSnapshot, items: Sequence[CanonicalItemRecord], *,
    previous: ContextAssemblySnapshot | None, preparation: ContextSealPreparation,
) -> None:
    previous_binding = None if previous is None else previous.seal_binding
    scoped_boundary = None
    if previous_binding is not None:
        assert previous is not None
        prefix = previous_binding.prefix.state
        state = preparation.prefix_state
        # 同 epoch 和 parent 的编译只追加帧，seal 仍会校验冻结 parent hash。
        if ((previous.session_id, previous.thread_id) == (snapshot.session_id, snapshot.thread_id)
                and preparation.previous_assembly_id == previous.assembly_id
                and state.parent == prefix.parent and state.epoch == prefix.epoch
                and owner._storage.executions.has_dispatched_assembly(
                    snapshot.connection, assembly_id=previous.assembly_id, session_id=snapshot.session_id,
                    thread_id=snapshot.thread_id, execution_id=previous.execution_id, view_id=previous.active_view_id,
                    branch_id=snapshot.manifest.active_branch_id,
                )):
            ids = tuple(
                item_id for frame in state.frames[len(prefix.frames):]
                if frame.item_refs[0].ref_type == "canonical_item"
                for item_id in frame.content["item_ids"]
            )
            sequences = owner._storage.storage.appended_tool_message_sequences(
                snapshot.connection, assembly_id=previous.assembly_id, thread_id=previous.thread_id, item_ids=ids,
            )
            if sequences is not None:
                scoped_boundary = ToolProtocolBoundary(snapshot.connection, sequences)
                if scoped_boundary.is_safe(len(sequences)):
                    return
    # 首次封存和真实重建校验完整选集。尾部冲突沿同一 validator 找全选集安全锚点。
    owner._storage.checkpoints.validate_selected_tool_boundary(snapshot, item_ids=tuple(item.item_id for item in items))
    if scoped_boundary is not None:
        # 当前完整投影可能已经改变，不能推翻实际尾部已确认的冲突。
        scoped_boundary.validate(len(sequences))


def _selection_position(snapshot: RolloutReadSnapshot) -> tuple[int, tuple[str, int], int | None]:
    """图追加会更换视图。独立提交的提醒可能落在内存预分配的序号内，单独核对。"""
    sequence, branch, rewrite, notice = snapshot.connection.execute(
        "SELECT m.last_item_sequence, b.branch_id, b.last_context_rewrite_sequence, "
        "(SELECT MAX(item_sequence) FROM item_catalog WHERE semantic_kind='runtime_notice') "
        "FROM database_meta m JOIN branches b ON b.branch_id=? WHERE m.singleton_id=1",
        (snapshot.manifest.active_branch_id,),
    ).fetchone()
    return sequence, (branch, rewrite), notice


def prepare_context_or_reuse_seal(
    owner, session_id: str, thread_id: str, *,
    turn_id: str | None, execution_id: str,
    plan_creation_idempotency_key: str, seal_idempotency_key: str,
    request_messages: Sequence[BaseMessage] = (),
    context_source_manager: ContextSourceManager | None = None,
    tool_set_supplier: Callable[[], ToolSetSnapshot] | None = None,
    provider_version: str, wire_profile: ChatWireProfile | ResponsesWireProfile,
    wire_params: Mapping[str, object],
    target_format: str, checkpoint_ns: str,
    model_call_id: str,
    activation_snapshot: ResourceActivationSnapshotRef,
    authorize_frozen_sources: Callable[[tuple[ResourceProvenanceRef, ...]], frozenset[str]] | None = None,
    frozen_plan: ContextRequestPlan | None = None,
    context_preparation: ContextSealPreparation | None = None,
    request_only_content: Mapping[str, object] | None = None,
    sealed_context: ContextPlanRegistration | None | EllipsisType = ...,
    exact_replay: bool = False,
    allow_provider_reprojection: bool = False,
    source_message_grouping: Literal["aggregate", "separate"] = "aggregate",
    model_capacity: ModelCapacity | None = None,
    include_automatic_compaction: bool | None = None,
) -> PreparedProviderContext | dict[str, object]:
    require_key(plan_creation_idempotency_key, field="plan_creation_idempotency_key")
    require_key(seal_idempotency_key, field="seal_idempotency_key")
    if not isinstance(wire_params, Mapping):
        raise TypeError("provider context 需要纯数据 wire_params")
    # 预算、封存和派发核验必须看到同一份参数，调用方仍可修改自己的配置。
    wire_params = cast(Mapping[str, object], freeze_item_value(wire_params))
    if not isinstance(wire_profile, (ChatWireProfile, ResponsesWireProfile)):
        raise TypeError("provider context 需要纯值 wire_profile")
    profile_format = "responses" if isinstance(wire_profile, ResponsesWireProfile) else "chat_completions"
    if provider_version != wire_profile.identity() or target_format != profile_format:
        raise ValueError("source-mismatch: provider wire profile 与声明不一致")
    admission = require_current_execution_admission(langgraph_thread_id=thread_id)
    if (admission.session_id, admission.thread_id, admission.execution_id, admission.turn_id) != (
        session_id, thread_id, execution_id, turn_id,
    ):
        raise RuntimeError("provider context 与当前 execution admission 不一致")
    # 冻结资源读取已通过 rollout 快照校验格式、schema 和归属，无须再打开快照探测能力。
    owner.require_provider_resource_activation(
        activation_snapshot, session_id=session_id, thread_id=thread_id,
        execution_id=execution_id, turn_id=turn_id, model_call_id=model_call_id,
        checkpoint_ns=checkpoint_ns,
    )
    if target_format not in {"chat_completions", "responses"}:
        raise ValueError("不支持的 provider context target_format: " + target_format)
    derived = frozen_plan is not None
    if derived:
        if not isinstance(context_preparation, ContextSealPreparation) or request_only_content is None:
            raise TypeError("派生请求必须同时冻结 plan、preparation 与 request-only 正文")
        if (frozen_plan.session_id, frozen_plan.thread_id, frozen_plan.selection_policy, frozen_plan.plan_state) != (
            session_id, thread_id, "derived_request", "unsealed",
        ) or admission.execution_origin != "internal" or turn_id is not None:
            raise ValueError("source-mismatch: 派生请求归属或 selection 非法")
        if (context_preparation.previous_assembly_id is not None or context_preparation.source_revisions
                or context_preparation.transition is not None):
            raise ValueError("source-mismatch: 派生请求不得引用主上下文前驱、来源或 epoch 切换")
    elif context_preparation is not None or request_only_content is not None:
        raise ValueError("冻结请求必须提供 typed plan")
    elif not isinstance(context_source_manager, ContextSourceManager) or tool_set_supplier is None:
        raise TypeError("Graph provider context 需要唯一 ContextSourceManager 与 ToolSet producer")
    # prepare 冻结身份（seal_input_hash 的一项）：只进注册表与 seal 提交记录，不进 request_hash。
    input_hash = None if not exact_replay else sha256_jcs({
        "schema": "provider-prepare-input:v3",
        "request_messages": [message.model_dump(mode="json") for message in request_messages],
        "wire_profile": asdict(wire_profile),
        "wire_params": normalize_wire_request(wire_params),
        "projector_id": WIRE_PROJECTOR_ID,
        "projector_version": WIRE_PROJECTOR_VERSION,
        "frozen_plan": frozen_plan.plan_hash() if derived else None,
        "context_preparation": context_preparation.input_hash() if derived else None,
    })
    plan_id = frozen_plan.plan_id if derived else prepared_context_plan_id(plan_creation_idempotency_key)
    with owner._lock:
        # 模型入口已经按当前尝试查过一次。显式 None 表示查无旧记录，直接 Saver 调用才在这里查。
        registered = sealed_context if sealed_context is not ... else owner.find_sealed_context_for_provider_creation(
            session_id, thread_id, plan_creation_idempotency_key=plan_creation_idempotency_key,
            checkpoint_ns=checkpoint_ns, plan_id=plan_id,
        )
        reused_sealed = registered is not None
        if registered is not None:
            if (registered.session_id, registered.thread_id, registered.draft.plan_id,
                registered.draft.plan_creation_idempotency_key, registered.plan_state) != (
                session_id, thread_id, plan_id, plan_creation_idempotency_key, "sealed",
            ):
                raise ValueError("source-mismatch: sealed provider registration owner/key 不一致")
            if registered.seal_idempotency_key != seal_idempotency_key:
                raise ValueError("assembly-idempotency-conflict: 已绑定另一个 seal key")
            snapshot = registered.sealed_snapshot
            if snapshot is None:
                raise ValueError("source-mismatch: sealed provider registration 缺少 snapshot")
            # prepare 输入身份由 seal 提交记录（snapshot.request_input_hash）承载；
            # request_hash 只绑定真实 wire，不再往 preimage 里塞 prepare 包装。
            if snapshot.request_hash is None:
                raise ValueError("assembly-idempotency-conflict: 普通请求已采用，无法按原键精确重放")
            if snapshot.request_input_hash != input_hash or (
                snapshot.turn_id != turn_id or snapshot.execution_id != execution_id
                or snapshot.provider_version != provider_version or snapshot.target_format != target_format
                or snapshot.projector_id != WIRE_PROJECTOR_ID
                or snapshot.projector_version != WIRE_PROJECTOR_VERSION
                or snapshot.seal_binding is None
            ):
                raise ValueError("assembly-idempotency-conflict: sealed provider request 身份不一致")
            owner.verify_resource_activation_binding(
                session_id, assembly_id=snapshot.assembly_id,
                activation_snapshot=activation_snapshot, checkpoint_ns=checkpoint_ns,
            )
            if snapshot.model_call_id != model_call_id:
                raise ValueError("assembly-idempotency-conflict: sealed model-call identity 不一致")
            projection = owner.project_context_plan_for_dispatch(
                session_id, thread_id, snapshot.as_sealed_plan(),
                target_format=target_format, checkpoint_ns=checkpoint_ns,
                wire_profile=wire_profile,
            )
        else:
            inherited_snapshot = None
            # 成功 SQL 行仅沿本次 prepare 传给 seal writer 重读，不跨请求保存。
            validated_predecessors: _ValidatedPredecessors = {}
            if derived:
                plan, preparation, bodies = frozen_plan, context_preparation, dict(request_only_content)
                # merge coverage 只作为冷验证 backing；新原文仍实际进入 wire。
                covered = {
                    selection_ref_identity(ref)
                    for body in bodies.values() if isinstance(body, Mapping) and "result_ref" in body
                    for ref in (parse_frozen_context_ref(value) for value in body["coverage"])
                }
                omitted = tuple(covered)
            else:
                # Registry 等待期间 canonical 可能推进；封存前复用唯一边界端口重新检查。
                missing_tool_calls: set[str] = set()
                queue = owner.active_writes() if not checkpoint_ns and not exact_replay else None
                selection = queue.selection if queue is not None else None
                previous = selection.previous if selection is not None else None
                if previous is not None and selection.origin is None:
                    # 直接经 Saver 续接也须先落下关闭回执。图入口已在 refresh_selection 结清。
                    queue.flush_sync()
                    selection.previous = previous = None
                if previous is not None and (
                    previous.session_id, previous.thread_id, previous.execution_id, previous.turn_id
                ) != (session_id, thread_id, execution_id, turn_id):
                    raise RuntimeError("活动选集与当前模型请求的执行归属不一致")
                continuing = previous is not None
                # 缺失正文与工具回执只证明上次请求。先结清活动尾部，再由原历史、Fork
                # 和等待结果入口按本次资格重新确认，不能把旧回执当成已闭合的普通前缀。
                recheck_history = continuing and any(
                    source.is_tool_receipt or source.source_kind == "history_gap" for source in previous.contributions
                )
                if recheck_history:
                    queue.flush_sync()
                # 直接继承已提交根的普通新轮没有要登记的工具。先复核写入凭据，
                # 只在下方真正选取历史时做一次工具闭合检查，避免打开空写事务。
                active_prefix = continuing and not recheck_history
                with ExitStack() as reads:
                    control_snapshot = None
                    verified_root = False
                    if not continuing and queue is not None and queue.predecessor is not None:
                        control_snapshot = reads.enter_context(owner._context_reader.open_snapshot(
                            session_id, thread_id, checkpoint_ns,
                        ))
                        previous = owner._committed_user_predecessor(admission, request_messages, control_snapshot)
                        verified_root = previous is not None
                    if not continuing and not verified_root:
                        # 需要补交 canonical 时先释放读锁。
                        reads.close()
                        control_snapshot = None
                        conflict, previous = owner.prepare_model_call_boundary(
                            session_id, thread_id, turn_id=turn_id, execution_id=execution_id,
                            messages=request_messages,
                            checkpoint_ns=checkpoint_ns,
                            validated_predecessors=validated_predecessors,
                            missing_tool_calls=missing_tool_calls,
                        )
                        if conflict is not None:
                            raise conflict
                    # 同一快照核对已提交根和来源控制代次，退出后才调用工具及来源提供者。
                    if control_snapshot is None:
                        control_snapshot = reads.enter_context(owner._context_reader.open_snapshot(
                            session_id, thread_id, checkpoint_ns, active_prefix=active_prefix,
                        ))
                    rebuild = owner.load_context_source_rebuild_state(
                        ContextSourceOwnerKey(session_id, thread_id), checkpoint_ns=checkpoint_ns,
                        validated_predecessors=validated_predecessors, snapshot=control_snapshot,
                    )
                    controls = rebuild.states if rebuild is not None else owner._storage.checkpoints.read_context_source_control_states(
                        session_id, thread_id=thread_id, snapshot=control_snapshot,
                    )
                    # Fork 已核验本地历史归属。只有原调用确实接收的选集可为目标提供历史基准。
                    fork_history = None
                    if (previous is not None and rebuild is None
                            and (previous.session_id, previous.thread_id) != (session_id, thread_id)
                            and owner.has_confirmed_dispatch(previous, control_snapshot)):
                        fork_history = previous
                # 只有新请求读取 desired；已 sealed/in-flight attempt 完全复用旧 binding。
                tool_set = tool_set_supplier()
                if not isinstance(tool_set, ToolSetSnapshot):
                    raise TypeError("Tool producer 必须返回正向 ToolSetSnapshot")
                context_source_manager.refresh_control_states(controls)
                context_source_manager.refresh_context_rebuild_state(rebuild)

                def previous_activation_identity() -> tuple[str, str | None] | None:
                    if previous is not None:
                        return previous.assembly_id, previous.model_call_id
                    return owner._storage.assemblies.latest_context_activation_identity(
                        session_id, thread_id, checkpoint_ns=checkpoint_ns,
                    )

                # 资格由外部来源核验，不得在等待时持有 Rollout 读事务和文件锁。
                activation_kinds = {binding.resource_kind for binding in activation_snapshot.bindings}
                families = tuple(
                    (family, known) for family in owner.frozen_context_sources
                    if (known := context_source_manager.tracked_source_ids(family.source_kind))
                    or family.source_kind in activation_kinds
                )
                if families:
                    if authorize_frozen_sources is None:
                        raise RuntimeError("冻结贡献来源缺少当前资格读取入口")
                    kinds = {family.source_kind for family, _ in families}
                    visible = authorize_frozen_sources(tuple(
                        binding for binding in activation_snapshot.bindings if binding.resource_kind in kinds
                    ))

                payloads = {}

                with ExitStack() as activation_reads:
                    activation_read_snapshot = None

                    def read_source_payload(frozen: ResourceActivationSnapshotRef, binding: ResourceProvenanceRef) -> object:
                        nonlocal activation_read_snapshot
                        key = activation_payload_key(frozen, binding)
                        if key in payloads:
                            return payloads[key]
                        if selection is not None and key in selection.payloads:
                            payloads[key] = selection.payloads[key]
                            return payloads[key]
                        # 只在冻结来源版本变化后读取与核验正文。
                        if activation_read_snapshot is None:
                            activation_read_snapshot = activation_reads.enter_context(owner._context_reader.open_snapshot(
                                session_id, thread_id, checkpoint_ns,
                            ))
                        payloads[key] = owner.read_resource_activation_payload(
                            frozen, binding, checkpoint_ns=checkpoint_ns,
                            storage_owner=(session_id, thread_id), read_snapshot=activation_read_snapshot,
                        )
                        return payloads[key]

                    # 试算可以临时安装其他目录，只有已采用快照能证明目录属于当前冻结来源。
                    prefix = queue.predecessor if queue is not None and not continuing and rebuild is None else None
                    if continuing and selection.activation is activation_snapshot:
                        frozen_skills = selection.skill_catalog
                    elif (prefix is not None and prefix.snapshot is previous and prefix.skill_catalog is not None
                          and prefix.skill_bindings == tuple(
                              b for b in activation_snapshot.bindings if b.resource_kind == "skill"
                          )):
                        # 新执行仍冻结自己的来源。仅复用已核验前驱中完全相同的 Skill 目录及正文。
                        frozen_skills = prefix.skill_catalog
                    else:
                        frozen_skills = skill_catalog_from_activation(activation_snapshot, read_source_payload)
                    agents_chain = read_frozen_agents_md_chain(activation_snapshot, read_source_payload)
                    guidance = MCP_GUIDANCE_CONTEXT_SOURCE.read(activation_snapshot, read_source_payload)
                    frozen_sources = ((MCP_GUIDANCE_CONTEXT_SOURCE, guidance),)
                    if families:
                        frozen_sources += tuple(
                            entry for family, known in families for entry in family.select(
                                activation_snapshot, known, visible, read_source_payload,
                            )
                        )
                    pending_catalog = None
                    if (frozen_skills is not None and (pending_ids := context_source_manager.pending_skill_selection_ids())
                            and (identity := previous_activation_identity()) is not None):
                        # 待封存的显式选择来自上一已封存调用，新目录不能覆盖原选择。
                        # 没有待选择正文时不恢复旧目录，避免每次新请求重复读取全部旧来源。
                        original = selection.activation if continuing else owner.load_sealed_resource_activation(
                            session_id, thread_id=thread_id, assembly_id=identity[0],
                            model_call_id=identity[1], checkpoint_ns=checkpoint_ns,
                            snapshot=activation_read_snapshot,
                        )
                        pending_catalog = skill_catalog_from_activation(
                            original, read_source_payload, pending_source_ids=pending_ids,
                        )
                # 关闭正文读取快照后才安装 CSM 状态，避免持读锁进入控制状态写事务。
                if frozen_skills is not None:
                    install_frozen_skill_catalog(
                        context_source_manager, frozen_skills,
                        include_instructions="skill_load" in tool_set.tool_names,
                        pending_catalog=pending_catalog, rebuild=rebuild,
                    )
                if (rebuild is not None or context_source_manager.needs_runtime_source_restore()
                        or (not continuing and any(state.source_kind == "runtime_state" for state in controls))):
                    owner.install_runtime_context_sources(session_id, thread_id, context_source_manager, rebuild=rebuild)
                install_channel_context(context_source_manager, session_id, thread_id, rebuild)
                memory_view = owner.read_memory_view() if owner.read_memory_view is not None else None
                if memory_view is not None:
                    install_memory_context_source(
                        context_source_manager, memory_view, rebuild,
                        previous.seal_binding.prefix.state.source_frames
                        if previous is not None and previous.seal_binding is not None else (),
                    )

                missing_baselines: set[str] = set()
                source_histories = {}

                def read_committed_source(
                    descriptor: ContextSourceDescriptor, revision: str | None,
                ) -> tuple[str, object] | None:
                    try:
                        include_history = (revision is None and previous is None
                                           and descriptor.root_placement == "root_eligible"
                                           and not descriptor.replaces_retained_history)
                        versions = owner.read_applied_resource_sources(
                            session_id, thread_id, checkpoint_ns=checkpoint_ns,
                            assembly_id=previous.assembly_id if previous is not None else None,
                            source_id=descriptor.source_id, source_kind=descriptor.source_kind,
                            inherited_only=revision is None, include_history=include_history,
                        )
                    except MissingActivationBody:
                        if not descriptor.allow_missing_on_new_turn:
                            raise
                        if (turn_id is None or previous is None or previous.turn_id == turn_id
                                or (previous.session_id, previous.thread_id) != (session_id, thread_id)):
                            raise
                        # 只允许已核过当前来源的新 Turn 放弃旧 diff 基准；精确读取与审批恢复仍严格。
                        missing_baselines.add(descriptor.source_id)
                        return None
                    if not versions:
                        if revision is not None:
                            raise RuntimeError(f"source-cut-frontier-conflict: 缺少已采用的来源 {descriptor.source_id} {revision}")
                        return None
                    if versions[-1][0].root_placement != descriptor.root_placement:
                        raise RuntimeError(f"source-cut-frontier-conflict: 来源角色冲突 {descriptor.source_id}")
                    if include_history:
                        source_histories[descriptor.source_id] = recover_source_history(descriptor, versions)
                    prior = versions[-1][0].revision, versions[-1][1]
                    if revision is not None and prior[0] != revision:
                        raise RuntimeError("source-cut-frontier-conflict: 控制版本与可见来源不一致: "
                                           + descriptor.source_id)
                    return prior

                install_user_instructions(
                    context_source_manager, owner.read_user_instructions() if owner.read_user_instructions else None, rebuild,
                )
                inherit = rebuild is None and (previous is None or
                    (previous.session_id, previous.thread_id) != (session_id, thread_id))
                install_frozen_agents_md_chain(context_source_manager, agents_chain, rebuild=rebuild)
                install_frozen_resource_sources(
                    context_source_manager, frozen_sources, rebuild=rebuild,
                    fork_history=fork_history, families=owner.frozen_context_sources,
                )
                inherited_baselines = context_source_manager.recover_baselines(
                    read_committed_source, inherit=inherit, policy_keys=tool_set.policy_keys,
                ) if rebuild is None else {}
                frozen = context_source_manager.prepare_sources(rebuild, inherited_baselines=inherited_baselines)
                if (rebuild is not None and rebuild.transition.reason == EpochReason.REWIND
                        and rebuild.source_assembly_id and rebuild.rewind_source_refs):
                    for descriptor in _cut_sources(frozen):
                        versions = owner.read_applied_resource_sources(
                            session_id, thread_id, checkpoint_ns=checkpoint_ns, assembly_id=rebuild.source_assembly_id,
                            source_id=descriptor.source_id, source_kind=descriptor.source_kind,
                            inherited_only=False, include_history=True, visible_refs=rebuild.rewind_source_refs,
                        )
                        if versions:
                            history = recover_source_history(descriptor, versions)
                            frozen = reconcile_source_cut(frozen, history, rebuild.transition.transition_id)
                allowed = {
                    source.descriptor.source_id for source in frozen.sources
                    if source.descriptor.policy_key is None or source.descriptor.policy_key in tool_set.policy_keys
                }
                batch = PendingContextSourceBatch(
                    deltas=tuple(delta for delta in frozen.deltas if delta.source_id in allowed),
                    sources=tuple(
                        replace(source, history=history) if (history := source_histories.get(source.descriptor.source_id)) else source
                        for source in frozen.sources if source.descriptor.source_id in allowed
                    ),
                )
                if batch.deltas:
                    changed = {delta.source_id for delta in batch.deltas}
                    rendered = tuple(source.content for source in batch.sources
                                     if source.descriptor.source_id in changed and source.descriptor.read_frozen is rendered_content)
                    if rendered:
                        owner.retain_rendered_sources(session_id, thread_id, checkpoint_ns=checkpoint_ns, contents=rendered)
                seed_source = owner.internal_seed_source(session_id, thread_id, execution_id) if (
                    admission.execution_origin == "internal"
                ) else None
                with ExitStack() as reads:
                    assemblies = owner._storage.assemblies
                    active_prefix = active_prefix and rebuild is None and selection.origin is not None
                    read_snapshot = reads.enter_context(owner._context_reader.open_snapshot(
                        session_id, thread_id, checkpoint_ns, active_prefix=active_prefix,
                    ))
                    committed_sequence, selection_origin, notice_sequence = _selection_position(read_snapshot)
                    notice_changed = active_prefix and selection.notice_sequence != notice_sequence
                    # 后台可能只提交了内存尾部的一部分。换代后回到常规快照，允许历史读取原子修复索引。
                    reuse = (active_prefix and not notice_changed and selection.origin == selection_origin
                             and committed_sequence <= selection.item_sequence)
                    if active_prefix and not reuse:
                        reads.close()
                        # 外部发布与图尾部共用提交顺序。先释放快照，再等已接纳的工具组落盘。
                        if notice_changed:
                            queue.flush_sync()
                        read_snapshot = reads.enter_context(owner._context_reader.open_snapshot(session_id, thread_id, checkpoint_ns))
                        committed_sequence, selection_origin, notice_sequence = _selection_position(read_snapshot)
                    canonical_manifest = read_snapshot.manifest
                    history_gaps: set[str] = set()
                    prior_receipt = False
                    if reuse:
                        latest_id = previous.assembly_id
                        item_sequence = selection.item_sequence
                        items = selection.selected_items(thread_id)
                    else:
                        if continuing and committed_sequence < selection.item_sequence:
                            raise ProviderPreparationConflict("context-prepare-state-conflict: 选集变化前须先提交已接纳的尾部")
                        latest_id = assemblies._latest_context_assembly_id_connection(
                            read_snapshot.connection, session_id, thread_id, checkpoint_ns=checkpoint_ns,
                        )
                        if latest_id != (None if previous is None else previous.assembly_id):
                            if fork_history is not None:
                                raise ProviderPreparationConflict("context-prepare-state-conflict: Fork 来源切点已推进")
                            if missing_baselines:
                                raise ProviderPreparationConflict("context-prepare-state-conflict: 缺失来源的前驱已变化")
                            previous = None if latest_id is None else assemblies._read_context_assembly_connection(
                                read_snapshot.connection, session_id, thread_id,
                                assembly_id=latest_id, checkpoint_ns=checkpoint_ns,
                                validated_predecessors=validated_predecessors,
                            )[0]
                        prior_receipt = previous is not None and any(
                            source.contribution_kind == "history_tool_receipt" for source in previous.contributions
                        )
                        inherited_items = None
                        if prefix is not None and previous is prefix.snapshot:
                            if not prefix.matches(read_snapshot, latest_id):
                                raise ProviderPreparationConflict("context-prepare-state-conflict: 跨轮前驱在准备期间变化")
                            # 准入与冻结之间可以出现新通知。以当前快照的有序尾部及闭合结论为准。
                            tail = owner._closed_provider_tail(read_snapshot, admission, latest_id)
                            if tail is not None:
                                inherited_items = selection.inherit(prefix, tail)
                        if inherited_items is not None:
                            read_snapshot.connection.execution.selection_layout = prefix.layout
                            items = inherited_items
                            inherited_snapshot = previous
                            reuse = True
                        else:
                            selected_tail = None
                            if previous is not None and not notice_changed and not prior_receipt and not any(
                                source.source_kind == "history_gap" for source in previous.contributions
                            ):
                                selected_tail = owner._provider_preflight_selection(read_snapshot, admission, latest_id)
                            items = owner._storage.checkpoints.committed_context_items(
                                read_snapshot, predecessor=previous, selected_tail=selected_tail, history_gaps=history_gaps,
                                restored=restored_items(read_snapshot.connection, validated_predecessors, previous)
                                if selected_tail is not None else None,
                            )
                        item_sequence = committed_sequence
                    if rebuild is not None and rebuild.transition.reason == EpochReason.COMPACTION and (cuts := _cut_sources(batch)):
                        summary_end = max((i + 1 for i, item in enumerate(items)
                                           if item.semantic_kind == "compaction_summary"), default=len(items))
                        histories = owner._storage.compactions.retained_source_histories(
                            read_snapshot.connection, (session_id, thread_id), checkpoint_ns,
                            rebuild.source_assembly_id, tuple(item.item_id for item in items[summary_end:]), cuts,
                        )
                        for history in histories:
                            batch = reconcile_source_cut(batch, history, rebuild.transition.transition_id)
                    csm_batch = batch
                    if seed_source is not None:
                        batch = replace(batch, sources=(*batch.sources, seed_source))
                    initial_assembly = previous is not None and (
                        previous.session_id, previous.thread_id
                    ) != (session_id, thread_id)
                    missing_baselines.intersection_update(allowed)
                    if missing_baselines:
                        batch = replace(batch, sources=(*batch.sources, ContextSourceSnapshot(
                            descriptor=ContextSourceDescriptor(
                                source_id="source-gap", source_kind="source_gap", name="上下文来源重建",
                                description="已采用来源的旧版本缺失", internal_locator="source-gap",
                                replaces_retained_history=True,
                            ),
                            revision=model_call_id, content="、".join(sorted(missing_baselines))
                            + " 的旧版本无法读取，本次已按当前授权提供完整内容。",
                            tracked=False, applied_revision=None,
                        )))
                    if history_gaps:
                        # 提示仅属于本次请求的来源，不能生成用户消息或补写损坏的历史。
                        notice = ContextSourceSnapshot(
                            descriptor=ContextSourceDescriptor(
                                source_id="history-gap", source_kind="history_gap", name="历史记录缺失",
                                description="已结束的历史记录部分不可读", internal_locator="history-gap",
                                replaces_retained_history=True,
                            ),
                            revision="v1", content="上下文不完整，部分历史记录无法读取，已保留其余内容。",
                            tracked=False, applied_revision=None,
                        )
                        batch = replace(batch, sources=(*batch.sources, notice))
                    history_receipts = owner._storage.checkpoints.validate_selected_tool_boundary(
                        read_snapshot, item_ids=tuple(item.item_id for item in items), history_gaps=history_gaps,
                    ) if history_gaps or missing_tool_calls or prior_receipt or (verified_root and not reuse) else {}
                    missing_calls = frozenset() if reuse else owner._context_reader.frozen_missing_tool_calls(read_snapshot, tuple(
                        item.item_id for item in items if item.semantic_kind == "tool_call"
                    ))
                    # 导入 assembly 是目标本地历史，不是目标已 applied 的请求前缀。
                    # 首次请求只携带实际复制并封存的来源，不回读源会话或未复制正文。
                    retained = rebuild.source_assembly if rebuild is not None else previous if initial_assembly else None
                    retained_refs = rebuild.retained_source_refs if rebuild is not None else frozenset(
                        (ref_id, identity[1]) for ref_id, identity in _frozen_source_refs(retained)[0].items()
                    ) if retained is not None else frozenset()
                    rewind_refs = rebuild.rewind_source_refs if rebuild is not None else frozenset()
                    predecessors = (previous,) if retained is previous else (previous, retained)
                    # 未曾被目标跟踪的来源不能仅凭历史登记获得当前资格。
                    resource_kinds = frozenset(family.source_kind for family in owner.frozen_context_sources)
                    managed_kinds = resource_kinds | {MEMORY_CONTEXT_SOURCE.source_kind, USER_INSTRUCTIONS_KIND,
                                                      "channel_rules", "channel_bindings"}
                    unbound = set()
                    for snapshot in predecessors:
                        if snapshot is None:
                            continue
                        missing = contributed_resource_ids(snapshot, managed_kinds).difference(allowed)
                        if not missing:
                            continue
                        # 再次 Fork 时停用说明已随历史复制，不恢复跟踪，也不再追加说明。
                        if snapshot is fork_history or (
                            snapshot is previous and not initial_assembly
                            and owner.has_confirmed_dispatch(snapshot, read_snapshot)
                        ):
                            revisions = sealed_resource_revisions(
                                snapshot, missing & contributed_resource_ids(snapshot, resource_kinds),
                            )
                            missing = missing.difference(key for key, rev in revisions.items() if rev == ABSENT_SOURCE[1])
                        unbound.update(missing)
                    excluded_sources = context_source_manager.deselected_skill_source_ids() | unbound
                    rebuild_private_sources = False
                    if previous is not None and not initial_assembly and (
                        missing_baselines or unbound or any(delta.source_kind in managed_kinds and delta.previous_revision is not None
                                       for delta in batch.deltas)
                    ):
                        # 旧记录或未知尝试没有接收证明，不能将其私有正文当作已派发历史。
                        rebuild_private_sources = bool(unbound) or not owner.has_confirmed_dispatch(previous, read_snapshot)
                    read_wait = owner.read_wait_result if history_receipts and "wait_for_thread" in tool_set.tool_names else None
                    receipt_bodies = {}
                    sources = []
                    for item in items if history_receipts or missing_calls else ():
                        if item.item_id in history_receipts:
                            kind = "history_tool_receipt"
                            body = history_receipts[item.item_id]
                        elif item.item_id in missing_calls:
                            kind = "fork_tool_receipt"
                            body = {"call_item_id": item.item_id}
                        else:
                            continue
                        identity = f"{kind.replace('_', '-')}:{item.item_id}"
                        if read_wait is not None and body.get("outcome") in {"interrupted", "success"}:
                            calls = item.payload.get("tool_calls", [item.payload])
                            projection = item.projection_identity
                            if (len(calls) == 1 and calls[0]["name"] == "wait_for_thread" and projection is not None
                                    and projection.model_call_id and len(ids := normalized_tool_call_ids(item)) == 1):
                                operation = software_tool_operation_id(
                                    "wait", session_id, thread_id, projection.model_call_id, next(iter(ids)),
                                )
                                result = read_wait(session_id, thread_id, operation, calls[0].get("args"))
                                if result is not None:
                                    body = {**body, "operation_id": operation, "wait_result": result}
                                    identity += ":" + operation
                        revision = "2" if kind == "history_tool_receipt" else "1"
                        if revision == "2":
                            identity += ":v2"
                        sources.append(ContextContribution(
                            contribution_id=identity, source_kind=kind, source_revision=revision,
                            contribution_kind=kind, body=body,
                            content_hash=contribution_content_hash(kind, body),
                        ))
                        receipt_bodies[identity] = body
                    registered_sources = selection.contributions if selection is not None else {}
                    sources.extend(source_contributions(batch, registered=registered_sources))
                    additions = tuple(source for source in sources if registered_sources.get(source.contribution_id) is not source)
                    if additions:
                        # 仅登记新来源需要离开读事务，写入后重新核对视图。无写入时沿用选集快照。
                        reads.close()
                        # 本次请求持有冻结正文，登记清单不把历次来源留在 Saver 草稿中。
                        assemblies.register_context_contributions(
                            session_id, thread_id, tuple((source, None) for source in additions),
                            checkpoint_ns=checkpoint_ns,
                        )
                        read_snapshot = reads.enter_context(owner._context_reader.open_snapshot(session_id, thread_id, checkpoint_ns))
                    if selection is not None:
                        selection.contributions = {source.contribution_id: source for source in sources}
                    bodies = {source.contribution_id: source.body for source in sources}
                    if additions and read_snapshot.manifest != canonical_manifest:
                        current_sequence, current_origin, current_notice = _selection_position(read_snapshot)
                        if (not reuse or current_origin != selection_origin or current_sequence > item_sequence
                                or current_notice != notice_sequence
                                or read_snapshot.manifest.source_overlay_epoch != canonical_manifest.source_overlay_epoch):
                            raise ProviderPreparationConflict("context-prepare-state-conflict: 来源登记期间 canonical/view 已推进，请重新准备")
                    input_tokens = None
                    if (previous is not None and not initial_assembly
                            and previous.provider_version == provider_version and previous.model_call_id is not None):
                        input_tokens = owner._storage.executions.reported_input_tokens(
                            read_snapshot.connection, assembly_id=previous.assembly_id,
                        )
                    if isinstance(items, SelectedItems):
                        appended = committed_context_refs(items.tail, session_id=session_id, thread_id=thread_id)
                        committed = selection.canonical_refs
                        if len(appended) != len(items.tail):
                            # 同批修订仍由原选择器决定生效成员，不能按原尾部位置套用。
                            items = tuple(items)
                    else:
                        committed = committed_context_refs(items, session_id=session_id, thread_id=thread_id)
                        appended = ()
                    full_plan = owner._compose_committed_context_plan(
                        read_snapshot, plan_id=plan_id, tool_set=tool_set, committed_refs=committed,
                        predecessor=previous, appended=appended,
                        source_ids={source.contribution_id for source in sources} if reuse else None,
                    )
                    canonical = full_plan.local_index.canonical
                    if receipt_bodies:
                        full_plan = full_plan.with_same_tool_snapshot(contributions=tuple(
                            replace(source, body=receipt_bodies[source.contribution_id])
                            if source.contribution_id in receipt_bodies else source
                            for source in full_plan.contributions
                        ))
                    overlay_bodies = {}
                    contribution_resolver = ContributionResolver(full_plan.contributions)
                    for ref in full_plan.source_refs:
                        if ref.base_delta_role not in {"base", "delta"} or ref.availability != "available":
                            continue
                        contribution = contribution_resolver.resolve(ref)
                        body = owner._draft_request_body(
                            session_id, thread_id, checkpoint_ns, full_plan, ref,
                            contribution=contribution,
                        )
                        overlay_bodies[ref.ref_id] = body
                        bodies[contribution.contribution_id] = body
                    previous_bodies = selection.bodies if continuing and previous is selection.previous else (
                        {} if previous is None else owner._request_content_for_plan(
                            session_id, thread_id, checkpoint_ns, previous.as_sealed_plan(), None, snapshot=read_snapshot,
                        )
                    )
                    bodies.update(previous_bodies)
                    retained_bodies = previous_bodies
                    # rebuild 与前驱可分别加载同一 assembly；相同封存身份共用正文。
                    if retained is not None and (retained_refs or rewind_refs) and retained.assembly_id != latest_id:
                        retained_bodies = owner._request_content_for_plan(
                            session_id, thread_id, checkpoint_ns, retained.as_sealed_plan(), None, snapshot=read_snapshot,
                        )
                        bodies.update(retained_bodies)
                    transition = rebuild.transition if rebuild is not None else None

                    def compile_for(candidate_plan, candidate_items):
                        return compile_prefix_context(
                            candidate_plan, candidate_items, batch, tool_set, overlay_bodies=overlay_bodies,
                            append_after=previous if isinstance(candidate_items, SelectedItems) else None,
                            source_message_grouping=source_message_grouping,
                            previous=previous,
                            initial_assembly=initial_assembly,
                            transition=transition,
                            retained_source_assembly=retained,
                            retained_source_refs=retained_refs,
                            rewind_source_refs=rewind_refs,
                            retained_source_bodies=retained_bodies,
                            provider_profile=f"{target_format}:{provider_version}", turn_id=turn_id,
                            allow_provider_reprojection=allow_provider_reprojection,
                            deselected_source_ids=excluded_sources,
                            history_gap=bool(history_gaps or history_receipts) or prior_receipt or rebuild_private_sources,
                        )
                    compile_plan = full_plan
                    compiled = None
                    if not reuse and not history_gaps and not history_receipts:
                        compiled = compile_for(compile_plan, items)
                        _validate_provider_tool_boundary(
                            owner, read_snapshot, items, previous=previous, preparation=compiled[1],
                        )
                    boundary_items: list[CanonicalItemRecord] = []
                    # 查找真实队首；仅在本次请求有完整工具边界后才能开始选入正文。
                    insert_at = None

                    def has_catalog_member(server_id: str, revision: str) -> bool:
                        return "invoke_extension_tool" in tool_set.tool_names and any(
                            member.server_id == server_id and member.revision == revision
                            for binding in activation_snapshot.bindings if binding.resource_id == MCP_TOOL_CATALOG_RESOURCE_ID
                            for member in binding.members
                        )

                    def has_source_revision(resource_id: str, source_id: str, minimum: int) -> bool:
                        return any(
                            binding.resource_id == resource_id
                            and int(dict(binding.source_lineage_ref.sources).get(source_id, "0")) >= minimum
                            for binding in activation_snapshot.bindings
                        )

                    for item in owner._storage.executions.boundary_input_items(
                        read_snapshot, execution_id=execution_id, turn_id=turn_id, after_sequence=item_sequence,
                        has_catalog_member=has_catalog_member, has_source_revision=has_source_revision,
                    ):
                        if insert_at is None:
                            insert_at = next((index for index, ref in enumerate(full_plan.refs)
                                              if ref.ref_type != "canonical_item"), len(full_plan.refs))
                        trial_items = (*items, item)
                        trial = compile_plan.with_same_tool_snapshot(refs=(*compile_plan.refs[:insert_at],
                            ContextRef.canonical_item(item, session_id=session_id, thread_id=thread_id),
                            *compile_plan.refs[insert_at:]))
                        trial_plan, trial_preparation = compile_for(trial, trial_items)
                        if model_capacity is not None and model_capacity.capacity_known:
                            trial_request = _project_prepared_context(
                                owner, plan=trial_plan, preparation=trial_preparation, items=trial_items, bodies=bodies,
                                activation=activation_snapshot,
                                wire_profile=wire_profile, wire_params=wire_params,
                            )
                            if trial_request.budget(model_capacity).exceeds_capacity:
                                break
                        boundary_items.append(item)
                        insert_at += 1
                        items, compile_plan = trial_items, trial
                        compiled = trial_plan, trial_preparation
                    ready_candidate = None
                    if include_automatic_compaction is not None:
                        ready_candidate = owner._storage.compactions.latest_ready(
                            session_id, thread_id, checkpoint_ns=checkpoint_ns,
                            include_automatic=include_automatic_compaction, snapshot=read_snapshot,
                        )
                        # 工具回执可能只在活动尾部。采用要替换正式视图，不能用旧视图做预算后再等父检查点。
                        if (ready_candidate is not None and queue is not None and queue.graph.checkpoint_position
                                and read_snapshot.connection.execute(
                                    "SELECT 1 FROM checkpoints WHERE checkpoint_id=?", (queue.graph.checkpoint_id,),
                                ).fetchone() is None):
                            reads.close()
                            queue.flush_sync(queue.graph.checkpoint_position)
                            raise ProviderPreparationConflict("压缩采用需按已提交的父检查点重新准备")
                # 活动前缀已经闭合。无新引导时，离开读取事务再计算本次投影。
                plan, preparation = compiled or compile_for(compile_plan, items)
                _check_plugin_mentions(items.tail if isinstance(items, SelectedItems) else items, previous, frozen_skills, turn_id)
                omitted = ()
            if derived:
                # 派生请求沿显式块计划封存，不触发主会话自动压缩。
                materialized = owner._storage.storage.read_ref_items(
                    session_id, thread_id, refs=tuple(ref for ref in plan.refs if ref.ref_type == "canonical_item"),
                    checkpoint_ns=checkpoint_ns,
                )
                request = _project_prepared_context(
                    owner, plan=plan, preparation=preparation, items=tuple(materialized.values()), bodies=bodies,
                    activation=activation_snapshot,
                    wire_profile=wire_profile, wire_params=wire_params, omitted=omitted,
                )
                return PreparedProviderContext(
                    session_id, thread_id, turn_id, execution_id, checkpoint_ns, model_call_id,
                    provider_version, target_format, plan_creation_idempotency_key, seal_idempotency_key,
                    input_hash, plan, preparation, bodies, omitted, validated_predecessors,
                    activation_snapshot, wire_profile, wire_params, model_capacity, None, None, request, None,
                    selected_items=tuple(materialized.values()),
                )

            def project(candidate_plan, candidate_preparation, candidate_items, *, content=bodies):
                return _project_prepared_context(
                    owner, plan=candidate_plan, preparation=candidate_preparation, items=candidate_items,
                    bodies=content,
                    activation=activation_snapshot,
                    wire_profile=wire_profile, wire_params=wire_params,
                )

            if boundary_items:
                canonical = tuple(ref for ref in compile_plan.refs if ref.ref_type == "canonical_item")
            if isinstance(items, SelectedItems):
                ordered = items
            else:
                by_id = {item.item_id: item for item in items}
                ordered = tuple(by_id[ref.ref_id] for ref in canonical)

            def project_replacement(coverage, summary, identity):
                start = canonical.index(coverage[0])
                if canonical[start:start + len(coverage)] != coverage:
                    raise ValueError("compaction-coverage-mismatch: 模拟范围与冻结候选不一致")
                replacement = (() if summary is None else
                               (ContextRef.canonical_item(summary, session_id=session_id, thread_id=thread_id),))
                candidate_items = (*ordered[:start], *((summary,) if summary is not None else ()), *ordered[start + len(coverage):])
                covered = {ref_identity(ref) for ref in coverage}
                replaced = []
                for ref in compile_plan.refs:
                    if ref_identity(ref) == ref_identity(coverage[0]):
                        replaced.extend(replacement)
                    if ref_identity(ref) not in covered:
                        replaced.append(ref)
                candidate_batch, content = batch, bodies
                contributions = compile_plan.contributions
                if previous is not None and (cuts := _cut_sources(batch)):
                    tail = tuple(ref.ref_id for ref in canonical[start + len(coverage):])
                    with owner._storage.storage.read_connection(session_id, thread_id, checkpoint_ns) as connection:
                        histories = owner._storage.compactions.retained_source_histories(
                            connection, (session_id, thread_id), checkpoint_ns, previous.assembly_id, tail, cuts,
                        )
                        for history in histories:
                            candidate_batch = reconcile_source_cut(candidate_batch, history, f"preview-compaction:{identity}")
                        if histories:
                            # 切点提升的基准与原尾部增量都属于试算选集，不能只替换正文。
                            known = {source.contribution_id for source in contributions}
                            extra = tuple(source for source in source_contributions(candidate_batch)
                                          if source.contribution_id not in known)
                            ordinals = assemblies.preview_source_ordinals(connection, tuple(s.contribution_id for s in extra))
                            contributions = (*contributions, *(replace(s, source_ordinal=ordinals[s.contribution_id]) for s in extra))
                            replaced.extend(request_ref(compile_plan, source) for source in extra)
                            content = {**bodies, **{source.contribution_id: source.body for source in extra}}
                candidate_plan, candidate_preparation = compile_prefix_context(
                    compile_plan.with_same_tool_snapshot(refs=tuple(replaced), contributions=contributions),
                    candidate_items, candidate_batch, tool_set,
                    overlay_bodies=overlay_bodies, source_message_grouping=source_message_grouping,
                    previous=previous, initial_assembly=initial_assembly,
                    transition=PendingPrefixEpochTransition(
                        transition_id=f"preview-compaction:{identity}", reason=EpochReason.COMPACTION,
                        turn_id=turn_id,
                    ),
                    retained_source_assembly=previous,
                    retained_source_refs=frozenset((ref_id, identity[1]) for ref_id, identity
                                                  in _frozen_source_refs(previous)[0].items())
                    if previous is not None else frozenset(),
                    retained_source_bodies=previous_bodies,
                    provider_profile=f"{target_format}:{provider_version}", turn_id=turn_id,
                    allow_provider_reprojection=allow_provider_reprojection,
                    deselected_source_ids=excluded_sources,
                )
                return project(candidate_plan, candidate_preparation, candidate_items, content=content)

            def simulate_candidate(frozen, result):
                replacing = compaction_selection_ids(frozen, tuple(ref.ref_id for ref in canonical))
                if replacing is None or result.coverage != frozen.refs:
                    raise ValueError("compaction-coverage-mismatch: 模拟范围与冻结候选不一致")
                replacing_ids = set(replacing)
                coverage = tuple(ref for ref in canonical if ref.ref_id in replacing_ids)
                summary = build_candidate_summary_item(
                    frozen, result, covered_item_ids=replacing,
                    item_sequence=max((item.item_sequence for item in items), default=0) + 1,
                    checkpoint_id=f"preview:{frozen.candidate_id}", execution_id=execution_id,
                    turn_id=turn_id, timestamp="1970-01-01T00:00:00Z",
                )
                return project_replacement(coverage, summary, frozen.candidate_id)

            def compaction_history():
                return compaction_history_items(
                    ordered, last_input=ordered.last_input if isinstance(ordered, SelectedItems) else None,
                )

            def project_retained_input(frozen=None):
                if frozen is None:
                    coverage = canonical[:len(compaction_history())]
                else:
                    replacing = compaction_selection_ids(frozen, tuple(ref.ref_id for ref in canonical))
                    if replacing is None:
                        raise ValueError("compaction-coverage-mismatch: 保留输入范围与冻结候选不一致")
                    replacing_ids = set(replacing)
                    coverage = tuple(ref for ref in canonical if ref.ref_id in replacing_ids)
                if not coverage:
                    # 同一冻结请求没有可移除历史，保留输入与实际发送共用正文和预算。
                    return request
                return project_replacement(coverage, None, "retained-input")

            def reassess_sources(sealed_snapshot, appended_items):
                # 仅来源变化时重投影；canonical 正文沿用实际冻结值及索引增量，绝不重扫历史。
                current = context_source_manager.read_sources()
                csm_ids = {source.descriptor.source_id for source in csm_batch.sources}
                effective_sources = (*current.sources, *(source for source in batch.sources
                                                        if source.descriptor.source_id not in csm_ids))
                allowed_sources = tuple(source for source in effective_sources
                    if source.descriptor.policy_key is None or source.descriptor.policy_key in tool_set.policy_keys)
                allowed_ids = {source.descriptor.source_id for source in allowed_sources}
                current_batch = PendingContextSourceBatch(
                    deltas=tuple(delta for delta in current.deltas if delta.source_id in allowed_ids),
                    sources=allowed_sources,
                )
                additions = source_contributions(current_batch)
                current_bodies = {**bodies, **{source.contribution_id: source.body for source in additions}}
                base = sealed_snapshot.as_sealed_plan()
                refs = (*tuple(request_ref(base, source) for source in additions),
                        *tuple(ContextRef.canonical_item(item, session_id=session_id, thread_id=thread_id)
                               for item in appended_items))
                current_items = tuple({item.item_id: item for item in (*items, *appended_items)}.values())
                preview_id = f"preview:{base.plan_id}"
                # 纯 composer 只分配本次预览的 assembly ordinal；不补造 registry ordinal 或持久化 receipt。
                current_plan = ContextPlanComposer.select_plan(
                    plan=base, assembly_id=preview_id, session_id=session_id, thread_id=thread_id,
                    preview_start=0, additional_refs=refs, additional_contributions=additions,
                )
                projected_plan, projected_preparation = compile_prefix_context(
                    current_plan, current_items, current_batch, tool_set,
                    overlay_bodies=overlay_bodies, source_message_grouping=source_message_grouping,
                    previous=sealed_snapshot, provider_profile=f"{target_format}:{provider_version}",
                    turn_id=turn_id,
                    deselected_source_ids=excluded_sources,
                )
                request = _project_prepared_context(
                    owner, plan=projected_plan, preparation=projected_preparation, items=current_items,
                    bodies=current_bodies,
                    activation=activation_snapshot,
                    wire_profile=wire_profile, wire_params=wire_params,
                )
                return request, source_contributions(PendingContextSourceBatch(deltas=(), sources=allowed_sources)), tool_set

            # 只沿本次活动选集的真实前驱延续。换路只重绑 epoch，撤权、选集改写和工具换代均须冷建。
            projected_prefix = None
            if selection is not None:
                state = preparation.prefix_state
                if (reuse and (previous is selection.previous or previous is inherited_snapshot)
                        and isinstance(previous.selection, AdoptedSelection)
                        and all(entry.included for entry in previous.selection.explicit)
                        and preparation.previous_assembly_id == previous.assembly_id
                        and (state.epoch == previous.seal_binding.prefix.state.epoch
                             or state.epoch.reason == EpochReason.PROVIDER_CHANGED)):
                    projected_prefix = selection.projections.lookup(wire_profile)
                else:
                    selection.projections.clear()
            request = _project_prepared_context(
                owner, plan=plan, preparation=preparation, items=items, bodies=bodies,
                activation=activation_snapshot, wire_profile=wire_profile, wire_params=wire_params,
                projected_prefix=projected_prefix, collect_prefix=selection is not None,
            )
            if input_tokens is not None and previous is not None:
                field = "input" if isinstance(wire_profile, ResponsesWireProfile) else "messages"
                suffix = previous.request_array_suffix(
                    field, request.wire_request,
                    previous_request=selection.wire_request if continuing and previous is selection.previous else None,
                )
                if suffix is not None:
                    request = replace(request, input_estimate=estimate_wire_input_suffix(suffix, input_tokens=input_tokens))
            if request.input_estimate is None and request.projected_prefix is not None:
                measured, estimate = request.projected_prefix.estimate(request.wire_request, projected_prefix)
                request = replace(request, projected_prefix=measured, input_estimate=estimate)
            return PreparedProviderContext(
                session_id, thread_id, turn_id, execution_id, checkpoint_ns, model_call_id,
                provider_version, target_format, plan_creation_idempotency_key, seal_idempotency_key,
                input_hash, plan, preparation, bodies, omitted, validated_predecessors,
                activation_snapshot, wire_profile, wire_params, model_capacity, context_source_manager, csm_batch,
                request, simulate_candidate, item_sequence, reassess_sources, project_retained_input, tuple(boundary_items),
                lambda: tuple(item.item_id for item in compaction_history()), ordered, canonical, selection_origin,
                notice_sequence=notice_sequence, reused_selection=reuse, ready_candidate=ready_candidate, inherited_snapshot=inherited_snapshot,
                activation_payloads=payloads, skill_catalog=frozen_skills,
            )
        plan = projection.plan
        preimage = _require_sealed_wire(snapshot, projection, wire_profile=wire_profile, wire_params=wire_params)
        input_requirements = ProviderInputRequirements(detect_wire_input_capabilities(preimage))
        if reused_sealed:
            ProviderContextRequest(projection, preimage, input_requirements).require_capacity(model_capacity)
        pending = {
            "assembly_id": snapshot.assembly_id, "execution_id": snapshot.execution_id,
            "snapshot": snapshot, "plan": plan, "messages": projection.messages, "wire_request": preimage,
            "input_requirements": input_requirements,
            "tools": projection.tools, "losses": projection.losses,
            "resource_refs": projection.resource_refs,
            "provider_params": {**wire_params, **({"tools": projection.tools} if projection.tools else {})},
        }
        if projection.native is not None:
            pending["native_projection"] = projection.native
        return pending


__all__ = ["PreparedProviderContext", "ProviderPreparationConflict", "prepare_context_or_reuse_seal",
           "prepared_context_plan_id", "seal_prepared_context"]


class ProviderSealInputChanged(BoundaryInputsChanged):
    """仅携带本次封存未提交的草稿 CAS 资格，不允许重写已封存请求。"""

    def __init__(self, *, creation_key: str, expected_draft_revision: int):
        super().__init__("封存期间待发输入前缀已变化")
        self.creation_key = creation_key
        self.expected_draft_revision = expected_draft_revision


def _adopt_request(owner, prepared: PreparedProviderContext, plan: ContextRequestPlan) -> ContextAssemblySnapshot:
    """普通调用保留选集和来源，不生成可重放的请求或草稿清单。"""
    session, thread, ns = prepared.session_id, prepared.thread_id, prepared.checkpoint_ns
    assembly_id = f"assembly-{create_uuid_hex()}"
    bound, details, refs = owner._bind_request_detail_refs(
        session, thread, ns, plan, assembly_id=assembly_id,
        omitted_ref_identities=frozenset(prepared.omitted), request_only_content=prepared.bodies,
    )
    snapshot = owner._context_plan_composer.assembly(
        plan=bound, assembly_id=assembly_id, session_id=session, thread_id=thread,
        turn_id=prepared.turn_id, execution_id=prepared.execution_id, model_call_id=prepared.model_call_id,
        exact_replay=False, provider_version=prepared.provider_version, target_format=prepared.target_format,
        projector_id=WIRE_PROJECTOR_ID, projector_version=WIRE_PROJECTOR_VERSION,
        seal_binding=prepared.preparation.bind(assembly_id), request_detail_refs=refs,
        omitted_ref_identities=frozenset(prepared.omitted),
    )
    registration = ContextPlanAdoption(session, thread, plan.plan_id, prepared.creation_key)
    # 普通请求只消费已提交的 activation，原事务校验来源身份并写绑定，不重复建 lineage。
    activation = prepared.activation
    bind = owner._activation_store().bind_assembly
    seal_key, boundary = prepared.seal_key, prepared.boundary_inputs
    queue = owner.active_writes()
    # 从提交视图重建的选集只使用持久前驱。活动窗口保留的预分配序号可能已在封存时重绑。
    predecessor = (queue.selection.previous if prepared.reused_selection and queue is not None
                   and not ns and prepared.source_manager is not None else None)
    if prepared.inherited_snapshot is not None:
        if queue is None or predecessor is not None or queue.predecessor is None or queue.predecessor.snapshot is not prepared.inherited_snapshot:
            raise ProviderPreparationConflict("跨轮前驱在准备期间发生变化")
        predecessor = prepared.inherited_snapshot
    if predecessor is not None and predecessor.assembly_id != prepared.preparation.previous_assembly_id:
        raise ProviderPreparationConflict("活动选集前驱在准备期间发生变化")
    selected = prepared.selected_items
    validate_adopted_tools(
        snapshot, selected, previous=predecessor,
        tail=selected.tail if isinstance(selected, SelectedItems) else None,
        prefix_model_calls=queue.selection.prefix_model_calls(selected) if predecessor is not None else None,
    )
    validated = prepared.validated_predecessors if predecessor is None else None
    # 跨 Turn 的首次采用仍等持久提交。准备期间图可能只推进检查点版本，
    # 绑定时也须由原写事务核对当前图头，否则下轮无法取得已闭合的前缀坐标。
    checkpoint = queue.graph.checkpoint_id if predecessor is not None else None
    positions = queue.selection.provisional_positions() if predecessor is not None else None
    origin = prepared.selection_origin
    manager, batch = prepared.source_manager, prepared.source_batch
    observations = manager.deferred_observations(batch) if manager is not None else frozenset()

    def commit(*, preceding_writes: Callable[[sqlite3.Connection], None] | None = None) -> None:
        owner._storage.assemblies.seal_context_assembly(
            session, thread, snapshot, seal_idempotency_key=seal_key, seal_input_hash=None,
            preceding_writes=preceding_writes,
            adopted=registration, adopted_checkpoint=checkpoint, selection_origin=origin,
            deferred_observations=observations,
            active_predecessor=predecessor, provisional_positions=positions, validated_predecessors=validated,
            checkpoint_ns=ns, prepared_details=details,
            activation_binding=lambda connection: bind(connection, snapshot=activation, assembly_id=assembly_id),
            provider_preflight=snapshot.selection_policy != "derived_request", boundary_inputs=boundary,
        )

    if (checkpoint is not None and manager is not None and not boundary
            and prepared.preparation.transition is None):
        def accept() -> None:
            if queue.selection.origin != origin or queue.selection.previous is not predecessor:
                raise ProviderPreparationConflict("source-mismatch: 请求冻结后活动选集已变化")
            manager.adopt_pending(batch, snapshot.seal_binding)
            queue.selection.publish(snapshot, prepared)

        inherited = prepared.inherited_snapshot is not None
        queue.submit_sync(
            commit, wait_for_commit=inherited, retained=(snapshot, registration, details, activation, batch, positions, predecessor),
            on_accepted=None if inherited else accept, accepts_preceding_writes=True,
            on_committed=None if inherited else lambda: manager.confirm_adoption(batch, snapshot.seal_binding),
        )
        if inherited:
            # 首次采用与在途图检查点共用事务。提交成功前不确认来源，也不允许发出请求。
            manager.acknowledge_sealed_pending(batch, snapshot.seal_binding)
            queue.selection.publish(snapshot, prepared)
            queue.predecessor = None
    else:
        if queue is not None:
            queue.flush_sync()
        commit()
        if manager is not None:
            manager.acknowledge_sealed_pending(batch, snapshot.seal_binding)
            if queue is not None and not ns:
                queue.publish_committed_selection(snapshot, prepared)
                queue.predecessor = None
    return snapshot


def seal_prepared_context(owner, prepared: PreparedProviderContext, *,
                          expected_draft_revision: int | None = None) -> dict[str, object]:
    """只提交上一步冻结的计划；原 writer 仍核 CAS、来源与容量。"""
    if prepared.source_batch is not None and prepared.source_batch.deltas:
        revisions = {receipt.source_id: (receipt.revision, receipt.previous_revision)
                     for receipt in prepared.preparation.source_revisions}
        for delta in prepared.source_batch.deltas:
            if revisions.get(delta.source_id) != (delta.revision, delta.previous_revision):
                raise ItemSchemaError("context-source-seal-receipt-conflict: 缺少冻结 CSM delta 的 applied 回执")
    prepared.request.input_requirements.require_encodable()
    if prepared.input_hash is None:
        prepared.request.require_capacity(prepared.capacity)
        try:
            snapshot = _adopt_request(owner, prepared, prepared.plan)
        except BoundaryInputsChanged as error:
            raise ProviderSealInputChanged(creation_key=prepared.creation_key, expected_draft_revision=0) from error
        # 派发消费已编码正文与采用计划。完整选集证据由显式投影入口按需展开。
        projection = replace(prepared.request.projection, assembly=snapshot, plan=snapshot.as_sealed_plan())
    else:
        plan = prepared.plan.with_same_tool_snapshot(plan_creation_idempotency_key=prepared.creation_key)
        with owner._lock:
            if expected_draft_revision is None:
                registered = owner.create_context_plan(prepared.session_id, plan, checkpoint_ns=prepared.checkpoint_ns)
            else:
                registered = owner.revise_context_plan(
                    prepared.session_id, plan, expected_revision=expected_draft_revision,
                    checkpoint_ns=prepared.checkpoint_ns,
                )
            try:
                sealed = seal_registered_plan(
                    owner, prepared.session_id, prepared.thread_id, registered.draft, registered=registered,
                    validated_predecessors=prepared.validated_predecessors,
                    seal_idempotency_key=prepared.seal_key,
                    assembly_options={
                        "turn_id": prepared.turn_id, "execution_id": prepared.execution_id,
                        "provider_version": prepared.provider_version, "model_call_id": prepared.model_call_id,
                        "target_format": prepared.target_format, "loss": (),
                        "omitted_ref_identities": frozenset(prepared.omitted),
                    },
                    wire_profile=prepared.wire_profile, wire_params=prepared.wire_params, model_capacity=prepared.capacity,
                    prepared_request=prepared.request, boundary_inputs=prepared.boundary_inputs,
                    request_input_hash=prepared.input_hash, request_only_content=prepared.bodies,
                    context_preparation=prepared.preparation, activation_snapshot=prepared.activation,
                    checkpoint_ns=prepared.checkpoint_ns,
                )
            except BoundaryInputsChanged as error:
                raise ProviderSealInputChanged(creation_key=prepared.creation_key, expected_draft_revision=registered.revision) from error
            snapshot, projection = sealed.snapshot, sealed.projection
    if projection is None:
        raise RuntimeError("source-mismatch: Provider seal 未返回本次 wire projection")
    if prepared.input_hash is not None and prepared.source_manager is not None:
        prepared.source_manager.acknowledge_sealed_pending(prepared.source_batch, snapshot.seal_binding)
        # 只发布本次新封存。复用旧请求的只读路径不能移动活动图的选集位置。
        if not prepared.checkpoint_ns and (queue := owner.active_writes()) is not None:
            queue.selection.publish(snapshot, prepared)
    result = {"assembly_id": snapshot.assembly_id, "execution_id": snapshot.execution_id,
              "snapshot": snapshot, "plan": projection.plan, "messages": projection.messages,
              "wire_request": prepared.request.wire_request,
              "tools": projection.tools, "losses": projection.losses, "resource_refs": projection.resource_refs,
              "provider_params": {**prepared.wire_params, **({"tools": projection.tools} if projection.tools else {})}}
    if projection.native is not None:
        result["native_projection"] = projection.native
    return result
