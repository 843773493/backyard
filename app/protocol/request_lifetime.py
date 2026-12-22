"""请求体读完后的有限 HTTP 观察作用域。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import HTTPException, Request


@asynccontextmanager
async def cancel_on_client_disconnect(request: Request) -> AsyncIterator[None]:
    request_task = asyncio.current_task()
    assert request_task is not None

    async def watch() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass
        request_task.cancel()

    observer = asyncio.create_task(watch())
    try:
        # 先装上监听，已断开的请求不能再进入业务受理。
        await asyncio.sleep(0)
        yield
    except asyncio.CancelledError:
        if observer.done() and not observer.cancelled() and observer.exception() is None:
            raise HTTPException(499, detail="客户端已断开") from None
        raise
    finally:
        observer.cancel()
        await asyncio.gather(observer, return_exceptions=True)
