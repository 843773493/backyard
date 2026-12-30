from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, cast

from backyard_plugin_sdk.lifecycle import LifetimeScope
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)
from httpx import HTTPError

from app.abstractions.communication import SessionCommunicationProtocol
from app.abstractions.execution_queue import QueuedModelWait
from app.abstractions.job_event_bus import JobEventBusProtocol
from app.abstractions.job_service import JobServiceProtocol
from app.abstractions.session_context import (
    SessionContextQueryProtocol,
    WorkspaceSessionContextClientProtocol,
)
from app.abstractions.session_subagent import SessionSubagentProtocol
from app.abstractions.team import TeamCoordinationProtocol
from app.abstractions.tool_selection import ToolSelectionReader
from app.agents.tools.programmatic_runtime import ProgramPool
from app.core.execution_identity import (
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.domain.itemized.execution_queue import ComposerQueueInput, ExecutionQueueInput
from app.domain.model_plan import (
    ExecutionModelPlanBinding,
    ModelPlan,
    agent_request_overrides,
)
from app.services.business.browser_resources.owner import BrowserResourceOwner
from app.services.business.terminal_resources.owner import TerminalResourceOwner
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.gateway_channel_client import GatewayChannelClient
from app.services.infrastructure.mcp.catalog_owner import McpCatalogOwner
from app.services.infrastructure.mcp.connection_service import McpConnectionService
from app.services.infrastructure.node_debug.service import NodeDebugService
from app.services.infrastructure.resource_platform.registry.semantic_registry import (
    ResourceRegistry,
)
from app.services.infrastructure.resource_platform.sources.resource_navigation import (
    ResourceNavigation,
)
from app.services.infrastructure.resource_platform.sources.workspace_file_resources import (
    WorkspaceFileResourceRegistry,
)
from app.services.infrastructure.workspace_files.sending import (
    WorkspaceServerFileSender,
)
from app.services.infrastructure.workspace_files.text_owner import (
    WorkspaceTextMutationOwner,
)
from app.services.orchestration.background_work.mailbox import BackgroundMailbox
from app.services.orchestration.background_work.registry import BackgroundTaskRegistry
from app.services.orchestration.runtime_source_dispatcher import RuntimeSourceDispatcher

if TYPE_CHECKING:
    from langchain_core.language_models.chat_models import BaseChatModel

    from app.agents.graph_binding import GraphBinding
    from app.agents.instruction_producers import InstructionProducerSpec
    from app.agents.llm_logging_middleware import LLMLoggingMiddleware
    from app.agents.model_capability_routing import (
        CapabilityRoutingMiddleware,
        ProviderModelCandidate,
    )
    from app.agents.policy.custom_tool_spec import ParsedCustomToolSpec
    from app.agents.skill_catalog import PublishedSkillCatalog
    from app.runtime.context_compaction import AgentSummarizationCompactor
    from app.runtime.provider_model import ProviderInvocationPurpose
    from app.services.business.agent_memory_service import AgentMemoryService
    from app.services.business.communication.user_questions import UserQuestionService
    from app.services.business.message_service import MessageService
    from app.services.business.persistent_task_service import PersistentTaskService
    from app.services.business.session_service import SessionService
    from app.services.business.session_turn_history import SessionTurnHistoryService
    from app.services.infrastructure.plugin_hooks import WorkspacePluginHooks
    from app.services.infrastructure.rollout_context.checkpoint.saver import (
        RolloutCheckpointSaver,
    )
    from app.services.orchestration.event_stream.contracts import AgentEventSource
    from app.services.orchestration.resource_activation import (
        ResourceActivationCoordinator,
    )


AGENT_GRAPH_RECURSION_LIMIT = 9999
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class AgentModelSetup:
    """模型与其配置指令的准备结果；不持有 Thread、工具或执行图。"""

    model: BaseChatModel
    routing_middleware: CapabilityRoutingMiddleware
    instruction_producers: tuple[InstructionProducerSpec, ...]


def build_model_plan_candidates(
    config_service: ConfigService, plan: ModelPlan, *,
    invocation_purpose: ProviderInvocationPurpose = "agent",
    request_overrides: Mapping[str, object] | None = None,
    prompt_cache_key: str | None = None, gateway_id: str | None = None,
    release: Callable[[BaseChatModel], None],
) -> tuple[ProviderModelCandidate, ...]:
    """同一冻结方案共用首选失败、备用跳过和模型实例释放合同。"""
    from app.agents.model_capability_routing import build_provider_model_candidate
    from app.runtime.provider_model import (
        build_model_from_provider,
        provider_build_failure,
    )

    candidates = []
    for index, recipe in enumerate(plan["models"]):
        try:
            provider = config_service.expand_llm_model(recipe)
            model = build_model_from_provider(provider, request_overrides or {}, prompt_cache_key=prompt_cache_key,
                                              gateway_id=gateway_id, invocation_purpose=invocation_purpose)
        except Exception as error:
            detail = provider_build_failure(recipe, error)
            if index == 0:
                raise RuntimeError(
                    f"当前选择的模型配置不可用: provider_id={recipe['provider_id']}, model_id={recipe['model_id']}; {detail}"
                ) from error
            continue
        release(model)
        candidates.append(build_provider_model_candidate(
            provider=provider, model=model, cooldown=config_service.model_cooldowns.for_identity(model.cooldown_identity),
        ))
    return tuple(candidates)


async def validate_agent_model_plan(
    config_service: ConfigService, agent_id: str, model_plan_id: str,
    *, gateway_id: str | None = None,
) -> None:
    """派发前用执行期同一段候选构造判定目标方案可用，不发送任何模型请求。

    复用 ``build_model_plan_candidates`` 的首选/备用语义，避免预检与执行判定漂移；
    候选模型只构造后立即释放，凭据展开只读环境变量与本地密钥作用域。
    """
    from app.core.failures import bounded_failure_text

    models: list[BaseChatModel] = []
    try:
        with config_service.use_snapshot(config_service.get_snapshot()):
            plan = config_service.get_model_plan(agent_id, model_plan_id)
            try:
                credentials = await config_service.prepare_llm_credentials(plan["models"])
                with config_service.use_llm_credentials(credentials):
                    build_model_plan_candidates(
                        config_service, plan, gateway_id=gateway_id, release=models.append,
                        request_overrides=config_service.get_agent_request_parameters(agent_id),
                    )
            except (RuntimeError, ValueError) as error:
                raise ValueError(
                    f"Agent {agent_id} 的模型方案 {model_plan_id} 当前不可用: "
                    f"{bounded_failure_text(str(error))}"
                ) from error
    finally:
        for model in models:
            try:
                await model.aclose()
            except Exception as error:  # noqa: BLE001 — 释放失败不得掩盖预检结论
                logger.warning(
                    "预检候选模型释放失败: agent_id=%s model_plan_id=%s error=%s",
                    agent_id, model_plan_id, type(error).__name__,
                )


async def queued_model_wait(
    config_service: ConfigService, queued: ExecutionQueueInput | ComposerQueueInput,
) -> QueuedModelWait | None:
    """队首预检只读取现有冷却事实；完全可用的工作区不额外解析凭据。"""
    cooldowns = config_service.model_cooldowns
    if not cooldowns.has_deferred_candidates():
        return None

    from app.runtime.provider_model import read_candidate_cooldown_identities

    request_token = set_current_request_id(queued.request_id)
    gateway_token = set_current_gateway_id(queued.gateway_id)
    try:
        with config_service.use_snapshot(config_service.get_snapshot()):
            recipes = config_service.get_model_plan(queued.agent_id, queued.model_plan_id)["models"]
            credentials = await config_service.prepare_llm_credentials(recipes)
            with config_service.use_llm_credentials(credentials):
                providers = [config_service.expand_llm_model(recipe) for recipe in recipes]
        identities = await asyncio.to_thread(read_candidate_cooldown_identities, providers)
    except (KeyError, ValueError, TypeError, RuntimeError, OSError, HTTPError):
        # 凭据和配置故障的公开错误仍由正式模型装配结算。
        logger.debug("队首无法判定模型冷却: agent_id=%s model_plan_id=%s", queued.agent_id, queued.model_plan_id)
        return None
    finally:
        reset_current_gateway_id(gateway_token)
        reset_current_request_id(request_token)
    return cooldowns.plan_queue_wait(identities) if identities is not None else None


def prepare_agent_model(
    agent_id: str,
    config_service: ConfigService | None = None,
    *,
    prompt_cache_key: str | None = None,
    model_plan: Mapping[str, object] | None = None,
    gateway_id: str | None = None,
    lifetime_scope: LifetimeScope | None = None,
) -> AgentModelSetup:
    """准备配置中的模型候选、路由和指令来源，供正式执行使用。"""
    from app.agents.instruction_producers import runtime_instruction_producers
    from app.agents.model_capability_routing import CapabilityRoutingMiddleware

    if config_service is None:
        raise RuntimeError("prepare_agent_model 需要显式传入 ConfigService")
    with config_service.use_snapshot(config_service.get_snapshot()):
        binding = (config_service.get_agent_runtime_config(agent_id) if model_plan is None
                   else cast(ExecutionModelPlanBinding, model_plan))
        def release(model: BaseChatModel) -> None:
            if lifetime_scope is not None:
                lifetime_scope.register(model.aclose, label=f"model:{model.model_name}")

        candidates = build_model_plan_candidates(
            config_service, binding, prompt_cache_key=prompt_cache_key,
            gateway_id=gateway_id, release=release, request_overrides=agent_request_overrides(binding),
        )
        return AgentModelSetup(
            model=candidates[0].model,
            routing_middleware=CapabilityRoutingMiddleware(candidates),
            instruction_producers=runtime_instruction_producers(
                agent_id=agent_id, content=binding["system_prompt"],
                config_revision=binding["config_revision"],
                runtime_identity_description=binding["runtime_identity_description"],
                provider_candidates=[
                    (candidate.provider_id, candidate.model_id)
                    for candidate in candidates
                ],
            ),
        )


class AgentRuntimeDependencyProvider(Protocol):
    def get_persistent_task_service(self) -> PersistentTaskService: ...

    def get_user_question_service(self) -> UserQuestionService: ...
    def get_message_service(self) -> MessageService: ...

    def get_program_pool(self) -> ProgramPool: ...

    def get_plugin_hooks(self) -> WorkspacePluginHooks: ...

    def get_session_service(self) -> SessionService: ...

    def get_runtime_source_dispatcher(self) -> RuntimeSourceDispatcher: ...

    def get_session_subagent_service(self) -> SessionSubagentProtocol: ...

    def get_team_service(self) -> TeamCoordinationProtocol | None: ...

    def get_agent_memory_service(self) -> AgentMemoryService | None: ...

    def get_session_turn_history_service(self) -> SessionTurnHistoryService | None: ...

    def get_contribution_tool_specs(self) -> tuple[ParsedCustomToolSpec, ...]: ...

    def get_job_service(self) -> JobServiceProtocol: ...

    def get_checkpointer(self) -> RolloutCheckpointSaver: ...

    def get_summarization_compactor(self) -> AgentSummarizationCompactor: ...

    def get_resource_navigation(self) -> ResourceNavigation: ...

    def get_usage_diagnostics(self) -> Callable[..., dict]: ...

    def get_text_mutations(self) -> WorkspaceTextMutationOwner: ...

    def get_file_sender(self) -> WorkspaceServerFileSender: ...

    def get_terminal_resource_owner(self) -> TerminalResourceOwner: ...

    def get_browser_resource_owner(self) -> BrowserResourceOwner: ...

    def get_session_context_query_service(self) -> SessionContextQueryProtocol: ...

    def get_workspace_session_context_client(
        self,
    ) -> WorkspaceSessionContextClientProtocol: ...

    def get_session_communication_service(
        self,
    ) -> SessionCommunicationProtocol: ...

    def get_gateway_channel_client(self) -> GatewayChannelClient: ...

    def get_mcp_catalog_owner(self) -> McpCatalogOwner: ...

    def get_mcp_connection_service(self) -> McpConnectionService: ...

    def get_node_debug_service(self) -> NodeDebugService: ...


def assemble_agent(
    *,
    session_id: str,
    thread_id: str,
    agent_id: str,
    tool_selection_reader: ToolSelectionReader,
    config_service: ConfigService,
    background_task_registry: BackgroundTaskRegistry,
    background_mailbox: BackgroundMailbox,
    job_event_bus: JobEventBusProtocol,
    dependency_provider: AgentRuntimeDependencyProvider,
    resource_registry: ResourceRegistry,
    resource_activation: ResourceActivationCoordinator | None,
    contribution_tool_specs: tuple[ParsedCustomToolSpec, ...],
    name: str | None = None,
    override_model: BaseChatModel | None = None,
    model_routing_enabled: bool = True,
    tool_denylist: set[str] | None = None,
    execution_overrides: Mapping[str, bool] | None = None,
    model_visibility_overrides: Mapping[str, bool] | None = None,
    model_plan: Mapping[str, object] | None = None,
    tool_timeout_seconds: float | None = None,
    workspace_file_resource_registry: WorkspaceFileResourceRegistry | None = None,
    reactor_lifetime_scope: LifetimeScope | None = None,
    skill_catalog: PublishedSkillCatalog | None = None,
    graph_binding: GraphBinding,
    workspace_root: Path,
    model_logs: LLMLoggingMiddleware | None = None,
) -> AgentEventSource:
    """注入真实执行依赖，按本次执行的 selector 解析图工厂。"""
    from app.agents.graph_binding import GRAPH_FACTORY_REGISTRY
    from app.agents.policy import resolve_agent_custom_tool_specs

    resolved_agent_id = config_service.resolve_agent_id(agent_id)
    checkpointer = dependency_provider.get_checkpointer()
    if checkpointer is None:
        raise RuntimeError("AgentRuntimeDependencyProvider 必须显式提供 checkpointer")
    job_service = dependency_provider.get_job_service()
    persistent_task_service = dependency_provider.get_persistent_task_service()
    message_service = dependency_provider.get_message_service()
    session_service = dependency_provider.get_session_service()
    runtime_source_dispatcher = dependency_provider.get_runtime_source_dispatcher()
    session_subagent_service = dependency_provider.get_session_subagent_service()
    team_service = dependency_provider.get_team_service()
    terminal_resource_owner = dependency_provider.get_terminal_resource_owner()
    browser_resource_owner = dependency_provider.get_browser_resource_owner()
    session_context_query_service = dependency_provider.get_session_context_query_service()
    workspace_session_context_client = dependency_provider.get_workspace_session_context_client()
    session_communication_service = dependency_provider.get_session_communication_service()
    mcp_catalog_owner = dependency_provider.get_mcp_catalog_owner()
    mcp_connection_service = dependency_provider.get_mcp_connection_service()
    node_debug_service = dependency_provider.get_node_debug_service()
    resource_navigation = dependency_provider.get_resource_navigation()
    text_mutations = dependency_provider.get_text_mutations()
    tool_config = config_service.get_agent_tool_config(resolved_agent_id)
    tool_policy = config_service.resolve_agent_tool_policy(resolved_agent_id)
    confirmation_tool_names = (
        config_service.resolve_agent_confirmation_tool_names(resolved_agent_id)
        & tool_policy.enabled_names
    )
    custom_tool_specs = resolve_agent_custom_tool_specs(
        tool_config["custom"],
        context=f"agent {resolved_agent_id} 的 tools.custom",
        contributions=contribution_tool_specs,
    )
    configured_custom_tool_names = {spec.name for spec in custom_tool_specs}
    custom_tool_confirmation_names = confirmation_tool_names & configured_custom_tool_names
    direct_confirmation_tool_names = confirmation_tool_names - configured_custom_tool_names
    if session_service is None:
        raise RuntimeError("assemble_agent 需要显式传入 SessionService")
    builder = cast("Callable[..., AgentEventSource]", GRAPH_FACTORY_REGISTRY.resolve(graph_binding))
    return builder(
        model=override_model,
        model_logs=model_logs,
        model_plan=model_plan,
        model_routing_enabled=model_routing_enabled,
        response_format=None,
        instruction_producers=(),
        tool_selection_reader=tool_selection_reader,
        checkpointer=checkpointer,
        session_id=session_id,
        thread_id=thread_id,
        agent_id=resolved_agent_id,
        sender_agent_id=None,
        enabled_tool_names=None,
        enabled_runtime_middleware_names=None,
        tool_denylist=set(tool_denylist or set()),
        execution_overrides=execution_overrides,
        model_visibility_overrides=model_visibility_overrides,
        custom_tool_specs=custom_tool_specs,
        name=name or resolved_agent_id,
        background_task_registry=background_task_registry,
        compaction_runtime=dependency_provider.get_summarization_compactor(),
        background_mailbox=background_mailbox,
        job_event_bus=job_event_bus,
        job_service=job_service,
        persistent_task_service=persistent_task_service,
        user_question_service=dependency_provider.get_user_question_service(),
        message_service=message_service,
        session_service=session_service,
        program_pool=dependency_provider.get_program_pool(),
        plugin_hooks=dependency_provider.get_plugin_hooks(),
        runtime_source_dispatcher=runtime_source_dispatcher,
        session_subagent_service=session_subagent_service,
        team_service=team_service,
        agent_memory_service=dependency_provider.get_agent_memory_service(),
        session_turn_history_service=dependency_provider.get_session_turn_history_service(),
        terminal_resource_owner=terminal_resource_owner,
        browser_resource_owner=browser_resource_owner,
        node_debug_service=node_debug_service,
        session_context_query_service=session_context_query_service,
        workspace_session_context_client=workspace_session_context_client,
        session_communication_service=session_communication_service,
        mcp_tools=mcp_catalog_owner.get_tools(),
        mcp_catalog_owner=mcp_catalog_owner,
        gateway_channel_client=dependency_provider.get_gateway_channel_client(),
        mcp_connection_service=mcp_connection_service,
        tool_timeout_seconds=tool_timeout_seconds,
        workspace_file_resource_registry=workspace_file_resource_registry,
        reactor_lifetime_scope=reactor_lifetime_scope,
        skill_catalog=skill_catalog,
        resource_registry=resource_registry,
        resource_activation=resource_activation,
        resource_navigation=resource_navigation,
        text_mutations=text_mutations,
        usage_diagnostics=dependency_provider.get_usage_diagnostics(),
        file_sender=dependency_provider.get_file_sender(),
        interrupt_on={tool_name: True for tool_name in direct_confirmation_tool_names},
        custom_tool_confirmation_names=custom_tool_confirmation_names,
        config_service=config_service,
        workspace_root=workspace_root,
    )
