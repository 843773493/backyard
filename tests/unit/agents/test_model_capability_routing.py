from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from langchain.agents.middleware import ModelRequest, ModelResponse
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agents import model_retry_policy
from app.agents.model_capability_routing import (
    CapabilityRoutingMiddleware,
    ProviderModelCandidate,
    require_provider_capabilities,
    route_model_candidates,
)
from app.agents.model_retry_policy import ModelCooldown, asend_model_request
from app.agents.provider_capabilities import (
    ProviderCapabilityError,
    ProviderInputRequirements,
    detect_wire_input_capabilities,
    parse_provider_capabilities,
)
from app.agents.providers.chat_history_projection import finalize_chat_messages
from app.agents.providers.wire_finalize import ChatWireProfile
from app.core.failures import is_provider_failure, mark_provider_failure
from app.core.turn_execution_scope import ScopeCancelledError
from app.domain.context_compaction import (
    ContextBudget,
    ContextCapacityError,
    InputTokenEstimate,
    ModelCapacity,
)


def _model() -> BaseChatModel:
    model = MagicMock(spec=BaseChatModel)
    model.profile = {}
    return model


def _candidate(
    provider_id: str,
    model: BaseChatModel,
    *capabilities: str,
) -> ProviderModelCandidate:
    return ProviderModelCandidate(
        provider_id=provider_id,
        model_id=provider_id,
        model=model,
        capabilities=frozenset({"text_input", *capabilities}),
    )


def _check_chat_input(model, messages):
    profile = ChatWireProfile(None, "openai", "test", image_input_replay=model.profile.get("image_inputs", False))
    omitted = set()
    wire = finalize_chat_messages(messages, profile=profile, omitted_required=omitted)
    require_provider_capabilities(
        model, ProviderInputRequirements(detect_wire_input_capabilities({"messages": wire}), frozenset(omitted)),
    )


@pytest.mark.asyncio
async def test_shared_cooldown_admits_one_probe_and_switches_to_slow_ladder():
    now = 100.0
    primary = ProviderModelCandidate("primary", "primary", _model(), frozenset(), ModelCooldown(lambda: now))
    backup = _candidate("backup", _model())
    entered, release = asyncio.Event(), asyncio.Event()
    sends: Counter[str] = Counter()
    elapsed = 0.0
    hold = recovered = False

    async def attempt(candidate, _last):
        async def send():
            nonlocal now
            sends[candidate.provider_id] += 1
            if candidate is primary and not recovered:
                if hold:
                    entered.set()
                    await release.wait()
                now += elapsed
                raise mark_provider_failure(TimeoutError("temporary model timeout"))
            return candidate.provider_id

        return await asend_model_request(send, limit=4)

    async def ignore_event(_payload):
        pass

    async def request():
        return await route_model_candidates((primary, backup), attempt, ignore_event)

    assert await request() == "backup"
    assert await request() == "backup"
    assert sends == {"primary": 1, "backup": 2}
    assert primary.cooldown.deferred().retry_at == now + 20
    now += 20
    assert await request() == "backup"
    assert primary.cooldown.deferred().retry_at == now + 40
    now += 40
    elapsed, hold = 12, True
    probe = asyncio.create_task(request())
    await entered.wait()
    assert await request() == "backup"
    assert sends["primary"] == 3
    release.set()
    assert await probe == "backup"
    assert primary.cooldown.deferred().retry_at == now + 60
    hold = False
    elapsed = 0
    for previous, expected in [(60, 600), (600, 1200), (1200, 1200)]:
        now += previous
        assert await request() == "backup"
        assert primary.cooldown.deferred().retry_at == now + expected
    now += 1200
    recovered = True
    assert await request() == "primary"
    recovered = False
    assert await request() == "backup"
    assert primary.cooldown.deferred().retry_at == now + 20
    now += 20
    last_candidate = CapabilityRoutingMiddleware([primary])
    reasoning = AIMessage(content=[{"type": "reasoning", "reasoning": "内部推理"}])

    async def reasoning_only(_request):
        async def send():
            return ModelResponse(result=[reasoning])

        return await asend_model_request(send, limit=4)

    assert (await last_candidate.awrap_model_call(ModelRequest(model=primary.model, messages=[]), reasoning_only)).result == [reasoning]
    assert await request() == "backup"
    assert primary.cooldown.deferred().retry_at == now + 40
    now += 40
    entered.clear()
    release.clear()
    hold = True
    probe = asyncio.create_task(request())
    await entered.wait()
    probe.cancel()
    with pytest.raises(asyncio.CancelledError):
        await probe
    assert primary.cooldown.deferred() is None
    recovered = True
    assert await request() == "primary"


@pytest.mark.asyncio
async def test_pending_retry_preserves_error_when_another_request_starts_cooldown(monkeypatch):
    candidate = _candidate("primary", _model())
    delayed, resume = asyncio.Event(), asyncio.Event()
    first_error = mark_provider_failure(TimeoutError("first request timed out"))
    later_error = mark_provider_failure(TimeoutError("later request timed out"))
    sends = []

    async def delay_retry(_seconds):
        delayed.set()
        await resume.wait()

    monkeypatch.setattr(model_retry_policy, "asyncio", SimpleNamespace(sleep=delay_retry))

    async def ignore_event(_payload):
        pass

    async def request(error, *, limit):
        async def attempt(_candidate, _last):
            async def send():
                sends.append(error)
                raise error

            return await asend_model_request(send, limit=limit, delay=4)

        return await route_model_candidates((candidate,), attempt, ignore_event)

    pending = asyncio.create_task(request(first_error, limit=2))
    await delayed.wait()
    with pytest.raises(TimeoutError) as later:
        await request(later_error, limit=1)
    assert later.value is later_error
    assert candidate.cooldown.deferred() is not None
    resume.set()
    with pytest.raises(TimeoutError) as first:
        await pending
    assert first.value is first_error
    assert sends == [first_error, later_error]


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_local_capacity_rejection_tries_next_model_without_provider_failure_event(monkeypatch, mode):
    primary, backup = _model(), _model()
    middleware = CapabilityRoutingMiddleware([_candidate("primary", primary), _candidate("backup", backup)])
    calls = []
    error = ContextCapacityError(ContextBudget(
        capacity=ModelCapacity(context_window=100),
        estimate=InputTokenEstimate(known_tokens=200, source="test"),
    ))

    def event(*args, **kwargs):
        raise AssertionError("本地容量拒绝不得发布上游失败")

    monkeypatch.setattr("app.agents.model_capability_routing.dispatch_custom_event", event)
    monkeypatch.setattr("app.agents.model_capability_routing.adispatch_custom_event", event)

    def handle(request):
        calls.append(request.model)
        if request.model is primary:
            raise error
        return ModelResponse(result=[AIMessage(content="正常发送")])

    async def ahandle(request):
        return handle(request)

    request = ModelRequest(model=primary, messages=[HumanMessage(content="保留")])
    response = middleware.wrap_model_call(request, handle) if mode == "sync" else await middleware.awrap_model_call(request, ahandle)
    assert response.result[0].content == "正常发送"
    assert calls == [primary, backup]
    assert not is_provider_failure(error)


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("exhausted", [False, True])
async def test_provider_failures_publish_facts_and_preserve_original_errors(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    mode: str, exhausted: bool,
) -> None:
    primary, backup = _model(), _model()
    middleware = CapabilityRoutingMiddleware([_candidate("primary", primary), _candidate("backup", backup)])
    locations = ("/private/provider.sqlite", r"C:\private\provider.sqlite", r"\\target\private\provider.sqlite")
    secret = "unit-routing-credential-589620"
    original = "Incorrect API key provided: " + secret + "; " + " | ".join(locations)
    first = OSError(13, original, locations[0])
    final = RuntimeError(original)
    final.__cause__ = first
    for error in (first, final):
        mark_provider_failure(error, secrets=(secret,), diagnostic_logger=logging.getLogger(__name__))
    events: list[tuple[str, dict[str, str]]] = []
    requested: list[BaseChatModel] = []

    def record(name: str, data: dict[str, str]) -> None:
        events.append((name, data))

    async def arecord(name: str, data: dict[str, str]) -> None:
        record(name, data)

    monkeypatch.setattr("app.agents.model_capability_routing.dispatch_custom_event", record)
    monkeypatch.setattr("app.agents.model_capability_routing.adispatch_custom_event", arecord)

    def handle(request: ModelRequest) -> ModelResponse:
        requested.append(request.model)
        if request.model is primary:
            raise first
        if exhausted:
            raise final
        return ModelResponse(result=[AIMessage(content="fallback 正常完成")])

    async def ahandle(request: ModelRequest) -> ModelResponse:
        return handle(request)

    request = ModelRequest(model=primary, messages=[HumanMessage(content="保留原始错误归属")])
    with caplog.at_level(logging.ERROR):
        try:
            result = (middleware.wrap_model_call(request, handle) if mode == "sync" else
                      await middleware.awrap_model_call(request, ahandle))
        except RuntimeError as error:
            assert exhausted and error is final and error.__cause__ is first
        else:
            assert not exhausted and isinstance(result, ModelResponse)
            assert result.result[0].content == "fallback 正常完成"
    assert requested == [primary, backup]
    assert [name for name, _ in events] == ["backyard_model_failed"] * (2 if exhausted else 1)
    for (_, payload), provider, error in zip(events, ("primary", "backup"), (first, final), strict=False):
        assert payload["provider_id"] == provider and payload["model"] == provider
        assert payload["error_type"] == type(error).__name__
        assert "stage=model-provider" in payload["error"] and "provider_id=" + provider in payload["error"]
        assert "Incorrect API key provided" in payload["error"] and "[redacted]" in payload["error"]
        assert secret not in json.dumps(payload)
        assert any(record.exc_info is None and type(error).__name__ in record.getMessage() for record in caplog.records)
    assert "errno=13" in events[0][1]["error"]
    assert secret not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)
    assert str(first) == str(OSError(13, original, locations[0]))


def test_provider_capabilities_accept_only_canonical_names() -> None:
    capabilities = parse_provider_capabilities(
        {
            "id": "canonical-provider",
            "api_mode": {
                "protocol": "chat_completions",
                "model_info": {
                    "supports_vision": True,
                    "supports_video_input": True,
                    "supports_audio_input": True,
                    "supports_reasoning": True,
                },
                "supports_reasoning": {"reasoning_content": True},
                "request_features": {"prompt_cache_key": True},
            },
        }
    )

    assert capabilities == {
        "text_input",
        "image_input",
        "video_input",
        "audio_input",
        "prompt_cache_key",
    }


def test_provider_capabilities_reject_unknown_model_info_field() -> None:
    with pytest.raises(ValueError, match="model_info.*unknown"):
        parse_provider_capabilities(
            {
                "id": "invalid-provider",
                "api_mode": {
                    "protocol": "chat_completions",
                    "model_info": {"unknown": True},
                    "supports_reasoning": {},
                },
            }
        )


def test_provider_capabilities_reject_old_flat_capabilities_field() -> None:
    with pytest.raises(TypeError, match="provider.api_mode 必须是对象"):
        parse_provider_capabilities(
            {
                "id": "invalid-provider",
                "capabilities": ["image_input"],
            }
        )


def test_provider_capabilities_reject_unknown_request_feature() -> None:
    with pytest.raises(ValueError, match="request_features.*unknown"):
        parse_provider_capabilities(
            {
                "id": "invalid-provider",
                "api_mode": {
                    "protocol": "chat_completions",
                    "model_info": {},
                    "supports_reasoning": {},
                    "request_features": {"unknown": True},
                },
            }
        )


def test_provider_capabilities_reject_legacy_reasoning_name_in_api_mode() -> None:
    with pytest.raises(ValueError, match="api_mode.*reasoning_content_replay"):
        parse_provider_capabilities(
            {
                "id": "invalid-provider",
                "api_mode": {
                    "protocol": "chat_completions",
                    "model_info": {},
                    "supports_reasoning": {
                        "reasoning_content_replay": True,
                    },
                },
            }
        )


@pytest.mark.parametrize(
    ("block_type", "expected"),
    [
        ("text", {"text_input"}),
        ("future_custom_block", {"text_input"}),
        ("image", {"text_input", "image_input"}),
        ("video_url", {"text_input", "video_input"}),
        ("input_audio", {"text_input", "audio_input"}),
    ],
)
def test_wire_capability_scan_ignores_unknown_blocks_and_keeps_media_requirements(
    block_type: str,
    expected: set[str],
) -> None:
    capabilities = detect_wire_input_capabilities({"messages": [{"role": "user", "content": [{"type": block_type}]}]})

    assert capabilities == expected


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("retained_media", [False, True])
async def test_routing_checks_projected_request_and_preserves_new_media_requirement(monkeypatch, mode, retained_media):
    primary, fallback = _model(), _model()
    middleware = CapabilityRoutingMiddleware([
        _candidate("text", primary), _candidate("vision", fallback, "image_input"),
    ])
    fallback.profile = {"image_inputs": True}
    media = HumanMessage(content=[{"type": "image_url", "image_url": {"url": "data:image/png;base64,eA=="}}])
    physical = [media, HumanMessage(content="当前问题")]
    projected = physical if retained_media else [HumanMessage(content="已采用的纯文本摘要"), physical[-1]]
    prepared, sent = [], []

    def unexpected_event(*_args, **_kwargs):
        pytest.fail("实际请求能力不足属于本地候选拒绝，不发布上游失败")

    monkeypatch.setattr("app.agents.model_capability_routing.dispatch_custom_event", unexpected_event)
    monkeypatch.setattr("app.agents.model_capability_routing.adispatch_custom_event", unexpected_event)

    def handle(request):
        prepared.append(request.model)
        _check_chat_input(request.model, projected)
        sent.append(request.model)
        return ModelResponse(result=[AIMessage(content="完整回答")])

    async def ahandle(request):
        return handle(request)

    request = ModelRequest(model=primary, messages=physical)
    result = middleware.wrap_model_call(request, handle) if mode == "sync" else await middleware.awrap_model_call(request, ahandle)
    assert result.result[0].text == "完整回答"
    assert prepared == ([primary, fallback] if retained_media else [primary])
    assert sent == ([fallback] if retained_media else [primary])
    assert request.messages == physical


@pytest.mark.parametrize("wire", [
    {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.invalid/image"}}]}]},
    {"messages": [{"role": "user", "content": [{"type": "tool_result", "content": [{"type": "image"}]}]}]},
    {"input": [{"type": "function_call_output", "call_id": "call-1", "output": [{"type": "input_image", "image_url": "https://example.invalid/image"}]}]},
])
def test_sealed_wire_media_uses_frozen_model_profile(wire):
    model = _model()
    required = ProviderInputRequirements(detect_wire_input_capabilities(wire))
    with pytest.raises(ProviderCapabilityError, match="image_input") as failure:
        require_provider_capabilities(model, required)
    assert not is_provider_failure(failure.value)
    model.profile = {"image_inputs": True}
    require_provider_capabilities(model, required)


@pytest.mark.asyncio
async def test_direct_image_attachment_skips_text_only_model() -> None:
    text_model = _model()
    image_model = _model()
    image_model.profile = {"image_inputs": True}
    middleware = CapabilityRoutingMiddleware(
        [
            _candidate("text", text_model),
            _candidate("image", image_model, "image_input"),
        ]
    )
    requested_models: list[BaseChatModel] = []

    async def handler(request: ModelRequest) -> AIMessage:
        _check_chat_input(request.model, request.messages)
        requested_models.append(request.model)
        return AIMessage(content="ok")

    request = ModelRequest(
        model=text_model,
        messages=[
            HumanMessage(
                content=[
                    {"type": "text", "text": "描述图片"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,eA=="},
                    },
                ]
            )
        ],
    )

    await middleware.awrap_model_call(request, handler)

    assert requested_models == [image_model]


@pytest.mark.asyncio
async def test_optional_tool_image_keeps_configured_text_candidate() -> None:
    text_model = _model()
    image_model = _model()
    image_model.profile = {"image_inputs": True}
    middleware = CapabilityRoutingMiddleware(
        [
            _candidate("text", text_model),
            _candidate("image", image_model, "image_input"),
        ]
    )
    requested_models: list[BaseChatModel] = []

    async def handler(request: ModelRequest) -> AIMessage:
        _check_chat_input(request.model, request.messages)
        requested_models.append(request.model)
        return AIMessage(content="ok")

    request = ModelRequest(
        model=text_model,
        messages=[
            HumanMessage(content="读取并描述图片"),
            ToolMessage(
                content_blocks=[
                    {
                        "type": "image",
                        "base64": "eA==",
                        "mime_type": "image/png",
                    }
                ],
                tool_call_id="read-file-call",
            ),
        ],
    )

    await middleware.awrap_model_call(request, handler)

    assert requested_models == [text_model]


@pytest.mark.asyncio
async def test_text_request_falls_back_in_configured_order(monkeypatch: pytest.MonkeyPatch) -> None:
    primary_model = _model()
    fallback_model = _model()
    middleware = CapabilityRoutingMiddleware(
        [
            _candidate("primary", primary_model),
            _candidate("fallback", fallback_model, "image_input"),
        ]
    )
    requested_models: list[BaseChatModel] = []
    failed_events: list[tuple[str, dict[str, str]]] = []

    async def record_failed_event(name: str, data: dict[str, str]) -> None:
        failed_events.append((name, data))

    monkeypatch.setattr(
        "app.agents.model_capability_routing.adispatch_custom_event",
        record_failed_event,
    )

    async def handler(request: ModelRequest) -> AIMessage:
        requested_models.append(request.model)
        if request.model is primary_model:
            raise mark_provider_failure(RuntimeError("primary failed"))
        return AIMessage(content="ok")

    request = ModelRequest(
        model=primary_model,
        messages=[HumanMessage(content="只处理文本")],
    )

    await middleware.awrap_model_call(request, handler)

    assert requested_models == [primary_model, fallback_model]
    assert failed_events == [
        (
            "backyard_model_failed",
            {
                "provider_id": "primary",
                "model": "primary",
                "error_type": "RuntimeError",
                "error": "模型候选调用失败: provider_id=primary, model=primary: stage=model-provider, error=RuntimeError, reason=primary failed",
            },
        )
    ]


@pytest.mark.asyncio
async def test_reasoning_only_response_falls_back_to_next_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary_model = _model()
    fallback_model = _model()
    middleware = CapabilityRoutingMiddleware(
        [
            _candidate("primary", primary_model),
            _candidate("fallback", fallback_model),
        ]
    )
    requested_models: list[BaseChatModel] = []
    failed_events: list[tuple[str, dict[str, str]]] = []

    async def record_failed_event(name: str, data: dict[str, str]) -> None:
        failed_events.append((name, data))

    monkeypatch.setattr(
        "app.agents.model_capability_routing.adispatch_custom_event",
        record_failed_event,
    )

    async def handler(request: ModelRequest) -> AIMessage:
        requested_models.append(request.model)
        if request.model is primary_model:
            return AIMessage(
                content=[{"type": "reasoning", "reasoning": "内部推理"}]
            )
        return AIMessage(content="ok")

    request = ModelRequest(
        model=primary_model,
        messages=[HumanMessage(content="只处理文本")],
    )

    response = await middleware.awrap_model_call(request, handler)

    assert isinstance(response, AIMessage)
    assert response.text == "ok"
    assert requested_models == [primary_model, fallback_model]
    assert failed_events == [
        (
            "backyard_model_failed",
            {
                "provider_id": "primary",
                "model": "primary",
                "error_type": "RuntimeError",
                "error": "模型只返回内部推理，没有用户可见正文或工具调用。 provider_id=primary model=primary",
            },
        )
    ]




@pytest.mark.asyncio
async def test_unmarked_local_error_is_not_retried_or_reported_as_provider_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary_model = _model()
    fallback_model = _model()
    middleware = CapabilityRoutingMiddleware(
        [
            _candidate("primary", primary_model),
            _candidate("fallback", fallback_model),
        ]
    )
    local_error = ValueError("本地 payload 校验失败")
    requested_models: list[BaseChatModel] = []
    failed_events: list[tuple[str, dict[str, str]]] = []

    async def record_failed_event(name: str, data: dict[str, str]) -> None:
        failed_events.append((name, data))

    monkeypatch.setattr(
        "app.agents.model_capability_routing.adispatch_custom_event",
        record_failed_event,
    )

    async def handler(request: ModelRequest) -> AIMessage:
        requested_models.append(request.model)
        raise local_error

    request = ModelRequest(
        model=primary_model,
        messages=[HumanMessage(content="只处理文本")],
    )

    with pytest.raises(ValueError) as raised:
        await middleware.awrap_model_call(request, handler)

    assert raised.value is local_error
    assert not is_provider_failure(local_error)
    assert requested_models == [primary_model]
    assert failed_events == []


def test_sync_router_falls_back_for_provider_failure_and_preserves_final_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary_model = _model()
    fallback_model = _model()
    middleware = CapabilityRoutingMiddleware(
        [
            _candidate("primary", primary_model),
            _candidate("fallback", fallback_model),
        ]
    )
    first_error = mark_provider_failure(RuntimeError("primary failed"))
    cause = ValueError("upstream detail")
    final_error = RuntimeError("fallback failed")
    final_error.status_code = 503
    final_error.__cause__ = cause
    mark_provider_failure(final_error)
    requested_models: list[BaseChatModel] = []
    failed_events: list[tuple[str, dict[str, str]]] = []

    def record_failed_event(name: str, data: dict[str, str]) -> None:
        failed_events.append((name, data))

    monkeypatch.setattr(
        "app.agents.model_capability_routing.dispatch_custom_event",
        record_failed_event,
    )

    def handler(request: ModelRequest) -> AIMessage:
        requested_models.append(request.model)
        if request.model is primary_model:
            raise first_error
        raise final_error

    request = ModelRequest(
        model=primary_model,
        messages=[HumanMessage(content="只处理文本")],
    )

    with pytest.raises(RuntimeError) as raised:
        middleware.wrap_model_call(request, handler)

    assert raised.value is final_error
    assert raised.value.status_code == 503
    assert raised.value.__cause__ is cause
    assert requested_models == [primary_model, fallback_model]
    assert [event for event, _data in failed_events] == [
        "backyard_model_failed",
        "backyard_model_failed",
    ]
    assert failed_events[-1][1] == {
        "provider_id": "fallback",
        "model": "fallback",
        "error_type": "RuntimeError",
        "error": "模型候选调用失败: provider_id=fallback, model=fallback: stage=model-provider, error=RuntimeError, reason=fallback failed",
    }


@pytest.mark.asyncio
async def test_scope_cancellation_is_not_retried_on_fallback_provider() -> None:
    primary_model = _model()
    fallback_model = _model()
    middleware = CapabilityRoutingMiddleware(
        [
            _candidate("backup_3", primary_model),
            _candidate("backup_4", fallback_model),
        ]
    )
    requested_models: list[BaseChatModel] = []

    async def handler(request: ModelRequest) -> AIMessage:
        requested_models.append(request.model)
        raise ScopeCancelledError("scope_deadline_exceeded")

    request = ModelRequest(
        model=primary_model,
        messages=[HumanMessage(content="在预算内完成")],
    )

    with pytest.raises(ScopeCancelledError, match="scope_deadline_exceeded"):
        await middleware.awrap_model_call(request, handler)

    assert requested_models == [primary_model]


@pytest.mark.asyncio
async def test_missing_context_capability_fails_before_model_request() -> None:
    text_model = _model()
    text_model.profile = {"audio_inputs": True}
    middleware = CapabilityRoutingMiddleware([_candidate("audio", text_model, "audio_input")])
    handler_called = False

    async def handler(request: ModelRequest) -> AIMessage:
        nonlocal handler_called
        _check_chat_input(request.model, request.messages)
        handler_called = True
        return AIMessage(content="unexpected")

    request = ModelRequest(
        model=text_model,
        messages=[
            HumanMessage(
                content_blocks=[
                    {
                        "type": "audio",
                        "base64": "eA==",
                        "mime_type": "audio/wav",
                    }
                ],
            )
        ],
    )

    with pytest.raises(ProviderCapabilityError, match="audio_input"):
        await middleware.awrap_model_call(request, handler)

    assert handler_called is False
