"""真实 Gateway 与 Backend 完成临时注册、保留、目录复用和按原身份对账。"""

from __future__ import annotations

import asyncio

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


async def test_shared_registration_promotes_connection_and_fences_stale_edits(
    product_case, http_schema_endpoint_factory, oauth_endpoint_factory,
):
    async with (
        oauth_endpoint_factory() as secure, http_schema_endpoint_factory("sibling") as sibling,
        http_schema_endpoint_factory("managed") as managed,
        product_case(secure, sibling) as (client, _, case),
    ):
        path = case.mount.workspace_root / ".bkyd/workspace.jsonc"
        original = path.read_bytes()
        base = "/api/v1/mcp/registrations"
        catalog = "/api/v1/mcp/servers?refresh=false"
        target = (await client.get(catalog)).json()["target"]
        request = {
            "action": "register", "persistent": False, "target": target, "operation_id": "add",
            "definition": {"transport": "streamable_http", "url": managed.url, "enabled": True, "display_name": "schema",
                           "plain_headers": {"X-Sample": "plain-mcp-marker"}},
        }

        async def preview(intent):
            response = await client.post(base + "/preview", json=intent)
            assert response.status_code == 200, response.text
            return {**intent, "preview_id": response.json()["data"]["preview_id"]}

        async def submit(intent):
            response = await client.post(base, json=intent)
            assert response.status_code == 200, response.text
            return response.json()["data"]

        intent = await preview(request)
        assert path.read_bytes() == original
        altered = {**intent, "definition": {**intent["definition"], "url": sibling.url}}
        assert (await client.post(base, json=altered)).status_code == 409
        assert (await client.get(base + "/add")).status_code == 404
        receipt = await submit(intent)
        assert receipt["server_id"] == "schema-2"
        assert await submit(intent) == receipt == (await client.get(base + "/add")).json()["data"]
        assert (await client.post(base + "/preview", json={**request, "server_id": "schema"})).status_code == 409

        async def selected():
            rows = (await client.get(catalog)).json()["data"]
            return next(row for row in rows if row["server_id"] == receipt["server_id"])

        async with asyncio.timeout(15):
            while (row := await selected())["status"] != "ready":
                await asyncio.sleep(0.1)
        assert not row["persistent"] and row["tools"] and path.read_bytes() == original
        identity = {"server_id": row["server_id"], "registration_id": row["registration_id"], "target": target}
        assert "plain-mcp-marker" not in str(row)
        renamed = {**identity, "action": "edit", "operation_id": "rename",
                   "definition": {**row["definition"], "display_name": "重命名"}}
        redirected = {**renamed, "definition": {**renamed["definition"], "url": sibling.url}}
        assert (await client.post(base + "/preview", json=redirected)).status_code == 409
        await submit(await preview(renamed))
        assert (await selected())["display_name"] == "重命名"
        assert "stop" not in row["available_actions"]
        stop = {**identity, "action": "stop", "operation_id": "stop-http"}
        assert (await client.post(base + "/preview", json=stop)).status_code == 409
        retain = await preview({**identity, "action": "retain", "operation_id": "retain"})
        assert (await submit(retain))["persistent"]
        kept = await selected()
        assert kept["persistent"] and kept["connection_ref"] == row["connection_ref"]
        assert row["registration_id"] in path.read_text() and "plain-mcp-marker" in path.read_text()
        remove = await preview({**identity, "action": "remove", "operation_id": "remove"})
        await submit(remove)
        assert row["registration_id"] not in path.read_text()
        replacement = await submit(await preview({**request, "operation_id": "replace"}))
        assert replacement["registration_id"] != receipt["registration_id"]
        stale = {**identity, "action": "remove", "operation_id": "stale"}
        assert (await client.post(base + "/preview", json=stale)).status_code == 409
