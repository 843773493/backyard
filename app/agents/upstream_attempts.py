"""只登记上游尝试与安全结果，不读取 SDK 请求或响应中的输入回显。"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Any

from backyard_plugin_sdk.failures import redact_failure_text

from app.agents.llm_log_view import MAX_SECTION_BYTES
from app.core.failures import execution_failure_message
from app.domain.itemized.dispatch_ref import SealedContextDispatchRef

_UPSTREAM_ATTEMPTS: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "llm_upstream_attempts", default=None,
)


def begin_upstream_attempts() -> Token[list[dict[str, Any]] | None]:
    return _UPSTREAM_ATTEMPTS.set([])


@contextmanager
def suspend_upstream_attempts() -> Iterator[None]:
    token = _UPSTREAM_ATTEMPTS.set(None)
    try:
        yield
    finally:
        _UPSTREAM_ATTEMPTS.reset(token)


def end_upstream_attempts(token: Token[list[dict[str, Any]] | None]) -> list[dict[str, Any]]:
    attempts = _UPSTREAM_ATTEMPTS.get()
    if attempts is None:
        raise RuntimeError("上游尝试记录未初始化")
    _UPSTREAM_ATTEMPTS.reset(token)
    return [dict(attempt) for attempt in attempts]


def record_upstream_attempt(
    *,
    model: str | None,
    provider: str | None,
    api_base: str | None,
    call_type: str,
    dispatch_ref: SealedContextDispatchRef | None,
    model_call_id: str | None = None,
    diagnostic_resources: Callable[[int], tuple[list[dict[str, object]], bool]] | None = None,
) -> None:
    """在每次实际发送前登记，连接失败时也保留同一调用关联。"""
    attempts = _UPSTREAM_ATTEMPTS.get()
    if attempts is None:
        return
    resources, truncated = diagnostic_resources(MAX_SECTION_BYTES) if diagnostic_resources else ([], False)
    attempts.append({
        "call_type": call_type,
        "provider": provider,
        "model_call_id": model_call_id if model_call_id is not None else (
            dispatch_ref.callback_model_call_id if dispatch_ref is not None else None
        ),
        "model": model,
        "api_base": redact_failure_text(api_base.partition("?")[0].partition("#")[0]) if api_base else None,
        "sealed_dispatch": dispatch_ref.binding_identity() if dispatch_ref is not None else None,
        "response": None,
        "error": None,
        "resource_refs": resources,
        **({"__backyard_truncated__": True} if truncated else {}),
    })


def _pending_attempt() -> dict[str, Any] | None:
    attempts = _UPSTREAM_ATTEMPTS.get()
    if not attempts:
        return None
    attempt = attempts[-1]
    return attempt if attempt["response"] is None and attempt["error"] is None else None


def _field(value: object, key: str) -> Any:
    return value.get(key) if isinstance(value, Mapping) else getattr(value, key, None)


def record_upstream_response(response: object) -> None:
    """只按字段读取结果。SDK 可能在同一对象中回显整份输入、工具和鉴权参数。"""
    attempt = _pending_attempt()
    if attempt is None or response is None:
        return
    result: dict[str, object] = {}
    for key in ("id", "object", "model", "status", "finish_reason"):
        value = _field(response, key)
        if isinstance(value, str) and len(value) <= 256:
            result[key] = redact_failure_text(value)
    choices = _field(response, "choices")
    if isinstance(choices, list) and choices:
        reason = _field(choices[0], "finish_reason")
        if isinstance(reason, str) and len(reason) <= 64:
            result["finish_reason"] = redact_failure_text(reason)
    usage = _field(response, "usage")
    if usage is not None:
        counts: dict[str, object] = {
            key: count for key in ("input_tokens", "output_tokens", "prompt_tokens", "completion_tokens", "total_tokens")
            if type(count := _field(usage, key)) is int
        }
        for prefix, key in (("input", "cached_tokens"), ("prompt", "cached_tokens"),
                            ("output", "reasoning_tokens"), ("completion", "reasoning_tokens")):
            field = f"{prefix}_tokens_details"
            count = _field(_field(usage, field), key)
            if type(count) is int:
                counts[field] = {key: count}
        if counts:
            result["usage"] = counts
    attempt["response"] = result


def record_upstream_error(error: BaseException) -> None:
    attempt = _pending_attempt()
    if attempt is not None:
        attempt["error"] = execution_failure_message(error)
