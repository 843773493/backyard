"""真实上游失败的统一分类，Provider SDK 按需加载。"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from sys import modules
from time import monotonic
from typing import Literal, NamedTuple

import httpx

from app.core import failures

FailureKind = Literal["default", "transient", "permanent", "context"]
_CONTEXT_CODES = {"context_length_exceeded", "context_window_exceeded"}
_PERMANENT_CODES = {
    "insufficient_quota", "credit_balance_exhausted", "authentication_error", "permission_error",
    "organization_spend_limit_exceeded", "project_spend_limit_exceeded", "usage_not_included",
    "invalid_request_error", "invalid_prompt", "invalid_api_key", "model_not_found",
}
_TRANSIENT_CODES = {
    "rate_limit_error", "rate_limit_exceeded", "server_error", "internal_server_error",
    "server_is_overloaded", "overloaded_error", "slow_down",
}


class ProviderFailure(NamedTuple):
    kind: FailureKind = "default"
    retry_at: float | None = None


class ProviderStreamFailure(RuntimeError):
    """保留流内上游错误事实，日志继续使用原 Provider 脱敏出口。"""

    def __init__(self, body: Mapping[str, object]) -> None:
        message = body.get("message")
        detail = message if isinstance(message, str) else "模型流返回上游失败事件"
        super().__init__(f"LiteLLM Responses 请求失败: {detail}")
        kind = _body_kind(body)
        self.provider_failure = ProviderFailure(
            kind, _retry_at(_retry_header(body.get("headers"))) if kind == "transient" else None,
        )


def _retry_header(headers: object) -> str | None:
    if not isinstance(headers, Mapping):
        return None
    return next((value for key, value in headers.items()
                 if isinstance(key, str) and key.lower() == "retry-after" and isinstance(value, str)), None)


def _retry_at(value: str | None) -> float | None:
    if value is None:
        return None
    value = value.strip()
    received = monotonic()
    try:
        if value.isascii() and value.isdigit():
            delay = int(value)
        else:
            date = parsedate_to_datetime(value)
            delay = ((date.replace(tzinfo=UTC) if date.tzinfo is None else date) - datetime.now(UTC)).total_seconds()
        return received + delay if delay > 0 else None
    except (ValueError, TypeError, OverflowError):
        return None


def _body_kind(body: object) -> FailureKind:
    if isinstance(body, Mapping):
        detail = body.get("error", body)
        if isinstance(detail, Mapping):
            codes = {value for key in ("code", "type") if isinstance(value := detail.get(key), str)}
            if codes & _CONTEXT_CODES:
                return "context"
            if codes & _PERMANENT_CODES:
                return "permanent"
            if codes & _TRANSIENT_CODES:
                return "transient"
    return "default"


def provider_status_kind(status: object) -> FailureKind:
    if isinstance(status, int):
        if status in {408, 429} or (500 <= status <= 599 and status not in {501, 505}):
            return "transient"
        if status in {400, 401, 402, 403, 404, 413, 422}:
            return "permanent"
    return "default"


def classify_provider_failure(error: BaseException) -> ProviderFailure:
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if failures.is_provider_failure(current):
            fact = getattr(current, "_backyard_model_failure", None)
            if fact is None:
                fact = _provider_failure_fact(current)
                current._backyard_model_failure = fact
            return fact
        current = current.__cause__
    return ProviderFailure()


def _provider_failure_fact(error: BaseException) -> ProviderFailure:
    transport_errors = (ConnectionError, TimeoutError, httpx.NetworkError, httpx.TimeoutException,
                        httpx.RemoteProtocolError, httpx.ProxyError)
    # 此类型只能由已经加载的 SDK 产生。仅有 HTTP 状态时无需导入 SDK。
    context_errors = getattr(modules.get("litellm"), "ContextWindowExceededError", ())
    current: BaseException | None = error
    chain: list[BaseException] = []
    seen: set[int] = set()
    kind: FailureKind = "default"
    status_kind: FailureKind = "default"
    retry_after = None
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        if isinstance(current, ProviderStreamFailure):
            return current.provider_failure
        if isinstance(current, context_errors):
            return ProviderFailure("context")
        response = getattr(current, "response", None)
        body = getattr(current, "body", None)
        if not isinstance(body, Mapping) and isinstance(response, httpx.Response):
            # LiteLLM 的映射错误可能只在保留的 HTTP 响应中携带 JSON 错误体。
            try:
                body = response.json()
            except (ValueError, httpx.ResponseNotRead):
                body = None
        if (body_kind := _body_kind(body)) in {"context", "permanent"}:
            return ProviderFailure(body_kind)
        if body_kind != "default":
            kind = body_kind
        if status_kind == "default":
            status_kind = "transient" if isinstance(current, transport_errors) else provider_status_kind(
                getattr(current, "status_code", None) or getattr(response, "status_code", None),
            )
        retry_after = retry_after or _retry_header(getattr(current, "headers", None)) or _retry_header(
            getattr(response, "headers", None),
        )
        # LiteLLM 通过隐式异常链保留原响应；只在已确认的 Provider 边界内读取。
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    kind = status_kind if kind == "default" else kind
    if kind == "default" and _is_sdk_transport_failure(chain):
        kind = "transient"
    return ProviderFailure(kind, _retry_at(retry_after) if kind == "transient" else None)


def _is_sdk_transport_failure(chain: list[BaseException]) -> bool:
    from openai import APIConnectionError

    from app.runtime.litellm_runtime import litellm

    sdk_errors = (
        APIConnectionError, litellm.APIConnectionError, litellm.Timeout, litellm.BadGatewayError,
        litellm.InternalServerError, litellm.RateLimitError, litellm.ServiceUnavailableError,
    )
    return any(isinstance(cause, sdk_errors) for cause in chain)


def is_context_overflow(error: Exception) -> bool:
    return classify_provider_failure(error).kind == "context"


def is_transient_provider_error(error: Exception) -> bool:
    return classify_provider_failure(error).kind == "transient"
