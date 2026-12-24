"""冻结来源的完整摘要：按真实请求预算分块，沿唯一模型 owner 发送和合并。"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage

from app.abstractions.trace_event_sink import TraceEventSinkProtocol
from app.agents.llm_logging_middleware import LLMLoggingMiddleware
from app.agents.model_call_execution import DerivedModelRequest, ModelCallExecution
from app.agents.model_call_graph import run_derived_agent
from app.agents.model_capability_routing import (
    ProviderModelCandidate,
    RejectedModelResponse,
    require_provider_capabilities,
)
from app.agents.model_retry_policy import allows_external_model_retry
from app.agents.provider_capabilities import ProviderCapabilityError
from app.agents.providers.request_budget import request_capacity
from app.agents.providers.request_parameters import output_token_reservation
from app.agents.summarization.retry import (
    build_summary_instruction,
    validate_summary_text,
)
from app.agents.summarization.state import (
    CompactionReductionError,
    SummaryGenerationError,
    SummaryTextError,
)
from app.core.execution_admission_context import execution_admission_scope
from app.core.identifier import create_uuid_hex
from app.core.session_thread_context import session_thread_owner_scope
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.context_compaction import (
    ContextCapacityError,
)
from app.domain.itemized.compaction import (
    CanonicalTextRange,
    FrozenCompactionRange,
    FrozenSummaryResult,
)
from app.domain.itemized.epoch.seal_binding import ContextSealPreparation
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.execution_admission import (
    DerivedExecutionReference,
    InternalExecutionIntent,
)
from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs
from app.domain.itemized.identity.refs import ContextRef, ref_identity
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.plans.contributions import ContextContribution
from app.domain.itemized.plans.request import ContextRequestPlan
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.itemized.resource_activation import ResourceActivationPolicySnapshot
from app.services.infrastructure.compaction_policy.models import (
    EndpointIdentity,
    OutputObservation,
    ResolvedPolicySnapshot,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.runtime.derived_compiler import (
    closed_source_boundaries,
)
from app.services.mapping.itemized.canonical_langchain import (
    project_summary_source,
    summary_source_groups,
)
from app.services.mapping.itemized.prefix_frames import project_text_range
from app.services.orchestration.resource_activation import ResourceActivationCoordinator

MAX_DERIVED_CALLS = 32
MAX_MERGE_LEVELS = 3


@dataclass(slots=True)
class SummaryCallBudget:
    """原任务本次运行的预算值；接管必须传回同一累计值，不能逐块重置期限。"""

    deadline: float
    calls_used: int = 0
    failure_retries_used: int = 0

    def __post_init__(self) -> None:
        if not math.isfinite(self.deadline):
            raise ValueError("摘要绝对期限必须有限")
        if type(self.calls_used) is not int or not 0 <= self.calls_used <= MAX_DERIVED_CALLS:
            raise ValueError("摘要累计调用次数必须处于0至32")
        if type(self.failure_retries_used) is not int or self.failure_retries_used not in (0, 1):
            raise ValueError("摘要累计外部失败重试次数必须是0或1")

    def require_calls(self, count: int) -> None:
        if self.calls_used + count > MAX_DERIVED_CALLS:
            raise SummaryGenerationError("compaction-call-budget-exhausted: 完整覆盖预计超过32次派生调用")
        if time.time() >= self.deadline:
            raise TimeoutError("compaction-deadline-exceeded: 摘要任务绝对期限已到")


@dataclass(frozen=True, slots=True)
class _Sources:
    items: tuple[CanonicalItemRecord, ...] = ()
    refs: tuple[ContextRef, ...] = ()
    summaries: tuple[FrozenSummaryResult, ...] = ()
    text_range: CanonicalTextRange | None = None


@dataclass(frozen=True, slots=True)
class _PlannedSummary:
    reference: DerivedExecutionReference
    sources: _Sources
    plan: ContextRequestPlan
    preparation: ContextSealPreparation
    bodies: dict[str, object]
    candidate: ProviderModelCandidate
    stage: Literal["chunk", "merge"]


class CompactionGenerator:
    """只生成候选，不切 view；后台和阻断入口使用相同冻结模型与累计预算。"""

    def __init__(
        self, *, saver: RolloutCheckpointSaver, candidates: Sequence[ProviderModelCandidate],
        activation: ResourceActivationCoordinator,
        initial_sources: Sequence[ContextContribution] = (), initial_tool_set: ToolSetSnapshot | None = None,
        trace_sink: TraceEventSinkProtocol | None = None,
        model_logs: LLMLoggingMiddleware | None = None,
        target_constraint: Mapping[str, object] | None = None,
        output_policies: Mapping[str, ResolvedPolicySnapshot] | None = None,
        observe_output: Callable[[OutputObservation], None] | None = None,
        observe_dispatch: Callable[[BaseChatModel], None] | None = None,
        authorize_idle: Callable[[], None] | None = None,
    ) -> None:
        if not candidates or any(getattr(candidate.model, "invocation_purpose", None) != "compaction" for candidate in candidates):
            raise ValueError("摘要生成必须使用已冻结的 compaction 模型，禁用隐藏 SDK 重试")
        self._saver = saver
        self._candidates = tuple(candidates)
        self._activation = activation
        self._trace_sink = trace_sink
        self._model_logs = model_logs
        self._target_constraint = target_constraint
        self._initial_sources, self._initial_tool_set = tuple(initial_sources), initial_tool_set
        self._output_policies = dict(output_policies or {})
        self._observe_output = observe_output
        self._observe_dispatch = observe_dispatch
        self._authorize_idle = authorize_idle

    def _output_policy(self, model: BaseChatModel) -> ResolvedPolicySnapshot | None:
        endpoint = model.compaction_endpoint
        return None if endpoint is None else self._output_policies.get(EndpointIdentity.model_validate(endpoint).stable_key)

    def _stage_candidates(self, stage: Literal["chunk", "merge"]) -> tuple[ProviderModelCandidate, ...]:
        candidates = []
        for candidate in self._candidates:
            snapshot = self._output_policy(candidate.model)
            parameters = candidate.model.model_kwargs
            fields = [key for key in ("max_tokens", "max_completion_tokens", "max_output_tokens") if parameters.get(key) is not None]
            # 仅复用该端点原本已发送的长度字段，不为未知能力增加请求参数。
            if snapshot is not None and len(fields) == 1:
                field = fields[0]
                limit = min(parameters[field], snapshot.output_for(stage).reservation_tokens)
                candidate = replace(candidate, model=candidate.model.model_copy(update={"model_kwargs": {**parameters, field: limit}}))
            candidates.append(candidate)
        return tuple(candidates)

    def _output_reservation(self, model: BaseChatModel, stage: Literal["chunk", "merge"]) -> int | None:
        snapshot = self._output_policy(model)
        if snapshot is None:
            return None
        output = snapshot.output_for(stage)
        return output.reservation_tokens if output.hard_limit_tokens is not None else None

    def _settle_output(
        self,
        model: BaseChatModel,
        output: AIMessage,
        call_id: str,
        accepted: bool,
        stage: Literal["chunk", "merge"],
    ) -> None:
        snapshot = self._output_policy(model)
        if snapshot is None or self._observe_output is None:
            return
        metadata, usage = output.response_metadata, output.usage_metadata
        exhausted = metadata.get("finish_reason") in {"length", "max_tokens"} or (
            metadata.get("status") == "incomplete"
            and (metadata.get("incomplete_details") or {}).get("reason") == "max_output_tokens"
        )
        complete = metadata.get("status") == "completed" or metadata.get("finish_reason") in {"stop", "end_turn"}
        basis = snapshot.output_for(stage)
        reasoning = None if usage is None else usage.get("output_token_details", {}).get("reasoning")
        total = None if usage is None else usage.get("output_tokens")
        endpoint = EndpointIdentity.model_validate(model.compaction_endpoint)
        actual_limit = output_token_reservation(model.model_kwargs, protocol=endpoint.protocol)
        self._observe_output(OutputObservation(
            settlement_id=sha256_jcs({"kind": "compaction-output:v1", "call_id": call_id}),
            basis=basis,
            completion=(
                "output_limit"
                if exhausted
                else "complete"
                if accepted and complete
                else "unknown"
            ),
            comparable=actual_limit == basis.reservation_tokens,
            input_tokens=None if usage is None else usage.get("input_tokens"),
            total_output_tokens=total, reasoning_output_tokens=reasoning,
            visible_output_tokens=None if total is None or reasoning is None else max(0, total - reasoning),
        ))

    async def generate(
        self, frozen: FrozenCompactionRange, *, budget: SummaryCallBudget,
        derived_summaries: Sequence[FrozenSummaryResult] = (), allow_external_retry: bool = False,
        publication_gate: AbstractAsyncContextManager[None] | None = None,
    ) -> FrozenSummaryResult:
        """完整结果先发布到 rollout；原 task 的完成确认由调度 owner 随后执行。"""
        budget.require_calls(0)
        # 一个绝对期限包住规划、全部网络调用、合并和发布，不为每块重置 timeout。
        async with asyncio.timeout(budget.deadline - time.time()):
            return await self._generate(frozen, budget, tuple(derived_summaries), allow_external_retry, publication_gate)

    async def _generate(
        self, frozen: FrozenCompactionRange, budget: SummaryCallBudget,
        summaries: tuple[FrozenSummaryResult, ...], allow_external_retry: bool,
        publication_gate: AbstractAsyncContextManager[None] | None,
    ) -> FrozenSummaryResult:
        candidates = self._saver._storage.compactions
        ready = await run_sync_shielded(
            candidates.read_result, frozen.session_id, frozen.thread_id, frozen.candidate_id,
            checkpoint_ns=frozen.checkpoint_ns,
        )
        if ready is not None:
            return ready
        covered = tuple(ref for summary in summaries for ref in summary.coverage)
        if frozen.refs[:len(covered)] != covered:
            raise ValueError("compaction-coverage-mismatch: 前序摘要必须覆盖冻结范围的有序前缀")
        refs = frozen.refs[len(covered):]
        materialized = await run_sync_shielded(
            self._saver._storage.storage.read_ref_items, frozen.session_id, frozen.thread_id,
            refs=refs, checkpoint_ns=frozen.checkpoint_ns,
        ) if refs else {}
        items = tuple(materialized[ref_identity(ref)] for ref in refs)
        ends = closed_source_boundaries(items) if items else ()
        units = [_Sources(summaries=(summary,)) for summary in summaries]
        start = 0
        for end in ends:
            units.append(_Sources(items[start:end], refs[start:end]))
            start = end
        if start != len(items) or not units:
            raise ValueError("compaction-source-unavailable: 冻结范围没有完整闭合的摘要边界")
        owner = ModelCallExecution(checkpointer=self._saver, session_id=frozen.session_id, thread_id=frozen.thread_id,
                                       model_logs=self._model_logs)
        chunks = await run_sync_shielded(self._pack, frozen, owner, units, stage="chunk", level=0)
        # 至少还需要一次完整合并；超预算时整项拒绝，不能先发送前32块。
        pending = await run_sync_shielded(candidates.remaining_calls, frozen, [request.reference.plan_id for request in chunks])
        budget.require_calls(pending + (1 if len(chunks) > 1 else 0))
        results = [await self._invoke(frozen, owner, request, budget, allow_external_retry) for request in chunks]
        for level in range(1, MAX_MERGE_LEVELS + 1):
            if len(results) == 1:
                break
            merged = await run_sync_shielded(
                self._pack, frozen, owner, [_Sources(summaries=(result,)) for result in results], stage="merge", level=level,
            )
            if len(merged) >= len(results):
                raise CompactionReductionError("compaction-merge-cannot-reduce: 摘要模型无法合并任何相邻结果")
            pending = await run_sync_shielded(candidates.remaining_calls, frozen,
                [request.reference.plan_id for request in merged if len(request.sources.summaries) > 1])
            budget.require_calls(pending + (1 if len(merged) > 1 else 0))
            next_results = []
            for request in merged:
                if len(request.sources.summaries) == 1:
                    # 本层单独剩余的结果直接保留，不重复摘要、不消耗调用预算。
                    next_results.append(request.sources.summaries[0])
                    continue
                result = await self._invoke(frozen, owner, request, budget, allow_external_retry)
                next_results.append(result)
            results = next_results
        if len(results) != 1:
            raise SummaryGenerationError("compaction-merge-depth-exhausted: 三层合并后仍不能完整合并")
        result = results[0]
        if result.coverage != frozen.refs or result.text_ranges:
            raise ValueError("compaction-coverage-mismatch: 最终摘要未按顺序覆盖全部冻结来源")
        # 只比较冻结来源的安全正文；不把未压缩的 root、工具定义和指令当成缩减收益。
        source_bytes = sum(len(summary.text.encode("utf-8")) for summary in summaries)
        for group in summary_source_groups(items).values():
            message = project_summary_source(group)
            source_bytes += len(message.content.encode("utf-8")) if isinstance(message.content, str) else len(canonical_json_bytes(message.content))
            if isinstance(message, AIMessage) and message.tool_calls:
                source_bytes += len(canonical_json_bytes(message.tool_calls))
        source_limit = source_bytes if self._authorize_idle is None else (source_bytes + 1) // 2
        if len(result.text.encode("utf-8")) >= source_limit:
            raise CompactionReductionError("compaction-summary-did-not-reduce: 完整摘要没有缩短冻结输入")
        budget.require_calls(0)
        async with publication_gate if publication_gate is not None else nullcontext():
            budget.require_calls(0)
            if self._authorize_idle is not None:
                self._authorize_idle()
            await run_sync_shielded(candidates.publish_result, frozen, output_refs=result.output_refs,
                                    dispatch_ref=result.dispatch_ref, completion_deadline=datetime.fromtimestamp(budget.deadline, UTC))
        return result

    @staticmethod
    def _combine(units: Sequence[_Sources]) -> _Sources:
        return _Sources(tuple(item for unit in units for item in unit.items),
                        tuple(ref for unit in units for ref in unit.refs),
                        tuple(summary for unit in units for summary in unit.summaries))

    def _plan(
        self, frozen: FrozenCompactionRange, owner: ModelCallExecution, sources: _Sources,
        *, stage: Literal["chunk", "merge"], level: int, ordinal: int,
        candidates: Sequence[ProviderModelCandidate],
    ) -> _PlannedSummary:
        identity = sha256_jcs({
            "candidate_id": frozen.candidate_id, "stage": stage, "level": level, "ordinal": ordinal,
            "refs": [ref.to_dict() for ref in sources.refs],
            "results": [result.result_ref.to_dict() for result in sources.summaries],
            "text_range": None if sources.text_range is None else sources.text_range.to_dict(),
        }).rsplit(":", 1)[1]
        reference = DerivedExecutionReference(frozen.task_id, f"summary-{identity}")
        idle = self._authorize_idle is not None
        plan, preparation, bodies = owner.compile_summary_request(
            reference=reference, checkpoint_ns=frozen.checkpoint_ns, model=candidates[0].model,
            instruction=build_summary_instruction(stage, self._target_constraint, idle=idle).content,
            items=sources.items, source_refs=sources.refs,
            derived_summaries=sources.summaries, source_assembly_id=None if idle else frozen.source_assembly_id,
            text_range=sources.text_range,
            initial_sources=self._initial_sources, initial_tool_set=self._initial_tool_set,
        )
        last_error: ContextCapacityError | ProviderCapabilityError | None = None
        for candidate in candidates:
            model = candidate.model
            projected_plan, projected_preparation = owner.project_derived_target(
                plan, preparation, model, plan_id=plan.plan_id,
            )
            try:
                request = owner.preview_summary_request(
                    plan=projected_plan, preparation=projected_preparation, bodies=bodies,
                    items=sources.items, source_refs=sources.refs, derived_summaries=sources.summaries,
                    model=model, checkpoint_ns=frozen.checkpoint_ns,
                )
                require_provider_capabilities(model, request.input_requirements, candidate=candidate)
                profile = model.profile or {}
                protocol = "responses" if "input" in request.wire_request else "chat_completions"
                capacity = request_capacity(profile, request.wire_request, protocol=protocol, summary=True)
                reservation = self._output_reservation(model, stage)
                if reservation is not None:
                    capacity = capacity.model_copy(update={"output_reservation_tokens": reservation})
                budget = request.budget(capacity)
                if budget.exceeds_capacity:
                    raise ContextCapacityError(budget)
            except (ContextCapacityError, ProviderCapabilityError) as error:
                last_error = error
                continue
            return _PlannedSummary(reference, sources, projected_plan, projected_preparation, bodies, candidate, stage)
        assert last_error is not None
        raise last_error

    def _pack(
        self, frozen: FrozenCompactionRange, owner: ModelCallExecution, units: Sequence[_Sources],
        *, stage: Literal["chunk", "merge"], level: int,
    ) -> list[_PlannedSummary]:
        """按真实 wire 预算选择闭合边界；仅独立纯文本允许完整有序分片。"""
        requests = []
        candidates = self._stage_candidates(stage)
        start = 0
        while start < len(units):
            coordinates = {"stage": stage, "level": level, "ordinal": len(requests)}
            minimum = min(start + (2 if stage == "merge" else 1), len(units))
            try:
                request = self._plan(frozen, owner, self._combine(units[start:minimum]),
                                     candidates=candidates, **coordinates)
            except (ContextCapacityError, ProviderCapabilityError):
                source = units[start]
                if stage == "merge" and start + 1 < len(units):
                    # 当前位置无法组成一对，保留本项并让后续相邻摘要尝试合并。
                    requests.append(self._plan(frozen, owner, source, candidates=candidates, **coordinates))
                    start += 1
                    continue
                if (stage != "chunk" or len(source.items) != 1 or source.summaries
                        or source.items[0].payload_kind != "text"
                        or source.items[0].semantic_kind not in {"user_input", "assistant_output"}
                        or source.refs[0].protection != "public" or not isinstance(source.items[0].payload, str)):
                    raise
                pending = [CanonicalTextRange(source.refs[0], 0, len(source.items[0].payload), len(source.items[0].payload))]
                while pending:
                    part = pending.pop()
                    project_text_range(source.items[0], part)
                    try:
                        requests.append(self._plan(
                            frozen, owner, replace(source, text_range=part),
                            stage=stage, level=level, ordinal=len(requests), candidates=candidates,
                        ))
                    except ContextCapacityError:
                        if part.end - part.start == 1:
                            raise
                        middle = (part.start + part.end) // 2
                        pending.extend((replace(part, start=middle), replace(part, end=middle)))
                    if len(requests) + len(pending) > MAX_DERIVED_CALLS:
                        raise SummaryGenerationError("compaction-call-budget-exhausted: 完整分片预计超过32次派生调用")
                start += 1
                continue
            best = (minimum, request)
            left, right = minimum + 1, len(units)
            while left <= right:
                end = (left + right) // 2
                try:
                    packed = self._plan(frozen, owner, self._combine(units[start:end]),
                                        candidates=(request.candidate,), **coordinates)
                except (ContextCapacityError, ProviderCapabilityError):
                    right = end - 1
                else:
                    best = (end, packed)
                    left = end + 1
            start, request = best
            requests.append(request)
        return requests

    async def _invoke(
        self, frozen: FrozenCompactionRange, owner: ModelCallExecution, request: _PlannedSummary,
        budget: SummaryCallBudget, allow_external_retry: bool,
    ) -> FrozenSummaryResult:
        while True:
            reference = request.reference
            identity = reference.plan_id
            prior = await run_sync_shielded(self._saver._storage.compactions.prior_request, frozen, identity)
            if prior is not None:
                outcome, result = prior
                if result is not None:
                    return result
                if outcome != "failed" or not allow_external_retry or budget.failure_retries_used:
                    raise SummaryGenerationError(f"compaction-prior-request-terminal: 原请求不可重放，outcome={outcome}")
                budget.failure_retries_used += 1
                request = await run_sync_shielded(self._retry_request, owner, request)
                continue
            budget.require_calls(1)
            admission = await run_sync_shielded(
                self._saver.admit_internal_execution, frozen.session_id, thread_id=frozen.thread_id,
                job_id=f"summary-job:{identity}", message=None, checkpoint_ns=frozen.checkpoint_ns,
                intent=InternalExecutionIntent(message_id=f"summary-message:{identity}", execution_id=f"summary-execution:{identity}",
                                               admission_idempotency_key=f"summary-admission:{identity}", derived_reference=reference),
            )
            with (
                session_thread_owner_scope(MutationIntentOwner(frozen.session_id, frozen.thread_id), langgraph_thread_id=frozen.thread_id),
                execution_admission_scope(admission, langgraph_thread_id=frozen.thread_id),
            ):
                activation = await self._activation.freeze_execution(
                    admission=admission, policy=ResourceActivationPolicySnapshot(default_boundary="turn", boundaries={}),
                    checkpoint_ns=frozen.checkpoint_ns,
                )
                def charge_dispatch() -> None:
                    budget.require_calls(1)
                    budget.calls_used += 1

                def accept_output(output: AIMessage, planned: _PlannedSummary = request) -> None:
                    if output.response_metadata.get("finish_reason") in {"length", "max_tokens"} or output.response_metadata.get("status") == "incomplete":
                        raise RejectedModelResponse("摘要输出未完整结束，不能发布候选")
                    if output.tool_calls:
                        raise RejectedModelResponse("摘要模型返回了工具调用")
                    try:
                        validate_summary_text(output.text)
                    except SummaryTextError as error:
                        raise RejectedModelResponse(str(error)) from error
                    if planned.stage == "merge" and len(output.text.encode("utf-8")) >= sum(
                        len(source.text.encode("utf-8")) for source in planned.sources.summaries
                    ):
                        raise RejectedModelResponse("合并结果没有缩短输入摘要")

                try:
                    response = await run_derived_agent(DerivedModelRequest(
                        reference, admission, frozen.checkpoint_ns, request.candidate.model, request.plan, request.preparation,
                        request.bodies, activation, str(UUID(hex=create_uuid_hex(namespace=f"model_call/{frozen.session_id}/{frozen.thread_id}"))),
                        output_reservation=lambda model, stage=request.stage: self._output_reservation(model, stage),
                        observe_output=lambda model, output, call_id, accepted, stage=request.stage: self._settle_output(
                            model,
                            output,
                            call_id,
                            accepted,
                            stage,
                        ),
                        observe_dispatch=self._observe_dispatch,
                        authorize_send=self._authorize_idle,
                    ), execution=owner, max_model_calls=MAX_DERIVED_CALLS, candidates=self._stage_candidates(request.stage),
                        charge_dispatch=charge_dispatch, accept_output=accept_output,
                        completion_deadline=datetime.fromtimestamp(budget.deadline, UTC),
                        trace_sink=self._trace_sink)
                except Exception as error:
                    if not allow_external_retry or budget.failure_retries_used or not allows_external_model_retry(error):
                        raise
                    budget.failure_retries_used += 1
                    request = await run_sync_shielded(self._retry_request, owner, request)
                    continue
            return await run_sync_shielded(
                self._saver._storage.compactions.save_summary_result, frozen,
                output_refs=response.output_refs, dispatch_ref=response.dispatch_ref,
            )

    def _retry_request(self, owner: ModelCallExecution, request: _PlannedSummary) -> _PlannedSummary:
        """补尝试保持模型、资料和指令，只使用唯一第二次请求身份。"""
        reference = replace(request.reference, plan_id=f"{request.reference.plan_id}-retry")
        plan, preparation = owner.project_derived_target(
            request.plan, request.preparation, request.candidate.model, plan_id=reference.plan_id,
        )
        return replace(request, reference=reference, plan=plan, preparation=preparation)
