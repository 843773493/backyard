from __future__ import annotations

import asyncio
import json
import shutil
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

import httpx
import pytest
from langchain_core.messages import AIMessageChunk, HumanMessage
from langgraph.checkpoint.base import empty_checkpoint

from app.agents.providers import provider_http_client
from app.agents.providers.wire_finalize import (
    chat_wire_params,
    chat_wire_profile,
    responses_wire_params,
    responses_wire_profile,
)
from app.agents.sealed_assembly_dispatch import sealed_assembly_dispatch_scope
from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import execution_admission_scope
from app.core.identifier import create_uuid_hex
from app.core.model_delta_context import (
    reset_current_model_delta_sink,
    set_current_model_delta_sink,
)
from app.core.path_utils import get_session_path_resolver
from app.core.session_catalog_resolver import SessionCatalogPathResolver
from app.core.session_thread_context import session_thread_owner_scope
from app.core.turn_execution_scope import (
    AgentControlInbox,
    AgentLoopControlCoordinator,
    ScopeCancelledError,
    TurnExecutionScope,
    reset_current_turn_execution_scope,
    set_current_turn_execution_scope,
)
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.services.infrastructure.message_stream_store import (
    MessageStreamStore,
    MessageStreamSubscription,
    MessageStreamTerminalError,
)
from app.services.infrastructure.rollout_context.checkpoint.owner.context_dispatch import (
    ContextDispatchPayload,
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
from app.services.orchestration.message_stream.runtime import MessageStreamRuntime
from app.testing.model_stream import StreamFrame, get_protocol_codec, load_scenario
from tests.harness.python.run_context import TestRunContext
from tests.support.catalog_session_bundle import seed_catalog_session_bundle
from tests.support.messages import accepted_stream_interrupt
from tests.support.model_stream.replay_provider import replay_provider

ProviderKind = Literal["chat", "responses"]
InterruptStage = Literal["reasoning", "text", "tool_call"]

FIXTURE_ROOT = Path.cwd() / "tests" / "fixtures" / "model_stream"


class _GatedSSEStream(httpx.AsyncByteStream):
    """按 SSE frame 输出并在目标 frame 后阻塞，模拟 provider 持续推流。"""

    def __init__(
        self,
        frames: Sequence[bytes],
        *,
        pause_after: int | None,
    ) -> None:
        self._frames = tuple(frames)
        self._pause_after = pause_after
        self._closed = False
        self._release = asyncio.Event()
        self.closed = asyncio.Event()
        self.read_waiting = asyncio.Event()
        self.read_cancelled = False
        self.read_calls = 0
        self.yielded_frame_count = 0
        self.close_count = 0

    def __aiter__(self) -> _GatedSSEStream:
        return self

    async def __anext__(self) -> bytes:
        if self._closed:
            raise StopAsyncIteration
        frame_index = self.read_calls
        self.read_calls += 1
        if frame_index >= len(self._frames):
            raise StopAsyncIteration
        if self._pause_after is not None and frame_index == self._pause_after + 1:
            self.read_waiting.set()
            try:
                await self._release.wait()
            except asyncio.CancelledError:
                self.read_cancelled = True
                raise
        if self._closed:
            raise StopAsyncIteration
        self.yielded_frame_count += 1
        return self._frames[frame_index]

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.close_count += 1
        self._release.set()
        self.closed.set()


class _SSETransport(httpx.AsyncBaseTransport):
    def __init__(self, stream: _GatedSSEStream) -> None:
        self.stream = stream
        self.request_urls: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.request_urls.append(str(request.url))
        return httpx.Response(
            status_code=200,
            headers={"content-type": "text/event-stream"},
            stream=self.stream,
            request=request,
        )

    async def aclose(self) -> None:
        await self.stream.aclose()


class _TCPGatedSSEServer:
    """真实 TCP SSE 服务，发送目标 frame 后等待客户端关闭连接。"""

    def __init__(self, frames: Sequence[bytes], *, pause_after: int, complete_first: bool = False) -> None:
        self._frames = tuple(frames)
        self._complete_first = complete_first
        self._pause_after = pause_after
        self._server: asyncio.Server | None = None
        self._handler_tasks: set[asyncio.Task[None]] = set()
        self._endpoint: str | None = None
        self.target_sent = asyncio.Event()
        self.client_closed = asyncio.Event()
        self.server_closed = asyncio.Event()
        self.sent_frame_count = 0
        self.connection_count = 0
        self.requests: list[bytes] = []

    @property
    def endpoint(self) -> str:
        if self._endpoint is None:
            raise RuntimeError("TCP SSE server 尚未启动")
        return self._endpoint

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._handle_connection,
            host="127.0.0.1",
            port=0,
        )
        socket = self._server.sockets
        if not socket:
            raise RuntimeError("TCP SSE server 未分配监听 socket")
        address = socket[0].getsockname()
        self._endpoint = f"http://127.0.0.1:{address[1]}/v1"

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._handler_tasks.add(task)
        self.connection_count += 1
        try:
            request_headers = await reader.readuntil(b"\r\n\r\n")
            content_length = 0
            for line in request_headers.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    content_length = int(line.split(b":", 1)[1].strip())
                    break
            if content_length:
                self.requests.append(await reader.readexactly(content_length))
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/event-stream\r\n"
                b"Cache-Control: no-cache\r\n"
                b"Connection: keep-alive\r\n"
                b"\r\n"
            )
            await writer.drain()
            for index, frame in enumerate(self._frames):
                writer.write(frame)
                await writer.drain()
                self.sent_frame_count = index + 1
                if index == self._pause_after and not (self._complete_first and self.connection_count == 1):
                    self.target_sent.set()
                    await reader.read()
                    self.client_closed.set()
                    return
        except (
            asyncio.IncompleteReadError,
            BrokenPipeError,
            ConnectionResetError,
        ):
            self.client_closed.set()
        finally:
            writer.close()
            await writer.wait_closed()
            self.server_closed.set()
            if task is not None:
                self._handler_tasks.discard(task)

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        pending = tuple(self._handler_tasks)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


class _BlockDeltaBarrierStore(MessageStreamStore):
    """在首个 block.delta 接纳前暂停，制造提交与 interrupt 的竞态。"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.delta_commit_started = asyncio.Event()
        self.release_delta_commit = asyncio.Event()
        self._barrier_used = False

    async def commit(
        self,
        turn_stream_id: str,
        event_type: str,
        payload: Mapping[str, Any],
        *,
        model_call_id: str | None = None,
        block_id: str | None = None,
        tool_execution_id: str | None = None,
        tool_call_id: str | None = None,
        tool_invocation_id: str | None = None,
        tool_attempt_id: str | None = None,
        job_id: str | None = None,
        event_id: str | None = None,
    ) -> dict[str, Any]:
        if event_type == "block.delta" and not self._barrier_used:
            self._barrier_used = True
            self.delta_commit_started.set()
            await self.release_delta_commit.wait()
        return await super().commit(
            turn_stream_id,
            event_type,
            payload,
            model_call_id=model_call_id,
            block_id=block_id,
            tool_execution_id=tool_execution_id,
            tool_call_id=tool_call_id,
            tool_invocation_id=tool_invocation_id,
            tool_attempt_id=tool_attempt_id,
            job_id=job_id,
            event_id=event_id,
        )


@pytest.fixture
def model_stream_run(request: pytest.FixtureRequest) -> TestRunContext:
    context = TestRunContext.from_test_file(Path(request.node.path))
    if context.workspace_root.exists():
        shutil.rmtree(context.workspace_root)
    return context.prepare()


@pytest.fixture
def message_stream_context(model_stream_run: TestRunContext) -> tuple[
    MessageStreamStore,
    SessionCatalogPathResolver,
    str,
]:
    sessions_root = model_stream_run.workspace_root / ".bkyd" / "sessions"
    resolver = get_session_path_resolver(sessions_root)
    resolver.initialize()
    # canonical session_id 使用固定 UUIDv7，与创建日期及 main thread 身份保持一致。
    session_id = "ses_019bc29b34e276e6870ef6d46174d4da"
    seed_catalog_session_bundle(sessions_root, session_id)
    return MessageStreamStore(path_resolver=resolver), resolver, session_id


def _scenario_frames(
    provider: ProviderKind,
    stage: InterruptStage | Literal["tool_execution"],
) -> tuple[StreamFrame, ...]:
    if provider == "chat":
        scenario_id = "reasoning-tool" if stage in {"tool_call", "tool_execution"} else (
            "reasoning-stream" if stage == "reasoning" else "basic-text"
        )
    else:
        scenario_id = (
            "responses-reasoning-tool"
            if stage in {"tool_call", "tool_execution"}
            else "responses-reasoning-text"
        )
    scenario = load_scenario(FIXTURE_ROOT, scenario_id)
    return scenario.cassette.interactions[0].response.frames


def _frame_phase(frame: StreamFrame, provider: ProviderKind) -> str | None:
    if provider == "responses":
        return {
            "response.reasoning_summary_text.delta": "reasoning",
            "response.output_text.delta": "text",
            "response.function_call_arguments.delta": "tool_call",
        }.get(frame.event or "")
    payload = frame.payload
    if not isinstance(payload, Mapping):
        return None
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    choice = choices[0]
    if not isinstance(choice, Mapping):
        return None
    delta = choice.get("delta")
    if not isinstance(delta, Mapping):
        return None
    if delta.get("reasoning_content"):
        return "reasoning"
    if delta.get("content"):
        return "text"
    if delta.get("tool_calls"):
        return "tool_call"
    return None


def _target_frame_index(
    frames: Sequence[StreamFrame],
    *,
    provider: ProviderKind,
    stage: InterruptStage,
) -> int:
    for index, frame in enumerate(frames):
        if _frame_phase(frame, provider) == stage:
            return index
    raise AssertionError(
        f"手写 SSE fixture 缺少目标阶段: provider={provider} stage={stage}"
    )


def _accept_provider_turn(
    saver: RolloutCheckpointSaver,
    *,
    session_id: str,
    thread_id: str,
    job_id: str,
    turn_id: str,
    key: str,
):
    ingress_id = create_uuid_hex()
    accepted = saver.accept_turn(
        session_id,
        thread_id=thread_id,
        accepted_ingress_id=ingress_id,
        acceptance_idempotency_key=f"{key}:accept",
        job_id=job_id,
        admission_idempotency_key=f"{key}:admission",
        payload="测试中断",
        turn_id=turn_id,
        root_item_id=f"item-{ingress_id}",
    )
    admission = saver.execution_admission(
        session_id,
        thread_id=thread_id,
        execution_id=str(accepted["initial_execution_id"]),
    )
    owner = MutationIntentOwner(session_id, thread_id)
    ingress_message = HumanMessage(content="测试中断", id=ingress_id)
    ingress_message.response_metadata["turn_id"] = str(accepted["turn_id"])
    return accepted, admission, owner, ingress_message


def _interrupt_tool_set(stage: InterruptStage) -> ToolSetSnapshot:
    if stage != "tool_call":
        return ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=())
    return ToolSetSnapshot(
        selection_revision=sha256_jcs({"read_file": True}),
        tools=(
            {
                "name": "read_file",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
            },
        ),
    )


async def _prepare_sealed_provider_request(
    *,
    saver: RolloutCheckpointSaver,
    runtime: MessageStreamRuntime,
    session_id: str,
    thread_id: str,
    accepted: Mapping[str, object],
    admission: ExecutionAdmission,
    owner: MutationIntentOwner,
    ingress_message: HumanMessage,
    provider: ProviderKind,
    model,
    tool_set: ToolSetSnapshot,
    frozen_provider_activation,
    plan_key: str,
):
    checkpoint = empty_checkpoint()
    checkpoint["channel_values"] = {"messages": [ingress_message]}
    checkpoint["channel_versions"] = {"messages": "1"}
    is_responses = provider == "responses"
    profile = responses_wire_profile(model) if is_responses else chat_wire_profile(model)
    wire_params = (
        responses_wire_params(model, kwargs={})
        if is_responses
        else chat_wire_params(model, stop=None, kwargs={}, stream=True)
    )
    model_call_id = str(UUID(hex=create_uuid_hex()))
    turn_id = str(accepted["turn_id"])
    with (
        session_thread_owner_scope(owner, langgraph_thread_id=thread_id),
        execution_admission_scope(admission, langgraph_thread_id=thread_id),
    ):
        saver.put(
            build_checkpoint_config(thread_id),
            checkpoint,
            {"source": "loop", "step": 1, "parents": {}},
            {"messages": "1"},
        )
        prepared = saver.prepare_context_for_provider(
            session_id,
            thread_id,
            turn_id=turn_id,
            execution_id=admission.execution_id,
            plan_creation_idempotency_key=plan_key,
            seal_idempotency_key=f"{plan_key}:seal",
            request_messages=[ingress_message],
            context_source_manager=ContextSourceManager(
                owner=ContextSourceOwnerKey(session_id, thread_id),
                control_state_port=saver,
            ),
            tool_set_supplier=lambda: tool_set,
            provider_version=profile.identity(),
            wire_profile=profile,
            wire_params=wire_params,
            target_format="responses" if is_responses else "chat_completions",
            **frozen_provider_activation(
                saver,
                plan_creation_idempotency_key=plan_key,
                model_call_id=model_call_id,
            ),
        )
        snapshot = prepared["snapshot"]
        assert saver.get_context_assembly(
            session_id,
            thread_id,
            assembly_id=snapshot.assembly_id,
        ) == snapshot
        assert snapshot.model_call_id == model_call_id
        await runtime.start_model(model_call_id, provider)
    return prepared, snapshot, model_call_id


def _protocol(provider: ProviderKind) -> Literal[
    "openai_chat_sse", "openai_responses_sse"
]:
    return "openai_chat_sse" if provider == "chat" else "openai_responses_sse"


@pytest.fixture
def install_provider_transport(monkeypatch: pytest.MonkeyPatch):
    """只替换实际网络边界，保留实例 client、SDK 和请求封存链。"""
    def install(transport: httpx.AsyncBaseTransport) -> None:
        monkeypatch.setattr(provider_http_client, "model_stream_async_transport",
                            lambda *_: httpx.MockTransport(transport.handle_async_request))

    return install


async def _read_until(
    subscription: MessageStreamSubscription,
    observed: list[dict[str, object]],
    predicate,
    *,
    producer_task: asyncio.Task[None] | None = None,
) -> dict[str, object]:
    while True:
        if producer_task is not None and producer_task.done():
            producer_task.result()
        event = await asyncio.wait_for(subscription.get(), timeout=2)
        observed.append(event)
        if predicate(event):
            return event


async def _read_reconnect_terminal_event(
    store: MessageStreamStore,
    *,
    session_id: str,
    turn_stream_id: str,
    after_seq: int,
) -> dict[str, object]:
    replay = store.stream_records(
        session_id=session_id,
        turn_stream_id=turn_stream_id,
        after_seq=after_seq,
    )
    try:
        return await asyncio.wait_for(anext(replay), timeout=2)
    finally:
        await replay.aclose()


async def _assert_interrupt_after_restart(store, resolver, writer, state, events) -> None:
    restarted = MessageStreamStore(path_resolver=resolver)
    reopened = await restarted.open_existing(
        thread_id=writer.thread_id, session_id=writer.session_id,
        turn_id=writer.turn_id, turn_stream_id=writer.turn_stream_id,
    )
    snapshot = await reopened.snapshot()
    payload = snapshot["payload"]
    assert payload["stream_epoch"] != store.stream_epoch(writer.turn_stream_id)
    assert snapshot["event_seq"] == payload["snapshot_seq"] == 2
    assert payload["stream_status"] == "interrupted" and payload.get("failure") is None
    assert payload["interrupt_state"] == state["interrupt_state"]
    assert payload["active_state"]["kind"] == "terminal"
    assert not payload["blocks"] and not payload["model_calls"] and not payload["tool_executions"]
    restored = await restarted.list_events(session_id=writer.session_id, turn_stream_id=writer.turn_stream_id)
    controls = [event for event in events if event["type"] in {"interrupt.requested", "stream.interrupted"}]
    assert restored == [{**event, "event_seq": seq} for seq, event in enumerate(controls, 1)]
    assert await _read_reconnect_terminal_event(
        restarted, session_id=writer.session_id, turn_stream_id=writer.turn_stream_id, after_seq=1,
    ) == restored[-1]


async def _wait_for_worker_ready(
    path: Path,
    worker: asyncio.subprocess.Process,
    *,
    stderr_path: Path,
) -> None:
    # TODO：继续测量首个 delta 的启动长尾；SDK 加载已统一到 runtime，保留原期限和 stderr。
    for _attempt in range(2000):
        if path.is_file():
            return
        if worker.returncode is not None:
            break
        await asyncio.sleep(0.01)
    reason = "等待跨进程就绪标记超时" if worker.returncode is None else "crash worker 提前退出"
    stderr = stderr_path.read_text(encoding="utf-8", errors="replace")[-12000:]
    raise AssertionError(
        f"{reason}: ready_path={path}, returncode={worker.returncode}, "
        f"stderr_path={stderr_path}, stderr={stderr}"
    )


def _event_payload(event: Mapping[str, object]) -> Mapping[str, object]:
    payload = event.get("payload")
    if not isinstance(payload, Mapping):
        raise TypeError(f"消息流事件 payload 不是对象: {event!r}")
    return payload


async def _consume_model(
    model,
    prepared: ContextDispatchPayload,
    *,
    owner: MutationIntentOwner,
    admission: ExecutionAdmission,
    thread_id: str,
    model_call_id: str,
    snapshot: ContextAssemblySnapshot,
) -> None:
    with (
        session_thread_owner_scope(owner, langgraph_thread_id=thread_id),
        execution_admission_scope(admission, langgraph_thread_id=thread_id),
        sealed_assembly_dispatch_scope(
            prepared["dispatch_ref"], snapshot,
            resource_refs=prepared["resource_refs"],
            provider_params=prepared["provider_params"],
            wire_request=prepared["wire_request"],
        ),
    ):
        async for _chunk in model.astream(
            prepared["messages"],
            tools=prepared["tools"] or None,
        ):
            pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "stage"),
    [
        ("chat", "reasoning"),
        ("chat", "text"),
        ("chat", "tool_call"),
        ("responses", "reasoning"),
        ("responses", "text"),
        ("responses", "tool_call"),
    ],
)
async def test_handwritten_provider_interrupt_stops_pending_sse_read(
    message_stream_context: tuple[MessageStreamStore, SessionCatalogPathResolver, str],
    provider: ProviderKind,
    stage: InterruptStage,
    frozen_provider_activation,
    install_provider_transport,
) -> None:
    store, resolver, session_id = message_stream_context
    frames = _scenario_frames(provider, stage)
    protocol = _protocol(provider)
    codec = get_protocol_codec(protocol)
    wire_frames = tuple(codec.encode(frame) for frame in frames)
    target_index = _target_frame_index(frames, provider=provider, stage=stage)
    upstream = _GatedSSEStream(wire_frames, pause_after=target_index)
    transport = _SSETransport(upstream)
    install_provider_transport(transport)

    sessions_root = resolver.sessions_root
    saver = RolloutCheckpointSaver(sessions_root)
    thread_id = store._path_resolver.main_thread_id(session_id)
    job_id = f"job_provider_interrupt_{provider}_{stage}"
    accepted, admission, owner, ingress_message = _accept_provider_turn(
        saver,
        session_id=session_id,
        thread_id=thread_id,
        job_id=job_id,
        turn_id=f"turn_provider_interrupt_{provider}_{stage}",
        key=f"provider-interrupt:{provider}:{stage}",
    )
    writer = await store.open(
        thread_id=thread_id,
        session_id=session_id,
        turn_id=str(accepted["turn_id"]),
        job_id=job_id,
    )
    subscription = await store.subscribe(writer.turn_stream_id)
    runtime = MessageStreamRuntime(writer)
    scope = TurnExecutionScope(writer.turn_stream_id)
    scope_token = set_current_turn_execution_scope(scope)
    sink_token = set_current_model_delta_sink(runtime)
    model_task: asyncio.Task[None] | None = None
    observed: list[dict[str, object]] = []
    model = None
    try:
        model = replay_provider(provider)
        prepared, snapshot, model_call_id = (
            await _prepare_sealed_provider_request(
                saver=saver,
                runtime=runtime,
                session_id=session_id,
                thread_id=thread_id,
                accepted=accepted,
                admission=admission,
                owner=owner,
                ingress_message=ingress_message,
                provider=provider,
                model=model,
                tool_set=_interrupt_tool_set(stage),
                frozen_provider_activation=frozen_provider_activation,
                plan_key=f"provider-interrupt:{provider}:{stage}:assembly",
            )
        )
        model_task = asyncio.create_task(
            _consume_model(
                model,
                prepared,
                owner=owner,
                admission=admission,
                thread_id=thread_id,
                model_call_id=model_call_id,
                snapshot=snapshot,
            )
        )
        target_event = await _read_until(
            subscription,
            observed,
            lambda event: (
                event.get("type") == "block.delta"
                and _event_payload(event).get("carrier_type")
                in (
                    {"reasoning", "reasoning_content", "thinking"}
                    if stage == "reasoning"
                    else {"text", "output_text", "refusal"}
                )
            )
            if stage != "tool_call"
            else event.get("type") == "tool_call.delta",
            producer_task=model_task,
        )
        if stage == "tool_call":
            assert _event_payload(target_event)["tool_call_id"]
        await asyncio.wait_for(upstream.read_waiting.wait(), timeout=2)
        assert upstream.yielded_frame_count == target_index + 1

        inbox = await AgentControlInbox.open(writer.turn_stream_id)
        coordinator = AgentLoopControlCoordinator(
            scope=scope,
            inbox=inbox,
            interrupt_decision=accepted_stream_interrupt(writer),
        )
        command_id = f"interrupt_{provider}_{stage}"
        command = await inbox.accept(
            command_id=command_id,
            kind="interrupt",
            idempotency_key=command_id,
            payload={"reason": "user_requested"},
        )
        interrupt_event = await coordinator.process(command)
        assert interrupt_event["type"] == "interrupt.requested"

        with pytest.raises(ScopeCancelledError, match="user_requested"):
            await asyncio.wait_for(model_task, timeout=2)
        await asyncio.wait_for(upstream.closed.wait(), timeout=2)
        assert upstream.read_cancelled is True
        assert upstream.close_count == 1
        assert upstream.yielded_frame_count == target_index + 1
        assert upstream.read_calls == target_index + 2

        await runtime.finalize_interruption_facts()
        await writer.commit("stream.interrupted", {"interrupt_request_id": command_id, "status": "interrupted"})
        await _read_until(
            subscription,
            observed,
            lambda event: event.get("type") == "stream.interrupted",
        )

        events = await store.list_events(
            session_id=session_id,
            turn_stream_id=writer.turn_stream_id,
        )
        assert [event["event_seq"] for event in observed] == [
            event["event_seq"] for event in events[1:]
        ]
        assert [event["event_seq"] for event in events] == list(
            range(1, len(events) + 1)
        )
        event_types = [str(event["type"]) for event in events]
        interrupt_index = event_types.index("interrupt.requested")
        assert event_types[-1] == "stream.interrupted"
        assert event_types.index("model.failed") > interrupt_index
        if stage in {"reasoning", "text"}:
            assert any(
                index > interrupt_index
                for index, event_type in enumerate(event_types)
                if event_type == "block.completed"
            )
        else:
            assert event_types.index("tool_call.completed") > interrupt_index

        state = await store.get_state(writer.turn_stream_id)
        assert state["stream_status"] == "interrupted"
        assert state.get("failure") is None
        failed, = (event["payload"] for event in events if event["type"] == "model.failed")
        assert failed["outcome"] == "user_interrupt" and failed["retryable"] is False
        assert state["interrupt_state"]["status"] == "confirmed"
        if stage in {"reasoning", "text"}:
            target_carriers = (
                {"reasoning", "reasoning_content", "thinking"}
                if stage == "reasoning"
                else {"text", "output_text", "refusal"}
            )
            assert any(
                block.get("carrier_type") in target_carriers
                and block.get("partial") is True
                for block in state["blocks"]
            )
        else:
            assert state["tool_calls"][0]["status"] in {"incomplete", "cancelled"}

        await _assert_interrupt_after_restart(store, resolver, writer, state, events)
    finally:
        if model_task is not None and not model_task.done():
            await scope.cancel("test_cleanup")
            model_task.cancel()
            await asyncio.gather(model_task, return_exceptions=True)
        reset_current_model_delta_sink(sink_token)
        reset_current_turn_execution_scope(scope_token)
        await store.unsubscribe(subscription)
        await scope.close()
        if model is not None:
            await model.aclose()
        await transport.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["chat", "responses"])
async def test_handwritten_provider_tool_execution_interrupt_projects_unknown_result(
    message_stream_context: tuple[MessageStreamStore, SessionCatalogPathResolver, str],
    provider: ProviderKind,
    frozen_provider_activation,
    install_provider_transport,
) -> None:
    store, resolver, session_id = message_stream_context
    sessions_root = resolver.sessions_root
    saver = RolloutCheckpointSaver(sessions_root)
    thread_id = store._path_resolver.main_thread_id(session_id)
    owner = MutationIntentOwner(session_id, thread_id)
    ingress_id = create_uuid_hex()
    job_id = f"job_provider_tool_interrupt_{provider}"
    accepted = saver.accept_turn(
        session_id,
        thread_id=thread_id,
        accepted_ingress_id=ingress_id,
        acceptance_idempotency_key=f"provider-tool-interrupt:{provider}:accept",
        job_id=job_id,
        admission_idempotency_key=f"provider-tool-interrupt:{provider}:admission",
        payload="测试中断",
        root_item_id=f"item-{ingress_id}",
    )
    admission = saver.execution_admission(
        session_id,
        thread_id=thread_id,
        execution_id=str(accepted["initial_execution_id"]),
    )
    frames = _scenario_frames(provider, "tool_execution")
    codec = get_protocol_codec(_protocol(provider))
    upstream = _GatedSSEStream(
        tuple(codec.encode(frame) for frame in frames),
        pause_after=None,
    )
    transport = _SSETransport(upstream)
    install_provider_transport(transport)

    writer = await store.open(thread_id=thread_id,
        session_id=session_id,
        turn_id=str(accepted["turn_id"]),
        job_id=job_id,
    )
    subscription = await store.subscribe(writer.turn_stream_id)
    runtime = MessageStreamRuntime(writer)
    scope = TurnExecutionScope(writer.turn_stream_id)
    scope_token = set_current_turn_execution_scope(scope)
    sink_token = set_current_model_delta_sink(runtime)
    model_task: asyncio.Task[None] | None = None
    observed: list[dict[str, object]] = []
    tool_scope: TurnExecutionScope | None = None
    tool_task: asyncio.Task[str] | None = None
    model = None
    try:
        model = replay_provider(provider)
        ingress_message = HumanMessage(content="测试中断", id=ingress_id)
        ingress_message.response_metadata["turn_id"] = str(accepted["turn_id"])
        checkpoint = empty_checkpoint()
        checkpoint["channel_values"] = {"messages": [ingress_message]}
        checkpoint["channel_versions"] = {"messages": "1"}

        selection = ToolSetSnapshot(
            selection_revision=sha256_jcs({"read_file": True}),
            tools=(
                {
                    "name": "read_file",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                    },
                },
            ),
        )
        is_responses = provider == "responses"
        profile = (
            responses_wire_profile(model)
            if is_responses
            else chat_wire_profile(model)
        )
        wire_params = (
            responses_wire_params(model, kwargs={})
            if is_responses
            else chat_wire_params(model, stop=None, kwargs={}, stream=True)
        )
        plan_key = f"provider-tool-interrupt:{provider}:assembly"
        model_call_id = str(UUID(hex=create_uuid_hex()))
        with (
            session_thread_owner_scope(owner, langgraph_thread_id=thread_id),
            execution_admission_scope(admission, langgraph_thread_id=thread_id),
        ):
            saver.put(
                build_checkpoint_config(thread_id),
                checkpoint,
                {"source": "loop", "step": 1, "parents": {}},
                {"messages": "1"},
            )
            prepared = saver.prepare_context_for_provider(
                session_id,
                thread_id,
                turn_id=str(accepted["turn_id"]),
                execution_id=admission.execution_id,
                plan_creation_idempotency_key=plan_key,
                seal_idempotency_key=f"{plan_key}:seal",
                request_messages=[ingress_message],
                context_source_manager=ContextSourceManager(
                    owner=ContextSourceOwnerKey(session_id, thread_id),
                    control_state_port=saver,
                ),
                tool_set_supplier=lambda: selection,
                provider_version=profile.identity(),
                wire_profile=profile,
                wire_params=wire_params,
                target_format="responses" if is_responses else "chat_completions",
                **frozen_provider_activation(
                    saver,
                    plan_creation_idempotency_key=plan_key,
                    model_call_id=model_call_id,
                ),
            )
            sealed_snapshot = prepared["snapshot"]
            assert saver.get_context_assembly(
                session_id,
                thread_id,
                assembly_id=sealed_snapshot.assembly_id,
            ) == sealed_snapshot
            assert sealed_snapshot.model_call_id == model_call_id
            await runtime.start_model(model_call_id, provider)

            async def consume_prepared_request() -> None:
                with (
                    session_thread_owner_scope(
                        owner,
                        langgraph_thread_id=thread_id,
                    ),
                    execution_admission_scope(
                        admission,
                        langgraph_thread_id=thread_id,
                    ),
                    sealed_assembly_dispatch_scope(
                        prepared["dispatch_ref"], sealed_snapshot,
                        resource_refs=prepared["resource_refs"],
                        provider_params=prepared["provider_params"],
                        wire_request=prepared["wire_request"],
                    ),
                ):
                    async for _chunk in model.astream(
                        prepared["messages"],
                        tools=prepared["tools"],
                    ):
                        pass

            model_task = asyncio.create_task(consume_prepared_request())
        await asyncio.wait_for(model_task, timeout=2)
        await runtime.finish_model()
        await asyncio.wait_for(upstream.closed.wait(), timeout=2)
        assert upstream.close_count == 1
        assert upstream.yielded_frame_count == len(frames)
        assert upstream.read_cancelled is False

        tool_call_id = runtime.claim_tool_call_id(
            model_call_id,
            "call_chat_reasoning_tool" if provider == "chat" else "call_reasoning_tool",
        )
        assert tool_call_id is not None
        tool_scope = scope.child("tool-execution")
        await runtime.start_tool(
            tool_execution_id="exec_provider_tool_interrupt",
            tool_call_id=tool_call_id,
            tool_name="read_file",
        )
        await _read_until(
            subscription,
            observed,
            lambda event: event.get("type") == "tool.started",
        )

        async def wait_for_tool_cancellation() -> str:
            return await tool_scope.cancellation_signal.wait()

        tool_task = asyncio.create_task(wait_for_tool_cancellation())
        command_id = f"interrupt_{provider}_tool_execution"
        inbox = await AgentControlInbox.open(writer.turn_stream_id)
        coordinator = AgentLoopControlCoordinator(
            scope=scope,
            inbox=inbox,
            interrupt_decision=accepted_stream_interrupt(writer),
        )
        command = await inbox.accept(
            command_id=command_id,
            kind="interrupt",
            idempotency_key=command_id,
            payload={"reason": "user_requested"},
        )
        interrupt_event = await coordinator.process(command)
        assert interrupt_event["type"] == "interrupt.requested"
        assert await asyncio.wait_for(tool_task, timeout=2) == "user_requested"

        await runtime.finalize_interruption_facts()
        await writer.commit("stream.interrupted", {"interrupt_request_id": command_id, "status": "interrupted"})
        await _read_until(
            subscription,
            observed,
            lambda event: event.get("type") == "stream.interrupted",
        )

        events = await store.list_events(
            session_id=session_id,
            turn_stream_id=writer.turn_stream_id,
        )
        assert [event["event_seq"] for event in observed] == [
            event["event_seq"] for event in events[1:]
        ]
        event_types = [str(event["type"]) for event in events]
        interrupt_index = event_types.index("interrupt.requested")
        assert event_types[-1] == "stream.interrupted"
        assert event_types.index("tool.completed") > interrupt_index
        assert event_types.index("model.failed") > interrupt_index

        state = await store.get_state(writer.turn_stream_id)
        assert state["stream_status"] == "interrupted"
        assert state["tool_executions"][0]["status"] == "completed"
        assert state["tool_executions"][0]["outcome"] == "outcome_unknown"
        assert state["tool_executions"][0]["completion_reason"] == "provider_failed"

        await _assert_interrupt_after_restart(store, resolver, writer, state, events)
    finally:
        if tool_task is not None and not tool_task.done():
            await scope.cancel("test_cleanup")
            await asyncio.gather(tool_task, return_exceptions=True)
        if model_task is not None and not model_task.done():
            model_task.cancel()
            await asyncio.gather(model_task, return_exceptions=True)
        reset_current_model_delta_sink(sink_token)
        reset_current_turn_execution_scope(scope_token)
        await store.unsubscribe(subscription)
        await scope.close()
        if model is not None:
            await model.aclose()
        await transport.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["chat", "responses"])
async def test_handwritten_provider_interrupt_closes_real_tcp_sse_connection(
    message_stream_context: tuple[MessageStreamStore, SessionCatalogPathResolver, str],
    provider: ProviderKind,
    frozen_provider_activation,
) -> None:
    """真实 TCP 连接在 pending read 时必须被客户端主动关闭。"""
    store, resolver, session_id = message_stream_context
    frames = _scenario_frames(provider, "reasoning")
    codec = get_protocol_codec(_protocol(provider))
    wire_frames = tuple(codec.encode(frame) for frame in frames)
    target_index = _target_frame_index(frames, provider=provider, stage="reasoning")
    server = _TCPGatedSSEServer(wire_frames, pause_after=target_index)
    await server.start()

    sessions_root = resolver.sessions_root
    saver = RolloutCheckpointSaver(sessions_root)
    thread_id = store._path_resolver.main_thread_id(session_id)
    job_id = f"job_provider_tcp_interrupt_{provider}"
    accepted, admission, owner, ingress_message = _accept_provider_turn(
        saver,
        session_id=session_id,
        thread_id=thread_id,
        job_id=job_id,
        turn_id=f"turn_provider_tcp_interrupt_{provider}",
        key=f"provider-tcp-interrupt:{provider}",
    )
    writer = await store.open(
        thread_id=thread_id,
        session_id=session_id,
        turn_id=str(accepted["turn_id"]),
        job_id=job_id,
    )
    subscription = await store.subscribe(writer.turn_stream_id)
    runtime = MessageStreamRuntime(writer)
    scope = TurnExecutionScope(writer.turn_stream_id)
    scope_token = set_current_turn_execution_scope(scope)
    sink_token = set_current_model_delta_sink(runtime)
    model_task: asyncio.Task[None] | None = None
    model = None
    try:
        model = replay_provider(provider, server.endpoint)
        prepared, snapshot, model_call_id = (
            await _prepare_sealed_provider_request(
                saver=saver,
                runtime=runtime,
                session_id=session_id,
                thread_id=thread_id,
                accepted=accepted,
                admission=admission,
                owner=owner,
                ingress_message=ingress_message,
                provider=provider,
                model=model,
                tool_set=ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=()),
                frozen_provider_activation=frozen_provider_activation,
                plan_key=f"provider-tcp-interrupt:{provider}:assembly",
            )
        )
        model_task = asyncio.create_task(
            _consume_model(
                model,
                prepared,
                owner=owner,
                admission=admission,
                thread_id=thread_id,
                model_call_id=model_call_id,
                snapshot=snapshot,
            )
        )
        target_event = await _read_until(
            subscription,
            [],
            lambda event: event.get("type") == "block.delta"
            and _event_payload(event).get("carrier_type")
            in {"reasoning", "reasoning_content", "thinking"},
            producer_task=model_task,
        )
        await asyncio.wait_for(server.target_sent.wait(), timeout=2)
        retained = await store.list_events(
            session_id=session_id,
            turn_stream_id=writer.turn_stream_id,
        )
        assert any(event["event_seq"] == target_event["event_seq"] for event in retained)
        assert server.sent_frame_count == target_index + 1
        assert server.connection_count == 1

        inbox = await AgentControlInbox.open(writer.turn_stream_id)
        coordinator = AgentLoopControlCoordinator(
            scope=scope,
            inbox=inbox,
            interrupt_decision=accepted_stream_interrupt(writer),
        )
        command = await inbox.accept(
            command_id=f"tcp_interrupt_{provider}",
            kind="interrupt",
            idempotency_key=f"tcp_interrupt_{provider}",
            payload={"reason": "user_requested"},
        )
        interrupt_event = await coordinator.process(command)
        assert interrupt_event["type"] == "interrupt.requested"
        with pytest.raises(ScopeCancelledError, match="user_requested"):
            await asyncio.wait_for(model_task, timeout=2)

        await asyncio.wait_for(server.client_closed.wait(), timeout=2)
        assert server.sent_frame_count == target_index + 1
        assert server.server_closed.is_set() is True
    finally:
        if model_task is not None and not model_task.done():
            await scope.cancel("test_cleanup")
            model_task.cancel()
            await asyncio.gather(model_task, return_exceptions=True)
        reset_current_model_delta_sink(sink_token)
        reset_current_turn_execution_scope(scope_token)
        await store.unsubscribe(subscription)
        await scope.close()
        if model is not None:
            await model.aclose()
        await server.close()


@pytest.mark.asyncio
async def test_interrupt_during_block_delta_admission_closes_started_block(
    message_stream_context: tuple[MessageStreamStore, SessionCatalogPathResolver, str],
) -> None:
    """delta 尚未线性化时中断，不能留下只有 block.started 的运行块。"""
    _, resolver, session_id = message_stream_context
    store = _BlockDeltaBarrierStore(path_resolver=resolver)
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id="job_block_delta_commit_race",
    )
    runtime = MessageStreamRuntime(writer)
    scope = TurnExecutionScope(writer.turn_stream_id)
    delta_task = asyncio.create_task(
        runtime.start_model("model_block_delta_race", "test-provider")
    )
    await asyncio.wait_for(delta_task, timeout=2)
    delta_task = asyncio.create_task(
        runtime.accept_message_chunk(
            AIMessageChunk(
                content=[
                    {
                        "type": "text",
                        "id": "block_race",
                        "index": 0,
                        "text": "尚未接纳",
                    }
                ]
            )
        )
    )
    await asyncio.wait_for(store.delta_commit_started.wait(), timeout=2)

    inbox = await AgentControlInbox.open(writer.turn_stream_id)
    coordinator = AgentLoopControlCoordinator(
        scope=scope,
        inbox=inbox,
        interrupt_decision=accepted_stream_interrupt(writer),
    )
    command = await inbox.accept(
        command_id="interrupt_block_delta_race",
        kind="interrupt",
        idempotency_key="interrupt_block_delta_race",
        payload={"reason": "user_requested"},
    )
    interrupt_event = await coordinator.process(command)
    assert interrupt_event["type"] == "interrupt.requested"

    store.release_delta_commit.set()
    with pytest.raises(MessageStreamTerminalError, match="中断闸门"):
        await asyncio.wait_for(delta_task, timeout=2)
    await runtime.finalize_interruption_facts()
    await writer.commit("stream.interrupted", {"interrupt_request_id": command.command_id, "status": "interrupted"})

    events = await store.list_events(
        session_id=session_id,
        turn_stream_id=writer.turn_stream_id,
    )
    event_types = [str(event["type"]) for event in events]
    assert "block.delta" not in event_types
    assert event_types.count("block.started") == 1
    assert event_types.count("block.completed") == 1
    assert event_types[-1] == "stream.interrupted"
    block_completed = next(
        event for event in events if event["type"] == "block.completed"
    )
    assert block_completed["payload"]["partial"] is True
    assert block_completed["payload"]["completion_reason"] == "user_interrupt"

    state = await store.get_state(writer.turn_stream_id)
    assert state["stream_status"] == "interrupted"
    assert all(block["status"] != "running" for block in state["blocks"])
    assert state["blocks"][0]["partial"] is True
    await scope.close()


@pytest.mark.asyncio
async def test_tool_interrupt_reaps_real_subprocess_and_projects_unknown_result(
    message_stream_context: tuple[MessageStreamStore, SessionCatalogPathResolver, str],
) -> None:
    """真实工具子进程被打断后必须回收，结果仍投影为未知。"""
    store, resolver, session_id = message_stream_context
    writer = await store.open(thread_id=store._path_resolver.main_thread_id(session_id),
        session_id=session_id,
        turn_id="job_real_subprocess_tool_interrupt",
    )
    runtime = MessageStreamRuntime(writer)
    scope = TurnExecutionScope(writer.turn_stream_id)
    process: asyncio.subprocess.Process | None = None
    process_wait_task: asyncio.Task[int] | None = None
    try:
        await runtime.start_model("model_real_subprocess", "test-provider")
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import time; time.sleep(60)",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        tool_scope = scope.child("subprocess-tool")

        async def stop_process(_reason: str) -> None:
            if process.returncode is None:
                process.terminate()
                await process.wait()

        tool_scope.register_abort(stop_process)
        await runtime.start_tool(
            tool_execution_id="exec_real_subprocess",
            tool_call_id="call_real_subprocess",
            tool_name="run_process",
        )
        process_wait_task = asyncio.create_task(process.wait())
        await asyncio.sleep(0.05)
        assert process.returncode is None

        inbox = await AgentControlInbox.open(writer.turn_stream_id)
        coordinator = AgentLoopControlCoordinator(
            scope=scope,
            inbox=inbox,
            interrupt_decision=accepted_stream_interrupt(writer),
        )
        command = await inbox.accept(
            command_id="interrupt_real_subprocess",
            kind="interrupt",
            idempotency_key="interrupt_real_subprocess",
            payload={"reason": "user_requested"},
        )
        interrupt_event = await coordinator.process(command)
        assert interrupt_event["type"] == "interrupt.requested"
        await asyncio.wait_for(process_wait_task, timeout=2)
        assert process.returncode is not None

        await runtime.finalize_interruption_facts()
        closing = (await writer.snapshot())["payload"]
        active = closing["active_state"]
        assert active["tool_execution_id"] == closing["tool_executions"][0]["tool_execution_id"]
        assert (active["status"], active["outcome"]) == ("completed", "outcome_unknown")
        await writer.commit("stream.interrupted", {"interrupt_request_id": command.command_id, "status": "interrupted"})
        events = await store.list_events(
            session_id=session_id,
            turn_stream_id=writer.turn_stream_id,
        )
        event_types = [str(event["type"]) for event in events]
        assert event_types[-1] == "stream.interrupted"
        assert event_types.index("tool.completed") > event_types.index(
            "interrupt.requested"
        )
        state = await store.get_state(writer.turn_stream_id)
        execution = state["tool_executions"][0]
        assert execution["status"] == "completed"
        assert execution["outcome"] == "outcome_unknown"
        assert execution["completion_reason"] == "provider_failed"

        await _assert_interrupt_after_restart(store, resolver, writer, state, events)
    finally:
        if process is not None and process.returncode is None:
            process.kill()
            await process.wait()
        if process_wait_task is not None and not process_wait_task.done():
            process_wait_task.cancel()
            await asyncio.gather(process_wait_task, return_exceptions=True)
        await scope.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["chat", "responses"])
async def test_provider_pending_read_crash_recovers_execution_lost(
    message_stream_context: tuple[MessageStreamStore, SessionCatalogPathResolver, str],
    model_stream_run: TestRunContext,
    provider: ProviderKind,
) -> None:
    """上游已实收、尝试未提交时强退，冷恢复在终态已提交、展示未写时再次强退。"""
    _, resolver, session_id = message_stream_context
    frames = _scenario_frames(provider, "reasoning")
    codec = get_protocol_codec(_protocol(provider))
    wire_frames = tuple(codec.encode(frame) for frame in frames)
    target_index = _target_frame_index(frames, provider=provider, stage="reasoning")
    server = _TCPGatedSSEServer(wire_frames, pause_after=target_index, complete_first=True)
    await server.start()
    turn_id = f"job_provider_crash_{provider}"
    worker: asyncio.subprocess.Process | None = None

    async def start_worker(*, recover: bool) -> Path:
        nonlocal worker
        name = f"crash-worker-{provider}-{'recover' if recover else 'send'}"
        ready_path = model_stream_run.artifacts_dir / f"{name}.ready"
        stderr_path = model_stream_run.artifacts_dir / f"{name}.stderr.log"
        with stderr_path.open("xb") as stderr:
            worker = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "tests.support.model_stream.crash_worker",
                "--provider", provider, "--endpoint", server.endpoint,
                "--sessions-root", str(resolver.sessions_root), "--session-id", session_id,
                "--turn-id", turn_id, "--ready-path", str(ready_path),
                *(["--recover"] if recover else []),
                cwd=Path.cwd(), stdout=asyncio.subprocess.DEVNULL, stderr=stderr,
            )
        await _wait_for_worker_ready(ready_path, worker, stderr_path=stderr_path)
        return ready_path

    try:
        ready = await start_worker(recover=False)
        await asyncio.wait_for(server.target_sent.wait(), timeout=2)
        assert worker is not None and worker.returncode is None
        first, request = server.requests
        assert json.loads(first) == json.loads(request)
        message, = json.loads(request)["messages" if provider == "chat" else "input"]
        assert message["role"] == "user"
        content = message["content"]
        if isinstance(content, list):
            part, = content
            content = part["text"]
        assert content == "测试后端崩溃恢复"

        probe = MessageStreamStore(path_resolver=resolver)
        probe_writer = await probe.open_existing(
            thread_id=probe._path_resolver.main_thread_id(session_id), session_id=session_id,
            turn_id=turn_id,
        )
        before_crash = await probe.list_events(
            session_id=session_id,
            turn_stream_id=probe_writer.turn_stream_id,
        )
        # 原进程确已展示思考，独立 reader 只能读到持久控制事实。
        assert ready.read_text(encoding="utf-8") == probe_writer.turn_stream_id
        assert before_crash == []

        worker.kill()
        await asyncio.wait_for(worker.wait(), timeout=12)
        await asyncio.wait_for(server.client_closed.wait(), timeout=2)
        assert server.sent_frame_count == target_index + 1

        thread_id = resolver.main_thread_id(session_id)

        def assert_attempt_absent(cold: RolloutCheckpointSaver) -> None:
            assert cold.find_sealed_context_for_provider_creation(
                session_id, thread_id, plan_creation_idempotency_key=f"{turn_id}:assembly",
            ) is None
            with cold._storage.storage.read_connection(session_id, thread_id) as connection:
                assert connection.execute(
                    "SELECT attempt,provider_received,outcome FROM model_calls",
                ).fetchall() == [(1, 1, "completed")]

        with RolloutCheckpointSaver(resolver.sessions_root) as cold:
            admission = cold.execution_admission_for_job(session_id, thread_id=thread_id, job_id=f"job_{turn_id}")
            assert cold.execution_terminal_result(admission) is None
            assert_attempt_absent(cold)
            original, = cold.read_canonical_items(session_id, thread_id)
            assert (original.semantic_kind, original.payload) == ("user_input", "测试后端崩溃恢复")

        marker = await start_worker(recover=True)
        worker.kill()
        await asyncio.wait_for(worker.wait(), timeout=12)
        commit_id = int(marker.read_text(encoding="utf-8"))
        restarted = MessageStreamStore(path_resolver=resolver)
        assert await restarted.list_events(
            session_id=session_id, turn_stream_id=probe_writer.turn_stream_id,
        ) == before_crash
        with RolloutCheckpointSaver(resolver.sessions_root) as cold:
            terminal = cold.execution_terminal_result(admission)
            assert terminal is not None and (terminal.commit_id, terminal.outcome) == (commit_id, "execution_lost")
            first_item, notice = cold.read_canonical_items(session_id, thread_id)
            assert first_item == original
            assert notice.item_id == f"item-checkpoint:execution_lost:{admission.execution_id}"
            assert (notice.semantic_kind, notice.turn_scope, notice.turn_id) == ("runtime_notice", "pending_next_turn", None)
            assert "上一次执行异常中止" in str(notice.payload)
            assert await restarted.reconcile_thread(session_id, thread_id, terminal_status_writer=cold) == 1
            assert await restarted.reconcile_thread(session_id, thread_id, terminal_status_writer=cold) == 0
            assert cold.execution_terminal_result(admission) == terminal
            assert_attempt_absent(cold)
            assert tuple(cold.read_canonical_items(session_id, thread_id)) == (original, notice)
        assert server.connection_count == len(server.requests) == 2
        recovered_writer = await restarted.open_existing(
            thread_id=restarted._path_resolver.main_thread_id(session_id), session_id=session_id,
            turn_id=turn_id,
        )
        events = await restarted.list_events(
            session_id=session_id,
            turn_stream_id=recovered_writer.turn_stream_id,
        )
        assert events[:len(before_crash)] == before_crash
        assert [event["type"] for event in events[len(before_crash):]] == ["stream.failed"]
        assert _event_payload(events[-1])["terminal_commit_id"] == commit_id
        assert "stream.interrupted" not in [event["type"] for event in events]

        state = await restarted.get_state(recovered_writer.turn_stream_id)
        assert state["stream_status"] == "failed"
        assert state["failure"]["code"] == "execution_lost"
        assert state["failure"]["after_interrupt_requested"] is False
        assert state["resumable"] is False
        assert state["recovery"]["status"] == "execution_lost"
        snapshot = await recovered_writer.snapshot()
        assert snapshot["event_seq"] == events[-1]["event_seq"]
        assert snapshot["payload"]["snapshot_seq"] == events[-1]["event_seq"]
        assert snapshot["payload"]["stream_status"] == "failed"
        assert snapshot["payload"]["active_state"]["kind"] == "terminal"
        reconnect_event = await _read_reconnect_terminal_event(
            restarted,
            session_id=session_id,
            turn_stream_id=recovered_writer.turn_stream_id,
            after_seq=int(events[-1]["event_seq"]) - 1,
        )
        assert reconnect_event["type"] == "stream.failed"
        assert reconnect_event["event_seq"] == events[-1]["event_seq"]
    finally:
        if worker is not None and worker.returncode is None:
            worker.kill()
            await worker.wait()
        await server.close()
