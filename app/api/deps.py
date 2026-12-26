from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from typing import Annotated, Protocol, TypeVar, cast

from fastapi import Depends, Header, HTTPException, Request
from starlette.requests import HTTPConnection

from app.abstractions.job_service import JobServiceProtocol
from app.abstractions.team import TeamCoordinationProtocol
from app.core.path_utils import SessionCatalogComponents, workspace_context
from app.core.workspace_identity import validate_workspace_id
from app.schemas.gateway.service_plugin import PluginState
from app.services.business.agent_memory_service import AgentMemoryService
from app.services.business.agent_service import AgentService
from app.services.business.agent_tool_settings.service import AgentToolSettingsService
from app.services.business.browser_resources.owner import BrowserResourceOwner
from app.services.business.communication.thread_notices import ThreadNoticeService
from app.services.business.communication.user_questions import UserQuestionService
from app.services.business.compaction_policy_catalog_service import (
    CompactionPolicyCatalogService,
)
from app.services.business.context_compaction_service import ContextCompactionService
from app.services.business.derived_execution_service import DerivedExecutionService
from app.services.business.message_service import MessageService
from app.services.business.persistent_task_service import PersistentTaskService
from app.services.business.search.service import WorkspaceSearchService
from app.services.business.session_context_fork_service import SessionContextForkService
from app.services.business.session_context_query.workspace import (
    SessionContextQueryService,
)
from app.services.business.session_goal_service import SessionGoalService
from app.services.business.session_information_service import SessionInformationService
from app.services.business.session_navigation.service import SessionCatalogService
from app.services.business.session_resources.service import SessionResourceService
from app.services.business.session_service import SessionService
from app.services.business.session_skill_untrack import (
    SessionSkillUntrackService,
)
from app.services.business.session_turn_history import SessionTurnHistoryService
from app.services.business.terminal_resources.owner import TerminalResourceOwner
from app.services.business.thread_deletion import ThreadDeletionService
from app.services.business.workspace_resources.owner import WorkspaceResourceOwner
from app.services.infrastructure.artifact_service import ArtifactService
from app.services.infrastructure.attachment_blob_catalog.store import (
    AttachmentBlobStore,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.file_tree_shortcut_store import (
    FileTreeShortcutStore,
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
from app.services.infrastructure.provider_usage.service import ProviderUsage
from app.services.infrastructure.resource_platform.bootstrap import ResourcePlatform
from app.services.infrastructure.resource_platform.sources.configured_skill_sources import (
    ConfiguredSkillSources,
)
from app.services.infrastructure.resource_platform.sources.gateway_skill_sources import (
    GatewaySkillSources,
)
from app.services.infrastructure.resource_platform.sources.resource_navigation import (
    ResourceNavigation,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.session_trace.store import TraceEventStore
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileWatchService,
)
from app.services.infrastructure.workspace_files.text_owner import (
    WorkspaceTextMutationOwner,
)
from app.services.infrastructure.workspace_service import WorkspaceService
from app.services.infrastructure.workspace_state_store import WorkspaceActivityService
from app.services.orchestration.agent_execution_service import AgentExecutionService
from app.services.orchestration.communication.service import SessionCommunicationService
from app.services.orchestration.execution_step.approval import ToolApprovalService
from app.services.orchestration.persistent_tasks.runtime import PersistentTaskRuntime
from app.services.orchestration.session_messages import SessionMessageOrchestrator
from app.services.orchestration.session_stop import SessionStopService
from app.services.orchestration.session_title_service import SessionTitleService
from app.services.orchestration.session_turn_replay_service import (
    SessionTurnReplayService,
)
from app.services.orchestration.thread_residency import ThreadResidencyTracker
from app.services.orchestration.voice_calls import VoiceCalls
from app.services.orchestration.workspace_runtime_lifecycle import (
    WorkspaceRuntimeLifecycleService,
)
from app.tool_testing.service import ToolTestService


class _AppContainerProtocol(Protocol):
    workspace_id: str
    workspace_root: Path
    session_catalog: SessionCatalogComponents
    workspace_search_service: WorkspaceSearchService
    config_service: ConfigService
    agent_service: AgentService
    agent_memory_service: AgentMemoryService
    artifact_service: ArtifactService
    job_service: JobServiceProtocol
    agent_execution_service: AgentExecutionService
    message_service: MessageService
    user_question_service: UserQuestionService
    thread_notice_service: ThreadNoticeService
    attachment_blob_store: AttachmentBlobStore
    runtime_service: WorkspaceRuntimeLifecycleService
    goal_service: SessionGoalService
    persistent_task_runtime: PersistentTaskRuntime
    persistent_task_service: PersistentTaskService
    session_stop_service: SessionStopService
    session_title_service: SessionTitleService
    session_skill_untrack_service: SessionSkillUntrackService
    session_context_fork_service: SessionContextForkService
    session_turn_replay_service: SessionTurnReplayService
    session_turn_history_service: SessionTurnHistoryService
    context_compaction_service: ContextCompactionService
    compaction_policy_catalog_service: CompactionPolicyCatalogService
    derived_execution_service: DerivedExecutionService
    session_information_service: SessionInformationService
    session_context_query_service: SessionContextQueryService
    session_resource_service: SessionResourceService
    terminal_resource_owner: TerminalResourceOwner
    browser_resource_owner: BrowserResourceOwner
    session_service: SessionService
    thread_deletion: ThreadDeletionService
    llm_request_log_reader: LLMRequestLogReader
    html_snapshot_store: HtmlSnapshotStore
    agent_tool_settings_service: AgentToolSettingsService
    provider_usage: ProviderUsage
    tool_test_service: ToolTestService
    workspace_service: WorkspaceService
    resource_navigation: ResourceNavigation
    workspace_file_watch_service: WorkspaceFileWatchService
    file_tree_shortcut_store: FileTreeShortcutStore
    node_debug_service: NodeDebugService
    session_orchestrator: SessionMessageOrchestrator
    voice_calls: VoiceCalls
    session_catalog_service: SessionCatalogService
    session_communication_service: SessionCommunicationService
    team_service: TeamCoordinationProtocol | None
    mcp_catalog_owner: McpCatalogOwner
    mcp_connection_service: McpConnectionService
    workspace_activity_service: WorkspaceActivityService
    message_stream_store: MessageStreamStore

    def team_plugin_status(self) -> tuple[PluginState, str | None]: ...


class _WorkspaceContainerRegistryProtocol(Protocol):
    def get(self, workspace_id: str) -> _AppContainerProtocol: ...


T = TypeVar("T")


def get_terminal_resource_owner(request: Request) -> TerminalResourceOwner:
    return _require_service(request, "terminal_resource_owner", TerminalResourceOwner, "Terminal owner 尚未初始化")



def get_browser_resource_owner(request: Request) -> BrowserResourceOwner:
    return _require_service(request, "browser_resource_owner", BrowserResourceOwner, "Browser owner 尚未初始化")


def get_workspace_resource_owner(
    resource_id: str,
    terminal_owner: Annotated[TerminalResourceOwner, Depends(get_terminal_resource_owner)],
    browser_owner: Annotated[BrowserResourceOwner, Depends(get_browser_resource_owner)],
) -> WorkspaceResourceOwner:
    if resource_id.startswith("term_"):
        return terminal_owner
    if resource_id.startswith("browser_"):
        return browser_owner
    raise HTTPException(status_code=404, detail="资源身份不属于已注册的领域 owner")


def _require_service(
    request: HTTPConnection,
    attribute: str,
    expected_type: type[T],
    message: str,
) -> T:
    """从应用容器取服务实例；缺失或类型不符时显式报错，不返回虚假默认值。"""
    service = getattr(_get_container(request), attribute, None)
    # 容器装配缺失是启动期状态问题，必须沿用既有 RuntimeError 契约，
    # 不改成 TypeError（那会泄漏成 500 且改变调用方可见的错误类型）。
    if not isinstance(service, expected_type):
        raise RuntimeError(message)  # noqa: TRY004
    return service


def verify_local_token(x_local_token: str | None = Header(default=None)) -> str:
    expected = "local-dev-token"
    if x_local_token != expected:
        raise HTTPException(status_code=401, detail="invalid local token")
    return x_local_token


def get_workspace_container(request: HTTPConnection) -> _AppContainerProtocol:
    return _resolve_workspace_container(request, allow_starting=False)


def _resolve_workspace_container(request: HTTPConnection, *, allow_starting: bool) -> _AppContainerProtocol:
    """从显式 path UUID 或 Gateway 内部头取得唯一 workspace 服务图。"""

    path_workspace_id = request.path_params.get("workspace_id")
    header_workspace_id = request.headers.get("X-Backyard-Workspace-Id")
    workspace_id = path_workspace_id or header_workspace_id
    if not isinstance(workspace_id, str) or not workspace_id:
        raise HTTPException(status_code=400, detail="缺少显式 workspace_id")
    try:
        # 两个载体均先经过唯一身份校验，冲突错误不能回显未校验的原生路径。
        if path_workspace_id is not None:
            validate_workspace_id(path_workspace_id)
        if header_workspace_id is not None:
            validate_workspace_id(header_workspace_id)
    except RuntimeError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    if (
        path_workspace_id is not None
        and header_workspace_id is not None
        and path_workspace_id != header_workspace_id
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "workspace path UUID 与 X-Backyard-Workspace-Id 不一致: "
                f"path={path_workspace_id!r}, header={header_workspace_id!r}"
            ),
        )
    registry = cast(
        _WorkspaceContainerRegistryProtocol | None,
        getattr(request.app.state, "workspace_container_registry", None),
    )
    if registry is None:
        raise RuntimeError("已挂载工作区服务图注册表尚未初始化")
    try:
        lifecycle = getattr(request.app.state, "workspace_lifespan", None)
        if lifecycle is not None:
            lifecycle.assert_workspace_admission(workspace_id, allow_starting=allow_starting)
        return registry.get(workspace_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


async def workspace_container_scope(
    request: HTTPConnection,
) -> AsyncIterator[_AppContainerProtocol]:
    """在 HTTP 或 WebSocket 连接期间绑定显式工作区上下文。"""

    async with _workspace_request_scope(request, wait_ready=True) as container:
        yield container


async def workspace_control_scope(request: HTTPConnection) -> AsyncIterator[_AppContainerProtocol]:
    """配置交接可以在业务恢复前读取容器，但同样计入卸载引用。"""
    async with _workspace_request_scope(request, wait_ready=False) as container:
        yield container


@asynccontextmanager
async def _workspace_request_scope(
    request: HTTPConnection, *, wait_ready: bool,
) -> AsyncIterator[_AppContainerProtocol]:
    container = _resolve_workspace_container(request, allow_starting=not wait_ready)
    lifecycle = getattr(request.app.state, "workspace_lifespan", None)
    with (lifecycle.hold_workspace_request(container.workspace_id, allow_starting=not wait_ready)
          if lifecycle is not None else nullcontext()), workspace_context(
        container.workspace_id,
        container.workspace_root,
        session_catalog=container.session_catalog,
    ):
        if lifecycle is not None and wait_ready:
            await lifecycle.wait_business_ready(container.workspace_id)
        yield container


def _get_container(request: HTTPConnection) -> _AppContainerProtocol:
    return get_workspace_container(request)


def get_config_service(request: Request) -> ConfigService:
    service = getattr(_get_container(request), "config_service", None)
    if not isinstance(service, ConfigService):
        raise RuntimeError("ConfigService 尚未在应用启动阶段初始化")  # noqa: TRY004
    return service


def get_agent_service(request: Request) -> AgentService:
    return _require_service(request, "agent_service", AgentService, "AgentService 尚未在应用启动阶段初始化")


def get_artifact_service(request: Request) -> ArtifactService:
    return _require_service(request, "artifact_service", ArtifactService, "ArtifactService 尚未在应用启动阶段初始化")


def get_job_service(request: Request) -> JobServiceProtocol:
    return _require_service(request, "job_service", JobServiceProtocol, "JobService 尚未在应用启动阶段初始化")


def get_tool_approval_service(request: Request) -> ToolApprovalService:
    return _get_container(request).agent_execution_service.tool_approvals


def get_workspace_activity_service(request: Request) -> WorkspaceActivityService:
    return _require_service(request, "workspace_activity_service", WorkspaceActivityService, "Workspace 活动事件服务尚未在应用启动阶段初始化")


def get_node_debug_service(request: HTTPConnection) -> NodeDebugService:
    return _require_service(request, "node_debug_service", NodeDebugService, "NodeDebugService 尚未在应用启动阶段初始化")


def get_user_question_service(request: Request) -> UserQuestionService:
    return get_workspace_container(request).user_question_service


def get_thread_notice_service(request: Request) -> ThreadNoticeService:
    return get_workspace_container(request).thread_notice_service


def get_message_service(request: Request) -> MessageService:
    return _require_service(request, "message_service", MessageService, "MessageService 尚未在应用启动阶段初始化")


def get_attachment_blob_store(request: Request) -> AttachmentBlobStore:
    return _require_service(request, "attachment_blob_store", AttachmentBlobStore, "AttachmentBlobStore 尚未在应用启动阶段初始化")


def get_runtime_service(request: Request) -> WorkspaceRuntimeLifecycleService:
    return _require_service(request, "runtime_service", WorkspaceRuntimeLifecycleService, "WorkspaceRuntimeLifecycleService 尚未在应用启动阶段初始化")


def get_goal_service(request: Request) -> SessionGoalService:
    return _require_service(request, "goal_service", SessionGoalService, "SessionGoalService 尚未在应用启动阶段初始化")


def get_persistent_task_runtime(request: Request) -> PersistentTaskRuntime:
    return _require_service(request, "persistent_task_runtime", PersistentTaskRuntime, "PersistentTaskRuntime 尚未在应用启动阶段初始化")


def get_session_stop_service(request: Request) -> SessionStopService:
    return _require_service(request, "session_stop_service", SessionStopService, "SessionStopService 尚未在应用启动阶段初始化")


def get_session_skill_untrack_service(request: Request) -> SessionSkillUntrackService:
    return _require_service(request, "session_skill_untrack_service", SessionSkillUntrackService, "SessionSkillUntrackService 尚未在应用启动阶段初始化")


def get_message_stream_store(request: Request) -> MessageStreamStore:
    return _require_service(request, "message_stream_store", MessageStreamStore, "MessageStreamStore 尚未在应用启动阶段初始化")


def get_session_information_service(request: Request) -> SessionInformationService:
    return _require_service(request, "session_information_service", SessionInformationService, "SessionInformationService 尚未在应用启动阶段初始化")


def get_session_context_query_service(request: Request) -> SessionContextQueryService:
    return _require_service(request, "session_context_query_service", SessionContextQueryService, "SessionContextQueryService 尚未在应用启动阶段初始化")


def get_context_compaction_service(request: Request) -> ContextCompactionService:
    return _require_service(request, "context_compaction_service", ContextCompactionService, "ContextCompactionService 尚未在应用启动阶段初始化")


def get_compaction_policy_catalog_service(
    request: Request,
) -> CompactionPolicyCatalogService:
    return _require_service(
        request,
        "compaction_policy_catalog_service",
        CompactionPolicyCatalogService,
        "CompactionPolicyCatalogService 尚未在应用启动阶段初始化",
    )


def get_derived_execution_service(request: Request) -> DerivedExecutionService:
    return _require_service(request, "derived_execution_service", DerivedExecutionService, "DerivedExecutionService 尚未在应用启动阶段初始化")


def get_session_resource_service(request: Request) -> SessionResourceService:
    return _require_service(request, "session_resource_service", SessionResourceService, "SessionResourceService 尚未在应用启动阶段初始化")


def get_session_service(request: Request) -> SessionService:
    return _require_service(request, "session_service", SessionService, "SessionService 尚未在应用启动阶段初始化")


def get_thread_deletion(request: Request) -> ThreadDeletionService:
    return _require_service(request, "thread_deletion", ThreadDeletionService, "ThreadDeletionService 尚未在应用启动阶段初始化")


def get_session_title_service(request: Request) -> SessionTitleService:
    return _require_service(request, "session_title_service", SessionTitleService, "SessionTitleService 尚未在应用启动阶段初始化")


def get_workspace_copy_source(request: Request) -> GatewaySessionContextClient:
    return _require_service(
        request, "workspace_session_context_transport", GatewaySessionContextClient, "Gateway 会话传输尚未初始化",
    )


def get_session_context_fork_service(request: Request) -> SessionContextForkService:
    return _require_service(request, "session_context_fork_service", SessionContextForkService, "SessionContextForkService 尚未在应用启动阶段初始化")


def get_session_turn_replay_service(request: Request) -> SessionTurnReplayService:
    return _require_service(request, "session_turn_replay_service", SessionTurnReplayService, "SessionTurnReplayService 尚未在应用启动阶段初始化")


def get_session_turn_history_service(request: Request) -> SessionTurnHistoryService:
    return _require_service(request, "session_turn_history_service", SessionTurnHistoryService, "SessionTurnHistoryService 尚未在应用启动阶段初始化")


def get_llm_request_log_reader(request: Request) -> LLMRequestLogReader:
    return _require_service(request, "llm_request_log_reader", LLMRequestLogReader, "LLMRequestLogReader 尚未在应用启动阶段初始化")


def get_trace_event_store(request: Request) -> TraceEventStore:
    return _require_service(request, "trace_event_store", TraceEventStore, "TraceEventStore 尚未在应用启动阶段初始化")


def get_html_snapshot_store(request: Request) -> HtmlSnapshotStore:
    return _require_service(request, "html_snapshot_store", HtmlSnapshotStore, "HtmlSnapshotStore 尚未在应用启动阶段初始化")


def get_agent_tool_settings_service(request: Request) -> AgentToolSettingsService:
    return _require_service(request, "agent_tool_settings_service", AgentToolSettingsService, "AgentToolSettingsService 尚未在应用启动阶段初始化")


def get_provider_usage(request: Request) -> ProviderUsage:
    return _require_service(request, "provider_usage", ProviderUsage, "当前工作区计量服务尚未初始化")


def get_tool_test_service(request: Request) -> ToolTestService:
    return _require_service(request, "tool_test_service", ToolTestService, "ToolTestService 尚未在应用启动阶段初始化")


def get_mcp_catalog_owner(request: Request) -> McpCatalogOwner:
    return _require_service(request, "mcp_catalog_owner", McpCatalogOwner, "McpCatalogOwner 尚未在应用启动阶段初始化")


def get_mcp_connection_service(request: Request) -> McpConnectionService:
    return _require_service(request, "mcp_connection_service", McpConnectionService, "MCP 连接操作服务尚未初始化")


def get_workspace_service(request: Request) -> WorkspaceService:
    return _require_service(request, "workspace_service", WorkspaceService, "WorkspaceService 尚未在应用启动阶段初始化")


def get_text_mutations(request: Request) -> WorkspaceTextMutationOwner:
    return _require_service(request, "text_mutations", WorkspaceTextMutationOwner, "WorkspaceTextMutationOwner 尚未在应用启动阶段初始化")


def get_resource_navigation(request: Request) -> ResourceNavigation:
    return _require_service(request, "resource_navigation", ResourceNavigation, "ResourceNavigation 尚未在应用启动阶段初始化")


def get_configured_skill_sources(request: Request) -> ConfiguredSkillSources:
    platform = _require_service(request, "resource_platform", ResourcePlatform, "ResourcePlatform 尚未在应用启动阶段初始化")
    if platform.configured_skill_sources is None:
        raise RuntimeError("Workspace 配置 Skill source owner 尚未初始化")
    return platform.configured_skill_sources


def get_gateway_skill_sources(request: Request) -> GatewaySkillSources:
    platform = _require_service(request, "resource_platform", ResourcePlatform, "ResourcePlatform 尚未在应用启动阶段初始化")
    if platform.gateway_skill_sources is None:
        raise RuntimeError("Gateway Skill source owner 尚未初始化")
    return platform.gateway_skill_sources


def get_workspace_file_watch_service(request: Request) -> WorkspaceFileWatchService:
    return _require_service(request, "workspace_file_watch_service", WorkspaceFileWatchService, "WorkspaceFileWatchService 尚未在应用启动阶段初始化")


def get_file_tree_shortcut_store(request: Request) -> FileTreeShortcutStore:
    return _require_service(request, "file_tree_shortcut_store", FileTreeShortcutStore, "FileTreeShortcutStore 尚未在应用启动阶段初始化")


def get_agent_memory_service(request: Request) -> AgentMemoryService:
    return get_workspace_container(request).agent_memory_service


def get_session_communication_service(request: Request) -> SessionCommunicationService:
    return _require_service(request, "session_communication_service", SessionCommunicationService, "SessionCommunicationService 尚未在应用启动阶段初始化")


def get_optional_team_service(request: Request) -> TeamCoordinationProtocol | None:
    container = _get_container(request)
    return container.team_service if container.team_plugin_status()[0] == "ready" else None


def get_team_service(
    request: Request,
    service: Annotated[TeamCoordinationProtocol | None, Depends(get_optional_team_service)],
) -> TeamCoordinationProtocol:
    if service is None:
        state, error = _get_container(request).team_plugin_status()
        if state == "stopped":
            raise HTTPException(status_code=409, detail="当前 Workspace 未启用团队贡献")
        raise HTTPException(status_code=409, detail=f"当前 Workspace 的团队贡献不可用（{state}）" + (f"：{error}" if error else ""))
    return service


def get_voice_calls(request: Request) -> VoiceCalls:
    return _require_service(request, "voice_calls", VoiceCalls, "工作区语音会话尚未初始化")


def get_session_orchestrator(request: Request) -> SessionMessageOrchestrator:
    return _require_service(request, "session_orchestrator", SessionMessageOrchestrator, "SessionMessageOrchestrator 尚未在应用启动阶段初始化")


def get_persistent_task_service(request: Request) -> PersistentTaskService:
    return _require_service(request, "persistent_task_service", PersistentTaskService, "持久任务服务尚未初始化")


def get_session_catalog_service(request: Request) -> SessionCatalogService:
    return _require_service(request, "session_catalog_service", SessionCatalogService, "SessionCatalogService 尚未在应用启动阶段初始化")


def get_workspace_search_service(request: Request) -> WorkspaceSearchService:
    return _require_service(request, "workspace_search_service", WorkspaceSearchService, "WorkspaceSearchService 尚未在应用启动阶段初始化")


def get_thread_residency_tracker(request: Request) -> ThreadResidencyTracker:
    return _require_service(request, "thread_residency_tracker", ThreadResidencyTracker, "ThreadResidencyTracker 尚未初始化")


def get_rollout_checkpoint_saver(request: Request) -> RolloutCheckpointSaver:
    return _require_service(request, "checkpointer", RolloutCheckpointSaver, "RolloutCheckpointSaver 尚未初始化")
