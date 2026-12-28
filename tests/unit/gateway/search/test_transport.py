"""真实 ASGI／HTTP 编码与显式下游替身；不把这些检查称为实网验收。"""

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from app.core.path_utils import get_gateway_root
from app.core.trace_middleware import TraceMiddleware
from app.gateway.control.catalog_search import (
    GatewaySessionCatalogSearchService,
    _CatalogSnapshot,
)
from app.gateway.control.navigation import WorkspaceNavigationStore
from app.gateway.credentials import FederationCredentialStore
from app.gateway.federation import FEDERATION_PROTOCOL_VERSION, RemoteGatewayConnection
from app.gateway.registry import (
    GatewayWorkspaceRegistry,
    WorkspaceTarget,
)
from app.gateway.registry.owners import workspace_owner
from app.gateway.routes.search import router
from app.gateway.runtime.workspace import WorkspaceRuntime
from app.gateway.search.transport import SearchTransport
from app.protocol.gateway_http import TARGET_GATEWAY_ID_HEADER
from app.schemas.gateway.management_targets import GatewayConnectionStateDTO
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.search import WorkspaceSearchResultDTO
from app.schemas.internal_v2.session_navigation import (
    SessionCatalogNodeDTO,
    SessionCatalogSearchResultsDTO,
)
from app.schemas.search_federation import FederatedSearchEventDTO
from app.services.infrastructure.llm_request_log_reader import LLMRequestLogError
from app.services.infrastructure.session_trace.trace_search import TraceSearchError

GATEWAY = "gateway_" + "a" * 32
OWNERS = [{"gateway_id": GATEWAY, "workspace_id": f"00000000-0000-4000-8000-{index:012d}"} for index in range(1, 4)]


class PausedBody(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.closed = asyncio.Event()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.entered.set()
        await asyncio.Event().wait()
        yield b"unreachable"

    async def aclose(self) -> None:
        await asyncio.sleep(0)
        self.closed.set()


@dataclass
class SearchHTTP:
    client: httpx.AsyncClient
    registry: GatewayWorkspaceRegistry
    requests: list[httpx.Request] = field(default_factory=list)
    mode: str = "normal"
    paused: PausedBody = field(default_factory=PausedBody)
    mirror: GatewaySessionCatalogSearchService | None = None
    network_error: type[httpx.RequestError] | None = None
    cursor_rejection: tuple[LLMRequestLogError | TraceSearchError, int] | None = None

    async def receive(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.network_error is not None:
            raise self.network_error("原网络故障详情", request=request)
        payload = json.loads(request.content)
        request_id = request.headers["X-Request-ID"]
        headers = {"X-Request-ID": request_id, "Content-Type": "application/json"}
        if self.cursor_rejection is not None:
            error, status = self.cursor_rejection
            return httpx.Response(status, headers=headers, json={"detail": {**error.detail(), "requery": error.cursor_rejected}})
        if self.mode == "paused":
            return httpx.Response(200, headers=headers, stream=self.paused)
        if self.mode in {"error", "wrong-error-id"}:
            if self.mode == "wrong-error-id":
                headers["X-Request-ID"] = "another-request"
            return httpx.Response(409, headers=headers, json={"detail": {"code": "owner_rejected", "message": "cursor 已过期"}})
        if self.mode == "provider-read-error":
            return httpx.Response(500, headers=headers, json={"detail": {
                "owner": "search_provider", "code": "provider_read_failed", "provider_id": "session-catalog",
                "category": "catalog", "operation": "name", "message": "原目录 SQLite 无法读取: errno=13", "retryable": True,
            }})
        if self.mode in {"file-query-error", "file-cursor-error", "file-stale-cursor"}:
            reason = {"file-query-error": "invalid_search_pattern", "file-cursor-error": "invalid_cursor", "file-stale-cursor": "stale_cursor"}[self.mode]
            return httpx.Response(400, headers=headers, json={"detail": {
                "owner": "resource_file_operations", "code": "execution_failed", "reason": reason,
                "message": "文件查询被原 owner 拒绝", "requery": self.mode != "file-query-error",
            }})
        if self.mode in {"authentication-error", "permission-error"}:
            return httpx.Response(401 if self.mode == "authentication-error" else 403,
                                  headers=headers, json={"detail": "原访问权限拒绝"})
        if self.mode == "server-error":
            return httpx.Response(500, headers=headers, json={"detail": "原服务错误"})
        if self.mode == "offline":
            raise httpx.ConnectError("目标断开", request=request)
        if self.mode == "wrong-id":
            headers["X-Request-ID"] = "another-request"
        if self.mode == "large":
            return httpx.Response(200, headers=headers, content=b"x" * (8 * 1024 * 1024 + 1))
        page = WorkspaceSearchResultDTO(
            provider_id="session-catalog", workspace_id=payload["workspace_id"] if self.mode != "wrong-owner" else OWNERS[2]["workspace_id"],
            category=payload["category"], operation=payload["operation"], contract_version=1,
            state="limited", limited_reason="result_limit",
            catalog=SessionCatalogSearchResultsDTO(revision="r1", catalog_revision=1,
                cursor="续点🙂" * 2000 if self.mode == "long-cursor" else f"{payload['workspace_id']}-cursor"),
        )
        body = APIResponse(data=page, request_id=request_id).model_dump(mode="json")
        if self.mode == "invalid-page":
            body["data"]["contract_version"] = "broken-version"
        return httpx.Response(200, headers=headers, json=body)

    async def search(self, owners: list[dict] | None = None, **updates: object) -> httpx.Response:
        return await self.client.post("/api/gateway/search", json={
            "scope": {"mode": "selected", "owners": owners or OWNERS[:2]},
            "queries": [{"category": "catalog", "query": "needle"}], **updates,
        })


@pytest.fixture
async def search_http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SearchHTTP]:
    monkeypatch.setattr("app.gateway.auth.get_gateway_local_token", lambda: "test-search-token")
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "registry.json", gateway_id=GATEWAY)
    for index, owner in enumerate(OWNERS):
        registry.upsert(WorkspaceTarget(
            gateway_id=owner["gateway_id"], workspace_id=owner["workspace_id"],
            name=f"Same project {index}", root_path=str(tmp_path / f"unused-{index}"),
            backend_url=f"http://owner-{index}.test", connection_kind="local",
        ), activate=False)
    application = FastAPI()
    application.add_middleware(TraceMiddleware)
    application.include_router(router)
    application.state.registry = registry
    application.state.workspace_navigation_store = WorkspaceNavigationStore(storage_path=tmp_path / "navigation.json")
    application.state.gateway_id = GATEWAY
    # 此装具的授权边界是明确替身；实网验收另走真实 guest 登录。
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://gateway.test",
                                 headers={"X-Local-Token": "test-search-token", "X-Request-ID": "req_search"}) as client:
        fixture = SearchHTTP(client, registry)
        async with httpx.AsyncClient(transport=httpx.MockTransport(fixture.receive)) as upstream:
            application.state.http_client = upstream
            fixture.mirror = GatewaySessionCatalogSearchService(
                registry=registry, http_client=upstream, cache_dir=tmp_path / "mirrors",
            )
            application.state.session_catalog_search_service = fixture.mirror
            try:
                yield fixture
            finally:
                registry.close()


def events(response: httpx.Response) -> list[FederatedSearchEventDTO]:
    assert response.status_code == 200, response.text
    assert response.headers["X-Request-ID"] == "req_search"
    assert response.headers["Content-Type"].startswith("text/event-stream")
    frames = [frame for frame in response.text.split("\n\n") if frame and not frame.startswith(":")]
    result = []
    for frame in frames:
        lines = frame.splitlines()
        event = FederatedSearchEventDTO.model_validate_json(next(line.removeprefix("data: ") for line in lines if line.startswith("data: ")))
        assert f"id: {event.sequence}" in lines and "event: search" in lines
        assert event.request_id == "req_search"
        result.append(event)
    assert result[0].type == "scope" and result[-1].type == "end"
    assert [item.sequence for item in result] == list(range(1, len(result) + 1))
    return result


@pytest.mark.parametrize("on_query", [False, True])
async def test_relevance_without_shared_contract_is_rejected_before_dispatch(search_http: SearchHTTP, on_query: bool) -> None:
    updates = {"queries": [{"category": "catalog", "query": "needle", "order": "relevance"}]} if on_query else {"order": "relevance"}
    response = await search_http.search(**updates)
    assert response.status_code == 422, response.text
    assert response.headers["X-Request-ID"] == "req_search"
    errors = [(item["type"], item["loc"]) for item in response.json()["detail"]]
    assert ("extra_forbidden", ["body", "queries", 0, "order"] if on_query else ["body", "order"]) in errors
    assert search_http.requests == []


async def test_only_explicit_a_b_receive_same_request_and_original_owner_cursor(search_http: SearchHTTP) -> None:
    result = events(await search_http.search())
    assert len(search_http.requests) == 2
    assert {request.url.host for request in search_http.requests} == {"owner-0.test", "owner-1.test"}
    for request in search_http.requests:
        payload = json.loads(request.content)
        assert request.url.path == "/api/v1/search"
        assert request.headers["X-Request-ID"] == "req_search"
        assert request.headers["X-Backyard-Gateway-Id"] == GATEWAY
        assert TARGET_GATEWAY_ID_HEADER not in request.headers
        assert "X-Backyard-Federation-Token" not in request.headers
        assert request.headers["X-Backyard-Workspace-Id"] == payload["workspace_id"]
        assert payload["deadline_at"] is not None and payload["limit"] == 50
    pages = [event for event in result if event.type == "page"]
    assert len(pages) == 2 and all(page.page.catalog.cursor == f"{page.branch.branch.owner.workspace_id}-cursor" for page in pages)
    assert result[-1].summary.state == "incomplete"
    assert all(search_http.registry.route_reference_counts((owner["gateway_id"], owner["workspace_id"])) == (0, 0) for owner in OWNERS)


@pytest.fixture
def remote_search(search_http: SearchHTTP):
    remote_gateway_id = "gateway_" + "c" * 32
    registry = search_http.registry
    connection = RemoteGatewayConnection(
        connection_id="remote-query", name="远端", host="remote.test", port=22, username="unit",
        private_key_path=None, ssh_config_host=None, remote_gateway_port=8014,
        remote_gateway_id=remote_gateway_id, protocol_version=FEDERATION_PROTOCOL_VERSION, source_owner="manual",
    )
    projection = WorkspaceTarget(
        gateway_id=remote_gateway_id, workspace_id=OWNERS[0]["workspace_id"],
        name="相同 UUID 的远端", root_path=None, backend_url="", connection_kind="remote_gateway",
        owner="remote_projection", target_namespace="gateway-remote",
        remote_gateway_connection_ids=(connection.connection_id,),
        remote_service_names=("workspace_api",),
    )
    registry.apply_remote_projection_snapshot(
        connection=connection,
        projections=tuple(replace(projection, workspace_id=item["workspace_id"]) for item in OWNERS),
        runtime=WorkspaceRuntime(service_urls={"workspace_api": "http://remote.test"}),
    )
    credential = FederationCredentialStore(storage_path=get_gateway_root() / "credentials/federation.json").issue(
        connection_id="remote-query", peer_gateway_id=GATEWAY,
    )
    owner = {**OWNERS[0], "gateway_id": remote_gateway_id}
    return connection, projection, credential, owner


async def test_remote_search_keeps_target_owner_separate_from_sender_with_same_workspace_uuid(
    search_http: SearchHTTP, remote_search,
) -> None:
    _, projection, credential, owner = remote_search
    registry = search_http.registry
    remote_gateway_id = owner["gateway_id"]
    result = events(await search_http.search([owner]))
    outgoing, = search_http.requests
    assert outgoing.url.host == "remote.test"
    assert outgoing.headers[TARGET_GATEWAY_ID_HEADER] == remote_gateway_id
    assert outgoing.headers["X-Backyard-Gateway-Id"] == GATEWAY
    assert outgoing.headers["X-Backyard-Workspace-Id"] == json.loads(outgoing.content)["workspace_id"] == owner["workspace_id"]
    assert outgoing.headers["X-Backyard-Federation-Token"] == credential.token
    assert "X-Local-Token" not in outgoing.headers
    assert outgoing.headers["X-Request-ID"] == "req_search"
    page, = [event for event in result if event.type == "page"]
    assert page.branch is not None
    assert page.branch.branch.owner.model_dump() == owner
    assert registry.route_reference_counts(projection.key) == (0, 0)
    assert registry.route_reference_counts((GATEWAY, owner["workspace_id"])) == (0, 0)


async def test_completed_search_page_cannot_cross_registration_replacement(
    search_http: SearchHTTP, remote_search, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection, projection, _, owner = remote_search
    query = SearchTransport.query

    async def replace_after_read(transport, job):
        page = await query(transport, job)
        search_http.registry.remove_remote_gateway(connection.connection_id)
        search_http.registry.apply_remote_projection_snapshot(
            connection=connection, projections=(projection,),
            runtime=WorkspaceRuntime(service_urls={"workspace_api": "http://replacement.test"}),
        )
        return page

    monkeypatch.setattr(SearchTransport, "query", replace_after_read)
    result = events(await search_http.search([owner]))
    assert [request.url.host for request in search_http.requests] == ["remote.test"]
    assert not any(event.type == "page" for event in result)
    terminal, = result[-1].summary.branches
    assert terminal.code == "route_invalidated" and terminal.cursor is None and terminal.returned_results == 0


@pytest.mark.parametrize("outcome", ["ready", "replace", "cancel", "blocked"])
async def test_recovering_remote_branches_leave_room_for_local_and_keep_original_route(
    search_http: SearchHTTP, remote_search, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    connection, projection, _, owner = remote_search
    registry = search_http.registry
    key = connection.connection_id
    monkeypatch.setattr(registry, "connection_owner", object())
    observers = set(registry._directory_observers)

    def publish(status):
        registry.publish_connection_state(key, GatewayConnectionStateDTO(
            generation=registry.connection_generation(key), attempt=1, status=status,
            failure_scope=None if status == "connected" else "gateway", actions=["reconnect"],
        ))

    publish("reconnecting")
    remote = [{**item, "gateway_id": owner["gateway_id"]} for item in OWNERS]
    pending = asyncio.create_task(search_http.search([*remote, OWNERS[0]]))
    try:
        async with asyncio.timeout(3):
            while not search_http.requests:
                await asyncio.sleep(0)
        local, = search_http.requests
        assert local.url.host == "owner-0.test" and not pending.done()
        registry.assert_connection_requests_drained(key)
        assert all(registry.route_reference_counts((item["gateway_id"], item["workspace_id"])) == (0, 0) for item in remote)
        if outcome == "cancel":
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        else:
            if outcome == "replace":
                registry.remove_remote_gateway(key)
                registry.apply_remote_projection_snapshot(
                    connection=connection,
                    projections=tuple(replace(projection, workspace_id=item["workspace_id"]) for item in OWNERS),
                    runtime=WorkspaceRuntime(service_urls={"workspace_api": "http://replacement.test"}),
                )
            publish("blocked" if outcome == "blocked" else "connected")
            result = events(await asyncio.wait_for(pending, 3))
            assert next(item for item in result if item.type == "page").branch.branch.owner.model_dump() == OWNERS[0]
            assert len(result[-1].summary.branches) == 4
            expected = {"ready": "result_limit", "replace": "route_invalidated", "blocked": "target_unavailable"}
            assert [item.code for item in result[-1].summary.branches] == [expected[outcome]] * 3 + ["result_limit"]
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
    assert [request.url.host for request in search_http.requests[1:]] == (["remote.test"] * 3 if outcome == "ready" else [])
    assert registry._directory_observers == observers
    registry.assert_connection_requests_drained(key)


async def test_conflicting_diagnostic_connection_rejects_entire_search_before_dispatch(search_http, remote_search):
    connection, _, _, owner = remote_search
    response = await search_http.client.post("/api/gateway/search/agent", json={
        "scope": {"mode": "origin", "origin": owner},
        "queries": [
            {"category": "catalog", "query": "needle"},
            {"category": "runtime_log", "operation": "content", "query": "needle", "match_mode": "literal", "diagnostic_targets": [
                {"gateway_id": owner["gateway_id"], "gateway_connection_id": "other", "scope": {"source": "gateway"}},
            ]},
        ],
    }, headers={"X-Backyard-Gateway-Connection-Id": connection.connection_id})
    assert response.status_code == 400, response.text
    assert response.json()["detail"]["code"] == "route_scope_mismatch"
    assert not search_http.requests


async def test_unknown_owner_rejected_before_any_dispatch(search_http: SearchHTTP) -> None:
    response = await search_http.search([{**OWNERS[0], "workspace_id": "00000000-0000-4000-8000-000000000099"}])
    assert response.status_code == 404 and not search_http.requests
    assert response.json()["detail"]["code"] == "owner_unavailable"


@pytest.mark.parametrize("mode,code", [("wrong-id", "invalid_response"), ("wrong-owner", "invalid_response"),
                                       ("large", "delivery_limit"), ("error", "owner_rejected"), ("wrong-error-id", "invalid_response")])
async def test_failed_branch_has_no_page_or_advanced_cursor(search_http: SearchHTTP, mode: str, code: str) -> None:
    search_http.mode = mode
    result = events(await search_http.search(OWNERS[:1]))
    assert not any(event.type == "page" for event in result)
    assert result[-1].summary.branches[0].code == code
    assert result[-1].summary.branches[0].cursor is None
    assert search_http.registry.route_reference_counts((GATEWAY, OWNERS[0]["workspace_id"])) == (0, 0)


async def test_provider_read_error_keeps_identity_cause_and_original_continuation(search_http: SearchHTTP) -> None:
    first = events(await search_http.search(OWNERS[:1]))
    scope = first[0].scope
    branch = first[-1].summary
    assert scope is not None and branch is not None
    previous = branch.branches[0]
    search_http.mode = "provider-read-error"
    result = events(await search_http.search(scope={"mode": "resume", "scope": scope.scope.model_dump(mode="json")},
        continuations=[{"branch": previous.branch.model_dump(mode="json"), "cursor": previous.cursor}]))
    summary = result[-1].summary
    assert summary is not None
    failure, = summary.branches
    assert failure.state == "failed" and failure.code == "provider_read_failed"
    assert failure.provider_id == "session-catalog" and failure.message == "原目录 SQLite 无法读取: errno=13"
    assert failure.error_owner == "search_provider" and failure.http_status == 500 and failure.reason is None
    assert failure.cursor == previous.cursor and failure.retryable
    assert failure.returned_results == summary.returned_results == 0
    assert not any(event.type == "page" for event in result)


@pytest.mark.parametrize("mode,reason", [("file-query-error", "invalid_search_pattern"), ("file-cursor-error", "invalid_cursor"),
                                         ("file-stale-cursor", "stale_cursor")])
async def test_original_domain_reason_distinguishes_same_failure_code(search_http: SearchHTTP, mode: str, reason: str) -> None:
    search_http.mode = mode
    result = events(await search_http.search(OWNERS[:1]))
    summary = result[-1].summary
    assert summary is not None
    failure, = summary.branches
    assert failure.code == "execution_failed" and failure.reason == reason
    assert failure.error_owner == "resource_file_operations" and failure.http_status == 400
    assert failure.state == "failed" and failure.returned_results == summary.returned_results == 0
    assert not failure.retryable
    assert bool(failure.requery) is (mode != "file-query-error")
    terminal, = [event.branch for event in result if event.type == "branch"]
    assert terminal == failure


@pytest.mark.parametrize("category,error,status", [
    ("llm_request", LLMRequestLogError("invalid_request_log_cursor", "malformed", "请求日志续点格式无效"), 400),
    ("llm_request", LLMRequestLogError("stale_request_log_cursor", "record_changed", "请求日志正文已变化"), 409),
    ("trace", TraceSearchError("invalid_trace_search_cursor", "malformed", "Trace 续点格式无效"), 400),
    ("trace", TraceSearchError("stale_trace_search_cursor", "file_changed", "Trace 已追加或改写"), 409),
])
async def test_request_and_trace_cursor_failure_can_restart_original_branch(
    search_http: SearchHTTP, category: str, error: LLMRequestLogError | TraceSearchError, status: int,
) -> None:
    resolved = await search_http.client.post("/api/gateway/search/resolve", json={"mode": "selected", "owners": OWNERS[:1]})
    assert resolved.status_code == 200
    scope = resolved.json()["data"]["scope"]
    branch = {"owner": OWNERS[0], "category": category, "operation": "content"}
    search_http.cursor_rejection = error, status
    result = events(await search_http.search(scope={"mode": "resume", "scope": scope},
        queries=[{"category": category, "operation": "content", "query": "needle", "match_mode": "literal", "limit": 1}],
        continuations=[{"branch": branch, "cursor": "original-log-position"}]))
    summary = result[-1].summary
    assert summary is not None
    failure, = summary.branches
    assert failure.state == "failed" and failure.requery and not failure.retryable
    assert failure.branch.model_dump(mode="json", exclude_none=True) == branch
    assert (failure.error_owner, failure.code, failure.reason, failure.message) == (
        error.detail()["owner"], error.code, error.reason, str(error))
    assert failure.http_status == status and failure.provider_id is None
    assert failure.cursor == "original-log-position" and failure.returned_results == summary.returned_results == 0
    assert not any(event.type == "page" for event in result)
    terminal, = [event.branch for event in result if event.type == "branch"]
    assert terminal == failure
    sent, = search_http.requests
    assert json.loads(sent.content)["cursor"] == "original-log-position"
    assert sent.headers["X-Request-ID"] == "req_search"


@pytest.mark.parametrize("mode,status", [("authentication-error", 401), ("permission-error", 403), ("server-error", 500)])
async def test_plain_http_rejection_keeps_actual_status_without_invented_owner(search_http: SearchHTTP, mode: str, status: int) -> None:
    search_http.mode = mode
    summary = events(await search_http.search(OWNERS[:1]))[-1].summary
    assert summary is not None
    failure, = summary.branches
    assert failure.code == "owner_http_error" and failure.http_status == status
    assert failure.error_owner is None and failure.reason is None
    assert not failure.retryable and not failure.requery


@pytest.mark.parametrize("error_type,code", [
    (httpx.ConnectTimeout, "deadline"), (httpx.ReadTimeout, "deadline"),
    (httpx.WriteTimeout, "deadline"), (httpx.PoolTimeout, "deadline"),
    (httpx.ConnectError, "target_unavailable"), (httpx.ReadError, "target_unavailable"),
    (httpx.WriteError, "target_unavailable"), (httpx.CloseError, "target_unavailable"),
    (httpx.RemoteProtocolError, "target_unavailable"), (httpx.LocalProtocolError, "target_unavailable"),
    (httpx.ProxyError, "target_unavailable"), (httpx.UnsupportedProtocol, "target_unavailable"),
    (httpx.DecodingError, "target_unavailable"), (httpx.TooManyRedirects, "target_unavailable"),
])
async def test_network_failure_preserves_transport_reason_and_original_cursor(
    search_http: SearchHTTP, error_type: type[httpx.RequestError], code: str,
) -> None:
    original = events(await search_http.search(OWNERS[:1]))
    scope, summary = original[0].scope, original[-1].summary
    assert scope is not None and summary is not None
    previous, = summary.branches
    search_http.network_error = error_type
    result = events(await search_http.search(scope={"mode": "resume", "scope": scope.scope.model_dump(mode="json")},
        continuations=[{"branch": previous.branch.model_dump(mode="json"), "cursor": previous.cursor}]))
    summary = result[-1].summary
    assert summary is not None
    failure, = summary.branches
    assert failure.code == code and failure.state == "failed" and failure.retryable
    assert failure.error_owner == "search_transport" and failure.reason == error_type.__name__
    assert failure.http_status is None and failure.provider_id is None
    assert failure.message is not None and "原网络故障详情" in failure.message
    assert failure.cursor == previous.cursor and failure.returned_results == summary.returned_results == 0
    assert [event.branch for event in result if event.type == "branch"] == [failure]
    assert not any(event.type == "page" for event in result)
    assert search_http.registry.route_reference_counts((GATEWAY, OWNERS[0]["workspace_id"])) == (0, 0)
    search_http.network_error = None
    retried = events(await search_http.search(scope={"mode": "resume", "scope": scope.scope.model_dump(mode="json")},
        continuations=[{"branch": previous.branch.model_dump(mode="json"), "cursor": failure.cursor}]))
    page, = [event.page for event in retried if event.type == "page"]
    assert page is not None and page.provider_id == "session-catalog"
    assert json.loads(search_http.requests[-1].content)["cursor"] == previous.cursor


async def test_route_invalidation_closes_body_before_releasing_reference(search_http: SearchHTTP) -> None:
    search_http.mode = "paused"
    response = asyncio.create_task(search_http.search(OWNERS[:1]))
    await search_http.paused.entered.wait()
    assert search_http.registry.route_reference_counts((GATEWAY, OWNERS[0]["workspace_id"])) == (1, 0)
    search_http.registry.invalidate_route((GATEWAY, OWNERS[0]["workspace_id"]))
    result = events(await response)
    assert search_http.paused.closed.is_set()
    assert search_http.registry.route_reference_counts((GATEWAY, OWNERS[0]["workspace_id"])) == (0, 0)
    assert result[-1].summary.branches[0].code == "route_invalidated"
    assert not any(event.type == "page" for event in result)


async def test_cancellation_closes_body_and_releases_without_late_response(search_http: SearchHTTP) -> None:
    search_http.mode = "paused"
    response = asyncio.create_task(search_http.search(OWNERS[:1]))
    await search_http.paused.entered.wait()
    response.cancel()
    with pytest.raises(asyncio.CancelledError):
        await response
    assert search_http.paused.closed.is_set()
    assert search_http.registry.route_reference_counts((GATEWAY, OWNERS[0]["workspace_id"])) == (0, 0)


async def test_zero_quota_and_missing_auth_do_not_read_owner(search_http: SearchHTTP) -> None:
    result = events(await search_http.search(max_results=0))
    assert not search_http.requests
    assert all(branch.code == "output_limit" for branch in result[-1].summary.branches)
    search_http.client.headers.pop("X-Local-Token")
    assert (await search_http.search()).status_code == 401
    assert not search_http.requests


async def test_output_budget_includes_repeated_cursors_and_retry_keeps_original_position(
    search_http: SearchHTTP, monkeypatch: pytest.MonkeyPatch,
) -> None:
    search_http.mode = "long-cursor"
    continuations = [{"branch": {"owner": owner, "category": "catalog"}, "cursor": "previous-position"} for owner in OWNERS[:2]]
    resolved = await search_http.client.post("/api/gateway/search/resolve", json={"mode": "selected", "owners": OWNERS[:2]})
    assert resolved.status_code == 200
    scope = {"mode": "resume", "scope": resolved.json()["data"]["scope"]}
    with monkeypatch.context() as limits:
        limits.setattr("app.gateway.search.output.MAX_SEARCH_OUTPUT_BYTES", 45000)
        response = await search_http.search(scope=scope, continuations=continuations)
    limited = events(response)
    assert len(response.content) <= 45000
    assert not any(event.type == "page" for event in limited)
    summary = limited[-1].summary
    assert summary is not None
    assert all(branch.state == "limited" and branch.code == "output_bytes" and branch.cursor == "previous-position"
               for branch in summary.branches)
    retried = events(await search_http.search(scope=scope, continuations=continuations))
    assert len([event for event in retried if event.type == "page"]) == 2
    assert all(json.loads(request.content)["cursor"] == "previous-position" for request in search_http.requests)
    retry_summary = retried[-1].summary
    assert retry_summary is not None
    assert all(branch.cursor == "续点🙂" * 2000 for branch in retry_summary.branches)


async def test_control_budget_rejected_before_http_dispatch(search_http: SearchHTTP, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.gateway.search.output.MAX_SEARCH_OUTPUT_BYTES", 1024)
    response = await search_http.search()
    assert response.status_code == 413 and not search_http.requests
    assert response.json()["detail"]["code"] == "output_bytes"
    assert response.headers["X-Request-ID"] == "req_search"


@pytest.fixture
def mirrored_owner(search_http: SearchHTTP) -> _CatalogSnapshot:
    assert search_http.mirror is not None
    owner = workspace_owner(search_http.registry.resolve((GATEWAY, OWNERS[0]["workspace_id"])))
    nodes = [SessionCatalogNodeDTO(node_id=f"folder-{index}", kind="folder", name=f"needle {index}", node_revision=1)
             for index in range(3)]
    snapshot = _CatalogSnapshot(owner=owner, catalog_view_revision="mirror-v1", catalog_revision=7,
                                updated_at=datetime.now(UTC), nodes_by_id={node.node_id: node for node in nodes})
    search_http.mirror._snapshots[owner] = snapshot
    return snapshot


async def test_mirror_is_opt_in_and_online_always_uses_owner(search_http: SearchHTTP, mirrored_owner: _CatalogSnapshot) -> None:
    search_http.mode = "offline"
    failed = events(await search_http.search(OWNERS[:1]))
    assert failed[-1].summary.branches[0].code == "target_unavailable"
    assert failed[-1].summary.branches[0].http_status is None
    assert not any(event.type == "page" for event in failed)
    query = {"category": "catalog", "query": "needle", "limit": 1, "allow_catalog_mirror": True}
    offline = events(await search_http.search(OWNERS[:1], queries=[query]))
    page, = [event for event in offline if event.type == "page"]
    assert page.source.kind == "gateway_catalog_mirror" and page.source.stale
    assert page.source.updated_at == mirrored_owner.updated_at and "目标断开" in page.source.unavailable_reason
    notice, = page.branch.diagnostics
    assert (notice.severity, notice.code, notice.owner) == ("warning", "stale_catalog_mirror", "gateway_catalog_mirror")
    assert "目标断开" in notice.message and mirrored_owner.updated_at.isoformat() in notice.message
    assert page.page.catalog.catalog_revision == 7
    cursor = page.page.catalog.cursor
    resumed = events(await search_http.search(scope={"mode": "resume", "scope": offline[0].scope.scope.model_dump(mode="json")},
        queries=[query], continuations=[{"branch": page.branch.branch.model_dump(mode="json"), "cursor": cursor}]))
    next_page, = [event for event in resumed if event.type == "page"]
    assert next_page.page.catalog.items[0].node.node_id == "folder-1"
    search_http.mode = "normal"
    online = events(await search_http.search(OWNERS[:1], queries=[query]))
    live, = [event for event in online if event.type == "page"]
    assert live.source.kind == "owner" and not live.source.stale
    assert live.page.catalog.revision == "r1"


@pytest.mark.parametrize("stale", [False, True])
async def test_mirror_cursor_rejection_keeps_original_owner_without_http_status(
    search_http: SearchHTTP, mirrored_owner: _CatalogSnapshot, stale: bool,
) -> None:
    search_http.mode = "offline"
    query = {"category": "catalog", "query": "needle", "limit": 1, "allow_catalog_mirror": True}
    first = events(await search_http.search(OWNERS[:1], queries=[query]))
    page, = [event for event in first if event.type == "page"]
    assert first[0].scope is not None and page.branch is not None
    assert search_http.mirror is not None
    search_http.mirror._snapshots[mirrored_owner.owner] = replace(mirrored_owner, catalog_view_revision="mirror-v2") if stale else mirrored_owner
    cursor = page.branch.cursor if stale else "%%%"
    rejected = events(await search_http.search(scope={"mode": "resume", "scope": first[0].scope.scope.model_dump(mode="json")},
        queries=[query], continuations=[{"branch": page.branch.branch.model_dump(mode="json"), "cursor": cursor}]))
    assert rejected[-1].summary is not None
    failure, = rejected[-1].summary.branches
    assert failure.state == "failed" and failure.code == ("stale_catalog_cursor" if stale else "invalid_catalog_cursor")
    assert failure.error_owner == "session_catalog" and failure.reason == ("revision" if stale else "format")
    assert failure.http_status is None and failure.requery and not failure.retryable
    assert failure.cursor == cursor and failure.returned_results == 0
    assert not any(event.type == "page" for event in rejected)


async def test_mirror_never_masks_owner_rejection_or_root_reuse(search_http: SearchHTTP, mirrored_owner: _CatalogSnapshot) -> None:
    query = {"category": "catalog", "query": "needle", "allow_catalog_mirror": True}
    search_http.mode = "error"
    rejected = events(await search_http.search(OWNERS[:1], queries=[query]))
    assert rejected[-1].summary.branches[0].code == "owner_rejected"
    assert not any(event.type == "page" for event in rejected)
    search_http.mode = "offline"
    old = search_http.registry.resolve((GATEWAY, OWNERS[0]["workspace_id"]))
    search_http.registry.remove(old.key)
    replacement = search_http.registry.upsert(replace(
        old, workspace_id="00000000-0000-4000-8000-000000000099", target_generation="", runtime_lease_id=None,
    ))
    assert replacement.root_path == old.root_path and replacement.key != old.key
    response = await search_http.search(OWNERS[:1], queries=[query])
    assert response.status_code == 404 and response.json()["detail"]["code"] == "owner_unavailable"
    replacement_result = events(await search_http.search([
        {"gateway_id": replacement.gateway_id, "workspace_id": replacement.workspace_id},
    ], queries=[query]))
    assert replacement_result[-1].summary is not None
    failure, = replacement_result[-1].summary.branches
    assert failure.branch.owner.workspace_id == replacement.workspace_id and failure.code == "target_unavailable"
    assert not any(event.type == "page" for event in replacement_result)
    assert search_http.mirror is not None and search_http.mirror._snapshots == {mirrored_owner.owner: mirrored_owner}


@pytest.mark.parametrize("sink_failed", [False, True])
async def test_invalid_provider_page_preserves_diagnostic_and_branch_failure(
    search_http: SearchHTTP, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, sink_failed: bool,
) -> None:
    search_http.mode = "invalid-page"
    diagnostics = []

    def reject_log(message, *args, **_kwargs):
        diagnostics.append(message % args)
        raise OSError("diagnostic unavailable")

    if sink_failed:
        monkeypatch.setattr("app.gateway.search.transport.logger.error", reject_log)
    result = events(await search_http.search())
    assert result[-1].summary is not None
    assert all(branch.code == "invalid_response" and branch.state == "failed" and branch.cursor is None
               for branch in result[-1].summary.branches)
    if sink_failed:
        assert all("diagnostic_sink_error=OSError" in branch.message for branch in result[-1].summary.branches)
    else:
        diagnostics = [record.getMessage() for record in caplog.records if record.name == "app.gateway.search.transport"]
    assert len(diagnostics) == 2
    assert all("ValidationError: ['data', 'contract_version']" in entry and "int_parsing" in entry
               and "broken-version" not in entry for entry in diagnostics)
    assert all(search_http.registry.route_reference_counts((owner["gateway_id"], owner["workspace_id"])) == (0, 0) for owner in OWNERS)
