from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, TypeVar

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain.agents.middleware.types import ExtendedModelResponse
from langchain_core.callbacks.manager import (
    adispatch_custom_event,
    dispatch_custom_event,
)
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage

from app.agents.model_retry_policy import (
    CURRENT_MODEL_ATTEMPT,
    ModelAttempt,
    ModelCandidateDeferred,
    ModelCooldown,
    retry_notice,
)
from app.agents.provider_capabilities import (
    ProviderCapability,
    ProviderCapabilityError,
    ProviderInputRequirements,
    parse_provider_capabilities,
)
from app.core.failures import (
    failure_detail,
    is_provider_failure,
    mark_public_failure,
    public_failure_message,
)
from app.core.turn_execution_scope import ScopeCancelledError
from app.domain.context_compaction import ContextCapacityError
from app.runtime.provider_errors import classify_provider_failure

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProviderModelCandidate:
    provider_id: str
    model_id: str
    model: BaseChatModel
    capabilities: frozenset[ProviderCapability]
    cooldown: ModelCooldown = field(default_factory=ModelCooldown, repr=False, compare=False)


MODEL_FAILED_CUSTOM_EVENT = "backyard_model_failed"
_SELECTED_PROVIDER: ContextVar[ProviderModelCandidate | None] = ContextVar("backyard_selected_provider", default=None)


def current_candidate_identity() -> tuple[str, str] | None:
    """仅在应用本次路由结果时提取公开身份，不保留模型实例。"""
    candidate = _SELECTED_PROVIDER.get()
    return (candidate.provider_id, candidate.model_id) if candidate else None


def current_selected_provider() -> BaseChatModel | None:
    """只在本次路由选择的实际候选内授权投影，不跨请求保留。"""
    candidate = _SELECTED_PROVIDER.get()
    return None if candidate is None else candidate.model


def require_provider_capabilities(
    model: BaseChatModel, required: ProviderInputRequirements, *, candidate: ProviderModelCandidate | None = None,
) -> None:
    """消费请求组装的能力要求；模型能力取本次候选或冻结 profile。"""
    candidate = candidate if candidate is not None else _SELECTED_PROVIDER.get()
    if candidate is not None and candidate.model is model:
        capabilities = candidate.capabilities
    else:
        profile = model.profile or {}
        capabilities = frozenset({"text_input", *(capability for name, capability in (
            ("image_inputs", "image_input"), ("audio_inputs", "audio_input"), ("video_inputs", "video_input"),
        ) if profile.get(name) is True)})
    required.require_encodable()
    missing = required.sent - capabilities
    if missing:
        raise ProviderCapabilityError(f"provider-capability-insufficient: 当前实际请求缺少模型输入能力 [{', '.join(sorted(missing))}]")


def _response_has_visible_output(
    response: ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any],
) -> bool:
    if isinstance(response, AIMessage):
        if response.tool_calls or response.invalid_tool_calls:
            return True
        return bool(response.text.strip())
    elif isinstance(response, ModelResponse):
        messages = response.result
    elif isinstance(response, ExtendedModelResponse):
        model_response = response.model_response
        if not isinstance(model_response, ModelResponse):
            return False
        messages = model_response.result
    else:
        return False

    for message in reversed(messages):
        if not isinstance(message, AIMessage):
            continue
        if message.tool_calls or message.invalid_tool_calls:
            return True
        if message.text.strip():
            return True
    return False


class RejectedModelResponse(RuntimeError):
    """候选有响应，但输出不满足本次调用合同。"""


def _visible_output_error(candidate: ProviderModelCandidate) -> RejectedModelResponse:
    return RejectedModelResponse(
        "模型只返回内部推理，没有用户可见正文或工具调用。"
        f" provider_id={candidate.provider_id} model={candidate.model_id}"
    )


def _check_candidate_output(
    response: ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any],
    candidate: ProviderModelCandidate, *, last: bool,
) -> None:
    if _response_has_visible_output(response):
        return
    if not last:
        raise _visible_output_error(candidate)
    if attempt := CURRENT_MODEL_ATTEMPT.get():
        # 末项仍交给 AgentLoop 原业务校验。只有可接纳的回复才能恢复探测状态。
        attempt.response_rejected = True


def _failure_payload(
    candidate: ProviderModelCandidate,
    error: Exception,
    *,
    error_message: str,
) -> dict[str, str]:
    return {
        "provider_id": candidate.provider_id,
        "model": candidate.model_id,
        "error_type": type(error).__name__,
        "error": error_message,
    }


_T = TypeVar("_T")


class _CandidateRoute:
    def __init__(self, candidates: Sequence[ProviderModelCandidate]) -> None:
        self.candidates = candidates
        self._dispatched = False
        self.last_error: Exception | None = None
        self.deferred: ModelCandidateDeferred | None = None

    def _skip(self, candidate: ProviderModelCandidate, error: ModelCandidateDeferred) -> None:
        logger.info("跳过模型候选: provider_id=%s model=%s reason=%s", candidate.provider_id, candidate.model_id, error)
        if self.deferred is None or (
            error.retry_at is not None
            and (self.deferred.retry_at is None or error.retry_at < self.deferred.retry_at)
        ):
            self.deferred = error

    @contextmanager
    def attempt(self, index: int, candidate: ProviderModelCandidate) -> Iterator[ModelAttempt]:
        route = ModelAttempt(candidate.cooldown, lambda: any(
            other.cooldown.deferred() is None for other in self.candidates[index + 1:]
        ))
        route.previous_dispatch = self._dispatched
        selected_token = _SELECTED_PROVIDER.set(candidate)
        attempt_token = CURRENT_MODEL_ATTEMPT.set(route)
        error: Exception | None = None
        accepted = False
        try:
            if deferred := candidate.cooldown.deferred():
                raise deferred
            yield route
            accepted = not route.response_rejected
        except Exception as failure:
            error = failure
            raise
        finally:
            self._dispatched |= route.dispatched
            CURRENT_MODEL_ATTEMPT.reset(attempt_token)
            _SELECTED_PROVIDER.reset(selected_token)
            route.settle(accepted=accepted, error=error)
            if route.probe:
                logger.info(
                    "模型候选恢复探测已结算: provider_id=%s model=%s sent=%s accepted=%s",
                    candidate.provider_id, candidate.model_id, bool(route.sends), accepted,
                )

    def failure(
        self, candidate: ProviderModelCandidate, error: Exception,
    ) -> dict[str, Any] | None:
        if isinstance(error, ModelCandidateDeferred):
            self._skip(candidate, error)
            return None
        if isinstance(error, (ContextCapacityError, ProviderCapabilityError)):
            self.last_error = error
            logger.info("模型候选准备拒绝: provider_id=%s model=%s: %s", candidate.provider_id, candidate.model_id, error)
            return None
        if isinstance(error, ScopeCancelledError):
            raise error
        if isinstance(error, RejectedModelResponse):
            self.last_error = error
            return _failure_payload(candidate, RuntimeError(str(error)), error_message=str(error))
        if is_provider_failure(error):
            self.last_error = error
            if (retry_at := classify_provider_failure(error).retry_at) is not None:
                deferred = candidate.cooldown.deferred()
                if deferred is not None and deferred.retry_at is not None:
                    retry_at = max(retry_at, deferred.retry_at)
                mark_public_failure(error, f"{public_failure_message(error)}（{retry_notice(retry_at)}）")
            return _failure_payload(candidate, error, error_message=failure_detail(
                error, stage="model-provider",
                label=f"模型候选调用失败: provider_id={candidate.provider_id}, model={candidate.model_id}",
            ))
        raise error

    def exhausted(self) -> Exception:
        return self.last_error or self.deferred or RuntimeError("模型能力路由没有产生可执行候选")


async def route_model_candidates(
    candidates: Sequence[ProviderModelCandidate],
    attempt: Callable[[ProviderModelCandidate, bool], Awaitable[_T]],
    failure: Callable[[dict[str, Any]], Awaitable[None]],
    *,
    wait_for_cooldown: bool = False,
) -> _T:
    """正式与派生共用候选路由，实际发送 owner 在接纳后提交。"""
    while True:
        route = _CandidateRoute(candidates)
        for index, candidate in enumerate(candidates):
            control: ModelAttempt | None = None
            try:
                with route.attempt(index, candidate) as control:
                    return await attempt(candidate, index == len(candidates) - 1)
            except Exception as error:
                if payload := route.failure(candidate, error):
                    await failure(payload)
                if control is not None and control.committed_output:
                    raise
        exhausted = route.exhausted()
        if not wait_for_cooldown or not isinstance(exhausted, ModelCandidateDeferred):
            raise exhausted
        # 队首预检后候选可能刚进入冷却；只等这一未发出的模型请求，不重跑 Tool 或 Turn。
        await asyncio.sleep(exhausted.retry_delay(time.monotonic()))


class CapabilityRoutingMiddleware(AgentMiddleware[Any, Any, Any]):
    """按冻结顺序检查候选，由实际投影核验后派发。"""

    def __init__(self, candidates: Sequence[ProviderModelCandidate]) -> None:
        if not candidates:
            raise ValueError("CapabilityRoutingMiddleware 至少需要一个模型候选")
        self._candidates = tuple(candidates)

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any]:
        route = _CandidateRoute(self._candidates)
        for index, candidate in enumerate(self._candidates):
            control: ModelAttempt | None = None
            try:
                with route.attempt(index, candidate) as control:
                    response = handler(request.override(model=candidate.model))
                    _check_candidate_output(response, candidate, last=index == len(self._candidates) - 1)
                    return response
            except Exception as error:
                if payload := route.failure(candidate, error):
                    dispatch_custom_event(MODEL_FAILED_CUSTOM_EVENT, payload)
                if control is not None and control.committed_output:
                    raise
        raise route.exhausted()

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any]:
        async def attempt(candidate: ProviderModelCandidate, last: bool):
            response = await handler(request.override(model=candidate.model))
            _check_candidate_output(response, candidate, last=last)
            return response

        async def failure(payload: dict[str, Any]) -> None:
            await adispatch_custom_event(MODEL_FAILED_CUSTOM_EVENT, payload)

        return await route_model_candidates(self._candidates, attempt, failure, wait_for_cooldown=True)


def build_provider_model_candidate(
    *,
    provider: dict[str, Any],
    model: BaseChatModel,
    cooldown: ModelCooldown,
) -> ProviderModelCandidate:
    return ProviderModelCandidate(
        provider_id=provider["provider_id"],
        model_id=provider["model_id"],
        model=model,
        capabilities=frozenset(parse_provider_capabilities(provider)),
        cooldown=cooldown,
    )
