"""列表网络等待不能占住资源锁，迟到清单不能覆盖已提交变化。"""

from __future__ import annotations

import asyncio
import os

import pytest

from app.services.business.workspace_resources.owner import ResourceConflict
from tests.support.resource_owners.browser import BrowserOwnerFixture
from tests.support.resource_owners.terminal import TerminalOwnerFixture
from tests.unit.services.business.test_workspace_resource_command_deadline import (
    advance_clock as advance_clock,  # noqa: PLC0414
)
from tests.unit.services.business.test_workspace_resource_locking import (
    bundle as bundle,  # noqa: PLC0414
)


@pytest.mark.parametrize("entry", ["detail", "list"])
async def test_unchanged_observations_skip_disk_writes_but_publish_real_changes(
    bundle: TerminalOwnerFixture | BrowserOwnerFixture, monkeypatch: pytest.MonkeyPatch,
    entry: str,
) -> None:
    owner = bundle.owner
    assert owner is not None
    resource = await bundle.create()
    rid = str(resource["resource_id"])
    original_fsync = os.fsync
    writes: list[int] = []

    def fsync(fd: int) -> None:
        writes.append(fd)
        original_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)

    async def observe() -> dict[str, object]:
        if entry == "detail":
            return await owner.get_resource(rid)
        return next(row for row in await owner.list_resources() if row["resource_id"] == rid)

    before = owner._store.path.read_bytes()
    for _ in range(3):
        assert (await observe())["status"] == "running"
    assert writes == [], "相同运行观察不应重复fsync整个owner快照或lease账本"
    assert owner._store.path.read_bytes() == before

    await bundle.transport.stop_resource(rid)
    stopped = "terminated" if isinstance(bundle, TerminalOwnerFixture) else "closed"
    assert (await observe())["status"] == stopped
    assert writes, "真实终态必须持久化，不能只更新内存投影"
    assert owner._store.path.read_bytes() != before
    cold = type(owner._store)(workspace_root=bundle.root, workspace_id=owner.workspace_id, kind=owner.kind)
    restored = cold.get(rid)
    assert restored is not None and restored.status == stopped
    writes.clear()
    assert (await observe())["status"] == stopped
    assert writes == []


async def test_retention_filter_reads_only_matching_runtime_resources(
    bundle: TerminalOwnerFixture | BrowserOwnerFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = bundle.owner
    assert owner is not None
    await bundle.create()
    retained = await bundle.create(scope="workspace")
    resource_id = str(retained["resource_id"])
    calls = []
    original = bundle.transport.list_resources

    async def list_receipt(*, resource_ids: frozenset[str] | None = None) -> list[dict[str, object]]:
        calls.append(resource_ids)
        return await original(resource_ids=resource_ids)

    monkeypatch.setattr(bundle.transport, "list_resources", list_receipt)
    listed = await owner.list_resources(retention_scope="workspace")
    assert calls == [frozenset({resource_id})]
    assert [item["resource_id"] for item in listed] == [resource_id]
    assert listed[0]["transport_owner_revision"] == retained["transport_owner_revision"]


async def test_slow_list_keeps_independent_queries_available(
    bundle: TerminalOwnerFixture | BrowserOwnerFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = bundle.owner
    first, peer = await bundle.create(), await bundle.create()
    entered, release = asyncio.Event(), asyncio.Event()
    original = bundle.transport.list_resources
    held = False

    async def list_receipt(**query) -> list[dict[str, object]]:
        nonlocal held
        receipt = await original(**query)
        if not held:
            held = True
            entered.set()
            await release.wait()
        return receipt

    monkeypatch.setattr(bundle.transport, "list_resources", list_receipt)
    listing = asyncio.create_task(owner.list_resources())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        current = await asyncio.wait_for(owner.get_resource(str(peer["resource_id"])), 2)
        assert current["owner_revision"] == 1 and current["reconciliation_status"] == "verified"
        assert not listing.done()
        release.set()
        result = await asyncio.wait_for(listing, 2)
        assert {item["resource_id"] for item in result} == {first["resource_id"], peer["resource_id"]}
        assert all(item["status"] == "running" and item["owner_revision"] == 1 for item in result)
    finally:
        release.set()
        await asyncio.gather(listing, return_exceptions=True)


@pytest.mark.parametrize("action", ["promote", "stop"])
async def test_late_list_cannot_replace_a_committed_command(
    bundle: TerminalOwnerFixture | BrowserOwnerFixture, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    owner = bundle.owner
    peer = await bundle.create()
    resource = await bundle.create()
    rid = str(resource["resource_id"])
    entered, release = asyncio.Event(), asyncio.Event()
    original = bundle.transport.list_resources

    async def list_receipt(**query) -> list[dict[str, object]]:
        receipt = await original(**query)
        entered.set()
        await release.wait()
        return receipt

    monkeypatch.setattr(bundle.transport, "list_resources", list_receipt)
    await bundle.transport.stop_resource(str(peer["resource_id"]))
    listing = asyncio.create_task(owner.list_resources())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        committed = await asyncio.wait_for(bundle.command(rid, action=action, expected_revision=1), 2)
        before = owner._store.path.read_bytes()
        ledger = bundle.leases._state_path.read_bytes()
        release.set()
        with pytest.raises(ResourceConflict, match="列表读取期间状态已改变"):
            await asyncio.wait_for(listing, 2)
        assert owner._store.path.read_bytes() == before
        assert bundle.leases._state_path.read_bytes() == ledger
        assert committed["owner_revision"] == owner._store.get(rid).owner_revision == 2
        assert owner._store.get(rid).status == committed["status"]
        assert bundle.leases.leases_for_resource(rid) == []
    finally:
        release.set()
        await asyncio.gather(listing, return_exceptions=True)


async def test_late_list_cannot_replace_a_same_revision_external_observation(
    bundle: TerminalOwnerFixture | BrowserOwnerFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = bundle.owner
    resource = await bundle.create()
    rid = str(resource["resource_id"])
    entered, release = asyncio.Event(), asyncio.Event()
    original = bundle.transport.list_resources
    held = False

    async def list_receipt(**query) -> list[dict[str, object]]:
        nonlocal held
        receipt = await original(**query)
        if not held:
            held = True
            entered.set()
            await release.wait()
        return receipt

    monkeypatch.setattr(bundle.transport, "list_resources", list_receipt)
    listing = asyncio.create_task(owner.list_resources())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        # 外部退出不推进Python owner版本，真实查询负责观察并持久发布终态。
        await bundle.transport.stop_resource(rid)
        observed = await asyncio.wait_for(owner.get_resource(rid), 2)
        assert observed["owner_revision"] == 1
        assert observed["status"] == ("terminated" if isinstance(bundle, TerminalOwnerFixture) else "closed")
        before = owner._store.path.read_bytes()
        ledger = bundle.leases._state_path.read_bytes()
        release.set()
        with pytest.raises(ResourceConflict, match="列表读取期间状态已改变"):
            await asyncio.wait_for(listing, 2)
        assert owner._store.path.read_bytes() == before
        assert bundle.leases._state_path.read_bytes() == ledger
        assert owner._store.get(rid).status == observed["status"]
    finally:
        release.set()
        await asyncio.gather(listing, return_exceptions=True)


async def test_cancelled_list_preserves_records_and_independent_commands(
    bundle: TerminalOwnerFixture | BrowserOwnerFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = bundle.owner
    resource = await bundle.create()
    rid = str(resource["resource_id"])
    entered = asyncio.Event()
    original = bundle.transport.list_resources
    before = owner._store.path.read_bytes()
    ledger = bundle.leases._state_path.read_bytes()

    async def list_receipt(**query) -> list[dict[str, object]]:
        await original(**query)
        entered.set()
        await asyncio.Event().wait()
        raise AssertionError("已取消的清单不能返回")

    monkeypatch.setattr(bundle.transport, "list_resources", list_receipt)
    listing = asyncio.create_task(owner.list_resources())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        listing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await listing
        assert owner._store.path.read_bytes() == before
        assert bundle.leases._state_path.read_bytes() == ledger
        result = await asyncio.wait_for(bundle.command(rid, action="stop", expected_revision=1), 2)
        assert result["owner_revision"] == 2 and result["reconciliation_status"] == "verified"
    finally:
        listing.cancel()
        await asyncio.gather(listing, return_exceptions=True)


@pytest.mark.parametrize("stage", ["prepare", "recovery", "receipt", "lock"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_list_total_deadline_or_cancel_drains_only_its_waiter(
    bundle: TerminalOwnerFixture | BrowserOwnerFixture, monkeypatch: pytest.MonkeyPatch,
    advance_clock, stage: str, cancel: bool,
) -> None:
    owner = bundle.owner
    await bundle.create()
    await bundle.create()
    rid, peer = (record.resource_id for record in owner._store.all())
    before = owner._store.path.read_bytes()
    ledger = bundle.leases._state_path.read_bytes()
    recover, transport_list = owner.recover, bundle.transport.list_resources
    entered, release = asyncio.Event(), asyncio.Event()
    lock = owner._resource_lock(rid)
    acquired = False

    def is_listing() -> bool:
        return asyncio.current_task().get_name() == "list-under-test"

    async def recovering(resource_ids=None):
        selected = tuple(resource_ids) if resource_ids is not None else None
        if is_listing() and ((stage == "prepare" and selected == ())
                             or (stage == "recovery" and selected)):
            entered.set()
            await release.wait()
        await recover(selected)

    async def receiving(**query):
        nonlocal acquired
        result = await transport_list(**query)
        if is_listing() and stage in {"receipt", "lock"}:
            if stage == "lock":
                await lock.acquire()
                acquired = True
            entered.set()
            if stage == "receipt":
                await release.wait()
        return result

    monkeypatch.setattr(owner, "recover", recovering)
    monkeypatch.setattr(bundle.transport, "list_resources", receiving)
    pending = asyncio.create_task(owner.list_resources(), name="list-under-test")
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if cancel:
            pending.cancel("caller-cancelled-list")
            with pytest.raises(asyncio.CancelledError, match="caller-cancelled-list"):
                await pending
        else:
            advance_clock(31)
            with pytest.raises(TimeoutError, match="列表等待超过 30 秒") as caught:
                await asyncio.wait_for(asyncio.shield(pending), 1)
            assert owner.workspace_id in str(caught.value)
            assert str(bundle.root) not in str(caught.value)
        assert owner._store.path.read_bytes() == before
        assert bundle.leases._state_path.read_bytes() == ledger
        healthy = await asyncio.wait_for(owner.get_resource(peer), 2)
        assert healthy["status"] == "running" and healthy["owner_revision"] == 1
        assert not bundle.transport.deleted
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        release.set()
        if acquired:
            lock.release()
    await asyncio.sleep(0)
    assert owner._store.get(rid).status == "running"
    assert not bundle.leases.leases_for_resource(rid)


async def test_list_recovery_and_receipt_share_one_deadline(
    bundle: TerminalOwnerFixture | BrowserOwnerFixture, monkeypatch: pytest.MonkeyPatch,
    advance_clock,
) -> None:
    owner = bundle.owner
    await bundle.create()
    recover = owner.recover
    entered, release = asyncio.Event(), asyncio.Event()
    before = owner._store.path.read_bytes()
    calls = 0

    async def recovering(resource_ids=None):
        nonlocal calls
        await recover(resource_ids)
        calls += 1
        if calls == 1:
            advance_clock(20)

    async def receiving(**query):
        entered.set()
        await release.wait()
        raise AssertionError("到期后不应返回清单")

    monkeypatch.setattr(owner, "recover", recovering)
    monkeypatch.setattr(bundle.transport, "list_resources", receiving)
    pending = asyncio.create_task(owner.list_resources())
    try:
        await asyncio.wait_for(entered.wait(), 60)
        assert calls == 2
        advance_clock(11)
        with pytest.raises(TimeoutError, match="列表等待超过 30 秒"):
            await asyncio.wait_for(asyncio.shield(pending), 1)
        assert owner._store.path.read_bytes() == before
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        release.set()


async def test_list_preserves_the_transport_own_timeout(
    bundle: TerminalOwnerFixture | BrowserOwnerFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await bundle.create()
    failure = TimeoutError("原清单传输超时")

    async def failed_list(**query):
        raise failure

    monkeypatch.setattr(bundle.transport, "list_resources", failed_list)
    with pytest.raises(TimeoutError) as caught:
        await bundle.owner.list_resources()
    assert caught.value is failure


@pytest.mark.parametrize("interrupt", ["cancel", "timeout", "conflict"])
async def test_interrupted_list_keeps_committed_batches_without_publishing_pending_batch(
    bundle: TerminalOwnerFixture | BrowserOwnerFixture, monkeypatch: pytest.MonkeyPatch, advance_clock, interrupt: str,
) -> None:
    owner = bundle.owner
    resources = [await bundle.create() for _ in range(33)]
    first, last = str(resources[0]["resource_id"]), str(resources[-1]["resource_id"])
    for resource in resources:
        await bundle.transport.stop_resource(str(resource["resource_id"]))
    # 最后一项保持运行，用真实命令制造迟到清单冲突；取消场景等待它的原锁。
    bundle.transport.records[last]["status"] = "running"
    entered, release = asyncio.Event(), asyncio.Event()
    original = bundle.transport.list_resources

    async def receiving(**query):
        receipt = await original(**query)
        entered.set()
        await release.wait()
        return receipt

    monkeypatch.setattr(bundle.transport, "list_resources", receiving)
    pending = asyncio.create_task(owner.list_resources())
    lock = owner._resource_lock(last)
    locked = False
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if interrupt == "conflict":
            await bundle.command(last, action="promote", expected_revision=1)
        else:
            await lock.acquire()
            locked = True
        release.set()
        if interrupt != "conflict":
            async with asyncio.timeout(2):
                while bundle.leases.get(first).status != "stopped":
                    await asyncio.sleep(0.001)
            if interrupt == "cancel":
                pending.cancel("批间取消")
                with pytest.raises(asyncio.CancelledError, match="批间取消"):
                    await pending
            else:
                advance_clock(31)
                with pytest.raises(TimeoutError, match="列表等待超过 30 秒"):
                    await asyncio.wait_for(asyncio.shield(pending), 1)
        else:
            with pytest.raises(ResourceConflict, match="列表读取期间状态已改变"):
                await asyncio.wait_for(pending, 2)
        cold = type(owner._store)(workspace_root=bundle.root, workspace_id=owner.workspace_id, kind=owner.kind)
        ledger = type(bundle.leases)(state_path=bundle.leases._state_path)
        assert cold.get(first).status == ("terminated" if isinstance(bundle, TerminalOwnerFixture) else "closed")
        assert ledger.get(first).status == "stopped"
        assert cold.get(last).status == ledger.get(last).status == "running"
        assert cold.get(last).owner_revision == (2 if interrupt == "conflict" else 1)
    finally:
        release.set()
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        if locked:
            lock.release()
