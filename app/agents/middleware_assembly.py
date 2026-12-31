"""装配共享工具和 DeepAgent 执行中间件，统一维护顺序及指令来源。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from deepagents.backends.protocol import BackendProtocol
from deepagents.middleware.filesystem import FilesystemMiddleware
from deepagents.middleware.permissions import FilesystemPermission
from langchain.agents.middleware import InterruptOnConfig
from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.language_models.chat_models import BaseChatModel

from app.abstractions.resource_file_content import ResourceFileReader
from app.agents.instruction_producers import (
    InstructionProducerSpec,
    InstructionUpdateBinding,
)
from app.agents.middleware_prompts import (
    COMPACT_CONVERSATION_SYSTEM_PROMPT,
    FILESYSTEM_SYSTEM_PROMPT,
    FILESYSTEM_TOOL_DESCRIPTIONS,
    SKILLS_SYSTEM_PROMPT,
    TODO_SYSTEM_PROMPT,
    TODO_TOOL_DESCRIPTION,
)
from app.agents.skill_catalog import (
    PublishedSkillCatalog,
)
from app.agents.skill_context import (
    WorkspaceSkillsMiddleware,
)
from app.agents.structured_prompt_validation_middleware import (
    StructuredPromptValidationMiddleware,
)
from app.agents.structured_tool_call_middleware import (
    SourceOwnedTodoListMiddleware,
    StructuredToolCallMiddleware,
)
from app.agents.summarization.tool_middleware import (
    CompactionToolsMiddleware,
)
from app.agents.tool_confirmation_middleware import (
    ReviewDescription,
    ToolConfirmationMiddleware,
)
from app.agents.tool_identity import tool_definition_name
from app.agents.tool_invocation_context import ToolInvocationContextMiddleware
from app.agents.tool_output_middleware import ToolOutputMiddleware
from app.agents.workspace_filesystem_tools import configure_workspace_filesystem_tools
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.runtime.context_compaction import AgentSummarizationCompactor
from app.services.infrastructure.resource_platform.registry.context_source_reactor import (
    ContextSourceReactor,
)
from app.services.infrastructure.resource_platform.sources.resource_navigation import (
    ResourceNavigation,
)
from app.services.infrastructure.resource_platform.sources.workspace_file_resources import (
    WorkspaceFileResourceRegistry,
)
from app.services.infrastructure.rollout_context.checkpoint.codec.message_channel import (
    MessageWindow,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceManager,
)
from app.services.infrastructure.workspace_files.text_owner import (
    WorkspaceTextMutationOwner,
)

FILESYSTEM_INTERNAL_TOOL_DENYLIST = {"execute"}


class _WorkspaceFilesystemMiddleware(FilesystemMiddleware):
    """保留模型输入处理和文件权限，工具结果已关闭框架转存。"""

    name = FilesystemMiddleware.__name__
    wrap_tool_call = AgentMiddleware.wrap_tool_call
    awrap_tool_call = AgentMiddleware.awrap_tool_call

    def _check_eviction_needed(self, messages):
        if isinstance(messages, MessageWindow):
            messages = messages.middleware_inputs()
        return super()._check_eviction_needed(messages)

    # 上游在判断前复制完整列表。只读判定沿用原方法，需要改写才让上游构造副本和命令。
    def _evict_and_truncate_messages(self, request):
        if not any(self._check_eviction_needed(request.messages)):
            return None
        return super()._evict_and_truncate_messages(request)

    async def _aevict_and_truncate_messages(self, request):
        if not any(self._check_eviction_needed(request.messages)):
            return None
        return await super()._aevict_and_truncate_messages(request)


def _filter_middleware_tools(middleware: AgentMiddleware, denylist: set[str]) -> None:
    if denylist and (tools := getattr(middleware, "tools", ())):
        middleware.tools = [tool for tool in tools if tool_definition_name(tool) not in denylist]


def build_deep_agent_tool_middleware(
    *, backend: BackendProtocol, workspace_root: Path,
    resource_navigation: ResourceNavigation, text_mutations: WorkspaceTextMutationOwner,
    artifact_reader: ResourceFileReader | None, permissions: list[FilesystemPermission] | None,
    skill_revision_resolver: Callable[[str], str] | None = None, response_byte_limit: int = 50 * 1024,
) -> tuple[SourceOwnedTodoListMiddleware, FilesystemMiddleware]:
    """完整构造模型无关的工具；执行可见性在声明检查后应用。"""
    todo_middleware = SourceOwnedTodoListMiddleware(system_prompt="", tool_description=TODO_TOOL_DESCRIPTION)
    return todo_middleware, build_workspace_filesystem_middleware(
        backend=backend, workspace_root=workspace_root, resource_navigation=resource_navigation,
        text_mutations=text_mutations, artifact_reader=artifact_reader, permissions=permissions,
        skill_revision_resolver=skill_revision_resolver, response_byte_limit=response_byte_limit,
    )


def build_workspace_filesystem_middleware(
    *, backend: BackendProtocol, workspace_root: Path,
    resource_navigation: ResourceNavigation, text_mutations: WorkspaceTextMutationOwner,
    artifact_reader: ResourceFileReader | None, permissions: list[FilesystemPermission] | None,
    skill_revision_resolver: Callable[[str], str] | None = None, response_byte_limit: int = 50 * 1024,
) -> FilesystemMiddleware:
    """正式 Thread 与派生执行共用唯一文件工具构造和权限装配。"""
    filesystem_middleware = _WorkspaceFilesystemMiddleware(
        backend=backend,
        system_prompt="",
        custom_tool_descriptions=FILESYSTEM_TOOL_DESCRIPTIONS,
        _permissions=permissions,
        tool_token_limit_before_evict=None,
    )
    configure_workspace_filesystem_tools(
        filesystem_middleware,
        workspace_root=workspace_root,
        resource_navigation=resource_navigation,
        text_mutations=text_mutations,
        artifact_reader=artifact_reader, skill_revision_resolver=skill_revision_resolver, response_byte_limit=response_byte_limit,
    )
    _filter_middleware_tools(
        filesystem_middleware,
        FILESYSTEM_INTERNAL_TOOL_DENYLIST,
    )
    return filesystem_middleware


def build_deep_agent_middleware(
    *,
    instruction_producers: list[InstructionProducerSpec],
    model: BaseChatModel,
    backend: BackendProtocol,
    tool_middleware: tuple[SourceOwnedTodoListMiddleware, FilesystemMiddleware],
    resolved_skills: PublishedSkillCatalog | None,
    compaction_runtime: AgentSummarizationCompactor | None,
    compaction_owner: MutationIntentOwner,
    agent_id: str,
    context_source_manager: ContextSourceManager | None = None,
    source_registry: WorkspaceFileResourceRegistry | None = None,
    context_source_reactor: ContextSourceReactor | None = None,
    execution_owned_skill_catalog: bool = False,
    resolved_tool_denylist: set[str],
    interrupt_on: dict[str, bool | InterruptOnConfig] | None,
    runtime_middleware: list[AgentMiddleware],
    model_routing_middleware: AgentMiddleware | None,
    tool_invocation_context_middleware: ToolInvocationContextMiddleware,
    tool_output_middleware: ToolOutputMiddleware,
    custom_tool_confirmation_names: frozenset[str] = frozenset(),
    review_descriptions: dict[str, ReviewDescription] | None = None,
) -> list[AgentMiddleware]:
    middleware_stack: list[AgentMiddleware] = [
        tool_invocation_context_middleware,
        tool_output_middleware,
    ]
    todo_middleware, filesystem_middleware = tool_middleware
    todo = None if "write_todos" in resolved_tool_denylist else todo_middleware
    if todo is not None:
        middleware_stack.append(todo)
    if (resolved_skills is not None and resolved_skills.entries) or source_registry is not None:
        middleware_stack.append(WorkspaceSkillsMiddleware(
            catalog=resolved_skills,
            system_prompt=(
                SKILLS_SYSTEM_PROMPT if "skill_load" not in resolved_tool_denylist else None
            ),
            context_source_manager=context_source_manager,
            source_registry=source_registry,
            context_source_reactor=context_source_reactor,
            execution_owned_catalog=execution_owned_skill_catalog,
        ))
    _filter_middleware_tools(filesystem_middleware, resolved_tool_denylist)
    if filesystem_middleware.tools:
        middleware_stack.append(filesystem_middleware)

    # after_model 逆序执行。并行 Todo 校验始终在最后一步，复用该步的检查点。
    if custom_tool_confirmation_names or interrupt_on:
        middleware_stack.append(
            ToolConfirmationMiddleware(custom_tool_confirmation_names, interrupt_on=interrupt_on,
                                       review_descriptions=review_descriptions, todo=todo)
        )
        todo = None

    middleware_stack.extend([
        CompactionToolsMiddleware(compactor=compaction_runtime, owner=compaction_owner,
                                  agent_id=agent_id),
        StructuredToolCallMiddleware(todo=todo),
    ])
    # D3-B 起 AGENTS 来源注册由 WorkspaceSkillsMiddleware 的唯一 CSM 链承载，
    # 不再有独立的 AGENTS 注入 middleware 槽位。

    if runtime_middleware:
        middleware_stack.extend(runtime_middleware)
    if model_routing_middleware is not None:
        middleware_stack.append(model_routing_middleware)

    for middleware_item in middleware_stack:
        if middleware_item is not filesystem_middleware:
            _filter_middleware_tools(middleware_item, resolved_tool_denylist)

    if context_source_manager is not None:
        for producer_id, source_name, content, policy_key, present in (
            ("R04", "todo-list", TODO_SYSTEM_PROMPT, "todo_list", "write_todos" not in resolved_tool_denylist),
            ("R06", "filesystem-rules", FILESYSTEM_SYSTEM_PROMPT, "filesystem_rules", bool(filesystem_middleware.tools)),
            ("R07", "compact-tool-usage", COMPACT_CONVERSATION_SYSTEM_PROMPT, "compact_conversation", "compact_conversation" not in resolved_tool_denylist),
        ):
            source_id = f"instruction:{source_name}"
            if present or context_source_manager.has_source(source_id):
                publication_revision = sha256_jcs({"content": content})
                instruction_producers.append(InstructionProducerSpec(
                    producer_id=producer_id, source_id=source_id,
                    source_kind=source_name, name=source_name, content=content,
                    revision=publication_revision,
                    root_placement="root_eligible", policy_key=policy_key,
                    update_binding=InstructionUpdateBinding("software_release", publication_revision, "epoch"),
                ))

    # 放在所有会改写模型请求的 middleware 之后，确保派生的压缩请求也会被验证。
    middleware_stack.append(StructuredPromptValidationMiddleware())

    return middleware_stack
