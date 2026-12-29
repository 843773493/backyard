"""真实 LangChain 工具入参、发起归属与单链传输；网络在端口处替换。"""

import json
from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.agents.model_tool_schema import (
    export_model_tool_json_schema,
    validate_model_tool_arguments,
)
from app.agents.tools.resource_search import (
    create_discover_workspaces_tool,
    create_search_resources_tool,
)
from app.core.execution_identity import (
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.schemas.gateway.search import GatewayWorkspaceDiscoveryResultsDTO
from app.schemas.search_federation import FederatedSearchEventDTO

WORKSPACE = "11111111-1111-4111-8111-111111111111"
GATEWAY = "gateway_0123456789abcdef0123456789abcdef"


class SearchProbe:
    def __init__(self) -> None:
        self.calls = []

    async def search(self, request, *, request_id, connection_id) -> AsyncIterator[FederatedSearchEventDTO]:
        self.calls.append(("search", request, request_id, connection_id))
        yield FederatedSearchEventDTO.model_validate({
            "sequence": 1, "request_id": request_id, "type": "end",
            "summary": {"state": "complete", "branches": [], "returned_results": 0},
        })

    async def discover_workspaces(self, **arguments):
        self.calls.append(("discover", arguments))
        return GatewayWorkspaceDiscoveryResultsDTO.model_validate({
            "items": [{"owner": {"gateway_id": GATEWAY, "workspace_id": WORKSPACE}, "name": "project",
                       "navigation_node_id": "a", "breadcrumb_node_ids": [], "breadcrumb_names": []}],
            "gateway_id": GATEWAY, "query": arguments["query"], "resolved_at": "2026-11-03T00:00:00Z", "complete": True,
        })


@pytest.fixture
def search_context():
    probe = SearchProbe()
    context = SimpleNamespace(
        workspace_session_context_client=SimpleNamespace(resource_search=probe),
        session_context_query_service=SimpleNamespace(workspace_id=WORKSPACE),
        invocation_context=SimpleNamespace(require_operation_id=lambda operation: f"operation-{operation}"),
    )
    token = set_current_gateway_id(GATEWAY)
    try:
        yield context, probe
    finally:
        reset_current_gateway_id(token)


async def test_default_tool_scope_uses_execution_owner_not_active_navigation(search_context):
    context, probe = search_context
    tool = create_search_resources_tool(context)
    result = json.loads(await tool.ainvoke({"queries": [{"category": "catalog", "query": "x"}]}))
    assert result[0]["type"] == "end" and result[0]["request_id"] == "operation-search_resources"
    _, request, request_id, connection_id = probe.calls[0]
    assert connection_id is None
    assert request.scope.mode == "origin"
    assert request.scope.origin.model_dump() == {"gateway_id": GATEWAY, "workspace_id": WORKSPACE}
    assert request_id == "operation-search_resources"
    assert "request_id" not in export_model_tool_json_schema(tool)["properties"]


async def test_selected_uris_keep_same_workspace_uuid_on_different_gateways(search_context):
    context, probe = search_context
    tool = create_search_resources_tool(context)
    remote = "gateway_" + "f" * 32
    scope = {"mode": "selected", "uris": [f"backyard://{remote}/workspace/{WORKSPACE}", f"backyard://workspace/{WORKSPACE}"]}
    arguments = validate_model_tool_arguments(tool, {"scope": scope, "queries": [{"category": "catalog", "query": "x"}]})
    await tool.ainvoke(arguments)
    assert len(probe.calls) == 1
    assert probe.calls[0][1].model_dump(mode="json", exclude_defaults=True)["scope"] == {
        "mode": "selected", "owners": [{"gateway_id": gateway, "workspace_id": WORKSPACE} for gateway in (remote, GATEWAY)],
    }


async def test_resume_reuses_frozen_scope_and_branch_cursor(search_context):
    context, probe = search_context
    tool = create_search_resources_tool(context)
    owner = {"gateway_id": GATEWAY, "workspace_id": WORKSPACE}
    uri = f"backyard://{GATEWAY}/workspace/{WORKSPACE}"
    frozen = {"mode": "selected", "gateway_id": GATEWAY, "uris": [uri], "resolved_at": "2026-11-03T00:00:00Z"}
    continuation = {"branch": {"uri": uri, "category": "catalog"}, "cursor": "page-two"}
    arguments = validate_model_tool_arguments(tool, {
        "queries": [{"category": "catalog", "query": "x"}],
        "scope": {"mode": "resume", "scope": frozen}, "continuations": [continuation],
    })
    await tool.ainvoke(arguments)
    request = probe.calls[0][1].model_dump(mode="json", exclude_defaults=True)
    assert request["scope"] == {"mode": "resume", "scope": {
        "mode": "selected", "gateway_id": GATEWAY, "owners": [owner], "resolved_at": frozen["resolved_at"],
    }}
    assert request["continuations"] == [{"branch": {"owner": owner, "category": "catalog"}, "cursor": "page-two"}]


async def test_file_search_and_resume_use_one_uri_for_each_root(search_context):
    context, probe = search_context
    tool = create_search_resources_tool(context)
    uri = f"backyard://{GATEWAY}/workspace/{WORKSPACE}"
    directory = uri + "/resources/files/root/project"
    arguments = validate_model_tool_arguments(tool, {
        "queries": [{"category": "file", "query": "x", "file_targets": [{"uri": uri}, {"uri": directory, "max_bytes": 512}]}],
        "scope": {"mode": "resume", "scope": {
            "mode": "selected", "gateway_id": GATEWAY, "uris": [uri], "resolved_at": "2026-11-03T00:00:00Z",
        }},
        "continuations": [{"branch": {"uri": directory, "category": "file"}, "cursor": "page-two"}],
    })
    await tool.ainvoke(arguments)
    request = probe.calls[0][1].model_dump(mode="json", exclude_defaults=True)
    owner = {"gateway_id": GATEWAY, "workspace_id": WORKSPACE}
    assert request["queries"][0]["file_targets"] == [
        {"owner": owner, "target": {}}, {"owner": owner, "target": {"uri": directory, "max_bytes": 512}},
    ]
    assert request["continuations"] == [
        {"branch": {"owner": owner, "resource_uri": directory, "category": "file"}, "cursor": "page-two"},
    ]


async def test_mounted_directory_only_accepts_a_workspace_on_its_gateway(search_context):
    context, probe = search_context
    tool = create_search_resources_tool(context)
    uri = f"backyard://{GATEWAY}/workspace/{WORKSPACE}"
    directory = f"backyard://gateway/{GATEWAY}/resources/files/01900000000070008000000000000001"
    for root in ({"uri": directory}, {"uri": directory, "workspace_uri": uri.replace(GATEWAY, "gateway_" + "f" * 32)},
                 {"uri": uri, "workspace_uri": uri}, {"owner": {"gateway_id": GATEWAY, "workspace_id": WORKSPACE}, "target": {}}):
        with pytest.raises(ValidationError):
            validate_model_tool_arguments(tool, {"queries": [{"category": "file", "query": "x", "file_targets": [root]}]})
    arguments = validate_model_tool_arguments(tool, {"queries": [{
        "category": "file", "query": "x", "file_targets": [{"uri": directory, "workspace_uri": uri}],
    }]})
    await tool.ainvoke(arguments)
    target, = probe.calls[0][1].queries[0].file_targets
    assert target.owner.workspace_id == WORKSPACE
    assert target.target.uri == f"backyard://{GATEWAY}/gateway/{GATEWAY}/resources/files/01900000000070008000000000000001"


@pytest.mark.parametrize("scope", [
    {"mode": "selected", "uris": []}, {"mode": "selected", "uris": [f"backyard://workspace/{WORKSPACE}/resources/session"]},
    {"mode": "selected", "owners": [{"gateway_id": GATEWAY, "workspace_id": WORKSPACE}]},
    {"mode": "all", "origin": f"backyard://workspace/{WORKSPACE}"},
])
async def test_invalid_scope_fails_before_transport(search_context, scope):
    context, probe = search_context
    with pytest.raises(ValidationError):
        await create_search_resources_tool(context).ainvoke({"scope": scope, "queries": [{"category": "catalog", "query": "x"}]})
    assert probe.calls == []


async def test_discovery_is_separate_read_and_does_not_implicitly_search(search_context):
    context, probe = search_context
    result = json.loads(await create_discover_workspaces_tool(context).ainvoke({"query": "project", "include_folders": True}))
    assert result["query"] == "project"
    assert probe.calls == [("discover", {"query": "project", "limit": 50, "cursor": None, "include_folders": True,
                                         "request_id": "operation-discover_workspaces"})]
    hit, = result["items"]
    assert hit == {"uri": f"backyard://{GATEWAY}/workspace/{WORKSPACE}", "name": "project", "breadcrumb_names": []}
    await create_search_resources_tool(context).ainvoke({
        "scope": {"mode": "selected", "uris": [hit["uri"]]}, "connection_id": "selected-connection",
        "queries": [{"category": "catalog", "query": "x"}],
    })
    _, request, _, connection = probe.calls[1]
    assert connection == "selected-connection"
    assert request.scope.owners[0].model_dump() == {"gateway_id": GATEWAY, "workspace_id": WORKSPACE}
