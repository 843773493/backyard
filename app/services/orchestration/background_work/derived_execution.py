"""参数化派生任务：首次冻结输入，原图执行，完成事实只从 rollout 冷读。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast
from uuid import UUID

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from langchain_core.messages import AIMessage
from pydantic import JsonValue

from app.abstractions.background_task_registry import BackgroundTaskRegistryProtocol
from app.abstractions.internal_message import PreparedInternalMessage
from app.abstractions.trace_event_sink import TraceEventSinkProtocol
from app.agents.llm_logging_middleware import LLMLoggingMiddleware
from app.agents.model_call_execution import DerivedModelRequest, ModelCallExecution
from app.agents.model_call_graph import run_derived_agent
from app.agents.model_capability_routing import RejectedModelResponse
from app.core.execution_admission_context import execution_admission_scope
from app.core.identifier import create_uuid_hex
from app.core.job_context import (
    reset_current_model_plan_binding,
    set_current_model_plan_binding,
)
from app.core.path_utils import SessionCatalogComponents, workspace_context
from app.core.phase_observer import observe_phase
from app.core.session_thread_context import session_thread_owner_scope
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.background_work import (
    BackgroundTaskDescriptor,
    BackgroundTaskHandle,
    BackgroundTaskStep,
    PersistentTaskEvaluationOwner,
)
from app.domain.itemized.derived_execution import FrozenDerivedInput, NamingAdoption
from app.domain.itemized.execution_admission import (
    DerivedExecutionReference,
    InternalExecutionIntent,
)
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.identity.refs import ref_identity
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.resource_activation import ResourceActivationPolicySnapshot
from app.prompting import internal_message_factory
from app.runtime.agent_runtime import build_model_plan_candidates
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.provider_usage.capture import usage_purpose
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.orchestration.resource_activation import ResourceActivationCoordinator

if TYPE_CHECKING:
    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.tools import BaseTool

    from app.services.business.agent_tool_settings.service import (
        AgentToolSettingsService,
    )


def _accept_history_response(output: AIMessage) -> None:
    metadata = output.response_metadata
    if (metadata.get("finish_reason") in {"length", "max_tokens"} or metadata.get("status") == "incomplete"
            or output.tool_calls):
        raise RejectedModelResponse("完整历史批次未得到完整的无工具模型响应")


class DerivedExecutionHandler:
    kind = "derived_execution"
    version = 2
    effect: Literal["derived_request"] = "derived_request"

    def __init__(self, *, saver: RolloutCheckpointSaver, config: ConfigService,
                 activation: ResourceActivationCoordinator,
                 registry: Callable[[], BackgroundTaskRegistryProtocol], workspace_id: str,
                 workspace_root: Path, session_catalog: SessionCatalogComponents,
                 trace_sink: TraceEventSinkProtocol, tool_settings: Callable[[], AgentToolSettingsService],
                 tool_runtime: Callable[[FrozenDerivedInput], tuple[tuple[BaseTool, ...], tuple[AgentMiddleware, ...]]],
                 model_logs: LLMLoggingMiddleware | None = None,
                 authorize_evaluation: Callable[[PersistentTaskEvaluationOwner, str, str], Awaitable[None]] | None = None,
                 adopt_title: Callable[[str, str, str, NamingAdoption, tuple[str, ...], bool], Awaitable[None]] | None = None) -> None:
        self._saver = saver
        self._config = config
        self._activation = activation
        self._registry = registry
        self._workspace_id, self._workspace_root = workspace_id, workspace_root
        self._session_catalog = session_catalog
        self._tool_settings, self._tool_runtime = tool_settings, tool_runtime
        self._trace_sink = trace_sink
        self._authorize_evaluation = authorize_evaluation
        self._model_logs = model_logs
        self._adopt_title = adopt_title

    @staticmethod
    def descriptor_input(descriptor: BackgroundTaskDescriptor) -> tuple[DetailRef, str, datetime]:
        payload = descriptor.payload
        if set(payload) - {"evaluation_owner", "naming_adoption", "naming_suggestion_revision", "log_purpose"} != {"input_ref", "checkpoint_ns", "deadline"}:
            raise ValueError("派生 descriptor 字段无效")
        if "evaluation_owner" in payload:
            PersistentTaskEvaluationOwner.model_validate(payload["evaluation_owner"])
        if "naming_adoption" in payload:
            NamingAdoption.model_validate(payload["naming_adoption"])
        if "naming_suggestion_revision" in payload:
            revision = payload["naming_suggestion_revision"]
            if type(revision) is not int or revision < 1:
                raise ValueError("命名建议缺少原会话版本")
        if "log_purpose" in payload and payload["log_purpose"] not in ("generic_derived", "memory_extraction"):
            raise ValueError("派生 descriptor 日志用途无效")
        namespace, deadline = payload["checkpoint_ns"], payload["deadline"]
        if not isinstance(namespace, str) or not isinstance(deadline, str):
            raise TypeError("派生 descriptor 缺少合法 namespace 或期限")
        absolute = datetime.fromisoformat(deadline)
        if absolute.tzinfo is None:
            raise ValueError("派生期限必须带时区")
        return DetailRef.from_dict(payload["input_ref"]), namespace, absolute

    def initial_checkpoint(self, descriptor: BackgroundTaskDescriptor) -> dict[str, JsonValue]:
        self.descriptor_input(descriptor)
        return {}

    def validate_checkpoint(self, checkpoint: dict[str, JsonValue]) -> None:
        if checkpoint:
            raise ValueError("派生任务 checkpoint 不得复制输入或执行事实")

    def deadline(self, handle: BackgroundTaskHandle) -> datetime:
        return self.descriptor_input(handle.descriptor)[2]

    def read_input(self, handle: BackgroundTaskHandle) -> FrozenDerivedInput:
        ref, namespace, deadline = self.descriptor_input(handle.descriptor)
        frozen = self._saver.read_derived_input(handle.session_id, handle.thread_id, ref, checkpoint_ns=namespace)
        if frozen.task_id != handle.task_id or frozen.deadline != deadline:
            raise ValueError("source-mismatch: 派生任务与冻结输入不一致")
        return frozen

    @staticmethod
    def execution_id(frozen: FrozenDerivedInput) -> str:
        return f"derived-execution:{frozen.plan_id}"

    def completed_result(self, frozen: FrozenDerivedInput) -> dict[str, object] | None:
        return self._saver.completed_derived_result(
            frozen.session_id, frozen.thread_id, self.execution_id(frozen), checkpoint_ns=frozen.checkpoint_ns,
        )

    async def _complete(self, handle: BackgroundTaskHandle, result: dict[str, object], *, under_admission: bool) -> BackgroundTaskStep:
        if "naming_adoption" in handle.descriptor.payload:
            if self._adopt_title is None:
                raise RuntimeError("自动命名未安装原目录结果处理")
            with workspace_context(self._workspace_id, self._workspace_root, session_catalog=self._session_catalog):
                await self._adopt_title(
                    handle.session_id, handle.thread_id, handle.task_id,
                    NamingAdoption.model_validate(handle.descriptor.payload["naming_adoption"]),
                    tuple(ref["output_id"] for ref in cast(list[dict[str, str]], result["output_refs"])), under_admission,
                )
        return BackgroundTaskStep({}, completed=True, result=cast(dict[str, JsonValue], result))

    async def reconcile(self, handle: BackgroundTaskHandle) -> BackgroundTaskStep | None:
        frozen = await run_sync_shielded(self.read_input, handle)
        result = await run_sync_shielded(self.completed_result, frozen)
        if result is not None:
            await run_cleanup_shielded(lambda: run_sync_shielded(
                self._saver.release_derived_input, frozen.session_id, frozen.thread_id,
                plan_id=frozen.plan_id, checkpoint_ns=frozen.checkpoint_ns,
            ))
        return None if result is None else await self._complete(handle, result, under_admission=True)

    async def abandon(self, handle: BackgroundTaskHandle, *, outcome: Literal["failed", "cancelled"]) -> None:
        frozen = await run_sync_shielded(self.read_input, handle)
        await run_sync_shielded(
            self._saver.release_derived_input, frozen.session_id, frozen.thread_id,
            plan_id=frozen.plan_id, checkpoint_ns=frozen.checkpoint_ns,
        )

    async def step(self, handle: BackgroundTaskHandle) -> BackgroundTaskStep:
        with workspace_context(self._workspace_id, self._workspace_root, session_catalog=self._session_catalog):
            return await self._execute(handle)

    async def _execute(self, handle: BackgroundTaskHandle) -> BackgroundTaskStep:
        frozen = await run_sync_shielded(self.read_input, handle)
        instruction: str | PreparedInternalMessage = frozen.instruction
        payload = handle.descriptor.payload
        log_purpose = cast(str | None, payload.get("log_purpose"))
        if "naming_adoption" in payload or "naming_suggestion_revision" in payload:
            log_purpose = "session_naming"
        if "evaluation_owner" in handle.descriptor.payload:
            evaluation = PersistentTaskEvaluationOwner.model_validate(payload["evaluation_owner"])
            log_purpose = "persistent_task_history_batch" if evaluation.batch_key is not None else "persistent_task_check"
            if self._authorize_evaluation is None:
                raise RuntimeError("派生模型判断未安装原 Run 校验")
            await observe_phase(evaluation.run_id, "task.check.before_derived_start", details={
                "task_id": evaluation.task_id, "derived_task_id": handle.task_id,
            })
            await self._authorize_evaluation(evaluation, handle.session_id, handle.thread_id)
            instruction = PreparedInternalMessage(
                frozen.instruction, internal_message_factory.metadata_for(kind="persistent_task_check"),
            )
        async with AsyncExitStack() as resources:
            resources.push_async_callback(run_cleanup_shielded, lambda: run_sync_shielded(
                self._saver.release_derived_input, frozen.session_id, frozen.thread_id,
                plan_id=frozen.plan_id, checkpoint_ns=frozen.checkpoint_ns,
            ))
            tools, middleware = ((), ()) if frozen.bounded_text is not None else await run_sync_shielded(self._tool_runtime, frozen)

            def permit(tool_id: str) -> bool:
                policies, _ = self._tool_settings().derived_tools(handle.agent_id, (tool_id,))
                policy = policies[tool_id]
                return policy.execution_enabled and not policy.confirmation_required

            runtime, credentials = await self._config.prepare_frozen_model_plan_binding(frozen.model_plan)
            with self._config.use_llm_credentials(credentials):
                candidates = await run_sync_shielded(
                    build_model_plan_candidates, self._config, runtime, invocation_purpose="derived",
                    gateway_id=frozen.gateway_id,
                    release=lambda model: resources.push_async_callback(run_cleanup_shielded, model.aclose),
                )
            model = candidates[0].model
            resources.callback(reset_current_model_plan_binding, set_current_model_plan_binding(frozen.model_plan))
            reference = DerivedExecutionReference(frozen.task_id, frozen.plan_id)
            owner = ModelCallExecution(checkpointer=self._saver, session_id=frozen.session_id, thread_id=frozen.thread_id,
                                       model_logs=self._model_logs)
            items = ()
            if frozen.refs:
                materialized = await run_sync_shielded(
                    self._saver._storage.storage.read_ref_items, frozen.session_id, frozen.thread_id,
                    checkpoint_ns=frozen.checkpoint_ns, refs=frozen.refs,
                )
                items = tuple(materialized[ref_identity(ref)] for ref in frozen.refs)
            summary = await run_sync_shielded(self._saver.read_derived_summary, frozen)
            plan, preparation, bodies = await run_sync_shielded(
                owner.compile_derived_request, reference=reference, checkpoint_ns=frozen.checkpoint_ns,
                model=model, instruction=instruction, items=items, source_refs=frozen.refs,
                source_assembly_id=frozen.source_assembly_id,
                source_view_id=frozen.source_view_id,
                initial_sources=frozen.initial_sources,
                initial_tool_set=frozen.initial_tool_set,
                summary=summary,
                bounded_text=frozen.bounded_text,
            )
            admission = await run_sync_shielded(
                self._saver.admit_internal_execution, frozen.session_id, thread_id=frozen.thread_id,
                job_id=f"derived-job:{frozen.plan_id}", message=None, checkpoint_ns=frozen.checkpoint_ns,
                intent=InternalExecutionIntent(message_id=f"derived-message:{frozen.plan_id}",
                    execution_id=self.execution_id(frozen), admission_idempotency_key=f"derived-admission:{frozen.plan_id}",
                    derived_reference=reference),
            )
            detail = "naming_suggestion" if "naming_suggestion_revision" in payload else log_purpose
            with (
                usage_purpose("derived", detail or "derived"),
                session_thread_owner_scope(MutationIntentOwner(frozen.session_id, frozen.thread_id), langgraph_thread_id=frozen.thread_id),
                execution_admission_scope(admission, langgraph_thread_id=frozen.thread_id),
            ):
                activation = await self._activation.freeze_execution(
                    admission=admission, policy=ResourceActivationPolicySnapshot(default_boundary="turn", boundaries={}),
                    checkpoint_ns=frozen.checkpoint_ns,
                )
                await run_derived_agent(DerivedModelRequest(
                    reference, admission, frozen.checkpoint_ns, model, plan, preparation, bodies,
                    activation, str(UUID(hex=create_uuid_hex(namespace=f"model_call/{frozen.session_id}/{frozen.thread_id}"))),
                    log_task_type=log_purpose,
                ), execution=owner, max_model_calls=frozen.max_model_calls, candidates=candidates,
                    accept_output=_accept_history_response if frozen.bounded_text is not None and frozen.bounded_text.view_id is None else None,
                    tools=tools, middleware=middleware, allowed_tool_ids=frozen.allowed_tool_ids,
                    derived_tool_permit=permit, completion_deadline=frozen.deadline,
                    publication_gate=self._registry().derived_publication(handle), trace_sink=self._trace_sink)
            result = await run_sync_shielded(self.completed_result, frozen)
            if result is None:
                raise RuntimeError("派生图返回后缺少完整 canonical 结果")
            return await self._complete(handle, result, under_admission=False)
