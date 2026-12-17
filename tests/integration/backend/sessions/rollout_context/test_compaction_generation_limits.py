"""真实摘要调用必须缩减来源，并受首次绝对期限约束。"""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace

import pytest

from app.agents.model_capability_routing import (
    ProviderModelCandidate,
    RejectedModelResponse,
)
from app.agents.providers.wire_finalize import (
    chat_wire_params,
    chat_wire_profile,
    responses_wire_params,
    responses_wire_profile,
)
from app.agents.summarization.generation import CompactionGenerator, SummaryCallBudget
from app.agents.summarization.state import (
    CompactionReductionError,
    SummaryGenerationError,
)
from app.domain.itemized.compaction import ReadyCompactionCandidate
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.hashing import sha256_jcs
from app.services.infrastructure.agent_memory.store import MemoryView, PublishedMemory
from app.services.infrastructure.compaction_policy import (
    CompactionPolicyOwner,
    EndpointIdentity,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
    PendingContextSourceBatch,
)
from app.services.infrastructure.rollout_context.runtime.prefix_compiler import (
    source_contributions,
)
from app.testing.model_stream import chat_completion_frames
from tests.integration.backend.sessions.rollout_context.test_compaction_generation import (
    generation_case as generation_case,  # noqa: PLC0414
)
from tests.integration.backend.sessions.rollout_context.test_context_production_prefix import (
    production_context as production_context,  # noqa: PLC0414
)
from tests.integration.backend.sessions.rollout_context.test_derived_summary_request import (
    summary_model as summary_model,  # noqa: PLC0414
)
from tests.support.rollout.context_registry import (
    registry_db as registry_db,  # noqa: PLC0414
)

pytestmark = [
    pytest.mark.parametrize("registry_db", ["protected"], indirect=True),
    pytest.mark.parametrize("summary_model", [("basic-text", "chat_completions", "openai", "/chat/completions")], indirect=True),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit,hard_limit,expected", [
    (65536, 65536, 16384), (65536, 8192, 8192), (None, 65536, None), (None, None, None),
])
async def test_summary_uses_frozen_output_tier_in_seal_and_keeps_normal_model(generation_case, tmp_path, explicit, hard_limit, expected):
    saver, _session, _thread, _connection, model, controller, activation, freeze = generation_case
    endpoint = EndpointIdentity.from_api_base(
        provider_id="summary", model_id="summary", protocol="chat_completions",
        api_base="https://opencode.ai/zen/v1", capability_generation="test-output-capacity-v1",
        prompt_contract_version="context-compaction-v1",
    )
    model.compaction_endpoint = endpoint.model_dump(exclude_none=True)
    model.model_kwargs = {key: value for key, value in model.model_kwargs.items()
                          if key not in {"max_tokens", "max_completion_tokens", "max_output_tokens"}}
    if explicit is not None:
        model.model_kwargs["max_tokens"] = explicit
    with CompactionPolicyOwner(tmp_path) as policies:
        snapshot = policies.resolve(foreground=endpoint, summarizer=endpoint, explicit_apply=None, output_hard_limit_tokens=hard_limit)
    observations, dispatches = [], []
    frozen = freeze(count=1, payload_size=400)
    result = await CompactionGenerator(
        saver=saver, candidates=(ProviderModelCandidate("summary", "summary", model, frozenset({"text_input"})),),
        activation=activation, output_policies={endpoint.stable_key: snapshot},
        observe_output=observations.append, observe_dispatch=dispatches.append,
    ).generate(frozen, budget=SummaryCallBudget(time.time() + 30))
    actual_model, = dispatches
    request = saver.read_context_for_dispatch(
        result.dispatch_ref, wire_profile=chat_wire_profile(actual_model),
        wire_params=chat_wire_params(actual_model, kwargs={}, stream=True),
    )["snapshot"].request_hash_preimage
    assert request.get("max_tokens") == expected
    assert actual_model.model_kwargs.get("max_tokens") == expected
    assert model.model_kwargs.get("max_tokens") == explicit
    assert controller.transport.hit_counts == {0: 1}
    observation, = observations
    assert observation.basis.reservation_tokens == min(16384, hard_limit or 16384)
    assert observation.comparable is (expected is not None)
    assert observation.completion == "complete"


@pytest.mark.asyncio
async def test_observation_failures_do_not_discard_real_summary_result(generation_case, monkeypatch):
    saver, session, thread, _connection, model, controller, activation, freeze = generation_case
    endpoint = EndpointIdentity.from_api_base(
        provider_id="summary", model_id="summary", protocol="chat_completions",
        api_base="https://opencode.ai/zen/v1", capability_generation="observation-failure-v1",
        prompt_contract_version="context-compaction-v1",
    )
    model.compaction_endpoint = endpoint.model_dump(exclude_none=True)
    calls = []

    def fail_observation(*args):
        calls.append(len(args))
        raise OSError("观测写入失败")

    from app.agents.model_call_execution import DerivedModelRequest, ModelCallExecution

    execute = ModelCallExecution.aexecute_derived

    # 原派生发送入口的观测端口故障；模型与Saver仍走真实业务实现。
    async def failing_observations(self, request: DerivedModelRequest, **kwargs):
        return await execute(self, replace(request, observe_dispatch=fail_observation, observe_output=fail_observation), **kwargs)

    frozen = freeze(count=1, payload_size=400)
    monkeypatch.setattr(ModelCallExecution, "aexecute_derived", failing_observations)
    result = await CompactionGenerator(
        saver=saver, candidates=(ProviderModelCandidate("summary", "summary", model, frozenset({"text_input"})),),
        activation=activation,
    ).generate(frozen, budget=SummaryCallBudget(time.time() + 30))
    assert calls == [1, 4]
    assert result == saver._storage.compactions.read_result(session, thread, frozen.candidate_id)
    assert controller.transport.hit_counts == {0: 1}


@pytest.mark.asyncio
async def test_truncated_summary_with_usable_text_cannot_be_published(
    generation_case,
    tmp_path,
):
    saver, session, thread, connection, model, controller, activation, freeze = generation_case
    endpoint = EndpointIdentity.from_api_base(
        provider_id="summary",
        model_id="summary",
        protocol="chat_completions",
        api_base="https://opencode.ai/zen/v1",
        capability_generation="truncated-output-v1",
        prompt_contract_version="context-compaction-v1",
    )
    model.compaction_endpoint = endpoint.model_dump(exclude_none=True)
    model.model_kwargs = {
        **model.model_kwargs,
        "max_tokens": 16_384,
    }
    with CompactionPolicyOwner(tmp_path) as policies:
        snapshot = policies.resolve(
            foreground=endpoint,
            summarizer=endpoint,
            explicit_apply=None,
            output_hard_limit_tokens=65_536,
        )
    observations = []
    frozen = freeze(count=1, payload_size=400)
    scenario = controller.scenario
    interaction = scenario.cassette.interactions[0]
    frames = chat_completion_frames(
        response_id="truncated-summary", model=interaction.request.match["model"],
        deltas=({"role": "assistant", "content": "已有可读正文，但输出未完成。"},), finish_reason="length",
    )
    controller.scenario = replace(scenario, cassette=replace(scenario.cassette, path=None, interactions=(
        replace(interaction, response=replace(interaction.response, frames=frames)),
    )))
    before = connection.execute("SELECT head_view_id FROM branches WHERE status='active'").fetchall()
    with pytest.raises(RejectedModelResponse, match="摘要输出未完整结束"):
        await CompactionGenerator(
            saver=saver, candidates=(ProviderModelCandidate("summary", "summary", model, frozenset({"text_input"})),),
            activation=activation,
            output_policies={endpoint.stable_key: snapshot},
            observe_output=observations.append,
        ).generate(frozen, budget=SummaryCallBudget(time.time() + 30))
    assert controller.transport.hit_counts == {0: 1}
    assert saver._storage.compactions.read_result(session, thread, frozen.candidate_id) is None
    assert connection.execute("SELECT head_view_id FROM branches WHERE status='active'").fetchall() == before
    assert connection.execute("SELECT COUNT(*) FROM executions WHERE execution_origin='internal' AND outcome='running'").fetchone() == (0,)
    observation, = observations
    assert observation.completion == "output_limit"
    assert observation.eligible


@pytest.mark.asyncio
async def test_business_rejected_complete_output_is_not_a_success_sample(
    generation_case,
    tmp_path,
):
    saver, session, thread, connection, model, controller, activation, freeze = generation_case
    endpoint = EndpointIdentity.from_api_base(
        provider_id="summary",
        model_id="summary",
        protocol="chat_completions",
        api_base="https://opencode.ai/zen/v1",
        capability_generation="rejected-complete-output-v1",
        prompt_contract_version="context-compaction-v1",
    )
    model.compaction_endpoint = endpoint.model_dump(exclude_none=True)
    model.model_kwargs = {
        **model.model_kwargs,
        "max_tokens": 16_384,
    }
    with CompactionPolicyOwner(tmp_path) as policies:
        snapshot = policies.resolve(
            foreground=endpoint,
            summarizer=endpoint,
            explicit_apply=None,
            output_hard_limit_tokens=65_536,
        )
    observations = []
    frozen = freeze(count=1, payload_size=400)
    scenario = controller.scenario
    interaction = scenario.cassette.interactions[0]
    frames = chat_completion_frames(
        response_id="business-rejected-summary",
        model=interaction.request.match["model"],
        deltas=({"role": "assistant", "content": " \n "},),
        finish_reason="stop",
    )
    controller.scenario = replace(
        scenario,
        cassette=replace(
            scenario.cassette,
            path=None,
            interactions=(
                replace(
                    interaction,
                    response=replace(interaction.response, frames=frames),
                ),
            ),
        ),
    )
    before = connection.execute(
        "SELECT head_view_id FROM branches WHERE status='active'"
    ).fetchall()
    with pytest.raises(RejectedModelResponse, match="没有可接纳的正文"):
        await CompactionGenerator(
            saver=saver,
            candidates=(
                ProviderModelCandidate(
                    "summary",
                    "summary",
                    model,
                    frozenset({"text_input"}),
                ),
            ),
            activation=activation,
            output_policies={endpoint.stable_key: snapshot},
            observe_output=observations.append,
        ).generate(frozen, budget=SummaryCallBudget(time.time() + 30))
    assert controller.transport.hit_counts == {0: 1}
    assert saver._storage.compactions.read_result(
        session,
        thread,
        frozen.candidate_id,
    ) is None
    assert connection.execute(
        "SELECT head_view_id FROM branches WHERE status='active'"
    ).fetchall() == before
    observation, = observations
    assert observation.completion == "unknown"
    assert observation.comparable
    assert not observation.eligible


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_sources", [False, True], ids=["sealed-sources", "initial-sources"])
async def test_summary_keeps_source_update_after_excluded_canonical_tail(
    generation_case, production_context, initial_sources,
):
    saver, session, thread, connection, model, controller, activation, freeze = generation_case
    previous = freeze(count=1, payload_size=400)
    manager, prepare = production_context[4:]
    saver.accept_turn(
        session, thread_id=thread, accepted_ingress_id="excluded-latest", acceptance_idempotency_key="excluded-accept",
        job_id="excluded-job", admission_idempotency_key="excluded-admit", payload="UNSELECTED_LATEST_INPUT", payload_kind="text",
    )
    manager.observe("instruction:R01", "SOURCE_UPDATED_AFTER_TAIL", revision="instructions:2")
    memory = PublishedMemory("memory-summary-regression", "PUBLISHED_MEMORY_NOT_CONVERSATION_EVIDENCE")
    saver.read_memory_view = lambda: MemoryView("summary-regression", (memory,))
    parent = prepare("source-update-after-tail")
    assert memory.text in str(parent["snapshot"].request_hash_preimage)
    candidate = saver._storage.compactions.freeze(
        session, thread, candidate_id="updated-source-candidate", task_id="updated-source-task",
        item_ids=tuple(ref.ref_id for ref in previous.refs), model_config_hash=previous.model_config_hash,
    )
    assert candidate.source_assembly_id == parent["snapshot"].assembly_id
    before = connection.execute("SELECT head_view_id FROM branches WHERE status='active'").fetchall()
    live_sources, live_tools = (), None
    if initial_sources:
        live_sources = source_contributions(PendingContextSourceBatch(
            deltas=(), sources=manager.read_sources().sources,
        ))
        live_tools = ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=())
        assert any(memory.text in str(source.body) for source in live_sources)
    result = await CompactionGenerator(
        saver=saver, candidates=(ProviderModelCandidate("summary", "summary", model, frozenset({"text_input"})),),
        activation=activation, initial_sources=live_sources, initial_tool_set=live_tools,
    ).generate(candidate, budget=SummaryCallBudget(time.time() + 30))
    wire = saver.read_context_for_dispatch(
        result.dispatch_ref,
        wire_profile=responses_wire_profile(model) if result.dispatch_ref.target_format == "responses" else chat_wire_profile(model),
        wire_params=responses_wire_params(model, kwargs={}) if result.dispatch_ref.target_format == "responses" else chat_wire_params(model, stop=None, kwargs={}, stream=True),
    )["snapshot"].request_hash_preimage
    assert "SOURCE_UPDATED_AFTER_TAIL" in str(wire)
    assert "UNSELECTED_LATEST_INPUT" not in str(wire)
    assert memory.text not in str(wire)
    assert result.source_versions == (("instruction:R01", "instructions:2"),)
    assert saver._storage.compactions.latest_ready(session, thread) == ReadyCompactionCandidate(candidate, result, False)
    assert connection.execute("SELECT head_view_id FROM branches WHERE status='active'").fetchall() == before
    assert controller.transport.hit_counts == {0: 1}
    manager.observe("instruction:R01", "后续真实来源变化仍须使候选失效", revision="instructions:3")
    assert saver._storage.compactions.latest_ready(session, thread) is None


@pytest.mark.asyncio
async def test_three_merge_levels_cannot_publish_a_partial_result(generation_case):
    saver, session, thread, connection, model, controller, activation, freeze = generation_case
    model.profile = {**(model.profile or {}), "max_input_tokens": 1050}
    frozen = freeze(count=10)
    scenario = controller.scenario
    interaction = scenario.cassette.interactions[0]
    frames = chat_completion_frames(
        response_id="bounded-merge", model=interaction.request.match["model"],
        deltas=({"role": "assistant", "content": "S" * 650},), finish_reason="stop",
    )
    controller.scenario = replace(scenario, cassette=replace(scenario.cassette, path=None, interactions=(
        replace(interaction, response=replace(interaction.response, frames=frames)),
    )))
    before = connection.execute("SELECT head_view_id FROM branches WHERE status='active'").fetchall()
    budget = SummaryCallBudget(time.time() + 60)
    with pytest.raises(SummaryGenerationError, match="compaction-merge-depth-exhausted"):
        await CompactionGenerator(saver=saver, candidates=(ProviderModelCandidate("summary", "summary", model, frozenset({"text_input"})),), activation=activation).generate(frozen, budget=budget)
    # 10 块经历 5、2、1 次合并；各层单独剩余结果直接沿用，不重复发送。
    assert budget.calls_used == 18
    assert controller.transport.hit_counts == {0: 18}
    assert saver._storage.compactions.read_result(session, thread, frozen.candidate_id) is None
    assert connection.execute("SELECT head_view_id FROM branches WHERE status='active'").fetchall() == before


@pytest.mark.asyncio
async def test_initial_expanding_summary_is_not_published(generation_case):
    saver, session, thread, connection, model, controller, activation, freeze = generation_case
    frozen = freeze(count=1, payload_size=400)
    scenario = controller.scenario
    interaction = scenario.cassette.interactions[0]
    frames = chat_completion_frames(
        response_id="expanded-summary", model=interaction.request.match["model"],
        deltas=({"role": "assistant", "content": "重复而膨胀的摘要。" * 2000},), finish_reason="stop",
    )
    controller.scenario = replace(scenario, cassette=replace(scenario.cassette, path=None, interactions=(
        replace(interaction, response=replace(interaction.response, frames=frames)),
    )))
    before = connection.execute("SELECT head_view_id FROM branches WHERE status='active'").fetchall()
    with pytest.raises(CompactionReductionError, match="compaction-summary-did-not-reduce"):
        await CompactionGenerator(saver=saver, candidates=(ProviderModelCandidate("summary", "summary", model, frozenset({"text_input"})),), activation=activation).generate(
            frozen, budget=SummaryCallBudget(time.time() + 30),
        )
    assert saver._storage.compactions.read_result(session, thread, frozen.candidate_id) is None
    assert connection.execute("SELECT head_view_id FROM branches WHERE status='active'").fetchall() == before
    assert controller.transport.hit_counts == {0: 1}


@pytest.mark.asyncio
async def test_same_range_successor_cannot_publish_an_unchanged_summary(generation_case):
    saver, session, thread, connection, model, controller, activation, freeze = generation_case
    first = freeze(count=1)
    generator = CompactionGenerator(saver=saver, candidates=(ProviderModelCandidate("summary", "summary", model, frozenset({"text_input"})),), activation=activation)
    result = await generator.generate(first, budget=SummaryCallBudget(time.time() + 30))
    successor = saver._storage.compactions.freeze(
        session, thread, candidate_id="same-range-no-reduction", task_id="same-range-no-reduction-task",
        item_ids=tuple(ref.ref_id for ref in first.refs), model_config_hash=first.model_config_hash,
        predecessor_candidate_id=first.candidate_id, target_constraint_hash=sha256_jcs({"smaller": True}),
    )
    before = connection.execute("SELECT head_view_id FROM branches WHERE status='active'").fetchall()
    with pytest.raises(CompactionReductionError, match="compaction-summary-did-not-reduce"):
        await generator.generate(successor, budget=SummaryCallBudget(time.time() + 30), derived_summaries=(result,))
    assert saver._storage.compactions.read_result(session, thread, successor.candidate_id) is None
    assert connection.execute("SELECT head_view_id FROM branches WHERE status='active'").fetchall() == before
    assert controller.transport.hit_counts == {0: 2}


@pytest.mark.asyncio
async def test_absolute_deadline_cancels_the_real_inflight_sdk_request_without_publishing(generation_case, monkeypatch):
    saver, session, thread, connection, model, controller, activation, freeze = generation_case
    frozen = freeze(count=1)
    controller.ensure_installed()
    entered, never = asyncio.Event(), asyncio.Event()

    async def hold_response(_request, **_kwargs):
        entered.set()
        await never.wait()
        raise AssertionError("绝对期限必须先取消请求")

    monkeypatch.setattr(controller.transport, "handle_async_request", hold_response)
    before = connection.execute("SELECT head_view_id FROM branches WHERE status='active'").fetchall()
    budget = SummaryCallBudget(time.time() + 2)
    task = asyncio.create_task(CompactionGenerator(saver=saver, candidates=(ProviderModelCandidate("summary", "summary", model, frozenset({"text_input"})),), activation=activation).generate(frozen, budget=budget))
    async with asyncio.timeout(2):
        await entered.wait()
    with pytest.raises(TimeoutError):
        await task
    assert budget.calls_used == 1
    assert saver._storage.compactions.read_result(session, thread, frozen.candidate_id) is None
    assert connection.execute("SELECT head_view_id FROM branches WHERE status='active'").fetchall() == before
    assert connection.execute("SELECT COUNT(*) FROM executions WHERE execution_origin='internal' AND outcome='running'").fetchone() == (0,)
