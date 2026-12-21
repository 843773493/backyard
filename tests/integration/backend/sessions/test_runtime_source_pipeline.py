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
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import commentjson
import httpx
import pytest
import uvicorn
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)
from fastapi import FastAPI
from langchain_core.messages import AIMessage, ToolMessage

from app import main
from app.abstractions.job_executor import JobRuntimeStateProtocol
from app.abstractions.state_conflict import ClientStateConflictError
from app.abstractions.terminal.resources import TerminalCompletionSuperseded
from app.agents import middleware_assembly
from app.agents.graph_binding import compute_capability_profile_hash
from app.container import AppContainer
from app.core import identifier, phase_observer
from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import execution_admission_scope
from app.core.execution_identity import (
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.core.gateway_credentials import get_gateway_local_token
from app.core.path_utils import (
    get_backyard_home,
    get_session_path_resolver,
    workspace_context,
)
from app.core.resource_uri import thread_resource_uri
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import SessionControlStore
from app.core.session_subtree_delete import session_delete_isolation_directory
from app.core.session_thread_context import session_thread_owner_scope
from app.core.text_diff import apply_source_unified_diff
from app.core.trace_middleware import TraceMiddleware
from app.core.workspace_identity import load_or_create_workspace_id
from app.domain.agent_memory import MemorySource
from app.domain.itemized.epoch.source_protocol import (
    SourceVersionRef,
    parse_source_blocks,
)
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.hashing import (
    canonical_json_bytes,
    sha256_jcs,
)
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.runtime_wakeup import RuntimeExecutionWakeup
from app.domain.session_catalog import SharedForkSegment
from app.gateway.credentials import load_or_create_gateway_id
from app.gateway.plugins.workspaces import WorkspacePluginBindings
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from app.gateway.routes.secrets import router as gateway_secrets_router
from app.gateway.routes.skill_sources import router as gateway_skill_sources_router
from app.gateway.runtime.external_http import GatewayExternalHTTPTransport
from app.gateway.runtime.skill_sources import GatewaySkillSourceOwner
from app.gateway.secrets.vault import SecretVault
from app.prompting import PromptSection, internal_message_factory
from app.protocol.gateway_http import GATEWAY_ID_HEADER
from app.runtime.model_stream import configure_model_stream_from_environment
from app.schemas.internal_v2.communication import CommunicationAcceptanceRequest
from app.services.business.communication.admission import (
    CollaborationDelivery,
    CommunicationPayload,
    DirectedDelivery,
)
from app.services.business.runtime_reminder import (
    submit_execution_interruption_reminder,
    submit_runtime_reminder,
)
from app.services.infrastructure.agent_memory.store import (
    AgentMemoryStore,
)
from app.services.infrastructure.mcp.extension_catalog import (
    MCP_GUIDANCE_SOURCE_ID,
)
from app.services.infrastructure.resource_platform.derivation.types import (
    ResourceSnapshot,
)
from app.services.infrastructure.resource_platform.registry.semantic_registry import (
    ResourceRegistry,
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
from app.services.orchestration.execution_step import runner
from app.services.orchestration.initial_execution_binding_worker import (
    InitialExecutionBindingWorker,
)
from app.services.orchestration.resource_activation import (
    ResourceActivationContribution,
)
from app.testing.model_stream import (
    build_cassette,
    chat_completion_frames,
    responses_frames,
)
from plugins.team import fanout_service
from plugins.team.rules import communication_scope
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
    ) -> list[str]:
        if thread_id is None:
            main_thread = await self.client.get(f"/api/v1/sessions/{session_id}/main-thread")
            assert main_thread.status_code == 200, main_thread.text
            thread_id = main_thread.json()["data"]["thread_id"]
        config = commentjson.loads((self.workspace / ".bkyd/workspace.jsonc").read_text(encoding="utf-8"))
        primary = config["profiles"]["provider.primary"]["settings"]["model_options"]
        planned = [(primary, status, response) for response in responses]
        if first_attempt_failure is not None:
            backup = config["profiles"]["provider.backup_1"]["settings"]["model_options"]
            planned = [(primary, first_attempt_failure, {"content": ""}), *((backup, status, value) for value in responses)]
        interactions = []
        for index, (options, attempt_status, response) in enumerate(planned, start=len(self.planned_calls)):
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
                frames = responses_frames(response_id=f"resp_runtime_{index}", model="e2e-stub-model",
                                          output=output, usage=usage)
            else:
                frames = chat_completion_frames(
                    response_id=f"chatcmpl-runtime-source-{index}", model="e2e-stub-model",
                    deltas=({"role": "assistant", **response},),
                    finish_reason="tool_calls" if "tool_calls" in response else "stop",
                    usage=usage,
                )
            cassette = build_cassette(asset_id="runtime-source-restart", model="e2e-stub-model",
                                      url=options["endpoint"] + suffix, status=attempt_status, protocol=protocol, frames=frames)
            interactions.append({**cassette.raw["interactions"][0], "protocol": protocol})
        calls = self.control.plan_model_calls(session_id, thread_id, interactions)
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
                  if event["phase"] == "test.tool_result.committed" and event["operation_id"] == call]
        assert event["details"]["item"]["payload"]["tool_call_id"] == call
        content = event["details"]["item"]["payload"]["content"]
        if isinstance(content, list):
            content = content[0]["text"]
        return json.loads(content)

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
    api.include_router(gateway_skill_sources_router)
    api.include_router(gateway_secrets_router)
    api.add_middleware(TraceMiddleware)
    api.state.gateway_id = gateway_id
    api.state.registry = registry
    api.state.skill_source_owner = owner
    api.state.secret_vault = SecretVault(gateway_root / "credentials" / "secrets")
    server = uvicorn.Server(uvicorn.Config(
        api, host="127.0.0.1", port=port, log_level="error", access_log=False,
        log_config=None, lifespan="off",
    ))
    server_task: asyncio.Task[None] | None = None
    async with AsyncExitStack() as components:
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
    if options.get("automatic_naming"):
        config_path = workspace / ".bkyd/workspace.jsonc"
        config = commentjson.loads(config_path.read_text(encoding="utf-8"))
        config["settings"]["workspace"]["llm"]["tasks"] = {"session_naming": {
            "mode": "automatic", "model_plan_id": "default",
        }}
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
    monkeypatch.setenv("BACKYARD_BACKEND_GENERATION", f"test_backend_{uuid4().hex}")
    monkeypatch.setenv("BACKYARD_RUNTIME_CONTROL_TOKEN", get_gateway_local_token())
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
        assert update.base_revision == original.revision
        assert update.replaces == (SourceVersionRef(original.source_identity, original.revision),)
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
@pytest.mark.parametrize("stage", ["reasoning", "text", "tool_arguments", "ready", "response", "finalizing", "provider_failure", "selection_omitted"])
async def test_execution_steer_replaces_only_unfinished_model_response(
    source_case: RuntimeSourceCase, stage: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """公开消息／steer 入口、真实 Graph 和既有 HTTP 回放共同证明原执行继续。"""
    case = source_case
    session_id = await create_session(case.client, "执行中补充")
    thread_id = await case.container.session_service.resolve_main_thread(session_id)
    partial = ({"reasoning_content": "旧思考"} if stage == "reasoning" else
               {"content": "旧正文"} if stage in {"text", "ready", "finalizing", "provider_failure", "selection_omitted"} else
               _tool_reply("read_file", {"path": "README.md"}, "unadmitted-read") if stage == "response" else
               {"tool_calls": [{"index": 0, "id": "unfinished-tool", "type": "function",
                                "function": {"name": "read_file", "arguments": '{"path":'}}]})
    planned = await case.plan(session_id, [partial] if stage == "provider_failure" else
                              [partial, {"content": "已采用补充要求"}])
    old_call = planned[0]
    next_call = planned[1] if stage != "provider_failure" else None
    boundary = "model.response_frame/1"
    if stage == "reasoning":
        from app.core.turn_execution_scope import AgentLoopControlCoordinator

        async def wait_without_consuming_controls(instance, stop_event):
            # 保持控制命令消费者不可用，验证模型不依赖它转发 steer 唤醒。
            await stop_event.wait()

        monkeypatch.setattr(AgentLoopControlCoordinator, "run", wait_without_consuming_controls)
        registry = case.container.agent_execution_service.execution_scope_registry
        lookup = registry.execution_scope
        missed = False

        def miss_scope_before_acceptance(*args):
            # 模拟接收跨过 scope 登记，但让真实模型流保持打开。
            nonlocal missed
            if not missed:
                missed = True
                return None
            return lookup(*args)

        monkeypatch.setattr(registry, "execution_scope", miss_scope_before_acceptance)
    if stage == "selection_omitted":
        from app.domain.itemized.identity.refs import selection_ref_identity
        from app.services.infrastructure.rollout_context.runtime.composer import (
            ContextPlanComposer,
        )

        assemble = ContextPlanComposer.assembly

        def omit_supplement(instance, *, plan, **kwargs):
            # 经原 composer 的真实 omission 路径模拟预算处理丢失候选，不能标为 applied 或循环准备。
            inputs = [ref for ref in plan.refs if ref.semantic_kind == "user_input"]
            kwargs["omitted_ref_identities"] = tuple(selection_ref_identity(ref) for ref in inputs[1:])
            return assemble(instance, plan=plan, **kwargs)

        monkeypatch.setattr(ContextPlanComposer, "assembly", omit_supplement)
    if stage in {"ready", "response"}:
        from app.agents.model_call_execution import ModelCallExecution

        entered, release = asyncio.Event(), asyncio.Event()
        method = "_aprepare" if stage == "ready" else "_ainvoke"
        original = getattr(ModelCallExecution, method)

        async def wait_after_original(instance, *args, **kwargs):
            result = await original(instance, *args, **kwargs)
            if not entered.is_set():
                entered.set()
                await asyncio.wait_for(release.wait(), 20)
            return result

        monkeypatch.setattr(ModelCallExecution, method, wait_after_original)
    elif stage == "finalizing":
        from threading import Event

        from app.services.orchestration.execution_step import runner

        entered, release = Event(), Event()
        finalize = runner.finalize_assistant_checkpoint

        def wait_before_finalization(**kwargs):
            if not entered.is_set():
                entered.set()
                assert release.wait(20), "等待补充输入后释放最终收尾"
            return finalize(**kwargs)

        monkeypatch.setattr(runner, "finalize_assistant_checkpoint", wait_before_finalization)
    else:
        case.control.arm(old_call, boundary)
    accepted = await _send(case, session_id, "保留原始要求")
    try:
        if stage in {"ready", "response"}:
            await asyncio.wait_for(entered.wait(), 20)
        elif stage == "finalizing":
            assert await asyncio.to_thread(entered.wait, 20)
        else:
            await asyncio.to_thread(case.control.acknowledged, old_call, boundary, 20)
        if stage == "provider_failure":
            next_call, = await case.plan(session_id, [{"content": "真实 HTTP 400 错误"}], status=400)
        response = await case.client.get("/api/v1/jobs/control", params={"session_id": session_id, "thread_id": thread_id})
        assert response.status_code == 200, response.text
        control = response.json()["data"]
        assert control["can_steer"]
        execution_id = control["execution_id"]
        path = f"/api/v1/sessions/{session_id}/threads/{thread_id}/executions/{execution_id}/steer"
        payload = {"operation_id": f"steer-{stage}", "message": {"content": "新增补充要求"}}
        result = await case.client.post(path, json=payload)
        assert result.status_code == 200, result.text
        receipt = result.json()["data"]
        assert receipt["turn_id"] == accepted["turn_id"] and receipt["job_id"] == accepted["job_id"]
        assert result.headers["X-Request-ID"] == result.json()["request_id"]
        queued = None
        if stage == "text":
            queued_response = await case.client.post(f"/api/v1/sessions/{session_id}/messages",
                json=with_message_run_operation_id({"message": {"content": "等待整个执行打断"},
                    "run": {"mode": "single_agent", "agent_id": "default", "queue_dispatch_policy": "after_execution_interrupt"}}))
            assert queued_response.status_code == 200, queued_response.text
            queued = queued_response.json()["data"]
        if stage in {"ready", "response", "finalizing"}:
            release.set()
        completed = await _job(case, accepted["job_id"], "failed" if stage in {"provider_failure", "selection_omitted"} else "completed")
        if queued is not None:
            waiting = await case.client.get(
                f"/api/v1/sessions/{session_id}/threads/{thread_id}/message-submissions/{queued['operation_id']}",
            )
            received = waiting.raise_for_status().json()["data"]["accepted"]
            assert received["message_id"] == queued["message_id"]
            assert (received["disposition"], received["job_id"]) == ("queued", None)
        if stage == "provider_failure":
            assert "400" in completed["error_message"]
        final = await case.client.get(f"{path}/{payload['operation_id']}")
        assert final.status_code == 200, final.text
        applied = final.json()["data"]
        if stage == "selection_omitted":
            assert applied["status"] == "not_applied" and applied["assembly_id"] is None
            assert "canonical frame source 未被选入" in completed["error_message"]
            assert not (case.model.artifacts / (next_call + ".json")).exists()
            return
        assert applied["status"] == "applied" and applied["model_call_id"] == next_call
        assert receipt["after_model_call_id"] == applied["after_model_call_id"] == (
            None if stage == "ready" else old_call
        )
        repeated = await case.client.post(path, json=payload)
        assert repeated.json()["data"] == applied
        wire = case.request(next_call)
        text = _wire_text(wire["messages"])
        assert "保留原始要求" in text and "新增补充要求" in text
        assert ("旧正文" in text) is (stage == "finalizing")
        assert "旧思考" not in text
        assert completed["thread_id"] == thread_id
        writer = await case.container.message_stream_store.open_existing(session_id=session_id,
            thread_id=thread_id, turn_id=accepted["turn_id"], turn_stream_id=None)
        stream_state = await case.container.message_stream_store.get_state(writer.turn_stream_id)
        assert stream_state["stream_status"] == ("failed" if stage == "provider_failure" else "completed")
        assert bool(stream_state.get("failure")) is (stage == "provider_failure")
        expected_calls = ([] if stage == "ready" else
            [(old_call, "accepted" if stage == "finalizing" else "interrupted")])
        assert [(item["model_call_id"], item["outcome"]) for item in stream_state["model_calls"]] == [
            *expected_calls, (next_call, "upstream_error" if stage == "provider_failure" else "accepted"),
        ]
        assert stream_state.get("tool_executions", []) == []
        if stage == "ready":
            assert not (case.model.artifacts / (old_call + ".json")).exists()
            assert case.sql(session_id, thread_id,
                "SELECT status,outcome FROM context_assemblies WHERE model_call_id=?", (old_call,)) == [
                ("terminal", "interrupted"),
            ]
        history = await case.client.post(f"/api/v1/sessions/{session_id}/threads/{thread_id}/history",
            json={"turn_ids": [accepted["turn_id"]], "include": ["user", "final_response"]})
        assert history.status_code == 200, history.text
        users = history.json()["data"]["items"][0]["user_messages"]
        assert [(item["content"], item.get("steer", {}).get("status") if item.get("steer") else None) for item in users] == [
            ("保留原始要求", None), ("新增补充要求", "applied"),
        ]
        assert users[1]["steer"]["item_id"] == receipt["item_id"]
        assert users[1]["steer"]["after_model_call_id"] == receipt["after_model_call_id"]
        assert users[1]["logical_item_ordinal"] > 0
        if stage == "text":
            saver = case.container.checkpointer
            with session_thread_owner_scope(MutationIntentOwner(session_id, thread_id), langgraph_thread_id=thread_id):
                config = build_checkpoint_config(thread_id)
                checkpoint = saver.get_tuple(config)
                saver.rewind(config, checkpoint_id=checkpoint.checkpoint["id"])
                with saver._context_reader.open_snapshot(session_id, thread_id, "") as snapshot:
                    selected = saver._storage.checkpoints.committed_context_items(snapshot, predecessor=None)
                assert old_call not in {item.projection_identity.model_call_id for item in selected}
        case.write_actual(f"execution-steer-{stage}", {"accepted": accepted, "receipt": receipt,
            "applied": applied, "job": completed, "history": history.json()})
    finally:
        if stage in {"ready", "response", "finalizing"}:
            release.set()
        else:
            case.control.release(old_call, boundary)


@pytest.mark.asyncio
@pytest.mark.parametrize("control_action", [None, "pause", "interrupt"])
async def test_execution_steer_waits_for_entire_tool_batch(source_case: RuntimeSourceCase, control_action: str | None) -> None:
    case = source_case
    session_id = await create_session(case.client, "整批工具后补充")
    thread_id = await case.container.session_service.resolve_main_thread(session_id)
    fast = _tool_reply("read_file", {"path": "README.md"}, "fast-read")
    slow = _tool_reply("read_file", {"path": "README.md"}, "slow-read")
    first, following = await case.plan(session_id, [
        {"tool_calls": [*fast["tool_calls"], *slow["tool_calls"]]}, {"content": "整批收尾完成"},
    ])
    fast_tool, slow_tool = first + ":tool-call:fast-read", first + ":tool-call:slow-read"
    case.control.arm(fast_tool, "test.tool_result.committed")
    case.control.arm(slow_tool, "canonical.tool_result.before_commit")
    if control_action == "pause":
        case.control.arm(following, "model.response_ready")
    accepted = await _send(case, session_id, "并发读取两次文件")
    try:
        await asyncio.to_thread(case.control.acknowledged, fast_tool, "test.tool_result.committed", 20)
        await asyncio.to_thread(case.control.acknowledged, slow_tool, "canonical.tool_result.before_commit", 20)
        case.control.release(fast_tool, "test.tool_result.committed")
        params = {"session_id": session_id, "thread_id": thread_id}
        response = await case.client.get("/api/v1/jobs/control", params=params)
        assert response.status_code == 200, response.text
        execution_id = response.json()["data"]["execution_id"]
        path = f"/api/v1/sessions/{session_id}/threads/{thread_id}/executions/{execution_id}/steer"
        payload = {"operation_id": "batch-steer", "message": {"content": "必须等完整工具批次"}}
        result = await case.client.post(path, json=payload)
        assert result.status_code == 200, result.text
        assert result.json()["data"]["status"] == "pending"
        stopping = None
        if control_action == "interrupt":
            # 停止会排空正在提交的工具；先观察真实取消状态，再释放本测试的提交屏障。
            stopping = asyncio.create_task(case.client.post("/api/v1/jobs/control", params=params,
                json={"action": control_action, "expected_execution_id": execution_id}))
            async with asyncio.timeout(20):
                while True:
                    job = await case.client.get(f"/api/v1/jobs/{accepted['job_id']}")
                    if job.json()["data"]["status"] in {"cancelling", "cancelled"}:
                        break
                    await asyncio.sleep(0.05)
            rejected = await case.client.post(path, json={**payload, "operation_id": "after-interrupt"})
            assert rejected.status_code == 409, rejected.text
        elif control_action == "pause":
            stopped = await case.client.post("/api/v1/jobs/control", params=params,
                json={"action": control_action, "expected_execution_id": execution_id})
            assert stopped.status_code == 200, stopped.text
        if control_action != "interrupt":
            pending = await case.client.get(path + "/batch-steer")
            assert pending.json()["data"]["status"] == ("pending" if control_action is None else "not_applied")
        assert not (case.model.artifacts / (following + ".json")).exists()
        case.control.release(slow_tool, "canonical.tool_result.before_commit")
        if stopping is not None:
            stopped = await asyncio.wait_for(stopping, 20)
            assert stopped.status_code == 200, stopped.text
        if control_action == "pause":
            async with asyncio.timeout(20):
                while True:
                    snapshot = (await case.client.get("/api/v1/jobs/control", params=params)).json()["data"]
                    if snapshot["state"] == "paused":
                        break
                    await asyncio.sleep(0.05)
            resumed = await case.client.post("/api/v1/jobs/control", params=params,
                json={"action": "resume", "expected_execution_id": execution_id})
            assert resumed.status_code == 200, resumed.text
            await asyncio.to_thread(case.control.acknowledged, following, "model.response_ready", 20)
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
        final = (await case.client.get(path + "/batch-steer")).json()["data"]
        assert final["status"] == ("applied" if control_action is None else "not_applied")
        if control_action != "interrupt":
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
            if control_action is None:
                steer_position, = steer_positions
                assert wire_protocol[-1][0] < steer_position
            else:
                assert steer_positions == []
                assert recovered_protocol == expected
        case.write_actual(f"execution-steer-batch-{control_action}", {"accepted": accepted, "receipt": final})
    finally:
        case.control.release(fast_tool, "test.tool_result.committed")
        case.control.release(slow_tool, "canonical.tool_result.before_commit")
        if control_action == "pause":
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


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True, "automatic_naming": True}], indirect=True)
async def test_automatic_name_and_suggestion_share_one_log_quota(source_case: RuntimeSourceCase) -> None:
    case = source_case
    created = (await case.client.post("/api/v1/sessions", json={})).raise_for_status().json()["data"]
    session, thread = created["session_id"], created["thread_id"]
    automatic, chat = await case.plan(session, [{"content": "安排版本检查"}, {"content": "已记录。"}])
    await _composer_job(case, await _send(case, session, "请记录版本检查安排。"))
    catalog = case.container.session_catalog_service
    await _wait_until(lambda: catalog.operations.node_revision(session) > 1)
    named = (await case.client.get(f"/api/v1/sessions/{session}")).raise_for_status().json()["data"]
    assert named["title"] == "安排版本检查"

    by_call = f"/api/v1/sessions/{session}/threads/{thread}/llm-request-logs/by-model-call"
    assert (await case.client.get(f"{by_call}/{automatic}")).status_code == 200
    suggestion, = await case.plan(session, [{"content": "版本检查记录"}])
    proposed = (await case.client.post(f"/api/v1/sessions/{session}/name-suggestion", json={
        "operation_id": f"op_{uuid4().hex}", "expected_revision": catalog.operations.node_revision(session),
    })).raise_for_status().json()["data"]
    assert proposed["title"] == "版本检查记录"
    assert (await case.client.get(f"{by_call}/{suggestion}")).status_code == 200
    assert (await case.client.get(f"{by_call}/{automatic}")).status_code == 404
    assert (await case.client.get(f"{by_call}/{chat}")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_bundled_memory_agent_uses_skill_and_confirms_manual_write(source_case: RuntimeSourceCase) -> None:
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
                   "delivery_mode": "context_only", "queue_dispatch_policy": "after_execution"},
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
    accepted = await case.client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": user}, "run": {"mode": "single_agent", "agent_id": "memory"},
    }))
    job_id = accepted.raise_for_status().json()["data"]["job_id"]
    approval_path = f"/api/v1/jobs/{job_id}/approvals"
    async with asyncio.timeout(35):
        while not (approvals := (await case.client.get(approval_path)).raise_for_status().json()["data"]):
            await asyncio.sleep(0.05)
    approval, = approvals
    action, = approval["actions"]
    with closing(AgentMemoryStore(get_backyard_home())) as store:
        assert not store.read_view(case.container.workspace_id).entries
        submitted = await case.client.post(approval_path, json={
            "command_id": "confirm-memory-write", "checkpoint_id": approval["checkpoint_id"],
            "responses": [{"approval_id": approval["approval_id"], "decisions": [
                {"tool_call_id": action["tool_call_id"], "type": "approve"},
            ]}],
        })
        assert submitted.raise_for_status().json()["data"]["status"] == "accepted"
        await _job(case, job_id)
        saved, = store.read_view(case.container.workspace_id).entries
        assert saved.text == body and not store.read_view("another-workspace").entries
    assert case.tool_result(skill + ":tool-call:memory-skill")["status"] == "loaded"
    assert case.tool_result(write + ":tool-call:memory-create") == {
        "status": "committed", "memory_id": saved.memory_id, "text": body,
    }
    listed, = case.tool_result(read + ":tool-call:memory-read")["entries"]
    assert listed["memory_id"] == saved.memory_id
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
    assert "提取结果保留在提取流程中" in _wire_text(case.request(final)["messages"])


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True, "fallback_protocol": "responses"}], indirect=True)
async def test_published_memory_is_removed_from_the_next_provider_prefix(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session = await create_session(case.client, "记忆来源撤回")
    thread = await case.container.session_service.resolve_main_thread(session)
    saver = case.container.checkpointer
    workspace = case.container.workspace_id

    async def dispatch(prompt: str, *, first_attempt_failure: int | None = None):
        call_ids = await case.plan(session, [{"content": "收到。"}], first_attempt_failure=first_attempt_failure)
        await _composer_job(case, await _send(case, session, prompt))
        assembly_id, = case.sql(session, thread,
            "SELECT assembly_id FROM model_calls WHERE model_call_id=?", (call_ids[0],))[0]
        snapshot = saver.get_context_assembly(session, thread, assembly_id=assembly_id)
        return snapshot, [case.request(call) for call in call_ids]

    with closing(AgentMemoryStore(get_backyard_home())) as store:
        saved = store.create("可撤回的记忆正文", workspace_id=None)
        retained = store.create("继续有效的工作区记忆", workspace_id=workspace)
        hidden = store.create("其它工作区的私有记忆", workspace_id="another-workspace")
        first, (request,) = await dispatch("第一轮，检查来源。")
        wire = request["messages"]
        sent = _wire_text(wire)
        assert saved.text in sent and retained.text in sent and hidden.text not in sent
        assert first.seal_binding.root is None or all(
            source.source_identity != "agent-memory" for source in first.seal_binding.root.sources
        )

        extra = store.create("随后增加的记忆", workspace_id=workspace)
        added, (next_request,) = await dispatch("第二轮，检查正常追加。")
        next_wire = next_request["messages"]
        initial = first.seal_binding.prefix.state
        assert added.seal_binding.prefix.state.epoch == initial.epoch
        assert next_wire[:len(wire)] == wire and extra.text in _wire_text(next_wire)

        store.edit(saved.memory_id, workspace_id=workspace, text=None)
        with pytest.raises(RuntimeError, match="memory-source-withdrawn"):
            saver.require_current_memory_dispatch(added)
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
        assert saved.text not in child_wire and hidden.text not in child_wire
        assert retained.text in child_wire and extra.text in child_wire

        tracker = case.container.thread_residency_tracker
        await tracker.close(session_id=session)
        assert tracker.snapshot(session, thread).residency == "cold"
        after, (latest, fallback) = await dispatch("第三轮，检查撤回后的来源。", first_attempt_failure=503)
        rebuilt = after.seal_binding.prefix.state
        assert rebuilt.epoch.reason.value == "memory_source_withdrawn"
        for remaining in (_wire_text(latest["messages"]), _wire_text(fallback["input"])):
            assert saved.text not in remaining and hidden.text not in remaining
            assert retained.text in remaining and extra.text in remaining
        cutoff = next(index for index, frame in enumerate(initial.frames)
                      if any(ref.source_identity == "agent-memory" for ref in frame.item_refs))
        assert tuple(f.frame_bytes() for f in rebuilt.frames[:cutoff]) == tuple(
            f.frame_bytes() for f in initial.frames[:cutoff]
        )
        assert canonical_json_bytes(saver.get_context_assembly(
            session, thread, assembly_id=first.assembly_id,
        ).to_dict()) == canonical_json_bytes(first.to_dict())


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_warm_model_requests_with_published_memory_view(source_case: RuntimeSourceCase, perf) -> None:
    case = source_case
    session = await create_session(case.client, "记忆视图交互预算")
    workspace = case.container.workspace_id
    memory = "已发布固定记忆"
    with closing(AgentMemoryStore(get_backyard_home())) as store:
        for index in range(32):
            store.create(f"{memory} {index:02d} " + "x" * 320, workspace_id=workspace)
        view = store.read_view(workspace)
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
    assert json.loads(repeat_return["content"]) == {"status": "unchanged", "revision": 1}

    with closing(AgentMemoryStore(get_backyard_home())) as store:
        previous = store.extraction_receipt(source)
        view = store.read_view(workspace_id)
        assert [entry.text for entry in view.entries] == [preference]
        assert not store.read_view("another-workspace").entries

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
        assert store.read_view(workspace_id) == view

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
        assert {entry.text for entry in store.read_view(workspace_id).entries} == {preference, child_preference}
        manual = store.create("独立用户记忆", workspace_id=workspace_id)

        stop = case.container.session_stop_service
        thread_drain = stop.drain_thread_for_deletion
        session_drain = stop.drain_for_deletion
        published_at_drain = {}

        async def observe_thread_drain(session_id, thread_id):
            published_at_drain[thread_id] = {entry.text for entry in store.read_view(workspace_id).entries}
            await thread_drain(session_id, thread_id)

        async def observe_session_drain(session_id):
            published_at_drain[session_id] = {entry.text for entry in store.read_view(workspace_id).entries}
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
        assert {entry.text for entry in store.read_view(workspace_id).entries} == {preference, manual.text}
        child_receipt = store.extraction_receipt(child_source)
        assert (child_receipt.revision, child_receipt.input_id) == (2, None)
        replay = await case.client.put(child_path + "/deletion", json=delete)
        assert replay.raise_for_status().json()["data"] == deleted_child
        assert store.extraction_receipt(child_source) == child_receipt

        deleted_session = await submit_navigation_operation(
            case.client, "delete_session", target_node_id=session, wait_for_settlement=True,
        )
        assert deleted_session["state"] == "committed" and deleted_session["settlement"] == "settled"
        assert store.read_view(workspace_id).entries == (manual,)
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

    with closing(AgentMemoryStore(get_backyard_home())) as observer:
        assert {entry.text for entry in observer.read_view(workspace).entries} == {retained, withdrawn}
        call, = await case.plan(session, [{"content": "继续处理替换后的输入。"}])
        replay = await case.client.post(
            f"/api/v1/sessions/{session}/messages/{accepted['message_id']}/replay",
            json={"action": "edit_and_continue", "content": "更新本轮输入", "acknowledge_context_only": True},
        )
        assert replay.status_code == 200, replay.text
        await _job(case, replay.json()["data"]["job_id"])
        wire = _wire_text(case.request(call)["messages"])
        assert {entry.text for entry in observer.read_view(workspace).entries} == {retained}
        assert retained in wire and withdrawn not in wire


async def _team_child(case: RuntimeSourceCase) -> tuple[dict[str, object], dict[str, object], RuntimeExecutionWakeup]:
    session_id = await create_session(case.client, "H1-team-core")
    case.control.arm_match("h1-child", "thread.runtime.acquired", {"session_id": session_id, "task_trigger": "seed"})
    discovery_call, create_call = await case.plan(session_id, [
        _tool_reply("search_tools", {"query": "创建团队", "limit": 1}, "call_h1_team_search"),
        _team_tool_reply("create_team", {"name": "H1 同会话团队"}, "call_h1_team"),
    ])
    team_call = create_call + ":tool-call:call_h1_team"
    case.control.arm(team_call, "test.tool_result.committed")
    accepted = await _send(case, session_id, "H1-team-core：创建团队并启动一个成员。")
    try:
        await asyncio.to_thread(case.control.acknowledged, team_call, "test.tool_result.committed")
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
        case.control.release(team_call, "test.tool_result.committed")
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
    review_revision = sha256_jcs(review_payload)
    withdrawn, = (
        block for block in next_blocks
        if block.source_identity == review_source_id and block.revision == sha256_jcs({"content": ""})
    )
    assert withdrawn.replaces == (SourceVersionRef(review_source_id, review_revision),)
    assert withdrawn.representation == "unified_diff"
    assert apply_source_unified_diff(review_body, withdrawn.body) == ""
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
        assembly_id, = case.sql(
            session, child, "SELECT assembly_id FROM model_calls WHERE model_call_id=?", (joined,),
        )[0]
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
        assert block.revision == sha256_jcs({"content": ""})
        assert block.replaces == (SourceVersionRef(source, adopted[source].revision),)
    wire = case.request(continued)["messages"]
    result_index, = (index for index, entry in enumerate(wire) if entry.get("tool_call_id") == "team-withdraw-read")
    assert all(any(block.revision in _wire_text(entry["content"]) for entry in wire[result_index + 1:])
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
        assert all(block.replaces == (SourceVersionRef(block.source_identity, withdrawals[block.source_identity].revision),)
                   for block in current)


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
    coordinator_phase = "test.tool_result.committed"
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
            (await case.client.post("/api/v1/jobs/control", params=params,
                json={"action": "pause", "expected_execution_id": None})).raise_for_status()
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
    assert reported["task"]["status"] == status
    dispatcher = case.container.runtime_source_dispatcher
    idempotency_key = f"team-update:{task_id}:{reported['board']['version']}"
    def result_receipt():
        return dispatcher.background_result_receipt(session_id, coordinator, idempotency_key=idempotency_key)

    if during_assignment:
        original = await _composer_job(case, coordinator_input)
        adopted = result_receipt()
        assert adopted is not None and adopted.disposition == "applied"
        assert case.sql(session_id, coordinator, "SELECT COUNT(*) FROM turn_records") == [(2,)]
    if rejoin_before_claim:
        queued = result_receipt()
        assert queued is not None and queued.disposition == "queued" and queued.job_id is None
        team = case.container.team_service
        for join in (False, True):
            await team.change_membership(session_id=session_id, team_id=team_id, child_thread_id=child, join=join)
        (await case.client.post("/api/v1/jobs/control", params=params,
            json={"action": "resume", "expected_execution_id": None})).raise_for_status()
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
    assert task_id in notification and str(reported["board"]["version"]) in notification
    assert "minimum_board_version" in notification and summary not in notification
    body, = [body for body in bodies if summary in body]
    assert "<context_sources" in body and task_id in body and body.count(summary) == 1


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
    await _wait_until(lambda: any(event["operation_id"] == child_action and event["phase"] == "test.tool_result.committed"
                                  for event in case.control.events))
    child_receipt = case.tool_result(child_action)
    with case.container.thread_initial_execution_service._factory.for_owner_session(session) as owner:
        control = owner.control_store
        child_inbox = control.get_communication_inbox(parent_receipt["communication_id"])
        await _wait_until(lambda: control.get_communication_inbox(child_receipt["communication_id"]).state == "execution_bound")
        parent_inbox = control.get_communication_inbox(child_receipt["communication_id"])
        assert (child_inbox.source_thread_id, child_inbox.target_thread_id) == (main, child)
        assert (parent_inbox.source_thread_id, parent_inbox.target_thread_id) == (child, main)
        assert not control.list_pending_communication_outboxes()
    await _job(case, parent_inbox.job_id)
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
                 if event["phase"] == "test.tool_result.committed"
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
        steer_path = f"{thread_path}/executions/{execution_id}/steer"
        steer = {"operation_id": "user-member-steer", "message": {"content": "暂停前的补充"}}
        pending = (await case.client.post(steer_path, json=steer)).raise_for_status().json()["data"]
        assert pending["status"] == "pending"
        conflict = await case.client.post(steer_path, json={**steer, "message": {"content": "同身份不能改写正文"}})
        assert conflict.status_code == 409, conflict.text
        (await case.client.post("/api/v1/jobs/control", params=params,
                               json={"action": "pause", "expected_execution_id": execution_id})).raise_for_status()
        rejected = await case.client.post(steer_path, json={**steer, "operation_id": "new-after-pause"})
        assert rejected.status_code == 409, rejected.text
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
        receipt_url = f"{steer_path}/{steer['operation_id']}"
        settled = (await case.client.get(receipt_url)).raise_for_status().json()["data"]
        assert settled["status"] == "not_applied" and settled["execution_id"] == execution_id
        (await case.client.post("/api/v1/jobs/control", params=params,
                               json={"action": "resume", "expected_execution_id": execution_id})).raise_for_status()
        await _composer_job(case, running.json()["data"])
        await _composer_job(case, queued)
        assert text not in _wire_text(case.request(resumed_call)["messages"])
        adopted = case.request(queued_call)["messages"][-1]
        assert adopted == {"role": "user", "content": text}, adopted
        assert (await case.client.get(receipt_url)).raise_for_status().json()["data"] == settled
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
    submit = dispatcher.submit
    binding_started, continue_binding = asyncio.Event(), asyncio.Event()

    async def wait_before_submit(*args, **kwargs):
        if kwargs.get("task_trigger") == "communication":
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
        patch.setattr(dispatcher, "submit", wait_before_submit)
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
    assert dispatcher.submitted(session, child, idempotency_key=cancelled.admission_id) is None

    call, = await case.plan(session, [{"content": "已收到新登记下的消息"}], thread_id=child)
    new_id = await send_from_model(new_content, "send-current-membership")
    with factory.for_owner_session(session) as owner:
        control = owner.control_store
        await _wait_until(lambda: control.get_communication_inbox(new_id).state == "execution_bound")
        bound = control.get_communication_inbox(new_id)
    await _job(case, bound.job_id)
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
                                   json={"action": "pause", "expected_execution_id": None})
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
                            json={"action": "resume", "expected_execution_id": None})).raise_for_status()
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
async def test_team_controls_share_steer_and_check_membership_at_interrupt_commit(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    assert case.gateway_id is not None
    case.client.headers["X-Backyard-Gateway-Id"] = case.gateway_id
    parent, member, intent = await _team_child(case)
    session, main_thread, child = intent.session_id, parent["thread_id"], member["thread_id"]
    with case.container.thread_initial_execution_service._factory.for_owner_session(session) as owner:
        ((team_id, _),) = owner.control_store.collaboration_boards()

    original_read_wakeups = SessionControlStore.collaboration_pending_wakeups

    def read_authorized_wakeups(store, team, thread, *, limit, connection=None):
        # 成员被重新登记时，待派发摘要不能借另一份快照绕过原活动读取资格。
        assert connection is store.connection and connection.in_transaction
        return original_read_wakeups(store, team, thread, limit=limit, connection=connection)

    monkeypatch.setattr(SessionControlStore, "collaboration_pending_wakeups", read_authorized_wakeups)

    child_call, = await case.plan(session, [
        _tool_reply("read_file", {"path": "README.md"}, "assigned-read"),
    ], thread_id=child)
    held_tool = child_call + ":tool-call:assigned-read"
    tool_phase = "canonical.tool_result.before_commit"
    model_phase = "model.response_ready"
    case.control.arm(held_tool, tool_phase)
    final_child_call = None
    release_interrupt = asyncio.Event()
    interrupt_reached = asyncio.get_running_loop().create_future()
    communication = case.container.session_communication_service
    interrupt = communication._interrupt
    original_interrupt = interrupt.interrupt

    async def wait_before_interrupt(*args, **kwargs):
        if kwargs.get("collaboration_source") is not None:
            interrupt_reached.set_result(kwargs["collaboration_source"]["communication_id"])
            await release_interrupt.wait()
        return await original_interrupt(*args, **kwargs)

    monkeypatch.setattr(interrupt, "interrupt", wait_before_interrupt)
    assign_call, _ = await case.plan(session, [
        _team_tool_reply("assign_team_task", {"team_id": team_id, "assignee_thread_id": child, "phase": "test",
                    "title": "团队控制验收", "description": "检查真实的任务绑定和控制资格"}, "assign-control"),
        {"content": "已分派"},
    ])
    try:
        assigned_job = await _send(case, session, "分派测试工作")
        await _composer_job(case, assigned_job)
        assigned = case.tool_result(assign_call + ":tool-call:assign-control")
        task_id = assigned["task"]["task_id"]
        child_job_id = assigned["dispatched_job_id"]
        await asyncio.to_thread(case.control.acknowledged, held_tool, tool_phase, 30)
        execution_id, = case.sql(session, child, "SELECT execution_id FROM executions WHERE job_id=?", (child_job_id,))[0]
        target = {"team_id": team_id, "task_id": task_id}
        inspect_call, steer_call, queue_call, _ = await case.plan(session, [
            _tool_reply("inspect_thread_activity", target, "inspect-assignment"),
            _tool_reply("send_message_to_thread", {"team_id": team_id, "target_thread_id": child, "delivery": "steer",
                        "content": "团队补充沿当前工具批次交付"}, "steer-assignment"),
            _tool_reply("send_message_to_thread", {"team_id": team_id, "target_thread_id": child, "delivery": "queue",
                        "content": "用于验证撤回资格的排队输入"}, "queue-team-message"),
            {"content": "已交付补充"},
        ])
        steering_job = await _send(case, session, "读取后向原团队执行补充")
        await _composer_job(case, steering_job)
        activity = case.tool_result(inspect_call + ":tool-call:inspect-assignment")
        steer = case.tool_result(steer_call + ":tool-call:steer-assignment")
        assert activity["can_steer"] and activity["execution"]["execution_id"] == execution_id
        assert activity["team_id"] == team_id and activity["task"]["thread_id"] == child
        assert activity["background_wakeups"]["team"] == []
        assert steer["delivery"] == "steer" and steer["targeted_execution_id"] == execution_id
        queued_id = case.tool_result(queue_call + ":tool-call:queue-team-message")["communication_id"]
        with case.container.thread_initial_execution_service._factory.for_owner_session(session) as owner:
            await _wait_until(lambda: owner.control_store.get_communication_inbox(queued_id).state == "execution_bound")
        final_child_call, = await case.plan(session, [{"content": "原任务正常结束"}], thread_id=child)
        case.control.arm(final_child_call, model_phase)
        case.control.release(held_tool, tool_phase)
        await asyncio.to_thread(case.control.acknowledged, final_child_call, model_phase, 25)
        wire = _wire_text(case.request(final_child_call)["messages"])
        assert "团队补充沿当前工具批次交付" in wire and "assigned-read" in wire

        # 当前工具不创建打断发送；直接冻结一条原受理记录验证其结算。
        gateway_token = set_current_gateway_id(case.gateway_id)
        try:
            sender = communication.source_address(session, main_thread)
            target_address = communication.source_address(session, child)
            with case.container.thread_initial_execution_service._factory.for_owner_session(session) as owner:
                scope = communication_scope(owner.control_store, sender, target_address, team_id)
            with workspace_context(case.container.workspace_id, case.workspace, session_catalog=case.container.session_catalog):
                historical = await communication._accept(CommunicationAcceptanceRequest(
                    communication_id=f"comm_{uuid4().hex}", source=sender, target=target_address,
                    payload=CommunicationPayload("已撤权，不可进入目标"), request_id=uuid4().hex,
                ), CollaborationDelivery(directed=DirectedDelivery("interrupt_then_send", execution_id, None), team=scope))
        finally:
            reset_current_gateway_id(gateway_token)
        settle_call, _ = await case.plan(session, [
            _team_tool_reply("update_team_task", {**target, "status": "failed",
                        "summary": "等待打断提交期间，协调者提前结清原任务"}, "settle-assignment"),
            {"content": "原团队任务已结算"},
        ])
        command = await _send(case, session, "受理后撤销原登记")
        communication_id = await asyncio.wait_for(interrupt_reached, 20)
        settlement = settle_call + ":tool-call:settle-assignment"
        # 只等撤权的提交事实；原打断仍被本用例挂起，不要求整轮先结束。
        await _wait_until(lambda: any(event["phase"] == "test.tool_result.committed"
                                     and event["operation_id"] == settlement for event in case.control.events))
        result = case.tool_result(settlement)
        assert result["task"]["status"] == "failed"
        withdraw_ready, release_withdraw = asyncio.Event(), asyncio.Event()
        original_withdraw = communication._withdraw_one

        async def wait_before_withdraw(*args, **kwargs):
            withdraw_ready.set()
            await release_withdraw.wait()
            return await original_withdraw(*args, **kwargs)

        monkeypatch.setattr(communication, "_withdraw_one", wait_before_withdraw)
        gateway_token = set_current_gateway_id(case.gateway_id)
        try:
            receipt = await communication.inspect_team(
                session_id=session, thread_id=main_thread, team_id=team_id, target_thread_id=None,
                task_id=None, communication_id=queued_id,
            )
            assert receipt["communication_id"] == queued_id and receipt["delivery"] == "queue"
            child_uri = thread_resource_uri(case.container.workspace_id, session, child, gateway_authority=case.gateway_id)
            activity = await communication.inspect_team(
                session_id=session, thread_id=main_thread, team_id=team_id, target_thread_id=None, target_thread_uri=child_uri,
                task_id=task_id, communication_id=None,
            )
            assert activity["task"]["status"] == "failed"
            assert activity["execution"]["execution_id"] == execution_id and activity["can_steer"]
            withdraw_args = {"session_id": session, "thread_id": main_thread, "communication_id": queued_id,
                             "team_id": team_id}
            pending_withdrawal = asyncio.create_task(communication.withdraw(**withdraw_args))
            try:
                await asyncio.wait_for(withdraw_ready.wait(), 15)
                for action in ("leave", "join"):
                    changed = await case.client.post(f"/api/v1/sessions/{session}/teams/{team_id}/members/{child}/{action}")
                    assert changed.status_code == 200, changed.text
            finally:
                release_withdraw.set()
            with pytest.raises(ClientStateConflictError, match="团队登记身份已改变"):
                await asyncio.wait_for(pending_withdrawal, 30)
            with case.container.thread_initial_execution_service._factory.for_owner_session(session) as owner:
                assert owner.control_store.get_communication_inbox(queued_id).terminal_outcome is None
            withdrawal = await communication.withdraw(**withdraw_args, target_thread_uri=child_uri)
            assert withdrawal["outcome"] == "withdrawn", withdrawal
        finally:
            reset_current_gateway_id(gateway_token)
        release_interrupt.set()
        with case.container.thread_initial_execution_service._factory.for_owner_session(session) as owner:
            store = owner.control_store
            await _wait_until(lambda: store.get_communication_inbox(communication_id).terminal_outcome is not None)
            settled = store.get_communication_inbox(communication_id)
            assert settled.terminal_outcome == "interrupt-target-expired"
        case.control.release(final_child_call, model_phase)
        await _composer_job(case, command)
        await _job(case, child_job_id)
        assert historical.communication_id == communication_id
        case.write_actual("team-exact-control", {"activity": activity, "steer": steer, "withdrawal": withdrawal,
                                                "interrupt": historical.model_dump(mode="json"),
                                                "outcome": settled.terminal_outcome})
    finally:
        release_interrupt.set()
        case.control.release(held_tool, tool_phase)
        if final_child_call is not None:
            case.control.release(final_child_call, model_phase)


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
        items,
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
    read = items.read_catalog_body

    def observe_read(*args, **kwargs):
        item = read(*args, **kwargs)
        if item.item_id == notice_id:
            reads.append(item.item_id)
        return item

    monkeypatch.setattr(items, "read_catalog_body", observe_read)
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
            await case.container.runtime_service.reconcile_stale_executions()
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
    await _wait_until(lambda: bool(case.sql(session_id, thread_id, "SELECT job_id FROM executions")))
    goal_job_id = case.sql(session_id, thread_id, "SELECT job_id FROM executions")[0][0]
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
    case.control.arm(terminal_tool, "test.tool_result.committed")
    terminal_accepted = await _send(case, session_id, "H2-terminal：执行后台命令并读取最终输出。")
    try:
        await asyncio.to_thread(case.control.acknowledged, terminal_tool, "test.tool_result.committed")
        terminal = case.tool_result(terminal_tool)
        await case.plan(session_id, [
            {"content": "H2-terminal-backgrounded"},
            _tool_reply("write_stdin", {"session_id": terminal["session_id"], "chars": "", "yield_time_ms": 1000}, "call_h2_stdin"),
            {"content": "H2-terminal-result-ack"},
        ])
    finally:
        case.control.release(terminal_tool, "test.tool_result.committed")
    terminal_job = await _job(case, terminal_accepted["job_id"])
    result_sql = "SELECT job_id,composer_message_id FROM execution_queue WHERE result_batch LIKE 'terminal:%' AND composer_result='opened'"
    await _wait_until(lambda: bool(case.sql(session_id, thread_id, result_sql)), seconds=45)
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
    assert origin["terminal_id"] == terminal["session_id"] and origin["terminal_completion_event_id"]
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
        (first + ":tool-call:task_parallel_0", "test.tool_result.committed")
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


@pytest.mark.asyncio
@pytest.mark.parametrize("source_case", [{"delegated_report": True}], indirect=True)
@pytest.mark.parametrize("retry_kind", ["empty", "custom", "delegated", "question"])
async def test_h3_four_retries_share_one_real_execution(source_case: RuntimeSourceCase, retry_kind: str) -> None:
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
                "SELECT assembly_id FROM model_calls WHERE model_call_id=?", (timeout_call,))[0]
            timeout_snapshot = saver.get_context_assembly(session_id, thread_id, assembly_id=assembly_id)
            frozen_request = canonical_json_bytes(timeout_snapshot.request_hash_preimage)
            frozen_seal = canonical_json_bytes(timeout_snapshot.to_dict()["seal_binding"])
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
            assert canonical_json_bytes(frozen.request_hash_preimage) == frozen_request
            assert canonical_json_bytes(frozen.to_dict()["seal_binding"]) == frozen_seal
    assert case.sql(session_id, thread_id, "SELECT COUNT(*) FROM item_catalog WHERE item_id=?", (notice.item_id,)) == [(1,)]
    assert saver.retire_settled_request_replays(session_id, thread_id, now=datetime.now(UTC)) == 3
    with pytest.raises(KeyError, match="context-request-expired"):
        saver.get_context_assembly(session_id, thread_id, assembly_id=assembly_id)
    assert saver.get_context_assembly(session_id, thread_id, assembly_id=continued_assembly_id) == continued_snapshot
    case.write_actual("e07-real-job-timeout", {"job": timed_out, "execution_id": admission.execution_id,
        "failure": failures[0], "notice": notice.to_dict(), "continued": continued,
        "prefix_bytes_hash": hashlib.sha256(prefix_bytes).hexdigest(),
        "sealed_bytes_hash": hashlib.sha256(sealed_bytes).hexdigest(),
        "timeout_request_hash": hashlib.sha256(frozen_request).hexdigest(), "provider_requests": 4})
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
async def test_parallel_shell_results_skip_completion_already_read_by_model(source_case: RuntimeSourceCase) -> None:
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
    first_result = (f"{dispatch}:tool-call:shell-0", "test.tool_result.committed")
    case.control.arm(*first_result)
    try:
        accepted = await _send(case, session_id, "并行启动三个后台命令")
        await asyncio.to_thread(case.control.acknowledged, *first_result, 45)
        observed_id = case.tool_result(first_result[0])["session_id"]
        read_call, final_call = await case.plan(session_id, [
            _tool_reply("write_stdin", {"session_id": observed_id, "chars": ""}, "read-one-completion"),
            {"content": "同轮处理另外两项后台结果。"},
        ])
        observed = (f"{read_call}:tool-call:read-one-completion", "test.tool_result.committed")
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
        case.control.release(*first_result)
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
        case.write_actual("parallel-shell-same-execution", {"observed": observed_id, "delivered": sorted(other_ids),
                          "model_call_id": final_call, "execution_id": execution[0]})
    finally:
        marker.touch()
        case.control.release(*first_result)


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
        holder_id="e05-cold-terminal", operation_id="e05-command") as operation:
        created = await operation.create_terminal(retention_scope="workspace", title="E05 精确 cold child")
        terminal_id = created["terminal_id"]
        await operation.write_terminal(terminal_id=terminal_id, source="agent", command="printf E05-final",
            data="printf '\\n__BACKYARD_CMD_START_e05__\\n'; printf 'E05-final\\n'; printf '\\n__BACKYARD_CMD_DONE_e05__:0\\n'\r")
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
        holder_id="e05-stale-notification", operation_id="e05-stale-notification") as operation:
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

    _read_call, final_call = await case.plan(session_id, [
        _tool_reply("write_stdin", {"session_id": terminal_id, "chars": "", "yield_time_ms": 1000}, "call_e05_stdin"),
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
                attempts = worker.bind_pending_once()
            finally:
                worker.stop()
        assert len(attempts) == 1 and attempts[0].outcome == "bound"
        intent = creation.control_store.list_initial_execution_intents()[0]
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
                if status == "completed":
                    assert projection["last_model_request"]["model_call_id"] == snapshot.model_call_id
                    assert inspected.model_call_id == snapshot.model_call_id
                    assert notices == visible_notices
                else:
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
    with closing(AgentMemoryStore(get_backyard_home())) as observer:
        assert {entry.text for entry in observer.read_view(workspace_id).entries} == {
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
            assert not observer.read_view(workspace_id).entries
            await case.restart(hard=True, while_stopped=lambda: case.control.release(message_id, phase))
            with pytest.raises(httpx.RemoteProtocolError):
                await replay
        finally:
            if not replay.done():
                case.control.release(message_id, phase)
                await asyncio.gather(replay, return_exceptions=True)
        assert not observer.pending_local_history_rechecks(workspace_id, limit=4)
        view = observer.read_view(workspace_id)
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
        assert observer.read_view(workspace_id) == view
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
async def test_committed_delegated_result_recovers_before_initial_dispatch(
    restart_source_case: RestartRuntimeSourceCase,
) -> None:
    case = restart_source_case
    session_id = await create_session(case.client, "后台结果已经落盘，尚未安排接续")
    main = await case.client.get(f"/api/v1/sessions/{session_id}/main-thread")
    parent_thread = main.raise_for_status().json()["data"]["thread_id"]
    child_thread = "thr_" + case.control.next_uuid("thr")
    child_call, = await case.plan(session_id, [{"content": "queued-child-result-recovered"}], thread_id=child_thread)
    _, _, follow_up = await case.plan(session_id, [
        _tool_reply("task", {"description": "生成结果后返回。"}, "delegate-before-restart"),
        {"content": "原执行结束。"},
        {"content": "已处理恢复的结果。"},
    ])
    control_address = json.loads(case.control.environment["BACKYARD_E2E_TEST_CONTROL"])
    case.control.arm(child_call, "model.response_ready")
    case.control.arm_match("hold-committed-result", "background_result.committed", {
        "session_id": session_id, "thread_id": parent_thread,
    })

    def release_result() -> None:
        control_request(control_address, {"action": "release_match", "barrier_id": "hold-committed-result"})

    try:
        accepted = await _send(case, session_id, "运行一个普通委派")
        await asyncio.to_thread(case.control.acknowledged, child_call, "model.response_ready", 45)
        await _job(case, accepted["job_id"])
        case.control.release(child_call, "model.response_ready")
        await asyncio.to_thread(case.control.acknowledged_match, "hold-committed-result")
        resolver = get_session_path_resolver(case.workspace / ".bkyd/sessions")
        session_node = resolver.resolve_session_node(session_id)
        before = case.snapshot(session_node)
        original_result, = before["parent"]["background_results"]
        assert original_result[1] is None and original_result[-2:] == (None, None)
        assert len(before["parent"]["executions"]) == 1

        await case.restart(hard=True, while_stopped=release_result)
        await _wait_until(lambda: case.snapshot(session_node)["parent"]["background_results"][0][-1] is not None)
        opened, = case.snapshot(session_node)["parent"]["background_results"]
        await _job(case, opened[-1])
        assert opened[1] == "opened"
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
