"""会话和 Thread 归档共用的停止等待边界。"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine

logger = logging.getLogger(__name__)
STOP_CONFIRMATION_SECONDS = 30


async def wait_for_archive_stop(
    stop: Coroutine[object, object, None], on_waiting: Callable[[], Awaitable[None]],
) -> None:
    task = asyncio.create_task(stop)
    try:
        _done, pending = await asyncio.wait((task,), timeout=STOP_CONFIRMATION_SECONDS)
        if pending:
            try:
                await on_waiting()
            except Exception:
                logger.exception("归档停止进度写入失败，继续等待原停止操作结算")
        # 超过等待窗口仍跟踪原停止。
        await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
