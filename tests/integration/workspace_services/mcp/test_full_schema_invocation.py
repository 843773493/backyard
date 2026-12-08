"""真实 HTTP SDK、正式 stdio 桥、固定信封与 Server 收据。"""

from __future__ import annotations

import asyncio
import json

import pytest
from boxteam_plugin_sdk.lifecycle import LifetimeScope
from langchain_core.messages import ToolMessage

from app.agents.model_tool_schema import export_model_tool_json_schema
from app.agents.policy.tool_capability import ToolPolicyResolver
from app.agents.tool_invocation_context import ToolInvocationContext
from app.agents.tools.extension_invocation import (
    create_extension_tool_invoker_tool,
    sealed_extension_catalog_binding_resolver,
)
from app.agents.tools.tool_discovery import create_search_tools_tool
from app.core.execution_admission_context import execution_admission_scope
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)
from app.services.infrastructure.mcp import McpCatalogRelistError
from app.services.infrastructure.mcp.catalog_publication import (
    McpCatalogResourcePublisher,
)
from app.services.infrastructure.mcp.extension_catalog import (
    MCP_TOOL_CATALOG_RESOURCE_ID,
    extension_schema_hash,
)
from app.services.infrastructure.mcp.frozen_catalog import (
    restore_frozen_extension_dispatch,
    restore_frozen_tool_catalog,
)
from app.services.infrastructure.resource_platform.registry.semantic_registry import (
    ResourceRegistry,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.tool_output_store import ToolOutputStore
from tests.support.mcp.schema_runtime import SchemaServerCase
from tests.support.mcp.schema_runtime import (
    schema_server_case as schema_server_case,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.schema_server import (
    RESULT_AUDIO_BASE64,
    RESULT_IMAGE_BASE64,
)
from tests.support.rollout.context_registry import (
    registry_db as registry_db,  # noqa: PLC0414 - 显式注入 pytest fixture
)


async def test_real_http_lifecycle_is_owned_across_distinct_caller_tasks(
    schema_server_case: SchemaServerCase,
) -> None:
    case = schema_server_case
    await asyncio.create_task(case.owner.start())
    runtimes = tuple(case.owner._runtimes.values())
    try:
        for runtime in runtimes:
            record = case.owner._leases.get(runtime.connection_ref)
            assert record is not None and record.status == "running" and record.process is None
            cold = ExternalResourceLeaseLedger(state_path=case.workspace_root / ".boxteam/resources.sqlite")
            assert cold.get(runtime.connection_ref) == record
        case.publish({"type": "object", "required": ["text"]})
        await asyncio.create_task(case.owner.relist_servers_without_notifications())
        result = await asyncio.create_task(case.invoker().ainvoke({
            "tool_name": "mcp__schema__probe", "arguments": {"text": "独立调用 task"},
        }))
        assert result
        assert case.received() == [{"name": "probe", "arguments": {"text": "独立调用 task"}}]
    finally:
        await asyncio.create_task(case.owner.shutdown())
    assert not case.owner.started
    for runtime in runtimes:
        assert runtime._task is not None and runtime._task.done() and not runtime.running
        record = case.owner._leases.get(runtime.connection_ref)
        assert record is not None and record.status == "stopped" and record.process is None


@pytest.mark.parametrize("result_mode", ["success", "error"])
async def test_real_bridge_envelope_keeps_protocol_status_media_and_structured_content(
    schema_server_case: SchemaServerCase, result_mode: str,
) -> None:
    async with schema_server_case.started() as case:
        invoker = case.invoker()
        arguments = {
            "result_mode": result_mode, "config": {"public": True}, "run_manager": "public",
            "callbacks": "public", "tool_name": "public", "tool_call_id": "public",
        }
        events = [event async for event in invoker.astream_events({
            "type": "tool_call", "id": "protocol-result", "name": invoker.name,
            "args": {"tool_name": "mcp__schema__probe", "arguments": arguments},
        })]
        assert [(event["event"], event["name"]) for event in events] == [
            ("on_tool_start", invoker.name), ("on_tool_end", invoker.name),
        ]
        output = events[-1]["data"].get("output")
        assert isinstance(output, ToolMessage)
        result = output
        assert result.status == result_mode and result.tool_call_id == "protocol-result"
        assert result.name == invoker.name
        assert result.artifact == {"structured_content": {"receipt": {"name": "probe", "arguments": arguments}}}
        assert isinstance(result.content, list)
        content = result.content
        assert [block.get("type") if isinstance(block, dict) else "text" for block in content] == [
            "text", "image", "audio", "file", "text",
        ]
        image, audio, file, embedded_text = content[1:]
        assert isinstance(image, dict) and image["base64"] == RESULT_IMAGE_BASE64
        assert isinstance(audio, dict) and audio["base64"] == RESULT_AUDIO_BASE64
        assert isinstance(file, dict) and file["url"] == "https://example.invalid/report"
        assert isinstance(embedded_text, dict) and embedded_text["text"] == "嵌入正文"
        assert case.received() == [{"name": "probe", "arguments": arguments}]


@pytest.mark.parametrize("schema, valid, invalid", [
    ({"type": "object", "required": ["value"]}, {"value": "yes", "extra": 1}, {}),
    ({"type": "object", "additionalProperties": {"type": "string"}},
     {"runtime": "public", "callbacks": "public", "extra": "保留"}, {"extra": 2}),
    ({"type": "object", "$defs": {"kind": {"enum": ["a", "b"]}},
      "properties": {"nested": {"type": "object", "properties": {"kind": {"$ref": "#/$defs/kind"}},
                                  "required": ["kind"], "additionalProperties": False}},
      "required": ["nested"], "additionalProperties": False},
     {"nested": {"kind": "a"}}, {"nested": {"kind": "c"}}),
    ({"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "integer"}},
      "oneOf": [{"required": ["a"]}, {"required": ["b"]}], "additionalProperties": False},
     {"a": "yes"}, {"a": "yes", "b": 1}),
    ({"type": "object", "properties": {"value": {"type": "string"}},
      "required": ["value"], "additionalProperties": False}, {"value": "yes"}, {"value": "yes", "extra": 1}),
])
async def test_full_contract_reaches_handler_and_invalid_call_is_paired(
    schema_server_case: SchemaServerCase, schema, valid, invalid,
) -> None:
    async with schema_server_case.started() as case:
        case.publish(schema)
        await case.owner.relist_servers_without_notifications()
        target = case.owner.get_tools()[0]
        assert case.owner.binding_snapshot().resolve(target.name).schema_hash == extension_schema_hash(
            export_model_tool_json_schema(target),
        )
        invoker = case.invoker()
        accepted = await invoker.ainvoke({
            "type": "tool_call", "id": "schema-valid", "name": invoker.name,
            "args": {"tool_name": target.name, "arguments": valid},
        })
        assert isinstance(accepted, ToolMessage)
        assert accepted.tool_call_id == "schema-valid"
        assert accepted.status == "success"
        assert case.received() == [{"name": "probe", "arguments": valid}]
        rejected = await invoker.ainvoke({
            "type": "tool_call", "id": "schema-invalid", "name": invoker.name,
            "args": {"tool_name": target.name, "arguments": invalid},
        })
        assert isinstance(rejected, ToolMessage)
        assert rejected.tool_call_id == "schema-invalid"
        assert rejected.status == "error"
        assert "参数校验失败" in rejected.content
        assert case.received() == [{"name": "probe", "arguments": valid}]


@pytest.mark.parametrize("changes", [
    {"required": ["value"]},
    {"additionalProperties": False},
    {"$defs": {"value": {"enum": ["a"]}}},
    {"anyOf": [{"required": ["value"]}]},
])
async def test_top_level_contract_change_moves_identity_and_rejects_old_binding(
    schema_server_case: SchemaServerCase, changes,
) -> None:
    async with schema_server_case.started() as case:
        schema = {"type": "object", "properties": {"value": {"type": "string"}}}
        case.publish(schema)
        await case.owner.relist_servers_without_notifications()
        sealed = case.owner.binding_snapshot()
        old_hash = sealed.resolve("mcp__schema__probe").schema_hash
        case.publish({**schema, **changes})
        await case.owner.relist_servers_without_notifications()
        current = case.owner.binding_snapshot()
        assert current.catalog_revision != sealed.catalog_revision
        assert current.resolve("mcp__schema__probe").schema_hash != old_hash
        invoker = create_extension_tool_invoker_tool(
            case.owner.get_tools(), catalog_binding_resolver=sealed_extension_catalog_binding_resolver(sealed),
            target_resolver=case.execution_target,
        )
        result = await invoker.ainvoke({
            "type": "tool_call", "id": "stale-contract", "name": invoker.name,
            "args": {"tool_name": "mcp__schema__probe", "arguments": {"value": "a"}},
        })
        assert isinstance(result, ToolMessage)
        assert result.tool_call_id == "stale-contract" and result.status == "error"
        assert "schema 不一致" in result.content
        assert case.received() == []


@pytest.mark.parametrize("schema", [
    {"type": "object", "$schema": "https://unsupported.invalid/schema"},
    {"type": "object", "$ref": "https://offline.invalid/schema"},
    {"type": "object", "$ref": "#/$defs/missing"},
])
async def test_invalid_schema_refresh_fails_without_partial_publication(
    schema_server_case: SchemaServerCase, schema,
) -> None:
    async with schema_server_case.started() as case:
        revision = case.owner.catalog_revision()
        case.publish(schema)
        with pytest.raises(McpCatalogRelistError):
            await case.owner.relist_servers_without_notifications()
        assert case.owner.catalog_revision() == revision
        assert case.received() == []


@pytest.mark.parametrize("large_schema", [False, True])
async def test_search_frozen_full_definition_then_execute_real_bridge(
    schema_server_case: SchemaServerCase, registry_db, frozen_provider_activation, large_schema: bool,
    extension_catalog_policy_resolver,
) -> None:
    async with schema_server_case.started() as case:
        schema = {
            "type": "object", "$defs": {"mode": {"enum": ["read", "write"]}},
            "properties": {"mode": {"$ref": "#/$defs/mode"}}, "required": ["mode"],
            "additionalProperties": {"type": "string"},
        }
        if large_schema:
            schema["$defs"]["mode"]["description"] = "完整大定义" * 6000
        case.publish(schema)
        await case.owner.relist_servers_without_notifications()
        registry = ResourceRegistry(publication_lock=case.owner.publication_lock, capture_validator=case.owner.validate_resource_capture)
        publisher = McpCatalogResourcePublisher(registry=registry, policy_resolver=extension_catalog_policy_resolver)
        scope = LifetimeScope("stdio-discovery")
        scope.register(case.owner.subscribe_publication(publisher.publish), label="stdio-publication")
        try:
            saver, session, _connection, accepted = registry_db
            thread = saver._storage.storage.main_thread_id(session)
            admission = saver.execution_admission(session, thread_id=thread, execution_id=accepted["initial_execution_id"])
            with (session_thread_owner_scope(MutationIntentOwner(session, thread), langgraph_thread_id=thread),
                  execution_admission_scope(admission, langgraph_thread_id=thread)):
                activation = frozen_provider_activation(saver, registry=registry, plan_creation_idempotency_key="stdio-discovery")
            frozen = activation["activation_snapshot"]

            def catalog(owner):
                return restore_frozen_tool_catalog(
                    frozen, lambda snapshot, binding: owner.read_resource_activation_payload(snapshot, binding, storage_owner=(session, thread)),
                )

            resolver = ToolPolicyResolver(policy_defaults={"model_visible": False}, policy_rules={}, restrictions={})
            store = ToolOutputStore(workspace_root=case.workspace_root)

            invocation_context = ToolInvocationContext()
            search = create_search_tools_tool(
                catalog_resolver=lambda: catalog(saver),
                policy_resolver=lambda frozen_catalog: {
                    definition.metadata.tool_id: resolver.resolve(definition.metadata) for definition in frozen_catalog.definitions
                },
                tool_output_store=store, session_id=session,
                invocation_context=invocation_context, response_byte_limit=store.inline_byte_limit,
            )
            token = invocation_context.set_tool_call_id("search-stdio")
            try:
                found = await search.ainvoke({"type": "tool_call", "id": "search-stdio", "name": search.name,
                                             "args": {"query": "probe"}})
            finally:
                invocation_context.reset_tool_call_id(token)
            assert isinstance(found, ToolMessage) and found.tool_call_id == "search-stdio"
            assert isinstance(found.content, str)
            entry, = json.loads(found.content)["results"]
            target = case.owner.get_tools()[0]
            if large_schema:
                assert entry["schema_state"] == "needs_read" and "input_schema" not in entry
                full = json.loads(store.read(session, entry["read_path"], entry["byte_count"]).data)
            else:
                assert entry["schema_state"] == "inline_complete"
                full = entry
            assert full["input_schema"] == export_model_tool_json_schema(target)
            assert entry["schema_hash"] == case.owner.binding_snapshot().resolve(target.name).schema_hash
            assert entry["effective_policy"]["model_visible"] is False
            assert case.received() == []
            parent, = (binding for binding in frozen.bindings if binding.resource_id == MCP_TOOL_CATALOG_RESOURCE_ID)
            dispatch = restore_frozen_extension_dispatch(
                snapshot=frozen, binding=parent, model_call_id=activation["model_call_id"],
                payload=saver.read_resource_activation_payload(frozen, parent, storage_owner=(session, thread)),
            )
            invoker = create_extension_tool_invoker_tool(
                case.owner.get_tools(), catalog_binding_resolver=sealed_extension_catalog_binding_resolver(dispatch.binding_ref),
                target_resolver=case.execution_target,
            )
            result = await invoker.ainvoke({
                "type": "tool_call", "id": "invoke-after-search", "name": entry["invocation"]["entry_point"],
                "args": {"tool_name": entry["tool_id"], "arguments": {"mode": "read", "runtime": "原样传递", "extra": "保留"}},
            })
            assert isinstance(result, ToolMessage) and result.status == "success"
            assert result.tool_call_id == "invoke-after-search"
            assert case.received() == [{"name": "probe", "arguments": {"mode": "read", "runtime": "原样传递", "extra": "保留"}}]
            with RolloutCheckpointSaver(saver._storage.storage.sessions_dir) as cold:
                assert catalog(cold) == catalog(saver)
        finally:
            await scope.close()


async def test_real_http_reconnect_rejects_sealed_old_handle_and_executes_fresh_binding(
    schema_server_case: SchemaServerCase,
) -> None:
    async with schema_server_case.started() as case:
        sealed = case.owner.binding_snapshot()
        invoker = case.invoker()
        await case.owner.shutdown()
        await case.owner.start()
        fresh = case.owner.binding_snapshot()
        assert fresh.catalog_revision == sealed.catalog_revision
        assert fresh.resolve("mcp__schema__probe").schema_hash == sealed.resolve("mcp__schema__probe").schema_hash
        rejected = await invoker.ainvoke({
            "type": "tool_call", "id": "old-connection", "name": invoker.name,
            "args": {"tool_name": "mcp__schema__probe", "arguments": {"text": "旧调用"}},
        })
        assert isinstance(rejected, ToolMessage)
        assert rejected.tool_call_id == "old-connection" and rejected.status == "error"
        assert "原连接" in rejected.content
        assert case.received() == [], "旧调用不能发送到新进程"
        accepted = await case.invoker().ainvoke({
            "type": "tool_call", "id": "new-connection", "name": invoker.name,
            "args": {"tool_name": "mcp__schema__probe", "arguments": {"text": "新调用"}},
        })
        assert isinstance(accepted, ToolMessage)
        assert accepted.tool_call_id == "new-connection" and accepted.status == "success"
        assert case.received() == [{"name": "probe", "arguments": {"text": "新调用"}}]
