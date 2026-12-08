from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import suppress
from typing import TypeVar

T = TypeVar("T")

async def stream_with_heartbeat(
    source: AsyncIterator[T],
    *,
    heartbeat: str,
    heartbeat_interval_seconds: float,
    close_source_on_exit: bool,
    is_disconnected: Callable[[], Awaitable[bool]] | None = None,
) -> AsyncGenerator[T | str, None]:
    """领域源共用的空闲心跳与取消收尾，不解释传输格式。"""
    iterator = aiter(source)
    next_item = asyncio.create_task(anext(iterator))
    try:
        while True:
            completed, _ = await asyncio.wait(
                {next_item},
                timeout=heartbeat_interval_seconds,
            )
            if not completed:
                if is_disconnected is not None and await is_disconnected():
                    return
                yield heartbeat
                continue
            try:
                item = next_item.result()
            except StopAsyncIteration:
                return
            if is_disconnected is not None and await is_disconnected():
                return
            yield item
            next_item = asyncio.create_task(anext(iterator))
    finally:
        if not next_item.done():
            next_item.cancel()
            with suppress(asyncio.CancelledError):
                await next_item
        if close_source_on_exit:
            await iterator.aclose()
