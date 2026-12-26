"""HTTP 发送才建立尝试。计量仅观察已解析响应，不读取请求正文或认证头。"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Literal

import httpx

from app.core.identifier import create_prefixed_id, create_uuid_hex
from app.core.session_thread_context import current_session_thread_owner
from app.core.turn_execution_scope import (
    ScopeCancelledError,
    ScopeDeadlineExceededError,
    get_current_turn_execution_scope,
)
from app.runtime.provider_errors import (
    FailureKind,
    classify_provider_failure,
    provider_status_kind,
)
from app.schemas.internal_v2.llm_probe import LlmTestResultDTO

from .models import UsageAttempt, UsageDimensions
from .service import ProviderUsage

logger = logging.getLogger(__name__)


@dataclass
class ModelTest:
    operation_id: str
    deadline: float | None = None
    test_status: str | None = None
    test_elapsed_ms: int | None = None
    test_first_text_ms: int | None = None
    attempts: list[UsageAttempt] = field(default_factory=list)
    service: ProviderUsage | None = None

    def finish(self, item: LlmTestResultDTO) -> None:
        self.test_status = item.status
        self.test_elapsed_ms = round(item.elapsed_ms)
        self.test_first_text_ms = round(item.first_content_ms) if item.first_content_ms is not None else None


# 业务 owner 在自身调用作用域细分用途。嵌套的其它协议用途不继承这一分类。
_USAGE_PURPOSE: ContextVar[tuple[str, str] | None] = ContextVar(
    "usage_purpose", default=None
)


@contextmanager
def usage_purpose(base: str, detail: str) -> Iterator[None]:
    token = _USAGE_PURPOSE.set((base, detail))
    try:
        yield
    finally:
        _USAGE_PURPOSE.reset(token)


_TEST: ContextVar[ModelTest | None] = ContextVar("meter_model_test", default=None)
_ACTIVE: ContextVar[UsageCall | None] = ContextVar("meter_send", default=None)


@asynccontextmanager
async def model_test_scope(
    *, deadline: float
) -> AsyncIterator[ModelTest]:
    test = ModelTest(create_prefixed_id("modeltest"), deadline)
    token = _TEST.set(test)
    try:
        yield test
    finally:
        _TEST.reset(token)
        for row in test.attempts:
            row.test_status = test.test_status
            row.test_elapsed_ms = test.test_elapsed_ms
            row.test_first_text_ms = test.test_first_text_ms
        if test.service:
            await test.service.commit_test(test.attempts)


@dataclass(frozen=True, slots=True)
class UsageTarget:
    service: ProviderUsage
    dimensions: UsageDimensions
    model_id: str
    adapter: str

    @classmethod
    def resolve(
        cls, provider: Mapping[str, object], purpose: str
    ) -> UsageTarget | None:
        service = provider.get("_provider_usage")
        if not isinstance(service, ProviderUsage):
            return None
        source = provider.get("credential_source")
        version = provider.get("credential_version")
        ref = (
            source
            if isinstance(source, str)
            and source.startswith("secret:")
            and isinstance(version, str)
            else None
        )
        return cls(
            service,
            UsageDimensions(
                model=str(provider["model"]),
                purpose=purpose,
                provider_id=str(provider["provider_id"]),
                provider_source=str(provider.get("provider_source", "unknown")),
                credential_ref=ref,
                credential_version=version
                if ref and isinstance(version, str)
                else None,
            ),
            str(provider["model_id"]),
            str(provider["custom_llm_provider"]),
        )


def _get(obj: object, key: str) -> object:
    return obj.get(key) if isinstance(obj, Mapping) else getattr(obj, key, None)


def _reported(usage: object, *, adapter: str) -> dict[str, int]:
    result = {}
    for unit, fields in (
        ("input_tokens", ("prompt_tokens", "input_tokens")),
        ("output_tokens", ("completion_tokens", "output_tokens")),
        (
            "cache_read_tokens",
            (
                "prompt_tokens_details.cached_tokens",
                "input_tokens_details.cached_tokens",
                "prompt_cache_hit_tokens",
            ),
        ),
        ("cache_write_tokens", ("prompt_tokens_details.cache_creation_tokens",)),
        (
            "reasoning_tokens",
            (
                "completion_tokens_details.reasoning_tokens",
                "output_tokens_details.reasoning_tokens",
            ),
        ),
        (
            "input_audio_tokens",
            ("prompt_tokens_details.audio_tokens", "input_tokens_details.audio_tokens"),
        ),
        (
            "output_audio_tokens",
            (
                "completion_tokens_details.audio_tokens",
                "output_tokens_details.audio_tokens",
            ),
        ),
        (
            "input_image_tokens",
            ("prompt_tokens_details.image_tokens", "input_tokens_details.image_tokens"),
        ),
        (
            "output_image_tokens",
            (
                "completion_tokens_details.image_tokens",
                "output_tokens_details.image_tokens",
            ),
        ),
    ):
        for path in fields:
            value = usage
            for key in path.split("."):
                value = _get(value, key)
            if type(value) is int and value >= 0:
                result[unit] = value
                break
    # Anthropic 原生 input_tokens 不含缓存，LiteLLM 的 prompt_tokens 已含读写分项。
    if adapter == "anthropic" and _get(usage, "prompt_tokens") is None:
        for unit, field in (
            ("cache_read_tokens", "cache_read_input_tokens"),
            ("cache_write_tokens", "cache_creation_input_tokens"),
        ):
            count = _get(usage, field)
            if type(count) is int and count >= 0:
                result[unit] = count
        if "input_tokens" in result:
            result["input_tokens"] += result.get("cache_read_tokens", 0) + result.get(
                "cache_write_tokens", 0
            )
    return result


def _output(event: object) -> bool:
    kind = _get(event, "type")
    if kind in {
        "response.output_text.delta",
        "response.reasoning_summary_text.delta",
        "response.reasoning_text.delta",
        "response.function_call_arguments.delta",
    }:
        return bool(_get(event, "delta"))
    for choice in _get(event, "choices") or ():
        delta = _get(choice, "delta")
        if any(
            _get(delta, key)
            for key in (
                "content",
                "reasoning_content",
                "thinking_blocks",
                "reasoning_items",
            )
        ):
            return True
        if any(
            _get(_get(call, "function"), "arguments")
            for call in _get(delta, "tool_calls") or ()
        ):
            return True
    return False


def observe_send(request: httpx.Request) -> None:
    active = _ACTIVE.get()
    if active is not None and request.method == "POST":
        active.sent(request.url.host if request.url.scheme == "https" else "")


def observe_native_usage(usage: Mapping[str, object]) -> None:
    if (active := _ACTIVE.get()) is not None:
        active.observe_native_usage(usage)


async def observe_async_send(request: httpx.Request) -> None:
    observe_send(request)


def observe_response(response: httpx.Response) -> None:
    if response.is_error and (active := _ACTIVE.get()) is not None:
        active.finish("failed", error_kind=provider_status_kind(response.status_code))


async def observe_async_response(response: httpx.Response) -> None:
    observe_response(response)


class UsageCall:
    def __init__(self, target: UsageTarget | None):
        self.target = target
        self.row: UsageAttempt | None = None
        self.started = 0.0
        self.host = ""
        self.sent_once = False
        self.server_model: str | None = None
        self.stream_cursor = 0
        self.response_status = None
        self.service_tier: str | None = None
        self.native_usage = False

    @contextmanager
    def sending(self) -> Iterator[None]:
        from app.runtime.model_stream import is_model_stream_replay

        token = _ACTIVE.set(
            self if self.target and not is_model_stream_replay() else None
        )
        try:
            yield
        finally:
            _ACTIVE.reset(token)

    def sent(self, host: str) -> None:
        from app.agents.model_retry_policy import CURRENT_MODEL_ATTEMPT

        target = self.target
        if target is None:
            return
        if self.row:
            self.finish("failed")
        route = CURRENT_MODEL_ATTEMPT.get()
        fallback = bool(route and route.previous_dispatch and not route.dispatched)
        retry = self.sent_once or bool(route and route.dispatched)
        if route:
            route.dispatched = True
        self.sent_once = True
        self.host = host
        self.server_model = None
        self.stream_cursor = 0
        self.response_status = None
        self.service_tier = None
        self.native_usage = False
        test = _TEST.get() if target.dimensions.purpose == "model_test" else None
        owner = (
            current_session_thread_owner()
            if target.dimensions.purpose in {"agent", "derived", "compaction"}
            else None
        )
        self.started = time.monotonic()
        dimensions = target.dimensions.model_dump()
        purpose = _USAGE_PURPOSE.get()
        if purpose and purpose[0] == target.dimensions.purpose:
            dimensions["purpose"] = purpose[1]
        self.row = UsageAttempt(
            **dimensions,
            model_id=target.model_id,
            started_at=datetime.now(UTC).isoformat(),
            attempt_id=create_uuid_hex(namespace="provider_usage_attempt"),
            status="pending",
            retry=retry,
            fallback=fallback,
            operation_id=test.operation_id if test else None,
            session_id=owner.session_id if owner else None,
            thread_id=owner.thread_id if owner else None,
        )

    def observe(self, event: object, *, streaming: bool = False) -> None:
        row = self.row
        if row is None:
            return
        if streaming and row.first_output_ms is None and _output(event):
            row.first_output_ms = round((time.monotonic() - self.started) * 1000)
        response = _get(event, "response") or event
        status = _get(response, "status")
        if status in {"failed", "cancelled", "incomplete"}:
            self.response_status = status
        service_tier = _get(response, "service_tier")
        if isinstance(service_tier, str):
            self.service_tier = service_tier
        model = _get(response, "model")
        if isinstance(model, str) and model:
            self.server_model = model
        self._observe_usage(response)

    def observe_chat_stream(self, stream: object, event: object = None) -> None:
        if self.row is None:
            return
        if event is not None:
            if self.row.first_output_ms is None and _output(event):
                self.row.first_output_ms = round(
                    (time.monotonic() - self.started) * 1000
                )
            model = _get(event, "model")
            if isinstance(model, str) and model:
                self.server_model = model
            service_tier = _get(event, "service_tier")
            if isinstance(service_tier, str):
                self.service_tier = service_tier
        # LiteLLM 保留由上游解码的 usage 帧，返回的末帧却可能是 SDK 回填的估算。
        # TODO：SDK 提供无缺省值的结构化观察口后，改用该接口。
        if self.target is not None and self.target.adapter == "anthropic":
            iterator = getattr(stream, "completion_stream", None)
            usage = getattr(iterator, "_cumulative_usage", None)
            if isinstance(usage, Mapping):
                self.observe_native_usage(usage)
                return
        chunks = getattr(stream, "chunks", None)
        if isinstance(chunks, list):
            while self.stream_cursor < len(chunks):
                self._observe_usage(chunks[self.stream_cursor])
                self.stream_cursor += 1
        elif event is not None:
            self._observe_usage(event)

    def _observe_usage(self, response: object) -> None:
        row = self.row
        usage = _get(response, "usage")
        if row is None or usage is None or self.target is None or self.native_usage:
            return
        row.quantities.update(_reported(usage, adapter=self.target.adapter))
        # OpenRouter 的 usage.cost 为该请求的 USD 费用，通用兼容端点没有此保证。
        if self.host == "openrouter.ai" and self.target.adapter == "openrouter":
            hidden = _get(response, "_hidden_params")
            # LiteLLM 给部分返回类型改写 cost 时，会同时保留原上游数值（或显式缺失）。
            cost = (
                hidden["upstream_usage_cost"]
                if isinstance(hidden, Mapping) and "upstream_usage_cost" in hidden
                else _get(usage, "cost")
            )
            if isinstance(cost, (int, float, str, Decimal)) and not isinstance(
                cost, bool
            ):
                try:
                    amount = Decimal(str(cost))
                except InvalidOperation:
                    return
                if amount.is_finite() and amount >= 0 and abs(amount.adjusted()) <= 40:
                    row.upstream["USD"] = format(amount, "f")

    def observe_native_usage(self, usage: Mapping[str, object]) -> None:
        if self.row is not None and self.target is not None:
            self.native_usage = True
            self.row.quantities.update(_reported(usage, adapter=self.target.adapter))

    def finish(
        self,
        status: Literal["succeeded", "failed", "cancelled", "unknown"],
        *,
        error_kind: FailureKind | None = None,
    ) -> None:
        row, self.row = self.row, None
        if not row or not self.target:
            return
        if status == "succeeded":
            status = {
                "failed": "failed",
                "cancelled": "cancelled",
                "incomplete": "unknown",
            }.get(self.response_status, status)
        row.status = status
        row.error_kind = error_kind
        row.elapsed_ms = round((time.monotonic() - self.started) * 1000)
        if (
            self.server_model
            and len(self.server_model) <= 256
            and all(
                char.isascii() and (char.isalnum() or char in "-_./:")
                for char in self.server_model
            )
        ):
            row.model = self.server_model
        target = self.target
        if (
            self.host == "api.openai.com"
            and target.adapter == "openai"
            and row.model == self.server_model
        ):
            from app.runtime.provider_pricing import price_usage

            try:
                price_usage(
                    row, target.service.workspace_id, service_tier=self.service_tier
                )
            except Exception as error:  # noqa: BLE001 — SDK 计价故障不能触发模型重试。
                logger.warning(
                    "LiteLLM 参考费用不可用 attempt_id=%s 类型=%s",
                    row.attempt_id,
                    type(error).__name__,
                )
        test = _TEST.get() if row.purpose == "model_test" else None
        if test:
            test.service = target.service
            test.attempts.append(row)
        else:
            target.service.submit(row)


@contextmanager
def capture(target: UsageTarget | None) -> Iterator[UsageCall]:
    call = UsageCall(target)
    try:
        yield call
    except ScopeDeadlineExceededError:
        call.finish("failed")
        raise
    except (asyncio.CancelledError, ScopeCancelledError, GeneratorExit):
        scope = get_current_turn_execution_scope()
        signal = scope.effective_cancellation_signal if scope else None
        test = _TEST.get()
        expired = (
            test is not None
            and test.deadline is not None
            and asyncio.get_running_loop().time() >= test.deadline
        )
        call.finish(
            "failed"
            if expired or (signal and signal.reason == "scope_deadline_exceeded")
            else "cancelled"
        )
        raise
    except BaseException as error:
        if call.row is not None:
            call.finish("failed", error_kind=classify_provider_failure(error).kind)
        raise
    else:
        call.finish("succeeded")
