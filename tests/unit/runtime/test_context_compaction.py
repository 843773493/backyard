"""原压缩运行端口的受理、合并与等待取消，不构造模型或父 Graph。"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.domain.background_work import BackgroundTaskHandle
from app.domain.context_compaction import (
    CompactionPolicy,
    ContextBudget,
    InputTokenEstimate,
    ModelCapacity,
)
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.compaction import (
    FrozenCompactionRange,
    idle_compaction_candidate_id,
)
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.identity.refs import ContextRef
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.selection import ContextSelectionEntry
from app.runtime.context_compaction import AgentSummarizationCompactor
from app.runtime.provider_model import compaction_endpoint
from app.services.infrastructure.compaction_policy import (
    CompactionPolicyOwner,
    EndpointIdentity,
    OutputObservation,
    ResolvedPolicySnapshot,
)
from app.services.orchestration.background_work.compaction import CompactionTaskHandler
from tests.harness.python.run_context import TestRunContext


@pytest.fixture
def compaction_runtime_case():
    owner = MutationIntentOwner("session-runtime", "thread-runtime")
    candidates = SimpleNamespace(freeze=Mock(side_effect=AssertionError("未受理任务不得冻结候选")),
                                 reusable_prefix=Mock(return_value=None), existing_proposal=Mock(return_value=None))
    registry = SimpleNamespace(recover_derived_thread=AsyncMock(), active_derived_handles=Mock(return_value=[]),
        spawn_derived=AsyncMock(return_value=None), promote_derived=AsyncMock(), cancel=AsyncMock())
    compactor = AgentSummarizationCompactor(config_service=SimpleNamespace(get_compaction_policy=Mock(return_value=CompactionPolicy())),
        registry=registry, sessions=None,
        saver=SimpleNamespace(_storage=SimpleNamespace(compactions=candidates)))
    return owner, compactor, registry, candidates


async def test_no_historical_input_creates_no_task_or_candidate(compaction_runtime_case):
    owner, compactor, registry, candidates = compaction_runtime_case
    assert await compactor.request(owner, agent_id="coder", item_ids=(), model_plan={}) is None
    registry.spawn_derived.assert_not_awaited()
    candidates.freeze.assert_not_called()


def test_compaction_notice_requires_manual_failure_and_current_attempt(compaction_runtime_case):
    owner, compactor, registry, candidates = compaction_runtime_case
    handle = SimpleNamespace(thread_id=owner.thread_id, task_name=CompactionTaskHandler.kind,
                             status="failed", fencing_token=2)
    registry.get_handle = Mock(return_value=handle)
    candidates.is_manual_task = Mock(return_value=True)
    assert compactor.notice_is_failed(owner.session_id, owner.thread_id, "task:2")
    candidates.is_manual_task.assert_called_once_with(owner.session_id, owner.thread_id, "task")
    assert not compactor.notice_is_failed(owner.session_id, "another-thread", "task:2")
    handle.fencing_token = 3
    handle.status = "running"
    assert not compactor.notice_is_failed(owner.session_id, owner.thread_id, "task:2")
    assert not compactor.notice_is_failed(owner.session_id, owner.thread_id, "task:3")
    handle.status = "failed"
    assert not compactor.notice_is_failed(owner.session_id, owner.thread_id, "task:2")
    assert compactor.notice_is_failed(owner.session_id, owner.thread_id, "task:3")
    candidates.is_manual_task.return_value = False
    assert not compactor.notice_is_failed(owner.session_id, owner.thread_id, "task:3")


async def test_capacity_rejection_remains_explicit_and_never_freezes_candidate(compaction_runtime_case):
    owner, compactor, registry, candidates = compaction_runtime_case
    with pytest.raises(RuntimeError, match="compaction-capacity-exhausted"):
        await compactor.request(owner, agent_id="coder", item_ids=("historical-item",), model_plan={"models": [{"model": "first"}]})
    registry.spawn_derived.assert_awaited_once()
    candidates.freeze.assert_not_called()


async def test_request_uses_ordered_frozen_candidates_for_reuse(compaction_runtime_case):
    owner, compactor, registry, candidates = compaction_runtime_case
    models = [{"provider_id": "primary", "model_id": "model"}, {"provider_id": "backup", "model_id": "model"}]
    with pytest.raises(RuntimeError, match="compaction-capacity-exhausted"):
        await compactor.request(owner, agent_id="coder", model_plan={"models": models},
                                item_ids=("historical-item",), manual=True)

    candidates.existing_proposal.assert_called_once()
    assert candidates.existing_proposal.call_args.kwargs["model_config_hash"] == sha256_jcs(models)
    assert candidates.existing_proposal.call_args.kwargs["target_constraint_hash"] is None
    registry.spawn_derived.assert_awaited_once()
    candidates.freeze.assert_not_called()


@pytest.mark.parametrize("retained_tokens", [40, 60])
async def test_foreground_compaction_refines_target_when_retained_input_grows(
    compaction_runtime_case, monkeypatch, retained_tokens,
):
    owner, compactor, registry, candidates = compaction_runtime_case
    target = {"capacity": {"max_input_tokens": 100}, "policy": {"target_fraction": 0.55}}
    original_hash = sha256_jcs(target)
    models = [{"model": "summary"}]
    predecessor = SimpleNamespace(task_id="first", model_config_hash=sha256_jcs(models),
                                  target_constraint_hash=original_hash, predecessor=None,
                                  refs=(SimpleNamespace(ref_id="history"),))
    original = SimpleNamespace(descriptor=object())
    registry.get_handle = Mock(return_value=original)
    candidates.read = Mock(return_value=predecessor)
    candidates.read_task_input = Mock(return_value=SimpleNamespace(target_constraint={"retained_input_tokens": 40}))
    monkeypatch.setattr(CompactionTaskHandler, "descriptor_input", lambda _: (object(), "", datetime.now(UTC)))
    request = compactor.request(owner, agent_id="coder", item_ids=("history",), model_plan={"models": models},
                                foreground=True, predecessor_candidate_id="first-candidate",
                                target_constraint={**target, "retained_input_tokens": retained_tokens})
    if retained_tokens == 40:
        assert await request is original
        registry.spawn_derived.assert_not_awaited()
    else:
        with pytest.raises(RuntimeError, match="compaction-capacity-exhausted"):
            await request
        registry.spawn_derived.assert_awaited_once()
        assert candidates.existing_proposal.call_args.kwargs["target_constraint_hash"] != original_hash


@pytest.mark.parametrize("foreground", [False, True])
async def test_active_request_reuses_original_task_and_only_foreground_promotes(compaction_runtime_case, foreground):
    owner, compactor, registry, candidates = compaction_runtime_case
    active = SimpleNamespace(task_id="existing", session_id=owner.session_id, thread_id=owner.thread_id,
        descriptor=SimpleNamespace(kind=CompactionTaskHandler.kind), status="running")
    registry.active_derived_handles.return_value = [active]
    registry.promote_derived.return_value = active
    assert await compactor.request(owner, agent_id="coder", model_plan={}, foreground=foreground) is active
    registry.active_derived_handles.assert_called_once_with(owner.session_id, owner.thread_id)
    registry.spawn_derived.assert_not_awaited()
    candidates.freeze.assert_not_called()
    if foreground:
        registry.promote_derived.assert_awaited_once_with(owner.session_id, active.task_id)
    else:
        registry.promote_derived.assert_not_awaited()


@pytest.mark.parametrize("foreground,manual", [(True, False), (False, True), (False, False)])
@pytest.mark.parametrize("full", [False, True])
async def test_ordinary_summary_resolves_idle_winner_after_first_lookup(compaction_runtime_case, foreground, manual, full):
    owner, compactor, registry, candidates = compaction_runtime_case
    idle = SimpleNamespace(task_id=idle_compaction_candidate_id("prior-turn"),
                           descriptor=SimpleNamespace(kind=CompactionTaskHandler.kind))
    accepted = SimpleNamespace(task_id="ordinary-summary")

    async def spawn(*, descriptor, **_kwargs):
        if registry.spawn_derived.await_count == 1:
            registry.active_derived_handles.return_value = [idle]
            if full:
                return None
            async with descriptor(None):
                pytest.fail("静默任务赢得准入后，不应冻结普通候选")
        return accepted

    registry.spawn_derived.side_effect = spawn
    registry.cancel.side_effect = lambda *_: setattr(registry.active_derived_handles, "return_value", [])
    compactor.request_application = AsyncMock(return_value=accepted)
    handle = await compactor.request(owner, agent_id="coder", item_ids=("history",), model_plan={"models": []},
                                     foreground=foreground, manual=manual)
    if foreground or manual:
        assert handle is accepted
        registry.cancel.assert_awaited_once_with(owner.session_id, idle.task_id)
        assert registry.spawn_derived.await_count == 2
    else:
        assert handle is None
        registry.cancel.assert_not_awaited()
        registry.spawn_derived.assert_awaited_once()
    if manual:
        compactor.request_application.assert_awaited_once_with(accepted)
    else:
        compactor.request_application.assert_not_awaited()
    candidates.freeze.assert_not_called()


@pytest.mark.parametrize("has_predecessor", [False, True])
async def test_cancelled_wait_cancels_only_its_original_task(compaction_runtime_case, monkeypatch, has_predecessor):
    owner, compactor, registry, candidates = compaction_runtime_case
    active = SimpleNamespace(task_id="waited", session_id=owner.session_id, thread_id=owner.thread_id,
                             descriptor=object(), status="running",
                             metadata={"deadline": (datetime.now(UTC) + timedelta(seconds=10)).isoformat()})
    registry.promote_derived.return_value = active
    registry.get_handle = Mock(return_value=active)
    monkeypatch.setattr(CompactionTaskHandler, "descriptor_input", lambda _: (object(), "", datetime.now(UTC) + timedelta(seconds=10)))
    candidates.read_task_input = Mock(return_value=SimpleNamespace(frozen=SimpleNamespace(
        candidate_id="candidate", predecessor=object() if has_predecessor else None,
    )))
    entered = Event()

    def pending_result(*_args, **_kwargs):
        entered.set()

    candidates.read_result = pending_result
    task = asyncio.create_task(compactor.wait(active))
    assert await asyncio.to_thread(entered.wait, 5)
    assert compactor._progress(owner).status == ("recompressing" if has_predecessor else "compressing")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    registry.cancel.assert_awaited_once_with(owner.session_id, "waited")


@pytest.mark.parametrize("protocol", ["chat", "responses"])
async def test_observation_batching_changes_only_approximation_rounding(compaction_runtime_case, monkeypatch, protocol):
    from backyard_plugin_sdk.lifecycle import LifetimeScope
    from langchain_core.messages import AIMessage

    from app.agents.providers.wire_finalize import ChatWireProfile, ResponsesWireProfile
    from app.domain.context_compaction import (
        CompactionPolicy,
        ContextBudget,
        InputTokenEstimate,
        ModelCapacity,
    )
    from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
        LangChainMessageCodec,
    )

    owner, compactor, _registry, candidates = compaction_runtime_case
    policy = CompactionPolicy()
    monkeypatch.setattr(compactor, "policy", lambda: (policy, True))

    @asynccontextmanager
    async def admission(_session):
        yield

    compactor._sessions = SimpleNamespace(session_read_admission=admission)
    profile_cls = ChatWireProfile if protocol == "chat" else ResponsesWireProfile
    profile = profile_cls(provider_id="test", model="test", custom_llm_provider="openai")
    records = tuple(LangChainMessageCodec().items_for_message(
        AIMessage(content=f"稳定正文{index}:" + "abc " * 61, id=f"reply-{index}"),
        item_sequence=index + 1, message_id=f"reply-{index}", turn_id="turn", execution_id="execution",
        timestamp="2026-11-24T00:00:00Z",
    )[0] for index in range(12))
    budgets = []
    for grouped in (True, False):
        available = []

        def increment(_session, _thread, *, after_sequence, available=available):
            page = tuple(item for item in available if item.item_sequence > after_sequence)
            return (page[-1].item_sequence if page else after_sequence), page, False

        candidates.observation_increment = increment
        scope = LifetimeScope("batch-observation")
        compactor.bind_observation(owner, scope)
        compactor.effective_policy(owner, "generation", policy)
        compactor.seed_observation(owner, ContextBudget(capacity=ModelCapacity(max_input_tokens=100000),
            estimate=InputTokenEstimate(known_tokens=100, source="test-complete-wire")), 0, "generation",
            agent_id="default", model_plan={}, wire_profile=profile)
        try:
            for batch in (records,) if grouped else ((item,) for item in records):
                previous = compactor._preparation_scopes[owner].stable.task
                available.extend(batch)
                compactor.observe_committed(owner)
                async with asyncio.timeout(5):
                    while compactor._preparation_scopes[owner].stable.task is previous:
                        await asyncio.sleep(0)
                    await compactor._preparation_scopes[owner].stable.task
            budgets.append(compactor._preparation_scopes[owner].stable.budget.estimate.known_tokens)
        finally:
            await scope.close()
    # 每次字符近似取整最多差一个token；不得重复累计每次请求的固定外框开销。
    assert abs(budgets[0] - budgets[1]) <= len(records)


async def test_observation_notifications_coalesce_into_running_worker(
    compaction_runtime_case,
    monkeypatch,
):
    from backyard_plugin_sdk.lifecycle import LifetimeScope
    from langchain_core.messages import AIMessage

    from app.agents.providers.wire_finalize import ChatWireProfile
    from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
        LangChainMessageCodec,
    )

    owner, compactor, _registry, candidates = compaction_runtime_case
    policy = CompactionPolicy()
    monkeypatch.setattr(compactor, "policy", lambda: (policy, True))
    monkeypatch.setattr(compactor, "request", AsyncMock())

    @asynccontextmanager
    async def admission(_session):
        yield

    compactor._sessions = SimpleNamespace(session_read_admission=admission)
    records = tuple(
        LangChainMessageCodec().items_for_message(
            AIMessage(content=f"连续稳定正文-{index}", id=f"reply-{index}"),
            item_sequence=index + 1,
            message_id=f"reply-{index}",
            turn_id="turn",
            execution_id="execution",
            timestamp="2026-11-24T00:00:00Z",
        )[0]
        for index in range(2)
    )
    entered, release = Event(), Event()
    calls = []

    def increment(_session, _thread, *, after_sequence):
        calls.append(after_sequence)
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
        page = tuple(item for item in records if item.item_sequence > after_sequence)
        return (page[-1].item_sequence if page else after_sequence), page, False

    candidates.observation_increment = increment
    lifetime = LifetimeScope("coalesced-observation")
    compactor.bind_observation(owner, lifetime)
    compactor.effective_policy(owner, "generation", policy)
    baseline = ContextBudget(
        capacity=ModelCapacity(max_input_tokens=100_000),
        estimate=InputTokenEstimate(
            known_tokens=100,
            source="test-complete-wire",
        ),
    )
    compactor.seed_observation(
        owner,
        baseline,
        0,
        "generation",
        agent_id="default",
        model_plan={},
        wire_profile=ChatWireProfile(
            provider_id="test",
            model="test",
            custom_llm_provider="openai",
        ),
    )
    try:
        compactor.observe_committed(owner)
        assert await asyncio.to_thread(entered.wait, 5)
        worker = compactor._preparation_scopes[owner].stable.task
        assert worker is not None and not worker.done()

        for _ in range(100):
            compactor.observe_committed(owner)
        await asyncio.sleep(0)
        assert compactor._preparation_scopes[owner].stable.task is worker

        release.set()
        await worker
        stable = compactor._preparation_scopes[owner].stable
        assert stable.task is worker
        assert stable.observed_sequence == 2
        assert not stable.dirty
        assert calls == [0, 2]
        compactor.request.assert_not_awaited()
    finally:
        release.set()
        await lifetime.close()


@pytest.mark.parametrize("transition", ["generation", "close"])
async def test_observation_worker_cannot_write_after_scope_transition(compaction_runtime_case, monkeypatch, transition):
    from backyard_plugin_sdk.lifecycle import LifetimeScope
    from langchain_core.messages import AIMessage

    from app.agents.providers.wire_finalize import ChatWireProfile
    from app.domain.context_compaction import (
        CompactionPolicy,
        ContextBudget,
        InputTokenEstimate,
        ModelCapacity,
    )
    from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
        LangChainMessageCodec,
    )

    owner, compactor, _registry, candidates = compaction_runtime_case
    policy = CompactionPolicy()
    monkeypatch.setattr(compactor, "policy", lambda: (policy, True))
    monkeypatch.setattr(compactor, "request", AsyncMock())

    @asynccontextmanager
    async def admission(_session):
        yield

    compactor._sessions = SimpleNamespace(session_read_admission=admission)
    scope = LifetimeScope("generation-observation")
    compactor.bind_observation(owner, scope)
    compactor.effective_policy(owner, "old", policy)
    baseline = ContextBudget(capacity=ModelCapacity(max_input_tokens=200),
                             estimate=InputTokenEstimate(known_tokens=10, source="test-complete-wire"))
    profile = ChatWireProfile(provider_id="test", model="test", custom_llm_provider="openai")
    compactor.seed_observation(owner, baseline, 0, "old", agent_id="default", model_plan={}, wire_profile=profile)
    items = LangChainMessageCodec().items_for_message(AIMessage(content="超出准备阈值的稳定回复。" * 100, id="reply"),
        item_sequence=1, message_id="reply", turn_id="turn", execution_id="execution", timestamp="2026-11-24T00:00:00Z")
    entered, release = Event(), Event()

    def increment(_session, _thread, *, after_sequence):
        entered.set()
        assert release.wait(5)
        return (1, items, False) if after_sequence == 0 else (after_sequence, (), False)

    candidates.observation_increment = increment
    compactor.observe_committed(owner)
    close_task = None
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task = compactor._preparation_scopes[owner].stable.task
        if transition == "generation":
            compactor.effective_policy(owner, "new", policy)
            compactor.seed_observation(owner, baseline, 0, "new", agent_id="default", model_plan={}, wire_profile=profile)
        else:
            close_task = asyncio.create_task(scope.close())
            await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(task, return_exceptions=True)
        assert results == [None] or transition == "close" and isinstance(results[0], asyncio.CancelledError)
        compactor.request.assert_not_awaited()
        if transition == "generation":
            assert compactor._preparation_scopes[owner].stable.budget is baseline
        else:
            await close_task
            assert owner not in compactor._preparation_scopes
    finally:
        release.set()
        await scope.close()
        if close_task is not None:
            await close_task


def _endpoint(name: str) -> EndpointIdentity:
    return EndpointIdentity.from_api_base(
        provider_id=name,
        model_id="model",
        protocol="responses",
        api_base=f"https://{name}.example.test/v1",
        capability_generation="profile-v1",
        prompt_contract_version="context-compaction-v1",
    )


def _frozen_candidate(owner: MutationIntentOwner, task_id: str) -> FrozenCompactionRange:
    ref = ContextRef(
        "canonical_item",
        "history-item",
        semantic_kind="user_input",
        payload_kind="text",
        status="completed",
        session_id=owner.session_id,
        thread_id=owner.thread_id,
        item_sequence=1,
        content_length=7,
    )
    return FrozenCompactionRange(
        task_id,
        task_id,
        owner.session_id,
        owner.thread_id,
        "",
        "view-1",
        "branch-1",
        sha256_jcs([{"model": "summary"}]),
        (ref,),
    )


def _adopted_snapshot(owner: MutationIntentOwner, candidate_id: str) -> ContextAssemblySnapshot:
    summary_ref = ContextRef(
        "canonical_item",
        f"item-summary-{candidate_id}",
        semantic_kind="compaction_summary",
        payload_kind="summary",
        status="completed",
        session_id=owner.session_id,
        thread_id=owner.thread_id,
        item_sequence=2,
        content_length=7,
    )
    return ContextAssemblySnapshot(
        assembly_id="assembly-adopted",
        session_id=owner.session_id,
        thread_id=owner.thread_id,
        turn_id="turn-1",
        execution_id="execution-1",
        plan_id="plan-1",
        plan_hash=sha256_jcs("plan"),
        request_hash=sha256_jcs("request"),
        history_view_revision=1,
        source_overlay_epoch=1,
        refs=(summary_ref,),
        selection=(ContextSelectionEntry(
            "assembly-adopted", 0, summary_ref, "canonical_history", content_length=summary_ref.content_length,
        ),),
        contributions=(),
        tool_snapshot=(),
        compiler_version="compiler-v1",
        provider_version="provider-v1",
        sealed=True,
    )


@pytest.fixture
def observed_compactor(request):
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    workspace = (
        context.workspace_root
        / context.run_root.name
        / sha256_jcs(request.node.nodeid).rsplit(":", 1)[1][:16]
    )
    workspace.mkdir(parents=True, exist_ok=False)
    policy_owner = CompactionPolicyOwner(workspace)
    policy = CompactionPolicy()
    candidates = SimpleNamespace(applicability=Mock(return_value=None))
    config = SimpleNamespace(
        get_compaction_policy=Mock(return_value=policy),
        is_automatic_compaction_enabled=Mock(return_value=True),
        get_snapshot=Mock(return_value=object()),
        use_snapshot=lambda _snapshot: nullcontext(),
        get_compaction_apply_override=Mock(return_value=None),
    )
    compactor = AgentSummarizationCompactor(
        config_service=config,
        registry=None,
        sessions=None,
        saver=SimpleNamespace(_storage=SimpleNamespace(compactions=candidates)),
        policy_owner=policy_owner,
    )
    compactor._observation_writer = SimpleNamespace(submit=Mock())
    yield compactor, policy_owner, candidates
    policy_owner.close()


def test_actual_dispatch_fallback_excludes_timing_cycle(observed_compactor):
    compactor, policy_owner, candidates = observed_compactor
    owner = MutationIntentOwner("session-runtime", "thread-runtime")
    foreground, planned, fallback = _endpoint("foreground"), _endpoint("summary-a"), _endpoint("summary-b")
    snapshot = policy_owner.resolve(foreground=foreground, summarizer=planned,
        explicit_apply=None, output_hard_limit_tokens=32_768)
    compactor.effective_policy(owner, "generation", snapshot.policy,
        snapshot=snapshot, foreground=foreground, summarizer=planned)
    compactor._preparation_scopes[owner].stable.budget = ContextBudget(
        capacity=ModelCapacity(max_input_tokens=100_000),
        estimate=InputTokenEstimate(known_tokens=80_000, source="test"),
    )
    policies = {planned.stable_key: snapshot}
    compactor.note_background(owner, "task-fallback", output_policies=policies)
    handle = SimpleNamespace(session_id=owner.session_id, thread_id=owner.thread_id,
        task_id="task-fallback", descriptor=SimpleNamespace(payload={}))
    compactor.observe_summary_dispatch(handle, fallback)
    monkey = pytest.MonkeyPatch()
    monkey.setattr(CompactionTaskHandler, "descriptor_input", lambda _value: (object(), "", datetime.now(UTC)))
    try:
        compactor.settle_generation(handle)
    finally:
        monkey.undo()
    observation = compactor._observation_writer.submit.call_args.args[0]
    assert observation.exclusion_reason == "endpoint_unattributed"
    assert not observation.eligible
    candidates.applicability.assert_called_once()


def test_status_distinguishes_configured_effective_and_frozen_task_policy(
    observed_compactor,
):
    compactor, policy_owner, candidates = observed_compactor
    owner = MutationIntentOwner("session-status", "thread-status")
    foreground, summarizer = _endpoint("foreground"), _endpoint("summary")
    snapshot = policy_owner.resolve(
        foreground=foreground,
        summarizer=summarizer,
        explicit_apply=0.70,
        output_hard_limit_tokens=32_768,
    )
    compactor.effective_policy(
        owner,
        "generation",
        snapshot.policy,
        snapshot=snapshot,
        foreground=foreground,
        summarizer=summarizer,
    )
    compactor.note_background(
        owner,
        "task-status",
        output_policies={summarizer.stable_key: snapshot},
    )
    replacement = policy_owner.resolve(
        foreground=foreground,
        summarizer=summarizer,
        explicit_apply=0.88,
        output_hard_limit_tokens=65_536,
    )
    compactor.effective_policy(
        owner,
        "generation-next",
        replacement.policy,
        snapshot=replacement,
        foreground=foreground,
        summarizer=summarizer,
    )
    candidates.current_status = Mock(return_value=None)

    status = compactor.status(owner)

    assert status["configured_policy"] == CompactionPolicy().model_dump(mode="json")
    assert status["policy"] == replacement.policy.model_dump(mode="json")
    assert status["effective_prepare_fraction"] == replacement.policy.prepare_fraction
    frozen = ResolvedPolicySnapshot.model_validate_json(
        json.dumps(status["frozen_task_policy"])
    )
    assert frozen == snapshot
    scope = compactor._preparation_scopes[owner]
    assert scope.policy_snapshot == replacement
    assert scope.task.policy_snapshot == snapshot


async def test_new_task_freezes_output_policy_for_cold_runtime(observed_compactor):
    compactor, _policy_owner, _candidates = observed_compactor
    owner = MutationIntentOwner("session-freeze", "thread-freeze")
    model = {
        "provider_id": "summary",
        "model_id": "model",
        "model": "demo",
        "endpoint": "https://summary.example.test/v1",
        "custom_llm_provider": "openai",
        "api_mode": {
            "protocol": "responses",
            "streaming": False,
            "model_info": {"context_window": 100_000},
            "supports_reasoning": {},
        },
        "request_options": {"parameters": {"max_output_tokens": 32_768}},
    }
    endpoint = compaction_endpoint(model, invocation_purpose="compaction")
    assert endpoint is not None
    source = _frozen_candidate(owner, "placeholder").refs
    saved = []

    def freeze(_session, _thread, **kwargs):
        return FrozenCompactionRange(
            kwargs["candidate_id"],
            kwargs["task_id"],
            owner.session_id,
            owner.thread_id,
            kwargs["checkpoint_ns"],
            "view-freeze",
            "branch-freeze",
            kwargs["model_config_hash"],
            source,
            target_constraint_hash=kwargs["target_constraint_hash"],
        )

    def save_task_input(value):
        saved.append(value)
        return DetailRef(owner.session_id, owner.thread_id, "task-input", "input")

    candidates = SimpleNamespace(
        existing_proposal=Mock(return_value=None),
        reusable_prefix=Mock(return_value=None),
        freeze=Mock(side_effect=freeze),
        save_task_input=Mock(side_effect=save_task_input),
        discard=Mock(),
    )

    @asynccontextmanager
    async def admission(_session):
        yield

    handle_box = {}

    async def spawn_derived(*, session_id, thread_id, agent_id, task_id, descriptor, foreground):
        del foreground
        async with descriptor(None) as frozen_descriptor:
            handle = BackgroundTaskHandle(
                task_id=task_id,
                session_id=session_id,
                thread_id=thread_id,
                agent_id=agent_id,
                descriptor=frozen_descriptor,
                checkpoint={},
                status="pending",
                created_at=datetime.now(UTC),
                lease_id="lease-1",
            )
            handle_box["value"] = handle
        return handle

    registry = SimpleNamespace(
        recover_derived_thread=AsyncMock(),
        active_derived_handles=Mock(return_value=[]),
        spawn_derived=AsyncMock(side_effect=spawn_derived),
        get_handle=Mock(side_effect=lambda *_args: handle_box.get("value")),
    )
    compactor._registry = registry
    compactor._sessions = SimpleNamespace(session_read_admission=admission)
    compactor._saver = SimpleNamespace(_storage=SimpleNamespace(compactions=candidates))

    handle = await compactor.request(
        owner,
        agent_id="coder",
        item_ids=("history-item",),
        model_plan={"models": [model]},
        target_constraint={
            "capacity": {},
            "policy": CompactionPolicy().model_dump(mode="json", exclude={"prepare_fraction"}),
        },
    )
    assert handle is handle_box["value"]
    frozen_policies = saved[0].target_constraint["output_policies"]
    assert set(frozen_policies) == {endpoint.stable_key}
    snapshot = ResolvedPolicySnapshot.model_validate_json(
        json.dumps(frozen_policies[endpoint.stable_key])
    )
    assert snapshot.output_for("chunk").hard_limit_tokens == 32_768
    assert snapshot.output_for("chunk").legal_tiers == (16_384, 32_768)


def test_adoption_settles_only_first_successful_dispatch_with_known_cache(observed_compactor):
    compactor, policy_owner, _candidates = observed_compactor
    owner = MutationIntentOwner("session-runtime", "thread-runtime")
    foreground, summarizer = _endpoint("foreground"), _endpoint("summary")
    snapshot = policy_owner.resolve(foreground=foreground, summarizer=summarizer,
        explicit_apply=None, output_hard_limit_tokens=32_768)
    compactor.effective_policy(owner, "generation", snapshot.policy,
        snapshot=snapshot, foreground=foreground, summarizer=summarizer)
    compactor.note_background(owner, "task-adopt", output_policies={summarizer.stable_key: snapshot})
    handle = SimpleNamespace(session_id=owner.session_id, thread_id=owner.thread_id, task_id="task-adopt")
    compactor.observe_summary_dispatch(handle, summarizer)
    candidate = _frozen_candidate(owner, "task-adopt")
    sealed = _adopted_snapshot(owner, candidate.candidate_id)
    compactor.observe_foreground(owner, True, endpoint=foreground, snapshot=sealed)
    compactor.observe_foreground(owner, False, usage={
        "input_tokens": 1_200,
        "input_token_details": {"cache_read": 800},
    })
    compactor.note_adoption(owner, candidate)
    compactor.note_adoption(owner, candidate)

    omitted = replace(sealed.selection[0], included=False, omission_reason="selection_omitted",
                      loss=("selection_omitted",))
    compactor.observe_foreground(owner, True, endpoint=foreground, snapshot=replace(sealed, selection=(omitted,)))
    compactor.observe_foreground(owner, False, usage={"input_tokens": 950})
    assert compactor._observation_writer.submit.call_count == 0

    compactor.observe_foreground(owner, True, endpoint=foreground, snapshot=sealed)
    compactor.observe_foreground(owner, False, usage=None)
    assert compactor._observation_writer.submit.call_count == 0

    compactor.observe_foreground(owner, True, endpoint=foreground, snapshot=sealed)
    compactor.observe_foreground(owner, False, usage={
        "input_tokens": 1_000,
        "input_token_details": {"cache_read": 700, "cache_creation": 100},
    })
    observation = compactor._observation_writer.submit.call_args.args[0]
    assert observation.policy_snapshot_id == snapshot.snapshot_id
    assert observation.repeated_tail is None
    assert observation.summary_input_tokens is None
    assert observation.summary_output_tokens is None
    assert observation.before_usage.input_tokens == 1_200
    assert observation.before_usage.cache_read_input_tokens == 800
    assert observation.after_usage.model_dump() == {
        "input_tokens": 1_000,
        "cache_read_input_tokens": 700,
        "cache_creation_input_tokens": 100,
    }

    compactor.note_adoption(owner, candidate)
    compactor.observe_foreground(owner, True, endpoint=foreground, snapshot=sealed)
    compactor.observe_foreground(owner, False, usage={})
    assert compactor._observation_writer.submit.call_count == 1


def test_adoption_settles_deduplicated_tail_evidence(
    observed_compactor,
    monkeypatch,
):
    compactor, policy_owner, _candidates = observed_compactor
    owner = MutationIntentOwner("session-tail", "thread-tail")
    foreground, summarizer = _endpoint("foreground"), _endpoint("summary")
    snapshot = policy_owner.resolve(
        foreground=foreground,
        summarizer=summarizer,
        explicit_apply=None,
        output_hard_limit_tokens=32_768,
    )
    candidate = _frozen_candidate(owner, "task-tail")
    compactor.effective_policy(
        owner,
        "generation",
        snapshot.policy,
        snapshot=snapshot,
        foreground=foreground,
        summarizer=summarizer,
    )
    compactor.note_background(
        owner,
        candidate.task_id,
        output_policies={summarizer.stable_key: snapshot},
        frozen=candidate,
    )
    handle = SimpleNamespace(
        session_id=owner.session_id,
        thread_id=owner.thread_id,
        task_id=candidate.task_id,
    )
    compactor.observe_summary_dispatch(handle, summarizer)
    summary_output = OutputObservation(
        settlement_id="summary-output-1",
        basis=snapshot.output_for("chunk"),
        completion="complete",
        comparable=True,
        input_tokens=300,
        total_output_tokens=40,
    )
    compactor.observe_summary_output(handle, summary_output)
    compactor.observe_summary_output(handle, summary_output)
    compactor.observe_summary_output(
        handle,
        OutputObservation(
            settlement_id="summary-output-2",
            basis=snapshot.output_for("merge"),
            completion="complete",
            comparable=True,
            input_tokens=200,
            total_output_tokens=30,
        ),
    )
    shared = sha256_jcs("shared-tail")
    evidence = Mock(
        side_effect=[
            {shared: 120, sha256_jcs("before-only"): 40},
            {shared: 120, sha256_jcs("after-only"): 60},
        ]
    )
    monkeypatch.setattr(
        "app.agents.providers.request_budget.sealed_canonical_token_evidence",
        evidence,
    )
    sealed = _adopted_snapshot(owner, candidate.candidate_id)

    compactor.observe_foreground(owner, True, endpoint=foreground, snapshot=sealed)
    compactor.observe_foreground(owner, False, usage={})
    compactor.note_adoption(owner, candidate)
    compactor.observe_foreground(owner, True, endpoint=foreground, snapshot=sealed)
    compactor.observe_foreground(owner, False, usage={})

    observation = compactor._observation_writer.submit.call_args.args[0]
    assert observation.repeated_tail_tokens == 120
    assert observation.summary_input_tokens == 500
    assert observation.summary_output_tokens == 70
    assert observation.repeated_tail is not None
    assert [item.model_dump() for item in observation.repeated_tail] == [{
        "projection_hash": shared,
        "tokens": 120,
        "token_source": "langchain-approximate-final-wire:v1",
    }]
    assert [call.kwargs["excluded_item_ids"] for call in evidence.call_args_list] == [
        frozenset({"history-item"}),
        frozenset({"history-item"}),
    ]


@pytest.mark.parametrize("switch_selection", [False, True])
async def test_active_observation_waits_only_for_its_seal_and_releases_window(
    compaction_runtime_case, monkeypatch, switch_selection,
):
    import gc
    from weakref import ref

    from backyard_plugin_sdk.lifecycle import LifetimeScope
    from langchain_core.messages import AIMessage

    from app.agents.providers.wire_finalize import ChatWireProfile
    from app.services.infrastructure.rollout_context.checkpoint.active_selection import (
        ActiveSelection,
    )
    from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
        LangChainMessageCodec,
    )
    from app.services.infrastructure.rollout_context.checkpoint.write_queue import (
        ExecutionWriteMixin,
        current_execution_writes,
    )

    owner, compactor, _registry, _candidates = compaction_runtime_case
    policy = CompactionPolicy()
    monkeypatch.setattr(compactor, "policy", lambda: (policy, True))
    calls = []

    async def request(*args, **kwargs):
        calls.append(current_execution_writes())

    monkeypatch.setattr(compactor, "request", request)
    saver = ExecutionWriteMixin()
    from app.services.infrastructure.rollout_context.storage.primitives import (
        ExecutionConnections,
    )

    saver._storage = SimpleNamespace(storage=SimpleNamespace(execution_connections=lambda *ids: nullcontext(ExecutionConnections(*ids))))
    saver._prefix_lock = nullcontext()
    saver._committed_prefixes = {}
    lifetime = LifetimeScope("active-observation")
    compactor.bind_observation(owner, lifetime)
    compactor.effective_policy(owner, "generation", policy)
    release = Event()
    try:
        async with saver.execution_connections(owner.session_id, owner.thread_id):
            writes = saver.active_writes()
            window = ref(writes)
            writes.selection.previous = SimpleNamespace(assembly_id="active")
            writes.selection.item_sequence = 0
            await writes.submit(lambda: release.wait(10), retained=())
            try:
                compactor.seed_observation(
                    owner, ContextBudget(capacity=ModelCapacity(max_input_tokens=1000),
                        estimate=InputTokenEstimate(known_tokens=700, source="sealed")), 0, "generation",
                    agent_id="default", model_plan={},
                    wire_profile=ChatWireProfile(provider_id="test", model="test", custom_llm_provider="openai"),
                )
                records = LangChainMessageCodec().items_for_message(
                    AIMessage(content="x" * 1000, id="reply"), item_sequence=1, message_id="reply",
                    turn_id="turn", execution_id="execution", timestamp="2026-11-24T00:00:00Z",
                )
                writes.selection.append(records)
                stable = compactor._preparation_scopes[owner].stable
                async with asyncio.timeout(3):
                    while stable.observed_sequence == 0:
                        await asyncio.sleep(0)
                assert stable.budget.input_fraction > 0.90 and not calls
                if switch_selection:
                    writes.selection = ActiveSelection()
            finally:
                release.set()
            await stable.task
            assert calls == ([] if switch_selection else [None])
        del writes
        await asyncio.sleep(0)
        gc.collect()
        assert window() is None
    finally:
        await lifetime.close()
