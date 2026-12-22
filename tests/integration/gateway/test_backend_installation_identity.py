"""真实启动、合并挂载与重启保持目标安装域身份。"""

from __future__ import annotations

import asyncio
import json

import commentjson
import httpx

from app.core.backend_identity import read_backend_id
from app.gateway.credentials import FederationCredential
from app.gateway.federation.ports import principal_ref_for_gateway
from tests.integration.test_shared_managed_backend_lifecycle import (
    SharedBackendCase,
    _join_group,
)
from tests.integration.test_shared_managed_backend_lifecycle import (
    root_binding_peer_credential as root_binding_peer_credential,  # noqa: PLC0414
)
from tests.integration.test_shared_managed_backend_lifecycle import (
    shared_backend_case as shared_backend_case,  # noqa: PLC0414
)


async def test_installation_identity_survives_group_changes_and_gateway_restart(
    shared_backend_case: SharedBackendCase,
    root_binding_peer_credential: FederationCredential,
) -> None:
    case = shared_backend_case
    # Gateway 监听后异步恢复 Backend，登记入口等待已安排的恢复完成。
    inventory = await case.data("GET", "/api/gateway/workspaces")
    default_workspace = next(item for item in inventory["items"] if item["system_default"])
    assert default_workspace["status"] == "ready", default_workspace
    backend_id = read_backend_id(case.backyard_home)

    async def health(workspace_id: str | None = None) -> dict[str, object]:
        request_id = "installation-identity-" + (workspace_id or "initial")
        response = await case.client.get("/api/v1/health", headers={
            "X-Request-ID": request_id,
            **({"X-Backyard-Workspace-Id": workspace_id} if workspace_id else {}),
        })
        assert response.status_code == 200, response.text
        assert response.headers["X-Request-ID"] == request_id
        payload = response.json()
        assert payload["backend_id"] == backend_id
        assert payload["status"] == "ok"
        return payload

    initial = await health()
    primary, secondary, joined = await _join_group(case)
    assert initial["workspace_id"] == primary
    joined_health = [await health(identity) for identity in (primary, secondary)]
    assert {item["process_id"] for item in joined_health} == {initial["process_id"]}
    assert {item["backend_generation"] for item in joined_health} == {joined["backend_generation"]}
    assert joined["backend_generation"] == initial["backend_generation"]
    config_status_path = f"/api/v1/workspaces/{secondary}/config/reload-status"
    primary_status_path = f"/api/v1/workspaces/{primary}/config/reload-status"
    primary_before = await case.data("GET", primary_status_path)
    config_file = case.roots[1] / ".bkyd/workspace.jsonc"
    document = commentjson.loads(config_file.read_text(encoding="utf-8"))
    supervision = document["settings"]["workspace"].setdefault("mcp", {}).setdefault("supervision", {})
    supervision["sealed_call_timeout_seconds"] = 1900
    config_file.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    async with asyncio.timeout(15):
        while True:
            pending = await case.data("GET", config_status_path)
            if pending["state"] == "pending_restart":
                assert pending["candidate_ref"], pending
                break
            assert pending["last_error"] is None, pending
            await asyncio.sleep(0.1)
    restart_path = f"/api/gateway/workspaces/{secondary}/runtime/restart-safe"
    group = {
        "expected_backend_generation": joined["backend_generation"], "expected_workspace_ids": [primary, secondary],
    }
    blocked = await case.data("POST", restart_path)
    assert blocked["status"] == "blocked" and blocked["blockers"][0]["kind"] == "backend_group"
    assert await case.data("GET", config_status_path) == pending

    gateway_config = case.backyard_home / "config/gateway.jsonc"
    gateway_document = commentjson.loads(gateway_config.read_text(encoding="utf-8"))
    permissions = gateway_document["settings"]["gateway"].setdefault("permissions", {})
    permissions["federation"] = {"rules": [
        {"capability": capability, "effect": effect,
         "principal_ref": principal_ref_for_gateway(root_binding_peer_credential.peer_gateway_id)}
        for capability, effect in (("managed_workspace_admin", "allow"), ("configuration_write", "deny"))
    ]}
    gateway_status_path = "/api/gateway/config/reload-status"
    gateway_revision = (await case.data("GET", gateway_status_path))["active_revision"]
    gateway_config.write_text(json.dumps(gateway_document, ensure_ascii=False), encoding="utf-8")
    async with asyncio.timeout(15):
        while True:
            status = await case.data("GET", gateway_status_path)
            assert status["last_error"] is None, status
            if status["active_revision"] != gateway_revision:
                break
            await asyncio.sleep(0.1)
    request_id = "installation-identity-denied-configuration-write"
    async with httpx.AsyncClient(base_url=case.client.base_url, timeout=30, trust_env=False) as peer:
        denied = await peer.post(restart_path, json=group, headers={
            "X-Backyard-Federation-Token": root_binding_peer_credential.token, "X-Request-ID": request_id,
        })
    assert denied.status_code == 403, denied.text
    assert denied.headers["X-Request-ID"] == request_id
    assert "configuration_write" in denied.json()["detail"]
    assert await case.data("GET", config_status_path) == pending
    assert (await health(secondary))["process_id"] == joined_health[1]["process_id"]

    restarted = await case.data("POST", restart_path, json=group)
    assert restarted["status"] == "restarted", restarted
    assert restarted["backend_generation"] != joined["backend_generation"]
    active = await case.data("GET", config_status_path)
    assert active["state"] == "active" and active["candidate_ref"] == pending["candidate_ref"]
    assert active["active_revision"] > pending["active_revision"]
    assert (await case.data("GET", primary_status_path))["active_revision"] == primary_before["active_revision"]
    restarted_health = [await health(identity) for identity in (primary, secondary)]
    assert {item["backend_generation"] for item in restarted_health} == {restarted["backend_generation"]}
    assert restarted_health[0]["process_id"] == restarted_health[1]["process_id"] != joined_health[0]["process_id"]
    await case.data("POST", f"/api/gateway/workspaces/{secondary}/activate")
    assert (await health())["workspace_id"] == secondary
    await case.restart_gateway()
    restored = await case.data("GET", "/api/gateway/workspaces")
    assert {item["workspace_id"] for item in restored["items"] if item["status"] == "ready"} >= {primary, secondary}
    for identity in (primary, secondary):
        assert (await health(identity))["workspace_id"] == identity
    assert read_backend_id(case.backyard_home) == backend_id
