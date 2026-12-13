"""共享 owner 已判定等价的在途读取。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Hashable
from typing import Any, TypeVar

_Key = TypeVar("_Key", bound=Hashable)
_Result = TypeVar("_Result")


def start_in_flight_read(
    reads: dict[_Key, asyncio.Task[_Result]], key: _Key,
    read: Callable[[], Coroutine[Any, Any, _Result]], *, name: str,
) -> asyncio.Task[_Result]:
    pending = reads.get(key)
    if pending is not None and not pending.done():
        return pending
    task = reads[key] = asyncio.create_task(read(), name=name)

    def release(done: asyncio.Task[_Result]) -> None:
        if reads.get(key) is done:
            reads.pop(key)
        if not done.cancelled():
            done.exception()

    task.add_done_callback(release)
    return task
