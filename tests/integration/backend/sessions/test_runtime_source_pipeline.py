"""真实 Job、模型协议与 runtime source/child publication 的核心集成验收。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AsyncExitStack, ExitStack, aclosing, asynccontextmanager, closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import commentjson
import httpx
import pytest
import uvicorn
from backyard_plugin_sdk.lifecycle import LifetimeScope
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)
from fastapi import FastAPI
from langchain_core.messages import AIMessage, ToolMessage

from app import main
from app.abstractions.execution_queue import QueuedModelWait
from app.abstractions.job_executor import JobRuntimeStateProtocol
from app.abstractions.state_conflict import ClientStateConflictError
from app.abstractions.terminal.resources import TerminalCompletionSuperseded
from app.agents import middleware_assembly
from app.agents.graph_binding import compute_capability_profile_hash
from app.agents.model_call_execution import ModelCallExecution
from app.agents.providers.request_budget import estimate_wire_input
from app.container import AppContainer
from app.core import identifier, phase_observer
from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import (
    execution_admission_scope,
    require_current_execution_admission,
)
from app.core.execution_identity import (
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.core.gateway_credentials import get_gateway_local_token
from app.core.path_utils import get_backyard_home, get_session_path_resolver
from app.core.resource_uri import (
    parse_resource_uri,
    resource_display_uri,
    thread_resource_uri,
)
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import CommunicationInboxRecord, SessionControlStore
from app.core.session_subtree_delete import session_delete_isolation_directory
from app.core.session_thread_context import session_thread_owner_scope
from app.core.trace_middleware import TraceMiddleware
from app.core.workspace_identity import load_or_create_workspace_id
from app.domain.agent_memory import MemorySource
from app.domain.itemized.compaction import idle_compaction_candidate_id
from app.domain.itemized.epoch.source_protocol import (
    parse_source_blocks,
)
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.hashing import (
    canonical_json_bytes,
    sha256_jcs,
)
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.runtime_wakeup import (
    RuntimeExecutionWakeup,
    runtime_source_operation_digest,
)
from app.domain.session_catalog import SharedForkSegment
from app.gateway.config import GatewayUserDataConfig
from app.gateway.credentials import load_or_create_gateway_id
from app.gateway.federation.skill_sources import GatewaySkillSourcePort
from app.gateway.plugins.workspaces import WorkspacePluginBindings
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from app.gateway.routes.agent_memory import router as gateway_memory_router
from app.gateway.routes.client_actions import router as gateway_actions_router
from app.gateway.routes.secrets import router as gateway_secrets_router
from app.gateway.routes.skill_sources import router as gateway_skill_sources_router
from app.gateway.routes.user_data import router as gateway_user_data_router
from app.gateway.runtime.external_http import GatewayExternalHTTPTransport
from app.gateway.runtime.skill_sources import GatewaySkillSourceOwner
from app.gateway.runtime.user_data_observation import start_personal_observations
from app.gateway.secrets.vault import SecretVault
from app.gateway.server.client_actions import ClientActions
from app.gateway.user_data import GatewayUserData
from app.prompting import PromptSection, internal_message_factory
from app.protocol.gateway_http import GATEWAY_ID_HEADER, NAVIGATION_ACTOR_HEADER
from app.runtime.model_stream import configure_model_stream_from_environment
from app.schemas.internal_v2.agent_memory import (
    MemoryMutation,
    MemoryRoute,
    MemoryTarget,
)
from app.schemas.internal_v2.message_stream import (
    TranscriptHistoryVersionDTO,
    TranscriptSettledDTO,
)
from app.services.business.agent_memory_receiver import MemoryReceiver
from app.services.business.communication.admission import CommunicationPayload
from app.services.business.runtime_reminder import (
    submit_execution_interruption_reminder,
    submit_runtime_reminder,
)
from app.services.infrastructure import message_stream_store
from app.services.infrastructure.agent_memory.observation import MemoryEvent
from app.services.infrastructure.agent_memory.store import (
    AgentMemoryStore,
)
from app.services.infrastructure.config import ConfigRestartRequiredError
from app.services.infrastructure.gateway_client_common import GatewayTransportConnection
from app.services.infrastructure.mcp.extension_catalog import (
    MCP_GUIDANCE_SOURCE_ID,
)
from app.services.infrastructure.resource_platform.derivation.types import (
    ResourceSnapshot,
)
from app.services.infrastructure.resource_platform.registry.semantic_registry import (
    ResourceRegistry,
)
from app.services.infrastructure.resource_platform.sources.personal_sources import (
    PersonalSources,
)
from app.services.infrastructure.resource_platform.virtual_resources import (
    workspace_agent_spec_display_uri,
)
from app.services.infrastructure.rollout_context.assembly.detail_identity import (
    detail_ref_from_key,
)
from app.services.infrastructure.rollout_context.checkpoint.codec.message_channel import (
    acheckpoint_messages,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceManager,
)
from app.services.infrastructure.rollout_context.storage.catalog.context_notices import (
    context_notice_metadata,
)
from app.services.mapping.itemized.carrier_dedup import superseded_item_ids
from app.services.orchestration.execution import runner
from app.services.orchestration.initial_execution_binding_worker import (
    InitialExecutionBindingWorker,
)
from app.services.orchestration.resource_activation import (
    ResourceActivationContribution,
)
from app.services.orchestration.thread_recovery import ThreadRecovery
from app.testing.model_stream import (
    build_cassette,
    chat_completion_frames,
    responses_frames,
)
from plugins.team import fanout_service
from plugins.team.tools import TEAM_TOOL_SPECS
from tests.harness.python.developer_tools_gateway import (
    developer_tools_gateway_for_workspace,
    install_developer_tools_gateway_components,
)
from tests.harness.python.run_context import TestRunContext
from tests.support.api_helpers import (
    create_session,
    new_message_operation_id,
    read_job_trace,
    with_message_run_operation_id,
)
from tests.support.developer_tools import prepare_developer_tools_configuration
from tests.support.e2e_control.harness import E2ETestControlHarness, control_request
from tests.support.e2e_control.runtime_ports import (
    ControlledIdentifiers,
    ControlledPhases,
)
from tests.support.e2e_control.tool_observations import ObservedCanonicalItemSink
from tests.support.fork_deadline import ForkDeadlineRegistry
from tests.support.goal_control import goal_control_payload
from tests.support.model_stream.config import ModelStreamReplay, model_stream_replay
from tests.support.model_stream.workspace import prepare_source_workspace
from tests.support.ports import integration_ports_for_file
from tests.support.processes.workspace import (
    BackendProcess,
    close_backend_process,
    start_backend_process,
    terminate_process,
)
from tests.support.rollout.detail_payloads import DetailPayload
from tests.support.sealed_request_audit import assert_ordinary_dispatch
from tests.support.session_navigation.http_operations import (
    submit_navigation_operation,
    wait_for_navigation_operation,
)

pytestmark = pytest.mark.usefixtures("bundled_workspace_team")


@dataclass
class ModelReplayCase:
    client: httpx.AsyncClient
    model: ModelStreamReplay
    workspace: Path
    artifacts_dir: Path
    planned_calls: dict[str, dict[str, str]] = field(default_factory=dict, init=False)

    @property
    def control(self) -> E2ETestControlHarness:
        return self.model.control

    async def plan(
        self, session_id: str, responses: list[dict[str, object]], *, thread_id: str | None = None,
        usage: dict[str, int] | None = None, status: int = 200,
        first_attempt_failure: int | None = None,
        provider_ids: tuple[str, ...] | None = None,
        response_statuses: tuple[int, ...] | None = None,
        origins: list[str] | None = None,
    ) -> list[str]:
        if thread_id is None:
            main_thread = await self.client.get(f"/api/v1/sessions/{session_id}/main-thread")
            assert main_thread.status_code == 200, main_thread.text
            thread_id = main_thread.json()["data"]["thread_id"]
        config = commentjson.loads((self.workspace / ".bkyd/workspace.jsonc").read_text(encoding="utf-8"))
        primary = config["profiles"]["provider.primary"]["settings"]["model_options"]
        planned = [
            (config["profiles"][f"provider.{provider_id}"]["settings"]["model_options"], wire_status, response)
            for provider_id, response, wire_status in zip(
                provider_ids or ("primary",) * len(responses), responses,
                response_statuses or (status,) * len(responses), strict=True,
            )
        ]
        if first_attempt_failure is not None:
            backup = config["profiles"]["provider.backup_1"]["settings"]["model_options"]
            planned = [(primary, first_attempt_failure, {"content": ""}), *((backup, status, value) for value in responses)]
        interactions = []
        for index, (options, attempt_status, response) in enumerate(planned, start=len(self.planned_calls)):
            model = next(
                provider["models"]["default"]["model"]
                for provider_id, provider in config["settings"]["workspace"]["llm"]["providers"].items()
                if config["profiles"][f"provider.{provider_id}"]["settings"]["model_options"] is options
            )
            native = options["api_mode"]["protocol"] == "responses"
            protocol = "openai_responses_sse" if native else "openai_chat_sse"
            suffix = "/responses" if native else "/chat/completions"
            if native:
                output = [
                    {"type": "function_call", "id": "fc_" + call["id"], "call_id": call["id"],
                     "status": "completed", **call["function"]}
                    for call in response.get("tool_calls", [])
                ]
                if "content" in response:
                    output.insert(0, {"type": "message", "id": f"msg_runtime_{index}", "role": "assistant",
                                      "status": "completed", "content": [
                                          {"type": "output_text", "text": response["content"], "annotations": []},
                                      ]})
                if "reasoning" in response:
                    output.insert(0, response["reasoning"])
                frames = responses_frames(response_id=f"resp_runtime_{index}", model=model,
                                          output=output, usage=usage)
            else:
                frames = chat_completion_frames(
                    response_id=f"chatcmpl-runtime-source-{index}", model=model,
                    deltas=({"role": "assistant", **response},),
                    finish_reason="tool_calls" if "tool_calls" in response else "stop",
                    usage=usage,
                )
            cassette = build_cassette(asset_id="runtime-source-restart", model=model,
                                      url=options["endpoint"] + suffix, status=attempt_status, protocol=protocol, frames=frames)
            interactions.append({**cassette.raw["interactions"][0], "protocol": protocol})
        calls = self.control.plan_model_calls(session_id, thread_id, interactions, origins=origins)
        self.planned_calls.update({call: {"session_id": session_id, "thread_id": thread_id, "model_call_id": call} for call in calls})
        return calls

    def request(self, call: str) -> dict[str, object]:
        artifact = json.loads((self.model.artifacts / (call + ".json")).read_text(encoding="utf-8"))
        assert artifact["identity"] == self.planned_calls[call]
        assert artifact["request"]["stream"] is True
        return artifact["request"]

    def call_count(self, session_id: str, thread_id: str) -> int:
        with self.control._condition:
            return self.control._counters.get(f"model_call/{session_id}/{thread_id}", 0)

    def requests(self) -> list[dict[str, object]]:
        calls = [event["operation_id"] for event in self.control.events if event["phase"] == "model.response_ready"]
        assert {path.stem for path in self.model.artifacts.glob("*.json")} == set(calls)
        return [self.request(call) for call in calls]

    def tool_result(self, call: str) -> dict[str, object]:
        event, = [event for event in self.control.events
                  if event["phase"] == "test.tool_result.accepted" and event["operation_id"] == call]
        assert event["details"]["item"]["payload"]["tool_call_id"] == call
        content = event["details"]["item"]["payload"]["content"]
        if isinstance(content, list):
            return json.loads(content[1]["text"])
        return json.loads(content)["result"]

    def write_actual(self, name: str, value: dict[str, object]) -> None:
        (self.artifacts_dir / f"{name}-actual.json").write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )


@dataclass
class RuntimeSourceCase(ModelReplayCase):
    container: AppContainer
    context: TestRunContext
    gateway_id: str | None
    gateway_skill_source_owner: GatewaySkillSourceOwner | None

    def sql(self, session_id: str, thread_id: str, query: str, params: tuple = ()) -> list[tuple]:
        root = self.container.checkpointer._storage.storage.root(session_id, thread_id=thread_id)
        with sqlite3.connect(root / "index.sqlite") as connection:
            return connection.execute(query, params).fetchall()


@asynccontextmanager
async def _managed_gateway_skill_source(
    *, workspace: Path, workspace_id: str, backyard_home: Path, port: int,
    artifacts_dir: Path, backend_url: str, prepared_package_root: Path | None = None,
    terminal: bool = False, browser: bool = False,
):
    """为 managed 测试提供真实 owner、已登记本地 Workspace 和认证快照路由。"""
    gateway_root = backyard_home / "state" / "gateway"
    gateway_id = load_or_create_gateway_id(gateway_root / "identity.json")
    skills_root = backyard_home / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    owner = GatewaySkillSourceOwner(gateway_id=gateway_id, skills_root=skills_root)
    registry = GatewayWorkspaceRegistry(storage_path=gateway_root / "skill-source-registry.json", gateway_id=gateway_id)
    registry.upsert(WorkspaceTarget(
        gateway_id=gateway_id,
        workspace_id=workspace_id,
        name="runtime-source-pipeline",
        root_path=str(workspace.resolve()),
        backend_url=backend_url,
        connection_kind="local",
        owner="system",
        managed=False,
        removable=False,
        system_default=True,
    ))
    api = FastAPI()
    api.include_router(gateway_actions_router)
    api.state.client_actions = ClientActions()
    api.include_router(gateway_memory_router)
    api.include_router(gateway_user_data_router)
    api.include_router(gateway_skill_sources_router)
    api.include_router(gateway_secrets_router)
    api.add_middleware(TraceMiddleware)
    api.state.gateway_id = gateway_id
    api.state.registry = registry
    api.state.skill_source_owner = owner
    api.state.skill_source_port = GatewaySkillSourcePort(owner=owner, registry=registry)
    api.state.secret_vault = SecretVault(gateway_root / "credentials" / "secrets", gateway_id=gateway_id)
    server = uvicorn.Server(uvicorn.Config(
        api, host="127.0.0.1", port=port, log_level="error", access_log=False,
        log_config=None, lifespan="off",
    ))
    server_task: asyncio.Task[None] | None = None
    async with AsyncExitStack() as components:
        api.state.user_data = GatewayUserData(registry, GatewayUserDataConfig())
        components.callback(api.state.user_data.close)
        personal = components.enter_context(closing(AgentMemoryStore.personal(backyard_home, gateway_id)))
        api.state.personal_memory = MemoryReceiver(personal)
        personal_scope = LifetimeScope("personal-observations")
        components.push_async_callback(personal_scope.close)
        api.state.personal_observations = await start_personal_observations(
            gateway_id, backyard_home, personal, api.state.user_data, personal_scope,
        )
        external_http = GatewayExternalHTTPTransport(api.state.secret_vault)
        components.push_async_callback(external_http.aclose)
        await external_http.start({"proxy": {"mode": "direct"}})
        api.state.external_http_transport = external_http
        if terminal or browser:
            assert prepared_package_root is not None
            plugin_ids = frozenset(
                plugin_id for plugin_id, enabled in (("terminal", terminal), ("browser", browser)) if enabled
            )
            prepare_developer_tools_configuration(
                workspace, f"http://127.0.0.1:{port}", plugin_ids=plugin_ids, package_version=prepared_package_root.name,
            )
            plugins = await components.enter_async_context(install_developer_tools_gateway_components(
                app=api, registry=registry, gateway_id=gateway_id,
                backyard_home=backyard_home, workspace_root=lambda _workspace_id: workspace,
                artifacts_dir=artifacts_dir / "developer-tools-package",
                prepared_package_root=prepared_package_root,
            ))
            bindings = WorkspacePluginBindings(registry, plugins.runtime)
            api.state.workspace_plugin_bindings = bindings
            components.push_async_callback(bindings.close)
        try:
            await owner.start()
            server_task = asyncio.create_task(server.serve())
            async with asyncio.timeout(10):
                while not server.started:
                    if server_task.done():
                        await server_task
                    await asyncio.sleep(0.01)
            yield gateway_id, owner
        finally:
            if server_task is not None:
                server.should_exit = True
                await asyncio.wait_for(server_task, timeout=10)
            registry.close()
            await owner.close()


def _enable_idle_compaction(workspace: Path, trigger: str, *, known_capacity: bool = True, inherit: bool = False) -> None:
    config_path = workspace / ".bkyd/workspace.jsonc"
    config = commentjson.loads(config_path.read_text(encoding="utf-8"))
    settings = config["settings"]["workspace"]
    settings["agents"]["default"].setdefault("derived_tasks", {})["context_compaction"] = {"idle": {
        "enabled": True, "quiet_after": "00:00:01", "trigger": trigger,
        **({} if inherit else {"model_plan_id": "idle-summary"}),
    }}
    llm = settings["llm"]
    llm["model_plans"]["idle-summary"] = {
        "name": "静默摘要",
        "primary": {"provider_id": "backup_1", "model_id": "default"},
        "fallbacks": [{"provider_id": "backup_2", "model_id": "default"}],
    }
    llm["providers"]["backup_1"]["models"]["default"]["model"] = "e2e-idle-summary"
    if known_capacity:
        config["profiles"]["provider.primary"]["settings"]["model_options"]["api_mode"]["model_info"]["max_input_tokens"] = 240_000
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _enable_composer_predictions(workspace: Path, *, agent_default: bool = False, capacity: int | None = None) -> None:
    config_path = workspace / ".bkyd/workspace.jsonc"
    config = commentjson.loads(config_path.read_text(encoding="utf-8"))
    settings = config["settings"]["workspace"]
    prediction = {"enabled": True}
    if agent_default:
        llm = settings["llm"]
        llm["model_plans"]["prediction-alt"] = {
            "name": "预测备用方案", "primary": {"provider_id": "backup_1", "model_id": "default"},
        }
        llm["model_plans"]["thread-only"] = {
            "name": "Thread 独立方案", "primary": {"provider_id": "backup_2", "model_id": "default"},
        }
        llm["providers"]["backup_1"]["models"]["default"]["model"] = "e2e-workspace-prediction"
        llm["providers"]["backup_2"]["models"]["default"]["model"] = "e2e-thread-selected"
    else:
        prediction["model_plan_id"] = "default"
    settings["agents"]["default"].setdefault("derived_tasks", {})["composer_predictions"] = prediction
    if capacity is not None:
        options = config["profiles"]["provider.primary"]["settings"]["model_options"]
        options["api_mode"]["model_info"]["max_input_tokens"] = capacity
    settings.setdefault("logging", {}).setdefault("llm_requests", {})["retention"] = {
        "max_records": 9_007_199_254_740_991, "max_bytes": 9_007_199_254_740_991,
    }
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


@pytest.fixture
async def source_case(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[RuntimeSourceCase]:
    monkeypatch.setenv("BACKYARD_E2E_MODEL_KEY", "e2e-local-model-key")
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    port = integration_ports_for_file(Path(request.node.path)).port(10)
    options = getattr(request, "param", {})
    prepared_package_root = (
        request.getfixturevalue("prepared_developer_tools_package")
        if options.get("terminal") or options.get("browser") else None
    )
    workspace = prepare_source_workspace(
        context, port, delegated_report=options.get("delegated_report", False),
        workspace_template=options.get("workspace_template", "default_test_workspace"),
        model_protocol=options.get("model_protocol", "chat_completions"),
        fallback_protocol=options.get("fallback_protocol"),
    )
    if tools := options.get("agent_tools"):
        config_path = workspace / ".bkyd/workspace.jsonc"
        config = commentjson.loads(config_path.read_text())
        config["settings"]["workspace"]["agents"]["default"]["tools"].update(tools)
        config_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    if records := options.get("request_log_records"):
        config_path = workspace / ".bkyd/workspace.jsonc"
        config = commentjson.loads(config_path.read_text(encoding="utf-8"))
        logs = config["settings"]["workspace"].setdefault("logging", {}).setdefault("llm_requests", {})
        logs.setdefault("retention", {})["max_records"] = records
        config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if naming := options.get("automatic_naming"):
        config_path = workspace / ".bkyd/workspace.jsonc"
        config = commentjson.loads(config_path.read_text(encoding="utf-8"))
        workspace_settings = config["settings"]["workspace"]
        agent = workspace_settings["agents"]["default"]
        llm = workspace_settings["llm"]
        llm["model_plans"]["naming"] = {"name": "命名", "primary": {"provider_id": "backup_1", "model_id": "default"}}
        llm["providers"]["backup_1"]["models"]["default"]["model"] = "e2e-naming-model"
        if naming is True:
            naming = {purpose: {"enabled": True} for purpose in ("suggestion", "automatic")}
        else:
            naming = {purpose: {"enabled": purpose == naming, "model_plan_id": "naming"}
                      for purpose in ("suggestion", "automatic")}
        agent["derived_tasks"] = {"session_naming": naming}
        if "naming_input_scope" in options:
            naming["input_scope"] = options["naming_input_scope"]
        if "naming_instruction" in options:
            naming["instruction"] = options["naming_instruction"]
        config["profiles"]["provider.primary"]["settings"]["model_options"]["api_mode"]["model_info"]["supports_vision"] = True
        config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if options.get("composer_predictions"):
        _enable_composer_predictions(workspace, agent_default=options["composer_predictions"] == "agent-default",
                                     capacity=options.get("prediction_capacity"))
    if idle_trigger := options.get("idle_compaction"):
        _enable_idle_compaction(workspace, idle_trigger, known_capacity=not options.get("unknown_capacity"),
                                inherit=bool(options.get("inherit_idle")))
    if "capacity_summary" in options:
        config_path = workspace / ".bkyd/workspace.jsonc"
        config = commentjson.loads(config_path.read_text(encoding="utf-8"))
        config["settings"]["workspace"].setdefault("ui", {})["auto_summarize"] = options["capacity_summary"]
        if not options.get("unknown_capacity"):
            options_primary = config["profiles"]["provider.primary"]["settings"]["model_options"]
            options_primary["api_mode"]["model_info"]["max_input_tokens"] = 240_000
        config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if options.get("responses_prefix_features"):
        config_path = workspace / ".bkyd/workspace.jsonc"
        config = commentjson.loads(config_path.read_text())
        api_mode = config["profiles"]["provider.primary"]["settings"]["model_options"]["api_mode"]
        assert api_mode["protocol"] == "responses"
        api_mode.update(
            request_features={"prompt_cache_key": True},
            supports_reasoning={"reasoning_items": {"summary": True, "encrypted_content": True}},
        )
        config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    if options.get("team_result_boundary"):
        config_path = workspace / ".bkyd/workspace.jsonc"
        config = commentjson.loads(config_path.read_text())
        workspace_settings = config["settings"]["workspace"]
        workspace_settings.setdefault("context", {}).setdefault("resource_activation", {}).setdefault(
            "overrides", {},
        )["team_state"] = "model_call"
        config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    workspace_id = load_or_create_workspace_id(workspace)
    monkeypatch.setenv("WORKSPACE_ROOT", str(workspace))
    backyard_home = context.backyard_home_for_node(request.node.nodeid)
    monkeypatch.setenv("BACKYARD_HOME", str(backyard_home))
    if "user_instructions" in options:
        backyard_home.mkdir(parents=True, exist_ok=True)
        (backyard_home / "AGENTS.md").write_text(options["user_instructions"], encoding="utf-8")
        (workspace / "AGENTS.md").write_text("项目规则-原样保留", encoding="utf-8")
    monkeypatch.setenv("BACKYARD_BACKEND_GENERATION", f"test_backend_{uuid4().hex}")
    monkeypatch.setenv("BACKYARD_RUNTIME_CONTROL_TOKEN", get_gateway_local_token())
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    monkeypatch.delenv("BACKYARD_GATEWAY_ROOT", raising=False)
    gateway_id = None
    gateway_skill_source_owner = None
    async with AsyncExitStack() as managed_services:
        if options.get("managed_gateway"):
            gateway_id, gateway_skill_source_owner = await managed_services.enter_async_context(
                _managed_gateway_skill_source(
                    workspace=workspace, workspace_id=workspace_id, backyard_home=backyard_home,
                    port=integration_ports_for_file(Path(request.node.path)).port(11),
                    artifacts_dir=context.artifacts_dir,
                    backend_url=f"http://127.0.0.1:{integration_ports_for_file(Path(request.node.path)).port(12)}",
                    prepared_package_root=prepared_package_root,
                    terminal=options.get("terminal", False),
                    browser=options.get("browser", False),
                ),
            )
            monkeypatch.setenv(
                "BACKYARD_GATEWAY_URL",
                f"http://127.0.0.1:{integration_ports_for_file(Path(request.node.path)).port(11)}",
            )
        else:
            monkeypatch.delenv("BACKYARD_GATEWAY_URL", raising=False)
        mount_payload = {
            "workspace_id": workspace_id, "workspace_root": str(workspace),
            "config_candidate_ref": None, "config_generation": None, "config_fencing_token": None,
        }
        runtime_root = context.runtime_root_for_node(request.node.nodeid)
        artifacts_dir = context.artifacts_dir
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        with ExitStack() as services:
            model = services.enter_context(model_stream_replay(
                context.artifacts_dir, runtime_root=runtime_root,
                business_assertion="runtime-source-product-admission-and-context",
            ))
            for key, value in model.environment.items():
                monkeypatch.setenv(key, value)
            address = json.loads(model.environment["BACKYARD_E2E_TEST_CONTROL"])
            monkeypatch.setattr(identifier, "_identifier_factory", identifier._identifier_factory)
            monkeypatch.setattr(phase_observer, "_observer", phase_observer._observer)
            identifier.bind_identifier_factory(ControlledIdentifiers(address))
            phase_observer.bind_phase_observer(ControlledPhases(address))
            monkeypatch.setattr(runner, "CanonicalItemSink", ObservedCanonicalItemSink)
            if (options.get("terminal") or options.get("browser")) and not options.get("managed_gateway"):
                plugin_ids = frozenset(
                    plugin_id for plugin_id, enabled in (("terminal", options.get("terminal", False)),
                        ("browser", options.get("browser", False))) if enabled
                )
                plugin_gateway = await managed_services.enter_async_context(developer_tools_gateway_for_workspace(
                    workspace_root=workspace, artifacts_dir=artifacts_dir,
                    gateway_port=integration_ports_for_file(Path(request.node.path)).port(40),
                    backyard_home=backyard_home,
                    plugin_ids=plugin_ids,
                    prepared_package_root=prepared_package_root,
                ))
                monkeypatch.setenv("BACKYARD_GATEWAY_URL", plugin_gateway.gateway_url)
            monkeypatch.setenv("BACKYARD_MOUNTED_WORKSPACES", json.dumps([mount_payload]))
            async with AsyncExitStack() as lifespan:
                controller = configure_model_stream_from_environment(project_root=Path.cwd())
                assert controller is not None
                lifespan.push_async_callback(controller.aclose)
                monkeypatch.setattr(main, "_model_stream_controller", controller)
                _main_lifespan_state = await lifespan.enter_async_context(main.lifespan(main.app))
                if options.get("managed_gateway"):
                    # 原配置交接会回读 Backend；监听真实内部入口，不能只装配 ASGI 客户端。
                    backend_server = uvicorn.Server(uvicorn.Config(
                        main.app, host="127.0.0.1",
                        port=integration_ports_for_file(Path(request.node.path)).port(12),
                        log_level="error", access_log=False, log_config=None, lifespan="off",
                    ))
                    backend_task = asyncio.create_task(backend_server.serve())

                    async def stop_backend() -> None:
                        backend_server.should_exit = True
                        await asyncio.wait_for(backend_task, timeout=10)

                    lifespan.push_async_callback(stop_backend)
                    async with asyncio.timeout(10):
                        while not backend_server.started:
                            if backend_task.done():
                                await backend_task
                            await asyncio.sleep(0.01)
                await _main_lifespan_state["after_http_startup"]()
                registry = main.app.state.workspace_container_registry
                container = registry.get(workspace_id)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=main.app), base_url="http://workspace.test",
                    headers={
                        "X-Local-Token": "local-dev-token",
                        "X-Backyard-Workspace-Id": workspace_id,
                        **({"X-Backyard-Gateway-Id": gateway_id} if gateway_id is not None else {}),
                    },
                    timeout=30,
                ) as client:
                    case = RuntimeSourceCase(
                        client=client, model=model, workspace=workspace, artifacts_dir=artifacts_dir,
                        container=container, context=context, gateway_id=gateway_id,
                        gateway_skill_source_owner=gateway_skill_source_owner,
                    )
                    try:
                        yield case
                    finally:
                        case.write_actual("source-wire", {"requests": case.requests()})


async def _wait_until(predicate: Callable[[], bool], seconds: float = 30) -> None:
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(0.05)


async def _job(case: RuntimeSourceCase | RestartRuntimeSourceCase, job_id: str, expected: str = "completed") -> dict[str, object]:
    async with asyncio.timeout(45):
        while True:
            response = await case.client.get(f"/api/v1/jobs/{job_id}")
            assert response.status_code == 200, response.text
            data = response.json()["data"]
            if data["status"] in {"completed", "failed", "cancelled", "timed_out", "execution_lost"}:
                if data["status"] != expected:
                    case.write_actual(f"job-failure-{job_id}", {"job": data, "expected": expected})
                assert data["status"] == expected, data.get("error_message") or data
                return data
            await asyncio.sleep(0.05)


async def _send(case: RuntimeSourceCase | RestartRuntimeSourceCase, session_id: str, content: str, *, agent_id: str = "default") -> dict[str, object]:
    response = await case.client.post(f"/api/v1/sessions/{session_id}/messages", json=with_message_run_operation_id({
        "message": {"content": content}, "run": {"mode": "single_agent", "agent_id": agent_id},
    }))
    assert response.status_code == 200, response.text
    assert response.headers["X-Request-ID"] == response.json()["request_id"]
    return response.json()["data"]


async def _composer_job(
    case: RuntimeSourceCase | RestartRuntimeSourceCase, accepted: dict[str, object],
) -> dict[str, object]:
    job_id = accepted["job_id"]
    if job_id is None:
        path = (f"/api/v1/sessions/{accepted['session_id']}/threads/{accepted['thread_id']}"
                f"/message-submissions/{accepted['operation_id']}")
        async with asyncio.timeout(30):
            while job_id is None:
                response = await case.client.get(path)
                assert response.status_code == 200, response.text
                receipt = response.json()["data"]["accepted"]
                assert receipt["message_id"] == accepted["message_id"]
                job_id = receipt["job_id"]
                if job_id is None:
                    await asyncio.sleep(0.05)
    assert isinstance(job_id, str)
    return await _job(case, job_id)


@pytest.mark.parametrize("source_case", [{"fallback_protocol": "responses"}], indirect=True)
@pytest.mark.parametrize("legacy_tool_docs", [False, True], ids=["source-only", "with-toolset-change"])
async def test_cold_continuation_replaces_retired_filesystem_rule_before_provider_fallback(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch, legacy_tool_docs: bool,
) -> None:
    case = source_case
    legacy_rule = "Do not grep or glob the .bkyd runtime directory; it contains session logs, streams, and traces."
    current_prompt = middleware_assembly.FILESYSTEM_SYSTEM_PROMPT
    session = await create_session(case.client, "文件规则版本恢复")
    with monkeypatch.context() as old_release:
        old_release.setattr(middleware_assembly, "FILESYSTEM_SYSTEM_PROMPT", legacy_rule + "\n" + current_prompt)
        if legacy_tool_docs:
            descriptions = middleware_assembly.FILESYSTEM_TOOL_DESCRIPTIONS
            old_release.setitem(descriptions, "read_file", descriptions["read_file"] + " Never read `.bkyd` paths directly.")
        first, = await case.plan(session, [{"content": "旧版执行结束"}])
        await _job(case, (await _send(case, session, "建立旧版上下文"))["job_id"])

    old_wire = case.request(first)
    assert (".bkyd" in _wire_text(old_wire["tools"])) == legacy_tool_docs
    old_messages = old_wire["messages"]
    root, = (message for message in old_messages if message["role"] == "system")
    original, = (block for block in parse_source_blocks(root["content"])
                 if block.source_identity == "instruction:filesystem-rules")
    assert legacy_rule in original.body
    await case.container.agent_execution_service._residency_tracker.close(session_id=session)

    primary, backup = await case.plan(session, [{"content": "新版执行结束"}], first_attempt_failure=503)
    await _job(case, (await _send(case, session, "继续操作文件"))["job_id"])
    primary_wire = case.request(primary)
    primary_sources = [
        (message["role"], block)
        for message in primary_wire["messages"]
        if message["role"] in {"system", "user"} and message["content"].startswith("<context_sources ")
        for block in parse_source_blocks(message["content"])
        if block.source_identity == original.source_identity
    ]
    role, update = primary_sources[-1]
    assert update.representation == "full" and update.body == current_prompt
    if legacy_tool_docs:
        # 旧工具定义改变时，已有 ToolSet 重建应直接编译当前规则，而不是把禁令带进新 root。
        assert primary_sources == [("system", update)]
    else:
        # 只有来源正文改变时，前缀不动，由具名版本替代旧规则。
        assert primary_wire["messages"][0] == root
        assert primary_sources == [("system", original), ("user", update)]
        assert update.base_revision is None and update.revision is None
        assert update.replaces == ()
    assert role == ("system" if legacy_tool_docs else "user")
    backup_wire = case.request(backup)
    backup_sources = [
        (item["role"], source)
        for item in backup_wire["input"] if item.get("role") in {"system", "user"}
        for part in item["content"] if part["text"].startswith("<context_sources ")
        for source in parse_source_blocks(part["text"])
        if source.source_identity == original.source_identity
    ]
    assert backup_sources == primary_sources
    for wire in (primary_wire, backup_wire):
        assert ".bkyd" not in _wire_text(wire["tools"])


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["sealed", "finalizing"])
async def test_thread_steering_replaces_sealed_request_until_response_is_accepted(
    source_case: RuntimeSourceCase, stage: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session_id = await create_session(case.client, "引导替换待发送请求或在响应采用后开轮")
    thread_id = await case.container.session_service.resolve_main_thread(session_id)
    first, followup = await case.plan(session_id, [{"content": "原回复完整保留"}, {"content": "处理新引导"}])
    entered, release = asyncio.Event(), asyncio.Event()
    if stage == "sealed":
        from app.agents.model_call_execution import ModelCallExecution

        prepare = ModelCallExecution._aprepare

        async def hold_first_request(instance, *args, **kwargs):
            result = await prepare(instance, *args, **kwargs)
            if not entered.is_set():
                entered.set()
                await asyncio.wait_for(release.wait(), 25)
            return result

        monkeypatch.setattr(ModelCallExecution, "_aprepare", hold_first_request)
    else:
        from threading import Event

        from app.services.orchestration.execution import runner

        loop = asyncio.get_running_loop()
        release_finalization = Event()
        entered_finalization = Event()
        finalize = runner.finalize_assistant_checkpoint

        def hold_first_finalization(**kwargs):
            if not entered_finalization.is_set():
                entered_finalization.set()
                loop.call_soon_threadsafe(entered.set)
                assert release_finalization.wait(25)
            return finalize(**kwargs)

        monkeypatch.setattr(runner, "finalize_assistant_checkpoint", hold_first_finalization)
    try:
        original = await _send(case, session_id, "原始要求")
        await asyncio.wait_for(entered.wait(), 25)
        if stage == "sealed":
            assert not (case.model.artifacts / (first + ".json")).exists()
        target = f"/api/v1/sessions/{session_id}/threads/{thread_id}"
        response = await case.client.post(f"{target}/messages", json={
            "operation_id": "after-sealed", "message": {"content": "改按这条要求执行"},
            "run": {"delivery": "start_or_steer_turn"},
        })
        accepted = response.raise_for_status().json()["data"]
        assert accepted["disposition"] == "pending_steering"
        assert accepted["job_id"] is accepted["execution_id"] is accepted["turn_id"] is None
        release.set()
        if stage == "finalizing":
            release_finalization.set()
        await _job(case, original["job_id"], "completed")
        async with asyncio.timeout(25):
            while True:
                receipt = (await case.client.get(
                    f"{target}/message-submissions/after-sealed",
                )).raise_for_status().json()["data"]["accepted"]
                if receipt["job_id"] is not None:
                    break
                await asyncio.sleep(0.05)
        if stage == "sealed":
            assert receipt["disposition"] == "applied" and receipt["turn_id"] == original["turn_id"]
            assert not (case.model.artifacts / (first + ".json")).exists()
        else:
            assert receipt["disposition"] == "opened" and receipt["turn_id"] != original["turn_id"]
            assert "改按这条要求执行" not in _wire_text(case.request(first)["messages"])
        await _job(case, receipt["job_id"], "completed")
        replacement_wire = _wire_text(case.request(followup)["messages"])
        assert "改按这条要求执行" in replacement_wire
        assert ("原回复完整保留" in replacement_wire) == (stage == "finalizing")
        case.write_actual(f"thread-steering-preserves-{stage}", {"accepted": accepted, "receipt": receipt})
    finally:
        release.set()
        if stage == "finalizing":
            release_finalization.set()


@pytest.mark.asyncio
async def test_user_preparation_failure_does_not_consume_queue_or_previous_history(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session = await create_session(case.client, "准备失败保留原队首")
    thread = await case.container.session_service.resolve_main_thread(session)
    params = {"session_id": session, "thread_id": thread}
    controls = "/api/v1/jobs/control"
    root = f"/api/v1/sessions/{session}"
    first, second = await case.plan(session, [{"content": "先前回复"}, {"content": "继续成功"}])

    async def resume() -> None:
        paused = (await case.client.get(controls, params=params)).raise_for_status().json()["data"]
        assert paused["state"] == "paused" and paused["execution_id"] is None
        (await case.client.post(controls, params=params, json={
            "action": "resume", "expected_execution_id": None, "expected_pause_id": paused["pause_id"],
        })).raise_for_status()

    def reject_build(**kwargs):
        raise RuntimeError("测试首次 Agent 装配失败")

    with monkeypatch.context() as fault:
        fault.setattr(case.container.agent_execution_service, "_assemble_agent", reject_build)
        original = await _send(case, session, "原始输入")
        assert original["disposition"] == "queued"
        assert case.sql(session, thread, "SELECT count(*) FROM turn_records") == [(0,)]
        assert case.call_count(session, thread) == 0
    await resume()
    await _composer_job(case, original)
    assert _wire_text(case.request(first)["messages"]).count("原始输入") == 1

    async def reject_credentials(*args, **kwargs):
        raise RuntimeError("测试下一轮凭据解析失败")

    with monkeypatch.context() as fault:
        fault.setattr(case.container.config_service, "prepare_llm_credentials", reject_credentials)
        held = await _send(case, session, "撤回这条消息")
        later = await _send(case, session, "保留这条消息")
        assert case.sql(session, thread, "SELECT count(*) FROM turn_records") == [(1,)]
        assert case.call_count(session, thread) == 1
        queue = await case.client.get(f"{root}/pending-requests", params={"thread_id": thread})
        assert [row["message_id"] for row in queue.raise_for_status().json()["data"]["requests"]] == [
            held["message_id"], later["message_id"],
        ]
        result = await case.client.post(f"{root}/threads/{thread}/pending-requests/withdraw?for_edit=true",
                                        json={"message_ids": [held["message_id"]]})
        assert result.raise_for_status().json()["data"]["outcomes"][held["message_id"]] == "withdrawn"
    await resume()
    await _composer_job(case, later)
    wire = _wire_text(case.request(second)["messages"])
    assert "先前回复" in wire and "撤回这条消息" not in wire and wire.count("保留这条消息") == 1
    assert case.call_count(session, thread) == 2


@pytest.mark.asyncio
async def test_user_preparation_timeout_keeps_idle_steering_editable(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session = await create_session(case.client, "冷却检查超时")
    thread = await case.container.session_service.resolve_main_thread(session)
    root = f"/api/v1/sessions/{session}"
    target = f"{root}/threads/{thread}"

    async def hang(_queued):
        await asyncio.Event().wait()

    jobs = case.container.job_service
    monkeypatch.setattr(jobs, "_model_queue_wait", hang)
    monkeypatch.setattr(jobs, "_job_startup_timeout_seconds", 0.05)
    async with asyncio.timeout(5):
        receipt = (await case.client.post(f"{target}/messages", json={
            "operation_id": "idle-steering", "message": {"content": "超时后取回"},
            "run": {"delivery": "start_or_steer_turn"},
        })).raise_for_status().json()["data"]
    assert receipt["disposition"] == "pending_steering"
    assert jobs.advancement_paused(session, thread)
    row, = (await case.client.get(f"{root}/pending-requests", params={"thread_id": thread})).raise_for_status().json()["data"]["requests"]
    assert row["editable"] and row["pending_steering"] and row["waiting_reason"]
    message = receipt["message_id"]
    result = await case.client.post(f"{target}/pending-requests/withdraw?for_edit=true", json={"message_ids": [message]})
    assert result.raise_for_status().json()["data"]["outcomes"][message] == "withdrawn"
    assert case.sql(session, thread, "SELECT count(*) FROM turn_records") == [(0,)]
    assert case.call_count(session, thread) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["reorder", "withdraw", "resume", "tools", "config"])
async def test_user_preparation_rechecks_concurrent_changes(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    case = source_case
    session = await create_session(case.client, "准备期间变更")
    thread = await case.container.session_service.resolve_main_thread(session)
    params = {"session_id": session, "thread_id": thread}
    root = f"/api/v1/sessions/{session}"
    jobs = case.container.job_service
    started, release = asyncio.Event(), asyncio.Event()
    service = case.container.agent_execution_service
    acquire = service._acquire_execution_agent
    attempts = []

    async def delay(**kwargs):
        attempts.append(kwargs["execution_overrides"])
        if len(attempts) == 1:
            started.set()
            await release.wait()
            if change not in {"tools", "withdraw"}:
                raise RuntimeError("原队首准备迟到的失败")
        return await acquire(**kwargs)

    async def control(pause_id=None):
        body = ({"action": "pause", "operation_id": uuid4().hex} if pause_id is None else
                {"action": "resume", "expected_execution_id": None, "expected_pause_id": pause_id})
        return (await case.client.post("/api/v1/jobs/control", params=params, json=body)).raise_for_status().json()["data"]

    monkeypatch.setattr(service, "_acquire_execution_agent", delay)
    paused = await control()
    messages = [await _send(case, session, "原始输入")]
    if change in {"reorder", "withdraw"}:
        messages.append(await _send(case, session, "变更后优先发送"))
    tasks = [asyncio.create_task(control(paused["pause_id"]))]
    try:
        async with asyncio.timeout(10):
            await started.wait()
            if change == "reorder":
                messages.reverse()
                ordered_ids = [item["message_id"] for item in messages]
                snapshot = await jobs.list_pending(session, thread_id=thread)
                result = await case.client.put(f"{root}/threads/{thread}/pending-requests/order", json={
                    "message_ids": ordered_ids, "expected_thread_revision": snapshot.thread_revision,
                })
                assert [row["message_id"] for row in result.raise_for_status().json()["data"]["requests"]] == ordered_ids
            elif change == "withdraw":
                withdrawn = messages.pop(0)["message_id"]
                result = await case.client.post(f"{root}/threads/{thread}/pending-requests/withdraw?for_edit=true",
                                                json={"message_ids": [withdrawn]})
                assert result.raise_for_status().json()["data"]["outcomes"][withdrawn] == "withdrawn"
            elif change == "resume":
                paused = await control()
                tasks.append(asyncio.create_task(control(paused["pause_id"])))
                await _wait_until(lambda: not jobs.advancement_paused(session, thread))
            elif change == "tools":
                case.container.tool_selection_store.apply_changes(agent_id="default", changes={"read_file": (False, False)})
            else:
                config_path = case.workspace / ".bkyd/workspace.jsonc"
                config = commentjson.loads(config_path.read_text(encoding="utf-8"))
                before = case.container.config_service.get_active_snapshot().revision
                config["settings"]["workspace"]["llm"]["providers"]["primary"]["models"]["default"]["model"] = "e2e-updated"
                config_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
                await _wait_until(lambda: case.container.config_service.get_active_snapshot().revision != before)
            calls = await case.plan(session, [{"content": "已处理"} for _ in messages])
            assert case.sql(session, thread, "SELECT count(*) FROM turn_records") == [(0,)]
    finally:
        release.set()
        await asyncio.gather(*tasks)
    assert not jobs.advancement_paused(session, thread)
    for message in messages:
        await _composer_job(case, message)
    assert case.call_count(session, thread) == len(messages)
    assert len(attempts) == len(messages) + 1
    if change == "config":
        assert case.request(calls[0])["model"] == "e2e-updated"
    if change == "tools":
        assert attempts[-1]["read_file"] is False
    if change in {"reorder", "withdraw"}:
        wire = _wire_text(case.request(calls[0])["messages"])
        assert "变更后优先发送" in wire and "原始输入" not in wire


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_steer_before_first_tool_adoption_preserves_step_and_usage(
    source_case: RuntimeSourceCase, observed_inferences,
) -> None:
    case = source_case
    session = await create_session(case.client, "首个工具采用前替换")
    thread = await case.container.session_service.resolve_main_thread(session)
    first, replacement, following = await case.plan(session, [
        {"content": "旧的流式说明", **_tool_reply("test_tool", {}, "obsolete")},
        _tool_reply("test_tool", {}, "accepted"),
        {"content": "已按新指令完成"},
    ], usage={"prompt_tokens": 19, "completion_tokens": 5, "total_tokens": 24})
    # 第一帧已返回文本和工具参数，结束标记及用量尚未放行。
    phase = "model.response_frame/1"
    case.control.arm(first, phase)
    tool = replacement + ":tool-call:accepted"
    case.control.arm(tool, "agent.tool.before_invoke")
    try:
        job = await _send(case, session, "先检查")
        await asyncio.to_thread(case.control.acknowledged, first, phase, 20)
        # 不建立观察者，直接读取与重连相同的快照。流有独立的展示交付队列。
        store = case.container.message_stream_store
        stream, = [key for key, state in store._states.items() if state["session_id"] == session]

        async def snapshot_with(call_id: str, field: str):
            async with asyncio.timeout(10):
                while True:
                    frame = await store.snapshot_event(stream)
                    selected = [item for item in frame["payload"]["tool_calls"] if item["tool_call_id"] == call_id]
                    if selected and selected[0].get(field):
                        assert len(selected) == 1
                        return frame, selected[0]
                    await asyncio.sleep(0.02)

        before, obsolete = await snapshot_with(first + ":tool-call:obsolete", "arguments_complete")
        assert not obsolete.get("adopted") and not before["payload"]["tool_executions"]
        target = f"/api/v1/sessions/{session}/threads/{thread}"
        response = await case.client.post(f"{target}/messages", json={
            "operation_id": "before-tool", "message": {"content": "只按新的要求检查"},
            "run": {"delivery": "start_or_steer_turn"},
        })
        assert response.raise_for_status().json()["data"]["disposition"] == "pending_steering"
        await asyncio.to_thread(case.control.acknowledged, tool, "agent.tool.before_invoke", 20)
        after, adopted = await snapshot_with(tool, "adopted")
        assert adopted["model_call_id"] == replacement and adopted["arguments_complete"]
        assert before["event_seq"] < after["event_seq"] and before["payload"]["stream_epoch"] == after["payload"]["stream_epoch"]
        assert not any(item.get("adopted") for item in after["payload"]["tool_calls"] if item["model_call_id"] == first)
        case.control.release(tool, "agent.tool.before_invoke")
        await _job(case, job["job_id"])
        receipt = (await case.client.get(f"{target}/message-submissions/before-tool")).raise_for_status().json()["data"]["accepted"]
        assert (receipt["turn_id"], receipt["model_call_id"]) == (job["turn_id"], replacement)
        assert [step for step, _, _ in observed_inferences] == [1, 1, 2]
        _assert_model_predecessors(case, session, thread, observed_inferences)
        assert [event["operation_id"] for event in case.control.events if event["phase"] == "model.request_received"] == [
            first, replacement, following,
        ]
        for call in (replacement, following):
            wire = _wire_text(case.request(call)["messages"])
            assert "旧的流式说明" not in wire and "obsolete" not in wire and wire.count("只按新的要求检查") == 1
        assert [msg["tool_call_id"] for msg in case.request(following)["messages"] if msg["role"] == "tool"] == ["accepted"]
        invoked = [event["operation_id"] for event in case.control.events if event["phase"] == "agent.tool.before_invoke"]
        assert invoked == [replacement + ":tool-call:accepted"]
        # 本地回放只验证 Thread 收到的真实协议用量，不得计入 Provider 账单。
        assert _reported_usage(case, session, thread) == [(replacement, 19, 5), (following, 19, 5)]
        day = datetime.now(UTC).date().isoformat()
        assert not case.container.provider_usage.store.details(start_day=day, end_day=day)
    finally:
        case.control.release(tool, "agent.tool.before_invoke")
        case.control.release(first, phase)


@pytest.mark.asyncio
async def test_paused_steering_wakes_inflight_model_on_resume(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session = await create_session(case.client, "暂停期间引导在恢复后替换在途模型")
    thread = await case.container.session_service.resolve_main_thread(session)
    first, following = await case.plan(session, [{"content": "过时回复"}, {"content": "已调整"}])
    params = {"session_id": session, "thread_id": thread}
    target = f"/api/v1/sessions/{session}/threads/{thread}"
    phase = "model.response_frame/1"
    case.control.arm(first, phase)
    try:
        original = await _send(case, session, "原始要求")
        await asyncio.to_thread(case.control.acknowledged, first, phase, 20)
        paused = (await case.client.post("/api/v1/jobs/control", params=params, json={
            "action": "pause", "operation_id": uuid4().hex,
        })).raise_for_status().json()["data"]
        receipt = (await case.client.post(f"{target}/messages", json={
            "operation_id": "paused-steer", "message": {"content": "恢复后改按新要求"},
            "run": {"delivery": "start_or_steer_turn"},
        })).raise_for_status().json()["data"]
        assert receipt["disposition"] == "pending_steering"
        pending, = (await case.container.job_service.list_pending(session, thread_id=thread)).requests
        assert not pending.editable
        assert not (case.model.artifacts / (following + ".json")).exists()
        (await case.client.post("/api/v1/jobs/control", params=params, json={
            "action": "resume", "expected_execution_id": paused["execution_id"],
            "expected_pause_id": paused["pause_id"],
        })).raise_for_status()
        # 原响应始终不放行，只有恢复后真正抢占才会收到下一次请求。
        await _wait_until(lambda: (case.model.artifacts / (following + ".json")).exists(), seconds=15)
        await _job(case, original["job_id"])
        applied = (await case.client.get(f"{target}/message-submissions/paused-steer")).raise_for_status().json()["data"]["accepted"]
        assert applied["disposition"] == "applied" and applied["turn_id"] == original["turn_id"]
        wire = _wire_text(case.request(following)["messages"])
        assert wire.count("恢复后改按新要求") == 1 and "过时回复" not in wire
    finally:
        case.control.release(first, phase)


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_thread_steering_keeps_an_already_claimed_ordinary_slot(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.agents.model_call_execution import ModelCallExecution

    case = source_case
    session = await create_session(case.client, "已领取的普通消息保有执行槽")
    thread = await case.container.session_service.resolve_main_thread(session)
    first, second = await case.plan(session, [{"content": "A 已回复"}, {"content": "B 与引导一并回复"}])
    case.control.arm(first, "model.response_ready")
    entered, release = asyncio.Event(), asyncio.Event()
    prepare = ModelCallExecution._aprepare
    preparations = 0

    async def hold_second_request(instance, request):
        nonlocal preparations
        preparations += 1
        if preparations == 2:
            entered.set()
            await asyncio.wait_for(release.wait(), 30)
        return await prepare(instance, request)

    monkeypatch.setattr(ModelCallExecution, "_aprepare", hold_second_request)
    try:
        a = await _send(case, session, "A 原执行")
        await asyncio.to_thread(case.control.acknowledged, first, "model.response_ready")
        b = await _send(case, session, "B 普通 FIFO")
        assert b["disposition"] == "queued"
        case.control.release(first, "model.response_ready")
        await asyncio.wait_for(entered.wait(), 30)
        path = f"/api/v1/sessions/{session}/threads/{thread}"
        claimed = (await case.client.get(f"{path}/message-submissions/{b['operation_id']}")).raise_for_status().json()["data"]["accepted"]
        assert claimed["disposition"] == "opened" and claimed["job_id"] != a["job_id"]
        response = await case.client.post(f"{path}/messages", json={
            "operation_id": "steer-after-ordinary-claim", "message": {"content": "C 跟随合法准备点"},
            "run": {"delivery": "start_or_steer_turn"},
        })
        c = response.raise_for_status().json()["data"]
        assert c["disposition"] == "pending_steering" and c["job_id"] is None
        release.set()
        await _job(case, claimed["job_id"])
        adopted = (await case.client.get(f"{path}/message-submissions/{c['operation_id']}")).raise_for_status().json()["data"]["accepted"]
        assert adopted["disposition"] == "applied" and adopted["execution_id"] == claimed["execution_id"]
        assert adopted["assembly_id"] and adopted["turn_id"] == claimed["turn_id"]
        assert "C 跟随合法准备点" not in _wire_text(case.request(first)["messages"])
        wire = _wire_text(case.request(second)["messages"])
        assert wire.index("B 普通 FIFO") < wire.index("C 跟随合法准备点")
        assert case.sql(session, thread, "SELECT COUNT(*) FROM executions") == [(2,)]
        case.write_actual("steering-preserves-claimed-slot", {"claimed": claimed, "adopted": adopted})
    finally:
        release.set()
        case.control.release(first, "model.response_ready")


@pytest.mark.asyncio
@pytest.mark.parametrize("control_action", [None, "pause", "pause_during_prepare", "interrupt"])
@pytest.mark.parametrize("source_case", [{"managed_gateway": True, "idle_compaction": "next_activity"}], indirect=True)
async def test_thread_steering_waits_for_entire_tool_batch(
    source_case: RuntimeSourceCase, control_action: str | None, monkeypatch: pytest.MonkeyPatch, observed_inferences,
) -> None:
    case = source_case
    session_id = await create_session(case.client, "整批工具后引导")
    thread_id = await case.container.session_service.resolve_main_thread(session_id)
    fast = _tool_reply("read_file", {"path": "README.md"}, "fast-read")
    slow = _tool_reply("read_file", {"path": "README.md"}, "slow-read")
    first, following = await case.plan(session_id, [
        {"tool_calls": [*fast["tool_calls"], *slow["tool_calls"]]}, {"content": "整批收尾完成"},
    ], usage={"prompt_tokens": 19, "completion_tokens": 5, "total_tokens": 24})
    fast_tool, slow_tool = first + ":tool-call:fast-read", first + ":tool-call:slow-read"
    periods = case.container.workspace_activity_service.store

    def idle_boundary():
        with closing(periods.connection()) as connection:
            row = connection.execute(
                "SELECT boundary_id FROM thread_idle_periods WHERE session_id=? AND thread_id=?", (session_id, thread_id),
            ).fetchone()
        return row[0] if row else None

    case.control.arm(fast_tool, "test.tool_result.accepted")
    case.control.arm(slow_tool, "agent.tool.before_invoke")
    case.control.arm(slow_tool, "canonical.tool_result.before_commit")
    pausing = control_action in {"pause", "pause_during_prepare"}
    preparing, proceed = asyncio.Event(), asyncio.Event()
    if pausing:
        case.control.arm(following, "model.response_ready")
    accepted = await _send(case, session_id, "并发读取两次文件")
    try:
        await asyncio.to_thread(case.control.acknowledged, fast_tool, "test.tool_result.accepted", 20)
        case.control.release(fast_tool, "test.tool_result.accepted")
        case.control.release(slow_tool, "agent.tool.before_invoke")
        await asyncio.to_thread(case.control.acknowledged, slow_tool, "canonical.tool_result.before_commit", 20)
        params = {"session_id": session_id, "thread_id": thread_id}
        response = await case.client.get("/api/v1/jobs/control", params=params)
        assert response.status_code == 200, response.text
        execution_id = response.json()["data"]["execution_id"]
        target = f"/api/v1/sessions/{session_id}/threads/{thread_id}"
        path = f"{target}/messages"
        receipt_path = f"{target}/message-submissions/batch-steer"
        payload = {"operation_id": "batch-steer", "message": {"content": "必须等完整工具批次"},
                   "run": {"delivery": "start_or_steer_turn"}}
        result = await case.client.post(path, json=payload)
        assert result.raise_for_status().json()["data"]["disposition"] == "pending_steering"
        stopping = None
        if control_action == "interrupt":
            # 停止会排空正在提交的工具；先观察真实取消状态，再释放本测试的提交屏障。
            stopping = asyncio.create_task(case.client.post("/api/v1/jobs/control", params=params,
                json={"action": control_action, "operation_id": uuid4().hex}))
            async with asyncio.timeout(20):
                while True:
                    job = await case.client.get(f"/api/v1/jobs/{accepted['job_id']}")
                    if job.json()["data"]["status"] in {"cancelling", "cancelled"}:
                        break
                    await asyncio.sleep(0.05)
            rejected = await case.client.post(path, json={**payload, "operation_id": "after-interrupt"})
            assert rejected.status_code == 409, rejected.text
        elif pausing:
            if control_action == "pause_during_prepare":
                sessions = case.container.session_service
                admit = sessions.session_context_control_admission

                @asynccontextmanager
                async def hold_admission(*args, **kwargs):
                    # 排队等 Session 门时让暂停先提交，恢复也必须能取得同一把锁。
                    if kwargs["payload"]["kind"] in {"tool_set", "execution_request"}:
                        preparing.set()
                        await asyncio.wait_for(proceed.wait(), 20)
                    async with admit(*args, **kwargs):
                        yield

                monkeypatch.setattr(sessions, "session_context_control_admission", hold_admission)
                case.control.release(slow_tool, "canonical.tool_result.before_commit")
                await asyncio.wait_for(preparing.wait(), 20)
            stopped = await case.client.post("/api/v1/jobs/control", params=params,
                json={"action": "pause", "operation_id": uuid4().hex})
            assert stopped.status_code == 200, stopped.text
        if control_action != "interrupt":
            pending = await case.client.get(receipt_path)
            assert pending.raise_for_status().json()["data"]["accepted"]["disposition"] == "pending_steering"
        assert idle_boundary() is None
        assert not (case.model.artifacts / (following + ".json")).exists()
        proceed.set()
        case.control.release(slow_tool, "canonical.tool_result.before_commit")
        if stopping is not None:
            stopped = await asyncio.wait_for(stopping, 20)
            assert stopped.status_code == 200, stopped.text
        if pausing:
            async with asyncio.timeout(20):
                while True:
                    snapshot = (await case.client.get("/api/v1/jobs/control", params=params)).json()["data"]
                    if snapshot["state"] == "paused":
                        break
                    await asyncio.sleep(0.05)
            resumed = await case.client.post("/api/v1/jobs/control", params=params,
                json={"action": "resume", "expected_execution_id": execution_id, "expected_pause_id": snapshot["pause_id"]})
            assert resumed.status_code == 200, resumed.text
            await asyncio.to_thread(case.control.acknowledged, following, "model.response_ready", 20)
            assert "必须等完整工具批次" in _wire_text(case.request(following)["messages"])
            assert idle_boundary() is None
            saver = case.container.checkpointer
            admission = saver.execution_admission_for_job(session_id, thread_id=thread_id, job_id=accepted["job_id"])
            with (session_thread_owner_scope(MutationIntentOwner(session_id, thread_id), langgraph_thread_id=thread_id),
                  execution_admission_scope(admission, langgraph_thread_id=thread_id)):
                checkpoint = await saver.aget_tuple(build_checkpoint_config(thread_id))
                assert checkpoint is not None
                recovered = await acheckpoint_messages(saver, checkpoint)
            recovered_protocol = [
                entry for message in recovered for entry in (
                    [("tool_call", call["id"]) for call in message.tool_calls] if isinstance(message, AIMessage)
                    else [("tool_result", message.tool_call_id)] if isinstance(message, ToolMessage) else []
                )
            ]
            case.control.release(following, "model.response_ready")
        await _job(case, accepted["job_id"], "cancelled" if control_action == "interrupt" else "completed")
        expected_steps = [1] if control_action == "interrupt" else [1, 2]
        assert [step for step, _, _ in observed_inferences] == expected_steps
        assert case.call_count(session_id, thread_id) == len(expected_steps)
        _assert_model_predecessors(case, session_id, thread_id, observed_inferences)
        sent = [first] if control_action == "interrupt" else [first, following]
        assert [event["operation_id"] for event in case.control.events if event["phase"] == "model.request_received"] == sent
        assert sorted(event["operation_id"] for event in case.control.events
                      if event["phase"] == "agent.tool.before_invoke") == [fast_tool, slow_tool]
        assert _reported_usage(case, session_id, thread_id) == [(call, 19, 5) for call in sent]
        if control_action != "interrupt":
            await _wait_until(lambda: idle_boundary() == accepted["job_id"])
        final = (await case.client.get(receipt_path)).raise_for_status().json()["data"]["accepted"]
        assert final["disposition"] == ("not_applied" if control_action == "interrupt" else "applied")
        if control_action != "interrupt":
            assert (final["turn_id"], final["model_call_id"]) == (accepted["turn_id"], following)
            assert "必须等完整工具批次" not in _wire_text(case.request(first)["messages"])
            messages = case.request(following)["messages"]
            wire_protocol = [
                (index, kind, call_id) for index, message in enumerate(messages)
                for kind, call_ids in (
                    ("tool_call", [call["id"] for call in message.get("tool_calls", ())]),
                    ("tool_result", [message["tool_call_id"]] if message["role"] == "tool" else []),
                ) for call_id in call_ids
            ]
            expected = [("tool_call", "fast-read"), ("tool_call", "slow-read"),
                        ("tool_result", "fast-read"), ("tool_result", "slow-read")]
            assert [(kind, call_id) for _, kind, call_id in wire_protocol] == expected
            selected = case.sql(session_id, thread_id,
                "SELECT selected.plan_ordinal,item.semantic_kind,item.tool_call_id FROM model_calls call "
                "JOIN context_assembly_selections selected ON selected.assembly_id=call.assembly_id "
                "JOIN item_catalog item ON item.item_id=selected.ref_id "
                "WHERE call.model_call_id=? AND selected.included=1 AND selected.ref_type='canonical_item' "
                "AND item.semantic_kind IN ('tool_call','tool_result') ORDER BY selected.plan_ordinal", (following,))
            assert [(kind, call_id) for _, kind, call_id in selected] == expected
            steer_positions = [index for index, message in enumerate(messages)
                               if _wire_text(message.get("content", "")) == "必须等完整工具批次"]
            steer_position, = steer_positions
            assert wire_protocol[-1][0] < steer_position
            if pausing:
                assert recovered_protocol == expected
        case.write_actual(f"execution-steer-batch-{control_action}", {"accepted": accepted, "receipt": final})
    finally:
        case.control.release(fast_tool, "test.tool_result.accepted")
        case.control.release(slow_tool, "agent.tool.before_invoke")
        case.control.release(slow_tool, "canonical.tool_result.before_commit")
        proceed.set()
        if pausing:
            case.control.release(following, "model.response_ready")


def _wire_text(value: object) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _tool_reply(name: str, arguments: dict[str, object], call_id: str) -> dict[str, object]:
    return {"tool_calls": [{
        "index": 0, "id": call_id, "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }]}


def _team_tool_reply(name: str, arguments: dict[str, object], call_id: str) -> dict[str, object]:
    return _tool_reply("invoke_extension_tool", {"tool_name": name, "arguments": arguments}, call_id)


async def _archive_session(case: RuntimeSourceCase, session: str, kind: str) -> None:
    catalog = case.container.session_service.path_resolver.catalog_store
    snapshot = (await case.client.get("/api/v1/session-catalog/snapshot")).raise_for_status().json()["data"]
    operation_id = f"op_{uuid4().hex}"
    response = await case.client.post("/api/v1/session-catalog/operations:enqueue", json={"intents": [{
        "client_operation_id": operation_id, "client_sequence": 1, "kind": kind,
        "base_catalog_revision": snapshot["catalog_revision"], "target_node_id": session,
        "expected_revision": catalog.get_node(session).revision,
    }]})
    assert response.status_code == 202, response.text
    result = await wait_for_navigation_operation(case.client, operation_id)
    assert result["state"] == "committed", result


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True, "automatic_naming": True,
    "naming_instruction": "允许输出超过 40 列的长标题。"}], indirect=True)
async def test_automatic_name_and_suggestion_share_one_log_quota(source_case: RuntimeSourceCase) -> None:
    case = source_case
    created = (await case.client.post("/api/v1/sessions", json={})).raise_for_status().json()["data"]
    session, thread = created["session_id"], created["thread_id"]
    update = await case.client.put("/api/v1/agents/default/workspace-default-model-plan", json={"model_plan_id": "naming"})
    assert update.is_success, update.text
    automatic, chat = await case.plan(session, [{"content": "安排版本检查"}, {"content": "已记录。"}],
                                      provider_ids=("backup_1", "primary"))
    await _composer_job(case, await _send(case, session, "请记录版本检查安排。"))
    catalog = case.container.session_catalog_service
    await _wait_until(lambda: catalog.operations.node_revision(session) > 1)
    named = (await case.client.get(f"/api/v1/sessions/{session}")).raise_for_status().json()["data"]
    assert named["title"] == "安排版本检查"
    assert case.request(automatic)["model"] == "e2e-naming-model"
    assert case.request(chat)["model"] == "e2e-stub-model"
    policy = (await case.client.get(f"/api/v1/sessions/{session}/name-suggestion")).raise_for_status().json()["data"]
    assert policy == {"enabled": True, "revision": catalog.operations.node_revision(session)}

    by_call = f"/api/v1/sessions/{session}/threads/{thread}/llm-request-logs/by-model-call"
    assert (await case.client.get(f"{by_call}/{automatic}")).status_code == 200
    suggestion, = await case.plan(session, [{"content": "版本检查记录"}], provider_ids=("backup_1",))
    request_body = {
        "operation_id": f"op_{uuid4().hex}", "expected_revision": catalog.operations.node_revision(session),
    }
    endpoint = f"/api/v1/sessions/{session}/name-suggestion"
    proposed = (await case.client.post(endpoint, json=request_body)).raise_for_status().json()["data"]
    assert proposed["title"] == "版本检查记录"
    assert (await case.client.post(endpoint, json=request_body)).raise_for_status().json()["data"] == proposed
    assert case.call_count(session, thread) == 3
    assert (await case.client.get(f"{by_call}/{suggestion}")).status_code == 200
    assert (await case.client.get(f"{by_call}/{automatic}")).status_code == 404
    assert (await case.client.get(f"{by_call}/{chat}")).status_code == 200
    over_limit = "中" * 15 + "a" * 11
    long_suggestion, = await case.plan(session, [{"content": over_limit}], provider_ids=("backup_1",))
    rejected = await case.client.post(f"/api/v1/sessions/{session}/name-suggestion", json={
        "operation_id": f"op_{uuid4().hex}", "expected_revision": policy["revision"],
    })
    assert rejected.status_code == 409, rejected.text
    assert "40 显示列" in rejected.text
    assert "允许输出超过 40 列的长标题。" in _wire_text(case.request(long_suggestion)["messages"])
    case.client.headers[NAVIGATION_ACTOR_HEADER] = "user:naming-width-regression"
    rename = await submit_navigation_operation(case.client, "rename_node", target_node_id=session, name=over_limit)
    assert rename["state"] == "rejected", rename
    assert "40 显示列" in json.dumps(rename, ensure_ascii=False), rename
    assert catalog.operations.node_revision(session) == policy["revision"]
    assert (await case.client.get(f"/api/v1/sessions/{session}")).raise_for_status().json()["data"]["title"] == named["title"]


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
@pytest.mark.parametrize("release", ["dispatch", "withdraw"])
async def test_goal_does_not_claim_ahead_of_cooling_user_input(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch, release: str,
) -> None:
    case = source_case
    created = (await case.client.post("/api/v1/sessions", json={})).raise_for_status().json()["data"]
    session, thread = created["session_id"], created["thread_id"]
    jobs = case.container.job_service

    async def cooling(_input):
        return QueuedModelWait(60)

    with monkeypatch.context() as cooldown:
        cooldown.setattr(jobs, "_model_queue_wait", cooling)
        user_input = await _send(case, session, "先处理已接收的普通消息。")
        assert user_input["disposition"] == "queued" and user_input["job_id"] is None
        waiting = await case.client.get(f"/api/v1/sessions/{session}/pending-requests", params={"thread_id": thread})
        entries = waiting.raise_for_status().json()["data"]["requests"]
        assert [(entry["message_id"], entry["job_id"], entry["waiting_reason"]) for entry in entries] == [
            (user_input["message_id"], None, "等待模型恢复"),
        ]
        result = await case.client.put(f"/api/v1/sessions/{session}/goal", json=await goal_control_payload(case.client, session, {
            "objective": "等普通消息结算后再推进。",
        }))
        goal = result.raise_for_status().json()["data"]["goal"]
        assert goal["status"] == "active"
        assert case.sql(session, thread, "SELECT job_id FROM execution_queue WHERE phase='queued'") == [(None,)]
        assert case.sql(session, thread, "SELECT count(*) FROM runtime_execution_wakeups") == [(0,)]
        assert case.call_count(session, thread) == 0
        assert not await jobs.claim_idle_thread_derivation(session, thread, lambda: True)

    calls = await case.plan(session, [
        *([{"content": "已处理普通消息。"}] if release == "dispatch" else []),
        _tool_reply("manage_task", {"kind": "goal", "action": "complete"}, "call_goal_after_cooldown"),
        {"content": "目标已完成。"},
    ])
    if release == "dispatch":
        await jobs.dispatch_composer_input(session, thread)
        await _composer_job(case, user_input)
    else:
        message_id = user_input["message_id"]
        withdrawn = (await case.client.post(
            f"/api/v1/sessions/{session}/threads/{thread}/pending-requests/withdraw", json={"message_ids": [message_id]},
        )).raise_for_status().json()["data"]
        assert withdrawn["outcomes"] == {message_id: "withdrawn"}
    async with asyncio.timeout(25):
        while (await case.client.get(f"/api/v1/sessions/{session}/goal")).json()["data"]["goal"]["status"] != "complete":
            await asyncio.sleep(0.05)
    await _wait_until(lambda: case.call_count(session, thread) == len(calls))
    goal_job, = case.sql(session, thread, "SELECT job_id FROM runtime_execution_wakeups")
    await _job(case, goal_job[0])
    assert [event["operation_id"] for event in case.control.events if event["phase"] == "model.response_ready"] == list(calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
@pytest.mark.parametrize("pause_first", [True, False])
async def test_goal_claim_and_thread_pause_follow_commit_order(source_case: RuntimeSourceCase, pause_first: bool) -> None:
    case = source_case
    created = (await case.client.post("/api/v1/sessions", json={})).raise_for_status().json()["data"]
    session, thread = created["session_id"], created["thread_id"]
    target = {"session_id": session, "thread_id": thread}
    goal_call, final_call, *user_calls = await case.plan(session, [
        _tool_reply("manage_task", {"kind": "goal", "action": "complete"}, "commit-order-goal"),
        {"content": "目标完成。"},
        *([] if pause_first else [{"content": "已处理后来排队的普通消息。"}]),
    ])
    barrier = (goal_call, "model.response_ready")
    case.control.arm(*barrier)

    async def control(action: str, execution_id: str | None) -> dict:
        return (await case.client.post("/api/v1/jobs/control", params=target, json={
            "action": action, **({"operation_id": uuid4().hex} if action == "pause"
                                 else {"expected_execution_id": execution_id, "expected_pause_id": paused["pause_id"]}),
        })).raise_for_status().json()["data"]

    goal_path = f"/api/v1/sessions/{session}/goal"
    user_input = None
    try:
        if pause_first:
            paused = await control("pause", None)
            assert paused["advancement_paused"]
        goal = (await case.client.put(goal_path, json=await goal_control_payload(case.client, session, {
            "objective": "按 Thread 的暂停和领取顺序执行。",
        }))).raise_for_status().json()["data"]["goal"]
        assert goal["status"] == "active"
        if pause_first:
            assert case.sql(session, thread, "SELECT COUNT(*) FROM runtime_execution_wakeups") == [(0,)]
            assert case.sql(session, thread, "SELECT COUNT(*) FROM execution_queue") == [(0,)]
            assert case.call_count(session, thread) == 0
            assert not (await control("resume", None))["advancement_paused"]
        await asyncio.to_thread(case.control.acknowledged, *barrier, 30)
        if not pause_first:
            current = (await case.client.get("/api/v1/jobs/control", params=target)).raise_for_status().json()["data"]
            execution_id = current["execution_id"]
            paused = await control("pause", execution_id)
            assert execution_id and paused["advancement_paused"]
            user_input = await _send(case, session, "Goal 已领取，普通消息等待下一轮。")
            assert user_input["disposition"] == "queued" and user_input["job_id"] is None
            assert case.sql(session, thread, "SELECT COUNT(*) FROM runtime_execution_wakeups") == [(1,)]
            assert not (await control("resume", execution_id))["advancement_paused"]
    finally:
        case.control.release(*barrier)
    await _wait_until(lambda: case.call_count(session, thread) == 2 + len(user_calls))
    if user_input is not None:
        await _composer_job(case, user_input)
    (goal_job_id,), = case.sql(session, thread, "SELECT job_id FROM runtime_execution_wakeups")
    await _job(case, goal_job_id)
    assert (await case.client.get(goal_path)).raise_for_status().json()["data"]["goal"]["status"] == "complete"
    assert [event["operation_id"] for event in case.control.events if event["phase"] == "model.response_ready"] == [
        goal_call, final_call, *user_calls,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_late_execution_callbacks_keep_original_owner(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch, observed_inferences,
) -> None:
    case = source_case
    created = (await case.client.post("/api/v1/sessions", json={})).raise_for_status().json()["data"]
    session, thread = created["session_id"], created["thread_id"]
    tool_a, finish_a, tool_b, finish_b = await case.plan(session, [
        _tool_reply("read_file", {"path": "README.md"}, "late-owner-a"),
        {"content": "第一轮已经结算。"},
        _tool_reply("read_file", {"path": "README.md"}, "late-owner-b"),
        {"content": "第二轮用自己的工具结果完成。"},
    ])
    saver = case.container.checkpointer
    commit = saver.commit_tool_result
    delivered = {}

    class CapturedSink(ObservedCanonicalItemSink):
        async def complete_tool_result(self, completion):
            item = await super().complete_tool_result(completion)
            if completion.model_call_id == tool_a:
                admission = require_current_execution_admission(langgraph_thread_id=thread)
                delivered.update(session_id=session, thread_id=thread, job_id=admission.job_id, completion=completion)
            return item

    monkeypatch.setattr(runner, "CanonicalItemSink", CapturedSink)
    first = await _send(case, session, "第一轮调用工具。")
    await _composer_job(case, first)
    assert delivered["job_id"] == first["job_id"]
    phase = "model.response_ready"
    case.control.arm(tool_b, phase)
    try:
        second = await _send(case, session, "第二轮调用工具。")
        await asyncio.to_thread(case.control.acknowledged, tool_b, phase, 30)
        assert second["execution_id"] != first["execution_id"]
        original = saver.execution_admission_for_job(session, thread_id=thread, job_id=first["job_id"])
        before = case.sql(session, thread, "SELECT item_id,execution_id FROM item_catalog WHERE semantic_kind='tool_result'")
        result = await asyncio.to_thread(commit, **delivered)
        assert (result.item_id, original.execution_id) in before
        assert case.sql(session, thread, "SELECT item_id,execution_id FROM item_catalog WHERE semantic_kind='tool_result'") == before
        with pytest.raises(RuntimeError, match="ModelCall 不属于原 execution"):
            await asyncio.to_thread(commit, **{**delivered, "job_id": second["job_id"]})

        source_id = "late-execution-a-only"
        await asyncio.to_thread(
            saver.register_execution_source, original, source_id=source_id, message_id=source_id,
            message=internal_message_factory.build(
                kind="execution_resume", control=source_id,
                sections=(PromptSection("control_context", {"previous_execution_id": original.execution_id}),),
            ),
        )
        assert case.sql(session, thread, "SELECT execution_id FROM item_catalog WHERE item_id=?",
                        (f"item-{source_id}",)) == [(first["execution_id"],)]
    finally:
        case.control.release(tool_b, phase)
    await _composer_job(case, second)
    assert [step for step, _, _ in observed_inferences] == [1, 2, 1, 2]
    assert case.call_count(session, thread) == 4
    assert source_id not in _wire_text(case.request(finish_b)["messages"])
    previous_pairs = [item for item in case.request(finish_a)["messages"] if item["role"] == "tool"]
    current_pairs = [item for item in case.request(finish_b)["messages"] if item["role"] == "tool"]
    assert current_pairs[:-1] == previous_pairs
    assert current_pairs[-1]["tool_call_id"].endswith("late-owner-b")


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case,purpose", [
    ({"managed_gateway": True, "automatic_naming": "automatic" if purpose == "automatic" else "suggestion"}, purpose)
    for purpose in ("automatic", "suggestion", "archive")
], indirect=["source_case"])
async def test_naming_switches_and_concurrent_rename_use_the_exact_target(source_case: RuntimeSourceCase, purpose: str) -> None:
    case = source_case
    created = (await case.client.post("/api/v1/sessions", json={})).raise_for_status().json()["data"]
    session, thread = created["session_id"], created["thread_id"]
    title_path = f"/api/v1/sessions/{session}/name-suggestion"
    text = "请留存版本发布检查清单。"
    title = "版本检查清单"
    if purpose == "automatic":
        image_attachment = {
            "file_id": "inline:naming-pixel", "name": "naming-pixel.png", "content_type": "image/png",
            "data_url": "data:image/png;base64,"
                        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGMQCegBAAFsAPH6cDjBAAAAAElFTkSuQmCC",
        }
        image_call, = await case.plan(session, [{"content": "图片已收到。"}])
        image_only = (await case.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": "", "attachments": [image_attachment]}, "run": {"mode": "single_agent", "agent_id": "default"},
        }))).raise_for_status().json()["data"]
        await _composer_job(case, image_only)
        assert '"type": "image_url"' in json.dumps(case.request(image_call)["messages"])
        assert case.container.session_catalog_service.operations.node_revision(session) == 1
        assert case.call_count(session, thread) == 1
    candidates = ([{"content": title}, {"content": "已留存。"}] if purpose == "automatic"
                  else [{"content": "已留存。"}])
    providers = ("backup_1", "primary") if purpose == "automatic" else ("primary",)
    first_call, *_ = await case.plan(
        session, candidates, provider_ids=providers, origins=["internal", "turn"] if purpose == "automatic" else None,
    )
    await _composer_job(case, await _send(case, session, text))
    await _wait_until(lambda: case.container.session_catalog_service.operations.node_revision(session) > 1)
    policy = (await case.client.get(title_path)).raise_for_status().json()["data"]
    assert policy["enabled"] is (purpose != "automatic")
    body = {"operation_id": f"op_{uuid4().hex}", "expected_revision": policy["revision"]}
    if purpose == "automatic":
        response = await case.client.post(title_path, json=body)
        assert response.status_code == 409 and "未启用" in response.text
        assert case.call_count(session, thread) == 3
        assert case.request(first_call)["model"] == "e2e-naming-model"
        name_wire = _wire_text(case.request(first_call)["messages"])
        assert text in name_wire and "图片已收到" not in name_wire and "data:image" not in name_wire
        assert (await case.client.get(f"/api/v1/sessions/{session}")).json()["data"]["title"] == title
        return

    assert case.call_count(session, thread) == 1
    original_name = case.container.session_service.path_resolver.catalog_store.get_node(session).display_name
    suggestion, = await case.plan(session, [{"content": title}], provider_ids=("backup_1",))
    phase = "model.response_ready"
    case.control.arm(suggestion, phase)
    waiting = asyncio.create_task(case.client.post(title_path, json=body))
    try:
        await asyncio.to_thread(case.control.acknowledged, suggestion, phase, 10)
        case.client.headers[NAVIGATION_ACTOR_HEADER] = "user:concurrent-rename"
        if purpose == "archive":
            await _archive_session(case, session, "archive_session")
        else:
            competing = await submit_navigation_operation(case.client, "rename_node", target_node_id=session, name="另一端改名")
            assert competing["state"] == "committed", competing
    finally:
        case.control.release(suggestion, phase)
        response = await waiting
    assert response.status_code == 409
    if purpose == "suggestion":
        assert "会话已变化" in response.text
    assert case.request(suggestion)["model"] == "e2e-naming-model"
    assert text in _wire_text(case.request(suggestion)["messages"])
    current = case.container.session_service.path_resolver.catalog_store.get_node(session)
    if purpose == "archive":
        assert current.archived_at and current.display_name == original_name
        assert (await case.client.post(title_path, json=body)).status_code == 409
    else:
        assert current.display_name == "另一端改名"
    assert case.call_count(session, thread) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{
    "managed_gateway": True, "automatic_naming": "automatic", "naming_input_scope": "recent_context",
}], indirect=True)
@pytest.mark.parametrize("creation_kind", ["new_session_main", "new_child_thread"])
async def test_quick_fork_publishes_before_naming_and_uses_the_exact_cut(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch, creation_kind: str,
) -> None:
    case = source_case
    assert case.gateway_id is not None
    case.client.headers[GATEWAY_ID_HEADER] = case.gateway_id
    source = await create_session(case.client, "已人工命名的来源")
    early = "请核对早期发布流程。"
    early_reply = "早期核对完成。"
    later = "后续新增的检查范围不属于早期分支。"
    await case.plan(source, [{"content": early_reply}, {"content": "稍后补齐检查。"}])
    first = await _send(case, source, early)
    await _composer_job(case, first)
    await _composer_job(case, await _send(case, source, later))
    path = f"/api/v1/sessions/{source}"
    final_id, = case.sql(source, first["thread_id"], "SELECT final_item_id FROM turn_records WHERE turn_id=?",
                         (first["turn_id"],))[0]
    response = await case.client.get(path + "/fork-source-point", params={
        "thread_id": first["thread_id"], "item_id": final_id, "quick": True,
    })
    assert response.status_code == 200, response.text
    point = response.json()["data"]
    handler = case.container.derived_execution_service._handler
    step = handler.step
    entered = asyncio.Event()
    ready = asyncio.Event()

    async def delay_naming(handle):
        if "naming_adoption" in handle.descriptor.payload:
            entered.set()
            await ready.wait()
        return await step(handle)

    monkeypatch.setattr(handler, "step", delay_naming)
    child = creation_kind == "new_child_thread"
    request = {
        "idempotency_key": "quick-fork-naming", "mode": "view_prefix_fork", "creation_kind": creation_kind,
        "source_uri": point["source_uri"], "source_view_id": point["source_view_id"],
        "source_view_revision": point["source_view_revision"], "anchor_item_id": point["anchor_item_id"],
        "target_container_uri": point["child_container_uri" if child else "main_container_uri"],
    }
    try:
        async with asyncio.timeout(15):
            response = await case.client.post(path + "/fork-context", json={
                **request, "naming_intent": "after_publish", "branch_context": {},
            })
            assert response.status_code == 200, response.text
            fork = response.json()["data"]
            await entered.wait()
        session, thread = fork["session"]["session_id"], fork["thread_id"]
        catalog = case.container.session_service.path_resolver.catalog_store
        before = catalog.get_node(session)
        title = "早期发布流程核对"
        assert before.display_name != title and before.revision == 1
        assert case.call_count(session, thread) == 0
        call, = await case.plan(session, [{"content": title}], thread_id=thread, provider_ids=("backup_1",))
    finally:
        ready.set()
    if child:
        async with asyncio.timeout(10):
            while (await case.client.get(f"{path}/threads/{thread}/selection")).raise_for_status().json()[
                "data"
            ]["display_title"] != title:
                await asyncio.sleep(0.05)
    else:
        await _wait_until(lambda: catalog.get_node(session).display_name == title)
    request_wire = case.request(call)
    assert request_wire["model"] == "e2e-naming-model"
    naming_input = _wire_text(request_wire["messages"])
    assert early in naming_input and early_reply in naming_input and later not in naming_input
    assert catalog.get_node(source).display_name == "已人工命名的来源"
    repeat = (await case.client.post(path + "/fork-context", json={
        **request, "naming_intent": "after_publish", "branch_context": {},
    })).raise_for_status().json()["data"]
    assert repeat["thread_id"] == thread and case.call_count(session, thread) == 1
    advanced = (await case.client.post(path + "/fork-context", json={
        **request, "idempotency_key": "advanced-fork-naming",
        "creation_kind": "new_session_main", "target_container_uri": point["main_container_uri"],
    })).raise_for_status().json()["data"]
    advanced_id = advanced["session"]["session_id"]
    assert catalog.get_node(advanced_id).display_name == advanced["title"]
    assert case.call_count(advanced_id, advanced["thread_id"]) == 0
    next_call, = await case.plan(session, [{"content": "继续处理分支。"}], thread_id=thread)
    continued = (await case.client.post(f"/api/v1/sessions/{session}/threads/{thread}/messages",
        json=with_message_run_operation_id({"message": {"content": "继续处理这个分支。"}, "run": {}}),
    )).raise_for_status().json()["data"]
    await _composer_job(case, continued)
    continuation_input = _wire_text(case.request(next_call)["messages"])
    assert early in continuation_input and early_reply in continuation_input and later not in continuation_input
    assert case.call_count(session, thread) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_composer_prediction_source_uses_latest_turn_and_authoritative_final(source_case: RuntimeSourceCase) -> None:
    case = source_case
    created = (await case.client.post("/api/v1/sessions", json={"title": "预测取材"})).raise_for_status().json()["data"]
    session, thread = created["session_id"], created["thread_id"]
    saver = case.container.checkpointer
    history = saver._storage.storage
    first_text = "上一次请核对构建日志。"
    await case.plan(session, [{"content": "上一次的模型正文不进入预测。"}])
    first = await _composer_job(case, await _send(case, session, first_text))
    prior = saver.execution_admission_for_job(session, thread_id=thread, job_id=first["job_id"])
    request = "需" * 1400
    reply = "答" * 2500
    await case.plan(session, [{"content": reply}])
    second = await _composer_job(case, await _send(case, session, request))
    latest = saver.execution_admission_for_job(session, thread_id=thread, job_id=second["job_id"])
    final_id, = case.sql(session, thread, "SELECT final_item_id FROM turn_records WHERE turn_id=?", (latest.turn_id,))[0]
    source = history.read_composer_prediction_source(session, thread, turn_id=latest.turn_id, job_id=second["job_id"])
    assert source is not None
    assert [(field.name, field.text) for field in source.fields] == [
        ("previous_intent", first_text), ("question", "需" * (4096 // 3)), ("final_reply", reply),
    ]
    assert source.fields[-1].item_id == final_id
    assert history.read_composer_prediction_source(session, thread, turn_id=latest.turn_id, job_id=first["job_id"]) is None
    assert history.read_composer_prediction_source(session, thread, turn_id=prior.turn_id, job_id=first["job_id"]) is None

    root_text = "请核对工作区使用说明。"
    steer_text = "补充：只核对构建步骤。"
    final_text = "构建步骤已完成核对。"
    tool, answer = await case.plan(session, [
        _tool_reply("read_file", {"path": "README.md"}, "prediction-read"),
        {"content": final_text},
    ])
    # 工具已准入后再引导。模型尚在生成时提交会替换原请求，无法覆盖工具后的预测取材。
    read_call = f"{tool}:tool-call:prediction-read"
    phase = "agent.tool.before_invoke"
    case.control.arm(read_call, phase)
    attachment = case.workspace / "prediction-attachment-only.txt"
    attachment.write_text("这个附件正文不进入预测", encoding="utf-8")
    try:
        third = (await case.client.post(f"/api/v1/sessions/{session}/threads/{thread}/messages",
            json=with_message_run_operation_id({
                "message": {"content": root_text, "attachments": [{"file_id": attachment.name}]},
                "run": {"mode": "single_agent", "agent_id": "default"},
            }))).raise_for_status().json()["data"]
        await asyncio.to_thread(case.control.acknowledged, read_call, phase, 20)
        operation_id = f"prediction-steer-{uuid4().hex}"
        receipt = (await case.client.post(
            f"/api/v1/sessions/{session}/threads/{thread}/messages",
            json={"operation_id": operation_id, "message": {"content": steer_text},
                  "run": {"delivery": "start_or_steer_turn"}},
        )).raise_for_status().json()["data"]
        assert receipt["disposition"] == "pending_steering"
    finally:
        case.control.release(read_call, phase)
    await _composer_job(case, third)
    assert case.request(tool)
    assert [message["tool_call_id"] for message in case.request(answer)["messages"]
            if message["role"] == "tool"] == ["prediction-read"]
    source = history.read_composer_prediction_source(
        session, thread, turn_id=third["turn_id"], job_id=third["job_id"],
    )
    assert source is not None
    assert [(field.name, field.text) for field in source.fields] == [
        ("previous_intent", first_text), ("previous_intent", "需" * (4096 // 3)),
        ("previous_intent", root_text), ("question", steer_text), ("final_reply", final_text),
    ]
    assert source.fields[-2].item_id == f'item-{receipt["message_id"]}'

    assert case.gateway_id is not None
    case.client.headers[GATEWAY_ID_HEADER] = case.gateway_id
    fork_url = f"/api/v1/sessions/{session}"
    point = (await case.client.get(f"{fork_url}/fork-source-point", params={
        "mode": "full_rollout_copy", "thread_id": thread,
    })).raise_for_status().json()["data"]
    child = (await case.client.post(f"{fork_url}/fork-context", json={
        "idempotency_key": "prediction-branch", "mode": "full_rollout_copy", "creation_kind": "new_child_thread",
        "source_uri": point["source_uri"], "target_container_uri": point["child_container_uri"],
        "source_view_id": point["source_view_id"], "source_view_revision": point["source_view_revision"],
    })).raise_for_status().json()["data"]["thread_id"]
    await case.plan(session, [{"content": "只属于源 Thread 的新回复。"}])
    await _composer_job(case, await _send(case, session, "只属于源 Thread 的新增意图。"))
    child_text, child_reply = "从构建步骤继续。", "已将构建步骤整理完毕。"
    await case.plan(session, [{"content": child_reply}], thread_id=child)
    accepted = (await case.client.post(f"{fork_url}/threads/{child}/messages", json=with_message_run_operation_id({
        "message": {"content": child_text}, "run": {"mode": "single_agent", "agent_id": "default"},
    }))).raise_for_status().json()["data"]
    child_job = await _composer_job(case, accepted)
    child_source = history.read_composer_prediction_source(
        session, child, turn_id=accepted["turn_id"], job_id=child_job["job_id"],
    )
    assert child_source is not None
    assert [(field.name, field.text) for field in child_source.fields] == [
        ("previous_intent", first_text), ("previous_intent", "需" * (4096 // 3)),
        ("previous_intent", root_text), ("previous_intent", steer_text),
        ("question", child_text), ("final_reply", child_reply),
    ]

    case.sql(session, child, "DELETE FROM item_projections WHERE item_sequence=(SELECT item_sequence "
             "FROM item_catalog WHERE item_id=?)", (child_source.fields[-1].item_id,))
    with pytest.raises(RuntimeError, match="预测来源缺少 Item 文本投影.*final_reply"):
        history.read_composer_prediction_source(session, child, turn_id=accepted["turn_id"], job_id=child_job["job_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case,prediction_protocol,prediction_status,capacity", [
    ({"managed_gateway": True, "composer_predictions": True, "model_protocol": protocol,
      "fallback_protocol": protocol if status != 200 else None, "prediction_capacity": capacity},
     protocol, status, capacity)
    for protocol, status, capacity in (("chat_completions", 200, None), ("responses", 200, None),
                                       ("chat_completions", 400, None), ("responses", 200, 24_000))
], indirect=["source_case"])
async def test_composer_prediction_dispatch_shares_a_bounded_wire_request(
    source_case: RuntimeSourceCase, prediction_protocol: str, prediction_status: int,
    capacity: int | None, caplog: pytest.LogCaptureFixture,
) -> None:
    case = source_case
    caplog.set_level("DEBUG")
    opened = (await case.client.post("/api/v1/sessions", json={"title": "输入建议"})).raise_for_status().json()["data"]
    session, thread = opened["session_id"], opened["thread_id"]
    streams = case.container.message_stream_store

    async def history_position() -> TranscriptHistoryVersionDTO:
        return TranscriptHistoryVersionDTO(projection_epoch=1, history_view_revision=0)

    async with asyncio.timeout(30), aclosing(streams.thread_records(
        session_id=session, thread_id=thread, turn_stream_id=None, after_seq=0, read_history_version=history_position,
    )) as records:
        await anext(records)
        final = "资料核对已经完成，可以继续修订。" + ("答" * (capacity + 1000) if capacity else "")
        await case.plan(session, [{"content": final}], thread_id=thread)
        await _composer_job(case, await _send(case, session, "请检查备份。"))
        async for record in records:
            if isinstance(record, TranscriptSettledDTO):
                break
        assert record.prediction_event_id is not None
        suggestion = "fixture-prediction-private-suggestion"
        usage = ({"input_tokens": 19, "output_tokens": 5, "total_tokens": 24} if prediction_protocol == "responses"
                 else {"prompt_tokens": 19, "completion_tokens": 5, "total_tokens": 24})
        call, = await case.plan(session, [{"content": suggestion}], thread_id=thread, status=prediction_status, usage=usage)
        path = f"/api/v1/sessions/{session}/threads/{thread}/composer-predictions"
        payload = {"event_id": record.prediction_event_id, "request_key": uuid4().hex, "draft": ""}
        override = await case.client.post(path, json={**payload, "model_plan_id": "another-plan", "instruction": "override"})
        assert override.status_code == 422, override.text
        assert case.call_count(session, thread) == 1
        responses = await asyncio.gather(*(case.client.post(path, json=payload) for _ in range(2)))
        expected = {"status": "ready", "suggestion": suggestion} if prediction_status == 200 else {"status": "failed"}
        for response in responses:
            assert response.headers["cache-control"] == "no-store"
            assert response.raise_for_status().json()["data"] == expected
        request = case.request(call)
        messages = request.get("messages", request.get("input"))
        assert "tools" not in request or not request["tools"]
        assert not request.get("include")
        wire = json.dumps(messages, ensure_ascii=False)
        assert "请检查备份。" in wire and "资料核对已经完成，可以继续修订。" in wire
        assert "预测用户最可能继续输入的一条消息" in wire or "预测用户最可能继续输入的一条消息" in request.get("instructions", "")
        assert case.call_count(session, thread) == 2
        draft = 'fixture-private-draft：请求 "详细"\n'
        draft_suffix = " 再附一个例子。"
        if prediction_status == 200:
            draft_call, = await case.plan(session, [{"content": draft_suffix}], thread_id=thread)
            draft_request = {**payload, "request_key": uuid4().hex, "draft": draft}
            continued = (await case.client.post(path, json=draft_request)).raise_for_status().json()["data"]
            assert continued == {"status": "ready", "suggestion": draft_suffix}
            continued_wire = case.request(draft_call)
            continued_messages = continued_wire.get("messages", continued_wire.get("input"))
            assert messages[:-1] == continued_messages[:-1]
            assert request.get("instructions") == continued_wire.get("instructions")
            content = continued_messages[-1]["content"]
            assert isinstance(content, str) and content.endswith(draft)
            if capacity is not None:
                assert final not in wire
                assert "答" * 1000 in wire
                assert estimate_wire_input(continued_wire).known_tokens < capacity
                continued_messages[-1]["content"] = "当前草稿：\n" + "\0" * 4096
                assert estimate_wire_input(continued_wire).known_tokens <= capacity
            assert not any("fixture-private-draft" in json.dumps(message) for message in continued_messages[:-1])
            mismatched = await case.client.post(path, json={**draft_request, "draft": "另一个文本"})
            assert mismatched.raise_for_status().json()["data"] == {"status": "stale"}
            assert case.call_count(session, thread) == 3
        oversized = await case.client.post(path, json={**payload, "request_key": uuid4().hex, "draft": draft * 300})
        assert oversized.status_code == 422
        assert "fixture-private-draft" not in oversized.text
        by_call = f"/api/v1/sessions/{session}/threads/{thread}/llm-request-logs/by-model-call/{call}"
        assert (await case.client.get(by_call)).status_code == 404
        assert case.sql(session, thread, "SELECT model_call_id FROM model_calls WHERE model_call_id=?", (call,)) == []
        session_root = case.container.session_service.path_resolver.resolve_session_node(session)
        markers = (suggestion, "预测用户最可能继续输入的一条消息", "fixture-private-draft")
        leaking_loggers = {(entry.name, entry.lineno) for entry in caplog.records
                           if any(marker in entry.getMessage() for marker in markers)}
        assert not leaking_loggers
        if prediction_status == 200:
            assert any(f"call={call}" in entry.getMessage() and "usage=24" in entry.getMessage()
                       for entry in caplog.records if entry.name == "app.services.business.derived_execution_service")
        for product_file in session_root.rglob("*"):
            if product_file.is_file() and not product_file.is_symlink():
                raw = product_file.read_bytes()
                assert all(marker.encode() not in raw for marker in markers), product_file.relative_to(session_root)
        streams.publish_history_changed(session, thread)
        assert (await case.client.post(path, json=payload)).raise_for_status().json()["data"] == {"status": "stale"}


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True, "composer_predictions": "agent-default"}], indirect=True)
async def test_prediction_only_invalidates_the_exact_agent_default(source_case: RuntimeSourceCase) -> None:
    case = source_case
    created = (await case.client.post("/api/v1/sessions", json={"title": "预测策略"})).raise_for_status().json()["data"]
    session, thread = created["session_id"], created["thread_id"]
    streams = case.container.message_stream_store
    other_agent = next(agent for agent in case.container.config_service.list_agents() if agent != "default")

    async def history_position() -> TranscriptHistoryVersionDTO:
        return TranscriptHistoryVersionDTO(projection_epoch=1, history_view_revision=0)

    async with asyncio.timeout(30), aclosing(streams.thread_records(
        session_id=session, thread_id=thread, turn_stream_id=None, after_seq=0, read_history_version=history_position,
    )) as records:
        await anext(records)
        for agent, status in ((other_agent, "ready"), ("default", "stale")):
            await case.plan(session, [{"content": "已阅读本次检查结果。"}])
            job = await _composer_job(case, await _send(case, session, "请提取检查信息。"))
            async for record in records:
                if isinstance(record, TranscriptSettledDTO) and record.job_id == job["job_id"]:
                    break
            assert record.prediction_event_id is not None
            response_text = "请按日期整理。"
            prediction_call, = await case.plan(session, [{"content": response_text}])
            phase = "model.response_ready"
            case.control.arm(prediction_call, phase)
            path = f"/api/v1/sessions/{session}/threads/{thread}/composer-predictions"
            body = {"event_id": record.prediction_event_id, "request_key": uuid4().hex, "draft": ""}
            pending = asyncio.create_task(case.client.post(path, json=body))
            try:
                await asyncio.to_thread(case.control.acknowledged, prediction_call, phase, 3)
                update = await case.client.put(f"/api/v1/agents/{agent}/workspace-default-model-plan", json={
                    "model_plan_id": "prediction-alt",
                })
                assert update.is_success, update.text
            finally:
                case.control.release(prediction_call, phase)
                response = await pending
            expected = {"status": status, **({"suggestion": response_text} if status == "ready" else {})}
            assert response.raise_for_status().json()["data"] == expected
            assert (await case.client.post(path, json=body)).raise_for_status().json()["data"] == expected

        selector = f"/api/v1/sessions/{session}/threads/{thread}/selection"
        previous = (await case.client.get(selector)).raise_for_status().json()["data"]
        selected = await case.client.patch(selector, json={"expected_revision": previous["revision"], "model_plan_id": "thread-only"})
        assert selected.raise_for_status().json()["data"]["model_plan_id"] == "thread-only"
        foreground, = await case.plan(session, [{"content": "本轮检查已经结束。"}], provider_ids=("backup_2",))
        await _composer_job(case, await _send(case, session, "请核对剩余事项。"))
        async for record in records:
            if isinstance(record, TranscriptSettledDTO) and record.prediction_event_id is not None:
                break
        prediction, = await case.plan(session, [{"content": "请给出剩余事项列表。"}], provider_ids=("backup_1",))
        body = {"event_id": record.prediction_event_id, "request_key": uuid4().hex, "draft": ""}
        delivered = await case.client.post(path, json=body)
        assert delivered.raise_for_status().json()["data"]["status"] == "ready"
        assert case.request(foreground)["model"] == "e2e-thread-selected"
        assert case.request(prediction)["model"] == "e2e-workspace-prediction"
        await case.client.delete("/api/v1/agents/default/workspace-default-model-plan")
        async with asyncio.timeout(3):
            async for revoked in records:
                if isinstance(revoked, TranscriptSettledDTO) and revoked.job_id == record.job_id:
                    assert revoked.prediction_event_id is None
                    break
        assert (await case.client.post(path, json=body)).raise_for_status().json()["data"] == {"status": "stale"}
    assert case.call_count(session, thread) == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True, "composer_predictions": True}], indirect=True)
async def test_prediction_expiry_and_deletion_close_the_original_delivery(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    assert case.gateway_id is not None
    case.client.headers[GATEWAY_ID_HEADER] = case.gateway_id
    case.client.headers[NAVIGATION_ACTOR_HEADER] = "user:prediction-lifecycle"
    created = (await case.client.post("/api/v1/sessions", json={"title": "预测失效验收"})).raise_for_status().json()["data"]
    session, thread = created["session_id"], created["thread_id"]
    path = f"/api/v1/sessions/{session}/threads/{thread}/composer-predictions"
    streams = case.container.message_stream_store

    async def history_position() -> TranscriptHistoryVersionDTO:
        return TranscriptHistoryVersionDTO(projection_epoch=1, history_view_revision=0)

    async with asyncio.timeout(35), aclosing(streams.thread_records(
        session_id=session, thread_id=thread, turn_stream_id=None, after_seq=0, read_history_version=history_position,
    )) as records:
        await anext(records)

        async def finish_turn(question: str):
            await case.plan(session, [{"content": "这一轮已结束。"}])
            job = await _composer_job(case, await _send(case, session, question))
            async for record in records:
                if isinstance(record, TranscriptSettledDTO) and record.job_id == job["job_id"]:
                    assert record.prediction_event_id is not None
                    return {"event_id": record.prediction_event_id, "request_key": uuid4().hex, "draft": ""}
            pytest.fail("缺少实时收敛事件")

        expired = await finish_turn("已开启的预测在空闲期间继续。")
        await case.plan(session, [{"content": "请继续检查。"}])
        with monkeypatch.context() as clock:
            now = time.monotonic()
            clock.setattr(message_stream_store, "monotonic", lambda: now + 31)
            response = await case.client.post(path, json=expired)
            assert response.raise_for_status().json()["data"] == {"status": "ready", "suggestion": "请继续检查。"}
        assert case.call_count(session, thread) == 2

        source = await finish_turn("删除时仍有在途建议。")
        independent = await create_session(case.client, "独立持久任务保持执行")
        task_call, _ = await case.plan(independent, [
            _tool_reply("manage_task", {"kind": "goal", "action": "complete"}, "call_prediction_independent_goal"),
            {"content": "独立任务已完成。"},
        ])
        call, = await case.plan(session, [{"content": "删除后不可交付。"}])
        phase = "model.response_ready"
        case.control.arm(task_call, phase)
        case.control.arm(call, phase)
        pending = None
        try:
            goal_path = f"/api/v1/sessions/{independent}/goal"
            goal = await case.client.put(goal_path, json=await goal_control_payload(case.client, independent, {
                "objective": "完成独立目标并调用 manage_task。",
            }))
            goal_id = goal.raise_for_status().json()["data"]["goal"]["goal_id"]
            await asyncio.to_thread(case.control.acknowledged, task_call, phase, 10)
            pending = asyncio.create_task(case.client.post(path, json=source))
            await asyncio.to_thread(case.control.acknowledged, call, phase, 6)
            operation = await submit_navigation_operation(case.client, "delete_session", target_node_id=session, wait_for_settlement=True)
            assert operation["state"] == "committed"
            response = await pending
            assert response.raise_for_status().json()["data"] == {"status": "stale"}
            assert "删除后不可交付" not in response.text
        finally:
            case.control.release(task_call, phase)
            case.control.release(call, phase)
            if pending is not None:
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
        independent_thread = await case.container.session_service.resolve_main_thread(independent)
        jobs = case.sql(independent, independent_thread, "SELECT job_id FROM executions WHERE execution_origin='turn'")
        (goal_job_id,), = jobs
        await _job(case, goal_job_id)
        saved = (await case.client.get(goal_path)).raise_for_status().json()["data"]["goal"]
        assert (saved["goal_id"], saved["status"]) == (goal_id, "complete")
    assert case.call_count(session, thread) == 4
    assert case.call_count(independent, independent_thread) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case,idle_enabled,capacity_enabled,known_capacity", [
    ({"capacity_summary": capacity_enabled, "idle_compaction": "next_activity" if idle_enabled else None},
     idle_enabled, capacity_enabled, True)
    for idle_enabled in (False, True) for capacity_enabled in (False, True)
] + [({"capacity_summary": True, "idle_compaction": "next_activity", "unknown_capacity": True}, True, True, False)],
    indirect=["source_case"])
async def test_idle_summary_and_capacity_switches_are_independent(
    source_case: RuntimeSourceCase, idle_enabled: bool, capacity_enabled: bool, known_capacity: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    compactor = case.container.summarization_compactor
    assert compactor.policy()[1] is capacity_enabled
    runtime = compactor.idle
    assert runtime is not None
    wall, clock = datetime.now(UTC), time.monotonic()
    advance = 0
    monkeypatch.setattr(runtime, "_wall", lambda: wall + timedelta(seconds=advance))
    monkeypatch.setattr(runtime, "_monotonic", lambda: clock + advance)
    session = await create_session(case.client, "容量与静默独立")
    thread = await case.container.session_service.resolve_main_thread(session)
    path = case.container.session_service.path_resolver.resolve_thread_node(session, thread)
    (await case.client.get(f"/api/v1/sessions/{session}/bootstrap", params={"thread_id": thread})).raise_for_status()
    assert not (path / "rollout/index.sqlite").exists()

    def registered():
        with case.container.workspace_activity_service.store.connection() as connection:
            return [row[0] for row in connection.execute("SELECT boundary_id FROM thread_idle_periods WHERE thread_id=?", (thread,))]

    assert registered() == []
    await case.plan(session, [{"content": "原任务的核对要求已记录。"}])
    historic = "summary-matrix-history " * 4400
    first = await _composer_job(case, await _send(case, session, historic))
    if idle_enabled:
        await _wait_until(lambda: registered() == [first["job_id"]])
    else:
        await _wait_until(lambda: not case.container.job_service.pending_thread_settlements())
        assert registered() == []
    resumed = {"content": "已确认新的要求。"}
    expect_summary = idle_enabled and known_capacity
    calls = await case.plan(session, [resumed, {"content": "原任务必须核对。"}] if expect_summary else [resumed],
                            provider_ids=("primary", "backup_1") if expect_summary else ("primary",))
    advance = 61
    await _composer_job(case, await _send(case, session, "只回复新的检查结果。"))
    assert case.call_count(session, thread) == (3 if expect_summary else 2)
    foreground = _wire_text(case.request(calls[0])["messages"])
    assert "只回复新的检查结果。" in foreground
    if expect_summary:
        summary_request = case.request(calls[1])
        assert summary_request["model"] == "e2e-idle-summary" and not summary_request.get("tools")
        assert "This conversation has been quiet" in _wire_text(summary_request["messages"])
        assert "原任务必须核对。" in foreground and "summary-matrix-history" not in foreground
    else:
        assert "summary-matrix-history" in foreground


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True, "fallback_protocol": "responses"}], indirect=True)
async def test_manual_summary_dispatch_keeps_the_thread_plan_fallback(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session = await create_session(case.client, "普通摘要备用验证")
    thread = await case.container.session_service.resolve_main_thread(session)
    agents = case.workspace / "AGENTS.md"
    agents.write_text("# 工作区要求\n\nREGULAR_SUMMARY_ROOT\n", encoding="utf-8")
    await case.plan(session, [{"content": "确认旧任务约束。"}, {"content": "新的尾部已保留。"}], thread_id=thread)
    await _composer_job(case, await _send(case, session, "old-summary-constraint " * 500))
    await _composer_job(case, await _send(case, session, "KEEP_LATEST_TAIL_OUT_OF_SUMMARY"))
    first, fallback = await case.plan(session, [{"content": "保留旧任务约束。"}], thread_id=thread,
                                      first_attempt_failure=503)

    result = (await case.client.post(f"/api/v1/sessions/{session}/compact")).raise_for_status().json()["data"]
    assert result["status"] == "scheduled"
    registry = case.container.background_task_registry
    await _wait_until(lambda: registry.get_handle(session, result["task_id"]).status not in {"pending", "running"})
    assert registry.get_handle(session, result["task_id"]).status == "completed"
    assert case.call_count(session, thread) == 4
    for messages in (case.request(first)["messages"], case.request(fallback)["input"]):
        wire = _wire_text(messages)
        assert "old-summary-constraint" in wire and "REGULAR_SUMMARY_ROOT" in wire
        assert "KEEP_LATEST_TAIL_OUT_OF_SUMMARY" not in wire
        assert "This conversation has been quiet" not in wire


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_manual_summary_in_flight_lookup_is_scoped_to_each_child(source_case: RuntimeSourceCase) -> None:
    case = source_case
    assert case.gateway_id is not None
    case.client.headers[GATEWAY_ID_HEADER] = case.gateway_id
    session = await create_session(case.client, "同会话的独立压缩")
    main_thread = await case.container.session_service.resolve_main_thread(session)
    path = f"/api/v1/sessions/{session}"
    await case.plan(session, [{"content": "旧任务结束。"}, {"content": "新的约束已记录。"}])
    await _composer_job(case, await _send(case, session, "child-summary-history " * 400))
    await _composer_job(case, await _send(case, session, "新输入仍会保留。"))
    point = (await case.client.get(
        path + "/fork-source-point", params={"mode": "full_rollout_copy"},
    )).raise_for_status().json()["data"]
    children = []
    for index in range(2):
        fork = (await case.client.post(path + "/fork-context", json={
            "idempotency_key": f"compaction-child-{index}", "mode": "full_rollout_copy",
            "source_uri": point["source_uri"], "target_container_uri": point["child_container_uri"],
            "source_view_id": point["source_view_id"], "source_view_revision": point["source_view_revision"],
        })).raise_for_status().json()["data"]
        children.append(fork["thread_id"])
    first, second = children
    first_call, = await case.plan(session, [{"content": "首个分支保留旧任务。"}], thread_id=first)
    await case.plan(session, [{"content": "第二个分支保留旧任务。"}], thread_id=second)
    registry = case.container.background_task_registry
    phase = "model.response_ready"

    async def start(thread_id):
        result = (await case.client.post(path + "/compact", params={"thread_id": thread_id})).raise_for_status().json()["data"]
        assert result["status"] == "scheduled" and result["thread_id"] == thread_id
        return result["task_id"]

    case.control.arm(first_call, phase)
    try:
        first_task = await start(first)
        await asyncio.to_thread(case.control.acknowledged, first_call, phase, 10)
        second_task = await start(second)
        assert registry.get_handle(session, first_task).status == "running"
        assert registry.get_handle(session, second_task).status == "pending"
        assert registry.active_derived_handles(session, main_thread) == []
        for child, task in zip(children, (first_task, second_task), strict=True):
            assert [handle.task_id for handle in registry.active_derived_handles(session, child)] == [task]
        with registry._store.control(session, read_only=True) as control:
            statements = []
            control.connection.set_trace_callback(statements.append)
            assert [handle.task_id for handle in control.list_background_tasks(thread_id=second, active_only=True)] == [second_task]
            (active_query,) = statements
            plan = control.connection.execute(f"EXPLAIN QUERY PLAN {active_query}").fetchall()
            assert any("USING INDEX idx_background_tasks_active (thread_id=?" in row[3] for row in plan)
    finally:
        case.control.release(first_call, phase)
    await _wait_until(lambda: all(registry.get_handle(session, task).status == "completed" for task in (first_task, second_task)))
    assert [case.call_count(session, child) for child in children] == [1, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True, "idle_compaction": "at_deadline"}], indirect=True)
async def test_manual_summary_preempts_in_flight_idle_generation(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    compactor = case.container.summarization_compactor
    idle = compactor.idle
    assert idle is not None
    wall, tick = datetime.now(UTC), time.monotonic()
    advance = 0
    monkeypatch.setattr(idle, "_wall", lambda: wall + timedelta(seconds=advance))
    monkeypatch.setattr(idle, "_monotonic", lambda: tick + advance)
    session = await create_session(case.client, "手动压缩接手静默额度")
    thread = await case.container.session_service.resolve_main_thread(session)
    await case.plan(session, [{"content": "旧任务已核对。"}, {"content": "新要求留在原对话。"}], thread_id=thread)
    await _composer_job(case, await _send(case, session, "manual-preempts-idle " * 4400))
    tail = await _composer_job(case, await _send(case, session, "保留新的输入。"))
    periods = case.container.workspace_activity_service.store

    def is_registered():
        with closing(periods.connection()) as connection:
            row = connection.execute("SELECT boundary_id FROM thread_idle_periods WHERE session_id=? AND thread_id=?",
                                     (session, thread)).fetchone()
            return row is not None and row[0] == tail["job_id"]

    await _wait_until(is_registered)
    idle_id = idle_compaction_candidate_id(tail["job_id"])
    idle_call, manual_call = await case.plan(session, [{"content": "已失效的静默结果。"}, {"content": "手动压缩保留核对事实。"}],
                                            thread_id=thread, provider_ids=("backup_1", "primary"))
    registry = case.container.background_task_registry
    phase = "model.response_ready"
    case.control.arm(idle_call, phase)
    try:
        advance = 61
        idle._wake()
        await asyncio.to_thread(case.control.acknowledged, idle_call, phase, 10)
        assert registry.get_handle(session, idle_id).status == "running"
        manual = (await case.client.post(f"/api/v1/sessions/{session}/compact")).raise_for_status().json()["data"]
        assert manual["status"] == "scheduled" and manual["task_id"] != idle_id
        assert registry.get_handle(session, idle_id).status == "cancelled"
    finally:
        case.control.release(idle_call, phase)
    await _wait_until(lambda: registry.get_handle(session, manual["task_id"]).status not in {"pending", "running"})
    assert registry.get_handle(session, manual["task_id"]).status == "completed"
    ready = compactor.ready(MutationIntentOwner(session, thread))
    assert ready is not None and ready.apply_on_next_request and ready.frozen.task_id == manual["task_id"]
    assert compactor.ready(MutationIntentOwner(session, thread), idle_boundary_id=tail["job_id"]) is None
    assert "This conversation has been quiet" in _wire_text(case.request(idle_call))
    assert "This conversation has been quiet" not in _wire_text(case.request(manual_call))
    assert case.call_count(session, thread) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case,trigger,outcome", [
    ({"managed_gateway": True, "idle_compaction": trigger, "inherit_idle": outcome == "inherited",
      "fallback_protocol": "responses" if outcome == "fallback" else None},
     trigger, outcome)
    for trigger, outcome in (("next_activity", "ready"), ("at_deadline", "ready"), ("next_activity", "inherited"),
                             ("next_activity", "failed"), ("next_activity", "timeout"), ("next_activity", "fallback"),
                             ("next_activity", "revoked-before-adoption"),
                             ("next_activity", "re-enabled-before-adoption"),
                             ("next_activity", "staged-before-adoption"),
                             ("next_activity", "unrelated-save-before-adoption"))
], indirect=["source_case"])
async def test_idle_summary_applies_before_first_new_provider_call(
    source_case: RuntimeSourceCase, trigger: str, outcome: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    runtime = case.container.summarization_compactor.idle
    assert runtime is not None
    saver = case.container.checkpointer
    wall, tick = datetime.now(UTC), time.monotonic()
    advance = 0
    monkeypatch.setattr(runtime, "_wall", lambda: wall + timedelta(seconds=advance))
    monkeypatch.setattr(runtime, "_monotonic", lambda: tick + advance)
    opened = (await case.client.post("/api/v1/sessions", json={"title": "静默摘要"})).raise_for_status().json()["data"]
    session, thread = opened["session_id"], opened["thread_id"]
    if outcome == "inherited":
        # 在 Thread 创建后改工作区默认，静默请求应跟随新默认，主请求仍使用 Thread 原方案。
        (await case.client.put("/api/v1/agents/default/workspace-default-model-plan",
                               json={"model_plan_id": "idle-summary"})).raise_for_status()
    historical = "fixture-history-constraint " * 3500
    agents = case.workspace / "AGENTS.md"
    first_responses = [{"content": "已完成历史中的核对。"}]
    if outcome == "fallback":
        agents.write_text("# 工作区要求\n\nOLD_WORKSPACE_CSM_CONSTRAINT\n", encoding="utf-8")
        (case.workspace / "summary-evidence.txt").write_text("CLOSED_SUMMARY_TOOL_EVIDENCE", encoding="utf-8")
        first_responses.insert(0, _tool_reply("read_file", {"path": "summary-evidence.txt"}, "closed-summary-read"))
    first_calls = await case.plan(session, first_responses, thread_id=thread)
    first_job = await _composer_job(case, await _send(case, session, historical))
    periods = case.container.workspace_activity_service.store

    def boundary():
        with closing(periods.connection()) as connection:
            value = connection.execute(
                "SELECT boundary_id FROM thread_idle_periods WHERE session_id=? AND thread_id=?", (session, thread),
            ).fetchone()
        return value[0] if value is not None else None

    await _wait_until(lambda: boundary() is not None)
    summary = {"content": "原任务约束必须保留，历史核对已完成。"
               + ("保留信息。" * 180 if trigger == "next_activity" and outcome == "ready" else "")}
    answer = {"content": "继续办理新的要求。"}
    if trigger == "at_deadline":
        previous = boundary()
        await case.plan(session, [{"content": "保留当前讨论。"}], thread_id=thread)
        tail_job = await _composer_job(case, await _send(case, session, "定时摘要应保留这个较新的要求。"))
        await _wait_until(lambda: boundary() != previous)
        task_id = idle_compaction_candidate_id(boundary())
        tracker = case.container.thread_residency_tracker
        resident = tracker.snapshot(session, thread)
        assert resident.residency == "resident"
        monkeypatch.setattr(tracker, "_clock", lambda: time.monotonic() + tracker._idle_timeout_seconds + 1)
        unloaded = await tracker.sweep()
        assert any(snapshot.thread_id == thread and snapshot.generation == resident.generation for snapshot in unloaded)
        assert tracker.snapshot(session, thread).residency == "cold"
        assert idle_compaction_candidate_id(boundary()) == task_id
        summary_call, foreground_call, tool_resume_call = await case.plan(
            session, [summary, _tool_reply("read_file", {"path": "README.md"}, "adopted-summary-tool"), answer],
            thread_id=thread, provider_ids=("backup_1", "primary", "primary"),
        )
        advance = 61
        runtime._wake()
        await _wait_until(lambda: (handle := case.container.background_task_registry.get_handle(session, task_id)) is not None
                          and handle.status == "completed")
        assert tracker.snapshot(session, thread).residency == "cold"
        tail_admission = saver.execution_admission_for_job(session, thread_id=thread, job_id=tail_job["job_id"])
        before = saver.read_composer_prediction_source(session, thread, turn_id=tail_admission.turn_id,
                                                       job_id=tail_job["job_id"])
        assert before is not None
        assert "applied_summary" not in {field.name for field in before.fields}
    elif outcome == "failed":
        advance = 61
        foreground_call, summary_call = await case.plan(
            session, [answer, {"content": "idle-primary-rejected"}], thread_id=thread,
            provider_ids=("primary", "backup_1"), response_statuses=(200, 400),
        )
    elif outcome == "fallback":
        advance = 61
        agents.write_text("# 工作区要求\n\nCURRENT_WORKSPACE_CSM_CONSTRAINT\n", encoding="utf-8")
        foreground_call, summary_call, fallback_call = await case.plan(
            session, [{"content": "拒绝主请求"}, summary, answer], thread_id=thread,
            provider_ids=("primary", "backup_1", "backup_1"), response_statuses=(503, 200, 200),
        )
    else:
        advance = 61
        # 主请求先分配 call id，完成准备后才发送；静默摘要先抵达模型 transport。
        foreground_call, summary_call = await case.plan(
            session, [answer, summary], thread_id=thread, provider_ids=("primary", "backup_1"),
        )
    new_input = "新要求：仅整理核对结果。"
    phase = "model.response_ready"
    revoked = outcome in {"revoked-before-adoption", "re-enabled-before-adoption"}
    changed_config = False
    if outcome.endswith("-before-adoption"):
        original_adopt = ModelCallExecution._adopt_compaction
        config_service = case.container.config_service
        source_key = "workspace_root_mutable_override"
        source_path = f"/api/v1/config/sources/{source_key}"

        async def save_config_edit(*, enabled: bool | None):
            source = (await case.client.get(source_path)).raise_for_status().json()["data"]
            config = commentjson.loads(source["jsonc"])
            workspace = config["settings"]["workspace"]
            if enabled is None:
                workspace.setdefault("ui", {})["ignored_paths"] = ["idle-authorization-unrelated"]
            else:
                workspace["agents"]["default"]["derived_tasks"]["context_compaction"]["idle"]["enabled"] = enabled
            edit = {
                "gateway_id": source["gateway_id"], "workspace_id": source["workspace_id"], "source_key": source_key,
                "jsonc": json.dumps(config, ensure_ascii=False, indent=2) + "\n", "idempotency_key": uuid4().hex,
                "base_file_digest": source["file_digest"], "base_layer_revision": source["layer_revision"],
                "base_layer_digest": source["layer_digest"], "expected_active_revision": source["active_revision"],
                "expected_active_digest": source["active_digest"],
            }
            (await case.client.post(f"{source_path}/preflight", json=edit)).raise_for_status()
            return (await case.client.put(source_path, json=edit)).raise_for_status().json()["data"]

        async def apply_configuration_change(execution, request, context, activation, callback_id, work):
            nonlocal changed_config
            if not changed_config and work.idle_period is not None:
                if outcome == "staged-before-adoption":
                    async def require_restart(*_arguments):
                        raise ConfigRestartRequiredError("测试待重启配置", changed_sections=("agents",))

                    with monkeypatch.context() as staged:
                        staged.setattr(config_service, "_candidate_applier", require_restart)
                        saved = await save_config_edit(enabled=False)
                    assert saved["edit"]["state"] == "pending_restart"
                    assert saved["source_effective"]["agents"]["default"]["derived_tasks"]["context_compaction"]["idle"]["enabled"] is False
                else:
                    saved = await save_config_edit(enabled=False if revoked else None)
                    assert saved["edit"]["source_saved"] and not saved["status"]["restart_required"], saved["status"]
                if revoked:
                    assert config_service.idle_compaction_authorization("default") is None
                    assert config_service.get_agent_derived_tasks("default").idle_compaction.model.enabled
                if outcome == "re-enabled-before-adoption":
                    assert (await save_config_edit(enabled=True))["edit"]["state"] == "active"
                if not revoked or outcome == "re-enabled-before-adoption":
                    assert config_service.idle_compaction_authorization("default") is not None
                changed_config = True
            return await original_adopt(execution, request, context, activation, callback_id, work)

        monkeypatch.setattr(ModelCallExecution, "_adopt_compaction", apply_configuration_change)

    if outcome == "timeout":
        cancelled_id = idle_compaction_candidate_id(boundary())
        original_wait = ModelCallExecution._wait_idle_compaction
        wait_window: list[tuple[float, float, float]] = []

        async def record_wait(execution, context, work):
            deadline = work.idle_wait_until
            assert deadline is not None
            started = time.monotonic()
            try:
                return await original_wait(execution, context, work)
            finally:
                wait_window.append((started, deadline, time.monotonic()))

        monkeypatch.setattr(ModelCallExecution, "_wait_idle_compaction", record_wait)
        case.control.arm(summary_call, phase)
        case.control.arm(foreground_call, phase)
        observation_path = f"/api/v1/sessions/{session}/threads/{thread}/compaction/events"
        backend_port = integration_ports_for_file(Path(__file__)).port(12)

        async def open_observer(stack: AsyncExitStack) -> AsyncIterator[dict]:
            client = await stack.enter_async_context(httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{backend_port}", headers=case.client.headers, trust_env=False, timeout=None,
            ))
            stream = await stack.enter_async_context(client.stream("GET", observation_path))
            assert stream.status_code == 200

            async def statuses() -> AsyncIterator[dict]:
                async for line in stream.aiter_lines():
                    event = json.loads(line)
                    if event.get("event") == "compaction_status":
                        status = event["data"]
                        assert (status["session_id"], status["thread_id"]) == (session, thread)
                        yield status
            return await stack.enter_async_context(aclosing(statuses()))

        try:
            async with asyncio.timeout(25), AsyncExitStack() as first, AsyncExitStack() as second:
                observers = [await open_observer(stack) for stack in (first, second)]
                for observer in observers:
                    assert (await anext(observer))["status"] == "idle"
                send_started = time.monotonic()
                accepted = await _send(case, session, new_input)
                accepted_at = time.monotonic()
                for observer in observers:
                    status = await anext(observer)
                    assert (status["status"], status["task_id"]) == ("preparing_idle", cancelled_id)
                await first.aclose()
                await asyncio.to_thread(case.control.acknowledged, summary_call, phase, 10)
                await asyncio.to_thread(case.control.acknowledged, foreground_call, phase, 12)
                foreground_arrived = time.monotonic()
                assert (await anext(observers[1]))["status"] == "idle"
            (wait_started, deadline, wait_ended), = wait_window
            (case.artifacts_dir / "idle-timeout.json").write_text(json.dumps({
                "job_id": accepted["job_id"], "summary_call": summary_call, "foreground_call": foreground_call,
                "send_accept_seconds": accepted_at - send_started,
                "optional_wait_budget_seconds": deadline - wait_started,
                "optional_wait_seconds": wait_ended - wait_started,
                "deadline_overshoot_seconds": wait_ended - deadline,
                "post_wait_to_main_request_seconds": foreground_arrived - wait_ended,
                "send_to_main_request_seconds": foreground_arrived - send_started,
            }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            assert 0 < deadline - wait_started <= 8
            # 单独测量 asyncio 唤醒和取消的开销，主请求准备仍完整记录。
            assert 0 <= wait_ended - deadline <= 0.25
            assert accepted_at < wait_ended < foreground_arrived
        finally:
            case.control.release(foreground_call, phase)
            case.control.release(summary_call, phase)
        await _composer_job(case, accepted)
        await _wait_until(lambda: (handle := case.container.background_task_registry.get_handle(session, cancelled_id))
                          is not None and handle.status not in {"pending", "running"}, seconds=5)
        cancelled = case.container.background_task_registry.get_handle(session, cancelled_id)
        assert cancelled is not None and cancelled.status in {"cancelled", "failed"}
    else:
        resumed_job = await _composer_job(case, await _send(case, session, new_input))
    if outcome.endswith("-before-adoption"):
        assert changed_config
    if revoked:
        assert case.sql(session, thread, "SELECT applied_view_id FROM context_compaction_candidates") == [(None,)]
    summary_request = case.request(summary_call)
    assert summary_request["model"] == "e2e-idle-summary"
    assert not summary_request.get("tools")
    summary_text = _wire_text(summary_request)
    assert "fixture-history-constraint" in summary_text
    assert "This conversation has been quiet" in summary_text
    assert new_input not in summary_text
    foreground_request = case.request(foreground_call)
    assert foreground_request["model"] == "e2e-stub-model"
    resumed_text = _wire_text(foreground_request)
    assert new_input in resumed_text
    if outcome in {"failed", "timeout"} or revoked:
        assert "fixture-history-constraint" in resumed_text
        assert "idle-primary-rejected" not in resumed_text
        first_messages = case.request(first_calls[0])["messages"]
        assert foreground_request["messages"][:len(first_messages)] == first_messages
    else:
        assert "原任务约束必须保留" in resumed_text
        assert "fixture-history-constraint" not in resumed_text
        resumed_admission = saver.execution_admission_for_job(session, thread_id=thread, job_id=resumed_job["job_id"])
        after = saver.read_composer_prediction_source(session, thread, turn_id=resumed_admission.turn_id,
                                                      job_id=resumed_job["job_id"])
        assert after is not None
        fields = {field.name: field.text for field in after.fields}
        assert fields["question"] == new_input
        assert fields["final_reply"] == answer["content"]
        assert summary["content"] in fields["applied_summary"]
        assert json.dumps(fields["applied_summary"], ensure_ascii=False)[1:-1] in resumed_text
    if trigger == "at_deadline":
        assert "定时摘要应保留这个较新的要求。" in resumed_text
        assert "定时摘要应保留这个较新的要求。" not in summary_text
        resumed_messages = case.request(tool_resume_call)["messages"]
        foreground_messages = foreground_request["messages"]
        assert resumed_messages[:len(foreground_messages)] == foreground_messages
        assert any(message["role"] == "tool" and message["tool_call_id"] == "adopted-summary-tool"
                   for message in resumed_messages)
        assert case.sql(session, thread, "SELECT COUNT(*) FROM context_compaction_candidates WHERE applied_view_id IS NOT NULL") == [(1,)]

        # 在已采用摘要之前的历史切点 Fork，首次发送从该视图开始，独立计时。
        session_path = f"/api/v1/sessions/{session}"
        assert case.gateway_id is not None
        case.client.headers[GATEWAY_ID_HEADER] = case.gateway_id
        first_admission = saver.execution_admission_for_job(session, thread_id=thread, job_id=first_job["job_id"])
        (anchor,), = case.sql(session, thread, "SELECT final_item_id FROM turn_records WHERE turn_id=?", (first_admission.turn_id,))
        point = (await case.client.get(session_path + "/fork-source-point", params={
            "thread_id": thread, "item_id": anchor, "quick": True,
        })).raise_for_status().json()["data"]
        fork = (await case.client.post(session_path + "/fork-context", json={
            "idempotency_key": "idle-adopted-early-fork", "mode": "view_prefix_fork", "creation_kind": "new_session_main",
            "source_uri": point["source_uri"], "target_container_uri": point["main_container_uri"],
            "source_view_id": point["source_view_id"], "source_view_revision": point["source_view_revision"],
            "anchor_item_id": point["anchor_item_id"], "branch_context": {},
        })).raise_for_status().json()["data"]
        child, child_thread = fork["session"]["session_id"], fork["thread_id"]
        (child_call,) = await case.plan(child, [{"content": "从原历史继续。"}], thread_id=child_thread)
        await _composer_job(case, await _send(case, child, "继续早期分支。"))
        child_wire = _wire_text(case.request(child_call)["messages"])
        assert "fixture-history-constraint" in child_wire and "原任务约束必须保留" not in child_wire
        assert "定时摘要应保留这个较新的要求。" not in child_wire and new_input not in child_wire
        assert case.call_count(child, child_thread) == 1
    if outcome == "fallback":
        fallback_request = case.request(fallback_call)
        assert "input" in fallback_request
        fallback_wire = _wire_text(fallback_request)
        assert "CLOSED_SUMMARY_TOOL_EVIDENCE" in summary_text
        assert "closed-summary-read" in summary_text
        assert "CURRENT_WORKSPACE_CSM_CONSTRAINT" in resumed_text and "CURRENT_WORKSPACE_CSM_CONSTRAINT" in fallback_wire
        assert "WORKSPACE_CSM_CONSTRAINT" not in summary_text
        assert summary["content"] in fallback_wire and new_input in fallback_wire
        assert "fixture-history-constraint" not in fallback_wire
        assert len(case.sql(session, thread, "SELECT candidate_id FROM context_compaction_candidates WHERE applied_view_id IS NOT NULL")) == 1
    if outcome == "failed":
        thread_url = f"/api/v1/sessions/{session}/threads/{thread}"
        backend_port = integration_ports_for_file(Path(__file__)).port(12)
        async with asyncio.timeout(8), AsyncExitStack() as resources:
            client = await resources.enter_async_context(httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{backend_port}", headers=case.client.headers, trust_env=False, timeout=None,
            ))
            stream = await resources.enter_async_context(client.stream("GET", f"{thread_url}/compaction/events"))
            async for line in stream.raise_for_status().aiter_lines():
                event = json.loads(line)
                if event.get("event") == "compaction_status":
                    failed = event["data"]
                    break
            else:
                pytest.fail("静默摘要失败没有从原状态通道返回")
        assert failed["status"] == "failed" and failed["error"]
        notice = {"notice_ids": [f"compaction:{failed['task_id']}:{failed['attempt']}"]}
        acknowledgement = await case.client.put(f"{thread_url}/status-notices/acknowledged", json=notice)
        assert acknowledgement.raise_for_status().json()["data"]["acknowledged_ids"] == notice["notice_ids"]
        read = await case.client.post(f"{thread_url}/status-notices/state", json=notice)
        assert read.raise_for_status().json()["data"]["acknowledged_ids"] == notice["notice_ids"]
    expected_calls = 3 + 2 * (trigger == "at_deadline" or outcome == "fallback")
    assert case.call_count(session, thread) == expected_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True, "idle_compaction": "next_activity"}], indirect=True)
async def test_idle_period_ends_at_stop_archive_and_deletion(source_case: RuntimeSourceCase) -> None:
    case = source_case
    assert case.gateway_id is not None
    case.client.headers[GATEWAY_ID_HEADER] = case.gateway_id
    case.client.headers[NAVIGATION_ACTOR_HEADER] = "user:idle-period-lifecycle"
    created = (await case.client.post("/api/v1/sessions", json={"title": "静默周期生命周期"})).raise_for_status().json()["data"]
    session, thread = created["session_id"], created["thread_id"]
    path = f"/api/v1/sessions/{session}"
    store = case.container.workspace_activity_service.store

    def boundary():
        with closing(store.connection()) as connection:
            row = connection.execute(
                "SELECT boundary_id FROM thread_idle_periods WHERE session_id=? AND thread_id=?", (session, thread),
            ).fetchone()
        return row[0] if row else None

    async def settle(message: str):
        await case.plan(session, [{"content": "本轮完成。"}])
        finished = await _composer_job(case, await _send(case, session, message))
        await _wait_until(lambda: boundary() == finished["job_id"])
        return finished["job_id"]

    first = await settle("产生首个静默周期。")
    assert (await case.client.post(path + "/stop")).raise_for_status().json()["data"]["status"] == "stopped"
    assert boundary() is None
    second = await settle("显式停止之后重新活动。")
    assert second != first
    await _archive_session(case, session, "archive_session")
    assert boundary() is None
    await _archive_session(case, session, "restore_session")
    assert boundary() is None
    third = await settle("恢复归档之后才建立新周期。")
    assert third not in {first, second}
    deleted = await submit_navigation_operation(case.client, "delete_session", target_node_id=session, wait_for_settlement=True)
    assert deleted["state"] == "committed", deleted
    assert boundary() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True, "idle_compaction": "next_activity"}], indirect=True)
@pytest.mark.parametrize("successor", ["queued", "goal"])
async def test_idle_period_waits_for_successor_and_exact_submission_replay(
    source_case: RuntimeSourceCase, successor: str,
) -> None:
    case = source_case
    session = await create_session(case.client, "连续提交不产生中途静默")
    thread = await case.container.session_service.resolve_main_thread(session)
    path = f"/api/v1/sessions/{session}/messages"
    store = case.container.workspace_activity_service.store

    def idle_boundary():
        with closing(store.connection()) as connection:
            row = connection.execute(
                "SELECT boundary_id, settled_at, entered_by FROM thread_idle_periods WHERE session_id=? AND thread_id=?",
                (session, thread),
            ).fetchone()
        return tuple(row) if row else None

    payload = with_message_run_operation_id({
        "message": {"content": "等这一轮结束后处理。"},
        "run": {"mode": "single_agent", "agent_id": "default", "delivery": "after_execution"},
    })
    assert idle_boundary() is None
    if successor == "goal":
        create, first, finish, second = await case.plan(session, [
            _tool_reply("manage_task", {"kind": "goal", "action": "create", "goal": {
                "objective": "继续原 Thread 的持久任务", "token_budget": 345,
            }}, "call_idle_goal_create"),
            {"content": "用户执行完成。"},
            _tool_reply("manage_task", {"kind": "goal", "action": "complete"}, "call_idle_goal_finish"),
            {"content": "持久任务完成。"},
        ])
        phase = "model.response_ready"
        case.control.arm(first, phase)
        case.control.arm(finish, phase)
        try:
            accepted = (await case.client.post(path, json=payload)).raise_for_status().json()["data"]
            await asyncio.to_thread(case.control.acknowledged, first, phase, 10)
            assert idle_boundary() is None
            case.control.release(first, phase)
            await asyncio.to_thread(case.control.acknowledged, finish, phase, 20)
            await _job(case, accepted["job_id"])
            assert idle_boundary() is None
            (goal_job_id,), = case.sql(session, thread, "SELECT job_id FROM runtime_execution_wakeups")
            case.control.release(finish, phase)
            await _job(case, goal_job_id)
            await _wait_until(lambda: (period := idle_boundary()) is not None and period[0] == goal_job_id)
            period = idle_boundary()
            replayed = (await case.client.post(path, json=payload)).raise_for_status().json()["data"]
            assert replayed["message_id"] == accepted["message_id"]
            assert idle_boundary() == period and period[2] is None
            assert case.call_count(session, thread) == 4
            assert case.tool_result(create + ":tool-call:call_idle_goal_create")["goal_id"]
            assert "call_idle_goal_finish" in _wire_text(case.request(second))
        finally:
            case.control.release(first, phase)
            case.control.release(finish, phase)
        return
    first, second = await case.plan(session, [{"content": "首轮完成。"}, {"content": "后继完成。"}])
    phase = "model.response_ready"
    case.control.arm(first, phase)
    case.control.arm(second, phase)
    try:
        first_receipt = await _send(case, session, "先停在已封存的请求。")
        await asyncio.to_thread(case.control.acknowledged, first, phase, 10)
        queued = (await case.client.post(path, json=payload)).raise_for_status().json()["data"]
        assert (queued["disposition"], queued["job_id"]) == ("queued", None)
        assert idle_boundary() is None
        case.control.release(first, phase)
        await asyncio.to_thread(case.control.acknowledged, second, phase, 10)
        await _job(case, first_receipt["job_id"])
        assert idle_boundary() is None
        case.control.release(second, phase)
        finished = await _composer_job(case, queued)
        await _wait_until(lambda: (period := idle_boundary()) is not None and period[0] == finished["job_id"])
        period = idle_boundary()
        repeated = (await case.client.post(path, json=payload)).raise_for_status().json()["data"]
        assert repeated["message_id"] == queued["message_id"]
        assert idle_boundary() == period and period[2] is None
        assert case.call_count(session, thread) == 2
    finally:
        case.control.release(first, phase)
        case.control.release(second, phase)


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True, "idle_compaction": "next_activity"}], indirect=True)
async def test_fork_freezes_only_idle_timing_and_replays_the_published_anchor(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    assert case.gateway_id is not None
    case.client.headers[GATEWAY_ID_HEADER] = case.gateway_id
    source = await create_session(case.client, "Fork 静默时钟来源")
    path = f"/api/v1/sessions/{source}"
    point = (await case.client.get(
        path + "/fork-source-point", params={"mode": "last_completed_turn_fork"},
    )).raise_for_status().json()["data"]
    store = case.container.workspace_activity_service.store

    def period(session_id, thread_id):
        with closing(store.connection()) as connection:
            return connection.execute(
                "SELECT boundary_id, settled_at, due_at, trigger, entered_by, timer_consumed "
                "FROM thread_idle_periods WHERE session_id=? AND thread_id=?", (session_id, thread_id),
            ).fetchone()

    req = {
        "idempotency_key": "fork-idle-timing", "mode": "last_completed_turn_fork",
        "source_uri": point["source_uri"], "target_container_uri": point["child_container_uri"],
        "source_view_id": point["source_view_id"], "source_view_revision": point["source_view_revision"],
    }
    forks = case.container.session_context_fork_service
    missing_receipt: list[str] = []

    async def interrupt_after_publish(session_id, record, *, live):
        assert session_id == source and live
        missing_receipt.append(record.child_thread_id)
        assert period(source, record.child_thread_id) is None
        raise RuntimeError("fixture: Fork 已发布，静默登记前中断")

    with monkeypatch.context() as failure:
        failure.setattr(forks, "_register_fork_idle", interrupt_after_publish)
        interrupted = await case.client.post(path + "/fork-context", json=req)
        assert interrupted.status_code == 500
    (child_id,) = missing_receipt
    assert period(source, child_id) is None
    assert (await case.client.get(path + f"/threads/{child_id}/selection")).status_code == 200
    await forks.recover_thread(source, child_id)
    recovered = tuple(period(source, child_id))
    branch = (await case.client.post(path + "/fork-context", json=req)).raise_for_status().json()["data"]
    thread = branch["thread_id"]
    fork_period = tuple(period(source, thread))
    assert thread == child_id and fork_period == recovered
    child_selection = (await case.client.get(
        path + f"/threads/{thread}/selection",
    )).raise_for_status().json()["data"]
    assert child_selection["idle_timing_source"] == "fork"
    assert fork_period[2] - fork_period[1] == 60
    assert fork_period[3:] == ("next_activity", None, 0)
    repeated = (await case.client.post(path + "/fork-context", json=req)).raise_for_status().json()["data"]
    assert repeated["thread_id"] == thread
    assert tuple(period(source, thread)) == fork_period

    restored = (await case.client.patch(path + f"/threads/{thread}/selection", json={
        "expected_revision": child_selection["revision"], "use_agent_idle_timing": True,
    })).raise_for_status().json()["data"]
    assert restored["idle_timing_source"] == "agent"
    assert period(source, thread) is None
    await forks.recover_thread(source, child_id)
    assert store.thread_idle_periods.fork_timing(source, thread) is None
    assert period(source, thread) is None

    independent = (await case.client.post(path + "/fork-context", json={
        **req, "idempotency_key": "fork-target-agent-idle-timing", "use_target_idle_timing": True,
        "creation_kind": "new_session_main", "target_container_uri": point["main_container_uri"],
    })).raise_for_status().json()["data"]
    session_id, main = independent["session"]["session_id"], independent["thread_id"]
    assert store.thread_idle_periods.fork_timing(session_id, main) is None
    assert period(session_id, main)[3] == "next_activity"


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_personal_memory_reaches_workspace_without_a_thread(source_case: RuntimeSourceCase) -> None:
    case = source_case
    assert case.gateway_id is not None
    project = case.container.memory_store.create("仅项目可见")
    gateway = case.gateway_id
    headers = {"X-Local-Token": get_gateway_local_token(), "X-Backyard-Target-Gateway-Id": gateway}
    connection = GatewayTransportConnection(config_service=case.container.config_service)
    sources = PersonalSources(MemoryEvent)
    scope = LifetimeScope("personal-memory-consumer")
    sources.bind(gateway, connection, get_gateway_local_token, scope)
    try:
        async with httpx.AsyncClient(
            base_url=connection.resolve_gateway_url(), headers=headers, trust_env=False,
        ) as client:
            await _wait_until(lambda: sources.current(gateway, connection) is not None)
            created = await client.post(f"/api/gateway/agent-memory/writes/{uuid4().hex}", json={
                "action": "create", "audience": "home", "text": "个人约定",
            })
            receipt = created.raise_for_status().json()["data"]
            await _wait_until(lambda: bool((snapshot := sources.current(gateway, connection)) and snapshot[0].entries))
            view, target = sources.current(gateway, connection)
            entry, = view.entries
            assert target.gateway_id == gateway and target.connection_id is None
            assert (entry.text, entry.memory_id, entry.version) == ("个人约定", receipt["memory_id"], receipt["version"])
            assert case.container.memory_store.read_view().entries == (project,)
            withdrawn = await client.post(f"/api/gateway/agent-memory/writes/{uuid4().hex}", json={
                "action": "delete", "memory_id": receipt["memory_id"], "expected_version": receipt["version"],
            })
            withdrawn.raise_for_status()
            await _wait_until(lambda: (snapshot := sources.current(gateway, connection)) is not None and not snapshot[0].entries)
    finally:
        await scope.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True, "user_instructions": "独立家庭规则"}], indirect=True)
async def test_missing_agents_baseline_is_explained_once_on_new_turn(source_case: RuntimeSourceCase, monkeypatch) -> None:
    from app.services.infrastructure.rollout_context.runtime.detail_manifest import (
        resource_body_detail_id,
    )

    case = source_case
    session = await create_session(case.client, "新请求缺少旧项目指令正文")
    first, changed, unchanged = await case.plan(session, [{"content": "收到。"} for _ in range(3)])
    await _composer_job(case, await _send(case, session, "原项目规则"))
    first_wire = case.request(first)["messages"]
    assert "项目规则-原样保留" in _wire_text(first_wire)
    thread = await case.container.session_service.resolve_main_thread(session)
    tracker = case.container.thread_residency_tracker
    await tracker.close(session_id=session, thread_id=thread)
    assert tracker.snapshot(session, thread).residency == "cold"
    details = case.container.checkpointer._storage.assemblies
    original = details.get_context_plan_detail
    blocked = resource_body_detail_id("", sha256_jcs({"content": "项目规则-原样保留"}))
    missing = []

    def read_detail(*args, detail_ref, **kwargs):
        if detail_ref.detail_id == blocked:
            missing.append(detail_ref)
            raise KeyError(blocked)
        return original(*args, detail_ref=detail_ref, **kwargs)

    (case.workspace / "AGENTS.md").write_text("新的项目规则", encoding="utf-8")
    registry = case.container.workspace_file_resource_registry
    uri = workspace_agent_spec_display_uri(load_or_create_workspace_id(registry.workspace_root))
    await _wait_until(lambda: registry.snapshot(uri).content == "新的项目规则")
    monkeypatch.setattr(details, "get_context_plan_detail", read_detail)
    await _composer_job(case, await _send(case, session, "项目规则变化"))
    messages = case.request(changed)["messages"]
    case.write_actual("missing-source-wire", messages)
    assert missing
    assert messages[:len(first_wire)] == first_wire
    wire = _wire_text(messages)
    assert wire.count("独立家庭规则") == wire.count("新的项目规则") == wire.count("旧版本无法读取") == 1
    updated, notice = parse_source_blocks(messages[-1]["content"])
    assert (updated.source_kind, updated.representation, updated.body) == ("workspace_agents", "full", "新的项目规则")
    assert notice.source_kind == "source_gap" and updated.source_identity in notice.body
    await tracker.close(session_id=session, thread_id=thread)
    assert tracker.snapshot(session, thread).residency == "cold"
    missing.clear()
    await _composer_job(case, await _send(case, session, "规则不变"))
    assert not missing
    following = case.request(unchanged)["messages"]
    assert following[:len(messages)] == messages
    assert "旧版本无法读取" not in _wire_text(following[len(messages):])


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True, "user_instructions": "家庭规则-A"}], indirect=True)
async def test_gateway_user_instructions_follow_file_without_repeating_project(source_case: RuntimeSourceCase) -> None:
    case = source_case
    assert case.gateway_id
    session = await create_session(case.client, "个人与项目指令")
    thread = await case.container.session_service.resolve_main_thread(session)
    saver = case.container.checkpointer
    path = get_backyard_home() / "AGENTS.md"

    async def dispatch(text: str):
        call, = await case.plan(session, [{"content": "收到。"}])
        await _composer_job(case, await _send(case, session, text))
        assembly_id, = case.sql(session, thread, "SELECT assembly_id FROM model_calls WHERE model_call_id=?", (call,))[0]
        return saver.get_context_assembly(session, thread, assembly_id=assembly_id), case.request(call)["messages"]

    def matches(content: str | None) -> bool:
        token = set_current_gateway_id(case.gateway_id)
        try:
            current = saver.read_user_instructions()
            return current is not None and current[0].content == content
        finally:
            reset_current_gateway_id(token)

    first, wire = await dispatch("首轮")
    sent = _wire_text(wire)
    assert sent.index("家庭规则-A") < sent.index("项目规则-原样保留")
    path.write_text("家庭规则-B", encoding="utf-8")
    await _wait_until(lambda: matches("家庭规则-B"))
    changed, second = await dispatch("第二轮")
    assert second[:len(wire)] == wire
    delta = _wire_text(second[len(wire):])
    assert "家庭规则-B" in delta and "项目规则-原样保留" not in delta
    path.unlink()
    await _wait_until(lambda: matches(None))
    token = set_current_gateway_id(case.gateway_id)
    try:
        for old in (first, changed):
            with pytest.raises(RuntimeError, match="user-instructions-withdrawn"):
                saver.require_current_source_dispatch(old)
    finally:
        reset_current_gateway_id(token)
    cleared, third = await dispatch("撤回")
    assert third[:len(second)] == second
    stopped = _wire_text(third[len(second):])
    assert stopped.count("此来源已停止生效") == 1 and "家庭规则-" not in stopped
    assert cleared.seal_binding.prefix.state.epoch == changed.seal_binding.prefix.state.epoch
    path.write_text("", encoding="utf-8")
    await _wait_until(lambda: matches(""))
    empty, fourth = await dispatch("空文件")
    assert empty.seal_binding.prefix.state.epoch == cleared.seal_binding.prefix.state.epoch
    assert fourth[:len(third)] == third and "此来源已停止生效" not in _wire_text(fourth[len(third):])
    path.write_text("家庭规则-C", encoding="utf-8")
    await _wait_until(lambda: matches("家庭规则-C"))
    _, fifth = await dispatch("重新创建")
    assert fifth[:len(fourth)] == fourth
    restored = _wire_text(fifth[len(fourth):])
    assert restored.count("家庭规则-C") == 1 and "项目规则-原样保留" not in restored
    assert "家庭规则-A" not in restored and "家庭规则-B" not in restored


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [
    {"managed_gateway": True, "user_instructions": "已发规则A", "model_protocol": protocol}
    for protocol in ("chat_completions", "responses")
], indirect=True, ids=["chat", "responses"])
async def test_withdrawn_before_first_send_reprepares_from_confirmed_source(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session = await create_session(case.client, "发送前撤回私有指令")
    thread = await case.container.session_service.resolve_main_thread(session)
    first, abandoned, current = await case.plan(session, [
        {"content": "已收到"}, {"content": "不可发送"}, {"content": "已刷新"},
    ])
    await _composer_job(case, await _send(case, session, "首轮"))
    field = "messages" if "messages" in case.request(first) else "input"
    prior = case.request(first)[field]
    assert "已发规则A" in _wire_text(prior)
    path = get_backyard_home() / "AGENTS.md"

    async def publish(text: str) -> None:
        path.write_text(text, encoding="utf-8")
        token = set_current_gateway_id(case.gateway_id)
        try:
            await _wait_until(lambda: (view := case.container.checkpointer.read_user_instructions())
                              is not None and view[0].content == text)
        finally:
            reset_current_gateway_id(token)

    await publish("未发规则B")
    phase = "model.transport.before_invoke"
    case.control.arm(abandoned, phase)
    try:
        sent = await _send(case, session, "只保留一次的输入")
        await asyncio.to_thread(case.control.acknowledged, abandoned, phase, 30)
        await publish("最新规则C")
    finally:
        case.control.release(abandoned, phase)
    await _composer_job(case, sent)
    assert case.requests() == [case.request(first), case.request(current)]
    updated = case.request(current)[field]
    assert updated[:len(prior)] == prior
    assert "未发规则B" not in _wire_text(updated)
    assert "最新规则C" in _wire_text(updated[len(prior):])
    assert _wire_text(updated).count("只保留一次的输入") == 1
    closed, accepted = case.sql(session, thread, (
        "SELECT model_call_id, execution_id, assembly_id, provider_received, outcome FROM model_calls "
        "WHERE model_call_id IN (?, ?) ORDER BY attempt"
    ), (abandoned, current))
    assert closed[0] == abandoned and closed[3:] == (0, "interrupted")
    assert accepted[0] == current and accepted[3:] == (1, "completed")
    assert closed[1] == accepted[1] and closed[2] != accepted[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_unsent_memory_cannot_enter_replacement_or_cold_followup(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session = await create_session(case.client, "发送前删除记忆")
    store = case.container.memory_store
    historical = store.create("已被模型收到的偏好N")
    first, abandoned, current, following = await case.plan(session, [
        {"content": "已收到"}, {"content": "不可发送"}, {"content": "已更新"}, {"content": "继续"},
    ])
    await _composer_job(case, await _send(case, session, "第一轮"))
    prior = case.request(first)["messages"]
    assert historical.text in _wire_text(prior)
    private = store.create("不得发送的私有偏好M")
    phase = "model.transport.before_invoke"
    case.control.arm(abandoned, phase)
    try:
        sent = await _send(case, session, "刷新记忆")
        await asyncio.to_thread(case.control.acknowledged, abandoned, phase, 30)
        for entry in (private, historical):
            store.edit(entry.memory_id, expected_version=entry.version, text=None)
    finally:
        case.control.release(abandoned, phase)
    await _composer_job(case, sent)
    updated = case.request(current)["messages"]
    assert updated[:len(prior)] == prior
    assert _wire_text(updated[len(prior):]).count("已停止生效") == 1
    await case.container.thread_residency_tracker.close(session_id=session)
    await _composer_job(case, await _send(case, session, "冷重开"))
    reopened = case.request(following)["messages"]
    assert reopened[:len(updated)] == updated
    assert "已停止生效" not in _wire_text(reopened[len(updated):])
    assert private.text not in _wire_text(reopened)
    assert case.requests() == [case.request(call) for call in (first, current, following)]


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [
    {"managed_gateway": True, "user_instructions": "仅首次派发可见", "model_protocol": protocol}
    for protocol in ("chat_completions", "responses")
], indirect=True, ids=["chat", "responses"])
async def test_transport_retry_rechecks_withdrawn_user_instructions(
    source_case: RuntimeSourceCase, execution_projections,
) -> None:
    case = source_case
    assert case.gateway_id
    session = await create_session(case.client, "传输重试前撤回用户指令")
    call, = await case.plan(session, [{"content": ""}], status=503)
    phase = "model.response_ready"
    case.control.arm(call, phase)
    try:
        accepted = await _send(case, session, "核对重试使用的指令")
        await asyncio.to_thread(case.control.acknowledged, call, phase, 30)
        assert "仅首次派发可见" in _wire_text(case.request(call))
        owner, = execution_projections
        cache = owner()
        assert cache is not None and cache.retained_bytes > 0
        (get_backyard_home() / "AGENTS.md").unlink()
        token = set_current_gateway_id(case.gateway_id)
        try:
            await _wait_until(lambda: (current := case.container.checkpointer.read_user_instructions())
                              is not None and current[0].content is None)
        finally:
            reset_current_gateway_id(token)
    finally:
        case.control.release(call, phase)
    failed = await _job(case, accepted["job_id"], "failed")
    received = [event["operation_id"] for event in case.control.events if event["phase"] == "model.request_received"]
    assert received == [call]
    assert "user-instructions-withdrawn" in failed["error_message"]
    assert cache.retained_bytes == 0



@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_bundled_memory_agent_uses_skill_and_writes_without_approval(source_case: RuntimeSourceCase) -> None:
    case = source_case
    title = "记忆助手"
    created = await case.client.post("/api/v1/sessions", json={"title": title, "agent_id": "memory"})
    selected = created.raise_for_status().json()["data"]
    session = selected["session_id"]
    target = thread_resource_uri(case.container.workspace_id, session, selected["thread_id"])
    body = "工作区约定：每次发布自动化产物前检查版本。"
    user = f"记住这条约定，并每周一早上九点提醒我核对记录。{body}"
    configuration = {
        "name": "每周核对记录",
        "trigger": {"type_id": "builtin.cron", "version": "1", "expression": "0 9 * * 1",
                    "timezone": "Asia/Shanghai"},
        "condition": {"type_id": "builtin.always", "version": "1"},
        "context": {"type_id": "builtin.literal", "version": "1", "mode": "event", "content": "请核对工作区记录。"},
        "action": {"type_id": "builtin.runtime_source", "version": "1", "target_uri": target,
                   "delivery_mode": "context_only"},
        "policies": {"completion": "continuous", "misfire": "skip", "match_mode": "each_match"},
    }
    skill, write, read, history, list_tasks, schedule, final = await case.plan(session, [
        _tool_reply("skill_load", {"name": "agent-memory"}, "memory-skill"),
        _tool_reply("invoke_extension_tool", {"tool_name": "manage_memory", "arguments": {
            "action": "create", "text": body,
        }}, "memory-create"),
        _tool_reply("invoke_extension_tool", {"tool_name": "read_memory", "arguments": {}}, "memory-read"),
        _tool_reply("invoke_extension_tool", {"tool_name": "read_thread_evidence", "arguments": {
            "query": {"mode": "recent", "limit": 4},
        }}, "memory-history"),
        _tool_reply("manage_task", {"kind": "persistent_task", "action": "list"}, "memory-task-list"),
        _tool_reply("manage_task", {"kind": "persistent_task", "action": "create", "configuration": configuration},
                    "memory-schedule"),
        {"content": "已保存并核对来源。"},
    ])
    job_id = (await _send(case, session, user, agent_id="memory"))["job_id"]
    expected_target = {"gateway_id": case.gateway_id, "workspace_id": case.container.workspace_id, "connection_id": None}
    store = case.container.memory_store
    await _job(case, job_id)
    saved, = store.published_view.entries
    assert saved.text == body
    assert case.tool_result(skill + ":tool-call:memory-skill")["status"] == "loaded"
    receipt = case.tool_result(write + ":tool-call:memory-create")
    assert receipt["operation_id"]
    assert receipt == {
        "status": "committed", "operation_id": receipt["operation_id"], "target": expected_target,
        "memory_id": saved.memory_id, "version": saved.version,
    }
    listed, = case.tool_result(read + ":tool-call:memory-read")["entries"]
    assert listed == {"memory_id": saved.memory_id, "version": saved.version, "text": body, "target": expected_target}
    evidence, = case.tool_result(history + ":tool-call:memory-history")["items"]
    assert evidence["role"] == "user" and evidence["text"] == user
    assert case.tool_result(list_tasks + ":tool-call:memory-task-list") == {"thread_uri": target, "tasks": []}
    scheduled = case.tool_result(schedule + ":tool-call:memory-schedule")
    task = await case.client.get(f"/api/v1/persistent-tasks/{scheduled['task_id']}")
    saved_task = task.raise_for_status().json()["data"]
    assert saved_task["configuration"]["action"]["target_uri"] == thread_resource_uri(
        case.container.workspace_id, session, selected["thread_id"], gateway_authority=case.gateway_id,
    )
    assert saved_task["configuration"]["trigger"]["expression"] == "0 9 * * 1"
    assert "保留提取结果的来源，不得通过手工写入改变来源或受众" in _wire_text(case.request(final)["messages"])


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_memory_removal_and_correction_share_one_visible_update(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session = await create_session(case.client, "同时删除与更正记忆")
    store = case.container.memory_store
    removed = store.create("从前使用紫色")
    changed = store.create("从前使用绿色")
    survivor = store.create("继续使用橙色")

    async def dispatch(target: str, message: str):
        call, = await case.plan(target, [{"content": "收到。"}])
        await _composer_job(case, await _send(case, target, message))
        return case.request(call)["messages"]

    first = await dispatch(session, "第一次")
    assert all(entry.text in _wire_text(first) for entry in (removed, changed, survivor))
    store.edit(removed.memory_id, expected_version=removed.version, text=None)
    store.edit(changed.memory_id, expected_version=changed.version, text="改用蓝色")
    second = await dispatch(session, "观察两项变化")
    assert second[:len(first)] == first
    delta = _wire_text(second[len(first):])
    assert "改用蓝色" in delta and changed.text not in delta
    assert "已停止生效" in delta and removed.memory_id in delta and removed.text not in delta

    # 冷开并再次局部撤回，不能把上次的停用名单当成有效记忆。
    await case.container.thread_residency_tracker.close(session_id=session)
    store.edit(survivor.memory_id, expected_version=survivor.version, text=None)
    third = await dispatch(session, "再撤回一项")
    assert third[:len(second)] == second
    delta = _wire_text(third[len(second):])
    assert survivor.memory_id in delta and removed.memory_id not in delta
    assert delta.count("已停止生效") == 1 and "改用蓝色" not in delta
    # 原会话仍发送完整历史，自动提取只拿真实对话，不能把已停用的来源当成用户偏好。
    extract, derived, _ = await case.plan(session, [
        _tool_reply("invoke_extension_tool", {"tool_name": "extract_thread_memory", "arguments": {}}, "after-removal"),
        {"content": "[]"},
        {"content": "没有新记忆。"},
    ])
    await _composer_job(case, await _send(case, session, "检查本次对话"))
    assert case.request(extract)["messages"][:len(third)] == third
    evidence = json.loads(case.request(derived)["messages"][0]["content"])
    assert set(evidence.values()) == {"再撤回一项", "收到。", "检查本次对话"}
    assert case.tool_result(extract + ":tool-call:after-removal")["candidate_count"] == 0
    fresh = _wire_text(await dispatch(await create_session(case.client, "无旧记忆的会话"), "全新输入"))
    assert "改用蓝色" in fresh and "已停止生效" not in fresh
    assert removed.memory_id not in fresh and survivor.memory_id not in fresh


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True, "fallback_protocol": "responses"}], indirect=True)
async def test_published_memory_is_deactivated_once_after_cold_reopen(
    source_case: RuntimeSourceCase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session = await create_session(case.client, "记忆来源撤回")
    thread = await case.container.session_service.resolve_main_thread(session)
    saver = case.container.checkpointer
    assert case.gateway_id is not None

    async def personal_write(payload):
        connection = GatewayTransportConnection(config_service=case.container.config_service)
        headers = {"X-Local-Token": get_gateway_local_token(), "X-Backyard-Target-Gateway-Id": case.gateway_id}
        async with httpx.AsyncClient(base_url=connection.resolve_gateway_url(), headers=headers, trust_env=False) as client:
            response = await client.post(f"/api/gateway/agent-memory/writes/{uuid4().hex}", json=payload)
        receipt = response.raise_for_status().json()["data"]
        gateway = set_current_gateway_id(case.gateway_id)
        try:
            await _wait_until(lambda: any(
                item.target.workspace_id is None and item.memory_id == receipt["memory_id"]
                for item in saver.read_memory_view().entries
            ) == (payload["action"] == "create"))
        finally:
            reset_current_gateway_id(gateway)
        return receipt

    async def dispatch(prompt: str, *, first_attempt_failure: int | None = None):
        call_ids = await case.plan(session, [{"content": "收到。"}], first_attempt_failure=first_attempt_failure)
        await _composer_job(case, await _send(case, session, prompt))
        assembly_id, = case.sql(session, thread,
            "SELECT assembly_id FROM model_calls WHERE model_call_id=?", (call_ids[0],))[0]
        snapshot = saver.get_context_assembly(session, thread, assembly_id=assembly_id)
        return snapshot, [case.request(call) for call in call_ids]

    store = case.container.memory_store
    other = tmp_path / "other"
    other.mkdir()
    with closing(AgentMemoryStore.workspace(other, load_or_create_workspace_id(other))) as other_store:
        saved = store.create("可撤回的记忆正文")
        retained = store.create("继续有效的工作区记忆")
        hidden = other_store.create("其它工作区的私有记忆")
        first, (request,) = await dispatch("第一轮，检查来源。")
        wire = request["messages"]
        sent = _wire_text(wire)
        assert saved.text in sent and retained.text in sent and hidden.text not in sent
        assert first.seal_binding.root is None or all(
            source.source_identity != "agent-memory" for source in first.seal_binding.root.sources
        )

        extra = store.create("随后增加的记忆")
        preference = "只在第二轮有效的个人约定"
        personal = await personal_write({"action": "create", "audience": "home", "text": preference})
        unaffected = await personal_write({"action": "create", "audience": "home", "text": "另一条仍生效的个人约定"})
        added, (next_request,) = await dispatch("第二轮，检查正常追加。")
        next_wire = next_request["messages"]
        initial = first.seal_binding.prefix.state
        assert added.seal_binding.prefix.state.epoch == initial.epoch
        assert next_wire[:len(wire)] == wire and extra.text in _wire_text(next_wire)
        assert preference in _wire_text(next_wire)

        tracker = case.container.thread_residency_tracker
        route = MemoryRoute(target=MemoryTarget(gateway_id=case.gateway_id), entry_gateway_id=case.gateway_id, registration_id=None)
        mutation = MemoryMutation(action="update", memory_id=personal["memory_id"],
                                  expected_version=personal["version"], text="尚未收到回执的修改")
        operation = uuid4().hex
        assert store.begin_delivery(operation, "pending-update", route,
                                    origin_workspace_id=case.container.workspace_id, mutation=mutation)
        await tracker.close(session_id=session)
        _, (pending,) = await dispatch("一条个人记忆尚未查到修改回执。")
        change = _wire_text(pending["messages"][len(next_wire):])
        assert "暂时不可用" in change and personal["memory_id"] in change
        assert "仍有效" in change and unaffected["memory_id"] in change
        assert "已停止生效" not in change and preference not in change and mutation.text not in change
        store.reject_personal_edit(operation, case.gateway_id, personal["memory_id"])
        await tracker.close(session_id=session)
        _, (rejected,) = await dispatch("修改已被明确拒绝。")
        next_wire = rejected["messages"]
        assert preference in _wire_text(next_wire[len(pending["messages"]):])
        current = PersonalSources.current

        def disconnected(sources, gateway, connection):
            return None if sources._event_type is MemoryEvent else current(sources, gateway, connection)

        with monkeypatch.context() as offline:
            offline.setattr(PersonalSources, "current", disconnected)
            await tracker.close(session_id=session)
            _, (missing,) = await dispatch("仅个人记忆失联。")
            change = _wire_text(missing["messages"][len(next_wire):])
            assert "暂时不可用" in change and personal["memory_id"] in change
            assert retained.memory_id in change and "仍有效" in change
            assert "已停止生效" not in change and preference not in change and retained.text not in change
            await tracker.close(session_id=session)
            _, (repeated,) = await dispatch("保持断线。")
            assert "暂时不可用" not in _wire_text(repeated["messages"][len(missing["messages"]):])
        await tracker.close(session_id=session)
        added, (restored,) = await dispatch("重新接通个人记忆。")
        next_wire = restored["messages"]
        assert preference in _wire_text(next_wire[len(repeated["messages"]):])

        await personal_write({"action": "delete", "memory_id": personal["memory_id"], "expected_version": personal["version"]})
        gateway = set_current_gateway_id(case.gateway_id)
        try:
            with pytest.raises(RuntimeError, match="memory-source-withdrawn"):
                saver.require_current_source_dispatch(added)
        finally:
            reset_current_gateway_id(gateway)
        store.edit(saved.memory_id, expected_version=saved.version, text=None)
        session_path = f"/api/v1/sessions/{session}"
        point = (await case.client.get(
            session_path + "/fork-source-point", params={"mode": "full_rollout_copy"},
        )).raise_for_status().json()["data"]
        fork = (await case.client.post(session_path + "/fork-context", json={
            "source_uri": point["source_uri"],
            "source_view_id": point["source_view_id"], "source_view_revision": point["source_view_revision"],
            "target_container_uri": point["child_container_uri"],
            "creation_kind": "new_child_thread", "mode": "full_rollout_copy", "relationship": "detached",
            "idempotency_key": "memory-withdrawn-cold-fork",
        })).raise_for_status().json()["data"]
        child = fork["thread_id"]
        child_call, = await case.plan(session, [{"content": "子 Thread 已继续。"}], thread_id=child)
        submitted = await case.client.post(f"{session_path}/threads/{child}/messages", json=with_message_run_operation_id({
            "message": {"content": "从已撤回记忆的历史创建新分支。"}, "run": {},
        }))
        await _composer_job(case, submitted.raise_for_status().json()["data"])
        child_wire = _wire_text(case.request(child_call)["messages"])
        assert saved.text not in child_wire and hidden.text not in child_wire and preference not in child_wire
        assert retained.text in child_wire and extra.text in child_wire

        await tracker.close(session_id=session)
        assert tracker.snapshot(session, thread).residency == "cold"
        after, (latest, fallback) = await dispatch("第三轮，检查撤回后的来源。", first_attempt_failure=503)
        rebuilt = after.seal_binding.prefix.state
        assert rebuilt.epoch == initial.epoch
        assert latest["messages"][:len(next_wire)] == next_wire
        for remaining in (_wire_text(latest["messages"]), _wire_text(fallback["input"])):
            assert saved.text in remaining and hidden.text not in remaining and preference in remaining
            assert retained.text in remaining and extra.text in remaining
            assert remaining.count("已停止生效") == 1
        notice = _wire_text(latest["messages"][len(next_wire):])
        assert saved.memory_id in notice and personal["memory_id"] in notice
        assert all(body not in notice for body in (saved.text, retained.text, extra.text, preference))
        await tracker.close(session_id=session)
        # 503 后主模型仍在冷却，沿用已接收上次更新的备用 Responses 目标。
        again, = await case.plan(session, [{"content": "收到。"}], provider_ids=("backup_1",))
        await _composer_job(case, await _send(case, session, "第四轮，继续。"))
        assert _wire_text(case.request(again)["input"]).count("已停止生效") == 1
        assert canonical_json_bytes(saver.get_context_assembly(
            session, thread, assembly_id=first.assembly_id,
        ).to_dict()) == canonical_json_bytes(first.to_dict())


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_warm_model_requests_with_published_memory_view(source_case: RuntimeSourceCase, perf) -> None:
    case = source_case
    session = await create_session(case.client, "记忆视图交互预算")
    store = case.container.memory_store
    memory = "已发布固定记忆"
    for index in range(32):
        store.create(f"{memory} {index:02d} " + "x" * 320)
    view = store.published_view
    assert len(view.entries) == 32
    workload = {"memory_entries": len(view.entries), "memory_text_bytes": sum(
        len(entry.text.encode()) for entry in view.entries
    )}
    for attempt in range(21):
        call_id, = await case.plan(session, [{"content": "收到。"}])
        with perf.stage("memory.interaction.warm" if attempt else "memory.interaction.first", workload=workload) as stats:
            started_at = time.monotonic()
            response = await case.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
                "message": {"content": f"记录接收时间 {attempt}。"}, "run": {"mode": "single_agent", "agent_id": "default"},
            }))
            api_ms = (time.monotonic() - started_at) * 1000
            await _composer_job(case, response.raise_for_status().json()["data"])
            provider_ready, = (event["at"] for event in case.control.events if
                               event["operation_id"] == call_id and event["phase"] == "model.response_ready")
            assert started_at <= provider_ready
            stats.update(sample=attempt, model_call_id=call_id, request_id=response.headers["X-Request-ID"],
                         api_ms=api_ms, provider_ready_ms=(provider_ready - started_at) * 1000)
        assert _wire_text(case.request(call_id)["messages"]).count(memory) == len(view.entries)


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_recent_memory_extraction_commits_only_new_inputs(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    assert case.gateway_id is not None
    session = await create_session(case.client, "近期记忆")
    thread = await case.container.session_service.resolve_main_thread(session)
    workspace_id = case.container.workspace_id
    source = MemorySource(case.gateway_id, workspace_id, session, thread)
    preference = "用户希望代码注释使用中文"

    extract, derived, repeat, final = await case.plan(session, [
        _tool_reply("invoke_extension_tool", {"tool_name": "extract_thread_memory", "arguments": {}}, "memory-extract"),
        {"content": json.dumps([{"key": "comment-language", "text": preference, "evidence": ["user_1"]}])},
        _tool_reply("invoke_extension_tool", {"tool_name": "extract_thread_memory", "arguments": {}}, "memory-repeat"),
        {"content": "已记录"},
    ])
    await _composer_job(case, await _send(case, session, "以后请用中文写代码注释"))
    assert case.tool_result(extract + ":tool-call:memory-extract") == {
        "status": "committed", "revision": 1, "candidate_count": 1,
    }
    assert case.tool_result(repeat + ":tool-call:memory-repeat") == {"status": "unchanged", "revision": 1}
    first_request = case.request(derived)
    assert not first_request.get("tools")
    assert json.loads(first_request["messages"][0]["content"]) == {"user_1": "以后请用中文写代码注释"}
    repeat_return, = [message for message in case.request(final)["messages"]
                      if message.get("tool_call_id") == "memory-repeat"]
    assert json.loads(repeat_return["content"])["result"] == {"status": "unchanged", "revision": 1}

    with closing(AgentMemoryStore.workspace(case.workspace, workspace_id)) as store:
        previous = store.extraction_receipt(source)
        view = store.read_view()
        assert [entry.text for entry in view.entries] == [preference]
        assert case.container.memory_store.published_view == view

        next_extract, next_derived, _ = await case.plan(session, [
            _tool_reply("invoke_extension_tool", {"tool_name": "extract_thread_memory", "arguments": {}}, "memory-empty"),
            {"content": "[]"},
            {"content": "没有新的长期偏好"},
        ])
        await _composer_job(case, await _send(case, session, "这轮只是临时检查"))
        assert case.tool_result(next_extract + ":tool-call:memory-empty") == {
            "status": "committed", "revision": 2, "candidate_count": 0,
        }
        evidence = json.loads(case.request(next_derived)["messages"][0]["content"])
        assert set(evidence.values()) == {"以后请用中文写代码注释", "已记录", "这轮只是临时检查"}
        assert store.extraction_receipt(source).input_id != previous.input_id
        assert store.read_view() == view

        session_path = f"/api/v1/sessions/{session}"
        logs_path = session_path + "/llm-request-logs"
        main_requests = f"{session_path}/threads/{thread}/llm-request-logs/by-model-call"
        assert (await case.client.get(f"{main_requests}/{derived}")).status_code == 404
        memory_match = (await case.client.get(f"{main_requests}/{next_derived}")).raise_for_status().json()["data"]
        memory_name = memory_match["reference"]["file_name"]
        memory_log = (await case.client.get(f"{logs_path}/{memory_name}")).raise_for_status().json()["data"]
        assert memory_log["request"]["task_type"] == "memory_extraction"
        point = (await case.client.get(
            session_path + "/fork-source-point", params={"mode": "full_rollout_copy"},
        )).raise_for_status().json()["data"]
        fork = await case.client.post(session_path + "/fork-context", json={
            "source_uri": point["source_uri"],
            "source_view_id": point["source_view_id"], "source_view_revision": point["source_view_revision"],
            "target_container_uri": point["child_container_uri"],
            "creation_kind": "new_child_thread", "mode": "full_rollout_copy",
            "idempotency_key": "memory-source-deletion-child",
        })
        assert fork.status_code == 200, fork.text
        child = fork.json()["data"]["thread_id"]
        child_path = f"{session_path}/threads/{child}"
        child_source = MemorySource(case.gateway_id, workspace_id, session, child)
        child_preference = "子 Thread 的工作约定"
        child_extract, child_derived, _ = await case.plan(session, [
            _tool_reply("invoke_extension_tool", {"tool_name": "extract_thread_memory", "arguments": {}}, "child-memory"),
            {"content": json.dumps([{"key": "child", "text": child_preference, "evidence": ["user_1"]}])},
            {"content": "已登记子 Thread 约定"},
        ], thread_id=child)
        accepted = await case.client.post(child_path + "/messages", json=with_message_run_operation_id({
            "message": {"content": child_preference}, "run": {},
        }))
        await _composer_job(case, accepted.raise_for_status().json()["data"])
        assert case.tool_result(child_extract + ":tool-call:child-memory")["candidate_count"] == 1
        child_match = (await case.client.get(
            f"{child_path}/llm-request-logs/by-model-call/{child_derived}",
        )).raise_for_status().json()["data"]
        child_name = child_match["reference"]["file_name"]
        child_log = (await case.client.get(f"{logs_path}/{child_name}")).raise_for_status().json()["data"]
        assert child_log["request"]["thread_id"] == child
        assert child_log["request"]["task_type"] == "memory_extraction"
        assert {entry.text for entry in store.read_view().entries} == {preference, child_preference}
        manual = case.container.memory_store.create("独立用户记忆")

        stop = case.container.session_stop_service
        thread_drain = stop.drain_thread_for_deletion
        session_drain = stop.drain_for_deletion
        published_at_drain = {}

        async def observe_thread_drain(session_id, thread_id):
            published_at_drain[thread_id] = {entry.text for entry in store.read_view().entries}
            await thread_drain(session_id, thread_id)

        async def observe_session_drain(session_id):
            published_at_drain[session_id] = {entry.text for entry in store.read_view().entries}
            await session_drain(session_id)

        monkeypatch.setattr(stop, "drain_thread_for_deletion", observe_thread_drain)
        monkeypatch.setattr(stop, "drain_for_deletion", observe_session_drain)
        case.client.headers["X-Backyard-Navigation-Actor"] = "user:memory-source-test"
        selection = (await case.client.get(child_path + "/selection")).raise_for_status().json()["data"]
        delete = {
            "operation_id": f"op_{uuid4().hex}",
            "expected_session_node_revision": selection["session_node_revision"],
            "expected_thread_catalog_revision": selection["thread_catalog_revision"],
        }
        (await case.client.put(child_path + "/deletion", json=delete)).raise_for_status()
        async with asyncio.timeout(15):
            while True:
                response = await case.client.get(child_path + "/deletion", params={
                    "operation_id": delete["operation_id"],
                })
                deleted_child = response.raise_for_status().json()["data"]
                if deleted_child["state"] != "deleting":
                    break
                await asyncio.sleep(0.05)
        assert deleted_child["state"] == "completed", deleted_child
        assert (await case.client.get(f"{logs_path}/{child_name}")).status_code == 404
        assert (await case.client.get(f"{logs_path}/{memory_name}")).status_code == 200
        assert {entry.text for entry in store.read_view().entries} == {preference, manual.text}
        child_receipt = store.extraction_receipt(child_source)
        assert (child_receipt.revision, child_receipt.input_id) == (2, None)
        replay = await case.client.put(child_path + "/deletion", json=delete)
        assert replay.raise_for_status().json()["data"] == deleted_child
        assert store.extraction_receipt(child_source) == child_receipt

        deleted_session = await submit_navigation_operation(
            case.client, "delete_session", target_node_id=session, wait_for_settlement=True,
        )
        assert deleted_session["state"] == "committed" and deleted_session["settlement"] == "settled"
        assert store.read_view().entries == (manual,)
        session_receipt = store.extraction_receipt(source)
        assert (session_receipt.revision, session_receipt.input_id) == (3, None)
        assert store.extraction_receipt(child_source) == child_receipt
        assert published_at_drain == {child: {preference, manual.text}, session: {manual.text}}


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_memory_replay_withdraws_only_notes_with_replaced_evidence(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session = await create_session(case.client, "回退记忆证据")
    workspace = case.container.workspace_id
    retained = "提交前按固定顺序检查"
    withdrawn = "使用一次性专名代指测试"

    for key, prompt, note in (
        ("retain", "编码前依次检查清单", retained),
        ("replace", "测试采用一次性代号", withdrawn),
    ):
        extracts, derived, _ = await case.plan(session, [
            _tool_reply("invoke_extension_tool", {"tool_name": "extract_thread_memory", "arguments": {}}, f"memory-{key}"),
            {"content": json.dumps([{
                "key": key, "text": note, "evidence": ["user_1" if key == "retain" else "user_3"],
            }])},
            {"content": "已记录约定"},
        ])
        accepted = await _send(case, session, prompt)
        await _composer_job(case, accepted)
        evidence = json.loads(case.request(derived)["messages"][0]["content"])
        assert evidence["user_1" if key == "retain" else "user_3"] == prompt
        assert case.tool_result(f"{extracts}:tool-call:memory-{key}")["candidate_count"] == 1

    with closing(AgentMemoryStore.workspace(case.workspace, workspace)) as observer:
        assert {entry.text for entry in observer.read_view().entries} == {retained, withdrawn}
        call, = await case.plan(session, [{"content": "继续处理替换后的输入。"}])
        replay = await case.client.post(
            f"/api/v1/sessions/{session}/messages/{accepted['message_id']}/replay",
            json={"action": "edit_and_continue", "content": "更新本轮输入", "acknowledge_context_only": True},
        )
        assert replay.status_code == 200, replay.text
        await _job(case, replay.json()["data"]["job_id"])
        wire = _wire_text(case.request(call)["messages"])
        assert {entry.text for entry in observer.read_view().entries} == {retained}
        assert retained in wire and withdrawn not in wire


async def _team_child(case: RuntimeSourceCase) -> tuple[dict[str, object], dict[str, object], RuntimeExecutionWakeup]:
    session_id = await create_session(case.client, "H1-team-core")
    case.control.arm_match("h1-child", "thread.runtime.acquired", {"session_id": session_id, "task_trigger": "seed"})
    discovery_call, create_call = await case.plan(session_id, [
        _tool_reply("search_tools", {"query": "创建团队", "limit": 1}, "call_h1_team_search"),
        _team_tool_reply("create_team", {"name": "H1 同会话团队"}, "call_h1_team"),
    ])
    team_call = create_call + ":tool-call:call_h1_team"
    case.control.arm(team_call, "test.tool_result.accepted")
    accepted = await _send(case, session_id, "H1-team-core：创建团队并启动一个成员。")
    try:
        await asyncio.to_thread(case.control.acknowledged, team_call, "test.tool_result.accepted")
        found, = case.tool_result(discovery_call + ":tool-call:call_h1_team_search")["results"]
        assert found["tool_id"] == "create_team"
        assert found["input_schema"]["required"] == ["name"]
        offered = {tool["function"]["name"] for tool in case.request(discovery_call)["tools"]}
        assert {"search_tools", "invoke_extension_tool"} <= offered
        assert "create_team" not in offered
        team = case.tool_result(team_call)
        await case.plan(session_id, [
            _team_tool_reply("create_team_member", {
                "team_id": team["team_id"], "role": "reviewer",
                "startup_prompt": "private-seed-h1，确认审查角色。",
            }, "call_h1_member"),
            {"content": "parent-dispatched-h1"},
        ])
    finally:
        case.control.release(team_call, "test.tool_result.accepted")
    child = await asyncio.to_thread(case.control.acknowledged_match, "h1-child")
    try:
        child_thread_id = child["details"]["thread_id"]
        child_call, = await case.plan(session_id, [{"content": "child-result-h1"}], thread_id=child_thread_id)
    finally:
        control_request(json.loads(case.control.environment["BACKYARD_E2E_TEST_CONTROL"]), {
            "action": "release_match", "barrier_id": "h1-child",
        })
    parent_job = await _job(case, str(accepted["job_id"]))
    factory = case.container.thread_initial_execution_service._factory
    with factory.for_owner_session(session_id) as thread_owner:
        control = thread_owner.control_store
        assert not control.list_initial_execution_intents()
        admission_key, = case.sql(
            session_id, child_thread_id, "SELECT admission_idempotency_key FROM runtime_execution_wakeups",
        )[0]
        intent = case.container.checkpointer.runtime_wakeup_for_admission(session_id, child_thread_id, admission_key)
        assert intent is not None and intent.session_id == session_id
        child_job = await _job(case, intent.job_id)
        assert "private-seed-h1" in _wire_text(case.request(child_call)["messages"])
        assert case.sql(session_id, parent_job["thread_id"], "SELECT COUNT(*) FROM runtime_execution_wakeups") == [(0,)]
        return parent_job, child_job, intent


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_team_modes_share_thread_runtime_and_stop_independently(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    assert case.gateway_id is not None
    case.client.headers[GATEWAY_ID_HEADER] = case.gateway_id
    execution = case.container.agent_execution_service
    prepare = execution._prepare_thread_resources
    review_sources = ResourceRegistry(declared_kinds=frozenset({"team_state"}))
    no_sources = ResourceRegistry()
    review_member = None

    def prepare_with_review(session_id, thread_id, gateway_id, scope):
        registry, activation, skills, start_publication = prepare(session_id, thread_id, gateway_id, scope)

        def capture():
            sources = review_sources if review_member == (session_id, thread_id) else no_sources
            return sources.capture()

        def authorize(bindings):
            published = {entry.resource_id: entry.revision for entry in capture().snapshots}
            return frozenset(binding.resource_id for binding in bindings
                             if published.get(binding.resource_id) == binding.revision)

        activation._contributions += (ResourceActivationContribution(capture, authorize),)
        return registry, activation, skills, start_publication

    monkeypatch.setattr(execution, "_prepare_thread_resources", prepare_with_review)
    parent, member, intent = await _team_child(case)
    session, main, child = intent.session_id, parent["thread_id"], member["thread_id"]
    team = case.container.team_service
    with case.container.thread_initial_execution_service._factory.for_owner_session(session) as owner:
        ((team_id, _),) = owner.control_store.collaboration_boards()

    review_member = (session, child)
    review_source_id = f"team-state:member-claim:review:{child}:tasks:v1"
    review_body = "测试评审成员主动领取；登记不自动派发"
    review_payload = {"content": review_body}
    review_sources.publish(ResourceSnapshot(
        resource_id=review_source_id, resource_kind="team_state", facet="tasks", display_uri=None,
        revision=sha256_jcs(review_payload), payload=review_payload, source_lineage=(), generation=0,
    ))

    def team_sources(call):
        return [block for entry in case.request(call)["messages"]
                if isinstance(entry["content"], str) and entry["content"].startswith("<context_sources ")
                for block in parse_source_blocks(entry["content"]) if block.source_kind == "team_state"]

    async def coordinator_assignment(title, *, cycle):
        return await team.assign_task(
            requester_session_id=session, requester_thread_id=main, team_id=team_id,
            assignee_thread_id=child, title=title, description="协调者直接派发",
            phase="test", cycle=cycle, depends_on_task_ids=[], start_assignee=True,
        )

    coordinated_call, = await case.plan(session, [{"content": "完成协调者派发"}], thread_id=child)
    assigned = await coordinator_assignment("协调者分配一", cycle=1)
    await _job(case, assigned.dispatched_job_id)
    blocks = team_sources(coordinated_call)
    assert review_body in {block.body for block in blocks}
    assert any(team_id in block.body for block in blocks)
    assert "测试模式领取任务" not in _wire_text(case.request(coordinated_call)["messages"])

    async def claim_review(requester: str, claim_id: str):
        def authorize():
            if (session, requester) != review_member:
                raise PermissionError("没有测试评审领取资格")

        gateway_token = set_current_gateway_id(case.gateway_id)
        request_token = set_current_request_id(str(uuid4()))
        try:
            return await case.container.runtime_source_dispatcher.submit(
                session, requester, internal_message_factory.build(
                    kind="checkpoint_reminder", control="测试模式领取任务",
                ),
                source_id=review_source_id, idempotency_key=claim_id, task_trigger="follow_up", authorize=authorize,
            )
        finally:
            reset_current_request_id(request_token)
            reset_current_gateway_id(gateway_token)

    with pytest.raises(PermissionError, match="没有测试评审领取资格"):
        await claim_review(main, "review-unrelated")
    review_call, = await case.plan(session, [{"content": "完成主动领取的评审"}], thread_id=child)
    claimed = await claim_review(child, "review-claim")
    completed = await _job(case, claimed.job_id)
    assert "测试模式领取任务" in _wire_text(case.request(review_call)["messages"])
    assert review_body in {block.body for block in team_sources(review_call)}

    # 测试贡献消费原执行终态，结论沿通用后台结果回执交付给协调者。
    report_call, = await case.plan(session, [{"content": "已收到评审结论"}], thread_id=main)
    report_text = f"测试评审结论：{completed['status']}"
    dispatcher = case.container.runtime_source_dispatcher
    report_message = internal_message_factory.build(
        kind="session_message", control="处理评审成员交付的结论",
        sections=(PromptSection("control_context", {"thread_id": child, "job_id": claimed.job_id}),
                  PromptSection("session_message", report_text)),
        metadata={"source": "send_message_to_thread", "kind": "result"},
    )
    gateway_token = set_current_gateway_id(case.gateway_id)
    request_token = set_current_request_id(str(uuid4()))
    try:
        await dispatcher.submit_background_result(
            session, main, report_message, source_id=review_source_id, idempotency_key="review-report",
            batch="member-claim", source_execution_id=None,
        )
    finally:
        reset_current_request_id(request_token)
        reset_current_gateway_id(gateway_token)
    report = dispatcher.background_result_receipt(session, main, idempotency_key="review-report")
    assert report is not None and report.job_id is not None
    await _job(case, report.job_id)
    report_wire = _wire_text(case.request(report_call)["messages"])
    assert report_text in report_wire and review_body not in report_wire

    review_member = None
    review_sources.withdraw(review_source_id)
    with pytest.raises(PermissionError, match="没有测试评审领取资格"):
        await claim_review(child, "review-after-stop")

    next_call, = await case.plan(session, [{"content": "停用评审后仍能派发"}], thread_id=child)
    next_assignment = await coordinator_assignment("协调者分配二", cycle=2)
    await _job(case, next_assignment.dispatched_job_id)
    next_blocks = team_sources(next_call)
    withdrawn = next(block for block in reversed(next_blocks) if block.source_identity == review_source_id)
    assert withdrawn.replaces == ()
    assert withdrawn.representation == "full" and "此来源已停止生效" in withdrawn.body
    assert review_body not in withdrawn.body
    assert any(team_id in block.body for block in next_blocks)
    ordinary = await create_session(case.client, "普通 Thread 保持可用")
    ordinary_call, = await case.plan(ordinary, [{"content": "普通执行完成"}])
    await _composer_job(case, await _send(case, ordinary, "继续普通任务"))
    assert not team_sources(ordinary_call)


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
@pytest.mark.parametrize("rejoin_during_tool_batch", [False, True])
async def test_existing_thread_adopts_and_withdraws_team_sources_in_real_requests(
    source_case: RuntimeSourceCase, rejoin_during_tool_batch: bool,
) -> None:
    case = source_case
    assert case.gateway_id is not None
    case.client.headers[GATEWAY_ID_HEADER] = case.gateway_id
    session = await create_session(case.client, "已有 Thread 加入团队")
    point = (await case.client.get(
        f"/api/v1/sessions/{session}/fork-source-point", params={"mode": "last_completed_turn_fork"},
    )).raise_for_status().json()["data"]
    created = (await case.client.post(f"/api/v1/sessions/{session}/fork-context", json={
        "idempotency_key": "team-existing-ordinary-thread", "mode": "last_completed_turn_fork",
        "source_uri": point["source_uri"], "target_container_uri": point["child_container_uri"],
        "source_view_id": point["source_view_id"], "source_view_revision": point["source_view_revision"],
    })).raise_for_status().json()["data"]
    child = created["thread_id"]
    main = (await case.client.get(f"/api/v1/sessions/{session}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    team = await case.container.team_service.create_team(
        requester_session_id=session, requester_thread_id=main, name="独立团队来源",
    )
    member_path = f"/api/v1/sessions/{session}/teams/{team.team_id}/members/{child}"
    message_path = f"/api/v1/sessions/{session}/threads/{child}/messages"

    def team_sources(call_id):
        return [
            block for entry in case.request(call_id)["messages"]
            if isinstance(entry["content"], str) and entry["content"].startswith("<context_sources ")
            for block in parse_source_blocks(entry["content"]) if block.source_kind == "team_state"
        ]

    first, = await case.plan(session, [{"content": "普通对话正常运行"}], thread_id=child)
    accepted = await case.client.post(message_path, json=with_message_run_operation_id({
        "message": {"content": "加入前的普通对话"}, "run": {},
    }))
    await _composer_job(case, accepted.raise_for_status().json()["data"])
    assert team_sources(first) == []
    request_count = len(case.requests())
    (await case.client.post(f"{member_path}/join")).raise_for_status()
    assert len(case.requests()) == request_count

    joined, continued = await case.plan(session, [
        _tool_reply("read_file", {"path": "README.md"}, "team-withdraw-read"),
        {"content": "退出后本轮正常结束"},
    ], thread_id=child)
    tool_id = joined + ":tool-call:team-withdraw-read"
    phase = "canonical.tool_result.before_commit"
    case.control.arm(tool_id, phase)
    try:
        accepted = await case.client.post(message_path, json=with_message_run_operation_id({
            "message": {"content": "加入后的普通对话"}, "run": {},
        }))
        await asyncio.to_thread(case.control.acknowledged, tool_id, phase, 30)
        # 模型接收可以领先于后台落盘，等本次调用登记完成后再读取冻结证据。
        query = "SELECT assembly_id FROM model_calls WHERE model_call_id=?"
        await _wait_until(lambda: bool(case.sql(session, child, query, (joined,))))
        assembly_id, = case.sql(session, child, query, (joined,))[0]
        saver = case.container.checkpointer
        frozen = canonical_json_bytes(saver.get_context_assembly(session, child, assembly_id=assembly_id).to_dict())
        adopted = {block.source_identity: block for block in team_sources(joined)}
        assert len(adopted) == 2 and all(block.body for block in adopted.values())
        (await case.client.post(f"{member_path}/leave")).raise_for_status()
        if rejoin_during_tool_batch:
            (await case.client.post(f"{member_path}/join")).raise_for_status()
        assert len(case.requests()) == request_count + 1
    finally:
        case.control.release(tool_id, phase)
    await _composer_job(case, accepted.raise_for_status().json()["data"])
    sources = team_sources(continued)
    assert sources[:len(adopted)] == list(adopted.values())
    withdrawals = {block.source_identity: block for block in sources[len(adopted):]}
    assert withdrawals.keys() == adopted.keys()
    for source, block in withdrawals.items():
        assert block.representation == "full" and block.replaces == ()
        assert "此来源已停止生效" in block.body and adopted[source].body not in block.body
    wire = case.request(continued)["messages"]
    result_index, = (index for index, entry in enumerate(wire) if entry.get("tool_call_id") == "team-withdraw-read")
    assert all(any(block in parse_source_blocks(entry["content"]) for entry in wire[result_index + 1:]
                   if isinstance(entry["content"], str) and entry["content"].startswith("<context_sources"))
               for block in withdrawals.values())
    assert canonical_json_bytes(saver.get_context_assembly(session, child, assembly_id=assembly_id).to_dict()) == frozen
    if rejoin_during_tool_batch:
        reopened, = await case.plan(session, [{"content": "从新成员资格继续"}], thread_id=child)
        accepted = await case.client.post(message_path, json=with_message_run_operation_id({
            "message": {"content": "重新加入后的新轮"}, "run": {},
        }))
        await _composer_job(case, accepted.raise_for_status().json()["data"])
        current = team_sources(reopened)[len(sources):]
        assert {block.source_identity for block in current} == adopted.keys()
        assert all(block.replaces == () and block.representation == "full" and block.body for block in current)


@pytest.mark.asyncio
@pytest.mark.parametrize(("source_case", "status", "rejoin_before_claim", "during_assignment"), [
    ({"managed_gateway": True}, "completed", False, False),
    ({"managed_gateway": True}, "failed", False, False),
    ({"managed_gateway": True}, "blocked", False, False),
    ({"managed_gateway": True}, "completed", True, False),
    ({"managed_gateway": True, "team_result_boundary": True}, "completed", False, True),
], indirect=["source_case"])
async def test_team_result_notification_uses_one_frozen_task_body(
    source_case: RuntimeSourceCase, status: str, rejoin_before_claim: bool, during_assignment: bool,
) -> None:
    case = source_case
    assert case.gateway_id is not None
    case.client.headers["X-Backyard-Gateway-Id"] = case.gateway_id
    parent, member, intent = await _team_child(case)
    session_id, coordinator, child = intent.session_id, parent["thread_id"], member["thread_id"]
    with case.container.thread_initial_execution_service._factory.for_owner_session(session_id) as owner:
        ((team_id, _),) = owner.control_store.collaboration_boards()

    assigned_call, = await case.plan(session_id, [
        _tool_reply("read_file", {"path": "README.md"}, "team-result-read"),
    ], thread_id=child)
    tool_phase = "canonical.tool_result.before_commit"
    held_tool = assigned_call + ":tool-call:team-result-read"
    case.control.arm(held_tool, tool_phase)
    summary = f"成员结论 {status} 只通过任务来源进入协调者请求"
    coordinator_phase = "test.tool_result.accepted"
    assign_call, next_coordinator_call = await case.plan(session_id, [
            _team_tool_reply("assign_team_task", {
                "team_id": team_id, "assignee_thread_id": child, "phase": "test",
                "title": "验证结论来源", "description": "读取并提交实际任务结论",
            }, "team-result-assign"),
            {"content": "分派已完成"},
    ])
    assign_tool = assign_call + ":tool-call:team-result-assign"
    if during_assignment:
        case.control.arm(assign_tool, coordinator_phase)
    try:
        coordinator_input = await _send(case, session_id, "派发需要回报的任务")
        if during_assignment:
            await asyncio.to_thread(case.control.acknowledged, assign_tool, coordinator_phase, 30)
        else:
            await _composer_job(case, coordinator_input)
        await asyncio.to_thread(case.control.acknowledged, held_tool, tool_phase, 30)
        assigned = case.tool_result(assign_tool)
        task_id = assigned["task"]["task_id"]
        params = {"session_id": session_id, "thread_id": coordinator}
        if rejoin_before_claim:
            pause = (await case.client.post("/api/v1/jobs/control", params=params,
                json={"action": "pause", "operation_id": uuid4().hex})).raise_for_status()
        reported_call, _ = await case.plan(session_id, [
            _team_tool_reply("update_team_task", {
                "team_id": team_id, "task_id": task_id, "status": status, "summary": summary,
            }, "team-result-report"),
            {"content": "已经提交成员结论"},
        ], thread_id=child)
        if during_assignment:
            result_call = next_coordinator_call
        else:
            result_call, = await case.plan(session_id, [{"content": "已经处理成员结论"}], thread_id=coordinator)
        case.control.release(held_tool, tool_phase)
        await _job(case, assigned["dispatched_job_id"])
    finally:
        case.control.release(held_tool, tool_phase)
        if during_assignment:
            case.control.release(assign_tool, coordinator_phase)

    reported = case.tool_result(reported_call + ":tool-call:team-result-report")
    assert reported["task"]["status"] == status and "board" not in reported
    dispatcher = case.container.runtime_source_dispatcher
    idempotency_key = f"team-update:{task_id}:{reported['version']}"
    def result_receipt():
        return dispatcher.background_result_receipt(session_id, coordinator, idempotency_key=idempotency_key)

    if during_assignment:
        original = await _composer_job(case, coordinator_input)
        adopted = result_receipt()
        assert adopted is not None and adopted.disposition == "applied"
        assert case.sql(session_id, coordinator, "SELECT COUNT(*) FROM turn_records") == [(2,)]
    if rejoin_before_claim:
        pending = result_receipt()
        assert pending is not None and pending.disposition == "pending_steering" and pending.job_id is None
        team = case.container.team_service
        for join in (False, True):
            await team.change_membership(session_id=session_id, team_id=team_id, child_thread_id=child, join=join)
        (await case.client.post("/api/v1/jobs/control", params=params,
            json={"action": "resume", "expected_execution_id": None, "expected_pause_id": pause.json()["data"]["pause_id"]})).raise_for_status()
        withdrawn = result_receipt()
        assert withdrawn is not None and withdrawn.disposition == "withdrawn" and withdrawn.job_id is None
        await _composer_job(case, await _send(case, session_id, "退队再加入后继续普通任务"))
        wire = _wire_text(case.request(result_call)["messages"])
        assert "退队再加入后继续普通任务" in wire and "<team_task_update " not in wire
        assert summary in wire  # 已提交的任务结论仍可从协调者的权威看板观察。
        return
    delivered = result_receipt()
    assert delivered is not None
    result_job_id = original["job_id"] if during_assignment else delivered.job_id
    assert isinstance(result_job_id, str)
    if not during_assignment:
        await _job(case, result_job_id)
    admission = case.container.checkpointer.execution_admission_for_job(
        session_id, thread_id=coordinator, job_id=result_job_id,
    )
    assert delivered.execution_id == admission.execution_id
    root = case.container.checkpointer.get_canonical_item(
        session_id, thread_id=coordinator, item_id=f"item-{delivered.message_id}",
    )
    assert root is not None
    assert root.turn_id == admission.turn_id
    annotations = root.extensions["backyard.checkpoint.annotations"]["value"]
    assert {"team_id", "team_task_id", "coordinator_thread_id", "member_thread_id"}.isdisjoint(annotations)
    bodies = [_wire_text(entry["content"]) for entry in case.request(result_call)["messages"]]
    notification, = [body for body in bodies if "<team_task_update " in body]
    assert task_id in notification and str(reported["version"]) in notification
    assert "minimum_board_version" in notification and summary not in notification
    body, = [body for body in bodies if summary in body]
    assert "<context_sources" in body and task_id in body and body.count(summary) == 1


async def _await_team_message_job(case: RuntimeSourceCase, inbox: CommunicationInboxRecord) -> None:
    assert inbox.state == "target_accepted"
    async with asyncio.timeout(30):
        while True:
            receipt = case.container.checkpointer.composer_queue_receipt(
                inbox.session_id, inbox.target_thread_id, inbox.admission_id,
            )
            if receipt is not None and receipt.disposition == "opened":
                break
            await asyncio.sleep(0.05)
    assert receipt.job_id and receipt.execution_id and receipt.turn_id
    await _job(case, receipt.job_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_team_messages_use_exact_backend_inbox_for_both_directions(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    # 装具 Gateway 只有 Skill 等启动依赖，没有联邦 relay；团队消息必须由 Backend 直接投递。
    assert case.gateway_id is not None
    case.client.headers["X-Backyard-Gateway-Id"] = case.gateway_id
    parent, member, intent = await _team_child(case)
    session, main, child = intent.session_id, parent["thread_id"], member["thread_id"]
    with case.container.thread_initial_execution_service._factory.for_owner_session(session) as owner:
        ((team_id, _),) = owner.control_store.collaboration_boards()
    send, _parent_response, parent_receives = await case.plan(session, [
        _tool_reply("send_message_to_thread", {"team_id": team_id, "target_thread_id": child, "delivery": "queue",
                    "content": "团队协调者发给成员"}, "parent-team-send"),
        {"content": "父执行结束后消费回信"}, {"content": "父执行已收到成员回信"},
    ])
    tool_call = send + ":tool-call:parent-team-send"
    child_send, _member_response = await case.plan(session, [
        _tool_reply("send_message_to_thread", {"team_id": team_id, "target_thread_id": main, "delivery": "queue",
                    "content": "团队成员发给协调者"}, "child-team-send"),
        {"content": "成员回信已交付"},
    ], thread_id=child)
    accepted = await _send(case, session, "验证同 Session 团队双向通信")
    await _composer_job(case, accepted)
    parent_receipt = case.tool_result(tool_call)
    child_action = child_send + ":tool-call:child-team-send"
    await _wait_until(lambda: any(event["operation_id"] == child_action and event["phase"] == "test.tool_result.accepted"
                                  for event in case.control.events))
    child_receipt = case.tool_result(child_action)
    with case.container.thread_initial_execution_service._factory.for_owner_session(session) as owner:
        control = owner.control_store
        child_inbox = control.get_communication_inbox(parent_receipt["communication_id"])
        parent_inbox = control.get_communication_inbox(child_receipt["communication_id"])
        assert (child_inbox.source_thread_id, child_inbox.target_thread_id) == (main, child)
        assert (parent_inbox.source_thread_id, parent_inbox.target_thread_id) == (child, main)
        assert not control.list_pending_communication_outboxes()
    await _await_team_message_job(case, child_inbox)
    await _await_team_message_job(case, parent_inbox)
    assert "团队协调者发给成员" in _wire_text(case.request(child_send)["messages"])
    assert "团队成员发给协调者" in _wire_text(case.request(parent_receives)["messages"])
    communication = case.container.session_communication_service
    original_accept = communication._accept
    frozen = asyncio.get_running_loop().create_future()
    release = asyncio.Event()
    late_content = "旧登记身份的迟到消息"

    async def wait_before_accept(request, delivery):
        if request.payload.content == late_content:
            frozen.set_result((request.communication_id, delivery.team.target_revision))
            await release.wait()
        return await original_accept(request, delivery)

    monkeypatch.setattr(communication, "_accept", wait_before_accept)
    late_call, completed_call = await case.plan(session, [
        _tool_reply("send_message_to_thread", {"team_id": team_id, "target_thread_id": child, "delivery": "queue",
                    "content": late_content}, "late-after-rejoin"),
        {"content": "旧成员登记不能用于投递"},
    ])
    late_job = await _send(case, session, "发送后切换成员登记")
    try:
        stale_id, old_revision = await asyncio.wait_for(frozen, 15)
        for action in ("leave", "join"):
            changed = await case.client.post(f"/api/v1/sessions/{session}/teams/{team_id}/members/{child}/{action}")
            assert changed.status_code == 200, changed.text
    finally:
        release.set()
    await _composer_job(case, late_job)
    matching, = [event["details"]["item"]["payload"] for event in case.control.events
                 if event["phase"] == "test.tool_result.accepted"
                 and event["operation_id"] == late_call + ":tool-call:late-after-rejoin"]
    refused, = [part for part in case.request(completed_call)["messages"]
                if part["role"] == "tool" and part["tool_call_id"] == "late-after-rejoin"]
    assert "团队登记身份已改变" in _wire_text(matching), matching
    assert "团队登记身份已改变" in _wire_text(refused), refused
    with case.container.thread_initial_execution_service._factory.for_owner_session(session) as owner:
        assert owner.control_store.team_member_revision(team_id, child) > old_revision
        with pytest.raises(KeyError):
            owner.control_store.get_communication_inbox(stale_id)
    case.write_actual("team-direct-inbox", {"coordinator": parent_receipt, "member": child_receipt, "stale": refused})


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_thread_recovery_single_slot_reconciles_reciprocal_communication_owners(
    source_case: RuntimeSourceCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单个恢复槽同时核对 A→B、B→A 的原通信身份，丢失回执后不重复提交。"""
    case = source_case
    parent, member, _intent = await _team_child(case)
    session_id = parent["session_id"]
    parent_thread = parent["thread_id"]
    member_thread = member["thread_id"]
    parent_call, = await case.plan(session_id, [{"content": "父 Thread 已接收成员回传。"}], thread_id=parent_thread)
    member_call, = await case.plan(session_id, [{"content": "成员 Thread 已接收父回传。"}], thread_id=member_thread)
    with case.container.thread_initial_execution_service._factory.for_owner_session(session_id, read_only=True) as owner:
        (team_id, _), = owner.control_store.collaboration_boards()
    parent_execution = case.container.checkpointer.execution_admission_for_job(
        session_id, thread_id=parent_thread, job_id=parent["job_id"],
    )
    member_execution = case.container.checkpointer.execution_admission_for_job(
        session_id, thread_id=member_thread, job_id=member["job_id"],
    )
    calls_before = {
        parent_thread: case.call_count(session_id, parent_thread),
        member_thread: case.call_count(session_id, member_thread),
    }
    communication = case.container.session_communication_service
    original_recovery = communication._recovery
    original_job_recovery = case.container.job_service._recovery
    original_accept = communication._accept
    original_schedule = communication._schedule
    scope = LifetimeScope("reciprocal-communication-single-recovery-slot")
    recovery = ThreadRecovery(case.container.workspace_activity_service.store)
    recovery._DISCOVERY_CONCURRENCY = 1
    communication._recovery = recovery
    case.container.job_service._recovery = recovery
    accepted: list[str] = []
    both_accepted = asyncio.Event()

    async def lose_receipt_after_acceptance(request, delivery):
        await original_accept(request, delivery)
        accepted.append(request.communication_id)
        if len(accepted) == 2:
            both_accepted.set()
        await both_accepted.wait()
        raise RuntimeError("注入目标已接受、来源尚未记录回执")

    monkeypatch.setattr(communication, "_accept", lose_receipt_after_acceptance)

    async def defer_inbox_admission(_session: str, _communication_id: str, _thread: str) -> None:
        return None

    monkeypatch.setattr(communication, "_schedule", defer_inbox_admission)
    allow_recovery = False

    async def no_prepare(_session: str, _thread: str) -> None:
        return None

    async def pending_work(_session: str, _thread: str) -> bool:
        return communication.has_pending_work(_session, _thread)

    def admission_open() -> bool:
        return allow_recovery

    try:
        await recovery.start(
            scope,
            pending=pending_work,
            prepare=no_prepare,
            resume=communication.recover_thread,
            page=lambda _after: [],
            threads=lambda _session: (),
            admission_open=admission_open,
        )
        await recovery.discovery
        original_changed = recovery.changed
        recovery.changed = lambda *_key: None
        recovery.register_pending(session_id, parent_thread)
        recovery.register_pending(session_id, member_thread)

        async def send(source_thread: str, target_thread: str, execution, operation: str, content: str):
            gateway_token = set_current_gateway_id(case.gateway_id)
            request_token = set_current_request_id(str(uuid4()))
            try:
                return await communication.send(
                    session_id=session_id,
                    thread_id=source_thread,
                    target_thread_id=target_thread,
                    send_operation_id=operation,
                    payload=CommunicationPayload(content, kind="result"),
                    team_id=team_id,
                    source_execution=execution,
                )
            finally:
                reset_current_request_id(request_token)
                reset_current_gateway_id(gateway_token)

        sends = await asyncio.gather(
            send(parent_thread, member_thread, parent_execution, "single-slot-parent-to-member", "父到成员的唯一回传"),
            send(member_thread, parent_thread, member_execution, "single-slot-member-to-parent", "成员到父的唯一回传"),
            return_exceptions=True,
        )
        assert all(isinstance(result, RuntimeError) for result in sends), sends
        assert len(accepted) == 2 and len(set(accepted)) == 2
        with case.container.thread_initial_execution_service._factory.for_owner_session(session_id, read_only=True) as owner:
            parent_outbox = owner.control_store.get_communication_outbox("single-slot-parent-to-member")
            member_outbox = owner.control_store.get_communication_outbox("single-slot-member-to-parent")
            assert parent_outbox is not None and member_outbox is not None
            assert parent_outbox.state == member_outbox.state == "routing"
            assert (parent_outbox.source_thread_id, parent_outbox.target_thread_id) == (parent_thread, member_thread)
            assert (member_outbox.source_thread_id, member_outbox.target_thread_id) == (member_thread, parent_thread)

        monkeypatch.setattr(communication, "_accept", original_accept)
        monkeypatch.setattr(communication, "_schedule", original_schedule)
        recovery.changed = original_changed
        allow_recovery = True
        await asyncio.wait_for(recovery.resume_deferred(), timeout=20)

        with case.container.thread_initial_execution_service._factory.for_owner_session(session_id, read_only=True) as owner:
            control = owner.control_store
            parent_outbox = control.get_communication_outbox("single-slot-parent-to-member")
            member_outbox = control.get_communication_outbox("single-slot-member-to-parent")
            assert parent_outbox is not None and member_outbox is not None
            assert parent_outbox.state == member_outbox.state == "target_accepted"
            assert parent_outbox.latest_receipt and member_outbox.latest_receipt
            parent_inbox = control.get_communication_inbox(parent_outbox.communication_id)
            member_inbox = control.get_communication_inbox(member_outbox.communication_id)
            assert (parent_inbox.source_thread_id, parent_inbox.target_thread_id, parent_inbox.content) == (
                parent_thread, member_thread, "父到成员的唯一回传",
            )
            assert (member_inbox.source_thread_id, member_inbox.target_thread_id, member_inbox.content) == (
                member_thread, parent_thread, "成员到父的唯一回传",
            )
            assert parent_inbox.communication_id != member_inbox.communication_id
        for inbox in (parent_inbox, member_inbox):
            receipt = case.container.checkpointer.composer_queue_receipt(
                session_id, inbox.target_thread_id, inbox.admission_id,
            )
            assert receipt is not None and receipt.disposition == "opened"
            await _job(case, receipt.job_id)
        assert "成员到父的唯一回传" in _wire_text(case.request(parent_call)["messages"])
        assert "父到成员的唯一回传" in _wire_text(case.request(member_call)["messages"])
        assert case.call_count(session_id, parent_thread) == calls_before[parent_thread] + 1
        assert case.call_count(session_id, member_thread) == calls_before[member_thread] + 1
        assert not case.container.workspace_activity_service.store.has_thread_recovery(session_id, parent_thread)
        assert not case.container.workspace_activity_service.store.has_thread_recovery(session_id, member_thread)

        gateway_token = set_current_gateway_id(case.gateway_id)
        request_token = set_current_request_id(str(uuid4()))
        try:
            with pytest.raises(RuntimeError, match="preimage 冲突"):
                await communication.send(
                    session_id=session_id,
                    thread_id=parent_thread,
                    target_thread_id=member_thread,
                    send_operation_id="single-slot-parent-to-member",
                    payload=CommunicationPayload("同一发送身份不得改正文", kind="result"),
                    team_id=team_id,
                    source_execution=parent_execution,
                )
        finally:
            reset_current_request_id(request_token)
            reset_current_gateway_id(gateway_token)
        case.write_actual("reciprocal-communication-single-recovery-slot", {
            "accepted_communication_ids": accepted,
            "parent_outbox": {"communication_id": parent_outbox.communication_id, "receipt": parent_outbox.latest_receipt},
            "member_outbox": {"communication_id": member_outbox.communication_id, "receipt": member_outbox.latest_receipt},
            "parent_call": parent_call,
            "member_call": member_call,
        })
    finally:
        communication._recovery = original_recovery
        case.container.job_service._recovery = original_job_recovery
        monkeypatch.setattr(communication, "_accept", original_accept)
        monkeypatch.setattr(communication, "_schedule", original_schedule)
        recovery.stop()
        await scope.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_team_resume_targets_the_observed_pause_of_the_assigned_turn(source_case: RuntimeSourceCase) -> None:
    case = source_case
    parent, member, intent = await _team_child(case)
    session, main, child = intent.session_id, parent["thread_id"], member["thread_id"]
    team = case.container.team_service
    target = {"requester_session_id": session, "requester_thread_id": main}
    board, = await team.list_summaries(**target)
    first, final = await case.plan(session, [
        _tool_reply("read_file", {"path": "README.md"}, "team-pause-read"),
        {"content": "继续原团队任务"},
    ], thread_id=child)
    tool, phase = first + ":tool-call:team-pause-read", "canonical.tool_result.before_commit"
    case.control.arm(tool, phase)
    try:
        assigned = await team.assign_task(
            **target, team_id=board.team_id, assignee_thread_id=child, title="继续原任务", description="读取文件",
            phase="test", cycle=1, depends_on_task_ids=[], start_assignee=True,
        )
        await asyncio.to_thread(case.control.acknowledged, tool, phase, 30)
        url = f"/api/v1/sessions/{session}/teams/{board.team_id}/tasks/{assigned.task.task_id}/control"
        params = {"session_id": session, "thread_id": child}
        activity = (await case.client.get("/api/v1/jobs/control", params=params)).raise_for_status().json()["data"]
        identity = {"expected_execution_id": activity["execution_id"]}
        (await case.client.post(f"{url}/pause", json=identity)).raise_for_status()
        case.control.release(tool, phase)
        async with asyncio.timeout(25):
            while (await case.client.get("/api/v1/jobs/control", params=params)).json()["data"]["state"] != "paused":
                await asyncio.sleep(0.05)
        paused, = await team.list_summaries(**target)
        task, = paused.tasks
        assert task.execution_state == "paused" and task.pause_id
        assert task.execution_id == activity["execution_id"]
        stale = await case.client.post(f"{url}/resume", json={**identity, "expected_pause_id": uuid4().hex})
        assert stale.status_code == 409, stale.text
        snapshot = (await case.client.get("/api/v1/jobs/control", params=params)).raise_for_status().json()["data"]
        assert snapshot["pause_id"] == task.pause_id and snapshot["state"] == "paused"
        (await case.client.post(f"{url}/resume", json={**identity, "expected_pause_id": task.pause_id})).raise_for_status()
        await _job(case, assigned.dispatched_job_id)
        assert case.request(final)["messages"][-1]["role"] == "tool"
    finally:
        case.control.release(tool, phase)


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_member_uses_ordinary_thread_input_and_steer_while_paused(
    source_case: RuntimeSourceCase,
) -> None:
    case = source_case
    _, member, intent = await _team_child(case)
    session_id, thread_id = intent.session_id, member["thread_id"]
    first_call, resumed_call, queued_call = await case.plan(session_id, [
        _tool_reply("read_file", {"path": "README.md"}, "team-member-read"),
        {"content": "原执行恢复后完成"},
        {"content": "收到普通排队消息"},
    ], thread_id=thread_id)
    tool = first_call + ":tool-call:team-member-read"
    phase = "canonical.tool_result.before_commit"
    case.control.arm(tool, phase)
    params = {"session_id": session_id, "thread_id": thread_id}
    thread_path = f"/api/v1/sessions/{session_id}/threads/{thread_id}"
    try:
        running = await case.client.post(f"{thread_path}/messages", json=with_message_run_operation_id({
            "message": {"content": "运行成员 Thread 的普通工作"},
            "run": {"agent_id": "default"},
        }))
        running.raise_for_status()
        await asyncio.to_thread(case.control.acknowledged, tool, phase, 30)
        activity = (await case.client.get("/api/v1/jobs/control", params=params)).raise_for_status().json()["data"]
        execution_id = activity["execution_id"]
        steer_path = f"{thread_path}/messages"
        steer = {"operation_id": "user-member-steer", "message": {"content": "暂停前的引导"},
                 "run": {"delivery": "start_or_steer_turn"}}
        pending = (await case.client.post(steer_path, json=steer)).raise_for_status().json()["data"]
        assert pending["disposition"] == "pending_steering"
        conflict = await case.client.post(steer_path, json={**steer, "message": {"content": "同身份不能改写正文"}})
        assert conflict.status_code == 409, conflict.text
        pause = (await case.client.post("/api/v1/jobs/control", params=params,
                               json={"action": "pause", "operation_id": uuid4().hex})).raise_for_status()
        text = "暂停期间直接发给成员 Thread 的用户输入"
        queued = (await case.client.post(f"{thread_path}/messages", json=with_message_run_operation_id({
            "message": {"content": text},
            "run": {"agent_id": "default"},
        }))).raise_for_status().json()["data"]
        assert (queued["disposition"], queued["job_id"]) == ("queued", None)
        bootstrap = (await case.client.get(f"/api/v1/sessions/{session_id}/bootstrap",
                                          params={"thread_id": thread_id})).raise_for_status().json()["data"]
        assert bootstrap["active_job_count"] == 1
        assert [job["job_id"] for job in bootstrap["active_jobs"]] == [bootstrap["active_job_id"]]
        pending_rows = (await case.client.get(f"/api/v1/sessions/{session_id}/pending-requests",
                                             params={"thread_id": thread_id})).raise_for_status().json()["data"]["requests"]
        assert any(row["message_id"] == queued["message_id"] and row["job_id"] is None for row in pending_rows)
        case.control.release(tool, phase)
        async with asyncio.timeout(25):
            while (await case.client.get("/api/v1/jobs/control", params=params)).json()["data"]["state"] != "paused":
                await asyncio.sleep(0.05)
        receipt_url = f"{thread_path}/message-submissions/{steer['operation_id']}"
        def accepted(response):
            return response.raise_for_status().json()["data"]["accepted"]

        assert accepted(await case.client.get(receipt_url))["disposition"] == "pending_steering"
        (await case.client.post("/api/v1/jobs/control", params=params,
                               json={"action": "resume", "expected_execution_id": execution_id, "expected_pause_id": pause.json()["data"]["pause_id"]})).raise_for_status()
        await _composer_job(case, running.json()["data"])
        await _composer_job(case, queued)
        resumed_wire = _wire_text(case.request(resumed_call)["messages"])
        assert text not in resumed_wire and steer["message"]["content"] in resumed_wire
        adopted = case.request(queued_call)["messages"][-1]
        assert adopted == {"role": "user", "content": text}, adopted
        settled = accepted(await case.client.get(receipt_url))
        assert settled["disposition"] == "applied" and settled["execution_id"] == execution_id
        case.write_actual("member-thread-input", {"steer": settled, "queued": queued, "provider_input": adopted})
    finally:
        case.control.release(tool, phase)


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_queued_team_message_rechecks_membership_before_execution_admission(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    assert case.gateway_id is not None
    case.client.headers["X-Backyard-Gateway-Id"] = case.gateway_id
    _, member, intent = await _team_child(case)
    session, child = intent.session_id, member["thread_id"]
    factory = case.container.thread_initial_execution_service._factory
    with factory.for_owner_session(session) as owner:
        ((team_id, _),) = owner.control_store.collaboration_boards()

    dispatcher = case.container.session_communication_service._dispatcher
    submit = dispatcher.submit_source_input
    binding_started, continue_binding = asyncio.Event(), asyncio.Event()

    async def wait_before_submit(*args, **kwargs):
        if kwargs["source"] == "collaboration" and args[1] == child:
            binding_started.set()
            await continue_binding.wait()
        return await submit(*args, **kwargs)

    old_content, new_content = "原登记下已受理但尚未执行的消息", "当前登记的消息"

    async def send_from_model(content: str, call_id: str) -> str:
        model, _ = await case.plan(session, [
            _tool_reply("send_message_to_thread", {
                "team_id": team_id, "target_thread_id": child, "delivery": "queue", "content": content,
            }, call_id),
            {"content": "团队通信已提交"},
        ])
        await _composer_job(case, await _send(case, session, "执行团队通信"))
        return case.tool_result(f"{model}:tool-call:{call_id}")["communication_id"]

    with monkeypatch.context() as patch:
        patch.setattr(dispatcher, "submit_source_input", wait_before_submit)
        try:
            communication_id = await send_from_model(old_content, "send-old-membership")
            await asyncio.wait_for(binding_started.wait(), 20)
            for action in ("leave", "join"):
                changed = await case.client.post(f"/api/v1/sessions/{session}/teams/{team_id}/members/{child}/{action}")
                assert changed.status_code == 200, changed.text
        finally:
            continue_binding.set()

    with factory.for_owner_session(session) as owner:
        control = owner.control_store
        await _wait_until(lambda: control.get_communication_inbox(communication_id).terminal_outcome is not None)
        cancelled = control.get_communication_inbox(communication_id)
    assert cancelled.terminal_outcome == "team-membership-changed"
    assert case.container.checkpointer.composer_queue_receipt(session, child, cancelled.admission_id) is None

    call, = await case.plan(session, [{"content": "已收到新登记下的消息"}], thread_id=child)
    new_id = await send_from_model(new_content, "send-current-membership")
    with factory.for_owner_session(session) as owner:
        control = owner.control_store
        accepted_inbox = control.get_communication_inbox(new_id)
    await _await_team_message_job(case, accepted_inbox)
    wire = _wire_text(case.request(call)["messages"])
    assert new_content in wire and old_content not in wire


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
@pytest.mark.parametrize("team_exit", [
    "healthy", "cancelled_worker", "cancelled_before_recovery", "failed_recovery", "missing_wakeup_receipt",
])
async def test_disabled_team_work_releases_thread_for_ordinary_input(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch, team_exit: str,
) -> None:
    case = source_case
    assert case.gateway_id is not None
    case.client.headers["X-Backyard-Gateway-Id"] = case.gateway_id
    parent, member, intent = await _team_child(case)
    session, child = intent.session_id, member["thread_id"]
    jobs, team, fanout = case.container.job_service, case.container.team_service, case.container.team_plugin.fanout
    with case.container.thread_initial_execution_service._factory.for_owner_session(session) as owner:
        ((team_id, _),) = owner.control_store.collaboration_boards()
    params = {"session_id": session, "thread_id": child}
    pause = await case.client.post("/api/v1/jobs/control", params=params,
                                   json={"action": "pause", "operation_id": uuid4().hex})
    pause.raise_for_status()
    async def assign():
        return await team.assign_task(
            requester_session_id=session, requester_thread_id=parent["thread_id"], team_id=team_id,
            assignee_thread_id=child, title="待取消的团队工作", description="team-not-dispatched",
            phase="test", cycle=1, depends_on_task_ids=[], start_assignee=True,
        )

    original_wakeup = None
    if team_exit == "missing_wakeup_receipt":
        dispatcher = case.container.dependency_provider.get_runtime_source_dispatcher()

        async def lose_dispatch(wakeup):
            nonlocal original_wakeup
            original_wakeup = wakeup
            raise OSError("原唤醒已提交，派发回执尚未写入")

        with monkeypatch.context() as fault:
            fault.setattr(dispatcher, "dispatch", lose_dispatch)
            with pytest.raises(RuntimeError, match="团队任务已记录"):
                await assign()
        assert original_wakeup is not None
        job_id = original_wakeup.job_id
        assert case.container.checkpointer.runtime_wakeup_dispatch_receipt(original_wakeup) is None
    else:
        job_id = (await assign()).dispatched_job_id
        assert job_id is not None and (await jobs.get(job_id)).status == "queued"
    if team_exit == "cancelled_worker":
        # 模拟团队协程被宿主取消，关闭尚未清除其句柄时，队首仍要能结算。
        worker = fanout._worker
        assert worker is not None
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
    elif team_exit in {"cancelled_before_recovery", "failed_recovery"}:
        await fanout.stop()
        if team_exit == "cancelled_before_recovery":
            recovered = fanout.start()
            assert fanout._worker is not None
            fanout._worker.cancel()
            async with asyncio.timeout(1):
                with pytest.raises(RuntimeError, match="团队工作进程意外取消"):
                    await asyncio.shield(recovered)
        elif team_exit == "failed_recovery":
            async def fail_recovery() -> list[str]:
                raise RuntimeError("团队恢复故障注入")

            monkeypatch.setattr(fanout, "_recover", fail_recovery)
            with pytest.raises(RuntimeError, match="团队恢复故障注入"):
                await fanout.start()
    if original_wakeup is None:
        assert (await jobs.get(job_id)).status == "queued"
    config_path = case.workspace / ".bkyd/workspace.jsonc"
    config = commentjson.loads(config_path.read_text(encoding="utf-8"))
    config["settings"]["workspace"].setdefault("plugins", {}).setdefault("runtime", {})["entries"] = [{
        "package_id": "backyard.team", "plugin_id": "team", "package_version": "@bundled", "enabled": False,
    }]
    config_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    await _wait_until(lambda: case.container.team_lifecycle.status()[0] == "stopped")
    blocked = await case.client.post(f"/api/v1/sessions/{session}/teams", json={"name": "已关闭准入"})
    assert blocked.status_code == 409 and "团队贡献" in blocked.text
    call, = await case.plan(session, [{"content": "ordinary-input-completed"}], thread_id=child)
    user_send = await case.client.post(
        f"/api/v1/sessions/{session}/threads/{child}/messages",
        json=with_message_run_operation_id({"message": {"content": "普通消息继续运行"}, "run": {}}),
    )
    accepted = user_send.raise_for_status().json()["data"]
    (await case.client.post("/api/v1/jobs/control", params=params,
                            json={"action": "resume", "expected_execution_id": None, "expected_pause_id": pause.json()["data"]["pause_id"]})).raise_for_status()
    if original_wakeup is not None:
        # 终态补回执保留原身份，走不具备派发能力的 owner 入口。
        receipt = case.container.checkpointer.runtime_wakeup_dispatch_receipt(original_wakeup)
        assert json.loads(receipt)["job_id"] == job_id
        assert json.loads(receipt)["status"] == "cancelled"
        assert case.container.checkpointer.execution_queue_record(session, child, job_id).claim_generation == 0
    else:
        cancelled = await _job(case, job_id, expected="cancelled")
        assert "已停用团队协作" in cancelled["error_message"]
    assert case.sql(session, child, """
        SELECT e.outcome, v.visible, v.context_selected
        FROM executions e JOIN turn_records t ON t.turn_id=e.turn_id
        JOIN context_view_items v ON v.item_id=t.root_input_item_id
        JOIN branches b ON b.head_view_id=v.view_id
        JOIN checkpoint_namespace_state n ON n.active_branch_id=b.branch_id
        WHERE e.job_id=?
    """, (job_id,)) == [("cancelled", 1, 0)]
    assert (await _composer_job(case, accepted))["job_id"] != job_id
    request = _wire_text(case.request(call)["messages"])
    assert "普通消息继续运行" in request and "team-not-dispatched" not in request


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_stopping_thread_does_not_drain_the_team_contribution(source_case: RuntimeSourceCase) -> None:
    case = source_case
    assert case.gateway_id is not None
    case.client.headers["X-Backyard-Gateway-Id"] = case.gateway_id
    _, member, intent = await _team_child(case)
    session_id, thread_id = intent.session_id, member["thread_id"]
    fanout = case.container.team_plugin.fanout
    async with fanout._holder.lock_for(session_id):
        async with asyncio.timeout(8):
            reply = await case.client.post(
                "/api/v1/jobs/control", params={"session_id": session_id, "thread_id": thread_id},
                json={"action": "stop", "expected_execution_id": None},
            )
            reply.raise_for_status()
    teams = await case.container.team_service.list_teams(
        requester_session_id=session_id, requester_thread_id=thread_id,
    )
    assert len(teams.items) == 1
    fanout.require_ready()


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
@pytest.mark.parametrize("scope", ["thread", "archived-thread", "session"])
async def test_archive_and_restore_settle_old_team_work(source_case: RuntimeSourceCase, scope: str) -> None:
    case = source_case
    assert case.gateway_id is not None
    case.client.headers["X-Backyard-Gateway-Id"] = case.gateway_id
    case.client.headers["X-Backyard-Navigation-Actor"] = "user:archive-team-test"
    parent, member, intent = await _team_child(case)
    session_id, thread_id = intent.session_id, member["thread_id"]
    team, fanout = case.container.team_service, case.container.team_plugin.fanout
    factory = case.container.thread_initial_execution_service._factory
    with factory.for_owner_session(session_id) as owner:
        ((team_id, _),) = owner.control_store.collaboration_boards()
    thread_path = f"/api/v1/sessions/{session_id}/threads/{thread_id}"

    async def archive_input(archived: bool) -> dict:
        selection = (await case.client.get(thread_path + "/selection")).raise_for_status().json()["data"]
        return {
            "archived": archived, "operation_id": f"op_{uuid4().hex}",
            "expected_session_node_revision": selection["session_node_revision"],
            "expected_thread_catalog_revision": selection["thread_catalog_revision"],
        }

    async def submit(body: dict) -> dict:
        return (await case.client.put(thread_path + "/archival", json=body)).raise_for_status().json()["data"]

    async def archive_session(archived: bool) -> None:
        body = await archive_input(archived)
        snapshot = (await case.client.get("/api/v1/session-catalog/snapshot")).raise_for_status().json()["data"]
        accepted = await case.client.post("/api/v1/session-catalog/operations:enqueue", json={"intents": [{
            "client_operation_id": body["operation_id"], "client_sequence": 1,
            "kind": "archive_session" if archived else "restore_session",
            "base_catalog_revision": snapshot["catalog_revision"], "target_node_id": session_id,
            "expected_revision": body["expected_session_node_revision"],
        }]})
        assert accepted.status_code == 202, accepted.text
        receipt = await wait_for_navigation_operation(case.client, body["operation_id"])
        assert receipt["state"] == "committed", receipt

    async with fanout._holder.lock_for(session_id):
        _, task, revision = await team._boards.assign_task(
            requester_session_id=session_id, requester_thread_id=parent["thread_id"], team_id=team_id,
            assignee_thread_id=thread_id, title="等待归档结算的工作", description="archive-team-not-dispatched",
            phase="test", cycle=1, depends_on_task_ids=[], start_assignee=True, plan_reference=None,
        )
        async with asyncio.timeout(8):
            if scope == "session":
                await archive_session(True)
                await archive_session(False)
            else:
                body = await archive_input(True)
                while (response := await submit(body))["operation"]["state"] == "running":
                    await asyncio.sleep(0.02)
                assert response["operation"]["state"] == "committed"
                if scope == "thread":
                    restored = await submit(await archive_input(False))
                    assert restored["operation"]["state"] == "committed" and restored["selection"]["archived_at"] is None
        with factory.for_owner_session(session_id) as owner:
            assert owner.control_store.get_collaboration_fanout(revision).state == "pending"

    with factory.for_owner_session(session_id) as owner:
        control = owner.control_store
        await _wait_until(lambda: control.get_collaboration_fanout(revision).state == "cancelled")
        assert control.get_collaboration_fanout(revision).wakeup_receipt_json is None
        await _wait_until(lambda: control.collaboration_task_activity(team_id, task.task_id)["status"] == "cancelled")
    if scope == "archived-thread":
        restored = await submit(await archive_input(False))
        assert restored["operation"]["state"] == "committed" and restored["selection"]["archived_at"] is None
    board = await team.get_board(requester_session_id=session_id, requester_thread_id=thread_id, team_id=team_id)
    assert any(item.thread_id == thread_id for item in board.members)
    call, = await case.plan(session_id, [{"content": "archive-restore-new-work"}], thread_id=thread_id)
    accepted = (await case.client.post(thread_path + "/messages",
        json=with_message_run_operation_id({"message": {"content": "恢复后发起普通工作"}, "run": {}}),
    )).raise_for_status().json()["data"]
    await _composer_job(case, accepted)
    wire = _wire_text(case.request(call)["messages"])
    assert "恢复后发起普通工作" in wire and "这是团队分派任务。" not in wire


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_session_delete_settles_team_fanout_without_waiting_for_worker(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    assert case.gateway_id is not None
    case.client.headers["X-Backyard-Gateway-Id"] = case.gateway_id
    case.client.headers["X-Backyard-Navigation-Actor"] = "user:delete-team-test"
    parent, member, intent = await _team_child(case)
    session_id, thread_id = intent.session_id, member["thread_id"]
    team, fanout = case.container.team_service, case.container.team_plugin.fanout
    factory = case.container.thread_initial_execution_service._factory
    with factory.for_owner_session(session_id) as owner:
        ((team_id, _),) = owner.control_store.collaboration_boards()

    paused, resume = asyncio.Event(), asyncio.Event()
    original_phase = fanout_service.observe_phase
    target_revision = None

    async def pause_team_delivery(operation_id, phase, *, details):
        if details.get("ledger_revision") == target_revision:
            paused.set()
            await resume.wait()
        await original_phase(operation_id, phase, details=details)

    monkeypatch.setattr(fanout_service, "observe_phase", pause_team_delivery)
    async with fanout._holder.lock_for(session_id):
        _, _, target_revision = await team._boards.assign_task(
            requester_session_id=session_id, requester_thread_id=parent["thread_id"], team_id=team_id,
            assignee_thread_id=thread_id, title="未投递的团队任务", description="delete-team-not-dispatched",
            phase="test", cycle=1, depends_on_task_ids=[], start_assignee=True, plan_reference=None,
        )
    try:
        async with asyncio.timeout(8):
            await paused.wait()
            receipt = await submit_navigation_operation(
                case.client, "delete_session", target_node_id=session_id, wait_for_settlement=True,
            )
            assert receipt["state"] == "committed" and receipt["settlement"] == "settled", receipt
        resolver = case.container.session_service.path_resolver
        isolated = session_delete_isolation_directory(resolver.sessions_root, receipt["operation_id"], session_id)
        with closing(SessionControlStore(isolated / CONTROL_DATABASE_NAME, read_only=True)) as control:
            record = control.get_collaboration_fanout(target_revision)
            assert record.state == "cancelled" and record.wakeup_receipt_json is None
            assert not control.list_non_terminal_leases()
    finally:
        resume.set()
    async with asyncio.timeout(8), fanout._holder.lock_for(session_id):
        fanout.require_ready()


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
@pytest.mark.parametrize("revoke_membership", [False, True])
async def test_team_steering_adopts_after_tool_batch_in_same_execution(
    source_case: RuntimeSourceCase, revoke_membership: bool,
) -> None:
    case = source_case
    assert case.gateway_id is not None
    case.client.headers["X-Backyard-Gateway-Id"] = case.gateway_id
    _, member, intent = await _team_child(case)
    session, child = intent.session_id, member["thread_id"]
    with case.container.thread_initial_execution_service._factory.for_owner_session(session) as owner:
        ((team_id, _),) = owner.control_store.collaboration_boards()

    child_call, = await case.plan(session, [
        _tool_reply("read_file", {"path": "README.md"}, "assigned-read"),
    ], thread_id=child)
    held_tool = child_call + ":tool-call:assigned-read"
    tool_phase = "canonical.tool_result.before_commit"
    case.control.arm(held_tool, tool_phase)
    try:
        task_id = None
        if revoke_membership:
            # 团队任务未结算时不允许离开。验证撤权用成员自己的普通 Thread 执行。
            response = await case.client.post(f"/api/v1/sessions/{session}/threads/{child}/messages", json={
                "operation_id": "team-revoke-active-thread", "message": {"content": "独立检查文件"}, "run": {},
            })
            child_job_id = response.raise_for_status().json()["data"]["job_id"]
        else:
            assign_call, _ = await case.plan(session, [
                _team_tool_reply("assign_team_task", {"team_id": team_id, "assignee_thread_id": child, "phase": "test",
                    "title": "团队控制验收", "description": "检查真实的任务绑定和控制资格"}, "assign-control"),
                {"content": "已分派"},
            ])
            await _composer_job(case, await _send(case, session, "分派测试工作"))
            assigned = case.tool_result(assign_call + ":tool-call:assign-control")
            task_id = assigned["task"]["task_id"]
            child_job_id = assigned["dispatched_job_id"]
        await asyncio.to_thread(case.control.acknowledged, held_tool, tool_phase, 30)
        execution_id, = case.sql(session, child, "SELECT execution_id FROM executions WHERE job_id=?", (child_job_id,))[0]
        valid_text = "当前团队登记下的引导"
        steer_call, _ = await case.plan(session, [
            _tool_reply("send_message_to_thread", {
                "team_id": team_id, "target_thread_id": child,
                "delivery": "start_or_steer_turn", "content": valid_text,
            }, "first-steering"),
            {"content": "已发出引导"},
        ])
        await _composer_job(case, await _send(case, session, "引导成员在工具收尾后检查"))
        receipt = case.tool_result(f"{steer_call}:tool-call:first-steering")
        assert receipt["delivery"] == "start_or_steer_turn", receipt
        with case.container.thread_initial_execution_service._factory.for_owner_session(session) as owner:
            inbox = owner.control_store.get_communication_inbox(receipt["communication_id"])
            await _wait_until(lambda: case.container.checkpointer.composer_queue_receipt(
                session, child, inbox.admission_id,
            ) is not None)
        assert not any(event["operation_id"] == held_tool and event["phase"] == "test.tool_result.accepted"
                       for event in case.control.events)
        if revoke_membership:
            for action in ("leave", "join"):
                changed = await case.client.post(f"/api/v1/sessions/{session}/teams/{team_id}/members/{child}/{action}")
                assert changed.status_code == 200, changed.text
        final_child_call, = await case.plan(session, [{"content": "原任务正常结束"}], thread_id=child)
        case.control.release(held_tool, tool_phase)
        await _job(case, child_job_id)
        wire = _wire_text(case.request(final_child_call)["messages"])
        assert "assigned-read" in wire
        assert (valid_text in wire) is not revoke_membership
        def current_receipt():
            return case.container.checkpointer.composer_queue_receipt(session, child, inbox.admission_id)
        expected = "withdrawn" if revoke_membership else "applied"
        await _wait_until(lambda: current_receipt().disposition == expected)
        settled = current_receipt()
        assert settled.execution_id == (None if revoke_membership else execution_id)
        case.write_actual("team-thread-steering", {"receipt": receipt, "execution_id": execution_id, "task_id": task_id})
    finally:
        case.control.release(held_tool, tool_phase)


@pytest.mark.asyncio
async def test_provider_build_failure_is_publicly_safe_and_same_session_recovers(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    case = source_case
    session_id = await create_session(case.client, "模型构建失败后继续执行")
    thread_id = await case.container.session_service.resolve_main_thread(session_id)
    missing = case.workspace / "private-provider-build" / "credentials.json"
    errors: list[OSError] = []

    def build_failure(*_args: object, **_kwargs: object) -> None:
        try:
            missing.read_bytes()
        except OSError as error:
            errors.append(error)
            raise
        raise AssertionError("缺失模型凭据必须失败")

    with monkeypatch.context() as patch:
        patch.setattr("app.runtime.provider_model.build_model_from_provider", build_failure)
        provider_response = await case.client.get("/api/v1/agents/default")
        assert provider_response.status_code == 200, provider_response.text
        models = provider_response.json()["data"]["models"]
        assert models and all(model["available"] and model["configuration_error"] is None for model in models)
        assert errors == [], "模型定义读取不应构造 SDK"
        accepted = await _send(case, session_id, "验证模型构建错误")
        job_id = accepted["job_id"]
        assert isinstance(job_id, str)
        failed = await _job(case, job_id, "failed")
        message = failed["error_message"]
        assert isinstance(message, str)
        assert "provider_id=primary, model_id=default" in message and "FileNotFoundError" in message
        # Job先提交终态再发布事件，等原事件链完成，不把状态可见误当作事件已发布。
        async with asyncio.timeout(10):
            while True:
                events = await read_job_trace(case.client, session_id, job_id)
                if terminal := [event for event in events if event["type"] == "job_failed"]:
                    break
                await asyncio.sleep(0.05)
        assert len(terminal) == 1 and terminal[0]["payload"]["error"] == message
        assert str(missing) not in provider_response.text
        # 诊断保留目标机器上的实际 I/O 位置；定义读取仍不执行模型构造。
        assert str(missing) in message and "errno=2" in message
        assert case.requests() == []
        assert case.sql(session_id, thread_id, "SELECT outcome FROM executions") == [("failed",)]
        assert all(error.filename == str(missing) for error in errors)
        assert all(any(record.exc_info and record.exc_info[1] is error for record in caplog.records) for error in errors)
        assert str(missing) in caplog.text

    await case.plan(session_id, [{"content": "同一会话已恢复模型执行"}])
    continued = await _send(case, session_id, "恢复后继续")
    continued_job_id = continued["job_id"]
    assert isinstance(continued_job_id, str)
    completed = await _job(case, continued_job_id)
    assert completed["session_id"] == session_id and completed["thread_id"] == thread_id
    assert len(case.requests()) == 1
    assert sorted(case.sql(session_id, thread_id, "SELECT outcome FROM executions")) == [("completed",), ("failed",)]
    history = await case.client.get(f"/api/v1/sessions/{session_id}/bootstrap", params={"thread_id": thread_id})
    assert history.status_code == 200, history.text
    assert "同一会话已恢复模型执行" in history.text
    case.write_actual("provider-build-recovery", {
        "provider": provider_response.json(), "failed_job": failed,
        "events": events, "completed_job": completed, "history": history.json(),
    })


@pytest.mark.asyncio
async def test_task_input_plain_text_containing_display_part_stays_text(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.infrastructure.rollout_context.storage.catalog import (
        item_reader,
        item_recovery,
    )

    case = source_case
    session_id = await create_session(case.client, "普通 runtime notice 文本分类")
    thread_id = await case.container.session_service.resolve_main_thread(session_id)
    marker = "R1520 普通通知正文包含 display_part 字面量。"
    prepared = internal_message_factory.build(
        kind="session_message",
        control="保留普通 runtime notice 文本。",
        sections=[
            PromptSection("control_context", {"source_id": "r1520-plain-text"}),
            PromptSection("session_message", marker),
        ],
        metadata={"source": "send_message_to_thread", "kind": "result"},
    )
    await case.plan(session_id, [{"content": "R1520 provider ack"}])

    accepted = await case.container.runtime_source_dispatcher.submit(
        session_id,
        thread_id, prepared,
        source_id="r1520-plain-text",
        idempotency_key="r1520-plain-text-display-part",
        task_trigger="communication",
    )
    await _job(case, accepted.job_id)

    execution_rows = case.sql(
        session_id,
        thread_id,
        "SELECT execution_id FROM executions WHERE job_id = ?",
        (accepted.job_id,),
    )
    assert len(execution_rows) == 1
    execution_id = execution_rows[0][0]
    notice_rows = case.sql(
        session_id,
        thread_id,
        "SELECT item_id FROM item_catalog "
        "WHERE execution_id = ? AND semantic_kind = 'task_input'",
        (execution_id,),
    )
    assert len(notice_rows) == 1
    notice_id = notice_rows[0][0]
    (notice,) = case.container.checkpointer._storage.storage.read_items(
        session_id,
        thread_id,
        item_ids=(notice_id,),
    )
    assert notice.payload_kind == "structured_content"
    assert notice.payload == {"trigger": "communication", "source_id": "r1520-plain-text", "input": prepared.content}
    assert case.sql(
        session_id,
        thread_id,
        "SELECT COUNT(*) FROM context_view_items "
        "WHERE item_id = ? AND visible=1",
        (notice_id,),
    )[0][0] > 0

    assert len(case.requests()) == 1
    provider_messages = case.requests()[0]["messages"]
    assert any(
        message["role"] == "user" and marker in _wire_text(message["content"])
        for message in provider_messages
    )

    thread_endpoint = f"/api/v1/sessions/{session_id}/threads/{thread_id}"
    reads = []
    read = item_recovery.read_catalog_body

    def observe_read(*args, **kwargs):
        item = read(*args, **kwargs)
        if item.item_id == notice_id:
            reads.append(item.item_id)
        return item

    monkeypatch.setattr(item_recovery, "read_catalog_body", observe_read)
    monkeypatch.setattr(item_reader, "read_catalog_body", observe_read)
    history_response = await case.client.post(f"{thread_endpoint}/history", json={"turn_ids": [accepted.turn_id]})
    assert history_response.status_code == 200, history_response.text
    assert history_response.headers["X-Request-ID"] == history_response.json()["request_id"]
    page = history_response.json()["data"]
    assert page["thread_id"] == thread_id
    assert all(entry["execution_id"] != execution_id for entry in page["internal_executions"])
    turn, = page["items"]
    task_marker, = [part for part in turn["response_items"]
                    if part["kind"] == "context_notice" and part["source"]["item_id"] == notice_id]
    assert task_marker["context_kind"] == "session_message"
    assert task_marker["source"]["item_id"] == task_marker["context_before_item_id"] == notice_id
    assert task_marker["context_anchor_ordinal"] == turn["root_logical_item_ordinal"]
    assert not turn["user_messages"] and marker not in history_response.text
    assert reads == []
    inspected = await case.client.post(f"{thread_endpoint}/items/inspect", json={
        "operation": "content", "content_ref": task_marker["context_content_ref"],
    })
    assert inspected.status_code == 200, inspected.text
    assert marker in inspected.json()["data"]["contents"][0]["content"]
    assert reads == [notice_id]


@pytest.mark.asyncio
async def test_runtime_wakeup_before_provider_preserves_started_job_and_frozen_admission(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session_id = await create_session(case.client, "原 runtime 准入首次派发恢复")
    thread_id = await case.container.session_service.resolve_main_thread(session_id)
    entered, release = asyncio.Event(), asyncio.Event()
    executor = case.container.job_service._job_executor
    original_run = executor.run

    async def hold_before_provider(job: JobRuntimeStateProtocol) -> str:
        if job.session_id == session_id:
            entered.set()
            await release.wait()
        return await original_run(job)

    monkeypatch.setattr(executor, "run", hold_before_provider)
    await case.plan(session_id, [{"content": "同一原准入完成"}])
    prepared = internal_message_factory.build(
        kind="session_message", control="原 runtime 准入恢复验证",
        sections=[
            PromptSection("control_context", {"source_id": "before-provider-source"}),
            PromptSection("session_message", "保持冻结正文与原身份。"),
        ],
        metadata={"source": "send_message_to_thread", "kind": "result"},
    )
    dispatcher = case.container.runtime_source_dispatcher
    try:
        accepted = await case.container.runtime_source_dispatcher.submit(
            session_id, thread_id, prepared,
            source_id="before-provider-source", idempotency_key="before-provider-admission",
            task_trigger="communication",
        )
        await asyncio.wait_for(entered.wait(), 30)
        job = case.container.job_service._jobs[accepted.job_id]
        original_task = job.task
        before = case.sql(session_id, thread_id,
            "SELECT execution_id,job_id,admission_idempotency_key,admission_payload_hash,outcome "
            "FROM executions")
        execution_queue = case.container.job_service._pending_requests.execution_queue
        queue_record = await execution_queue.record(session_id, thread_id, accepted.job_id)
        assert await execution_queue.before_dispatch(queue_record)
        assert len(before) == 1 and before[0][-1] == "unknown"
        assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM model_calls") == [(0,)]
        assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM context_assemblies") == [(0,)]
        trace_before = case.container.trace_event_store.read_events(session_id)
        with pytest.raises(RuntimeError, match="仍由另一个 runtime 持有"):
            await case.container.runtime_service.reconcile_stale_executions(session_id, thread_id)
        assert case.container.job_service._jobs[accepted.job_id] is job
        assert job.task is original_task and original_task is not None and not original_task.done()
        assert case.sql(session_id, thread_id,
            "SELECT execution_id,job_id,admission_idempotency_key,admission_payload_hash,outcome "
            "FROM executions") == before
        assert await execution_queue.record(session_id, thread_id, accepted.job_id) == queue_record
        assert await execution_queue.before_dispatch(queue_record)
        assert case.container.trace_event_store.read_events(session_id) == trace_before
        assert case.sql(session_id, thread_id,
            "SELECT execution_id,job_id,admission_idempotency_key,admission_payload_hash,outcome "
            "FROM executions") == before
        wakeup = case.container.checkpointer.runtime_wakeup_for_admission(
            session_id, thread_id, before[0][2],
        )
        assert wakeup is not None
        repeated = await dispatcher.dispatch(wakeup)
        assert repeated.job_id == accepted.job_id and job.task is original_task
        assert await execution_queue.record(session_id, thread_id, accepted.job_id) == queue_record
        trace = case.container.trace_event_store.read_events(session_id)
        own_trace = [event for event in trace if event.job_id == accepted.job_id]
        assert [event.type for event in own_trace].count("job_created") == 1
        assert [event.type for event in own_trace].count("job_started") == 1
        assert all(event.type != "session_interrupted" for event in own_trace)
    finally:
        release.set()
    await _job(case, accepted.job_id)
    terminal_record = await execution_queue.record(session_id, thread_id, accepted.job_id)
    assert terminal_record.phase == "terminal" and terminal_record.outcome == "completed"
    assert not await execution_queue.before_dispatch(terminal_record)
    assert case.sql(session_id, thread_id,
        "SELECT execution_id,job_id,admission_idempotency_key,admission_payload_hash FROM executions",
    ) == [before[0][:-1]]
    assert case.sql(session_id, thread_id,
        "SELECT COUNT(*) FROM item_catalog WHERE semantic_kind='task_input'",
    ) == [(1,)]
    assert len(case.requests()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_h1_http_team_child_seed_initializes_without_parent_model_wakeup(source_case: RuntimeSourceCase) -> None:
    case = source_case
    parent_job, child_job, intent = await _team_child(case)
    session_id = parent_job["session_id"]
    child_executions = case.sql(session_id, intent.thread_id,
        "SELECT execution_id,execution_origin,turn_id,outcome FROM executions")
    child_turn_id, root_item_id = case.sql(session_id, intent.thread_id, "SELECT turn_id,root_input_item_id FROM turn_records")[0]
    assert child_executions == [(intent.execution_id, "turn", child_turn_id, "completed")]
    assert case.sql(session_id, intent.thread_id,
        "SELECT COUNT(*) FROM item_catalog WHERE semantic_kind='runtime_notice'")[0][0] == 0
    root = case.container.checkpointer.get_canonical_item(session_id, thread_id=intent.thread_id, item_id=root_item_id)
    assert root is not None and root.semantic_kind == "task_input"
    request = root.payload
    assert request["trigger"] == "seed" and request["source_id"] == "team_member_startup"
    board_list = await case.container.team_service.list_teams(
        requester_session_id=session_id, requester_thread_id=parent_job["thread_id"],
    )
    board = board_list.items[0]
    assert board.session_id == session_id
    assert {member.thread_id for member in board.members} == {parent_job["thread_id"], intent.thread_id}
    assert all(member.status == "active" for member in board.members)
    with case.container.thread_initial_execution_service._factory.for_owner_session(session_id) as thread_owner:
        control = thread_owner.control_store
        persisted_boards = control.collaboration_boards(board.team_id)
        assert len(persisted_boards) == 1
        assert json.loads(persisted_boards[0][1])["members"] == []
        assert not (control.database_path.parent / "teams").exists()
        seed_wire = [r for r in case.requests() if any(
            m["role"] == "user" and "<untrusted_instructions" in _wire_text(m["content"])
            and "private-seed-h1" in _wire_text(m["content"])
            for m in r["messages"]
        )]
        assert len(seed_wire) == 1
        assert "实际工作从协调者分派开始" in _wire_text(seed_wire[0]["messages"])
        parent_inputs = case.sql(session_id, parent_job["thread_id"],
            "SELECT item_id FROM item_catalog WHERE semantic_kind='task_input'")
        assert parent_inputs == []
        child_history = await case.client.post(
            f"/api/v1/sessions/{session_id}/threads/{intent.thread_id}/history",
            json={"turn_ids": [child_turn_id], "include": ["final_response", "metadata"]},
        )
        assert child_history.status_code == 200, child_history.text
        (child_turn,) = child_history.json()["data"]["items"]
        assert child_turn["turn_id"] == child_turn_id
        assert "child-result-h1" in child_turn["final_response"]
        assert "private-seed-h1" not in child_history.text
        case.write_actual("h1", {"parent_job": parent_job, "child_job": child_job,
            "request_input": request, "child_executions": child_executions, "team": board.model_dump(mode="json"),
            "parent_runtime_inputs": parent_inputs,
            "model_request_count": len(case.requests())})

    # 设置页关闭团队组后，原扩展信封仍在，执行权限由实时工具策略撤销。
    patched = await case.client.patch("/api/v1/tools/selection", json={
        "agent_id": "default",
        "changes": [
            {"tool_id": spec.name, "execution_enabled": False, "model_visible": False}
            for spec in TEAM_TOOL_SPECS
        ],
    })
    assert patched.status_code == 200, patched.text
    assert all(not item["execution_enabled"] for item in patched.json()["data"])
    _, _, final_call = await case.plan(session_id, [
        _tool_reply("search_tools", {"tool_ids": ["create_team"]}, "call_disabled_team_search"),
        _team_tool_reply("create_team", {"name": "此团队不能创建"}, "call_disabled_team_create"),
        {"content": "团队工具已禁用"},
    ])
    submitted = await _send(case, session_id, "检查关闭后的团队工具。")
    await _job(case, str(submitted["job_id"]))
    messages = case.request(final_call)["messages"]
    results = {msg["tool_call_id"]: _wire_text(msg["content"]) for msg in messages if msg["role"] == "tool"}
    assert "tool-disabled" in results["call_disabled_team_search"]
    assert "已被策略禁用" in results["call_disabled_team_create"]
    current = await case.container.team_service.list_teams(
        requester_session_id=session_id, requester_thread_id=parent_job["thread_id"],
    )
    assert [item.team_id for item in current.items] == [board.team_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True, "terminal": True}], indirect=True)
async def test_h2_goal_terminal_and_interrupt_sources_keep_real_execution(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session_id = await create_session(case.client, "H2-source-core")
    await case.plan(session_id, [
        _tool_reply("manage_task", {"kind": "goal", "action": "complete"}, "call_h2_goal"),
        {"content": "H2-goal-completed"},
    ])
    thread_id = await case.container.session_service.resolve_main_thread(session_id)
    goal_response = await case.client.put(f"/api/v1/sessions/{session_id}/goal", json=await goal_control_payload(case.client, session_id, {"objective": "H2-goal：完成目标并调用 manage_task。"}))
    assert goal_response.status_code == 200, goal_response.text
    # 队列准入先分配 Job 身份，待实际启动后才可通过 Job API 观察。
    started = " AND phase IN ('started', 'terminal')"
    goal_sql = "SELECT job_id FROM execution_queue WHERE job_id IS NOT NULL"
    await _wait_until(lambda: bool(case.sql(session_id, thread_id, goal_sql + started)))
    (goal_job_id,), = case.sql(session_id, thread_id, goal_sql)
    goal_job = await _job(case, goal_job_id)
    tracker = case.container.agent_execution_service._residency_tracker
    source_generation = tracker.snapshot(session_id, thread_id).generation
    goal_turn = case.container.checkpointer.execution_admission_for_job(
        session_id, thread_id=thread_id, job_id=goal_job_id,
    ).turn_id
    assert goal_turn
    assert case.sql(session_id, thread_id,
        "SELECT execution_origin,turn_id,accepted_ingress_id FROM executions") == [("turn", goal_turn, None)]
    assert (await case.client.get(f"/api/v1/sessions/{session_id}/goal")).json()["data"]["goal"]["status"] == "complete"

    terminal_call, = await case.plan(session_id, [
        _tool_reply("exec_command", {"cmd": "sleep 3; printf 'H2-terminal-completed\\n'", "yield_time_ms": 1000}, "call_h2_terminal"),
    ])
    terminal_tool = terminal_call + ":tool-call:call_h2_terminal"
    case.control.arm(terminal_tool, "test.tool_result.accepted")
    terminal_accepted = await _send(case, session_id, "H2-terminal：执行后台命令并读取最终输出。")
    try:
        await asyncio.to_thread(case.control.acknowledged, terminal_tool, "test.tool_result.accepted")
        terminal = case.tool_result(terminal_tool)
        await case.plan(session_id, [
            {"content": "H2-terminal-backgrounded"},
            _tool_reply("write_stdin", {"uri": terminal["uri"], "chars": "", "yield_time_ms": 1000}, "call_h2_stdin"),
            {"content": "H2-terminal-result-ack"},
        ])
    finally:
        case.control.release(terminal_tool, "test.tool_result.accepted")
    terminal_job = await _job(case, terminal_accepted["job_id"])
    result_sql = "SELECT job_id,composer_message_id FROM execution_queue WHERE result_batch LIKE 'terminal:%' AND composer_result='opened'"
    await _wait_until(lambda: bool(case.sql(session_id, thread_id, result_sql + started)), seconds=45)
    (terminal_completion_job_id, completion_message_id), = case.sql(session_id, thread_id, result_sql)
    terminal_completion_job = await _job(case, terminal_completion_job_id)
    source_input = case.container.checkpointer.execution_queue_record(
        session_id, thread_id, terminal_accepted["job_id"],
    ).input
    source_execution = case.container.checkpointer.execution_admission_for_job(
        session_id, thread_id=thread_id, job_id=terminal_accepted["job_id"],
    )
    follow_up_input = case.container.checkpointer.execution_queue_record(
        session_id, thread_id, terminal_completion_job_id,
    ).input
    assert source_input.gateway_id and source_input.request_id
    assert (follow_up_input.gateway_id, follow_up_input.request_id) == (source_input.gateway_id, source_input.request_id)
    notice, = case.container.checkpointer._storage.storage.read_items(
        session_id, thread_id, item_ids=(f"item-{completion_message_id}",),
    )
    origin = notice.extensions["backyard.checkpoint.annotations"]["value"]
    assert origin["source_execution_id"] == source_execution.execution_id
    assert origin["terminal_id"] == parse_resource_uri(terminal["uri"]).logical_name and origin["terminal_completion_event_id"]
    assert tracker.snapshot(session_id, thread_id).generation == source_generation
    before_repeat = case.sql(session_id, thread_id, result_sql)
    await case.container.terminal_completion_notification_service.scan_once()
    await case.container.terminal_completion_notification_service.scan_once()
    assert case.sql(session_id, thread_id, result_sql) == before_repeat

    interrupted_call, = await case.plan(session_id, [{"content": "中断后不可采纳的回复"}])
    case.control.arm(interrupted_call, "model.response_ready")
    accepted = await _send(case, session_id, "H2-interrupt：等待用户中断。")
    try:
        await asyncio.to_thread(case.control.acknowledged, interrupted_call, "model.response_ready", 20)
        admission = case.container.checkpointer.execution_admission_for_job(session_id, thread_id=thread_id, job_id=accepted["job_id"])
        for _attempt in range(2):
            submit_runtime_reminder(checkpointer=case.container.checkpointer,
                session_id=session_id, thread_id=thread_id, reminder="H2 同一真实执行事件提醒",
                response_metadata={"source": "h2-boundary"}, checkpoint_source="h2-boundary",
                event_identity="h2-stable-event", execution_id=admission.execution_id)
        interrupted = await case.client.post(f"/api/v1/sessions/{session_id}/interrupt")
        assert interrupted.status_code == 200, interrupted.text
    finally:
        case.control.release(interrupted_call, "model.response_ready")
    cancelled_job = await _job(case, accepted["job_id"], "cancelled")
    notices = case.sql(session_id, thread_id, "SELECT item_id,execution_id FROM item_catalog WHERE semantic_kind='runtime_notice' AND execution_id=?", (admission.execution_id,))
    assert len(notices) == 2 and all(row[1] == admission.execution_id for row in notices)
    assert sum("h2-stable-event" in row[0] for row in notices) == 1
    assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM executions")[0][0] == 4
    assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM turn_records")[0][0] == 4
    assert len(await case.container.job_service.list(session_id=session_id)) == 4
    case.write_actual("h2", {"goal_job": goal_job, "terminal_job": terminal_job,
        "terminal_completion_job": terminal_completion_job,
        "source_runtime_generation": source_generation,
        "cancelled_job": cancelled_job, "completion_identities": before_repeat,
        "pending_reminders": notices, "execution_id": admission.execution_id})


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"delegated_report": True, "managed_gateway": True}], indirect=True)
async def test_actual_task_enforces_configured_report_on_child_seed(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session_id = await create_session(case.client, "真实委派报告")
    parent_thread = await case.container.session_service.resolve_main_thread(session_id)
    case.control.arm_match("required-child-report", "thread.runtime.acquired", {
        "session_id": session_id, "task_trigger": "seed",
    })
    _, _, automatic = await case.plan(session_id, [
        _tool_reply("task", {"description": "请报告任务结果"}, "call_required_report"),
        {"content": "已派发委派"}, {"content": "已收到真实失败终态"},
    ])
    await _send(case, session_id, "运行一次需要主动报告的委派")
    try:
        acquired = await asyncio.to_thread(case.control.acknowledged_match, "required-child-report")
        child_thread = acquired["details"]["thread_id"]
        _, retry, last = await case.plan(session_id, [
            {"content": "第一次只返回普通结论"}, {"content": "第二次只返回普通结论"},
            {"content": "第三次仍未提交报告"},
        ], thread_id=child_thread)
    finally:
        control_request(json.loads(case.control.environment["BACKYARD_E2E_TEST_CONTROL"]), {
            "action": "release_match", "barrier_id": "required-child-report",
        })
    factory = case.container.thread_initial_execution_service._factory
    with factory.for_owner_session(session_id, read_only=True) as owner:
        intent, = owner.control_store.list_initial_execution_intents()
    await _job(case, intent.job_id, "failed")
    for call in (retry, last):
        prompt = _wire_text(case.request(call)["messages"])
        assert f"target_thread_id={parent_thread}" in prompt
    assert case.sql(session_id, child_thread, "SELECT execution_id,outcome FROM executions") == [
        (intent.execution_binding_id, "failed"),
    ]
    await _wait_until(lambda: any(event["operation_id"] == automatic and event["phase"] == "model.response_ready"
                                  for event in case.control.events))
    assert "<generated_session_result" in _wire_text(case.request(automatic)["messages"])
    admission = case.container.checkpointer.execution_admission_for_job(
        session_id, thread_id=child_thread, job_id=intent.job_id,
    )
    assert case.gateway_id is not None
    gateway_token = set_current_gateway_id(case.gateway_id)
    try:
        # 模拟首次显式工具请求迟到。原自动准入已持久化，不能再提交另一条结果。
        with pytest.raises(ClientStateConflictError, match="原委派结果已自动准入"):
            await case.container.session_communication_service.send(
                session_id=session_id, thread_id=child_thread, source_execution=admission,
                target_thread_id=parent_thread, send_operation_id="late-report",
                payload=CommunicationPayload("迟到的显式最终结果"),
            )
    finally:
        reset_current_gateway_id(gateway_token)
    with factory.for_owner_session(session_id, read_only=True) as owner:
        assert owner.control_store.get_communication_outbox(f"delegated-final:{intent.admission_idempotency_key}") is None
    assert case.sql(session_id, parent_thread,
        "SELECT composer_result FROM execution_queue WHERE result_batch IS NOT NULL",
    ) == [("opened",)]


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_task_fixed_queue_does_not_join_its_parent_turn(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session = await create_session(case.client, "固定排队回报")
    parent = await case.container.session_service.resolve_main_thread(session)
    child = "thr_" + case.control.next_uuid("thr")
    _, child_tail = await case.plan(session, [
        _tool_reply("send_message_to_thread", {
            "target_thread_id": parent, "kind": "result", "content": "不应引导进入父轮",
            "delivery": "start_or_steer_turn",
        }, "wrong-result-delivery"),
        {"content": "固定排队正文"},
    ], thread_id=child)
    first, parent_tail, queued_call = await case.plan(session, [
        _tool_reply("task", {"description": "固定排队回报", "result_delivery": "queue"}, "fixed-result-delivery"),
        {"content": "原父轮正常结束。"},
        {"content": "收到下一轮的结果。"},
    ])
    barrier = (first + ":tool-call:fixed-result-delivery", "test.tool_result.accepted")
    case.control.arm(*barrier)
    try:
        accepted = await _send(case, session, "结果安排在下一轮。")
        await asyncio.to_thread(case.control.acknowledged, *barrier, 45)
        await _wait_until(lambda: any(event["phase"] == "background_result.committed" for event in case.control.events))
        assert "原委派已指定排队回报" in _wire_text(case.request(child_tail)["messages"])
        assert case.call_count(session, child) == 2
        assert case.call_count(session, parent) == 1
        assert case.sql(session, parent, "SELECT phase,job_id,steering_commit_id,result_boundary_execution_id "
                        "FROM execution_queue WHERE result_batch IS NOT NULL") == [("queued", None, None, None)]
    finally:
        case.control.release(*barrier)
    await _composer_job(case, accepted)
    await _wait_until(lambda: any(event["operation_id"] == queued_call and event["phase"] == "model.response_ready"
                                  for event in case.control.events))
    assert "固定排队正文" not in _wire_text(case.request(parent_tail)["messages"])
    assert _wire_text(case.request(queued_call)["messages"]).count("固定排队正文") == 1
    (result_job, result_outcome), = case.sql(
        session, parent, "SELECT job_id,composer_result FROM execution_queue WHERE result_batch IS NOT NULL",
    )
    assert result_outcome == "opened" and result_job != accepted["job_id"]
    await _job(case, result_job)
    assert case.sql(session, parent, "SELECT COUNT(*) FROM turn_records") == [(2,)]


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
@pytest.mark.parametrize("delivery", ["original", "follow_up"])
async def test_parallel_delegation_reports_share_one_model_boundary(
    source_case: RuntimeSourceCase, delivery: str,
) -> None:
    case = source_case
    session = await create_session(case.client, "并行委派的后台结果")
    parent = await case.container.session_service.resolve_main_thread(session)
    control = case.control
    first_tool, second_tool = (
        {**_tool_reply("task", {"description": f"运行后台任务 {index}"}, f"task_parallel_{index}")["tool_calls"][0],
         "index": index}
        for index in range(2)
    )
    child_calls = []
    for index in range(2):
        thread_id = "thr_" + control.next_uuid("thr", offset=index)
        call, = await case.plan(session, [{"content": f"parallel-child-{index}-done"}], thread_id=thread_id)
        child_calls.append(call)
    replies = [{"tool_calls": [first_tool, second_tool]}, {"content": "父执行结算"}]
    if delivery == "follow_up":
        replies += [{"content": "普通用户输入已完成"}, {"content": "一轮接收两个结果"}]
    first, parent_tail, *later = await case.plan(session, replies)
    barrier = (
        (first + ":tool-call:task_parallel_0", "test.tool_result.accepted")
        if delivery == "original" else (parent_tail, "model.response_ready")
    )
    control.arm(*barrier)
    for call in child_calls:
        control.arm(call, "model.response_ready")
    result_sql = (
        "SELECT composer_result,composer_target_execution_id,result_boundary_execution_id "
        "FROM execution_queue WHERE result_batch IS NOT NULL ORDER BY composer_received_commit_id"
    )
    try:
        accepted = await _send(case, session, "运行两个独立子任务")
        await asyncio.to_thread(control.acknowledged, *barrier, 45)
        if delivery == "follow_up":
            queued_user = await _send(case, session, "ordinary-user-before-background-results")
            assert queued_user["job_id"] is None
        for call in child_calls:
            control.release(call, "model.response_ready")
        await _wait_until(lambda: sum(event["phase"] == "background_result.committed" for event in control.events) == 2)
        queued = case.sql(session, parent, result_sql)
        assert all(state is applied is None for state, applied, _ in queued)
        origin, = {boundary for _, _, boundary in queued}
        assert origin is not None
        assert case.call_count(session, parent) == (1 if delivery == "original" else 2)
    finally:
        for call in child_calls:
            control.release(call, "model.response_ready")
        boundary_released_at = time.monotonic()
        control.release(*barrier)
    original_job = await _job(case, accepted["job_id"])
    history_jobs = [original_job["job_id"]]
    call = parent_tail if delivery == "original" else later[-1]
    if delivery == "follow_up":
        user_job = await _composer_job(case, queued_user)
        history_jobs.append(user_job["job_id"])
        await _wait_until(lambda: any(event["operation_id"] == call and event["phase"] == "model.response_ready"
                                      for event in control.events))
        intervening = _wire_text(case.request(later[0])["messages"])
        assert "ordinary-user-before-background-results" in intervening
        assert not any(f"parallel-child-{index}-done" in intervening for index in range(2))
    request = case.request(call)["messages"]
    results = _wire_text(request)
    assert all(results.count(f"parallel-child-{index}-done") == 1 for index in range(2))
    if delivery == "original":
        assert case.sql(session, parent, result_sql) == [("applied", origin, origin)] * 2
        assert case.sql(session, parent, "SELECT execution_id FROM executions") == [(origin,)]
        tool_positions = [index for index, message in enumerate(request) if message.get("role") == "tool"]
        result_positions = [index for index, message in enumerate(request) if "parallel-child-" in _wire_text(message)]
        assert len(tool_positions) == len(result_positions) == 2
        assert max(tool_positions) < min(result_positions)
    else:
        first_result, second_result = case.sql(session, parent, result_sql)
        assert first_result == ("opened", None, origin)
        assert second_result[0] == "applied" and second_result[1] == second_result[2] != origin
        assert case.sql(session, parent, "SELECT COUNT(*) FROM executions") == [(3,)]
    provider_ready, = [event for event in control.events
                       if (event["phase"], event["operation_id"]) == ("model.response_ready", call)]
    committed = [event for event in control.events if event["phase"] == "background_result.committed"]
    queue_after_release_ms = None
    if delivery == "follow_up":
        (follow_up_job,), = case.sql(session, parent, "SELECT job_id FROM execution_queue WHERE result_batch IS NOT NULL "
                                    "AND composer_result='opened'")
        history_jobs.append((await _job(case, follow_up_job))["job_id"])
        claimed, = [event for event in control.events if (event["phase"], event["operation_id"])
                    == ("execution.queue.claimed", follow_up_job)]
        queue_after_release_ms = (claimed["at"] - boundary_released_at) * 1000
    history = await case.client.post(f"/api/v1/sessions/{session}/history", json={"turns": 8})
    public_history = history.raise_for_status().json()
    assert history.headers["X-Request-ID"] == public_history["request_id"]
    assert [turn["job_id"] for turn in public_history["data"]["summaries"]] == history_jobs
    samples = [
        {
            "operation_id": event["operation_id"], **event["details"],
            "commit_to_provider_ready_ms": (provider_ready["at"] - event["at"]) * 1000,
            "held_boundary_ms": (boundary_released_at - event["at"]) * 1000,
        }
        for event in committed
    ]
    case.write_actual("parallel-delegation-results", {
        "delivery": delivery, "model_call_id": call, "history_request_id": public_history["request_id"],
        "provider_requests": case.call_count(session, parent),
        "follow_up_turns": int(delivery == "follow_up"),
        "release_to_follow_up_claim_ms": queue_after_release_ms,
        "samples": samples,
    })


def _reported_usage(case: RuntimeSourceCase, session: str, thread: str) -> list[tuple[str, int, int]]:
    return [
        (item.projection_identity.model_call_id, usage["input_tokens"], usage["output_tokens"])
        for item in case.container.checkpointer._storage.storage.read_items(session, thread)
        if (usage := item.extensions.get("backyard.checkpoint.annotations", {}).get("value", {}).get("token_usage"))
    ]


def _assert_model_predecessors(case, session, thread, observed):
    rows = case.sql(session, thread, "SELECT model_call_id,retry_of_model_call_id,assembly_id FROM model_calls "
                                    "ORDER BY attempt_ordinal")
    calls = [call for _, _, call in observed]
    assert rows == [(call, calls[index - 1] if index else None, assembly)
                    for index, (_, assembly, call) in enumerate(observed)]


@pytest.fixture
def observed_inferences(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, str, str]]:
    from app.core.turn_execution_scope import get_current_turn_execution_scope

    observed: list[tuple[int, str, str]] = []
    invoke = ModelCallExecution._ainvoke

    async def record(instance, prepared, *args, **kwargs):
        scope = get_current_turn_execution_scope()
        assert scope is not None
        step = scope.loop_step
        assert step.boundary is not None and step.assembly_id == prepared["assembly_id"]
        assert step.boundary.model_call_id == prepared["callback_model_call_id"]
        observed.append((step.loop_step_index, step.assembly_id, step.boundary.model_call_id))
        return await invoke(instance, prepared, *args, **kwargs)

    monkeypatch.setattr(ModelCallExecution, "_ainvoke", record)
    return observed


@pytest.mark.asyncio
@pytest.mark.parametrize("extra_nodes", [False, True])
async def test_development_tool_returns_result_to_next_model_request(
    source_case: RuntimeSourceCase, observed_inferences, monkeypatch: pytest.MonkeyPatch, extra_nodes: bool,
) -> None:
    from langchain.agents.middleware import AgentMiddleware

    from app.agents import agent_factory

    visits = []
    if extra_nodes:
        # 只改变实际 LangGraph 的节点数，不改变请求、工具与上游回包。
        class ObserveGraph(AgentMiddleware):
            async def abefore_model(self, state, runtime):
                visits.append("before")

            async def aafter_model(self, state, runtime):
                visits.append("after")

        assemble = agent_factory.build_deep_agent_middleware
        monkeypatch.setattr(agent_factory, "build_deep_agent_middleware",
                            lambda **options: [*assemble(**options), ObserveGraph()])
    case = source_case
    session = await create_session(case.client, "开发工具调用")
    _, following = await case.plan(session, [
        _tool_reply("test_tool", {}, "call_dev_test"),
        {"content": "工具测试完成"},
    ])
    accepted = await _send(case, session, "测试下你的工具")
    job = await _job(case, accepted["job_id"])
    messages = case.request(following)["messages"]
    results = [(m["tool_call_id"], _wire_text(m["content"])) for m in messages if m["role"] == "tool"]
    assert [(key, json.loads(value)) for key, value in results] == [
        ("call_dev_test", {"status": "success", "result": "2333"}),
    ]
    assert visits == (["before", "after"] * 2 if extra_nodes else [])
    assert [index for index, _, _ in observed_inferences] == [1, 2]
    _assert_model_predecessors(case, session, job["thread_id"], observed_inferences)


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"fallback_protocol": "responses"}], indirect=True)
@pytest.mark.parametrize("drop_observation", [False, True])
async def test_fallback_tool_batch_advances_once(
    source_case: RuntimeSourceCase, observed_inferences, monkeypatch, drop_observation,
) -> None:
    from app.services.infrastructure.message_stream_store import MessageStreamWriter

    case = source_case
    ranges = []
    handoff = MessageStreamWriter.handoff
    resolve = RolloutCheckpointSaver.transcript_item_anchors

    def observe(writer, candidates, transcript, resolver):
        handoff(writer, candidates, None if drop_observation else transcript, resolver)

    def measured(saver, *args, **kwargs):
        if pending := kwargs.get("pending"):
            ranges.append(pending["models"])
        return resolve(saver, *args, **kwargs)

    monkeypatch.setattr(MessageStreamWriter, "handoff", observe)
    monkeypatch.setattr(RolloutCheckpointSaver, "transcript_item_anchors", measured)
    session = await create_session(case.client, "回退后的并行工具")
    calls = [dict(_tool_reply("test_tool", {}, f"batch_{i}")["tool_calls"][0], index=i) for i in range(3)]
    first, backup, following = await case.plan(session, [
        {"tool_calls": calls}, {"content": "工具批次完成"},
    ], first_attempt_failure=503)
    job = await _job(case, (await _send(case, session, "并发测试三个工具"))["job_id"])
    _assert_model_predecessors(case, session, job["thread_id"], observed_inferences)
    assert len(case.requests()) == 3
    assert "messages" in case.request(first) and "input" in case.request(backup)
    results = [item for item in case.request(following)["input"] if item.get("type") == "function_call_output"]
    assert sorted(item["call_id"] for item in results) == [call["id"] for call in calls]
    assert [index for index, _, _ in observed_inferences] == [1, 1, 2]
    assert len({call for _, _, call in observed_inferences}) == 3
    streams = case.container.message_stream_store
    stream, = [key for key, state in streams._states.items() if state["session_id"] == session]
    snapshot = await streams.get_state(stream)
    assert not snapshot["tool_calls"] and not snapshot["tool_executions"], (
        snapshot["stream_status"], ranges,
        [(item["tool_call_id"], item.get("completed_seq"), bool(item.get("arguments_anchor")),
          bool(item.get("result_anchor"))) for item in snapshot["tool_calls"]],
        [(item["tool_call_id"], item.get("completed_seq")) for item in snapshot["tool_executions"]],
    )
    assert snapshot["history_handoff"]["tool_count"] == 3
    assert bool(ranges) == drop_observation
    assert all(set(models) <= {request for _, _, request in observed_inferences} for models in ranges)


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"delegated_report": True}], indirect=True)
@pytest.mark.parametrize("retry_kind", ["empty", "custom", "delegated", "question"])
async def test_h3_four_retries_share_one_real_execution(
    source_case: RuntimeSourceCase, retry_kind: str, observed_inferences,
) -> None:
    case = source_case
    calls = 4 if retry_kind == "custom" else 3
    session_id = await create_session(case.client, f"H3-{retry_kind}")
    responses = [{"content": f"H3-{retry_kind}-final"} for _ in range(calls)]
    if retry_kind == "empty":
        responses[:2] = [{"content": ""}, {"content": ""}]
    elif retry_kind == "custom":
        responses[2] = _tool_reply("invoke_extension_tool", {"tool_name": "test_tool_2", "arguments": {}}, "call_h3_custom")
    await case.plan(session_id, responses)
    thread_id = await case.container.session_service.resolve_main_thread(session_id)
    if retry_kind in {"empty", "custom"}:
        accepted = await _send(case, session_id, "H3 调用 test_tool_2" if retry_kind == "custom" else "H3 空响应恢复")
        job_id = accepted["job_id"]
    else:
        sender_session_id = await create_session(case.client, f"H3-{retry_kind}-sender")
        if retry_kind == "delegated":
            sender_thread_id = await case.container.session_service.resolve_main_thread(sender_session_id)
            prepared = internal_message_factory.build(kind="delegated_task", control="H3 委派报告恢复",
                sections=[PromptSection("control_context", {"parent_session_id": sender_session_id}),
                          PromptSection("delegated_task", "H3 返回普通文本，验证真实报告限次失败")],
                metadata={"source": "session_subagent_delegation", "parent_session_id": sender_session_id,
                          "parent_thread_id": sender_thread_id},
                display_content="H3 委派任务")
        else:
            source_address = {"gateway_id": "gw-h3", "workspace_id": case.container.session_service.workspace_id, "session_id": sender_session_id, "thread_id": await case.container.session_service.resolve_main_thread(sender_session_id)}
            prepared = internal_message_factory.build(kind="session_message", control="H3 问题回复恢复",
                sections=[PromptSection("control_context", {"source_address": source_address, "communication_id": "h3-question"}),
                          PromptSection("session_message", "H3 返回普通文本，验证真实定向回复限次失败")],
                metadata={"source": "send_message_to_thread", "kind": "question", "reply_required": True,
                          "source_address": source_address, "communication_id": "h3-question"})
        accepted_internal = await case.container.runtime_source_dispatcher.submit(
            session_id, thread_id, prepared, source_id=f"h3:{retry_kind}", idempotency_key=f"h3:{retry_kind}",
            task_trigger="delegation" if retry_kind == "delegated" else "communication",
        )
        job_id = accepted_internal.job_id
    result = await _job(case, job_id, "failed" if retry_kind in {"delegated", "question"} else "completed")
    executions = case.sql(session_id, thread_id, "SELECT execution_id,execution_origin,turn_id,outcome FROM executions")
    assert len(executions) == 1
    execution_id, origin, turn_id, outcome = executions[0]
    expected_outcome = "failed" if retry_kind in {"delegated", "question"} else "completed"
    assert outcome == expected_outcome
    assert origin == "turn" and turn_id is not None
    assert len(await case.container.job_service.list(session_id=session_id)) == 1
    assert len(case.requests()) == calls
    retry_items = case.sql(session_id, thread_id,
        "SELECT item_id,execution_id FROM item_catalog WHERE semantic_kind='runtime_notice' AND item_id LIKE '%retry:%' ORDER BY item_sequence")
    assert len(retry_items) == 2 and all(row[1] == execution_id for row in retry_items)
    model_calls = case.sql(session_id, thread_id, "SELECT execution_id,attempt,attempt_ordinal,outcome FROM model_calls ORDER BY created_at")
    assert len(model_calls) == calls and all(row[0] == execution_id for row in model_calls)
    assert [index for index, _, _ in observed_inferences] == ([1, 1, 1, 2] if retry_kind == "custom" else [1, 1, 1])
    _assert_model_predecessors(case, session_id, thread_id, observed_inferences)
    assert model_calls[-1][3] == expected_outcome
    assemblies = case.sql(session_id, thread_id,
        "SELECT a.assembly_id,a.status,a.outcome FROM context_assemblies a "
        "JOIN model_calls m ON m.model_call_id=a.model_call_id ORDER BY m.created_at")
    assert len(assemblies) == calls and all(row[1] == "terminal" for row in assemblies)
    assert assemblies[-1][2] == expected_outcome
    source_kind = {"empty": "empty_response_retry", "custom": "missing_custom_tool_retry",
                   "delegated": "delegated_report_retry", "question": "session_question_reply_retry"}[retry_kind]
    expected_ids = {f"retry:{job_id}:{source_kind}:{attempt}" for attempt in (1, 2)}
    assert {row[0] for row in retry_items} == {f"item-{value.removeprefix('retry:')}" for value in expected_ids}
    saver = case.container.checkpointer
    frozen_items = [value for value in saver._storage.storage.read_items(session_id, thread_id)
                    if value.item_id in {row[0] for row in retry_items}]
    assert {value.producer_ref["producer_id"] for value in frozen_items} == expected_ids
    assert all(value.turn_scope == "ambient" and value.turn_id is None for value in frozen_items)
    assert all(value.extensions["backyard.checkpoint.annotations"]["value"]["structured_prompt_kind"] == source_kind
               for value in frozen_items)
    retry_prompts = [_wire_text(value.payload) for value in sorted(frozen_items, key=lambda item: item.item_sequence)]
    for request_index, request in enumerate(case.requests()):
        selected_retry_prompts = [_wire_text(message["content"]) for message in request["messages"]
                                  if _wire_text(message.get("content", "")) in retry_prompts]
        assert selected_retry_prompts == retry_prompts[:min(request_index, 2)]
        assert all(message["role"] == "user" for message in request["messages"]
                   if _wire_text(message.get("content", "")) in retry_prompts)
    sealed = [saver.get_context_assembly(session_id, thread_id, assembly_id=row[0]) for row in assemblies]
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        assert canonical_json_bytes([value.to_dict() for value in cold._storage.storage.read_items(
            session_id, thread_id, item_ids=tuple(row[0] for row in retry_items))]) == canonical_json_bytes(
                [value.to_dict() for value in frozen_items])
        assert not any(value.source_id in expected_ids for value in cold.load_context_source_control_states(
            ContextSourceOwnerKey(session_id, thread_id)))
        for snapshot in sealed:
            restored = cold.get_context_assembly(session_id, thread_id, assembly_id=snapshot.assembly_id)
            assert canonical_json_bytes(restored.to_dict()) == canonical_json_bytes(snapshot.to_dict())
    if retry_kind in {"empty", "custom"}:
        previous_wire = case.requests()[-1]
        await case.plan(session_id, [{"content": f"H3-{retry_kind}-final"}])
        continued = await _send(case, session_id, "H3 后续用户输入：直接完成。")
        await _job(case, continued["job_id"])
        assert continued["turn_id"] != turn_id
        following_wire = case.requests()[-1]
        assert following_wire["messages"][:len(previous_wire["messages"])] == previous_wire["messages"]
        assert following_wire["tools"] == previous_wire["tools"]
        assert [_wire_text(message["content"]) for message in following_wire["messages"]
                if _wire_text(message.get("content", "")) in retry_prompts] == retry_prompts
        assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM executions") == [(2,)]
        assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM turn_records") == [(2,)]
        assert case.sql(session_id, thread_id,
            "SELECT item_id,execution_id FROM item_catalog WHERE semantic_kind='runtime_notice' AND item_id LIKE '%retry:%' ORDER BY item_sequence") == retry_items
    case.write_actual(f"h3-{retry_kind}", {"job": result, "executions": executions,
        "retry_items": retry_items, "model_calls": model_calls, "assemblies": assemblies,
        "provider_requests": calls, "retry_source_kind": source_kind, "retry_sources": sorted(expected_ids),
        "sealed_bytes_hash": sha256_jcs([snapshot.to_dict() for snapshot in sealed])})


@pytest.mark.asyncio
async def test_h3_unsent_retry_drops_control_but_keeps_unconsumed_interruption(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.agents.model_call_execution import ModelCallExecution

    case = source_case
    session_id = await create_session(case.client, "H3 未派发的封存")
    thread_id = await case.container.session_service.resolve_main_thread(session_id)
    sent, retry, unsent_next, final = await case.plan(session_id, [
        {"content": ""}, {"content": "不发送的重试"}, {"content": "不发送的承接"},
        {"content": "最新输入已完成"},
    ])
    waiting = {call_id: asyncio.Event() for call_id in (retry, unsent_next)}
    release = asyncio.Event()
    original = ModelCallExecution._aprepare

    async def hold_sealed(instance, *args, **kwargs):
        result = await original(instance, *args, **kwargs)
        if (event := waiting.get(result["callback_model_call_id"])) is not None:
            event.set()
            await release.wait()
        return result

    monkeypatch.setattr(ModelCallExecution, "_aprepare", hold_sealed)
    saver = case.container.checkpointer

    def assembly(call_id: str):
        assembly_id, = case.sql(session_id, thread_id,
            "SELECT assembly_id FROM context_assemblies WHERE model_call_id=?", (call_id,))[0]
        return saver.get_context_assembly(session_id, thread_id, assembly_id=assembly_id)

    def selections(snapshot):
        return {entry.ref.ref_id for entry in snapshot.selection
                if entry.ref.ref_type == "canonical_item" and entry.included}

    reminder_ids: list[str] = []
    try:
        for call_id, content in ((retry, "进入空响应重试"), (unsent_next, "等待承接提醒")):
            accepted = await _send(case, session_id, content)
            await asyncio.wait_for(waiting[call_id].wait(), 20)
            before = assembly(call_id)
            stopped = await case.client.post(f"/api/v1/sessions/{session_id}/interrupt")
            assert stopped.status_code == 200, stopped.text
            reminder_ids.append(f"item-checkpoint:user_interrupt:{stopped.json()['data']['interrupt_request_id']}")
            await _job(case, accepted["job_id"], "cancelled")
            after = assembly(call_id)
            assert after.request_hash == before.request_hash
            assert after.seal_binding == before.seal_binding
            assert case.sql(session_id, thread_id, "SELECT model_call_id FROM model_calls WHERE assembly_id=?",
                            (after.assembly_id,)) == []
        sent_snapshot, retry_snapshot, waiting_snapshot = [assembly(call_id) for call_id in (sent, retry, unsent_next)]
        retry_id, = [item_id for item_id in selections(retry_snapshot) if "empty_response_retry" in item_id]
        first_reminder = reminder_ids[0]
        assert first_reminder in selections(waiting_snapshot)
        next_job = await _send(case, session_id, "再次承接这条提醒")
        await _job(case, next_job["job_id"])
        final_snapshot = assembly(final)
        assert retry_id not in selections(waiting_snapshot) | selections(final_snapshot)
        assert first_reminder in selections(final_snapshot)
        assert final_snapshot.seal_binding.previous_assembly_id == sent_snapshot.assembly_id
        assert final_snapshot.seal_binding.prefix.state.epoch == sent_snapshot.seal_binding.prefix.state.epoch
        assert len(case.requests()) == 2
        with saver._storage.storage.open_read_snapshot(session_id, thread_id) as read:
            marker, = [row for row in context_notice_metadata(
                read.connection, final_snapshot.active_view_id,
                turn_ids=[waiting_snapshot.turn_id, final_snapshot.turn_id], execution_ids=[],
            ) if row.item_id == first_reminder]
            assert marker.model_call_id == final
    finally:
        release.set()


@pytest.mark.asyncio
async def test_e07_reminder_reasons_commit_once_and_cold_restore_without_checkpoint_mutation(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session_id = await create_session(case.client, "E07-reminder-owner")
    thread_id = await case.container.session_service.resolve_main_thread(session_id)
    await case.plan(session_id, [{"content": "E07 原执行完成"}])
    accepted = await _send(case, session_id, "E07 建立唯一真实 execution")
    await _job(case, accepted["job_id"])
    saver = case.container.checkpointer
    active = saver.execution_admission_for_job(session_id, thread_id=thread_id, job_id=accepted["job_id"])
    checkpoint_headers = case.sql(session_id, thread_id, "SELECT * FROM checkpoints ORDER BY checkpoint_id")
    checkpoint_channels = case.sql(session_id, thread_id, "SELECT * FROM checkpoint_channels ORDER BY checkpoint_id,channel_name")
    calls = len(case.requests())
    reasons = ("interrupt", "job_startup_timeout", "job_timeout", "scope_deadline_exceeded",
               "tool_dispatch_timeout", "execution_lost", "execution_error", "resource_cancel")
    for reason in reasons:
        for _attempt in range(2):
            submit_execution_interruption_reminder(checkpointer=saver, session_id=session_id, thread_id=thread_id,
                active_tool_name="exec_command" if reason in {"tool_dispatch_timeout", "resource_cancel"} else None,
                checkpoint_source=reason, event_identity=f"{active.execution_id}:{reason}", execution_id=active.execution_id)
    source_ids = {f"checkpoint:{reason}:{active.execution_id}:{reason}" for reason in reasons}
    item_ids = {f"item-{source}" for source in source_ids}
    items = saver._storage.storage.read_items(session_id, thread_id, item_ids=item_ids)
    assert len(items) == len(reasons)
    assert all(item.semantic_kind == "runtime_notice" and item.turn_id is None
               and item.turn_scope == "pending_next_turn" for item in items)
    bindings = case.sql(session_id, thread_id,
        "SELECT item_id,execution_id FROM item_catalog WHERE item_id IN (" + ",".join("?" for _item in item_ids) + ")",
        tuple(sorted(item_ids)))
    assert {row[0] for row in bindings} == item_ids and all(row[1] == active.execution_id for row in bindings)
    assert {item.producer_ref["producer_id"] for item in items} == source_ids
    assert {item.extensions["backyard.checkpoint.annotations"]["value"]["checkpoint_source"] for item in items} == set(reasons)
    assert not any(value.source_id in source_ids for value in saver.load_context_source_control_states(
        ContextSourceOwnerKey(session_id, thread_id)))
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        assert canonical_json_bytes([item.to_dict() for item in cold._storage.storage.read_items(
            session_id, thread_id, item_ids=item_ids)]) == canonical_json_bytes([item.to_dict() for item in items])
        for reason in reasons:
            submit_execution_interruption_reminder(checkpointer=cold, session_id=session_id, thread_id=thread_id,
                active_tool_name="exec_command" if reason in {"tool_dispatch_timeout", "resource_cancel"} else None,
                checkpoint_source=reason, event_identity=f"{active.execution_id}:{reason}", execution_id=active.execution_id)
        assert not any(value.source_id in source_ids for value in cold.load_context_source_control_states(
            ContextSourceOwnerKey(session_id, thread_id)))
        with pytest.raises((RuntimeError, ValueError)):
            submit_runtime_reminder(checkpointer=cold, session_id=session_id, thread_id=thread_id,
                reminder="同一事件正文漂移必须拒绝", response_metadata={"source": "interrupt"}, checkpoint_source="interrupt",
                event_identity=f"{active.execution_id}:interrupt", execution_id=active.execution_id)
    assert case.sql(session_id, thread_id, "SELECT * FROM checkpoints ORDER BY checkpoint_id") == checkpoint_headers
    assert case.sql(session_id, thread_id, "SELECT * FROM checkpoint_channels ORDER BY checkpoint_id,channel_name") == checkpoint_channels
    assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM executions")[0][0] == 1
    assert len(await case.container.job_service.list(session_id=session_id)) == 1
    assert len(case.requests()) == calls
    assert len(saver._storage.storage.read_items(session_id, thread_id, item_ids=item_ids)) == len(reasons)
    case.write_actual("e07-reminder-reasons", {"execution_id": active.execution_id, "sources": sorted(source_ids),
        "canonical_bytes_hash": sha256_jcs([item.to_dict() for item in items]),
        "unchanged_checkpoint_ids": [row[0] for row in checkpoint_headers], "provider_requests": calls})


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
@pytest.mark.parametrize("queue_early", [False, True])
async def test_e07_job_timeout_entry_publishes_pending_source_for_next_real_turn(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch, queue_early: bool,
) -> None:
    case = source_case
    session_id = await create_session(case.client, "E07-real-job-timeout")
    thread_id = await case.container.session_service.resolve_main_thread(session_id)
    _read_call, warm_call = await case.plan(session_id, [
        _tool_reply("read_file", {"path": "README.md"}, "call_e07_timeout_read"),
        {"content": "E07-timeout-frozen-history"},
    ])
    warm = await _send(case, session_id, "先读取 README.md 并保留真实工具结果。")
    warm_job_id = warm["job_id"]
    assert isinstance(warm_job_id, str)
    await _job(case, warm_job_id)
    saver = case.container.checkpointer
    storage = saver._storage.storage
    prefix_items = storage.read_items(session_id, thread_id)
    superseded = superseded_item_ids(prefix_items)
    read_result, = [item for item in prefix_items if item.semantic_kind == "tool_result" and item.item_id not in superseded]
    read_payload = read_result.payload
    assert isinstance(read_payload, dict)
    assert read_payload["tool_call_id"] == "call_e07_timeout_read"
    assert read_payload["execution_confirmed"] is True and read_payload["tool_outcome"] == "success"
    read_content = read_payload["content"]
    assert isinstance(read_content, str) and "# 统一测试工作区" in read_content
    assert [line.split("\t", 1)[1] for line in read_content.splitlines()] == (
        case.workspace / "README.md"
    ).read_text(encoding="utf-8").splitlines()
    prefix_ids = tuple(item.item_id for item in prefix_items)
    prefix_bytes = canonical_json_bytes([item.to_dict() for item in prefix_items])
    warm_wire_bytes = canonical_json_bytes(case.request(warm_call))
    assemblies = [saver.get_context_assembly(session_id, thread_id, assembly_id=row[0])
                  for row in case.sql(session_id, thread_id, "SELECT assembly_id FROM context_assemblies ORDER BY created_at")]
    sealed_bytes = canonical_json_bytes([snapshot.to_dict() for snapshot in assemblies])

    next_prompt = "根据超时提醒和已有工具结果继续。"
    timeout_call, continued_call = await case.plan(session_id, [
        {"content": "超时后不得采纳的回复"}, {"content": "E07-timeout-next-turn-ack"},
    ])
    continued = None
    case.control.arm(timeout_call, "model.response_ready")
    try:
        # 只替换每 Job 读取的预算提供者；计时器、宽限、执行器和失败 owner 保持真实。
        with monkeypatch.context() as budget:
            budget.setattr(case.container.job_service, "_job_idle_timeout_seconds_provider", lambda: 5.0)
            accepted = await _send(case, session_id, "等待原任务总超时，不进行用户中断。")
            job_id, turn_id = accepted["job_id"], accepted["turn_id"]
            assert isinstance(job_id, str) and isinstance(turn_id, str)
            await asyncio.to_thread(case.control.acknowledged, timeout_call, "model.response_ready", 20)
            admission = saver.execution_admission_for_job(session_id, thread_id=thread_id, job_id=job_id)
            assert admission.turn_id == turn_id and admission.execution_origin == "turn"
            timeout_wire = case.request(timeout_call)
            timeout_wire_bytes = canonical_json_bytes(timeout_wire)
            assembly_id, = case.sql(session_id, thread_id,
                "SELECT assembly_id FROM context_assemblies WHERE model_call_id=?", (timeout_call,))[0]
            timeout_snapshot = saver.get_context_assembly(session_id, thread_id, assembly_id=assembly_id)
            assert_ordinary_dispatch(saver, timeout_snapshot, timeout_wire)
            frozen_snapshot = canonical_json_bytes(timeout_snapshot.to_dict())
            if queue_early:
                continued = await _send(case, session_id, next_prompt)
                assert continued["disposition"] == "queued" and continued["job_id"] is None
                assert not (case.model.artifacts / (continued_call + ".json")).exists()
            timed_out = await _job(case, job_id, "timed_out")
    finally:
        # 失败也释放传输屏障；预算在 context 退出时恢复，不能污染下一 Job。
        case.control.release(timeout_call, "model.response_ready")

    assert saver.execution_admission_for_job(session_id, thread_id=thread_id, job_id=job_id) == admission
    assert case.sql(session_id, thread_id,
        "SELECT e.execution_id,e.job_id,e.turn_id,e.outcome,t.status FROM executions e "
        "JOIN turn_records t ON t.turn_id=e.turn_id WHERE e.job_id=?", (job_id,)
    ) == [(admission.execution_id, job_id, turn_id, "interrupted", "interrupted")]
    failures = [event.payload.model_dump(mode="json") for event in case.container.trace_event_store.read_events(session_id)
                if event.job_id == job_id and event.type == "job_failed"]
    assert len(failures) == 1 and failures[0]["code"] == "job_timeout" and failures[0]["timeout_seconds"] == 5.0
    assert not any(event.type == "session_interrupted" for event in case.container.trace_event_store.read_events(session_id))
    source_id = f"checkpoint:job_timeout:{turn_id}"
    notice, = [item for item in storage.read_items(session_id, thread_id) if item.semantic_kind == "runtime_notice"]
    assert notice.item_id == f"item-{source_id}" and notice.producer_ref["producer_id"] == source_id
    assert notice.turn_id is None and notice.turn_scope == "pending_next_turn"
    annotation_extension = notice.extensions["backyard.checkpoint.annotations"]
    assert isinstance(annotation_extension, dict)
    annotations = annotation_extension["value"]
    assert isinstance(annotations, dict)
    assert annotations["checkpoint_source"] == annotations["source"] == "job_timeout"
    assert case.sql(session_id, thread_id, "SELECT execution_id FROM item_catalog WHERE item_id=?", (notice.item_id,)) == [(admission.execution_id,)]
    notice_bytes = canonical_json_bytes(notice.to_dict())
    if continued is None:
        assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM executions") == [(2,)]
        assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM turn_records") == [(2,)]
        assert len(await case.container.job_service.list(session_id=session_id)) == 2
        continued = await _send(case, session_id, next_prompt)
    continued_job = await _composer_job(case, continued)
    continued_job_id = continued_job["job_id"]
    assert isinstance(continued_job_id, str)
    continued_admission = saver.execution_admission_for_job(session_id, thread_id=thread_id, job_id=continued_job_id)
    assert continued_admission is not None
    continued_turn_id = continued_admission.turn_id
    following_wire = case.request(continued_call)
    messages, previous_messages = following_wire["messages"], timeout_wire["messages"]
    assert isinstance(messages, list) and isinstance(previous_messages, list)
    assert messages[:len(previous_messages)] == previous_messages
    assert following_wire["tools"] == timeout_wire["tools"]
    reminder_text = _wire_text(notice.payload)
    assert [_wire_text(message["content"]) for message in messages
            if _wire_text(message.get("content", "")) == reminder_text] == [reminder_text]
    result_index, = [i for i, value in enumerate(messages) if value.get("tool_call_id") == "call_e07_timeout_read"]
    notice_index, = [i for i, value in enumerate(messages) if _wire_text(value.get("content", "")) == reminder_text]
    next_index, = [i for i, value in enumerate(messages) if _wire_text(value.get("content", "")) == next_prompt]
    assert result_index < notice_index < next_index
    continued_assembly_id, = case.sql(session_id, thread_id,
        "SELECT assembly_id FROM model_calls WHERE model_call_id=?", (continued_call,))[0]
    continued_snapshot = saver.get_context_assembly(session_id, thread_id, assembly_id=continued_assembly_id)
    with storage.open_read_snapshot(session_id, thread_id) as read:
        root_id, root_commit = read.connection.execute(
            "SELECT turn.root_input_item_id, root.commit_id FROM turn_records turn "
            "JOIN item_catalog root ON root.item_id=turn.root_input_item_id WHERE turn.turn_id=?",
            (continued_turn_id,),
        ).fetchone()
        received_commit, = read.connection.execute(
            "SELECT composer_received_commit_id FROM execution_queue WHERE composer_operation_id=?",
            (continued["operation_id"],),
        ).fetchone()
        notice_commit, = read.connection.execute(
            "SELECT commit_id FROM item_catalog WHERE item_id=?", (notice.item_id,),
        ).fetchone()
        assert (received_commit < notice_commit) is queue_early
        assert notice_commit < root_commit
        sealed_ids = [row[0] for row in read.connection.execute(
            "SELECT ref_id FROM context_assembly_selections WHERE assembly_id=? "
            "AND ref_type='canonical_item' AND included=1 ORDER BY plan_ordinal",
            (continued_assembly_id,),
        )]
        assert sealed_ids.index(read_result.item_id) < sealed_ids.index(notice.item_id) < sealed_ids.index(root_id)
        marker, = [row for row in context_notice_metadata(
            read.connection, continued_snapshot.active_view_id,
            turn_ids=[continued_turn_id], execution_ids=[],
        ) if row.item_id == notice.item_id]
        assert (marker.model_call_id, marker.before_item_id, marker.anchor) == (
            continued_call, root_id, "before_user_message",
        )
    requested_tools = [call["id"] for message in messages for call in message.get("tool_calls", [])]
    completed_tools = [message["tool_call_id"] for message in messages if message["role"] == "tool"]
    assert requested_tools == completed_tools == ["call_e07_timeout_read"]
    assert canonical_json_bytes(case.request(warm_call)) == warm_wire_bytes
    assert canonical_json_bytes(case.request(timeout_call)) == timeout_wire_bytes
    assert canonical_json_bytes([item.to_dict() for item in storage.read_items(session_id, thread_id, item_ids=prefix_ids)]) == prefix_bytes
    assert canonical_json_bytes([saver.get_context_assembly(session_id, thread_id, assembly_id=snapshot.assembly_id).to_dict()
                                 for snapshot in assemblies]) == sealed_bytes
    assert len(case.requests()) == 4
    assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM executions") == [(3,)]
    assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM turn_records") == [(3,)]
    assert {job.job_id for job in await case.container.job_service.list(session_id=session_id)} == {warm_job_id, job_id, continued_job_id}
    with RolloutCheckpointSaver(storage.sessions_dir) as cold:
        for _read in range(2):
            restored, = cold._storage.storage.read_items(session_id, thread_id, item_ids=(notice.item_id,))
            assert canonical_json_bytes(restored.to_dict()) == notice_bytes
            assert cold.execution_admission_for_job(session_id, thread_id=thread_id, job_id=job_id) == admission
            frozen = cold.get_context_assembly(session_id, thread_id, assembly_id=assembly_id)
            assert canonical_json_bytes(frozen.to_dict()) == frozen_snapshot
            assert_ordinary_dispatch(cold, frozen, timeout_wire)
    assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM item_catalog WHERE item_id=?", (notice.item_id,)) == [(1,)]
    assert saver.retire_settled_request_replays(session_id, thread_id, now=datetime.now(UTC)) == 3
    with pytest.raises(KeyError, match="context-request-expired"):
        saver.get_context_assembly(session_id, thread_id, assembly_id=assembly_id)
    assert saver.get_context_assembly(session_id, thread_id, assembly_id=continued_assembly_id) == continued_snapshot
    case.write_actual("e07-real-job-timeout", {"job": timed_out, "execution_id": admission.execution_id,
        "failure": failures[0], "notice": notice.to_dict(), "continued": continued,
        "prefix_bytes_hash": hashlib.sha256(prefix_bytes).hexdigest(),
        "sealed_bytes_hash": hashlib.sha256(sealed_bytes).hexdigest(),
        "timeout_request_hash": hashlib.sha256(timeout_wire_bytes).hexdigest(), "provider_requests": 4})
    if queue_early:
        late_event = f"{turn_id}:late"
        submit_execution_interruption_reminder(
            checkpointer=saver, session_id=session_id, thread_id=thread_id, active_tool_name=None,
            checkpoint_source="job_timeout", event_identity=late_event, execution_id=admission.execution_id,
        )
        late_id = f"item-checkpoint:job_timeout:{late_event}"
        assert case.sql(session_id, thread_id, "SELECT item_id FROM item_catalog WHERE item_id=?", (late_id,)) == [(late_id,)]
        original = canonical_json_bytes(continued_snapshot.to_dict())
        replay_call, = await case.plan(session_id, [{"content": "按封存范围继续。"}])
        replacement = "按打断前的有效历史继续。"
        replay = await case.client.post(f"/api/v1/sessions/{session_id}/turns/{continued_turn_id}/replay",
            json={"action": "edit_and_continue", "content": replacement, "acknowledge_context_only": True})
        assert replay.status_code == 200, replay.text
        await _job(case, replay.json()["data"]["job_id"])
        replay_messages = case.request(replay_call)["messages"]
        assert replay_messages[:next_index] == messages[:next_index]
        assert [_wire_text(message.get("content", "")) for message in replay_messages].count(reminder_text) == 1
        assert _wire_text(replay_messages[next_index]["content"]) == replacement
        replayed_assembly_id, = case.sql(session_id, thread_id,
            "SELECT assembly_id FROM model_calls WHERE model_call_id=?", (replay_call,))[0]
        replayed_snapshot = saver.get_context_assembly(session_id, thread_id, assembly_id=replayed_assembly_id)
        included = {entry.ref.ref_id for entry in replayed_snapshot.selection if entry.included}
        assert notice.item_id in included and late_id not in included
        assert canonical_json_bytes(saver.get_context_assembly(
            session_id, thread_id, assembly_id=continued_assembly_id,
        ).to_dict()) == original


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"terminal": True, "managed_gateway": True}], indirect=True)
async def test_parallel_shell_results_skip_completion_already_read_by_model(
    source_case: RuntimeSourceCase, observed_inferences,
) -> None:
    case = source_case
    session_id = await create_session(case.client, "同轮后台终端结果")
    thread_id = await case.container.session_service.resolve_main_thread(session_id)
    steering = case.container.terminal_completion_notification_service
    await steering.shutdown()
    marker = case.workspace / "shell-boundary-release"
    calls = []
    for index in range(3):
        cmd = f"while [ ! -f {marker.name} ]; do sleep 0.05; done; printf 'shell-output-{index}\\n'"
        reply = _tool_reply("exec_command", {"cmd": cmd, "yield_time_ms": 250}, f"shell-{index}")
        calls.append({**reply["tool_calls"][0], "index": index})
    dispatch, = await case.plan(session_id, [{"tool_calls": calls}])
    # 写操作可能串行执行。阻塞最后一个回执，不能用第一个回执挡住后两次真实启动。
    last_result = (f"{dispatch}:tool-call:shell-2", "test.tool_result.accepted")
    case.control.arm(*last_result)
    try:
        accepted = await _send(case, session_id, "并行启动三个后台命令")
        await asyncio.to_thread(case.control.acknowledged, *last_result, 45)
        await _wait_until(lambda: any(event["operation_id"] == f"{dispatch}:tool-call:shell-0"
                                      and event["phase"] == "test.tool_result.accepted" for event in case.control.events))
        observed_uri = case.tool_result(f"{dispatch}:tool-call:shell-0")["uri"]
        observed_id = parse_resource_uri(observed_uri).logical_name
        read_call, final_call = await case.plan(session_id, [
            _tool_reply("write_stdin", {"uri": observed_uri, "chars": ""}, "read-one-completion"),
            {"content": "同轮处理另外两项后台结果。"},
        ])
        observed = (f"{read_call}:tool-call:read-one-completion", "test.tool_result.accepted")
        case.control.arm(*observed)
        async with asyncio.timeout(30):
            while True:
                terminals = [terminal for terminal in await steering._terminal_client.list_resources()
                             if terminal["source_thread_id"] == thread_id]
                if len(terminals) == 3 and all(terminal["model_backgrounded"] for terminal in terminals):
                    break
                await asyncio.sleep(0.05)
            marker.touch()
            while True:
                terminals = [terminal for terminal in await steering._terminal_client.list_resources()
                             if terminal["source_thread_id"] == thread_id]
                if len(terminals) == 3 and all(terminal["last_command_status"] == "completed" for terminal in terminals):
                    break
                await asyncio.sleep(0.05)
        case.control.release(*last_result)
        try:
            await asyncio.to_thread(case.control.acknowledged, *observed, 45)
            await steering.scan_once()
            await steering.scan_once()
        finally:
            case.control.release(*observed)
        await _job(case, accepted["job_id"])
        request = case.request(final_call)
        messages = request["messages"]
        last_tool = max(index for index, message in enumerate(messages) if message["role"] == "tool")
        assert messages[last_tool]["name"] == "write_stdin"
        assert "shell-output-0" in messages[last_tool]["content"]
        results = _wire_text(messages[last_tool + 1:])
        assert observed_id not in results
        other_ids = {terminal["terminal_id"] for terminal in terminals} - {observed_id}
        assert len(other_ids) == 2 and all(results.count(terminal_id) == 1 for terminal_id in other_ids)
        execution, = case.sql(session_id, thread_id, "SELECT execution_id FROM executions")
        assert case.sql(session_id, thread_id, "SELECT composer_result,composer_target_execution_id "
                        "FROM execution_queue WHERE result_batch IS NOT NULL") == [("applied", execution[0])] * 2
        assert [step for step, _, _ in observed_inferences] == [1, 2, 3]
        assert case.call_count(session_id, thread_id) == 3
        case.write_actual("parallel-shell-same-execution", {"observed": observed_id, "delivered": sorted(other_ids),
                          "model_call_id": final_call, "execution_id": execution[0]})
    finally:
        marker.touch()
        case.control.release(*last_result)


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"terminal": True, "managed_gateway": True}], indirect=True)
@pytest.mark.parametrize("window", ["before_claim", "claimed", "committed"])
async def test_deleted_terminal_keeps_exact_pending_completion(
    source_case: RuntimeSourceCase, window: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session_id = await create_session(case.client, "后台完成与清理交接")
    tid = await case.container.session_service.resolve_main_thread(session_id)
    monitor = case.container.terminal_completion_notification_service
    await monitor.shutdown()
    owner = case.container.terminal_resource_owner
    marker = case.workspace / "allow-completion"
    output = case.workspace / "command-runs"
    first, _, follow_up = await case.plan(session_id, [
        _tool_reply("exec_command", {
            "cmd": "while [ ! -f allow-completion ]; do sleep 0.05; done; echo once >> command-runs",
            "yield_time_ms": 250,
        }, "background"),
        {"content": "原执行结束。"},
        {"content": "已经收到原命令的完成通知。"},
    ])
    try:
        accepted = await _send(case, session_id, "后台启动一次命令")
        await _composer_job(case, accepted)
        uri = case.tool_result(first + ":tool-call:background")["uri"]
        rid = parse_resource_uri(uri).logical_name
        source = owner.command_source(rid)
        assert source.execution_id == case.container.checkpointer.execution_admission_for_job(
            session_id, thread_id=tid, job_id=accepted["job_id"],
        ).execution_id
    finally:
        marker.touch()
    async with asyncio.timeout(15):
        while (await owner.get_resource(rid))["last_command_status"] != "completed":
            await asyncio.sleep(0.05)
    original = await owner.get_resource(rid)
    event = original["completion_event_id"]
    dispatcher = monitor._result_dispatcher
    submit = dispatcher.submit_background_result
    if window == "before_claim":
        await owner.cleanup_session(session_id)
    else:
        async def interrupted(*args, **kwargs):
            if window == "committed":
                await submit(*args, **kwargs)
            await owner.cleanup_session(session_id)
            raise ConnectionError("交接窗口原回执中断")

        with monkeypatch.context() as patch:
            patch.setattr(dispatcher, "submit_background_result", interrupted)
            with pytest.raises(ExceptionGroup, match="未收敛"):
                await monitor.scan_once()
    assert (await owner.get_resource(rid))["status"] == "deleted"
    assert not await owner.list_resources()
    assert not owner._leases.leases_for_resource(rid)
    await monitor.scan_once()
    await monitor.scan_once()
    receipt = dispatcher.background_result_receipt(session_id, tid, idempotency_key=event)
    assert receipt is not None and receipt.job_id
    await _job(case, receipt.job_id)
    final = await owner._transport.get_resource(rid)
    assert final["status"] == "deleted" and final["completion_notification_dispatched"]
    assert final["completion_event_id"] == event and not final["completion_notification_dispatching"]
    assert owner.command_source(rid) == source
    assert output.read_text().splitlines() == ["once"]
    assert case.call_count(session_id, tid) == 3
    wire = _wire_text(case.request(follow_up)["messages"])
    assert uri in wire
    if window == "committed":
        assert "使用 write_stdin 读取 uri=" + uri in wire
    else:
        assert "终端已删除，无法再读取输出" in wire and "退出码为 0" in wire
        assert "使用 write_stdin 读取 uri=" + uri not in wire
    assert case.sql(session_id, tid, "SELECT COUNT(*) FROM execution_queue WHERE result_batch IS NOT NULL") == [(1,)]
    case.write_actual("cleanup-" + window, {"uri": uri, "source_execution": source.execution_id,
                      "event": event, "job": receipt.job_id, "model_call": follow_up})


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"terminal": True, "managed_gateway": True}], indirect=True)
async def test_e05_terminal_completion_rehydrates_exact_cold_child_owner(source_case: RuntimeSourceCase, monkeypatch) -> None:
    case = source_case
    parent, _child, intent = await _team_child(case)
    session_id, thread_id, main_thread = parent["session_id"], intent.thread_id, parent["thread_id"]
    steering = case.container.terminal_completion_notification_service
    await steering.shutdown()
    tracker = case.container.agent_execution_service._residency_tracker
    clock = [tracker._clock()]
    monkeypatch.setattr(tracker, "_clock", lambda: clock[0])
    original = tracker._states[(session_id, thread_id)].runtime
    assert original is not None and tracker.snapshot(session_id, thread_id).blockers == ()
    clock[0] += 1800
    await tracker.sweep()
    assert tracker.snapshot(session_id, thread_id).residency == "cold"
    assert original.lifetime_scope.state == "closed"
    main_count = case.sql(session_id, main_thread, "SELECT COUNT(*) FROM executions")[0][0]
    client = steering._terminal_client
    async with client.operation(session_id=session_id, thread_id=thread_id,
        holder_id="e05-cold-terminal", operation_id="e05-command", source_execution_id=intent.execution_id) as operation:
        created = await operation.create_terminal(
            retention_scope="workspace", title="E05 精确 cold child",
            managed={"command": "printf E05-final", "shell": None, "login": True, "tty": False},
        )
        terminal_id = created["terminal_id"]
        await operation.mark_terminal_backgrounded(terminal_id)
    assert tracker.snapshot(session_id, thread_id).residency == "cold"
    async with asyncio.timeout(20):
        while True:
            terminal = next(value for value in await client.list_resources() if value["terminal_id"] == terminal_id)
            if terminal["last_command_status"] == "completed":
                break
            await asyncio.sleep(0.05)
    assert terminal["source_thread_id"] == thread_id and terminal["completion_event_id"]

    async with client.operation(session_id=session_id, thread_id=thread_id,
        holder_id="e05-stale-notification", operation_id=terminal["completion_event_id"], source_execution_id=intent.execution_id) as operation:
        stale = {
            "completion_event_id": terminal["completion_event_id"],
            "command_start_sequence": terminal["command_start_sequence"] + 1,
        }
        with pytest.raises(TerminalCompletionSuperseded):
            await operation.claim_terminal_completion_notification(terminal_id, **stale)
        with pytest.raises(TerminalCompletionSuperseded):
            await operation.finish_terminal_completion_notification(terminal_id, dispatched=True, **stale)
    current = next(value for value in await client.list_resources() if value["terminal_id"] == terminal_id)
    assert current["reconciliation_status"] == "verified"
    assert current["completion_notification_dispatched"] is False

    assert case.gateway_id
    uri = resource_display_uri(scope="workspace", scope_id=case.container.workspace_id, kind="terminal",
                               tail_segments=(terminal_id,), gateway_authority=case.gateway_id)
    _read_call, final_call = await case.plan(session_id, [
        _tool_reply("write_stdin", {"uri": uri, "chars": "", "yield_time_ms": 1000}, "call_e05_stdin"),
        {"content": "E05 cold child 已读取真实终端输出"},
    ], thread_id=thread_id)
    await steering.scan_once()
    event_digest = hashlib.sha256(
        f"runtime-source\0{session_id}\0{thread_id}\0{terminal['completion_event_id']}".encode()).hexdigest()
    operation_id = f"result:{event_digest}"
    receipt = case.container.checkpointer.composer_queue_receipt(session_id, thread_id, operation_id)
    assert receipt is not None and receipt.disposition == "opened"
    assert receipt.job_id is not None
    result = await _job(case, receipt.job_id)
    assert result["thread_id"] == thread_id
    assert "E05-final" in next(message["content"] for message in reversed(case.request(final_call)["messages"])
                               if message["role"] == "tool" and message.get("name") == "write_stdin")
    assert tracker.snapshot(session_id, thread_id).generation > original.generation
    assert not tracker.is_current_generation(session_id, thread_id, original.generation)
    assert case.sql(session_id, main_thread, "SELECT COUNT(*) FROM executions")[0][0] == main_count
    notices = case.container.checkpointer._storage.storage.read_items(
        session_id, thread_id, item_ids=(f"item-{receipt.message_id}",),
    )
    admission = case.container.checkpointer.execution_admission_for_job(session_id, thread_id=thread_id, job_id=result["job_id"])
    assert len(notices) == 1 and admission.turn_id and notices[0].turn_id == admission.turn_id
    assert notices[0].semantic_kind == "task_input" and notices[0].turn_scope == "turn_root"
    await steering.scan_once()
    assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM execution_queue WHERE composer_operation_id=?",
                    (operation_id,)) == [(1,)]
    case.write_actual("e05-cold-terminal", {"terminal_id": terminal_id, "source_thread_id": thread_id,
        "old_generation": original.generation, "new_generation": tracker.snapshot(session_id, thread_id).generation,
        "operation_id": operation_id, "job": result, "canonical_notice": notices[0].to_dict()})




_COLD_FORK_PROCESS = """
import asyncio
import hashlib
import json
import os
import sys
import pytest
from app.core.resource_uri import thread_resource_uri
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.services.infrastructure.rollout_context.checkpoint.saver import RolloutCheckpointSaver
from tests.support.session_catalog_owner import fixture_catalog_scope

sessions, source_session, source_thread, target_session, phase, mode, commit_signal_fd = sys.argv[1:]
commit_signal_fd = int(commit_signal_fd)
with fixture_catalog_scope(), RolloutCheckpointSaver(sessions) as saver:
    storage = saver._storage
    if phase != 'read':
        target_thread = storage.storage.main_thread_id(target_session)
        operation_id = 'h5-' + target_session
        catalog = storage.forks._catalog_store()
        capture = catalog.get_fork_source_capture(copy_operation_id=operation_id)
        source_preflight = None
        if capture is None:
            assert phase != 'resume'
            with storage.storage.read_connection(source_session, source_thread, '') as connection:
                source_view, source_revision = connection.execute(
                    'SELECT branch.head_view_id,meta.history_view_revision FROM checkpoint_namespace_state namespace '
                    'JOIN branches branch ON branch.branch_id=namespace.active_branch_id '
                    'JOIN database_meta meta ON meta.singleton_id=1 WHERE namespace.checkpoint_ns=?', ('',),
                ).fetchone()
            source_preflight = asyncio.run(saver.forks.source.preflight_fork(
                source_session_id=source_session,
                source_owner=MutationIntentOwner(session_id=source_session, thread_id=source_thread),
                mode=mode, source_view_id=source_view, source_view_revision=source_revision,
            ))
            frozen = {
                'source_uri': thread_resource_uri(catalog.get_node(source_session).workspace_id,
                                                  source_session, source_thread),
                'source_view_id': source_preflight.source_view_id,
                'source_view_revision': source_preflight.source_view_revision,
                'anchor_item_id': source_preflight.anchor_item_id,
            }
        else:
            assert phase == 'resume'
            frozen = json.loads(capture.request_json)
        if phase == 'publication_crash':
            from app.services.infrastructure.rollout_context.fork import snapshot_copy
            publish = snapshot_copy.publish_target_snapshot
            def crash_after_publication(*args, **kwargs):
                publish(*args, **kwargs)
                with storage.storage._connect(target_thread, '',
                                              session_id=target_session, read_only=True) as connection:
                    journals = connection.execute(
                        'SELECT status FROM fork_materializations WHERE target_session_id=? AND target_thread_id=?',
                        (target_session, target_thread),
                    ).fetchall()
                assert journals == [('prepared',)], journals
                print(json.dumps({'pid': os.getpid(), 'phase': phase,
                                  'journals': journals}), flush=True)
                os._exit(73)
            snapshot_copy.publish_target_snapshot = crash_after_publication
        if phase == 'finish_crash':
            def crash_before_completion(*, materialization_id, target_session_id,
                                        target_thread_id, checkpoint_ns):
                with storage.storage._connect(target_thread_id, checkpoint_ns,
                                      session_id=target_session_id, read_only=True) as connection:
                    journal = connection.execute(
                        'SELECT status FROM fork_materializations WHERE materialization_id=?',
                        (materialization_id,),
                    ).fetchone()
                assert journal == ('target_committed',), journal
                print(json.dumps({'pid': os.getpid(), 'phase': phase,
                                  'journal': journal}), flush=True)
                os._exit(74)
            storage.forks.complete_fork_materialization = crash_before_completion
        result = asyncio.run(saver.forks.afork(
            source_session_id=source_session, target_session_id=target_session,
            source_owner=MutationIntentOwner(session_id=source_session, thread_id=source_thread),
            target_owner=MutationIntentOwner(session_id=target_session, thread_id=target_thread),
            mode=mode, fork_id=operation_id, source_preflight=source_preflight,
            source_uri=frozen['source_uri'], source_view_id=frozen['source_view_id'],
            source_view_revision=frozen['source_view_revision'], anchor_item_id=frozen['anchor_item_id'],
        ))
        assert result.journal_state == 'committed', result.journal_state
        commit_signal = json.dumps({
            'operation_key': operation_id,
            'target_session_id': target_session,
            'journal_state': result.journal_state,
            'phase': phase,
        }, ensure_ascii=False).encode('utf-8') + bytes((10,))
        assert os.write(commit_signal_fd, commit_signal) == len(commit_signal)
        os.close(commit_signal_fd)
        session, thread = target_session, target_thread
    else:
        session, thread = source_session, source_thread
    storage.storage.initialize(session, thread_id=thread)
    items = storage.storage.read_items(session, thread)
    from tests.support.rollout.request_snapshots import read_retained_request_snapshots
    assemblies = read_retained_request_snapshots(storage, session, thread)
    with storage.storage.open_read_snapshot(session, thread) as snapshot:
        connection = snapshot.connection
        executions = connection.execute(
            'SELECT execution_id,execution_origin,turn_id,outcome FROM executions'
        ).fetchall()
        counts = {table: connection.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]
                  for table in ('turn_records','context_plans','context_plan_details',
                                'checkpoint_context_source_snapshots','context_epoch_transitions')}
        journals = connection.execute(
            'SELECT materialization_id,source_checkpoint_id,status FROM fork_materializations '
            'WHERE target_session_id=? AND target_thread_id=?',
            (session, thread),
        ).fetchall()
        checkpoints = []
        for checkpoint in connection.execute('SELECT c.*,r.* FROM checkpoints c LEFT JOIN checkpoint_runtime r USING(checkpoint_id) ORDER BY c.checkpoint_id'):
            channels = connection.execute(
                'SELECT * FROM checkpoint_channels WHERE checkpoint_id=? ORDER BY channel_name',
                (checkpoint[0],),
            ).fetchall()
            pending = connection.execute(
                'SELECT * FROM pending_writes WHERE checkpoint_id=? ORDER BY task_id,task_path,write_index',
                (checkpoint[0],),
            ).fetchall()
            raw = json.dumps((checkpoint, channels, pending), ensure_ascii=False,
                             default=lambda value: {'bytes_hex': value.hex()}).encode('utf-8')
            checkpoints.append({'checkpoint_id': checkpoint[0], 'metadata': json.loads(checkpoint[13]),
                                'facts_sha256': hashlib.sha256(raw).hexdigest()})
        head = connection.execute(
            'SELECT cp.checkpoint_id,r.metadata_json,r.pending_sends_type,r.pending_sends_blob,view_state.head_message_sequence '
            'FROM checkpoint_namespace_state namespace JOIN branches branch '
            'ON branch.branch_id=namespace.active_branch_id JOIN checkpoints cp '
            'ON cp.checkpoint_id=branch.head_checkpoint_id JOIN context_views view_state '
            'ON view_state.view_id=cp.view_id JOIN checkpoint_runtime r ON r.checkpoint_id=cp.checkpoint_id '
            'WHERE namespace.checkpoint_ns=?', ('',),
        ).fetchone()
        head_checkpoint = None if head is None else {
            'checkpoint_id': head[0], 'metadata': json.loads(head[1]),
            'pending_sends': storage.storage.decode_value(tuple(head[2:4])),
            'head_message_sequence': head[4],
            'pending_write_count': connection.execute(
                'SELECT COUNT(*) FROM pending_writes WHERE checkpoint_id=?', (head[0],),
            ).fetchone()[0],
        }
        current_execution_count = connection.execute(
            'SELECT COUNT(*) FROM executions WHERE session_id=? AND thread_id=?', (session, thread),
        ).fetchone()[0]
        block_sources = connection.execute(
            "SELECT item_id,json_extract(projection_manifest_json,'$.projection_identity.block_id'),"
            "json_extract(projection_manifest_json,'$.projection_identity.block_index'),jsonl_offset "
            "FROM item_catalog WHERE json_extract(projection_manifest_json,'$.projection_identity.block_id') IS NOT NULL "
            "ORDER BY item_sequence"
        ).fetchall()
        model_calls = connection.execute(
            'SELECT model_call_id,execution_id,assembly_id,outcome,dispatch_state '
            'FROM model_calls ORDER BY created_at'
        ).fetchall()
    seed = None
    request = None
    accepted_seed = None
    cursor_fact = None
    admission_hash = None
    execution_scope = None
    historical_execution_rejected = False
    if executions:
        assert len(executions) == 1 and executions[0][1] == 'turn' and executions[0][2]
        assert executions[0][3] in {'completed', 'completed_empty'}
        with storage.storage.open_read_snapshot(session, thread) as snapshot:
            execution_scope = snapshot.connection.execute(
                'SELECT session_id,thread_id FROM executions WHERE execution_id=?', (executions[0][0],),
            ).fetchone()
            admission = storage.executions._read_execution_admission_connection(
                snapshot.connection, session_id=execution_scope[0], thread_id=execution_scope[1],
                execution_id=executions[0][0],
            )
            cursor = storage.executions.execution_admission_cursor(
                admission, connection=snapshot.connection,
            )
            commit = snapshot.connection.execute(
                'SELECT commit_mode,jsonl_record_count FROM storage_commits WHERE commit_id=?',
                (cursor.commit_id,),
            ).fetchone()
            admission_hash = snapshot.connection.execute(
                'SELECT admission_payload_hash FROM executions WHERE execution_id=?',
                (admission.execution_id,),
            ).fetchone()[0]
            root_id = snapshot.connection.execute(
                'SELECT root_input_item_id FROM turn_records WHERE turn_id=?', (admission.turn_id,),
            ).fetchone()[0]
        root, = [item for item in items if item.item_id == root_id]
        assert root.semantic_kind == 'task_input' and root.payload['trigger'] == 'seed'
        request = root.payload
        codec = storage.storage._codec()
        seed = codec.from_dict(codec.project_message((root,))).content
        cursor_fact = {'commit_id': cursor.commit_id, 'commit_kind': cursor.commit_kind,
                       'commit_mode': commit[0], 'jsonl_record_count': commit[1]}
        if execution_scope == (session, thread):
            _admission, message = saver.accepted_user_message(
                session, thread_id=thread, job_id=admission.job_id,
                message_id=f'seed-{admission.execution_id}',
            )
            accepted_seed = {'id': message.id, 'content': message.content,
                             'metadata': message.response_metadata['message_metadata']}
        else:
            with pytest.raises(KeyError, match='execution admission 不存在'):
                storage.executions.execution_admission(session, thread_id=thread, execution_id=admission.execution_id)
            with pytest.raises(KeyError, match='Job execution admission 不存在'):
                saver.accepted_user_message(
                    session, thread_id=thread, job_id=admission.job_id,
                    message_id=f'seed-{admission.execution_id}',
                )
            historical_execution_rejected = True
    detail_owners = []
    for assembly in assemblies:
        for entry in assembly.selection:
            if entry.included and entry.detail_ref is not None:
                entry.detail_ref.require_owner(assembly.session_id, assembly.thread_id, assembly.assembly_id)
                saver.read_context_plan_detail(session, thread, detail_ref=entry.detail_ref)
                detail_owners.append(entry.detail_ref.to_dict())
    print(json.dumps({
        'pid': os.getpid(), 'session_id': session, 'thread_id': thread,
        'executions': executions, 'counts': counts, 'journals': [row[2:] for row in journals],
        'head_journals': [dict(zip(('materialization_id', 'source_checkpoint_id', 'status'), row))
                          for row in journals],
        'request': request, 'seed': seed, 'detail_owners': detail_owners,
        'accepted_seed': accepted_seed, 'admission_cursor': cursor_fact,
        'admission_payload_hash': admission_hash,
        'block_sources': block_sources, 'execution_scope': execution_scope,
        'historical_execution_rejected': historical_execution_rejected,
        'model_calls': model_calls,
        'items': [item.to_dict() for item in items],
        'prefixes': [assembly.to_dict()['seal_binding'] for assembly in assemblies],
        'checkpoints': checkpoints, 'head_checkpoint': head_checkpoint,
        'current_execution_count': current_execution_count,
    }, ensure_ascii=False))
"""


@pytest.fixture
def cold_fork_deadlines(source_case: RuntimeSourceCase) -> Iterator[ForkDeadlineRegistry]:
    deadlines = ForkDeadlineRegistry(source_case.artifacts_dir)
    try:
        yield deadlines
    finally:
        deadlines.close()


def _read_fork_commit_signal(descriptor: int) -> bytes:
    try:
        chunks = bytearray()
        while True:
            chunk = os.read(descriptor, 4096)
            if not chunk:
                return bytes(chunks)
            chunks.extend(chunk)
            if b"\n" in chunk:
                return bytes(chunks).split(b"\n", maxsplit=1)[0]
    finally:
        os.close(descriptor)


@pytest.fixture
def cold_fork_process(source_case: RuntimeSourceCase, cold_fork_deadlines: ForkDeadlineRegistry):
    case = source_case

    async def invoke(session_id: str, thread_id: str, target_session_id: str = "", *, phase: str = "read", mode: str = "last_completed_turn_fork"):
        command = [sys.executable, "-c", _COLD_FORK_PROCESS,
                   str(case.container.checkpointer._storage.storage.sessions_dir), session_id,
                   thread_id, target_session_id, phase, mode]
        deadline = None
        if phase != "read":
            if not target_session_id:
                raise ValueError("fork 子进程必须指定 target session")
            operation_key = "h5-" + target_session_id
            target = f"{case.container.workspace_id}/{target_session_id}"
            deadline = cold_fork_deadlines.for_operation(target, operation_key)
            deadline.set_stage(f"cold_fork_child:{phase}")
        if deadline is None:
            result = await asyncio.to_thread(
                subprocess.run, [*command, "-1"], cwd=Path.cwd(), capture_output=True,
                text=True, timeout=90,
            )
        else:
            read_fd, write_fd = os.pipe()
            command.append(str(write_fd))
            try:
                process = await asyncio.to_thread(
                    subprocess.Popen, command, cwd=Path.cwd(), stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True, pass_fds=(write_fd,),
                )
            except BaseException:
                os.close(read_fd)
                raise
            finally:
                os.close(write_fd)
            output_task = asyncio.create_task(asyncio.to_thread(process.communicate))
            signal_task = asyncio.create_task(asyncio.to_thread(_read_fork_commit_signal, read_fd))
            signal_bytes = await deadline.wait(
                signal_task, f"cold_fork_child:{phase}:owner_committed",
            )
            if signal_bytes:
                signal = json.loads(signal_bytes)
                assert signal == {
                    "operation_key": operation_key,
                    "target_session_id": target_session_id,
                    "journal_state": "committed",
                    "phase": phase,
                }, signal
                cold_fork_deadlines.complete(deadline)
            stdout, stderr = await output_task
            result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
        name = f"cold-{phase}-{target_session_id or session_id}"
        (case.artifacts_dir / f"{name}.log").write_text(result.stdout + result.stderr)
        expected_code = {"publication_crash": 73, "finish_crash": 74}.get(phase, 0)
        if result.returncode != expected_code:
            pytest.fail(
                f"cold fork 退出码不符: phase={phase}, source={session_id}/{thread_id}, "
                f"target={target_session_id}, actual={result.returncode}, expected={expected_code}\n"
                f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}",
                pytrace=False,
            )
        if expected_code:
            return None
        actual = json.loads(result.stdout.splitlines()[-1])
        assert actual["pid"] != os.getpid()
        if deadline is not None:
            assert signal_bytes, "fork 子进程未报告 durable committed owner 结果"
            assert actual["journals"] == [["committed"]], actual["journals"]
        case.write_actual(name, actual)
        return actual

    return invoke


def _assert_cold_fork_checkpoints(source: dict[str, object], target: dict[str, object]) -> None:
    """原 checkpoint 全事实按 ID 保真；新增空闲 head 独立核验零准入。"""
    expected = {fact["checkpoint_id"]: fact for fact in source["checkpoints"]}
    actual = {fact["checkpoint_id"]: fact for fact in target["checkpoints"]}
    assert expected and len(expected) == len(source["checkpoints"])
    assert len(actual) == len(target["checkpoints"])
    assert {checkpoint_id: actual[checkpoint_id] for checkpoint_id in expected} == expected
    head = target["head_checkpoint"]
    assert head is not None and head["checkpoint_id"] not in expected
    assert set(actual) == set(expected) | {head["checkpoint_id"]}
    assert actual[head["checkpoint_id"]]["metadata"] == head["metadata"]
    assert head["metadata"]["source"] == "fork"
    assert "backyard_execution_binding" not in head["metadata"]
    assert len(target["head_journals"]) == 1
    journal = target["head_journals"][0]
    assert journal["status"] == "committed"
    assert journal["materialization_id"] == head["metadata"]["fork_materialization_id"]
    assert journal["source_checkpoint_id"] == head["metadata"]["fork_context_checkpoint_id"]
    assert journal["source_checkpoint_id"] in expected
    assert head["pending_sends"] == [] and head["pending_write_count"] == 0
    assert target["current_execution_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["last_completed_turn_fork", "full_rollout_copy"])
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_h5_cold_refork_and_hard_exit_recovery(source_case: RuntimeSourceCase, cold_fork_process, mode: str) -> None:
    case = source_case
    source_session = await create_session(case.client, "H5 原委派")
    case.control.arm_match("h5-seed", "thread.runtime.acquired", {
        "session_id": source_session, "task_trigger": "seed",
    })
    await case.plan(source_session, [
        _tool_reply("task", {"description": "H5 原委派 seed"}, "call_h5_task"),
        {"content": "H5 委派已派发"}, {"content": "H5 已收到回报"},
    ])
    accepted = await _send(case, source_session, "创建供冷分支复用的普通委派")
    try:
        acquired = await asyncio.to_thread(case.control.acknowledged_match, "h5-seed")
        source_thread = acquired["details"]["thread_id"]
        await case.plan(source_session, [{"content": "H5 委派结果"}], thread_id=source_thread)
    finally:
        control_request(json.loads(case.control.environment["BACKYARD_E2E_TEST_CONTROL"]), {
            "action": "release_match", "barrier_id": "h5-seed",
        })
    await _job(case, accepted["job_id"])
    assert case.gateway_id is not None and case.gateway_skill_source_owner is not None
    with case.container.thread_initial_execution_service._factory.for_owner_session(source_session) as creation_owner:
        intent, = creation_owner.control_store.list_initial_execution_intents()
        assert intent.thread_id == source_thread
        await _job(case, intent.job_id)
        creation_record = creation_owner.control_store.get_thread_creation_record(intent.creation_idempotency_key)
        assert creation_record.task_seed is not None
        assert json.loads(creation_record.task_seed)["gateway_id"] == case.gateway_id
        gateway_sources = case.container.resource_platform.gateway_skill_sources
        assert gateway_sources is not None
        assert gateway_sources.snapshot(gateway_id=case.gateway_id) == case.gateway_skill_source_owner.snapshot(
            workspace_id=case.container.workspace_id,
        )
        admission = case.container.checkpointer._storage.executions.execution_admission(
            source_session, thread_id=source_thread, execution_id=intent.execution_binding_id,
        )
        request = case.container.checkpointer.accepted_user_input(
            source_session, thread_id=source_thread, job_id=admission.job_id,
        ).payload
        source_message = case.container.checkpointer.accepted_user_message(
            source_session, thread_id=source_thread, job_id=admission.job_id,
            message_id=f"seed-{admission.execution_id}",
        )[1]
        source_admission_hash = case.sql(
            source_session, source_thread,
            "SELECT admission_payload_hash FROM executions WHERE execution_id=?",
            (admission.execution_id,),
        )[0][0]
        source = await cold_fork_process(source_session, source_thread)
        assert source["checkpoints"]
        root, = [item for item in source["items"] if item["turn_scope"] == "turn_root"]
        assert root["semantic_kind"] == "task_input" and root["turn_id"] == admission.turn_id
        assert root["producer_ref"]["invocation_id"] == admission.execution_id
        assert source["admission_payload_hash"] == source_admission_hash
        first_session = await create_session(case.client, "H5 冷 fork")
        first = await cold_fork_process(source_session, source_thread, first_session, phase="fork", mode=mode)
        first_thread = first["thread_id"]
        second_session = await create_session(case.client, "H5 再次 fork")
        second = await cold_fork_process(first_session, first_thread, second_session, phase="fork", mode=mode)
        for actual in (first, second):
            assert actual["request"]["trigger"] == "seed"
            assert actual["request"] == request
            assert actual["admission_payload_hash"] == source_admission_hash
            assert actual["admission_cursor"]["commit_kind"] == "acceptance"
            assert actual["admission_cursor"]["jsonl_record_count"] == 1
            assert actual["accepted_seed"] is None
            assert actual["historical_execution_rejected"] is True
            assert actual["execution_scope"] == [source_session, source_thread]
            assert actual["executions"][0][0] == admission.execution_id
            assert actual["seed"] == source_message.content
            assert "private-seed-h1" in actual["seed"]
            assert "child-result-h1" in _wire_text(actual["items"])
            assert actual["counts"]["turn_records"] == 1
            assert actual["journals"] == [["committed"]]
            assert actual["detail_owners"]
        _assert_cold_fork_checkpoints(source, first)
        _assert_cold_fork_checkpoints(first, second)
        assert source["accepted_seed"]["content"] == source_message.content
        assert source["accepted_seed"]["metadata"] == source_message.response_metadata["message_metadata"]
        for copied in (first, second):
            assert copied["detail_owners"] == source["detail_owners"]
            assert copied["block_sources"] == source["block_sources"]
            assert copied["items"] == source["items"]
            assert copied["model_calls"] == source["model_calls"]
            assert copied["admission_cursor"] == source["admission_cursor"]

        aborted_session = await create_session(case.client, "H5 publication 硬退出")
        aborted_thread = await case.container.session_service.resolve_main_thread(aborted_session)
        await cold_fork_process(source_session, source_thread, aborted_session, phase="publication_crash", mode=mode)
        details = case.sql(aborted_session, aborted_thread,
            "SELECT detail_ref FROM context_plan_details WHERE availability='available'")
        node = case.container.session_service.path_resolver.resolve_thread_node(aborted_session, aborted_thread)
        paths = [DetailPayload(node, detail_ref_from_key(row[0])) for row in details]
        assert paths and any(path.exists() for path in paths)
        assert case.sql(aborted_session, aborted_thread, "SELECT status FROM fork_materializations") == [("prepared",)]
        recovered = await cold_fork_process(source_session, source_thread, aborted_session, phase="resume", mode=mode)
        assert recovered["journals"] == [["committed"]]
        assert recovered["seed"] == source_message.content
        assert recovered["request"] == request and recovered["admission_payload_hash"] == source_admission_hash
        assert recovered["counts"]["turn_records"] == 1 and recovered["detail_owners"] == source["detail_owners"]
        assert recovered["historical_execution_rejected"] is True
        assert recovered["items"] == source["items"]
        _assert_cold_fork_checkpoints(source, recovered)
        assert all(path.is_file() for path in paths)
        repeated_publication = await cold_fork_process(source_session, source_thread, aborted_session, phase="resume", mode=mode)
        assert repeated_publication["executions"] == recovered["executions"]
        assert repeated_publication["detail_owners"] == recovered["detail_owners"]
        assert repeated_publication["checkpoints"] == recovered["checkpoints"]

        finish_session = await create_session(case.client, "H5 finish 硬退出")
        finish_thread = await case.container.session_service.resolve_main_thread(finish_session)
        await cold_fork_process(source_session, source_thread, finish_session, phase="finish_crash", mode=mode)
        assert case.sql(finish_session, finish_thread, "SELECT status FROM fork_materializations") == [("target_committed",)]
        finished = await cold_fork_process(source_session, source_thread, finish_session, phase="resume", mode=mode)
        assert finished["journals"] == [["committed"]]
        assert "private-seed-h1" in finished["seed"] and finished["counts"]["turn_records"] == 1
        assert finished["historical_execution_rejected"] is True
        _assert_cold_fork_checkpoints(source, finished)
        repeated = await cold_fork_process(source_session, source_thread, finish_session, phase="resume", mode=mode)
        assert repeated["executions"] == finished["executions"]
        assert repeated["detail_owners"] == finished["detail_owners"]
        assert repeated["checkpoints"] == finished["checkpoints"]


@pytest.fixture
async def completed_empty_seed_source(
    source_case: RuntimeSourceCase, frozen_provider_wire, frozen_provider_activation,
):
    """手工准备 completed_empty 历史，仅证明冷存储复制边界，不作为完整执行验收。"""
    case = source_case
    session_id = await create_session(case.client, "H5 completed_empty seed")
    with case.container.thread_initial_execution_service._factory.for_owner_session(session_id) as creation:
        profile = {"thread_role": "child", "goal_enabled": False}
        created = await creation.create(
            idempotency_key="h5-completed-empty-creation", session_id=session_id, thread_id=None,
            delegation_id=None, initial_state="running", artifact_manifest={}, session_metadata={
                "graph_binding": {"graph_id": "deep-agent", "graph_revision": 1,
                    "graph_schema_hash": "sha256:" + "a" * 64,
                    "capability_profile_hash": compute_capability_profile_hash(capability_profile=profile)},
                "capability_profile": profile,
                "task_seed": {"description": "H5 合法无输出冻结任务", "agent_id": "default", "gateway_id": None, "request_id": None},
                "task_reference": {"parent_session_id": session_id,
                    "parent_thread_id": await case.container.session_service.resolve_main_thread(session_id)},
            },
        )
        thread_id = created.child_thread_id
        async with case.container.session_service.session_write_admission(session_id):
            worker = InitialExecutionBindingWorker(
                store=creation.control_store, claim_owner="initial-execution",
                binder=case.container.thread_initial_execution_service.binder,
            )
            worker.start()
            try:
                intent = creation.control_store.get_initial_execution_intent("h5-completed-empty-creation")
                attempts = (worker.bind_one(intent),)
            finally:
                worker.stop()
        assert len(attempts) == 1 and attempts[0].outcome == "bound"
        intent = creation.control_store.get_initial_execution_intent("h5-completed-empty-creation")
        assert intent.state == "bound" and intent.thread_id == thread_id
        saver = case.container.checkpointer
        admission = saver._storage.executions.execution_admission(
            session_id, thread_id=thread_id, execution_id=intent.execution_binding_id,
        )
        _, seed = saver.accepted_user_message(
            session_id, thread_id=thread_id, job_id=admission.job_id, message_id=f"seed-{admission.execution_id}",
        )
        manager = ContextSourceManager(
            owner=ContextSourceOwnerKey(session_id, thread_id), control_state_port=saver,
        )
        with (session_thread_owner_scope(MutationIntentOwner(session_id, thread_id), langgraph_thread_id=thread_id),
              execution_admission_scope(admission, langgraph_thread_id=thread_id)):
            saver.claim_execution_queue(
                session_id, thread_id, job_id=admission.job_id,
                claim_owner="h5-completed-empty-fixture", previous_generation=0,
            )
            creation_key = "h5-completed-empty-plan-create"
            prepared = saver.prepare_context_for_provider(
                session_id, thread_id, turn_id=admission.turn_id, execution_id=admission.execution_id,
                plan_creation_idempotency_key=creation_key,
                seal_idempotency_key="h5-completed-empty-seal", request_messages=(seed,),
                context_source_manager=manager,
                tool_set_supplier=lambda: ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=()),
                **frozen_provider_wire("e2e-stub-model", "chat_completions"),
                **frozen_provider_activation(saver, plan_creation_idempotency_key=creation_key),
            )
            snapshot = prepared["snapshot"]
            assert snapshot.seal_binding is not None and snapshot.model_call_id is not None
            saver.register_model_call(
                session_id, thread_id=thread_id, execution_id=admission.execution_id,
                model_call_id=snapshot.model_call_id, assembly_id=snapshot.assembly_id,
                attempt=1, provider="e2e-stub-model", dispatch_state="dispatched",
            )
            await saver.aput(build_checkpoint_config(thread_id), {
                "id": "h5-completed-empty-checkpoint", "channel_values": {"messages": [seed]},
                "channel_versions": {"messages": "1"}, "updated_channels": ["messages"], "pending_sends": [],
            }, {"source": "input", "step": 1, "parents": {}}, {"messages": "1"})
        saver.converge_execution(
            session_id, thread_id=thread_id, turn_id=admission.turn_id, execution_id=admission.execution_id,
            outcome="completed_empty", turn_status="completed_empty",
        )
        reader = saver._context_reader
        with reader.open_snapshot(session_id, thread_id) as stored:
            view_id = reader.active_view_id(stored)
            visible_notices = reader.read_context_notices(
                stored, reader.resolve_chain(stored), turn_ids=[admission.turn_id], execution_ids=[],
            )
            checkpoint_id, checkpoint_commit = stored.connection.execute(
                "SELECT checkpoint_id,commit_id FROM checkpoints WHERE checkpoint_id='h5-completed-empty-checkpoint'",
            ).fetchone()
            (terminal_commit,) = stored.connection.execute(
                "SELECT commit_id FROM storage_commits WHERE commit_kind='terminal_convergence' AND subject_id=?",
                (admission.turn_id,),
            ).fetchone()
            root_item_id, cutoff = stored.connection.execute(
                "SELECT membership.item_id,membership.context_ordinal FROM context_view_items membership "
                "JOIN turn_records turn ON turn.root_input_item_id=membership.item_id "
                "WHERE membership.view_id=? AND turn.turn_id=?",
                (view_id, admission.turn_id),
            ).fetchone()
            segment = SharedForkSegment(
                thread_id=thread_id, rollout_id=stored.rollout_id, view_id=view_id, context_cutoff=cutoff,
                commit_cutoff=checkpoint_commit, checkpoint_id=checkpoint_id,
            )
        for commit_cutoff, status in ((checkpoint_commit, "truncated"), (terminal_commit, "completed")):
            with reader.open_frozen_segment(
                session_id, segment.model_copy(update={"commit_cutoff": commit_cutoff}),
            ) as (stored, chain):
                projection = reader.read_turn_projections(stored, chain, [admission.turn_id])[admission.turn_id]
                assert projection["status"] == status
                assert not projection["final_items"]
                notices = reader.read_context_notices(stored, chain, turn_ids=[admission.turn_id], execution_ids=[])
                inspected = reader.inspect_item_metadata(stored, chain, item_id=root_item_id, message_id=None)
                assert inspected is not None
                source_cut = saver._storage.assemblies.frozen_source_assembly_id(
                    stored.connection, segment.model_copy(update={"commit_cutoff": commit_cutoff}),
                )
                if status == "completed":
                    assert source_cut == snapshot.assembly_id
                    assert projection["last_model_request"]["model_call_id"] == snapshot.model_call_id
                    assert inspected.model_call_id == snapshot.model_call_id
                    assert notices == visible_notices
                else:
                    assert source_cut is None
                    assert "last_model_request" not in projection
                    assert inspected.model_call_id is None
                    assert not notices
        return session_id, thread_id


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["last_completed_turn_fork", "full_rollout_copy"])
async def test_h5_completed_empty_seed_preserves_task_root(
    source_case: RuntimeSourceCase, completed_empty_seed_source, cold_fork_process, mode: str,
) -> None:
    case = source_case
    session_id, thread_id = completed_empty_seed_source
    source = await cold_fork_process(session_id, thread_id)
    assert source["checkpoints"]
    root, = source["items"]
    execution_id, _, turn_id, _ = source["executions"][0]
    assert root["turn_scope"] == "turn_root" and root["turn_id"] == turn_id
    assert root["producer_ref"]["invocation_id"] == execution_id
    first_session = await create_session(case.client, "H5 无输出冷 fork")
    first = await cold_fork_process(session_id, thread_id, first_session, phase="fork", mode=mode)
    second_session = await create_session(case.client, "H5 无输出再次 fork")
    second = await cold_fork_process(first_session, first["thread_id"], second_session, phase="fork", mode=mode)
    for actual in (source, first, second):
        assert [item["semantic_kind"] for item in actual["items"]] == ["task_input"]
        assert actual["block_sources"] == []
        assert actual["counts"]["turn_records"] == 1
        assert actual["executions"][0][1:] == ["turn", source["executions"][0][2], "completed_empty"]
        assert len(actual["model_calls"]) == 1
        assert actual["model_calls"][0][1] == actual["executions"][0][0]
        assert actual["model_calls"][0][3:] == ["completed_empty", "completed"]
        assert actual["model_calls"][0][2] == actual["prefixes"][0]["prefix"]["assembly_id"]
        assert actual["request"] == source["request"]
        assert actual["admission_payload_hash"] == source["admission_payload_hash"]
        assert actual["admission_cursor"]["commit_kind"] == "acceptance"
        assert actual["admission_cursor"]["jsonl_record_count"] == 1
        assert actual["seed"] == source["seed"] == source["accepted_seed"]["content"]
        assert actual["execution_scope"] == [session_id, thread_id]
    _assert_cold_fork_checkpoints(source, first)
    _assert_cold_fork_checkpoints(first, second)
    for actual in (first, second):
        assert actual["head_checkpoint"]["head_message_sequence"] == 1
    for actual in (first, second):
        assert actual["accepted_seed"] is None and actual["historical_execution_rejected"] is True
        assert actual["executions"] == source["executions"]
        assert actual["model_calls"] == source["model_calls"]
        assert actual["detail_owners"] == source["detail_owners"]
    third_session = await create_session(case.client, "H5 本地冻结空上下文再 fork")
    third = await cold_fork_process(
        second_session, second["thread_id"], third_session, phase="fork", mode="last_completed_turn_fork",
    )
    _assert_cold_fork_checkpoints(second, third)
    assert third["head_checkpoint"]["head_message_sequence"] == 1
    assert third["executions"] == source["executions"]
    assert third["seed"] == source["seed"] and third["detail_owners"] == source["detail_owners"]
    assert third["historical_execution_rejected"] is True


@dataclass
class RestartRuntimeSourceCase(ModelReplayCase):
    backends: list[BackendProcess]

    async def restart(self, *, hard: bool, while_stopped: Callable[[], None] | None = None) -> None:
        previous = self.backends[-1]
        if hard:
            await asyncio.to_thread(terminate_process, previous.process, force=True)
            assert previous.process.returncode == (1 if os.name == "nt" else -signal.SIGKILL)
        await asyncio.to_thread(close_backend_process, previous)
        if while_stopped is not None:
            assert previous.process.poll() is not None
            while_stopped()
        backend = await asyncio.to_thread(
            start_backend_process, workspace_root=str(self.workspace), port=previous.port,
            log_name=f"runtime-source-restart-{len(self.backends)}",
            asgi_app="tests.support.e2e_control.communication_backend_app:app",
            env_overrides=self.model.environment,
        )
        assert backend.process.pid != previous.process.pid
        self.backends.append(backend)

    def snapshot(self, session_dir: Path) -> dict[str, object]:
        with closing(SessionControlStore(session_dir / CONTROL_DATABASE_NAME)) as control:
            intents = control.list_initial_execution_intents()
            assert len(intents) == 1
            intent = intents[0]
            record = control.get_thread_creation_record(intent.creation_idempotency_key)
            identity = {
                field: getattr(intent, field) for field in (
                    "session_id", "thread_id", "creation_idempotency_key", "state",
                    "execution_binding_id", "job_id", "admission_idempotency_key", "binding_preimage_hash",
                )
            }
            main_thread_id = str(control.get_main_thread()["thread_id"])
        result: dict[str, object] = {
            "intent": identity, "frozen_seed": record.task_seed, "main_thread_id": main_thread_id,
        }
        resolver = get_session_path_resolver(self.workspace / ".bkyd/sessions")
        for name, owner_dir in (("parent", resolver.resolve_thread_node(intent.session_id, main_thread_id)),
                                ("child", resolver.resolve_thread_node(intent.session_id, record.child_thread_id))):
            database = owner_dir / "rollout/index.sqlite"
            with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
                result[name] = {
                    "executions": connection.execute(
                        "SELECT execution_id,execution_origin,turn_id,outcome,job_id FROM executions ORDER BY created_at",
                    ).fetchall(),
                    "admissions": connection.execute(
                        "SELECT execution_id,job_id,admission_idempotency_key,admission_payload_hash FROM executions ORDER BY created_at",
                    ).fetchall(),
                    "acceptance_commits": connection.execute(
                        "SELECT subject_id,idempotency_key,status FROM storage_commits WHERE commit_kind='acceptance' ORDER BY commit_id",
                    ).fetchall(),
                    "turns": connection.execute("SELECT turn_id,status FROM turn_records ORDER BY turn_ordinal").fetchall(),
                    "task_inputs": connection.execute(
                        "SELECT item_id,execution_id FROM item_catalog WHERE semantic_kind='task_input' ORDER BY item_sequence",
                    ).fetchall(),
                    "wakeups": connection.execute(
                        "SELECT source_id,source_item_id,execution_id,job_id,admission_idempotency_key,state,"
                        "dispatch_receipt_json,dispatch_generation FROM runtime_execution_wakeups ORDER BY message_created_at",
                    ).fetchall(),
                    "background_results": connection.execute(
                        "SELECT composer_operation_id,composer_result,composer_received_commit_id,"
                        "result_batch,result_boundary_execution_id,execution_id,job_id "
                        "FROM execution_queue WHERE result_batch IS NOT NULL ORDER BY composer_received_commit_id",
                    ).fetchall(),
                    "assemblies": connection.execute(
                        "SELECT assembly_id,status,outcome FROM context_assemblies ORDER BY created_at",
                    ).fetchall(),
                    "models": connection.execute(
                        "SELECT model_call_id,outcome,execution_id FROM model_calls ORDER BY created_at",
                    ).fetchall(),
                }
        return result


@pytest.fixture
async def restart_source_case(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[RestartRuntimeSourceCase]:
    monkeypatch.setenv("BACKYARD_E2E_MODEL_KEY", "e2e-local-model-key")
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    ports = integration_ports_for_file(Path(request.node.path))
    workspace = prepare_source_workspace(context, ports.port(10))
    params = getattr(request, "param", {})
    if idle_trigger := params.get("idle_compaction"):
        _enable_idle_compaction(workspace, idle_trigger)
    if params.get("composer_predictions"):
        _enable_composer_predictions(workspace)
    if "agents_content" in params:
        (workspace / "AGENTS.md").write_text(params["agents_content"], encoding="utf-8")
    runtime_root = context.runtime_root_for_node(request.node.nodeid)
    artifacts_dir = context.artifacts_dir
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    async with AsyncExitStack() as services:
        model = services.enter_context(model_stream_replay(
            context.artifacts_dir, runtime_root=runtime_root,
            business_assertion="runtime-source-real-backend-restart-and-owner-recovery",
        ))
        headers = {"X-Local-Token": "local-dev-token"}
        if params.get("managed_gateway"):
            home = workspace.parent / "backyard-home"
            monkeypatch.setenv("BACKYARD_HOME", str(home))
            monkeypatch.delenv("BACKYARD_GATEWAY_ROOT", raising=False)
            gateway_port = ports.port(11)
            gateway_id, _ = await services.enter_async_context(_managed_gateway_skill_source(
                workspace=workspace, workspace_id=load_or_create_workspace_id(workspace), backyard_home=home,
                port=gateway_port, artifacts_dir=artifacts_dir, backend_url=f"http://127.0.0.1:{ports.port(0)}",
            ))
            monkeypatch.setenv("BACKYARD_GATEWAY_URL", f"http://127.0.0.1:{gateway_port}")
            headers[GATEWAY_ID_HEADER] = gateway_id
        backend = await asyncio.to_thread(
            start_backend_process, workspace_root=str(workspace), port=ports.port(0),
            log_name="runtime-source-restart-0",
            asgi_app="tests.support.e2e_control.communication_backend_app:app",
            env_overrides=model.environment,
        )
        backends = [backend]
        case: RestartRuntimeSourceCase | None = None
        headers["X-Backyard-Workspace-Id"] = backend.workspace_id
        try:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{backend.port}",
                headers=headers,
                timeout=30,
            ) as client:
                case = RestartRuntimeSourceCase(client, model, workspace, artifacts_dir, backends)
                yield case
        finally:
            for handle in reversed(backends):
                await asyncio.to_thread(close_backend_process, handle)
            if case is not None:
                case.write_actual("h6-wire", {
                    "requests": case.requests(), "backend_pids": [handle.process.pid for handle in backends],
                })


@pytest.mark.asyncio
@pytest.mark.parametrize("restart_source_case", [{"managed_gateway": True, "composer_predictions": True}], indirect=True)
async def test_backend_restart_cannot_deliver_or_replay_interrupted_prediction(restart_source_case: RestartRuntimeSourceCase) -> None:
    case = restart_source_case
    created = (await case.client.post("/api/v1/sessions", json={"title": "预测重启验收"})).raise_for_status().json()["data"]
    session, thread = created["session_id"], created["thread_id"]
    path = f"/api/v1/sessions/{session}/threads/{thread}"
    control = case.control
    async with asyncio.timeout(55), case.client.stream("GET", f"{path}/transcript/events") as stream:
        records = stream.raise_for_status().aiter_lines()
        await anext(records)
        await case.plan(session, [{"content": "停止前对话已完成。"}], thread_id=thread)
        completed = await _composer_job(case, await _send(case, session, "请核对停止前的对话。"))
        async for line in records:
            frame = json.loads(line)
            if frame.get("event") == "transcript.settled" and frame["data"]["job_id"] == completed["job_id"]:
                event = frame["data"]["prediction_event_id"]
                assert event
                break
        else:
            pytest.fail("未收到重启前的预测事件")
        call, = await case.plan(session, [{"content": "进程退出后不可交付。"}], thread_id=thread)
        phase = "model.response_ready"
        control.arm(call, phase)
        pending = asyncio.create_task(case.client.post(f"{path}/composer-predictions", json={"event_id": event, "request_key": uuid4().hex, "draft": ""}))
        try:
            await asyncio.to_thread(control.acknowledged, call, phase, 6)
            await case.restart(hard=True, while_stopped=lambda: control.release(call, phase))
            with pytest.raises(httpx.TransportError):
                await pending
        finally:
            control.release(call, phase)
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
    response = await case.client.post(f"{path}/composer-predictions", json={"event_id": event, "request_key": uuid4().hex, "draft": ""})
    assert response.raise_for_status().json()["data"] == {"status": "stale"}
    await case.plan(session, [{"content": "新进程可处理新消息。"}], thread_id=thread)
    await _composer_job(case, await _send(case, session, "重启后继续原对话。"))
    assert len(case.requests()) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("restart_source_case", [{"managed_gateway": True, "idle_compaction": "next_activity"}], indirect=True)
async def test_idle_adoption_survives_backend_crash_before_first_seal(restart_source_case: RestartRuntimeSourceCase) -> None:
    case = restart_source_case
    session = await create_session(case.client, "摘要采用以后、封存以前退出")
    source_call, = await case.plan(session, [{"content": "已核对历史约束。"}])
    original = await _send(case, session, "crash-fixture-history-constraint " * 3500)
    thread = original["thread_id"]
    await _composer_job(case, original)
    state = case.workspace / ".bkyd/state/workspace.sqlite"
    resolver = get_session_path_resolver(case.workspace / ".bkyd/sessions")
    database = resolver.resolve_thread_node(session, thread) / "rollout/index.sqlite"

    def read(path: Path, sql: str, params: tuple = ()) -> list[tuple]:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
            return connection.execute(sql, params).fetchall()

    await _wait_until(lambda: bool(read(state,
        "SELECT boundary_id FROM thread_idle_periods WHERE session_id=? AND thread_id=?", (session, thread))))
    case.control.advance_wait(61)
    case.control.advance_residency(61)
    summary_text = "恢复时仍应保留这条已采用的核对约束。"
    unused, summary_call, resumed_call = await case.plan(session, [
        {"content": "本请求在送出前被中断。"}, {"content": summary_text}, {"content": "恢复后已完成核对。"},
    ], provider_ids=("primary", "backup_1", "primary"))
    barrier_id = "idle-adoption-before-first-seal"
    phase = "compaction.adoption.committed"
    case.control.arm_match(barrier_id, phase, {"session_id": session, "thread_id": thread})
    control_address = json.loads(case.control.environment["BACKYARD_E2E_TEST_CONTROL"])

    def release() -> None:
        control_request(control_address, {"action": "release_match", "barrier_id": barrier_id})

    new_input = "请继续核对未完成的约束。"
    adoption_sql = "SELECT candidate_id,applied_view_id,applied_summary_item_id FROM context_compaction_candidates"
    seal_sql = "SELECT assembly_id,status,outcome FROM context_assemblies WHERE model_call_id=?"
    old_seal = read(database, seal_sql, (source_call,))
    assert len(old_seal) == 1
    try:
        accepted = await _send(case, session, new_input)
        barrier = await asyncio.to_thread(case.control.acknowledged_match, barrier_id)
        assert barrier["operation_id"] == unused
        candidate, = read(database, adoption_sql)
        assert candidate[0] == barrier["details"]["candidate_id"]
        assert candidate[1] and candidate[2]
        assert not read(database, seal_sql, (unused,))
        assert not (case.model.artifacts / (unused + ".json")).exists()
        original_pid = case.backends[-1].process.pid
        await case.restart(hard=True, while_stopped=release)
    finally:
        release()
    recovered_pid = case.backends[-1].process.pid
    assert recovered_pid != original_pid
    assert read(database, adoption_sql) == [candidate]
    assert read(database, seal_sql, (source_call,)) == old_seal
    # 服务就绪后各 Thread 独立恢复，原 Job 可能还没重新挂载。以原派发真正到达为屏障。
    await _wait_until(lambda: (case.model.artifacts / (resumed_call + ".json")).exists())
    resumed_job = await _composer_job(case, accepted)
    wire = _wire_text(case.request(resumed_call)["messages"])
    assert summary_text in wire and new_input in wire and "crash-fixture-history-constraint" not in wire
    assert case.request(summary_call)["model"] == "e2e-idle-summary"
    assert read(database, "SELECT execution_id,outcome FROM executions WHERE job_id=?", (resumed_job["job_id"],)) == [
        (barrier["details"]["execution_id"], "completed"),
    ]
    assert read(database, adoption_sql) == [candidate]
    assert [wire["model"] for wire in case.requests()] == ["e2e-stub-model", "e2e-idle-summary", "e2e-stub-model"]
    case.write_actual("idle-adoption-crash", {
        "barrier": barrier, "candidate": candidate, "old_seal": old_seal, "pids": [original_pid, recovered_pid],
        "summary_call": summary_call, "recovered_call": resumed_call, "recovered_turn": accepted["turn_id"],
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("restart_source_case", [{"managed_gateway": True}], indirect=True)
async def test_memory_reconciles_committed_rewind_after_backend_crash(
    restart_source_case: RestartRuntimeSourceCase,
) -> None:
    case = restart_source_case
    session = await create_session(case.client, "回退阶段崩溃")
    workspace_id = case.backends[-1].workspace_id
    for key, prompt, note, evidence in (
        ("retain", "以后逐项检查提交清单", "提交前逐项检查清单", "user_1"),
        ("withdraw", "以后用临时代号给测试命名", "用临时代号给测试命名", "user_3"),
    ):
        await case.plan(session, [
            _tool_reply("invoke_extension_tool", {"tool_name": "extract_thread_memory", "arguments": {}}, key),
            {"content": json.dumps([{"key": key, "text": note, "evidence": [evidence]}])},
            {"content": "已记录"},
        ])
        accepted = await _send(case, session, prompt)
        await _composer_job(case, accepted)

    thread_id = accepted["thread_id"]
    message_id = accepted["message_id"]
    source = MemorySource(case.client.headers[GATEWAY_ID_HEADER], workspace_id, session, thread_id)
    with closing(AgentMemoryStore.workspace(case.workspace, workspace_id)) as observer:
        assert {entry.text for entry in observer.read_view().entries} == {
            "提交前逐项检查清单", "用临时代号给测试命名",
        }
        previous = observer.extraction_receipt(source)
        phase = "session.turn_replay.rewind_committed"
        operation_id = new_message_operation_id()
        await case.plan(session, [{"content": "从崩溃前的替换输入继续"}])
        replay_payload = {"action": "edit_and_continue", "content": "替换待回退的输入",
                          "acknowledge_context_only": True, "operation_id": operation_id}
        path = f"/api/v1/sessions/{session}/threads/{thread_id}/turns/{accepted['turn_id']}/replay"
        case.control.arm(message_id, phase)
        replay = asyncio.create_task(case.client.post(
            path, json=replay_payload,
        ))
        try:
            await asyncio.to_thread(case.control.acknowledged, message_id, phase)
            assert observer.pending_local_history_rechecks(workspace_id, limit=4) == ((session, thread_id),)
            assert not observer.read_view().entries
            await case.restart(hard=True, while_stopped=lambda: case.control.release(message_id, phase))
            with pytest.raises(httpx.RemoteProtocolError):
                await replay
        finally:
            if not replay.done():
                case.control.release(message_id, phase)
                await asyncio.gather(replay, return_exceptions=True)
        assert not observer.pending_local_history_rechecks(workspace_id, limit=4)
        view = observer.read_view()
        assert [entry.text for entry in view.entries] == ["提交前逐项检查清单"]
        receipt = observer.extraction_receipt(source)
        assert receipt.revision == previous.revision + 1 and receipt.input_id is None
        after = await case.client.get(f"/api/v1/sessions/{session}/threads/{thread_id}/message-submissions/{operation_id}")
        assert after.status_code == 200, after.text
        original = after.json()["data"]["accepted"]
        assert original["operation_id"] == operation_id and original["message_id"] != message_id
        retry = await case.client.post(path, json=replay_payload)
        assert retry.status_code == 200, retry.text
        retried = retry.json()["data"]
        assert retried["message_id"] == original["message_id"]
        await _composer_job(case, retried)
        call, = await case.plan(session, [{"content": "继续处理"}])
        await _composer_job(case, await _send(case, session, "检查恢复后的请求。"))
        wire = _wire_text(case.request(call)["messages"])
        assert "提交前逐项检查清单" in wire and "用临时代号给测试命名" not in wire
        await case.restart(hard=False)
        assert observer.read_view() == view
        assert observer.extraction_receipt(source) == receipt


@pytest.mark.asyncio
@pytest.mark.parametrize("restart_source_case", [{"controlled_phases": True}], indirect=True)
async def test_initial_binding_durable_admission_crash_before_bound_recovers_same_job(
    restart_source_case: RestartRuntimeSourceCase,
) -> None:
    """真实 binder 已提交 admission、mark_bound 前硬杀，再以原 key 重启两次。"""
    case = restart_source_case
    session_id = await create_session(case.client, "初始绑定 durable admission 恢复")
    await case.plan(session_id, [
        _tool_reply("task", {"description": "binding-crash-private-seed，返回任务结果。"}, "call_binding_crash_task"),
        {"content": "binding-crash-parent-dispatched"}, {"content": "binding-crash-parent-ack"},
    ])
    gateway_id = load_or_create_gateway_id(case.workspace.parent / "backyard-home/state/gateway/identity.json")
    catalog = await case.client.get("/api/v1/session-catalog/export", headers={"X-Backyard-Gateway-Id": gateway_id})
    assert catalog.status_code == 200, catalog.text
    node = next(node for node in catalog.json()["data"]["items"] if node["node_id"] == session_id)
    assert "storage_relative_path" not in node
    session_dir = get_session_path_resolver(case.workspace / ".bkyd/sessions").resolve_session_node(session_id)
    case.control.arm_match("initial-admission", "thread.initial.admitted_before_bound", {"session_id": session_id})
    await _send(case, session_id, "binding-crash-trigger：发起普通委派。")
    barrier = await asyncio.to_thread(case.control.acknowledged_match, "initial-admission")
    before = case.snapshot(session_dir)
    intent = before["intent"]
    assert intent["state"] == "pending"
    assert barrier["operation_id"] == intent["admission_idempotency_key"]
    assert (barrier["details"]["execution_binding_id"], barrier["details"]["job_id"]) == (intent["execution_binding_id"], intent["job_id"])
    with closing(SessionControlStore(session_dir / CONTROL_DATABASE_NAME)) as control:
        claimed = control.get_initial_execution_intent(intent["admission_idempotency_key"])
        assert (claimed.claim_owner, claimed.claim_generation) == ("initial-execution", 1)
    assert case.call_count(session_id, intent["thread_id"]) == 0
    child_turn_id = f"turn-{intent['execution_binding_id']}"
    assert [turn[0] for turn in before["child"]["turns"]] == [child_turn_id]
    assert before["child"]["models"] == []
    assert before["child"]["executions"] == [(intent["execution_binding_id"], "turn", child_turn_id, "unknown", intent["job_id"])]
    assert len(before["child"]["admissions"]) == 1
    admission = before["child"]["admissions"][0]
    assert admission[:3] == (intent["execution_binding_id"], intent["job_id"], intent["admission_idempotency_key"])
    assert admission[3].startswith("sha256:jcs:v1:") and admission[3] != intent["binding_preimage_hash"]
    assert before["child"]["acceptance_commits"] == [(child_turn_id, intent["admission_idempotency_key"], "committed")]
    case.write_actual("initial-binding-before-kill", {"barrier": barrier, "snapshot": before})

    child_call, = await case.plan(session_id, [{"content": "binding-crash-child-result"}], thread_id=intent["thread_id"])
    await case.restart(hard=True, while_stopped=lambda: control_request(
        json.loads(case.control.environment["BACKYARD_E2E_TEST_CONTROL"]),
        {"action": "release_match", "barrier_id": "initial-admission"},
    ))
    # 共享 Backend 就绪先于候选恢复。以真实子模型请求为界，再读取原 Job。
    await _wait_until(lambda: case.call_count(session_id, intent["thread_id"]) == 1)
    child_job = await _job(case, intent["job_id"])
    assert (child_job["job_id"], child_job["session_id"], child_job["thread_id"]) == (intent["job_id"], session_id, intent["thread_id"])
    after = case.snapshot(session_dir)
    assert after["intent"] == {**intent, "state": "bound"}
    assert after["child"]["admissions"] == before["child"]["admissions"]
    assert after["child"]["acceptance_commits"] == before["child"]["acceptance_commits"]
    assert after["child"]["executions"] == [(intent["execution_binding_id"], "turn", child_turn_id, "completed", intent["job_id"])]
    assert after["child"]["turns"] == [(child_turn_id, "completed")]
    assert case.call_count(session_id, intent["thread_id"]) == 1
    assert "binding-crash-private-seed" in _wire_text(case.request(child_call)["messages"])
    case.write_actual("initial-binding-after-restart", {"snapshot": after, "job": child_job})
    await case.restart(hard=False)
    second = case.snapshot(session_dir)
    assert second["intent"] == after["intent"]
    assert second["child"] == after["child"]
    assert case.call_count(session_id, intent["thread_id"]) == 1
    case.write_actual("initial-binding-second-restart", {"snapshot": second, "processes": [
        {"pid": backend.process.pid, "returncode": backend.process.poll()} for backend in case.backends
    ]})

@pytest.mark.asyncio
@pytest.mark.parametrize(("result_delivery", "report_phase"), [
    ("start_or_steer_turn", "background_result.committed"),
    ("queue", "background_result.committed"),
    ("queue", "delegation.report.before_submit"),
], ids=["steer-receipt-committed", "queue-receipt-committed", "queue-child-terminal-only"])
async def test_delegated_result_recovers_across_report_acceptance(
    restart_source_case: RestartRuntimeSourceCase, result_delivery: str, report_phase: str,
) -> None:
    case = restart_source_case
    session_id = await create_session(case.client, "后台结果已经落盘，尚未安排接续")
    main = await case.client.get(f"/api/v1/sessions/{session_id}/main-thread")
    parent_thread = main.raise_for_status().json()["data"]["thread_id"]
    child_thread = "thr_" + case.control.next_uuid("thr")
    child_call, = await case.plan(session_id, [{"content": "queued-child-result-recovered"}], thread_id=child_thread)
    _, _, follow_up = await case.plan(session_id, [
        _tool_reply("task", {"description": "生成结果后返回。", "result_delivery": result_delivery}, "delegate-before-restart"),
        {"content": "原执行结束。"},
        {"content": "已处理恢复的结果。"},
    ])
    control_address = json.loads(case.control.environment["BACKYARD_E2E_TEST_CONTROL"])
    case.control.arm(child_call, "model.response_ready")
    case.control.arm_match("hold-committed-result", report_phase, {
        "session_id": session_id, "thread_id": parent_thread,
    })

    def release_result() -> None:
        control_request(control_address, {"action": "release_match", "barrier_id": "hold-committed-result"})

    try:
        accepted = await _send(case, session_id, "运行一个普通委派")
        await asyncio.to_thread(case.control.acknowledged, child_call, "model.response_ready", 45)
        await _job(case, accepted["job_id"])
        control_url = "/api/v1/jobs/control"
        target = {"session_id": session_id, "thread_id": parent_thread}
        if result_delivery == "queue":
            paused = (await case.client.post(control_url, params=target, json={
                "action": "pause", "operation_id": uuid4().hex,
            })).raise_for_status().json()["data"]
            assert paused["advancement_paused"] and paused["execution_id"] is None
        case.control.release(child_call, "model.response_ready")
        await asyncio.to_thread(case.control.acknowledged_match, "hold-committed-result")
        resolver = get_session_path_resolver(case.workspace / ".bkyd/sessions")
        session_node = resolver.resolve_session_node(session_id)
        before = case.snapshot(session_node)
        report_key = f"subagent-result:{before['intent']['admission_idempotency_key']}"
        operation_id = f"result:{runtime_source_operation_digest(session_id, parent_thread, report_key)}"
        ready_report = before["parent"]["background_results"]
        if report_phase == "background_result.committed":
            original_result, = ready_report
            assert original_result[1] is None and original_result[-2:] == (None, None)
        else:
            assert ready_report == []
            assert [execution[3] for execution in before["child"]["executions"]] == ["completed"]
            original_result = None
        assert len(before["parent"]["executions"]) == 1

        await case.restart(hard=True, while_stopped=release_result)
        if result_delivery == "queue":
            recovered = (await case.client.get(control_url, params=target)).raise_for_status().json()["data"]
            assert recovered["advancement_paused"] and recovered["execution_id"] is None
            await _wait_until(lambda: bool(case.snapshot(session_node)["parent"]["background_results"]))
            pending_result, = case.snapshot(session_node)["parent"]["background_results"]
            assert pending_result[1] is None and pending_result[-2:] == (None, None)
            if original_result is not None:
                assert pending_result == original_result
            assert case.call_count(session_id, parent_thread) == 2
            resumed = (await case.client.post(control_url, params=target, json={
                "action": "resume", "expected_execution_id": None, "expected_pause_id": recovered["pause_id"],
            })).raise_for_status().json()["data"]
            assert not resumed["advancement_paused"]
        await _wait_until(lambda: case.snapshot(session_node)["parent"]["background_results"][0][-1] is not None)
        opened, = case.snapshot(session_node)["parent"]["background_results"]
        await _job(case, opened[-1])
        assert opened[:2] == (operation_id, "opened")
        if original_result is not None:
            assert (opened[0], *opened[2:5]) == (original_result[0], *original_result[2:5])
        assert _wire_text(case.request(follow_up)["messages"]).count("queued-child-result-recovered") == 1
        await case.restart(hard=False)
        after = case.snapshot(session_node)
        assert after["parent"]["background_results"] == [opened]
        assert len(after["parent"]["executions"]) == 2
        assert case.call_count(session_id, parent_thread) == 3
        assert after["child"] == before["child"]
        case.write_actual("committed-delegated-result-recovery", {"before": before, "after": after})
    finally:
        case.control.release(child_call, "model.response_ready")
        release_result()


@pytest.mark.asyncio
async def test_h6_backend_hard_restart_keeps_child_and_runtime_report_identity(
    restart_source_case: RestartRuntimeSourceCase,
) -> None:
    case = restart_source_case
    session_id = await create_session(case.client, "H6 同会话 child 服务重启")
    main = await case.client.get(f"/api/v1/sessions/{session_id}/main-thread")
    assert main.status_code == 200, main.text
    main_thread_id = main.json()["data"]["thread_id"]
    case.control.arm_match("h6-child", "thread.initial.admitted_before_bound", {"session_id": session_id})
    _, _, report_call = await case.plan(session_id, [
        _tool_reply("task", {"description": "h6-private-seed，返回 h6-child-result。"}, "call_h6_delegate"),
        {"content": "h6-parent-dispatched"}, {"content": "h6-parent-ack"},
    ])
    case.control.arm(report_call, "model.response_ready")
    response = await case.client.post(f"/api/v1/sessions/{session_id}/messages", json=with_message_run_operation_id({
        "message": {"content": "请委派子线程执行 H6 任务。"},
        "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert response.status_code == 200, response.text
    assert response.headers["X-Request-ID"] == response.json()["request_id"]
    child = await asyncio.to_thread(case.control.acknowledged_match, "h6-child")
    try:
        assert child["details"]["thread_id"] != main_thread_id
        child_call, = await case.plan(session_id, [{"content": "h6-child-result"}], thread_id=child["details"]["thread_id"])
        case.control.arm(child_call, "model.response_ready")
    finally:
        control_request(json.loads(case.control.environment["BACKYARD_E2E_TEST_CONTROL"]), {
            "action": "release_match", "barrier_id": "h6-child",
        })
    try:
        await _job(case, response.json()["data"]["job_id"])
    finally:
        case.control.release(child_call, "model.response_ready")
    await asyncio.to_thread(case.control.acknowledged, report_call, "model.response_ready", 45)
    assert "<generated_session_result" in _wire_text(case.request(report_call)["messages"])
    gateway_id = load_or_create_gateway_id(case.workspace.parent / "backyard-home/state/gateway/identity.json")
    catalog = await case.client.get("/api/v1/session-catalog/export", headers={"X-Backyard-Gateway-Id": gateway_id})
    assert catalog.status_code == 200, catalog.text
    node = next(node for node in catalog.json()["data"]["items"] if node["node_id"] == session_id)
    assert "storage_relative_path" not in node
    session_dir = get_session_path_resolver(case.workspace / ".bkyd/sessions").resolve_session_node(session_id)
    report_execution_id = case.snapshot(session_dir)["parent"]["executions"][-1][0]
    # Provider 和 Backend 独立消费 start。等原调用登记落盘，再比较重启前后的记录。
    await _wait_until(lambda: any(
        model[2] == report_execution_id for model in case.snapshot(session_dir)["parent"]["models"]
    ))
    before = case.snapshot(session_dir)
    assert before["intent"]["state"] == "bound"
    assert "h6-private-seed" in before["frozen_seed"]
    child_turn_id = f"turn-{before['intent']['execution_binding_id']}"
    assert before["child"]["turns"] == [(child_turn_id, "completed")]
    assert before["child"]["executions"] == [(
        before["intent"]["execution_binding_id"], "turn", child_turn_id, "completed", before["intent"]["job_id"],
    )]
    initial_turn, report_turn = before["parent"]["turns"]
    assert initial_turn[1] == "completed"
    assert len(before["parent"]["task_inputs"]) == len(before["parent"]["background_results"]) == 1
    frozen_result, = before["parent"]["background_results"]
    assert frozen_result[1] == "opened"
    assert frozen_result[-2:] == (report_execution_id, before["parent"]["executions"][-1][4])
    assert before["parent"]["executions"][-1][1:4] == ("turn", report_turn[0], "unknown")
    # Provider 已实际开始，assembly 已封存，尚无模型响应结果。
    assert before["parent"]["assemblies"][-1][1:] == ("sealed", None)
    assert all(model[1] == "unknown" for model in before["parent"]["models"]
               if model[2] == before["parent"]["executions"][-1][0])
    case.write_actual("h6-before-kill", before)

    for hard in (True, False):
        await case.restart(hard=hard, while_stopped=(
            lambda: case.control.release(report_call, "model.response_ready")
        ) if hard else None)
        await _wait_until(lambda: case.snapshot(session_dir)["parent"]["executions"][-1][3] == "execution_lost")
        after = case.snapshot(session_dir)
        case.write_actual(f"h6-after-{'hard' if hard else 'second'}-restart", after)
        assert after["intent"] == before["intent"] and after["frozen_seed"] == before["frozen_seed"]
        assert after["child"] == before["child"]
        # 丢失的是已启动的 Execution，Turn 保持可供原恢复入口读取的 unknown 状态。
        assert after["parent"]["turns"] == [initial_turn, (report_turn[0], "unknown")]
        assert after["parent"]["task_inputs"] == before["parent"]["task_inputs"]
        expected_executions = [*before["parent"]["executions"]]
        expected_executions[-1] = (*expected_executions[-1][:3], "execution_lost", expected_executions[-1][4])
        assert after["parent"]["executions"] == expected_executions
        # Queue 保留原开轮身份，执行是否丢失由上方的终态记录裁决。
        assert after["parent"]["background_results"] == [frozen_result]
        assert all(assembly[1] == "terminal" for assembly in after["parent"]["assemblies"])
        assert after["parent"]["assemblies"][-1][2] == "execution_lost"
        assert after["parent"]["models"] == before["parent"]["models"]
        assert sum("<generated_session_result" in _wire_text(wire["messages"]) for wire in case.requests()) == 1


@pytest.mark.parametrize("source_case", [{"workspace_template": "model_tool_test_workspace"}], indirect=True)
@pytest.mark.asyncio
async def test_replay_and_manual_compaction_http_keep_catalog_main_owner(
    source_case: RuntimeSourceCase,
) -> None:
    case = source_case

    session_id = await create_session(case.client, "Replay 与手动压缩归属")
    await case.plan(session_id, [{"content": "真实 owner 回答：" + prompt} for prompt in (
        "replay-first-private", "replay-second-private", "replay-edited-private", "replay-edited-private",
    )])
    first = await _send(case, session_id, "replay-first-private")
    await _job(case, first["job_id"])
    second = await _send(case, session_id, "replay-second-private")
    await _job(case, second["job_id"])
    registry = case.container.workspace_file_resource_registry
    agents_snapshot = registry.snapshot(workspace_agent_spec_display_uri(
        load_or_create_workspace_id(registry.workspace_root),
    ))
    assert agents_snapshot.available and agents_snapshot.revision
    assert agents_snapshot.content == (registry.workspace_root / "AGENTS.md").read_text()
    case.write_actual("replay-published-agents-source", {
        "uri": agents_snapshot.uri, "available": agents_snapshot.available,
        "revision": agents_snapshot.revision,
        "fixture": "model_tool_test_workspace", "workspace_root": str(registry.workspace_root),
    })
    saver = case.container.checkpointer
    owner = saver.forks.source.resolve_main_thread_owner(session_id)
    assert owner.thread_id != session_id
    with session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id):
        head = await saver.aget_tuple(build_checkpoint_config(owner.thread_id))
        assert head is not None
        # 历史检查点与执行 head 的投影不同；回退前后均固定同一 checkpoint。
        original = await saver.aget_tuple(head.config)
        assert original is not None
        original_messages = await acheckpoint_messages(saver, original)

    edited = await case.client.post(
        f"/api/v1/sessions/{session_id}/messages/{first['message_id']}/replay",
        headers={"X-Request-ID": "req-replay-catalog-owner"},
        json={"action": "edit_and_continue", "content": "replay-edited-private", "acknowledge_context_only": True},
    )
    assert edited.status_code == 200, edited.text
    assert edited.headers["X-Request-ID"] == edited.json()["request_id"] == "req-replay-catalog-owner"
    accepted = edited.json()["data"]
    assert accepted["thread_id"] == owner.thread_id
    await _job(case, accepted["job_id"])
    (turn_id,) = case.sql(session_id, owner.thread_id,
        "SELECT turn_id FROM turn_acceptances WHERE accepted_ingress_id=?", (accepted["message_id"],))[0]

    regenerated = await case.client.post(
        f"/api/v1/sessions/{session_id}/turns/{turn_id}/replay",
        json={"action": "regenerate", "acknowledge_context_only": True},
    )
    assert regenerated.status_code == 200, regenerated.text
    replayed = regenerated.json()["data"]
    assert replayed["thread_id"] == owner.thread_id
    assert replayed["message_id"] != accepted["message_id"]
    await _job(case, replayed["job_id"])
    with session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id):
        latest = await saver.aget_tuple(build_checkpoint_config(owner.thread_id))
        frozen = await saver.aget_tuple(original.config)
        assert latest is not None and frozen is not None
        messages = await acheckpoint_messages(saver, latest)
        assert await acheckpoint_messages(saver, frozen) == original_messages
    assert [message.content for message in messages if message.type == "human"] == ["replay-edited-private"]
    assemblies = [saver.get_context_assembly(session_id, owner.thread_id, assembly_id=row[0])
                  for row in case.sql(session_id, owner.thread_id,
                      "SELECT assembly_id FROM context_assemblies ORDER BY created_at,assembly_id")]
    assert [snapshot.seal_binding.prefix.state.epoch.ordinal for snapshot in assemblies] == [1, 1, 2, 3]
    guidance_revision = None
    for ordinal, snapshot in enumerate(assemblies):
        guidance = [ref for frame in snapshot.seal_binding.prefix.state.frames for ref in frame.item_refs
                    if ref.source_identity == MCP_GUIDANCE_SOURCE_ID]
        assert len(guidance) == 1
        if ordinal == 0:
            guidance_revision = guidance[0].source_revision
        assert guidance[0].source_revision == guidance_revision
        applied = [source for source in snapshot.seal_binding.source_revisions
                   if source.source_id == MCP_GUIDANCE_SOURCE_ID]
        assert guidance[0].source_tracking_at_seal == "tracked"
        if ordinal == 0:
            assert len(applied) == 1
        elif ordinal == 1:
            assert applied == []
    assert case.sql(session_id, owner.thread_id,
        "SELECT tracking_status,latest_visible_committed_revision FROM context_source_control_states WHERE source_id=?",
        (MCP_GUIDANCE_SOURCE_ID,)) == [("tracked", guidance_revision)]
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        for snapshot in assemblies:
            restored = cold.get_context_assembly(session_id, owner.thread_id, assembly_id=snapshot.assembly_id)
            assert canonical_json_bytes(restored.to_dict()) == canonical_json_bytes(snapshot.to_dict())

    # 回退后只剩一轮；追加完整问答，使最新输入之前存在可摘要的闭合历史。
    await case.plan(session_id, [{"content": "摘要前的最新回答"}, {"content": "已回退并重新生成。"}])
    tail = await _send(case, session_id, "摘要前的最新输入")
    await _job(case, tail["job_id"])
    with session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id):
        latest = await saver.aget_tuple(build_checkpoint_config(owner.thread_id))
        assert latest is not None
        messages = await acheckpoint_messages(saver, latest)
    before_execution_count = case.sql(session_id, owner.thread_id, "SELECT COUNT(*) FROM executions")[0][0]

    compact = await case.client.post(f"/api/v1/sessions/{session_id}/compact")
    assert compact.status_code == 200, compact.text
    assert compact.json()["data"]["status"] == "scheduled", compact.text
    with session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id):
        scheduled = await saver.aget_tuple(build_checkpoint_config(owner.thread_id))
        assert scheduled is not None
        assert await acheckpoint_messages(saver, scheduled) == messages
    assert scheduled.config == latest.config
    assert case.sql(
        session_id, owner.thread_id,
        "SELECT task_id,apply_on_next_request FROM context_compaction_candidates",
    ) == [(compact.json()["data"]["task_id"], 1)]
    assert case.sql(session_id, owner.thread_id, "SELECT COUNT(*) FROM executions")[0][0] == before_execution_count
    assert case.sql(session_id, owner.thread_id,
        "SELECT DISTINCT session_id,thread_id FROM executions") == [(session_id, owner.thread_id)]
    case.write_actual("replay-and-compaction-main-owner", {
        "session_id": session_id, "thread_id": owner.thread_id,
        "edited": accepted, "regenerated": replayed, "compact": compact.json(),
        "execution_count": before_execution_count, "original_checkpoint_id": original.checkpoint["id"],
        "scheduled_checkpoint_id": scheduled.checkpoint["id"],
        "sealed_assemblies": [{
            "assembly_id": snapshot.assembly_id,
            "epoch": snapshot.seal_binding.prefix.state.epoch.ordinal,
            "source_revisions": [source.source_id for source in snapshot.seal_binding.source_revisions],
        } for snapshot in assemblies],
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"terminal": True, "browser": True, "managed_gateway": True}], indirect=True)
@pytest.mark.parametrize("program", [False, True], ids=["ordinary", "program"])
async def test_tool_resource_roundtrip_with_dynamic_addresses(source_case: RuntimeSourceCase, program: bool) -> None:
    case = source_case
    sid = await create_session(case.client, "终端续读与多页交接")
    thread = await case.container.session_service.resolve_main_thread(sid)
    await case.container.terminal_completion_notification_service.shutdown()
    message = "启动等待输入的终端，写入 HELLO 并核实回复。打开两个标签页，读第二个页面。"
    launch = {"cmd": "read value; printf 'SEEN_%s\\n' \"$value\"", "tty": True, "yield_time_ms": 250}
    first_page = {"url": "data:text/html,<title>FIRST</title>first"}
    second_page = {"type": "new_tab", "url": "data:text/html,<title>SECOND</title>second-marker"}
    keys = ["openBrowserPage", "navigatePage", "readPage"]
    search = _tool_reply("search_tools", {"tool_ids": keys}, "discover")
    answer = {"content": "终端回复 SEEN_HELLO，第二页包含 second-marker。"}
    start = time.perf_counter()
    if program:
        code = f'''async def ext(name, args):
    r = await call("invoke_extension_tool", {{"tool_name": name, "arguments": args}})
    return r["result"]
shell = (await call("exec_command", {launch!r}))["result"]
reply = (await call("write_stdin", {{"uri": shell["uri"], "chars": "HELLO\\r", "yield_time_ms": 1000}}))["result"]
page = await ext("openBrowserPage", {first_page!r})
second = await ext("navigatePage", {{"uri": page["browser"]["uri"], **{second_page!r}}})
read = await ext("readPage", {{"uri": second["uri"]}})
{{"output": reply["output"], "summary": read["summary"]}}'''
        calls = await case.plan(sid, [search, _tool_reply("run_code", {"code": code}, "program"), answer])
        accepted = await _send(case, sid, message)
    else:
        calls = list(await case.plan(sid, [search, _tool_reply("exec_command", launch, "shell")]))
        previous = None
        for step in ("shell", "open", "navigate"):
            operation = f"{calls[-1]}:tool-call:{step}"
            barrier = operation, "test.tool_result.accepted"
            case.control.arm(*barrier)
            try:
                if previous is None:
                    accepted = await _send(case, sid, message)
                else:
                    case.control.release(*previous)
                await asyncio.to_thread(case.control.acknowledged, *barrier, 35)
                receipt = case.tool_result(operation)
                if step == "shell":
                    batch = [_tool_reply("write_stdin", {"uri": receipt["uri"], "chars": "HELLO\r", "yield_time_ms": 1000}, "write"),
                             _team_tool_reply("openBrowserPage", first_page, "open")]
                elif step == "open":
                    batch = [_team_tool_reply("navigatePage", {"uri": receipt["browser"]["uri"], **second_page}, "navigate")]
                else:
                    batch = [_team_tool_reply("readPage", {"uri": receipt["uri"]}, "read"), answer]
                calls.extend(await case.plan(sid, batch))
            except BaseException:
                case.control.release(*barrier)
                raise
            previous = barrier
        assert previous is not None
        case.control.release(*previous)
    await _composer_job(case, accepted)
    elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
    requests = [case.request(call) for call in calls]
    outputs = [item for item in requests[-1]["messages"] if item["role"] == "tool"]
    case.write_actual("resource-roundtrip", {
        "program": program, "elapsed_ms": elapsed_ms, "model_calls": calls, "requests": requests,
        "receipt_ids": [event["operation_id"] for event in case.control.events if event["phase"] == "test.tool_result.accepted"],
    })
    assert len(requests) == case.call_count(sid, thread) == (3 if program else 7)
    assert len(outputs) == (2 if program else 6)
    assert all(key in _wire_text(outputs[0]) for key in keys)
    assert "SEEN_HELLO" in _wire_text(outputs) and "second-marker" in _wire_text(outputs[-1]), outputs[-1]
    browsers = await case.container.browser_resource_owner.list_resources()
    assert len(browsers) == 1 and len(browsers[0]["pages"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"browser": True, "managed_gateway": True}], indirect=True)
async def test_agent_lists_current_browser_website_through_documented_tool(source_case: RuntimeSourceCase) -> None:
    case = source_case
    sid = await create_session(case.client, "识别当前浏览器网站")
    first = await case.plan(sid, [
        _tool_reply("search_tools", {"tool_ids": ["openBrowserPage"]}, "discover-open"),
        _team_tool_reply("openBrowserPage", {
            "url": "data:text/html,<title>BACKYARD_BROWSER_DISCOVERY_E2E</title><main>browser-discovery.example</main>",
        }, "open"),
        {"content": "已打开。"},
    ])
    await _composer_job(case, await _send(case, sid, "打开演示页面。"))
    opened = case.tool_result(f"{first[1]}:tool-call:open")
    second = await case.plan(sid, [
        _tool_reply("search_tools", {"tool_ids": ["listBrowserPage"]}, "discover-list"),
        _team_tool_reply("listBrowserPage", {}, "list"),
        {"content": "BACKYARD_BROWSER_DISCOVERY_E2E"},
    ])
    await _composer_job(case, await _send(case, sid, "你看看当前后台连接的浏览器网站是什么。"))
    listed = case.tool_result(f"{second[1]}:tool-call:list")
    item, = listed["browsers"]
    assert item["uri"] == opened["browser"]["uri"] and item["tabs"][0]["uri"] == opened["uri"]
    messages = case.request(second[-1])["messages"]
    receipt = [entry for entry in messages if entry["role"] == "tool"][-1]
    assert "BACKYARD_BROWSER_DISCOVERY_E2E" in _wire_text(receipt) and opened["uri"] in _wire_text(receipt)
    assert "browser-manager/browsers.json" not in _wire_text(receipt)
