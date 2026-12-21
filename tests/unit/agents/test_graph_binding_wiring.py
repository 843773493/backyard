"""GraphBinding authority/read path wiring tests."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from app.agents.graph_binding import (
    DEEP_AGENT_GRAPH_BINDING,
)
from app.runtime.agent_runtime import assemble_agent
from app.services.infrastructure.resource_platform.registry.semantic_registry import (
    ResourceRegistry,
)
from app.services.orchestration.thread_residency import ThreadResidencyTracker


def test_runtime_selects_factory_from_frozen_graph_binding() -> None:
    config_service = MagicMock()
    config_service.resolve_agent_id.return_value = "default"
    config_service.get_agent_tool_config.return_value = {"custom": []}
    config_service.resolve_agent_confirmation_tool_names.return_value = set()
    dependency_provider = MagicMock()
    dependency_provider.get_checkpointer.return_value = MagicMock()
    resource_registry = ResourceRegistry()
    resource_activation = MagicMock()
    skill_catalog = MagicMock()

    with (
        patch("app.runtime.agent_runtime.prepare_agent_model"),
        patch("app.agents.graph_binding.GRAPH_FACTORY_REGISTRY.resolve") as resolve_factory,
    ):
        create_runtime = resolve_factory.return_value
        assemble_agent(
            session_id="session_test",
            thread_id="thread_test",
            agent_id="default",
            tool_selection_reader=MagicMock(),
            workspace_root=Path("/workspace"),
            config_service=config_service,
            background_task_registry=MagicMock(),
            background_mailbox=MagicMock(),
            job_event_bus=MagicMock(),
            dependency_provider=dependency_provider,
            contribution_tool_specs=(),
            resource_registry=resource_registry,
            resource_activation=resource_activation,
            skill_catalog=skill_catalog,
            graph_binding=DEEP_AGENT_GRAPH_BINDING,
        )

    assert resolve_factory.call_args.args == (DEEP_AGENT_GRAPH_BINDING,)
    resolve_factory.assert_called_once()
    assert create_runtime.call_args.kwargs["resource_registry"] is resource_registry
    assert create_runtime.call_args.kwargs["resource_activation"] is resource_activation
    assert create_runtime.call_args.kwargs["skill_catalog"] is skill_catalog


def test_execution_service_passes_frozen_binding_to_runtime() -> None:
    from app.services.orchestration.agent_execution_service import AgentExecutionService

    resource_registry = ResourceRegistry()
    resource_activation = MagicMock()
    skill_catalog = MagicMock()
    service = AgentExecutionService(
        config_service=MagicMock(),
        background_task_registry=MagicMock(),
        background_mailbox=MagicMock(),
        job_event_bus=MagicMock(),
        dependency_provider=MagicMock(),

        tool_selection_store=MagicMock(),
        message_stream_store=MagicMock(),
        workspace_id="00000000-0000-4000-8000-000000000001",
        workspace_root=Path("/workspace"),
        session_catalog=MagicMock(),
        residency_tracker=ThreadResidencyTracker(),
        prepare_thread_resources=MagicMock(),
        committed_item_observer=MagicMock(),
        completion_obligation=lambda _agent_id, _metadata: None,
    )

    model_plan = {"model_plan_id": "default"}
    with patch(
        "app.services.orchestration.agent_execution_service.assemble_agent"
    ) as build_runtime:
        service._assemble_agent(
            session_id="session_test",
            thread_id="thread_test",
            graph_binding=DEEP_AGENT_GRAPH_BINDING,
            agent_id="default",
            execution_overrides={},
            model_visibility_overrides={},
            model_plan=model_plan,
            resource_registry=resource_registry,
            resource_activation=resource_activation,
            contribution_tool_specs=(),
            skill_catalog=skill_catalog,
        )

    assert build_runtime.call_args.kwargs["graph_binding"] is DEEP_AGENT_GRAPH_BINDING
    assert build_runtime.call_args.kwargs["model_plan"] is model_plan
    assert build_runtime.call_args.kwargs["thread_id"] == "thread_test"
    assert build_runtime.call_args.kwargs["resource_registry"] is resource_registry
    assert build_runtime.call_args.kwargs["resource_activation"] is resource_activation
    assert build_runtime.call_args.kwargs["skill_catalog"] is skill_catalog
