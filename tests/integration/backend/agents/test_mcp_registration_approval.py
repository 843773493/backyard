"""默认注册无审批，显式策略仍通过原检查点决定。"""

from __future__ import annotations

import asyncio
import json

from tests.support.api_helpers import (
    create_session,
    wait_for_opened_message,
    with_message_run_operation_id,
)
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
from tests.support.mcp.http_endpoint import (
    http_schema_endpoint_factory as http_schema_endpoint_factory,  # noqa: PLC0414
)
from tests.support.mcp.oauth_server import (
    oauth_endpoint_factory as oauth_endpoint_factory,  # noqa: PLC0414
)
from tests.support.mcp.product_control import (
    product_case as product_case,  # noqa: PLC0414
)
from tests.support.mcp.product_control import (
    product_workspace as product_workspace,  # noqa: PLC0414
)
from tests.support.model_stream.debug_tool_calls import _tool_call


async def test_agent_registration_binds_preview_then_shares_exact_service(
    product_case, http_schema_endpoint_factory, oauth_endpoint_factory, registration_invoker,
):
    requests = []
    async with (
        oauth_endpoint_factory() as secure, http_schema_endpoint_factory("sibling") as sibling,
        http_schema_endpoint_factory("agent", request_observer=requests.append) as endpoint,
        product_case(secure, sibling, settings_tools=True) as (client, replay, case),
    ):
        original = (case.mount.workspace_root / ".bkyd/workspace.jsonc").read_bytes()

        invoke = registration_invoker(client, replay)
        first = await create_session(client, "MCP 添加")
        proposal = {"operation": "preview", "action": "register", "server_id": "approved",
                    "definition": {"transport": "streamable_http", "url": endpoint.url}}
        preview = await invoke(first, 1, proposal)
        second = await create_session(client, "MCP 接手")
        await invoke(second, 2, preview["request"], error="重新预览")
        await invoke(first, 2, preview["request"], error="重新预览")
        assert not requests
        result = await invoke(first, 3, proposal, submit=True)
        assert not result["registration"]["persistent"]
        async with asyncio.timeout(20):
            while not requests:
                await asyncio.sleep(0.1)
        listing = await invoke(second, 5, {"operation": "list", "server_id": "approved"})
        row, = listing["connections"]
        assert row["registration_id"] == result["registration"]["registration_id"]
        assert row["status"] == "ready" and row["tool_count"] == 1
        assert (case.mount.workspace_root / ".bkyd/workspace.jsonc").read_bytes() == original
        common = {"operation": "preview", "server_id": "approved"}
        await invoke(second, 6, {**common, "action": "stop"}, error="只能停止")
        found = await invoke(second, 7, {"domain": "mcp", "query": "approved"}, tool="search_settings")
        request = found["items"][0]["next_action"]
        settings = await invoke(second, 8, request["arguments"], tool=request["tool"])
        entry, = settings["items"]
        assert entry["registration_id"] == row["registration_id"] and not entry["persistent"]
        identity = {"server_id": entry["server_id"], "registration_id": entry["registration_id"]}
        async def active_connection():
            response = await client.get("/api/v1/mcp/servers?refresh=false")
            server, = [item for item in response.raise_for_status().json()["data"] if item["server_id"] == "approved"]
            assert server["status"] == "ready" and server["connection_ref"]
            return server["connection_ref"]

        before = await active_connection()
        code = """async def settings(name, args):
    result = await call("invoke_extension_tool", {"tool_name":name,"arguments":args})
    return result["result"]
catalog = await settings("search_settings", {"domain":"mcp","query":"approved"})
next_step = catalog["items"][0]["next_action"]
entry = (await settings(next_step["tool"], next_step["arguments"]))["items"][0]
preview = await settings("preview_settings", {"mcp_action":{"action":"retain",
    "server_id":entry["server_id"],"registration_id":entry["registration_id"]}})
await settings("apply_settings", {"preview_id":preview["preview_id"]})"""
        kept = await invoke(second, 9, {"code": code}, tool="run_code")
        assert kept["state"] == "active" and kept["saved"]
        assert kept["connection"]["registration_id"] == row["registration_id"]
        assert await active_connection() == before
        assert kept["registration"]["persistent"] and kept["registration"]["action"] == "retain"
        path = case.mount.workspace_root / ".bkyd/workspace.jsonc"
        assert row["registration_id"] in path.read_text(encoding="utf-8")
        await invoke(second, 12, {**common, "action": "unregister"}, error="持久服务")
        removed = await invoke(second, 13, {"mcp_action": {**identity, "action": "remove"}},
                               tool="preview_settings", submit=True)
        assert removed["registration"]["action"] == "remove" and removed["connection"] is None
        assert row["registration_id"] not in path.read_text(encoding="utf-8")
        async def revoke(request):
            response = await client.patch("/api/v1/tools/selection", json={"agent_id": "default", "changes": [{
                "tool_id": "connections.manage", "execution_enabled": False, "model_visible": False,
            }]})
            response.raise_for_status()
            assert request["operation"] == "register"

        await invoke(second, 16, proposal, submit=True, before_submit=revoke, error="禁用")
        assert len({headers["mcp-session-id"] for headers in requests if "mcp-session-id" in headers}) == 1
        servers = (await client.get("/api/v1/mcp/servers?refresh=false")).raise_for_status().json()["data"]
        assert all(item["server_id"] != "approved" for item in servers)


async def test_explicit_mcp_policy_rejects_before_network(
    product_case, http_schema_endpoint_factory, oauth_endpoint_factory, approval_plan, read_approvals,
):
    requests = []
    async with (
        oauth_endpoint_factory() as secure, http_schema_endpoint_factory("sibling") as sibling,
        http_schema_endpoint_factory("agent", request_observer=requests.append) as endpoint,
        product_case(secure, sibling, tool_restrictions={"confirmation_required": ["connections.manage"]}) as (client, replay, _),
    ):
        session = await create_session(client, "按显式策略拒绝 MCP 预检")
        thread = (await client.get(f"/api/v1/sessions/{session}/main-thread")).json()["data"]["thread_id"]
        intent = {"operation": "preview", "action": "register", "server_id": "denied",
                  "definition": {"transport": "streamable_http", "url": endpoint.url}}
        call = _tool_call(call_index=1, name="invoke_extension_tool",
                          arguments={"tool_name": "connections.manage", "arguments": {"request": intent}})
        planned, _ = approval_plan(replay, session, thread, direct_calls=[call])
        accepted = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": "预检 MCP 服务"}, "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        job = (await wait_for_opened_message(client, accepted.raise_for_status().json()["data"]))["job_id"]
        approval, = await read_approvals(client, job)
        action, = approval["actions"]
        assert action["args"]["request"] == intent and not requests
        response = await client.post(f"/api/v1/jobs/{job}/approvals", json={
            "command_id": "reject-preview", "checkpoint_id": approval["checkpoint_id"],
            "responses": [{"approval_id": approval["approval_id"], "decisions": [
                {"tool_call_id": call["id"], "type": "reject"},
            ]}],
        })
        response.raise_for_status()
        await wait_for_job_done(client, job, max_attempts=160)
        record = json.loads((replay.artifacts / f"{planned[-1]}.json").read_bytes())
        paired, = [item for item in record["request"]["messages"] if item.get("tool_call_id") == call["id"]]
        assert "preview_id" not in paired["content"] and not requests
