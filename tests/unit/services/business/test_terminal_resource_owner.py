from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from datetime import timedelta

import pytest

from app.core.resource_uri import parse_resource_uri
from app.services.business.workspace_resources.owner import ResourceConflict
from app.services.business.workspace_resources.records import ThreadRef
from tests.support.resource_owners.sessions import (
    CHILD_THREAD_A,
    SESSION_A,
    SESSION_B,
    THREAD_A,
    THREAD_B,
)
from tests.support.resource_owners.terminal import (
    TerminalOwnerFixture,
)
from tests.support.resource_owners.terminal import (
    managed_directory as managed_directory,  # noqa: PLC0414
)
from tests.support.resource_owners.terminal import (
    terminal_owner as terminal_owner,  # noqa: PLC0414
)


async def test_association_changes_preserve_only_previously_authorized_surviving_connections(
    terminal_owner: TerminalOwnerFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    resource = await terminal_owner.create()
    rid = str(resource["resource_id"])
    original = terminal_owner.transport.sync_owner_revision
    retained: list[list[str | None] | None] = []

    async def sync(resource_id: str, revision: int, *, for_stop: bool, retained_associations=None) -> None:
        retained.append(retained_associations)
        await original(resource_id, revision, for_stop=for_stop, retained_associations=retained_associations)

    monkeypatch.setattr(terminal_owner.transport, "sync_owner_revision", sync)
    await terminal_owner.command(rid, action="promote", expected_revision=1)
    assert retained[-1] == [f"{SESSION_A}/{THREAD_A}"]
    await terminal_owner.command(rid, action="attach", expected_revision=2, thread=ThreadRef(SESSION_B, THREAD_B))
    assert retained[-1] == [f"{SESSION_A}/{THREAD_A}", None]
    await terminal_owner.command(rid, action="detach", expected_revision=3, thread=ThreadRef(SESSION_A, THREAD_A))
    assert retained[-1] == [f"{SESSION_B}/{THREAD_B}", None]
    await terminal_owner.owner.cleanup_session(SESSION_B)
    assert retained[-1] == [None]
    current = await terminal_owner.owner.get_resource(rid)
    await terminal_owner.command(rid, action="stop", expected_revision=current["owner_revision"])
    assert retained[-1] is None


async def test_list_has_command_summary_and_detail_has_selected_output(terminal_owner: TerminalOwnerFixture) -> None:
    first, second = await terminal_owner.create(), await terminal_owner.create()
    for item, text in ((first, "第一个终端输出"), (second, "第二个终端输出")):
        terminal_owner.transport.records[item["resource_id"]].update(
            buffer=text, display_buffer=text, last_command="printf output", sequence=7,
        )
    listed = await terminal_owner.owner.list_resources()
    assert len(listed) == 2
    assert all("buffer" not in item and "display_buffer" not in item for item in listed)
    assert all(item["last_command"] == "printf output" and item["sequence"] == 7 for item in listed)
    detail = await terminal_owner.owner.get_resource(first["resource_id"])
    assert detail["buffer"] == detail["display_buffer"] == "第一个终端输出"


@pytest.mark.parametrize("status,reconciliation,settled", [
    ("running", "verified", False), ("terminated", "unknown", False), ("terminated", "verified", True),
])
async def test_directory_process_lease_survives_owner_restart_and_requires_verified_terminal_state(
    terminal_owner: TerminalOwnerFixture, managed_directory: str, status: str, reconciliation: str, settled: bool,
) -> None:
    resource = await terminal_owner.create(scope="workspace")
    terminal_id = resource["resource_id"]
    attachment_id = parse_resource_uri(managed_directory).tail_segments[0]
    active, = terminal_owner.leases.leases_for_resource(attachment_id)
    assert active.turn_stream_id == terminal_id
    assert not terminal_owner.leases.leases_for_resource(terminal_id)
    terminal_owner.transport.records[terminal_id].update(status=status, reconciliation_status=reconciliation)
    terminal_owner.restart()
    await terminal_owner.owner.get_resource(terminal_id)
    assert terminal_owner.owner._store.get(terminal_id).working_directory_uri == managed_directory
    assert terminal_owner.leases.get_lease(active.lease_id).status == ("settled" if settled else "active")
    assert bool(terminal_owner.leases.leases_for_resource(attachment_id)) is not settled
    assert terminal_owner.transport.creates == 1


@pytest.mark.parametrize("status,reconciliation,settled", [
    ("running", "verified", False), ("terminated", "unknown", False), ("terminated", "verified", True),
])
async def test_lost_terminal_stop_receipt_keeps_directory_lease_until_cold_verified_stop(
    terminal_owner: TerminalOwnerFixture, managed_directory: str, monkeypatch: pytest.MonkeyPatch,
    status: str, reconciliation: str, settled: bool,
) -> None:
    resource = await terminal_owner.create(scope="workspace")
    terminal_id = resource["resource_id"]
    attachment_id = parse_resource_uri(managed_directory).tail_segments[0]
    active, = terminal_owner.leases.leases_for_resource(attachment_id)

    async def lose_receipt(_terminal_id: str, *, reason: str | None = None) -> dict[str, object]:
        raise ConnectionError("停止请求丢失回执")

    monkeypatch.setattr(terminal_owner.transport, "stop_resource", lose_receipt)
    with pytest.raises(ConnectionError, match="丢失回执"):
        await terminal_owner.command(terminal_id, action="stop", expected_revision=resource["owner_revision"])
    assert terminal_owner.owner._store.get(terminal_id).reconciliation_status == "unknown"
    assert terminal_owner.leases.get_lease(active.lease_id).status == "active"
    assert terminal_owner.leases.leases_for_resource(attachment_id) == [terminal_owner.leases.get_lease(active.lease_id)]
    terminal_owner.transport.records[terminal_id].update(status=status, reconciliation_status=reconciliation)
    terminal_owner.restart()
    recovered = await terminal_owner.owner.get_resource(terminal_id)
    assert recovered["reconciliation_status"] == ("verified" if settled else "unknown")
    assert terminal_owner.leases.get_lease(active.lease_id).status == ("settled" if settled else "active")
    assert terminal_owner.transport.creates == 1


@pytest.mark.asyncio
async def test_thread_filters_find_exact_associations_and_source_orphans(terminal_owner: TerminalOwnerFixture) -> None:
    main = await terminal_owner.create()
    child = await terminal_owner.create(thread=CHILD_THREAD_A)
    await terminal_owner.command(str(main["resource_id"]), action="detach", expected_revision=1, thread=ThreadRef(SESSION_A, THREAD_A))
    assert [item["resource_id"] for item in await terminal_owner.owner.list_resources(thread_id=THREAD_A)] == [main["resource_id"]]
    assert [item["resource_id"] for item in await terminal_owner.owner.list_resources(session_id=SESSION_A, thread_id=CHILD_THREAD_A)] == [child["resource_id"]]
    assert await terminal_owner.owner.list_resources(session_id=SESSION_B, thread_id=THREAD_A) == []
    assert [item["resource_id"] for item in await terminal_owner.owner.list_resources(source_thread_id=THREAD_A)] == [main["resource_id"]]


@pytest.mark.asyncio
async def test_creation_uses_catalog_main_or_real_child_and_one_owner(terminal_owner: TerminalOwnerFixture) -> None:
    main = await terminal_owner.create()
    child = await terminal_owner.create(thread=CHILD_THREAD_A)
    assert main["source_thread"] == {"session_id": SESSION_A, "thread_id": THREAD_A}
    assert child["source_thread_id"] == CHILD_THREAD_A
    assert terminal_owner.leases.leases_for_resource(str(main["resource_id"])) == []
    saved = json.loads((terminal_owner.root / ".bkyd" / "terminal-resources.json").read_text())
    assert str(terminal_owner.root) not in json.dumps(saved)
    assert "thread_associations" not in terminal_owner.transport.records[str(main["resource_id"])]
    with pytest.raises(KeyError, match="Thread"):
        await terminal_owner.create(thread=THREAD_B)
    assert terminal_owner.transport.creates == 2


@pytest.mark.asyncio
async def test_workspace_resource_outlives_source_session_and_supports_cross_session_association(terminal_owner: TerminalOwnerFixture) -> None:
    resource = await terminal_owner.create()
    rid = str(resource["resource_id"])
    resource = await terminal_owner.command(rid, action="promote", expected_revision=1)
    ref_b = ThreadRef(SESSION_B, THREAD_B)
    resource = await terminal_owner.command(rid, action="attach", expected_revision=2, thread=ref_b)
    child = ThreadRef(SESSION_A, CHILD_THREAD_A)
    resource = await terminal_owner.command(rid, action="attach", expected_revision=3, thread=child)
    await terminal_owner.owner.cleanup_session(SESSION_A, thread_id=CHILD_THREAD_A)
    current = await terminal_owner.owner.get_resource(rid)
    assert current["status"] == "running"
    assert current["thread_associations"] == [
        {"session_id": SESSION_A, "thread_id": THREAD_A}, {"session_id": SESSION_B, "thread_id": THREAD_B},
    ]
    await terminal_owner.owner.cleanup_session(SESSION_A)
    assert not terminal_owner.transport.deleted
    result = await terminal_owner.owner.get_resource(rid)
    assert result["source_thread"] == resource["source_thread"]
    assert result["thread_associations"] == [{"session_id": SESSION_B, "thread_id": THREAD_B}]
    await terminal_owner.owner.cleanup_session(SESSION_B)
    assert (await terminal_owner.owner.list_resources())[0]["thread_associations"] == []
    terminal_owner.now += timedelta(days=1)
    assert await terminal_owner.owner.sweep_orphans() == []


@pytest.mark.asyncio
async def test_thread_unload_immediately_deletes_detached_temporary_resource(terminal_owner: TerminalOwnerFixture) -> None:
    resource = await terminal_owner.create()
    rid = str(resource["resource_id"])
    await terminal_owner.command(rid, action="detach", expected_revision=1, thread=ThreadRef(SESSION_A, THREAD_A))
    await terminal_owner.owner.cleanup_resources_for_thread_unload(SESSION_A, THREAD_A, 1)
    await terminal_owner.owner.cleanup_resources_for_thread_unload(SESSION_A, THREAD_A, 1)
    assert terminal_owner.transport.deleted == [rid]
    assert await terminal_owner.owner.list_resources() == []


@pytest.mark.asyncio
async def test_delete_is_unavailable_until_thread_association_is_detached(terminal_owner: TerminalOwnerFixture) -> None:
    resource = await terminal_owner.create()
    rid = str(resource["resource_id"])
    ref = ThreadRef(SESSION_A, THREAD_A)
    assert "delete" not in resource["available_actions"]

    with pytest.raises(ResourceConflict, match="仍有关联"):
        await terminal_owner.command(rid, action="delete", expected_revision=1)

    associated = await terminal_owner.owner.get_resource(rid)
    assert associated["thread_associations"] == [{"session_id": SESSION_A, "thread_id": THREAD_A}]
    assert associated["owner_revision"] == 1
    assert associated["status"] == "running"
    assert terminal_owner.transport.revisions[rid] == 1
    assert terminal_owner.transport.deleted == []
    assert terminal_owner.leases.leases_for_resource(rid) == []

    detached = await terminal_owner.command(rid, action="detach", expected_revision=1, thread=ref)
    assert detached["thread_associations"] == []
    assert "delete" in detached["available_actions"]
    deleted = await terminal_owner.command(rid, action="delete", expected_revision=2)
    assert deleted["status"] == "deleted"
    assert terminal_owner.transport.deleted == [rid]


@pytest.mark.asyncio
async def test_lease_blocks_own_detach_but_not_other_thread_and_is_released_on_failure(terminal_owner: TerminalOwnerFixture) -> None:
    resource = await terminal_owner.create(scope="workspace")
    rid = str(resource["resource_id"])
    await terminal_owner.command(rid, action="attach", expected_revision=1, thread=ThreadRef(SESSION_B, THREAD_B))
    with pytest.raises(RuntimeError, match="故意失败"):
        async with terminal_owner.owner.operation(session_id=SESSION_A, thread_id=THREAD_A, holder_id="turn-real", operation_id="call-real") as operation:
            await operation.get_resource(rid)
            with pytest.raises(ResourceConflict, match="lease"):
                await terminal_owner.command(rid, action="detach", expected_revision=2, thread=ThreadRef(SESSION_A, THREAD_A))
            await terminal_owner.command(rid, action="detach", expected_revision=2, thread=ThreadRef(SESSION_B, THREAD_B))
            with pytest.raises(ResourceConflict, match="lease"):
                await terminal_owner.command(rid, action="stop", expected_revision=3)
            raise RuntimeError("故意失败")
    assert terminal_owner.leases.leases_for_resource(rid) == []


@pytest.mark.asyncio
async def test_orphan_reattach_at_2959_then_restart_and_reclaim_at_3000(terminal_owner: TerminalOwnerFixture) -> None:
    resource = await terminal_owner.create()
    rid = str(resource["resource_id"])
    ref = ThreadRef(SESSION_A, THREAD_A)
    await terminal_owner.command(rid, action="detach", expected_revision=1, thread=ref)
    terminal_owner.now += timedelta(seconds=1799)
    assert await terminal_owner.owner.sweep_orphans() == []
    resource = await terminal_owner.command(rid, action="attach", expected_revision=2, thread=ref)
    assert resource["unattached_since"] is None
    await terminal_owner.command(rid, action="detach", expected_revision=3, thread=ref)
    deadline = (await terminal_owner.owner.get_resource(rid))["reclaim_at"]
    terminal_owner.restart()
    assert (await terminal_owner.owner.get_resource(rid))["reclaim_at"] == deadline
    terminal_owner.now += timedelta(seconds=1800)
    assert (await terminal_owner.owner.sweep_orphans())[0]["status"] == "deleted"
    assert terminal_owner.transport.creates == 1


@pytest.mark.asyncio
async def test_promotion_wins_against_due_reclaim_and_version_conflict_is_atomic(terminal_owner: TerminalOwnerFixture) -> None:
    resource = await terminal_owner.create()
    rid = str(resource["resource_id"])
    await terminal_owner.command(rid, action="detach", expected_revision=1, thread=ThreadRef(SESSION_A, THREAD_A))
    terminal_owner.now += timedelta(seconds=1800)
    await terminal_owner.command(rid, action="promote", expected_revision=2)
    assert await terminal_owner.owner.sweep_orphans() == []
    with pytest.raises(ResourceConflict, match="版本冲突"):
        await terminal_owner.command(rid, action="attach", expected_revision=2, thread=ThreadRef(SESSION_B, THREAD_B))
    assert (await terminal_owner.owner.get_resource(rid))["thread_associations"] == []


@pytest.mark.asyncio
async def test_unknown_delete_retains_discoverable_record_and_no_false_success(
    terminal_owner: TerminalOwnerFixture, caplog: pytest.LogCaptureFixture,
) -> None:
    resource = await terminal_owner.create()
    rid = str(resource["resource_id"])
    await terminal_owner.command(rid, action="detach", expected_revision=1, thread=ThreadRef(SESSION_A, THREAD_A))
    terminal_owner.transport.fail_delete = True
    with pytest.raises(ConnectionError, match="丢失回执"):
        await terminal_owner.command(rid, action="delete", expected_revision=2)
    result = (await terminal_owner.owner.list_resources())[0]
    assert result["reconciliation_status"] == "unknown"
    assert result["status"] != "deleted"
    assert result["error"] == (
        "ConnectionError: 操作回执不可核实 (errno=None)；"
        "请查看工作区外部资源服务日志中的详细错误"
    )
    diagnostic, = [
        record for record in caplog.records
        if "stage=resource_operation_unknown" in record.getMessage()
    ]
    assert f"kind=terminal resource_id={rid}" in diagnostic.getMessage()
    assert "ConnectionError: 删除请求发送后丢失回执" in diagnostic.getMessage()
    assert "in delete_resource" in diagnostic.getMessage()
    assert diagnostic.exc_info is None
    pending, = terminal_owner.leases.leases_for_resource(rid)
    assert pending.status == "reconcile_required"
    assert (pending.turn_stream_id, pending.operation_id) == ("request:owner-command", "owner-command")


@pytest.mark.asyncio
async def test_recovery_marks_only_terminal_lease_unknown_without_replay(terminal_owner: TerminalOwnerFixture) -> None:
    resource = await terminal_owner.create(scope="workspace")
    rid = str(resource["resource_id"])
    terminal_owner.leases.register_external(resource_id="browser-sentinel", kind="browser_context")
    browser = terminal_owner.leases.acquire_operation(resource_id="browser-sentinel", holder_id="browser-turn", operation_id="navigate")
    terminal = terminal_owner.leases.acquire_operation(resource_id=rid, holder_id="terminal-turn", operation_id="write", holder_session_id=SESSION_A, holder_thread_id=THREAD_A)
    terminal_owner.restart()
    result = await terminal_owner.owner.get_resource(rid)
    assert result["reconciliation_status"] == "reconcile_required"
    assert terminal_owner.leases.get_lease(terminal.lease_id).status == "reconcile_required"
    assert terminal_owner.leases.get_lease(browser.lease_id).status == "active"
    assert terminal_owner.leases.get("browser-sentinel").status == "running"
    assert terminal_owner.transport.creates == 1


@pytest.mark.asyncio
async def test_operation_cancellation_releases_lease_and_keeps_workspace_pty(terminal_owner: TerminalOwnerFixture) -> None:
    resource = await terminal_owner.create(scope="workspace")
    rid = str(resource["resource_id"])
    entered = asyncio.Event()

    async def run() -> None:
        async with terminal_owner.owner.operation(session_id=SESSION_A, thread_id=THREAD_A, holder_id="actual-turn", operation_id="actual-tool") as operation:
            await operation.get_resource(rid)
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(run())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert terminal_owner.leases.leases_for_resource(rid) == []
    assert (await terminal_owner.owner.get_resource(rid))["status"] == "running"


@pytest.mark.asyncio
async def test_creation_read_and_final_receipt_share_one_continuous_lease(
    terminal_owner: TerminalOwnerFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: list[str] = []
    create = terminal_owner.transport.create_terminal
    read = terminal_owner.transport.read_terminal
    delete = terminal_owner.transport.delete_resource

    def record_lease(rid: str) -> None:
        leases = terminal_owner.leases.leases_for_resource(rid)
        assert len(leases) == 1
        lease = leases[0]
        assert (lease.turn_stream_id, lease.operation_id) == ("actual-holder", "actual-create")
        assert (lease.holder_session_id, lease.holder_thread_id) == (SESSION_A, THREAD_A)
        observed.append(lease.lease_id)

    async def create_checked(**arguments: object) -> dict[str, object]:
        record_lease(str(arguments["terminal_id"]))
        return await create(**arguments)

    async def read_checked(rid: str, **kwargs) -> dict[str, object]:
        record_lease(rid)
        return await read(rid, **kwargs)

    async def delete_checked(rid: str) -> dict[str, object]:
        record_lease(rid)
        return await delete(rid)

    monkeypatch.setattr(terminal_owner.transport, "create_terminal", create_checked)
    monkeypatch.setattr(terminal_owner.transport, "read_terminal", read_checked)
    monkeypatch.setattr(terminal_owner.transport, "delete_resource", delete_checked)
    async with terminal_owner.owner.operation(
        session_id=SESSION_A, thread_id=THREAD_A,
        holder_id="actual-holder", operation_id="actual-create",
    ) as operation:
        resource = await operation.create_terminal(retention_scope="thread", title="连续租约")
        rid = str(resource["resource_id"])
        await operation.read_terminal(rid)
        await operation.complete_terminal(rid)
        assert terminal_owner.leases.get_lease(observed[0]).status == "active"
    assert len(observed) == 3
    assert len(set(observed)) == 1
    assert terminal_owner.leases.get_lease(observed[0]).status == "released"


@pytest.mark.asyncio
async def test_management_and_grant_have_real_request_leases_and_do_not_add_associations(
    terminal_owner: TerminalOwnerFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    resource = await terminal_owner.create()
    rid = str(resource["resource_id"])
    observed: list[tuple[str, str]] = []
    sync = terminal_owner.transport.sync_owner_revision
    grant = terminal_owner.transport.issue_transport_grant

    def record_lease() -> None:
        leases = terminal_owner.leases.leases_for_resource(rid)
        assert len(leases) == 1
        observed.append((leases[0].turn_stream_id, leases[0].operation_id))

    async def sync_checked(terminal_id: str, revision: int, *, for_stop: bool, **revision_options: object) -> None:
        record_lease()
        saved = json.loads((terminal_owner.root / ".bkyd" / "terminal-resources.json").read_text())
        assert saved["records"][0]["owner_revision"] == revision
        await sync(terminal_id, revision, for_stop=for_stop, **revision_options)

    async def grant_checked(terminal_id: str, **arguments: object) -> dict[str, object]:
        record_lease()
        return await grant(terminal_id, **arguments)

    monkeypatch.setattr(terminal_owner.transport, "sync_owner_revision", sync_checked)
    monkeypatch.setattr(terminal_owner.transport, "issue_transport_grant", grant_checked)
    await terminal_owner.owner.command(
        rid, action="promote", expected_revision=1,
        holder_id="request:promote", operation_id="req-promote",
    )
    result = await terminal_owner.owner.transport_grant(
        rid, expected_revision=2, holder_id="request:connect", operation_id="req-connect",
    )
    assert observed == [("request:promote", "req-promote"), ("request:connect", "req-connect")]
    assert result["resource"]["thread_associations"] == resource["thread_associations"]
    assert terminal_owner.leases.leases_for_resource(rid) == []


@pytest.mark.asyncio
async def test_restart_advances_shadow_revision_revokes_grants_and_preserves_deleted_pruned_receipts(terminal_owner: TerminalOwnerFixture) -> None:
    resource = await terminal_owner.create(scope="workspace")
    rid = str(resource["resource_id"])
    grant = await terminal_owner.owner.transport_grant(
        rid, expected_revision=1, holder_id="request:connect", operation_id="connect",
    )
    terminal_owner.transport.records[rid]["transport_owner_revision"] = 10
    terminal_owner.restart()
    recovered = await terminal_owner.owner.get_resource(rid)
    assert recovered["owner_revision"] == 11
    assert grant["grant_token"] not in terminal_owner.transport.grants
    await terminal_owner.command(rid, action="detach", expected_revision=11, thread=ThreadRef(SESSION_A, THREAD_A))
    await terminal_owner.command(rid, action="delete", expected_revision=12)
    del terminal_owner.transport.records[rid]
    terminal_owner.restart()
    assert (await terminal_owner.owner.get_resource(rid))["status"] == "deleted"
    assert await terminal_owner.owner.list_resources() == []


@pytest.mark.asyncio
async def test_stale_release_generation_is_rejected_without_touching_new_runtime_resources(terminal_owner: TerminalOwnerFixture) -> None:
    resource = await terminal_owner.create()
    rid = str(resource["resource_id"])
    terminal_owner.sessions.unloading_generation = 2
    with pytest.raises(ResourceConflict, match="generation"):
        await terminal_owner.owner.cleanup_resources_for_thread_unload(SESSION_A, THREAD_A, 1)
    assert not terminal_owner.transport.deleted
    assert (await terminal_owner.owner.get_resource(rid))["thread_associations"] == resource["thread_associations"]
    await terminal_owner.owner.cleanup_resources_for_thread_unload(SESSION_A, THREAD_A, 2)
    assert terminal_owner.transport.deleted == [rid]


@pytest.mark.asyncio
async def test_session_cleanup_checks_entire_lease_set_before_detaching_any_resource(terminal_owner: TerminalOwnerFixture) -> None:
    first = await terminal_owner.create(scope="workspace")
    second = await terminal_owner.create(scope="workspace")
    async with terminal_owner.owner.operation(
        session_id=SESSION_A, thread_id=THREAD_A,
        holder_id="actual-holder", operation_id="actual-read",
    ) as operation:
        await operation.get_resource(str(second["resource_id"]))
        with pytest.raises(ResourceConflict, match="未结清"):
            await terminal_owner.owner.cleanup_session(SESSION_A)
        assert (await terminal_owner.owner.get_resource(str(first["resource_id"])))["thread_associations"] == first["thread_associations"]


@pytest.mark.asyncio
async def test_stopped_workspace_terminal_remains_readable_with_operation_lease(terminal_owner: TerminalOwnerFixture) -> None:
    resource = await terminal_owner.create(scope="workspace")
    rid = str(resource["resource_id"])
    await terminal_owner.command(rid, action="stop", expected_revision=1)
    async with terminal_owner.owner.operation(
        session_id=SESSION_A, thread_id=THREAD_A, holder_id="holder", operation_id="read-final",
    ) as operation:
        receipt = await operation.read_terminal(rid)
        assert receipt["terminal"]["status"] == "terminated"
        assert len(terminal_owner.leases.leases_for_resource(rid)) == 1
    assert terminal_owner.leases.leases_for_resource(rid) == []


@pytest.mark.asyncio
async def test_unknown_error_preserves_record_without_persisting_absolute_error_path(
    terminal_owner: TerminalOwnerFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    resource = await terminal_owner.create()
    rid = str(resource["resource_id"])
    await terminal_owner.command(rid, action="detach", expected_revision=1, thread=ThreadRef(SESSION_A, THREAD_A))

    async def lose_receipt(terminal_id: str) -> dict[str, object]:
        raise ConnectionError(f"缺失回执: {terminal_owner.root}/private/key")

    monkeypatch.setattr(terminal_owner.transport, "delete_resource", lose_receipt)
    with pytest.raises(ConnectionError):
        await terminal_owner.command(rid, action="delete", expected_revision=2)
    result = (await terminal_owner.owner.list_resources())[0]
    assert result["reconciliation_status"] == "unknown"
    assert str(terminal_owner.root) not in result["error"]
    assert str(terminal_owner.root) not in (terminal_owner.root / ".bkyd" / "terminal-resources.json").read_text(encoding="utf-8")

@pytest.mark.asyncio
async def test_lost_transport_grant_receipt_is_discoverable_unknown(terminal_owner: TerminalOwnerFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    resource = await terminal_owner.create()
    rid = str(resource["resource_id"])

    async def lose_receipt(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise ConnectionError("授权发送后丢失回执")

    monkeypatch.setattr(terminal_owner.transport, "issue_transport_grant", lose_receipt)
    with pytest.raises(ConnectionError):
        await terminal_owner.owner.transport_grant(
            rid, expected_revision=1, thread=ThreadRef(SESSION_A, THREAD_A),
            holder_id="request:lost-grant", operation_id="lost-grant",
        )
    pending, = terminal_owner.leases.leases_for_resource(rid)
    assert pending.status == "reconcile_required"
    assert (pending.turn_stream_id, pending.operation_id) == ("request:lost-grant", "lost-grant")
    discovered = await terminal_owner.owner.list_resources(thread_id=THREAD_A)
    assert discovered[0]["resource_id"] == rid
    assert discovered[0]["reconciliation_status"] == "unknown"
    assert discovered[0]["available_actions"] == ["stop", "terminal-appearance"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["terminated", "exited", "deleted"])
async def test_restart_settles_crashed_operation_only_after_verified_stopped_identity(terminal_owner: TerminalOwnerFixture, status: str) -> None:
    resource = await terminal_owner.create()
    rid = str(resource["resource_id"])
    lease = terminal_owner.leases.acquire_operation(
        resource_id=rid, holder_id="crashed-holder", operation_id="crashed-operation",
        lease_id="crashed-lease", holder_session_id=SESSION_A, holder_thread_id=THREAD_A,
    )
    terminal_owner.transport.records[rid]["status"] = status
    terminal_owner.restart()
    recovered = await terminal_owner.owner.get_resource(rid)
    assert recovered["reconciliation_status"] == "verified"
    assert terminal_owner.leases.get_lease(lease.lease_id).status == "settled"
    assert terminal_owner.leases.leases_for_resource(rid) == []
    assert terminal_owner.transport.creates == 1
    await terminal_owner.owner.cleanup_session(SESSION_A)
    assert (await terminal_owner.owner.get_resource(rid))["status"] == "deleted"


@pytest.mark.asyncio
async def test_running_crashed_operation_stays_pending_until_verified_stopped_readback(terminal_owner: TerminalOwnerFixture) -> None:
    resource = await terminal_owner.create()
    rid = str(resource["resource_id"])
    terminal_owner.leases.acquire_operation(
        resource_id=rid, holder_id="crashed-holder", operation_id="crashed-operation",
        lease_id="crashed-running", holder_session_id=SESSION_A, holder_thread_id=THREAD_A,
    )
    terminal_owner.restart()
    recovered = await terminal_owner.owner.get_resource(rid)
    assert recovered["reconciliation_status"] == "reconcile_required"
    assert terminal_owner.leases.get_lease("crashed-running").status == "reconcile_required"
    # 普通查询不结清旧占用；显式清理则可沿管理停止链核实。
    assert (await terminal_owner.owner.get_resource(rid))["reconciliation_status"] == "reconcile_required"
    assert terminal_owner.leases.get_lease("crashed-running").status == "reconcile_required"
    terminal_owner.transport.records[rid]["status"] = "terminated"
    recovered = await terminal_owner.owner.get_resource(rid)
    assert recovered["reconciliation_status"] == "reconcile_required"
    await terminal_owner.owner.cleanup_session(SESSION_A)
    assert terminal_owner.leases.get_lease("crashed-running").status == "settled"


@pytest.mark.asyncio
async def test_stopped_unknown_identity_never_settles_crashed_operation(terminal_owner: TerminalOwnerFixture) -> None:
    resource = await terminal_owner.create()
    rid = str(resource["resource_id"])
    terminal_owner.leases.acquire_operation(
        resource_id=rid, holder_id="crashed-holder", operation_id="crashed-operation",
        lease_id="crashed-unknown", holder_session_id=SESSION_A, holder_thread_id=THREAD_A,
    )
    terminal_owner.transport.records[rid].update(status="terminated", reconciliation_status="unknown")
    terminal_owner.restart()
    recovered = await terminal_owner.owner.get_resource(rid)
    assert recovered["reconciliation_status"] == "reconcile_required"
    assert terminal_owner.leases.get_lease("crashed-unknown").status == "reconcile_required"
    with pytest.raises(RuntimeError, match="结果尚未核实"):
        await terminal_owner.owner.cleanup_session(SESSION_A)

    assert terminal_owner.leases.get_lease("crashed-unknown").status == "reconcile_required"
    assert terminal_owner.owner._store.get(rid).reconciliation_status == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt", ["verified", "running", "unknown", "stale", "future", "boolean", "wrong_identity"])
async def test_new_management_stop_settles_old_operation_only_with_current_verified_receipt(
    terminal_owner: TerminalOwnerFixture, monkeypatch: pytest.MonkeyPatch, receipt: str,
) -> None:
    resource = await terminal_owner.create()
    rid = str(resource["resource_id"])
    old = terminal_owner.leases.acquire_operation(
        resource_id=rid, holder_id="crashed-holder", operation_id="crashed-operation",
        lease_id="crashed-lease", holder_session_id=SESSION_A, holder_thread_id=THREAD_A,
    )
    terminal_owner.restart()
    current = await terminal_owner.owner.get_resource(rid)
    assert current["reconciliation_status"] == "reconcile_required"
    assert current["available_actions"] == ["stop", "terminal-appearance"]
    calls = []

    async def stop(resource_id: str, *, reason: str | None = None) -> dict[str, object]:
        calls.append(resource_id)
        original = terminal_owner.leases.get_lease(old.lease_id)
        assert (original.turn_stream_id, original.operation_id, original.status) == (
            "crashed-holder", "crashed-operation", "reconcile_required",
        )
        dispatched, = [lease for lease in terminal_owner.leases.leases_for_resource(rid) if lease.status == "dispatching"]
        assert (dispatched.turn_stream_id, dispatched.operation_id) == ("request:new-stop", "new-stop")
        runtime = dict(terminal_owner.transport.records[resource_id])
        runtime["status"] = "terminated"
        if receipt == "running":
            runtime["status"] = "running"
        elif receipt == "unknown":
            runtime["reconciliation_status"] = "unknown"
        elif receipt in {"stale", "future"}:
            runtime["transport_owner_revision"] += -1 if receipt == "stale" else 1
        elif receipt == "boolean":
            runtime["transport_owner_revision"] = True
        elif receipt == "wrong_identity":
            runtime["terminal_id"] = "term_other"
        return {"terminal": runtime}

    monkeypatch.setattr(terminal_owner.transport, "stop_resource", stop)
    command = terminal_owner.owner.command(
        rid, action="stop", expected_revision=int(current["owner_revision"]),
        holder_id="request:new-stop", operation_id="new-stop",
    )
    if receipt == "verified":
        result = await command
        assert result["status"] == "terminated" and result["reconciliation_status"] == "verified"
        assert terminal_owner.leases.get_lease(old.lease_id).status == "settled"
        assert terminal_owner.leases.leases_for_resource(rid) == []
    else:
        with pytest.raises((ValueError, RuntimeError)):
            await command
        assert terminal_owner.leases.get_lease(old.lease_id).status == "reconcile_required"
        assert terminal_owner.owner._store.get(rid).reconciliation_status == "unknown"
        assert len(terminal_owner.leases.leases_for_resource(rid)) == 2
    assert calls == [rid]


@pytest.mark.asyncio
@pytest.mark.parametrize("blocker", ["same_operation", "active", "stale", "future", "deleted"])
async def test_unverified_stop_does_not_bypass_original_operation_or_transport_fence(
    terminal_owner: TerminalOwnerFixture, monkeypatch: pytest.MonkeyPatch, blocker: str,
) -> None:
    resource = await terminal_owner.create()
    rid = str(resource["resource_id"])
    old = terminal_owner.leases.acquire_operation(
        resource_id=rid, holder_id="crashed-holder", operation_id="crashed-operation",
    )
    terminal_owner.restart()
    current = await terminal_owner.owner.get_resource(rid)
    original = terminal_owner.leases.get_lease(old.lease_id)
    if blocker == "active":
        terminal_owner.leases.acquire_operation(
            resource_id=rid, holder_id="current-holder", operation_id="current-operation", allow_unverified=True,
        )
    elif blocker in {"stale", "future"}:
        terminal_owner.transport.records[rid]["transport_owner_revision"] += -1 if blocker == "stale" else 1
    elif blocker == "deleted":
        terminal_owner.transport.records[rid].update(status="deleted", reconciliation_status="unknown")
    calls = []

    async def stop(resource_id: str, *, reason: str | None = None) -> dict[str, object]:
        calls.append(resource_id)
        raise AssertionError("有阻断事实时不得派发停止请求")

    monkeypatch.setattr(terminal_owner.transport, "stop_resource", stop)
    with pytest.raises(ResourceConflict):
        await terminal_owner.owner.command(
            rid, action="stop", expected_revision=int(current["owner_revision"]),
            holder_id="crashed-holder" if blocker == "same_operation" else "new-holder",
            operation_id="crashed-operation" if blocker == "same_operation" else "new-operation",
        )
    assert calls == []
    assert terminal_owner.leases.get_lease(old.lease_id) == original
    assert terminal_owner.owner._store.get(rid).owner_revision == current["owner_revision"]


@pytest.mark.asyncio
async def test_same_generation_cleanup_recovers_lost_delete_receipt_without_replaying(terminal_owner: TerminalOwnerFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    resource = await terminal_owner.create()
    rid = str(resource["resource_id"])
    original = terminal_owner.transport.delete_resource
    async def lose_receipt(resource_id: str) -> dict[str, object]:
        await original(resource_id)
        raise ConnectionError("已删除但回执丢失")
    monkeypatch.setattr(terminal_owner.transport, "delete_resource", lose_receipt)
    with pytest.raises(ConnectionError):
        await terminal_owner.owner.cleanup_resources_for_thread_unload(SESSION_A, THREAD_A, 1)
    listed = await terminal_owner.owner.list_resources()
    assert len(listed) == 1 and listed[0]["reconciliation_status"] == "unknown"
    assert terminal_owner.transport.deleted == [rid]
    await terminal_owner.owner.cleanup_resources_for_thread_unload(SESSION_A, THREAD_A, 1)
    assert terminal_owner.transport.deleted == [rid]
    assert await terminal_owner.owner.list_resources() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status,reconciliation,revision_delta", [("running", "verified", 0), ("deleted", "unknown", 0), ("deleted", "verified", -1)])
async def test_cleanup_new_management_attempt_preserves_unknown_or_stale_delete(terminal_owner: TerminalOwnerFixture, monkeypatch: pytest.MonkeyPatch, status: str, reconciliation: str, revision_delta: int) -> None:
    resource = await terminal_owner.create()
    rid = str(resource["resource_id"])
    calls = []
    async def lose_receipt(resource_id: str) -> dict[str, object]:
        calls.append(resource_id)
        raise ConnectionError("删除结果不可核实")
    monkeypatch.setattr(terminal_owner.transport, "delete_resource", lose_receipt)
    with pytest.raises(ConnectionError):
        await terminal_owner.owner.cleanup_resources_for_thread_unload(SESSION_A, THREAD_A, 1)
    runtime = terminal_owner.transport.records[rid]
    runtime.update(status=status, reconciliation_status=reconciliation)
    runtime["transport_owner_revision"] += revision_delta
    prior, = terminal_owner.leases.leases_for_resource(rid)
    with pytest.raises(ResourceConflict if revision_delta else ConnectionError):
        await terminal_owner.owner.cleanup_resources_for_thread_unload(SESSION_A, THREAD_A, 1)
    assert calls == [rid] * (1 if revision_delta else 2)
    assert terminal_owner.leases.get_lease(prior.lease_id).status == "reconcile_required"
    if not revision_delta:
        attempts = terminal_owner.leases.leases_for_resource(rid)
        assert len(attempts) == 2
        assert len({attempt.operation_id for attempt in attempts}) == 2
    assert (await terminal_owner.owner.list_resources())[0]["reconciliation_status"] == "unknown"


@pytest.fixture
def revision_barrier(
    terminal_owner: TerminalOwnerFixture, monkeypatch: pytest.MonkeyPatch,
) -> Callable[[], tuple[asyncio.Event, asyncio.Event]]:
    def arm() -> tuple[asyncio.Event, asyncio.Event]:
        entered, release = asyncio.Event(), asyncio.Event()
        sync = terminal_owner.transport.sync_owner_revision

        async def blocked(resource_id: str, revision: int, *, for_stop: bool, **revision_options: object) -> None:
            # 真实 owner 已持锁并落盘新 revision，传输同步回执在此挂起。
            entered.set()
            await release.wait()
            await sync(resource_id, revision, for_stop=for_stop, **revision_options)

        monkeypatch.setattr(terminal_owner.transport, "sync_owner_revision", blocked)
        return entered, release

    return arm


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["promote", "unload"])
async def test_promotion_and_unload_race_at_real_owner_revision_barrier(
    terminal_owner: TerminalOwnerFixture,
    revision_barrier: Callable[[], tuple[asyncio.Event, asyncio.Event]],
    first: str,
) -> None:
    resource = await terminal_owner.create()
    rid = str(resource["resource_id"])
    owner = terminal_owner.owner
    assert owner is not None
    entered, release = revision_barrier()
    first_task = asyncio.create_task(
        terminal_owner.command(rid, action="promote", expected_revision=1)
        if first == "promote"
        else owner.cleanup_resources_for_thread_unload(SESSION_A, THREAD_A, 1)
    )
    await asyncio.wait_for(entered.wait(), 5)
    second_task = asyncio.create_task(
        owner.cleanup_resources_for_thread_unload(SESSION_A, THREAD_A, 1)
        if first == "promote"
        else terminal_owner.command(rid, action="promote", expected_revision=1)
    )
    try:
        await asyncio.sleep(0)
        assert owner._resource_lock(rid).locked()
        assert not second_task.done()
    finally:
        release.set()
        outcomes = await asyncio.gather(first_task, second_task, return_exceptions=True)
    promoted = outcomes[0] if first == "promote" else outcomes[1]
    unloaded = outcomes[1] if first == "promote" else outcomes[0]
    assert unloaded is None
    current = await owner.get_resource(rid)
    assert current["source_thread"] == resource["source_thread"]
    assert current["thread_associations"] == []
    if first == "promote":
        assert isinstance(promoted, dict)
        assert current["retention_scope"] == "workspace"
        assert current["status"] == "running"
        assert current["owner_revision"] == 3
        assert terminal_owner.transport.deleted == []
        assert [item["resource_id"] for item in await owner.list_resources()] == [rid]
    else:
        assert isinstance(promoted, ResourceConflict)
        assert "已删除" in str(promoted)
        assert current["retention_scope"] == "thread"
        assert current["status"] == "deleted"
        assert current["owner_revision"] == 2
        assert terminal_owner.transport.deleted == [rid]
        assert await owner.list_resources() == []
    assert terminal_owner.transport.creates == 1
    assert terminal_owner.leases.leases_for_resource(rid) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["attach", "reclaim"])
async def test_reattach_and_due_orphan_reclaim_race_at_real_owner_revision_barrier(
    terminal_owner: TerminalOwnerFixture,
    revision_barrier: Callable[[], tuple[asyncio.Event, asyncio.Event]],
    first: str,
) -> None:
    resource = await terminal_owner.create()
    rid = str(resource["resource_id"])
    ref = ThreadRef(SESSION_A, THREAD_A)
    detached = await terminal_owner.command(rid, action="detach", expected_revision=1, thread=ref)
    terminal_owner.now += timedelta(seconds=1800)
    owner = terminal_owner.owner
    assert owner is not None
    entered, release = revision_barrier()
    first_task = asyncio.create_task(
        terminal_owner.command(rid, action="attach", expected_revision=detached["owner_revision"], thread=ref)
        if first == "attach"
        else owner.sweep_orphans()
    )
    await asyncio.wait_for(entered.wait(), 5)
    second_task = asyncio.create_task(
        owner.sweep_orphans()
        if first == "attach"
        else terminal_owner.command(rid, action="attach", expected_revision=detached["owner_revision"], thread=ref)
    )
    try:
        await asyncio.sleep(0)
        assert owner._resource_lock(rid).locked()
        assert not second_task.done()
    finally:
        release.set()
        outcomes = await asyncio.gather(first_task, second_task, return_exceptions=True)
    attached = outcomes[0] if first == "attach" else outcomes[1]
    reclaimed = outcomes[1] if first == "attach" else outcomes[0]
    current = await owner.get_resource(rid)
    assert current["source_thread"] == resource["source_thread"]
    assert current["owner_revision"] == 3
    assert current["reclaim_at"] is None
    if first == "attach":
        assert isinstance(attached, dict)
        assert reclaimed == []
        assert current["thread_associations"] == [{"session_id": SESSION_A, "thread_id": THREAD_A}]
        assert current["status"] == "running"
        assert terminal_owner.transport.deleted == []
    else:
        assert isinstance(attached, ResourceConflict)
        assert "已删除" in str(attached)
        assert isinstance(reclaimed, list) and len(reclaimed) == 1
        assert reclaimed[0]["status"] == "deleted"
        assert current["thread_associations"] == []
        assert current["status"] == "deleted"
        assert terminal_owner.transport.deleted == [rid]
    assert terminal_owner.transport.creates == 1
    assert terminal_owner.leases.leases_for_resource(rid) == []


@pytest.mark.asyncio
async def test_due_orphan_reclaim_waits_for_real_active_lease_then_converges(
    terminal_owner: TerminalOwnerFixture,
) -> None:
    resource = await terminal_owner.create()
    rid = str(resource["resource_id"])
    detached = await terminal_owner.command(
        rid, action="detach", expected_revision=1, thread=ThreadRef(SESSION_A, THREAD_A),
    )
    lease = terminal_owner.leases.acquire_operation(
        resource_id=rid, holder_id="actual-orphan-holder", operation_id="actual-operation",
        holder_session_id=SESSION_A, holder_thread_id=THREAD_A,
    )
    terminal_owner.now += timedelta(seconds=1800)
    owner = terminal_owner.owner
    assert owner is not None
    assert await owner.sweep_orphans() == []
    current = await owner.get_resource(rid)
    assert current["reclaim_at"] == detached["reclaim_at"]
    assert current["thread_associations"] == []
    assert current["status"] == "running"
    assert terminal_owner.leases.get_lease(lease.lease_id).status == "active"
    assert terminal_owner.transport.deleted == []
    terminal_owner.leases.release(lease.lease_id)
    reclaimed = await owner.sweep_orphans()
    assert len(reclaimed) == 1 and reclaimed[0]["status"] == "deleted"
    assert await owner.sweep_orphans() == []
    assert terminal_owner.transport.deleted == [rid]
    assert terminal_owner.transport.creates == 1
    assert terminal_owner.leases.leases_for_resource(rid) == []


@pytest.mark.asyncio
async def test_fork_commit_receipt_survives_recover_and_later_detach_without_second_attach(terminal_owner: TerminalOwnerFixture) -> None:
    resource = await terminal_owner.create(scope="workspace")
    rid = resource["resource_id"]
    target = ThreadRef(SESSION_B, THREAD_B)
    attached, receipt = await terminal_owner.owner.attach_for_fork(rid, creation_key="fork-cold-commit", expected_revision=1, thread=target)
    assert attached["owner_revision"] == 2 and receipt.state == "committed" and receipt.committed_revision == 2
    terminal_owner.restart()
    cold, historical = await terminal_owner.owner.attach_for_fork(rid, creation_key="fork-cold-commit", expected_revision=1, thread=target)
    assert cold["owner_revision"] == 3 and historical == receipt
    assert terminal_owner.leases.get_lease(receipt.lease_id).status == "released"
    detached = await terminal_owner.command(rid, action="detach", expected_revision=3, thread=target)
    replayed, replay_receipt = await terminal_owner.owner.attach_for_fork(rid, creation_key="fork-cold-commit", expected_revision=1, thread=target)
    assert replayed["owner_revision"] == detached["owner_revision"] == 4
    assert target not in terminal_owner.owner._store.get(rid).thread_associations
    assert replay_receipt == receipt and terminal_owner.transport.creates == 1


@pytest.mark.asyncio
async def test_fork_dispatching_marker_does_not_replay_after_lost_transport_receipt(
    terminal_owner: TerminalOwnerFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    resource = await terminal_owner.create(scope="workspace")
    rid = resource["resource_id"]
    target = ThreadRef(SESSION_B, THREAD_B)
    original = terminal_owner.transport.sync_owner_revision
    calls = 0

    async def sync_then_lose(resource_id: str, revision: int, *, for_stop: bool, **revision_options: object) -> None:
        nonlocal calls
        calls += 1
        await original(resource_id, revision, for_stop=for_stop, **revision_options)
        raise ConnectionError("传输已更新但响应丢失")

    monkeypatch.setattr(terminal_owner.transport, "sync_owner_revision", sync_then_lose)
    current, receipt = await terminal_owner.owner.attach_for_fork(rid, creation_key="fork-lost-response", expected_revision=1, thread=target)
    assert receipt.state == "dispatching" and receipt.committed_revision is None
    assert current["owner_revision"] == 2 and current["reconciliation_status"] == "unknown"
    assert target not in terminal_owner.owner._store.get(rid).thread_associations
    replay, repeated = await terminal_owner.owner.attach_for_fork(rid, creation_key="fork-lost-response", expected_revision=1, thread=target)
    assert calls == 1 and replay["owner_revision"] == 2 and repeated == receipt
    monkeypatch.setattr(terminal_owner.transport, "sync_owner_revision", original)
    terminal_owner.restart()
    cold, repeated_cold = await terminal_owner.owner.attach_for_fork(rid, creation_key="fork-lost-response", expected_revision=1, thread=target)
    assert cold["owner_revision"] == 3 and repeated_cold == receipt
    assert cold["reconciliation_status"] == "unknown"
    assert target not in terminal_owner.owner._store.get(rid).thread_associations
    assert terminal_owner.transport.creates == 1


async def test_resource_changes_follow_committed_owner_records_without_read_feedback(
    terminal_owner: TerminalOwnerFixture,
) -> None:
    owner = terminal_owner.owner
    changes = owner.changes()
    assert await anext(changes) is None
    created = await terminal_owner.create(scope="workspace")
    assert await asyncio.wait_for(anext(changes), 0.5) == frozenset({created["resource_id"]})
    # 查询相同事实不能自己制造下一轮失效通知。
    await owner.list_resources()
    waiting = asyncio.create_task(anext(changes))
    done, _ = await asyncio.wait((waiting,), timeout=0.03)
    assert not done
    record = owner._store.get(created["resource_id"])
    record.title = "已修改标题"
    await owner._store.save(record)
    assert await asyncio.wait_for(waiting, 0.5) == frozenset({created["resource_id"]})
    await changes.aclose()
    assert not owner._observations.subscriber_ids


async def test_selected_reads_only_request_selected_summaries_and_keep_missing_resource_unknown(
    terminal_owner: TerminalOwnerFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = await terminal_owner.create(scope="workspace")
    second = await terminal_owner.create(scope="workspace")
    selected = frozenset({first["resource_id"]})
    calls: list[frozenset[str] | None] = []
    listing = terminal_owner.transport.list_resources

    async def read(*, resource_ids: frozenset[str] | None = None):
        calls.append(resource_ids)
        return await listing(resource_ids=resource_ids)

    def forbid_full_record_scan():
        raise AssertionError("局部观察不能复制整份 owner 资源记录")

    monkeypatch.setattr(terminal_owner.transport, "list_resources", read)
    monkeypatch.setattr(terminal_owner.owner._store, "all", forbid_full_record_scan)
    detail = await terminal_owner.owner.get_resource(first["resource_id"], include_output=False)
    assert detail["resource_id"] == first["resource_id"] and "buffer" not in detail
    rows = await terminal_owner.owner.list_resources(resource_ids=selected)
    assert [row["resource_id"] for row in rows] == [first["resource_id"]]
    assert calls == [selected, selected]
    assert terminal_owner.owner._store.get(second["resource_id"]).status == "running"
    del terminal_owner.transport.records[first["resource_id"]]
    missing = await terminal_owner.owner.get_resource(first["resource_id"], include_output=False)
    assert missing["reconciliation_status"] == "unknown"
    assert missing["status"] != "deleted"


async def test_runtime_disconnect_invalidates_resource_view_and_keeps_original_error(
    terminal_owner: TerminalOwnerFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    disconnected = asyncio.Event()
    failure = ConnectionError("终端插件连接已断开")

    async def runtime_changes() -> AsyncIterator[None]:
        yield None
        await disconnected.wait()
        raise failure

    monkeypatch.setattr(terminal_owner.transport, "changes", runtime_changes)
    owner = terminal_owner.owner
    changes, runtime = owner.changes(), owner.runtime_changes()
    try:
        await anext(changes)
        await anext(runtime)
        await anext(changes)
        disconnected.set()
        with pytest.raises(ConnectionError) as caught:
            await anext(runtime)
        assert caught.value is failure
        assert await asyncio.wait_for(anext(changes), 0.5) is None
    finally:
        await runtime.aclose()
        await changes.aclose()
    assert not owner._observations.subscriber_ids


async def test_unconnected_runtime_retries_do_not_invalidate_resources(
    terminal_owner: TerminalOwnerFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    failure = ConnectionError("插件未启用")

    async def unavailable() -> AsyncIterator[None]:
        raise failure
        yield None

    monkeypatch.setattr(terminal_owner.transport, "changes", unavailable)
    owner = terminal_owner.owner
    changes = owner.changes()
    await anext(changes)
    waiting = asyncio.create_task(anext(changes))
    try:
        for _ in range(3):
            with pytest.raises(ConnectionError) as caught:
                await anext(owner.runtime_changes())
            assert caught.value is failure
        done, _ = await asyncio.wait((waiting,), timeout=0.03)
        assert not done
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        await changes.aclose()


async def test_resource_notifications_merge_ids_and_overflow_to_scope(
    terminal_owner: TerminalOwnerFixture,
) -> None:
    owner = terminal_owner.owner
    changes = owner.changes()
    try:
        assert await anext(changes) is None
        owner.notify_changed(frozenset({"a"}))
        owner.notify_changed(frozenset({"b"}))
        assert await anext(changes) == frozenset({"a", "b"})
        for index in range(70):
            owner.notify_changed(frozenset({str(index)}))
        assert await anext(changes) is None
    finally:
        await changes.aclose()
