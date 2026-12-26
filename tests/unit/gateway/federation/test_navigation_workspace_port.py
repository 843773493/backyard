"""只读导航到 Workspace owner 的真实 HTTP envelope 与拒绝边界。"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.core.execution_identity import (
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.gateway.federation import workspace_port
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from app.protocol.federation import (
    FEDERATION_SESSION_MAIN_UNAVAILABLE,
    FEDERATION_TARGET_OWNER_REJECTED,
    FederationError,
)
from tests.support.communication.probe import WORKSPACE_ID
from tests.unit.gateway.test_federation_workspace_port import REQUEST_ID, _HTTPContext
from tests.unit.gateway.test_federation_workspace_port import (
    http_context as http_context,  # noqa: PLC0414 - 复用真实 HTTP port fixture
)

GATEWAY_ID = "gateway_3097a8378d6e2c98a52a687e4a004769"
URI = f"backyard://{GATEWAY_ID}/workspace/{WORKSPACE_ID}/resources/files/root"
TARGET: dict[str, object] = {"gateway_id": GATEWAY_ID, "uri": URI}
BODY: dict[str, object] = {"source_gateway_id": "gateway_source", "navigation_target": TARGET,
                          "navigation": {"uri": URI, "operation": "list"}}


@pytest.fixture(autouse=True)
async def navigation_gateway_context(http_context):
    # 通用 port fixture 的占位 Gateway 不属于此处冻结的导航 audience。
    token = set_current_gateway_id(GATEWAY_ID)
    try:
        yield
    finally:
        reset_current_gateway_id(token)


@pytest.fixture
def native_executors(http_context: _HTTPContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "targets.json", gateway_id=GATEWAY_ID)
    monkeypatch.setattr(http_context.port, "_registry", registry)
    try:
        yield registry
    finally:
        registry.close()


@pytest.mark.parametrize("selection", ["default", "explicit", "missing", "none"])
async def test_native_navigation_uses_local_executor_and_preserves_gateway_root(
    http_context: _HTTPContext, native_executors: GatewayWorkspaceRegistry, tmp_path: Path, selection: str,
) -> None:
    native = f"backyard://gateway/{GATEWAY_ID}/resources/files/01900000000070008000000000000001"
    qualified = native.replace("backyard://", f"backyard://{GATEWAY_ID}/")
    target = {"gateway_id": GATEWAY_ID, "uri": qualified}
    body = {"source_gateway_id": "gateway_source", "navigation_target": target,
            "navigation": {"uri": qualified, "operation": "list"}}
    executor_id = "00000000-0000-4000-8000-000000000001"
    if selection != "none":
        for workspace_id, host in ((executor_id, "native.test"), (WORKSPACE_ID, "later.test")):
            native_executors.upsert(WorkspaceTarget(
                gateway_id=GATEWAY_ID, workspace_id=workspace_id, name=host, backend_url=f"http://{host}",
                root_path=str(tmp_path / workspace_id), connection_kind="local",
            ), activate=True)
    if selection == "explicit":
        body["workspace_id"] = WORKSPACE_ID
    if selection == "missing":
        body["workspace_id"] = "00000000-0000-4000-8000-000000000099"
    http_context.data["data"] = {"node": {"uri": native, "resource_shape": "directory", "operations": ["describe", "list"], "child_path": "file_segments"}}
    if selection in {"missing", "none"}:
        with pytest.raises(FederationError) as error:
            await http_context.port.execute(operation="read", target=target, body=body, origin="gateway_source", timeout=2.5)
        assert error.value.code == "target_not_resolvable"
        assert http_context.requests == []
        return
    result = await http_context.port.execute(operation="read", target=target, body=body, origin="gateway_source", timeout=2.5)
    assert result["node"]["uri"] == native
    request, = http_context.requests
    assert request.url.host == ("later.test" if selection == "explicit" else "native.test")
    assert request.headers["X-Backyard-Workspace-Id"] == (WORKSPACE_ID if selection == "explicit" else executor_id)
    assert json.loads(request.content)["uri"] == native
    assert all(native_executors.route_reference_counts(target.key) == (0, 0) for target in native_executors.targets())


async def test_navigation_calls_fixed_workspace_owner_with_remaining_budget(
    http_context: _HTTPContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = time.monotonic()
    ticks = iter((started, started + 0.25, started + 0.5))
    monkeypatch.setattr(workspace_port, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    normalized = f"backyard://workspace/{WORKSPACE_ID}/resources/files/root"
    http_context.data["data"] = {"node": {"uri": normalized, "resource_shape": "directory", "operations": ["describe", "list"], "child_path": "file_segments"}}
    result = await http_context.port.execute(operation="read", target=TARGET, body=BODY, origin="gateway_source", timeout=2.5)
    assert result["node"]["uri"] == normalized
    request = http_context.requests[0]
    assert request.url.path == "/api/v1/resources/navigation"
    assert request.headers["X-Backyard-Workspace-Id"] == WORKSPACE_ID
    assert request.headers["X-Backyard-Communication-Origin"] == "gateway_source"
    assert json.loads(request.content)["uri"] == normalized
    assert set(request.extensions["timeout"].values()) == {2.0}


async def test_navigation_invalid_owner_reply_never_discloses_raw_data(http_context: _HTTPContext) -> None:
    http_context.data["data"] = {"node": {"uri": "/private/owner-locator", "resource_shape": "/private/owner-locator"}}
    with pytest.raises(FederationError) as error:
        await http_context.port.execute(operation="read", target=TARGET, body=BODY, origin="gateway_source", timeout=2.5)
    assert error.value.code == "federation-malformed-frame"
    assert "/private/owner-locator" not in str(error.value)


@pytest.mark.parametrize("identity", ["valid", "wrong-header", "wrong-body"])
async def test_navigation_preserves_file_error_only_with_matching_request_identity(http_context: _HTTPContext, identity: str) -> None:
    detail = {"owner": "resource_file_operations", "code": "output_limit_exceeded",
              "reason": "scan_limit", "message": "目录扫描达到本次节点上限"}
    http_context.status = 400
    http_context.error_disclosure = "public"
    http_context.data = {"detail": detail, "request_id": REQUEST_ID if identity != "wrong-body" else "other"}
    if identity == "wrong-header":
        http_context.header_request_id = "other"
    with pytest.raises(FederationError) as error:
        await http_context.port.execute(operation="read", target=TARGET, body=BODY, origin="gateway_source", timeout=2.5)
    if identity == "valid":
        assert error.value.code == FEDERATION_TARGET_OWNER_REJECTED
        assert error.value.detail == {**detail, "workspace_status": http_context.status}
    else:
        assert error.value.code == FEDERATION_SESSION_MAIN_UNAVAILABLE


@pytest.mark.parametrize("status,detail,expected", [
    (404, {"owner": "resource_file_operations", "code": "file_not_found", "reason": "not_found", "message": "目标文件不存在"}, FEDERATION_TARGET_OWNER_REJECTED),
    (403, {"owner": "resource_uri_resolver", "code": "capability_denied", "message": "未授权"}, "target_not_resolvable"),
    (404, {"owner": "resource_uri_resolver", "code": "unknown_resource", "message": "资源未共享"}, "target_not_resolvable"),
])
async def test_navigation_distinguishes_owner_missing_from_hidden_resource(
    http_context: _HTTPContext, status: int, detail: dict[str, str], expected: str,
) -> None:
    http_context.status = status
    http_context.error_disclosure = "public" if expected == FEDERATION_TARGET_OWNER_REJECTED else "hidden"
    http_context.data = {"request_id": REQUEST_ID, "detail": detail}

    with pytest.raises(FederationError) as error:
        await http_context.port.execute(operation="read", target=TARGET, body=BODY,
                                        origin="gateway_source", timeout=2.5)

    assert error.value.code == expected
    if expected == FEDERATION_TARGET_OWNER_REJECTED:
        assert error.value.detail == {**detail, "workspace_status": http_context.status}
    else:
        assert error.value.detail == {}


@pytest.mark.parametrize("failure,code", [
    (httpx.ConnectError, "federation-session-main-unavailable"),
    (httpx.ReadTimeout, "federation-deadline-exceeded"),
])
async def test_navigation_transport_errors_do_not_expose_provider_locator(http_context: _HTTPContext, monkeypatch: pytest.MonkeyPatch, failure: type[httpx.RequestError], code: str) -> None:
    async def fail(*_args, **_kwargs):
        raise failure("http://private-owner-locator:9999/api/v1/resources/navigation")
    monkeypatch.setattr(http_context.port._http_client, "request", fail)
    with pytest.raises(FederationError) as error:
        await http_context.port.execute(operation="read", target=TARGET, body=BODY, origin="gateway_source", timeout=2.5)
    assert error.value.code == code
    assert "private-owner-locator" not in str(error.value)
