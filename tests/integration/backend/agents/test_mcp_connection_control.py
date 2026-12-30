"""真实 Gateway／Session／Agent 通过固定信封发起首次 OAuth；模型复用 model_stream。"""

from __future__ import annotations

import json
from uuid import UUID

from app.domain.itemized.identity.tool_call_identity import software_tool_operation_id
from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.api_waiters import wait_for_job_done
from tests.support.mcp.http_endpoint import (
    http_schema_endpoint_factory as http_schema_endpoint_factory,  # noqa: PLC0414 - 复用 MCP handler
)
from tests.support.mcp.oauth_server import (
    oauth_endpoint_factory as oauth_endpoint_factory,  # noqa: PLC0414 - 唯一 OAuth/MCP HTTP 资产
)
from tests.support.mcp.product_control import (
    product_case as product_case,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.product_control import (
    product_workspace as product_workspace,  # noqa: PLC0414 - pytest fixture
)
from tests.support.model_stream.debug_tool_calls import _tool_call


async def test_first_oauth_remains_discoverable_and_connect_uses_real_call_identity(
    product_case, oauth_endpoint_factory, http_schema_endpoint_factory,
):
    async with (
        oauth_endpoint_factory() as secure, http_schema_endpoint_factory("sibling") as sibling,
        product_case(secure, sibling) as (client, replay, case),
    ):
        servers = (await client.get("/api/v1/mcp/servers")).json()["data"]
        assert {item["server_id"]: item["status"] for item in servers} == {"schema": "ready", "secure": "authorization_required"}
        session = await create_session(client, "首次 MCP 授权本地控制")
        response = await client.get(f"/api/v1/sessions/{session}/main-thread")
        assert response.status_code == 200, response.text
        thread = response.json()["data"]["thread_id"]
        connect_call = str(UUID(hex=replay.control.next_uuid(f"model_call/{session}/{thread}", 2)))
        expected = software_tool_operation_id("mcp_connect", session, thread, connect_call, "debug-e2e-call-2")
        operations = [
            ("search_tools", {"tool_ids": ["connections.manage", "mcp__secure__probe", "mcp__schema__probe"]}),
            ("invoke_extension_tool", {"tool_name": "connections.manage", "arguments": {"request": {"operation": "list"}}}),
            ("invoke_extension_tool", {"tool_name": "connections.manage", "arguments": {"request": {"operation": "connect", "server_id": "secure"}}}),
            ("invoke_extension_tool", {"tool_name": "connections.manage", "arguments": {"request": {"operation": "status", "operation_id": expected, "wait_timeout_ms": 100}}}),
            ("invoke_extension_tool", {"tool_name": "connections.manage", "arguments": {"request": {"operation": "connect", "server_id": "secure", "code": "model-cannot-submit-credentials"}}}),
            ("invoke_extension_tool", {"tool_name": "mcp__schema__probe", "arguments": {"proof": "sibling-still-ready"}}),
            ("invoke_extension_tool", {"tool_name": "connections.manage", "arguments": {"request": {"operation": "disconnect", "server_id": "secure"}}}),
            ("invoke_extension_tool", {"tool_name": "connections.manage", "arguments": {"request": {"operation": "status", "operation_id": expected}}}),
        ]
        interactions = []
        for index in range(len(operations) + 1):
            delta = {"content": "等待用户授权，未报告远端就绪。"} if index == len(operations) else {
                "tool_calls": [_tool_call(call_index=index, name=operations[index][0], arguments=operations[index][1])],
            }
            interactions.append(build_cassette(
                asset_id=f"connection-control-{index}", model="control-replay-model",
                url="https://provider.invalid/v1/chat/completions",
                frames=chat_completion_frames(
                    response_id=f"chatcmpl-connection-control-{index}", model="control-replay-model",
                    deltas=({"role": "assistant", **delta},), finish_reason="tool_calls" if index < len(operations) else "stop",
                ),
            ).raw["interactions"][0])
        call_ids = replay.control.plan_model_calls(session, thread, interactions)
        accepted = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": "发现连接控制，列出工作区连接，为 secure 发起授权。不要声称已连接。"},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        assert accepted.status_code == 200, accepted.text
        await wait_for_job_done(client, accepted.json()["data"]["job_id"], max_attempts=140)
        records = [json.loads((replay.artifacts / f"{identity}.json").read_text())["request"] for identity in call_ids]
        results = [message for message in records[-1]["messages"] if message["role"] == "tool"]
        assert [message["tool_call_id"] for message in results] == [f"debug-e2e-call-{index}" for index in range(len(operations))]
        found, listed, connected, observed = [json.loads(message["content"])["result"] for message in results[:4]]
        discovered = {item["tool_id"]: item for item in found["results"]}
        assert discovered["connections.manage"]["schema_state"] == "inline_complete"
        assert discovered["connections.manage"]["origin"] == "custom"
        assert discovered["mcp__schema__probe"]["status"] == "available"
        assert discovered["mcp__secure__probe"]["error"]["code"] == "tool-not-found"
        assert {item["server_id"]: item["status"] for item in listed["connections"]} == {"schema": "ready", "secure": "authorization_required"}
        operation = connected["operation"]
        assert call_ids[2] == connect_call
        assert operation["operation_id"] == expected
        assert operation["connection_id"] == f"mcp-server:v1:{case.mount.workspace_id}:secure"
        assert operation["status"] in {"pending", "verifying", "waiting_user"}
        assert observed["operation"]["operation_id"] == expected
        assert observed["operation"]["status"] == "waiting_user"
        assert "参数校验失败" in results[4]["content"]
        sibling_result = results[5]["content"]
        assert [part["type"] for part in sibling_result] == ["text", "text"]
        assert json.loads(sibling_result[0]["text"]) == {"status": "success", "result": None}
        assert json.loads(sibling_result[1]["text"]) == {
            "name": "probe", "arguments": {"proof": "sibling-still-ready"},
        }
        assert json.loads(results[7]["content"])["result"]["operation"]["status"] == "cancelled"
        assert "所有使用该 Server 的 Agent 和用户" in json.loads(results[6]["content"])["result"]["impact"]
        disconnected = json.loads(results[6]["content"])["result"]["operation"]
        disconnected_id = software_tool_operation_id("mcp_disconnect", session, thread, call_ids[6], "debug-e2e-call-6")
        assert disconnected["operation_id"] == disconnected_id
        final_disconnect = await client.get(f"/api/v1/mcp/connection-operations/{disconnected_id}")
        assert final_disconnect.status_code == 200, final_disconnect.text
        assert final_disconnect.json()["data"]["status"] == "succeeded"
        assert "management_path" not in connected
        status = await client.get(f"/api/v1/mcp/connection-operations/{expected}", headers={"X-Request-ID": "connection-control-proof"})
        assert status.status_code == 200, status.text
        assert status.headers["x-request-id"] == status.json()["request_id"] == "connection-control-proof"
        assert status.json()["data"]["operation_id"] == expected
        assert status.json()["data"]["status"] == "cancelled" and secure.exchanges == 0
        wire = json.dumps(records)
        assert all(secret not in wire for secret in (secure.access_token, secure.refresh_token, "authorization_url", "code_challenge", "code_verifier"))
        assert all(tool["function"]["name"] != "connections.manage" for record in records for tool in record.get("tools", []))
