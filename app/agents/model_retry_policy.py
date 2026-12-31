"""候选路由、上游重试和冷却共用的决策。"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import Lock
from typing import NamedTuple, TypeVar

from app.abstractions.execution_queue import QueuedModelWait
from app.agents.sealed_assembly_dispatch import (
    authorize_sealed_provider_send,
    provider_delivery_pending,
)
from app.core.execution_pause import current_execution_pause, recheck_execution_pause
from app.core.failures import is_provider_failure
from app.core.turn_execution_scope import get_current_turn_execution_scope
from app.runtime.provider_errors import (
    FailureKind,
    ProviderFailure,
    classify_provider_failure,
)

_FAST = (20, 40, 60, 300, 600, 1200)
_SLOW = (60, 600, 1200)
_T = TypeVar("_T")


class FailurePolicy(NamedTuple):
    retry: bool | None = None
    prefer_fallback: bool = False
    cooldown: bool = False


_POLICY: dict[FailureKind, FailurePolicy] = {
    "default": FailurePolicy(),
    "transient": FailurePolicy(retry=True, prefer_fallback=True, cooldown=True),
    "permanent": FailurePolicy(retry=False),
    "context": FailurePolicy(retry=False),
}


class ModelCandidateDeferred(RuntimeError):
    def __init__(self, retry_at: float | None) -> None:
        self.retry_at = retry_at
        reason = "恢复探测进行中" if retry_at is None else retry_notice(retry_at)
        super().__init__(f"模型候选暂不可用：{reason}")

    def retry_delay(self, now: float) -> float:
        return 1.0 if self.retry_at is None else max(0.01, self.retry_at - now)


class ModelCooldown:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._lock = Lock()
        self._generation = 0
        self._stage = 0
        self._slow = False
        self._retry_at = 0.0
        self._probing = False
        self._recovery_listeners: set[Callable[[], None]] = set()

    def deferred(self) -> ModelCandidateDeferred | None:
        with self._lock:
            return self._deferred()

    def _deferred(self) -> ModelCandidateDeferred | None:
        if self._probing:
            return ModelCandidateDeferred(None)
        if self._retry_at > self.clock():
            return ModelCandidateDeferred(self._retry_at)
        return None

    def subscribe_recovery(self, wake: Callable[[], None]) -> Callable[[], None]:
        with self._lock:
            available = self._deferred() is None
            if not available:
                self._recovery_listeners.add(wake)
        if available:
            wake()

        def unsubscribe() -> None:
            with self._lock:
                self._recovery_listeners.discard(wake)

        return unsubscribe

    def admit(self) -> tuple[int, bool]:
        with self._lock:
            if deferred := self._deferred():
                raise deferred
            self._probing = self._stage > 0
            return self._generation, self._probing

    def can_retry(self, admission: tuple[int, bool]) -> bool:
        generation, probe = admission
        with self._lock:
            return not probe and generation == self._generation

    def settle(
        self, admission: tuple[int, bool], *, accepted: bool, started_at: float | None, failure: ProviderFailure,
    ) -> None:
        generation, probe = admission
        listeners: tuple[Callable[[], None], ...] = ()
        with self._lock:
            if generation != self._generation:
                return
            if probe:
                self._probing = False
                if accepted and started_at is not None:
                    self._stage, self._slow, self._retry_at = 0, False, 0.0
                    self._generation += 1
                    listeners = tuple(self._recovery_listeners)
                    self._recovery_listeners.clear()
            if started_at is not None and _POLICY[failure.kind].cooldown:
                now = self.clock()
                self._slow |= now - started_at > 10
                stages = _SLOW if self._slow else _FAST
                self._stage = next((value for value in stages if value > self._stage), stages[-1])
                self._retry_at = max(now + self._stage, failure.retry_at or 0)
                self._generation += 1
        for wake in listeners:
            wake()


class ModelCooldowns:
    """由实际工作区运行时持有，跨 Agent 图构造和派生请求复用。"""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = Lock()
        self._models: dict[str, ModelCooldown] = {}

    def for_identity(self, identity: str) -> ModelCooldown:
        with self._lock:
            cooldown = self._models.get(identity)
            if cooldown is None:
                cooldown = self._models[identity] = ModelCooldown(self._clock)
            return cooldown

    def has_deferred_candidates(self) -> bool:
        with self._lock:
            return any(cooldown.deferred() is not None for cooldown in self._models.values())

    def plan_queue_wait(self, identities: Sequence[str]) -> QueuedModelWait | None:
        """仅在没有可用候选时，提供等待时间与任一候选恢复的通知。"""
        with self._lock:
            candidates = tuple(self._models.get(identity) for identity in dict.fromkeys(identities))
        now = self._clock()
        delays: list[float] = []
        probing = False
        for candidate in candidates:
            if candidate is None or (deferred := candidate.deferred()) is None:
                return None
            delays.append(deferred.retry_delay(now))
            probing |= deferred.retry_at is None
        if not delays:
            return None

        def subscribe(wake: Callable[[], None]) -> Callable[[], None]:
            subscriptions = [candidate.subscribe_recovery(wake) for candidate in candidates if candidate is not None]

            def unsubscribe() -> None:
                for release in subscriptions:
                    release()

            return unsubscribe

        delay = min(delays)
        retry_at = None if probing else datetime.fromtimestamp(round(time.time() + delay), UTC)
        return QueuedModelWait(delay, retry_at, subscribe)


@dataclass(slots=True)
class ModelAttempt:
    cooldown: ModelCooldown
    has_fallback: Callable[[], bool]
    admission: tuple[int, bool] | None = None
    started_at: float | None = None
    sends: int = 0
    previous_dispatch: bool = False
    dispatched: bool = False
    visible_text: bool = False
    tool_adopted: bool = False
    response_rejected: bool = False
    retry_error: Exception | None = None

    def admit(self) -> None:
        if self.admission is None:
            self.admission = self.cooldown.admit()

    @property
    def probe(self) -> bool:
        return self.admission is not None and self.admission[1]

    def start_send(self) -> None:
        self.admit()
        if self.retry_error is not None and not self.can_retry():
            raise self.retry_error
        if self.started_at is None:
            self.started_at = self.cooldown.clock()
        self.sends += 1

    @property
    def committed_output(self) -> bool:
        return self.visible_text or self.tool_adopted

    def can_retry(self) -> bool:
        return not self.committed_output and (self.admission is None or self.cooldown.can_retry(self.admission))

    def settle(self, *, accepted: bool, error: Exception | None) -> None:
        if self.admission is not None:
            self.cooldown.settle(
                self.admission, accepted=accepted, started_at=self.started_at,
                failure=ProviderFailure() if error is None else classify_provider_failure(error),
            )


CURRENT_MODEL_ATTEMPT: ContextVar[ModelAttempt | None] = ContextVar("backyard_model_attempt", default=None)


def admit_model_attempt() -> None:
    if attempt := CURRENT_MODEL_ATTEMPT.get():
        attempt.admit()


def prepare_model_attempt_retry(error: Exception) -> bool:
    attempt = CURRENT_MODEL_ATTEMPT.get()
    if attempt is not None:
        if not attempt.can_retry():
            return False
        attempt.retry_error = error
    return True


def record_visible_model_text(text: str) -> None:
    if text and (attempt := CURRENT_MODEL_ATTEMPT.get()) is not None:
        attempt.visible_text = True


def _check_cancelled() -> None:
    if scope := get_current_turn_execution_scope():
        scope.effective_cancellation_signal.raise_if_cancelled()


def retry_notice(retry_at: float) -> str:
    return f"约 {max(0, math.ceil(retry_at - time.monotonic()))} 秒后可重试"


def allows_external_model_retry(error: BaseException) -> bool:
    if not is_provider_failure(error):
        return False
    failure = classify_provider_failure(error)
    return _POLICY[failure.kind].retry is not False and failure.retry_at is None


def should_retry_model_request(error: Exception, *, sends: int, limit: int, default: bool = False) -> bool:
    if provider_delivery_pending():
        return False
    attempt = CURRENT_MODEL_ATTEMPT.get()
    failure = classify_provider_failure(error)
    policy = _POLICY[failure.kind]
    if attempt is not None:
        sends = max(sends, attempt.sends)
        if policy.prefer_fallback and attempt.has_fallback():
            return False
    if sends >= limit or (failure.retry_at is not None and failure.retry_at > time.monotonic()):
        return False
    return (default if policy.retry is None else policy.retry) and prepare_model_attempt_retry(error)


def _start_model_send() -> None:
    _check_cancelled()
    authorize_sealed_provider_send()
    if attempt := CURRENT_MODEL_ATTEMPT.get():
        attempt.start_send()


def send_model_request(
    send: Callable[[], _T], *, limit: int, delay: float = 0, default_retry: tuple[type[Exception], ...] = (),
) -> _T:
    sends = 0
    while True:
        _start_model_send()
        sends += 1
        try:
            return send()
        except Exception as error:
            if not should_retry_model_request(error, sends=sends, limit=limit, default=isinstance(error, default_retry)):
                raise
        if delay:
            time.sleep(delay)


async def asend_model_request(
    send: Callable[[], Awaitable[_T]], *, limit: int, delay: float = 0,
    default_retry: tuple[type[Exception], ...] = (),
    prepare: Callable[[], Awaitable[None]] | None = None,
    open_timeout: asyncio.Timeout | None = None,
) -> _T:
    sends = 0
    while True:
        pause = current_execution_pause()
        if prepare is not None and not (pause and pause.requested):
            _check_cancelled()
            await prepare()
        if pause is not None and pause.requested:
            # 建连和退避仍共享原期限。用户继续后重新读取凭据，再由原入口复核授权。
            if open_timeout is None or (deadline := open_timeout.when()) is None:
                await recheck_execution_pause()
            else:
                loop = asyncio.get_running_loop()
                remaining = deadline - loop.time()
                open_timeout.reschedule(None)
                await recheck_execution_pause()
                open_timeout.reschedule(loop.time() + remaining)
            continue
        _start_model_send()
        sends += 1
        try:
            return await send()
        except Exception as error:
            if not should_retry_model_request(error, sends=sends, limit=limit, default=isinstance(error, default_retry)):
                raise
        if delay:
            scope = get_current_turn_execution_scope()
            if scope is None:
                await asyncio.sleep(delay)
            else:
                signal = scope.effective_cancellation_signal
                try:
                    async with asyncio.timeout(delay):
                        await signal.wait()
                except TimeoutError:
                    pass
                signal.raise_if_cancelled()
