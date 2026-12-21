"""真实模型派发链产生压缩观测；owner 单测独立证明纯数学边界。"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

import httpx
import pytest
from backyard_plugin_sdk.lifecycle import LifetimeScope

from app.agents.model_call_execution import ModelCallExecution
from app.core.job_context import get_current_model_plan_binding
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.runtime.compaction_observation import CompactionObservationWriter
from app.runtime.context_compaction import AgentSummarizationCompactor
from app.runtime.provider_model import (
    compaction_endpoint,
    provider_model_capacity,
)
from app.services.infrastructure.compaction_policy import (
    CompactionPolicyOwner,
    EndpointIdentity,
    ResolvedPolicySnapshot,
    TimingObservation,
)
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)
from app.services.orchestration.background_work.compaction import (
    CompactionTaskHandler,
)
from app.services.orchestration.background_work.registry import BackgroundTaskRegistry
from app.services.orchestration.execution_step.stream_bindings import CanonicalItemSink
from tests.harness.python.run_context import TestRunContext
from tests.integration.backend.sessions.rollout_context.test_compaction_preparation import (
    compaction_runtime_case as compaction_runtime_case,  # noqa: PLC0414
)
from tests.integration.backend.sessions.rollout_context.test_compaction_preparation import (
    generation_case as generation_case,  # noqa: PLC0414
)
from tests.integration.backend.sessions.rollout_context.test_compaction_preparation import (
    model_preparation_case as model_preparation_case,  # noqa: PLC0414
)
from tests.integration.backend.sessions.rollout_context.test_compaction_preparation import (
    production_context as production_context,  # noqa: PLC0414
)
from tests.integration.backend.sessions.rollout_context.test_compaction_preparation import (
    registry_db as registry_db,  # noqa: PLC0414
)
from tests.integration.backend.sessions.rollout_context.test_compaction_preparation import (
    summary_model as summary_model,  # noqa: PLC0414
)

pytestmark = [
    pytest.mark.parametrize("registry_db", ["protected"], indirect=True),
    pytest.mark.parametrize(
        "summary_model",
        [("basic-text", "chat_completions", "openai", "/chat/completions")],
        indirect=True,
    ),
]


@dataclass
class _ControlledClock:
    value: float = 100.0

    def monotonic(self) -> float:
        return self.value


@dataclass
class _LearningCase:
    execution: ModelCallExecution
    incoming: object
    model: object
    baseline_tokens: int
    enabled: list[bool]
    compactor: AgentSummarizationCompactor
    registry: BackgroundTaskRegistry
    connection: object
    controller: object
    session_id: str
    thread_id: str
    policy_owner: CompactionPolicyOwner
    model_plan: dict[str, object]
    foreground_endpoint: EndpointIdentity
    lifetime_scope: LifetimeScope
    sink: CanonicalItemSink
    workspace_root: Path
    closed: bool = False
    seed_sequence: int = 0

    @property
    def owner_key(self) -> MutationIntentOwner:
        return MutationIntentOwner(self.session_id, self.thread_id)

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        await self.lifetime_scope.close()
        await self.compactor.close()


@pytest.fixture
async def learning_case(
    model_preparation_case,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
):
    (
        execution,
        incoming,
        model,
        tokens,
        enabled,
        compactor,
        registry,
        connection,
        controller,
        session_id,
        thread_id,
    ) = model_preparation_case
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    policy_workspace = (
        context.workspace_root
        / context.run_root.name
        / f"node-{sha256(request.node.nodeid.encode()).hexdigest()[:12]}"
    )
    policy_workspace.mkdir(parents=True, exist_ok=True)
    model_plan = get_current_model_plan_binding()
    if not isinstance(model_plan, dict):
        raise TypeError("学习验收缺少可冻结模型方案")
    models = model_plan.get("models")
    if not isinstance(models, list) or not models or not isinstance(models[0], dict):
        raise TypeError("学习验收模型方案缺少摘要候选")
    foreground_provider = deepcopy(models[0])
    foreground_endpoint = compaction_endpoint(
        foreground_provider,
        invocation_purpose="agent",
    )
    if foreground_endpoint is None:
        raise RuntimeError("学习验收前台模型缺少可归因端点")
    model.invocation_purpose = "agent"
    model.compaction_endpoint = foreground_endpoint.model_dump(exclude_none=True)
    request_options = models[0].setdefault("request_options", {})
    if not isinstance(request_options, dict):
        raise TypeError("摘要候选 request_options 必须是对象")
    parameters = request_options.setdefault("parameters", {})
    if not isinstance(parameters, dict):
        raise TypeError("摘要候选 parameters 必须是对象")
    parameters["max_tokens"] = 16_384

    policy_owner = CompactionPolicyOwner(policy_workspace)
    assert compactor.policy_owner is None
    assert compactor._observation_writer is None
    compactor.policy_owner = policy_owner
    compactor._observation_writer = CompactionObservationWriter(policy_owner)
    monkeypatch.setattr(
        compactor._config,
        "get_compaction_apply_override",
        lambda: None,
        raising=False,
    )
    handler = registry._handlers[
        (CompactionTaskHandler.kind, CompactionTaskHandler.version)
    ]
    if not isinstance(handler, CompactionTaskHandler):
        raise TypeError("学习验收未取得真实压缩后台 handler")
    handler._generation_completed = compactor.settle_generation
    handler._summary_dispatch = compactor.observe_summary_dispatch
    handler._observe_output = compactor.observe_summary_output

    owner_key = MutationIntentOwner(session_id, thread_id)
    lifetime_scope = LifetimeScope("compaction-policy-learning")
    compactor.bind_observation(owner_key, lifetime_scope)

    def observe_committed(
        observed_session_id: str,
        observed_thread_id: str,
        items,
    ) -> None:
        assert (observed_session_id, observed_thread_id) == (
            session_id,
            thread_id,
        )
        if any(item.status == "completed" for item in items):
            compactor.observe_committed(owner_key)

    sink = CanonicalItemSink(
        execution._checkpointer,
        session_id=session_id,
        thread_id=thread_id,
        checkpoint_ns="",
        committed_item_observer=observe_committed,
    )
    case = _LearningCase(
        execution=execution,
        incoming=incoming,
        model=model,
        baseline_tokens=tokens,
        enabled=enabled,
        compactor=compactor,
        registry=registry,
        connection=connection,
        controller=controller,
        session_id=session_id,
        thread_id=thread_id,
        policy_owner=policy_owner,
        model_plan=model_plan,
        foreground_endpoint=foreground_endpoint,
        lifetime_scope=lifetime_scope,
        sink=sink,
        workspace_root=policy_workspace,
    )
    try:
        yield case
    finally:
        await case.close()


def _summary_provider(case: _LearningCase, index: int = 0) -> dict[str, object]:
    models = case.model_plan["models"]
    if not isinstance(models, list) or not isinstance(models[index], dict):
        raise TypeError("学习验收摘要候选结构非法")
    return models[index]


def _resolve_policy(
    case: _LearningCase,
    *,
    summarizer: EndpointIdentity | None = None,
    provider_index: int = 0,
) -> ResolvedPolicySnapshot:
    provider = _summary_provider(case, provider_index)
    summarizer = summarizer or compaction_endpoint(
        provider,
        invocation_purpose="compaction",
    )
    if summarizer is None:
        raise RuntimeError("学习验收摘要候选缺少可归因端点")
    hard_limit = provider_model_capacity(provider).output_reservation_tokens
    return case.policy_owner.resolve(
        foreground=case.foreground_endpoint,
        summarizer=summarizer,
        explicit_apply=None,
        output_hard_limit_tokens=hard_limit,
    )


async def _settle_observation_worker(case: _LearningCase) -> None:
    async with asyncio.timeout(10):
        while True:
            scope = case.compactor._preparation_scopes[case.owner_key]
            task = scope.stable.task
            if task is None or scope.stable.dirty and task.done():
                await asyncio.sleep(0)
                continue
            await task
            if not scope.stable.dirty:
                return


async def _wait_background_completed(case: _LearningCase, task_id: str) -> None:
    async with asyncio.timeout(10):
        while True:
            handle = case.registry.get_handle(case.session_id, task_id)
            if handle is None:
                raise RuntimeError("学习验收后台任务消失")
            if handle.status not in {"pending", "running"}:
                if handle.status != "completed":
                    raise RuntimeError(
                        f"学习验收后台任务未完成: status={handle.status}"
                    )
                return
            await asyncio.sleep(0.01)


async def _wait_diagnostics(
    case: _LearningCase,
    *,
    timing_retained: int,
    output_retained: int | None = None,
    adoption_retained: int | None = None,
) -> ResolvedPolicySnapshot:
    async with asyncio.timeout(10):
        while True:
            snapshot = _resolve_policy(case)
            diagnostics = case.policy_owner.diagnostics(snapshot)
            if (
                diagnostics.timing.retained_count >= timing_retained
                and (
                    output_retained is None
                    or diagnostics.outputs[0].retained_count >= output_retained
                )
                and (
                    adoption_retained is None
                    or diagnostics.adoption.retained_count >= adoption_retained
                )
            ):
                return snapshot
            await asyncio.sleep(0.01)


async def _commit_foreground_output(
    case: _LearningCase,
    response,
    *,
    identity: str,
    extra_text: str = "",
) -> None:
    output = response.result[0]
    admission = case.execution._request_preparation(
        case.incoming(f"{identity}-commit")
    ).admission
    next_sequence = case.connection.execute(
        "SELECT COALESCE(MAX(item_sequence), 0) + 1 FROM item_catalog"
    ).fetchone()[0]
    message = output.model_copy(
        update={
            "id": identity,
            "content": output.text + extra_text,
        }
    )
    items = LangChainMessageCodec().items_for_message(
        message,
        item_sequence=next_sequence,
        message_id=identity,
        turn_id=admission.turn_id,
        execution_id=admission.execution_id,
        timestamp=datetime.now(UTC).isoformat(),
    )
    await case.sink.append(items)
    await _settle_observation_worker(case)


@dataclass(frozen=True)
class _CycleResult:
    task_id: str
    timing_before: int
    output_before: int
    adoption_before: int
    policy: ResolvedPolicySnapshot


async def _drive_real_cycle(
    case: _LearningCase,
    monkeypatch: pytest.MonkeyPatch,
    *,
    identity: str,
    commit_growth: bool,
    active_until: float,
    ratio: float | None = None,
    block_at_apply: bool = False,
) -> _CycleResult:
    """只控制外部响应时刻；观测仍由真实准备、派发、提交和采用入口产生。"""
    before = _resolve_policy(case)
    diagnostics = case.policy_owner.diagnostics(before)
    timing_before = diagnostics.timing.retained_count
    output_before = diagnostics.outputs[0].retained_count
    adoption_before = diagnostics.adoption.retained_count
    ratio = ratio or min(
        before.policy.prepare_fraction + 0.01,
        before.policy.apply_fraction - 0.03,
    )
    case.enabled[0] = True
    case.model.profile = {
        **case.model.profile,
        "max_input_tokens": int(case.baseline_tokens / ratio),
    }
    clock = _ControlledClock()
    monkeypatch.setattr(
        "app.runtime.context_compaction.time",
        SimpleNamespace(monotonic=clock.monotonic),
    )
    case.controller.ensure_installed()
    transport = case.controller.transport
    original_request = transport.handle_async_request
    summary_entered = asyncio.Event()
    release_summary = asyncio.Event()
    requests: list[str] = []

    async def controlled_request(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if len(requests) == 1:
            summary_entered.set()
            await release_summary.wait()
            return await original_request(request)
        response = await original_request(request)
        clock.value = max(clock.value, active_until)
        return response

    monkeypatch.setattr(transport, "handle_async_request", controlled_request)
    try:
        with case.execution.graph_request_scope():
            await case.execution._aprepare(case.incoming(f"{identity}-prepare"))
        async with asyncio.timeout(10):
            await summary_entered.wait()
        handle, = case.registry.list_handles(case.session_id)
        clock.value = 100.01
        with case.execution.graph_request_scope():
            foreground = await case.execution.aexecute(
                case.incoming(f"{identity}-foreground")
            )
        if commit_growth:
            attempts = 4 if block_at_apply else 1
            for index in range(attempts):
                await _commit_foreground_output(
                    case,
                    foreground,
                    identity=f"{identity}-stable-output-{index}",
                    extra_text=(
                        "阻断前真实稳定增长。" * 200
                        if block_at_apply
                        else ""
                    ),
                )
                scope = case.compactor._preparation_scopes[case.owner_key]
                if (
                    not block_at_apply
                    or scope.stable.budget is not None
                    and scope.stable.budget.input_fraction is not None
                    and scope.stable.budget.input_fraction
                    >= before.policy.apply_fraction
                ):
                    break
        if block_at_apply:
            scope = case.compactor._preparation_scopes[case.owner_key]
            assert scope.stable.budget is not None
            assert scope.stable.budget.input_fraction is not None
            assert (
                scope.stable.budget.input_fraction
                >= before.policy.apply_fraction
            )
            clock.value = max(clock.value, 100.96)
            with case.execution.graph_request_scope() as adopted:
                blocked_request = asyncio.create_task(
                    case.execution.aexecute(case.incoming(f"{identity}-blocked"))
                )
                async with asyncio.timeout(10):
                    while scope.learning.blocked_at is None:
                        await asyncio.sleep(0)
                assert not blocked_request.done()
                clock.value = 101.0
                release_summary.set()
                async with asyncio.timeout(30):
                    await blocked_request
                assert adopted() is not None
        else:
            clock.value = 101.0
            release_summary.set()
            async with asyncio.timeout(30):
                await case.compactor.wait(handle)
        await _wait_background_completed(case, handle.task_id)
        learned = await _wait_diagnostics(
            case,
            timing_retained=min(timing_before + 1, 64),
            output_retained=output_before + 1,
        )
        if not block_at_apply:
            with case.execution.graph_request_scope() as adopted:
                await case.execution.aexecute(case.incoming(f"{identity}-adopt"))
                assert adopted() is not None
        learned = await _wait_diagnostics(
            case,
            timing_retained=min(timing_before + 1, 64),
            output_retained=output_before + 1,
            adoption_retained=adoption_before + 1,
        )
        assert len(requests) == 3
        assert [
            summary.task_id
            for summary in case.registry.list_summaries(
                case.session_id,
                include_history=True,
            )
        ] == [handle.task_id]
        return _CycleResult(
            task_id=handle.task_id,
            timing_before=timing_before,
            output_before=output_before,
            adoption_before=adoption_before,
            policy=learned,
        )
    finally:
        release_summary.set()


def _seed_owner_timing(
    case: _LearningCase,
    *,
    prefix: str,
    count: int,
    growth_fraction: float,
) -> None:
    """只准备 owner 数学历史；跨门槛的最后样本仍由真实产品链产生。"""
    for index in range(count):
        snapshot = _resolve_policy(case)
        observed_at = datetime.now(UTC) - timedelta(seconds=10) + timedelta(
            milliseconds=case.seed_sequence
        )
        case.seed_sequence += 1
        case.policy_owner.settle_timing(
            TimingObservation(
                settlement_id=f"{prefix}-{index}",
                basis=snapshot.timing,
                observed_at=observed_at,
                automatic_background=True,
                complete_applicable_result=True,
                foreground_dispatches=1,
                growth_tokens=round(100_000 * growth_fraction),
                effective_budget_tokens=100_000,
                idle_fraction=0.01,
                blocked=False,
                preparation_duration_ms=5,
                generation_duration_ms=20,
                foreground_blocked_ms=0,
            )
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("commit_growth", "active_until", "expected_eligible", "expected_exclusion"),
    [
        (True, 100.96, 1, None),
        (False, 100.96, 0, "no_growth"),
        (True, 100.20, 0, "manual_wait"),
    ],
    ids=["active-growth", "zero-growth", "external-wait"],
)
async def test_real_model_cycle_qualifies_only_active_growing_workload(
    learning_case: _LearningCase,
    monkeypatch: pytest.MonkeyPatch,
    commit_growth: bool,
    active_until: float,
    expected_eligible: int,
    expected_exclusion: str | None,
) -> None:
    result = await _drive_real_cycle(
        learning_case,
        monkeypatch,
        identity="qualification",
        commit_growth=commit_growth,
        active_until=active_until,
    )

    diagnostics = learning_case.policy_owner.diagnostics(result.policy)
    assert diagnostics.timing.retained_count == 1
    assert diagnostics.timing.eligible_count == expected_eligible
    assert diagnostics.outputs[0].retained_count == 1
    assert diagnostics.adoption.retained_count == 1
    assert dict(diagnostics.timing.exclusions) == (
        {} if expected_exclusion is None else {expected_exclusion: 1}
    )
    if expected_eligible:
        assert diagnostics.timing.p90_growth_fraction is not None
        assert diagnostics.timing.p90_growth_fraction > 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("direction", "expected_before", "expected_after", "qualified_before"),
    [
        ("earlier", 0.80, 0.78, 19),
        ("recover", 0.68, 0.70, 79),
    ],
)
async def test_real_cycle_crosses_bidirectional_learning_gate_and_survives_restart(
    learning_case: _LearningCase,
    monkeypatch: pytest.MonkeyPatch,
    direction: Literal["earlier", "recover"],
    expected_before: float,
    expected_after: float,
    qualified_before: int,
) -> None:
    if direction == "earlier":
        _seed_owner_timing(
            learning_case,
            prefix="earlier-history",
            count=19,
            growth_fraction=0.20,
        )
    else:
        _seed_owner_timing(
            learning_case,
            prefix="recover-early-history",
            count=20,
            growth_fraction=0.20,
        )
        _seed_owner_timing(
            learning_case,
            prefix="recover-spare-history",
            count=59,
            growth_fraction=0.04,
        )
    before = _resolve_policy(learning_case)
    assert before.policy.prepare_fraction == pytest.approx(expected_before)
    assert before.timing.qualified_sample_count == qualified_before

    result = await _drive_real_cycle(
        learning_case,
        monkeypatch,
        identity=f"bidirectional-{direction}",
        commit_growth=True,
        active_until=100.96,
    )

    assert result.policy.policy.prepare_fraction == pytest.approx(expected_after)
    assert result.policy.timing.qualified_sample_count == qualified_before + 1
    summary_endpoint = compaction_endpoint(
        _summary_provider(learning_case),
        invocation_purpose="compaction",
    )
    assert summary_endpoint is not None
    hard_limit = provider_model_capacity(
        _summary_provider(learning_case)
    ).output_reservation_tokens
    await learning_case.close()
    with CompactionPolicyOwner(learning_case.workspace_root) as reopened:
        restored = reopened.resolve(
            foreground=learning_case.foreground_endpoint,
            summarizer=summary_endpoint,
            explicit_apply=None,
            output_hard_limit_tokens=hard_limit,
        )
        restored_diagnostics = reopened.diagnostics(restored)
        assert restored.policy.prepare_fraction == pytest.approx(expected_after)
        assert restored.timing.qualified_sample_count == qualified_before + 1
        assert restored_diagnostics.timing.retained_count == min(
            qualified_before + 1,
            64,
        )
        assert restored_diagnostics.outputs[0].retained_count == 1
        assert restored_diagnostics.adoption.retained_count == 1


@pytest.mark.asyncio
async def test_real_blocked_cycle_is_a_lower_bound_and_cannot_raise_prepare(
    learning_case: _LearningCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_owner_timing(
        learning_case,
        prefix="blocked-lower-bound-history",
        count=19,
        growth_fraction=0.04,
    )
    before = _resolve_policy(learning_case)
    assert before.policy.prepare_fraction == pytest.approx(0.80)
    assert before.timing.qualified_sample_count == 19

    result = await _drive_real_cycle(
        learning_case,
        monkeypatch,
        identity="blocked-lower-bound",
        commit_growth=True,
        active_until=100.94,
        ratio=before.policy.apply_fraction - 0.03,
        block_at_apply=True,
    )

    diagnostics = learning_case.policy_owner.diagnostics(result.policy)
    assert result.policy.timing.qualified_sample_count == 20
    assert result.policy.policy.prepare_fraction == pytest.approx(0.80)
    assert diagnostics.timing.retained_count == 20
    assert diagnostics.timing.eligible_count == 20
    assert diagnostics.timing.blocked_count == 1
    assert diagnostics.timing.foreground_blocked_ms > 0
    assert diagnostics.outputs[0].retained_count == 1
    assert diagnostics.adoption.retained_count == 1


@pytest.mark.asyncio
async def test_real_fallback_isolates_same_model_name_by_actual_endpoint_and_restart(
    learning_case: _LearningCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    models = learning_case.model_plan["models"]
    if not isinstance(models, list) or not models or not isinstance(models[0], dict):
        raise TypeError("fallback 学习验收缺少首选摘要配置")
    primary_provider = models[0]
    fallback_provider = deepcopy(primary_provider)
    fallback_provider["provider_id"] = "summary-fallback"
    fallback_provider["endpoint"] = "https://summary-fallback.example.test/v1"
    models.append(fallback_provider)
    assert primary_provider["model_id"] == fallback_provider["model_id"]

    primary_endpoint = compaction_endpoint(
        primary_provider,
        invocation_purpose="compaction",
    )
    fallback_endpoint = compaction_endpoint(
        fallback_provider,
        invocation_purpose="compaction",
    )
    assert primary_endpoint is not None
    assert fallback_endpoint is not None
    assert primary_endpoint.model_id == fallback_endpoint.model_id
    assert primary_endpoint.stable_key != fallback_endpoint.stable_key
    primary_policy = _resolve_policy(
        learning_case,
        summarizer=primary_endpoint,
        provider_index=0,
    )
    fallback_policy = _resolve_policy(
        learning_case,
        summarizer=fallback_endpoint,
        provider_index=1,
    )

    learning_case.enabled[0] = True
    learning_case.model.profile = {
        **learning_case.model.profile,
        "max_input_tokens": int(
            learning_case.baseline_tokens
            / (primary_policy.policy.prepare_fraction + 0.01)
        ),
    }
    clock = _ControlledClock()
    monkeypatch.setattr(
        "app.runtime.context_compaction.time",
        SimpleNamespace(monotonic=clock.monotonic),
    )
    learning_case.controller.ensure_installed()
    transport = learning_case.controller.transport
    original_request = transport.handle_async_request
    fallback_entered = asyncio.Event()
    release_fallback = asyncio.Event()
    request_urls: list[str] = []
    primary_failed = False
    primary_base = str(primary_provider["endpoint"]).rstrip("/")
    fallback_base = str(fallback_provider["endpoint"]).rstrip("/")

    async def fail_primary_then_hold_fallback(
        request: httpx.Request,
    ) -> httpx.Response:
        nonlocal primary_failed
        request_url = str(request.url)
        request_urls.append(request_url)
        if not primary_failed:
            primary_failed = True
            assert request_url.startswith(primary_base)
            return httpx.Response(
                401,
                json={
                    "error": {
                        "message": "首选摘要 Provider 拒绝测试凭据",
                        "type": "authentication_error",
                    }
                },
                request=request,
            )
        replay_request = request
        if request_url.startswith(fallback_base):
            fallback_entered.set()
            await release_fallback.wait()
            replay_request = httpx.Request(
                request.method,
                request_url.replace(fallback_base, primary_base, 1),
                headers={
                    key: value
                    for key, value in request.headers.items()
                    if key.casefold() != "host"
                },
                content=request.content,
                extensions=request.extensions,
            )
        response = await original_request(replay_request)
        clock.value = max(clock.value, 100.96)
        return response

    monkeypatch.setattr(
        transport,
        "handle_async_request",
        fail_primary_then_hold_fallback,
    )
    try:
        with learning_case.execution.graph_request_scope():
            await learning_case.execution._aprepare(
                learning_case.incoming("same-name-fallback-prepare")
            )
        async with asyncio.timeout(10):
            await fallback_entered.wait()
        handle, = learning_case.registry.list_handles(learning_case.session_id)
        clock.value = 100.01
        with learning_case.execution.graph_request_scope():
            foreground = await learning_case.execution.aexecute(
                learning_case.incoming("same-name-fallback-foreground")
            )
        await _commit_foreground_output(
            learning_case,
            foreground,
            identity="same-name-fallback-growth",
        )
        clock.value = 101.0
        release_fallback.set()
        async with asyncio.timeout(30):
            await learning_case.compactor.wait(handle)
        await _wait_background_completed(learning_case, handle.task_id)

        async with asyncio.timeout(10):
            while True:
                primary_policy = _resolve_policy(
                    learning_case,
                    summarizer=primary_endpoint,
                    provider_index=0,
                )
                fallback_policy = _resolve_policy(
                    learning_case,
                    summarizer=fallback_endpoint,
                    provider_index=1,
                )
                primary_diagnostics = learning_case.policy_owner.diagnostics(
                    primary_policy
                )
                fallback_diagnostics = learning_case.policy_owner.diagnostics(
                    fallback_policy
                )
                if (
                    primary_diagnostics.timing.retained_count >= 1
                    and fallback_diagnostics.outputs[0].retained_count >= 1
                ):
                    break
                await asyncio.sleep(0.01)

        with learning_case.execution.graph_request_scope() as adopted:
            await learning_case.execution.aexecute(
                learning_case.incoming("same-name-fallback-adopt")
            )
            assert adopted() is not None

        primary_diagnostics = learning_case.policy_owner.diagnostics(
            primary_policy
        )
        fallback_diagnostics = learning_case.policy_owner.diagnostics(
            fallback_policy
        )
        assert primary_diagnostics.timing.retained_count == 1
        assert primary_diagnostics.timing.eligible_count == 0
        assert dict(primary_diagnostics.timing.exclusions) == {
            "endpoint_unattributed": 1
        }
        assert primary_diagnostics.outputs[0].retained_count == 0
        assert fallback_diagnostics.timing.retained_count == 0
        assert fallback_diagnostics.outputs[0].retained_count == 1
        assert fallback_diagnostics.outputs[0].comparable_count == 1
        assert primary_diagnostics.adoption.retained_count == 0
        assert fallback_diagnostics.adoption.retained_count == 0
        assert len(request_urls) == 4
    finally:
        release_fallback.set()

    primary_hard_limit = provider_model_capacity(
        primary_provider
    ).output_reservation_tokens
    fallback_hard_limit = provider_model_capacity(
        fallback_provider
    ).output_reservation_tokens
    await learning_case.close()
    with CompactionPolicyOwner(learning_case.workspace_root) as reopened:
        restored_primary = reopened.resolve(
            foreground=learning_case.foreground_endpoint,
            summarizer=primary_endpoint,
            explicit_apply=None,
            output_hard_limit_tokens=primary_hard_limit,
        )
        restored_fallback = reopened.resolve(
            foreground=learning_case.foreground_endpoint,
            summarizer=fallback_endpoint,
            explicit_apply=None,
            output_hard_limit_tokens=fallback_hard_limit,
        )
        restored_primary_diagnostics = reopened.diagnostics(restored_primary)
        restored_fallback_diagnostics = reopened.diagnostics(restored_fallback)
        assert restored_primary_diagnostics.timing.retained_count == 1
        assert dict(restored_primary_diagnostics.timing.exclusions) == {
            "endpoint_unattributed": 1
        }
        assert restored_primary_diagnostics.outputs[0].retained_count == 0
        assert restored_fallback_diagnostics.timing.retained_count == 0
        assert restored_fallback_diagnostics.outputs[0].retained_count == 1
        assert restored_primary_diagnostics.adoption.retained_count == 0
        assert restored_fallback_diagnostics.adoption.retained_count == 0


@pytest.mark.asyncio
async def test_disabling_automatic_compaction_stops_new_learning_but_keeps_manual_use(
    learning_case: _LearningCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = _resolve_policy(learning_case)
    learning_case.enabled[0] = True
    learning_case.model.profile = {
        **learning_case.model.profile,
        "max_input_tokens": int(
            learning_case.baseline_tokens
            / (snapshot.policy.prepare_fraction + 0.01)
        ),
    }
    clock = _ControlledClock()
    monkeypatch.setattr(
        "app.runtime.context_compaction.time",
        SimpleNamespace(monotonic=clock.monotonic),
    )
    learning_case.controller.ensure_installed()
    transport = learning_case.controller.transport
    original_request = transport.handle_async_request
    summary_entered = asyncio.Event()
    release_summary = asyncio.Event()
    requests = 0

    async def hold_first_summary(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        if requests == 1:
            summary_entered.set()
            await release_summary.wait()
        response = await original_request(request)
        clock.value = max(clock.value, 100.96)
        return response

    monkeypatch.setattr(transport, "handle_async_request", hold_first_summary)
    try:
        with learning_case.execution.graph_request_scope():
            await learning_case.execution._aprepare(
                learning_case.incoming("disable-learning-prepare")
            )
        async with asyncio.timeout(10):
            await summary_entered.wait()
        handle, = learning_case.registry.list_handles(learning_case.session_id)
        clock.value = 100.01
        with learning_case.execution.graph_request_scope():
            foreground = await learning_case.execution.aexecute(
                learning_case.incoming("disable-learning-foreground")
            )
        await _commit_foreground_output(
            learning_case,
            foreground,
            identity="disable-learning-growth",
        )

        learning_case.enabled[0] = False
        clock.value = 101.0
        release_summary.set()
        async with asyncio.timeout(30):
            frozen, _result = await learning_case.compactor.wait(handle)
        await _wait_background_completed(learning_case, handle.task_id)
        ready = learning_case.compactor.ready(learning_case.owner_key)
        assert ready is not None
        assert ready.frozen == frozen
        assert not ready.apply_on_next_request

        with learning_case.execution.graph_request_scope() as automatic_adopted:
            await learning_case.execution.aexecute(
                learning_case.incoming("disable-learning-no-auto-adopt")
            )
            assert automatic_adopted() is None
        assert learning_case.compactor.ready(learning_case.owner_key) is not None

        await learning_case.compactor.request_application(handle)
        with learning_case.execution.graph_request_scope() as manual_adopted:
            await learning_case.execution.aexecute(
                learning_case.incoming("disable-learning-manual-adopt")
            )
            assert manual_adopted() is not None

        diagnostics = learning_case.policy_owner.diagnostics(snapshot)
        assert diagnostics.timing.retained_count == 0
        assert diagnostics.outputs[0].retained_count == 0
        assert diagnostics.adoption.retained_count == 0
        assert learning_case.compactor.ready(learning_case.owner_key) is None
        assert requests == 4
    finally:
        release_summary.set()
