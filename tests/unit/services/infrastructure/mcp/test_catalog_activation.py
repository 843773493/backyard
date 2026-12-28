"""唯一 MCP Owner 发布的 guidance/member 双通道；不建立独立 activation writer。"""

from __future__ import annotations

import errno
import json
from dataclasses import replace

import pytest
from backyard_plugin_sdk.lifecycle import LifetimeScope
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.base import empty_checkpoint

from app.agents.policy import ToolPolicyResolver
from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import execution_admission_scope
from app.core.session_thread_context import session_thread_owner_scope
from app.core.text_diff import apply_source_unified_diff
from app.domain.itemized.epoch.source_protocol import (
    parse_source_blocks,
    render_source_blocks,
)
from app.domain.itemized.errors import ItemSchemaError
from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.services.infrastructure.events.event_channel_service import EventChannelService
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)
from app.services.infrastructure.mcp import (
    McpCatalogError,
    McpCatalogOwner,
    McpCatalogRelistError,
    McpCatalogResourcePublisher,
)
from app.services.infrastructure.mcp.extension_catalog import (
    EXTENSION_CATALOG_SOURCE_ID,
    MCP_GUIDANCE_SOURCE_ID,
    MCP_OWNER_CATALOG_SOURCE_ID,
    MCP_TOOL_CATALOG_RESOURCE_ID,
    ExtensionTargetResolutionError,
    extension_schema_hash,
)
from app.services.infrastructure.mcp.frozen_catalog import (
    restore_frozen_extension_dispatch,
)
from app.services.infrastructure.resource_platform.registry.semantic_registry import (
    ResourceRegistry,
    ResourceRegistryCapture,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.checkpoint.seal import (
    preparation as seal_preparation,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceDescriptor,
    ContextSourceManager,
    ContextSourceOwnerKey,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.delta import (
    source_content_hash,
)
from app.services.infrastructure.tool_selection_store import ToolSelectionStore
from tests.support.mcp.frozen_catalog import (
    catalog_workspace as catalog_workspace,  # noqa: PLC0414 - 显式注入 pytest fixture
)
from tests.support.mcp.frozen_catalog import (
    prepare_tool_context as prepare_tool_context,  # noqa: PLC0414 - 显式注入 pytest fixture
)
from tests.support.mcp.session_doubles import (
    MutableSchemaSessionFactory,
    drain_pending_relists,
)
from tests.support.model_stream.compaction_model import (
    compaction_summary_model as compaction_summary_model,  # noqa: PLC0414 - 显式注入 pytest fixture
)
from tests.support.rollout.compaction_application import (
    generate_and_adopt_compaction_candidate,
)
from tests.support.rollout.context_registry import (
    registry_db as registry_db,  # noqa: PLC0414 - 显式注入 pytest fixture
)


@pytest.fixture
def catalog_selection(catalog_workspace):
    return ToolSelectionStore(backyard_root=catalog_workspace / ".bkyd")


@pytest.fixture
async def catalog_runtime(catalog_workspace, catalog_selection):
    factory = MutableSchemaSessionFactory()
    owner = McpCatalogOwner(
        leases=ExternalResourceLeaseLedger(),
        raw_config={"servers": {"mini": {
            "enabled": True, "transport": "streamable_http", "url": "http://127.0.0.1:1/mini/mcp",
        }}},
        workspace_root=catalog_workspace, event_service=EventChannelService(), session_factory=factory,
    )
    await owner.start()
    registry = ResourceRegistry(
        publication_lock=owner.publication_lock, capture_validator=owner.validate_resource_capture,
    )
    resolver = ToolPolicyResolver(policy_defaults={"model_visible": False}, policy_rules={}, restrictions={})

    def policies(metadata):
        selection = catalog_selection.snapshot("default")
        return {entry.tool_id: resolver.resolve(
            entry, execution_override=selection.execution_overrides.get(entry.tool_id),
            model_visibility_override=selection.model_visibility_overrides.get(entry.tool_id),
        ) for entry in metadata}

    publisher = McpCatalogResourcePublisher(registry=registry, policy_resolver=policies)
    scope = LifetimeScope("catalog-runtime-test")
    scope.register(owner.subscribe_publication(publisher.publish), label="mcp-resource-publication")

    def republish():
        with owner.publication_lock:
            publisher.publish(owner.publication_snapshot())

    scope.register(catalog_selection.subscribe("default", republish), label="selection-publication")
    try:
        yield owner, factory, registry, scope
    finally:
        await scope.close()
        await owner.shutdown()


async def test_owner_schema_only_change_preserves_selected_guidance_bytes(catalog_runtime):
    owner, factory, registry, _scope = catalog_runtime
    before = registry.snapshot(MCP_TOOL_CATALOG_RESOURCE_ID)
    assert before.display_uri is None
    original_publication = owner.publication_snapshot()
    factory.session.minimum = 5
    factory.changed()
    assert not registry.snapshot(MCP_TOOL_CATALOG_RESOURCE_ID).available
    await drain_pending_relists(owner)
    after = registry.snapshot(MCP_TOOL_CATALOG_RESOURCE_ID)
    publication = owner.publication_snapshot()
    assert after.available
    assert canonical_json_bytes(after.payload) == canonical_json_bytes(before.payload)
    assert after.revision == before.revision == sha256_jcs(before.payload)
    assert len(canonical_json_bytes(after.payload)) == len(canonical_json_bytes(before.payload))
    assert after.members != before.members
    assert after.members[0].schema_hash != before.members[0].schema_hash
    assert publication.binding_ref.catalog_revision != original_publication.binding_ref.catalog_revision
    assert after.generation == before.generation + 1
    assert dict(after.source_lineage)[MCP_OWNER_CATALOG_SOURCE_ID] == publication.binding_ref.catalog_revision
    assert dict(after.source_lineage)[EXTENSION_CATALOG_SOURCE_ID] != dict(before.source_lineage)[EXTENSION_CATALOG_SOURCE_ID]
    assert set(after.payload) == {"content"}


async def test_owner_description_change_updates_actual_guidance(catalog_runtime):
    owner, factory, registry, _scope = catalog_runtime
    before = registry.snapshot(MCP_TOOL_CATALOG_RESOURCE_ID)
    factory.session.description = "新的真实指引正文"
    factory.changed()
    await drain_pending_relists(owner)
    after = registry.snapshot(MCP_TOOL_CATALOG_RESOURCE_ID)
    assert after.payload != before.payload
    assert "新的真实指引正文" in after.payload["content"]
    assert after.revision != before.revision


async def test_relist_failure_blocks_registry_and_preserves_last_valid(catalog_runtime):
    owner, factory, registry, _scope = catalog_runtime
    before = registry.snapshot(MCP_TOOL_CATALOG_RESOURCE_ID)
    factory.session.error = RuntimeError("controlled tools/list failed")
    factory.changed()
    await drain_pending_relists(owner)
    unavailable = registry.snapshot(MCP_TOOL_CATALOG_RESOURCE_ID)
    assert not unavailable.available
    assert unavailable.payload is None
    assert "RuntimeError" in unavailable.error
    assert "controlled tools/list failed" in unavailable.error
    assert registry.last_valid_snapshot(MCP_TOOL_CATALOG_RESOURCE_ID) == before
    assert unavailable.members == before.members
    assert unavailable.retained_revision == before.revision


@pytest.mark.parametrize("native_path", [
    "/private/mcp/catalog.json",
    r"C:\private\mcp\catalog.json",
    r"\\server\private\mcp\catalog.json",
    r"\\?\UNC\server\private\mcp\catalog.json",
])
@pytest.mark.parametrize("source", ["explicit", "notification"])
async def test_catalog_failure_publishes_safe_reason_and_bounded_diagnostics(
    catalog_runtime, native_path: str, source: str, caplog: pytest.LogCaptureFixture,
):
    owner, factory, registry, _scope = catalog_runtime
    before = registry.snapshot(MCP_TOOL_CATALOG_RESOURCE_ID)
    binding = owner.binding_snapshot()
    failure = PermissionError(errno.EACCES, "private server diagnostic", native_path)
    failure.winerror = 5
    factory.session.error = failure
    if source == "explicit":
        factory.session.supports_tool_list_changed = lambda: False
        with pytest.raises(McpCatalogRelistError) as raised:
            await owner.relist_servers_without_notifications()
        assert raised.value.__cause__ is failure
    else:
        factory.changed()
        await drain_pending_relists(owner)

    unavailable = registry.snapshot(MCP_TOOL_CATALOG_RESOURCE_ID)
    public_error = unavailable.error
    assert public_error == owner.list_servers()[0].last_relist_error
    assert public_error == owner.publication_snapshot().error
    if source == "explicit":
        assert public_error == str(raised.value)
    assert "server_id=mini" in public_error
    assert "relist" in public_error
    assert "PermissionError" in public_error
    assert "errno=13" in public_error
    assert "winerror=5" in public_error
    summary = json.loads(public_error[public_error.index("{"):])
    assert str(failure) == summary["message"]
    assert "private server diagnostic" in public_error
    assert all(record.exc_info is None for record in caplog.records)
    assert str(failure) in caplog.text
    assert not unavailable.available
    assert unavailable.payload is None
    assert registry.last_valid_snapshot(MCP_TOOL_CATALOG_RESOURCE_ID) == before
    assert unavailable.members == before.members
    assert unavailable.retained_revision == before.revision
    assert owner.binding_snapshot() == binding

    factory.session.error = None
    if source == "explicit":
        await owner.relist_servers_without_notifications()
    else:
        factory.changed()
        await drain_pending_relists(owner)
    assert registry.snapshot(MCP_TOOL_CATALOG_RESOURCE_ID).available
    assert owner.list_servers()[0].last_relist_error is None
    assert owner.publication_snapshot().error is None
    assert owner.binding_snapshot() == binding


async def test_subscription_is_released_by_runtime_scope(catalog_runtime):
    owner, factory, registry, scope = catalog_runtime
    before = registry.snapshot(MCP_TOOL_CATALOG_RESOURCE_ID)
    await scope.close()
    factory.session.description = "scope 关闭后的新指引"
    factory.changed()
    await drain_pending_relists(owner)
    assert owner.catalog_revision() != dict(before.source_lineage)[MCP_OWNER_CATALOG_SOURCE_ID]
    assert registry.snapshot(MCP_TOOL_CATALOG_RESOURCE_ID) == before


async def test_empty_catalog_keeps_explicit_lineage_and_custom_typed_members(catalog_workspace, extension_catalog_policy_resolver, monkeypatch):
    owner = McpCatalogOwner(
        leases=ExternalResourceLeaseLedger(),
        raw_config={"servers": {}}, workspace_root=catalog_workspace,
        event_service=EventChannelService(),
    )

    def custom(text: str) -> str:
        return text

    tool = StructuredTool.from_function(custom, name="local_echo", description="本地 custom target")
    from app.agents import model_tool_schema

    checked: list[dict[str, object]] = []
    validate_schema = model_tool_schema._checked_schema

    def validate_once(schema: dict[str, object], *, generated: bool = False):
        checked.append(schema)
        return validate_schema(schema, generated=generated)

    monkeypatch.setattr(model_tool_schema, "_checked_schema", validate_once)
    await owner.start()
    try:
        registry = ResourceRegistry()
        publisher = McpCatalogResourcePublisher(registry=registry, custom_tools=(tool,), policy_resolver=extension_catalog_policy_resolver)
        publisher.publish(owner.publication_snapshot())
        resource = registry.snapshot(MCP_TOOL_CATALOG_RESOURCE_ID)
        guidance = json.loads(resource.payload["content"])
        assert guidance["automatic_definitions"] == []
        assert guidance["navigation"][0]["tool_count"] == 1
        assert len(resource.members) == 1
        assert resource.members[0].member_id == "local_echo"
        assert resource.members[0].member_kind == "custom"
        assert resource.members[0].server_id is None
        assert dict(resource.source_lineage)[MCP_OWNER_CATALOG_SOURCE_ID] == owner.catalog_revision()
        assert dict(resource.source_lineage)[EXTENSION_CATALOG_SOURCE_ID].startswith("sha256:")
        assert {descriptor.facet for descriptor in registry.capture().descriptors} == {"activation", "definition"}
        definition, = (snapshot for snapshot in registry.capture().snapshots if snapshot.facet == "definition")
        assert definition.members == resource.members
        payload = definition.payload
        assert isinstance(payload, dict)
        schema = payload["input_schema"]
        assert isinstance(schema, dict)
        assert schema["properties"]["text"]["type"] == "string"
        assert checked == [schema]
        assert extension_schema_hash(checked[0]) == resource.members[0].schema_hash
    finally:
        await owner.shutdown()


@pytest.mark.parametrize("boundary", ["turn", "model_call"])
async def test_empty_guidance_reappears_after_cold_successor_without_identity_drift(
    catalog_runtime, registry_db, prepare_tool_context, boundary,
):
    owner, factory, _registry, _scope = catalog_runtime
    saver, session, connection, _accepted = registry_db
    thread = saver._storage.storage.main_thread_id(session)
    prepare_options = {"boundary": boundary, "checkpoint_ns": "model:guidance-successor"}
    factory.session.empty = True
    factory.changed()
    await drain_pending_relists(owner)
    empty, initial = prepare_tool_context("guidance-empty-initial", **prepare_options)
    initial_binding = next(binding for binding in initial.bindings if binding.resource_id == MCP_TOOL_CATALOG_RESOURCE_ID)
    initial_body = saver.read_resource_activation_payload(
        initial, initial_binding, checkpoint_ns=prepare_options["checkpoint_ns"],
        storage_owner=(session, thread),
    )
    assert json.loads(initial_body["content"])["navigation"] == []
    assert json.loads(initial_body["content"])["automatic_definitions"] == []
    initial_snapshot = saver.get_context_assembly(session, thread, assembly_id=empty["assembly_id"])
    contribution_id = f"source-full:{MCP_GUIDANCE_SOURCE_ID}:{initial_binding.revision}"
    ordinal = connection.execute(
        "SELECT source_ordinal FROM context_contributions WHERE contribution_id=?", (contribution_id,),
    ).fetchone()[0]

    factory.session.empty = False
    factory.changed()
    await drain_pending_relists(owner)
    prepare_tool_context("guidance-populated-before-restart", **prepare_options)
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as restarted:
        cold, _activation = prepare_tool_context(
            "guidance-populated-cold-successor", context_owner=restarted, **prepare_options,
        )
        cold_snapshot = restarted.get_context_assembly(session, thread, assembly_id=cold["assembly_id"])
        factory.session.empty = True
        factory.changed()
        await drain_pending_relists(owner)
        returned, activation = prepare_tool_context(
            "guidance-empty-after-cold-successor", context_owner=restarted, **prepare_options,
        )
        binding = next(binding for binding in activation.bindings if binding.resource_id == MCP_TOOL_CATALOG_RESOURCE_ID)
        assert binding.revision == initial_binding.revision
        assert binding.members == ()
        assert restarted.read_resource_activation_payload(
            activation, binding, checkpoint_ns=prepare_options["checkpoint_ns"],
            storage_owner=(session, thread),
        ) == initial_body
        returned_snapshot = restarted.get_context_assembly(session, thread, assembly_id=returned["assembly_id"])
        assert returned["tools"] == cold["tools"] == empty["tools"]
        assert returned_snapshot.seal_binding.prefix.state.epoch == initial_snapshot.seal_binding.prefix.state.epoch
        if boundary == "model_call":
            assert returned_snapshot.seal_binding.prefix.state.frames[:-1] == cold_snapshot.seal_binding.prefix.state.frames
            block, = parse_source_blocks(returned_snapshot.seal_binding.prefix.state.frames[-1].content)
            assert (block.source_identity, returned_snapshot.seal_binding.prefix.state.frames[-1].item_refs[0].source_revision,
                    block.operation, block.representation) == (
                MCP_GUIDANCE_SOURCE_ID, binding.revision, "update", "unified_diff",
            )
            populated, = parse_source_blocks(cold_snapshot.seal_binding.prefix.state.frames[-1].content)
            assert populated.representation == "unified_diff"
            assert block.base_revision is populated.base_revision is None
            populated_content = apply_source_unified_diff(initial_body["content"], populated.body)
            assert json.loads(populated_content)["navigation"]
            assert apply_source_unified_diff(populated_content, block.body) == initial_body["content"]
            factory.session.empty = False
            factory.changed()
            await drain_pending_relists(owner)
            repeated, _ = prepare_tool_context(
                "guidance-populated-again", context_owner=restarted, **prepare_options,
            )
            repeated_snapshot = restarted.get_context_assembly(session, thread, assembly_id=repeated["assembly_id"])
            repeated_frames = repeated_snapshot.seal_binding.prefix.state.frames
            assert repeated_frames[:-1] == returned_snapshot.seal_binding.prefix.state.frames
            assert parse_source_blocks(repeated_frames[-1].content) == (populated,)
            first_update_ref = cold_snapshot.seal_binding.prefix.state.frames[-1].item_refs[0]
            assert repeated_frames[-1].item_refs[0].ref_id != first_update_ref.ref_id
        else:
            # 当前真实 admission 的 Turn 尚未改变，目录刷新不能改写冻结输入。
            assert activation == _activation == initial
            assert returned_snapshot.seal_binding.prefix.state.frames == cold_snapshot.seal_binding.prefix.state.frames == initial_snapshot.seal_binding.prefix.state.frames
            assert returned_snapshot.seal_binding.prefix.state.prefix_hash == initial_snapshot.seal_binding.prefix.state.prefix_hash
        assert restarted.get_context_assembly(session, thread, assembly_id=empty["assembly_id"]) == initial_snapshot
        assert connection.execute(
            "SELECT source_ordinal FROM context_contributions WHERE contribution_id=?", (contribution_id,),
        ).fetchall() == [(ordinal,)]


async def test_compaction_keeps_extension_guidance_before_the_changing_history(
    catalog_runtime, catalog_selection, registry_db, prepare_tool_context, compaction_summary_model,
):
    _owner, _factory, registry, _scope = catalog_runtime
    saver, session, _connection, accepted = registry_db
    thread = saver._storage.storage.main_thread_id(session)
    manager = ContextSourceManager(owner=ContextSourceOwnerKey(session, thread), control_state_port=saver)
    manager.register(ContextSourceDescriptor(
        source_id="instruction:extension-guidance-test", source_kind="agent_instructions",
        name="Agent 说明", description="Agent 说明", internal_locator="runtime:extension-guidance-test",
        root_placement="root_eligible",
    ), tracking_status="tracked")
    manager.observe("instruction:extension-guidance-test", "这是独立的系统指令", revision=source_content_hash("这是独立的系统指令"))
    tool = registry.snapshot(MCP_TOOL_CATALOG_RESOURCE_ID).members[0].member_id
    catalog_selection.apply_changes(agent_id="default", changes={tool: (True, True)})
    before, _ = prepare_tool_context("guidance-before-compaction", context_source_manager=manager)
    original = before["snapshot"]
    system, guide, user = before["messages"]
    assert isinstance(system, SystemMessage)
    assert isinstance(guide, HumanMessage) and parse_source_blocks(guide.content)[0].source_identity == MCP_GUIDANCE_SOURCE_ID
    assert isinstance(user, HumanMessage) and user.content == "独立草稿"
    admission = saver.execution_admission(
        session, thread_id=thread, execution_id=accepted["initial_execution_id"],
    )
    checkpoint = empty_checkpoint()
    checkpoint["id"] = "extension-guidance-before-compaction"
    checkpoint["channel_values"] = {"messages": [user, AIMessage(
        id="guidance-compaction-source",
        content="这是压缩前会话内容，不属于扩展工具指引。\n" * 80,
    )]}
    checkpoint["channel_versions"] = {"messages": "1"}
    with (
        session_thread_owner_scope(MutationIntentOwner(session, thread), langgraph_thread_id=thread),
        execution_admission_scope(admission, langgraph_thread_id=thread),
    ):
        config = saver.put(build_checkpoint_config(thread), checkpoint, {"source": "loop"}, {"messages": "1"})
    await generate_and_adopt_compaction_candidate(
        saver, session_id=session, thread_id=thread, checkpoint_config=config, admission=admission,
        model=compaction_summary_model, candidate_id="guidance-compaction", task_id="guidance-compaction-task",
    )

    compacted, _ = prepare_tool_context("guidance-after-compaction", context_source_manager=manager)
    compiled = compacted["snapshot"].seal_binding.prefix.state
    assert compiled.epoch.reason.value == "compaction"
    assert tuple(frame.frame_bytes() for frame in compiled.frames[:2]) == tuple(
        frame.frame_bytes() for frame in original.seal_binding.prefix.state.frames[:2]
    )
    system_after, guide_after, summary, *_ = compacted["messages"]
    assert isinstance(system_after, SystemMessage) and system_after.content == system.content
    assert guide_after.content == guide.content and isinstance(guide_after, HumanMessage)
    assert summary.response_metadata["compaction_summary"] is True
    assert compacted["tools"] == before["tools"]
    assert saver.get_context_assembly(session, thread, assembly_id=original.assembly_id) == original

    catalog_selection.apply_changes(agent_id="default", changes={tool: (True, False)})
    updated, _ = prepare_tool_context("guidance-after-hide", context_source_manager=manager)
    changed = updated["snapshot"].seal_binding.prefix.state
    assert changed.epoch == compiled.epoch
    assert changed.frames[:-1] == compiled.frames
    delta, = parse_source_blocks(changed.frames[-1].content)
    assert delta.source_identity == MCP_GUIDANCE_SOURCE_ID and delta.operation == "update"
    baseline, = parse_source_blocks(guide_after.content)
    assert json.loads(apply_source_unified_diff(baseline.body, delta.body))["automatic_definitions"] == []


async def test_owner_freeze_seal_and_restart_use_exact_guidance_and_members(
    catalog_runtime, registry_db, prepare_tool_context, monkeypatch,
):
    _owner, factory, registry, _scope = catalog_runtime
    saver, session, _connection, _accepted = registry_db
    thread = saver._storage.storage.main_thread_id(session)
    first, before = prepare_tool_context("owner-guidance-first", exact_replay=True)
    parent = next(binding for binding in before.bindings if binding.resource_id == MCP_TOOL_CATALOG_RESOURCE_ID)
    assert parent.display_uri is None
    original_body = saver.read_resource_activation_payload(
        before, parent, storage_owner=(session, thread),
    )
    original = saver.get_context_assembly(session, thread, assembly_id=first["assembly_id"])
    assert [tool["function"]["name"] for tool in first["tools"]] == ["invoke_extension_tool"]
    (guidance, member, block), = (
        (frame, ref, block) for frame in original.seal_binding.prefix.state.frames
        if frame.role == "user" and frame.source_protocol is not None
        for ref, block in zip(frame.item_refs, parse_source_blocks(frame.content), strict=True)
        if ref.source_identity == MCP_GUIDANCE_SOURCE_ID
    )
    assert (block.source_identity, member.source_revision, block.body, block.source_kind, block.root_placement) == (
        MCP_GUIDANCE_SOURCE_ID, parent.revision, original_body["content"], "mcp_tool_catalog", "tail_only",
    )
    assert any(message.content == guidance.content for message in first["messages"])

    factory.session.minimum = 5
    factory.changed()
    await drain_pending_relists(_owner)
    second, after = prepare_tool_context("owner-guidance-schema-only", exact_replay=True)
    changed = next(binding for binding in after.bindings if binding.resource_id == MCP_TOOL_CATALOG_RESOURCE_ID)
    assert parent.revision == changed.revision
    assert parent.content_hash == changed.content_hash
    before_definition, = (binding for binding in before.bindings if binding.facet == "definition")
    after_definition, = (binding for binding in after.bindings if binding.facet == "definition")
    assert before_definition.revision != after_definition.revision
    assert before.bindings_hash != after.bindings_hash
    assert parent.members[0].schema_hash != changed.members[0].schema_hash
    assert saver.read_resource_activation_payload(
        after, changed, storage_owner=(session, thread),
    ) == original_body
    later = saver.get_context_assembly(session, thread, assembly_id=second["assembly_id"])
    assert second["tools"] == first["tools"]
    assert [(ref.source_revision, ref.content_hash, ref.tools) for ref in later.tool_set_refs] == [
        (ref.source_revision, ref.content_hash, ref.tools) for ref in original.tool_set_refs
    ]
    assert later.plan_hash == original.plan_hash
    assert later.request_hash is not None and later.request_hash == original.request_hash
    assert later.seal_binding.prefix.state.epoch == original.seal_binding.prefix.state.epoch
    assert later.seal_binding.prefix.state.epoch.reason.value != "toolset_changed"
    assert after.activation_provenance_hash != before.activation_provenance_hash
    assert second["messages"] == first["messages"]

    def forbid_live_capture():
        raise AssertionError("sealed retry 不得读取 live Registry")

    with monkeypatch.context() as patch:
        patch.setattr(registry, "capture", forbid_live_capture)
        retry, restored_activation = prepare_tool_context("owner-guidance-first", exact_replay=True)
    assert retry["messages"] == first["messages"]
    assert restored_activation == before
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as restarted:
        restored = restarted.load_sealed_resource_activation(
            session, thread_id=thread, assembly_id=second["assembly_id"],
            model_call_id=later.model_call_id,
        )
        ref = next(binding for binding in restored.bindings if binding.resource_id == MCP_TOOL_CATALOG_RESOURCE_ID)
        assert ref.display_uri is None
        assert ref.members == changed.members
        assert restarted.read_resource_activation_payload(
            restored, ref, storage_owner=(session, thread),
        ) == original_body


async def test_connection_identity_survives_cold_seal_without_changing_wire_hash(
    catalog_runtime, registry_db, prepare_tool_context,
):
    owner, _factory, _registry, _scope = catalog_runtime
    saver, session, _connection, _accepted = registry_db
    thread = saver._storage.storage.main_thread_id(session)
    first, frozen = prepare_tool_context("execution-identity-first", exact_replay=True)
    assembly = saver.get_context_assembly(session, thread, assembly_id=first["assembly_id"])
    parent, = (binding for binding in frozen.bindings if binding.resource_id == MCP_TOOL_CATALOG_RESOURCE_ID)
    sealed_member, = parent.members
    await owner.shutdown()
    await owner.start()
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
        restored = cold.load_sealed_resource_activation(
            session, thread_id=thread, assembly_id=assembly.assembly_id,
            model_call_id=assembly.model_call_id,
        )
        restored_parent, = (binding for binding in restored.bindings if binding.resource_id == MCP_TOOL_CATALOG_RESOURCE_ID)
        assert restored_parent.members == (sealed_member,)
        dispatch = restore_frozen_extension_dispatch(
            snapshot=restored, binding=restored_parent, model_call_id=assembly.model_call_id,
            payload=cold.read_resource_activation_payload(restored, restored_parent, storage_owner=(session, thread)),
        )
        sealed_target = dispatch.binding_ref.resolve(sealed_member.member_id)
        assert sealed_target.connection_ref == sealed_member.revision
        with pytest.raises(ExtensionTargetResolutionError, match="原连接"):
            owner._resolve_execution_handle(sealed_target)
    second, fresh = prepare_tool_context("execution-identity-fresh", exact_replay=True)
    fresh_parent, = (binding for binding in fresh.bindings if binding.resource_id == MCP_TOOL_CATALOG_RESOURCE_ID)
    assert fresh_parent.members[0].revision != sealed_member.revision
    later = saver.get_context_assembly(session, thread, assembly_id=second["assembly_id"])
    assert first["messages"] == second["messages"] and first["tools"] == second["tools"]
    assert later.request_hash is not None and later.request_hash == assembly.request_hash
    assert later.plan_hash == assembly.plan_hash
    assert later.seal_binding.prefix.state.epoch == assembly.seal_binding.prefix.state.epoch
    assert fresh.activation_provenance_hash != frozen.activation_provenance_hash


async def test_capture_rejects_stale_connection_with_identical_catalog_generation(catalog_runtime):
    owner, _factory, registry, _scope = catalog_runtime
    capture = registry.capture()
    parent = next(snapshot for snapshot in capture.snapshots if snapshot.resource_id == MCP_TOOL_CATALOG_RESOURCE_ID)
    member, = parent.members
    stale_parent = replace(parent, members=(replace(
        member, revision="mcp-connection:v1:" + "f" * 32 + ":1",
    ),))
    stale_capture = ResourceRegistryCapture(
        descriptors=capture.descriptors, snapshots=(stale_parent,), resource_kinds=capture.resource_kinds,
    )
    assert stale_parent.revision == parent.revision and stale_parent.generation == parent.generation
    with pytest.raises(McpCatalogError, match="唯一 Owner publication 不一致"):
        owner.validate_resource_capture(stale_capture)
    owner.validate_resource_capture(capture)


@pytest.mark.parametrize("invalid", ["missing_receipt", "changed_content"])
async def test_guidance_seal_rejects_invalid_receipt_or_body_atomically(
    catalog_runtime, registry_db, prepare_tool_context, monkeypatch, invalid,
):
    owner, factory, _registry, _scope = catalog_runtime
    saver, session, connection, accepted = registry_db
    thread = saver._storage.storage.main_thread_id(session)
    first, _activation = prepare_tool_context("guidance-guard-first")
    original = saver.get_context_assembly(session, thread, assembly_id=first["assembly_id"])
    original_bytes = canonical_json_bytes(original.to_dict())
    counts = tuple(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                   for table in ("context_assemblies", "context_assembly_selections", "resource_activation_assembly_bindings"))
    if invalid == "missing_receipt":
        factory.session.description = "实际推进的 MCP 指引正文"
        factory.changed()
        await drain_pending_relists(owner)
    else:
        admission = saver.execution_admission(
            session, thread_id=thread, execution_id=accepted["initial_execution_id"],
        )
        checkpoint = empty_checkpoint()
        checkpoint["id"] = "guidance-guard-checkpoint"
        checkpoint["channel_values"] = {"messages": []}
        checkpoint["channel_versions"] = {"messages": "1"}
        with (
            session_thread_owner_scope(MutationIntentOwner(session, thread), langgraph_thread_id=thread),
            execution_admission_scope(admission, langgraph_thread_id=thread),
        ):
            config = saver.put(build_checkpoint_config(thread), checkpoint, {"source": "loop"}, {"messages": "1"})
            saver.rewind(config, checkpoint_id=checkpoint["id"])

    compile_prefix = seal_preparation.compile_prefix_context

    def corrupt_preparation(*args, **kwargs):
        plan, preparation = compile_prefix(*args, **kwargs)
        if invalid == "missing_receipt":
            preparation = replace(preparation, source_revisions=tuple(
                source for source in preparation.source_revisions if source.source_id != MCP_GUIDANCE_SOURCE_ID
            ))
        else:
            assert preparation.transition is not None
            preparation = replace(preparation, prefix_state=replace(preparation.prefix_state, frames=tuple(
                replace(frame, content=render_source_blocks(tuple(
                    replace(block, body="同 revision 的伪造指引正文") if block.source_identity == MCP_GUIDANCE_SOURCE_ID else block
                    for block in parse_source_blocks(frame.content)
                )))
                if any(ref.source_identity == MCP_GUIDANCE_SOURCE_ID for ref in frame.item_refs) else frame
                for frame in preparation.prefix_state.frames
            )))
        return plan, preparation

    monkeypatch.setattr(seal_preparation, "compile_prefix_context", corrupt_preparation)
    if invalid == "missing_receipt":
        with pytest.raises(ItemSchemaError, match="缺少冻结 CSM delta 的 applied 回执"):
            prepare_tool_context("guidance-guard-invalid:" + invalid)
    else:
        with pytest.raises(ValueError, match="source-mismatch: source 来源块与 sealed 正文或绑定不一致"):
            prepare_tool_context("guidance-guard-invalid:" + invalid)
    assert tuple(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                 for table in ("context_assemblies", "context_assembly_selections", "resource_activation_assembly_bindings")) == counts
    assert canonical_json_bytes(saver.get_context_assembly(session, thread, assembly_id=original.assembly_id).to_dict()) == original_bytes
    assert connection.execute(
        "SELECT tracking_status,latest_visible_committed_revision FROM context_source_control_states WHERE source_id=?",
        (MCP_GUIDANCE_SOURCE_ID,),
    ).fetchone() == ("tracked", next(binding.revision for binding in _activation.bindings
                                    if binding.resource_id == MCP_TOOL_CATALOG_RESOURCE_ID))


@pytest.mark.parametrize("boundary", ["model_call", "turn"])
async def test_selection_publication_injects_full_definition_at_allowed_boundary(
    catalog_runtime, catalog_selection, registry_db, prepare_tool_context, boundary,
):
    _owner, factory, registry, _scope = catalog_runtime
    saver, session, _connection, _accepted = registry_db
    thread = saver._storage.storage.main_thread_id(session)
    options = {"boundary": boundary, "checkpoint_ns": f"model:visibility-{boundary}", "exact_replay": True}
    first, frozen = prepare_tool_context("visibility-initial", **options)
    parent, = (binding for binding in frozen.bindings if binding.resource_id == MCP_TOOL_CATALOG_RESOURCE_ID)
    original = saver.read_resource_activation_payload(frozen, parent, checkpoint_ns=options["checkpoint_ns"], storage_owner=(session, thread))
    assert json.loads(original["content"])["automatic_definitions"] == []
    list_calls = factory.session.list_calls
    catalog_selection.apply_changes(agent_id="default", changes={"mcp__mini__echo": (True, True)})
    published = registry.snapshot(MCP_TOOL_CATALOG_RESOURCE_ID)
    definition, = json.loads(published.payload["content"])["automatic_definitions"]
    assert definition["tool_name"] == "mcp__mini__echo"
    assert definition["input_schema"]["properties"]["text"]["minLength"] == 1
    assert definition["input_schema"]["required"] == ["text"]
    assert factory.session.list_calls == list_calls
    second, activation = prepare_tool_context("visibility-enabled", **options)
    new_parent, = (binding for binding in activation.bindings if binding.resource_id == MCP_TOOL_CATALOG_RESOURCE_ID)
    selected = saver.read_resource_activation_payload(activation, new_parent, checkpoint_ns=options["checkpoint_ns"], storage_owner=(session, thread))
    assert selected == (published.payload if boundary == "model_call" else original)
    snapshot = saver.get_context_assembly(session, thread, assembly_id=second["assembly_id"])
    prior = saver.get_context_assembly(session, thread, assembly_id=first["assembly_id"])
    assert second["tools"] == first["tools"]
    assert snapshot.seal_binding.prefix.state.epoch == prior.seal_binding.prefix.state.epoch
    assert snapshot.request_hash is not None and prior.request_hash is not None
    assert (snapshot.request_hash != prior.request_hash) == (boundary == "model_call")
    third, _ = prepare_tool_context("visibility-stable", **options)
    assert third["messages"] == second["messages"], "同一完整定义不能在稳定后继重复投递"
    with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as restarted:
        retry, _ = prepare_tool_context("visibility-enabled", context_owner=restarted, **options)
        assert retry["messages"] == second["messages"]
    assert saver.read_resource_activation_payload(frozen, parent, checkpoint_ns=options["checkpoint_ns"], storage_owner=(session, thread)) == original


async def test_disabling_selection_preserves_known_members_and_republishes_guidance(
    catalog_runtime, catalog_selection,
):
    _owner, _factory, registry, scope = catalog_runtime
    before = registry.snapshot(MCP_TOOL_CATALOG_RESOURCE_ID)
    catalog_selection.apply_changes(agent_id="default", changes={"mcp__mini__echo": (False, False)})
    disabled = registry.snapshot(MCP_TOOL_CATALOG_RESOURCE_ID)
    assert disabled.members == before.members
    assert json.loads(disabled.payload["content"])["navigation"] == []
    catalog_selection.apply_changes(agent_id="default", changes={"mcp__mini__echo": (True, False)})
    assert registry.snapshot(MCP_TOOL_CATALOG_RESOURCE_ID) == before
    await scope.close()
    catalog_selection.apply_changes(agent_id="default", changes={"mcp__mini__echo": (True, True)})
    assert registry.snapshot(MCP_TOOL_CATALOG_RESOURCE_ID) == before, "runtime 释放后不得保留选择订阅"
