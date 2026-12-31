from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from contextvars import Context
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, cast

from backyard_plugin_sdk.lifecycle import LifetimeScope, run_cleanup_shielded
from backyard_plugin_sdk.maintenance import MaintenanceTask, start_maintenance
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)

from app.abstractions.background_mailbox import BackgroundMailboxProtocol
from app.abstractions.job_agent_execution_port import JobAgentExecutionPort
from app.abstractions.job_event_bus import JobEventBusProtocol
from app.abstractions.job_executor import JobPreparation
from app.abstractions.tool_selection import ToolSelectionReader
from app.agents.checkpoint_recovery import (
    CheckpointRecoveryRejectedError,
    persisted_pending_tool_candidate,
)
from app.agents.graph_binding import (
    DEEP_AGENT_GRAPH_BINDING,
    GraphBinding,
)
from app.agents.llm_logging_middleware import LLMLoggingMiddleware
from app.agents.skill_catalog import PublishedSkillCatalog
from app.core.execution_identity import (
    get_current_gateway_id,
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.core.failures import report_failure
from app.core.path_utils import (
    SessionCatalogComponents,
    get_session_path_resolver,
    workspace_context,
)
from app.core.phase_observer import observe_phase
from app.core.session_control_store import SessionControlStore
from app.core.session_thread_context import session_thread_owner_scope
from app.core.turn_execution_scope import (
    TurnExecutionScopeRegistry,
)
from app.core.workspace_identity import validate_workspace_id
from app.domain.itemized.execution_admission import (
    ExecutionAdmission,
    ExecutionBinding,
    InternalExecutionIntent,
    TurnExecutionIdentity,
)
from app.domain.itemized.execution_queue import ComposerPendingRecord
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.records import CanonicalItemRecord
from app.runtime.agent_runtime import (
    AgentRuntimeDependencyProvider,
    assemble_agent,
)
from app.schemas.internal_v2.message import AttachmentRef
from app.services.business.job.service import JobState
from app.services.infrastructure.config.state import (
    restore_environment_secret_references,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)
from app.services.infrastructure.gateway_channel_client import GatewayChannelClient
from app.services.infrastructure.message_stream_store import (
    MessageStreamStore,
)
from app.services.infrastructure.resource_platform.registry.semantic_registry import (
    ResourceRegistry,
)
from app.services.infrastructure.resource_platform.sources.gateway_skill_sources import (
    GatewaySkillSources,
)
from app.services.infrastructure.resource_platform.sources.workspace_file_resources import (
    WorkspaceFileResourceRegistry,
)
from app.services.orchestration.background_work.registry import BackgroundTaskRegistry
from app.services.orchestration.event_stream.contracts import AgentEventSource
from app.services.orchestration.execution.approval import ToolApprovalService
from app.services.orchestration.execution.ports import (
    CompletionObligation,
    ExecutionAgentRuntime,
    ExecutionPorts,
    PreparedExecution,
    prepared_execution,
)
from app.services.orchestration.execution.runner import (
    ExecutionRunner,
    apply_queued_reasoning_effort,
)
from app.services.orchestration.resource_activation import ResourceActivationCoordinator
from app.services.orchestration.thread_residency import (
    ThreadResidencyTracker,
    ThreadRuntimeLease,
)

if TYPE_CHECKING:
    from app.agents.policy.custom_tool_spec import ParsedCustomToolSpec

RUNTIME_SHUTDOWN_WAIT_SECONDS = 30.0
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _AssemblyInputs:
    # 驻留只比较本次建图所用的值。可变执行输入不交给哈希表，也不输出到诊断。
    model_plan: str = field(hash=False, repr=False)
    tools: tuple[ParsedCustomToolSpec, ...] = field(hash=False, repr=False)


class AgentExecutionService(JobAgentExecutionPort):
    def __init__(
        self,
        *,
        config_service: ConfigService,
        background_task_registry: BackgroundTaskRegistry,
        background_mailbox: BackgroundMailboxProtocol,
        job_event_bus: JobEventBusProtocol,
        dependency_provider: AgentRuntimeDependencyProvider,
        tool_selection_store: ToolSelectionReader,
        message_stream_store: MessageStreamStore,
        workspace_id: str,
        workspace_root: Path,
        session_catalog: SessionCatalogComponents,
        external_resource_leases: ExternalResourceLeaseLedger | None = None,
        workspace_file_resource_registry: WorkspaceFileResourceRegistry | None = None,
        model_timeout_seconds: float | None = None,
        tool_timeout_seconds: float | None = None,
        residency_tracker: ThreadResidencyTracker,
        prepare_thread_resources: Callable[
            [str, str, str | None, LifetimeScope],
            tuple[ResourceRegistry, ResourceActivationCoordinator, PublishedSkillCatalog, Callable[[], None]],
        ],
        committed_item_observer: Callable[[str, str, Sequence[CanonicalItemRecord]], None],
        completion_obligation: Callable[[str, Mapping[str, object]], CompletionObligation | None],
        # Turn 控制 inbox 状态路径解析器；None 时用 SQLite catalog 解析到会话节点。
        model_logs: LLMLoggingMiddleware | None = None,
        control_inbox_state_path: Callable[[str, str], Path] | None = None,
        gateway_skill_sources: GatewaySkillSources | None = None,
        bind_user_data: Callable[[str], None] | None = None,
        gateway_channel_client: GatewayChannelClient | None = None,
    ):
        # 真实 Thread 图由 tracker 的 generation scope 持有；invocation 的
        # admission 与工具调用 ContextVar 由 Runner 每轮绑定。
        self._config_service = config_service
        self._model_logs = model_logs
        self._background_task_registry = background_task_registry
        self._background_mailbox = background_mailbox
        self._bus = job_event_bus
        self._dependency_provider = dependency_provider
        self._tool_selection_store = tool_selection_store
        self._message_stream_store = message_stream_store
        self._workspace_id = validate_workspace_id(workspace_id)
        self._workspace_root = workspace_root
        self._session_catalog = session_catalog
        self._control_inbox_state_path = (
            control_inbox_state_path
            if control_inbox_state_path is not None
            else self._resolve_control_inbox_state_path
        )
        self._external_resource_leases = external_resource_leases
        self._workspace_file_resource_registry = workspace_file_resource_registry
        self._gateway_skill_sources = gateway_skill_sources
        self._bind_user_data = bind_user_data
        self._residency_tracker = residency_tracker
        self._prepare_thread_resources = prepare_thread_resources
        self._committed_item_observer = committed_item_observer
        self._model_timeout_seconds = model_timeout_seconds
        self._tool_timeout_seconds = tool_timeout_seconds
        self._maintenance_scope = LifetimeScope(f"thread-runtime-residency:{self._workspace_id}")
        self._sweep_task: asyncio.Future[object] | None = None
        self._shutdown_requested = False
        self._shutdown_task: asyncio.Task[None] | None = None
        self.execution_scope_registry = TurnExecutionScopeRegistry()
        self.tool_approvals = ToolApprovalService(
            lambda session_id, thread_id: SessionControlStore.notify_change(
                session_catalog.resolver.resolve_session_control_path(session_id),
                topic="child_threads", affected=(thread_id,),
            )
        )
        self._execution_runner = ExecutionRunner(
            ExecutionPorts(
                config_service=config_service,
                gateway_channel_client=gateway_channel_client,
                job_event_bus=job_event_bus,
                tool_selection_store=tool_selection_store,
                message_stream_store=message_stream_store,
                background_mailbox=background_mailbox,
                committed_item_observer=self._acknowledge_tool_results,
                workspace_root=workspace_root,
                control_inbox_state_path=self._control_inbox_state_path,
                agent_factory=self._acquire_execution_agent,
                checkpointer_provider=dependency_provider.get_checkpointer,
                tool_approvals=self.tool_approvals,
                completion_obligation=completion_obligation,
                external_resource_leases=external_resource_leases,
                model_timeout_seconds=model_timeout_seconds,
            ),
            self.execution_scope_registry,
        )

    def _acknowledge_tool_results(
        self, session_id: str, thread_id: str, items: Sequence[CanonicalItemRecord],
    ) -> None:
        self._committed_item_observer(session_id, thread_id, items)
        self._background_mailbox.acknowledge_tool_results(session_id, thread_id, items)
        if any(item.status == "completed" for item in items):
            self._dependency_provider.get_summarization_compactor().observe_committed(MutationIntentOwner(session_id, thread_id))

    def _resolve_control_inbox_state_path(
        self, session_id: str, turn_stream_id: str
    ) -> Path:
        """把 Turn 控制 inbox 状态落到该会话节点内。

        Turn 控制事实按 session 归属，MUST 与其它会话数据聚合在同一
        ``.bkyd/sessions/{...}/{session_id}/`` 节点下；随会话物理目录删除
        被一并回收，不散落到工作区级 ``.bkyd/control/``。
        """
        return (
            get_session_path_resolver().resolve_session_node_for_runtime(session_id)
            / "control"
            / f"{turn_stream_id}.json"
        )

    def _assemble_agent(
        self,
        *,
        session_id: str,
        thread_id: str,
        graph_binding: GraphBinding,
        agent_id: str,
        execution_overrides: Mapping[str, bool],
        model_visibility_overrides: Mapping[str, bool],
        model_plan: Mapping[str, object],
        resource_registry: ResourceRegistry,
        resource_activation: ResourceActivationCoordinator | None,
        contribution_tool_specs: tuple[ParsedCustomToolSpec, ...],
        lifetime_scope: LifetimeScope | None = None,
        skill_catalog: PublishedSkillCatalog | None = None,
    ) -> AgentEventSource:
        """装配精确 Thread 的执行事件源；管理目录由原 catalog 独立读取。"""
        return assemble_agent(
            session_id=session_id,
            thread_id=thread_id,
            agent_id=agent_id,
            tool_selection_reader=self._tool_selection_store,
            config_service=self._config_service,
            model_logs=self._model_logs,
            background_task_registry=self._background_task_registry,
            background_mailbox=self._background_mailbox,
            job_event_bus=self._bus,
            dependency_provider=self._dependency_provider,
            resource_registry=resource_registry,
            resource_activation=resource_activation,
            contribution_tool_specs=contribution_tool_specs,
            execution_overrides=execution_overrides,
            model_visibility_overrides=model_visibility_overrides,
            model_plan=model_plan,
            tool_timeout_seconds=self._tool_timeout_seconds,
            workspace_file_resource_registry=self._workspace_file_resource_registry,
            reactor_lifetime_scope=lifetime_scope,
            skill_catalog=skill_catalog,
            graph_binding=graph_binding,
            workspace_root=self._workspace_root,
        )

    async def prepare_composer(self, head: ComposerPendingRecord) -> JobPreparation | None:
        """准备原队首的配置和 Agent，不启动图、不消费输入、不发布执行。"""
        queued = head.projection_input
        assert queued is not None
        snapshot = self._config_service.get_active_snapshot()

        def is_current() -> bool:
            return self._config_service.get_active_snapshot().revision == snapshot.revision

        gateway = set_current_gateway_id(queued.gateway_id)
        request = set_current_request_id(queued.request_id)
        try:
            with (
                workspace_context(self._workspace_id, self._workspace_root, session_catalog=self._session_catalog),
                self._config_service.use_snapshot(snapshot),
            ):
                agent_id = self._config_service.resolve_agent_id(queued.agent_id)
                binding = apply_queued_reasoning_effort(
                    self._config_service.freeze_model_plan_binding(agent_id, queued.model_plan_id),
                    queued.reasoning_effort,
                )
                selection = self._tool_selection_store.snapshot(agent_id)
                try:
                    lease = await self._acquire_execution_agent(
                        admission=head, agent_id=agent_id,
                        execution_overrides=selection.execution_overrides,
                        model_visibility_overrides=selection.model_visibility_overrides,
                        model_plan=restore_environment_secret_references(binding),
                    )
                except Exception:
                    if not is_current() or self._tool_selection_store.snapshot(agent_id) != selection:
                        return None
                    raise
        finally:
            reset_current_request_id(request)
            reset_current_gateway_id(gateway)
        # 准备可能等待远端密钥或构图。工具选择由原 owner 复核，不能把旧开关交给新执行。
        try:
            if self._tool_selection_store.snapshot(agent_id) != selection:
                lease.release()
                return None
            context = Context()
            context.run(prepared_execution.set, PreparedExecution(head.operation_id, snapshot, binding, selection, lease))
            return JobPreparation(context, lease.release, is_current)
        except BaseException:
            lease.release()
            raise

    async def _acquire_execution_agent(
        self,
        *,
        admission: ExecutionAdmission | ComposerPendingRecord,
        agent_id: str,
        execution_overrides: Mapping[str, bool],
        model_visibility_overrides: Mapping[str, bool],
        model_plan: Mapping[str, object],
        graph_binding: GraphBinding = DEEP_AGENT_GRAPH_BINDING,
    ) -> ThreadRuntimeLease[ExecutionAgentRuntime]:
        """准备和直接执行共用同一 runtime，代 key 与 builder 均不保留输入身份。"""
        self._check_owner_open()
        pair = MutationIntentOwner(admission.session_id, admission.thread_id)
        snapshot = self._config_service.get_snapshot()
        with self._config_service.use_snapshot(snapshot):
            credentials = await self._config_service.prepare_llm_credentials(model_plan["models"])
        oauth_accounts = ()
        if any(model.get("custom_llm_provider") == "chatgpt" for model in model_plan["models"]):
            from app.runtime.provider_model import read_candidate_chatgpt_accounts

            oauth_accounts = await asyncio.to_thread(read_candidate_chatgpt_accounts, model_plan["models"])
        # Job 执行根已经绑定真实 Gateway；空 Context builder 与后台发布显式用此身份。
        gateway_id = get_current_gateway_id()
        if gateway_id is not None:
            if self._gateway_skill_sources is None:
                raise RuntimeError("正式 Gateway runtime 需要认证 Gateway Skill source owner")
            if self._bind_user_data is not None:
                self._bind_user_data(gateway_id)
            await self._gateway_skill_sources.ensure_bound(gateway_id)
        contribution_tool_specs = self._dependency_provider.get_contribution_tool_specs()
        model_inputs, environment = snapshot.graph_model_inputs(model_plan)
        generation_key = (
            graph_binding.selector_fields(),
            snapshot.graph_revision,
            snapshot.agent_tool_revisions.get(agent_id),
            tuple(sorted((key, value.revision) for key, value in credentials.items())),
            oauth_accounts,
            agent_id,
            _AssemblyInputs(model_inputs, contribution_tool_specs),
            # MCP target 的开关由 dispatch 读取，固定信封不因此重新编译。
            tuple(sorted((name, enabled) for name, enabled in execution_overrides.items() if not name.startswith("mcp__"))),
            tuple(sorted((name, visible) for name, visible in model_visibility_overrides.items() if not name.startswith("mcp__"))),
            gateway_id,
        )

        async def build(
            session_id: str, thread_id: str, scope: LifetimeScope
        ) -> ExecutionAgentRuntime:
            def compile_agent() -> tuple[ExecutionAgentRuntime, Callable[[], None]]:
                # builder task 使用空 Context；显式恢复工作区、代配置及 thread owner。
                with (
                    workspace_context(
                        self._workspace_id,
                        self._workspace_root,
                        session_catalog=self._session_catalog,
                    ),
                    self._config_service.use_snapshot(snapshot),
                    self._config_service.use_llm_credentials(credentials, environment=environment),
                    session_thread_owner_scope(
                        MutationIntentOwner(session_id, thread_id),
                        langgraph_thread_id=thread_id,
                    ),
                ):
                    registry, activation, skill_catalog, start_publication = self._prepare_thread_resources(
                        session_id, thread_id, gateway_id, scope,
                    )
                    agent = self._assemble_agent(
                        session_id=session_id,
                        thread_id=thread_id,
                        graph_binding=graph_binding,
                        agent_id=agent_id,
                        execution_overrides=execution_overrides,
                        model_visibility_overrides=model_visibility_overrides,
                        model_plan=model_plan,
                        resource_registry=registry,
                        resource_activation=activation,
                        contribution_tool_specs=contribution_tool_specs,
                        lifetime_scope=scope,
                        skill_catalog=skill_catalog,
                    )
                    return ExecutionAgentRuntime(cast(AgentEventSource, agent), activation), start_publication

            runtime, start_publication = await asyncio.to_thread(compile_agent)
            self._dependency_provider.get_summarization_compactor().bind_observation(
                MutationIntentOwner(session_id, thread_id), scope,
            )
            start_publication()
            await observe_phase(thread_id, "thread.runtime.built", details={
                "session_id": session_id, "thread_id": thread_id,
                "runtime_object_id": id(runtime), "agent_object_id": id(runtime.agent),
                "scope_object_id": id(scope),
                "graph_binding": {
                    "graph_id": graph_binding.graph_id, "graph_revision": graph_binding.graph_revision,
                    "graph_schema_hash": graph_binding.graph_schema_hash,
                    "capability_profile_hash": graph_binding.capability_profile_hash,
                },
            })
            return runtime

        return await self._residency_tracker.acquire(
            pair, admission, generation_key, build
        )

    def _check_owner_open(self) -> None:
        if self._shutdown_requested:
            raise RuntimeError("ThreadRuntime owner 正在关闭，拒绝启动或新 admission")

    def _report_sweep_stopped(self, task: asyncio.Future[object]) -> None:
        if self._shutdown_requested:
            return
        if not task.cancelled() and task.exception() is not None:
            # 原 scope 已报告该异常堆栈；这里补齐没有异常的意外停止。
            return
        logger.error(
            "ThreadRuntime 闲置维护任务意外停止: workspace_id=%s "
            "task_id=thread-runtime-residency cancelled=%s",
            self._workspace_id, task.cancelled(),
        )

    async def _sweep_idle_runtimes_on_start(self) -> None:
        try:
            await self._residency_tracker.sweep()
        except Exception:  # tracker 保留失败 owner；显式报告后按原周期重试。
            if self._shutdown_requested:
                raise
            logger.exception("ThreadRuntime 闲置清理未收敛；保留失败 owner，下一周期重试")

    async def _sweep_idle_runtimes(self) -> None:
        # owner 的关闭准入早于异步 scope.close；同轮唤醒不能开启新扫描。
        if not self._shutdown_requested:
            await self._residency_tracker.sweep()

    def _report_maintenance_error(
        self, task_id: str, identity: object, elapsed_ms: float, error: Exception,
    ) -> None:
        if self._shutdown_requested:
            raise error
        report_failure(error, detail=(
            "ThreadRuntime 闲置清理未收敛；保留失败 owner，下一周期重试: "
            f"workspace_id={identity} task_id={task_id} elapsed_ms={elapsed_ms:.3f}"
        ), diagnostic_logger=logger)

    async def start(self, *, managed_gateway: str | None = None) -> None:
        """启动闲置清理及托管来源观察，不读取或编译冷 Thread。"""
        self._check_owner_open()
        if self._sweep_task is not None:
            return
        if managed_gateway and self._bind_user_data is not None:
            self._bind_user_data(managed_gateway)
        await self._sweep_idle_runtimes_on_start()
        # 周期任务不继承触发启动的请求或执行上下文；关闭仍归原 Agent owner。
        self._sweep_task, = Context().run(
            start_maintenance,
            (MaintenanceTask("thread-runtime-residency", 60_000, False, self._sweep_idle_runtimes),),
            scope=self._maintenance_scope,
            identity=self._workspace_id,
            report_error=self._report_maintenance_error,
        )
        self._sweep_task.add_done_callback(self._report_sweep_stopped)

    async def shutdown(self) -> None:
        """有界观察唯一关闭任务；取消和到期不遗弃原扫描或 generation scope。"""
        self._shutdown_requested = True
        if self._shutdown_task is None:
            self._shutdown_task = asyncio.create_task(
                self._shutdown_owned(), name=f"thread-runtime-shutdown:{self._workspace_id}",
            )
            self._shutdown_task.add_done_callback(self._residency_tracker._consume_task_exception)
        closing = self._shutdown_task
        # TODO(5.4)：原生 I/O 抢占、外部操作终止和生产进程总期限仍须原 owner 核实。
        done, _pending = await asyncio.wait((closing,), timeout=RUNTIME_SHUTDOWN_WAIT_SECONDS)
        if not done:
            raise TimeoutError(
                f"ThreadRuntime关闭等待超过 {RUNTIME_SHUTDOWN_WAIT_SECONDS:g} 秒；"
                f"原关闭任务和未释放依赖继续保留: workspace_id={self._workspace_id}"
            )
        try:
            closing.result()
        except BaseException:
            # 原失败交付给观察者后，下一次显式调用才可重试尚未完成的关闭。
            if self._shutdown_task is closing:
                self._shutdown_task = None
            raise

    async def _shutdown_owned(self) -> None:
        """等待真实 lease 排空后关闭 generation scope；外部资源仍由原 owner 管理。"""
        errors: list[Exception] = []
        try:
            await self._maintenance_scope.close()
        except Exception as error:  # noqa: BLE001 - 扫描结算失败后仍排空 generation scope。
            errors.append(error)
        self._sweep_task = None
        try:
            await run_cleanup_shielded(self._residency_tracker.close)
        except Exception as error:  # noqa: BLE001
            errors.append(error)
        if errors:
            raise ExceptionGroup("ThreadRuntime owner 关闭失败", errors)

    async def run_execution(
        self,
        session_id: str,
        message: str,
        *,
        thread_id: str,
        agent_id: str | None = None,
        job_id: str,
        message_id: str,
        execution_binding: ExecutionBinding,
        resume_checkpoint_id: str | None = None,
        attachments: list[AttachmentRef] | None = None,
        message_created_at: str,
        message_metadata: dict[str, object] | None = None,
        progress_reporter: Callable[[str], None] | None = None,
        protected_operations_settled: asyncio.Event | None = None,
    ) -> str:
        """保持 JobAgentExecutionPort 公共接口，由独立 runner 拥有执行流程。"""
        if self._config_service is None:
            raise RuntimeError("AgentExecutionService 未绑定 ConfigService")
        if self._background_task_registry is None:
            raise RuntimeError("AgentExecutionService 未绑定 BackgroundTaskRegistry")
        if self._background_mailbox is None:
            raise RuntimeError("AgentExecutionService 未绑定 BackgroundMailbox")
        try:
            with workspace_context(
                self._workspace_id,
                self._workspace_root,
                session_catalog=self._session_catalog,
            ):
                return await self._execution_runner.run_execution(
                    session_id,
                    message,
                    thread_id=thread_id,
                    agent_id=agent_id,
                    job_id=job_id,
                    message_id=message_id,
                    execution_binding=execution_binding,
                    resume_checkpoint_id=resume_checkpoint_id,
                    attachments=attachments,
                    message_created_at=message_created_at,
                    message_metadata=message_metadata,
                    progress_reporter=progress_reporter,
                    protected_operations_settled=protected_operations_settled,
                )
        finally:
            # Runner 已释放本轮 lease 和 invocation scope，才通知 Job 可终态/释放槽。
            if protected_operations_settled is not None:
                protected_operations_settled.set()

    async def pending_tool_checkpoint_id(self, job: JobState) -> str | None:
        """只读原 durable admission 与完整 carrier；建图和 scheduler 校验交执行 owner。"""
        checkpointer = self._dependency_provider.get_checkpointer()
        try:
            admission = await asyncio.to_thread(
                checkpointer.execution_admission_for_job,
                job.session_id, thread_id=job.thread_id, job_id=job.job_id,
            )
        except KeyError:
            return None
        binding = job.execution_binding
        if isinstance(binding, TurnExecutionIdentity):
            consistent = (binding.job_id, binding.turn_id, binding.admission_idempotency_key) == (
                admission.job_id, admission.turn_id, admission.admission_idempotency_key,
            ) and admission.execution_origin == "turn"
        elif isinstance(binding, InternalExecutionIntent):
            consistent = (binding.execution_id, binding.admission_idempotency_key, binding.message_id) == (
                admission.execution_id, admission.admission_idempotency_key, job.message_id,
            ) and admission.execution_origin == "internal"
        else:
            raise TypeError("恢复 Job 缺少完整 execution binding")
        if not consistent:
            raise CheckpointRecoveryRejectedError(f"恢复 Job 请求与权威 execution admission 冲突: {job.job_id}")
        with session_thread_owner_scope(
            MutationIntentOwner(job.session_id, job.thread_id), langgraph_thread_id=job.thread_id,
        ):
            candidate = await persisted_pending_tool_candidate(checkpointer, admission)
        return candidate.checkpoint_id if candidate is not None else None
