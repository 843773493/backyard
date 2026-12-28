"""为异步上游流提供统一的、可被取消唤醒的读取边界。"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable
from typing import Generic, Self, TypeVar

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded

from app.core.turn_execution_scope import CancellationSignal, ScopeCancelledError

StreamItem = TypeVar("StreamItem")
CloseUpstream = Callable[[], Awaitable[None] | None]


async def _invoke_close(close: CloseUpstream) -> None:
    result = close()
    if inspect.isawaitable(result):
        await result


async def _close_stream(stream: object) -> None:
    close = getattr(stream, "aclose", None)
    if close is None:
        close = getattr(stream, "close", None)
    if close is None:
        return
    if not callable(close):
        raise TypeError(f"异步上游流的 close 成员不可调用: {stream!r}")
    await _invoke_close(close)


async def close_async_stream(stream: object) -> None:
    """等待上游异步流的 aclose 或 close 完成。"""
    await run_cleanup_shielded(lambda: _close_stream(stream), propagate_cancel=True)


async def _cancel_and_wait(task: asyncio.Task[object]) -> None:
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def cancelable_next(
    iterator: AsyncIterator[StreamItem],
    signal: CancellationSignal | None,
    *,
    close_upstream_stream: CloseUpstream,
) -> StreamItem:
    """读取一个元素，并保证取消时不遗留挂起的 ``anext`` 任务。"""
    read_task = None
    try:
        if signal is None:
            return await anext(iterator)
        signal.raise_if_cancelled()
        # 同步广播直接唤醒本次读取，避免每帧创建并排空一个取消监听任务。
        cancelled: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        hook = signal.add_hook(cancelled.set_result)
        try:
            read_task = asyncio.create_task(anext(iterator))
            await asyncio.wait((read_task, cancelled), return_when=asyncio.FIRST_COMPLETED)
        finally:
            signal.remove_hook(hook)
        signal.raise_if_cancelled()
        return read_task.result()
    except (asyncio.CancelledError, ScopeCancelledError) as cancellation:
        async def settle() -> None:
            if read_task is not None:
                await _cancel_and_wait(read_task)
            await _invoke_close(close_upstream_stream)

        try:
            await run_cleanup_shielded(settle)
        except (asyncio.CancelledError, Exception) as error:
            raise cancellation from error
        raise


class CancelableStream(AsyncIterator[StreamItem], Generic[StreamItem]):
    """封装一个 Provider 异步流，统一处理读取竞速和资源关闭。"""

    def __init__(
        self,
        stream: AsyncIterable[StreamItem],
        signal: CancellationSignal | None,
        *,
        close_upstream_stream: CloseUpstream | None = None,
    ) -> None:
        self._stream = stream
        self._iterator = stream.__aiter__()
        self._signal = signal
        self._close_upstream_stream = close_upstream_stream
        self._close_task: asyncio.Task[None] | None = None

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> StreamItem:
        return await cancelable_next(
            self._iterator,
            self._signal,
            close_upstream_stream=self.close,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: object,
    ) -> None:
        try:
            await self.close(propagate_cancel=_exc is None)
        except (asyncio.CancelledError, Exception) as error:
            if _exc is None:
                raise
            if _exc is not error and _exc.__cause__ is not error:
                raise _exc from error

    async def close(self, *, propagate_cancel: bool = True) -> None:
        if self._close_task is None:
            close = self._close_upstream_stream
            close_task = self._close_task = asyncio.create_task(
                _invoke_close(close) if close is not None else _close_stream(self._stream)
            )
        else:
            close_task = self._close_task
        await run_cleanup_shielded(lambda: close_task, propagate_cancel=propagate_cancel)
