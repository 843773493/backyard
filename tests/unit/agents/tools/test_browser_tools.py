from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import ToolException
from langgraph.prebuilt import ToolNode

from app.abstractions.browser_resources import BrowserRequestError
from app.agents.tool_invocation_context import (
    ThreadRuntimeBinding,
    ToolInvocationContext,
)
from app.agents.tool_node_adapter import adapt_agent_tool_node
from app.agents.tools.browser import (
    OpenBrowserPageInput,
    RunPlaywrightCodeInput,
    create_click_element_tool,
    create_list_browser_page_tool,
    create_navigate_page_tool,
    create_open_browser_page_tool,
    create_read_page_tool,
    create_run_playwright_code_tool,
    create_screenshot_page_tool,
)
from app.core.execution_admission_context import execution_admission_scope
from app.core.execution_identity import reset_current_gateway_id, set_current_gateway_id
from app.core.session_thread_context import session_thread_owner_scope
from app.core.turn_execution_scope import (
    TurnExecutionScope,
    reset_current_turn_execution_scope,
    set_current_turn_execution_scope,
)
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.schemas.gateway.service_plugin import PluginBinding
from app.services.business.workspace_resources import operations as resource_operations
from app.services.infrastructure.browser_plugin_client import BrowserPluginClient
from app.services.infrastructure.config_service import ConfigService
from tests.support.resource_owners.browser import (
    BrowserOwnerFixture,
    build_browser_owner_fixture,
)
from tests.support.resource_owners.sessions import (
    CHILD_THREAD_A,
    SESSION_A,
    THREAD_A,
    WORKSPACE_ID,
)

GATEWAY = "gateway_0123456789abcdef0123456789abcdef"


def _instance(rid: str) -> str:
    return f"backyard://{GATEWAY}/workspace/{WORKSPACE_ID}/resources/browser/{rid}"


def _tab(rid: str) -> str:
    return _instance(rid) + "/tabs/page_" + rid.removeprefix("browser_")


@pytest.fixture
def browser_owner_fixture(tmp_path: Path) -> BrowserOwnerFixture:
    return build_browser_owner_fixture(tmp_path)


@pytest.fixture
def browser_tool_context(
    browser_owner_fixture: BrowserOwnerFixture, workspace_config_service: ConfigService,
) -> Iterator[SimpleNamespace]:
    invocation = ToolInvocationContext(thread_binding=ThreadRuntimeBinding(SESSION_A, THREAD_A))
    token = invocation.set_tool_call_id("tool-browser-test")
    gateway_token = set_current_gateway_id(GATEWAY)
    scope_token = set_current_turn_execution_scope(TurnExecutionScope("execution-browser-test"))
    admission = ExecutionAdmission(
        session_id=SESSION_A, thread_id=THREAD_A, execution_id="execution-browser-test",
        job_id="job-browser-test", admission_idempotency_key="admission-browser-test",
        execution_origin="internal", turn_id=None,
    )
    with (
        session_thread_owner_scope(MutationIntentOwner(SESSION_A, THREAD_A), langgraph_thread_id=THREAD_A),
        execution_admission_scope(admission, langgraph_thread_id=THREAD_A),
    ):
        try:
            yield SimpleNamespace(session_id=SESSION_A, agent_id="default", browser_resource_owner=browser_owner_fixture.owner,
                                  invocation_context=invocation, config_service=workspace_config_service)
        finally:
            invocation.reset_tool_call_id(token)
            reset_current_turn_execution_scope(scope_token)
            reset_current_gateway_id(gateway_token)


def test_browser_schema_keeps_default_timeout_and_explicit_retention_scope() -> None:
    assert RunPlaywrightCodeInput.model_fields["timeoutMs"].default == 10000
    scope = OpenBrowserPageInput.model_json_schema()["properties"]["retention_scope"]
    assert scope["default"] == "thread"
    assert scope["enum"] == ["thread", "workspace"]


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt_matches", [True, False])
async def test_open_page_rejection_requires_confirmed_creation_receipt(
    browser_owner_fixture: BrowserOwnerFixture, browser_tool_context: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch, receipt_matches: bool,
) -> None:
    resource_id = None

    async def reject(*, browser_id: str, owner_revision: int, **options: object) -> dict[str, object]:
        nonlocal resource_id
        resource_id = browser_id
        raise BrowserRequestError(method="POST", path="/api/browsers", status=503, payload={
            "code": "browser_creation_paused_memory_pressure", "retryable": False,
            "recovery": "free_memory_or_reuse_browser", "error": "可用内存 256 MiB，需 1024 MiB；未启动",
            "creation_receipt": {
                "resource_id": browser_id if receipt_matches else "wrong",
                "workspace_id": WORKSPACE_ID, "owner_revision": owner_revision, "outcome": "not_created",
            },
        })

    monkeypatch.setattr(browser_owner_fixture.transport, "create_browser", reject)
    tool = create_open_browser_page_tool(browser_tool_context).model_copy(update={"handle_tool_error": True})
    call = {"type": "tool_call", "name": tool.name, "id": "tool-browser-test",
            "args": {"url": "https://example.test", "forceNew": True}}
    result = await tool.ainvoke(call)
    assert isinstance(result, ToolMessage) and result.status == "error"
    assert result.tool_call_id == "tool-browser-test"
    payload = json.loads(result.content)
    assert payload["stage"] == "create"
    if not receipt_matches:
        assert payload["outcome"] == "unknown"
        assert payload["retryable"] is False
        assert "code" not in payload
        assert browser_owner_fixture.leases.leases_for_resource(resource_id)[0].status == "reconcile_required"
        return
    assert payload["outcome"] == "not_created"
    assert "256 MiB" in payload["error"]
    assert payload["retryable"] is False
    assert payload["recovery"] == "free_memory_or_reuse_browser"
    assert resource_id is not None and not browser_owner_fixture.leases.leases_for_resource(resource_id)


@pytest.mark.asyncio
async def test_run_playwright_code_forwards_default_timeout_with_real_owner_lease(
    browser_owner_fixture: BrowserOwnerFixture, browser_tool_context: SimpleNamespace,
) -> None:
    browser = await browser_owner_fixture.create()
    tool = create_run_playwright_code_tool(browser_tool_context)
    result = json.loads(await tool.ainvoke({"uri": _tab(browser["resource_id"]), "code": "return 'ok';"}))
    assert result["result"] == "ok"
    assert browser_owner_fixture.transport.calls[-1] == (
        browser["resource_id"], "run", {"code": "return 'ok';", "timeoutMs": 10000, "tab_id": browser["active_page_id"]}, "agent",
    )
    assert browser_owner_fixture.leases.leases_for_resource(browser["resource_id"]) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("factory,payload", [
    (create_navigate_page_tool, {"type": "url", "url": "https://example.test"}),
    (create_read_page_tool, {}),
])
async def test_page_results_separate_browser_identity_from_internal_tabs(
    browser_owner_fixture: BrowserOwnerFixture, browser_tool_context: SimpleNamespace,
    factory, payload: dict[str, object],
) -> None:
    browser = await browser_owner_fixture.create()
    browser_resource_id = browser["resource_id"]
    browser_owner_fixture.transport.records[browser_resource_id]["recent_activity"] = ["large history" * 2000]
    result = json.loads(
        await factory(browser_tool_context).ainvoke(
            {"uri": _tab(browser_resource_id), **payload}
        )
    )
    assert result["uri"] == _tab(browser_resource_id)
    assert result["browser"] == {"uri": _instance(browser_resource_id)}
    assert not {"pageId", "browserId", "activePageId", "pages", "tabs", "page_id", "active_page_id"} & result.keys()
    assert "recent_activity" not in json.dumps(result)
    assert "refs" not in result
    assert len(json.dumps(result)) < 1024


@pytest.mark.asyncio
async def test_persistent_action_reports_only_its_selected_tab_modal(
    browser_owner_fixture: BrowserOwnerFixture, browser_tool_context: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = browser_owner_fixture.owner
    assert owner is not None
    browser = await owner.open_persistent(holder_id="request:persistent-test", operation_id="persistent-test")
    browser_id = browser["resource_id"]
    selected = "page_" + "a" * 32
    target = _instance(browser_id) + "/tabs/" + selected
    perform = browser_owner_fixture.transport.perform

    async def selected_receipt(*args, **kwargs):
        receipt = await perform(*args, **kwargs)
        receipt["browser"]["runtime_generation"] = "generation_one"
        receipt["page_observation"] = {
            "page_id": selected, "url": "https://selected.test", "title": "Selected",
            "pending_dialog": {"type": "prompt", "message": "selected only" * 1000, "defaultValue": "value"},
            "pending_file_chooser": False,
        }
        return receipt

    monkeypatch.setattr(browser_owner_fixture.transport, "perform", selected_receipt)
    raw = await create_click_element_tool(browser_tool_context).ainvoke({
        "uri": target, "selector": "#open",
    })
    result = json.loads(raw)
    assert result["uri"] == target
    assert result["browser"]["uri"] == _instance(browser_id)
    assert not {"runtimeGeneration", "tabId", "pageId", "activePageId"} & result.keys()
    assert result["url"] == "https://selected.test"
    assert result["pending_dialog"]["message"].endswith("[已截断]")
    assert result["pending_dialog"]["defaultValue"] == "value"
    assert "pages" not in result
    assert len(raw) < 1024


@pytest.mark.asyncio
@pytest.mark.parametrize("factory,arguments,action", [
    (create_run_playwright_code_tool, {"code": "return 1;"}, "run"),
    (create_read_page_tool, {}, "read"),
    (create_screenshot_page_tool, {}, "screenshot"),
])
async def test_timeout_without_owner_proof_does_not_authorize_replay(
    browser_owner_fixture: BrowserOwnerFixture, browser_tool_context: SimpleNamespace,
    factory, arguments: dict[str, object], action: str,
) -> None:
    browser = await browser_owner_fixture.create()
    browser_owner_fixture.transport.failure = BrowserRequestError(method="POST", path=f"/{action}", status=408, payload={
        "code": "browser_tool_timeout", "error": "动作超时：" + "页面诊断" * 2000, "retryable": True,
        "recovery": "page_reset", "timeout_ms": 15000,
    })
    tool = factory(browser_tool_context)
    dispatched = adapt_agent_tool_node(ToolNode([tool])).tools_by_name[tool.name]
    message = await dispatched.ainvoke({
        "name": tool.name, "id": "uncertain-browser-tool", "type": "tool_call",
        "args": {"uri": _tab(browser["resource_id"]), **arguments},
    })
    assert isinstance(message, ToolMessage) and message.status == "error"
    result = json.loads(message.content)
    assert result["status"] == "error"
    assert result["retryable"] is False
    assert result["outcome"] == "unknown"
    assert result["timeoutMs"] == 15000
    assert result["code"] == "browser_tool_timeout"
    assert result["recovery"] == "inspect_resource"
    assert "页面诊断" not in result["error"]
    assert (await browser_owner_fixture.owner.get_resource(browser["resource_id"]))["reconciliation_status"] == "unknown"


@pytest.mark.asyncio
async def test_browser_timeout_waiting_for_a_resource_is_not_dispatched(
    browser_owner_fixture: BrowserOwnerFixture, browser_tool_context: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    browser = await browser_owner_fixture.create()
    owner = browser_owner_fixture.owner
    rid = browser["resource_id"]
    monkeypatch.setattr(resource_operations, "OPERATION_ADMISSION_WAIT_SECONDS", 0)
    read = create_read_page_tool(browser_tool_context)
    dispatch = adapt_agent_tool_node(ToolNode([read])).tools_by_name[read.name]
    async with owner._resource_lock(rid):
        result = await dispatch.ainvoke({
            "name": read.name, "id": "admission-timeout", "type": "tool_call", "args": {"uri": _tab(rid)},
        })
    assert isinstance(result, ToolMessage) and result.status == "error"
    receipt = json.loads(result.content)
    assert (receipt["stage"], receipt["outcome"], receipt["uri"]) == ("read", "not_dispatched", _tab(rid))
    assert (await owner.get_resource(rid))["reconciliation_status"] == "verified"
    assert not owner._leases.leases_for_resource(rid)


@pytest.mark.asyncio
async def test_transport_timeout_uses_real_client_error_contract(
    browser_owner_fixture: BrowserOwnerFixture, browser_tool_context: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch, resource_http,
) -> None:
    browser = await browser_owner_fixture.create()
    client = BrowserPluginClient(
        workspace_id=WORKSPACE_ID,
        gateway_url="http://browser.test",
        config_service=Mock(),
        binding=PluginBinding(
            package_id="backyard.developer-tools", package_version="0.1.0", plugin_id="browser",
            enabled=True, workspace_id=WORKSPACE_ID,
        ),
    )
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)
    resource_http(timeout)
    monkeypatch.setattr(browser_owner_fixture.transport, "perform", client.perform)
    with pytest.raises(ToolException) as rejected:
        await create_read_page_tool(browser_tool_context).ainvoke({"uri": _tab(browser["resource_id"])})
    result = json.loads(str(rejected.value))
    assert result["code"] == "browser_tool_timeout"
    assert result["timeoutMs"] == 30000
    assert result["recovery"] == "inspect_resource"
    assert result["outcome"] == "unknown"


@pytest.mark.asyncio
async def test_list_is_exact_thread_read_only_and_summary_contains_no_paths(
    browser_owner_fixture: BrowserOwnerFixture, browser_tool_context: SimpleNamespace,
) -> None:
    browser = await browser_owner_fixture.create()
    await browser_owner_fixture.create(thread=CHILD_THREAD_A)
    result = json.loads(await create_list_browser_page_tool(browser_tool_context).ainvoke({}))
    assert result["count"] == 1
    assert result["browsers"][0]["uri"] == _instance(browser["resource_id"])
    assert result["browsers"][0]["tabs"][0]["uri"] == _tab(browser["resource_id"])
    listing = create_list_browser_page_tool(browser_tool_context)
    assert json.loads(await listing.ainvoke({"scope": "workspace"}))["count"] == 2
    assert json.loads(await listing.ainvoke({"uri": _instance(browser["resource_id"])})) == result
    with pytest.raises(ToolException, match="不能同时指定"):
        await listing.ainvoke({"scope": "thread", "uri": _instance(browser["resource_id"])})
    assert "workspace_root" not in json.dumps(result)
    assert "checkpoint" not in json.dumps(result)
    assert "attach_url" not in json.dumps(result)
    assert browser_owner_fixture.transport.calls == []


@pytest.mark.asyncio
async def test_open_reuses_only_current_thread_and_explicit_workspace_promotes(
    browser_owner_fixture: BrowserOwnerFixture, browser_tool_context: SimpleNamespace,
) -> None:
    user = await browser_owner_fixture.create()
    await browser_owner_fixture.create(thread=CHILD_THREAD_A)
    open_page = create_open_browser_page_tool(browser_tool_context)
    first = json.loads(await open_page.ainvoke({"url": "https://example.test"}))
    assert not first["reused"] and first["browser"]["uri"] != _instance(user["resource_id"])
    assert browser_owner_fixture.transport.calls == []
    browser_tool_context.browser_resource_owner = browser_owner_fixture.restart()
    result = json.loads(await open_page.ainvoke({"url": "https://example.test", "retention_scope": "workspace"}))
    assert result["uri"] == first["uri"]
    assert result["reused"] is True
    assert result["retention_scope"] == "workspace"
    assert browser_owner_fixture.transport.creates == 3
    assert "summary" not in result
    assert [call[1] for call in browser_owner_fixture.transport.calls] == ["navigate"]


@pytest.mark.asyncio
async def test_tool_rejects_missing_runtime_binding_before_any_side_effect(
    browser_owner_fixture: BrowserOwnerFixture, workspace_config_service: ConfigService,
) -> None:
    unbound_context = SimpleNamespace(session_id=SESSION_A, browser_resource_owner=browser_owner_fixture.owner,
                              invocation_context=ToolInvocationContext(), config_service=workspace_config_service)
    with pytest.raises(RuntimeError, match="真实 ThreadRuntimeBinding"):
        await create_open_browser_page_tool(unbound_context).ainvoke({"url": "about:blank"})
    assert browser_owner_fixture.transport.creates == 0
