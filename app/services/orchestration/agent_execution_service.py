from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from contextvars import Context
from pathlib import Path
from typing import cast

from boxteam_plugin_sdk.lifecycle import LifetimeScope, run_cleanup_shielded
from boxteam_plugin_sdk.maintenance import MaintenanceTask, start_maintenance
from langchain_core.tools import BaseTool

from app.abstractions.background_mailbox import BackgroundMailboxProtocol
from app.abstractions.job_event_bus import JobEventBusProtocol
from app.abstractions.job_step_executor import JobStepExecutor
from app.abstractions.tool_selection import ToolSelectionReader
from app.agents.checkpoint_recovery import (
    CheckpointRecoveryRejectedError,
    persisted_pending_tool_candidate,
)
from app.agents.graph_binding import (
    DEEP_AGENT_GRAPH_BINDING,
    GraphBinding,
)
from app.agents.skill_catalog import (
    PublishedSkillCatalog,
    build_workspace_skill_catalog,
    start_workspace_skill_catalog_publication,
)
from app.core.execution_identity import get_current_gateway_id
from app.core.failures import report_failure
from app.core.path_utils import (
    SessionCatalogComponents,
    get_session_path_resolver,
    workspace_context,
)
from app.core.phase_observer import observe_phase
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
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.records import CanonicalItemRecord
from app.runtime.agent_runtime import (
    AgentRuntimeDependencyProvider,
    assemble_agent,
)
from app.schemas.internal_v2.message import AttachmentRef
from app.services.business.job.service import JobState
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)
from app.services.infrastructure.gateway_channel_client import GatewayChannelClient
from app.services.infrastructure.mcp.catalog_owner import McpCatalogOwner
from app.services.infrastructure.message_stream_store import (
    MessageStreamStore,
)
from app.services.infrastructure.resource_platform.registry.semantic_registry import (
    ResourceRegistry,
)
from app.services.infrastructure.resource_platform.sources.configured_skill_sources import (
    ConfiguredSkillSources,
)
from app.services.infrastructure.resource_platform.sources.gateway_skill_sources import (
    GatewaySkillSources,
)
from app.services.infrastructure.resource_platform.sources.workspace_file_resources import (
    WorkspaceFileResourceRegistry,
)
from app.services.orchestration.background_work.registry import BackgroundTaskRegistry
from app.services.orchestration.event_stream.contracts import AgentEventSource
from app.services.orchestration.execution_step.approval import ToolApprovalService
from app.services.orchestration.execution_step.ports import (
    StepAgentRuntime,
    StepExecutionPorts,
)
from app.services.orchestration.execution_step.runner import StepRunner
from app.services.orchestration.resource_activation import ResourceActivationCoordinator
from app.services.orchestration.thread_residency import (
    ThreadResidencyTracker,
    ThreadRuntimeLease,
)

RUNTIME_SHUTDOWN_WAIT_SECONDS = 30.0
logger = logging.getLogger(__name__)


class AgentExecutionService(JobStepExecutor):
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
        resource_activation_factory: Callable[[ResourceRegistry], ResourceActivationCoordinator],
        team_resource_subscriber: Callable[[str, str, ResourceRegistry, LifetimeScope], None],
        # Turn 控制 inbox 状态路径解析器；None 时用 SQLite catalog 解析到会话节点。
        control_inbox_state_path: Callable[[str, str], Path] | None = None,
        gateway_skill_sources: GatewaySkillSources | None = None,
        configured_skill_sources: ConfiguredSkillSources | None = None,
        gateway_channel_client: GatewayChannelClient | None = None,
    ):
        # 真实 Thread 图由 tracker 的 generation scope 持有；invocation 的
        # admission 与工具调用 ContextVar 由 Runner 每轮绑定。
        self._config_service = config_service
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
        self._configured_skill_sources = configured_skill_sources
        self._residency_tracker = residency_tracker
        self._resource_activation_factory = resource_activation_factory
        self._team_resource_subscriber = team_resource_subscriber
        self._model_timeout_seconds = model_timeout_seconds
        self._tool_timeout_seconds = tool_timeout_seconds
        self._maintenance_scope = LifetimeScope(f"thread-runtime-residency:{self._workspace_id}")
        self._sweep_task: asyncio.Future[object] | None = None
        self._shutdown_requested = False
        self._shutdown_task: asyncio.Task[None] | None = None
        self.execution_scope_registry = TurnExecutionScopeRegistry()
        self.tool_approvals = ToolApprovalService()
        self._step_runner = StepRunner(
            StepExecutionPorts(
                config_service=config_service,
                gateway_channel_client=gateway_channel_client,
                job_event_bus=job_event_bus,
                tool_selection_store=tool_selection_store,
                message_stream_store=message_stream_store,
                background_mailbox=background_mailbox,
                committed_item_observer=self._acknowledge_tool_results,
                workspace_root=workspace_root,
                control_inbox_state_path=self._control_inbox_state_path,
                agent_factory=self._acquire_step_agent,
                checkpointer_provider=dependency_provider.get_checkpointer,
                tool_approvals=self.tool_approvals,
                external_resource_leases=external_resource_leases,
                model_timeout_seconds=model_timeout_seconds,
            ),
            self.execution_scope_registry,
        )

    def _acknowledge_tool_results(
        self, session_id: str, thread_id: str, items: Sequence[CanonicalItemRecord],
    ) -> None:
        self._dependency_provider.get_mcp_catalog_owner().execution_handles.acknowledge_tool_results(
            session_id, thread_id, items,
        )
        self._background_mailbox.acknowledge_tool_results(session_id, thread_id, items)
        if any(item.status == "completed" for item in items):
            self._dependency_provider.get_summarization_compactor().observe_committed(MutationIntentOwner(session_id, thread_id))

    def _resolve_control_inbox_state_path(
        self, session_id: str, turn_stream_id: str
    ) -> Path:
        """把 Turn 控制 inbox 状态落到该会话节点内。

        Turn 控制事实按 session 归属，MUST 与其它会话数据聚合在同一
        ``.boxteam/sessions/{...}/{session_id}/`` 节点下；随会话物理目录删除
        被一并回收，不散落到工作区级 ``.boxteam/control/``。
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
        include_team_tools: bool,
        mcp_tools: Sequence[BaseTool],
        mcp_catalog_owner: McpCatalogOwner | None = None,
        resource_registry: ResourceRegistry,
        resource_activation: ResourceActivationCoordinator | None,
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
            background_task_registry=self._background_task_registry,
            background_mailbox=self._background_mailbox,
            job_event_bus=self._bus,
            dependency_provider=self._dependency_provider,
            mcp_tools=mcp_tools,
            mcp_catalog_owner=mcp_catalog_owner,
            resource_registry=resource_registry,
            resource_activation=resource_activation,
            execution_overrides=execution_overrides,
            model_visibility_overrides=model_visibility_overrides,
            model_plan=model_plan,
            tool_timeout_seconds=self._tool_timeout_seconds,
            workspace_file_resource_registry=self._workspace_file_resource_registry,
            reactor_lifetime_scope=lifetime_scope,
            skill_catalog=skill_catalog,
            graph_binding=graph_binding,
            workspace_root=self._workspace_root,
            include_team_tools=include_team_tools,
        )

    async def _acquire_step_agent(
        self,
        *,
        admission: ExecutionAdmission,
        agent_id: str,
        execution_overrides: Mapping[str, bool],
        model_visibility_overrides: Mapping[str, bool],
        model_plan: Mapping[str, object],
        include_team_tools: bool,
        graph_binding: GraphBinding = DEEP_AGENT_GRAPH_BINDING,
    ) -> ThreadRuntimeLease[StepAgentRuntime]:
        """只有真实准入可物化 runtime；代 key 与 builder 均不保留该 admission。"""
        self._check_owner_open()
        pair = MutationIntentOwner(admission.session_id, admission.thread_id)
        snapshot = self._config_service.get_snapshot()
        with self._config_service.use_snapshot(snapshot):
            credentials = await self._config_service.prepare_llm_credentials(model_plan["models"])
        oauth_account = None
        if any(model.get("custom_llm_provider") == "chatgpt" for model in model_plan["models"]):
            from app.runtime.chatgpt_auth import installed_chatgpt_account

            oauth_account = await asyncio.to_thread(installed_chatgpt_account)
        mcp_owner = self._dependency_provider.get_mcp_catalog_owner()
        publication = mcp_owner.publication_snapshot()
        mcp_tools = tuple(publication.tools.values())
        # Job 执行根已经绑定真实 Gateway；空 Context builder 与后台发布显式用此身份。
        gateway_id = get_current_gateway_id()
        if gateway_id is not None:
            if self._gateway_skill_sources is None:
                raise RuntimeError("正式 Gateway runtime 需要认证 Gateway Skill source owner")
            await self._gateway_skill_sources.ensure_bound(gateway_id)
        generation_key = (
            graph_binding.selector_fields(),
            snapshot.revision,
            snapshot.network_revision,
            tuple(sorted((key, value.revision) for key, value in credentials.items())),
            oauth_account,
            agent_id,
            # MCP target 的开关由 dispatch 读取，固定信封不因此重新编译。
            tuple(sorted((name, enabled) for name, enabled in execution_overrides.items() if not name.startswith("mcp__"))),
            tuple(sorted((name, visible) for name, visible in model_visibility_overrides.items() if not name.startswith("mcp__"))),
            model_plan["model_plan_id"],
            model_plan["config_revision"],
            # Agent 写入绑定的档位可被入队时的 Thread 档位替换。
            model_plan.get("reasoning_effort"),
            include_team_tools,
            gateway_id,
        )

        async def build(
            session_id: str, thread_id: str, scope: LifetimeScope
        ) -> StepAgentRuntime:
            file_registry = self._workspace_file_resource_registry
            if file_registry is None:
                raise RuntimeError("正式 runtime 需要 WorkspaceFileResourceRegistry")

            def compile_agent() -> tuple[StepAgentRuntime, PublishedSkillCatalog, ResourceRegistry]:
                # builder task 使用空 Context；显式恢复工作区、代配置及 thread owner。
                with (
                    workspace_context(
                        self._workspace_id,
                        self._workspace_root,
                        session_catalog=self._session_catalog,
                    ),
                    self._config_service.use_snapshot(snapshot),
                    self._config_service.use_llm_credentials(credentials),
                    session_thread_owner_scope(
                        MutationIntentOwner(session_id, thread_id),
                        langgraph_thread_id=thread_id,
                    ),
                ):
                    resource_registry = ResourceRegistry(
                        publication_lock=mcp_owner.publication_lock,
                        capture_validator=mcp_owner.validate_resource_capture,
                    )
                    self._team_resource_subscriber(session_id, thread_id, resource_registry, scope)
                    resource_activation = self._resource_activation_factory(resource_registry)
                    skill_catalog = build_workspace_skill_catalog(
                        self._workspace_root, registry=resource_registry,
                        file_registry=file_registry,
                        gateway_id=gateway_id,
                        gateway_sources=self._gateway_skill_sources if gateway_id is not None else None,
                        configured_sources=self._configured_skill_sources,
                    )
                    agent = self._assemble_agent(
                        session_id=session_id,
                        thread_id=thread_id,
                        graph_binding=graph_binding,
                        agent_id=agent_id,
                        execution_overrides=execution_overrides,
                        model_visibility_overrides=model_visibility_overrides,
                        model_plan=model_plan,
                        include_team_tools=include_team_tools,
                        mcp_tools=mcp_tools,
                        mcp_catalog_owner=mcp_owner,
                        resource_registry=resource_registry,
                        resource_activation=resource_activation,
                        lifetime_scope=scope,
                        skill_catalog=skill_catalog,
                    )
                    return StepAgentRuntime(cast(AgentEventSource, agent), resource_activation), skill_catalog, resource_registry

            runtime, skill_catalog, resource_registry = await asyncio.to_thread(compile_agent)
            self._dependency_provider.get_summarization_compactor().bind_observation(
                MutationIntentOwner(session_id, thread_id), scope,
            )
            start_workspace_skill_catalog_publication(
                skill_catalog, registry=resource_registry,
                file_registry=file_registry,
                lifetime_scope=scope,
                gateway_sources=self._gateway_skill_sources if gateway_id is not None else None,
                configured_sources=self._configured_skill_sources,
            )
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

    async def start(self) -> None:
        """lifespan 启动 idle worker，不读取或编译 cold thread。"""
        self._check_owner_open()
        if self._sweep_task is not None:
            return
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

    async def run_step(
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
        """保持 JobStepExecutor 公共接口，由独立 runner 拥有执行流程。"""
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
                return await self._step_runner.run_step(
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
