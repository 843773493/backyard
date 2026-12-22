"""静默周期消费 Job 的稳定结束与新执行事实。"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from datetime import datetime
from functools import partial
from time import monotonic
from typing import TypeVar
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from app.core.failures import report_failure
from app.core.session_control_store.contracts import ThreadSelection
from app.domain.itemized.compaction import idle_compaction_candidate_id
from app.domain.model_plan import ModelPlan
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.config_service.config_agents import (
    IdleCompactionSettings,
)
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from app.services.infrastructure.workspace_state_store.thread_idle import (
    IdleTrigger,
    ThreadIdlePeriod,
    ThreadIdleTiming,
)

logger = logging.getLogger(__name__)
_DEADLINE_GRACE = 60
_Adopted = TypeVar("_Adopted")


class ForkIdleTiming(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    config_cursor: int = Field(ge=0)
    quiet_seconds: int | None = Field(default=None, ge=60, le=8_639_940)
    trigger: IdleTrigger | None = None

    def override(self) -> ThreadIdleTiming | None:
        if self.quiet_seconds is None and self.trigger is None:
            return None
        if self.quiet_seconds is None or self.trigger is None:
            raise ValueError("Fork 静默覆盖需要同时冻结时长及触发方式")
        return ThreadIdleTiming(self.quiet_seconds, self.trigger)


class ThreadIdleCompaction:
    def __init__(
        self, store: WorkspaceStateStore, config: ConfigService, *,
        wall: Callable[[], datetime], monotonic: Callable[[], float],
        selection: Callable[[str, str], ThreadSelection],
        cancel_generation: Callable[[str, str], None] | None = None,
    ) -> None:
        self._periods = store.thread_idle_periods
        self._config = config
        self._wall = wall
        self._monotonic = monotonic
        self._selection = selection
        self._generation = uuid4().hex
        self._started_at = wall().timestamp()
        self._changed = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._cancel_generation = cancel_generation

    def _wake(self) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._changed.set)

    def settled(self, session_id: str, thread_id: str, boundary_id: str, agent_id: str) -> None:
        authorization = self._config.idle_compaction_authorization(agent_id)
        if authorization is None:
            return
        selected = self._selection(session_id, thread_id)
        if selected.agent_id != agent_id:
            return
        policy, cursor = authorization
        policy = self._with_override(policy, self.fork_timing(session_id, thread_id))
        now = self._wall().timestamp()
        self._periods.register(ThreadIdlePeriod(
            session_id, thread_id, boundary_id, agent_id, cursor, self._generation,
            now, self._monotonic(), now + policy.quiet_seconds, policy.trigger,
            selection_revision=selected.revision,
        ))
        if policy.trigger == "at_deadline":
            self._wake()

    def enter(self, session_id: str, thread_id: str, execution_id: str) -> None:
        self._periods.enter(session_id, thread_id, execution_id)

    def clear(self, session_id: str, thread_id: str | None = None, deleted: bool = False) -> None:
        self._periods.clear(session_id, thread_id, deleted=deleted)
        self._wake()

    def fork_timing(self, session_id: str, thread_id: str) -> ThreadIdleTiming | None:
        return self._periods.fork_timing(session_id, thread_id)

    def has_fork_receipt(self, session_id: str, thread_id: str, creation_id: str) -> bool:
        return self._periods.has_fork_receipt(session_id, thread_id, creation_id)

    def restore_agent_timing(self, session_id: str, thread_id: str) -> None:
        self._periods.restore_agent_timing(session_id, thread_id)
        self._wake()

    @staticmethod
    def _with_override(policy: IdleCompactionSettings, timing: ThreadIdleTiming | None) -> IdleCompactionSettings:
        return policy if timing is None else replace(policy, quiet_seconds=timing.quiet_seconds, trigger=timing.trigger)

    def freeze_fork_timing(
        self, source: tuple[str, str, str] | None, *, use_agent_default: bool,
    ) -> ForkIdleTiming:
        with self._config.publication_lock:
            cursor = self._config.derived_authorization_cursor()
            if source is None or use_agent_default:
                return ForkIdleTiming(config_cursor=cursor)
            session_id, thread_id, agent_id = source
            policy = self._with_override(
                self._config.get_agent_derived_tasks(agent_id).idle_compaction, self.fork_timing(session_id, thread_id),
            )
            return ForkIdleTiming(config_cursor=cursor, quiet_seconds=policy.quiet_seconds, trigger=policy.trigger)

    def fork_published(
        self, session_id: str, thread_id: str, creation_id: str, agent_id: str, published_at: str,
        frozen: ForkIdleTiming, *, live: bool,
    ) -> None:
        timing = frozen.override()
        authorization = self._config.idle_compaction_authorization(agent_id)
        period = None
        if authorization is not None:
            policy = self._with_override(authorization[0], timing)
            anchor = datetime.fromisoformat(published_at).timestamp()
            elapsed = max(0.0, self._wall().timestamp() - anchor)
            period = ThreadIdlePeriod(
                session_id, thread_id, creation_id, agent_id, frozen.config_cursor,
                self._generation if live else "", anchor, self._monotonic() - elapsed,
                anchor + policy.quiet_seconds, policy.trigger,
            )
        if self._periods.register_fork(session_id, thread_id, creation_id, timing, period):
            self._wake()

    def policy(self, period: ThreadIdlePeriod) -> IdleCompactionSettings | None:
        with self._config.publication_lock:
            authorization = self._config.idle_compaction_authorization(period.agent_id)
            if authorization is None:
                return None
            try:
                selected = self._selection(period.session_id, period.thread_id)
            except KeyError:
                # 到期枚举可能正好落在删除提交前，不能沿过时周期重新物化 Thread。
                return None
            if (selected.agent_id, selected.revision) != (period.agent_id, period.selection_revision):
                return None
            policy, _ = authorization
            plan_id = policy.model.model_plan_id
            if plan_id is None:
                raise RuntimeError("已启用的静默摘要缺少显式方案")
            with self._config.use_snapshot(self._config.get_active_snapshot()):
                provider_id = self._config.get_model_plan(period.agent_id, plan_id, preferred_only=True)["models"][0]["provider_id"]
            paths = (
                ("agents", period.agent_id, "derived_tasks", "context_compaction", "idle"),
                ("llm", "model_plans", plan_id),
                ("llm", "providers", provider_id),
            )
            if not self._config.derived_authorization_continuous(period.config_cursor, paths):
                return None
            return self._with_override(policy, self.fork_timing(period.session_id, period.thread_id))

    def claim_for_execution(self, period: ThreadIdlePeriod, execution_id: str) -> bool:
        return self._periods.claim(period, execution_id=execution_id)

    def check_first_request(
        self, session_id: str, thread_id: str, execution_id: str, agent_id: str,
    ) -> tuple[ThreadIdlePeriod, IdleCompactionSettings] | None:
        period = self._periods.for_execution(session_id, thread_id, execution_id)
        if period is None or period.agent_id != agent_id or not self._periods.check_first_request(period, execution_id):
            return None
        if period.trigger == "at_deadline" and period.timer_consumed and self._loop is not None and self._cancel_generation is not None:
            self._loop.call_soon_threadsafe(self._cancel_generation, session_id, idle_compaction_candidate_id(period.boundary_id))
        policy = self.policy(period)
        if policy is None or self._elapsed(period) < policy.quiet_seconds:
            return None
        return period, policy

    def generation_plan(self, period: ThreadIdlePeriod) -> ModelPlan | None:
        with self._config.publication_lock:
            policy = self.policy(period)
            if policy is None:
                return None
            assert policy.model.model_plan_id is not None
            with self._config.use_snapshot(self._config.get_active_snapshot()):
                return self._config.freeze_model_plan(period.agent_id, policy.model.model_plan_id, preferred_only=True)

    def authorize_generation(
        self, session_id: str, thread_id: str, boundary_id: str, agent_id: str, frozen: Mapping[str, object],
    ) -> None:
        period = self._periods.claimed(session_id, thread_id, boundary_id)
        current = self.generation_plan(period) if period is not None and period.agent_id == agent_id else None
        if (current is None or current["model_plan_id"] != frozen["model_plan_id"]
                or current["models"] != frozen["models"]):
            raise PermissionError("idle-compaction-policy-revoked: 静默周期的摘要模型授权已失效")

    def adopt_if_authorized(
        self, period: ThreadIdlePeriod, *, wait_until: float | None, adopt: Callable[[], _Adopted],
    ) -> _Adopted | None:
        # 在原配置发布门和持有的 Thread 控制准入内提交一次；等待模型时不持锁。
        with self._config.publication_lock:
            entered_by = period.entered_by
            current = (None if entered_by is None else
                       self._periods.for_execution(period.session_id, period.thread_id, entered_by))
            if current is None or current.boundary_id != period.boundary_id or self.policy(current) is None:
                return None
            if wait_until is not None and monotonic() >= wait_until:
                return None
            return adopt()

    def _elapsed(self, period: ThreadIdlePeriod) -> float:
        return period.elapsed(now=self._wall().timestamp(), tick=self._monotonic(), generation=self._generation)

    async def run(
        self,
        admit: Callable[[str, str, Callable[[], bool]], Awaitable[bool]],
        prepare: Callable[[ThreadIdlePeriod], Awaitable[None]],
    ) -> None:
        """无到期项只等登记；每页后交还事件循环。"""
        self._loop = asyncio.get_running_loop()
        try:
            while True:
                self._changed.clear()
                if await self.process_due(admit, prepare):
                    await asyncio.sleep(0)
                    continue
                deadline = self._periods.next_deadline()
                delay = None if deadline is None else max(0, deadline - self._wall().timestamp())
                try:
                    async with asyncio.timeout(delay):
                        await self._changed.wait()
                except TimeoutError:
                    continue
        finally:
            self._loop = None

    async def process_due(
        self,
        admit: Callable[[str, str, Callable[[], bool]], Awaitable[bool]],
        prepare: Callable[[ThreadIdlePeriod], Awaitable[None]],
    ) -> int:
        now = self._wall().timestamp()
        batch = self._periods.deadlines(now)
        skipped: Counter[str] = Counter()
        for period in batch:
            policy = self.policy(period)
            elapsed = self._elapsed(period)
            if policy is None or policy.trigger != "at_deadline":
                if self._periods.claim(period):
                    skipped["policy_changed"] += 1
                continue
            if (period.run_generation != self._generation and period.due_at <= self._started_at
                    or elapsed > policy.quiet_seconds + _DEADLINE_GRACE):
                if self._periods.claim(period):
                    skipped["deadline_missed"] += 1
                continue
            if elapsed < policy.quiet_seconds:
                self._periods.defer(period, until=now + policy.quiet_seconds - elapsed)
                continue
            if not await admit(period.session_id, period.thread_id, partial(self._periods.claim, period)):
                # 若前台已先获得该周期，条件更新不会耗掉它在首请求上的机会。
                if self._periods.claim(period):
                    skipped["thread_unavailable"] += 1
                continue
            try:
                await prepare(period)
            except Exception as error:  # noqa: BLE001 — 记录已经消耗；单个失败不能中断 Workspace 定时器。
                report_failure(error, detail="静默摘要候选准备失败", diagnostic_logger=logger,
                               extra={"session_id": period.session_id, "thread_id": period.thread_id})
        if skipped:
            logger.info("静默摘要到期跳过 count=%s", dict(skipped))
        return len(batch)
