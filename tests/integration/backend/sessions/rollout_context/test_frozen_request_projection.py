"""预算规划与封存共用实际 Provider 正文投影，不先发布假 assembly。"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace

import pytest

from app.agents.providers.request_budget import estimate_wire_input
from app.agents.sealed_assembly_dispatch import (
    read_sealed_provider_request,
    sealed_assembly_dispatch_scope,
)
from app.core.execution_admission_context import execution_admission_scope
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.context_compaction import ContextCapacityError, ModelCapacity
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.services.infrastructure.rollout_context.checkpoint.owner import context_owner
from app.services.infrastructure.rollout_context.checkpoint.owner.context_projection import (
    ProviderContextRequest,
)
from tests.integration.backend.sessions.rollout_context.test_context_production_prefix import (
    production_context as production_context,  # noqa: PLC0414 - 复用原真实准备入口
)
from tests.support.rollout.context_registry import (
    registry_db as registry_db,  # noqa: PLC0414 - 显式注入 pytest fixture
)

pytestmark = pytest.mark.parametrize("registry_db", ["protected"], indirect=True)


@pytest.mark.parametrize("target_format", ["chat_completions", "responses"])
@pytest.mark.parametrize("exact_replay", [False, True])
def test_seal_keeps_parameters_from_before_caller_mutation(production_context, monkeypatch, target_format, exact_replay):
    saver, _session, _thread, _connection, _manager, prepare = production_context
    freeze = saver.freeze_context_for_provider

    def mutate_after_freeze(*args, **kwargs):
        params = kwargs["wire_params"]
        params["metadata"] = {"purpose": "original"}
        result = freeze(*args, **kwargs)
        params["metadata"]["purpose"] = "changed"
        params["temperature"] = 0.25
        return result

    monkeypatch.setattr(saver, "freeze_context_for_provider", mutate_after_freeze)
    sealed = prepare("freeze-params", target_format=target_format, exact_replay=exact_replay)
    for params in (sealed["wire_request"], sealed["provider_params"]):
        assert params["metadata"] == {"purpose": "original"}
        assert "temperature" not in params
    assert sealed["snapshot"].request_hash_preimage == (sealed["wire_request"] if exact_replay else None)


@pytest.mark.parametrize("target_format", ["chat_completions", "responses"])
@pytest.mark.parametrize("exact_replay", [False, True])
def test_frozen_request_projection_is_available_before_seal_and_repeatable_without_io(
    production_context, monkeypatch: pytest.MonkeyPatch, target_format: str, exact_replay: bool,
) -> None:
    saver, _session, _thread, connection, manager, prepare = production_context
    original = saver.project_frozen_context_request
    requests = []
    pending = manager.prepare_pending()

    def project(context, items, bodies, **wire):
        assert connection.execute("SELECT COUNT(*) FROM context_assemblies").fetchone() == (0,)
        assert manager.prepare_pending() == pending
        if wire.get("prepared_request") is not None:
            assert wire["prepared_request"] is requests[0]

            def reject_finalization(**kwargs):
                raise AssertionError("提交时应复用预算阶段的同一份请求正文")

            with monkeypatch.context() as guard:
                guard.setattr(context_owner, "finalize_provider_wire", reject_finalization)
                committed = original(context, items, bodies, **wire)
            assert committed.wire_request is requests[0].wire_request
            assert committed.projection.assembly is context.assembly
            return committed
        frozen_items, frozen_bodies = deepcopy(items), deepcopy(bodies)
        result = original(context, frozen_items, frozen_bodies, **wire)
        assert isinstance(result, ProviderContextRequest)
        assert result.projection.assembly is None
        with pytest.raises(ValueError, match="预算预览"):
            result.projection.evidence("provider")
        with pytest.raises(TypeError, match="不可修改"):
            result.wire_request["input" if target_format == "responses" else "messages"].clear()
        assert frozen_items == items and frozen_bodies == bodies
        budget = result.budget(ModelCapacity(max_input_tokens=200000, context_window=128000))
        assert budget.estimate == estimate_wire_input(result.wire_request)
        assert budget.estimate.input_tokens > 0
        assert budget.capacity.input_budget_tokens == 128000
        # 相同材料重复规划无新的 authority 读取，也不登记或发布 assembly。
        def reject_io(*args, **kwargs):
            raise AssertionError("冻结投影不得重读 canonical 或请求来源")

        with monkeypatch.context() as guard:
            guard.setattr(saver._storage.storage, "read_ref_items", reject_io)
            guard.setattr(saver, "_request_content_for_plan", reject_io)
            guard.setattr(manager, "prepare_sources", reject_io)
            repeated = original(context, frozen_items, frozen_bodies, **wire)
            assert repeated.budget(budget.capacity) == budget
        assert repeated.wire_request == result.wire_request
        assert repeated.projection.messages == result.projection.messages
        assert connection.execute("SELECT COUNT(*) FROM context_assemblies").fetchone() == (0,)
        requests.append(result)
        return result

    monkeypatch.setattr(saver, "project_frozen_context_request", project)
    prepared = prepare("readonly-frozen-request", target_format=target_format, exact_replay=exact_replay)
    assert len(requests) == 1
    snapshot = prepared["snapshot"]
    if exact_replay:
        assert object.__getattribute__(snapshot, "request_hash_preimage") is requests[0].wire_request
        assert snapshot.request_hash_preimage == requests[0].wire_request
    else:
        assert prepared["wire_request"].body is requests[0].wire_request
        assert snapshot.request_hash_preimage is snapshot.request_hash is None
    assert prepared["messages"] == requests[0].projection.messages
    assert prepared["tools"] == requests[0].projection.tools
    assert connection.execute("SELECT COUNT(*) FROM context_assemblies").fetchone() == (1,)
    assert manager.prepare_pending() is None


@pytest.mark.parametrize("target_format", ["chat_completions", "responses"])
def test_frozen_request_rejection_does_not_seal_or_consume_sources(
    production_context, monkeypatch: pytest.MonkeyPatch, target_format: str,
) -> None:
    saver, _session, _thread, connection, manager, prepare = production_context
    pending = manager.prepare_pending()

    def reject(*args, **kwargs):
        raise ValueError("cannot_fit: 冻结请求预算拒绝")

    monkeypatch.setattr(saver, "project_frozen_context_request", reject)
    with pytest.raises(ValueError, match="cannot_fit"):
        prepare("rejected-frozen-request", target_format=target_format)
    assert connection.execute("SELECT COUNT(*) FROM context_assemblies").fetchone() == (0,)
    assert manager.prepare_pending() == pending


@pytest.mark.parametrize("target_format", ["chat_completions", "responses"])
def test_actual_capacity_rejects_before_publishing_assembly_or_acknowledging_sources(
    production_context, target_format: str,
) -> None:
    _saver, _session, _thread, connection, manager, prepare = production_context
    pending = manager.prepare_pending()
    with pytest.raises(ContextCapacityError) as rejected:
        prepare("capacity-rejected", target_format=target_format, model_capacity=ModelCapacity(context_window=1))
    assert rejected.value.budget.estimate.known_tokens > 1
    assert connection.execute("SELECT COUNT(*) FROM context_assemblies").fetchone() == (0,)
    assert manager.prepare_pending() == pending


def test_output_reservation_is_taken_from_final_wire_not_a_stale_metadata_value(
    production_context, monkeypatch: pytest.MonkeyPatch,
) -> None:
    saver, _session, _thread, _connection, _manager, prepare = production_context
    original = saver.project_frozen_context_request

    def project(*args, **kwargs):
        result = original(*args, **kwargs)
        capacity = ModelCapacity(context_window=1000, output_reservation_tokens=900)
        assert result.budget(capacity).capacity.output_reservation_tokens is None
        explicit = replace(result, wire_request={**result.wire_request, "max_tokens": 200})
        budget = explicit.budget(capacity)
        assert budget.capacity.output_reservation_tokens == 200
        assert budget.capacity.input_budget_tokens == 800
        assert "max_tokens" not in result.wire_request
        return result

    monkeypatch.setattr(saver, "project_frozen_context_request", project)
    prepare("final-wire-output-reservation")


@pytest.mark.parametrize("target_format", ["chat_completions", "responses"])
def test_ordinary_dispatch_accepts_only_its_own_frozen_wire(production_context, target_format, frozen_provider_wire):
    saver, session, thread, _connection, manager, prepare = production_context
    first = prepare("first-wire", target_format=target_format)
    manager.observe("instruction:R01", "第二次派发的指令", revision="instructions:2")
    second = prepare("second-wire", target_format=target_format)
    assert first["provider_params"] == second["provider_params"]
    assert first["dispatch_ref"].provider_version == second["dispatch_ref"].provider_version
    assert first["wire_request"] != second["wire_request"]

    def dispatch(wire):
        return sealed_assembly_dispatch_scope(
            first["dispatch_ref"], first["snapshot"], resource_refs=first["resource_refs"],
            provider_params=first["provider_params"], wire_request=wire,
        )

    reference = first["dispatch_ref"]
    admission = saver.execution_admission(session, thread_id=thread, execution_id=reference.execution_id)
    profile = frozen_provider_wire("production-provider", target_format)["wire_profile"]
    with (
        session_thread_owner_scope(MutationIntentOwner(session, thread), langgraph_thread_id=thread),
        execution_admission_scope(admission, langgraph_thread_id=thread),
        dispatch(first["wire_request"]),
    ):
        outgoing = read_sealed_provider_request(invocation_purpose="agent", profile=profile, params=first["provider_params"])
        assert outgoing == first["wire_request"]
        outgoing.clear()
        assert first["wire_request"]

    rebound = replace(
        first["wire_request"], body=second["wire_request"].body, snapshot=first["snapshot"],
        checkpoint_ns=reference.checkpoint_ns, callback_model_call_id=reference.callback_model_call_id,
    )
    assert rebound.reference == reference
    for wrong in (second["wire_request"], dict(first["wire_request"]), rebound):
        with pytest.raises(ValueError, match="source-mismatch"), dispatch(wrong):
            pass
