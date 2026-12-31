from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
    message_chunk_to_message,
)

from app.agents.providers.litellm_stream_types import _StreamPartState
from app.agents.providers.openai_responses import (
    BackyardOpenAIResponsesModel,
    ResponsesPayloadBuildTimeoutError,
    ResponsesStreamOpenTimeoutError,
)
from app.core.failures import is_provider_failure
from app.core.model_delta_context import (
    AgentRunLifecycleCallbackHandler,
    clear_model_run_id_queue,
    confirmed_tool_receiver,
    reset_current_model_delta_sink,
    set_current_model_delta_sink,
)
from app.runtime.network_proxy import ProxyRoutes

DIRECT_PROXY_ROUTES = ProxyRoutes(())


@pytest.mark.parametrize("status", ["completed", "incomplete"])
def test_responses_terminal_preserves_summary_completion_state(status):
    model = BackyardOpenAIResponsesModel(
        model="gpt-test", api_key="test-key", custom_llm_provider="openai", proxy_routes=DIRECT_PROXY_ROUTES,
    )
    details = {"reason": "max_output_tokens"} if status == "incomplete" else None
    _, _, _, chunk = model._convert_response_event(
        SimpleNamespace(type=f"response.{status}", response=SimpleNamespace(usage=None, incomplete_details=details)),
        current_index=-1, current_output_index=-1, current_sub_index=-1,
        part_state=_StreamPartState(), original_schema=None,
    )
    assert chunk.message.response_metadata["status"] == status
    assert chunk.message.response_metadata["incomplete_details"] == (details or {})


@pytest.mark.parametrize(("delta", "final_text", "expected"), [
    ("工具前的正文", "工具前的正文", None),
    ("工具前", "工具前的正文", "delivered_chars=3 final_chars=6 final_text_type=str"),
    ("工具前", {"unexpected": "私密正文"}, "delivered_chars=3 final_chars=None final_text_type=dict"),
])
def test_responses_text_done_reports_drift_without_logging_text(caplog, delta, final_text, expected) -> None:
    model = BackyardOpenAIResponsesModel(
        model="gpt-test", api_key="test-key", provider_id="fixture", custom_llm_provider="openai",
        proxy_routes=DIRECT_PROXY_ROUTES,
    )
    state = _StreamPartState()
    index, output_index, sub_index, chunk = model._convert_response_event(
        SimpleNamespace(type="response.output_text.delta", output_index=0, content_index=0, delta=delta),
        current_index=-1, current_output_index=-1, current_sub_index=-1, part_state=state, original_schema=None,
    )
    assert chunk.message.text == delta
    model._convert_response_event(
        SimpleNamespace(type="response.output_text.done", output_index=0, content_index=0,
                        item_id="msg_test", text=final_text),
        current_index=index, current_output_index=output_index, current_sub_index=sub_index,
        part_state=state, original_schema=None,
    )
    diagnostics = [record.getMessage() for record in caplog.records if "正文增量与结束帧不一致" in record.getMessage()]
    if expected is not None:
        assert len(diagnostics) == 1
        assert f"provider=fixture model=gpt-test output_index=0 content_index=0 {expected}" in diagnostics[0]
        assert "工具前" not in diagnostics[0]
        assert "私密正文" not in diagnostics[0]
    else:
        assert diagnostics == []


@pytest.fixture
def responses_function_events():
    def build(mode: str):
        arguments = ['{"lane":"left"}', '{"lane":"right"}']
        events = [SimpleNamespace(
            type="response.output_item.added", output_index=index,
            item={"type": "function_call", "id": f"fc_{index}", "call_id": f"call_{index}",
                  "name": "invoke_extension_tool",
                  "arguments": "{}" if mode in {"placeholder", "placeholder_with_delta"}
                  else body if mode in {"added", "added_and_delta", "added_and_partial"} else ""},
        ) for index, body in enumerate(arguments)]
        if mode in {"partial", "complete", "added_and_partial", "placeholder_with_delta"}:
            events.extend(SimpleNamespace(
                type="response.function_call_arguments.delta", output_index=index,
                item_id=f"fc_{index}", delta=body[:8] if mode in {"partial", "added_and_partial"} else body,
            ) for index, body in enumerate(arguments))
        elif mode == "added_and_delta":
            # 完整快照之后仍从头发送分片，两个调用的分片交错到达。
            for offset in range(0, max(map(len, arguments)), 5):
                events.extend(SimpleNamespace(
                    type="response.function_call_arguments.delta", output_index=index,
                    item_id=f"fc_{index}", delta=body[offset:offset + 5],
                ) for index, body in enumerate(arguments) if offset < len(body))
        for index, body in enumerate(arguments):
            events.extend([
                SimpleNamespace(type="response.function_call_arguments.done", output_index=index,
                                item_id=f"fc_{index}", arguments=body),
                SimpleNamespace(type="response.output_item.done", output_index=index,
                                item={"type": "function_call", "id": f"fc_{index}", "call_id": f"call_{index}",
                                      "name": "invoke_extension_tool", "arguments": body}),
            ])
        events.append(SimpleNamespace(type="response.completed", response=SimpleNamespace(usage=None)))
        return events
    return build


@pytest.mark.parametrize("mode", [
    "done_only", "partial", "complete", "added", "added_and_delta", "added_and_partial",
    "placeholder", "placeholder_with_delta",
])
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_responses_done_arguments_preserve_parallel_calls_in_both_entries(
    monkeypatch: pytest.MonkeyPatch, responses_function_events, mode: str, asynchronous: bool,
) -> None:
    events = responses_function_events(mode)

    async def async_events():
        for event in events:
            yield event

    async def open_async(**_payload):
        return async_events()

    monkeypatch.setattr("app.agents.providers.openai_responses.litellm.responses", lambda **_payload: iter(events))
    monkeypatch.setattr("app.agents.providers.openai_responses.litellm.aresponses", open_async)
    model = BackyardOpenAIResponsesModel(
        model="gpt-test", api_key="test-key", custom_llm_provider="openai", invocation_purpose="tool_test",
        proxy_routes=DIRECT_PROXY_ROUTES,
    )
    messages: list[BaseMessage] = [HumanMessage(content="调用两次工具")]
    chunks = [chunk async for chunk in model._astream(messages)] if asynchronous else list(model._stream(messages))
    merged = chunks[0]
    for chunk in chunks[1:]:
        merged += chunk
    result = message_chunk_to_message(merged.message)
    assert isinstance(result, AIMessage)
    assert not result.invalid_tool_calls
    assert result.tool_calls == [
        {"type": "tool_call", "id": f"call_{index}", "name": "invoke_extension_tool", "args": {"lane": lane}}
        for index, lane in enumerate(("left", "right"))
    ]


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_responses_terminal_rejects_unconfirmed_added_arguments(
    monkeypatch: pytest.MonkeyPatch, responses_function_events, asynchronous: bool,
) -> None:
    source = responses_function_events("added")
    events = [*source[:2], source[-1]]

    async def async_events():
        for event in events:
            yield event

    async def open_async(**_payload):
        return async_events()

    monkeypatch.setattr("app.agents.providers.openai_responses.litellm.responses", lambda **_payload: iter(events))
    monkeypatch.setattr("app.agents.providers.openai_responses.litellm.aresponses", open_async)
    model = BackyardOpenAIResponsesModel(
        model="gpt-test", api_key="test-key", custom_llm_provider="openai", invocation_purpose="tool_test",
        proxy_routes=DIRECT_PROXY_ROUTES,
    )
    with pytest.raises(RuntimeError, match="工具参数未完成") as failure:
        if asynchronous:
            _ = [chunk async for chunk in model._astream([HumanMessage(content="调用工具")])]
        else:
            list(model._stream([HumanMessage(content="调用工具")]))
    assert is_provider_failure(failure.value)


@pytest.mark.parametrize("failure", ["arguments", "done_mismatch", "item_id", "call_id", "name", "late_delta"])
def test_responses_completion_conflicts_fail_before_dispatch(responses_function_events, failure: str) -> None:
    events = responses_function_events("complete")
    if failure == "arguments":
        events[4].arguments = '{"lane":"other"}'
    elif failure == "done_mismatch":
        events[5].item["arguments"] = '{"lane":"other"}'
    elif failure == "item_id":
        events[4].item_id = "fc_1"
    elif failure in {"call_id", "name"}:
        events[5].item[failure] = "different"
    else:
        events.insert(6, SimpleNamespace(type="response.function_call_arguments.delta", output_index=0,
                                         item_id="fc_0", delta=" "))
    model = BackyardOpenAIResponsesModel(model="gpt-test", api_key="test-key", custom_llm_provider="openai", proxy_routes=DIRECT_PROXY_ROUTES)
    state = _StreamPartState()
    with pytest.raises(RuntimeError, match="冲突|完成后"):
        for event in events:
            model._convert_response_event(event, current_index=-1, current_output_index=-1,
                                          current_sub_index=-1, part_state=state, original_schema=None)


@pytest.mark.parametrize(("arguments", "error_type"), [('{"lane":"left"', RuntimeError), ("[]", TypeError)])
def test_responses_done_rejects_non_object_or_unfinished_json(
    responses_function_events, arguments: str, error_type: type[Exception],
) -> None:
    events = responses_function_events("done_only")
    events[2].arguments = arguments
    model = BackyardOpenAIResponsesModel(
        model="gpt-test", api_key="test-key", custom_llm_provider="openai", proxy_routes=DIRECT_PROXY_ROUTES,
    )
    state = _StreamPartState()
    with pytest.raises(error_type, match="完成参数.*JSON"):
        for event in events:
            model._convert_response_event(event, current_index=-1, current_output_index=-1,
                                          current_sub_index=-1, part_state=state, original_schema=None)


@pytest.mark.asyncio
async def test_responses_stream_open_has_a_bounded_provider_timeout(monkeypatch):
    upstream_entered = asyncio.Event()
    upstream_released = asyncio.Event()

    async def response_events():
        yield SimpleNamespace(
            type="response.completed",
            response=SimpleNamespace(usage=None),
        )

    async def fake_aresponses(**payload):
        assert payload["model"] == "gpt-5.6-luna"
        assert payload["custom_llm_provider"] == "chatgpt"
        upstream_entered.set()
        await upstream_released.wait()
        return response_events()

    monkeypatch.setattr(
        "app.agents.providers.openai_responses.litellm.aresponses",
        fake_aresponses,
    )
    monkeypatch.setattr(
        "app.agents.providers.openai_responses.DEFAULT_RESPONSES_STREAM_OPEN_TIMEOUT_SECONDS",
        0.01,
    )
    model = BackyardOpenAIResponsesModel(
        model="gpt-5.6-luna",
        api_base="https://chatgpt.com/backend-api/codex",
        api_key="",
        custom_llm_provider="chatgpt",
        provider_id="backup_4",
        litellm_session_id="ses_latency_probe",
        responses_store=False,
        responses_include=["reasoning.encrypted_content"],
        invocation_purpose="tool_test",
        proxy_routes=DIRECT_PROXY_ROUTES,
    )

    first_chunk = asyncio.create_task(
        anext(model._astream([HumanMessage(content="只回复 OK")]))
    )
    await asyncio.wait_for(upstream_entered.wait(), timeout=0.5)
    with pytest.raises(ResponsesStreamOpenTimeoutError, match="未建立事件流") as raised:
        await asyncio.wait_for(first_chunk, timeout=0.5)
    assert is_provider_failure(raised.value)


@pytest.mark.asyncio
async def test_responses_provider_open_preserves_and_marks_original_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class UpstreamError(RuntimeError):
        status_code = 503

    error = UpstreamError("Responses upstream failed")

    async def fail_aresponses(**_payload):
        raise error

    monkeypatch.setattr(
        "app.agents.providers.openai_responses.litellm.aresponses",
        fail_aresponses,
    )
    model = BackyardOpenAIResponsesModel(
        model="gpt-5.6-luna",
        api_base="https://example.com/v1",
        api_key="test-key",
        custom_llm_provider="openai",
        provider_id="primary",
        invocation_purpose="tool_test",
        proxy_routes=DIRECT_PROXY_ROUTES,
    )

    with pytest.raises(UpstreamError) as raised:
        async for _chunk in model._astream([HumanMessage(content="hi")]):
            pass

    assert raised.value is error
    assert raised.value.status_code == 503
    assert is_provider_failure(error)


@pytest.mark.asyncio
async def test_responses_stream_iterator_acquisition_marks_original_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = RuntimeError("upstream Responses stream is not async iterable")

    class InvalidStream:
        def __aiter__(self):
            raise error

    async def fake_aresponses(**_payload):
        return InvalidStream()

    monkeypatch.setattr(
        "app.agents.providers.openai_responses.litellm.aresponses",
        fake_aresponses,
    )
    model = BackyardOpenAIResponsesModel(
        model="gpt-5.6-luna",
        api_base="https://example.com/v1",
        api_key="test-key",
        custom_llm_provider="openai",
        provider_id="primary",
        invocation_purpose="tool_test",
        proxy_routes=DIRECT_PROXY_ROUTES,
    )

    with pytest.raises(RuntimeError) as raised:
        async for _chunk in model._astream([HumanMessage(content="hi")]):
            pass

    assert raised.value is error
    assert is_provider_failure(error)


def test_sync_responses_iterator_acquisition_marks_original_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = RuntimeError("upstream Responses stream is not iterable")

    class InvalidStream:
        def __iter__(self):
            raise error

    monkeypatch.setattr(
        "app.agents.providers.openai_responses.litellm.responses",
        lambda **_payload: InvalidStream(),
    )
    model = BackyardOpenAIResponsesModel(
        model="gpt-5.6-luna",
        api_base="https://example.com/v1",
        api_key="test-key",
        custom_llm_provider="openai",
        provider_id="primary",
        invocation_purpose="tool_test",
        proxy_routes=DIRECT_PROXY_ROUTES,
    )

    with pytest.raises(RuntimeError) as raised:
        next(model._stream([HumanMessage(content="hi")]))

    assert raised.value is error
    assert is_provider_failure(error)


@pytest.mark.asyncio
async def test_responses_payload_preparation_does_not_block_event_loop(monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    ticks = asyncio.Event()

    async def response_events():
        yield SimpleNamespace(
            type="response.completed",
            response=SimpleNamespace(usage=None),
        )

    async def fake_aresponses(**_payload):
        return response_events()

    model = BackyardOpenAIResponsesModel(
        model="gpt-5.6-luna",
        api_base="https://chatgpt.com/backend-api/codex",
        api_key="",
        custom_llm_provider="chatgpt",
        provider_id="backup_4",
        responses_store=False,
        invocation_purpose="tool_test",
        proxy_routes=DIRECT_PROXY_ROUTES,
    )
    original_payload_builder = model._responses_payload

    def slow_payload_builder(*args, **kwargs):
        entered.set()
        release.wait(timeout=1)
        return original_payload_builder(*args, **kwargs)

    monkeypatch.setattr(model, "_responses_payload", slow_payload_builder)
    monkeypatch.setattr(
        "app.agents.providers.openai_responses.litellm.aresponses",
        fake_aresponses,
    )

    async def observe_event_loop():
        await asyncio.sleep(0.01)
        ticks.set()

    stream_task = asyncio.create_task(
        anext(model._astream([HumanMessage(content="只回复 OK")]))
    )
    await asyncio.wait_for(asyncio.to_thread(entered.wait, 0.5), timeout=0.6)
    await asyncio.wait_for(observe_event_loop(), timeout=0.1)
    assert not stream_task.done()

    release.set()
    chunk = await asyncio.wait_for(stream_task, timeout=0.5)

    assert ticks.is_set()
    assert chunk.message.chunk_position == "last"


@pytest.mark.asyncio
async def test_responses_payload_timeout_is_reported_before_provider_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = threading.Event()

    async def fake_aresponses(**_payload):
        raise AssertionError("payload 投影超时后不应调用 provider")

    model = BackyardOpenAIResponsesModel(
        model="gpt-5.6-luna",
        api_base="https://chatgpt.com/backend-api/codex",
        api_key="",
        custom_llm_provider="chatgpt",
        provider_id="backup_4",
        responses_store=False,
        invocation_purpose="tool_test",
        proxy_routes=DIRECT_PROXY_ROUTES,
    )

    def timed_out_payload(*_args, **kwargs):
        entered.set()
        assert kwargs["deadline"] > 0
        raise ResponsesPayloadBuildTimeoutError("历史 payload 投影测试超时")

    monkeypatch.setattr(model, "_responses_payload", timed_out_payload)
    monkeypatch.setattr(
        "app.agents.providers.openai_responses.litellm.aresponses",
        fake_aresponses,
    )

    stream_task = asyncio.create_task(
        anext(model._astream([HumanMessage(content="只回复 OK")]))
    )
    await asyncio.wait_for(asyncio.to_thread(entered.wait, 0.5), timeout=0.6)
    with pytest.raises(
        ResponsesPayloadBuildTimeoutError, match="历史 payload"
    ) as raised:
        await asyncio.wait_for(stream_task, timeout=0.5)
    assert not is_provider_failure(raised.value)


@pytest.mark.asyncio
async def test_responses_payload_build_watchdog_does_not_wait_for_blocked_builder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = threading.Event()
    release = threading.Event()
    provider_called = False

    async def fake_aresponses(**_payload):
        nonlocal provider_called
        provider_called = True
        raise AssertionError("payload 构造超时后不应调用 provider")

    model = BackyardOpenAIResponsesModel(
        model="gpt-5.6-luna",
        api_base="https://chatgpt.com/backend-api/codex",
        api_key="",
        custom_llm_provider="chatgpt",
        provider_id="backup_4",
        responses_store=False,
        invocation_purpose="tool_test",
        proxy_routes=DIRECT_PROXY_ROUTES,
    )

    def blocked_payload_builder(*_args, **_kwargs):
        entered.set()
        release.wait(timeout=1)
        return {"model": "gpt-5.6-luna", "input": []}

    monkeypatch.setattr(model, "_responses_payload", blocked_payload_builder)
    monkeypatch.setattr(
        "app.agents.providers.openai_responses.litellm.aresponses",
        fake_aresponses,
    )
    monkeypatch.setattr(
        "app.agents.providers.openai_responses.DEFAULT_RESPONSES_PAYLOAD_BUILD_TIMEOUT_SECONDS",
        0.01,
    )

    stream_task = asyncio.create_task(
        anext(model._astream([HumanMessage(content="只回复 OK")]))
    )
    try:
        await asyncio.wait_for(asyncio.to_thread(entered.wait, 0.5), timeout=0.6)
        with pytest.raises(ResponsesPayloadBuildTimeoutError, match="payload 构造"):
            await asyncio.wait_for(stream_task, timeout=0.5)
        assert not provider_called
    finally:
        release.set()


@pytest.mark.asyncio
async def test_responses_semantic_delta_reaches_hook_before_langchain_yield(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def response_events():
        yield SimpleNamespace(type="response.output_text.delta", output_index=0, content_index=0, delta="完成")
        yield SimpleNamespace(
            type="response.completed", response=SimpleNamespace(usage=None)
        )

    async def fake_aresponses(**_payload):
        return response_events()

    monkeypatch.setattr(
        "app.agents.providers.openai_responses.litellm.aresponses",
        fake_aresponses,
    )
    model = BackyardOpenAIResponsesModel(
        model="gpt-test",
        api_key="test-key",
        custom_llm_provider="openai",
        invocation_purpose="tool_test",
        proxy_routes=DIRECT_PROXY_ROUTES,
    )
    observed: list[str] = []

    class RecordingSink:
        async def accept_message_chunk(
            self,
            chunk: AIMessageChunk,
            *,
            model_call_id: str | None = None,
        ) -> None:
            del chunk
            observed.append(f"hook:{model_call_id or 'unbound'}")

    token = set_current_model_delta_sink(RecordingSink())
    try:
        chunks = []
        async for chunk in model._astream([HumanMessage(content="hi")]):
            observed.append("yield")
            chunks.append(chunk)
    finally:
        reset_current_model_delta_sink(token)

    assert observed == ["hook:unbound", "yield", "yield"]
    assert [chunk.message.text for chunk in chunks] == ["完成", ""]
    assert chunks[-1].message.chunk_position == "last"


@pytest.mark.asyncio
async def test_failed_responses_stream_open_cannot_rebind_successor_tool_deltas(
    monkeypatch: pytest.MonkeyPatch, responses_function_events,
) -> None:
    class Sink:
        def __init__(self) -> None:
            self.tool_runs: set[str | None] = set()

        async def accept_message_chunk(self, message, *, model_call_id=None):
            if message.tool_call_chunks:
                self.tool_runs.add(model_call_id)

    async def open_stream(**payload):
        if payload["model"] == "failed-first":
            raise RuntimeError("无法建立上游流")

        async def events():
            for event in responses_function_events("done_only"):
                yield event

        return events()

    monkeypatch.setattr("app.agents.providers.openai_responses.litellm.aresponses", open_stream)
    options = {
        "api_key": "test-key", "custom_llm_provider": "openai",
        "invocation_purpose": "tool_test", "proxy_routes": DIRECT_PROXY_ROUTES,
    }
    failed = BackyardOpenAIResponsesModel(model="failed-first", **options)
    successor = BackyardOpenAIResponsesModel(model="successor", **options)
    sink = Sink()
    lifecycle = AgentRunLifecycleCallbackHandler(sink)
    token = set_current_model_delta_sink(sink)
    try:
        await lifecycle.on_chat_model_start(run_id="failed-run")
        with pytest.raises(RuntimeError, match="无法建立上游流"):
            await anext(failed._astream([HumanMessage(content="调用工具")]))
        await lifecycle.on_chat_model_start(run_id="new-run")
        _ = [chunk async for chunk in successor._astream([HumanMessage(content="调用工具")])]
        assert sink.tool_runs == {"new-run"}
    finally:
        clear_model_run_id_queue(sink)
        reset_current_model_delta_sink(token)


@pytest.mark.parametrize("mode", ["gap", "duplicate", "late", "late_add", "conflict", "incomplete", "truncated", "interrupted"])
async def test_only_proven_tool_prefix_reaches_the_active_attempt(monkeypatch, responses_function_events, mode):
    events = responses_function_events("placeholder")
    a, b, args_a, done_a, args_b, done_b, terminal = events
    sequence = [b, args_b, done_b]
    if mode != "gap":
        sequence.extend([a, args_a])
    if mode == "incomplete":
        done_a.item["status"] = "in_progress"
    if mode == "interrupted":
        terminal.type = "response.incomplete"
    if mode not in {"gap", "truncated", "late", "interrupted"}:
        sequence.extend([done_a, done_a])
    if mode == "conflict":
        terminal.response.output = [done_b.item, done_a.item]
    if mode not in {"gap", "truncated"}:
        sequence.append(terminal)
    if mode == "late":
        sequence.append(done_a)
    if mode == "late_add":
        sequence = [terminal, a, args_a, done_a]

    seen = []

    async def receive(source, index, call):
        seen.append((source, index, call["id"], call["args"]["lane"]))

    async def stream():
        for event in sequence:
            if event is done_b:
                assert not seen
            yield event

    async def open_stream(**_payload):
        return stream()

    monkeypatch.setattr("app.agents.providers.openai_responses.litellm.aresponses", open_stream)
    model = BackyardOpenAIResponsesModel(
        model="gpt-test", api_key="test-key", custom_llm_provider="openai", invocation_purpose="tool_test",
        proxy_routes=DIRECT_PROXY_ROUTES,
    )
    token = confirmed_tool_receiver.set(receive)
    try:
        async def consume():
            iterator = model._astream([HumanMessage(content="调用工具")], run_manager=SimpleNamespace(
                run_id="attempt", on_llm_new_token=AsyncMock(),
            ))
            return [item async for item in iterator]

        if mode in {"gap", "truncated", "conflict", "incomplete", "interrupted", "late_add"}:
            with pytest.raises(RuntimeError, match={"conflict": "最终声明冲突", "incomplete": "项未正常完成"}.get(mode, "terminal|结束")):
                await consume()
        else:
            await consume()
        assert seen == ([("attempt", 0, "call_0", "left"), ("attempt", 1, "call_1", "right")]
                        if mode in {"duplicate", "conflict"} else [])
    finally:
        confirmed_tool_receiver.reset(token)
