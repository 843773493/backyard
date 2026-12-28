"""upstream attempt 记录不得随进程内调用次数累积。

历史缺陷：trace 回调挂在 LiteLLM 全局回调表上，而该表只增不减，导致第 N 次
模型调用的日志里出现 N 条 attempt（见 ses_019c546afc9f7b4b8a2048025ee8bebc）。
"""
from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Callable
from contextlib import aclosing
from pathlib import Path
from types import SimpleNamespace

import litellm
import pytest
from langchain_core.messages import HumanMessage, SystemMessage
from litellm.types.llms.openai import ResponsesAPIResponse
from openai.types.responses.response import IncompleteDetails

from app.agents.providers.litellm_chat import BackyardLiteLLMChatModel
from app.agents.providers.openai_responses import (
    BackyardOpenAIResponsesModel,
    ResponsesStreamOpenTimeoutError,
)
from app.agents.upstream_attempts import (
    begin_upstream_attempts,
    end_upstream_attempts,
    record_upstream_attempt,
    record_upstream_error,
)
from app.core.failures import is_provider_failure
from app.runtime.model_stream import ModelStreamTransportController
from app.runtime.network_proxy import ProxyRoutes
from app.runtime.provider_errors import classify_provider_failure
from app.testing.model_stream import (
    load_model_stream_config,
)
from tests.support.model_stream.replay_provider import replay_provider

CHAT_CONFIG_PATH = (
    Path.cwd() / "configs" / "tests" / "model_stream" / "model_stream_chat_basic.jsonc"
)
RESPONSES_CONFIG_PATH = (
    Path.cwd() / "configs" / "tests" / "model_stream" / "model_stream_responses_reasoning_text.jsonc"
)


@pytest.fixture
def assert_provider_failure_facts(caplog: pytest.LogCaptureFixture) -> Callable[[str, BaseException], None]:
    caplog.set_level("ERROR", logger="app.core.failures")

    def check(detail: str, error: BaseException) -> None:
        expected = f"模型执行失败: stage=execution-provider, error={type(error).__name__}"
        if isinstance(error, OSError):
            expected += f", errno={error.errno}"
        assert detail.startswith(expected + ", reason=")
        assert any(record.exc_info is None and type(error).__name__ in record.getMessage()
                   for record in caplog.records)
        assert str(error) in detail

    return check


def test_native_io_attempt_error_keeps_known_file_target_and_reason() -> None:
    token = begin_upstream_attempts()
    record_upstream_attempt(model="test", provider="openai",
                            api_base=None, call_type="completion", dispatch_ref=None)
    error = FileNotFoundError(2, "missing at /private/model-input", "/private/model-input")
    record_upstream_error(error)
    attempts = end_upstream_attempts(token)
    assert attempts[0]["error"] == "执行系统 I/O 失败: error=FileNotFoundError, errno=2, reason=missing at /private/model-input, filename='/private/model-input'"
    assert "/private/model-input" in attempts[0]["error"]
    assert error.filename == "/private/model-input"


async def _capture(model, messages) -> list[dict]:
    token = begin_upstream_attempts()
    async for _chunk in model.astream(messages):
        pass
    return end_upstream_attempts(token)


@pytest.fixture
async def stream_model(request: pytest.FixtureRequest):
    protocol = getattr(request, "param", "chat")
    path = RESPONSES_CONFIG_PATH if protocol == "responses" else CHAT_CONFIG_PATH
    controller = ModelStreamTransportController.configure(load_model_stream_config(path))
    assert controller is not None
    async with aclosing(controller), aclosing(replay_provider(protocol, invocation_purpose="tool_test")) as model:
        yield model


@pytest.mark.asyncio
@pytest.mark.parametrize(("stream_model", "call_type"), [("chat", "acompletion"), ("responses", "aresponses")],
                         indirect=["stream_model"])
async def test_attempts_do_not_accumulate_across_calls(stream_model, call_type: str) -> None:
    for round_index in range(4):
        attempts = await _capture(
            stream_model,
            [SystemMessage(content="s"), HumanMessage(content=f"第 {round_index} 轮")],
        )
        assert len(attempts) == 1, f"第 {round_index} 轮 attempts={len(attempts)}"
        assert attempts[0]["call_type"] == call_type
        assert attempts[0]["api_base"] == "https://provider.invalid/v1"
        assert attempts[0]["response"] is not None


@pytest.mark.asyncio
async def test_model_calls_leave_litellm_callback_tables_untouched(stream_model) -> None:
    for round_index in range(3):
        await _capture(
            stream_model,
            [SystemMessage(content="s"), HumanMessage(content=f"第 {round_index} 轮")],
        )
    assert litellm.input_callback == []
    assert litellm.success_callback == []
    assert litellm.failure_callback == []


@pytest.fixture
def failed_provider(
    monkeypatch: pytest.MonkeyPatch, protocol: str, failure_stage: str,
) -> tuple[BackyardLiteLLMChatModel | BackyardOpenAIResponsesModel, RuntimeError]:
    error = RuntimeError(f"original {protocol} {failure_stage} overloaded")

    class FailedStream:
        @property
        def logging_obj(self):
            raise AssertionError("不得通过 LiteLLM 私有日志回填请求")


        def __iter__(self):
            if failure_stage == "iterator":
                raise error
            return self

        def __next__(self):
            if failure_stage == "response.failed":
                body = {"response": {"error": {"code": "invalid_prompt", "message": "invalid prompt"}}}
                return SimpleNamespace(type=failure_stage, model_dump=lambda: body)
            if failure_stage == "error":
                body = {"code": "server_is_overloaded", "message": "try later", "headers": {"Retry-After": "60"}}
                return SimpleNamespace(type=failure_stage, model_dump=lambda: body)
            raise error

        def __aiter__(self):
            if failure_stage == "iterator":
                raise error
            return self

        async def __anext__(self):
            return next(self)

        def close(self) -> None:
            pass

    def open_stream(**_kwargs: object) -> FailedStream:
        if failure_stage == "open":
            raise error
        return FailedStream()

    async def open_async_stream(**kwargs: object) -> FailedStream:
        return open_stream(**kwargs)

    model: BackyardLiteLLMChatModel | BackyardOpenAIResponsesModel
    if protocol == "responses":
        monkeypatch.setattr("app.agents.providers.openai_responses.litellm.responses", open_stream)
        monkeypatch.setattr("app.agents.providers.openai_responses.litellm.aresponses", open_async_stream)
        model = BackyardOpenAIResponsesModel(
            model="test-model", api_key="test-key", api_base="https://example.com/v1",
            custom_llm_provider="openai", invocation_purpose="tool_test",
            proxy_routes=ProxyRoutes(()),
        )
    else:
        def chat_open(**kwargs: object) -> FailedStream:
            return open_stream(**kwargs)

        async def chat_async_open(**kwargs: object) -> FailedStream:
            return open_stream(**kwargs)

        monkeypatch.setattr("app.runtime.litellm_runtime.litellm.completion", chat_open)
        monkeypatch.setattr("app.runtime.litellm_runtime.litellm.acompletion", chat_async_open)
        model = BackyardLiteLLMChatModel(
            model="test-model", api_key="test-key", api_base="https://example.com/v1",
            custom_llm_provider="openai", invocation_purpose="tool_test", max_retries=0,
            proxy_routes=ProxyRoutes(()),
        )
    return model, error


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["chat_completions", "responses"])
@pytest.mark.parametrize("failure_stage", ["open", "iterator", "next"])
@pytest.mark.parametrize("is_async", [False, True])
async def test_upstream_attempt_keeps_original_error_after_outer_failure(
    failed_provider: tuple[BackyardLiteLLMChatModel | BackyardOpenAIResponsesModel, RuntimeError],
    protocol: str, failure_stage: str, is_async: bool,
    assert_provider_failure_facts: Callable[[str, BaseException], None],
) -> None:
    model, error = failed_provider
    token = begin_upstream_attempts()
    try:
        with pytest.raises(RuntimeError) as raised:
            if is_async:
                async for _chunk in model._astream([HumanMessage(content="hello")]):
                    pass
            else:
                list(model._stream([HumanMessage(content="hello")]))
        record_upstream_error(RuntimeError("outer provider-profile-change-requires-rebuild"))
    finally:
        attempts = end_upstream_attempts(token)

    assert raised.value is error
    assert is_provider_failure(error)
    assert len(attempts) == 1
    attempt = attempts[0]
    assert str(error) == f"original {protocol} {failure_stage} overloaded"
    assert_provider_failure_facts(attempt["error"], error)
    assert attempt["response"] is None
    assert attempt["model"] == "test-model"
    assert attempt["sealed_dispatch"] is None
    assert "request" not in attempt
    assert attempt["call_type"] == (
        ("aresponses" if is_async else "responses") if protocol == "responses"
        else ("acompletion" if is_async else "completion")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["responses"])
@pytest.mark.parametrize("failure_stage", ["response.failed", "error"])
@pytest.mark.parametrize("is_async", [False, True])
async def test_responses_failure_event_settles_attempt_before_outer_failure(
    failed_provider: tuple[BackyardLiteLLMChatModel | BackyardOpenAIResponsesModel, RuntimeError],
    is_async: bool, failure_stage: str,
    assert_provider_failure_facts: Callable[[str, BaseException], None],
) -> None:
    model, _error = failed_provider
    token = begin_upstream_attempts()
    try:
        with pytest.raises(RuntimeError, match="LiteLLM Responses 请求失败") as raised:
            if is_async:
                async for _chunk in model._astream([HumanMessage(content="hello")]):
                    pass
            else:
                list(model._stream([HumanMessage(content="hello")]))
        record_upstream_error(RuntimeError("outer routing failed"))
    finally:
        attempts = end_upstream_attempts(token)
    assert is_provider_failure(raised.value)
    fact = classify_provider_failure(raised.value)
    if failure_stage == "response.failed":
        assert fact.kind == "permanent"
        assert fact.retry_at is None
    else:
        assert fact.kind == "transient"
        assert fact.retry_at is not None
    assert len(attempts) == 1
    assert_provider_failure_facts(attempts[0]["error"], raised.value)
    assert attempts[0]["response"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("is_async", [False, True])
async def test_nonstream_chat_sends_message_but_only_logs_attempt_metadata(
    monkeypatch: pytest.MonkeyPatch, is_async: bool,
) -> None:
    requests: list[dict[str, object]] = []

    def complete(**kwargs: object) -> dict:
        requests.append(kwargs)
        return {"choices": [{"message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}]}

    async def acomplete(**kwargs: object) -> dict:
        return complete(**kwargs)

    monkeypatch.setattr("app.runtime.litellm_runtime.litellm.completion", complete)
    monkeypatch.setattr("app.runtime.litellm_runtime.litellm.acompletion", acomplete)
    model = BackyardLiteLLMChatModel(
        model="test-model", api_key="test-key", custom_llm_provider="openai",
        invocation_purpose="tool_test", streaming=False,
        proxy_routes=ProxyRoutes(()),
    )
    token = begin_upstream_attempts()
    try:
        result = await model._agenerate([HumanMessage(content="hello")], stream=False) if is_async else model._generate([HumanMessage(content="hello")], stream=False)
    finally:
        attempts = end_upstream_attempts(token)
    assert len(requests) == 1 and requests[0].get("stream") is not True
    assert result.generations[0].message.text == "done"
    attempt, = attempts
    assert "request" not in attempt
    assert requests[0]["messages"] == [{"role": "user", "content": "hello"}]
    assert attempt["response"] == {"finish_reason": "stop"}


@pytest.mark.asyncio
async def test_responses_attempt_keeps_detailed_open_timeout(
    monkeypatch: pytest.MonkeyPatch,
    assert_provider_failure_facts: Callable[[str, BaseException], None],
) -> None:
    async def never_open(**_kwargs: object) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr("app.agents.providers.openai_responses.litellm.aresponses", never_open)
    monkeypatch.setattr("app.agents.providers.openai_responses.DEFAULT_RESPONSES_STREAM_OPEN_TIMEOUT_SECONDS", 0.01)
    model = BackyardOpenAIResponsesModel(
        model="test-model", api_key="test-key", custom_llm_provider="openai",
        invocation_purpose="tool_test",
        proxy_routes=ProxyRoutes(()),
    )
    token = begin_upstream_attempts()
    try:
        with pytest.raises(ResponsesStreamOpenTimeoutError) as raised:
            async for _chunk in model._astream([HumanMessage(content="hello")]):
                pass
        record_upstream_error(RuntimeError("outer routing failed"))
    finally:
        attempts = end_upstream_attempts(token)
    assert_provider_failure_facts(attempts[0]["error"], raised.value)
    assert "provider=openai model=test-model timeout_seconds=0.01" in str(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("is_async", [False, True])
async def test_empty_chat_retry_settles_each_attempt_before_next_request(
    monkeypatch: pytest.MonkeyPatch, is_async: bool,
    caplog: pytest.LogCaptureFixture,
    assert_provider_failure_facts: Callable[[str, BaseException], None],
) -> None:
    class EmptyStream:
        @property
        def logging_obj(self):
            raise AssertionError("不得通过 LiteLLM 私有日志回填请求")

        received_finish_reason = None
        intermittent_finish_reason = None

        def __iter__(self):
            return self

        def __next__(self):
            raise StopIteration

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        def close(self) -> None:
            pass

    def open_stream(**_kwargs: object) -> EmptyStream:
        return EmptyStream()

    async def open_async_stream(**_kwargs: object) -> EmptyStream:
        return EmptyStream()

    monkeypatch.setattr("app.runtime.litellm_runtime.litellm.completion", open_stream)
    monkeypatch.setattr("app.runtime.litellm_runtime.litellm.acompletion", open_async_stream)
    model = BackyardLiteLLMChatModel(
        model="test-model", api_key="test-key", custom_llm_provider="openai",
        invocation_purpose="tool_test", max_retries=1,
        proxy_routes=ProxyRoutes(()),
    )
    token = begin_upstream_attempts()
    try:
        with pytest.raises(RuntimeError, match="真实 finish_reason") as raised:
            if is_async:
                async for _chunk in model._astream([HumanMessage(content="hello")]):
                    pass
            else:
                list(model._stream([HumanMessage(content="hello")]))
        record_upstream_error(RuntimeError("outer routing failed"))
    finally:
        attempts = end_upstream_attempts(token)
    assert len(attempts) == 2
    assert "已尝试 2 次" in str(raised.value)
    for ordinal, attempt in enumerate(attempts, 1):
        assert f"已尝试 {ordinal} 次" in attempt["error"]
        assert attempt["error"].startswith("模型执行失败: stage=execution-provider, error=RuntimeError, reason=")
        assert attempt["response"] is None


@pytest.fixture
def event_stream_model_factory(monkeypatch: pytest.MonkeyPatch, protocol: str):
    """只替换 SDK 开流，真实 Provider 继续转换事件并结算 attempt。"""
    class EventStream:
        @property
        def logging_obj(self):
            raise AssertionError("不得通过 LiteLLM 私有日志回填请求")

        received_finish_reason = None
        intermittent_finish_reason = None

        def __init__(self, events: list[object]) -> None:
            self.events = iter(events)
            self.closed = False

        def __iter__(self):
            return self

        def __next__(self):
            return next(self.events)

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self)
            except StopIteration as error:
                raise StopAsyncIteration from error

        def close(self) -> None:
            self.closed = True

    def create_model_and_streams(events: list[object]):
        opened: list[EventStream] = []

        def open_stream(**_kwargs: object) -> EventStream:
            stream = EventStream(events)
            opened.append(stream)
            return stream

        async def open_async_stream(**kwargs: object) -> EventStream:
            return open_stream(**kwargs)

        model_class = BackyardOpenAIResponsesModel if protocol == "responses" else BackyardLiteLLMChatModel
        if protocol == "responses":
            monkeypatch.setattr("app.agents.providers.openai_responses.litellm.responses", open_stream)
            monkeypatch.setattr("app.agents.providers.openai_responses.litellm.aresponses", open_async_stream)
        else:
            monkeypatch.setattr("app.runtime.litellm_runtime.litellm.completion", open_stream)
            monkeypatch.setattr("app.runtime.litellm_runtime.litellm.acompletion", open_async_stream)
        model = model_class(
            model="test-model", api_key="test-key", api_base="https://example.com/v1",
            custom_llm_provider="openai", invocation_purpose="tool_test", max_retries=1,
            proxy_routes=ProxyRoutes(()),
        )
        return model, opened

    return create_model_and_streams


@pytest.fixture
def response_events(scenario: str) -> list[object]:
    if scenario == "empty":
        return []
    if scenario == "created":
        return [SimpleNamespace(type="response.created", response=ResponsesAPIResponse(
            id="response-1", created_at=1, model="test-model", output=[], status="in_progress",
        ))]
    if scenario == "text":
        return [SimpleNamespace(type="response.output_text.delta", output_index=0, content_index=0, delta="partial")]
    if scenario == "tool":
        return [SimpleNamespace(type="response.output_item.added", output_index=0, item={
            "type": "function_call", "id": "item-call", "call_id": "call-1", "name": "read_file", "arguments": "",
        })]
    if scenario == "reasoning":
        return [SimpleNamespace(type="response.output_item.added", output_index=0, item={
            "type": "reasoning", "id": "reasoning-1", "summary": [{"type": "summary_text", "text": "partial"}],
        })]
    raise ValueError(f"未知 Responses 场景: {scenario}")


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["responses"])
@pytest.mark.parametrize("scenario", ["empty", "created", "text", "tool", "reasoning"])
@pytest.mark.parametrize("is_async", [False, True])
async def test_responses_clean_eof_without_terminal_settles_provider_error(
    event_stream_model_factory, response_events: list[object], scenario: str, is_async: bool,
    assert_provider_failure_facts: Callable[[str, BaseException], None],
) -> None:
    model, opened = event_stream_model_factory(response_events)
    chunks = []
    token = begin_upstream_attempts()
    try:
        with pytest.raises(RuntimeError, match="EOF 前未收到.*terminal event") as raised:
            if is_async:
                async for chunk in model._astream([HumanMessage(content="hello")]):
                    chunks.append(chunk)
            else:
                chunks.extend(model._stream([HumanMessage(content="hello")]))
        record_upstream_error(RuntimeError("outer routing failed"))
    finally:
        attempts = end_upstream_attempts(token)
    assert is_provider_failure(raised.value)
    assert len(opened) == len(attempts) == 1
    assert_provider_failure_facts(attempts[0]["error"], raised.value)
    assert attempts[0]["response"] is None
    assert any(chunk.message.content or chunk.message.tool_call_chunks for chunk in chunks) == (scenario in {"text", "tool", "reasoning"})
    assert all(chunk.message.chunk_position != "last" for chunk in chunks)
    if is_async:
        assert opened[0].closed


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["responses"])
@pytest.mark.parametrize("status", ["completed", "incomplete"])
@pytest.mark.parametrize("is_async", [False, True])
async def test_responses_terminal_response_keeps_existing_semantics(
    event_stream_model_factory, status: str, is_async: bool,
) -> None:
    response = ResponsesAPIResponse(
        id="response-1", created_at=1, model="test-model", output=[], status=status,
        incomplete_details=IncompleteDetails(reason="max_output_tokens") if status == "incomplete" else None,
    )
    model, opened = event_stream_model_factory([SimpleNamespace(type=f"response.{status}", response=response)])
    token = begin_upstream_attempts()
    try:
        chunks = [chunk async for chunk in model._astream([HumanMessage(content="hello")])] if is_async else list(model._stream([HumanMessage(content="hello")]))
        record_upstream_error(RuntimeError("outer routing failed"))
    finally:
        attempts = end_upstream_attempts(token)
    assert len(opened) == len(attempts) == len(chunks) == 1
    assert chunks[0].message.chunk_position == "last"
    assert "request" not in attempts[0]
    assert attempts[0]["response"] == {
        "id": response.id, "model": response.model, "status": status,
    }
    assert attempts[0]["error"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["responses"])
@pytest.mark.parametrize("event_type,with_response", [
    ("response.completed", False), ("response.completed", True),
    ("response.incomplete", False), ("response.incomplete", True),
    ("response.output_item.added", False),
])
@pytest.mark.parametrize("is_async", [False, True])
async def test_malformed_responses_event_is_archived_as_provider_error(
    event_stream_model_factory, event_type: str, with_response: bool, is_async: bool,
    assert_provider_failure_facts: Callable[[str, BaseException], None],
) -> None:
    # terminal 缺 response，或 function_call 缺 item ID，均属于实际收到的协议错误。
    event = SimpleNamespace(type=event_type, output_index=0, item={"type": "function_call"})
    if with_response:
        event.response = None
    model, opened = event_stream_model_factory([event])
    token = begin_upstream_attempts()
    try:
        with pytest.raises(RuntimeError, match="缺少") as raised:
            if is_async:
                async for _chunk in model._astream([HumanMessage(content="hello")]):
                    pass
            else:
                list(model._stream([HumanMessage(content="hello")]))
        record_upstream_error(RuntimeError("outer routing failed"))
    finally:
        attempts = end_upstream_attempts(token)
    assert is_provider_failure(raised.value)
    assert len(opened) == len(attempts) == 1
    assert_provider_failure_facts(attempts[0]["error"], raised.value)
    assert attempts[0]["response"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol,preflight", [
    ("chat_completions", "dispatch"), ("chat_completions", "install"),
    ("chat_completions", "client"), ("responses", "dispatch"), ("responses", "install"),
])
@pytest.mark.parametrize("is_async", [False, True])
async def test_local_preflight_rejection_does_not_create_provider_attempt(
    monkeypatch: pytest.MonkeyPatch, event_stream_model_factory, protocol: str, preflight: str, is_async: bool,
) -> None:
    model, opened = event_stream_model_factory([])
    error = ValueError(f"source-mismatch: local {preflight} rejected")

    def reject(*_args: object, **_kwargs: object) -> None:
        raise error

    module = "app.agents.providers.openai_responses" if protocol == "responses" else "app.agents.providers.litellm_chat"
    if preflight == "dispatch":
        monkeypatch.setattr(f"{module}.read_sealed_provider_request", reject)
    elif preflight == "client":
        monkeypatch.setattr(BackyardLiteLLMChatModel, "_provider_http_client", reject)
    else:
        monkeypatch.setattr(f"{module}.prepare_model_request", reject)
    token = begin_upstream_attempts()
    try:
        with pytest.raises(ValueError) as raised:
            if is_async:
                async for _chunk in model._astream([HumanMessage(content="hello")]):
                    pass
            else:
                list(model._stream([HumanMessage(content="hello")]))
        record_upstream_error(RuntimeError("outer routing failed"))
    finally:
        attempts = end_upstream_attempts(token)
    assert raised.value is error
    assert not is_provider_failure(error)
    assert opened == attempts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["chat_completions"])
@pytest.mark.parametrize("is_async", [False, True])
async def test_chat_partial_output_without_real_finish_does_not_retry(
    event_stream_model_factory, is_async: bool,
    assert_provider_failure_facts: Callable[[str, BaseException], None],
) -> None:
    model, opened = event_stream_model_factory([
        {"choices": [{"index": 0, "delta": {"content": "partial"}, "finish_reason": None}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    ])
    chunks = []
    token = begin_upstream_attempts()
    try:
        with pytest.raises(RuntimeError, match="真实 finish_reason") as raised:
            if is_async:
                async for chunk in model._astream([HumanMessage(content="hello")]):
                    chunks.append(chunk)
            else:
                chunks.extend(model._stream([HumanMessage(content="hello")]))
        record_upstream_error(RuntimeError("outer routing failed"))
    finally:
        attempts = end_upstream_attempts(token)
    assert any(chunk.message.text == "partial" for chunk in chunks)
    assert len(opened) == len(attempts) == 1
    assert_provider_failure_facts(attempts[0]["error"], raised.value)
    assert attempts[0]["response"] is None


@pytest.mark.parametrize("protocol", ["chat_completions", "responses"])
@pytest.mark.parametrize("failure_stage", ["open", "iterator", "next"])
@pytest.mark.parametrize("is_async", [False, True])
async def test_provider_source_redacts_current_bare_key_before_all_error_consumers(
    failed_provider: tuple[BackyardLiteLLMChatModel | BackyardOpenAIResponsesModel, RuntimeError],
    protocol: str, failure_stage: str, is_async: bool, caplog: pytest.LogCaptureFixture,
) -> None:
    import json

    from app.api.errors import client_error_message
    from app.core.failures import (
        execution_failure_message,
        mark_provider_failure,
        public_error,
        report_failure,
    )

    model, error = failed_provider
    secret = "unit-bare-credential-419728-" + protocol
    model.api_key = secret
    original_message = "Incorrect API key provided: " + secret
    error.args = (original_message,)
    cause = ValueError("上游原因包含裸值 " + secret)
    error.__cause__ = cause
    error.add_note("上游注记包含裸值 " + secret)
    token = begin_upstream_attempts()
    try:
        with pytest.raises(RuntimeError) as caught:
            if is_async:
                async for _chunk in model._astream([HumanMessage(content="hello")]):
                    pass
            else:
                list(model._stream([HumanMessage(content="hello")]))
    finally:
        attempts = end_upstream_attempts(token)
    assert caught.value is error and error.__cause__ is cause
    assert error.args == (original_message,)
    source_logs = [record for record in caplog.records
                   if record.name.startswith("app.agents.providers.") and record.levelno >= logging.ERROR]
    assert len(source_logs) == 1 and source_logs[0].exc_info is None
    # 再次捕获同一对象既不重录原诊断，也不需要重新携带凭据。
    assert mark_provider_failure(error) is error
    assert [record for record in caplog.records
            if record.name.startswith("app.agents.providers.") and record.levelno >= logging.ERROR] == source_logs
    failure = public_error(error, code="execution_error", stage="agent_execution")
    assert failure["details"]["error_type"] == "RuntimeError"
    assert failure["details"]["cause"]["details"]["error_type"] == "ValueError"
    assert failure["details"]["stage"] == "agent_execution"
    assert "Incorrect API key provided" in failure["message"] and "[redacted]" in failure["message"]
    detail = execution_failure_message(error)
    report_failure(error, detail=detail)
    # 原notes属于原异常，不属于新增事实；其身份与内容保留，新增事实不能保存凭据。
    safe_attributes = {key: value for key, value in error.__dict__.items() if key != "__notes__"}
    assert secret not in json.dumps(safe_attributes, ensure_ascii=False)
    assert secret not in json.dumps([failure, attempts, detail, client_error_message(error),
        [record.getMessage() for record in caplog.records]], ensure_ascii=False)
    assert len(json.dumps(public_error(error, code="\x01" * 10000, stage="\x01" * 10000),
        ensure_ascii=False, separators=(",", ":")).encode()) <= 16 * 1024
    failure["details"]["cause"]["message"] = "消费者改写"
    assert public_error(error)["details"]["cause"]["message"] != "消费者改写"


@pytest.mark.parametrize("protocol", ["chat_completions", "responses"])
@pytest.mark.parametrize("failure_stage", ["open"])
@pytest.mark.parametrize("is_async", [False, True])
async def test_nonstream_provider_source_redacts_current_bare_key(
    failed_provider: tuple[BackyardLiteLLMChatModel | BackyardOpenAIResponsesModel, RuntimeError],
    protocol: str, failure_stage: str, is_async: bool, caplog: pytest.LogCaptureFixture,
) -> None:
    import json

    from app.core.failures import public_error

    model, error = failed_provider
    model.streaming = False
    secret = "unit-nonstream-credential-739502"
    model.api_key = secret
    error.args = ("Incorrect API key provided: " + secret,)
    token = begin_upstream_attempts()
    try:
        with pytest.raises(RuntimeError) as caught:
            if is_async:
                await model._agenerate([HumanMessage(content="hello")], stream=False)
            else:
                model._generate([HumanMessage(content="hello")], stream=False)
    finally:
        attempts = end_upstream_attempts(token)
    assert caught.value is error
    assert len(attempts) == 1
    assert secret not in json.dumps([attempts, public_error(error), [record.getMessage() for record in caplog.records]])
    assert "[redacted]" in attempts[0]["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("with_callback", [False, True])
async def test_chat_stream_assembles_once_unless_callback_needs_completion(
    monkeypatch: pytest.MonkeyPatch, with_callback: bool, stream_model,
) -> None:
    """真实 SDK 回放至用量帧，统计完整组装次数，不替换 SDK 行为。"""
    streams = []
    original = BackyardLiteLLMChatModel.acompletion_with_retry

    async def observe(self, **kwargs):
        stream = await original(self, **kwargs)
        streams.append((stream, stream.completion_stream.response))
        return stream

    monkeypatch.setattr(BackyardLiteLLMChatModel, "acompletion_with_retry", observe)
    completed = []

    async def on_success(*args, **kwargs):
        completed.append(True)

    callbacks = litellm.logging_callback_manager
    calls = []
    monitor = sys.monitoring
    slot = monitor.PROFILER_ID
    monitor.use_tool_id(slot, "chat-stream-assembly")
    try:
        if with_callback:
            callbacks.add_litellm_async_success_callback(on_success)
        monitor.register_callback(slot, monitor.events.PY_START, lambda code, offset: calls.append(code))
        monitor.set_local_events(slot, litellm.stream_chunk_builder.__code__, monitor.events.PY_START)
        output = await stream_model.ainvoke([SystemMessage(content="s"), HumanMessage(content="第 0 轮")])
        await streams[0][0].logging_obj.stream_success_logged()
    finally:
        if with_callback:
            callbacks.remove_callback_from_all_lists(on_success)
        monitor.set_local_events(slot, litellm.stream_chunk_builder.__code__, 0)
        monitor.register_callback(slot, monitor.events.PY_START, None)
        monitor.free_tool_id(slot)
    (stream, response), = streams
    assert response.is_closed and stream.completion_stream is None
    assert stream.sent_stream_usage and stream.received_finish_reason == "stop"
    assert output.text == "基础回放" and output.response_metadata["finish_reason"] == "stop"
    assert output.usage_metadata["total_tokens"] == 4
    assert len(completed) == int(with_callback)
    if not with_callback:
        assert len(calls) == 1
