from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from threading import RLock
from types import TracebackType
from typing import Self

from backyard_plugin_sdk.lifecycle import LifetimeScope

from app.abstractions.communication import SessionCommunicationProtocol
from app.abstractions.job_event_bus import JobEventBusProtocol
from app.abstractions.job_service import JobServiceProtocol
from app.abstractions.resource_file_content import ResourceFileContent
from app.abstractions.session_context import WorkspaceSessionContextClientProtocol
from app.abstractions.session_subagent import SessionSubagentProtocol
from app.abstractions.team import TeamCoordinationProtocol, WorkspaceTeamProtocol
from app.agents.llm_logging_middleware import LLMLoggingMiddleware
from app.agents.manual_compaction_checkpoint import ManualCompactionCheckpointAdapter
from app.agents.policy.custom_tool_spec import (
    MEMORY_TOOL_SPECS,
    ParsedCustomToolSpec,
)
from app.agents.skill_catalog import (
    PublishedSkillCatalog,
    build_workspace_skill_catalog,
    start_workspace_skill_catalog_publication,
)
from app.agents.tool_identity import WORKSPACE_TOOL_REGISTRATION_PREFIX
from app.agents.tools.programmatic_runtime import ProgramPool
from app.core.env import get_project_root
from app.core.exceptions import NotFoundError
from app.core.execution_identity import (
    get_current_gateway_id,
    require_current_gateway_id,
)
from app.core.gateway_credentials import get_gateway_local_token
from app.core.job_event_bus import JobEventBus
from app.core.mounted_workspaces import MountedWorkspace, MountedWorkspaceRegistry
from app.core.path_utils import (
    SessionCatalogComponents,
    catalog_provider_scope,
    get_session_catalog_components,
    get_user_config_root,
    workspace_context,
)
from app.core.phase_observer import observe_phase
from app.core.resource_uri import parse_resource_uri
from app.core.session_catalog_components import build_session_catalog_components
from app.core.session_catalog_resolver import SessionCatalogPathResolver
from app.core.session_lifecycle_gate import (
    SessionDeletionPendingError,
    SessionLifecycleGate,
)
from app.core.shielded_cleanup import run_sync_shielded
from app.core.workspace_identity import load_or_create_workspace_id
from app.domain.background_work import PersistentTaskEvaluationOwner
from app.domain.itemized.execution_queue import (
    ComposerPendingRecord,
    ExecutionQueueRecord,
)
from app.domain.session_stop import SessionStopPolicy
from app.runtime.agent_runtime import (
    AgentRuntimeDependencyProvider,
    queued_model_wait,
    validate_agent_model_plan,
)
from app.runtime.context_compaction import AgentSummarizationCompactor
from app.runtime.derived_tools import build_derived_tools
from app.runtime.runtime_ports import DEFAULT_RUNTIME_CLOCK_PORTS, RuntimeClockPorts
from app.runtime.workspace_plugin import load_workspace_plugin
from app.schemas.gateway.service_plugin import PluginBinding, PluginState
from app.schemas.internal_v2.agent_memory import MemoryTarget
from app.services.business.agent_memory_service import AgentMemoryService
from app.services.business.agent_service import AgentService
from app.services.business.agent_tool_settings.catalog import AgentToolCatalog
from app.services.business.agent_tool_settings.service import AgentToolSettingsService
from app.services.business.browser_resources.captures import read_browser_capture
from app.services.business.browser_resources.owner import BrowserResourceOwner
from app.services.business.communication.thread_notices import ThreadNoticeService
from app.services.business.communication.user_questions import UserQuestionService
from app.services.business.compaction_policy_catalog_service import (
    CompactionPolicyCatalogService,
)
from app.services.business.context_compaction_service import ContextCompactionService
from app.services.business.derived_execution_service import DerivedExecutionService
from app.services.business.job.pending_request_controller import PendingJob
from app.services.business.job.service import JobService
from app.services.business.message_service import MessageService
from app.services.business.persistent_task_service import PersistentTaskService
from app.services.business.resource_derivations.team import (
    TEAM_CONTEXT_SOURCES,
    TEAM_LEDGER_SOURCE_ID,
    TEAM_RESOURCE_KIND,
)
from app.services.business.search.context import register_context_search
from app.services.business.search.files import register_file_search
from app.services.business.search.providers import (
    register_history_search,
    register_llm_request_search,
    register_navigation_search,
    register_trace_search,
)
from app.services.business.search.service import WorkspaceSearchService
from app.services.business.session_context_fork_service import SessionContextForkService
from app.services.business.session_context_query.gateway import (
    GatewayContextQueryService,
)
from app.services.business.session_context_query.workspace import (
    SessionContextQueryService,
)
from app.services.business.session_goal_service import SessionGoalService
from app.services.business.session_information_service import SessionInformationService
from app.services.business.session_interrupt_service import SessionInterruptService
from app.services.business.session_navigation.service import SessionCatalogService
from app.services.business.session_resources.providers import (
    BackgroundTaskResourceProvider,
    BrowserResourceProvider,
    TerminalResourceProvider,
)
from app.services.business.session_resources.registry import (
    SessionResourceProviderRegistry,
)
from app.services.business.session_resources.service import SessionResourceService
from app.services.business.session_service import SessionService
from app.services.business.session_skill_untrack import (
    SessionSkillUntrackService,
)
from app.services.business.session_turn_history import (
    SessionTurnHistoryService,
)
from app.services.business.terminal_resources.owner import TerminalResourceOwner
from app.services.business.thread_deletion import ThreadDeletionService
from app.services.business.thread_idle_compaction import ThreadIdleCompaction
from app.services.infrastructure.agent_memory.observation import MemoryEvent
from app.services.infrastructure.agent_memory.store import AgentMemoryStore, MemoryView
from app.services.infrastructure.agent_memory.view import (
    EMPTY_MEMORY_VIEW,
    CombinedMemoryView,
    combine_memory_views,
)
from app.services.infrastructure.artifact_service import ArtifactService
from app.services.infrastructure.attachment_blob_catalog.maintenance import (
    AttachmentMaintenanceLock,
)
from app.services.infrastructure.attachment_blob_catalog.store import (
    ATTACHMENT_ROOT_DIRECTORY_NAME,
    AttachmentBlobStore,
)
from app.services.infrastructure.background_work_store import BackgroundWorkStore
from app.services.infrastructure.browser_plugin_client import BrowserPluginClient
from app.services.infrastructure.config import WorkspaceSourceOwner
from app.services.infrastructure.config.assisted_settings_receipts import (
    recover_settings_receipt,
)
from app.services.infrastructure.config.workspace_plugins import (
    verified_workspace_plugin_entrypoint,
    workspace_host_binding_for,
    workspace_plugin_bindings_for_root,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.events.channel_events import (
    ResourceStateEventPublisher,
)
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)
from app.services.infrastructure.file_tree_shortcut_store import (
    FileTreeShortcutStore,
)
from app.services.infrastructure.gateway_channel_client import GatewayChannelClient
from app.services.infrastructure.gateway_client_common import GatewayTransportConnection
from app.services.infrastructure.gateway_communication_client import (
    GatewayCommunicationClient,
)
from app.services.infrastructure.gateway_plugin_management import (
    GatewayPluginManagementClient,
)
from app.services.infrastructure.gateway_session_context_client import (
    GatewaySessionContextClient,
)
from app.services.infrastructure.html_snapshot_store import HtmlSnapshotStore
from app.services.infrastructure.llm_request_log_reader import LLMRequestLogReader
from app.services.infrastructure.mcp import McpCatalogOwner
from app.services.infrastructure.mcp.connection_service import McpConnectionService
from app.services.infrastructure.message_stream_store import MessageStreamStore
from app.services.infrastructure.node_debug.service import NodeDebugService
from app.services.infrastructure.node_debug.session.session_admission import (
    NodeDebugSessionAdmission,
)
from app.services.infrastructure.node_debug.session.session_store import (
    NodeDebugSessionStore,
)
from app.services.infrastructure.persistent_tasks.events import TaskObservation
from app.services.infrastructure.persistent_tasks.store import PersistentTaskStore
from app.services.infrastructure.plugin_hooks import WorkspacePluginHooks
from app.services.infrastructure.provider_usage.service import ProviderUsage
from app.services.infrastructure.resource_platform.bootstrap import (
    ResourcePlatform,
    bootstrap_resource_platform,
)
from app.services.infrastructure.resource_platform.registry.semantic_registry import (
    ResourceRegistry,
    ResourceRegistryCapture,
)
from app.services.infrastructure.resource_platform.sources.personal_sources import (
    PersonalSources,
)
from app.services.infrastructure.resource_platform.sources.resource_navigation import (
    ResourceNavigation,
)
from app.services.infrastructure.resource_platform.sources.user_data_observation import (
    InstructionEvent,
    InstructionView,
    UserInstructions,
)
from app.services.infrastructure.resource_platform.sources.workspace_file_resources import (
    WorkspaceFileResourceRegistry,
)
from app.services.infrastructure.rollout_checkpoint_runtime import (
    RolloutCheckpointRuntime,
)
from app.services.infrastructure.rollout_context.activation.body import (
    ResourceActivationBodyStore,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.session_trace.recorder import TraceEventRecorder
from app.services.infrastructure.session_trace.store import TraceEventStore
from app.services.infrastructure.terminal_plugin_client import TerminalPluginClient
from app.services.infrastructure.tool_output_store import ToolOutputStore
from app.services.infrastructure.tool_selection_store import ToolSelectionStore
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileWatchService,
)
from app.services.infrastructure.workspace_files.gateway_text_mutation import (
    GatewayTextMutation,
)
from app.services.infrastructure.workspace_files.paths import (
    GatewayNativeDirectoryClient,
    WorkspaceFilePaths,
)
from app.services.infrastructure.workspace_files.sending import (
    WorkspaceServerFileSender,
)
from app.services.infrastructure.workspace_files.text_owner import (
    WorkspaceTextMutationOwner,
)
from app.services.infrastructure.workspace_service import WorkspaceService
from app.services.infrastructure.workspace_state_store import WorkspaceActivityService
from app.services.orchestration.agent_execution_service import AgentExecutionService
from app.services.orchestration.background_work.compaction import CompactionTaskHandler
from app.services.orchestration.background_work.derived_execution import (
    DerivedExecutionHandler,
)
from app.services.orchestration.background_work.mailbox import BackgroundMailbox
from app.services.orchestration.background_work.registry import BackgroundTaskRegistry
from app.services.orchestration.background_work.system_time_emitter import (
    SystemTimeEmitterHandler,
)
from app.services.orchestration.communication.reply_obligation import (
    session_reply_obligation,
)
from app.services.orchestration.communication.service import (
    SessionCommunicationService,
)
from app.services.orchestration.delegated_result_delivery import (
    DelegatedResultDelivery,
    delegated_report_obligation,
)
from app.services.orchestration.execution_queue import ExecutionQueueService
from app.services.orchestration.job_execution_service import JobExecutionService
from app.services.orchestration.mcp_wait.handler import McpConnectionWaitHandler
from app.services.orchestration.owner_thread_creation_factory import (
    OwnerThreadCreationFactory,
)
from app.services.orchestration.persistent_tasks.dispatch import (
    pending_task_dispatch_reason,
)
from app.services.orchestration.persistent_tasks.runtime import PersistentTaskRuntime
from app.services.orchestration.resource_activation import (
    ResourceActivationContribution,
    ResourceActivationCoordinator,
)
from app.services.orchestration.runtime_source_dispatcher import RuntimeSourceDispatcher
from app.services.orchestration.session_messages import SessionMessageOrchestrator
from app.services.orchestration.session_stop import SessionStopService
from app.services.orchestration.session_subagent_service import (
    SessionSubagentService,
)
from app.services.orchestration.session_title_service import SessionTitleService
from app.services.orchestration.session_turn_replay_service import (
    SessionTurnReplayService,
)
from app.services.orchestration.terminal_completion_notification_service import (
    TerminalCompletionNotificationService,
)
from app.services.orchestration.thread_initial_execution_service import (
    ThreadInitialExecutionService,
)
from app.services.orchestration.thread_recovery import (
    RecoveryStep,
    RecoverySteps,
    ThreadRecovery,
)
from app.services.orchestration.thread_residency import ThreadResidencyTracker
from app.services.orchestration.voice_calls import VoiceCalls
from app.services.orchestration.workspace_residency import WorkspaceRuntimeResidency
from app.services.orchestration.workspace_runtime_lifecycle import (
    WorkspaceRuntimeLifecycleService,
)
from app.tool_testing import ToolTestRegistry, ToolTestService, ToolTestStore
from app.workspace_team_lifecycle import WorkspaceTeamLifecycle


class _AgentRuntimeDependencyProvider(AgentRuntimeDependencyProvider):
    def __init__(
        self,
        *,
        program_pool: ProgramPool,
        plugin_hooks: WorkspacePluginHooks,
        message_service: MessageService,
        session_service: SessionService,
        user_question_service: UserQuestionService,
        checkpointer: RolloutCheckpointSaver,
        summarization_compactor: AgentSummarizationCompactor,
        terminal_resource_owner: TerminalResourceOwner,
        browser_resource_owner: BrowserResourceOwner,
        session_context_query_service: SessionContextQueryService,
        workspace_session_context_client: WorkspaceSessionContextClientProtocol,
        mcp_catalog_owner: McpCatalogOwner,
        mcp_connection_service: McpConnectionService,
        resource_navigation: ResourceNavigation,
        text_mutations: WorkspaceTextMutationOwner,
        provider_usage: ProviderUsage,
        file_sender: WorkspaceServerFileSender,
        gateway_channel_client: GatewayChannelClient,
    ) -> None:
        self._program_pool = program_pool
        self._plugin_hooks = plugin_hooks
        self._message_service = message_service
        self._session_service = session_service
        self._user_question_service = user_question_service
        self._checkpointer = checkpointer
        self._summarization_compactor = summarization_compactor
        self._terminal_resource_owner = terminal_resource_owner
        self._browser_resource_owner = browser_resource_owner
        self._session_context_query_service = session_context_query_service
        self._workspace_session_context_client = workspace_session_context_client
        self._mcp_catalog_owner = mcp_catalog_owner
        self._mcp_connection_service = mcp_connection_service
        self._resource_navigation = resource_navigation
        self._text_mutations = text_mutations
        self._provider_usage = provider_usage
        self._file_sender = file_sender
        self._gateway_channel_client = gateway_channel_client
        self._node_debug_service: NodeDebugService | None = None
        self._job_service: JobServiceProtocol | None = None
        self._runtime_source_dispatcher: RuntimeSourceDispatcher | None = None
        self._session_communication_service: SessionCommunicationProtocol | None = None
        self._session_subagent_service: SessionSubagentProtocol | None = None
        self._team_service: TeamCoordinationProtocol | None = None
        self._agent_memory_service: AgentMemoryService | None = None
        self._session_turn_history_service: SessionTurnHistoryService | None = None
        self._tool_contributions: dict[object, tuple[tuple[ParsedCustomToolSpec, ...], Callable[[], bool]]] = {}
        self._persistent_task_service: PersistentTaskService | None = None

    def set_persistent_task_service(self, service: PersistentTaskService) -> None:
        self._persistent_task_service = service

    def get_persistent_task_service(self) -> PersistentTaskService:
        if self._persistent_task_service is None:
            raise RuntimeError("_AgentRuntimeDependencyProvider 未绑定 PersistentTaskService")
        return self._persistent_task_service

    def get_user_question_service(self) -> UserQuestionService:
        return self._user_question_service

    def get_program_pool(self) -> ProgramPool:
        return self._program_pool

    def get_plugin_hooks(self) -> WorkspacePluginHooks:
        return self._plugin_hooks

    def get_message_service(self) -> MessageService:
        return self._message_service

    def get_session_service(self) -> SessionService:
        return self._session_service

    def get_checkpointer(self) -> RolloutCheckpointSaver:
        return self._checkpointer

    def get_summarization_compactor(self) -> AgentSummarizationCompactor:
        return self._summarization_compactor

    def get_resource_navigation(self) -> ResourceNavigation:
        return self._resource_navigation

    def get_usage_diagnostics(self) -> Callable[..., dict]:
        # Agent 装配可早于工作区启动，实际诊断时再取得当前收集区间的库。
        return lambda **query: self._provider_usage.store.diagnostics(**query)

    def get_text_mutations(self) -> WorkspaceTextMutationOwner:
        return self._text_mutations

    def get_file_sender(self) -> WorkspaceServerFileSender:
        return self._file_sender

    def get_terminal_resource_owner(self) -> TerminalResourceOwner:
        return self._terminal_resource_owner

    def get_browser_resource_owner(self) -> BrowserResourceOwner:
        return self._browser_resource_owner

    def get_session_context_query_service(self) -> SessionContextQueryService:
        return self._session_context_query_service

    def get_workspace_session_context_client(
        self,
    ) -> WorkspaceSessionContextClientProtocol:
        return self._workspace_session_context_client

    def set_session_communication_service(
        self,
        service: SessionCommunicationProtocol,
    ) -> None:
        self._session_communication_service = service

    def get_session_communication_service(self) -> SessionCommunicationProtocol:
        if self._session_communication_service is None:
            raise RuntimeError(
                "_AgentRuntimeDependencyProvider 未绑定 SessionCommunicationService"
            )
        return self._session_communication_service

    def get_gateway_channel_client(self) -> GatewayChannelClient:
        return self._gateway_channel_client

    def get_mcp_catalog_owner(self) -> McpCatalogOwner:
        return self._mcp_catalog_owner

    def get_mcp_connection_service(self) -> McpConnectionService:
        return self._mcp_connection_service

    def set_node_debug_service(self, node_debug_service: NodeDebugService) -> None:
        self._node_debug_service = node_debug_service

    def get_node_debug_service(self) -> NodeDebugService:
        if self._node_debug_service is None:
            raise RuntimeError(
                "_AgentRuntimeDependencyProvider 未绑定 NodeDebugService"
            )
        return self._node_debug_service

    def set_job_service(self, job_service: JobServiceProtocol) -> None:
        self._job_service = job_service

    def get_job_service(self) -> JobServiceProtocol:
        if self._job_service is None:
            raise RuntimeError("_AgentRuntimeDependencyProvider 未绑定 JobService")
        return self._job_service

    def set_runtime_source_dispatcher(self, dispatcher: RuntimeSourceDispatcher) -> None:
        self._runtime_source_dispatcher = dispatcher

    def get_runtime_source_dispatcher(self) -> RuntimeSourceDispatcher:
        if self._runtime_source_dispatcher is None:
            raise RuntimeError("_AgentRuntimeDependencyProvider 未绑定 RuntimeSourceDispatcher")
        return self._runtime_source_dispatcher

    def set_session_subagent_service(
        self,
        session_subagent_service: SessionSubagentProtocol,
    ) -> None:
        self._session_subagent_service = session_subagent_service

    def get_session_subagent_service(self) -> SessionSubagentProtocol:
        if self._session_subagent_service is None:
            raise RuntimeError("_AgentRuntimeDependencyProvider 未绑定 SessionSubagentService")
        return self._session_subagent_service

    def set_team_service(self, team_service: TeamCoordinationProtocol | None) -> None:
        self._team_service = team_service

    def get_team_service(self) -> TeamCoordinationProtocol | None:
        return self._team_service

    def set_agent_memory_service(self, service: AgentMemoryService) -> None:
        self._agent_memory_service = service
        self.register_tool_contribution(MEMORY_TOOL_SPECS)

    def get_agent_memory_service(self) -> AgentMemoryService | None:
        return self._agent_memory_service

    def set_session_turn_history_service(self, service: SessionTurnHistoryService) -> None:
        self._session_turn_history_service = service

    def get_session_turn_history_service(self) -> SessionTurnHistoryService | None:
        return self._session_turn_history_service

    def register_tool_contribution(
        self, specs: tuple[ParsedCustomToolSpec, ...], available: Callable[[], bool] = lambda: True,
        *, workspace_instance_id: str | None = None,
    ) -> Callable[[], None]:
        registration = object()
        if workspace_instance_id is not None:
            identity = f"{WORKSPACE_TOOL_REGISTRATION_PREFIX}{workspace_instance_id}"
            specs = tuple(replace(spec, workspace_registration=identity) for spec in specs)
        self._tool_contributions[registration] = (specs, available)

        def release() -> None:
            self._tool_contributions.pop(registration, None)

        return release

    def get_contribution_tool_specs(self) -> tuple[ParsedCustomToolSpec, ...]:
        return tuple(spec for specs, available in self._tool_contributions.values() if available() for spec in specs)


@dataclass(slots=True)
class AppContainer:
    workspace_id: str
    workspace_root: Path
    session_catalog: SessionCatalogComponents
    config_service: ConfigService
    plugin_hooks: WorkspacePluginHooks
    workspace_source_owner: WorkspaceSourceOwner
    agent_service: AgentService
    artifact_service: ArtifactService
    job_service: JobServiceProtocol
    message_service: MessageService
    user_question_service: UserQuestionService
    thread_notice_service: ThreadNoticeService
    attachment_blob_store: AttachmentBlobStore
    external_resource_leases: ExternalResourceLeaseLedger
    runtime_service: WorkspaceRuntimeLifecycleService
    goal_service: SessionGoalService
    session_stop_service: SessionStopService
    session_skill_untrack_service: SessionSkillUntrackService
    session_context_fork_service: SessionContextForkService
    session_turn_replay_service: SessionTurnReplayService
    session_turn_history_service: SessionTurnHistoryService
    session_information_service: SessionInformationService
    session_context_query_service: SessionContextQueryService
    workspace_session_context_transport: GatewaySessionContextClient
    session_resource_service: SessionResourceService
    terminal_resource_owner: TerminalResourceOwner
    terminal_plugin_client: TerminalPluginClient
    browser_resource_owner: BrowserResourceOwner
    browser_plugin_client: BrowserPluginClient
    context_compaction_service: ContextCompactionService
    compaction_policy_catalog_service: CompactionPolicyCatalogService
    summarization_compactor: AgentSummarizationCompactor
    derived_execution_service: DerivedExecutionService
    session_title_service: SessionTitleService
    session_service: SessionService
    thread_deletion: ThreadDeletionService
    session_orchestrator: SessionMessageOrchestrator
    voice_calls: VoiceCalls
    session_communication_service: SessionCommunicationService
    runtime_source_dispatcher: RuntimeSourceDispatcher
    persistent_task_runtime: PersistentTaskRuntime
    persistent_task_service: PersistentTaskService
    thread_initial_execution_service: ThreadInitialExecutionService
    delegated_result_delivery: DelegatedResultDelivery
    terminal_completion_notification_service: TerminalCompletionNotificationService
    session_catalog_service: SessionCatalogService
    workspace_search_service: WorkspaceSearchService
    session_subagent_service: SessionSubagentService
    team_lifecycle: WorkspaceTeamLifecycle
    workspace_config_committed: asyncio.Event
    settle_previous_team_disable: Callable[[], Awaitable[None]] | None
    llm_request_log_reader: LLMRequestLogReader
    html_snapshot_store: HtmlSnapshotStore
    agent_tool_settings_service: AgentToolSettingsService
    tool_test_service: ToolTestService
    tool_selection_store: ToolSelectionStore
    workspace_service: WorkspaceService
    resource_platform: ResourcePlatform
    resource_navigation: ResourceNavigation
    text_mutations: WorkspaceTextMutationOwner
    workspace_file_watch_service: WorkspaceFileWatchService
    workspace_file_resource_registry: WorkspaceFileResourceRegistry
    file_tree_shortcut_store: FileTreeShortcutStore
    agent_execution_service: AgentExecutionService
    node_debug_service: NodeDebugService
    job_event_bus: JobEventBusProtocol
    thread_residency_tracker: ThreadResidencyTracker
    workspace_residency: WorkspaceRuntimeResidency
    thread_recovery: ThreadRecovery
    background_task_registry: BackgroundTaskRegistry
    background_mailbox: BackgroundMailbox
    trace_event_store: TraceEventStore
    trace_event_recorder: TraceEventRecorder
    rollout_checkpoint_runtime: RolloutCheckpointRuntime
    checkpointer: RolloutCheckpointSaver
    mcp_catalog_owner: McpCatalogOwner
    mcp_connection_service: McpConnectionService
    execution_queue_service: ExecutionQueueService
    workspace_activity_service: WorkspaceActivityService
    provider_usage: ProviderUsage
    message_stream_store: MessageStreamStore
    memory_store: AgentMemoryStore
    agent_memory_service: AgentMemoryService

    async def start_thread_recovery(self, scope: LifetimeScope) -> None:
        """在依赖装配处绑定各 owner 的未结证据与对应动作。"""
        resolver = self.session_service.path_resolver

        def threads(session_id: str) -> tuple[str, ...]:
            with resolver.control_access.open(session_id, read_only=True) as control:
                self.session_communication_service.observations.cover_expiry(session_id, control)
                enrolled = (str(control.get_main_thread()["thread_id"]),
                            *(row.thread_id for row in control.list_child_thread_rows()),
                            *(row.child_thread_id for row in control.list_pending_thread_creations()))
            return (*enrolled, *self.thread_deletion.pending_roots(session_id))

        async def prepare_session(session_id: str, thread_id: str) -> None:
            await self.session_service.recover_context_controls(session_id, thread_id)
            await self.session_service.recover_thread_archive(session_id, thread_id)

        async def prepare_execution(session_id: str, thread_id: str) -> None:
            recovered = await self.checkpointer.recover_internal_interrupts(session_id, thread_id)
            recovered += await self.runtime_service.reconcile_stale_executions(session_id, thread_id)
            if recovered:
                self.persistent_task_runtime.notify_recovered_terminal(session_id, thread_id)

        steps = RecoverySteps(
            fork=RecoveryStep(self.session_context_fork_service.has_pending_work, self.session_context_fork_service.recover_thread),
            memory=RecoveryStep(self.agent_memory_service.has_pending_work, self.agent_memory_service.recover_history_rewrite),
            session=RecoveryStep(self.session_service.has_pending_work, prepare_session),
            execution=RecoveryStep(self.checkpointer.thread_has_pending_execution_work, prepare_execution),
            background=RecoveryStep(self.background_task_registry.has_pending_work,
                         partial(self.background_mailbox.recover_thread, reader=self.checkpointer),
                         self.background_task_registry.recover_thread),
            initial=RecoveryStep(self.thread_initial_execution_service.has_pending_work,
                         resume=self.thread_initial_execution_service.recover_thread),
            communication=RecoveryStep(self.session_communication_service.has_pending_work,
                         resume=self.session_communication_service.recover_thread),
            source=RecoveryStep(self.runtime_source_dispatcher.has_pending_work,
                         resume=self.runtime_source_dispatcher.recover_thread),
        )
        steps.validate()

        def pending_sync(session_id: str, thread_id: str) -> bool | None:
            deletion = self.thread_deletion.recovery_state(session_id, thread_id)
            if deletion is not None:
                return deletion == "deleting"
            return True if any(step.pending(session_id, thread_id) for step in steps) else None

        async def pending(session_id: str, thread_id: str) -> bool:
            # 同步复核逐项归还只读连接，复用同一控制库，不跨 await 保持读事务。
            async with resolver.control_access.execution_connections(session_id):
                decision = await run_sync_shielded(pending_sync, session_id, thread_id)
            if decision is not None:
                return decision
            return await self.message_stream_store.has_unfinished_streams(session_id, thread_id)

        async def prepare(session_id: str, thread_id: str) -> None:
            deletion = await run_sync_shielded(self.thread_deletion.recovery_state, session_id, thread_id)
            if deletion is not None:
                if deletion == "deleting":
                    await self.thread_deletion.recover_thread(session_id, thread_id)
                return
            for step in steps:
                if step.prepare is not None:
                    outcome = await step.prepare(session_id, thread_id)
                    if step is steps.fork and outcome is False:
                        return

        async def resume(session_id: str, thread_id: str) -> None:
            if await run_sync_shielded(self.thread_deletion.recovery_state, session_id, thread_id):
                return
            for step in steps:
                if not self.job_service.accepting_jobs:
                    return
                if step.resume is not None:
                    await step.resume(session_id, thread_id)
            await self.job_service.start_restored_executions(session_id, thread_id)

        await self.thread_recovery.start(
            scope, pending=pending, prepare=prepare, resume=resume,
            page=lambda after: resolver.catalog_store.maintenance_node_range(after=after, limit=32),
            threads=threads, admission_open=lambda: self.job_service.accepting_jobs,
        )

    @property
    def team_plugin(self) -> WorkspaceTeamProtocol | None:
        return self.team_lifecycle.instance

    @property
    def team_service(self) -> TeamCoordinationProtocol | None:
        plugin = self.team_lifecycle.ready
        return plugin.service if plugin is not None else None

    def team_plugin_status(self) -> tuple[PluginState, str | None]:
        if not self.workspace_config_committed.is_set():
            return "starting", None
        return self.team_lifecycle.status()

class WorkspaceContainerRegistry:
    """缓存按 workspace_id 装配的完整后端服务图。"""

    def __init__(
        self,
        *,
        mounted_workspaces: MountedWorkspaceRegistry,
        project_root: str | Path | None = None,
        clock_ports: RuntimeClockPorts = DEFAULT_RUNTIME_CLOCK_PORTS,
        backend_id: str | None = None,
    ) -> None:
        self._mounted_workspaces = mounted_workspaces
        self._project_root = project_root
        self._clock_ports = clock_ports
        self._containers: dict[str, AppContainer] = {}
        self.program_pool = ProgramPool()
        self._personal_memory = PersonalSources(MemoryEvent)
        self._user_instructions = PersonalSources(InstructionEvent)
        self._catalog_components: dict[str, SessionCatalogComponents] = {}
        self._pending_catalog_closes: set[str] = set()
        self._closed = False
        self._lock = RLock()

    @property
    def mounted_workspaces(self) -> MountedWorkspaceRegistry:
        return self._mounted_workspaces

    @property
    def workspace_ids(self) -> tuple[str, ...]:
        return self._mounted_workspaces.workspace_ids

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("WorkspaceContainerRegistry 已关闭，禁止重新装配")

    def get_catalog_components(
        self, sessions_root: Path, workspace_id: str
    ) -> SessionCatalogComponents:
        # 关闭线程可能正在原生I/O中持锁；已关闭准入不能再阻塞请求事件循环。
        self._require_open()
        with self._lock:
            self._require_open()
            mount = self._mounted_workspaces.resolve(workspace_id)
            expected_root = mount.workspace_root / ".bkyd" / "sessions"
            if sessions_root != expected_root:
                raise RuntimeError(
                    "Session catalog 根目录与已挂载工作区不一致: "
                    f"workspace_id={workspace_id}, requested={sessions_root}, "
                    f"mounted={expected_root}"
                )
            if workspace_id in self._pending_catalog_closes:
                self._close_catalog_components(workspace_id)
            components = self._catalog_components.get(workspace_id)
            if components is None:
                components = build_session_catalog_components(sessions_root, workspace_id)
                self._catalog_components[workspace_id] = components
            return components.get_catalog_components(sessions_root, workspace_id)

    def get(self, workspace_id: str) -> AppContainer:
        self._require_open()
        existing = self._containers.get(workspace_id)
        if existing is not None and workspace_id not in self._pending_catalog_closes:
            return existing
        # 陈旧目标直接拒绝，不等待另一个工作区持锁装配；锁内仍复核实际挂载。
        self._mounted_workspaces.resolve(workspace_id)
        with self._lock:
            self._require_open()
            mount = self._mounted_workspaces.resolve(workspace_id)
            if mount.workspace_id in self._pending_catalog_closes:
                self._close_catalog_components(mount.workspace_id)
            container = self._containers.get(mount.workspace_id)
            if container is None:
                try:
                    with catalog_provider_scope(self):
                        container = build_app_container(
                            project_root=self._project_root,
                            workspace_root=mount.workspace_root,
                            startup_mount=mount,
                            clock_ports=self._clock_ports,
                            program_pool=self.program_pool,
                            personal_memory=self._personal_memory,
                            user_instructions=self._user_instructions,
                        )
                    components = self.get_catalog_components(
                        mount.workspace_root / ".bkyd" / "sessions", mount.workspace_id
                    )
                    if (
                        container.workspace_id != mount.workspace_id
                        or container.session_catalog is not components
                    ):
                        raise RuntimeError(
                            "服务图未使用已挂载工作区唯一 catalog owner: "
                            f"mounted={mount.workspace_id}, container={container.workspace_id}"
                        )
                    self._containers[mount.workspace_id] = container
                except BaseException as error:
                    if mount.workspace_id in self._catalog_components:
                        # 原owner关闭成功前保留句柄，任何重建入口都先完成原关闭。
                        self._pending_catalog_closes.add(mount.workspace_id)
                        try:
                            self._close_catalog_components(mount.workspace_id)
                        except Exception as close_error:  # noqa: BLE001 - 装配和释放的异常都交给调用方
                            raise BaseExceptionGroup(
                                "工作区服务图装配失败且 catalog 关闭失败",
                                [error, close_error],
                            ) from None
                    raise
            return container

    def values(self) -> tuple[AppContainer, ...]:
        return tuple(self.get(workspace_id) for workspace_id in self.workspace_ids)

    def _close_catalog_components(self, workspace_id: str) -> None:
        self._catalog_components[workspace_id].close()
        del self._catalog_components[workspace_id]
        self._containers.pop(workspace_id, None)
        self._pending_catalog_closes.discard(workspace_id)

    def close_workspace(self, workspace_id: str) -> None:
        """调用方已关闭该成员准入并等写入者退出。"""
        with self._lock:
            if workspace_id in self._catalog_components:
                self._pending_catalog_closes.add(workspace_id)
                self._close_catalog_components(workspace_id)

    def close_admission(self) -> None:
        """线程排队或原生关闭持锁前撤销装配准入；锁内仍须复核。"""
        self._closed = True

    def close(self) -> None:
        """所有writer排空后关闭catalog；失败保留原组件供同入口重试。"""
        self.close_admission()
        with self._lock:
            errors: list[Exception] = []
            for workspace_id in tuple(self._catalog_components):
                try:
                    self._close_catalog_components(workspace_id)
                except Exception as error:  # noqa: BLE001 - 其余工作区仍需关闭，最后一并抛出
                    errors.append(error)
            if errors:
                raise ExceptionGroup("工作区 catalog owner 关闭失败", errors)
            self._containers.clear()

    def __enter__(self) -> Self:
        self._require_open()
        with self._lock:
            self._require_open()
        return self

    def __exit__(
        self,
        _type: type[BaseException] | None,
        error: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        try:
            self.close()
        except Exception as close_error:
            if error is not None:
                raise BaseExceptionGroup(
                    "工作区生命周期失败且 catalog 关闭失败", [error, close_error]
                ) from None
            raise


def _build_app_container(
    *,
    program_pool: ProgramPool,
    personal_memory: PersonalSources[MemoryView],
    user_instructions: PersonalSources[InstructionView],
    project_root: str | Path | None = None,
    workspace_root: str | Path | None = None,
    startup_mount: MountedWorkspace | None = None,
    clock_ports: RuntimeClockPorts = DEFAULT_RUNTIME_CLOCK_PORTS,
    construction: ExitStack,
) -> AppContainer:
    resolved_project_root = get_project_root(project_root)
    if workspace_root is None:
        raise ValueError("build_app_container 必须接收显式 workspace_root")
    resolved_workspace_root = Path(workspace_root).expanduser().resolve(strict=True)
    resolved_backyard_root = resolved_workspace_root / ".bkyd"
    resolved_sessions_root = resolved_backyard_root / "sessions"
    workspace_source_owner = WorkspaceSourceOwner(
        path=get_user_config_root() / "workspace-source.sqlite",
    )
    workspace_id = load_or_create_workspace_id(resolved_workspace_root)
    provider_usage = ProviderUsage(resolved_workspace_root, workspace_id)
    workspace_activity_service = WorkspaceActivityService(
        workspace_root=resolved_workspace_root,
    )
    construction.callback(workspace_activity_service.close)
    session_catalog = get_session_catalog_components(
        resolved_sessions_root, workspace_id=workspace_id
    )
    session_path_resolver = session_catalog.resolver
    collaboration_maintenance = workspace_activity_service.store.collaboration_maintenance
    session_path_resolver.control_access.register_collaboration_maintenance = collaboration_maintenance.register
    session_creation_service = session_catalog.creation_service
    session_path_resolver.initialize()
    job_event_bus = JobEventBus()
    thread_residency_tracker = ThreadResidencyTracker(
        clock=clock_ports.residency, wall_clock=clock_ports.wall,
    )
    background_work_store = BackgroundWorkStore(sessions_dir=resolved_sessions_root)
    workspace_residency = WorkspaceRuntimeResidency(clock=clock_ports.residency)
    thread_residency_tracker.add_lease_listener(workspace_residency.thread_lease_changed)
    thread_recovery = ThreadRecovery(workspace_activity_service.store)
    background_mailbox = BackgroundMailbox(store=background_work_store, thread_recovery=thread_recovery)
    trace_event_store = TraceEventStore(
        sessions_dir=resolved_sessions_root, event_service=job_event_bus.event_channel_service,
    )
    trace_event_recorder = TraceEventRecorder(
        bus=job_event_bus,
        store=trace_event_store,
    )
    # resource.state producer：账本在 settle/reconcile 等语义上等于「owner 已核实
    # 资源终态」的转换点发布轻量状态；通知失败不回滚 durable 账本事实。
    external_resource_state_events = ResourceStateEventPublisher(
        event_service=job_event_bus.event_channel_service,
        owner_domain="external_resource_leases",
    )
    external_resource_leases = ExternalResourceLeaseLedger(
        state_path=resolved_backyard_root / "resources.sqlite",
        state_events=external_resource_state_events,
    )
    def native_directories() -> GatewayNativeDirectoryClient:
        return GatewayNativeDirectoryClient(
            workspace_id=workspace_id,
            connection=GatewayTransportConnection(
                gateway_url=os.environ.get("BACKYARD_GATEWAY_URL"), config_service=config_service,
            ),
            local_token_supplier=get_gateway_local_token,
        )

    def resolve_instruction_file(uri: str) -> tuple[Path, str]:
        return WorkspaceFilePaths(
            workspace=resolved_workspace_root, workspace_id=workspace_id,
            bindings=native_directories(),
        ).resolve(uri, allow_empty=False, reject_symlink=True)

    config_service = ConfigService(
        provider_usage=provider_usage,
        workspace_root=resolved_workspace_root,
        workspace_state_store=workspace_activity_service.store,
        source_owner=workspace_source_owner,
        source_owner_workspace_id=workspace_id,
        event_channel_service=job_event_bus.event_channel_service,
        startup_mount=startup_mount,
        instruction_file_resolver=resolve_instruction_file,
    )
    config_service.prepare_installed_defaults()
    message_stream_store = MessageStreamStore(
        settings_receipt=partial(recover_settings_receipt, config_service),
        thread_recovery=thread_recovery,
        path_resolver=session_path_resolver,
        workspace_id=workspace_id,
    )
    plugin_hooks = WorkspacePluginHooks(
        workspace_id, resolved_workspace_root, config_service, workspace_residency.use_resource,
    )
    session_creation_service.on_main_thread_created = partial(plugin_hooks.notify, "thread.created", source="main")
    bindings = workspace_plugin_bindings_for_root(
        config_service.get_snapshot().to_dict(), workspace_root=resolved_workspace_root,
    )
    team_binding = workspace_host_binding_for(bindings)
    team_lifecycle = WorkspaceTeamLifecycle(team_binding, config_service.publication_lock)
    workspace_config_committed = asyncio.Event()
    if startup_mount is None or startup_mount.config_candidate_ref is None:
        workspace_config_committed.set()
    else:
        config_service.set_restart_commit_listener(workspace_config_committed.set)
    previous_team_binding = None
    if not workspace_config_committed.is_set():
        active = workspace_activity_service.store.get_active_config_snapshot("workspace")
        if active is not None:
            previous_team_binding = workspace_host_binding_for(workspace_plugin_bindings_for_root(
                active.payload, workspace_root=resolved_workspace_root,
            ))
    attachment_blob_store = AttachmentBlobStore(
        resolved_workspace_root, path_resolver=session_path_resolver, leases=external_resource_leases, clock=clock_ports.wall,
    )
    construction.callback(attachment_blob_store.close)
    workspace_service = WorkspaceService(
        config_service=config_service,
        workspace_root=resolved_workspace_root,
        attachments=attachment_blob_store,
        attachment_uploads=attachment_blob_store,
        native_directories=native_directories(),
    )
    attachment_blob_store.bind_file_operations(workspace_service.file_operations)
    construction.callback(workspace_service.close)
    workspace_session_context_transport = GatewaySessionContextClient(
        workspace_id=workspace_id,
        backend_generation=os.environ.get("BACKYARD_BACKEND_GENERATION"),
        gateway_url=os.environ.get("BACKYARD_GATEWAY_URL"),
        config_service=config_service,
        local_token_supplier=get_gateway_local_token,
    )
    config_service.bind_gateway_requests(workspace_session_context_transport.requests)
    config_service.bind_gateway_plugin_management_client(
        GatewayPluginManagementClient(workspace_session_context_transport.requests)
    )
    terminal_plugin_client = TerminalPluginClient(
        activity=workspace_residency,
        config_service=config_service,
        workspace_id=workspace_id,
    )
    browser_plugin_client = BrowserPluginClient(
        workspace_id=workspace_id, config_service=config_service, activity=workspace_residency,
    )
    workspace_session_context_client = GatewayContextQueryService(
        transport=workspace_session_context_transport,
        resource_search=workspace_session_context_transport.resource_search,
    )
    communication_transport = GatewayCommunicationClient(workspace_session_context_transport.requests)

    artifact_outputs = ToolOutputStore(workspace_root=resolved_workspace_root)
    memory_store = AgentMemoryStore.workspace(resolved_workspace_root, workspace_id)
    construction.callback(memory_store.close)
    gateway_connection = workspace_session_context_transport.requests.connection

    def read_user_instructions() -> UserInstructions | None:
        gateway_id = get_current_gateway_id()
        return user_instructions.current(gateway_id, gateway_connection) if gateway_id else None

    def read_memory_view() -> CombinedMemoryView:
        project = memory_store.published_view
        gateway_id = get_current_gateway_id()
        if gateway_id is None and not project.entries:
            return EMPTY_MEMORY_VIEW
        target = MemoryTarget(gateway_id=gateway_id or require_current_gateway_id("项目记忆"), workspace_id=workspace_id)
        personal = personal_memory.current(target.gateway_id, gateway_connection)
        if personal is None:
            return combine_memory_views(project, target, None, None)
        view, origin = personal
        source = MemoryTarget(gateway_id=origin.gateway_id, connection_id=origin.connection_id)
        return combine_memory_views(project, target, view, source, store=memory_store)

    rollout_checkpoint_runtime = RolloutCheckpointRuntime(
        sessions_dir=resolved_sessions_root,
        attachment_store=attachment_blob_store,
        tool_outputs=artifact_outputs,
        # 停用贡献后仍按空快照撤回此前已采用的来源。没有既有采用记录时不会登记空来源。
        frozen_context_sources=TEAM_CONTEXT_SOURCES,
        read_memory_view=read_memory_view,
        read_user_instructions=read_user_instructions,
    )
    construction.callback(rollout_checkpoint_runtime.close)
    checkpointer = rollout_checkpoint_runtime.saver
    executions = rollout_checkpoint_runtime.storage.executions
    executions.on_input_accepted = lambda sid, tid, op, source: plugin_hooks.notify(
        "input.accepted", sid, tid, op, source=source)
    executions.on_turn_finished = lambda sid, tid, op, status: plugin_hooks.notify(
        "turn.finished", sid, tid, op, status=status)
    attachment_blob_store.bind_message_reader(checkpointer)
    resource_activation_body = ResourceActivationBodyStore(
        checkpointer._storage, checkpointer._detail_store,
    )

    mcp_catalog_owner = McpCatalogOwner(
        bindings_changed=workspace_residency.bindings_changed,
        wait_for_bindings=workspace_residency.wait_for_bindings,
        raw_config=config_service.get_mcp_config(),
        plugin_bindings=workspace_plugin_bindings_for_root(
            config_service.get_snapshot().to_dict(), workspace_root=resolved_workspace_root,
        ),
        workspace_root=resolved_workspace_root,
        event_service=job_event_bus.event_channel_service,
        leases=external_resource_leases,
        publication_lock=config_service.publication_lock,
        config_service=config_service,
    )
    config_service.set_mcp_cleanup_provider(mcp_catalog_owner.cleanup_diagnostics)
    tool_selection_store = ToolSelectionStore(backyard_root=resolved_backyard_root)
    mcp_connection_service = McpConnectionService(
        selection=tool_selection_store,
        owner=mcp_catalog_owner, store=workspace_activity_service.store, workspace_id=workspace_id,
    )
    async def composer_skill_catalog() -> PublishedSkillCatalog:
        gateway_id = get_current_gateway_id()
        gateway_sources = resource_platform.gateway_skill_sources
        if gateway_id is not None and gateway_sources is not None:
            await gateway_sources.ensure_bound(gateway_id)
        return await run_sync_shielded(
            build_workspace_skill_catalog,
            resolved_workspace_root, project_root=resolved_project_root,
            registry=ResourceRegistry(), file_registry=resource_platform.file_registry,
            gateway_id=gateway_id,
            gateway_sources=gateway_sources if gateway_id is not None else None,
            configured_sources=resource_platform.configured_skill_sources,
            bundled_skill_groups=config_service.get_bundled_skill_groups(),
            include_agents_md=False,
        )

    message_service = MessageService(
        main_thread_resolver=session_path_resolver.main_thread_id,
        checkpointer=checkpointer,
        attachment_store=attachment_blob_store,
        canonical_item_reader=checkpointer.read_canonical_items,
        workspace_root=resolved_workspace_root,
        skill_catalog=composer_skill_catalog,
    )
    session_service = SessionService(
        thread_recovery=thread_recovery,
        config_service=config_service,
        trace_event_store=trace_event_store,
        workspace_id=workspace_service.workspace_id,
        path_resolver=session_path_resolver,
        creation_service=session_creation_service,
    )
    file_tree_shortcut_store = FileTreeShortcutStore(
        workspace_root=resolved_workspace_root,
        path_resolver=session_path_resolver,
        file_paths=workspace_service.file_paths,
    )
    session_service.register_change_listener(
        file_tree_shortcut_store.handle_session_change
    )
    persistent_task_store = PersistentTaskStore(
        workspace_activity_service.store, workspace_id=workspace_id, paths=session_path_resolver,
    )
    goal_service = SessionGoalService(
        store=persistent_task_store,
        session_service=session_service,
        job_event_bus=job_event_bus,
    )
    session_context_query_service = SessionContextQueryService(
        message_source=message_service,
        session_lookup=session_service,
        assembly_source=checkpointer,
        workspace_id=workspace_id,
    )
    thread_creation_factory = OwnerThreadCreationFactory(
        on_thread_created=partial(plugin_hooks.notify, "thread.created", source="child"),
        sessions_root=resolved_sessions_root,
        workspace_id=workspace_id,
        path_resolver=session_path_resolver
        if isinstance(session_path_resolver, SessionCatalogPathResolver)
        else None,
    )
    mcp_connection_wait_handler = McpConnectionWaitHandler(
        connections=mcp_connection_service, saver=checkpointer, events=job_event_bus,
        config=config_service, selection=tool_selection_store, sessions=session_service,
    )
    async def authorize_task_evaluation(owner: PersistentTaskEvaluationOwner, session_id: str, thread_id: str) -> None:
        history = await run_sync_shielded(persistent_task_store.authorize_evaluation, owner, session_id, thread_id)
        if history is not None:
            await workspace_session_context_transport.validate_history_evidence_boundary(*history)

    llm_request_log_reader = LLMRequestLogReader(
        resolved_sessions_root, path_resolver=session_path_resolver,
        limits=config_service.get_llm_request_log_limits,
    )
    model_logs = LLMLoggingMiddleware(llm_request_log_reader)
    derived_handler = DerivedExecutionHandler(
        model_logs=model_logs,
        saver=checkpointer, config=config_service, trace_sink=trace_event_store,
        workspace_id=workspace_id, workspace_root=resolved_workspace_root, session_catalog=session_catalog,
        authorize_evaluation=authorize_task_evaluation,
        adopt_title=lambda *args: session_title_service.adopt_result(*args),
        activation=ResourceActivationCoordinator(
            registry=ResourceRegistry(), saver=checkpointer, body_store=resource_activation_body,
        ),
        registry=lambda: background_task_registry,
        tool_settings=lambda: agent_tool_settings_service,
        tool_runtime=lambda frozen: build_derived_tools(
            frozen, plugin_hooks=plugin_hooks, workspace_root=resolved_workspace_root, resource_navigation=resource_navigation,
            text_mutations=text_mutations, artifact_reader=read_artifact, output_store=artifact_outputs,
        ),
    )
    idle_compaction = ThreadIdleCompaction(
        workspace_activity_service.store, config_service, wall=clock_ports.wall, monotonic=clock_ports.residency,
        selection=session_path_resolver.thread_selection,
        cancel_generation=lambda session_id, task_id: background_task_registry.cancel_derived_soon(session_id, task_id),
    )
    session_service.bind_idle_compaction(idle_compaction)
    compaction_handler = CompactionTaskHandler(
        plugin_hooks=plugin_hooks,
        model_logs=model_logs,
        saver=checkpointer, config=config_service, trace_sink=trace_event_store,
        workspace_id=workspace_id, workspace_root=resolved_workspace_root, session_catalog=session_catalog,
        activation=ResourceActivationCoordinator(
            registry=ResourceRegistry(), saver=checkpointer, body_store=resource_activation_body,
        ), registry=lambda: background_task_registry,
        generation_completed=lambda handle: summarization_compactor.settle_generation(handle),
        summary_dispatch=lambda handle, endpoint: summarization_compactor.observe_summary_dispatch(handle, endpoint),
        observe_output=lambda handle, observation: summarization_compactor.observe_summary_output(handle, observation),
        authorize_idle=idle_compaction.authorize_generation,
    )
    background_task_registry = BackgroundTaskRegistry(
        thread_recovery=thread_recovery,
        store=background_work_store, residency_tracker=thread_residency_tracker,
        handlers=(SystemTimeEmitterHandler(), mcp_connection_wait_handler, derived_handler, compaction_handler),
        admission_guard=lambda session_id: job_service.assert_session_control_open(session_id),
        assert_new_work=session_service.assert_new_work,
    )
    from app.services.infrastructure.compaction_policy.service import (
        CompactionPolicyOwner,
    )

    compaction_policy_owner = CompactionPolicyOwner(
        resolved_workspace_root,
        trusted_sources=config_service.get_compaction_trusted_catalog_sources(),
    )
    summarization_compactor = AgentSummarizationCompactor(
        config_service=config_service, saver=checkpointer, registry=background_task_registry, sessions=session_service,
        policy_owner=compaction_policy_owner, idle=idle_compaction,
    )
    compaction_policy_catalog_service = CompactionPolicyCatalogService(
        owner=compaction_policy_owner,
        config_service=config_service,
        workspace_activity_service=workspace_activity_service,
    )
    derived_execution_service = DerivedExecutionService(
        registry=background_task_registry, handler=derived_handler, store=background_work_store,
        saver=checkpointer, sessions=session_service, config=config_service,
        tool_settings=lambda: agent_tool_settings_service,
    )
    def read_artifact(uri: str, max_bytes: int) -> ResourceFileContent:
        artifact = parse_resource_uri(uri)
        if artifact.kind == "browser-captures":
            gateway_id = require_current_gateway_id("浏览器产物读取")
            return read_browser_capture(resolved_workspace_root, workspace_id, gateway_id, uri, max_bytes)
        if artifact.attachment_id is not None:
            session_id = artifact.tail_segments[0] if artifact.session_artifact_kind else None
            return attachment_blob_store.read(session_id, uri)
        if artifact.session_artifact_kind != "tool-results":
            raise ValueError("产物读取必须指向附件或工具结果")
        return artifact_outputs.read(artifact.tail_segments[0], uri, max_bytes)

    terminal_resource_owner = TerminalResourceOwner(
        working_directories=attachment_blob_store,
        file_paths=workspace_service.file_paths,
        sessions=session_service, threads=session_path_resolver,
        transport=terminal_plugin_client, leases=external_resource_leases,
        thread_release_fence=thread_residency_tracker.is_unloading_generation,
    )
    resource_platform = bootstrap_resource_platform(
        workspace_root=resolved_workspace_root,
        project_root=resolved_project_root,
        event_service=job_event_bus.event_channel_service,
        workspace_id=workspace_id,
        gateway_requests=workspace_session_context_transport.requests,
        file_paths=workspace_service.file_paths,
        artifact_reader=read_artifact, terminal_reader=terminal_resource_owner.read_output_snapshot,
        gateway_skill_updates=config_service.get_gateway_skill_update_policy(),
        workspace_proxy_routes=config_service.resolve_workspace_proxy_routes,
    )
    workspace_file_watch_service = resource_platform.file_watch_service
    workspace_file_resource_registry = resource_platform.file_registry
    resource_navigation = resource_platform.navigation
    if resource_navigation is None:
        raise RuntimeError("Workspace 资源导航未绑定显式身份")
    text_mutations = WorkspaceTextMutationOwner(paths=workspace_service.file_paths, gateway=GatewayTextMutation(
        workspace_id=workspace_id,
        requests=workspace_session_context_transport.requests,
    ))
    browser_resource_owner = BrowserResourceOwner(
        workspace_root=resolved_workspace_root, workspace_id=workspace_id,
        sessions=session_service, threads=session_path_resolver,
        transport=browser_plugin_client, leases=external_resource_leases,
        thread_release_fence=thread_residency_tracker.is_unloading_generation,
    )
    session_context_fork_service = SessionContextForkService(
        recovery=thread_recovery,
        session_service=session_service,
        checkpointer=checkpointer,
        thread_creation_factory=thread_creation_factory,
        goal_service=goal_service,
        transport=workspace_session_context_transport,
        persistent_tasks=lambda: persistent_task_service,
        offer_published_name=lambda *args: session_title_service.fork_published(*args),
        idle=idle_compaction,
    )
    user_question_service = UserQuestionService(sessions=session_service, store=checkpointer.user_questions,
        events=job_event_bus.event_channel_service, activity=workspace_activity_service)
    thread_notice_service = ThreadNoticeService(
        sessions=session_service, store=checkpointer.thread_notices, streams=message_stream_store,
        compaction_failure=summarization_compactor.notice_is_failed,
    )
    dependency_provider = _AgentRuntimeDependencyProvider(
        program_pool=program_pool,
        plugin_hooks=plugin_hooks,
        message_service=message_service,
        session_service=session_service,
        user_question_service=user_question_service,
        checkpointer=checkpointer,
        summarization_compactor=summarization_compactor,
        terminal_resource_owner=terminal_resource_owner,
        browser_resource_owner=browser_resource_owner,
        session_context_query_service=session_context_query_service,
        workspace_session_context_client=workspace_session_context_client,
        mcp_catalog_owner=mcp_catalog_owner,
        resource_navigation=resource_navigation,
        mcp_connection_service=mcp_connection_service,
        text_mutations=text_mutations,
        provider_usage=provider_usage,
        file_sender=workspace_service.file_operations.server_sender,
        gateway_channel_client=GatewayChannelClient(
            workspace_id=workspace_id, requests=workspace_session_context_transport.requests,
            observations=workspace_session_context_transport.observation_http_client,
        ),
    )
    # ThreadResidency：30 分钟 idle 卸载判定器（OpenSpec 2.8/8.8-A）。debug 服务把
    # 已核实的 claim 相位单向推送为 thread 的 idle blocker；tracker 评估时再通过
    # ResidencyBlockerSource 拉取磁盘 durable claim 兜底（重启恢复），不建第二套
    # dispose/LifetimeScope 抽象；tracker 直接持有真实 thread generation scope。
    thread_residency_tracker.add_unload_listener(summarization_compactor.release_thread)
    thread_residency_tracker.add_unload_listener(terminal_resource_owner.cleanup_resources_for_thread_unload)
    thread_residency_tracker.add_unload_listener(browser_resource_owner.cleanup_resources_for_thread_unload)
    rollout_storage = rollout_checkpoint_runtime.storage.storage
    thread_residency_tracker.add_acquire_listener(rollout_storage.bind_thread_runtime)
    thread_residency_tracker.add_unload_listener(rollout_storage.release_thread_runtime)
    thread_residency_tracker.add_acquire_listener(message_stream_store.bind_thread_runtime)
    thread_residency_tracker.add_unload_listener(message_stream_store.release_thread_runtime)
    thread_residency_tracker.add_acquire_listener(attachment_blob_store.bind_thread_runtime)

    async def release_attachment_runtime(session_id: str, thread_id: str, generation: int) -> None:
        await attachment_blob_store.release_runtime_binding(
            session_id, thread_id, thread_residency_tracker.runtime_binding_token(generation), messages=checkpointer,
        )

    thread_residency_tracker.add_unload_listener(release_attachment_runtime)
    node_debug_service = NodeDebugService(
        workspace_root=resolved_workspace_root,
        workspace_id=workspace_id,
        file_paths=workspace_service.file_paths,
        config_service=config_service,
        session_store=NodeDebugSessionStore(
            session_path_resolver, workspace_debug_directory=resolved_backyard_root / "debug" / "node",
        ),
        session_admission=NodeDebugSessionAdmission(
            session_service=session_service,
            path_resolver=session_path_resolver,
        ),
        # 与 Agent 执行共用唯一 external_resource_leases 账本：调试进程以 typed
        # node_debug_process 身份登记跨 Turn 占用，不新建第二套 lease 管理。
        external_resource_leases=external_resource_leases,
        resource_activity=workspace_residency,
        state_events=ResourceStateEventPublisher(
            event_service=job_event_bus.event_channel_service,
            owner_domain="node_debug",
        ),
        residency_tracker=thread_residency_tracker,
    )
    # 重启恢复兜底：tracker 评估时向 debug owner 拉取 durable claim 的活跃 blocker。
    thread_residency_tracker.add_blocker_source(node_debug_service)
    dependency_provider.set_node_debug_service(node_debug_service)

    def prepare_thread_resources(session_id: str, thread_id: str, gateway_id: str | None, scope: LifetimeScope):
        def capture_team():
            plugin = team_lifecycle.ready
            if plugin is None:
                return ResourceRegistryCapture((), (), frozenset({TEAM_RESOURCE_KIND}))
            return plugin.resource_contribution(session_id, thread_id).capture()

        def authorize_team(bindings):
            plugin = team_lifecycle.ready
            if plugin is None:
                return frozenset()
            return plugin.resource_contribution(session_id, thread_id).authorize(bindings)

        registry = ResourceRegistry(
            publication_lock=config_service.publication_lock,
            capture_validator=mcp_catalog_owner.validate_resource_capture,
            declared_kinds=frozenset(source.source_kind for source in checkpointer.frozen_context_sources),
        )
        activation = ResourceActivationCoordinator(
            registry=registry, saver=checkpointer, body_store=resource_activation_body,
            contributions=(ResourceActivationContribution(capture_team, authorize_team),),
        )
        gateway_sources = resource_platform.gateway_skill_sources if gateway_id is not None else None
        configured_sources = resource_platform.configured_skill_sources
        skills = build_workspace_skill_catalog(
            resolved_workspace_root, registry=registry, file_registry=workspace_file_resource_registry,
            gateway_id=gateway_id, gateway_sources=gateway_sources, configured_sources=configured_sources,
            bundled_skill_groups=config_service.get_bundled_skill_groups(),
        )
        start_publication = partial(
            start_workspace_skill_catalog_publication, skills, registry=registry,
            file_registry=workspace_file_resource_registry, lifetime_scope=scope,
            gateway_sources=gateway_sources, configured_sources=configured_sources,
        )
        return registry, activation, skills, start_publication

    def bind_user_data(gateway_id: str) -> None:
        for sources in (personal_memory, user_instructions):
            sources.bind(gateway_id, gateway_connection, get_gateway_local_token, resource_platform.process_root_scope)

    agent_execution_service = AgentExecutionService(
        model_logs=model_logs,
        workspace_id=workspace_id,
        session_catalog=session_catalog,
        config_service=config_service,
        background_task_registry=background_task_registry,
        background_mailbox=background_mailbox,
        job_event_bus=job_event_bus,
        dependency_provider=dependency_provider,
        tool_selection_store=tool_selection_store,
        message_stream_store=message_stream_store,
        workspace_root=resolved_workspace_root,
        external_resource_leases=external_resource_leases,
        workspace_file_resource_registry=workspace_file_resource_registry,
        gateway_skill_sources=resource_platform.gateway_skill_sources,
        bind_user_data=bind_user_data,
        # 精确 thread 的真实 generation scope、lease 与 idle unload 共用同一 owner。
        residency_tracker=thread_residency_tracker,
        prepare_thread_resources=prepare_thread_resources,
        committed_item_observer=mcp_catalog_owner.execution_handles.acknowledge_tool_results,
        completion_obligation=lambda agent_id, metadata: (
            delegated_report_obligation(metadata, lambda: config_service.get_agent_behavior(agent_id))
            or session_reply_obligation(metadata)
        ),
        gateway_channel_client=dependency_provider.get_gateway_channel_client(),
    )
    session_catalog_service = SessionCatalogService(session_service=session_service)
    workspace_search_service = WorkspaceSearchService(workspace_id)
    register_context_search(workspace_search_service, session_context_query_service)
    register_file_search(workspace_search_service, resource_navigation)
    register_navigation_search(workspace_search_service, session_catalog_service, session_service)
    session_title_service = SessionTitleService(
        session_service=session_service,
        session_catalog_service=session_catalog_service,
        config=config_service, history=checkpointer._storage.storage, registry=background_task_registry,
        background_store=background_work_store, derived=derived_execution_service,
    )
    job_executor = JobExecutionService(
        agent_execution_service=agent_execution_service,
        job_event_bus=job_event_bus,
    )

    @contextmanager
    def queue_claim_admission(record: ExecutionQueueRecord):
        prerequisite = record.input.dispatch_prerequisite
        if record.phase != "queued" or prerequisite is None or prerequisite.owner != TEAM_LEDGER_SOURCE_ID:
            yield True
            return
        with config_service.publication_lock:
            yield workspace_config_committed.is_set() and team_lifecycle.ready is not None

    checkpointer.bind_queue_claim_admission(queue_claim_admission)
    execution_queue_service = ExecutionQueueService(
        sessions_dir=resolved_sessions_root, owner=checkpointer,
        input_reader=message_service.accepted_job_message,
        first_user_input=session_title_service.first_admitted,
    )
    async def dispatch_guard(job: PendingJob, record: ExecutionQueueRecord) -> str | None:
        prerequisite = record.input.dispatch_prerequisite
        if prerequisite is not None:
            if prerequisite.owner != TEAM_LEDGER_SOURCE_ID:
                raise RuntimeError(f"未登记的派发条件 owner: {prerequisite.owner}")
            plugin = team_lifecycle.ready
            if plugin is None:
                return None
            return await plugin.service.wakeup_dispatch_reason(
                job.session_id, job.thread_id, revision=prerequisite.operation_sequence,
                job_id=job.job_id, turn_id=record.cursor.admission.turn_id,
            )
        if record.input.background:
            return await run_sync_shielded(pending_task_dispatch_reason, job, store=persistent_task_store)
        if record.task_trigger == "persistent_task" and (run_id := job.message_metadata.get("task_run_id")) is not None:
            task_id = job.message_metadata.get("task_id")
            if not isinstance(run_id, str) or not isinstance(task_id, str):
                raise RuntimeError("任务派发缺少原 Run 身份")
            if not await run_sync_shielded(persistent_task_store.can_adopt_input, task_id, run_id):
                return "持久任务已变化或停止，取消尚未采用的输入"
        return None

    def dispatch_waiting_reason(record: ExecutionQueueRecord | ComposerPendingRecord) -> str | None:
        if isinstance(record, ComposerPendingRecord):
            source = record.projection_input.required_source_revision if record.projection_input is not None else None
            if source is None or source[1] != TEAM_LEDGER_SOURCE_ID:
                return None
            if (workspace_config_committed.is_set() and team_lifecycle.binding is not None
                    and not team_lifecycle.binding.enabled):
                # 原队列可确认该团队结果已失去资格，并继续普通用户输入。
                return None
        else:
            prerequisite = record.input.dispatch_prerequisite
            if record.phase != "queued" or prerequisite is None or prerequisite.owner != TEAM_LEDGER_SOURCE_ID:
                return None
        if team_lifecycle.ready is None:
            return "等待团队插件就绪"
        return None

    job_service = JobService(
        thread_recovery=thread_recovery,
        on_interrupt_accepted=partial(plugin_hooks.notify, "interrupt.accepted"),
        job_event_bus=job_event_bus,
        job_executor=job_executor,
        execution_queue_service=execution_queue_service,
        session_lifecycle_guard=session_service.assert_session_active,
        new_execution_guard=session_service.assert_new_work,
        queue_write_admission=session_service.session_write_admission,
        job_idle_timeout_seconds=config_service.get_agent_run_timeout_seconds(),
        job_idle_timeout_seconds_provider=config_service.get_agent_run_timeout_seconds,
        terminal_status_writer=checkpointer,
        publish_interrupt_terminal=message_stream_store.publish_interrupt_terminal,
        input_owner=message_service,
        dispatch_guard=dispatch_guard,
        dispatch_waiting_reason=dispatch_waiting_reason,
        model_queue_wait=partial(queued_model_wait, config_service),
        prepare_composer=agent_execution_service.prepare_composer,
    )
    executions.on_composer_adopted = job_service.notify_execution_input_changed
    session_service.bind_job_service(job_service)
    session_catalog_service.bind_job_service(job_service)
    session_turn_history_service = SessionTurnHistoryService(
        recovery_failure=thread_recovery.failure,
        checkpointer=checkpointer,
        session_service=session_service,
        job_service=job_service,
        trace_event_store=trace_event_store,
        history_loading=lambda: config_service.get_active_snapshot().history_loading,
    )
    dependency_provider.set_session_turn_history_service(session_turn_history_service)
    register_history_search(workspace_search_service, session_catalog_service, session_service, session_turn_history_service)
    dependency_provider.set_job_service(job_service)

    def restore_wakeup(record: ExecutionQueueRecord) -> bool:
        prerequisite = record.input.dispatch_prerequisite
        if prerequisite is None or prerequisite.owner != TEAM_LEDGER_SOURCE_ID:
            return True
        binding = team_lifecycle.binding if workspace_config_committed.is_set() else previous_team_binding
        return binding is not None and binding.enabled

    runtime_source_dispatcher = RuntimeSourceDispatcher(
        saver=checkpointer, session_service=session_service, job_service=job_service, restore_wakeup=restore_wakeup,
    )
    mcp_connection_wait_handler.bind_dispatcher(runtime_source_dispatcher)

    def wake_model_for_steering(session_id: str, thread_id: str) -> None:
        admission = job_service.active_thread_execution_admission(session_id, thread_id)
        if admission is not None and (scope := agent_execution_service.execution_scope_registry.execution_scope(
            session_id, thread_id, admission.execution_id,
        )) is not None:
            scope.steering_input_available.set()

    session_orchestrator = SessionMessageOrchestrator(
        gateway_channel_client=dependency_provider.get_gateway_channel_client(),
        thread_recovery=thread_recovery,
        preparation_connections=checkpointer.preparation_connections,
        attachment_holder=attachment_blob_store.deletion_holder,
        message_service=message_service,
        session_service=session_service,
        job_service=job_service,
        wake_model_for_steering=wake_model_for_steering,
    )
    dependency_provider.set_runtime_source_dispatcher(runtime_source_dispatcher)
    async def require_memory_tool(tool_id: str, agent_id: str) -> None:
        tool = await agent_tool_settings_service.get(tool_id, agent_id)
        if not tool.execution_enabled:
            raise PermissionError("当前 Agent 的记忆写入权限已关闭")

    agent_memory_service = AgentMemoryService(
        thread_recovery=thread_recovery,
        store=memory_store, workspace_id=workspace_id, sessions=session_service,
        history=checkpointer, derived=derived_execution_service, require_tool=require_memory_tool,
        turn_history=session_turn_history_service, transport=workspace_session_context_transport,
        notify_history_changed=trace_event_store.notify_evidence_changed,
    )
    dependency_provider.set_agent_memory_service(agent_memory_service)
    persistent_task_runtime = PersistentTaskRuntime(
        store=persistent_task_store,
        derived=derived_execution_service,
        dispatcher=runtime_source_dispatcher, sessions=session_service,
        events=TaskObservation(job_event_bus.event_channel_service, workspace_id), clock=clock_ports.wall,
        workspace_root=resolved_workspace_root, saver=checkpointer, job_events=job_event_bus,
        goals=goal_service, jobs=job_service, messages=message_service, trace=trace_event_store,
        history_transport=workspace_session_context_transport, memory=agent_memory_service, mailbox=background_mailbox,
    )
    def publish_thread_settled(session_id: str, thread_id: str, job_id: str, turn_id: str | None) -> None:
        if message_stream_store.publish_thread_settled(session_id, thread_id, job_id, turn_id):
            workspace_activity_service.append(
                event_id=f"thread_reply:{job_id}", session_id=session_id, thread_id=thread_id,
                status="reply_ready", summary="新回复已完成", job_id=job_id,
            )

    job_service.bind_thread_settlement(
        wake_continuations=persistent_task_runtime.wake_continuation_check,
        publish=publish_thread_settled,
        composer_prediction_enabled=config_service.composer_predictions_enabled,
        publish_idle=idle_compaction.settled,
        enter_activity=idle_compaction.enter,
    )
    persistent_task_service = PersistentTaskService(runtime=persistent_task_runtime, sessions=session_service, history=checkpointer)
    dependency_provider.set_persistent_task_service(persistent_task_service)

    session_interrupt_service = SessionInterruptService(
        session_service=session_service,
        job_service=job_service,
        job_event_bus=job_event_bus,
        message_service=message_service,
        message_stream_store=message_stream_store,
        execution_scope_registry=agent_execution_service.execution_scope_registry,
    )
    def team_communication_availability() -> bool | None:
        if not workspace_config_committed.is_set():
            return None
        binding = team_lifecycle.binding
        if binding is None or not binding.enabled:
            return False
        return True if team_lifecycle.ready is not None else None

    session_communication_service = SessionCommunicationService(
        thread_recovery=thread_recovery, maintenance=collaboration_maintenance,
        sessions=session_service, saver=checkpointer, dispatcher=runtime_source_dispatcher,
        transport=communication_transport, query_service=session_context_query_service, persistent_tasks=persistent_task_store,
        jobs=job_service, team_availability=team_communication_availability,
        wait_clock=clock_ports.wait, deadline_timer=clock_ports.deadline_timer,
    )
    dependency_provider.set_session_communication_service(session_communication_service)
    checkpointer.bind_collaboration_adoption(session_communication_service.input_adoption)
    executions.on_collaboration_settled = session_communication_service.inputs_settled
    checkpointer.read_wait_result = session_communication_service.observations.read_wait_result
    job_service.bind_communication_withdrawal(session_communication_service.settle_composer_withdrawals)
    terminal_completion_notification_service = TerminalCompletionNotificationService(
        terminal_client=terminal_resource_owner,
        result_dispatcher=runtime_source_dispatcher,
        saver=checkpointer,
    )
    open_session_control = session_service.path_resolver.control_access.open
    delegated_result_delivery = DelegatedResultDelivery(
        recovery=thread_recovery,
        open_control=open_session_control, saver=checkpointer, dispatcher=runtime_source_dispatcher,
        communication=session_communication_service,
    )
    session_communication_service.bind_local_report_delivery(delegated_result_delivery.observe_report_delivery)
    thread_initial_execution_service = ThreadInitialExecutionService(
        factory=thread_creation_factory, sessions=session_service, saver=checkpointer,
        jobs=job_service, settle_terminal=delegated_result_delivery.deliver_intent,
        delegated_work_pending=delegated_result_delivery.delegated_work_pending,
        recovery=thread_recovery,
    )
    session_subagent_service = SessionSubagentService(
        workspace_id=workspace_id,
        thread_creation_factory=thread_creation_factory,
        jobs=job_service,
        initial_execution_binder=thread_initial_execution_service.binder,
        recover_thread=thread_initial_execution_service.recover_thread, recovery=thread_recovery,
        context_forks=session_context_fork_service,
        resolve_default_model_plan=config_service.get_workspace_default_model_plan_id,
        validate_model_plan=lambda agent_id, model_plan_id: validate_agent_model_plan(
            config_service, agent_id, model_plan_id,
        ),
    )
    dependency_provider.set_session_subagent_service(session_subagent_service)
    def background_result_is_current(
        session_id: str, thread_id: str, kind: str, source_id: str, agent_id: str, annotations: Mapping[str, object],
    ) -> bool | None:
        if kind in {"persistent_task", "runtime_state_changed"} and "task_run_id" in annotations:
            task_id, run_id = annotations.get("task_id"), annotations["task_run_id"]
            if not isinstance(task_id, str) or not isinstance(run_id, str):
                raise RuntimeError("待发任务输入缺少原任务或 Run 身份")
            return persistent_task_store.can_adopt_input(task_id, run_id)
        if kind == "mcp_connection_completed":
            return mcp_connection_wait_handler.result_is_current(
                background_work_store, session_id, thread_id, source_id, agent_id,
            )
        if kind == "team_task_update":
            binding = team_lifecycle.binding
            if not workspace_config_committed.is_set() or binding is None:
                return None
            if not binding.enabled:
                return False
            plugin = team_lifecycle.ready
            if plugin is None:
                return None
            return plugin.fanout.result_is_current(session_id, thread_id, source_id)
        return True

    @contextmanager
    def background_input_publication():
        with config_service.publication_lock, persistent_task_store.input_publication_lock:
            yield

    checkpointer.bind_background_result_guard(background_result_is_current, publication=background_input_publication)

    agent_service = AgentService(config_service=config_service)
    artifact_service = ArtifactService()
    runtime_service = WorkspaceRuntimeLifecycleService(
        thread_recovery=thread_recovery,
        workspace_id=workspace_service.workspace_id,
        job_service=job_service,
        background_task_registry=background_task_registry,
        trace_event_store=trace_event_store,
        message_stream_store=message_stream_store,
        terminal_status_writer=checkpointer,
        pending_tool_checkpoint_id=agent_execution_service.pending_tool_checkpoint_id,
        execution_queue_service=execution_queue_service,
    )
    session_skill_untrack_service = SessionSkillUntrackService(
        checkpointer=checkpointer,
        session_service=session_service,
    )

    async def drain_session_debug(session_id: str, thread_id: str | None, policy: SessionStopPolicy) -> None:
        if policy.debug == "stop":
            await node_debug_service.drain_session(session_id, thread_id=thread_id)

    session_resource_provider_registry = SessionResourceProviderRegistry(
        [
            BackgroundTaskResourceProvider(task_registry=background_task_registry),
            TerminalResourceProvider(terminal_owner=terminal_resource_owner),
            BrowserResourceProvider(browser_owner=browser_resource_owner),
        ],
        stop_participants=(drain_session_debug,),
    )
    session_resource_service = SessionResourceService(
        session_service=session_service,
        provider_registry=session_resource_provider_registry,
    )

    async def drain_session_collaboration(
        session_id: str, thread_id: str | None, archiving: bool, deleting: bool,
    ) -> None:
        if archiving:
            await session_communication_service.drain_for_archive(session_id, thread_id)
        elif deleting and thread_id is not None:
            await session_communication_service.drain_for_archive(session_id, thread_id, deleting=True)
        else:
            await session_communication_service.observations.drain_session(session_id)

    async def close_session_runtime(session_id: str, thread_id: str | None) -> None:
        await thread_residency_tracker.close(session_id=session_id, thread_id=thread_id)
        background_mailbox.close_session(session_id, thread_id=thread_id)

    stop_holders = (
        session_communication_service.deletion_holder,
        attachment_blob_store.deletion_holder, terminal_resource_owner.deletion_holder,
    )
    session_stop_service = SessionStopService(
        sessions=session_service, jobs=job_service, interrupt=session_interrupt_service,
        resources=session_resource_provider_registry,
        policy=config_service.get_session_stop_policy,
        drain_collaboration=drain_session_collaboration, pause_goal=goal_service.pause_for_stop,
        close_runtime=close_session_runtime, holders=stop_holders,
        advancement_changed=persistent_task_runtime.advancement_changed,
        pause_persistent_tasks=persistent_task_runtime.pause_for_stop,
        resume_execution=runtime_source_dispatcher.resume_execution,
        clear_idle=idle_compaction.clear,
    )
    session_service.bind_archive_stop(session_stop_service.stop_for_archive, checkpointer.forks.abort_prepared_child_fork)
    async def drain_thread_resources(session_id: str, thread_id: str) -> None:
        await agent_memory_service.retire_local_history(session_id, thread_id)
        trace_event_store.notify_evidence_changed(session_id)
        await session_stop_service.drain_thread_for_deletion(session_id, thread_id)
        await persistent_task_runtime.settle_deleted_thread(session_id, thread_id)
        await message_stream_store.drain_thread_reads(session_id, thread_id)
        async with session_service.message_stream_retirement_holder.lock_for(session_id):
            await message_stream_store.delete_thread(session_id, thread_id)
        await run_sync_shielded(llm_request_log_reader.delete_thread, session_id, thread_id)
        await checkpointer.delete_thread_history(session_id, thread_id)

    thread_deletion = ThreadDeletionService(
        session_service.path_resolver, open_session_control, drain_thread_resources,
        checkpointer.execution_queue_revision, session_catalog_service.operations.covering_delete_receipt,
        thread_recovery=thread_recovery,
    )
    def publish_team_service(service: TeamCoordinationProtocol) -> Callable[[], None]:
        dependency_provider.set_team_service(service)
        return partial(dependency_provider.set_team_service, None)

    def team_settlement(settle):
        return partial(
            settle, sessions=session_service, queue=execution_queue_service,
            jobs=job_service, saver=checkpointer, dispatcher=runtime_source_dispatcher,
        )

    def mount_team(entrypoint: Path, instance_id: str):
        entry = load_workspace_plugin(entrypoint)
        plugin = entry.mount(
            sessions=session_service, dispatcher=runtime_source_dispatcher,
            publication_lock=config_service.publication_lock, thread_factory=thread_creation_factory,
            saver=checkpointer, jobs=job_service, controls=session_stop_service,
            thread_deletion=thread_deletion, communication=session_communication_service,
            publish_tools=partial(dependency_provider.register_tool_contribution, workspace_instance_id=instance_id),
            publish_service=publish_team_service,
        )
        return plugin, team_settlement(entry.settle_disabled)

    async def settle_disabled_team(binding: PluginBinding) -> None:
        try:
            entrypoint = await run_sync_shielded(verified_workspace_plugin_entrypoint, binding)
            settle = load_workspace_plugin(entrypoint).settle_disabled
        except (OSError, ValueError, RuntimeError, ImportError, AttributeError):
            # 原账本和队列均无待结算项时，停止无需加载失效制品。
            after = ""
            while page := await run_sync_shielded(
                session_path_resolver.catalog_store.maintenance_node_range, after=after, limit=32,
            ):
                for after, active in page:
                    if not active:
                        continue
                    try:
                        async with session_service.session_read_admission(after):
                            with open_session_control(after, read_only=True) as control:
                                unsettled = control.has_collaboration_settlement()
                            if not unsettled:
                                async for _ in execution_queue_service.source_entries(after, TEAM_LEDGER_SOURCE_ID):
                                    unsettled = True
                                    break
                    except (NotFoundError, SessionDeletionPendingError):
                        continue
                    if unsettled:
                        raise
            return
        await team_settlement(settle)()

    team_lifecycle.wire(mount_team, settle_disabled_team, job_service.resume_deferred_dispatches)
    settle_previous_team_disable = None
    if (team_binding is not None and team_binding.enabled
            and previous_team_binding is not None and not previous_team_binding.enabled):
        settle_previous_team_disable = partial(settle_disabled_team, previous_team_binding)
    if isinstance(session_path_resolver, SessionCatalogPathResolver):
        session_path_resolver.bind_thread_deletion_drain(thread_deletion.drain_for_session_delete)
        # catalog deleting 已关闭准入；先在 gate 外排空运行，再短时结算原
        # 控制事实，全部成功后删除 owner 才能关闭 fence 并物理隔离。
        async def drain_session_resources(session_id: str) -> None:
            await agent_memory_service.retire_local_history(session_id)
            trace_event_store.notify_evidence_changed(session_id)
            await session_stop_service.drain_for_deletion(session_id)
            await run_sync_shielded(llm_request_log_reader.pending.discard_for_delete, session_id)
            async with SessionLifecycleGate(resolved_sessions_root).exclusive(session_id):
                session_service.settle_abandoned_context_controls(session_id)
                runtime_source_dispatcher.recover_context_publications(session_id, target_thread=None)
                if (plugin := team_lifecycle.instance) is not None:
                    plugin.fanout.forget_session(session_id)
                await run_sync_shielded(collaboration_maintenance.forget, session_id)
                persistent_task_store.goal_clear(session_id)
                # 原引用与 ingest/claim 必须先收敛，才允许后续 fence/物理隔离。
                attachment_blob_store.release_session_references(session_id)
            released = await attachment_blob_store.process_pending_directories()
            await observe_phase(session_id, "attachments.working_copies.processed", details={
                "released_attachment_ids": list(released),
            })
            await trace_event_store.close_session(session_id)
            await rollout_checkpoint_runtime.drain_deleted_session(session_id)

        session_path_resolver.bind_fork_retention_release_callback(checkpointer.release_fork_retentions)
        session_path_resolver.bind_fork_child_abort_callback(checkpointer.forks.abort_prepared_child_fork)
        session_path_resolver.bind_session_drain_callback(
            drain_session_resources, holders=(
                *stop_holders,
                session_service.message_stream_retirement_holder,
            ),
        )
    session_information_service = SessionInformationService(
        session_service=session_service,
        session_resource_service=session_resource_service,
        workspace_service=workspace_service,
    )
    session_context_query_service.bind_information_source(
        session_information_service
    )
    compaction_checkpoint_adapter = ManualCompactionCheckpointAdapter(
        checkpointer=checkpointer,
    )
    session_context_query_service.bind_compaction_source(summarization_compactor.status)
    context_compaction_service = ContextCompactionService(
        checkpoint_adapter=compaction_checkpoint_adapter,
        job_service=job_service,
        session_service=session_service,
        config_service=config_service,
        summarization_compactor=summarization_compactor,
    )
    register_llm_request_search(workspace_search_service, session_catalog_service, session_service, llm_request_log_reader)
    register_trace_search(workspace_search_service, session_catalog_service, session_service, trace_event_store)
    html_snapshot_store = HtmlSnapshotStore(workspace_root=resolved_workspace_root, path_resolver=session_path_resolver)
    tool_test_service = ToolTestService(
        config_service=config_service,
        registry=ToolTestRegistry(),
        store=ToolTestStore(root=resolved_backyard_root / "tool_tests"),
        workspace_root=resolved_workspace_root,
        asset_root=resolved_project_root
        / "tests"
        / "fixtures"
        / "workspaces"
        / "model_tool_test_workspace",
    )
    agent_tool_catalog = AgentToolCatalog(
        config_service=config_service,
        dependency_provider=dependency_provider,
        background_task_registry=background_task_registry,
        background_mailbox=background_mailbox,
        job_event_bus=job_event_bus,
        workspace_root=resolved_workspace_root,
    )
    agent_tool_settings_service = AgentToolSettingsService(
        tool_catalog=agent_tool_catalog,
        selection_store=tool_selection_store,
        config_service=config_service,
        test_supported_tools=tool_test_service.supported_tools,
    )

    session_turn_replay_service = SessionTurnReplayService(
        attachment_holder=attachment_blob_store.deletion_holder,
        checkpointer=checkpointer,
        message_service=message_service,
        session_service=session_service,
        job_service=job_service,
        publish_history_changed=message_stream_store.publish_history_changed,
        history_rewrite=agent_memory_service.history_rewrite,
    )
    return AppContainer(
        plugin_hooks=plugin_hooks,
        workspace_id=workspace_id,
        session_catalog=session_catalog,
        workspace_root=resolved_workspace_root,
        config_service=config_service,
        workspace_source_owner=workspace_source_owner,
        agent_service=agent_service,
        artifact_service=artifact_service,
        job_service=job_service,
        message_service=message_service,
        user_question_service=user_question_service,
        thread_notice_service=thread_notice_service,
        attachment_blob_store=attachment_blob_store,
        external_resource_leases=external_resource_leases,
        runtime_service=runtime_service,
        thread_recovery=thread_recovery,
        workspace_residency=workspace_residency,
        goal_service=goal_service,
        session_stop_service=session_stop_service,
        session_skill_untrack_service=session_skill_untrack_service,
        session_context_fork_service=session_context_fork_service,
        session_turn_replay_service=session_turn_replay_service,
        session_turn_history_service=session_turn_history_service,
        session_information_service=session_information_service,
        session_context_query_service=session_context_query_service,
        workspace_session_context_transport=workspace_session_context_transport,
        session_resource_service=session_resource_service,
        context_compaction_service=context_compaction_service,
        compaction_policy_catalog_service=compaction_policy_catalog_service,
        summarization_compactor=summarization_compactor,
        derived_execution_service=derived_execution_service,
        session_title_service=session_title_service,
        terminal_resource_owner=terminal_resource_owner,
        terminal_plugin_client=terminal_plugin_client,
        browser_resource_owner=browser_resource_owner,
        browser_plugin_client=browser_plugin_client,
        session_service=session_service,
        thread_deletion=thread_deletion,
        session_orchestrator=session_orchestrator,
        voice_calls=VoiceCalls(config_service, session_service, session_orchestrator, checkpointer, job_event_bus, job_service),
        session_communication_service=session_communication_service,
        runtime_source_dispatcher=runtime_source_dispatcher,
        thread_initial_execution_service=thread_initial_execution_service,
        delegated_result_delivery=delegated_result_delivery,
        persistent_task_runtime=persistent_task_runtime,
        persistent_task_service=persistent_task_service,
        terminal_completion_notification_service=terminal_completion_notification_service,
        session_catalog_service=session_catalog_service,
        workspace_search_service=workspace_search_service,
        session_subagent_service=session_subagent_service,
        team_lifecycle=team_lifecycle,
        workspace_config_committed=workspace_config_committed,
        settle_previous_team_disable=settle_previous_team_disable,
        llm_request_log_reader=llm_request_log_reader,
        html_snapshot_store=html_snapshot_store,
        agent_tool_settings_service=agent_tool_settings_service,
        tool_test_service=tool_test_service,
        tool_selection_store=tool_selection_store,
        workspace_service=workspace_service,
        workspace_file_watch_service=workspace_file_watch_service,
        workspace_file_resource_registry=workspace_file_resource_registry,
        resource_platform=resource_platform,
        resource_navigation=resource_navigation,
        text_mutations=text_mutations,
        file_tree_shortcut_store=file_tree_shortcut_store,
        agent_execution_service=agent_execution_service,
        node_debug_service=node_debug_service,
        job_event_bus=job_event_bus,
        thread_residency_tracker=thread_residency_tracker,
        background_task_registry=background_task_registry,
        background_mailbox=background_mailbox,
        trace_event_store=trace_event_store,
        trace_event_recorder=trace_event_recorder,
        rollout_checkpoint_runtime=rollout_checkpoint_runtime,
        checkpointer=checkpointer,
        mcp_catalog_owner=mcp_catalog_owner,
        execution_queue_service=execution_queue_service,
        mcp_connection_service=mcp_connection_service,
        workspace_activity_service=workspace_activity_service,
        provider_usage=provider_usage,
        message_stream_store=message_stream_store,
        memory_store=memory_store,
        agent_memory_service=agent_memory_service,
    )


def build_app_container(
    *,
    program_pool: ProgramPool | None = None,
    personal_memory: PersonalSources[MemoryView] | None = None,
    user_instructions: PersonalSources[InstructionView] | None = None,
    project_root: str | Path | None = None,
    workspace_root: str | Path,
    startup_mount: MountedWorkspace | None = None,
    clock_ports: RuntimeClockPorts = DEFAULT_RUNTIME_CLOCK_PORTS,
) -> AppContainer:
    """在显式工作区上下文中装配唯一完整服务图。"""

    resolved_root = Path(workspace_root).expanduser().resolve(strict=True)
    with AttachmentMaintenanceLock(
        resolved_root / ".bkyd" / ATTACHMENT_ROOT_DIRECTORY_NAME, exclusive=False,
    ), ExitStack() as construction:
        workspace_id = load_or_create_workspace_id(resolved_root)
        with workspace_context(workspace_id, resolved_root):
            container = _build_app_container(
                program_pool=program_pool or ProgramPool(),
                personal_memory=personal_memory or PersonalSources(MemoryEvent),
                user_instructions=user_instructions or PersonalSources(InstructionEvent),
                project_root=project_root,
                workspace_root=resolved_root,
                startup_mount=startup_mount,
                clock_ports=clock_ports,
                construction=construction,
            )
            # 未发布服务图的持久owner由构造作用域回收；成功后交给原WorkspaceLifespan。
            construction.pop_all()
            return container
