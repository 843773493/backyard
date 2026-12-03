"""协调真实工作线程与异步测试中的可控阻塞点。"""

import asyncio
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field

import pytest


@dataclass
class NativeStep:
    entered: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)
    calls: list[int] = field(default_factory=list)

    def block(self) -> None:
        self.calls.append(threading.get_ident())
        self.entered.set()
        if not self.release.wait(5):
            raise TimeoutError("测试原生故障点未被事件循环释放")


async def yield_event_loop_turns() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


async def wait_for_native_step(step: NativeStep) -> None:
    async with asyncio.timeout(2):
        while not step.entered.is_set():
            await asyncio.sleep(0.001)


@pytest.fixture
def native_step() -> Iterator[NativeStep]:
    step = NativeStep()
    try:
        yield step
    finally:
        step.release.set()
