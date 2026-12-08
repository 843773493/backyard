"""真实 OS 退出窗口中的 MCP 配置提交、连接重建与 HTTP 事件续读。"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest

from tests.support.mcp.config_recovery import RecoveryCase, ready
from tests.support.mcp.config_recovery import (
    recovery_case as recovery_case,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.http_endpoint import (
    http_schema_endpoint_factory as http_schema_endpoint_factory,  # noqa: PLC0414 - 复用唯一 HTTP/MCP 夹具
)
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
)


async def test_real_retirement_failure_keeps_committed_config_and_reports_cleanup(
    recovery_case: RecoveryCase, http_schema_endpoint_factory,
) -> None:
    case = recovery_case
    async with http_schema_endpoint_factory("old") as old, http_schema_endpoint_factory("new") as new:
        new.definitions.write_text(json.dumps({"probe": {"type": "object"}, "new_connection": {"type": "object"}}))
        path = case.mount.workspace_root / ".boxteam/workspace.jsonc"
        payload = {"config_version": 6, "extends": "builtin:workspace", "settings": {"workspace": {
            "mcp": {"servers": {"schema": {"enabled": True, "transport": "streamable_http", "url": old.url}}},
        }}}
        servers = payload["settings"]["workspace"]["mcp"]["servers"]
        path.write_text(json.dumps(payload), encoding="utf-8")
        async with case.process("cleanup_failure") as (process, reports, base_url):
            original = await ready(process, reports)
            servers["schema"]["url"] = new.url
            path.write_text(json.dumps(payload), encoding="utf-8")
            prefix = f"/api/v1/workspaces/{case.mount.workspace_id}"
            async with httpx.AsyncClient(base_url=base_url, headers=LOCAL_TOKEN_HEADERS, timeout=10) as client:
                async with asyncio.timeout(25):
                    while True:
                        response = await client.get(prefix + "/config/reload-status", headers={"X-Request-ID": "mcp-cleanup-proof"})
                        assert response.status_code == 200, response.text
                        status = response.json()["data"]
                        if status["mcp_cleanup"] and status["mcp_cleanup"][0]["phase"] == "cleanup_failed":
                            break
                        await asyncio.sleep(0.05)
                assert response.headers["x-request-id"] == response.json()["request_id"] == "mcp-cleanup-proof"
                assert status["healthy"] and status["state"] == "active"
                assert status["applied_paths"] == ["/mcp/servers/schema/url"]
                assert not status["restart_required"] and status["deferred_paths"] == []
                cleanup, = status["mcp_cleanup"]
                assert cleanup == {"server_id": "schema", "connection_ref": original["connection_ref"],
                                   "phase": "cleanup_failed", "release_verified": False, "error_type": "ExceptionGroup"}
                assert "private" not in response.text and "must-never-leak" not in response.text
                server_response = await client.get(prefix + "/mcp/servers")
                assert server_response.status_code == 200, server_response.text
                assert {tool["tool_id"] for server in server_response.json()["data"] for tool in server["tools"]} == {
                    "mcp__schema__probe", "mcp__schema__new_connection",
                }
                event = json.loads((reports / "cleanup-event.json").read_text())
                assert event == {"owner_domain": "mcp", "resource_id": original["connection_ref"], "state": "release_failed"}
                published = case.facts()
                assert published["config_apply_journal"][-1]["state"] == "committed"
                assert published["config_events"][-1]["result"] == "applied"
                assert len(published["config_events"]) == 1
                # 失败引用不清除；冲突的新候选不能假装继续替换成功。
                servers["schema"]["url"] = old.url
                path.write_text(json.dumps(payload), encoding="utf-8")
                async with asyncio.timeout(20):
                    while True:
                        response = await client.get(prefix + "/config/reload-status")
                        assert response.status_code == 200, response.text
                        rejected = response.json()["data"]
                        if rejected["state"] == "rejected":
                            break
                        await asyncio.sleep(0.05)
                assert rejected["applied_paths"] == [] and rejected["mcp_cleanup"] == [cleanup]
                assert case.facts()["config_active_snapshot"] == published["config_active_snapshot"]
                (case.context.artifacts_dir / "cleanup-proof.json").write_text(json.dumps({
                    "committed": status, "rejected": rejected, "event": event,
                }, indent=2))


@pytest.mark.parametrize(("window", "wait_for_expiry"), [
    ("before_promotion", False), ("before_promotion", True), ("after_promotion", False),
])
async def test_real_process_exit_recovers_commit_boundary_and_replays_http_events(
    recovery_case: RecoveryCase, http_schema_endpoint_factory, window: str, wait_for_expiry: bool,
) -> None:
    case = recovery_case
    async with http_schema_endpoint_factory("old") as old, http_schema_endpoint_factory("new") as new:
        new.definitions.write_text(json.dumps({"probe": {"type": "object"}, "new_connection": {"type": "object"}}))
        path = case.mount.workspace_root / ".boxteam/workspace.jsonc"
        payload = {"config_version": 6, "extends": "builtin:workspace", "settings": {"workspace": {
            "mcp": {"servers": {"schema": {"enabled": True, "transport": "streamable_http", "url": old.url}}},
        }}}
        servers = payload["settings"]["workspace"]["mcp"]["servers"]
        path.write_text(json.dumps(payload), encoding="utf-8")
        async with case.process(window) as (process, reports, _base_url):
            original = await ready(process, reports)
            servers["schema"]["url"] = new.url
            path.write_text(json.dumps(payload), encoding="utf-8")
            code = await asyncio.wait_for(asyncio.to_thread(process.wait), 20)
            assert code == (81 if window == "before_promotion" else 82), (reports / "process.raw").read_text()
            fault = json.loads((reports / "fault.json").read_text())
            assert fault["url"] == old.url and fault["connection_ref"] == original["connection_ref"]
        crashed = case.facts()
        case.context.artifacts_dir.joinpath("crashed.json").write_text(json.dumps(crashed, indent=2))
        active, = crashed["config_active_snapshot"]
        journal, = crashed["config_apply_journal"]
        assert json.loads(str(journal["side_effects_json"]))
        pending, = crashed["config_pending_candidate"]
        if window == "before_promotion":
            assert json.loads(str(active["payload_json"]))["mcp"]["servers"]["schema"]["url"] == old.url
            assert journal["state"] == pending["state"] == "applying"
            assert not any(event["result"] == "applied" for event in crashed["config_events"])
        else:
            assert json.loads(str(active["payload_json"]))["mcp"]["servers"]["schema"]["url"] == new.url
            assert journal["state"] == "committed" and pending["state"] == "active"
            assert [event["result"] for event in crashed["config_events"]].count("applied") == 1
        claim, = crashed["config_apply_claim"]
        expiry = datetime.fromisoformat(str(claim["lease_expires_at"]))
        if wait_for_expiry:
            await asyncio.sleep(max(0, (expiry - datetime.now(UTC)).total_seconds()) + 0.05)
        async with case.process("recover") as (process, reports, base_url):
            restored = await ready(process, reports)
            if window == "before_promotion" and not wait_for_expiry:
                assert datetime.now(UTC) < expiry, "未覆盖 lease 仍有效的立即重启窗口"
                assert restored["url"] == old.url and restored["state"] == "applying" and not restored["healthy"]
            else:
                assert restored["url"] == new.url and restored["state"] == "active" and restored["healthy"]
            async with httpx.AsyncClient(base_url=base_url, headers={**LOCAL_TOKEN_HEADERS, "X-BoxTeam-Workspace-Id": case.mount.workspace_id}) as client:
                async with asyncio.timeout(40):
                    while True:
                        response = await client.get("/api/v1/config/reload-status")
                        assert response.status_code == 200, response.text
                        assert response.json()["request_id"] == response.headers["X-Request-ID"]
                        status = response.json()["data"]
                        if window == "before_promotion" and datetime.now(UTC) < expiry:
                            assert status["state"] == "applying" and status["active_revision"] == original["active_revision"]
                            live_claim, = case.facts()["config_apply_claim"]
                            assert live_claim["fencing_token"] == claim["fencing_token"]
                        if status["state"] == "active" and status["healthy"] and not case.facts()["config_apply_claim"]:
                            break
                        assert process.poll() is None, (reports / "process.raw").read_text()
                        await asyncio.sleep(0.25)
                servers = await client.get("/api/v1/mcp/servers")
                assert servers.status_code == 200, servers.text
                assert servers.json()["request_id"] == servers.headers["X-Request-ID"]
                server, = servers.json()["data"]
                assert server["status"] == "ready"
                assert {tool["tool_id"] for tool in server["tools"]} == {"mcp__schema__probe", "mcp__schema__new_connection"}
                events = (await client.get("/api/v1/config/events")).json()["data"]["events"]
                applied, = [event for event in events if event["result"] == "applied"]
                assert applied["applied_paths"] == ["/mcp/servers/schema/url"]
                assert applied["deferred_paths"] == [] and applied["active_revision"] == status["active_revision"]
                # 真 HTTP SSE 从原游标续读；断开后再读仍得到同一提交事件。
                for _ in range(2):
                    async with client.stream("GET", "/api/v1/config/events/stream", headers={"Last-Event-ID": str(applied["event_seq"] - 1)}) as stream:
                        assert stream.status_code == 200
                        async with asyncio.timeout(5):
                            async for line in stream.aiter_lines():
                                if line.startswith("data: "):
                                    assert json.loads(line[6:]) == applied
                                    break
                            else:
                                pytest.fail("SSE 没有返回已提交配置事件")
            assert restored["pid"] != original["pid"]
            assert restored["connection_ref"] != original["connection_ref"]
        recovered = case.facts()
        case.context.artifacts_dir.joinpath("recovered.json").write_text(json.dumps(recovered, indent=2))
        assert json.loads(str(recovered["config_active_snapshot"][0]["payload_json"]))["mcp"]["servers"]["schema"]["url"] == new.url
        assert not recovered["config_apply_claim"]
        old_journal = next(row for row in recovered["config_apply_journal"] if row["apply_id"] == journal["apply_id"])
        assert old_journal["state"] == ("recovery_required" if window == "before_promotion" else "committed")
        assert not old.receipts.exists() and not new.receipts.exists()
