"""执行控制循环：通过显式 ports 协调执行，不继承 public service 状态。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, aclosing
from functools import partial
from typing import TYPE_CHECKING

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from langchain_core.messages import HumanMessage

from app.agents.channel_context import ChannelExecution, current_channels
from app.agents.checkpoint_recovery import (
    GRAPH_EXECUTION_METADATA,
    GRAPH_RECOVERY_SHAPE_METADATA,
    CheckpointRecoveryRejectedError,
    checkpoint_graph_recovery,
    graph_execution_metadata,
    pending_tool_checkpoint,
)
from app.agents.execution_checkpoint import (
    AcceptedExecutionInput,
    checkpoint_accepted_execution_input,
    finalize_assistant_checkpoint,
)
from app.agents.extension_dispatch_batch import (
    ExtensionDispatchBatch,
    current_extension_dispatch_batch,
)
from app.agents.graph_binding import DEEP_AGENT_GRAPH_BINDING
from app.agents.tool_identity import EXTENSION_TOOL_INVOKER_NAME
from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import (
    reset_current_execution_admission,
    set_current_execution_admission,
)
from app.core.execution_identity import get_current_gateway_id
from app.core.failures import execution_failure_message, report_failure
from app.core.job_context import (
    reset_active_tool_name,
    reset_current_agent_id,
    reset_current_job_id,
    reset_current_model_plan_binding,
    reset_interruptible_phase,
    set_active_tool_name,
    set_current_agent_id,
    set_current_job_id,
    set_current_model_plan_binding,
    set_interruptible_phase,
)
from app.core.job_event_bus import EventType
from app.core.model_delta_context import (
    clear_model_run_id_queue,
    reset_current_model_delta_sink,
    set_current_model_delta_sink,
)
from app.core.phase_observer import observe_phase
from app.core.session_interrupt_state import (
    JobInterrupt,
    SessionInterruptState,
    current_job_interrupt,
)
from app.core.session_thread_context import session_thread_owner_scope
from app.core.shielded_cleanup import run_sync_shielded
from app.core.turn_execution_scope import (
    AgentControlInbox,
    AgentLoopControlCoordinator,
    TurnExecutionScopeRegistry,
    reset_current_turn_execution_scope,
    set_current_turn_execution_scope,
)
from app.domain.itemized.errors import InternalExecutionInterruptedError
from app.domain.itemized.execution_admission import (
    ExecutionAdmission,
    ExecutionBinding,
    InternalExecutionIntent,
    TurnExecutionIdentity,
)
from app.domain.itemized.execution_queue import ExecutionQueueRecord
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.itemized.resource_activation import (
    ResourceActivationSnapshotRef,
    ResourceProvenanceRef,
)
from app.domain.model_plan import ExecutionModelPlanBinding
from app.runtime.agent_runtime import AGENT_GRAPH_RECURSION_LIMIT
from app.schemas.event import ModelTokenUsagePayload
from app.schemas.gateway.channels import (
    ChannelThreadContextDTO,
    ChannelThreadContextRequest,
)
from app.schemas.internal_v2.message import AttachmentRef
from app.services.business.message_display import DISPLAY_CONTENT_METADATA_KEY
from app.services.infrastructure.config.state import (
    restore_environment_secret_references,
)
from app.services.infrastructure.mcp.extension_catalog import (
    ExtensionCatalogUnavailableError,
)
from app.services.infrastructure.message_stream_store import (
    DisplayQueue,
    MessageStreamWriter,
)
from app.services.infrastructure.provider_usage.capture import usage_purpose
from app.services.infrastructure.rollout_context.checkpoint.write_queue import (
    retained_bytes,
)
from app.services.infrastructure.rollout_context.execution.item_commits import (
    TranscriptCommit,
)
from app.services.orchestration.event_stream.contracts import AgentEventStreamResult
from app.services.orchestration.event_stream.model_events import (
    last_model_token_usage,
)
from app.services.orchestration.execution.failures import (
    handle_execution_cancelled,
    handle_execution_failure,
)
from app.services.orchestration.execution.model_call import ExecutionModelCallAdapter
from app.services.orchestration.execution.ports import (
    ExecutionAgentRuntime,
    ExecutionPorts,
    PreparedExecution,
    prepared_execution,
)
from app.services.orchestration.execution.retry import run_agent_with_retries
from app.services.orchestration.execution.stream_bindings import (
    CanonicalItemSink,
    ExecutionEventPublisher,
)
from app.services.orchestration.message_stream.runtime import MessageStreamRuntime
from app.services.orchestration.message_stream.tool_calls import ToolCallbackBinding
from app.services.orchestration.message_stream.trace_observer import (
    MessageStreamTraceObserver,
)
from app.services.orchestration.resource_activation.contracts import (
    reset_current_execution_resource_activation,
    resource_activation_policy_from_config,
    set_current_execution_resource_activation,
)
from app.services.orchestration.thread_residency import ThreadRuntimeLease

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.checkpoint.saver import (
        RolloutCheckpointSaver,
    )


def apply_queued_reasoning_effort(
    binding: ExecutionModelPlanBinding, queued_reasoning_effort: str | None,
) -> ExecutionModelPlanBinding:
    """入队时读取的 Thread 档位覆盖绑定中的 Agent 档位。"""
    return binding if queued_reasoning_effort is None else {**binding, "reasoning_effort": queued_reasoning_effort}


class ExecutionRunner:
    def __init__(
        self,
        ports: ExecutionPorts,
        execution_scope_registry: TurnExecutionScopeRegistry,
    ) -> None:
        self.ports = ports
        self.execution_scope_registry = execution_scope_registry

    async def run_execution(
        self,
        session_id: str,
        message: str,
        *,
        thread_id: str,
        agent_id: str | None = None,
        job_id: str,
        message_id: str,
        attachments: list[AttachmentRef] | None = None,
        message_created_at: str,
        message_metadata: dict[str, object] | None = None,
        execution_binding: ExecutionBinding,
        progress_reporter: Callable[[str], None] | None = None,
        protected_operations_settled: asyncio.Event | None = None,
        resume_checkpoint_id: str | None = None,
    ) -> str:
        prepared = prepared_execution.get()
        if prepared is not None:
            prepared_execution.set(None)
            if (prepared.operation_id != execution_binding.admission_idempotency_key
                    or (prepared.lease.session_id, prepared.lease.thread_id) != (session_id, thread_id)
                    or resume_checkpoint_id is not None):
                raise RuntimeError("队首准备与执行归属不一致")
        config_snapshot = prepared.snapshot if prepared else self.ports.config_service.get_snapshot()
        with self.ports.config_service.use_snapshot(config_snapshot):
            return await self._run_execution_with_snapshot(
                session_id,
                message,
                prepared=prepared,
                thread_id=thread_id,
                agent_id=agent_id,
                job_id=job_id,
                message_id=message_id,
                attachments=attachments,
                message_created_at=message_created_at,
                message_metadata=message_metadata,
                execution_binding=execution_binding,
                progress_reporter=progress_reporter,
                protected_operations_settled=protected_operations_settled,
                resume_checkpoint_id=resume_checkpoint_id,
            )

    async def _run_execution_with_snapshot(
        self,
        session_id: str,
        message: str,
        *,
        prepared: PreparedExecution | None = None,
        thread_id: str,
        agent_id: str | None = None,
        job_id: str,
        message_id: str,
        attachments: list[AttachmentRef] | None = None,
        message_created_at: str,
        message_metadata: dict[str, object] | None = None,
        execution_binding: ExecutionBinding,
        progress_reporter: Callable[[str], None] | None = None,
        protected_operations_settled: asyncio.Event | None = None,
        resume_checkpoint_id: str | None = None,
    ) -> str:
        # _run_execution_with_snapshot 也作为显式测试/内部边界公开调用，不能假定
        # run_execution 一定是其父调用；这里必须绑定 scope 并在异常退出时复原。
        with session_thread_owner_scope(
            MutationIntentOwner(session_id=session_id, thread_id=thread_id),
            langgraph_thread_id=thread_id,
        ):
            checkpointer = self.ports.checkpointer_provider()
            if checkpointer is None:
                raise RuntimeError(
                    "AgentRuntimeDependencyProvider 必须显式提供 checkpointer"
                )
            async with checkpointer.preparation_connections(session_id, thread_id) as graph_writes:
                return await self._run_execution_bound_owner(
                    session_id,
                    message,
                    checkpointer=checkpointer, graph_writes=graph_writes, prepared=prepared,
                    thread_id=thread_id,
                    agent_id=agent_id,
                    job_id=job_id,
                    message_id=message_id,
                    attachments=attachments,
                    message_created_at=message_created_at,
                    message_metadata=message_metadata,
                    execution_binding=execution_binding,
                    progress_reporter=progress_reporter,
                    protected_operations_settled=protected_operations_settled,
                    resume_checkpoint_id=resume_checkpoint_id,
                )

    async def _run_execution_bound_owner(
        self,
        session_id: str,
        message: str,
        *,
        prepared: PreparedExecution | None = None,
        checkpointer: RolloutCheckpointSaver,
        graph_writes: AbstractAsyncContextManager[None],
        thread_id: str,
        agent_id: str | None = None,
        job_id: str,
        message_id: str,
        attachments: list[AttachmentRef] | None = None,
        message_created_at: str,
        message_metadata: dict[str, object] | None = None,
        execution_binding: ExecutionBinding,
        progress_reporter: Callable[[str], None] | None = None,
        protected_operations_settled: asyncio.Event | None = None,
        resume_checkpoint_id: str | None = None,
    ) -> str:
        if self.ports.config_service is None:
            raise RuntimeError("AgentExecutionService 未绑定 ConfigService")
        config_snapshot = self.ports.config_service.get_snapshot()
        with self.ports.config_service.use_snapshot(config_snapshot):
            resolved_agent_id = self.ports.config_service.resolve_agent_id(agent_id)
            completion_obligation = self.ports.completion_obligation(resolved_agent_id, message_metadata or {})
        if self.ports.job_event_bus is None:
            raise RuntimeError("AgentExecutionService 未绑定 JobEventBus")
        bus = self.ports.job_event_bus

        if not isinstance(thread_id, str) or not thread_id:
            raise ValueError(
                f"run_execution 缺少 thread_id: session_id={session_id} agent_id={agent_id}"
            )
        if not job_id:
            raise ValueError(
                f"run_execution 缺少 job_id: session_id={session_id} agent_id={agent_id}"
            )
        if isinstance(execution_binding, TurnExecutionIdentity):
            if execution_binding.job_id != job_id:
                raise ValueError(
                    "user execution identity 的 job_id 与当前 Job 不一致: "
                    f"identity={execution_binding.job_id!r} job={job_id!r}"
                )
            turn_id = execution_binding.turn_id
            admission_idempotency_key = execution_binding.admission_idempotency_key
        elif isinstance(execution_binding, InternalExecutionIntent):
            if execution_binding.message_id != message_id:
                raise ValueError(
                    "internal execution identity 与当前消息 identity 不一致: "
                    f"intent={execution_binding.message_id!r}, message={message_id!r}"
                )
            turn_id = None
            admission_idempotency_key = execution_binding.admission_idempotency_key
        else:
            raise TypeError(
                f"未知 Agent execution binding: {type(execution_binding).__name__}"
            )
        if not admission_idempotency_key:
            raise ValueError(
                "run_execution 缺少独立 admission_idempotency_key: "
                f"session_id={session_id} job_id={job_id}"
            )
        if not message_id:
            raise ValueError(
                f"run_execution 缺少 message_id: session_id={session_id} job_id={job_id}"
            )
        if not message_created_at:
            raise ValueError(
                f"run_execution 缺少用户 message_created_at: session_id={session_id} job_id={job_id}"
            )
        import logging

        logger = logging.getLogger(__name__)
        logger.info(
            "[agent_execution_service] run_execution begin: session_id=%s job_id=%s agent_id=%s message_length=%s",
            session_id,
            job_id,
            resolved_agent_id,
            len(message or ""),
        )

        # 只把 LangGraph 要求的真实 thread_id 放入 configurable；session_id 和
        # job_id 由显式 owner/job context 传递。
        # 中间件通过 runtime.configurable 取不到这些键时，会回退到 contextvars
        # （见 LLMLoggingMiddleware._get_job_id 的优先级链）。
        config = {
            **build_checkpoint_config(thread_id),
            "recursion_limit": AGENT_GRAPH_RECURSION_LIMIT,
        }
        rollout_checkpoint_ns = str(config["configurable"].get("checkpoint_ns", ""))

        event_publisher = ExecutionEventPublisher(
            bus, job_id=job_id, agent_id=resolved_agent_id,
        )
        internal_history_id = (
            execution_binding.execution_id
            if isinstance(execution_binding, InternalExecutionIntent)
            and execution_binding.derived_reference is None
            else None
        )

        def publish_history_changed(transcript: TranscriptCommit | None = None) -> None:
            self.ports.message_stream_store.publish_history_changed(
                session_id, thread_id, internal_execution_id=internal_history_id,
                version=transcript.version if transcript is not None else None,
            )

        observations = DisplayQueue()

        def schedule_item_anchors(
            candidates: dict[str, tuple[str, dict[str, object]]], transcript: TranscriptCommit | None,
        ) -> None:
            if message_stream_writer is not None:
                message_stream_writer.handoff(
                    candidates, transcript,
                    partial(checkpointer.transcript_item_anchors, session_id, thread_id, checkpoint_ns=rollout_checkpoint_ns),
                )

        async def publish_display(event_type: str, payload: dict[str, object]) -> None:
            if event_type == EventType.AGENT_START:
                await event_publisher.publish(event_type, payload)
                return
            if message_stream_writer is None:
                await observations.submit(lambda: event_publisher.publish(event_type, payload), retained_bytes(payload))
            else:
                await message_stream_writer.observe(lambda: event_publisher.publish(event_type, payload), payload)

        async def trace_block(event_type: str, payload: Mapping[str, object]) -> None:
            await observations.submit(
                lambda: message_stream_trace_observer.observe(event_type, payload), retained_bytes(payload),
            )

        def observe_committed(session: str, thread: str, items: Sequence[CanonicalItemRecord]) -> None:
            if message_stream_writer is not None:
                message_stream_writer.confirm_tool_results(items)
            self.ports.committed_item_observer(session, thread, items)

        canonical_sink = CanonicalItemSink(
            checkpointer,
            session_id=session_id,
            thread_id=thread_id,
            checkpoint_ns=rollout_checkpoint_ns,
            committed_item_observer=observe_committed,
            on_history_changed=publish_history_changed,
            on_items_committed=schedule_item_anchors,
        )
        model_call_adapter = ExecutionModelCallAdapter(
            checkpointer=checkpointer,
            session_id=session_id,
            thread_id=thread_id,
            job_id=job_id,
            checkpoint_ns=rollout_checkpoint_ns,
        )
        if not callable(getattr(checkpointer, "mark_execution_lost", None)):
            raise TypeError("v2 checkpoint saver 缺少可调用端口: mark_execution_lost")

        resolved_message_metadata = dict(message_metadata or {})
        resolved_message_metadata.pop("backyard_model_plan_id", None)
        if isinstance(execution_binding, TurnExecutionIdentity):
            resolved_message_metadata.pop(DISPLAY_CONTENT_METADATA_KEY, None)
        next_input_messages: list[HumanMessage] = []

        read_admission = getattr(checkpointer, "execution_admission_for_job", None)
        if not callable(read_admission):
            raise TypeError("v2 checkpoint saver 缺少 execution_admission_for_job 端口")
        expected_origin = (
            "internal"
            if isinstance(execution_binding, InternalExecutionIntent)
            else "turn"
        )
        settled = protected_operations_settled or asyncio.Event()
        admission: ExecutionAdmission | None = None
        channel_request = channel_source_request = None
        channel_read = channel_token = channels = None
        message_stream_writer: MessageStreamWriter | None = None
        message_stream_runtime: MessageStreamRuntime | None = None
        input_checkpoint_task: asyncio.Task[AcceptedExecutionInput] | None = None
        stream_open_task: asyncio.Task[MessageStreamWriter] | None = None
        assistant_finalize_task: asyncio.Task[None] | None = None
        runtime_acquire_task: (
            asyncio.Task[ThreadRuntimeLease[ExecutionAgentRuntime]] | None
        ) = None
        runtime_lease: ThreadRuntimeLease[ExecutionAgentRuntime] | None = None
        activation_freeze_task: asyncio.Task[ResourceActivationSnapshotRef] | None = None
        activation_token = None
        job_token = agent_token = interruptible_phase_token = active_tool_name_token = None
        turn_scope = control_loop_stop_event = control_loop_task = None
        turn_scope_token = message_delta_token = execution_admission_token = model_plan_token = None
        batch_token = None

        def bind_admission(value: ExecutionAdmission) -> None:
            nonlocal admission, channel_source_request
            if not isinstance(value, ExecutionAdmission):
                raise TypeError("checkpoint saver 返回了非法 execution admission")
            if (
                value.session_id != session_id
                or value.thread_id != thread_id
                or value.job_id != job_id
                or value.admission_idempotency_key != admission_idempotency_key
                or value.execution_origin != expected_origin
                or value.turn_id != turn_id
                or (
                    isinstance(execution_binding, InternalExecutionIntent)
                    and value.execution_id != execution_binding.execution_id
                )
            ):
                raise RuntimeError(
                    "当前执行的 admission 与真实 SessionThread/job/origin 不一致: "
                    f"session_id={session_id}, thread_id={thread_id}, job_id={job_id}"
                )

            admission = value
            if channel_request is not None and value.admission_idempotency_key.startswith("channel_"):
                channel_source_request = channel_request

        async def settle_started_operations() -> BaseException | None:
            nonlocal message_stream_writer
            tasks = tuple(
                task
                for task in (
                    input_checkpoint_task,
                    channel_read,
                    stream_open_task,
                    assistant_finalize_task,
                    runtime_acquire_task,
                    activation_freeze_task,
                )
                if task is not None
            )
            # shield 保留原 handle；重复 cancel 不得让线程写入或已落盘 open 脱离 owner。
            results = await asyncio.gather(*tasks, return_exceptions=True)
            if (
                stream_open_task is not None
                and not stream_open_task.cancelled()
                and stream_open_task.exception() is None
            ):
                message_stream_writer = stream_open_task.result()
            if (input_checkpoint_task is not None and not input_checkpoint_task.cancelled()
                    and input_checkpoint_task.exception() is None):
                bind_admission(input_checkpoint_task.result().admission)
            if admission is None and input_checkpoint_task is not None:
                try:
                    recovered = await asyncio.to_thread(
                        read_admission, session_id, thread_id=thread_id,
                        job_id=job_id, checkpoint_ns=rollout_checkpoint_ns,
                    )
                except KeyError:
                    # 准入没有提交时只清理已创建资源，绝不补 execution 或 Turn。
                    pass
                else:
                    bind_admission(recovered)
            return next(
                (result for result in results if isinstance(result, BaseException)),
                None,
            )

        settled.clear()
        try:
            # 输入读取与 checkpoint 消费共用一个受保护 worker；取消等待原写入结算。
            loop = asyncio.get_running_loop()
            queued: asyncio.Future[ExecutionQueueRecord] = loop.create_future()
            def freeze_plan(record: ExecutionQueueRecord) -> ExecutionModelPlanBinding:
                if prepared is not None:
                    return prepared.binding
                # 只使用进入本轮时的配置快照。已有持久绑定时，存储层不会再调用此函数。
                with self.ports.config_service.use_snapshot(config_snapshot):
                    binding = self.ports.config_service.freeze_model_plan_binding(
                        resolved_agent_id, record.input.model_plan_id,
                    )
                return apply_queued_reasoning_effort(binding, record.input.reasoning_effort)

            input_checkpoint_task = asyncio.create_task(asyncio.to_thread(
                checkpoint_accepted_execution_input,
                checkpointer=checkpointer, session_id=session_id, thread_id=thread_id,
                job_id=job_id, message_id=message_id, execution_binding=execution_binding,
                checkpoint_ns=rollout_checkpoint_ns, write_checkpoint=resume_checkpoint_id is None,
                on_queued=lambda record: loop.call_soon_threadsafe(queued.set_result, record),
                freeze_plan=freeze_plan,
            ))
            policy_enabled_custom_tool_names = self.ports.config_service.enabled_custom_tool_names(resolved_agent_id)
            # 调度方已绑定 Thread 和操作身份。只读查询与输入消费并行，实际采用仍等待
            # 同一身份的持久准入、检查点与模型绑定。未启用发送能力时无需读取通道。
            if self.ports.gateway_channel_client is not None and get_current_gateway_id() is not None:
                channel_request = ChannelThreadContextRequest(
                    owner=self.ports.gateway_channel_client.owner(session_id, thread_id),
                    source_operation_id=admission_idempotency_key)
                channels = ChannelExecution(
                    projection=ChannelThreadContextDTO(owner=channel_request.owner, bindings=[]),
                    steering_operations=lambda call: checkpointer.adopted_channel_steering(admission, call),
                )
                if "send_channel_message" in policy_enabled_custom_tool_names:
                    channels.observe = lambda: self.ports.gateway_channel_client.observe(channel_request)
                    channel_read = asyncio.create_task(channels.prepare())

            # 原 worker 在同一快照核对准入、根消息与队列后即可建立展示流，剩余图读取和
            # 持久提交继续在该 worker 完成。读取失败或取消不得遗留等待者或未回收的流。
            await asyncio.wait((queued, input_checkpoint_task), return_when=asyncio.FIRST_COMPLETED)
            if input_checkpoint_task.done():
                input_checkpoint_task.result()
            if not queued.done():
                raise RuntimeError("执行输入缺少同一快照的队列记录")
            queue_record = queued.result()
            bind_admission(queue_record.cursor.admission)
            if turn_id is not None:
                stream_open_task = asyncio.create_task(self.ports.message_stream_store.open(
                    session_id=session_id, thread_id=thread_id, turn_id=turn_id, job_id=job_id,
                    execution_id=admission.execution_id, started_at=queue_record.turn_started_at,
                ))
            accepted_input = await asyncio.shield(input_checkpoint_task)
            # 新 Turn 已把根输入固化为图基准。空增量启动图，避免同 ID 再写一次并覆盖恢复出的 anchor。
            if turn_id is None or not accepted_input.checkpointed:
                next_input_messages = [accepted_input.message]
            if internal_history_id is not None:
                publish_history_changed()
            graph_binding = DEEP_AGENT_GRAPH_BINDING
            recovery_shape = None
            if resume_checkpoint_id is not None:
                # 固定 ID 用于核验原调度点。显式传给执行入口会触发 LangGraph
                # 的时间旅行，重跑已完成的节点并丢弃其已提交的 pending writes。
                latest = await checkpointer.aget_tuple(config)
                if latest is None or latest.checkpoint["id"] != resume_checkpoint_id:
                    raise CheckpointRecoveryRejectedError("原 pending tools checkpoint 已不是当前执行头")
                graph_binding, recovery_shape = checkpoint_graph_recovery(latest, admission)
            plan_binding = accepted_input.plan_binding
            if plan_binding is None:
                # 冷建尚无父检查点。恢复指定检查点则只允许读原方案，不能重选。
                plan_binding = await run_sync_shielded(
                    checkpointer.execution_model_plan_binding, admission, checkpoint_ns=rollout_checkpoint_ns,
                    freeze=(lambda: freeze_plan(queue_record)) if resume_checkpoint_id is None else None,
                )
            if plan_binding is None or plan_binding["model_plan_id"] != queue_record.input.model_plan_id:
                raise CheckpointRecoveryRejectedError("原执行缺少一致的冻结模型方案，拒绝改投当前配置")
            model_plan_token = set_current_model_plan_binding(plan_binding)
            if channels is not None:
                if channel_read is not None:
                    await channel_read
                channel_token = current_channels.set(channels)

            if admission.execution_origin == "internal":
                interrupt = await asyncio.to_thread(checkpointer.internal_execution_interrupt, admission)
                if interrupt is not None:
                    raise InternalExecutionInterruptedError(interrupt.interrupt_request_id)

            job_token = set_current_job_id(job_id)
            agent_token = set_current_agent_id(resolved_agent_id)
            interruptible_phase_token = set_interruptible_phase("text")
            active_tool_name_token = set_active_tool_name(None)
            SessionInterruptState.set(
                session_id, thread_id=thread_id,
                phase=None,
                tool_name=None,
                clear_active_tools=True,
            )

            execution_admission_token = set_current_execution_admission(
                admission,
                langgraph_thread_id=thread_id,
            )

            tool_selection = prepared.selection if prepared else self.ports.tool_selection_store.snapshot(resolved_agent_id)
            execution_overrides = tool_selection.execution_overrides
            model_visibility_overrides = tool_selection.model_visibility_overrides
            extension_batch = ExtensionDispatchBatch(session_id, thread_id)

            async def acquire_runtime() -> ThreadRuntimeLease[ExecutionAgentRuntime]:
                nonlocal runtime_lease
                runtime_lease = prepared.lease if prepared else await self.ports.agent_factory(
                    admission=admission,
                    agent_id=resolved_agent_id,
                    execution_overrides=execution_overrides,
                    model_visibility_overrides=model_visibility_overrides,
                    model_plan=restore_environment_secret_references(plan_binding),
                    graph_binding=graph_binding,
                )
                agent = runtime_lease.runtime.agent
                if recovery_shape is not None and (agent.config or {}).get("metadata", {}).get(GRAPH_RECOVERY_SHAPE_METADATA) != recovery_shape:
                    raise CheckpointRecoveryRejectedError("原 checkpoint 的调度结构或工具审批规则已变更")
                await observe_phase(admission.execution_id, "thread.runtime.acquired", details={
                    "session_id": runtime_lease.session_id, "thread_id": runtime_lease.thread_id,
                    "generation": runtime_lease.generation,
                    "runtime_object_id": id(runtime_lease.runtime),
                    "agent_object_id": id(runtime_lease.runtime.agent),
                    "execution_id": admission.execution_id, "job_id": admission.job_id,
                    "turn_id": admission.turn_id, "execution_origin": admission.execution_origin,
                    "task_trigger": queue_record.task_trigger,
                })
                return runtime_lease

            async def freeze_activation() -> ResourceActivationSnapshotRef:
                acquired = await runtime_acquire_task
                return await acquired.runtime.resource_activation.freeze_execution(
                    admission=admission,
                    policy=resource_activation_policy_from_config(config_snapshot.read_only),
                    checkpoint_ns=rollout_checkpoint_ns,
                    retain_payload=extension_batch.retain_definition,
                    require_sources_ready=lambda: self.ports.config_service.require_instruction_sources_available(
                        resolved_agent_id,
                    ),
                )

            # 打开消息流与冻结模型方案、读取通道互不依赖。失败或取消仍由同一收尾流程取回句柄。
            if stream_open_task is not None:
                message_stream_writer = await asyncio.shield(stream_open_task)
                await message_stream_writer.begin_delivery(
                    wait_registration=model_call_adapter.wait_registration, budget=observations.budget,
                )
            message_stream_trace_observer = MessageStreamTraceObserver(
                event_publisher.publish
            )
            message_stream_runtime = MessageStreamRuntime(
                message_stream_writer,
                normalized_block_observer=message_stream_trace_observer.observe if message_stream_writer else trace_block,
                canonical_item_sink=canonical_sink.append,
                tool_result_sink=canonical_sink.complete_tool_result,
                canonical_turn_id=turn_id,
                model_call_registrar=model_call_adapter.register,
                model_call_outcome_sink=model_call_adapter.update_outcome,
            )
            turn_scope = self.execution_scope_registry.create(
                message_stream_writer.turn_stream_id
                if message_stream_writer is not None
                else admission.execution_id,
                admission=admission,
            )
            # 受理早于 scope 注册时，沿原 Job 的已提交身份关闭首次派发。
            interrupt = current_job_interrupt.get()
            if interrupt is not None and interrupt.request_id is not None:
                raise asyncio.CancelledError("user_requested")
            turn_scope_token = set_current_turn_execution_scope(turn_scope)
            # 取得实际执行槽、核对恢复结构后即可冻结来源。先注册本轮控制范围并核对早到打断，再与收件箱并行建立，
            # 任何失败都由原收尾流程等待这两个任务，模型请求仍须等待所有准备完成。
            runtime_acquire_task = asyncio.create_task(acquire_runtime())
            activation_freeze_task = asyncio.create_task(freeze_activation())
            control_inbox = await AgentControlInbox.open(
                turn_scope.turn_stream_id, session_id=session_id,
                state_path=self.ports.control_inbox_state_path(session_id, turn_scope.turn_stream_id),
            )
            self.execution_scope_registry.register_inbox(turn_scope.turn_stream_id, control_inbox)
            control_loop_stop_event = asyncio.Event()
            control_loop_task = asyncio.create_task(
                AgentLoopControlCoordinator(
                    scope=turn_scope, inbox=control_inbox,
                    command_handlers={"approval.result": self.ports.tool_approvals.process},
                ).run(control_loop_stop_event)
            )
            if message_stream_writer is not None and self.ports.external_resource_leases is not None:
                release_turn_leases = self.ports.external_resource_leases.release_turn_leases
                turn_stream_id = message_stream_writer.turn_stream_id

                async def release_turn_occupancy() -> None:
                    await run_sync_shielded(release_turn_leases, turn_stream_id)

                turn_scope.register_cleanup(release_turn_occupancy)
            message_delta_token = set_current_model_delta_sink(message_stream_runtime)
            final_text = ""
            turn_token_usage_parts: list[ModelTokenUsagePayload] = []
            requested_custom_tool_names = {
                tool_name
                for tool_name in policy_enabled_custom_tool_names
                if execution_overrides.get(tool_name) is not False
                and tool_name in message
            }

            async def prepare_extension_dispatch(model_call_id: str, tool_call_id: str):
                try:
                    return await extension_batch.prepare(
                        model_call_id=model_call_id, tool_call_id=tool_call_id,
                        pending_calls=lambda: message_stream_runtime.unsettled_tool_calls_for_model(model_call_id),
                        restore=lambda: run_sync_shielded(
                            checkpointer.resolve_extension_dispatch_for_tool_call,
                            session_id, thread_id=thread_id, tool_call_id=tool_call_id,
                            model_call_id=model_call_id, checkpoint_ns=rollout_checkpoint_ns,
                        ),
                    )
                except ExtensionCatalogUnavailableError:
                    # 批次失败由原工具入口提交配对结果。
                    return None

            def read_definition(snapshot: ResourceActivationSnapshotRef, binding: ResourceProvenanceRef) -> object:
                payload = extension_batch.definition_payload(binding)
                if payload is not None:
                    return payload
                return checkpointer.read_resource_activation_payload(
                    snapshot, binding, storage_owner=(session_id, thread_id), checkpoint_ns=rollout_checkpoint_ns,
                )

            async def extension_skill_names_for_tool_call(call: ToolCallbackBinding, tool_id: str) -> tuple[str, ...]:
                frozen = await prepare_extension_dispatch(call.model_call_id, call.tool_call_id)
                if frozen is None:
                    return ()
                return await run_sync_shielded(frozen.skill_names, tool_id, read_definition)

            agent = (await asyncio.shield(runtime_acquire_task)).runtime.agent
            if progress_reporter is not None:
                progress_reporter("agent_start")
            await event_publisher.publish(
                EventType.AGENT_START,
                {
                    "message": "agent 启动，准备处理用户请求",
                    "agent_id": resolved_agent_id,
                },
            )
            frozen_activation = await asyncio.shield(activation_freeze_task)
            activation_token = set_current_execution_resource_activation(
                frozen_activation, admission=admission,
            )
            settled.set()

            if resume_checkpoint_id is not None:
                pending = await pending_tool_checkpoint(agent, checkpointer, admission, checkpoint_id=resume_checkpoint_id)
                if pending is None or pending.checkpoint_id != resume_checkpoint_id:
                    raise CheckpointRecoveryRejectedError("恢复 Job 缺少原 pending tools scheduler 证明，拒绝重新执行输入")
                try:
                    await message_stream_runtime.restore_pending_model(pending.assistant, pending.model_call)
                except RuntimeError as error:
                    raise CheckpointRecoveryRejectedError(f"原 TurnStream 无法证明相同工具调用: {error}") from error
                model_call_adapter.restore_pending_model_call(pending.model_call, pending.assembly_id)
                turn_scope.loop_step.assembly_id = pending.assembly_id
                # 恢复时没有模型回调交接目录。工具可先于开始事件执行，须在恢复调度前持有原批次。
                for call in pending.assistant.tool_calls:
                    turn_scope.loop_step.accept_tool(pending.model_call.model_call_id, call["id"])
                    if call["name"] == EXTENSION_TOOL_INVOKER_NAME and call["id"]:
                        await prepare_extension_dispatch(pending.model_call.model_call_id, call["id"])

            if isinstance(execution_binding, InternalExecutionIntent) and execution_binding.input_reference_json is not None:
                next_input_messages = []
            async def finalize_result(stream_result: AgentEventStreamResult, has_final_output: bool) -> None:
                nonlocal assistant_finalize_task
                final_message_id = stream_result.final_message_id if has_final_output else None
                settled.clear()
                # 终态读取原图的最后一个检查点，不能越过尚未结清的工具结果。
                await checkpointer.flush_writes()
                if has_final_output:
                    assistant_finalize_task = asyncio.create_task(asyncio.to_thread(
                        finalize_assistant_checkpoint,
                        checkpointer=checkpointer, thread_id=thread_id,
                        message_id=final_message_id,
                        on_finalize=model_call_adapter.converge_final_message,
                    ))
                    await asyncio.shield(assistant_finalize_task)
                await model_call_adapter.converge_final_checkpoint(final_message_id)

            config["metadata"] = {GRAPH_EXECUTION_METADATA: graph_execution_metadata(admission, graph_binding)}
            batch_token = current_extension_dispatch_batch.set(extension_batch)
            async with graph_writes, aclosing(observations):
                with usage_purpose("agent", "delegation" if queue_record.task_trigger == "delegation" else "agent"):
                    retry_result = await run_agent_with_retries(
                        agent=agent,
                        checkpointer=checkpointer,
                        admission=admission,
                        session_id=session_id,
                        thread_id=thread_id,
                        resolved_agent_id=resolved_agent_id,
                        job_id=job_id,
                        turn_id=turn_id,
                        config=config,
                        next_input_messages=next_input_messages,
                        extension_skill_names_resolver=extension_skill_names_for_tool_call,
                        publish=publish_display,
                        workspace_root=self.ports.workspace_root,
                        model_timeout_seconds=self.ports.model_timeout_seconds,
                        message_stream_runtime=message_stream_runtime,
                        turn_scope=turn_scope,
                        progress_reporter=progress_reporter,
                        requested_custom_tool_names=requested_custom_tool_names,
                        completion_obligation=completion_obligation,
                        finalize=finalize_result,
                        resume_from_checkpoint=resume_checkpoint_id is not None,
                        approval_waiter=lambda snapshot: self.ports.tool_approvals.wait(
                            snapshot, job_id=job_id, session_id=session_id,
                            thread_id=thread_id, inbox=control_inbox,
                        ),
                    )
            final_text = retry_result.final_text
            has_final_output = retry_result.has_final_output
            turn_token_usage_parts = list(retry_result.token_usage_parts)

            if has_final_output:
                SessionInterruptState.set(
                    session_id, thread_id=thread_id,
                    phase=None,
                    tool_name=None,
                    clear_active_tools=True,
                )
                set_interruptible_phase("text")
                set_active_tool_name(None)
            turn_token_usage = last_model_token_usage(turn_token_usage_parts)

            # provider delta hook 可能晚于 model.completed 到达；stream.completed
            # 是整轮消息流的最终原子边界，提交前必须再次收口 runtime 中仍在
            # 写入的 block，不能让迟到的最终文本留下 running entity。
            await message_stream_runtime.finish_model()
            await observations.aclose()
            if message_stream_writer is not None:
                await message_stream_writer.close_from_execution(checkpointer, admission)

            await event_publisher.publish(
                EventType.AGENT_END,
                {
                    "final_text": final_text,
                    "agent_id": resolved_agent_id,
                    "token_usage": turn_token_usage.model_dump(mode="json"),
                },
            )

            logger.info(
                "[agent_execution_service] response ready: job_id=%s response_length=%s",
                job_id,
                len(final_text),
            )
            return final_text

        except (asyncio.CancelledError, Exception) as error:
            settled.clear()
            interrupt = current_job_interrupt.get()
            outcome = error
            if isinstance(error, InternalExecutionInterruptedError):
                interrupt = JobInterrupt(error.interrupt_request_id, reminder_persisted=True)
                outcome = asyncio.CancelledError("user_requested")
            elif (isinstance(error, Exception) and admission is not None and admission.turn_id is not None
                  and interrupt is not None and interrupt.request_id is not None):
                report_failure(error, detail=execution_failure_message(error), diagnostic_logger=logger,
                               extra={"job_id": job_id, "execution_id": admission.execution_id})
                outcome = asyncio.CancelledError("user_requested")

            async def settle_execution() -> None:
                operation_error = await settle_started_operations()
                state = SessionInterruptState.get(session_id, thread_id=thread_id)
                if isinstance(outcome, asyncio.CancelledError):
                    await handle_execution_cancelled(
                        cancellation_error=outcome, interrupt=interrupt, state=state,
                        message_stream_runtime=message_stream_runtime, message_stream_writer=message_stream_writer,
                        checkpointer=checkpointer, session_id=session_id, thread_id=thread_id, job_id=job_id,
                        admission=admission, checkpoint_ns=rollout_checkpoint_ns, logger=logger,
                    )
                else:
                    await handle_execution_failure(
                        error=outcome, interrupt_state=state,
                        message_stream_runtime=message_stream_runtime, message_stream_writer=message_stream_writer,
                        checkpointer=checkpointer, session_id=session_id, thread_id=thread_id, job_id=job_id,
                        admission=admission, checkpoint_ns=rollout_checkpoint_ns,
                        publish=event_publisher.publish, logger=logger,
                    )
                if operation_error is not None and operation_error is not outcome:
                    raise operation_error

            try:
                await run_cleanup_shielded(settle_execution)
            except Exception as cleanup_error:
                raise outcome from cleanup_error
            if outcome is not error:
                raise outcome from error
            raise
        finally:
            settled.clear()
            # ContextVar token 必须由创建它的原 task 复原；异步资源清理由独立 task 排空。
            if activation_token is not None:
                reset_current_execution_resource_activation(activation_token)
            if channel_token is not None:
                current_channels.reset(channel_token)
            if model_plan_token is not None:
                reset_current_model_plan_binding(model_plan_token)
            if execution_admission_token is not None:
                reset_current_execution_admission(execution_admission_token)
            if message_delta_token is not None:
                reset_current_model_delta_sink(message_delta_token)
            if batch_token is not None:
                current_extension_dispatch_batch.reset(batch_token)
            if message_stream_runtime is not None:
                clear_model_run_id_queue(message_stream_runtime)
            if turn_scope_token is not None:
                reset_current_turn_execution_scope(turn_scope_token)
            if job_token is not None:
                reset_current_job_id(job_token)
            if agent_token is not None:
                reset_current_agent_id(agent_token)
            if interruptible_phase_token is not None:
                reset_interruptible_phase(interruptible_phase_token)
            if active_tool_name_token is not None:
                reset_active_tool_name(active_tool_name_token)

            async def release_resources() -> None:
                if channels is not None:
                    await channels.aclose()
                await observations.aclose()
                if message_stream_writer is not None:
                    await message_stream_writer.finish_delivery()
                if control_loop_stop_event is not None:
                    control_loop_stop_event.set()
                if control_loop_task is not None:
                    if not control_loop_task.done():
                        control_loop_task.cancel()
                    await asyncio.gather(control_loop_task, return_exceptions=True)
                try:
                    if turn_scope is not None:
                        await self.execution_scope_registry.close(
                            turn_scope.turn_stream_id
                        )
                finally:
                    # 执行任务已排空；Turn 清理错误仍传播，但不得遗失 thread 使用权。
                    if runtime_lease is not None:
                        runtime_lease.release()
                    if channels is not None and channels.projection.bindings:
                        for operation in await asyncio.to_thread(channels.steering_operations, None):
                            await self.ports.gateway_channel_client.release_source(ChannelThreadContextRequest(
                                owner=channels.projection.owner, source_operation_id=operation,
                            ))
                    if channel_source_request is not None:
                        await self.ports.gateway_channel_client.release_source(channel_source_request)

            await run_cleanup_shielded(release_resources)
            SessionInterruptState.clear(session_id, thread_id=thread_id)
