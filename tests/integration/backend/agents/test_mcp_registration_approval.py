"""默认注册无审批，显式策略仍通过原检查点决定。"""

from __future__ import annotations

import asyncio
import json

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
        product_case(secure, sibling) as (client, replay, case),
    ):
        original = (case.mount.workspace_root / ".bkyd/workspace.jsonc").read_bytes()

        invoke = registration_invoker(client, replay)
        first = await create_session(client, "MCP 添加")
        proposal = {"operation": "preview", "action": "register", "server_id": "approved",
                    "definition": {"transport": "streamable_http", "url": endpoint.url, "enabled": True}}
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
        kept = await invoke(second, 7, {**common, "action": "update", "persistent": True}, submit=True)
        assert kept["registration"]["persistent"] and kept["registration"]["action"] == "retain"
        path = case.mount.workspace_root / ".bkyd/workspace.jsonc"
        assert row["registration_id"] in path.read_text(encoding="utf-8")
        removed = await invoke(second, 10, {**common, "action": "unregister"}, submit=True)
        assert removed["registration"]["action"] == "remove" and removed["connection"] is None
        assert row["registration_id"] not in path.read_text(encoding="utf-8")
        async def revoke(request):
            response = await client.patch("/api/v1/tools/selection", json={"agent_id": "default", "changes": [{
                "tool_id": "connections.manage", "execution_enabled": False, "model_visible": False,
            }]})
            response.raise_for_status()
            assert request["operation"] == "register"

        await invoke(second, 13, proposal, submit=True, before_submit=revoke, error="禁用")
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
                  "definition": {"transport": "streamable_http", "url": endpoint.url, "enabled": True}}
        call = _tool_call(call_index=1, name="invoke_extension_tool",
                          arguments={"tool_name": "connections.manage", "arguments": {"request": intent}})
        planned, _ = approval_plan(replay, session, thread, direct_calls=[call])
        accepted = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": "预检 MCP 服务"}, "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        job = accepted.raise_for_status().json()["data"]["job_id"]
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
