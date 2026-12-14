"""Workspace HTTP 端口的 envelope 边界；真实进程请求由通信 Integration 覆盖。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from boxteam_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)
from pydantic import ValidationError

from app.abstractions.state_conflict import SessionArchiveConflictError
from app.core.execution_identity import (
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.domain.communication_observation import observation_error_code
from app.gateway.federation import workspace_port
from app.gateway.federation.workspace_port import (
    WorkspaceCatalogPort,
    WorkspaceSessionMainPort,
)
from app.protocol.federation import (
    FEDERATION_DEADLINE_EXCEEDED,
    FEDERATION_MALFORMED_FRAME,
    FEDERATION_SESSION_MAIN_UNAVAILABLE,
    FEDERATION_TARGET_NOT_RESOLVABLE,
    FEDERATION_TARGET_OWNER_REJECTED,
    FederationError,
)
from app.services.business.communication.addresses import GlobalThreadAddress
from app.services.infrastructure.gateway_communication_client import (
    GatewayCommunicationClient,
)
from app.services.infrastructure.resource_platform import navigation_contract
from app.services.infrastructure.resource_platform.navigation_contract import (
    NAVIGATION_DEADLINE_HEADER,
)
from app.services.infrastructure.resource_platform.virtual_resources.session_context import (
    session_resource_identity,
    session_resource_uri,
)
from tests.support.communication.probe import (
    SOURCE_SESSION,
    SOURCE_THREAD,
    TARGET_SESSION,
    TARGET_THREAD,
    WORKSPACE_ID,
)

REQUEST_ID = "req_workspace_http_port"


@dataclass
class _HTTPContext:
    port: WorkspaceSessionMainPort
    catalog: WorkspaceCatalogPort
    data: object = field(
        default_factory=lambda: {
            "request_id": REQUEST_ID,
            "data": {"session_id": TARGET_SESSION, "thread_id": TARGET_THREAD},
        }
    )
    requests: list[httpx.Request] = field(default_factory=list)
    header_request_id: str = REQUEST_ID
    status: int = 200
    raw: bytes | None = None


@pytest.fixture
async def http_context(monkeypatch: pytest.MonkeyPatch):
    def response(request: httpx.Request) -> httpx.Response:
        context.requests.append(request)
        headers = {"X-Request-ID": context.header_request_id}
        if context.raw is not None:
            return httpx.Response(context.status, content=context.raw, headers=headers)
        return httpx.Response(context.status, json=context.data, headers=headers)

    transport = httpx.MockTransport(response)
    client = httpx.AsyncClient(transport=transport, trust_env=False)
    port = WorkspaceSessionMainPort(http_client=client)
    catalog = WorkspaceCatalogPort(http_client=client)
    routes = ((WORKSPACE_ID, "http://workspace.test"),)
    port.project_workspaces(routes)
    catalog.project_workspaces(routes)
    context = _HTTPContext(port, catalog)
    monkeypatch.setattr(
        "app.gateway.federation.workspace_port.load_proxy_gateway_id",
        lambda: "gateway_3097a8378d6e2c98a52a687e4a004769",
    )
    token = set_current_request_id(REQUEST_ID)
    gateway_token = set_current_gateway_id("gateway_3097a8378d6e2c98a52a687e4a004769")
    try:
        yield context
    finally:
        reset_current_gateway_id(gateway_token)
        reset_current_request_id(token)
        await client.aclose()


async def test_message_archive_refusal_survives_gateway_error_envelope(http_context, read_body, monkeypatch):
    target = GlobalThreadAddress(**read_body["target"])
    source = read_body["source"]
    body = {"source": source, "target": read_body["target"], "communication_id": "comm_" + "1" * 32,
            "payload": {"content": "新投递"}, "request_id": REQUEST_ID}
    refusal = {"code": "archive_in_progress", "session_id": TARGET_SESSION, "thread_id": TARGET_THREAD,
               "reason": "会话正在停止并归档"}
    http_context.status = 409
    http_context.data = {"request_id": REQUEST_ID, "detail": refusal}
    with pytest.raises(FederationError) as forwarded:
        await http_context.port.execute(operation="send", target=body["target"], body=body,
                                        origin=source["gateway_id"], timeout=5)
    assert forwarded.value.code == FEDERATION_TARGET_OWNER_REJECTED
    assert forwarded.value.detail == refusal

    async def relay(_client, _path, *, json):
        assert json["body"] == body
        return httpx.Response(409, headers={"X-Request-ID": REQUEST_ID},
                              json={"request_id": REQUEST_ID, "detail": forwarded.value.to_wire()})

    monkeypatch.setattr(httpx.AsyncClient, "post", relay)
    client = GatewayCommunicationClient(gateway_url="http://gateway.test")
    with pytest.raises(SessionArchiveConflictError) as rejected:
        await client.operation(operation="send", body=body, target=target)
    assert (rejected.value.code, rejected.value.session_id, rejected.value.thread_id, rejected.value.reason) == (
        refusal["code"], TARGET_SESSION, TARGET_THREAD, refusal["reason"],
    )


@pytest.fixture
def read_body() -> dict[str, object]:
    return {
        "observation_id": "obs_http",
        "source_call_id": "cop_http",
        "page_identity": "page_http",
        "page_ordinal": 0,
        "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        "operation": "read",
        "source": {
            "gateway_id": "gateway_source",
            "workspace_id": "11111111-1111-4111-8111-111111111111",
            "session_id": SOURCE_SESSION,
            "thread_id": SOURCE_THREAD,
        },
        "target": {
            "gateway_id": "gateway_3097a8378d6e2c98a52a687e4a004769",
            "workspace_id": WORKSPACE_ID,
            "session_id": TARGET_SESSION,
            "thread_id": TARGET_THREAD,
        },
        "query": {
            "read": {
                "resource_identity": str(
                    session_resource_identity(WORKSPACE_ID, TARGET_SESSION)
                ),
                "uri": session_resource_uri(WORKSPACE_ID, TARGET_SESSION),
                "scope": "workspace",
                "view": "messages",
            },
        },
    }


async def test_main_http_uses_backend_uuid_and_preserves_request_identity(
    http_context: _HTTPContext,
) -> None:
    main = await http_context.port.resolve_main_thread(
        gateway_id="gateway_3097a8378d6e2c98a52a687e4a004769", workspace_id=WORKSPACE_ID, session_id=TARGET_SESSION
    )
    assert main == TARGET_THREAD
    request = http_context.requests[0]
    assert request.url.path == f"/api/v1/sessions/{TARGET_SESSION}/main-thread"
    assert request.headers["X-BoxTeam-Workspace-Id"] == WORKSPACE_ID
    assert request.headers["X-BoxTeam-Gateway-Id"] == "gateway_3097a8378d6e2c98a52a687e4a004769"
    assert request.headers["X-Request-ID"] == REQUEST_ID
    assert request.extensions["timeout"] == {
        "connect": 5, "read": 5, "write": 5, "pool": 5,
    }


@pytest.mark.parametrize(
    "bad",
    [
        "non_json",
        "header_id",
        "body_id",
        "missing_data",
        "session_mismatch",
        "http_error",
    ],
)
async def test_main_http_rejects_untrusted_response(
    http_context: _HTTPContext, bad: str
) -> None:
    if bad == "non_json":
        http_context.raw = b"upstream is not JSON"
    elif bad == "header_id":
        http_context.header_request_id = "req_different"
    elif bad == "body_id":
        http_context.data["request_id"] = "req_different"
    elif bad == "missing_data":
        http_context.data = {"request_id": REQUEST_ID}
    elif bad == "session_mismatch":
        http_context.data["data"]["session_id"] = SOURCE_SESSION
    else:
        http_context.status = 503
    with pytest.raises(FederationError) as error:
        await http_context.port.resolve_main_thread(
            gateway_id="gateway_3097a8378d6e2c98a52a687e4a004769",
            workspace_id=WORKSPACE_ID,
            session_id=TARGET_SESSION,
        )
    assert error.value.code == FEDERATION_SESSION_MAIN_UNAVAILABLE
    assert len(http_context.requests) == 1


async def test_business_relay_keeps_source_and_body(
    http_context: _HTTPContext, read_body: dict[str, object]
) -> None:
    http_context.data = {
        "request_id": REQUEST_ID,
        "data": {"observation_id": "obs_http", "items": []},
    }
    result = await http_context.port.execute(
        operation="read",
        target=read_body["target"],
        body=read_body,
        origin="gateway_source",
        timeout=5,
    )
    assert result == {"observation_id": "obs_http", "items": []}
    request = http_context.requests[0]
    assert (
        request.url.path
        == f"/api/v1/sessions/{TARGET_SESSION}/communication-observations"
    )
    assert request.headers["X-BoxTeam-Communication-Origin"] == "gateway_source"
    assert request.headers["X-Request-ID"] == REQUEST_ID
    import json

    assert json.loads(request.content) == read_body


@pytest.mark.asyncio
async def test_main_http_pool_keeps_concurrent_identity_and_current_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[httpx.Request] = []
    both_entered = asyncio.Event()

    async def response(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 2:
            both_entered.set()
        await both_entered.wait()
        request_id = request.headers["X-Request-ID"]
        return httpx.Response(
            200, headers={"X-Request-ID": request_id},
            json={"request_id": request_id, "data": {
                "session_id": TARGET_SESSION, "thread_id": TARGET_THREAD,
            }},
        )

    monkeypatch.setattr(
        "app.gateway.federation.workspace_port.load_proxy_gateway_id",
        lambda: "gateway_3097a8378d6e2c98a52a687e4a004769",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(response), trust_env=False) as client:
        port = WorkspaceSessionMainPort(http_client=client, request_timeout=3)
        port.project_workspaces((
            ("workspace_one", "http://workspace-one.test"),
            ("workspace_two", "http://workspace-two.test"),
        ))

        async def resolve(workspace_id: str, request_id: str, origin: str) -> str:
            token = set_current_request_id(request_id)
            try:
                return await port.resolve_main_thread(
                    gateway_id=origin, workspace_id=workspace_id, session_id=TARGET_SESSION,
                )
            finally:
                reset_current_request_id(token)

        results = await asyncio.gather(
            resolve("workspace_one", "req_pool_one", "gateway_one"),
            resolve("workspace_two", "req_pool_two", "gateway_two"),
        )
        assert results == [TARGET_THREAD, TARGET_THREAD]
        assert not client.is_closed
        assert [(request.url.host, request.headers["X-BoxTeam-Workspace-Id"],
                 request.headers["X-Request-ID"], request.headers["X-BoxTeam-Communication-Origin"])
                for request in requests] == [
            ("workspace-one.test", "workspace_one", "req_pool_one", "gateway_one"),
            ("workspace-two.test", "workspace_two", "req_pool_two", "gateway_two"),
        ]
        assert all(request.extensions["timeout"] == {
            "connect": 3, "read": 3, "write": 3, "pool": 3,
        } for request in requests)
        port.project_workspaces((("workspace_one", "http://workspace-new.test"),))
        assert await resolve("workspace_one", "req_pool_new", "gateway_new") == TARGET_THREAD
        assert requests[-1].url.host == "workspace-new.test"
        assert requests[-1].headers["X-Request-ID"] == "req_pool_new"
        assert requests[-1].headers["X-BoxTeam-Communication-Origin"] == "gateway_new"


@pytest.mark.parametrize("change", ["origin", "target", "operation"])
async def test_business_relay_rejects_identity_drift_before_http(
    http_context: _HTTPContext, read_body: dict[str, object], change: str
) -> None:
    target, origin, operation = read_body["target"], "gateway_source", "read"
    if change == "origin":
        origin = "gateway_forged"
    elif change == "target":
        target = {**target, "thread_id": SOURCE_THREAD}
    else:
        operation = "wait"
    with pytest.raises(FederationError):
        await http_context.port.execute(
            operation=operation, target=target, body=read_body, origin=origin, timeout=5
        )
    assert http_context.requests == []


async def test_cold_catalog_returns_backend_identity(
    http_context: _HTTPContext,
) -> None:
    http_context.data = {
        "request_id": REQUEST_ID,
        "data": {"items": [{"session_id": TARGET_SESSION}]},
    }
    assert await http_context.catalog.local_session_workspaces(TARGET_SESSION) == (
        WORKSPACE_ID,
    )
    assert http_context.requests[0].headers["X-BoxTeam-Workspace-Id"] == WORKSPACE_ID


async def test_cold_catalog_rejects_non_json(http_context: _HTTPContext) -> None:
    http_context.raw = b"not JSON"
    with pytest.raises(FederationError, match="不是 JSON") as error:
        await http_context.catalog.local_session_workspaces(TARGET_SESSION)
    assert error.value.code == FEDERATION_SESSION_MAIN_UNAVAILABLE


@pytest.fixture
def context_read_body() -> dict[str, object]:
    uri = session_resource_uri(WORKSPACE_ID, TARGET_SESSION, gateway_authority="gateway_3097a8378d6e2c98a52a687e4a004769")
    target = {
        "gateway_id": "gateway_3097a8378d6e2c98a52a687e4a004769", "resource_identity": str(session_resource_identity(WORKSPACE_ID, TARGET_SESSION)),
        "uri": uri, "scope": "workspace",
    }
    return {
        "source_gateway_id": "gateway_source", "resource_target": target,
        "read": {key: target[key] for key in ("resource_identity", "uri", "scope")} | {"view": "information"},
    }


@pytest.mark.parametrize(
    ("status", "detail", "expected_code", "expected_owner_code", "expected_owner"),
    [
        (404, "missing", FEDERATION_TARGET_NOT_RESOLVABLE, None, None),
        (403, "unshared", FEDERATION_TARGET_NOT_RESOLVABLE, None, None),
        (400, {"code": "unsupported_view"}, FEDERATION_TARGET_OWNER_REJECTED, "unsupported_view", "resource_uri_resolver"),
        (400, {"code": "scope_mismatch"}, FEDERATION_TARGET_OWNER_REJECTED, "scope_mismatch", "resource_uri_resolver"),
        (409, {"code": "snapshot_changed"}, FEDERATION_TARGET_OWNER_REJECTED, "snapshot_changed", "context_revision"),
        (400, {"code": "made-up-code", "message": "/private/path"}, FEDERATION_SESSION_MAIN_UNAVAILABLE, None, None),
    ],
)
async def test_context_query_preserves_owner_reject_codes_without_locator_disclosure(
    http_context: _HTTPContext, context_read_body: dict[str, object],
    status: int, detail: object, expected_code: str,
    expected_owner_code: str | None, expected_owner: str | None,
) -> None:
    http_context.status = status
    http_context.data = {"request_id": REQUEST_ID, "detail": detail}
    with pytest.raises(FederationError) as error:
        await http_context.port.execute(
            operation="read", target=context_read_body["resource_target"], body=context_read_body,
            origin="gateway_source", timeout=5,
        )
    assert error.value.code == expected_code
    assert "/private/path" not in str(error.value)
    assert error.value.detail.get("code") == expected_owner_code
    assert error.value.detail.get("owner") == expected_owner
    assert len(http_context.requests) == 1
    assert http_context.requests[0].url.path == "/api/v1/context/read"


async def test_observation_rejection_keeps_owner_code_for_existing_consumer(
    http_context: _HTTPContext, read_body: dict[str, object],
) -> None:
    http_context.status = 409
    http_context.data = {
        "request_id": REQUEST_ID,
        "detail": {
            "code": "read-snapshot-invalid",
            "message": "/private/path",
            "detail": {"locator": "/private/path"},
        },
    }

    with pytest.raises(FederationError) as error:
        await http_context.port.execute(
            operation="read",
            target=read_body["target"],
            body=read_body,
            origin="gateway_source",
            timeout=5,
        )

    assert error.value.code == FEDERATION_TARGET_OWNER_REJECTED
    assert error.value.detail == {
        "owner": "communication_observation",
        "code": "read-snapshot-invalid",
    }
    assert observation_error_code({"detail": error.value.to_wire()}) == (
        "read-snapshot-invalid"
    )
    assert "/private/path" not in str(error.value)
    assert "/private/path" not in repr(error.value.to_wire())
    assert http_context.requests[0].url.path == (
        f"/api/v1/sessions/{TARGET_SESSION}/communication-observations"
    )


async def test_context_target_rejects_unregistered_workspace_before_http(
    http_context: _HTTPContext, context_read_body: dict[str, object],
) -> None:
    http_context.port.project_workspaces(())
    with pytest.raises(FederationError) as error:
        await http_context.port.execute(
            operation="read", target=context_read_body["resource_target"], body=context_read_body,
            origin="gateway_source", timeout=5,
        )
    assert error.value.code == FEDERATION_TARGET_NOT_RESOLVABLE
    assert not http_context.requests


async def test_context_target_enforces_one_total_deadline(
    http_context: _HTTPContext, context_read_body: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def wait_beyond_deadline(*_args, **_kwargs):
        await asyncio.Event().wait()
    monkeypatch.setattr(http_context.port, "read_resource_context", wait_beyond_deadline)
    with pytest.raises(FederationError) as error:
        await http_context.port.execute(
            operation="read", target=context_read_body["resource_target"], body=context_read_body,
            origin="gateway_source", timeout=0.02,
        )
    assert error.value.code == FEDERATION_DEADLINE_EXCEEDED
    assert not http_context.requests


async def test_navigation_forwards_execution_budget_without_changing_query(http_context, monkeypatch):
    clock = SimpleNamespace(monotonic=lambda: 50.0, time=lambda: 1000.0)
    monkeypatch.setattr(workspace_port, "time", clock)
    monkeypatch.setattr(navigation_contract, "time", clock)
    gateway_id = "gateway_3097a8378d6e2c98a52a687e4a004769"
    uri = f"boxteam://workspace/{WORKSPACE_ID}/resources/files/root"
    qualified = uri.replace("boxteam://", f"boxteam://{gateway_id}/")
    query = {"uri": qualified, "operation": "list", "timeout_ms": 1234}
    target = {"gateway_id": gateway_id, "uri": qualified}
    http_context.data = {"request_id": REQUEST_ID, "data": {"node": {
        "uri": uri, "resource_shape": "directory", "operations": ["describe", "list"], "child_path": "file_segments"}}}
    result = await http_context.port.execute(operation="read", target=target,
        body={"source_gateway_id": "gateway_source", "navigation_target": target, "navigation": query},
        origin="gateway_source", timeout=0.5)
    assert result["node"]["uri"] == uri
    outgoing, = http_context.requests
    assert json.loads(outgoing.content)["timeout_ms"] == 1234
    assert float(outgoing.headers[NAVIGATION_DEADLINE_HEADER]) == 1000.5
    assert outgoing.headers["X-Request-ID"] == REQUEST_ID


@pytest.fixture
def mutation_body():
    gateway = "gateway_3097a8378d6e2c98a52a687e4a004769"
    uri = f"boxteam://{gateway}/workspace/{WORKSPACE_ID}/resources/files/root/%E6%96%87%20%E4%BB%B6.txt"
    return {
        "source_gateway_id": "gateway_source", "source_workspace_id": WORKSPACE_ID,
        "mutation_target": {"gateway_id": gateway, "uri": uri, "mutation_kind": "text"},
        "mutation": {"create": {"target": uri, "content": "/ordinary/file-content"}},
    }


@pytest.fixture
def mutation_response(mutation_body):
    uri = mutation_body["mutation_target"]["uri"]
    return {
        "receipt": {"status": "success", "effect": "completed", "target": uri, "retryable": False, "explanation": "",
                    "files": [{"path": uri, "state": "published"}]},
        "snapshots": [{"uri": uri, "before_exists": False, "before_content": "",
                       "after_exists": True, "after_content": "/ordinary/file-content"}],
    }


@pytest.mark.parametrize("address", [
    "/private/target.txt", r"C:\private\target.txt", r"\\host\share\target.txt",
    "relative/target.txt", "file:///private/target.txt", "boxteam://invalid",
])
@pytest.mark.parametrize("location", [("receipt", "target"), ("receipt", "files", 0, "path"), ("snapshots", 0, "uri")])
async def test_text_mutation_rejects_invalid_output_addresses_at_target_port(
    http_context, mutation_body, mutation_response, location, address, caplog,
):
    node = mutation_response
    for key in location[:-1]:
        node = node[key]
    node[location[-1]] = address
    http_context.data = {"request_id": REQUEST_ID, "data": mutation_response}
    with pytest.raises(FederationError) as caught:
        await http_context.port.execute(operation="file_write", target=mutation_body["mutation_target"],
            body=mutation_body, origin="gateway_source", timeout=5)
    assert caught.value.code == FEDERATION_MALFORMED_FRAME
    assert address not in json.dumps(caught.value.to_wire())
    cause = caught.value.__cause__
    assert isinstance(cause, ValidationError)
    assert [(item["loc"], item["input"]) for item in cause.errors()] == [(location, address)]
    assert any(record.exc_info and record.exc_info[1] is cause for record in caplog.records)
    outgoing, = http_context.requests
    assert outgoing.url.path == "/api/v1/resources/text-mutations"
    assert outgoing.headers["X-Request-ID"] == REQUEST_ID

    # 同入口恢复后原样传递已封存 URI 和正文，不读取文件、不改写编码。
    node[location[-1]] = mutation_body["mutation_target"]["uri"]
    actual = await http_context.port.execute(operation="file_write", target=mutation_body["mutation_target"],
        body=mutation_body, origin="gateway_source", timeout=5)
    assert actual == mutation_response
    assert len(http_context.requests) == 2
