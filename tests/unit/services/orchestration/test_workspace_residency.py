from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from app.schemas.internal_v2.common import APIResponse
from app.services.infrastructure.config.workspace_plugins import (
    plugin_resource_kinds_for_usage,
)
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)
from app.services.orchestration.workspace_residency import (
    WORKSPACE_IDLE_RELEASE_SECONDS,
    WorkspaceRuntimeResidency,
)
from app.workspace_lifecycle import WorkspaceLifespan


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_workspace_idle_uses_real_activity_edges_and_monotonic_deadline() -> None:
    clock = _Clock()
    residency = WorkspaceRuntimeResidency(clock=clock)
    edges = []
    residency.add_listener(edges.append)

    assert residency.idle_release_due() is True
    residency.thread_lease_changed("ses_a", "thr_a", True)
    residency.thread_lease_changed("ses_a", "thr_a", True)
    assert residency.snapshot().active_thread_leases == 2
    assert residency.snapshot().activity_revision == 1

    clock.now = 900
    residency.thread_lease_changed("ses_a", "thr_a", False)
    assert residency.snapshot().active is True
    residency.thread_lease_changed("ses_a", "thr_a", False)
    idle_revision = residency.snapshot().activity_revision
    assert residency.snapshot().idle_seconds == 0
    assert residency.snapshot().gateway_active is True
    assert residency.idle_release_due(expected_revision=idle_revision) is False

    clock.now += WORKSPACE_IDLE_RELEASE_SECONDS - 1
    assert residency.idle_release_due(expected_revision=idle_revision) is False
    clock.now += 1
    assert residency.idle_release_due(expected_revision=idle_revision) is True
    assert residency.reconcile_idle().gateway_active is False
    assert residency.idle_release_due(expected_revision=idle_revision - 1) is False
    assert [(item.active, item.activity_revision) for item in edges] == [
        (True, 1),
        (False, 2),
    ]


def test_resource_lease_keeps_workspace_active_until_last_holder_releases() -> None:
    clock = _Clock()
    residency = WorkspaceRuntimeResidency(clock=clock)
    first = residency.acquire_resource("terminal session")
    second = residency.acquire_resource("browser session")
    assert residency.snapshot().active_resource_leases == 2

    clock.now = WORKSPACE_IDLE_RELEASE_SECONDS + 10
    first.release()
    assert residency.snapshot().active is True
    second.release()
    assert residency.snapshot().idle_seconds == 0
    assert residency.idle_release_due() is False

    clock.now += WORKSPACE_IDLE_RELEASE_SECONDS
    assert residency.idle_release_due() is True
    assert residency.reconcile_idle().gateway_active is False


def test_plugin_owner_filters_resource_kinds_before_workspace_handoff() -> None:
    assert plugin_resource_kinds_for_usage(frozenset({"terminal", "browser_context", "unrelated"})) == {
        "terminal", "browser_context",
    }


def test_persisted_terminal_and_browser_only_retain_matching_dependencies(tmp_path) -> None:
    clock = _Clock()
    residency = WorkspaceRuntimeResidency(clock=clock, idle_timeout_seconds=30)
    ledger = ExternalResourceLeaseLedger(state_path=tmp_path / ".bkyd" / "resources.sqlite")

    unregister = ledger.add_activity_listener(residency.set_active_kinds)
    with residency.acquire_resource("打开终端"):
        assert residency.snapshot().gateway_active
    ledger.register_external(resource_id="terminal-persistent", kind="terminal", lifetime_scope="workspace")
    ledger.register_external(resource_id="browser-persistent", kind="browser_context", lifetime_scope="workspace")
    operation = ledger.acquire_operation(
        resource_id="terminal-persistent", holder_id="turn", operation_id="resize", lease_id="resize-lease",
    )

    clock.now = 300
    snapshot = residency.reconcile_idle()
    assert not snapshot.gateway_active
    assert snapshot.active_kinds == {"terminal", "browser_context"}
    ledger.update_external_state(resource_id="terminal-persistent", lifetime_scope="workspace", status="stopped")
    assert residency.snapshot().activity_revision == snapshot.activity_revision
    ledger.update_external_state(resource_id="browser-persistent", lifetime_scope="workspace", status="stopped")
    assert residency.snapshot().active_kinds == {"terminal"}
    assert residency.snapshot().activity_revision == snapshot.activity_revision + 1
    ledger.release(operation.lease_id)
    assert not residency.snapshot().active_kinds
    assert residency.idle_release_due()
    unregister()


def test_resource_reactivation_at_idle_deadline_prevents_stale_release() -> None:
    clock = _Clock()
    residency = WorkspaceRuntimeResidency(clock=clock)
    edges = []
    residency.add_listener(edges.append)

    first = residency.acquire_resource("git observation")
    first.release()
    deadline_revision = residency.snapshot().activity_revision
    clock.now += WORKSPACE_IDLE_RELEASE_SECONDS
    assert residency.idle_release_due(expected_revision=deadline_revision)

    # 从检查到期到复核休眠之间可能出现新持有者，必须以当前持有状态为准。
    second = residency.acquire_resource("git observation resumed")
    snapshot = residency.reconcile_idle()
    assert snapshot.active is True
    assert snapshot.gateway_active is True
    assert snapshot.active_resource_leases == 1
    assert residency.idle_release_due() is False

    second.release()
    assert residency.snapshot().idle_seconds == 0
    assert [edge.active for edge in edges] == [True]


def test_releasing_unregistered_thread_lease_fails_loudly() -> None:
    residency = WorkspaceRuntimeResidency(clock=lambda: 0.0)
    with pytest.raises(RuntimeError, match="未登记的 Thread lease"):
        residency.thread_lease_changed("ses_a", "thr_a", False)


@pytest.mark.asyncio
async def test_gateway_handoff_retries_latest_revision_with_backend_generation(monkeypatch) -> None:
    clock = _Clock()
    residency = WorkspaceRuntimeResidency(clock=clock, idle_timeout_seconds=30)
    residency.thread_lease_changed("ses_a", "thr_a", True)
    wakeup = asyncio.Event()
    calls: list[dict[str, object]] = []

    class _Requests:
        async def request(self, call, path, **kwargs):
            calls.append({"call": call, "path": path, **kwargs})
            if len(calls) == 1:
                residency.thread_lease_changed("ses_a", "thr_a", False)
                clock.now += 30
                residency.reconcile_idle()
                wakeup.set()
                raise ConnectionError("测试断连")
            request_id = kwargs["request_id"]
            response = httpx.Response(
                200,
                json=APIResponse[bool](data=True, request_id=request_id).model_dump(mode="json"),
                request=httpx.Request("POST", "http://gateway.test/activity"),
            )
            return response, request_id

    monkeypatch.setenv("BACKYARD_BACKEND_GENERATION", "backend-generation-current")
    lifespan = object.__new__(WorkspaceLifespan)
    lifespan.container = SimpleNamespace(
        workspace_id="01a00000-0000-7000-8000-000000000001",
        workspace_residency=residency,
        config_service=SimpleNamespace(gateway_requests=_Requests()),
    )
    lifespan._activity_delivery_task = None
    lifespan._activity_delivered_revision = -1
    lifespan._activity_delivery_wakeup = wakeup

    await lifespan._deliver_workspace_activity()

    assert [call["json_body"] for call in calls] == [
        {"activity_revision": 1, "active": True},
        {"activity_revision": 2, "active": False},
    ]
    for call in calls:
        assert call["call"].value[0] == "POST"
        assert call["path"] == (
            "/api/internal/service-plugins/workspaces/"
            "01a00000-0000-7000-8000-000000000001/activity"
        )
        assert call["target_headers"] == {
            "X-Backyard-Backend-Generation": "backend-generation-current",
        }
    assert lifespan._activity_delivered_revision == 2


@pytest.mark.asyncio
async def test_workspace_idle_deadline_reconciles_without_an_external_wakeup() -> None:
    residency = WorkspaceRuntimeResidency(idle_timeout_seconds=0.02)
    lease = residency.acquire_resource("short-lived observation")
    lease.release()
    lifespan = object.__new__(WorkspaceLifespan)
    lifespan.container = SimpleNamespace(workspace_residency=residency)
    lifespan._idle_wakeup = asyncio.Event()

    task = asyncio.create_task(lifespan._watch_workspace_idle())
    try:
        async with asyncio.timeout(1):
            while residency.snapshot().gateway_active:
                await asyncio.sleep(0.005)
        assert residency.snapshot().active is False
        assert residency.snapshot().gateway_active is False
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_external_resource_owner_changes_wake_workspace_residency(tmp_path) -> None:
    clock = _Clock()
    residency = WorkspaceRuntimeResidency(clock=clock, idle_timeout_seconds=30)
    ledger = ExternalResourceLeaseLedger(state_path=tmp_path / ".bkyd" / "resources.sqlite")
    lifespan = object.__new__(WorkspaceLifespan)
    lifespan.container = SimpleNamespace(
        workspace_residency=residency,
        external_resource_leases=ledger,
    )
    lifespan._loop = asyncio.get_running_loop()
    lifespan._maintenance_scope = SimpleNamespace(state="open")

    unregister = ledger.add_activity_listener(lifespan._on_external_resource_activity)
    terminal = asyncio.create_task(residency.wait_until_active("terminal"))
    browser = asyncio.create_task(residency.wait_until_active("browser_context"))
    try:
        ledger.register_external(resource_id="terminal-persistent", kind="terminal", lifetime_scope="workspace")
        await asyncio.wait_for(terminal, 1)
        assert not browser.done()
        assert residency.snapshot().active_kinds == {"terminal"}
        assert not residency.snapshot().gateway_active

        ledger.register_external(resource_id="browser-persistent", kind="browser_context", lifetime_scope="workspace")
        await asyncio.wait_for(browser, 1)
        assert residency.snapshot().active_kinds == {"terminal", "browser_context"}
        ledger.update_external_state(resource_id="terminal-persistent", lifetime_scope="workspace", status="stopped")
        await asyncio.sleep(0)
        assert residency.snapshot().active_kinds == {"browser_context"}
        ledger.update_external_state(resource_id="browser-persistent", lifetime_scope="workspace", status="stopped")
        await asyncio.sleep(0)
        assert not residency.snapshot().active_kinds
        assert residency.idle_release_due()
    finally:
        unregister()
        for observer in (terminal, browser):
            observer.cancel()
        await asyncio.gather(terminal, browser, return_exceptions=True)
