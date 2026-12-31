"""模型导航的固定 Gateway 传输、结果归属和失败不回落本机。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)

from app.core.failures import public_failure_message
from app.core.resource_uri import resource_display_uri
from app.protocol.federation import (
    FEDERATION_MALFORMED_FRAME,
    FEDERATION_TARGET_NOT_RESOLVABLE,
    FederationError,
)
from app.schemas.internal_v2.resource_navigation import (
    ResourceNavigationReadRule,
    ResourceNavigationRequest,
)
from app.services.infrastructure.gateway_client_common import (
    GatewayRequests,
    GatewayTransportConnection,
)
from app.services.infrastructure.resource_platform import navigation_contract
from app.services.infrastructure.resource_platform.navigation_contract import (
    NAVIGATION_DEADLINE_HEADER,
    ResourceFileOperationError,
)
from app.services.infrastructure.resource_platform.sources import (
    gateway_resource_navigation,
    resource_navigation,
)
from app.services.infrastructure.resource_platform.sources.gateway_resource_navigation import (
    GatewayResourceNavigation,
    navigation_http_error,
)
from app.services.infrastructure.resource_platform.sources.resource_navigation import (
    ResourceNavigation,
)
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    ResourceUriResolveError,
)
from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths

SOURCE_GATEWAY = "gateway_" + "a" * 32
TARGET_GATEWAY = "gateway_" + "b" * 32
SOURCE_WORKSPACE = "00000000-0000-4000-8000-000000000001"
TARGET_WORKSPACE = "00000000-0000-4000-8000-000000000002"


@pytest.fixture
async def routed_case(tmp_path: Path):
    token = set_current_request_id("req-routed-file")
    received = []
    reply = {"status": 200, "change": None}

    def respond(request: httpx.Request):
        received.append(request)
        if reply.get("stream") is not None:
            return httpx.Response(200, stream=reply["stream"])
        body = json.loads(request.content)
        address = body["uri"]
        node = {"uri": address, "resource_shape": "file", "operations": ["describe", "read", "search"]}
        data = {"node": node, "content": "TARGET BODY", "entries": [node], "matches": [
            {"uri": address, "line": 1, "column": 1, "text": "TARGET BODY", "snippet_start_column": 1}]}
        envelope = {"code": 0, "request_id": "req-routed-file", "data": data}
        if reply["status"] != 200:
            envelope = {"request_id": "req-routed-file", "detail": reply["change"]}
        elif reply["change"] is not None:
            reply["change"](envelope)
        return httpx.Response(reply["status"], json=envelope, headers={"X-Request-ID": "req-routed-file"})

    transport = httpx.MockTransport(respond)
    requests = GatewayRequests(GatewayTransportConnection(gateway_url="http://source-gateway.test"),
                               httpx.AsyncClient(transport=transport), lambda: "source-local-token")
    requests.bind_workspace_loop()
    client = GatewayResourceNavigation(workspace_id=SOURCE_WORKSPACE, requests=requests)
    (tmp_path / "file.txt").write_text("SOURCE DECOY")
    owner = ResourceNavigation(workspace_root=tmp_path, workspace_id=SOURCE_WORKSPACE,
        file_paths=WorkspaceFilePaths(workspace=tmp_path, workspace_id=SOURCE_WORKSPACE, bindings=None),
        gateway_navigation=client)
    uri = resource_display_uri(scope="workspace", scope_id=TARGET_WORKSPACE, kind="files",
        tail_segments=("root", "file.txt"), gateway_authority=TARGET_GATEWAY)
    try:
        yield owner, uri, received, reply, tmp_path
    finally:
        await requests.client.aclose()
        reset_current_request_id(token)


async def test_terminal_navigation_checks_read_policy_then_routes_only_to_exact_owner(routed_case):
    owner, _, received, reply, _ = routed_case
    uri = resource_display_uri(
        scope="workspace", scope_id=TARGET_WORKSPACE, kind="terminal",
        tail_segments=("term_" + "9" * 32,), gateway_authority=TARGET_GATEWAY,
    )
    request = ResourceNavigationRequest(uri=uri, operation="read")
    deny = ResourceNavigationReadRule(mode="deny", paths=(uri,))
    with pytest.raises(ResourceUriResolveError, match="拒绝"):
        await owner.navigate(request.model_copy(update={"read_rules": (deny,)}), local_gateway_id=SOURCE_GATEWAY)
    assert not received

    def snapshot(envelope):
        envelope["data"] = {
            "node": {"uri": uri, "resource_shape": "file", "operations": ["describe", "read"]},
            "content": "target terminal output",
        }

    reply["change"] = snapshot
    result = await owner.navigate(request, local_gateway_id=SOURCE_GATEWAY)
    assert result.node.uri == uri and result.content == "target terminal output"
    outgoing, = received
    assert json.loads(outgoing.content)["uri"] == uri


@pytest.mark.parametrize("synchronous", [False, True])
async def test_remote_uri_uses_configured_gateway_and_keeps_target(routed_case, navigation_clock, synchronous):
    owner, uri, received, _, workspace = routed_case
    request = ResourceNavigationRequest(uri=uri, operation="read", timeout_ms=1234)
    result = await asyncio.to_thread(owner.navigate_sync, request, local_gateway_id=SOURCE_GATEWAY) if synchronous else await owner.navigate(request, local_gateway_id=SOURCE_GATEWAY)
    assert result.node.uri == result.matches[0].uri == uri and result.content == "TARGET BODY"
    outgoing, = received
    assert str(outgoing.url) == f"http://source-gateway.test/api/gateway/resource-navigation/workspaces/{SOURCE_WORKSPACE}"
    assert outgoing.headers["X-Local-Token"] == "source-local-token"
    assert outgoing.headers["X-Request-ID"] == "req-routed-file"
    assert json.loads(outgoing.content)["uri"] == uri
    assert 0 < outgoing.extensions["timeout"]["read"] <= 1.234001
    assert float(outgoing.headers[NAVIGATION_DEADLINE_HEADER]) == 1001.234
    assert str(workspace) not in outgoing.content.decode() and (workspace / "file.txt").read_text() == "SOURCE DECOY"


async def test_remote_read_checks_source_then_forwards_ordered_file_rules(routed_case):
    owner, uri, received, _, _ = routed_case
    deny = ResourceNavigationReadRule(mode="deny", paths=("/**",))
    allow = ResourceNavigationReadRule(mode="allow", paths=("/file.txt",))
    request = ResourceNavigationRequest(uri=uri, operation="read", read_rules=(deny, allow))
    with pytest.raises(ResourceUriResolveError, match="拒绝"):
        await owner.navigate(request, local_gateway_id=SOURCE_GATEWAY)
    assert not received
    await owner.navigate(request.model_copy(update={"read_rules": (allow, deny)}), local_gateway_id=SOURCE_GATEWAY)
    assert json.loads(received.pop().content)["read_rules"] == [rule.model_dump(mode="json") for rule in (allow, deny)]
    skill = resource_display_uri(scope="workspace", scope_id=TARGET_WORKSPACE, kind="skills",
                                 tail_segments=("demo", "SKILL.md"), gateway_authority=TARGET_GATEWAY)
    await owner.navigate(request.model_copy(update={"uri": skill}), local_gateway_id=SOURCE_GATEWAY)
    assert not json.loads(received.pop().content)["read_rules"]


@pytest.fixture
def navigation_clock(monkeypatch):
    clock = [50.0]
    value = SimpleNamespace(monotonic=lambda: clock[0], time=lambda: 1000 + clock[0] - 50)
    monkeypatch.setattr(navigation_contract, "time", value)
    monkeypatch.setattr(resource_navigation, "time", value)
    monkeypatch.setattr(gateway_resource_navigation, "time", value)
    monkeypatch.setattr("app.services.infrastructure.gateway_client_common.time", value)
    return clock


@pytest.mark.parametrize("synchronous", [False, True])
async def test_routing_consumes_budget_without_changing_query(routed_case, navigation_clock, monkeypatch, synchronous):
    owner, uri, received, _, _ = routed_case
    route = owner._target

    def slow_route(*args):
        navigation_clock[0] += 0.5
        return route(*args)

    monkeypatch.setattr(owner, "_target", slow_route)
    request = ResourceNavigationRequest(uri=uri, operation="read", timeout_ms=1234)
    if synchronous:
        await asyncio.to_thread(owner.navigate_sync, request, local_gateway_id=SOURCE_GATEWAY)
    else:
        await owner.navigate(request, local_gateway_id=SOURCE_GATEWAY)
    outgoing, = received
    assert json.loads(outgoing.content)["timeout_ms"] == 1234
    assert 0 < outgoing.extensions["timeout"]["read"] <= 0.734001
    assert float(outgoing.headers[NAVIGATION_DEADLINE_HEADER]) == 1001.234


@pytest.fixture
def trickling_navigation(routed_case):
    class Stream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            while True:
                await asyncio.sleep(0.01)
                yield b" "

        async def aclose(self):
            self.closed = True

    stream = Stream()
    routed_case[3]["stream"] = stream
    return stream


@pytest.mark.parametrize("synchronous", [False, True])
async def test_trickling_body_cannot_restart_network_timeout(routed_case, trickling_navigation, synchronous):
    owner, uri, _, _, workspace = routed_case
    request = ResourceNavigationRequest(uri=uri, operation="read", timeout_ms=80)
    started = time.monotonic()
    with pytest.raises(ResourceFileOperationError) as failure:
        if synchronous:
            await asyncio.to_thread(owner.navigate_sync, request, local_gateway_id=SOURCE_GATEWAY)
        else:
            await owner.navigate(request, local_gateway_id=SOURCE_GATEWAY)
    assert failure.value.reason == "deadline"
    assert time.monotonic() - started < 0.8
    assert trickling_navigation.closed
    assert (workspace / "file.txt").read_text() == "SOURCE DECOY"


@pytest.mark.parametrize("synchronous", [False, True])
async def test_other_workspace_without_authority_is_frozen_to_calling_gateway(routed_case, synchronous):
    owner, uri, received, _, _ = routed_case
    local_uri = uri.replace(TARGET_GATEWAY + "/", "")
    request = ResourceNavigationRequest(uri=local_uri, operation="read")
    result = await asyncio.to_thread(owner.navigate_sync, request, local_gateway_id=SOURCE_GATEWAY) if synchronous else await owner.navigate(request, local_gateway_id=SOURCE_GATEWAY)
    assert result.node.uri == uri.replace(TARGET_GATEWAY, SOURCE_GATEWAY)
    assert json.loads(received[0].content)["uri"] == result.node.uri


@pytest.mark.parametrize("synchronous", [False, True])
@pytest.mark.parametrize("failure", ["identity", "root", "match", "owner", "denied"])
async def test_remote_failures_never_read_local_same_name(routed_case, synchronous, failure):
    owner, uri, received, reply, workspace = routed_case
    if failure == "identity":
        reply["change"] = lambda envelope: envelope.update(request_id="wrong-request")
    elif failure == "root":
        reply["change"] = lambda envelope: envelope["data"]["node"].update(uri=uri.replace(TARGET_WORKSPACE, SOURCE_WORKSPACE))
    elif failure == "match":
        reply["change"] = lambda envelope: envelope["data"]["matches"][0].update(uri=uri + "/outside")
    elif failure == "owner":
        reply.update(status=409, change={"code": "federation-target-owner-rejected", "message": "拒绝",
            "detail": {"owner": "resource_file_operations", "code": "invalid_encoding", "reason": "utf8", "message": "目标编码错误"}})
    else:
        reply.update(status=409, change={"code": FEDERATION_TARGET_NOT_RESOLVABLE, "message": "目标未共享", "detail": {}})
    request = ResourceNavigationRequest(uri=uri, operation="read")
    expected = ResourceFileOperationError if failure == "owner" else FederationError
    with pytest.raises(expected) as error:
        if synchronous:
            await asyncio.to_thread(owner.navigate_sync, request, local_gateway_id=SOURCE_GATEWAY)
        else:
            await owner.navigate(request, local_gateway_id=SOURCE_GATEWAY)
    if failure == "owner":
        assert error.value.code == "invalid_encoding" and error.value.reason == "utf8"
    elif failure == "denied":
        assert error.value.code == FEDERATION_TARGET_NOT_RESOLVABLE
    assert len(received) == 1 and (workspace / "file.txt").read_text() == "SOURCE DECOY"


@pytest.mark.parametrize("synchronous", [False, True])
@pytest.mark.parametrize("field", ["node", "entries", "matches"])
@pytest.mark.parametrize("path", ["/private/target-secret", r"C:\private\target-secret", r"\\host\private\target-secret"])
async def test_remote_path_reference_is_rejected_before_tool_projection(routed_case, synchronous, field, path):
    owner, uri, received, reply, workspace = routed_case

    def invalid_reference(envelope):
        data = envelope["data"]
        (data[field] if field == "node" else data[field][0])["uri"] = path

    reply["change"] = invalid_reference
    request = ResourceNavigationRequest(uri=uri, operation="read")
    with pytest.raises(FederationError) as failure:
        if synchronous:
            await asyncio.to_thread(owner.navigate_sync, request, local_gateway_id=SOURCE_GATEWAY)
        else:
            await owner.navigate(request, local_gateway_id=SOURCE_GATEWAY)
    assert failure.value.code == FEDERATION_MALFORMED_FRAME
    assert path not in str(failure.value)
    assert len(received) == 1
    assert (workspace / "file.txt").read_text() == "SOURCE DECOY"


async def test_remote_file_body_and_match_text_keep_native_paths(routed_case):
    owner, uri, _, reply, _ = routed_case
    text = "/private/example\nC:\\private\\example\n\\\\host\\share\\example"

    def native_body(envelope):
        envelope["data"]["content"] = text
        envelope["data"]["matches"][0]["text"] = text

    reply["change"] = native_body
    result = await owner.navigate(ResourceNavigationRequest(uri=uri, operation="read"), local_gateway_id=SOURCE_GATEWAY)
    assert result.content == result.matches[0].text == text
    assert result.node.uri == result.entries[0].uri == result.matches[0].uri == uri


@pytest.mark.parametrize("synchronous", [False, True])
@pytest.mark.parametrize("status", [302, 404, 500])
async def test_unrecognized_http_failure_keeps_status_and_diagnostics_without_publishing_body(
    routed_case, synchronous: bool, status: int, caplog: pytest.LogCaptureFixture,
) -> None:
    owner, uri, received, reply, workspace = routed_case
    detail = {"message": "/private/navigation-http-sentinel"}
    reply.update(status=status, change=detail)
    request = ResourceNavigationRequest(uri=uri, operation="read")
    with pytest.raises(httpx.HTTPStatusError) as caught:
        if synchronous:
            await asyncio.to_thread(owner.navigate_sync, request, local_gateway_id=SOURCE_GATEWAY)
        else:
            await owner.navigate(request, local_gateway_id=SOURCE_GATEWAY)
    error = caught.value
    assert error.response.status_code == status and error.response.json()["detail"] == detail
    assert public_failure_message(error) == str(error)
    assert uri in str(error) and f"status={status}" in str(error)
    assert "navigation-http-sentinel" not in str(error)
    assert "source-gateway.test" in str(error)
    assert isinstance(error.__cause__, httpx.HTTPStatusError) and error.__cause__.response is error.response
    assert "navigation-http-sentinel" in caplog.text
    assert len(received) == 1 and (workspace / "file.txt").read_text() == "SOURCE DECOY"


def test_http_failure_adaptation_preserves_original_exception_and_is_not_logged_twice(
    caplog: pytest.LogCaptureFixture,
) -> None:
    response = httpx.Response(500, request=httpx.Request("POST", "http://gateway.test/navigation"),
                              json={"detail": "/private/navigation-http-sentinel"})
    original = httpx.HTTPStatusError("目标诊断", request=response.request, response=response)
    original.add_note("原始附注")
    uri = f"backyard://workspace/{SOURCE_WORKSPACE}/resources/files/root"
    failure = navigation_http_error(original, uri=uri, request_id="req-projection")
    assert failure.__cause__ is original and failure.response is response and failure.request is original.request
    assert original.__notes__[0] == "原始附注" and "navigation-http-sentinel" in original.__notes__[1]
    assert navigation_http_error(failure, uri=uri, request_id="req-projection") is failure
    record, = caplog.records
    assert type(original).__name__ in record.getMessage() and str(original) in record.getMessage()


async def test_sync_navigation_cannot_block_workspace_loop(routed_case):
    owner, uri, received, _, _ = routed_case
    with pytest.raises(RuntimeError, match="异步 Gateway"):
        owner.navigate_sync(ResourceNavigationRequest(uri=uri, operation="read"), local_gateway_id=SOURCE_GATEWAY)
    assert not received


@pytest.mark.parametrize("synchronous", [False, True])
async def test_navigation_closes_oversized_stream_before_another_chunk(routed_case, synchronous):
    owner, uri, received, reply, _ = routed_case

    class Oversized(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield b"x" * 1024
            yield b"x"
            pytest.fail("超出响应上限后仍在读取")

        async def aclose(self):
            self.closed = True

    reply["stream"] = Oversized()
    request = ResourceNavigationRequest(uri=uri, operation="read", max_response_bytes=1024)
    with pytest.raises(ResourceFileOperationError) as failure:
        if synchronous:
            await asyncio.to_thread(owner.navigate_sync, request, local_gateway_id=SOURCE_GATEWAY)
        else:
            await owner.navigate(request, local_gateway_id=SOURCE_GATEWAY)
    assert failure.value.reason == "response_byte_limit"
    assert reply["stream"].closed and len(received) == 1
