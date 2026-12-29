from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from deepagents.backends.state import StateBackend
from deepagents.middleware.filesystem import FilesystemMiddleware
from langchain.agents.middleware import TodoListMiddleware
from langchain.agents.middleware.types import AgentMiddleware, ModelRequest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agents.instruction_producers import (
    InstructionProducerSpec,
    register_instruction_producer,
    runtime_instruction_producers,
)
from app.agents.middleware_assembly import (
    build_deep_agent_middleware,
    build_deep_agent_tool_middleware,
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
    build_workspace_skill_catalog,
)
from app.agents.skill_context import (
    WorkspaceSkillsMiddleware,
)
from app.agents.structured_prompt_validation_middleware import (
    StructuredPromptValidationMiddleware,
)
from app.agents.structured_tool_call_middleware import StructuredToolCallMiddleware
from app.agents.summarization.tool_middleware import CompactionToolsMiddleware
from app.agents.tool_confirmation_middleware import ToolConfirmationMiddleware
from app.agents.tool_invocation_context import (
    ToolInvocationContext,
    ToolInvocationContextMiddleware,
)
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.services.infrastructure.resource_platform.registry.semantic_registry import (
    ResourceRegistry,
)
from app.services.infrastructure.resource_platform.sources.workspace_file_resources import (
    WorkspaceFileResourceRegistry,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceManager,
)
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileWatchService,
)


@pytest.fixture
def demo_skill_catalog(tmp_path: Path) -> PublishedSkillCatalog:
    """在隔离工作区构建装配测试所需的最小 SkillCatalog。"""
    skill_dir = tmp_path / ".bkyd" / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: 装配测试 Skill\n---\n# demo\n",
        encoding="utf-8",
    )
    return build_workspace_skill_catalog(
        tmp_path,
        registry=ResourceRegistry(),
        file_registry=WorkspaceFileResourceRegistry(
            workspace_root=tmp_path,
            watch_service=WorkspaceFileWatchService(workspace_root=tmp_path),
            project_root=tmp_path,
        ),
        project_root=tmp_path,
    )


def _build_middleware(
    tmp_path: Path,
    *,
    denylist: set[str] | None = None,
    interrupt_on: dict[str, bool] | None = None,
    resolved_skill_catalog: PublishedSkillCatalog | None = None,
    context_source_manager: ContextSourceManager | None = None,
) -> list[AgentMiddleware]:
    invocation_context = ToolInvocationContext()
    manager = context_source_manager or ContextSourceManager()
    instructions: list[InstructionProducerSpec] = []
    middleware = build_deep_agent_middleware(
        instruction_producers=instructions,
        model=FakeListChatModel(responses=["ok"]),
        backend=StateBackend(),
        resolved_skills=resolved_skill_catalog,
        context_source_manager=manager,
        compaction_runtime=None, compaction_owner=MutationIntentOwner("session-prompts", "thread-prompts"), agent_id="default",
        resolved_tool_denylist=set(denylist or set()),
        interrupt_on=interrupt_on,
        runtime_middleware=[],
        model_routing_middleware=None,
        tool_invocation_context_middleware=ToolInvocationContextMiddleware(
            invocation_context
        ),
        tool_output_middleware=AgentMiddleware(),
        tool_middleware=build_deep_agent_tool_middleware(
            backend=StateBackend(), workspace_root=tmp_path, resource_navigation=MagicMock(), text_mutations=MagicMock(), artifact_reader=MagicMock(), permissions=None,
        ),
    )
    for spec in instructions:
        register_instruction_producer(manager, spec)
    return middleware


def _find_middleware(
    middleware: list[AgentMiddleware],
    middleware_type: type[AgentMiddleware],
) -> AgentMiddleware:
    return next(item for item in middleware if isinstance(item, middleware_type))


@pytest.fixture
def parallel_todos() -> AIMessage:
    return AIMessage(content="", tool_calls=[
        {"name": "write_todos", "args": {"todos": []}, "id": "first"},
        {"name": "write_todos", "args": {"todos": []}, "id": "second"},
        {"name": "read_file", "args": {}, "id": "read"},
    ])


def test_todo_validation_shares_structured_result(tmp_path, parallel_todos):
    stack = _build_middleware(tmp_path)
    todo = _find_middleware(stack, TodoListMiddleware)
    assert type(todo).after_model is AgentMiddleware.after_model
    assert type(todo).aafter_model is AgentMiddleware.aafter_model
    validate = _find_middleware(stack, StructuredToolCallMiddleware).after_model
    state = {"messages": [parallel_todos], "_invalid_tool_call_retry_count": 1}
    update = validate(state, None)
    assert update["_invalid_tool_call_retry_count"] == 0
    assert [m.tool_call_id for m in update["messages"]] == ["first", "second"]
    assert all(m.status == "error" and m.name == "write_todos" and "parallel" in m.content for m in update["messages"])

    parallel_todos.invalid_tool_calls = [
        {"id": "bad", "name": "read_file", "args": "{", "error": "invalid"}
    ]
    update = validate(state, None)
    assert update["_invalid_tool_call_retry_count"] == 2
    assert [m.tool_call_id for m in update["messages"]] == ["first", "second"]
    assert update["_invalid_tool_call_feedback"] == {"bad": {"name": "read_file", "error": "invalid"}}
    assert "jump_to" not in update
    previous = ToolMessage(content="已结算", tool_call_id="first")
    result = validate({"messages": [parallel_todos, previous]}, None)
    assert [m.tool_call_id for m in result["messages"]] == ["second"]
    disabled = _build_middleware(tmp_path, denylist={"write_todos"})
    assert _find_middleware(disabled, StructuredToolCallMiddleware).after_model(
        {"messages": [parallel_todos, previous]}, None,
    ) is None


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_todo_errors_follow_review_without_duplicate_receipts(
    tmp_path, parallel_todos, monkeypatch, asynchronous,
):
    stack = _build_middleware(tmp_path, interrupt_on={"write_todos": True})
    state = {"messages": [parallel_todos]}
    assert _find_middleware(stack, StructuredToolCallMiddleware).after_model(state, None) is None
    review = _find_middleware(stack, ToolConfirmationMiddleware)
    completed = []

    async def complete(state, message, *, reason):
        completed.append((message.tool_call_id, reason))

    def decide(request):
        assert len(request["action_requests"]) == 2
        return {"decisions": [{"type": "reject", "message": "拒绝第一项"}, {"type": "approve"}]}

    monkeypatch.setattr("app.agents.tool_confirmation_middleware.interrupt", decide)
    monkeypatch.setattr("app.agents.tool_confirmation_middleware.complete_unexecuted_tool", complete)
    result = await review.aafter_model(state, None) if asynchronous else review.after_model(state, None)
    assert [m.tool_call_id for m in result["messages"]] == ["first", "second"]
    assert "拒绝第一项" in result["messages"][0].content
    assert "parallel" in result["messages"][1].content
    assert completed == ([("first", "user_approval"), ("second", "invalid_tool_call")] if asynchronous else [])


def test_approval_only_includes_unsettled_calls_from_current_batch(tmp_path, parallel_todos, monkeypatch):
    stack = _build_middleware(tmp_path, interrupt_on={"write_todos": True})
    review = _find_middleware(stack, ToolConfirmationMiddleware)
    reviewed = []

    def approve(request):
        reviewed.extend(request["action_requests"])
        return {"decisions": [{"type": "approve"}]}

    monkeypatch.setattr("app.agents.tool_confirmation_middleware.interrupt", approve)
    state = {"messages": [
        ToolMessage(content="上批使用相同 ID", tool_call_id="second"),
        parallel_todos, ToolMessage(content="参数无效", tool_call_id="first", status="error"),
    ]}
    result = review.after_model(state, None)
    assert len(reviewed) == 1
    assert [message.tool_call_id for message in result["messages"]] == ["second"]


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_filesystem_checks_the_original_sequence_before_copying(tmp_path, monkeypatch, asynchronous):
    filesystem = _find_middleware(_build_middleware(tmp_path), FilesystemMiddleware)
    original = filesystem._check_eviction_needed
    inspected = []

    def check(messages):
        inspected.append(messages)
        return original(messages)

    monkeypatch.setattr(filesystem, "_check_eviction_needed", check)
    user = HumanMessage(id="input", content="旧输入")
    tool = ToolMessage(id="tail", content="结果", tool_call_id="read")
    request = ModelRequest(model=FakeListChatModel(responses=["ok"]), messages=[user, tool])

    async def process():
        if asynchronous:
            return await filesystem._aevict_and_truncate_messages(request)
        return filesystem._evict_and_truncate_messages(request)

    assert await process() is None
    assert len(inspected) == 1 and inspected[0] is request.messages
    user.additional_kwargs["lc_evicted_to"] = "/input"
    processed, command = await process()
    assert command is None
    assert processed[0].content != user.content and "/input" in processed[0].content
    assert processed[1] == tool


def test_middleware_uses_project_prompts_without_upstream_demo_agents(tmp_path):
    manager = ContextSourceManager()
    middleware = _build_middleware(tmp_path, context_source_manager=manager)
    sources = {source.descriptor.source_id: source for source in manager.prepare_sources().sources}
    assert sources["instruction:todo-list"].content == TODO_SYSTEM_PROMPT
    assert sources["instruction:filesystem-rules"].content == FILESYSTEM_SYSTEM_PROMPT
    assert sources["instruction:compact-tool-usage"].content == COMPACT_CONVERSATION_SYSTEM_PROMPT

    _find_middleware(middleware, StructuredPromptValidationMiddleware)

    todo = _find_middleware(middleware, TodoListMiddleware)
    assert todo.system_prompt == ""
    assert todo.tools[0].description == TODO_TOOL_DESCRIPTION
    # LangChain 按方法身份决定是否给每次模型、工具调用注册拦截器。
    assert type(todo).wrap_model_call is AgentMiddleware.wrap_model_call
    assert type(todo).awrap_model_call is AgentMiddleware.awrap_model_call

    filesystem = _find_middleware(middleware, FilesystemMiddleware)
    assert filesystem._custom_system_prompt == ""
    assert type(filesystem).wrap_tool_call is AgentMiddleware.wrap_tool_call
    assert type(filesystem).awrap_tool_call is AgentMiddleware.awrap_tool_call
    assert {tool.name: tool.description for tool in filesystem.tools} == FILESYSTEM_TOOL_DESCRIPTIONS
    assert "execute" not in {tool.name for tool in filesystem.tools}
    read_file = next(tool for tool in filesystem.tools if tool.name == "read_file")
    assert set(read_file.tool_call_schema.model_json_schema()["properties"]) == {
        "path",
        "line_offset",
        "max_lines",
        "max_bytes",
        "max_response_bytes",
        "timeout_ms",
    }

    compact = _find_middleware(middleware, CompactionToolsMiddleware)
    assert {tool.name for tool in compact.tools} == {"compact_conversation", "read_compaction_history"}


def test_workspace_skills_uses_compact_project_template(
    demo_skill_catalog: PublishedSkillCatalog,
) -> None:
    middleware = WorkspaceSkillsMiddleware(
        catalog=demo_skill_catalog,
    )

    assert middleware.system_prompt_template == SKILLS_SYSTEM_PROMPT
    assert "quantum computing" not in middleware.system_prompt_template


@pytest.mark.parametrize("read_enabled", [False, True])
@pytest.mark.parametrize("skill_enabled", [False, True])
def test_skill_catalog_prompt_depends_on_skill_load_instead_of_file_reading(
    tmp_path: Path,
    demo_skill_catalog: PublishedSkillCatalog,
    read_enabled: bool,
    skill_enabled: bool,
) -> None:
    manager = ContextSourceManager()
    denied = {
        name for name, enabled in (
            ("read_file", read_enabled), ("skill_load", skill_enabled),
        ) if not enabled
    }
    middleware = _build_middleware(
        tmp_path,
        denylist=denied,
        resolved_skill_catalog=demo_skill_catalog,
        context_source_manager=manager,
    )
    skills = _find_middleware(middleware, WorkspaceSkillsMiddleware)
    skills.before_agent({}, None, {})
    sources = {
        source.descriptor.source_id: source
        for source in manager.prepare_sources().sources
    }
    assert ("instruction:skill-catalog" in sources) is skill_enabled
    if skill_enabled:
        assert "装配测试 Skill" in sources["instruction:skill-catalog"].content
        assert 'skill_load(name="...")' in sources["instruction:skill-catalog"].content
        assert "# demo" not in sources["instruction:skill-catalog"].content


@pytest.mark.parametrize("deny_history", [False, True])
def test_denylist_removes_tool_specific_middleware_and_prompts(
    tmp_path: Path,
    deny_history: bool,
    demo_skill_catalog: PublishedSkillCatalog,
) -> None:
    manager = ContextSourceManager()
    denied = {"write_todos", "task", "compact_conversation", "read_file", "skill_load"}
    if deny_history:
        denied.add("read_compaction_history")
    middleware = _build_middleware(
        tmp_path,
        denylist=denied,
        resolved_skill_catalog=demo_skill_catalog,
        context_source_manager=manager,
    )

    assert not any(isinstance(item, TodoListMiddleware) for item in middleware)
    compact = _find_middleware(middleware, CompactionToolsMiddleware)
    assert {tool.name for tool in compact.tools} == (
        set() if deny_history else {"read_compaction_history"}
    )
    sources = {source.descriptor.source_id for source in manager.prepare_sources().sources}
    assert "instruction:compact-tool-usage" not in sources
    assert "instruction:todo-list" not in sources

    skills = _find_middleware(middleware, WorkspaceSkillsMiddleware)
    assert skills.system_prompt_template is None

    exposed_tool_names = {
        tool.name
        for item in middleware
        for tool in getattr(item, "tools", [])
    }
    assert not exposed_tool_names.intersection(denied)


def test_filesystem_middleware_is_omitted_when_all_its_tools_are_denied(tmp_path):
    middleware = _build_middleware(
        tmp_path,
        denylist=set(FILESYSTEM_TOOL_DESCRIPTIONS),
    )

    assert not any(isinstance(item, FilesystemMiddleware) for item in middleware)


def test_project_middleware_prompt_budget_stays_small(tmp_path):
    middleware = _build_middleware(tmp_path)
    system_prompt_chars = 0
    tool_description_chars = 0
    for item in middleware:
        system_prompt = getattr(item, "system_prompt", None)
        if isinstance(system_prompt, str):
            system_prompt_chars += len(system_prompt)
        custom_system_prompt = getattr(item, "_custom_system_prompt", None)
        if isinstance(custom_system_prompt, str):
            system_prompt_chars += len(custom_system_prompt)
        tool_description_chars += sum(
            len(tool.description)
            for tool in getattr(item, "tools", [])
        )

    assert system_prompt_chars < 2_000
    assert tool_description_chars < 2_500


def test_runtime_identity_separates_model_from_project_and_uses_relative_workspace_scope():
    import json

    producers = runtime_instruction_producers(
        agent_id="default", content="base prompt", config_revision="config:1",
        runtime_identity_description="测试身份说明", provider_candidates=(
            ("backup_3", "gpt-5.6-luna"),
            ("backup_4", "gpt-5.6-luna"),
        ),
    )

    by_id = {producer.producer_id: producer for producer in producers}
    assert by_id["R01"].content == "base prompt"
    identity = json.loads(by_id["R02"].content)
    assert identity["text"] == "测试身份说明"
    assert ".bkyd" not in FILESYSTEM_SYSTEM_PROMPT
    assert all(".bkyd" not in description for description in FILESYSTEM_TOOL_DESCRIPTIONS.values())
    assert identity["runtime_facts"] == {
        "agent_id": "default", "workspace_root": ".",
        "workspace_runtime_directory": ".bkyd/",
        "identity_scope": "configured_candidates_not_actual_call",
        "configured_candidates": [
            {"provider_id": "backup_3", "model_id": "gpt-5.6-luna"},
            {"provider_id": "backup_4", "model_id": "gpt-5.6-luna"},
        ],
    }


def test_build_runtime_injects_selected_provider_and_relative_workspace_scope(
    monkeypatch,
):
    from unittest.mock import MagicMock

    from app.runtime import provider_model
    from app.runtime.agent_runtime import prepare_agent_model

    config_service = MagicMock()
    config_service.expand_llm_model.side_effect = dict
    config_service.get_agent_runtime_config.return_value = {
        "system_prompt": "base prompt",
        "config_revision": "config:runtime-identity",
        "runtime_identity_description": "测试身份说明",
        "models": [
            {
                "provider_id": "backup_3",
                "model_id": "gpt-5.6-luna",
                "model": "gpt-5.6-luna",
                "api_mode": {
                    "protocol": "chat_completions",
                    "supports_reasoning": {},
                    "request_features": {},
                    "replay_policy": {},
                },
            },
            {
                "provider_id": "backup_4",
                "model_id": "gpt-5.6-luna",
                "model": "gpt-5.6-luna",
                "api_mode": {
                    "protocol": "chat_completions",
                    "supports_reasoning": {},
                    "request_features": {},
                    "replay_policy": {},
                },
            },
        ],
    }
    monkeypatch.setattr(
        provider_model,
        "build_model_from_provider",
        lambda provider, *_args, **_kwargs: MagicMock(cooldown_identity=provider["provider_id"]),
    )

    model_setup = prepare_agent_model(
        "default",
        config_service,
    )

    import json

    identity = next(item for item in model_setup.instruction_producers if item.producer_id == "R02")
    facts = json.loads(identity.content)["runtime_facts"]
    assert facts["workspace_root"] == "."
    assert facts["workspace_runtime_directory"] == ".bkyd/"
    assert facts["configured_candidates"][0] == {"provider_id": "backup_3", "model_id": "gpt-5.6-luna"}


def test_graph_middleware_rechecks_only_marked_exposed_and_new_messages(tmp_path, monkeypatch):
    from app.services.infrastructure.rollout_context.checkpoint.active_selection import (
        FrozenChannel,
    )
    from app.services.infrastructure.rollout_context.checkpoint.codec import (
        message_channel,
    )

    filesystem = _find_middleware(_build_middleware(tmp_path), FilesystemMiddleware)
    previous = HumanMessage(id="old", content="历史输入")
    output = AIMessage(id="output", content="旧回复")
    base = FrozenChannel.freeze((1, 2), (previous, output), None)
    latest = HumanMessage(id="root", content="继续")
    messages = base.materialize((latest,))
    request = ModelRequest(model=FakeListChatModel(responses=["ok"]), messages=messages)
    validate = StructuredPromptValidationMiddleware()._validate
    with monkeypatch.context() as patch:
        patch.setattr(message_channel, "deepcopy", lambda _: pytest.fail("普通续聊不得为中间件读取未标记的旧消息"))
        validate(request)
        assert filesystem._evict_and_truncate_messages(request) is None
    messages[0].additional_kwargs["lc_evicted_to"] = "/old"
    processed, command = filesystem._evict_and_truncate_messages(request)
    assert command is None and "/old" in processed[0].content
    assert "lc_evicted_to" not in previous.additional_kwargs
    messages[1].response_metadata["context_source_protocol"] = "invalid"
    with pytest.raises(ValueError):
        validate(request)
    tagged = previous.model_copy(update={"additional_kwargs": {"lc_evicted_to": "/frozen"}})
    invalid = output.model_copy(update={"response_metadata": {"context_source_protocol": "invalid"}})
    frozen = FrozenChannel.freeze((1, 2, 3, 4), (tagged, invalid), base)
    with_tags = request.override(messages=frozen.materialize((latest,)))
    with pytest.raises(ValueError):
        validate(with_tags)
    processed, _ = filesystem._evict_and_truncate_messages(with_tags)
    assert "/frozen" in processed[2].content
    oversized = latest.model_copy(update={"content": "x" * 1_000_000})
    assert filesystem._check_eviction_needed(base.materialize((oversized,))) == (False, True)
