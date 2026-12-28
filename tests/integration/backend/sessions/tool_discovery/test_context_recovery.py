"""发现结果的普通历史及冻结目录边界。"""

from __future__ import annotations

import json
from contextlib import contextmanager

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.base import empty_checkpoint

from app.agents.policy import ToolPolicyResolver
from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import execution_admission_scope
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.services.infrastructure.rollout_context.checkpoint.seal import preparation
from tests.support.rollout.compaction_application import (
    generate_and_adopt_compaction_candidate,
)


@pytest.fixture
def discovery_history(prepare_tool_context, registry_db, discovery_tool_factory, compaction_summary_model):
    saver, session, connection, accepted = registry_db
    thread = saver._storage.storage.main_thread_id(session)
    admission = saver.execution_admission(session, thread_id=thread, execution_id=accepted["initial_execution_id"])

    @contextmanager
    def scope():
        with session_thread_owner_scope(MutationIntentOwner(session, thread), langgraph_thread_id=thread), execution_admission_scope(admission, langgraph_thread_id=thread):
            yield

    async def create(*, target="ci_logs", compact=False, boundary="model_call"):
        from app.services.infrastructure.mcp.frozen_catalog import (
            restore_frozen_tool_catalog,
        )
        wire, activation = prepare_tool_context("recovery-start", boundary=boundary)
        snapshot = wire["snapshot"]
        catalog = restore_frozen_tool_catalog(activation, lambda frozen, binding: saver.read_resource_activation_payload(
            frozen, binding, storage_owner=(session, thread)))
        resolver = ToolPolicyResolver(policy_defaults={"model_visible": False}, policy_rules={}, restrictions={})
        tool = discovery_tool_factory(catalog_resolver=lambda: catalog, policy_resolver=lambda frozen: {
            definition.metadata.tool_id: resolver.resolve(definition.metadata) for definition in frozen.definitions})
        raw = await tool.ainvoke({"tool_ids": [target], "max_response_bytes": 4096})
        messages = [AIMessage(content="", id="discovery-assistant", response_metadata={"model_call_id": snapshot.model_call_id},
                              tool_calls=[{"name": "search_tools", "id": "discovery-call", "args": {"tool_ids": [target]}}]),
                    ToolMessage(content=raw, id="discovery-result", name="search_tools", tool_call_id="discovery-call",
                                response_metadata={"model_call_id": snapshot.model_call_id})]
        checkpoint = empty_checkpoint()
        checkpoint["id"] = "recovery-checkpoint"
        checkpoint["channel_values"] = {"messages": messages}
        checkpoint["channel_versions"] = {name: "1" for name in checkpoint["channel_values"]}
        checkpoint["updated_channels"] = list(checkpoint["channel_values"])
        with scope():
            saver.register_model_call(session, thread_id=thread, execution_id=admission.execution_id,
                                      model_call_id=snapshot.model_call_id, assembly_id=snapshot.assembly_id,
                                      attempt=1, provider="fixture-model", dispatch_state="dispatched")
            config = saver.put(build_checkpoint_config(thread), checkpoint, {"source": "loop", "step": 1}, checkpoint["channel_versions"])
        if compact:
            await generate_and_adopt_compaction_candidate(
                saver, session_id=session, thread_id=thread, checkpoint_config=config,
                admission=admission, model=compaction_summary_model,
                candidate_id="recovery-summary", task_id="recovery-summary-task",
            )
        return json.loads(raw)["results"][0], scope, connection

    return create


async def test_compaction_keeps_search_as_ordinary_tool_history(
    discovery_history, prepare_tool_context,
):
    entry, _scope, connection = await discovery_history(compact=True)
    wire, _activation = prepare_tool_context("after-search-compaction")
    snapshot = wire["snapshot"]
    assert snapshot.seal_binding.prefix.state.epoch.reason.value == "compaction"
    assert not any(source.source_kind == "extension_tool_definition" for source in snapshot.contributions)
    assert connection.execute(
        "SELECT result_message_sequence FROM tool_calls WHERE tool_name='search_tools'",
    ).fetchone()[0] is not None
    assert entry["input_schema"]["type"] == "object"


async def test_turn_boundary_keeps_original_definition_after_live_catalog_change(
    discovery_history, prepare_tool_context, catalog_runtime,
):
    from tests.support.mcp.session_doubles import drain_pending_relists
    entry, _scope, _connection = await discovery_history(target="mcp__mini__echo", boundary="turn")
    owner, factory, _registry, _lifetime = catalog_runtime
    factory.session.minimum = 9
    factory.changed()
    await drain_pending_relists(owner)
    _wire, frozen = prepare_tool_context("recovery-same-turn", boundary="turn")
    assert frozen.activation_snapshot_id == entry["provenance"]["activation_snapshot_id"]


def test_prepare_rejects_canonical_advance_between_source_read_and_composition(
    prepare_tool_context, registry_db, monkeypatch,
):
    saver, session, connection, _accepted = registry_db
    thread = saver._storage.storage.main_thread_id(session)
    register = saver.register_context_contributions
    advances = 0

    def register_and_accept(*args, **kwargs):
        nonlocal advances
        result = register(*args, **kwargs)
        # 冻结允许重试一次，两次快照都推进时才应向调用方报告冲突。
        advances += 1
        saver.accept_turn(
            session, thread_id=thread, accepted_ingress_id=f"recovery-racing-ingress-{advances}",
            acceptance_idempotency_key=f"recovery-racing-acceptance-{advances}", job_id=f"recovery-racing-job-{advances}",
            admission_idempotency_key=f"recovery-racing-admission-{advances}", payload="来源登记期间的新输入", payload_kind="text",
        )
        return result

    monkeypatch.setattr(saver, "register_context_contributions", register_and_accept)
    before = connection.execute("SELECT count(*) FROM context_assemblies").fetchone()
    with pytest.raises(preparation.ProviderPreparationConflict, match="context-prepare-state-conflict"):
        prepare_tool_context("recovery-racing-request")
    assert advances == 2
    assert connection.execute("SELECT count(*) FROM context_assemblies").fetchone() == before
    assert connection.execute("SELECT count(*) FROM turn_records").fetchone() == (3,)
