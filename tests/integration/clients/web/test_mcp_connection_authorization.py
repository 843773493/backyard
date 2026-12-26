"""真实 Web→Gateway→Agent→OAuth/MCP；模型响应复用 model_stream。"""

import json
import os

import pytest

from tests.harness.python.web_workbench import source_workbench_assets
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - pytest fixture
)
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.api_waiters import wait_for_job_done
from tests.support.mcp.approvals import (
    approval_plan as approval_plan,  # noqa: PLC0414
)
from tests.support.mcp.approvals import (
    read_approvals as read_approvals,  # noqa: PLC0414
)
from tests.support.mcp.approvals import (
    registration_invoker as registration_invoker,  # noqa: PLC0414
)
from tests.support.mcp.authorization import (
    discovery_plan as discovery_plan,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.http_endpoint import (
    http_schema_endpoint_factory as http_schema_endpoint_factory,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.oauth_server import (
    oauth_endpoint_factory as oauth_endpoint_factory,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.product_control import (
    product_case as product_case,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.product_control import (
    product_workspace as product_workspace,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.web_authorization import (
    mcp_browser_runner as mcp_browser_runner,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.web_authorization import verify_web_authorization


@pytest.fixture
def mcp_ui_assets(request):
    return source_workbench_assets(request, os.getenv("BACKYARD_MCP_UI_ASSETS"))


async def test_web_authorization_reaches_original_owner_then_discovers_and_executes(
    product_case, oauth_endpoint_factory, http_schema_endpoint_factory, discovery_plan, mcp_browser_runner, mcp_ui_assets,
):
    await verify_web_authorization(
        product_case, oauth_endpoint_factory, http_schema_endpoint_factory, discovery_plan, mcp_browser_runner, mcp_ui_assets,
    )


async def test_agent_registration_thread_reference(
    mcp_ui_assets, product_case, oauth_endpoint_factory, http_schema_endpoint_factory, discovery_plan,
    mcp_browser_runner, registration_invoker,
):
    requests = []
    async with (
        oauth_endpoint_factory() as secure, http_schema_endpoint_factory("sibling") as sibling,
        http_schema_endpoint_factory("agent", request_observer=requests.append) as endpoint,
        product_case(secure, sibling, web=True, gateway_environment={"BACKYARD_WEB_ASSETS": str(mcp_ui_assets)}) as (client, replay, case),
    ):
        invoke = registration_invoker(client, replay, endpoint, requests)
        title = "MCP 临时注册与保留"
        first = await create_session(client, title)
        thread = (await client.get(f"/api/v1/sessions/{first}/main-thread")).json()["data"]["thread_id"]
        proposal = {"operation": "preview", "action": "register", "server_id": "approved",
                    "definition": {"transport": "streamable_http", "url": endpoint.url, "enabled": True}}
        preview = await invoke(first, 1, proposal)
        registered = await invoke(first, 2, preview["request"], "approve")
        assert not registered["registration"]["persistent"]
        result = await mcp_browser_runner(case, base_url=str(client.base_url), session_title=title, session_id=first,
                                          thread_id=thread, mode="registration")
        assert result["registration_id"] == registered["registration"]["registration_id"]
        assert result["persistent"] and result["action"] == "retain"
        second = await create_session(client, "MCP 从另一会话接手")
        other = (await client.get(f"/api/v1/sessions/{second}/main-thread")).json()["data"]["thread_id"]
        discovery_plan(replay, second, other, [
            ("search_tools", {"tool_ids": ["mcp__approved__probe"]}),
            ("invoke_extension_tool", {"tool_name": "mcp__approved__probe", "arguments": {"proof": "handoff"}}),
        ], key="mcp-handoff")
        response = await client.post(f"/api/v1/sessions/{second}/messages", json=with_message_run_operation_id({
            "message": {"content": "使用已注册的 approved 服务查询 probe"},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        await wait_for_job_done(client, response.raise_for_status().json()["data"]["job_id"], max_attempts=160)
        assert [json.loads(line) for line in endpoint.receipts.read_text().splitlines()] == [
            {"name": "probe", "arguments": {"proof": "handoff"}},
        ]
        assert len({headers.get("mcp-session-id") for headers in requests if "mcp-session-id" in headers}) == 1
        base = "/api/v1/mcp/registrations"
        for action, change in [
            ("remove", {"registration_id": result["registration_id"]}),
            ("register", {"definition": {**proposal["definition"], "enabled": False}, "persistent": False}),
        ]:
            intent = {"target": registered["target"], "server_id": "approved", "operation_id": f"expired-{action}",
                      "action": action, **change}
            plan = (await client.post(base + "/preview", json=intent)).raise_for_status().json()["data"]
            saved = (await client.post(base, json={**intent, "preview_id": plan["preview_id"]})).raise_for_status()
        assert saved.json()["data"]["registration_id"] != result["registration_id"]
        expired = await mcp_browser_runner(case, base_url=str(client.base_url), session_title=title, session_id=first,
                                          thread_id=thread, mode="expired")
        assert expired["unavailable"]
