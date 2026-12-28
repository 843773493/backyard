"""终端传输拒绝的正文只进入诊断，不进入普通 API 与资源记录。"""

from __future__ import annotations

import json
import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from app.schemas.gateway.service_plugin import PluginBinding
from app.services.infrastructure.terminal_plugin_client import TerminalPluginClient
from tests.support.resource_owners.sessions import SESSION_A, WORKSPACE_ID
from tests.support.resource_owners.terminal import TerminalOwnerFixture


@pytest.mark.parametrize("native_path", [
    "/private/workspace/key", r"C:\Users\owner\secret.key",
    r"\\server\share\secret.key", r"\\?\UNC\server\share\secret.key",
])
@pytest.mark.parametrize("failure, stage", [
    ("http", None), ("data", "envelope.data"),
    ("terminal", "envelope.terminal"), ("status", "terminal"),
    ("missing_status", "terminal"), ("status_type", "terminal"),
    ("json", "json"), ("utf8", "json"), ("response", "response"),
])
def test_transport_error_body_stays_in_diagnostics_after_owner_restart(
    terminal_resource_api_client: TestClient, terminal_owner_bundle: TerminalOwnerFixture,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, native_path: str,
    failure: str, stage: str | None, resource_http,
) -> None:
    created = terminal_resource_api_client.post("/api/v1/resources/terminals", json={"session_id": SESSION_A})
    assert created.status_code == 200, created.text
    resource = created.json()["data"]
    rid = resource["resource_id"]
    detached = terminal_resource_api_client.post(f"/api/v1/resources/{rid}/detach", json={
        "expected_revision": resource["owner_revision"], "thread": resource["source_thread"],
    })
    assert detached.status_code == 200, detached.text
    resource = detached.json()["data"]
    transport = TerminalPluginClient(gateway_url="http://terminal.test", workspace_id=WORKSPACE_ID,
        binding=PluginBinding(package_id="backyard.developer-tools", package_version="0.1.0",
            plugin_id="terminal", enabled=True, workspace_id=WORKSPACE_ID))
    attempted: list[tuple[str, str]] = []
    diagnostic: object
    if failure == "data":
        diagnostic = {"data": native_path}
    elif failure == "terminal":
        diagnostic = {"data": {"terminal": native_path}}
    elif failure in {"status", "missing_status", "status_type"}:
        diagnostic = {**terminal_owner_bundle.transport.records[rid], "status": native_path}
        if failure == "missing_status":
            del diagnostic["status"]
            diagnostic["diagnostic"] = native_path
        elif failure == "status_type":
            diagnostic["status"] = [native_path]
    else:
        diagnostic = [native_path] if failure == "response" else {"error": f"读取失败: {native_path}", "cwd": native_path}
    envelope = {"data": {"terminal": diagnostic}} if stage == "terminal" else diagnostic
    body = json.dumps(envelope, ensure_ascii=False).encode()
    if failure == "json":
        body += b" trailing"
    elif failure == "utf8":
        body += b"\xff"
    if failure in {"json", "utf8"}:
        diagnostic = body
    elif failure == "http":
        diagnostic = body.decode()

    def rejected(request: httpx.Request) -> httpx.Response:
        assert request.extensions["timeout"]["read"] == 10
        attempted.append((request.method, str(request.url)))
        if failure == "http":
            return httpx.Response(500, content=body)
        return httpx.Response(200, content=body)

    resource_http(rejected)
    monkeypatch.setattr(terminal_owner_bundle.transport, "delete_resource", transport.delete_resource)
    command = {"expected_revision": resource["owner_revision"]}
    with caplog.at_level(logging.ERROR):
        failed = terminal_resource_api_client.post(f"/api/v1/resources/{rid}/delete", json=command)
    value_error = failure in {"json", "utf8", "missing_status", "status_type"}
    assert failed.status_code == (400 if value_error else 500), failed.text
    error_type = "ValueError" if value_error else "TypeError"
    expected = (
        "TerminalRequestError: 终端管理器请求失败: method=DELETE, status=500, "
        "package_version=0.1.0；请查看工作区终端服务日志"
        if failure == "http" else
        f"{error_type}: 终端管理器响应协议错误: stage={stage}；请查看工作区终端服务日志"
    )
    if value_error or failure == "http":
        assert failed.json() == {"detail": expected}
        assert failed.headers["X-Request-ID"]
    else:
        assert failed.json()["message"] == expected
        assert failed.headers["X-Request-ID"] == failed.json()["request_id"]
    assert native_path not in failed.text
    diagnostic_records = [
        record for record in caplog.records
        if record.name == "app.services.infrastructure.terminal_plugin_client"
        and isinstance(record.args, tuple) and record.args[-1] == diagnostic
    ]
    assert len(diagnostic_records) == 1
    cause_types = {
        "http": httpx.HTTPStatusError, "status": TypeError,
        "missing_status": ValueError, "status_type": ValueError,
        "json": json.JSONDecodeError, "utf8": UnicodeDecodeError,
    }
    if failure in cause_types:
        diagnostic_record = diagnostic_records[0]
        assert diagnostic_record.exc_info is not None
        cause = diagnostic_record.exc_info[1]
        assert type(cause) is cause_types[failure]
        if failure == "http":
            assert any(
                record.name == "app.core.failures"
                and f"原因: {type(cause).__name__}: {cause}" in record.getMessage()
                for record in caplog.records
            )
    terminal_owner_bundle.restart()
    observed = terminal_resource_api_client.get(f"/api/v1/resources/{rid}", params={"include_output": "false"})
    assert observed.status_code == 200, observed.text
    current = observed.json()["data"]
    assert current["error"] == expected
    assert current["reconciliation_status"] == "unknown"
    assert current["available_actions"] == ["stop", "delete", "terminal-appearance"]
    listed = terminal_resource_api_client.get("/api/v1/resources?kind=terminal")
    assert listed.status_code == 200, listed.text
    assert listed.json()["data"]["items"] == [current]
    assert native_path not in (terminal_owner_bundle.root / ".bkyd/terminal-resources.json").read_text()
    pending, = terminal_owner_bundle.leases.leases_for_resource(rid)
    assert pending.status == "reconcile_required"
    retry = terminal_resource_api_client.post(f"/api/v1/resources/{rid}/delete", json=command)
    assert retry.status_code == 409, retry.text
    assert attempted == [("DELETE", f"http://terminal.test/api/gateway/service-plugins/backyard.developer-tools/terminal/services/http/api/terminals/{rid}?package_version=0.1.0&workspace_id={WORKSPACE_ID}")]


def test_invalid_terminal_grant_keeps_the_original_lease_pending(
    terminal_resource_api_client: TestClient, terminal_owner_bundle: TerminalOwnerFixture,
    terminal_plugin_client: TerminalPluginClient, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, resource_http,
) -> None:
    created = terminal_resource_api_client.post("/api/v1/resources/terminals", json={"session_id": SESSION_A})
    assert created.status_code == 200, created.text
    resource = created.json()["data"]
    rid = resource["resource_id"]
    grant = {
        "resource_id": "term_foreign", "owner_revision": resource["owner_revision"],
        "grant_token": "temporary-grant-secret", "expires_at": "2026-10-05T00:00:30Z",
    }
    resource_http(lambda request: httpx.Response(200, json={"data": grant}, headers={
        "X-Backyard-Plugin-Instance-Id": "terminal-instance", "X-Backyard-Plugin-Gateway-Id": "gateway_test",
    }))
    monkeypatch.setattr(terminal_owner_bundle.transport, "issue_transport_grant", terminal_plugin_client.issue_transport_grant)
    failed = terminal_resource_api_client.post(f"/api/v1/resources/{rid}/transport-grant", json={
        "expected_revision": resource["owner_revision"], "thread": resource["source_thread"],
    })
    assert failed.status_code == 500, failed.text
    detail = failed.json()["message"]
    assert f"stage=grant.receipt, resource_id={rid}" in detail
    assert "temporary-grant-secret" not in failed.text + caplog.text
    terminal_owner_bundle.restart()
    observed = terminal_resource_api_client.get(f"/api/v1/resources/{rid}")
    assert observed.status_code == 200, observed.text
    current = observed.json()["data"]
    assert current["reconciliation_status"] == "unknown" and current["error"] == detail
    pending, = terminal_owner_bundle.leases.leases_for_resource(rid)
    assert pending.status == "reconcile_required"
