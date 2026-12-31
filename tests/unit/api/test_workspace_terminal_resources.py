from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.support.resource_owners.sessions import (
    SESSION_A,
    THREAD_A,
    WORKSPACE_ID,
)
from tests.support.resource_owners.terminal import TerminalOwnerFixture


def _create_terminal_resource(terminal_resource_api_client: TestClient, *, scope: str = "thread") -> dict[str, object]:
    response = terminal_resource_api_client.post("/api/v1/resources/terminals", json={
        **({"session_id": SESSION_A, "thread_id": THREAD_A} if scope == "thread" else {}),
        "retention_scope": scope, "title": "真实管理请求",
    })
    assert response.status_code == 200, response.text
    assert response.json()["request_id"] == response.headers["X-Request-ID"]
    return response.json()["data"]


def test_create_and_control_use_trace_request_identity_for_actual_lease(
    terminal_resource_api_client: TestClient, terminal_owner_bundle: TerminalOwnerFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: list[tuple[str, str]] = []
    create = terminal_owner_bundle.transport.create_terminal
    sync = terminal_owner_bundle.transport.sync_owner_revision

    def record(resource_id: str) -> None:
        lease, = terminal_owner_bundle.leases.leases_for_resource(resource_id)
        observed.append((lease.turn_stream_id, lease.operation_id))

    async def create_checked(**arguments: object) -> dict[str, object]:
        record(str(arguments["terminal_id"]))
        return await create(**arguments)

    async def sync_checked(resource_id: str, revision: int, *, for_stop: bool, **revision_options: object) -> None:
        record(resource_id)
        await sync(resource_id, revision, for_stop=for_stop, **revision_options)

    monkeypatch.setattr(terminal_owner_bundle.transport, "create_terminal", create_checked)
    monkeypatch.setattr(terminal_owner_bundle.transport, "sync_owner_revision", sync_checked)
    response = terminal_resource_api_client.post("/api/v1/resources/terminals", json={"session_id": SESSION_A, "thread_id": THREAD_A})
    resource = response.json()["data"]
    resource_id = resource["resource_id"]
    promoted = terminal_resource_api_client.post(f"/api/v1/resources/{resource_id}/promote", json={"expected_revision": 1})
    assert promoted.status_code == 200
    assert promoted.json()["data"]["retention_scope"] == "workspace"
    for receipt, lease in zip([response, promoted], observed, strict=True):
        request_id = receipt.headers["X-Request-ID"]
        assert receipt.json()["request_id"] == request_id
        assert lease == (f"request:{request_id}", request_id)
    assert terminal_owner_bundle.leases.leases_for_resource(resource_id) == []


def test_api_conflict_keeps_owner_record_and_exact_source(terminal_resource_api_client: TestClient, terminal_owner_bundle: TerminalOwnerFixture) -> None:
    resource = _create_terminal_resource(terminal_resource_api_client)
    resource_id = resource["resource_id"]
    conflict = terminal_resource_api_client.post(f"/api/v1/resources/{resource_id}/promote", json={"expected_revision": 99})
    assert conflict.status_code == 409
    lease = terminal_owner_bundle.leases.acquire_operation(
        resource_id=resource_id, holder_id="actual-tool", operation_id="pending-read",
        holder_session_id=SESSION_A, holder_thread_id=THREAD_A,
    )
    blocked = terminal_resource_api_client.post(f"/api/v1/resources/{resource_id}/delete", json={"expected_revision": 1})
    assert blocked.status_code == 409
    unchanged = terminal_resource_api_client.get(f"/api/v1/resources/{resource_id}").json()["data"]
    assert unchanged["source_thread"] == resource["source_thread"]
    assert unchanged["owner_revision"] == 1
    terminal_owner_bundle.leases.release(lease.lease_id)


@pytest.mark.parametrize("failure", [TimeoutError, ConnectionError])
def test_lost_creation_receipt_is_not_an_admission_rejection(
    terminal_resource_api_client: TestClient, terminal_owner_bundle: TerminalOwnerFixture,
    monkeypatch: pytest.MonkeyPatch, failure: type[Exception],
) -> None:
    transport = terminal_owner_bundle.transport
    create = transport.create_terminal

    async def lose_receipt(**arguments: object) -> None:
        await create(**arguments)
        raise failure(f"创建后丢失回执: {terminal_owner_bundle.root}/private/key")

    monkeypatch.setattr(transport, "create_terminal", lose_receipt)
    response = terminal_resource_api_client.post("/api/v1/resources/terminals", json={"session_id": SESSION_A, "thread_id": THREAD_A})
    assert response.status_code == 503, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "resource_creation_unknown" and detail["outcome"] == "unknown"
    assert detail["stage"] == "create" and str(terminal_owner_bundle.root) not in response.text
    assert len(transport.records) == 1


def test_api_unknown_delete_reports_503_without_leaking_path_or_disappearing(
    terminal_resource_api_client: TestClient, terminal_owner_bundle: TerminalOwnerFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    resource = _create_terminal_resource(terminal_resource_api_client)
    resource_id = resource["resource_id"]
    async def lose_receipt(terminal_id: str) -> dict[str, object]:
        raise ConnectionError(f"PTY 回执丢失: {terminal_owner_bundle.root}/private/key")

    monkeypatch.setattr(terminal_owner_bundle.transport, "delete_resource", lose_receipt)
    failed = terminal_resource_api_client.post(f"/api/v1/resources/{resource_id}/delete", json={"expected_revision": 1})
    assert failed.status_code == 503
    assert str(terminal_owner_bundle.root) not in failed.text
    listed = terminal_resource_api_client.get("/api/v1/resources").json()["data"]["items"]
    assert listed[0]["resource_id"] == resource_id
    assert listed[0]["reconciliation_status"] == "unknown"
    assert listed[0]["status"] != "deleted"


def test_terminal_delete_directly_and_reject_retired_commands(
    terminal_resource_api_client: TestClient, terminal_owner_bundle: TerminalOwnerFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = _create_terminal_resource(terminal_resource_api_client)
    resource_id = created["resource_id"]
    terminal_owner_bundle.transport.records[resource_id].update(buffer="终端正文", display_buffer="终端正文", sequence=7)
    response = terminal_resource_api_client.get(f"/api/v1/resources/{resource_id}")
    assert response.status_code == 200, response.text
    associated = response.json()["data"]
    assert associated["metadata"]["buffer"] == associated["metadata"]["display_buffer"] == "终端正文"
    summary_response = terminal_resource_api_client.get(f"/api/v1/resources/{resource_id}?include_output=false")
    assert summary_response.status_code == 200, summary_response.text
    summary = summary_response.json()["data"]
    assert "buffer" not in summary["metadata"] and "display_buffer" not in summary["metadata"]
    assert summary["metadata"]["sequence"] == 7
    assert {k: v for k, v in summary.items() if k != "metadata"} == {k: v for k, v in associated.items() if k != "metadata"}
    assert associated["workspace_id"] == WORKSPACE_ID
    assert associated["kind"] == "terminal"
    assert associated["status"] == "running"
    assert associated["reconciliation_status"] == "verified"
    assert associated["source_thread"] == {"session_id": SESSION_A, "thread_id": THREAD_A}
    assert not {"thread_associations", "unattached_since", "reclaim_at"} & associated.keys()
    assert "delete" in associated["available_actions"]

    transport_revision = terminal_owner_bundle.transport.revisions[resource_id]
    transport_status = terminal_owner_bundle.transport.records[resource_id]["status"]
    delete_calls: list[str] = []
    delete_resource = terminal_owner_bundle.transport.delete_resource

    async def record_delete(terminal_id: str) -> dict[str, object]:
        delete_calls.append(terminal_id)
        return await delete_resource(terminal_id)

    monkeypatch.setattr(terminal_owner_bundle.transport, "delete_resource", record_delete)
    for obsolete in ("attach", "detach"):
        rejected = terminal_resource_api_client.post(
            f"/api/v1/resources/{resource_id}/{obsolete}",
            json={"expected_revision": associated["owner_revision"], "thread": associated["source_thread"]},
        )
        assert rejected.status_code == 422, rejected.text

    unchanged_response = terminal_resource_api_client.get(f"/api/v1/resources/{resource_id}")
    assert unchanged_response.status_code == 200, unchanged_response.text
    unchanged = unchanged_response.json()["data"]
    assert unchanged == associated
    assert terminal_owner_bundle.transport.revisions[resource_id] == transport_revision
    assert terminal_owner_bundle.transport.records[resource_id]["transport_owner_revision"] == transport_revision
    assert terminal_owner_bundle.transport.records[resource_id]["status"] == transport_status
    assert delete_calls == []
    assert terminal_owner_bundle.transport.deleted == []
    assert terminal_owner_bundle.leases.leases_for_resource(resource_id) == []

    deleted_response = terminal_resource_api_client.post(
        f"/api/v1/resources/{resource_id}/delete",
        json={"expected_revision": associated["owner_revision"]},
    )
    assert deleted_response.status_code == 200, deleted_response.text
    deleted = deleted_response.json()["data"]
    assert deleted["status"] == "deleted"
    assert deleted["source_thread"] == associated["source_thread"]
    assert deleted["owner_revision"] == associated["owner_revision"] + 1
    assert terminal_owner_bundle.transport.revisions[resource_id] == deleted["owner_revision"]
    assert terminal_owner_bundle.transport.records[resource_id]["status"] == "deleted"
    assert delete_calls == [resource_id]
    assert terminal_owner_bundle.transport.deleted == [resource_id]
    assert terminal_owner_bundle.leases.leases_for_resource(resource_id) == []
    listed = terminal_resource_api_client.get("/api/v1/resources", params={"kind": "terminal"})
    assert listed.status_code == 200, listed.text
    assert listed.json()["data"]["items"] == []


def test_grant_needs_only_target_and_revision(terminal_resource_api_client: TestClient) -> None:
    resource = _create_terminal_resource(terminal_resource_api_client)
    resource_id = resource["resource_id"]
    granted = terminal_resource_api_client.post(f"/api/v1/resources/{resource_id}/transport-grant", json={"expected_revision": 1})
    assert granted.status_code == 200, granted.text
    assert granted.json()["data"]["resource"]["source_thread"] == resource["source_thread"]
    assert granted.json()["data"]["grant_token"]
    stale = terminal_resource_api_client.post(f"/api/v1/resources/{resource_id}/transport-grant", json={"expected_revision": 9})
    assert stale.status_code == 409
    assert _create_terminal_resource(terminal_resource_api_client, scope="workspace")["source_thread"] is None
