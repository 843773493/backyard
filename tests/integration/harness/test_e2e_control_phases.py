"""真实 TCP 控制面逐条确认 phase，并隔离并发等待和失效连接。"""

from __future__ import annotations

import asyncio
import json
import os
import socket
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.support.e2e_control import runtime_ports
from tests.support.e2e_control.harness import E2ETestControlHarness
from tests.support.e2e_control.runtime_ports import ControlledClock, ControlledPhases


@pytest.fixture
def control(tmp_path: Path) -> Iterator[E2ETestControlHarness]:
    harness = E2ETestControlHarness(tmp_path)
    harness.start()
    try:
        yield harness
    finally:
        harness.close()


def test_reuse_respects_barriers_cancellation_and_loop_shutdown(
    control: E2ETestControlHarness, monkeypatch: pytest.MonkeyPatch,
) -> None:
    address = json.loads(control.environment["BACKYARD_E2E_TEST_CONTROL"])
    phases = ControlledPhases(address)
    clock = ControlledClock(address)
    writers: list[asyncio.StreamWriter] = []
    connect = asyncio.open_connection

    async def record(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        reader, writer = await connect(host, port)
        writers.append(writer)
        return reader, writer

    monkeypatch.setattr(asyncio, "open_connection", record)

    async def exercise() -> None:
        await phases.reached("a", "step", details={"i": 1})
        control.arm("a", "step")
        waiting = asyncio.create_task(phases.reached("a", "step", details={"i": 2}))
        await asyncio.to_thread(control.acknowledged, "a", "step", 5)
        assert len(writers) == 1
        await asyncio.wait_for(phases.reached("b", "other"), 5)
        assert len(writers) == 2
        assert not waiting.done()
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert writers[0].is_closing()
        control.release("a", "step")
        await phases.reached("b", "last")
        assert len(writers) == 2
        monkeypatch.setattr(runtime_ports, "os", SimpleNamespace(getpid=lambda: os.getpid() + 1))
        await phases.reached("child", "step")
        assert len(writers) == 3
        assert control.events[-1]["pid"] == os.getpid() + 1

    asyncio.run(exercise())
    assert all(writer.is_closing() for writer in writers)
    assert clock.monotonic_ns() == 0
    asyncio.run(phases.reached("c", "step"))
    assert len(writers) == 4
    assert writers[-1].is_closing()
    assert [event["operation_id"] for event in control.events] == ["a", "a", "b", "b", "child", "c"]
    assert [event["details"] for event in control.events[:2]] == [{"i": 1}, {"i": 2}]


async def test_lost_phase_receipt_is_never_replayed() -> None:
    requests = []

    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while line := await reader.readline():
                phase = json.loads(line)["phase"]
                requests.append(phase)
                if phase == "lost":
                    return
                writer.write(b'{"value":null}\n')
                await writer.drain()
                if phase == "new":
                    return
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(respond, "127.0.0.1", 0) as server:
        host, port = server.sockets[0].getsockname()
        phases = ControlledPhases({"host": host, "port": port, "token": "test"})
        await phases.reached("a", "first")
        with pytest.raises(ConnectionError):
            await phases.reached("a", "lost")
        await phases.reached("a", "new")
        assert requests == ["first", "lost", "new"]


def test_sync_ports_reuse_connections_but_read_current_values(
    control: E2ETestControlHarness, monkeypatch: pytest.MonkeyPatch,
) -> None:
    address = json.loads(control.environment["BACKYARD_E2E_TEST_CONTROL"])
    phases, clock = ControlledPhases(address), ControlledClock(address)
    connections = []
    connect = socket.create_connection

    def record(*args, **kwargs):
        client = connect(*args, **kwargs)
        connections.append(client)
        return client

    monkeypatch.setattr(socket, "create_connection", record)
    for i in range(3):
        assert clock.monotonic_ns() == i * 1_000_000_000
        control.advance_wait(1)
        phases.reached_sync("sync", "step", details={"i": i})
    assert [event["details"]["i"] for event in control.events] == [0, 1, 2]
    assert len(connections) == 2
