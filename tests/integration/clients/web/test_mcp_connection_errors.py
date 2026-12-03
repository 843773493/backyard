"""真实页面由产品入口产生拒绝、取消、原期限到期和断开状态。"""

from __future__ import annotations

import json

from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - 正式 Workbench 构建装具
)
from tests.support.api_helpers import create_session
from tests.support.mcp.http_endpoint import (
    http_schema_endpoint_factory as http_schema_endpoint_factory,  # noqa: PLC0414 - 原 MCP handler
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
from tests.support.resource_owners.lease_storage import read_lease_snapshot


async def test_web_denial_original_deadline_and_disconnect_keep_authoritative_state(
    product_case, oauth_endpoint_factory, http_schema_endpoint_factory, mcp_browser_runner, web_workbench_assets,
):
    async with (
        oauth_endpoint_factory() as secure, http_schema_endpoint_factory("sibling") as sibling,
        product_case(secure, sibling, web=True, gateway_environment={"BOXTEAM_WEB_ASSETS": str(web_workbench_assets)}) as (client, _replay, case),
    ):
        secure.deny_next_authorization = True
        title = "MCP 授权拒绝与真实期限"
        session = await create_session(client, title)
        thread = (await client.get(f"/api/v1/sessions/{session}/main-thread")).json()["data"]["thread_id"]
        ledger_path = case.mount.workspace_root / ".boxteam/resources.sqlite"
        before = {item["resource_id"]: item for item in read_lease_snapshot(ledger_path)["records"]}
        observed = await mcp_browser_runner(case, base_url=str(client.base_url), session_title=title, session_id=session, thread_id=thread, mode="errors")
        response = await client.get("/api/v1/mcp/connection-operations")
        assert response.status_code == 200, response.text
        latest, = response.json()["data"]
        assert latest["operation_id"] == observed["operationIds"][-1]
        ordered = []
        assert len(set(observed["operationIds"])) == 4
        for identity in observed["operationIds"]:
            response = await client.get(f"/api/v1/mcp/connection-operations/{identity}")
            assert response.status_code == 200, response.text
            operation = response.json()["data"]
            assert operation["operation_id"] == identity
            ordered.append(operation)
        assert [(item["action"], item["status"], item["error_code"]) for item in ordered] == [
            ("connect", "cancelled", "operation_cancelled"), ("connect", "expired", "deadline_exceeded"),
            ("connect", "succeeded", None), ("disconnect", "succeeded", None),
        ]
        assert observed["denialVisible"] and observed["expiryVisible"] and observed["disconnectVerified"]
        assert observed["noPageErrors"] and observed["siblingReady"]
        assert ordered[1]["deadline"] == observed["deadline"]
        assert observed["expiryObservedAt"] >= ordered[1]["deadline"]
        assert 299 < ordered[1]["deadline"] - ordered[1]["created_at"] < 301
        assert secure.denials == secure.exchanges == len(secure.authorizations) == 1
        assert not secure.receipts.exists() or not secure.receipts.read_text().strip()
        response = await client.get("/api/v1/mcp/servers")
        assert response.status_code == 200, response.text
        servers = {item["server_id"]: item for item in response.json()["data"]}
        assert servers["secure"]["status"] != "ready" and servers["schema"]["status"] == "ready"
        after = {item["resource_id"]: item for item in read_lease_snapshot(ledger_path)["records"]}
        # 三次连接各持有独立代际，取消、过期和显式断开必须分别结清。
        closed = [item for identity, item in after.items() if identity not in before]
        assert len(closed) == 3
        assert all(
            item["kind"] == "mcp_connection" and item["mcp_server_id"] == "secure"
            and item["status"] == "stopped" and not item["cleanup_failed"]
            for item in closed
        )
        sibling_record, = [item for item in before.values() if item["mcp_server_id"] == "schema"]
        assert sibling_record["status"] == "running"
        assert all(after[identity]["status"] == item["status"] for identity, item in before.items())
        (case.context.artifacts_dir / "error-owner.json").write_text(json.dumps({
            "operations": ordered, "expiry_observed_after_deadline_seconds": observed["expiryObservedAt"] - observed["deadline"],
            "denials": secure.denials, "exchanges": secure.exchanges, "closed_resources": closed,
        }, indent=2))
