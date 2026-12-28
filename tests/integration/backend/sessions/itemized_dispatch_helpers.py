"""真实 native dispatch 集成测试的 TCP 协议桩与 Saver fixture。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from contextvars import copy_context
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Lock
from time import perf_counter
from types import SimpleNamespace
from typing import Literal
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.base import empty_checkpoint

from app.agents.llm_logging_middleware import LLMLoggingMiddleware
from app.agents.model_call_execution import ModelCallExecution
from app.agents.model_call_graph import create_model_call_agent
from app.agents.policy import ToolPolicyResolver
from app.agents.providers.litellm_chat import BackyardLiteLLMChatModel
from app.agents.providers.openai_responses import BackyardOpenAIResponsesModel
from app.agents.tool_set_producer import RegisteredToolSetProducer
from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import (
    execution_admission_scope,
)
from app.core.identifier import create_uuid_hex
from app.core.job_context import reset_current_job_id, set_current_job_id
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.resource_activation import ResourceActivationPolicySnapshot
from app.runtime.network_proxy import ProxyRoutes
from app.services.infrastructure.llm_request_log_reader import LLMRequestLogReader
from app.services.infrastructure.resource_platform.derivation.types import (
    ResourceSnapshot,
)
from app.services.infrastructure.resource_platform.registry.semantic_registry import (
    ResourceRegistry,
)
from app.services.infrastructure.rollout_context.activation.body import (
    ResourceActivationBodyStore,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceDescriptor,
    ContextSourceManager,
)
from app.services.infrastructure.tool_selection_store import ToolSelectionStore
from app.services.orchestration.resource_activation import ResourceActivationCoordinator
from app.services.orchestration.resource_activation.contracts import (
    reset_current_execution_resource_activation,
    set_current_execution_resource_activation,
)
from app.testing.model_stream import (
    StreamFrame,
    chat_completion_frames,
    data_frame,
    get_protocol_codec,
    responses_frames,
)
from tests.harness.python.run_context import TestRunContext
from tests.support.http_server import running_http_server
from tests.support.workspaces import prepare_default_test_workspace

EMPTY_TOOL_SET = ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=())


@contextmanager
def dispatch_execution_scope(
    saver: RolloutCheckpointSaver, session_id: str, turn_id: str,
    *, activation_policy: ResourceActivationPolicySnapshot | None = None,
    registry: ResourceRegistry | None = None,
) -> Iterator[str]:
    """真实测试 fixture 与 native dispatch 共用当前执行授权，不伪造 owner。"""
    thread = saver._storage.storage.main_thread_id(session_id)
    admission = saver.execution_admission(
        session_id,
        thread_id=thread,
        execution_id=saver.execution_for_turn(
            session_id, thread_id=thread, turn_id=turn_id
        ),
    )
    token = set_current_job_id(turn_id)
    try:
        with (
            session_thread_owner_scope(
                MutationIntentOwner(session_id, thread), langgraph_thread_id=thread
            ),
            execution_admission_scope(admission, langgraph_thread_id=thread),
        ):
            coordinator = ResourceActivationCoordinator(
                registry=registry if registry is not None else ResourceRegistry(), saver=saver,
                body_store=ResourceActivationBodyStore(saver._storage, saver._detail_store),
            )
            # 同步 scope 在独立线程运行真实 async freeze，并保留当前执行授权。
            with ThreadPoolExecutor(max_workers=1) as executor:
                parent = executor.submit(
                    copy_context().run, asyncio.run,
                    coordinator.freeze_execution(
                        admission=admission,
                        policy=activation_policy or ResourceActivationPolicySnapshot(default_boundary="turn", boundaries={}),
                    ),
                ).result()
            activation_token = set_current_execution_resource_activation(parent, admission=admission)
            try:
                yield thread
            finally:
                reset_current_execution_resource_activation(activation_token)
    finally:
        reset_current_job_id(token)


def seed_dispatch_history(
    saver: RolloutCheckpointSaver, session_id: str,
    *, activation_policy: ResourceActivationPolicySnapshot | None = None,
    registry: ResourceRegistry | None = None,
) -> str:
    """正式 Saver ingress 创建 canonical history，不手工构造 sealed plan。"""
    thread = saver._storage.storage.main_thread_id(session_id)
    saver.accept_turn(
        session_id,
        thread_id=thread,
        accepted_ingress_id="http-user",
        acceptance_idempotency_key="native-http-accept",
        job_id="native-http-job",
        admission_idempotency_key="native-http-admission",
        payload="HTTP canonical user",
        turn_id="http-turn",
        root_item_id="item-http-user",
    )
    checkpoint = empty_checkpoint()
    checkpoint["channel_values"] = {
        "messages": [
            HumanMessage(
                content="HTTP canonical user",
                id="http-user",
                response_metadata={"turn_id": "http-turn"},
            ),
            AIMessage(content="HTTP canonical answer", id="http-answer"),
        ]
    }
    checkpoint["channel_versions"] = {"messages": "1"}
    with dispatch_execution_scope(saver, session_id, "http-turn", activation_policy=activation_policy, registry=registry):
        saver.put(
            build_checkpoint_config(thread),
            checkpoint,
            {"source": "input", "step": 0, "parents": {}},
            {"messages": "1"},
        )
    return "http-turn"


def seed_dispatch_overlay(saver: RolloutCheckpointSaver, session_id: str) -> None:
    thread_id = saver._storage.storage._path_resolver.main_thread_id(session_id)
    base = [{"type": "text", "text": "HTTP overlay base"}]
    delta = [{"type": "text", "text": "HTTP overlay delta"}]
    saver.register_source_overlay(
        SimpleNamespace(
            session_id=session_id,
            thread_id=thread_id,
            checkpoint_ns="",
            overlay_id="http-overlay",
            source_kind="workspace_policy",
            source_revision="policy-B",
            source_overlay_epoch=0,
            base_ref="z-base",
            delta_ref="a-delta",
            base_source_revision="policy-A",
            delta_source_revision="policy-B",
            delta_from_revision="policy-A",
            delta_to_revision="policy-B",
            delta_diff_hash=sha256_jcs(delta),
            status="active",
            idempotency_key="http-overlay-A-B",
        ),
        session_id=session_id,
        thread_id=thread_id,
        base_content=base,
        delta_content=delta,
    )


@pytest.fixture
def inspection_resource_registry() -> ResourceRegistry:
    """检查面通过真实 Registry→coordinator→Saver 冻结，包含nullable URI资源。"""
    registry = ResourceRegistry()
    for resource_id, kind, uri in (
        ("skill:inspection", "skills", "backyard://workspace/test/resources/skills/inspection/SKILL.md"),
        ("catalog:inspection", "mcp_tool_catalog", None),
    ):
        registry.publish(ResourceSnapshot(
            resource_id=resource_id, resource_kind=kind, facet="activation",
            display_uri=uri, revision="private-revision:/abs/INSPECTION_PRIVATE_REVISION",
            payload={"instruction": "INSPECTION_PRIVATE_RESOURCE_BODY"},
            source_lineage=(("source:inspection", "INSPECTION_PRIVATE_LINEAGE"),),
            generation=7,
        ))
    return registry


@pytest.fixture(scope="module")
def native_dispatch_workspace(integration_workspace_root_path) -> Path:
    """Saver 合同与完整后端使用各自的工作区，避免最小 bundle 混入 Session API。"""
    return prepare_default_test_workspace(
        workspace_root=Path(integration_workspace_root_path) / "native-dispatch",
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
    )


@pytest.fixture
def dispatch_saver(native_dispatch_workspace, session_bundle_factory, request):
    sessions = native_dispatch_workspace / ".bkyd/sessions"
    session_id = f"ses_{create_uuid_hex()}"
    session_bundle_factory(sessions, session_id)
    with RolloutCheckpointSaver(sessions) as saver:
        turn_id = seed_dispatch_history(saver, session_id, activation_policy=getattr(request, "param", None))
        seed_dispatch_overlay(saver, session_id)
        with dispatch_execution_scope(saver, session_id, turn_id):
            yield saver, session_id, turn_id, sessions


@dataclass
class NativeHTTPState:
    artifacts: Path
    requests: list[dict[str, object]] = field(default_factory=list)
    received_at: list[float] = field(default_factory=list)
    raw_requests: list[bytes] | None = None
    after_frame: Callable[[int, StreamFrame], bool | None] | None = None
    lock: Lock = field(default_factory=Lock)
    api_key: str = "native-contract-key"
    call_tool: bool = False
    tool_rounds: int = 1
    response_text: str = "native-http-result"
    response_status: int = 200
    responses_failure: Literal["http", "stream", "confirmed_tool", "partial_tool", "partial_text", "silent_text"] | None = None
    responses_http_error: tuple[int, str, str | None] | None = None
    output_tool_name: str | None = None
    reasoning_item: dict[str, object] | None = None
    request_ready: Event = field(default_factory=Event)
    release_response: Event = field(default_factory=Event)
    silent_stream_started: Event = field(default_factory=Event)
    release_silent_stream: Event = field(default_factory=Event)

    def record(self, path: str, authorization: str, body: object) -> int:
        with self.lock:
            self.requests.append(
                {"path": path, "authorization": authorization, "body": body}
            )
            ordinal = len(self.requests)
            (self.artifacts / f"native-http-{ordinal}.json").write_text(
                json.dumps(self.requests[-1], ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            return ordinal


def responses_reply_frames(
    ordinal: int, *, call_tool: bool = False, text: str = "native-http-result",
    tool_name: str = "inspect_file", reasoning_item: dict[str, object] | None = None,
) -> tuple[StreamFrame, ...]:
    output: list[dict[str, object]] = []
    if reasoning_item is not None:
        output.append(reasoning_item)
    if call_tool:
        arguments = {"path": "README.md"} if tool_name in {"inspect_file", "read_file"} else {"answer": text}
        suffix = "" if ordinal == 1 else f"-{ordinal}"
        output.append({
            "type": "function_call", "id": f"fc-native{suffix}", "call_id": f"call-native{suffix}",
            "name": tool_name, "arguments": json.dumps(arguments), "status": "completed",
        })
    else:
        output.append({
            "type": "message", "id": f"msg-native-{ordinal}", "role": "assistant",
            "status": "completed", "content": [{"type": "output_text", "text": text, "annotations": []}],
        })
    return responses_frames(
        response_id=f"resp-native-{ordinal}", model="contract-model", output=output,
        usage={"input_tokens": 10, "output_tokens": 1, "total_tokens": 11},
    )


def chat_reply_frames(
    ordinal: int, *, text: str = "native-http-result", tool_name: str | None = None,
) -> tuple[StreamFrame, ...]:
    """真实 Chat Completions SSE 必须包含上游 stop 和 DONE。"""
    delta = {"role": "assistant", "content": text}
    if tool_name is not None:
        delta = {"role": "assistant", "tool_calls": [{
            "index": 0, "id": "call-native" if ordinal == 1 else f"call-native-{ordinal}", "type": "function",
            "function": {"name": tool_name, "arguments": json.dumps(
                {"path": "README.md"} if tool_name in {"inspect_file", "read_file"} else {"answer": text}
            )},
        }]}
    return chat_completion_frames(
        response_id=f"chat-contract-{ordinal}", model="contract-model", deltas=(delta,),
        finish_reason="tool_calls" if tool_name is not None else "stop",
    )


def anthropic_reply_frames(ordinal: int, *, text: str = "native-http-result", tool_name: str | None = None) -> tuple[StreamFrame, ...]:
    events = [
        {"type": "message_start", "message": {"id": f"msg-{ordinal}", "type": "message", "role": "assistant", "model": "claude-test", "content": [], "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 0}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 1}},
        {"type": "message_stop"},
    ]
    if tool_name is not None:
        events[1]["content_block"] = {"type": "tool_use", "id": f"call-{ordinal}", "name": tool_name, "input": {}}
        events[2]["delta"] = {"type": "input_json_delta", "partial_json": '{"path":"README.md"}'}
        events[4]["delta"]["stop_reason"] = "tool_use"
    return tuple(StreamFrame(kind="done" if event["type"] == "message_stop" else "data", encoding="json", payload=event, event=event["type"]) for event in events)


@pytest.fixture
def native_http_server(
    request: pytest.FixtureRequest,
) -> Iterator[tuple[NativeHTTPState, str]]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    artifacts = context.artifacts_dir / f"http-{uuid4().hex}"
    artifacts.mkdir()
    state = NativeHTTPState(artifacts)
    state.release_response.set()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            # 请求/认证信息已写入正式产物，不把正文散落到 pytest stderr。
            pass

        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            state.received_at.append(perf_counter())
            if state.raw_requests is not None:
                state.raw_requests.append(raw)
            body = json.loads(raw)
            ordinal = state.record(
                self.path, self.headers.get("Authorization", ""), body
            )
            state.request_ready.set()
            if not state.release_response.wait(timeout=40):
                self.send_error(504, "native contract response gate timeout")
                return
            if (
                self.path not in {"/v1/responses", "/v1/chat/completions", "/v1/messages"}
                or (self.headers.get("x-api-key") != state.api_key if self.path == "/v1/messages" else self.headers.get("Authorization") != f"Bearer {state.api_key}")
            ):
                self.send_error(400, "native contract endpoint/auth mismatch")
                return
            response_status, error_code, retry_after = state.response_status, "server_error", None
            if self.path == "/v1/responses":
                if state.responses_http_error is not None:
                    response_status, error_code, retry_after = state.responses_http_error
                elif state.responses_failure == "http":
                    response_status = 503
            if response_status != 200:
                response = json.dumps({"error": {"message": "native contract injected HTTP failure", "type": error_code}}).encode()
                self.send_response(response_status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.send_header("x-should-retry", "false")
                if retry_after is not None:
                    self.send_header("Retry-After", retry_after)
                self.end_headers()
                self.wfile.write(response)
                return
            if self.path == "/v1/messages" and not body.get("stream"):
                content = {"type": "tool_use", "id": f"call-{ordinal}", "name": state.output_tool_name, "input": {"path": "README.md"}} if state.output_tool_name else {"type": "text", "text": state.response_text}
                response = json.dumps({"id": f"msg-{ordinal}", "type": "message", "role": "assistant", "model": "claude-test", "content": [content], "stop_reason": "tool_use" if state.output_tool_name else "end_turn", "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 1}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)
                return
            if self.path == "/v1/messages":
                tool_name = state.output_tool_name or ("inspect_file" if state.call_tool and ordinal == 1 else None)
                frames = anthropic_reply_frames(ordinal, text=state.response_text, tool_name=tool_name)
                protocol = "anthropic_messages_sse"
            elif self.path == "/v1/responses":
                tool_failure = state.responses_failure in {"partial_tool", "confirmed_tool"}
                frames = responses_reply_frames(
                    ordinal, call_tool=tool_failure or (
                        (state.call_tool or state.output_tool_name is not None) and ordinal <= state.tool_rounds
                    ),
                    text=state.response_text, tool_name=state.output_tool_name or ("read_file" if tool_failure else "inspect_file"),
                    reasoning_item=state.reasoning_item if ordinal == 1 else None,
                )
                protocol = "openai_responses_sse"
                if state.responses_failure == "partial_tool":
                    # 模拟代理占位和真正无效的完成参数，保留真实 Responses 事件形状。
                    added, delta, done = frames[1:4]
                    assert added.event == "response.output_item.added"
                    assert delta.event == "response.function_call_arguments.delta"
                    assert done.event == "response.function_call_arguments.done"
                    assert isinstance(added.payload, dict) and isinstance(added.payload["item"], dict)
                    assert isinstance(delta.payload, dict) and isinstance(delta.payload["delta"], str)
                    assert isinstance(done.payload, dict)
                    partial = delta.payload["delta"][:-1]
                    frames = (frames[0], replace(added, payload={
                        **added.payload, "item": {**added.payload["item"], "arguments": "{}"},
                    }), replace(delta, payload={**delta.payload, "delta": partial}),
                        replace(done, payload={**done.payload, "arguments": partial}))
                elif state.responses_failure in {"stream", "confirmed_tool", "partial_text", "silent_text"}:
                    prefix = frames[:1]
                    if state.responses_failure == "confirmed_tool":
                        done = next(i for i, frame in enumerate(frames) if frame.event == "response.output_item.done"
                                    and frame.payload["item"]["type"] == "function_call")
                        prefix = frames[:done + 1]
                    elif state.responses_failure in {"partial_text", "silent_text"}:
                        delta = next(i for i, frame in enumerate(frames) if frame.event == "response.output_text.delta")
                        prefix = frames[:delta + 1]
                    frames = prefix if state.responses_failure == "silent_text" else (*prefix, data_frame({
                        "type": "error", "code": "server_error", "message": "native contract in-stream failure",
                        "param": None,
                    }, event="error"))
            else:
                call_tool = state.call_tool and not any(message.get("role") == "tool" for message in body["messages"])
                frames = chat_reply_frames(
                    ordinal, text=state.response_text,
                    tool_name=state.output_tool_name or ("inspect_file" if call_tool else None),
                )
                protocol = "openai_chat_sse"
            codec = get_protocol_codec(protocol)
            silent = self.path == "/v1/responses" and state.responses_failure == "silent_text"
            if self.path == "/v1/responses" and state.responses_failure is not None:
                for frame in frames:
                    codec.validate_frame(frame, label="native HTTP failing response")
            else:
                codec.validate_stream(frames, label="native HTTP response")
            encoded = [codec.encode(frame) for frame in frames]
            response = b"".join(encoded)
            (state.artifacts / f"native-http-{ordinal}.response.sse").write_bytes(
                response
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            if not silent:
                self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            if state.after_frame is None:
                self.wfile.write(response)
            else:
                for frame, data in zip(frames, encoded, strict=True):
                    self.wfile.write(data)
                    self.wfile.flush()
                    if state.after_frame(ordinal, frame) is False:
                        self.close_connection = True
                        return
            if silent:
                self.wfile.flush()
                state.silent_stream_started.set()
                state.release_silent_stream.wait(timeout=20)

    with running_http_server(ThreadingHTTPServer(("127.0.0.1", 0), Handler)) as server:
        try:
            yield state, f"http://127.0.0.1:{server.server_port}/v1"
        finally:
            state.release_response.set()
            state.release_silent_stream.set()


def create_dispatch_agent(model, *, execution: ModelCallExecution, **options):
    """所有集成调用通过生产 terminal graph 适配器装配。"""
    return create_model_call_agent(model, execution=execution, **options)


async def invoke_provider_dispatch(
    saver: RolloutCheckpointSaver,
    session_id: str,
    turn_id: str,
    endpoint: str,
    api_key: str,
    *,
    target_format: str,
    mode: Literal["sync", "async"] = "async",
    activation_policy: ResourceActivationPolicySnapshot | None = None,
    registry: ResourceRegistry | None = None,
) -> dict[str, object]:
    """父进程和重启子进程调用同一真实 LangChain/Provider 入口。"""
    model_type = {
        "responses": BackyardOpenAIResponsesModel,
        "chat_completions": BackyardLiteLLMChatModel,
    }[target_format]
    model = model_type(
        model="openai/gpt-4.1",
        api_key=api_key,
        api_base=endpoint,
        custom_llm_provider="openai",
        streaming=True,
        max_retries=0,
        proxy_routes=ProxyRoutes(()),
    )
    thread = saver._storage.storage.main_thread_id(session_id)
    manager = ContextSourceManager(
        owner=ContextSourceOwnerKey(session_id, thread),
        control_state_port=saver,
    )
    manager.register(
        ContextSourceDescriptor(
            source_id="instruction:native-http",
            source_kind="agent_instructions",
            name="HTTP instruction",
            description="HTTP协议桩的已登记说明",
            internal_locator="instruction-producer://native-http",
            root_placement="root_eligible",
        ),
        tracking_status="tracked",
    )
    manager.observe(
        "instruction:native-http", "HTTP restart prompt", revision="native-http:1"
    )
    producer = RegisteredToolSetProducer(
        agent_id="native-http-test",
        selection_reader=ToolSelectionStore(backyard_root=saver._storage.storage.sessions_dir.parent),
        policy_resolver=ToolPolicyResolver(policy_defaults={}, policy_rules={}, restrictions={}),
        tools=(), metadata={},
    )
    coordinator = ResourceActivationCoordinator(
        registry=registry if registry is not None else ResourceRegistry(), saver=saver,
        body_store=ResourceActivationBodyStore(saver._storage, saver._detail_store),
    )
    logs = LLMRequestLogReader(saver._storage.storage.sessions_dir, limits=lambda _: (128, 64 * 1024**2))
    agent = create_dispatch_agent(
        model,
        execution=ModelCallExecution(
                exact_replay=True,
                context_read_admission=nullcontext,
                context_control_admission=lambda _operation, _payload, _ref: nullcontext(),
                checkpointer=saver,
                session_id=session_id,
                thread_id=thread,
                context_source_manager=manager,
                tool_set_producer=producer,
                resource_activation=coordinator,
            ),
        checkpointer=saver,
        middleware=[LLMLoggingMiddleware(logs)],
    )
    with dispatch_execution_scope(
        saver, session_id, turn_id, activation_policy=activation_policy, registry=registry,
    ):
        try:
            if mode == "sync":
                return await asyncio.to_thread(agent.invoke, {"messages": []}, build_checkpoint_config(thread))
            return await agent.ainvoke({"messages": []}, build_checkpoint_config(thread))
        finally:
            await asyncio.to_thread(logs.pending.flush, close=True)
