"""从真实配置、Agent 目录到 Thread 选择验证完整模型身份。"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import asdict
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.core.path_utils import (
    get_session_creation_service,
    get_session_path_resolver,
    get_sessions_dir,
    initialize_directories,
    workspace_context,
)
from app.core.workspace_identity import load_or_create_workspace_id
from app.domain.itemized.execution_admission import TurnExecutionIdentity
from app.domain.itemized.execution_queue import ExecutionQueueInput
from app.schemas.internal_v2.session import (
    SessionCreateRequest,
    ThreadSelectionUpdateRequest,
)
from app.services.business.agent_service import AgentService
from app.services.business.job.input_admission import ThreadInputAdmission
from app.services.business.session_service import SessionService
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.session_trace.store import TraceEventStore
from configs.installer import install_workspace_configuration


@pytest.fixture
def model_definitions() -> dict:
    return {
        "config_version": 7,
        "extends": "builtin:workspace",
        "settings": {"workspace": {"default_agent": "default",
        "llm": {"providers": {"team": {
            "name": "团队模型服务",
            "config_ref": "#/profiles/team",
            "models": {
                "main": {"model": "upstream-main", "name": "日常助手", "config_ref": "context:provider/team"},
                "alternate": {"model": "upstream-alternate", "name": "备用助手", "config_ref": "#/profiles/alternate"},
                "catalog-only": {"model": "unselected", "config_ref": "context:provider/team"},
            },
        }}, "model_plans": {
            "daily": {"name": "日常助手", "primary": {"provider_id": "team", "model_id": "main"},
                      "fallbacks": [{"provider_id": "team", "model_id": "alternate"}]},
            "alternate": {"name": "备用助手", "primary": {"provider_id": "team", "model_id": "alternate"},
                          "fallbacks": [{"provider_id": "team", "model_id": "main"}]},
        }},
        "agents": {agent: {"model_plan_id": "daily"} for agent in ("default", "coder", "reviewer", "researcher")},
        }},
        "profiles": {"team": {"extends": "context:workspace", "settings": {"model_options": {
                "endpoint": "https://models.example/v1",
                "custom_llm_provider": "openai", "api_key": "",
                "api_mode": {"protocol": "chat_completions", "model_info": {
                    "supports_function_calling": True, "supports_reasoning": False,
                }, "supports_reasoning": {}, "streaming": False},
                "request_options": {"parameters": {"temperature": 0.8}},
            }}},
            "alternate": {"extends": "context:provider/team", "settings": {"model_options": {
                    "request_options": {"parameters": {"temperature": 0}},
            }}},
        },
    }


@pytest.fixture
def services(tmp_path: Path, model_definitions: dict) -> Iterator[tuple[ConfigService, SessionService, Path]]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    workspace_id = load_or_create_workspace_id(workspace)
    initialize_directories(workspace_id, workspace)
    install_workspace_configuration(workspace_root=workspace)
    with workspace_context(workspace_id, workspace):
        path = workspace / ".bkyd/workspace.jsonc"
        path.write_text(json.dumps(model_definitions), encoding="utf-8")
        config = ConfigService(config_dir=Path.cwd() / "configs", workspace_root=workspace)
        config.validate_workspace_config()
        resolver = get_session_path_resolver()
        sessions = SessionService(
            config_service=config, workspace_id=workspace_id, path_resolver=resolver,
            creation_service=get_session_creation_service(),
            trace_event_store=TraceEventStore(sessions_dir=get_sessions_dir()),
        )
        sessions.bind_job_service(Mock(thread_input_admission=ThreadInputAdmission().hold))
        try:
            yield config, sessions, path
        finally:
            resolver.catalog_store.close()


async def test_agent_candidates_and_session_defaults_keep_model_identity(services) -> None:
    config, sessions, _path = services
    assert {model["model_id"] for model in config.list_llm_models()
            if model["provider_id"] == "team"} == {"main", "alternate", "catalog-only"}
    runtime = config.get_agent_runtime_config("default", model_plan_id="alternate")
    assert [model["model_id"] for model in runtime["models"]] == ["alternate", "main"]
    assert runtime["models"][0]["request_options"]["parameters"]["temperature"] == 0
    assert runtime["models"][0]["api_mode"]["streaming"] is False
    with pytest.raises(ValueError, match="模型方案不存在"):
        config.get_agent_runtime_config("default", model_plan_id="catalog-only")
    listed = {agent.agent_id: agent for agent in await AgentService(config_service=config).list()}
    assert listed["default"].default_model_plan_id == "daily"
    assert listed["default"].workspace_default_model_plan_id is None
    assert "name" not in runtime["models"][0], "展示名不得进入实际模型请求选项"
    config.set_workspace_default_model_plan("default", "alternate")
    restored = ConfigService(config_dir=Path.cwd() / "configs", workspace_root=_path.parent.parent)
    assert restored.get_workspace_default_model_plan_id("default") == "alternate"
    created = await sessions.create(SessionCreateRequest(title="模型归属"))
    initial = created.initial_thread_selection
    assert initial.model_plan_id == "alternate"
    assert await sessions.thread_selection(initial.session_id, initial.thread_id) == initial
    with pytest.raises(ValueError, match="模型方案不存在"):
        await sessions.update_thread_selection(initial.session_id, initial.thread_id, ThreadSelectionUpdateRequest(
            expected_revision=initial.revision, agent_id="coder", model_plan_id="catalog-only",
        ))
    assert await sessions.thread_selection(initial.session_id, initial.thread_id) == initial
    switched = await sessions.update_thread_selection(initial.session_id, initial.thread_id, ThreadSelectionUpdateRequest(
        expected_revision=initial.revision, agent_id="coder",
    ))
    assert (switched.agent_id, switched.model_plan_id) == ("coder", "alternate")
    config.set_workspace_default_model_plan("default", None)
    assert (await sessions.create(SessionCreateRequest())).initial_thread_selection.model_plan_id == "daily"
    assert await sessions.thread_selection(initial.session_id, initial.thread_id) == switched


async def test_removed_model_keeps_session_binding_and_requires_explicit_choice(services, model_definitions) -> None:
    _config, sessions, path = services
    created = await sessions.create(SessionCreateRequest())
    initial = created.initial_thread_selection
    selected = await sessions.update_thread_selection(initial.session_id, initial.thread_id, ThreadSelectionUpdateRequest(
        expected_revision=initial.revision, model_plan_id="alternate",
    ))
    del model_definitions["settings"]["workspace"]["llm"]["model_plans"]["alternate"]
    path.write_text(json.dumps(model_definitions), encoding="utf-8")
    restored_config = ConfigService(config_dir=Path.cwd() / "configs", workspace_root=path.parent.parent)
    restored_config.validate_workspace_config()
    restored = SessionService(
        config_service=restored_config, workspace_id=sessions.workspace_id,
        path_resolver=sessions.path_resolver, creation_service=get_session_creation_service(),
        trace_event_store=TraceEventStore(sessions_dir=get_sessions_dir()),
    )
    restored.bind_job_service(Mock(thread_input_admission=ThreadInputAdmission().hold))
    assert await restored.thread_selection(initial.session_id, initial.thread_id) == selected
    with pytest.raises(ValueError, match="模型方案不存在"):
        restored_config.resolve_agent_model_plan_id("default", "alternate")
    reselected = await restored.update_thread_selection(initial.session_id, initial.thread_id, ThreadSelectionUpdateRequest(
        expected_revision=selected.revision, model_plan_id="daily",
    ))
    assert reselected.model_plan_id == "daily"


async def test_queue_freezes_selected_model_as_plain_json(services) -> None:
    _config, sessions, _path = services
    session = await sessions.create(SessionCreateRequest())
    frozen = ExecutionQueueInput(
        execution_binding=TurnExecutionIdentity(turn_id="turn-one", job_id="job-one", admission_idempotency_key="admission-one"),
        message_id="message-one", agent_id=session.initial_thread_selection.agent_id,
        model_plan_id=session.initial_thread_selection.model_plan_id, queue_dispatch_policy="after_execution",
        gateway_id=None, request_id=None, created_at=session.created_at.isoformat(),
    )
    serialized = json.loads(json.dumps(asdict(frozen)))
    assert serialized["model_plan_id"] == "daily"
    assert ExecutionQueueInput.from_frozen_record(serialized) == frozen


@pytest.mark.parametrize("invalid", ["flat", "identity", "literal", "missing-key", "missing-model", "protocol", "extra-body", "version"])
def test_invalid_model_candidate_is_rejected_without_rewriting_source(services, model_definitions, invalid: str) -> None:
    _config, _sessions, path = services
    workspace = model_definitions["settings"]["workspace"]
    options = model_definitions["profiles"]["team"]["settings"]["model_options"]
    if invalid == "flat":
        workspace["llm"]["providers"] = [{"id": "team", **options, "model": "upstream-main"}]
    elif invalid == "identity":
        options["id"] = "another-identity"
    elif invalid == "literal":
        options["api_key"] = "plaintext-model-key"
    elif invalid == "missing-key":
        del options["api_key"]
    elif invalid == "missing-model":
        workspace["llm"]["model_plans"]["daily"]["primary"]["model_id"] = "missing"
    elif invalid == "protocol":
        options["api_mode"]["supports_reasoning"] = {"reasoning_content": False}
        options["api_mode"]["protocol"] = "responses"
    elif invalid == "extra-body":
        options["request_options"]["parameters"]["extra_body"] = {"temperature": 1}
    else:
        model_definitions["config_version"] = 2
    source = json.dumps(model_definitions)
    path.write_text(source, encoding="utf-8")
    restored = ConfigService(config_dir=Path.cwd() / "configs", workspace_root=path.parent.parent)
    with pytest.raises(ValueError):
        restored.validate_workspace_config()
    assert path.read_text(encoding="utf-8") == source
