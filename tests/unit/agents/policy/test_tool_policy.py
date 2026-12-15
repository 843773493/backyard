from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from deepagents.backends.state import StateBackend
from langchain.agents import create_agent
from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from app.agents.builtin_tool_registry import TEAM_TOOL_FACTORIES
from app.agents.default_tools import build_default_tools
from app.agents.middleware_assembly import (
    build_deep_agent_middleware,
    build_deep_agent_tool_middleware,
)
from app.agents.policy import (
    DEFAULT_AGENT_TOOL_NAMES,
    build_agent_tool_universe,
    resolve_tool_policy,
    validate_tool_dependencies,
)
from app.agents.policy.tool_capability import ToolMetadata, ToolPolicyResolver
from app.agents.tool_invocation_context import (
    ToolInvocationContext,
    ToolInvocationContextMiddleware,
)
from app.agents.tool_node_adapter import extract_agent_tools_by_name
from app.agents.tools.skill_loading import create_skill_load_tool
from app.agents.tools.tool_discovery import create_search_tools_tool
from app.core.path_utils import workspace_context
from app.core.workspace_identity import load_or_create_workspace_id
from app.domain.itemized.mutation_intents import MutationIntentOwner


@pytest.fixture
def policy_workspace(tmp_path: Path) -> Iterator[Path]:
    with workspace_context(load_or_create_workspace_id(tmp_path), tmp_path):
        yield tmp_path


def test_default_policy_enables_entire_universe() -> None:
    universe = build_agent_tool_universe(extension_names={"web_search"})

    policy = resolve_tool_policy(
        universe_names=universe,
        extension_names={"web_search"},
    )

    assert policy.enabled_names == universe
    assert policy.disabled_names == frozenset()
    assert policy.enabled_extension_names == frozenset({"web_search"})


def test_explicit_deny_disables_only_named_tool() -> None:
    policy = resolve_tool_policy(
        universe_names=DEFAULT_AGENT_TOOL_NAMES,
        denylist={"edit_file"},
    )

    assert policy.disabled_names == frozenset({"edit_file"})
    assert policy.enabled_names == DEFAULT_AGENT_TOOL_NAMES - {"edit_file"}


def test_all_deny_with_single_allow_enables_only_restored_tool() -> None:
    policy = resolve_tool_policy(
        universe_names=DEFAULT_AGENT_TOOL_NAMES,
        denylist={"all"},
        allowlist={"read_file"},
    )

    assert policy.enabled_names == frozenset({"read_file"})
    assert policy.disabled_names == DEFAULT_AGENT_TOOL_NAMES - {"read_file"}


def test_extensions_deny_with_single_extension_allow_restores_one_child() -> None:
    extensions = {"web_search", "fetch_webpage", *TEAM_TOOL_FACTORIES}
    universe = build_agent_tool_universe(extension_names=extensions)

    policy = resolve_tool_policy(
        universe_names=universe,
        extension_names=extensions,
        denylist={"extensions"},
        allowlist={"web_search"},
    )

    assert policy.enabled_extension_names == frozenset({"web_search"})
    assert "fetch_webpage" in policy.disabled_names
    assert "read_file" in policy.enabled_names


def test_delegation_tools_require_session_communication() -> None:
    with pytest.raises(
        ValueError,
        match="create_team_member, task 依赖 send_message_to_session",
    ):
        validate_tool_dependencies(
            build_agent_tool_universe(extension_names=TEAM_TOOL_FACTORIES) - {"send_message_to_session"},
            context="测试策略",
        )


def test_unknown_tool_name_fails_instead_of_silently_ignoring_typo() -> None:
    with pytest.raises(ValueError, match="不存在的工具: reed_file"):
        resolve_tool_policy(
            universe_names=DEFAULT_AGENT_TOOL_NAMES,
            denylist={"reed_file"},
        )


def test_capability_policy_uses_tool_over_group_and_origin_precedence() -> None:
    resolver = ToolPolicyResolver(
        policy_defaults={"execution_enabled": True, "model_visible": True},
        policy_rules={
            "by_origin": {"mcp": {"model_visible": False}},
            "by_kind": {"extension": {"model_visible": True}},
            "by_group": {"mcp:tui": {"model_visible": False}},
            "by_tool": {"mcp__tui__status": {"model_visible": True}},
        },
        restrictions={},
    )

    policy = resolver.resolve(
        ToolMetadata(
            tool_id="mcp__tui__status",
            origin="mcp",
            kind="extension",
            group_id="mcp:tui",
        )
    )

    assert policy.model_visible is True


def test_capability_restriction_cannot_be_overridden_by_runtime_state() -> None:
    resolver = ToolPolicyResolver(
        policy_defaults={"execution_enabled": True, "model_visible": True},
        policy_rules={},
        restrictions={"execution_disabled": ["group:debugging"]},
    )

    policy = resolver.resolve(
        ToolMetadata(
            tool_id="start_debugging",
            origin="builtin",
            kind="debugging",
            group_id="debugging",
        ),
        execution_override=True,
        model_visibility_override=True,
    )

    assert policy.execution_enabled is False
    assert policy.model_visible is False
    assert policy.execution_locked is True


def test_policy_default_names_match_actual_agent_graph_tools(
    text_mutations_factory,
    communication_probe,
    policy_workspace: Path,
) -> None:
    workspace_root = policy_workspace
    invocation_context = ToolInvocationContext()
    direct_tools = build_default_tools(text_mutations=text_mutations_factory(workspace_root),
        session_id="ses_policy_consistency",
        background_task_registry=MagicMock(),
        background_mailbox=MagicMock(),
        session_subagent_service=MagicMock(),
        terminal_resource_owner=MagicMock(),
        persistent_task_service=MagicMock(),
        user_question_service=MagicMock(),
        file_sender=MagicMock(),
        invocation_context=invocation_context,
        session_communication_service=communication_probe,
    )
    # 发现入口由 Agent factory 在基础工具之后注册；本测试只组合工具面，不读取目录。
    direct_tools.append(create_search_tools_tool(
        catalog_resolver=MagicMock(), policy_resolver=MagicMock(),
        tool_output_store=MagicMock(), session_id="ses_policy_consistency",
        invocation_context=invocation_context, response_byte_limit=32768,
    ))
    direct_tools.append(create_skill_load_tool(MagicMock(), control_admission=MagicMock()))
    model = FakeListChatModel(responses=["ok"])
    middleware = build_deep_agent_middleware(
        model=model,
        backend=StateBackend(),
        # D1 后 resolved_skills 合同是 PublishedSkillCatalog | None；
        # 本测试只关注工具名集合，不装配 Skill middleware。
        resolved_skills=None,
        compaction_runtime=None, compaction_owner=MutationIntentOwner("session-policy", "thread-policy"), agent_id="default",
        resolved_tool_denylist=set(),
        interrupt_on=None,
        runtime_middleware=[],
        model_routing_middleware=None,
        tool_invocation_context_middleware=ToolInvocationContextMiddleware(
            invocation_context
        ),
        tool_output_middleware=AgentMiddleware(),
        tool_middleware=build_deep_agent_tool_middleware(
            backend=StateBackend(), workspace_root=workspace_root, resource_navigation=MagicMock(), text_mutations=text_mutations_factory(workspace_root), artifact_reader=MagicMock(), permissions=None,
        ),
    )
    agent = create_agent(model, tools=direct_tools, middleware=middleware)

    actual_tool_names = frozenset(extract_agent_tools_by_name(agent))

    assert actual_tool_names == DEFAULT_AGENT_TOOL_NAMES
