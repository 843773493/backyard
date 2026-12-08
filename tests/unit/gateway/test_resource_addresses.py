"""真实 HTTP 适配只投影唯一 URI grammar，不访问资源或创建能力。"""

from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.gateway_credentials import get_gateway_local_token
from app.core.identifier import create_prefixed_id
from app.core.resource_uri import (
    change_resource_uri,
    parse_change_resource_uri,
    resource_display_uri,
    thread_resource_uri,
)
from app.core.trace_middleware import TraceMiddleware
from app.gateway.routes.resource_addresses import router

GATEWAY = "gateway_" + "a" * 32
REMOTE = "gateway_" + "b" * 32
WORKSPACE = "ws-test"
SESSION = create_prefixed_id("ses")
THREAD = create_prefixed_id("thr")


@pytest.fixture
def address_client() -> Iterator[TestClient]:
    app = FastAPI()
    app.state.gateway_id = GATEWAY
    app.add_middleware(TraceMiddleware)
    # 故意不装配 registry 或文件 owner：解析不能访问工作区状态。
    app.include_router(router)
    with TestClient(app, headers={"X-Local-Token": get_gateway_local_token()}) as client:
        yield client


@pytest.mark.parametrize("authority", [None, GATEWAY, REMOTE])
@pytest.mark.parametrize("child", [False, True])
def test_session_and_child_keep_explicit_owner_without_reading_resources(
    address_client: TestClient, authority: str | None, child: bool,
) -> None:
    uri = thread_resource_uri(WORKSPACE, SESSION, THREAD, gateway_authority=authority) if child else resource_display_uri(
        scope="workspace", scope_id=WORKSPACE, kind="session", tail_segments=(SESSION,), gateway_authority=authority,
    )
    response = address_client.post("/api/gateway/resource-addresses/parse", json={"uri": uri, "local_gateway_id": GATEWAY},
                                   headers={"X-Request-ID": "address-owner"})
    assert response.status_code == 200
    assert response.json()["request_id"] == response.headers["X-Request-ID"] == "address-owner"
    data = response.json()["data"]
    assert data["gateway_id"] == (authority or GATEWAY)
    assert (data["scope"], data["scope_id"], data["kind"]) == ("workspace", WORKSPACE, "session")
    assert data["session_id"] == SESSION
    assert data["thread_id"] == (THREAD if child else None)
    assert data["file_root_uri"] is None
    expected = uri.replace(f"boxteam://{GATEWAY}/", "boxteam://")
    assert data["uri"] == expected
    assert data["reference_uri"] == resource_display_uri(
        scope="workspace", scope_id=WORKSPACE, kind="session",
        tail_segments=(SESSION, "threads", THREAD) if child else (SESSION,),
        gateway_authority=authority or GATEWAY,
    )


@pytest.mark.parametrize("gateway_id", [GATEWAY, REMOTE])
def test_thread_identity_creates_reference_without_registry_or_history(
    address_client: TestClient, gateway_id: str,
) -> None:
    workspace_id = "019a0000-0000-7000-8000-000000000001"
    response = address_client.post("/api/gateway/resource-addresses/thread", json={
        "local_gateway_id": GATEWAY, "resource_gateway_id": gateway_id,
        "workspace_id": workspace_id, "session_id": SESSION, "thread_id": THREAD,
    }, headers={"X-Request-ID": "copy-exact-thread"})
    assert response.status_code == 200
    assert response.json()["request_id"] == response.headers["X-Request-ID"] == "copy-exact-thread"
    data = response.json()["data"]
    assert data == {
        "uri": thread_resource_uri(workspace_id, SESSION, THREAD,
                                   gateway_authority=gateway_id if gateway_id != GATEWAY else None),
        "reference_uri": thread_resource_uri(workspace_id, SESSION, THREAD, gateway_authority=gateway_id),
        "gateway_id": gateway_id, "scope": "workspace", "scope_id": workspace_id,
        "kind": "session", "file_root_uri": None, "session_id": SESSION, "thread_id": THREAD,
        "changeset_id": None, "change_file_uri": None, "item_id": None,
    }


@pytest.mark.parametrize("field,value", [
    ("workspace_id", "../workspace"), ("session_id", "missing-session"),
    ("thread_id", "missing-thread"), ("resource_gateway_id", "gateway-invalid"),
    ("uri", "boxteam://unregistered"),
])
def test_thread_identity_rejects_invalid_or_extra_fields(
    address_client: TestClient, field: str, value: str,
) -> None:
    body = {"local_gateway_id": GATEWAY, "resource_gateway_id": REMOTE,
            "workspace_id": "019a0000-0000-7000-8000-000000000001",
            "session_id": SESSION, "thread_id": THREAD, field: value}
    assert address_client.post("/api/gateway/resource-addresses/thread", json=body).status_code == 422


def test_thread_reference_keeps_source_gateway_guard_and_auth(address_client: TestClient) -> None:
    body = {"local_gateway_id": REMOTE, "resource_gateway_id": GATEWAY,
            "workspace_id": "019a0000-0000-7000-8000-000000000001",
            "session_id": SESSION, "thread_id": THREAD}
    assert address_client.post("/api/gateway/resource-addresses/thread", json=body).status_code == 409
    body["local_gateway_id"] = GATEWAY
    assert address_client.post("/api/gateway/resource-addresses/thread", json=body,
                               headers={"X-Local-Token": "invalid"}).status_code == 401


def test_file_root_comes_from_same_uri_owner(address_client: TestClient) -> None:
    root = resource_display_uri(scope="workspace", scope_id=WORKSPACE, kind="files", tail_segments=("root",))
    uri = root + "/%E6%96%87%E4%BB%B6%40%3A7.txt"
    response = address_client.post("/api/gateway/resource-addresses/parse", json={"uri": uri, "local_gateway_id": GATEWAY})
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["uri"] == uri
    assert data["reference_uri"] == uri.replace("boxteam://", f"boxteam://{GATEWAY}/", 1)
    assert data["file_root_uri"] == root
    assert data["session_id"] is data["thread_id"] is None


@pytest.mark.parametrize("explicit", [False, True])
def test_remote_backend_shorthand_uses_its_frozen_gateway(address_client: TestClient, explicit: bool) -> None:
    uri = resource_display_uri(scope="workspace", scope_id=WORKSPACE, kind="files", tail_segments=("root", "文件.txt"),
                               gateway_authority=REMOTE if explicit else None)
    response = address_client.post("/api/gateway/resource-addresses/parse", json={
        "uri": uri, "local_gateway_id": GATEWAY, "resource_gateway_id": REMOTE,
    })
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["gateway_id"] == REMOTE
    assert data["reference_uri"] == resource_display_uri(scope="workspace", scope_id=WORKSPACE, kind="files",
        tail_segments=("root", "文件.txt"), gateway_authority=REMOTE)
    assert data["uri"] == resource_display_uri(scope="workspace", scope_id=WORKSPACE, kind="files", tail_segments=("root", "文件.txt"))


def test_explicit_uri_cannot_override_frozen_source_gateway(address_client: TestClient) -> None:
    uri = thread_resource_uri(WORKSPACE, SESSION, THREAD, gateway_authority=GATEWAY)
    response = address_client.post("/api/gateway/resource-addresses/parse", json={
        "uri": uri, "local_gateway_id": GATEWAY, "resource_gateway_id": REMOTE,
    })
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "resource_owner_mismatch"


@pytest.mark.parametrize("suffix", ["?version=1", "#L2", "/..", "/%2F", "/%FF"])
def test_invalid_uri_is_not_rewritten_as_a_different_target(address_client: TestClient, suffix: str) -> None:
    uri = thread_resource_uri(WORKSPACE, SESSION, THREAD) + suffix
    response = address_client.post("/api/gateway/resource-addresses/parse", json={"uri": uri, "local_gateway_id": GATEWAY})
    assert response.status_code == 400
    assert response.json()["detail"]["owner"] == "resource_uri_grammar"


def test_changed_source_gateway_is_rejected_and_credentials_are_required(address_client: TestClient) -> None:
    uri = thread_resource_uri(WORKSPACE, SESSION, THREAD)
    response = address_client.post("/api/gateway/resource-addresses/parse", json={"uri": uri, "local_gateway_id": REMOTE})
    assert response.status_code == 409
    assert "Gateway 身份已改变" in response.json()["detail"]
    response = address_client.post("/api/gateway/resource-addresses/parse", json={"uri": uri, "local_gateway_id": GATEWAY},
                                   headers={"X-Local-Token": "invalid"})
    assert response.status_code == 401


@pytest.mark.parametrize("gateway_id", [GATEWAY, REMOTE])
@pytest.mark.parametrize("changeset_id", [
    "all", "turn:" + create_prefixed_id("turn"), "turn:turn-replay-" + "a" * 32,
])
def test_change_reference_roundtrips_current_selection_without_history(
    address_client: TestClient, gateway_id: str, changeset_id: str,
) -> None:
    workspace_id = "019a0000-0000-7000-8000-000000000001"
    file_uri = resource_display_uri(scope="workspace", scope_id=workspace_id, kind="files",
                                     tail_segments=("root", "中文 %:😀.txt"))
    response = address_client.post("/api/gateway/resource-addresses/change", json={
        "local_gateway_id": GATEWAY, "resource_gateway_id": gateway_id,
        "workspace_id": workspace_id, "session_id": SESSION, "changeset_id": changeset_id, "file_uri": file_uri,
    }, headers={"X-Request-ID": "copy-change"})
    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == response.json()["request_id"] == "copy-change"
    data = response.json()["data"]
    assert data["reference_uri"] == change_resource_uri(workspace_id, SESSION, changeset_id, file_uri,
                                                       gateway_authority=gateway_id)
    assert data["changeset_id"] == changeset_id
    assert data["change_file_uri"] == file_uri
    assert data["session_id"] == SESSION
    assert data["thread_id"] is data["file_root_uri"] is None
    parsed = address_client.post("/api/gateway/resource-addresses/parse", json={
        "local_gateway_id": GATEWAY, "uri": data["reference_uri"],
    })
    assert parsed.status_code == 200
    assert parsed.json()["data"] == data
    assert parse_change_resource_uri(data["reference_uri"], local_gateway_id=gateway_id)[1:] == (SESSION, changeset_id, file_uri)


@pytest.mark.parametrize("tail", [
    "all/workspace/ws-test/resources/files/root",
    "all/workspace/ws-test/resources/changes/session/all/anything",
    "all/workspace/ws-test/resources/files/root/%FF",
    "all/workspace/ws-test/resources/files/root/%2F",
    "all/workspace/ws-test/resources/files/root/..",
    "all/boxteam%3A%2F%2Fworkspace%2Fws-test%2Fresources%2Ffiles%2Froot%2Ffile.txt",
    "turn%3Ainvalid/file", "unknown/file", "all/file/extra",
])
def test_change_grammar_rejects_non_file_and_malformed_identity(address_client: TestClient, tail: str) -> None:
    uri = f"boxteam://workspace/ws-test/resources/changes/{SESSION}/{tail}"
    response = address_client.post("/api/gateway/resource-addresses/parse", json={"local_gateway_id": GATEWAY, "uri": uri})
    assert response.status_code == 400
    assert response.json()["detail"]["owner"] == "resource_uri_grammar"


@pytest.mark.parametrize("gateway_id", [GATEWAY, REMOTE])
@pytest.mark.parametrize("item_id", ["item-last-result", "item-execution-model-block:part-0", "item-中文 %😀"])
def test_item_address_round_trip_preserves_thread_and_inclusive_boundary(address_client: TestClient, gateway_id: str, item_id: str) -> None:
    workspace_id = "019a0000-0000-7000-8000-000000000001"
    response = address_client.post("/api/gateway/resource-addresses/thread", json={
        "local_gateway_id": GATEWAY, "resource_gateway_id": gateway_id, "workspace_id": workspace_id,
        "session_id": SESSION, "thread_id": THREAD, "item_id": item_id,
    })
    assert response.status_code == 200, response.text
    copied = response.json()["data"]
    assert f"/threads/{THREAD}/items/" in copied["reference_uri"]
    assert copied["reference_uri"].isascii() and " " not in copied["reference_uri"]
    assert copied["item_id"] == item_id
    parsed = address_client.post("/api/gateway/resource-addresses/parse", json={
        "local_gateway_id": GATEWAY, "uri": copied["reference_uri"],
    }).json()["data"]
    assert parsed == copied
