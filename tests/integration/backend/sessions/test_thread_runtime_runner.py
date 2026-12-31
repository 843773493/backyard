"""真实 Runner、注册 factory、Saver 与 thread generation scope 的纵向合同。"""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import wraps
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from backyard_plugin_sdk.http import get_request_id
from backyard_plugin_sdk.lifecycle import LifetimeScope
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)
from fastapi import FastAPI
from langchain_core.tools import BaseTool
from langgraph.graph.state import CompiledStateGraph
from langgraph.prebuilt.tool_node import ToolCallRequest

from app.agents import agent_factory
from app.agents.graph_binding import (
    DEEP_AGENT_CAPABILITY_PROFILE,
    DEEP_AGENT_GRAPH_BINDING,
    GRAPH_FACTORY_REGISTRY,
    GraphBinding,
    compute_capability_profile_hash,
)
from app.agents.providers.litellm_chat import BackyardLiteLLMChatModel
from app.agents.sealed_assembly_dispatch import (
    SealedAssemblyDispatch,
    begin_provider_delivery,
    observe_provider_response,
    read_sealed_assembly_dispatch,
)
from app.agents.skill_catalog import (
    PublishedSkillCatalog,
    build_workspace_skill_catalog,
)
from app.agents.tool_invocation_context import ToolInvocationContextMiddleware
from app.agents.tool_node_adapter import AgentToolNode
from app.api import message_stream as message_stream_api
from app.api import messages as messages_api
from app.api import session_turns as session_turns_api
from app.api import sessions as sessions_api
from app.api.deps import (
    get_job_service,
    get_message_stream_store,
    get_session_orchestrator,
    get_session_service,
    get_session_skill_untrack_service,
    get_session_turn_history_service,
    get_session_turn_replay_service,
    verify_local_token,
)
from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import (
    current_execution_admission,
    execution_admission_scope,
    require_current_execution_admission,
)
from app.core.execution_identity import (
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.core.model_delta_context import (
    AgentRunLifecycleCallbackHandler,
    AgentToolExecutionCallbackHandler,
)
from app.core.path_utils import get_backyard_home, workspace_context
from app.core.session_catalog_store import SessionCatalogStore
from app.core.session_control_store import SessionControlStore
from app.core.session_thread_context import (
    current_session_thread_owner,
    session_thread_owner_scope,
)
from app.core.thread_creation import ThreadCreationService
from app.core.trace_middleware import TraceMiddleware
from app.domain.background_work import BackgroundTaskDescriptor
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.hashing import canonical_json_bytes
from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.itemized.resource_activation import ResourceActivationSnapshotRef
from app.gateway.runtime.skill_sources import GatewaySkillSourceOwner
from app.protocol.gateway_http import GATEWAY_ID_HEADER
from app.schemas.gateway.skill_sources import GatewaySkillPublicationRequest
from app.schemas.internal_v2.common import JobStatus
from app.schemas.internal_v2.job import JobControlRequest
from app.schemas.internal_v2.session import SessionCreateRequest, SessionForkRequest
from app.schemas.internal_v2.session_navigation.operations import (
    NavigationMutationEnqueueRequest,
)
from app.services.business.session_navigation.operations_service import (
    local_navigation_scope,
)
from app.services.infrastructure.config_service.config_agents import (
    AgentNamingSettings,
    DerivedTaskModelSettings,
)
from app.services.infrastructure.mcp.extension_catalog import (
    MCP_OWNER_CATALOG_SOURCE_ID,
    MCP_TOOL_CATALOG_RESOURCE_ID,
    ExtensionCatalogUnavailableError,
)
from app.services.infrastructure.message_stream_store import (
    MessageStreamStore,
    MessageStreamWriter,
)
from app.services.infrastructure.resource_platform.observation.resource_observation_channel import (
    ResourceObservation,
)
from app.services.infrastructure.resource_platform.registry.context_source_reactor import (
    ContextSourceReactor,
)
from app.services.infrastructure.resource_platform.registry.semantic_registry import (
    ResourceRegistry,
)
from app.services.infrastructure.rollout_context.checkpoint.codec.message_channel import (
    acheckpoint_messages,
)
from app.services.infrastructure.rollout_context.checkpoint.durable import (
    persistence as checkpoint_persistence,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.skill_catalog import (
    skill_catalog_from_activation,
)
from app.services.mapping.itemized.canonical_langchain import (
    project_summary_source,
    summary_source_groups,
    validate_summary_source,
)
from app.services.orchestration.event_stream import processor as event_processor
from app.services.orchestration.execution import retry as stream_retry
from app.services.orchestration.execution import stream_bindings
from app.services.orchestration.execution.model_call import ExecutionModelCallAdapter
from app.services.orchestration.message_stream.runtime import MessageStreamRuntime
from tests.harness.python.run_context import TestRunContext
from tests.integration.backend.sessions.test_navigation_worker_lifespan import (
    _build_owned_container,
)
from tests.support.api_helpers import (
    wait_for_opened_message,
    with_message_run_operation_id,
)
from tests.support.rollout.execution import (
    RunnerCase,
    _admit,
    _facts,
    _session,
    _start_job,
)
from tests.support.rollout.workspace import (
    prepare_rollout_workspace,
)
from tests.support.session_navigation.catalog_intents import create_catalog_intent
from tests.support.workspaces import render_test_workspace_config

COMPACTION_GATEWAY_ID = "gateway_0123456789abcdef0123456789abcdef"


@pytest.fixture
def runner_case(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    bundled_workspace_team,
) -> RunnerCase:
    workspace = prepare_rollout_workspace(request)
    # 此装具替换外部模型，不应要求开发机配置个人 Provider 凭据。
    config_path = workspace / ".bkyd/workspace.jsonc"
    config = json.loads(render_test_workspace_config(
        (Path.cwd() / "configs/tests/workspace/default.jsonc").read_text(encoding="utf-8"),
    ))
    if records := getattr(request, "param", {}).get("request_log_records"):
        logs = config["settings"]["workspace"].setdefault("logging", {}).setdefault("llm_requests", {})
        logs.setdefault("retention", {})["max_records"] = records
    for provider in config["settings"]["workspace"]["llm"]["providers"].values():
        profile_name = provider["config_ref"].removeprefix("#/profiles/")
        options = config["profiles"][profile_name]["settings"]["model_options"]
        if "auth" not in options:
            options["api_key"] = ""
    config_path.write_text(json.dumps(config, ensure_ascii=False) + "\n", encoding="utf-8")
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    monkeypatch.setenv("WORKSPACE_ROOT", str(workspace))
    monkeypatch.setenv("BACKYARD_HOME", str(context.backyard_home))
    bundled_workspace_team(context.backyard_home)
    container = _build_owned_container(workspace, monkeypatch, request)
    container.job_service._execution_cancel_timeout_seconds = 0.02
    container.job_service._job_startup_timeout_seconds = 10
    container.job_service._job_idle_timeout_seconds = 10
    return RunnerCase(container, workspace)


@dataclass
class RuntimeCase:
    runner: RunnerCase
    compiled: list[tuple[tuple[str, str], object, LifetimeScope]] = field(
        default_factory=list
    )
    reactors: list[ContextSourceReactor] = field(default_factory=list)
    model_admissions: list[ExecutionAdmission] = field(default_factory=list)
    model_requests: list[dict[str, object]] = field(default_factory=list)
    bindings: list[GraphBinding] = field(default_factory=list)
    build_scopes: list[LifetimeScope] = field(default_factory=list)
    resource_registries: list[ResourceRegistry] = field(default_factory=list)
    skill_catalogs: list[PublishedSkillCatalog] = field(default_factory=list)
    model_dispatches: list[SealedAssemblyDispatch] = field(default_factory=list)
    response_chunks: Callable[[dict[str, object]], list[dict[str, object]]] | None = None
    before_model_reply: Callable[[], Awaitable[None]] | None = None
    shutdown_owned_by_lifespan: bool = False

    @property
    def tracker(self):
        return self.runner.container.agent_execution_service._residency_tracker


@pytest.fixture
async def recording_runtime_case(runtime_case: RuntimeCase):
    recorder = runtime_case.runner.container.trace_event_recorder
    await recorder.start()
    try:
        yield runtime_case
    finally:
        await recorder.stop()


@pytest.fixture
async def runtime_case(
    runner_case: RunnerCase, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
):
    """只替换外部模型；compiler、CSM、reactor、Saver 与 Runner 都用生产实现。"""
    case = RuntimeCase(
        runner_case, shutdown_owned_by_lifespan=getattr(request, "param", "fixture") == "lifespan",
    )
    resolve = GRAPH_FACTORY_REGISTRY.resolve
    reactor_type = agent_factory.ContextSourceReactor

    def recording_resolve(binding: GraphBinding) -> Callable[..., object]:
        builder = resolve(binding)

        def compile_thread(**kwargs):
            assert current_execution_admission() is None
            owner = current_session_thread_owner()
            pair = (kwargs["session_id"], kwargs["thread_id"])
            assert owner is not None and (owner.session_id, owner.thread_id) == pair
            scope = kwargs["reactor_lifetime_scope"]
            case.build_scopes.append(scope)
            case.resource_registries.append(kwargs["resource_registry"])
            case.skill_catalogs.append(kwargs["skill_catalog"])
            graph = builder(**kwargs)
            assert isinstance(graph, CompiledStateGraph)
            case.compiled.append((pair, graph, scope))
            case.bindings.append(binding)
            return graph

        return compile_thread

    def recording_reactor(**kwargs):
        assert current_execution_admission() is None
        reactor = reactor_type(**kwargs)
        case.reactors.append(reactor)
        return reactor

    class ModelReplyStream:
        received_finish_reason: str | None = None

        def __init__(self, payload: dict[str, object]):
            self.chunks = (
                case.response_chunks(payload) if case.response_chunks is not None else [
                    {"choices": [{
                        "index": 0,
                        "delta": {"role": "assistant", "content": "真实编译图回复"},
                    }]},
                    {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                ]
            )
            self.logging_obj = SimpleNamespace(model_call_details={
                "model": payload["model"],
                "custom_llm_provider": payload["custom_llm_provider"],
                "call_type": "acompletion",
                "additional_args": {
                    "api_base": payload.get("api_base"),
                    "complete_input_dict": payload,
                },
            })

        async def __aiter__(self) -> AsyncIterator[dict[str, object]]:
            for chunk in self.chunks:
                finish_reason = chunk["choices"][0].get("finish_reason")
                if finish_reason is not None:
                    self.received_finish_reason = finish_reason
                yield chunk

    class RuntimeProtocolModel(BackyardLiteLLMChatModel):
        admission_observer: Callable[[ExecutionAdmission], None]
        request_observer: Callable[[dict[str, object]], None]

        async def acompletion_with_retry(self, run_manager=None, **kwargs):
            from app.agents.model_retry_policy import asend_model_request

            async def send():
                dispatch = read_sealed_assembly_dispatch(invocation_purpose=self.invocation_purpose)
                assert dispatch is not None
                delivery = begin_provider_delivery()
                assert delivery is not None
                case.model_dispatches.append(dispatch)
                self.admission_observer(require_current_execution_admission())
                self.request_observer(deepcopy(kwargs))
                observe_provider_response(accepted=True)
                if case.before_model_reply is not None:
                    await case.before_model_reply()
                return ModelReplyStream(kwargs)

            return await asend_model_request(send, limit=2, default_retry=(TimeoutError,))

    def model_from_provider(provider, runtime_config, *, invocation_purpose="agent", **kwargs):
        # 外部模型构造与响应受控；真实 binding、wire 参数及封存校验仍执行。
        from app.runtime.provider_model import compaction_endpoint

        endpoint = compaction_endpoint(provider, invocation_purpose=invocation_purpose)
        return RuntimeProtocolModel(
            name="BackyardLiteLLMChatModel",
            model=provider["model"],
            provider_id=provider["provider_id"],
            api_key="runtime-fixture-key",
            api_base="http://127.0.0.1:1/v1",
            custom_llm_provider="openai",
            proxy_routes=provider["proxy_routes"],
            streaming=True,
            max_retries=0,
            invocation_purpose=invocation_purpose,
            compaction_endpoint=None if endpoint is None else endpoint.model_dump(exclude_none=True),
            admission_observer=case.model_admissions.append,
            request_observer=case.model_requests.append,
        )

    monkeypatch.setattr(GRAPH_FACTORY_REGISTRY, "resolve", recording_resolve)
    monkeypatch.setattr(agent_factory, "ContextSourceReactor", recording_reactor)
    monkeypatch.setattr("app.runtime.provider_model.build_model_from_provider", model_from_provider)
    if not case.shutdown_owned_by_lifespan:
        await runner_case.container.mcp_catalog_owner.start()
        platform = runner_case.container.resource_platform
        activate_resources = await platform.prepare_config(
            runner_case.container.config_service.get_snapshot().to_dict(), platform.process_root_scope,
        )
        activate_resources()
        await runner_case.container.workspace_file_resource_registry.start()
        transition = runner_case.container.team_lifecycle.start(lambda: None)
        assert transition is not None
        await transition
        assert runner_case.container.team_lifecycle.ready is not None, runner_case.container.team_lifecycle.status()
    try:
        yield case
    finally:
        if not case.shutdown_owned_by_lifespan:
            with workspace_context(
                runner_case.container.workspace_service.workspace_id,
                runner_case.workspace,
                session_catalog=runner_case.container.session_catalog,
            ):
                runner_case.container.job_service.close_admission()
                await runner_case.container.job_service.force_interrupt_active(
                    reason="测试结束"
                )
                await runner_case.container.team_lifecycle.stop()
                await runner_case.container.agent_execution_service.shutdown()
                await runner_case.container.summarization_compactor.close()
                runner_case.container.memory_store.close()
                await runner_case.container.trace_event_recorder.stop()
                await runner_case.container.trace_event_store.close()
                await runner_case.container.resource_platform.close()
                await runner_case.container.mcp_catalog_owner.shutdown()
                runner_case.container.workspace_source_owner.close()


async def _complete_job(
    case: RuntimeCase, session_id: str, thread_id: str, *, timeout_seconds: float = 8,
):
    job = await _start_job(case.runner, "user", session_id, thread_id)
    assert job.task is not None
    await asyncio.wait_for(asyncio.shield(job.task), timeout_seconds)
    assert job.status == JobStatus.completed, job.error_message
    return case.runner.saver.execution_admission_for_job(
        session_id,
        thread_id=thread_id,
        job_id=job.job_id,
    )


@pytest.mark.parametrize(
    ("mode", "rename"),
    [("off", False), ("manual", False), ("manual", True), ("automatic", False)],
)
async def test_first_input_naming_keeps_model_independent_of_directory(
    runtime_case: RuntimeCase, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    mode, rename: bool,
) -> None:
    case = runtime_case
    container = case.runner.container
    catalog = container.session_catalog_service
    scope = local_navigation_scope(catalog.workspace_id)
    config = container.config_service
    read_tasks = config.get_agent_derived_tasks
    settings = AgentNamingSettings(
        DerivedTaskModelSettings(mode == "manual", None),
        DerivedTaskModelSettings(mode == "automatic", "default"),
        "生成标题", "latest_user_message",
    )
    monkeypatch.setattr(config, "get_agent_derived_tasks", lambda agent_id:
                        replace(read_tasks(agent_id), session_naming=settings))
    session = await container.session_service.create(SessionCreateRequest())
    session_id = session.session_id
    thread_id = container.session_service.path_resolver.main_thread_id(session_id)
    naming_entered = asyncio.Event()
    allow_naming = asyncio.Event()
    naming_returned = asyncio.Event()
    enqueue = catalog.enqueue_auto_title
    operation_id = None

    async def delayed_enqueue(session_id, **kwargs):
        nonlocal operation_id
        operation_id = kwargs["operation_id"]
        naming_entered.set()
        await allow_naming.wait()
        await enqueue(session_id, **kwargs)
        naming_returned.set()

    async def unavailable_naming_model(*_args, **kwargs):
        assert kwargs["bounded_text"].fields[0].text == "真实准入输入"
        naming_entered.set()
        await allow_naming.wait()
        naming_returned.set()
        raise RuntimeError("测试命名派生受理失败")

    monkeypatch.setattr(catalog, "enqueue_auto_title", delayed_enqueue)
    monkeypatch.setattr(container.derived_execution_service, "submit", unavailable_naming_model)
    await catalog.operations.start()
    try:
        async with asyncio.timeout(12):
            await _complete_job(case, session_id, thread_id)
            await naming_entered.wait()
            assert len(case.model_requests) == 1
            assert (await container.session_service.get(session_id)).title == session.title
            if rename:
                command = create_catalog_intent(catalog, "rename_node", target_node_id=session_id, name=session.title)
                await catalog.operations.enqueue(NavigationMutationEnqueueRequest(intents=[command]), scope)
                assert (await catalog.operations.await_terminal(command.client_operation_id, scope)).state == "committed"
            allow_naming.set()
            await naming_returned.wait()
            if operation_id is not None:
                receipt = await catalog.operations.await_terminal(operation_id, scope)
                assert receipt.state == ("rejected" if rename else "committed")
            result = await container.session_service.get(session_id)
            if mode == "automatic":
                assert operation_id is None
                assert "测试命名派生受理失败" in caplog.text
                assert result.title_source == "default"
            elif rename:
                assert result.title_source == "user" and result.title == session.title
            else:
                assert result.title_source == "auto" and result.title == "真实准入输入"
    finally:
        allow_naming.set()
        await container.background_task_registry.stop()
        await catalog.operations.stop()


@pytest.mark.parametrize("start_outcome", ["completed", "failed", "cancelled"])
async def test_real_tool_body_waits_for_durable_start_and_producer_closes(
    runtime_case: RuntimeCase, monkeypatch: pytest.MonkeyPatch, start_outcome: str,
) -> None:
    """真实 Provider/ToolNode 的同名同参调用只在各自 durable start 后进入工具体。"""
    case = runtime_case
    session_id, thread_id = await _session(case.runner)
    skill_name = "runtime-start-gate"
    skill_file = case.runner.workspace / ".bkyd" / "skills" / skill_name / "SKILL.md"
    skill_file.parent.mkdir(parents=True, exist_ok=True)
    skill_file.write_text(
        f"---\nname: {skill_name}\ndescription: 工具开始持久化屏障\n---\n真实工具正文。\n",
        encoding="utf-8",
    )
    provider_ids = ("gate-first", "gate-second")
    entered = asyncio.Event()
    release = asyncio.Event()
    first_body = asyncio.Event()
    body_calls: list[tuple[str, str]] = []
    callback_tasks: dict[str, asyncio.Task[None]] = {}
    callback_runs: dict[str, str] = {}
    callback_closed: set[str] = set()
    processor_tasks: list[asyncio.Task[object]] = []
    processor_errors: list[BaseException] = []
    producer_tasks: set[asyncio.Task[object]] = set()
    stream_ids: list[str] = []
    start_error = RuntimeError("真实 tool.started 提交失败")
    create_agent = agent_factory.create_model_call_agent
    commit = MessageStreamWriter.commit
    on_tool_start = AgentRunLifecycleCallbackHandler.on_tool_start
    process = stream_retry.process_agent_event_stream

    def record_agent(*args, **kwargs):
        context = next(
            item._context for item in kwargs["middleware"]
            if isinstance(item, ToolInvocationContextMiddleware)
        )
        selected = next(tool for tool in kwargs["tools"] if tool.name == "skill_load")
        tool_body = selected.coroutine
        assert tool_body is not None

        @wraps(tool_body)
        async def record_body(*body_args, **body_kwargs):
            provider_id = context.require_tool_call_id()
            model_call_id = context.require_model_call_id()
            events = await case.runner.container.message_stream_store.list_events(
                session_id=session_id, turn_stream_id=stream_ids[0],
            )
            started = [
                event for event in events if event["type"] == "tool.started"
                and event["tool_call_id"] == f"{model_call_id}:tool-call:{provider_id}"
            ]
            assert len(started) == 1
            assert started[0]["tool_attempt_id"] == callback_runs[provider_id]
            body_calls.append((model_call_id, provider_id))
            if provider_id == provider_ids[0]:
                first_body.set()
            return await tool_body(*body_args, **body_kwargs)

        selected.coroutine = record_body
        return create_agent(*args, **kwargs)

    async def record_callback(handler, *args, **kwargs):
        provider_id = kwargs.get("tool_call_id")
        if provider_id not in provider_ids:
            return await on_tool_start(handler, *args, **kwargs)
        task = asyncio.current_task()
        assert task is not None
        callback_tasks[provider_id] = task
        callback_runs[provider_id] = str(kwargs["run_id"])
        try:
            return await on_tool_start(handler, *args, **kwargs)
        finally:
            callback_closed.add(provider_id)

    async def gated_commit(writer, event_type, payload=None, **kwargs):
        if event_type == "tool.started" and payload["tool_call_id"].endswith(
            f":tool-call:{provider_ids[1]}"
        ):
            stream_ids.append(writer.turn_stream_id)
            producer_tasks.update(
                task for task in asyncio.all_tasks()
                if getattr(task.get_coro(), "__qualname__", "").endswith(".consume_astream")
            )
            entered.set()
            await release.wait()
            if start_outcome == "failed":
                raise start_error
        elif event_type == "tool.started" and not stream_ids:
            stream_ids.append(writer.turn_stream_id)
        return await commit(writer, event_type, payload, **kwargs)

    async def record_processor(**kwargs):
        task = asyncio.current_task()
        assert task is not None
        processor_tasks.append(task)
        try:
            return await process(**kwargs)
        except BaseException as error:
            processor_errors.append(error)
            raise
        finally:
            # processor 返回前必须已经 join 真实 astream v2 producer 和 callback 树。
            assert producer_tasks and all(task.done() for task in producer_tasks)
            assert callback_closed == set(provider_ids)
            assert all(task.done() for task in callback_tasks.values())

    def model_reply(_payload):
        if len(case.model_requests) == 1:
            return [
                {"choices": [{"index": 0, "delta": {
                    "role": "assistant", "tool_calls": [
                        {"index": index, "id": provider_id, "type": "function",
                         "function": {"name": "skill_load", "arguments": json.dumps({
                             "name": skill_name, "mode": "snapshot",
                         })}}
                        for index, provider_id in enumerate(provider_ids)
                    ],
                }}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            ]
        return [
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "工具完成。"}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]

    monkeypatch.setattr(agent_factory, "create_model_call_agent", record_agent)
    monkeypatch.setattr(AgentRunLifecycleCallbackHandler, "on_tool_start", record_callback)
    monkeypatch.setattr(MessageStreamWriter, "commit", gated_commit)
    monkeypatch.setattr(stream_retry, "process_agent_event_stream", record_processor)
    case.response_chunks = model_reply
    job = await _start_job(case.runner, "user", session_id, thread_id)
    assert job.task is not None
    try:
        await asyncio.wait_for(entered.wait(), 8)
        await asyncio.wait_for(first_body.wait(), 3)
        model_call_id = case.model_dispatches[0].callback_model_call_id
        assert body_calls == [(model_call_id, provider_ids[0])]
        assert not callback_tasks[provider_ids[1]].done()
        events = await case.runner.container.message_stream_store.list_events(
            session_id=session_id, turn_stream_id=stream_ids[0],
        )
        assert [event["tool_call_id"] for event in events if event["type"] == "tool.started"] == [
            f"{model_call_id}:tool-call:{provider_ids[0]}"
        ]
        assert any(
            event["type"] == "tool_call.completed"
            and event["tool_call_id"] == f"{model_call_id}:tool-call:{provider_ids[1]}"
            for event in events
        )
        if start_outcome == "cancelled":
            processor_tasks[0].cancel("两次 commit 之间取消")
        else:
            release.set()
        await asyncio.wait_for(asyncio.shield(job.task), 12)
    finally:
        release.set()
        if not job.task.done():
            job.task.cancel()
        await asyncio.gather(job.task, return_exceptions=True)

    assert callback_closed == set(provider_ids)
    assert all(task.done() for task in producer_tasks | set(callback_tasks.values()))
    assert len(case.compiled) == 1
    admission = case.model_admissions[0]
    assert (admission.session_id, admission.thread_id, admission.execution_id) == (
        session_id, thread_id, case.model_dispatches[0].snapshot.execution_id,
    )
    events = await case.runner.container.message_stream_store.list_events(
        session_id=session_id, turn_stream_id=stream_ids[0],
    )
    target_events = [
        event for event in events
        if event.get("tool_call_id") == f"{model_call_id}:tool-call:{provider_ids[1]}"
    ]
    if start_outcome == "completed":
        assert job.status == JobStatus.completed, job.error_message
        assert processor_errors == []
        assert body_calls == [(model_call_id, provider_id) for provider_id in provider_ids]
        assert len(case.model_requests) == len(case.model_dispatches) == 2
        tool_messages = [
            message for message in case.model_requests[-1]["messages"]
            if message.get("role") == "tool"
        ]
        assert [message["tool_call_id"] for message in tool_messages] == list(provider_ids)
        assert [event["type"] for event in target_events] == [
            "tool_call.delta", "tool_call.completed", "tool.started", "tool.completed",
        ]
    else:
        assert body_calls == [(model_call_id, provider_ids[0])]
        assert len(case.model_requests) == len(case.model_dispatches) == 1
        assert not [event for event in target_events if event["type"] in {"tool.started", "tool.completed"}]
        results = [
            item for item in case.runner.saver._storage.storage.read_items(session_id, thread_id)
            if item.semantic_kind == "tool_result"
            and item.payload.get("tool_call_id") == f"{model_call_id}:tool-call:{provider_ids[1]}"
        ]
        assert results == []
        assert len(processor_errors) == 1
        if start_outcome == "failed":
            assert processor_errors[0] is start_error
            assert job.status == JobStatus.failed and str(start_error) in job.error_message
        else:
            assert isinstance(processor_errors[0], asyncio.CancelledError)
            assert job.status == JobStatus.cancelled


async def test_real_tool_callback_rejection_preserves_original_error_without_attempt(
    runtime_case: RuntimeCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 callback 拒绝必须先穿过 middleware，再关闭 producer；不能新建 start 等待。"""
    case = runtime_case
    session_id, thread_id = await _session(case.runner)
    provider_id = "callback-rejected"
    body_calls: list[str] = []
    callback_errors: list[BaseException] = []
    middleware_errors: list[BaseException] = []
    processor_errors: list[BaseException] = []
    producer_tasks: set[asyncio.Task[object]] = set()
    callback_tasks: list[asyncio.Task[object]] = []
    runtimes: list[MessageStreamRuntime] = []
    create_agent = agent_factory.create_model_call_agent
    on_tool_start = AgentToolExecutionCallbackHandler.on_tool_start
    wrap_tool_call = ToolInvocationContextMiddleware.awrap_tool_call
    process = stream_retry.process_agent_event_stream

    def record_agent(*args, **kwargs):
        selected = next(tool for tool in kwargs["tools"] if tool.name == "skill_load")
        tool_body = selected.coroutine
        assert tool_body is not None

        @wraps(tool_body)
        async def record_body(*body_args, **body_kwargs):
            body_calls.append(provider_id)
            return await tool_body(*body_args, **body_kwargs)

        selected.coroutine = record_body
        return create_agent(*args, **kwargs)

    def reject_claimed_callback(handler, *args, **kwargs):
        if kwargs.get("tool_call_id") != provider_id:
            return on_tool_start(handler, *args, **kwargs)
        task = asyncio.current_task()
        assert task is not None
        callback_tasks.append(task)
        producer_tasks.update(
            task for task in asyncio.all_tasks()
            if getattr(task.get_coro(), "__qualname__", "").endswith(".consume_astream")
        )
        runtime = runtimes[0]
        model_call_id = case.model_dispatches[0].callback_model_call_id
        # 上游拒绝重复 Provider 响应；这里用正式 claim 注入已经认领但尚未
        # start 的前置状态，随后执行原 callback 的真实拒绝分支。
        call_id = runtime.claim_tool_call_id(model_call_id, provider_id)
        assert call_id == f"{model_call_id}:tool-call:{provider_id}"
        assert runtime._active_tool_executions == runtime._pending_tool_starts == {}
        try:
            return on_tool_start(handler, *args, **kwargs)
        except BaseException as error:
            callback_errors.append(error)
            raise

    async def record_middleware(middleware, request, handler):
        try:
            return await wrap_tool_call(middleware, request, handler)
        except BaseException as error:
            middleware_errors.append(error)
            raise

    async def record_processor(**kwargs):
        runtimes.append(kwargs["message_stream_runtime"])
        try:
            return await process(**kwargs)
        except BaseException as error:
            processor_errors.append(error)
            raise
        finally:
            assert producer_tasks and all(task.done() for task in producer_tasks)
            assert callback_tasks and all(task.done() for task in callback_tasks)

    def model_reply(_payload):
        return [
            {"choices": [{"index": 0, "delta": {
                "role": "assistant", "tool_calls": [{
                    "index": 0, "id": provider_id, "type": "function",
                    "function": {"name": "skill_load", "arguments": json.dumps({
                        "name": "callback-rejected", "mode": "snapshot",
                    })},
                }],
            }}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        ]

    monkeypatch.setattr(agent_factory, "create_model_call_agent", record_agent)
    monkeypatch.setattr(AgentToolExecutionCallbackHandler, "on_tool_start", reject_claimed_callback)
    monkeypatch.setattr(ToolInvocationContextMiddleware, "awrap_tool_call", record_middleware)
    monkeypatch.setattr(stream_retry, "process_agent_event_stream", record_processor)
    case.response_chunks = model_reply
    job = await _start_job(case.runner, "user", session_id, thread_id)
    assert job.task is not None
    try:
        await asyncio.wait_for(asyncio.shield(job.task), 12)
    finally:
        if not job.task.done():
            job.task.cancel()
        await asyncio.gather(job.task, return_exceptions=True)

    assert body_calls == []
    assert len(case.compiled) == len(case.model_requests) == len(case.model_dispatches) == 1
    assert len(callback_errors) == len(middleware_errors) == len(processor_errors) == 1
    error = callback_errors[0]
    assert isinstance(error, RuntimeError) and "工具调用已经认领" in str(error)
    assert middleware_errors[0] is processor_errors[0] is error
    assert job.status == JobStatus.failed and str(error) in job.error_message
    runtime = runtimes[0]
    assert runtime._active_tool_executions == runtime._pending_tool_starts == {}
    assert runtime.writer is not None
    events = await case.runner.container.message_stream_store.list_events(
        session_id=session_id, turn_stream_id=runtime.writer.turn_stream_id,
    )
    assert not [event for event in events if event["type"] in {"tool.started", "tool.completed"}]
    assert not [
        item for item in case.runner.saver._storage.storage.read_items(session_id, thread_id)
        if item.semantic_kind == "tool_result"
    ]


async def _child(
    case: RuntimeCase, session_id: str, *, creation_key: str = "runtime-child",
    graph_binding: GraphBinding = DEEP_AGENT_GRAPH_BINDING,
) -> str:
    container = case.runner.container
    sessions_root = case.runner.workspace / ".bkyd" / "sessions"
    control = SessionControlStore(
        container.session_service.path_resolver.resolve_session_node(session_id)
        / "session-control.sqlite"
    )
    catalog = SessionCatalogStore(
        case.runner.workspace / ".bkyd" / "navigation" / "session-catalog.sqlite",
        sessions_root,
    )
    try:
        result = await ThreadCreationService(
            store=catalog,
            control_store=control,
            sessions_root=sessions_root,
            workspace_id=container.workspace_service.workspace_id,
            compute_capability_profile_hash=compute_capability_profile_hash,
        ).create(
            idempotency_key=creation_key,
            session_id=session_id,
            thread_id=None,
            delegation_id=None,
            initial_state="idle",
            session_metadata={
                "graph_binding": asdict(graph_binding),
                "capability_profile": dict(DEEP_AGENT_CAPABILITY_PROFILE),
                "task_seed": None,
                "task_reference": None,
            },
            artifact_manifest={},
        )
        return result.child_thread_id
    finally:
        catalog.close()
        control.close()


async def _lease(case: RuntimeCase, admission: ExecutionAdmission, **overrides):
    return await case.runner.container.agent_execution_service._acquire_execution_agent(
        admission=admission,
        agent_id="default",
        execution_overrides=overrides,
        model_visibility_overrides={},
        model_plan=case.runner.container.config_service.freeze_model_plan_binding(
            "default", case.runner.container.config_service.get_workspace_default_model_plan_id("default"),
        ),
    )


@pytest.mark.asyncio
async def test_real_runner_checkpoint_reuses_committed_model_response(runtime_case: RuntimeCase):
    case = runtime_case
    session_id, thread_id = await _session(case.runner)
    encrypted = "encrypted-reasoning-single-copy"
    reply = "模型回复单份落盘。"
    case.response_chunks = lambda _request: [
        {"choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_items": [
            {"type": "reasoning", "id": "rs_single_copy", "summary": [], "encrypted_content": encrypted},
        ]}}]},
        {"choices": [{"index": 0, "delta": {"content": reply}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    ]

    await _complete_job(case, session_id, thread_id)

    rollout = case.runner.saver._storage.storage.jsonl_path(session_id, thread_id=thread_id)
    raw = rollout.read_text(encoding="utf-8")
    assert raw.count(encrypted) == 1
    assert raw.count(reply) == 1
    with (
        RolloutCheckpointSaver(case.runner.workspace / ".bkyd" / "sessions") as cold,
        session_thread_owner_scope(MutationIntentOwner(session_id, thread_id), langgraph_thread_id=thread_id),
    ):
        items = cold.read_canonical_items(session_id, thread_id)
        assert [item.semantic_kind for item in items] == ["user_input", "reasoning", "assistant_output"]
        checkpoint = await cold.aget_tuple(build_checkpoint_config(thread_id))
        restored = (await acheckpoint_messages(cold, checkpoint))[-1]
        assert restored.text == reply
        assert encrypted in json.dumps(restored.content)
        assert restored.response_metadata["canonical_item_manifests"][-1]["item_id"] == items[-1].item_id


@pytest.mark.asyncio
async def test_real_runner_reuses_main_graph_with_fresh_admissions_and_isolates_child(
    runtime_case: RuntimeCase,
):
    case = runtime_case
    session_id, main_thread_id = await _session(case.runner)
    first = await _complete_job(case, session_id, main_thread_id)
    second = await _complete_job(case, session_id, main_thread_id)
    assert first.execution_id != second.execution_id and first.turn_id != second.turn_id
    assert len(case.compiled) == 1
    assert case.bindings == [DEEP_AGENT_GRAPH_BINDING]
    assert case.model_admissions == [first, second]
    main_pair, main_graph, main_scope = case.compiled[0]
    assert main_pair == (session_id, main_thread_id)
    assert main_scope.state == "open" and not case.reactors[0].released

    child_id = await _child(case, session_id)
    child = await _complete_job(case, session_id, child_id)
    assert len(case.compiled) == 2
    assert case.compiled[1][0] == (session_id, child_id)
    assert case.compiled[1][1] is not main_graph
    assert case.model_admissions == [first, second, child]
    assert current_execution_admission() is None
    tracker = case.tracker
    assert tracker.snapshot(session_id, main_thread_id).execution_state == "idle"
    assert tracker.snapshot(session_id, child_id).execution_state == "idle"


async def test_real_catalog_delete_closes_exact_session_graphs_before_isolation(
    runtime_case: RuntimeCase, monkeypatch: pytest.MonkeyPatch,
):
    """同一删除关闭 main/child 原代；后续 sweep 与其它 Session 仍可用。"""
    case = runtime_case
    container = case.runner.container
    session_id, main = await _session(case.runner)
    child = await _child(case, session_id)
    cold_child = await _child(case, session_id, creation_key="runtime-delete-cold")
    case.tracker.record_activity(session_id, cold_child)
    assert case.tracker.snapshot(session_id, cold_child).residency == "cold"
    other_session, other_thread = await _session(case.runner)
    for owner_session, thread in [(session_id, main), (session_id, child), (other_session, other_thread)]:
        await _complete_job(case, owner_session, thread)
    selected = case.compiled[:2]
    other_scope = case.compiled[2][2]
    other_generation = case.tracker.snapshot(other_session, other_thread).generation
    catalog = container.session_catalog_service
    intent = create_catalog_intent(catalog, "delete_session", target_node_id=session_id)
    fenced = asyncio.Event()

    async def observe(operation_id: str, phase: str, *, details: Mapping[str, object] | None = None) -> None:
        del details
        if operation_id == intent.client_operation_id and phase == f"deletion.fence_closed/{session_id}":
            assert all(scope.state == "closed" for _pair, _graph, scope in selected)
            assert all(reactor.released for reactor in case.reactors[:2])
            assert all(pair[0] != session_id for pair in case.tracker._states)
            assert other_scope.state == "open"
            assert case.tracker.is_current_generation(other_session, other_thread, other_generation)
            fenced.set()

    monkeypatch.setattr("app.core.session_subtree_delete.observe_phase", observe)
    scope = local_navigation_scope(catalog.workspace_id)
    await catalog.operations.start()
    try:
        await catalog.operations.enqueue(NavigationMutationEnqueueRequest(intents=[intent]), scope)
        receipt = await asyncio.wait_for(catalog.operations.await_terminal(intent.client_operation_id, scope), 10)
        assert receipt.state == "committed", receipt.error_detail
        await asyncio.wait_for(fenced.wait(), 10)
        store = container.session_service.path_resolver.catalog_store
        for _ in range(300):
            if store.get_subtree_delete_record(intent.client_operation_id).state == "completed":
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("同一删除 journal 未完成物理排空")
        with pytest.raises(KeyError):
            store.get_node(session_id)
        await case.tracker.sweep()
        await _complete_job(case, other_session, other_thread)
        assert len(case.compiled) == 3
        assert other_scope.state == "open"
    finally:
        await catalog.operations.stop()


@pytest.mark.parametrize("missing", [
    "reasoning", "user_input", "assistant_output", "checkpoint", "tool_call", "tool_result", "tool_mirror", "tool_write",
])
async def test_new_input_keeps_tool_pair_when_old_history_is_unreadable(
    runtime_case: RuntimeCase, runner_gateway_context: None, gateway_skill_publication, missing: str,
) -> None:
    case = runtime_case
    session_id, thread_id = await _session(case.runner)
    (case.runner.workspace / "gap.txt").write_text("独立可用的工具结果", encoding="utf-8")
    (case.runner.workspace / "first.txt").write_text("仅第一项工具能读取", encoding="utf-8")
    written = case.runner.workspace / "write-once.txt"
    tools = [("gap-read", "read_file", {"path": "gap.txt"})]
    if missing.startswith("tool_"):
        tools.insert(0, ("first-op", "write_file", {"file_path": written.name, "content": "只写一次"})
                     if missing == "tool_write" else ("first-op", "read_file", {"path": "first.txt"}))

    def reply(_payload):
        if len(case.model_requests) == 1:
            return [
                {"choices": [{"index": 0, "delta": {
                    "role": "assistant", "reasoning_content": "已损坏的推理", "tool_calls": [{
                        "index": index, "id": call, "type": "function",
                        "function": {"name": name, "arguments": json.dumps(arguments)},
                    } for index, (call, name, arguments) in enumerate(tools)],
                }}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            ]
        return [
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "原回答保留"}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]

    case.response_chunks = reply
    await _complete_job(case, session_id, thread_id, timeout_seconds=20)
    if missing == "tool_write":
        assert written.read_text(encoding="utf-8") == "只写一次"
        written.unlink()
    saver = case.runner.saver
    with session_thread_owner_scope(MutationIntentOwner(session_id, thread_id), langgraph_thread_id=thread_id):
        original = saver.get_tuple(build_checkpoint_config(thread_id))
        with saver._context_reader.open_snapshot(session_id, thread_id) as snapshot:
            path = snapshot.jsonl_path
            if missing.startswith("tool_"):
                lose_both = missing in {"tool_result", "tool_write"}
                offsets = snapshot.connection.execute(
                    "SELECT jsonl_offset FROM item_catalog WHERE semantic_kind=? AND "
                    "(tool_call_id='first-op' OR (tool_call_id LIKE '%:tool-call:first-op' AND ?))",
                    ("tool_call" if missing == "tool_call" else "tool_result", lose_both),
                ).fetchall()
                assert len(offsets) == (2 if lose_both else 1)
            elif missing != "checkpoint":
                offsets = snapshot.connection.execute(
                    "SELECT jsonl_offset FROM item_catalog WHERE semantic_kind=?", (missing,),
                ).fetchall()
                assert len(offsets) == 1
        if missing == "checkpoint":
            with sqlite3.connect(saver._storage.storage.index_path(session_id, thread_id=thread_id)) as connection:
                assert connection.execute("DELETE FROM checkpoint_state_values").rowcount > 0
            error = "checkpoint channel 版本正文缺失"
        else:
            with path.open("r+b") as stream:
                for (offset,) in offsets:
                    stream.seek(offset)
                    stream.write(b"\xff")
            error = "JSONL 无法解码"
        damaged = path.read_bytes()
        with pytest.raises(RuntimeError, match=error):
            saver.get_tuple(original.config)
    for turn_number in (2, 3):
        await _complete_job(case, session_id, thread_id, timeout_seconds=20)
        assert len(case.model_requests) == turn_number + 1
        messages = case.model_requests[-1]["messages"]
        content = json.dumps(messages, ensure_ascii=False)
        if missing == "reasoning":
            assert "已损坏的推理" not in content
        assert content.count("上下文不完整") == (0 if missing == "checkpoint" else 1)
        assert content.count("原回答保留") == turn_number - 1 - (missing == "assistant_output")
        assert content.count("真实准入输入") == turn_number - (missing == "user_input")
        expected = [call for call, _, _ in tools if call != "first-op" or missing != "tool_call"]
        assert [call["id"] for item in messages for call in item.get("tool_calls", [])] == expected
        replies = [item for item in messages if item["role"] == "tool"]
        assert sorted(item["tool_call_id"] for item in replies) == expected
        assert content.count("仅第一项工具能读取") == (missing == "tool_mirror")
        if missing in {"tool_result", "tool_write"}:
            receipt = next(item for item in replies if item["tool_call_id"] == "first-op")
            assert "已成功" in receipt["content"] and "正文缺失" in receipt["content"]
        assert not written.exists()
        assert content.count("独立可用的工具结果") == 1
    assert path.read_bytes().startswith(damaged)
    with (
        session_thread_owner_scope(MutationIntentOwner(session_id, thread_id), langgraph_thread_id=thread_id),
        pytest.raises(RuntimeError, match=error),
    ):
        saver.get_tuple(original.config)


async def test_new_input_rebuilds_unavailable_committed_agents_baseline(
    runtime_case: RuntimeCase, runner_gateway_context: None, gateway_skill_publication,
) -> None:
    case = runtime_case
    path = case.runner.workspace / "AGENTS.md"
    path.write_text("共同规则\n旧版专有要求\n", encoding="utf-8")
    session_id, thread_id = await _session(case.runner)
    await _complete_job(case, session_id, thread_id, timeout_seconds=20)
    assert "旧版专有要求" in json.dumps(case.model_requests[-1]["messages"], ensure_ascii=False)
    await case.tracker.close(session_id=session_id)
    index = case.runner.saver._storage.storage.index_path(session_id, thread_id=thread_id)
    with sqlite3.connect(index) as connection:
        assert connection.execute(
            "DELETE FROM context_plan_details WHERE detail_ref IN (SELECT detail_ref "
            "FROM resource_activation_bindings WHERE resource_kind='workspace_agents')",
        ).rowcount == 1
    path.write_text("共同规则\n当前授权要求\n", encoding="utf-8")
    await _complete_job(case, session_id, thread_id, timeout_seconds=20)
    content = json.dumps(case.model_requests[-1]["messages"], ensure_ascii=False)
    assert "旧版专有要求" not in content
    assert content.count("共同规则") == content.count("当前授权要求") == 1
    assert content.count("已按当前授权重建上下文来源") == 1
    await case.tracker.close(session_id=session_id)
    path.write_text("共同规则\n后续更新要求\n", encoding="utf-8")
    await _complete_job(case, session_id, thread_id, timeout_seconds=20)
    content = json.dumps(case.model_requests[-1]["messages"], ensure_ascii=False)
    assert "旧版专有要求" not in content
    assert "-当前授权要求" in content and "+后续更新要求" in content
    assert content.count("已按当前授权重建上下文来源") == 1
    assert len(case.model_requests) == 3


async def test_real_initialized_child_file_tool_reaches_canonical_commit(
    runtime_case: RuntimeCase, monkeypatch: pytest.MonkeyPatch, runner_gateway_context: None,
    gateway_skill_publication,
) -> None:
    """真实委派 child 初始化后的文件工具必须提交同一实时 canonical result。"""
    case = runtime_case
    assert gateway_skill_publication is case.runner.container.resource_platform.gateway_skill_sources
    session_id, main_thread_id = await _session(case.runner)
    (case.runner.workspace / "runtime-tool-probe.txt").write_text("真实文件工具结果。\n")
    phases: list[tuple[str, str]] = []
    events: list[tuple[str, str]] = []
    observe = stream_bindings.observe_phase
    iterate = event_processor.iter_agent_events

    async def record_phase(operation_id, phase, **kwargs):
        phases.append((operation_id, phase))
        await observe(operation_id, phase, **kwargs)

    async def record_events(**kwargs):
        async for event in iterate(**kwargs):
            events.append((event.get("event", ""), event.get("name", "")))
            yield event

    model_calls: dict[str, int] = {}
    child_user_turn_started = False

    def model_reply(_payload):
        admission = case.model_admissions[-1]
        call = model_calls.get(admission.execution_id, 0) + 1
        model_calls[admission.execution_id] = call
        if admission.thread_id == main_thread_id and call == 1:
            return [
                {"choices": [{"index": 0, "delta": {
                    "role": "assistant", "tool_calls": [{
                        "index": 0, "id": "runtime-child-delegate", "type": "function",
                        "function": {"name": "task", "arguments": json.dumps({
                            "description": "独立核对文件，初始化后等待直接对话。",
                            "subagent_type": "general-purpose",
                        })},
                    }],
                }}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            ]
        if child_user_turn_started and admission.thread_id != main_thread_id and call == 1:
            return [
                {"choices": [{"index": 0, "delta": {
                    "role": "assistant", "reasoning_content": "先核对工作区文件。", "tool_calls": [{
                        "index": 0, "id": "runtime-file-read", "type": "function",
                        "function": {"name": "read_file", "arguments": json.dumps({"path": "runtime-tool-probe.txt"})},
                    }],
                }}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            ]
        return [
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "真实文件读取完成。"}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]

    monkeypatch.setattr(stream_bindings, "observe_phase", record_phase)
    monkeypatch.setattr(event_processor, "iter_agent_events", record_events)
    case.response_chunks = model_reply
    await _complete_job(case, session_id, main_thread_id, timeout_seconds=20)
    container = case.runner.container

    async def directory():
        return await container.session_service.list_child_threads(
            session_id,
            read_residency=case.tracker.snapshots, waiting_for_user=container.agent_execution_service.tool_approvals.waiting_for_user,
        )

    children = await directory()
    assert len(children.items) == 1
    thread_id = children.items[0].thread_id
    initial_job = next(job for job in case.runner.container.job_service._jobs.values() if job.thread_id == thread_id)
    assert initial_job.task is not None
    await asyncio.wait_for(asyncio.shield(initial_job.task), 20)
    assert initial_job.status == JobStatus.completed, initial_job.error_message
    initial_generation = case.tracker.snapshot(session_id, thread_id).generation
    original = (await directory()).items[0]
    assert original.report_status == "completed"
    assert original.report_turn_id

    async def observe_followup():
        current = (await directory()).items[0]
        assert current.report_turn_id == original.report_turn_id
        assert current.report_status == "completed"
        assert current.activity.status == "running"
        assert current.activity.job_id == case.model_admissions[-1].job_id
        assert current.activity.execution_id != original.report_execution_id

    child_user_turn_started = True
    case.before_model_reply = observe_followup
    followup = await _complete_job(case, session_id, thread_id, timeout_seconds=20)
    settled = (await directory()).items[0]
    assert settled.activity.status == "completed"
    assert settled.activity.execution_id == followup.execution_id
    assert settled.report_turn_id == original.report_turn_id
    assert settled.sort_at > original.sort_at
    assert len(case.model_requests) == 5
    assert len(case.compiled) == 2
    assert case.tracker.snapshot(session_id, thread_id).generation == initial_generation
    assert {job.gateway_id for job in case.runner.container.job_service._jobs.values()} == {COMPACTION_GATEWAY_ID}
    tool_messages = [message for message in case.model_requests[-1]["messages"] if message.get("role") == "tool"]
    assert len(tool_messages) == 1 and "真实文件工具结果。" in tool_messages[0]["content"]
    call_id = case.model_dispatches[-2].callback_model_call_id
    assert (f"{call_id}:tool-call:runtime-file-read", "canonical.tool_result.before_commit") in phases, events


async def test_real_child_runtime_internal_and_user_same_plan_share_generation(
    runtime_case: RuntimeCase,
) -> None:
    """initial 默认模型和直接 Turn 的同一显式模型不能重新编译 child。"""
    case = runtime_case
    session_id, _main = await _session(case.runner)
    child_id = await _child(case, session_id)
    service = case.runner.container.agent_execution_service
    config = case.runner.container.config_service
    plan_id = config.get_workspace_default_model_plan_id("default")
    generations = []
    for origin in ("internal", "user"):
        lease = await service._acquire_execution_agent(
            admission=_admit(case.runner, session_id, child_id, origin),
            agent_id="default", execution_overrides={}, model_visibility_overrides={},
            model_plan=config.freeze_model_plan_binding("default", plan_id),
        )
        generations.append(lease.generation)
        lease.release()
    assert generations[0] == generations[1]
    assert len(case.compiled) == 1


@pytest.fixture
async def thread_message_history_client(runtime_case: RuntimeCase, gateway_skill_publication):
    """真实消息与历史 HTTP 边界，沿追踪中间件绑定测试 Gateway 身份。"""
    container = runtime_case.runner.container
    assert gateway_skill_publication is container.resource_platform.gateway_skill_sources
    application = FastAPI()
    application.add_middleware(TraceMiddleware, component="backend")
    application.include_router(messages_api.router, prefix="/api/v1")
    application.include_router(session_turns_api.router, prefix="/api/v1")
    application.dependency_overrides[get_session_orchestrator] = lambda: container.session_orchestrator
    application.dependency_overrides[get_session_turn_history_service] = lambda: container.session_turn_history_service
    application.dependency_overrides[get_session_turn_replay_service] = lambda: container.session_turn_replay_service
    application.dependency_overrides[verify_local_token] = lambda: "local-test"
    application.dependency_overrides[get_request_id] = lambda: "request-queued-owner"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://test",
                                 headers={GATEWAY_ID_HEADER: COMPACTION_GATEWAY_ID}) as client:
        yield client


@pytest.mark.parametrize(("replay_main", "tail_turns"), [
    pytest.param(False, 0, id="False"), pytest.param(True, 0, id="True"),
    pytest.param(True, 6, id="True-tail"),
])
async def test_real_http_queued_child_turn_is_readable_and_fenced_from_active_execution(
    runtime_case: RuntimeCase, thread_message_history_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, replay_main: bool, tail_turns: int,
) -> None:
    """待发正文仅能按原操作对账；旧工具循环和历史不出现尚未领取的根输入。"""
    case = runtime_case
    container = case.runner.container
    session_id, main_thread_id = await _session(case.runner)
    thread_id = main_thread_id if replay_main else await _child(case, session_id, creation_key="queued-http-child")
    (case.runner.workspace / "runtime-queued-probe.txt").write_text("queued 工具边界。\n")
    entered, release = asyncio.Event(), asyncio.Event()
    run_tool = AgentToolNode._arun_one

    async def pause_tool(node, call, input_type, tool_runtime):
        if call["id"] == "runtime-queued-read":
            entered.set()
            await release.wait()
        return await run_tool(node, call, input_type, tool_runtime)

    calls: dict[str, int] = {}

    def model_reply(_payload):
        admission = case.model_admissions[-1]
        call = calls.get(admission.execution_id, 0) + 1
        calls[admission.execution_id] = call
        if len(calls) == 1 and call == 1:
            return [
                {"choices": [{"index": 0, "delta": {
                    "role": "assistant", "reasoning_content": "先读取当前输入的文件。", "tool_calls": [{
                        "index": 0, "id": "runtime-queued-read", "type": "function",
                        "function": {"name": "read_file", "arguments": json.dumps({"path": "runtime-queued-probe.txt"})},
                    }],
                }}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            ]
        answer = f"FIFO 输入 {len(calls)} 已完成。"
        return [
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": answer}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]

    monkeypatch.setattr(AgentToolNode, "_arun_one", pause_tool)
    case.response_chunks = model_reply
    client = thread_message_history_client
    endpoint = f"/api/v1/sessions/{session_id}/threads/{thread_id}"
    first_prompt, queued_prompt = "第一条继续真实工具循环。", "第二条仍在 FIFO 等待，不得泄露。"
    with workspace_context(container.workspace_id, case.runner.workspace, session_catalog=container.session_catalog):
        try:
            first_response = await client.post(endpoint + "/messages", json=with_message_run_operation_id({"message": {"content": first_prompt}, "run": {}}))
            assert first_response.status_code == 200, first_response.text
            first = first_response.json()["data"]
            first_job = container.job_service._jobs[first["job_id"]]
            await asyncio.wait_for(entered.wait(), 8)
            compiled_count = len(case.compiled)
            second_response = await client.post(endpoint + "/messages", json=with_message_run_operation_id({"message": {"content": queued_prompt}, "run": {}}))
            assert second_response.status_code == 200, second_response.text
            queued = second_response.json()["data"]
            assert (queued["disposition"], queued["job_id"], queued["turn_id"]) == ("queued", None, None)
            assert container.job_service._thread_current_job[(session_id, thread_id)] == first["job_id"]
            assert len(case.compiled) == compiled_count
            assert {value.job_id for value in case.model_admissions} == {first["job_id"]}
            storage = case.runner.saver._storage.storage
            with storage._connect(thread_id, session_id=session_id, read_only=True) as connection:
                assert connection.execute(
                    "SELECT 1 FROM turn_acceptances WHERE accepted_ingress_id=?", (queued["message_id"],),
                ).fetchone() is None
            release.set()
            second = await wait_for_opened_message(client, queued)
            for job in (first_job, container.job_service._jobs[second["job_id"]]):
                await asyncio.wait_for(asyncio.shield(job.task), 20)
                assert job.status == JobStatus.completed, job.error_message
            first_requests = [payload for payload, admission in zip(case.model_requests, case.model_admissions, strict=True) if admission.job_id == first["job_id"]]
            assert len(first_requests) == 2
            assert first_prompt in json.dumps(first_requests[-1]["messages"], ensure_ascii=False)
            assert queued_prompt not in json.dumps(first_requests[-1]["messages"], ensure_ascii=False)
            result, = [message for message in first_requests[-1]["messages"]
                       if message.get("tool_call_id") == "runtime-queued-read"]
            assert "queued 工具边界。" in result["content"]
            queued_requests = [payload for payload, admission in zip(case.model_requests, case.model_admissions, strict=True) if admission.job_id == second["job_id"]]
            assert len(queued_requests) == 1
            assert queued_prompt in json.dumps(queued_requests[0]["messages"], ensure_ascii=False)
            with storage._connect(thread_id, session_id=session_id, read_only=True) as connection:
                root = connection.execute("SELECT root_input_item_sequence,initial_execution_id FROM turn_records WHERE turn_id=?", (second["turn_id"],)).fetchone()
                assert root is not None and root[1] == second["execution_id"]
                first_sequences = [row[0] for row in connection.execute("SELECT item_sequence FROM item_catalog WHERE turn_id=? AND turn_scope='turn_member'", (first["turn_id"],))]
                assert first_sequences and max(first_sequences) < root[0]
                assert connection.execute("SELECT COUNT(*) FROM turn_acceptances WHERE accepted_ingress_id=?", (second["message_id"],)).fetchone()[0] == 1
                old_result, queued_root = connection.execute(
                    "SELECT tool.result_message_sequence, root.user_message_sequence FROM tool_calls tool "
                    "JOIN turns root ON root.turn_id=? WHERE tool.tool_call_id=?",
                    (second["turn_id"], "runtime-queued-read"),
                ).fetchone()
                assert old_result < queued_root
                previous_assembly = connection.execute(
                    "SELECT assembly_id,snapshot_json FROM context_assemblies WHERE execution_id=?", (root[1],),
                ).fetchone()
            dispatched_history = await client.post(endpoint + "/history", json={"turn_ids": [second["turn_id"]]})
            assert dispatched_history.status_code == 200, dispatched_history.text
            dispatched, = dispatched_history.json()["data"]["items"]
            assert dispatched["root_logical_item_ordinal"] >= 0
            assert dispatched["root_input_item_id"] == f"item-{queued['message_id']}"
            if replay_main:
                replacement = "替换在工具期间排队的输入。"
                unrelated_turns = [second["turn_id"]]
                for number in range(tail_turns):
                    submitted = await client.post(endpoint + "/messages", json=with_message_run_operation_id({
                        "message": {"content": f"切点外的后续输入 {number}。" + "这段正文不得为回放分支读取。" * 32}, "run": {},
                    }))
                    assert submitted.status_code == 200, submitted.text
                    later = submitted.json()["data"]
                    unrelated_turns.append(later["turn_id"])
                    later_job = container.job_service._jobs[later["job_id"]]
                    await asyncio.wait_for(asyncio.shield(later_job.task), 20)
                    assert later_job.status == JobStatus.completed, later_job.error_message
                saver = case.runner.saver
                with storage._connect(thread_id, session_id=session_id, read_only=True) as connection:
                    excluded_ranges = connection.execute(
                        "SELECT jsonl_offset,jsonl_offset+jsonl_length FROM item_catalog "
                        "WHERE turn_id IN (SELECT value FROM json_each(?)) AND item_id<>?",
                        (json.dumps(unrelated_turns), dispatched["root_input_item_id"]),
                    ).fetchall()
                assert excluded_ranges
                source_jsonl = storage.jsonl_path(session_id, "", thread_id=thread_id)
                reads: dict[str, list[tuple[int, int]]] = {}
                operation_reads: dict[str, list[tuple[int, int]]] = {}
                sqlite_steps: dict[str, int] = {}
                sqlite_statements: dict[str, dict[str, int]] = {}
                observed_steps: dict[str, int] = {}
                warm = []
                stage = ""
                active_operation = ""
                open_path = Path.open
                connect = storage._connect
                checkpoints = saver._storage.checkpoints

                def observe_operation(name, operation):
                    @wraps(operation)
                    def observed(*args, **kwargs):
                        nonlocal active_operation
                        before = sqlite_steps.get(stage, 0)
                        previous_operation = active_operation
                        active_operation = name
                        try:
                            result = operation(*args, **kwargs)
                        finally:
                            active_operation = previous_operation
                        key = f"{stage}/{name}"
                        observed_steps[key] = observed_steps.get(key, 0) + sqlite_steps.get(stage, 0) - before
                        return result

                    return observed

                def observe_connect(target_thread_id, checkpoint_ns="", *, session_id, **kwargs):
                    connection = connect(target_thread_id, checkpoint_ns, session_id=session_id, **kwargs)
                    if target_thread_id == thread_id:
                        statement = ""

                        def trace(sql):
                            nonlocal statement
                            statement = sql
                            if stage in {"warm-0", "public-replay"}:
                                label = f"{stage}/{active_operation}" if active_operation else stage
                                sqlite_statements.setdefault(label, {}).setdefault(statement, 0)

                        def count():
                            sqlite_steps[stage] = sqlite_steps.get(stage, 0) + 10
                            if stage in {"warm-0", "public-replay"}:
                                label = f"{stage}/{active_operation}" if active_operation else stage
                                statements = sqlite_statements.setdefault(label, {})
                                statements[statement] = statements.get(statement, 0) + 10
                            return 0

                        connection.set_progress_handler(count, 10)
                        if stage in {"warm-0", "public-replay"}:
                            connection.set_trace_callback(trace)
                    return connection

                def observe_open(path, mode="r", *args, **kwargs):
                    stream = open_path(path, mode, *args, **kwargs)
                    if mode == "rb" and path == source_jsonl:
                        read = stream.read

                        def observe_read(size=-1):
                            offset = stream.tell()
                            data = read(size)
                            span = (offset, offset + len(data))
                            reads.setdefault(stage, []).append(span)
                            if active_operation:
                                operation_reads.setdefault(f"{stage}/{active_operation}", []).append(span)
                            return data

                        stream.read = observe_read
                    return stream

                clock = asyncio.get_running_loop().time
                allow_generation = asyncio.Event()
                run_background = container.job_service._run_job_background

                async def start_after_receipt(*args, **kwargs):
                    # 调度可以先于 HTTP 回执返回，单独计量新 Job 的读取和重建。
                    await allow_generation.wait()
                    return await run_background(*args, **kwargs)

                with monkeypatch.context() as observe:
                    observe.setattr(Path, "open", observe_open)
                    observe.setattr(storage, "_connect", observe_connect)
                    observe.setattr(checkpoints, "_checkpoint_for_turn_prefix", observe_operation(
                        "checkpoint-header", checkpoints._checkpoint_for_turn_prefix,
                    ))
                    observe.setattr(checkpoints, "create_context_boundary", observe_operation(
                        "branch-creation", checkpoints.create_context_boundary,
                    ))
                    observe.setattr(saver, "read_replay_prefix", observe_operation(
                        "prefix-materialization", saver.read_replay_prefix,
                    ))
                    observe.setattr(checkpoint_persistence, "write_checkpoint_rewind_index", observe_operation(
                        "checkpoint-index-write", checkpoint_persistence.write_checkpoint_rewind_index,
                    ))
                    for sample in range(20):
                        stage = f"warm-{sample}"
                        started = clock()
                        selected = saver.read_replay_target(
                            session_id, thread_id, second["turn_id"], target_kind="turn",
                        )
                        assert selected is not None and selected[0].anchor.prefix.item_id == dispatched["root_input_item_id"]
                        warm.append({"seconds": clock() - started, "vm_steps": sqlite_steps[stage]})
                    observe.setattr(container.job_service, "_run_job_background", start_after_receipt)
                    stage = "public-replay"
                    started = clock()
                    try:
                        replay = await client.post(f"/api/v1/sessions/{session_id}/turns/{second['turn_id']}/replay",
                            json={"action": "edit_and_continue", "content": replacement, "acknowledge_context_only": True})
                    finally:
                        stage = "generation"
                        allow_generation.set()
                    elapsed = clock() - started
                    replayed = replay.json()["data"] if replay.status_code == 200 else None
                    job = container.job_service._jobs[replayed["job_id"]] if replayed is not None else None
                    generation_seconds = None
                    if job is not None:
                        generation_started = clock()
                        await asyncio.wait_for(asyncio.shield(job.task), 20)
                        generation_seconds = clock() - generation_started
                context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
                times = sorted(sample["seconds"] for sample in warm)
                context.artifacts_dir.joinpath("replay-source-jsonl.json").write_text(json.dumps({
                    "tail_turns": tail_turns, "status": replay.status_code, "request_id": replay.headers["X-Request-ID"],
                    "public_replay_seconds": elapsed, "public_replay_vm_steps": sqlite_steps["public-replay"],
                    "warm_reader_samples": warm, "p50_seconds": times[math.ceil(len(times) * .5) - 1],
                    "p95_seconds": times[math.ceil(len(times) * .95) - 1], "max_seconds": times[-1],
                    "read_ranges": reads, "excluded_ranges": excluded_ranges,
                    "excluded_record_count": len(excluded_ranges), "operation_read_ranges": operation_reads,
                    "public_replay_read_bytes": sum(end - start for start, end in reads["public-replay"]),
                    "generation_after_receipt_seconds": generation_seconds,
                    "generation_after_receipt_vm_steps": sqlite_steps.get("generation", 0),
                    "generation_after_receipt_read_bytes": sum(end - start for start, end in reads.get("generation", ())),
                    "sealed_provider_request_bytes": len(canonical_json_bytes(
                        case.model_dispatches[-1].snapshot.request_hash_preimage,
                    )),
                    "operation_vm_steps": observed_steps,
                }, indent=2) + "\n", encoding="utf-8")
                warm_statements = {**sqlite_statements["warm-0"], **sqlite_statements["warm-0/checkpoint-header"]}
                with connect(thread_id, session_id=session_id, read_only=True) as connection:
                    plans = [
                        {"sql": sql, "vm_steps": steps, "plan": connection.execute("EXPLAIN QUERY PLAN " + sql).fetchall()}
                        for sql, steps in warm_statements.items() if sql.startswith(("SELECT ", "WITH "))
                    ]
                    branch_plans = [
                        {"sql": sql, "vm_steps": steps, "plan": connection.execute("EXPLAIN QUERY PLAN " + sql).fetchall()}
                        for sql, steps in sqlite_statements["public-replay/branch-creation"].items()
                        if sql.startswith(("SELECT 1 FROM messages message", "UPDATE context_epoch_transitions"))
                    ]
                context.artifacts_dir.joinpath("replay-warm-query-plan.json").write_text(
                    json.dumps(plans, indent=2) + "\n", encoding="utf-8",
                )
                context.artifacts_dir.joinpath("replay-branch-query-plan.json").write_text(
                    json.dumps(branch_plans, indent=2) + "\n", encoding="utf-8",
                )
                work = {
                    label: [{"sql": sql[:500], "vm_steps": steps} for sql, steps in
                            sorted(statements.items(), key=lambda value: -value[1])[:30]]
                    for label, statements in sqlite_statements.items() if label.startswith("public-replay")
                }
                context.artifacts_dir.joinpath("replay-public-sqlite-work.json").write_text(
                    json.dumps(work, indent=2) + "\n", encoding="utf-8",
                )
                assert replay.status_code == 200, replay.text
                assert replayed is not None and job is not None
                assert len(warm) == 20 and all(not (start < excluded_end and end > excluded_start)
                    for label, ranges in reads.items() if label != "generation" for start, end in ranges
                    for excluded_start, excluded_end in excluded_ranges), reads
                assert not operation_reads.get("public-replay/branch-creation")
                assert not any(sql.startswith("SELECT snapshot_json")
                               for sql in sqlite_statements["public-replay/branch-creation"])
                header_steps = [
                    step[-1] for plan in plans if plan["sql"].startswith("SELECT header.value")
                    for step in plan["plan"]
                ]
                assert any("block_directory_page_slot (directory_id=? AND page_ordinal=?)" in step for step in header_steps)
                assert any("block_set_tail_slot (owner_set=?)" in step for step in header_steps)
                assert not any("MATERIALIZE" in step or "SCAN view " in step for step in header_steps)
                assert any("messages_turn_index (turn_id=?)" in step[-1] for plan in branch_plans for step in plan["plan"])
                assert any("context_epoch_pending_namespace (checkpoint_ns=?)" in step[-1] for plan in branch_plans for step in plan["plan"])
                assert replayed["replaced_message_id"] == second["message_id"]
                assert "removed_message_count" not in replayed
                assert job.status == JobStatus.completed, job.error_message
                messages = case.model_requests[-1]["messages"]
                call, = [i for i, message in enumerate(messages)
                         if any(tool["id"] == "runtime-queued-read" for tool in message.get("tool_calls", []))]
                result, = [i for i, message in enumerate(messages) if message.get("tool_call_id") == "runtime-queued-read"]
                final, = [i for i, message in enumerate(messages) if '"FIFO 输入 1 已完成。"'
                          in json.dumps(message.get("content"), ensure_ascii=False)]
                new_root, = [i for i, message in enumerate(messages) if message.get("content") == replacement]
                assert call < result < final < new_root
                assert queued_prompt not in json.dumps(messages, ensure_ascii=False)
                assert '"FIFO 输入 2 已完成。"' not in json.dumps(messages, ensure_ascii=False)
                with storage._connect(thread_id, session_id=session_id, read_only=True) as connection:
                    turn_ids = [row[0] for row in connection.execute(
                        "SELECT turn.turn_id FROM checkpoint_namespace_state namespace "
                        "JOIN branches branch ON branch.branch_id=namespace.active_branch_id "
                        "JOIN context_view_turns turn ON turn.view_id=branch.head_view_id ORDER BY turn.logical_turn_ordinal",
                    )]
                    assert turn_ids == [first["turn_id"], replayed["turn_id"]]
                    assert connection.execute(
                        "SELECT snapshot_json FROM context_assemblies WHERE assembly_id=?", (previous_assembly[0],),
                    ).fetchone() == (previous_assembly[1],)
        finally:
            release.set()


@pytest.fixture
async def cold_message_stream_client(runtime_case: RuntimeCase):
    """局部 HTTP Integration：仅鉴权/请求 ID 是替身，读取真实 Runner 的冷持久流。"""
    container = runtime_case.runner.container
    store = MessageStreamStore(path_resolver=container.session_service.path_resolver)
    application = FastAPI()
    application.include_router(message_stream_api.router, prefix="/api/v1")
    application.dependency_overrides[get_job_service] = lambda: container.job_service
    application.dependency_overrides[get_message_stream_store] = lambda: store
    application.dependency_overrides[get_session_service] = lambda: container.session_service
    application.dependency_overrides[verify_local_token] = lambda: "local-test"
    application.dependency_overrides[get_request_id] = lambda: "request-message-owner"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://test") as client:
        yield client


async def test_real_runner_message_v1_child_owner_matches_model_admission_and_rejects_main_selector(
    runtime_case: RuntimeCase, cold_message_stream_client: httpx.AsyncClient, request: pytest.FixtureRequest,
) -> None:
    case = runtime_case
    session_id, main = await _session(case.runner)
    child = await _child(case, session_id)
    admission = await _complete_job(case, session_id, child, timeout_seconds=20)
    before = len(case.compiled)
    turn_id = admission.turn_id
    assert turn_id is not None
    root = f"/api/v1/sessions/{session_id}/turns/{turn_id}/message-stream"
    client = cold_message_stream_client
    snapshot = await client.get(root + "/snapshot", params={"thread_id": child})
    assert snapshot.status_code == 200, snapshot.text
    frozen = snapshot.json()["data"]
    assert frozen["thread_id"] == child and frozen["turn_id"] == turn_id
    selector = {"thread_id": child, "turn_stream_id": frozen["turn_stream_id"]}
    events = await client.get(root + "/events", params=selector)
    assert events.status_code == 200, events.text
    records = events.json()["data"]
    assert records and all((event["session_id"], event["thread_id"], event["turn_id"]) == (
        session_id, child, turn_id) for event in records)
    model_ids = {event["model_call_id"] for event in records if event["type"] == "model.started"}
    assert model_ids
    storage = case.runner.saver._storage
    with storage.storage._connect(child, session_id=session_id, read_only=True) as connection:
        for model_id in model_ids:
            assert connection.execute(
                "SELECT m.session_id,m.thread_id,m.execution_id,e.turn_id FROM model_calls m "
                "JOIN executions e ON e.session_id=m.session_id AND e.thread_id=m.thread_id "
                "AND e.execution_id=m.execution_id WHERE m.model_call_id=?", (model_id,),
            ).fetchone() == (session_id, child, admission.execution_id, turn_id)
    stream = await client.get(root, params=selector)
    assert stream.status_code == 200, stream.text
    assert stream.headers["Content-Type"].startswith("application/x-ndjson")
    replay = [frame["data"] for frame in map(json.loads, stream.text.splitlines()) if frame["type"] == "event"]
    assert replay and all(event["thread_id"] == child for event in replay)
    assert stream.headers["X-Message-Stream-ID"] == frozen["turn_stream_id"]
    cursor = records[1]["event_seq"]
    resumed = await client.get(root + "/events", params={**selector, "after_seq": cursor})
    assert resumed.status_code == 200, resumed.text
    assert all(event["thread_id"] == child and event["event_seq"] > cursor for event in resumed.json()["data"])
    for suffix in ("", "/snapshot", "/events"):
        for stream_id in (None, frozen["turn_stream_id"]):
            wrong = {"thread_id": main}
            if stream_id is not None:
                wrong["turn_stream_id"] = stream_id
            rejected = await client.get(root + suffix, params=wrong)
            assert rejected.status_code == 404, rejected.text
    for suffix in ("/snapshot", "/events"):
        omitted = await client.get(root + suffix)
        assert omitted.status_code == 404, omitted.text
    assert len(case.compiled) == before

    main_admission = await _complete_job(case, session_id, main, timeout_seconds=20)
    main_root = f"/api/v1/sessions/{session_id}/turns/{main_admission.turn_id}/message-stream"
    main_snapshot = await client.get(main_root + "/snapshot")
    assert main_snapshot.status_code == 200, main_snapshot.text
    main_frozen = main_snapshot.json()["data"]
    assert main_frozen["thread_id"] == main
    assert main_frozen["turn_stream_id"] != frozen["turn_stream_id"]
    for suffix in ("", "/snapshot", "/events"):
        rejected = await client.get(root + suffix, params={
            "thread_id": child, "turn_stream_id": main_frozen["turn_stream_id"], "after_seq": 1,
        })
        assert rejected.status_code == 404, rejected.text
    # 数值 seq 在各自已冻结的 thread/stream 中合法，不能当成全局身份。
    for endpoint, thread, stream in (
        (root, child, frozen["turn_stream_id"]),
        (main_root, main, main_frozen["turn_stream_id"]),
    ):
        scoped = await client.get(endpoint + "/events", params={
            "thread_id": thread, "turn_stream_id": stream, "after_seq": 1,
        })
        assert scoped.status_code == 200, scoped.text
        assert scoped.json()["data"]
        assert all(event["thread_id"] == thread and event["event_seq"] > 1 for event in scoped.json()["data"])
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    context.artifacts_dir.joinpath("message-v1-real-child-owner.json").write_text(json.dumps({
        "session_id": session_id, "thread_id": child, "execution_id": admission.execution_id,
        "turn_id": turn_id, "model_call_ids": sorted(model_ids), "snapshot": frozen,
        "events": records, "stream_replay": replay, "compiled_before_after": [before, len(case.compiled)],
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


@pytest.fixture(autouse=True)
def compaction_runtime_profile(request: pytest.FixtureRequest, perf):
    """显式 core 档位观察原调用，使用统一阶段/产物，不复制计时器。"""
    if request.node.name != "test_real_runner_compaction_seals_candidates_then_continues_and_forks_selected_context":
        yield
        return
    from tests.harness.performance.observers import observe_calls

    with observe_calls(RolloutCheckpointSaver, (
        "get_tuple", "put", "prepare_context_for_provider", "seal_context_plan",
        "project_context_plan_to_provider", "load_context_source_rebuild_state",
        "committed_context_items", "load_checkpoint", "checkpoint_values",
    ), perf):
        yield


@pytest.fixture
def runner_gateway_context() -> Iterator[None]:
    """直接服务入口显式绑定调用方 Gateway 与请求身份，再由 Job 冻结传递。"""
    gateway_token = set_current_gateway_id(COMPACTION_GATEWAY_ID)
    request_token = set_current_request_id("compaction-fork-request")
    try:
        yield
    finally:
        reset_current_request_id(request_token)
        reset_current_gateway_id(gateway_token)


@pytest.fixture
def runner_compaction_gateway_context(
    runtime_case: RuntimeCase, monkeypatch: pytest.MonkeyPatch, runner_gateway_context: None,
) -> None:
    for kind in ("terminal", "browser"):
        provider = runtime_case.runner.container.session_resource_service._provider_registry.get(kind)
        monkeypatch.setattr(provider._owner._transport, "list_resources", AsyncMock(return_value=[]))


async def test_real_runner_compaction_seals_candidates_then_continues_and_forks_selected_context(
    runtime_case: RuntimeCase, cold_message_stream_client: httpx.AsyncClient,
    runner_compaction_gateway_context: None, gateway_skill_publication, fork_deadlines, perf_loop, monkeypatch,
) -> None:
    """经真实准入、独立派生任务、checkpoint、冷流和 fork 后继，固定候选比工具回执先就绪。"""
    from app.runtime.context_compaction import AgentSummarizationCompactor

    case = runtime_case
    assert gateway_skill_publication is case.runner.container.resource_platform.gateway_skill_sources
    session_id, thread_id = await _session(case.runner)
    # 控制本用例的完成顺序。生产工具只保证接收，下一次请求只采用已经就绪的候选。
    request_compaction = AgentSummarizationCompactor.request

    async def request_before_tool_returns(compactor, *args, **kwargs):
        handle = await request_compaction(compactor, *args, **kwargs)
        if handle is not None and kwargs.get("manual"):
            await compactor.wait(handle)
        return handle

    monkeypatch.setattr(AgentSummarizationCompactor, "request", request_before_tool_returns)
    phase = "history"
    history_count = 0
    candidate_count = 0
    compaction_calls = 0
    summary_round = 1
    summary_text = "压缩事实：历史工作已完成；继续核对真实后继与分支。"
    second_summary_text = "再次压缩事实：已合并前次摘要与新增工作；继续核对最新分支。"

    def text_chunks(content: str, *, reasoning: bool = False, tokens: int = 100):
        return [
            {"choices": [{"index": 0, "delta": {
                "role": "assistant", "reasoning_content" if reasoning else "content": content,
            }}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": tokens - 1, "completion_tokens": 1, "total_tokens": tokens}},
        ]

    def model_reply(_payload):
        nonlocal history_count, candidate_count, compaction_calls
        dispatch = case.model_dispatches[-1]
        if dispatch.snapshot.selection_policy == "derived_request":
            candidate_count += 1
            return [
                text_chunks("候选私有思考，不应进入用户正文。", reasoning=True)[0],
                *text_chunks(summary_text if summary_round == 1 else second_summary_text),
            ]
        if phase == "history":
            history_count += 1
            return text_chunks(f"历史段{history_count}：" + (f"阶段{history_count}已完成的详细记录。" * 300), tokens=90000)
        if phase == "compact":
            compaction_calls += 1
            if compaction_calls == 1:
                return [
                    {"choices": [{"index": 0, "delta": {
                        "role": "assistant", "tool_calls": [{"index": 0, "id": f"runtime-compact-{summary_round}", "type": "function",
                            "function": {"name": "compact_conversation", "arguments": "{}"}}],
                    }}]},
                    {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                     "usage": {"prompt_tokens": 89999, "completion_tokens": 1, "total_tokens": 90000}},
                ]
            return text_chunks("压缩后正式回答。")
        return text_chunks("后继正式回答。")

    case.response_chunks = model_reply
    history_admissions = []
    for _ in range(5):
        history_admissions.append(await _complete_job(case, session_id, thread_id, timeout_seconds=25))
    assert history_count == len(history_admissions) == 5
    assert case.model_admissions == history_admissions
    for history, dispatch in zip(history_admissions, case.model_dispatches, strict=True):
        assert (dispatch.snapshot.session_id, dispatch.snapshot.thread_id, dispatch.snapshot.turn_id) == (
            history.session_id, history.thread_id, history.turn_id,
        ) == (session_id, thread_id, history.turn_id)
    phase = "compact"
    admission = await _complete_job(case, session_id, thread_id, timeout_seconds=30)
    assert [observed for observed in case.model_admissions[5:] if observed.turn_id] == [admission, admission]
    candidates = [dispatch for dispatch in case.model_dispatches if dispatch.snapshot.selection_policy == "derived_request"]
    assert len(candidates) == 1 and candidate_count == 1 and compaction_calls == 2
    assert len({dispatch.snapshot.assembly_id for dispatch in candidates}) == 1
    assert len({dispatch.callback_model_call_id for dispatch in candidates}) == 1
    final = case.model_dispatches[-1].snapshot
    assert final.seal_binding.prefix.state.epoch.reason.value == "compaction"
    assert final.seal_binding.prefix.consumed_transition is not None
    assert all(dispatch.snapshot.seal_binding.prefix.consumed_transition is None for dispatch in candidates)
    candidate_requests = [payload for payload, dispatch in zip(case.model_requests, case.model_dispatches, strict=True)
                          if dispatch.snapshot.selection_policy == "derived_request"]
    assert len(candidate_requests) == 1 and candidates[0].snapshot.turn_id is None
    assert all("历史段1：" in json.dumps(payload["messages"], ensure_ascii=False) for payload in candidate_requests)
    assert all("历史段5：" in json.dumps(payload["messages"], ensure_ascii=False) for payload in candidate_requests)
    assert all("runtime-compact" not in json.dumps(payload["messages"], ensure_ascii=False) for payload in candidate_requests)
    saver = case.runner.saver
    items = saver._storage.storage.read_items(session_id, thread_id)
    summaries = [item for item in items if item.semantic_kind == "compaction_summary"]
    assert len(summaries) == 1 and summaries[0].turn_id == admission.turn_id and summaries[0].turn_scope == "turn_member"
    first_summary_wire = json.dumps(summaries[0].summary_text, ensure_ascii=False)
    assert json.dumps(case.model_requests[-1]["messages"], ensure_ascii=False).count(first_summary_wire) == 1
    private = [item for item in items if "候选私有思考" in json.dumps(item.payload, ensure_ascii=False)]
    assert len(private) == 1 and private[0].semantic_kind == "reasoning" and private[0].turn_id is None
    assert private[0].projection_identity.model_call_id == candidates[0].callback_model_call_id
    assert "候选私有思考" not in summaries[0].summary_text
    assert "候选私有思考" not in json.dumps(case.model_requests[-1]["messages"], ensure_ascii=False)
    source_group = next(group for group in summary_source_groups(items).values()
                        if group[-1].semantic_kind == "assistant_output")
    source_message = project_summary_source(source_group)
    for sidecar in ({"function_call": {"name": "forged", "arguments": "{}"}},
                    {"tool_calls": [{"id": "forged", "type": "function", "function": {"name": "forged", "arguments": "{}"}}]}):
        with pytest.raises(ValueError, match="non canonical|非 canonical wire sidecar"):
            validate_summary_source(source_message.model_copy(update={"additional_kwargs": sidecar}), source_group)
    with saver._storage.storage._connect(thread_id, session_id=session_id, read_only=True) as connection:
        root, final_item = connection.execute(
            "SELECT root_input_item_id,final_item_id FROM turn_records WHERE turn_id=?", (admission.turn_id,),
        ).fetchone()
        assert root != summaries[0].item_id and final_item != summaries[0].item_id
        transitions = connection.execute("SELECT reason,status FROM context_epoch_transitions WHERE reason='compaction'").fetchall()
        assert transitions == [("compaction", "consumed")]
        for dispatch in candidates:
            cuts = connection.execute(
                "SELECT source_cut_position_kind,source_cut_item_id FROM context_assembly_selections WHERE assembly_id=?",
                (dispatch.snapshot.assembly_id,),
            ).fetchall()
            assert cuts and all(cut == (None, None) for cut in cuts)
    cold = RolloutCheckpointSaver(case.runner.workspace / ".bkyd" / "sessions")
    for dispatch in candidates:
        frozen_candidate = cold.get_context_assembly(
            session_id, thread_id, assembly_id=dispatch.snapshot.assembly_id,
        )
        assert frozen_candidate.to_dict() == dispatch.snapshot.to_dict()
        messages, _, losses = cold.project_context_plan_to_provider(
            session_id, thread_id, frozen_candidate.as_sealed_plan(), target_format="chat_completions",
            include_runtime_notices=True, include_summaries=True,
        )
        assert not losses
        assert "历史段1：" in str([message.content for message in messages])
        assert "历史段5：" in str([message.content for message in messages])
    with session_thread_owner_scope(MutationIntentOwner(session_id, thread_id), langgraph_thread_id=thread_id):
        checkpoint = await cold.aget_tuple(build_checkpoint_config(thread_id))
        restored_messages = await acheckpoint_messages(cold, checkpoint)
    values = {**checkpoint.checkpoint["channel_values"], "messages": restored_messages}
    with cold._storage.storage.read_connection(session_id, thread_id) as connection:
        applied_candidate_id, = connection.execute(
            "SELECT candidate_id FROM context_compaction_candidates WHERE applied_view_id IS NOT NULL",
        ).fetchone()
    applied_frozen = cold._storage.compactions.read(session_id, thread_id, applied_candidate_id)
    applied_result = cold._storage.compactions.read_result(session_id, thread_id, applied_candidate_id)
    assert applied_result is not None and applied_result.text in summaries[0].summary_text
    assert tuple(ref.ref_id for ref in applied_result.coverage) == tuple(ref.ref_id for ref in applied_frozen.refs)
    applied_source_items = cold.read_canonical_items(
        session_id, thread_id, item_ids=tuple(ref.ref_id for ref in applied_frozen.refs),
    )
    applied_source_text = json.dumps([item.payload for item in applied_source_items], ensure_ascii=False)
    compacted_markers = {f"历史段{index}：" for index in range(1, 6)
                         if f"历史段{index}：" in applied_source_text}
    assert compacted_markers
    with cold._storage.storage.read_connection(session_id, thread_id) as connection:
        active_view = connection.execute(
            "SELECT branch.head_view_id FROM checkpoint_namespace_state namespace "
            "JOIN branches branch ON branch.branch_id=namespace.active_branch_id "
            "WHERE namespace.checkpoint_ns='' AND branch.status='active'",
        ).fetchone()[0]
        active_anchors = tuple(row[0] for row in connection.execute(
            "SELECT item_id FROM context_view_items WHERE view_id=? AND visible=1 AND context_selected=1 "
            "AND source_kind='canonical' ORDER BY context_ordinal", (active_view,),
        ))
    assert set(active_anchors).isdisjoint(ref.ref_id for ref in applied_frozen.refs)
    assert summaries[0].item_id in active_anchors
    # 真实 Turn 投影只需摘要预览，不应为详情页的一条消息回读其所有派生输出。
    storage = cold._storage.storage

    def forbid_body_read(*args, **kwargs):
        pytest.fail("摘要预览不应展开正文")

    with storage.open_read_snapshot(session_id, thread_id) as read, monkeypatch.context() as patch:
        patch.setattr(storage, "read_available_items", forbid_body_read)
        patch.setattr(storage, "read_items", forbid_body_read)
        detail = storage.read_turn_projections(
            read, active_view, [admission.turn_id], include=frozenset({"text"}), item_ids=(summaries[0].item_id,),
        )[admission.turn_id]
        preview, = detail["activity_items"]
        assert preview["item_id"] == summaries[0].item_id
        assert preview["text"] == summaries[0].summary_text and not preview["truncated"]
    compacted_context = await case.runner.container.message_service.get_agent_context_state(session_id, thread_id)
    assert compacted_context["compacted"] is True
    assert compacted_context["raw_message_count"] == cold.raw_message_count(
        session_id, thread_id, item_ids=active_anchors,
    )
    assert compacted_context["raw_message_count"] > len(active_anchors)
    assert all(marker not in json.dumps(case.model_requests[-1]["messages"], ensure_ascii=False)
               for marker in compacted_markers)
    root_url = f"/api/v1/sessions/{session_id}/turns/{admission.turn_id}/message-stream"
    response = await cold_message_stream_client.get(root_url + "/snapshot", params={"thread_id": thread_id})
    assert response.status_code == 200, response.text
    stream_id = response.json()["data"]["turn_stream_id"]
    response = await cold_message_stream_client.get(root_url + "/events", params={"thread_id": thread_id, "turn_stream_id": stream_id})
    assert response.status_code == 200, response.text
    records = response.json()["data"]
    # 派生调用有独立执行身份，不能把其事件塞进普通用户 Turn。
    assert {dispatch.callback_model_call_id for dispatch in candidates}.isdisjoint(
        record["model_call_id"] for record in records if record["type"] in {"model.started", "model.completed"}
    )
    assert "候选私有思考" not in json.dumps(records, ensure_ascii=False)
    assert summary_text not in json.dumps(records, ensure_ascii=False)
    phase = "successor"
    await _complete_job(case, session_id, thread_id, timeout_seconds=25)
    assert json.dumps(case.model_requests[-1]["messages"], ensure_ascii=False).count(first_summary_wire) == 1
    assert all(marker not in json.dumps(case.model_requests[-1]["messages"], ensure_ascii=False) for marker in compacted_markers)

    # 在同一 canonical history 上继续追加，再由新 Turn 发起第二次压缩。
    phase = "history"
    history_start = len(case.model_admissions)
    dispatch_start = len(case.model_dispatches)
    for _ in range(5):
        history_admissions.append(await _complete_job(case, session_id, thread_id, timeout_seconds=25))
    assert history_count == len(history_admissions) == 10
    assert case.model_admissions[history_start:] == history_admissions[5:]
    assert len({history.turn_id for history in history_admissions}) == 10
    assert len({history.execution_id for history in history_admissions}) == 10
    assert len({history.job_id for history in history_admissions}) == 10
    for history, dispatch in zip(history_admissions[5:], case.model_dispatches[dispatch_start:], strict=True):
        assert (dispatch.snapshot.session_id, dispatch.snapshot.thread_id, dispatch.snapshot.turn_id) == (
            history.session_id, history.thread_id, history.turn_id,
        ) == (session_id, thread_id, history.turn_id)
    with session_thread_owner_scope(MutationIntentOwner(session_id, thread_id), langgraph_thread_id=thread_id):
        before_second = await cold.aget_tuple(build_checkpoint_config(thread_id))
        before_second_messages = await acheckpoint_messages(cold, before_second)
    assert before_second_messages[:len(values["messages"])] == values["messages"]
    phase = "compact"
    summary_round = 2
    compaction_calls = 0
    second_start = len(case.model_admissions)
    second_admission = await _complete_job(case, session_id, thread_id, timeout_seconds=30)
    assert second_admission.turn_id != admission.turn_id and second_admission.execution_id != admission.execution_id
    assert second_admission.job_id != admission.job_id
    assert [observed for observed in case.model_admissions[second_start:] if observed.turn_id] == [second_admission, second_admission]
    all_candidates = [dispatch for dispatch in case.model_dispatches if dispatch.snapshot.selection_policy == "derived_request"]
    assert len(all_candidates) == 2 and candidate_count == 2 and compaction_calls == 2
    assert len({dispatch.snapshot.assembly_id for dispatch in all_candidates}) == 2
    assert len({dispatch.callback_model_call_id for dispatch in all_candidates}) == 2
    assert all(dispatch.snapshot.seal_binding.prefix.consumed_transition is None for dispatch in all_candidates)
    second_final = case.model_dispatches[-1].snapshot
    assert second_final.seal_binding.prefix.state.epoch.reason.value == "compaction"
    assert second_final.seal_binding.prefix.state.epoch.ordinal == final.seal_binding.prefix.state.epoch.ordinal + 1
    assert second_final.seal_binding.prefix.consumed_transition is not None
    assert second_final.seal_binding.prefix.consumed_transition.transition_id != final.seal_binding.prefix.consumed_transition.transition_id
    second_candidate_ids = {dispatch.snapshot.assembly_id for dispatch in all_candidates[1:]}
    second_requests = [payload for payload, dispatch in zip(case.model_requests, case.model_dispatches, strict=True)
                       if dispatch.snapshot.assembly_id in second_candidate_ids]
    assert len(second_requests) == 1 and all_candidates[1].snapshot.turn_id is None
    assert all(json.dumps(payload["messages"], ensure_ascii=False).count(first_summary_wire) == 1 for payload in second_requests)
    assert all("runtime-compact-2" not in json.dumps(payload["messages"], ensure_ascii=False) for payload in second_requests)
    assert all(marker not in json.dumps(payload["messages"], ensure_ascii=False) for payload in second_requests for marker in compacted_markers)
    all_summaries = [item for item in saver._storage.storage.read_items(session_id, thread_id)
                     if item.semantic_kind == "compaction_summary"]
    assert len(all_summaries) == 2 and all_summaries[0] == summaries[0]
    latest_summary = all_summaries[1]
    assert latest_summary.turn_id == second_admission.turn_id and latest_summary.turn_scope == "turn_member"
    assert second_summary_text in latest_summary.summary_text
    latest_summary_wire = json.dumps(latest_summary.summary_text, ensure_ascii=False)
    assert json.dumps(case.model_requests[-1]["messages"], ensure_ascii=False).count(latest_summary_wire) == 1
    assert latest_summary.projection_identity.projection_message_id != summaries[0].projection_identity.projection_message_id
    trigger_snapshots = [next(dispatch.snapshot for dispatch in case.model_dispatches
                              if dispatch.snapshot.turn_id == owner.turn_id and dispatch.snapshot.selection_policy != "derived_request")
                         for owner in (admission, second_admission)]
    with saver._storage.storage._connect(thread_id, session_id=session_id, read_only=True) as connection:
        transitions = connection.execute(
            "SELECT transition.transition_id,transition.status,transition.consumed_assembly_id,"
            "snapshot.source_assembly_id,snapshot.source_count,"
            "(SELECT COUNT(*) FROM checkpoint_context_source_entries AS state WHERE state.checkpoint_id=snapshot.checkpoint_id),"
            "transition.checkpoint_ns,transition.source_checkpoint_id,snapshot.session_id,snapshot.thread_id,snapshot.checkpoint_ns "
            "FROM context_epoch_transitions AS transition "
            "JOIN checkpoint_context_source_snapshots AS snapshot ON snapshot.checkpoint_id=transition.source_checkpoint_id "
            "AND snapshot.checkpoint_ns=transition.checkpoint_ns "
            "WHERE transition.reason='compaction' ORDER BY transition.rowid",
        ).fetchall()
        assert len(transitions) == 2
        for transition, applied, trigger, summary, owner in zip(
            transitions, (final, second_final), trigger_snapshots, all_summaries, (admission, second_admission), strict=True,
        ):
            assert transition[:3] == (applied.seal_binding.prefix.consumed_transition.transition_id, "consumed", applied.assembly_id)
            assert transition[3] == trigger.assembly_id
            assert transition[4] > 0 and transition[4] == transition[5]
            assert transition[6] == "" and transition[8:] == (session_id, thread_id, "")
            summary_id = summary.projection_identity.projection_message_id
            assert summary.item_id == f"item-{summary_id}"
            assert summary.payload["summary_id"] == summary_id and summary.payload["view_revision"] == transition[7]
            assert summary.producer_ref == {"producer_kind": "runtime", "producer_id": transition[7], "invocation_id": owner.execution_id}
        assert connection.execute("SELECT COUNT(*) FROM checkpoints WHERE checkpoint_kind='compaction'").fetchone() == (2,)
        selected_summaries = connection.execute(
            "SELECT item.item_id,member.context_selected FROM checkpoint_namespace_state AS namespace "
            "JOIN branches AS branch ON branch.branch_id=namespace.active_branch_id "
            "JOIN context_view_items AS member ON member.view_id=branch.head_view_id AND member.visible=1 "
            "JOIN item_catalog AS item ON item.item_id=member.item_id "
            "WHERE namespace.checkpoint_ns='' AND item.semantic_kind='compaction_summary'",
        ).fetchall()
        assert dict(selected_summaries) == {summaries[0].item_id: 0, latest_summary.item_id: 1}
    recovered = RolloutCheckpointSaver(case.runner.workspace / ".bkyd" / "sessions")
    for trigger in trigger_snapshots:
        assert recovered.get_context_assembly(session_id, thread_id, assembly_id=trigger.assembly_id).to_dict() == trigger.to_dict()
    for dispatch in all_candidates:
        frozen_candidate = recovered.get_context_assembly(session_id, thread_id, assembly_id=dispatch.snapshot.assembly_id)
        assert frozen_candidate.to_dict() == dispatch.snapshot.to_dict()
        if frozen_candidate.assembly_id in second_candidate_ids:
            messages, _, losses = recovered.project_context_plan_to_provider(
                session_id, thread_id, frozen_candidate.as_sealed_plan(), target_format="chat_completions",
                include_runtime_notices=True, include_summaries=True,
            )
            assert not losses and [message.content for message in messages].count(summaries[0].summary_text) == 1
            assert all(marker not in str(message.content) for message in messages for marker in compacted_markers)
    with session_thread_owner_scope(MutationIntentOwner(session_id, thread_id), langgraph_thread_id=thread_id):
        repeated_checkpoint = await recovered.aget_tuple(build_checkpoint_config(thread_id))
        assert (await recovered.aget_tuple(checkpoint.config)).checkpoint == checkpoint.checkpoint
        repeated_messages = await acheckpoint_messages(recovered, repeated_checkpoint)
    repeated_values = {**repeated_checkpoint.checkpoint["channel_values"], "messages": repeated_messages}
    with recovered._storage.storage.read_connection(session_id, thread_id) as connection:
        second_candidate_id, = connection.execute(
            "SELECT candidate_id FROM context_compaction_candidates WHERE applied_view_id IS NOT NULL "
            "ORDER BY rowid DESC LIMIT 1",
        ).fetchone()
    second_frozen = recovered._storage.compactions.read(session_id, thread_id, second_candidate_id)
    second_result = recovered._storage.compactions.read_result(session_id, thread_id, second_candidate_id)
    assert second_result is not None and second_result.text in latest_summary.summary_text
    assert second_result.coverage == second_frozen.refs
    second_source_items = recovered.read_canonical_items(
        session_id, thread_id, item_ids=tuple(ref.ref_id for ref in second_frozen.refs),
    )
    second_source_text = json.dumps([item.payload for item in second_source_items], ensure_ascii=False)
    repeated_markers = {f"历史段{index}：" for index in range(1, 11)
                        if f"历史段{index}：" in second_source_text}
    assert repeated_markers
    with recovered._storage.storage.read_connection(session_id, thread_id) as connection:
        active_view = connection.execute(
            "SELECT branch.head_view_id FROM checkpoint_namespace_state namespace "
            "JOIN branches branch ON branch.branch_id=namespace.active_branch_id "
            "WHERE namespace.checkpoint_ns='' AND branch.status='active'",
        ).fetchone()[0]
        active_anchors = tuple(row[0] for row in connection.execute(
            "SELECT item_id FROM context_view_items WHERE view_id=? AND visible=1 AND context_selected=1 "
            "AND source_kind='canonical' ORDER BY context_ordinal", (active_view,),
        ))
    assert set(active_anchors).isdisjoint(ref.ref_id for ref in second_frozen.refs)
    assert latest_summary.item_id in active_anchors
    assert summaries[0].item_id not in active_anchors
    latest_context = await case.runner.container.message_service.get_agent_context_state(session_id, thread_id)
    assert latest_context["compacted"] is True
    assert latest_context["raw_message_count"] == recovered.raw_message_count(
        session_id, thread_id, item_ids=active_anchors,
    )
    assert latest_context["raw_message_count"] > len(active_anchors)
    for index in range(6, 11):
        marker = f"历史段{index}："
        assert all((marker in json.dumps(payload["messages"], ensure_ascii=False)) == (marker in repeated_markers)
                   for payload in second_requests)
    assert sum(message.id == latest_summary.projection_identity.projection_message_id
               for message in repeated_values["messages"]) == 1
    assert summaries[0].projection_identity.projection_message_id not in {
        message.id for message in repeated_values["messages"]
    }
    assert all(marker not in json.dumps(case.model_requests[-1]["messages"], ensure_ascii=False)
               for marker in repeated_markers)
    root_url = f"/api/v1/sessions/{session_id}/turns/{second_admission.turn_id}/message-stream"
    response = await cold_message_stream_client.get(root_url + "/snapshot", params={"thread_id": thread_id})
    assert response.status_code == 200, response.text
    stream_id = response.json()["data"]["turn_stream_id"]
    response = await cold_message_stream_client.get(root_url + "/events", params={"thread_id": thread_id, "turn_stream_id": stream_id})
    assert response.status_code == 200, response.text
    records = response.json()["data"]
    # 派生调用有独立执行身份，不能把其事件塞进普通用户 Turn。
    assert {dispatch.callback_model_call_id for dispatch in all_candidates[1:]}.isdisjoint(
        record["model_call_id"] for record in records if record["type"] in {"model.started", "model.completed"}
    )
    assert all(text not in json.dumps(records, ensure_ascii=False) for text in ("候选私有思考", summary_text, second_summary_text))
    phase = "successor"
    await _complete_job(case, session_id, thread_id, timeout_seconds=25)
    assert json.dumps(case.model_requests[-1]["messages"], ensure_ascii=False).count(latest_summary_wire) == 1
    assert summary_text not in json.dumps(case.model_requests[-1]["messages"], ensure_ascii=False)
    assert all(marker not in json.dumps(case.model_requests[-1]["messages"], ensure_ascii=False) for marker in repeated_markers)
    forks = case.runner.container.session_context_fork_service
    point = await forks.source_point(session_id=session_id, thread_id=thread_id, mode="last_completed_turn_fork")
    fork_request = SessionForkRequest(
        # 在首条输入之前冷读子分支的独立 Checkpoint；引用型分支此时没有本地消息通道。
        idempotency_key="runtime-compacted-fork", source_uri=point.source_uri, relationship="detached",
        source_view_id=point.source_view_id, source_view_revision=point.source_view_revision,
        mode="last_completed_turn_fork", creation_kind="new_child_thread", target_container_uri=point.child_container_uri,
    )
    fork_deadline = fork_deadlines.for_operation(
        target=(f"{case.runner.container.workspace_service.workspace_id}/"
                f"{fork_request.target_container_uri}"),
        operation_key=fork_request.idempotency_key,
    )
    forked = await fork_deadline.wait(
        forks.fork(fork_request), "SessionContextForkService.fork",
    )
    assert forked.creation_kind == "new_child_thread" and forked.session.session_id == session_id
    assert forked.export_release is None or forked.export_release.state == "confirmed"
    fork_deadlines.complete(fork_deadline)
    with session_thread_owner_scope(MutationIntentOwner(session_id, forked.thread_id), langgraph_thread_id=forked.thread_id):
        fork_head = await recovered.aget_tuple(build_checkpoint_config(forked.thread_id))
        fork_messages = await acheckpoint_messages(recovered, fork_head)
    fork_values = {**fork_head.checkpoint["channel_values"], "messages": fork_messages}
    assert fork_values["messages"]
    assert [message.content for message in fork_values["messages"]].count(latest_summary.summary_text) == 1
    assert summary_text not in str([message.content for message in fork_values["messages"]])
    assert all(message.id != summaries[0].projection_identity.projection_message_id
               for message in fork_values["messages"])
    assert all(marker not in str(message.content) for message in fork_values["messages"] for marker in repeated_markers)
    context = await case.runner.container.message_service.get_agent_context_state(session_id, forked.thread_id)
    assert json.dumps(context["records"], ensure_ascii=False).count(latest_summary_wire) == 1
    assert summary_text not in json.dumps(context["records"], ensure_ascii=False)
    child_admission = await _complete_job(case, session_id, forked.thread_id, timeout_seconds=25)
    assert case.model_admissions[-1] == child_admission
    assert (child_admission.session_id, child_admission.thread_id) == (session_id, forked.thread_id)
    assert (case.model_dispatches[-1].snapshot.session_id, case.model_dispatches[-1].snapshot.thread_id,
            case.model_dispatches[-1].snapshot.turn_id) == (session_id, forked.thread_id, child_admission.turn_id)
    assert json.dumps(case.model_requests[-1]["messages"], ensure_ascii=False).count(latest_summary_wire) == 1
    assert summary_text not in json.dumps(case.model_requests[-1]["messages"], ensure_ascii=False)
    assert all(marker not in json.dumps(case.model_requests[-1]["messages"], ensure_ascii=False) for marker in repeated_markers)


@pytest.fixture
def runtime_clock(runtime_case: RuntimeCase, monkeypatch: pytest.MonkeyPatch):
    seconds = [0.0]
    monkeypatch.setattr(runtime_case.tracker, "_clock", lambda: seconds[0])
    return seconds


@pytest.mark.asyncio
async def test_real_compiler_cold_reads_idle_boundary_background_blocker_and_exact_rehydrate(
    runtime_case: RuntimeCase, runtime_clock,
):
    case = runtime_case
    container = case.runner.container
    session_id, main = await _session(case.runner)
    child = await _child(case, session_id)
    sibling = await _child(case, session_id, creation_key="runtime-sibling")
    assert case.compiled == []
    await container.session_service.get(session_id)
    from app.schemas.internal_v2.turn import TurnHistoryLoadRequest
    for thread in (main, child, sibling):
        page = await container.session_turn_history_service.load_history(session_id, TurnHistoryLoadRequest(), thread_id=thread)
        assert page.thread_id == thread
    assert case.compiled == []
    for thread in (main, main, child, child, sibling):
        await _complete_job(case, session_id, thread, timeout_seconds=20)
    assert [pair for pair, _graph, _scope in case.compiled] == [(session_id, main), (session_id, child), (session_id, sibling)]
    assert case.bindings == [DEEP_AGENT_GRAPH_BINDING] * 3
    registry = container.background_task_registry
    handle = await registry.spawn(session_id=session_id, thread_id=main, agent_id="default",
        task_id="bgt_idle-runtime", descriptor=BackgroundTaskDescriptor(
            kind="emit_system_time_messages", version=1, payload={
                "interval_seconds": 7200, "message_count": 1, "source_id": "idle-runtime",
                "started_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
            }))
    runtime_clock[0] = 1799
    await case.tracker.sweep()
    assert all(case.tracker.snapshot(session_id, thread).residency == "resident" for thread in (main, child, sibling))
    runtime_clock[0] = 1800
    await case.tracker.sweep()
    assert case.tracker.snapshot(session_id, main).residency == "resident"
    assert [blocker.kind for blocker in case.tracker.snapshot(session_id, main).blockers] == ["background_task"]
    assert all(case.tracker.snapshot(session_id, thread).residency == "cold" for thread in (child, sibling))
    assert all(scope.state == "closed" for _pair, _graph, scope in case.compiled[1:])
    await registry.cancel(session_id, handle.task_id)
    assert case.tracker.snapshot(session_id, main).blockers == ()
    runtime_clock[0] = 3599
    await case.tracker.sweep()
    assert case.tracker.snapshot(session_id, main).residency == "resident"
    runtime_clock[0] = 3600
    await case.tracker.sweep()
    assert case.tracker.snapshot(session_id, main).residency == "cold"
    assert case.compiled[0][2].state == "closed"
    await container.session_service.get(session_id)
    assert len(case.compiled) == 3
    for thread in (main, child, sibling):
        await _complete_job(case, session_id, thread, timeout_seconds=20)
    assert len(case.compiled) == 6
    assert case.bindings == [DEEP_AGENT_GRAPH_BINDING] * 6
    assert all(case.compiled[index][1] is not case.compiled[index + 3][1] for index in range(3))


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["user", "internal"])
async def test_real_job_reuses_runtime_after_background_work_blocks_idle_unload(
    runtime_case: RuntimeCase, runtime_clock, monkeypatch: pytest.MonkeyPatch,
    origin: str,
):
    case = runtime_case
    container = case.runner.container
    session_id, thread_id = await _session(case.runner)
    first = await _complete_job(case, session_id, thread_id)
    _pair, graph, scope = case.compiled[0]
    entered, proceed, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()
    close_runtime = case.tracker._close_runtime
    wait_runtime = case.tracker._wait_runtime_task

    async def held_close(*args, **kwargs):
        entered.set()
        await proceed.wait()
        await close_runtime(*args, **kwargs)

    async def observed_wait(task, state, deadline, operation):
        if operation == "admission" and task is state.runtime_unload:
            waiting.set()
        return await wait_runtime(task, state, deadline, operation)

    monkeypatch.setattr(case.tracker, "_close_runtime", held_close)
    monkeypatch.setattr(case.tracker, "_wait_runtime_task", observed_wait)
    runtime_clock[0] = 1800
    sweep = asyncio.create_task(case.tracker.sweep())
    handle = job = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        handle = await container.background_task_registry.spawn(
            session_id=session_id, thread_id=thread_id, agent_id="default",
            task_id="bgt_unload-race", descriptor=BackgroundTaskDescriptor(
                kind="emit_system_time_messages", version=1, payload={
                    "interval_seconds": 7200, "message_count": 1, "source_id": "unload-race",
                    "started_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
                },
            ),
        )
        job = await _start_job(case.runner, origin, session_id, thread_id)
        assert job.task is not None
        await asyncio.wait_for(waiting.wait(), 3)
        assert not job.task.done() and scope.state == "open"
        proceed.set()
        assert await asyncio.wait_for(sweep, 3) == ()
        await asyncio.wait_for(asyncio.shield(job.task), 20)
        assert job.status == JobStatus.completed, job.error_message
        second = case.runner.saver.execution_admission_for_job(
            session_id, thread_id=thread_id, job_id=job.job_id,
        )
        assert case.model_admissions == [first, second]
        assert first.execution_id != second.execution_id
        assert case.compiled == [((session_id, thread_id), graph, scope)]
        assert scope.state == "open" and not case.reactors[0].released
        executions, _turns, _commits = _facts(case.runner, session_id, thread_id)
        assert len(executions) == 2 and all(row[3] == "completed" for row in executions)
        snapshot = case.tracker.snapshot(session_id, thread_id)
        assert snapshot.residency == "resident"
        assert [blocker.kind for blocker in snapshot.blockers] == ["background_task"]
    finally:
        proceed.set()
        await asyncio.gather(
            sweep, *([job.task] if job is not None and job.task is not None else []),
            return_exceptions=True,
        )
        if handle is not None:
            await container.background_task_registry.cancel(session_id, handle.task_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["user", "internal"])
async def test_real_job_cancel_waits_for_pending_compile_and_releases_returned_lease(
    runtime_case: RuntimeCase,
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
):
    case = runtime_case
    service = case.runner.container.agent_execution_service
    session_id, thread_id = await _session(case.runner)
    entered, release = threading.Event(), threading.Event()
    build = service._assemble_agent

    def held_build(**kwargs):
        assert current_execution_admission() is None
        entered.set()
        if not release.wait(10):
            raise TimeoutError("真实 compiler 屏障未释放")
        return build(**kwargs)

    monkeypatch.setattr(service, "_assemble_agent", held_build)
    job = await _start_job(case.runner, origin, session_id, thread_id)
    try:
        assert await asyncio.to_thread(entered.wait, 3), job.error_message
        await case.runner.container.job_service.control(
            job.job_id, JobControlRequest(action="cancel")
        )
        await asyncio.sleep(0.08)
        await case.runner.container.job_service.control(
            job.job_id, JobControlRequest(action="cancel")
        )
        assert job.status == JobStatus.cancelling
        assert job.task is not None and not job.task.done()
        assert (
            case.runner.container.job_service._thread_current_job[(session_id, job.thread_id)]
            == job.job_id
        )
        assert case.tracker.snapshot(session_id, thread_id).residency == "loading"
    finally:
        release.set()
        assert job.task is not None
        await asyncio.wait_for(asyncio.shield(job.task), 8)
    assert job.status == JobStatus.cancelled
    snapshot = case.tracker.snapshot(session_id, thread_id)
    assert snapshot.execution_state == "idle" and snapshot.residency == "resident"
    assert len(case.compiled) == 1 and case.model_admissions == []
    executions, turns, commits = _facts(case.runner, session_id, thread_id)
    assert executions[0][3] == "cancelled"
    assert len(turns) == (1 if origin == "user" else 0)
    await service.shutdown()
    assert case.compiled[0][2].state == "closed" and case.reactors[0].released
    await asyncio.sleep(0.04)
    assert _facts(case.runner, session_id, thread_id)[2] == commits


@pytest.mark.asyncio
async def test_real_compile_failure_closes_created_reactor_and_retry_rebuilds(
    runtime_case: RuntimeCase,
    monkeypatch: pytest.MonkeyPatch,
):
    case = runtime_case
    session_id, thread_id = await _session(case.runner)
    compiler = agent_factory.create_model_call_agent
    calls = 0

    def fail_once(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("测试真实 compiler 首次失败")
        return compiler(*args, **kwargs)

    monkeypatch.setattr(agent_factory, "create_model_call_agent", fail_once)
    job = await _start_job(case.runner, "user", session_id, thread_id)
    assert job.task is not None
    await asyncio.wait_for(asyncio.shield(job.task), 8)
    assert job.status == JobStatus.failed
    assert "首次失败" in job.error_message
    assert len(case.reactors) == 1 and case.reactors[0].released
    assert case.tracker.snapshot(session_id, thread_id).generation == 0
    await _complete_job(case, session_id, thread_id)
    assert len(case.compiled) == 1 and len(case.reactors) == 2
    assert not case.reactors[1].released


@pytest.mark.asyncio
async def test_real_generation_change_waits_for_lease_and_scope_close_and_fences_reactor(
    runtime_case: RuntimeCase,
):
    case = runtime_case
    session_id, thread_id = await _session(case.runner)
    admission = _admit(case.runner, session_id, thread_id, "user")
    first = await _lease(case, admission)
    async with first:
        graph = first.runtime
        scope = case.compiled[0][2]
        entered, release = asyncio.Event(), asyncio.Event()

        async def held_close():
            entered.set()
            await release.wait()

        scope.register(held_close, label="实际 scope 关闭屏障")
        next_admission = _admit(case.runner, session_id, thread_id, "internal")
        pending = asyncio.create_task(_lease(case, next_admission, read_file=False))
        try:
            await asyncio.sleep(0)
            assert not pending.done() and not entered.is_set()
            assert first.runtime is graph and len(case.compiled) == 1
            first.release()
            await asyncio.wait_for(entered.wait(), 3)
            assert not pending.done() and not case.reactors[0].released
            release.set()
            second = await asyncio.wait_for(pending, 8)
            try:
                assert second.generation == first.generation + 1
                assert second.runtime is not graph and scope.state == "closed"
                assert case.reactors[0].released and not case.reactors[1].released
                assert case.bindings == [DEEP_AGENT_GRAPH_BINDING, DEEP_AGENT_GRAPH_BINDING]
                assert case.reactors[0].ingest_notifications() == 0
                assert (
                    case.reactors[0]._handle_event(
                        ResourceObservation("file:late", "rev-late", True)
                    )
                    == 0
                )
                assert not case.tracker.is_current_generation(
                    session_id, thread_id, first.generation
                )
            finally:
                second.release()
        finally:
            first.release()
            release.set()
            (await pending).release()


@pytest.mark.asyncio
async def test_real_scope_close_failure_remains_unloading_until_retry(
    runtime_case: RuntimeCase,
):
    case = runtime_case
    session_id, thread_id = await _session(case.runner)
    first = await _lease(case, _admit(case.runner, session_id, thread_id, "user"))
    async with first:
        scope = case.compiled[0][2]
        attempts = 0

        def fail_once():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("真实 runtime scope 释放失败")

        scope.register(fail_once, label="失败资源")
        first.release()
        admission = _admit(case.runner, session_id, thread_id, "internal")
        with pytest.raises(ExceptionGroup, match="LifetimeScope close"):
            await _lease(case, admission, read_file=False)
        tracker = case.tracker
        assert tracker.snapshot(session_id, thread_id).residency == "unloading"
        assert not tracker.is_current_generation(session_id, thread_id, first.generation)
        assert scope.state == "close_failed" and case.reactors[0].released
        second = await _lease(case, admission, read_file=False)
        async with second:
            assert attempts == 2 and scope.state == "closed"
            assert second.generation == 2 and len(case.compiled) == 2
            second.release()


@pytest.mark.asyncio
async def test_failed_compile_scope_retains_owner_until_cleanup_then_fences_late_reactor(
    runtime_case: RuntimeCase,
    monkeypatch: pytest.MonkeyPatch,
):
    case = runtime_case
    session_id, thread_id = await _session(case.runner)
    admission = _admit(case.runner, session_id, thread_id, "user")
    compiler = agent_factory.create_model_call_agent
    allow_close = threading.Event()
    compiler_calls = 0
    cleanup_calls = 0

    def failed_resource():
        nonlocal cleanup_calls
        cleanup_calls += 1
        if not allow_close.is_set():
            raise RuntimeError("失败 compiler 的资源尚不能关闭")

    def fail_once(*args, **kwargs):
        nonlocal compiler_calls
        compiler_calls += 1
        if compiler_calls == 1:
            case.build_scopes[-1].register(failed_resource, label="编译失败资源")
            raise RuntimeError("真实 compiler 与清理双失败")
        return compiler(*args, **kwargs)

    monkeypatch.setattr(agent_factory, "create_model_call_agent", fail_once)
    with pytest.raises(ExceptionGroup, match="构建与资源释放均失败") as failure:
        await _lease(case, admission)
    assert "真实 compiler" in str(failure.value.exceptions[0])
    assert "尚不能关闭" in str(failure.value.exceptions[1].exceptions[0].__cause__)
    failed_scope = case.build_scopes[0]
    state = case.tracker._states[(session_id, thread_id)]
    assert state.runtime is None and state.runtime_build_scope is failed_scope
    assert failed_scope.state == "close_failed"
    assert case.tracker.snapshot(session_id, thread_id).residency == "unloading"
    assert case.reactors[0].released and compiler_calls == 1

    with pytest.raises(ExceptionGroup, match="LifetimeScope close"):
        await asyncio.wait_for(_lease(case, admission), 3)
    assert cleanup_calls == 2 and compiler_calls == 1
    assert state.runtime_build_scope is failed_scope
    with pytest.raises(ExceptionGroup, match="ThreadRuntime owner"):
        await asyncio.wait_for(case.runner.container.agent_execution_service.shutdown(), 3)
    assert cleanup_calls == 3 and state.runtime_build_scope is failed_scope

    # shutdown 已关闭准入；使用同一 owner 的下一轮关闭重试，不重新物化。
    allow_close.set()
    await asyncio.wait_for(case.runner.container.agent_execution_service.shutdown(), 3)
    assert failed_scope.state == "closed" and state.runtime_build_scope is None
    assert compiler_calls == 1


@pytest.mark.asyncio
async def test_retry_after_failed_compile_cleanup_closes_old_scope_before_build(
    runtime_case: RuntimeCase,
    monkeypatch: pytest.MonkeyPatch,
):
    case = runtime_case
    session_id, thread_id = await _session(case.runner)
    admission = _admit(case.runner, session_id, thread_id, "user")
    compiler = agent_factory.create_model_call_agent
    order: list[str] = []
    compiler_calls = 0

    def fail_cleanup_once():
        order.append("close")
        if order.count("close") == 1:
            raise RuntimeError("旧编译 scope 首次释放失败")

    def fail_compile_once(*args, **kwargs):
        nonlocal compiler_calls
        compiler_calls += 1
        order.append("build")
        if compiler_calls == 1:
            case.build_scopes[-1].register(fail_cleanup_once, label="编译失败资源")
            raise RuntimeError("真实 compiler 首次失败")
        assert case.build_scopes[0].state == "closed"
        return compiler(*args, **kwargs)

    monkeypatch.setattr(agent_factory, "create_model_call_agent", fail_compile_once)
    with pytest.raises(ExceptionGroup, match="构建与资源释放均失败"):
        await _lease(case, admission)
    lease = await asyncio.wait_for(_lease(case, admission), 8)
    try:
        assert order == ["build", "close", "close", "build"]
        assert lease.generation == 1
        assert case.tracker.is_current_generation(session_id, thread_id, lease.generation)
        assert case.reactors[0].released and not case.reactors[1].released
        assert case.reactors[0].ingest_notifications() == 0
        assert case.reactors[0]._handle_event(ResourceObservation("file:late", "rev", True)) == 0
        assert case.build_scopes[0].state == "closed"
    finally:
        lease.release()


@pytest.mark.asyncio
async def test_worker_failure_still_closes_other_runtime_scopes_and_retains_failed_scope(
    runtime_case: RuntimeCase,
    monkeypatch: pytest.MonkeyPatch,
):
    case = runtime_case
    service = case.runner.container.agent_execution_service
    session_id, main_thread_id = await _session(case.runner)
    main = await _lease(case, _admit(case.runner, session_id, main_thread_id, "user"))
    async with main:
        child_id = await _child(case, session_id)
        child = await _lease(case, _admit(case.runner, session_id, child_id, "internal"))
        async with child:
            main.release()
            child.release()
            failed_scope, healthy_scope = (entry[2] for entry in case.compiled)
            allow_close = asyncio.Event()
            wake_worker = asyncio.Event()
            original_sleep = asyncio.sleep
            worker_failure = RuntimeError("真实 residency worker 失败")

            def held_failure():
                if not allow_close.is_set():
                    raise RuntimeError("真实 generation scope 关闭失败")

            async def worker_sleep(seconds):
                if seconds == 60:
                    await wake_worker.wait()
                    # 周期回调失败应继续重试；此处验证调度任务本身意外停止。
                    raise worker_failure
                else:
                    await original_sleep(seconds)

            failed_scope.register(held_failure, label="待重试资源")
            monkeypatch.setattr(asyncio, "sleep", worker_sleep)
            await service.start()
            worker = service._sweep_task
            assert worker is not None
            wake_worker.set()
            with pytest.raises(RuntimeError, match="真实 residency worker"):
                await asyncio.wait_for(asyncio.shield(worker), 3)
            service._check_owner_open()
            await service.start()
            assert service._sweep_task is worker
            with pytest.raises(ExceptionGroup, match="ThreadRuntime owner") as failure:
                await asyncio.wait_for(service.shutdown(), 3)
            maintenance_error = failure.value.exceptions[0]
            assert isinstance(maintenance_error, ExceptionGroup)
            task_error, = maintenance_error.exceptions
            assert isinstance(task_error, RuntimeError) and task_error.__cause__ is worker_failure
            assert worker.exception() is worker_failure
            assert failed_scope.state == "close_failed" and healthy_scope.state == "closed"
            assert case.tracker._states[(session_id, main_thread_id)].runtime.lifetime_scope is failed_scope
            healthy = case.tracker.snapshot(session_id, child_id)
            assert healthy.residency == "cold" and healthy.execution_state == "idle"
            assert all(reactor.released for reactor in case.reactors)
            allow_close.set()
            await asyncio.wait_for(service.shutdown(), 3)
            assert failed_scope.state == "closed" and service._sweep_task is None


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["user", "internal"])
@pytest.mark.parametrize("worker_stop", ["cancelled", "failed"])
async def test_stopped_residency_worker_keeps_new_jobs_available(
    runtime_case: RuntimeCase, origin: str, worker_stop: str,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
):
    case = runtime_case
    service = case.runner.container.agent_execution_service
    session_id, thread_id = await _session(case.runner)
    original_sleep = asyncio.sleep
    worker_failure = RuntimeError("真实 residency worker 意外退出")

    async def sleep(seconds):
        if seconds == 60 and asyncio.current_task() is service._sweep_task:
            raise worker_failure
        await original_sleep(seconds)

    if worker_stop == "failed":
        monkeypatch.setattr(asyncio, "sleep", sleep)
    await service.start()
    worker = service._sweep_task
    assert worker is not None
    if worker_stop == "cancelled":
        worker.cancel("模拟驻留维护任务意外取消")
    await asyncio.gather(worker, return_exceptions=True)
    if worker_stop == "cancelled":
        assert "闲置维护任务意外停止" in caplog.text and "cancelled=True" in caplog.text
    else:
        assert worker.exception() is worker_failure
        assert "真实 residency worker 意外退出" in caplog.text

    for _ in range(2):
        job = await _start_job(case.runner, origin, session_id, thread_id)
        assert job.task is not None
        await asyncio.wait_for(asyncio.shield(job.task), 8)
        assert job.status == JobStatus.completed, job.error_message
        assert job.cancellation_reason is None
    executions, turns, _commits = _facts(case.runner, session_id, thread_id)
    assert len(executions) == 2 and {execution[3] for execution in executions} == {"completed"}
    assert len(turns) == (2 if origin == "user" else 0)
    assert len(case.compiled) == 1 and len(case.model_admissions) == 2
    await service.start()
    assert service._sweep_task is worker and worker.done()
    admission = case.runner.saver.execution_admission_for_job(
        session_id, thread_id=thread_id, job_id=job.job_id,
    )
    if worker_stop == "failed":
        with pytest.raises(ExceptionGroup) as caught:
            await service.shutdown()
        maintenance_error, = caught.value.exceptions
        assert isinstance(maintenance_error, ExceptionGroup)
        task_error, = maintenance_error.exceptions
        assert isinstance(task_error, RuntimeError) and task_error.__cause__ is worker_failure
        await service.shutdown()
    else:
        await service.shutdown()
    with pytest.raises(RuntimeError, match="owner 正在关闭"):
        await _lease(case, admission)


@pytest.mark.asyncio
async def test_real_turn_close_failure_releases_lease_after_error_and_shutdown_ends(
    runtime_case: RuntimeCase,
    monkeypatch: pytest.MonkeyPatch,
):
    case = runtime_case
    service = case.runner.container.agent_execution_service
    session_id, thread_id = await _session(case.runner)
    entered, release = asyncio.Event(), asyncio.Event()
    registry = service.execution_scope_registry
    create = registry.create
    scopes = []
    settlements: list[asyncio.Event] = []
    run_execution = service.run_execution
    cleanup_calls = 0

    async def held_cleanup():
        nonlocal cleanup_calls
        cleanup_calls += 1
        if cleanup_calls == 1:
            entered.set()
            await release.wait()
            raise RuntimeError("真实 Turn.close 资源失败")

    def create_scope(turn_stream_id):
        scope = create(turn_stream_id)
        scope.register_cleanup(held_cleanup)
        scopes.append(scope)
        return scope

    async def observe_execution(*args, **kwargs):
        settlements.append(kwargs["protected_operations_settled"])
        return await run_execution(*args, **kwargs)

    monkeypatch.setattr(registry, "create", create_scope)
    monkeypatch.setattr(service, "run_execution", observe_execution)
    job = await _start_job(case.runner, "user", session_id, thread_id)
    shutdown_task = None
    try:
        await asyncio.wait_for(entered.wait(), 8)
        assert job.task is not None and not job.task.done()
        assert len(settlements) == 1 and not settlements[0].is_set()
        assert case.tracker.snapshot(session_id, thread_id).execution_state == "active"
        assert case.compiled[0][2].state == "open"
        shutdown_task = asyncio.create_task(service.shutdown())
        await asyncio.sleep(0)
        assert not shutdown_task.done()
    finally:
        release.set()
        assert job.task is not None
        await asyncio.wait_for(asyncio.shield(job.task), 8)
        if shutdown_task is not None:
            await asyncio.wait_for(shutdown_task, 3)
    assert job.status == JobStatus.failed and "LifetimeScope close" in job.error_message
    assert settlements[0].is_set()
    assert case.tracker.snapshot(session_id, thread_id).execution_state == "idle"
    assert case.compiled[0][2].state == "closed" and case.reactors[0].released
    assert scopes[0]._lifetime_scope.state == "close_failed"
    await scopes[0].close()


@pytest.mark.asyncio
async def test_real_compiler_uses_mcp_publication_for_tools_and_resource_context(
    runtime_case: RuntimeCase,
):
    case = runtime_case
    owner = case.runner.container.mcp_catalog_owner
    publication = owner.publication_snapshot()
    session_id, thread_id = await _session(case.runner)
    await _complete_job(case, session_id, thread_id)
    assert len(case.compiled) == len(case.model_dispatches) == 1
    catalog = case.resource_registries[0].snapshot(MCP_TOOL_CATALOG_RESOURCE_ID)
    assert dict(catalog.source_lineage)[MCP_OWNER_CATALOG_SOURCE_ID] == publication.binding_ref.catalog_revision
    assert catalog.generation == publication.binding_ref.generation


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime_case", ["lifespan"], indirect=True)
async def test_lifespan_starts_cold_worker_and_closes_runtime_before_resource_platform(
    runtime_case: RuntimeCase,
    monkeypatch: pytest.MonkeyPatch,
):
    from app import main
    from tests.integration.backend.sessions.test_navigation_worker_lifespan import (
        _isolate_non_navigation_services,
    )

    case = runtime_case
    container = case.runner.container
    service = container.agent_execution_service
    session_id, thread_id = await _session(case.runner)
    start, shutdown = service.start, service.shutdown
    mcp_start, mcp_shutdown = container.mcp_catalog_owner.start, container.mcp_catalog_owner.shutdown
    registry_start = container.workspace_file_resource_registry.start
    config_start, config_close = container.config_service.start_watching, container.config_service.close
    platform_type = type(container.resource_platform)
    close_resources = platform_type.close
    job_drain = container.job_service.drain_finalizations
    mount = container.team_lifecycle._mount
    order: list[str] = []
    recovery_entered = asyncio.Event()
    fail_recovery = asyncio.Event()

    async def recover_team():
        recovery_entered.set()
        await fail_recovery.wait()
        raise OSError("团队账本读取失败")

    async def drain_jobs():
        await job_drain()
        order.append("jobs-drained")

    def mount_with_failed_recovery(*args):
        plugin, settle = mount(*args)
        fanout_stop = plugin.fanout.stop

        async def stop_fanout():
            assert order == []
            await fanout_stop()
            assert plugin.fanout._worker is None
            order.append("failed-fanout-released")

        lifespan_patch.setattr(plugin.fanout, "_recover", recover_team)
        lifespan_patch.setattr(plugin.fanout, "stop", stop_fanout)
        return plugin, settle

    async def close_runtime():
        assert order == ["failed-fanout-released", "jobs-drained"]
        order.append("runtime")
        await shutdown()

    async def close_platform(platform):
        assert platform is container.resource_platform
        assert service._sweep_task is None
        assert case.compiled[0][2].state == "closed" and case.reactors[0].released
        order.append("resource-platform")
        await close_resources(platform)

    with monkeypatch.context() as lifespan_patch:
        _isolate_non_navigation_services(container, lifespan_patch)
        lifespan_patch.setattr(service, "start", start)
        lifespan_patch.setattr(service, "shutdown", close_runtime)
        lifespan_patch.setattr(container.job_service, "drain_finalizations", drain_jobs)
        lifespan_patch.setattr(container.team_lifecycle, "_mount", mount_with_failed_recovery)
        # 生命周期用例由同一 lifespan 初始化配置资源并收尾，不能跳过 Skill source 激活。
        lifespan_patch.setattr(container.config_service, "start_watching", config_start)
        lifespan_patch.setattr(container.config_service, "close", config_close)
        lifespan_patch.setattr(container.mcp_catalog_owner, "start", mcp_start)
        lifespan_patch.setattr(container.mcp_catalog_owner, "shutdown", mcp_shutdown)
        lifespan_patch.setattr(container.workspace_file_resource_registry, "start", registry_start)
        lifespan_patch.setattr(platform_type, "close", close_platform)
        lifespan_patch.setattr(main, "configure_application_logging", lambda **_: None)
        lifespan_patch.setattr(main, "_model_stream_controller", None)
        async with main.lifespan(main.app) as _main_lifespan_state:
            await _main_lifespan_state["after_http_startup"]()
            await asyncio.wait_for(recovery_entered.wait(), 5)
            assert service._sweep_task is not None and not service._sweep_task.done()
            assert case.tracker.snapshot(session_id, thread_id).residency == "cold"
            assert case.tracker.snapshot(session_id, thread_id).generation == 0
            assert case.compiled == [] and case.model_admissions == []
            assert container.team_service is None
            await _complete_job(case, session_id, thread_id)
            fail_recovery.set()
            await container.team_lifecycle._transition
            assert container.team_service is None and container.team_plugin is None
            assert container.team_plugin_status() == ("failed", "团队账本读取失败")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test",
                                         headers={"X-Local-Token": "local-dev-token"}) as client:
                route = f"/api/v1/workspaces/{container.workspace_id}"
                response = await client.post(f"{route}/sessions/{session_id}/teams", json={"name": "恢复失败后"})
                assert response.status_code == 409 and "团队账本读取失败" in response.json()["detail"], response.text
                response = await client.get(f"{route}/sessions/{session_id}/teams")
                assert response.status_code == 200 and response.json()["data"]["items"] == [], response.text
            await _complete_job(case, session_id, thread_id)
            assert len(case.model_requests) == 2
    assert order == ["failed-fanout-released", "jobs-drained", "runtime", "resource-platform"]
    assert main.app.state.workspace_container_registry is None


@pytest.mark.asyncio
async def test_real_runner_refreshes_tracked_skill_in_same_generation_and_stops_publication(
    runtime_case: RuntimeCase,
):
    case = runtime_case
    skill_name = "runtime-resident-skill"
    old_body, new_body, late_body = (
        "同代 Skill 正文 V1 Ω\n", "同代 Skill 正文 V2 é\n", "关闭后 Skill 正文 V3\n",
    )
    frontmatter = f"---\nname: {skill_name}\ndescription: 同代自动刷新\n---\n"
    skill_file = case.runner.workspace / ".bkyd" / "skills" / skill_name / "SKILL.md"
    skill_file.parent.mkdir(parents=True, exist_ok=True)
    skill_file.write_text(frontmatter + old_body, encoding="utf-8", newline="")
    provider_call_id = "call_runtime_resident_skill"

    def model_reply(_payload):
        if len(case.model_requests) == 1:
            return [
                {"choices": [{
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [{
                            "index": 0, "id": provider_call_id, "type": "function",
                            "function": {
                                "name": "skill_load",
                                "arguments": json.dumps({"name": skill_name, "mode": "tracked"}),
                            },
                        }],
                    },
                }]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            ]
        return [
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "同代刷新回复"}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]

    case.response_chunks = model_reply
    session_id, thread_id = await _session(case.runner)
    file_registry = case.runner.container.workspace_file_resource_registry
    subscribers_before = set(file_registry.observation_channel.subscriber_ids)
    first = await _complete_job(case, session_id, thread_id, timeout_seconds=25)
    assert len(case.model_requests) == 2 and len(case.compiled) == 1
    pair, graph, scope = case.compiled[0]
    registry = case.resource_registries[0]
    generation = case.tracker.snapshot(session_id, thread_id).generation
    activation_id = f"skill-entry:workspace:{skill_name}:activation"
    metadata_id = f"skill-entry:workspace:{skill_name}:metadata"
    catalog_id = "skill-entry:workspace:catalog:catalog"
    original_catalog = registry.snapshot(catalog_id)
    original_activation = registry.snapshot(activation_id)
    original_metadata = registry.snapshot(metadata_id)
    uri = original_activation.display_uri
    assert uri is not None
    original_source = file_registry.snapshot(uri)
    assert original_source.content == frontmatter + old_body
    assert scope.state == "open" and pair == (session_id, thread_id)
    # Skill 由 execution catalog 唯一发布，CSM reactor 不重复订阅 Skill 来源。
    assert len(set(file_registry.observation_channel.subscriber_ids) - subscribers_before) == 1
    publication_tasks = [
        task for task in asyncio.all_tasks()
        if task.get_name() == f"backyard-skill-catalog:{scope.name}"
    ]
    assert len(publication_tasks) == 1
    first_dispatch = case.model_dispatches[0]
    frozen, model_call_id = case.runner.saver.load_tool_call_resource_activation(
        session_id, thread_id=thread_id,
        tool_call_id=f"{first_dispatch.callback_model_call_id}:tool-call:{provider_call_id}",
    )
    assert model_call_id == first_dispatch.callback_model_call_id

    async def wait_for_source(content: str):
        # 仅等既有共享 watcher 接受真实文件变化；不手工 refresh 或重建 catalog。
        async with asyncio.timeout(6):
            while True:
                source = file_registry.snapshot(uri)
                if source.available and source.content == content:
                    return source
                await asyncio.sleep(0.02)

    invalid_content = f"---\nname: {skill_name}\n---\n非法 metadata 不得替代 V1\n"
    skill_file.write_text(invalid_content, encoding="utf-8", newline="")
    invalid_source = await wait_for_source(invalid_content)
    async with asyncio.timeout(3):
        while registry.snapshot(catalog_id).available:
            await asyncio.sleep(0.02)
    unavailable_catalog = registry.snapshot(catalog_id)
    assert unavailable_catalog.error is not None and "description" in unavailable_catalog.error
    assert unavailable_catalog.payload is None
    assert unavailable_catalog.retained_revision == original_catalog.revision
    assert registry.last_valid_snapshot(catalog_id) == original_catalog
    unavailable_activation = registry.snapshot(activation_id)
    assert not unavailable_activation.available and unavailable_activation.payload is None
    assert unavailable_activation.retained_revision == original_activation.revision
    assert registry.last_valid_snapshot(activation_id) == original_activation
    unavailable_metadata = registry.snapshot(metadata_id)
    assert not unavailable_metadata.available and unavailable_metadata.payload is None
    assert unavailable_metadata.retained_revision == original_metadata.revision
    assert registry.last_valid_snapshot(metadata_id) == original_metadata
    assert invalid_source.revision != original_source.revision

    skill_file.write_text(frontmatter + new_body, encoding="utf-8", newline="")
    accepted = await wait_for_source(frontmatter + new_body)
    async with asyncio.timeout(3):
        while (
            not registry.snapshot(catalog_id).available
            or registry.snapshot(activation_id).payload != {"body": new_body}
        ):
            await asyncio.sleep(0.02)
    activation = registry.snapshot(activation_id)
    assert activation.revision != original_activation.revision
    assert activation.source_lineage == registry.snapshot(metadata_id).source_lineage == (
        (f"skill-source:workspace:{skill_name}", accepted.revision),
    )
    live_catalog = registry.snapshot(catalog_id)
    assert live_catalog.revision != original_catalog.revision
    entry = next(item for item in live_catalog.payload["entries"] if item["name"] == skill_name)
    assert entry["activation_revision"] == activation.revision
    assert entry["metadata_revision"] == registry.snapshot(metadata_id).revision

    second = await _complete_job(case, session_id, thread_id, timeout_seconds=25)
    assert first.execution_id != second.execution_id and first.turn_id != second.turn_id
    assert case.compiled == [(pair, graph, scope)]
    assert case.resource_registries == [registry] and scope.state == "open"
    assert case.tracker.snapshot(session_id, thread_id).generation == generation
    assert case.model_admissions == [first, first, second]
    assert len(case.model_requests) == 3
    assert "同代 Skill 正文 V1 Ω" in json.dumps(case.model_requests[1]["messages"], ensure_ascii=False)
    assert "同代 Skill 正文 V2 é" not in json.dumps(case.model_requests[1]["messages"], ensure_ascii=False)
    assert "同代 Skill 正文 V2 é" in json.dumps(case.model_requests[2]["messages"], ensure_ascii=False)

    # 原工具仍从第一次请求的 durable activation 恢复 V1，与 live V2 彻底隔离。
    restarted = RolloutCheckpointSaver(case.runner.workspace / ".bkyd" / "sessions")
    restored, restored_model_call_id = restarted.load_tool_call_resource_activation(
        session_id, thread_id=thread_id,
        tool_call_id=f"{model_call_id}:tool-call:{provider_call_id}",
    )
    assert restored == frozen and restored_model_call_id == model_call_id
    frozen_catalog = skill_catalog_from_activation(
        restored, lambda snapshot, binding: restarted.read_resource_activation_payload(
            snapshot, binding, storage_owner=(session_id, thread_id),
        ),
    )
    assert frozen_catalog is not None
    assert frozen_catalog.entries[skill_name].body == old_body
    assert frozen_catalog.entries[skill_name].activation_revision == original_activation.revision
    assert frozen_catalog.catalog_revision == original_catalog.revision
    receipt = next(
        json.loads(message["content"])["result"] for message in case.model_requests[1]["messages"]
        if message.get("role") == "tool" and json.loads(message["content"])["result"].get("name") == skill_name
    )
    assert receipt["status"] == "loaded" and receipt["tracked"] is True
    assert receipt["revision"] == original_activation.revision

    # 当前 V2 已封存，旧 Skill 工具结果仍在历史中，原 V1 整批激活应能回收。
    now = datetime.now(UTC)
    restarted.retire_settled_request_replays(session_id, thread_id, now=now)
    restarted.retire_settled_resource_activations(session_id, thread_id)
    restarted.gc_context_plan_details(session_id, thread_id, expired_before=now, checkpoint_ns=None)
    with restarted._storage.storage.read_connection(session_id, thread_id) as connection:
        assert connection.execute(
            "SELECT payload_retired FROM resource_activation_snapshots WHERE activation_snapshot_id=?",
            (frozen.activation_snapshot_id,),
        ).fetchone() == (1,)
        assert connection.execute(
            "SELECT 1 FROM resource_activation_bindings WHERE activation_snapshot_id=?",
            (frozen.activation_snapshot_id,),
        ).fetchone() is None

    await case.tracker.close(session_id=session_id)
    assert scope.state == "closed" and publication_tasks[0].done()
    assert set(file_registry.observation_channel.subscriber_ids) == subscribers_before
    registry_after_close = registry.capture()
    skill_file.write_text(frontmatter + late_body, encoding="utf-8", newline="")
    late_source = await wait_for_source(frontmatter + late_body)
    assert late_source.revision != accepted.revision
    await asyncio.sleep(0)
    assert registry.capture() == registry_after_close
    assert registry.snapshot(activation_id) == activation


@pytest.fixture
async def skill_untrack_client(runtime_case: RuntimeCase):
    """通过真实 HTTP handler 和服务停止当前 runner 的 Skill 追踪。"""
    container = runtime_case.runner.container
    application = FastAPI()
    application.include_router(sessions_api.router, prefix="/api/v1")
    application.dependency_overrides[get_session_skill_untrack_service] = lambda: container.session_skill_untrack_service
    application.dependency_overrides[verify_local_token] = lambda: "local-test"
    application.dependency_overrides[get_request_id] = lambda: "request-skill-tracking"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://test") as client:
        yield client


@pytest.fixture
async def gateway_skill_publication(runtime_case: RuntimeCase):
    """真实 raw 文件 owner 与传输协议桩；真实 Gateway 进程另由闭环用例验证。"""
    owner = GatewaySkillSourceOwner(
        gateway_id=COMPACTION_GATEWAY_ID, skills_root=get_backyard_home() / "skills",
    )
    await owner.start()
    source = runtime_case.runner.container.resource_platform.gateway_skill_sources
    assert source is not None
    independent_requests = 0

    async def handle(request: httpx.Request) -> httpx.Response:
        nonlocal independent_requests
        request_id = request.headers.get("X-Request-ID")
        if request_id is None:
            # 真实 Gateway 的 TraceMiddleware 为独立轮询创建 ID；协议桩显式模拟此边界。
            independent_requests += 1
            request_id = f"gateway-skill-fixture-poll-{independent_requests}"
        workspace_id = runtime_case.runner.container.workspace_id
        endpoint = f"/api/gateway/skill-source-connections/{owner.gateway_id}/workspaces/{workspace_id}"
        if request.method == "POST" and request.url.path == endpoint + "/publications/wait":
            publication = await owner.wait_for_publication(
                GatewaySkillPublicationRequest.model_validate_json(request.content), workspace_id=workspace_id,
            )
            return httpx.Response(200, json={
                "code": 0, "request_id": request_id, "data": publication.model_dump(mode="json"),
            }, headers={"X-Request-ID": request_id})
        assert request.method == "GET" and request.url.path == endpoint, request.url
        snapshot = owner.snapshot(workspace_id=workspace_id)
        etag = '"' + snapshot.revision + '"'
        headers = {"ETag": etag, "X-Request-ID": request_id}
        if request.headers.get("If-None-Match") == etag:
            return httpx.Response(304, headers=headers)
        return httpx.Response(200, json={
            "code": 0, "request_id": request_id, "data": snapshot.model_dump(mode="json"),
        }, headers=headers)

    source._state(COMPACTION_GATEWAY_ID).client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    try:
        yield source
    finally:
        await source.close()
        await owner.close()


@pytest.mark.asyncio
async def test_real_runner_discovers_skill_overrides_and_downgrades_without_rebinding_tracked_source(
    runtime_case: RuntimeCase,
    skill_untrack_client: httpx.AsyncClient,
    gateway_skill_publication,
):
    case = runtime_case
    source = gateway_skill_publication
    name = "runtime-directory-skill"
    gateway_id = "gateway_0123456789abcdef0123456789abcdef"
    gateway_body = "Gateway 原 tracked 正文 G1\n"
    gateway_updated = "Gateway 被覆盖后继续跟踪 G2\n"
    workspace_body = "Workspace 新高层正文 W1\n"
    frontmatter = f"---\nname: {name}\ndescription: 目录动态发现\n---\n"
    workspace_root = case.runner.workspace / ".bkyd" / "skills"
    gateway_file = get_backyard_home() / "skills" / name / "SKILL.md"
    workspace_file = workspace_root / name / "SKILL.md"
    extra_name = "runtime-new-entry"
    extra_file = workspace_root / extra_name / "SKILL.md"

    def model_reply(_payload):
        request_number = len(case.model_requests)
        if request_number == 2:
            return [
                {"choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [{
                    "index": 0, "id": f"call_directory_skill_{request_number}", "type": "function",
                    "function": {"name": "skill_load", "arguments": json.dumps({"name": name, "mode": "tracked"})},
                }]}}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            ]
        return [
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "目录变化后真实回复"}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]

    case.response_chunks = model_reply
    session_id, thread_id = await _session(case.runner)
    file_registry = case.runner.container.workspace_file_resource_registry
    catalog_id = "skill-entry:workspace:catalog:catalog"
    gateway_uri = f"backyard://gateway/{gateway_id}/resources/skills/{name}/SKILL.md"
    gateway_request_number = 0

    async def complete_with_gateway():
        nonlocal gateway_request_number
        gateway_request_number += 1
        token = set_current_gateway_id(gateway_id)
        request_token = set_current_request_id(f"skill-directory-request-{session_id}-{gateway_request_number}")
        try:
            return await _complete_job(case, session_id, thread_id, timeout_seconds=25)
        finally:
            reset_current_request_id(request_token)
            reset_current_gateway_id(token)

    # 首次编译时 Gateway skills 根尚不存在；后续新建也必须被现有共享 watcher 接受。
    first = await complete_with_gateway()
    assert len(case.model_requests) == 1
    registry = case.resource_registries[0]
    pair, graph, scope = case.compiled[0]
    generation = case.tracker.snapshot(session_id, thread_id).generation
    directories = case.skill_catalogs[0].directory_ids
    initial_workspace_directory = file_registry.skill_directory_snapshot(directories["workspace"])
    initial_gateway_directory = source.snapshot(gateway_id=gateway_id)
    assert initial_workspace_directory.entries == initial_gateway_directory.entries == ()

    def assert_dispatch_source(resource_id: str, source_revision: str | None):
        assert source_revision is not None
        activation = registry.snapshot(resource_id)
        assert activation.source_lineage == ((f"gateway-skill-source:{gateway_id}:{name}", source_revision),)
        assembly = case.model_dispatches[-1].snapshot
        frozen = case.runner.saver.load_sealed_resource_activation(
            session_id, thread_id=thread_id, assembly_id=assembly.assembly_id,
            model_call_id=assembly.model_call_id,
        )
        ref = next(binding for binding in frozen.bindings if binding.resource_id == resource_id)
        assert ref.revision == activation.revision and ref.display_uri == activation.display_uri
        assert case.runner.saver.read_resource_activation_payload(
            frozen, ref, storage_owner=(session_id, thread_id),
        ) == activation.payload

    async def wait_for_layer(expected_layer: str, *, extra: bool):
        async with asyncio.timeout(6):
            while True:
                snapshot = registry.snapshot(catalog_id)
                if snapshot.available:
                    entries = {item["name"]: item for item in snapshot.payload["entries"]}
                    if name in entries and entries[name]["layer"] == expected_layer and (extra_name in entries) == extra:
                        return snapshot
                await asyncio.sleep(0.02)

    gateway_file.parent.mkdir(parents=True, exist_ok=True)
    gateway_file.write_text(frontmatter + gateway_body, encoding="utf-8", newline="")
    await wait_for_layer("gateway", extra=False)
    accepted_gateway_directory = source.snapshot(gateway_id=gateway_id)
    assert accepted_gateway_directory.revision != initial_gateway_directory.revision
    assert [entry.display_uri for entry in accepted_gateway_directory.entries] == [gateway_uri]
    # 第二个 admission 显式加载真正新发现的 Gateway entry。
    second = await complete_with_gateway()
    assert first.execution_id != second.execution_id
    assert len(case.model_requests) == 3
    assert gateway_body.strip() in json.dumps(case.model_requests[2]["messages"], ensure_ascii=False)
    assert_dispatch_source(f"skill-entry:gateway:{gateway_id}:{name}:activation", next(entry.revision for entry in source.snapshot(gateway_id=gateway_id).entries if entry.name == name))

    workspace_file.parent.mkdir(parents=True, exist_ok=True)
    workspace_file.write_text(frontmatter + workspace_body, encoding="utf-8", newline="")
    extra_file.parent.mkdir(parents=True, exist_ok=True)
    extra_file.write_text(
        f"---\nname: {extra_name}\ndescription: 新增独立条目\n---\n新增独立正文\n", encoding="utf-8",
    )
    await wait_for_layer("workspace", extra=True)
    accepted_workspace_directory = file_registry.skill_directory_snapshot(directories["workspace"])
    assert {entry.name for entry in accepted_workspace_directory.entries} == {name, extra_name}
    assert accepted_workspace_directory.revision != initial_workspace_directory.revision
    gateway_file.write_text(frontmatter + gateway_updated, encoding="utf-8", newline="")
    async with asyncio.timeout(6):
        while registry.snapshot(f"skill-entry:gateway:{gateway_id}:{name}:activation").payload != {"body": gateway_updated}:
            await asyncio.sleep(0.02)
    await complete_with_gateway()
    overridden_request = json.dumps(case.model_requests[-1]["messages"], ensure_ascii=False)
    assert gateway_updated.strip() in overridden_request
    assert workspace_body.strip() not in overridden_request
    assert_dispatch_source(f"skill-entry:gateway:{gateway_id}:{name}:activation", next(entry.revision for entry in source.snapshot(gateway_id=gateway_id).entries if entry.name == name))
    state = case.runner.saver.load_context_source_control_states(ContextSourceOwnerKey(session_id, thread_id))
    tracked = [item for item in state if item.source_kind == "skill" and item.tracking_status == "tracked"]
    assert [item.source_id for item in tracked] == [f"skill:skill-entry:gateway:{gateway_id}:{name}"]

    workspace_file.unlink()
    extra_file.unlink()
    await wait_for_layer("gateway", extra=False)
    assert file_registry.skill_directory_snapshot(directories["workspace"]).revision == initial_workspace_directory.revision
    assert f"skill-entry:workspace:{name}:activation" not in {item.resource_id for item in registry.snapshots()}
    await complete_with_gateway()
    assert gateway_updated.strip() in json.dumps(case.model_requests[-1]["messages"], ensure_ascii=False)
    assert case.compiled == [(pair, graph, scope)] and scope.state == "open"
    assert case.tracker.snapshot(session_id, thread_id).generation == generation

    # 高层再次出现后删除原 tracked 来源，不能自动改绑到仍存在的高层 entry。
    workspace_file.write_text(frontmatter + workspace_body, encoding="utf-8", newline="")
    await wait_for_layer("workspace", extra=False)
    gateway_file.unlink()
    async with asyncio.timeout(6):
        while (
            source.snapshot(gateway_id=gateway_id).entries
            or f"skill-entry:gateway:{gateway_id}:{name}:activation" in {item.resource_id for item in registry.snapshots()}
        ):
            await asyncio.sleep(0.02)
    await wait_for_layer("workspace", extra=False)
    before_failure = len(case.model_requests)
    token = set_current_gateway_id(gateway_id)
    request_token = set_current_request_id(f"skill-directory-rejected-request-{session_id}")
    try:
        job = await _start_job(case.runner, "user", session_id, thread_id)
    finally:
        reset_current_request_id(request_token)
        reset_current_gateway_id(token)
    assert job.task is not None
    await asyncio.wait_for(asyncio.shield(job.task), 25)
    assert job.status == JobStatus.failed and "tracked-source-unavailable" in job.error_message
    assert len(case.model_requests) == before_failure
    assert not source.snapshot(gateway_id=gateway_id).entries
    with pytest.raises(KeyError, match="尚未注册"):
        file_registry.snapshot(gateway_uri)

    # 用户通过已有受信入口停止原 tracking，无需恢复已删除来源即可继续真实请求。
    response = await skill_untrack_client.post(
        f"/api/v1/sessions/{session_id}/threads/{thread_id}/skills/untrack", json={"name": name},
    )
    assert response.status_code == 200
    receipt = response.json()["data"]
    assert receipt["status"] == "loaded" and receipt["tracked"] is False and receipt["error"] is None
    control_states = case.runner.saver.load_context_source_control_states(ContextSourceOwnerKey(session_id, thread_id))
    assert next(item for item in control_states if item.source_id == f"skill:skill-entry:gateway:{gateway_id}:{name}").tracking_status == "untracked"
    await complete_with_gateway()
    assert len(case.model_requests) == before_failure + 1
    assert case.compiled == [(pair, graph, scope)] and scope.state == "open"
    assert case.tracker.snapshot(session_id, thread_id).generation == generation


@pytest.mark.asyncio
async def test_real_runner_skill_tool_consumes_frozen_provenance_after_live_refresh_and_restart(
    runtime_case: RuntimeCase,
    monkeypatch: pytest.MonkeyPatch,
):
    case = runtime_case
    skill_name = "runtime-frozen-skill"
    old_body = "冻结 Skill 正文 Ω 001  \n保留 é 与 e\u0301。\n"
    new_body = "当前 live Skill 正文 Ω 002\n"
    frontmatter = f"---\nname: {skill_name}\ndescription: 真实工具冻结归属\n---\n"
    skill_file = case.runner.workspace / ".bkyd" / "skills" / skill_name / "SKILL.md"
    skill_file.parent.mkdir(parents=True, exist_ok=True)
    skill_file.write_text(frontmatter + old_body, encoding="utf-8", newline="")
    session_id, thread_id = await _session(case.runner)
    provider_call_id = "call_runtime_frozen_skill"
    tools: list[BaseTool] = []
    middlewares: list[ToolInvocationContextMiddleware] = []
    model_starts: list[str] = []
    resolutions: list[tuple[str, ResourceActivationSnapshotRef, str]] = []
    live_catalogs = []
    create_agent = agent_factory.create_model_call_agent
    register_start = ExecutionModelCallAdapter.register
    resolve_activation = case.runner.saver.load_tool_call_resource_activation
    wrap_tool = ToolInvocationContextMiddleware.awrap_tool_call

    def record_agent(*args, **kwargs):
        tools.extend(tool for tool in kwargs["tools"] if tool.name == "skill_load")
        middlewares.extend(
            item for item in kwargs["middleware"]
            if isinstance(item, ToolInvocationContextMiddleware)
        )
        return create_agent(*args, **kwargs)

    async def record_model_start(adapter, model_call_id, attempt, model):
        result = await register_start(adapter, model_call_id, attempt, model)
        model_starts.append(model_call_id)
        return result

    borrowed_snapshots = []

    def record_resolution(
        owner_session_id, *, thread_id, tool_call_id, model_call_id=None,
        checkpoint_ns="", read_snapshot=None,
    ):
        assert read_snapshot is not None and read_snapshot.connection.in_transaction
        borrowed_snapshots.append(read_snapshot)
        snapshot, resolved_model_call_id = resolve_activation(
            owner_session_id, thread_id=thread_id, tool_call_id=tool_call_id,
            model_call_id=model_call_id, checkpoint_ns=checkpoint_ns, read_snapshot=read_snapshot,
        )
        assert model_call_id == resolved_model_call_id
        resolutions.append((tool_call_id, snapshot, resolved_model_call_id))
        return snapshot, resolved_model_call_id

    def forbid_live(*_args, **_kwargs):
        raise AssertionError("skill_load 不得读取当前 Registry/catalog")

    async def audit_skill_tool(middleware, request, handler):
        if request.tool_call.get("name") != "skill_load":
            return await wrap_tool(middleware, request, handler)
        # 只封住工具消费阶段的 live 读取；durable detail 完整性读取保持真实。
        with monkeypatch.context() as tool_patch:
            for name in ("capture", "snapshots", "snapshot", "last_valid_snapshot", "latest_revision"):
                tool_patch.setattr(case.resource_registries[0], name, forbid_live)
            return await wrap_tool(middleware, request, handler)

    def model_reply(_payload):
        call_number = len(case.model_requests)
        if call_number <= 2:
            chunks = [
                {"choices": [{
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [{
                            "index": 0, "id": provider_call_id, "type": "function",
                            "function": {
                                "name": "skill_load",
                                "arguments": json.dumps({"name": skill_name, "mode": "snapshot"}),
                            },
                        }],
                    },
                }]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            ]
            if call_number == 1:
                # 调用已由真实 Provider 生成；在真实工具消费前发布不同的 live 正文。
                skill_file.write_text(frontmatter + new_body, encoding="utf-8", newline="")
                activation_descriptor = case.resource_registries[0].descriptor(
                    f"skill-entry:workspace:{skill_name}:activation"
                )
                assert activation_descriptor.display_uri is not None
                file_registry = case.runner.container.workspace_file_resource_registry
                file_registry.refresh(activation_descriptor.display_uri)
                live_catalogs.append(build_workspace_skill_catalog(
                    case.runner.workspace,
                    registry=case.resource_registries[0],
                    file_registry=file_registry,
                    bundled_skill_groups=case.runner.container.config_service.get_bundled_skill_groups(),
                ))
                assert live_catalogs[0].activation_bodies[skill_name] == new_body
            return chunks
        return [
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "冻结正文消费完成"}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]

    monkeypatch.setattr(agent_factory, "create_model_call_agent", record_agent)
    monkeypatch.setattr(ExecutionModelCallAdapter, "register", record_model_start)
    monkeypatch.setattr(case.runner.saver, "load_tool_call_resource_activation", record_resolution)
    monkeypatch.setattr(ToolInvocationContextMiddleware, "awrap_tool_call", audit_skill_tool)
    case.response_chunks = model_reply
    # 三次真实模型调用的持久化收口实测约 10.4s，仅本新增场景使用独立等待预算。
    admission = await _complete_job(case, session_id, thread_id, timeout_seconds=20)

    assert len(case.compiled) == 1 and len(tools) == len(middlewares) == 1
    assert len(case.model_requests) == len(case.model_dispatches) == 3
    callback_ids = [dispatch.callback_model_call_id for dispatch in case.model_dispatches]
    assert len(set(callback_ids)) == 3 and model_starts == callback_ids
    for dispatch in case.model_dispatches:
        assert str(UUID(dispatch.callback_model_call_id)) == dispatch.callback_model_call_id
        assert dispatch.snapshot.model_call_id == dispatch.callback_model_call_id
        assert dispatch.snapshot.execution_id == admission.execution_id
        assert dispatch.snapshot.turn_id == admission.turn_id
    assert len(borrowed_snapshots) == 2 and all(read.closed for read in borrowed_snapshots)
    assert [call_id for call_id, _, _ in resolutions] == [provider_call_id, provider_call_id]
    assert [model_call_id for _, _, model_call_id in resolutions] == callback_ids[:2]
    assert all(
        (snapshot.owner_session_id, snapshot.owner_thread_id, snapshot.execution_id, snapshot.turn_id)
        == (session_id, thread_id, admission.execution_id, admission.turn_id)
        for _, snapshot, _ in resolutions
    )
    for payload in case.model_requests[1:]:
        serialized = json.dumps(payload["messages"], ensure_ascii=False)
        assert "冻结 Skill 正文 Ω 001" in serialized
        assert "当前 live Skill 正文 Ω 002" not in serialized
    receipts = [
        json.loads(message["content"])["result"]
        for message in case.model_requests[-1]["messages"]
        if message.get("role") == "tool"
    ]
    receipts = [receipt for receipt in receipts if receipt.get("name") == skill_name]
    assert len(receipts) == 2
    assert [receipt["status"] for receipt in receipts] == ["loaded", "already_active"]
    assert [receipt["append_status"] for receipt in receipts] == ["appended", "already_active"]
    assert all(receipt["error"] is None for receipt in receipts)

    saver = case.runner.saver
    with saver._storage.storage._connect(
        thread_id, "", session_id=session_id, read_only=True,
    ) as connection:
        rows = connection.execute(
            "SELECT m.model_call_id, m.assembly_id, m.execution_id, e.turn_id "
            "FROM model_calls m JOIN executions e "
            "ON e.session_id = m.session_id AND e.thread_id = m.thread_id "
            "AND e.execution_id = m.execution_id "
            "WHERE m.session_id = ? AND m.thread_id = ?",
            (session_id, thread_id),
        ).fetchall()
        assert {row[0]: row[1:] for row in rows} == {
            dispatch.callback_model_call_id: (
                dispatch.snapshot.assembly_id, admission.execution_id, admission.turn_id,
            ) for dispatch in case.model_dispatches
        }
    restarted = RolloutCheckpointSaver(case.runner.workspace / ".bkyd" / "sessions")
    for call_id, frozen, model_call_id in resolutions:
        persisted_id = f"{model_call_id}:tool-call:{call_id}"
        restored, restored_model_call_id = restarted.load_tool_call_resource_activation(
            session_id, thread_id=thread_id, tool_call_id=persisted_id,
        )
        assert restored == frozen and restored_model_call_id == model_call_id
        catalog = skill_catalog_from_activation(
            restored, lambda frozen, binding: restarted.read_resource_activation_payload(
                frozen, binding, storage_owner=(session_id, thread_id),
            ),
        )
        assert catalog is not None
        binding = catalog.entries[skill_name]
        assert binding.body == old_body
        assert catalog.catalog_revision != live_catalogs[0].catalog_revision
        assert binding.activation_revision == receipts[0]["revision"]
        assert binding.activation_revision != next(
            entry.activation_revision for entry in live_catalogs[0].entries if entry.name == skill_name
        )
    with pytest.raises(ExtensionCatalogUnavailableError, match="identity 缺失"):
        restarted.load_tool_call_resource_activation(
            session_id, thread_id=thread_id, tool_call_id="missing-tool-call",
            model_call_id=callback_ids[0],
        )

    # 唯一 raw 调用也必须显式提供 scope，拒绝路径不得改写原调用数据。
    raw_only_call_id = "call_runtime_unscoped_fixture"
    raw_message_id = "runtime-unscoped-fixture-assistant"
    with (
        session_thread_owner_scope(
            MutationIntentOwner(session_id, thread_id), langgraph_thread_id=thread_id,
        ),
        execution_admission_scope(admission, langgraph_thread_id=thread_id),
    ):
        restarted.append_items(session_id, (CanonicalItemRecord.create(
            item_sequence=1, item_id="item-runtime-unscoped-fixture",
            semantic_kind="tool_call", payload_kind="tool_call", status="completed",
            producer_ref={"producer_kind": "provider", "producer_id": callback_ids[0]},
            payload={"tool_calls": [{
                "id": raw_only_call_id, "name": "skill_load", "type": "tool_call",
                "args": {"name": skill_name, "mode": "snapshot"},
            }]},
            projection_identity=ItemProjectionIdentity(
                projection_message_id=raw_message_id, model_call_id=callback_ids[0],
            ),
            turn_id=admission.turn_id, turn_scope="turn_member", wire_role="assistant",
        ),), thread_id=thread_id)
    with restarted._storage.storage._connect(
        thread_id, "", session_id=session_id, read_only=True,
    ) as connection:
        assert connection.execute(
            "SELECT count(*) FROM tool_calls WHERE tool_call_id = ?", (raw_only_call_id,),
        ).fetchone() == (1,)
        durable_before = tuple(connection.iterdump())
    raw_bound, raw_model_call_id = restarted.load_tool_call_resource_activation(
        session_id, thread_id=thread_id, tool_call_id=raw_only_call_id,
        model_call_id=callback_ids[0],
    )
    assert raw_bound == resolutions[0][1] and raw_model_call_id == callback_ids[0]
    rollout_path = restarted._storage.storage.jsonl_path(session_id, "", thread_id=thread_id)
    rollout_before = rollout_path.read_bytes()
    with pytest.raises(ExtensionCatalogUnavailableError, match="无 model-call scope.*scoped ID"):
        restarted.load_tool_call_resource_activation(
            session_id, thread_id=thread_id, tool_call_id=raw_only_call_id,
        )
    with restarted._storage.storage._connect(
        thread_id, "", session_id=session_id, read_only=True,
    ) as connection:
        assert tuple(connection.iterdump()) == durable_before
    assert rollout_path.read_bytes() == rollout_before

    # 真 Factory 注册的工具与原 invocation middleware；缺请求 provenance
    # 时必须拒绝，不能使用 manager 的当前/已加载 catalog 伪造再次成功。
    missing_request = ToolCallRequest(
        tool_call={
            "id": provider_call_id, "name": "skill_load", "type": "tool_call",
            "args": {"name": skill_name, "mode": "snapshot"},
        },
        tool=tools[0], state={}, runtime=None,
    )

    async def invoke_registered(request):
        return await request.tool.ainvoke(request.tool_call)

    with pytest.raises(RuntimeError, match="emitting assistant.*model_call_id"):
        await middlewares[0].awrap_tool_call(missing_request, invoke_registered)
    assert len(resolutions) == 2
    with pytest.raises(RuntimeError, match="tool_call_id"):
        middlewares[0]._context.require_tool_call_id()
