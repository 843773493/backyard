"""领域关闭失败不能跳过 Uvicorn 的监听、连接及 ASGI lifespan 收尾。"""

from __future__ import annotations

import asyncio
import signal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
import uvicorn

from app.runtime.http_server import ManagedHTTPServer


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch):
    draining = AsyncMock()
    monkeypatch.setattr(uvicorn.Server, "shutdown", draining)
    server = ManagedHTTPServer(uvicorn.Config("app.main:app"))
    server.started = True
    server.lifespan = SimpleNamespace(state={})
    return server, draining


@pytest.mark.parametrize("transport", ["request", "signal"])
async def test_exit_wakes_server_without_another_tick(server, transport: str) -> None:
    service, _ = server
    entered_tick = asyncio.Event()
    ticks: list[int] = []

    async def on_tick(counter: int) -> bool:
        ticks.append(counter)
        entered_tick.set()
        return service.should_exit

    service.on_tick = on_tick
    loop = asyncio.create_task(service.main_loop())
    try:
        await asyncio.wait_for(entered_tick.wait(), 2)
        if transport == "signal":
            service.handle_exit(signal.SIGINT, None)
            assert not service.force_exit
            service.handle_exit(signal.SIGINT, None)
            assert service.force_exit
        else:
            await service.request_process_shutdown()
        await asyncio.wait_for(loop, 2)
        assert ticks == [0]
    finally:
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)


@pytest.mark.parametrize("stop_during_lifespan", [False, True], ids=["loading-app", "starting-lifespan"])
async def test_startup_does_not_admit_new_work_after_exit_request(
    server, monkeypatch: pytest.MonkeyPatch, stop_during_lifespan: bool,
) -> None:
    service, draining = server
    service.started = False
    activate = AsyncMock()
    service.lifespan.state["after_http_startup"] = activate

    async def start_lifespan(*, sockets):
        service.handle_exit(signal.SIGTERM, None)
        service.started = True

    startup = AsyncMock(side_effect=start_lifespan)
    monkeypatch.setattr(uvicorn.Server, "startup", startup)
    if not stop_during_lifespan:
        service.handle_exit(signal.SIGTERM, None)

    await service.startup()
    assert service.http_startup_task is None
    activate.assert_not_awaited()
    if stop_during_lifespan:
        startup.assert_awaited_once()
        await service.shutdown()
        draining.assert_awaited_once()
    else:
        startup.assert_not_awaited()
        assert not service.started


async def test_shutdown_orders_domain_cleanup_before_http_drain(server) -> None:
    service, draining = server
    closing = AsyncMock()
    ordering = Mock()
    ordering.attach_mock(closing, "closing")
    ordering.attach_mock(draining, "draining")
    service.lifespan.state["before_http_shutdown"] = closing
    await service.shutdown()
    closing.assert_awaited_once_with()
    draining.assert_awaited_once_with(sockets=None)
    assert ordering.mock_calls == [call.closing(), call.draining(sockets=None)]


async def test_owner_failure_still_waits_for_started_initialization(server) -> None:
    service, draining = server
    finished = asyncio.Event()

    async def initialize() -> None:
        await asyncio.sleep(0)
        finished.set()

    service.http_startup_task = asyncio.create_task(initialize())
    original = RuntimeError("关闭失败")
    service.lifespan.state["before_http_shutdown"] = AsyncMock(side_effect=original)
    with pytest.raises(RuntimeError) as caught:
        await service.shutdown()
    assert caught.value is original
    assert finished.is_set()
    draining.assert_awaited_once_with(sockets=None)


@pytest.mark.parametrize("cancelled", [False, True], ids=["owner-failure", "cancelled"])
async def test_owner_failure_still_drains_and_preserves_original_error(server, cancelled: bool) -> None:
    service, draining = server
    original = asyncio.CancelledError() if cancelled else RuntimeError("Backend 退出未核实")
    service.lifespan.state["before_http_shutdown"] = AsyncMock(side_effect=original)
    sockets = []
    with pytest.raises(type(original)) as caught:
        await service.shutdown(sockets=sockets)
    assert caught.value is original
    draining.assert_awaited_once_with(sockets=sockets)


async def test_shutdown_keeps_both_owner_and_http_failures(server) -> None:
    service, draining = server
    owner_error, drain_error = RuntimeError("Backend 关闭失败"), OSError("监听关闭失败")
    service.lifespan.state["before_http_shutdown"] = AsyncMock(side_effect=owner_error)
    draining.side_effect = drain_error
    with pytest.raises(ExceptionGroup) as caught:
        await service.shutdown()
    assert caught.value.exceptions == (owner_error, drain_error)
    draining.assert_awaited_once_with(sockets=None)


@pytest.mark.parametrize("standalone", [False, True])
async def test_process_only_freezes_imports_before_lifespan(monkeypatch: pytest.MonkeyPatch, standalone: bool) -> None:
    events = []
    server = ManagedHTTPServer(uvicorn.Config("app.main:app"), freeze_imports=standalone)
    server.lifespan = SimpleNamespace(state={})
    monkeypatch.setattr("app.runtime.http_server.gc", SimpleNamespace(
        collect=lambda: events.append("collect"), freeze=lambda: events.append("freeze"),
    ))

    async def startup(*args, **kwargs):
        events.append("lifespan")

    monkeypatch.setattr(uvicorn.Server, "startup", startup)
    await server.startup()
    assert events == (["collect", "freeze", "lifespan"] if standalone else ["lifespan"])
