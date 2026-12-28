"""显式控制地址的 ID、phase 和时钟端口；导入时不绑定应用或读取环境。"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import weakref
from collections.abc import AsyncGenerator, Awaitable, Mapping
from datetime import datetime
from typing import cast

from tests.support.e2e_control.harness import ControlConnection


async def _connection(
    address: dict[str, object],
) -> AsyncGenerator[tuple[asyncio.StreamReader, asyncio.StreamWriter], None]:
    # 事件循环 shutdown_asyncgens 时也会关闭尚未借出的空闲连接。
    reader, writer = await asyncio.open_connection(cast(str, address["host"]), cast(int, address["port"]))
    try:
        while True:
            yield reader, writer
    finally:
        writer.close()
        await writer.wait_closed()


async def _request(
    address: dict[str, object], payload: dict[str, object], local: threading.local | None = None,
) -> object:
    owner = os.getpid(), weakref.ref(asyncio.get_running_loop())
    # 先取走再等待，阻塞中的 barrier 不得占住其他请求的通道。
    idle = vars(local).pop("idle", None) if local is not None else None
    connection = idle[1] if idle and idle[0] == owner else _connection(address)
    try:
        reader, writer = await anext(connection)
        writer.write(json.dumps({**payload, "token": address["token"], "pid": owner[0]}).encode() + b"\n")
        await writer.drain()
        line = await reader.readline()
        if not line:
            raise ConnectionError("外置 test control 未返回回执")
        result = json.loads(line)
        if "error" in result:
            raise RuntimeError(result["error"])
        value = result["value"]
    except BaseException:
        # 对端可能已记录 phase，取消或断线都关闭本次连接且不重发。
        await connection.aclose()
        raise
    if local is not None and not hasattr(local, "idle"):
        local.idle = owner, connection
    else:
        await connection.aclose()
    return value


def _sync_request(
    address: dict[str, object], payload: dict[str, object], local: threading.local,
) -> object:
    connection: ControlConnection | None = getattr(local, "connection", None)
    if connection is None or connection.pid != os.getpid():
        connection = local.connection = ControlConnection(address, 1200 if payload["action"] == "phase" else 30)
    try:
        return connection.request(payload)
    except BaseException:
        # 服务端可能已分配序号或受理屏障。丢失回执时关闭本条连接，不重发。
        del local.connection
        connection.close()
        raise


class ControlledIdentifiers:
    def __init__(self, address: dict[str, object]) -> None:
        self._address = address
        self._local = threading.local()

    def create(self, *, namespace: str, epoch_ms: int | None) -> str:
        payload = {"action": "identifier", "namespace": namespace, "epoch_ms": epoch_ms}
        if namespace.startswith("model_call/"):
            from app.core.execution_admission_context import current_execution_admission

            if admission := current_execution_admission():
                payload["origin"] = admission.execution_origin
        return cast(str, _sync_request(self._address, payload, self._local))


class ControlledPhases:
    def __init__(self, address: dict[str, object]) -> None:
        self._address = address
        self._local = threading.local()

    async def reached(
        self, operation_id: str, phase: str, *, details: Mapping[str, object] | None = None,
    ) -> None:
        payload = {"action": "phase", "operation_id": operation_id, "phase": phase, "details": details}
        await _request(self._address, payload, self._local)

    def reached_sync(
        self, operation_id: str, phase: str, *, details: Mapping[str, object] | None = None,
    ) -> None:
        payload = {"action": "phase", "operation_id": operation_id, "phase": phase, "details": details}
        _sync_request(self._address, payload, self._local)


class ControlledClock:
    def __init__(self, address: dict[str, object]) -> None:
        self._address = address
        self._local = threading.local()

    def _snapshot(self) -> dict[str, object]:
        return cast(dict[str, object], _sync_request(self._address, {"action": "clock"}, self._local))

    @property
    def origin_id(self) -> str:
        return cast(str, self._snapshot()["origin"])

    def monotonic_ns(self) -> int:
        return cast(int, self._snapshot()["wait_ns"])

    def utc_now(self) -> datetime:
        return datetime.fromisoformat(cast(str, self._snapshot()["wait_utc"]))

    def residency(self) -> float:
        return cast(float, self._snapshot()["residency_seconds"])


class ControlledDeadlineTimer:
    def __init__(self, address: dict[str, object], clock: ControlledClock) -> None:
        self._address = address
        self._clock = clock

    async def wait(self, signal: Awaitable[object], timeout: float | None) -> None:
        if timeout is None:
            await signal
            return
        snapshot = self._clock._snapshot()
        notified = asyncio.ensure_future(signal)
        expired = asyncio.create_task(_request(self._address, {"action": "deadline", "origin": snapshot["origin"], "deadline_ns": cast(int, snapshot["wait_ns"]) + int(timeout * 1_000_000_000)}))
        try:
            done, _pending = await asyncio.wait((notified, expired), return_when=asyncio.FIRST_COMPLETED)
            if notified in done:
                await notified
            else:
                await expired
                raise TimeoutError
        finally:
            for task in (notified, expired):
                if not task.done():
                    task.cancel()
            await asyncio.gather(notified, expired, return_exceptions=True)
