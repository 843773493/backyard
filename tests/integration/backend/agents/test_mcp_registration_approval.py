"""真实模型信封和用户审批，工作区中的另一个 Session 仅凭 ID 接手。"""

from __future__ import annotations

import asyncio

from tests.support.api_helpers import create_session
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


async def test_agent_registration_rejects_without_network_then_shares_exact_service(
    product_case, http_schema_endpoint_factory, oauth_endpoint_factory, registration_invoker,
):
    requests = []
    async with (
        oauth_endpoint_factory() as secure, http_schema_endpoint_factory("sibling") as sibling,
        http_schema_endpoint_factory("agent", request_observer=requests.append) as endpoint,
        product_case(secure, sibling) as (client, replay, case),
    ):
        original = (case.mount.workspace_root / ".bkyd/workspace.jsonc").read_bytes()

        invoke = registration_invoker(client, replay, endpoint, requests)
        first = await create_session(client, "MCP 添加")
        proposal = {"operation": "preview", "action": "register", "server_id": "approved",
                    "definition": {"transport": "streamable_http", "url": endpoint.url, "enabled": True}}
        preview = await invoke(first, 1, proposal)
        await invoke(first, 2, preview["request"], "reject")
        assert not requests
        preview = await invoke(first, 3, proposal)
        result = await invoke(first, 4, preview["request"], "approve")
        assert not result["registration"]["persistent"]
        async with asyncio.timeout(20):
            while not requests:
                await asyncio.sleep(0.1)
        second = await create_session(client, "MCP 接手")
        listing = await invoke(second, 5, {"operation": "list", "server_id": "approved"})
        row, = listing["connections"]
        assert row["registration_id"] == result["registration"]["registration_id"]
        assert row["status"] == "ready" and row["tool_count"] == 1
        assert (case.mount.workspace_root / ".bkyd/workspace.jsonc").read_bytes() == original
