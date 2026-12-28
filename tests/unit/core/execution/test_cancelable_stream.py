from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio

from app.core.cancelable_stream import CancelableStream
from app.core.turn_execution_scope import ScopeCancelledError, TurnExecutionScope


@pytest_asyncio.fixture
async def turn_execution_scope(
    request: pytest.FixtureRequest,
) -> AsyncIterator[TurnExecutionScope]:
    scope = TurnExecutionScope(request.node.name)
    try:
        yield scope
    finally:
        await scope.close()


class BlockingAsyncStream:
    def __init__(self, first_item: str | None = None) -> None:
        self.first_item = first_item
        self.read_started = asyncio.Event()
        self.closed = asyncio.Event()
        self.read_cancelled = False
        self.close_count = 0

    def __aiter__(self) -> BlockingAsyncStream:
        return self

    async def __anext__(self) -> str:
        if self.first_item is not None:
            item = self.first_item
            self.first_item = None
            return item
        self.read_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.read_cancelled = True
            raise
        raise AssertionError("测试流不应自行返回第二个元素")

    async def aclose(self) -> None:
        self.close_count += 1
        self.closed.set()


@pytest.mark.asyncio
async def test_cancelable_stream_cancels_pending_read_and_awaits_close(
    turn_execution_scope: TurnExecutionScope,
) -> None:
    stream = BlockingAsyncStream()

    async with CancelableStream(
        stream, turn_execution_scope.cancellation_signal
    ) as reader:
        read_task = asyncio.create_task(reader.__anext__())
        await stream.read_started.wait()

        assert await turn_execution_scope.cancel("user_requested") is True
        with pytest.raises(ScopeCancelledError, match="user_requested"):
            await read_task

        await stream.closed.wait()
        assert stream.read_cancelled is True
        assert stream.close_count == 1


@pytest.mark.asyncio
async def test_scope_cancellation_wins_when_tail_is_ready(
    turn_execution_scope: TurnExecutionScope,
) -> None:
    closes = 0

    async def source() -> AsyncIterator[str]:
        nonlocal closes
        try:
            yield "tool_calls"
            await turn_execution_scope.cancel("user_requested")
            yield "usage"
        finally:
            closes += 1

    async with CancelableStream(source(), turn_execution_scope.cancellation_signal) as reader:
        assert await anext(reader) == "tool_calls"
        with pytest.raises(ScopeCancelledError, match="user_requested"):
            await anext(reader)
        assert closes == 1
    assert closes == 1


@pytest.mark.asyncio
async def test_stream_preserves_usage_and_late_provider_error(
    turn_execution_scope: TurnExecutionScope,
) -> None:
    failure = RuntimeError("上游尾帧异常")

    async def source() -> AsyncIterator[str]:
        yield "tool_calls"
        yield "usage"
        raise failure

    async with CancelableStream(source(), turn_execution_scope.cancellation_signal) as reader:
        assert await anext(reader) == "tool_calls"
        assert await anext(reader) == "usage"
        with pytest.raises(RuntimeError) as raised:
            await anext(reader)
        assert raised.value is failure


@pytest.mark.asyncio
async def test_cancelable_stream_does_not_interrupt_chunk_processing(
    turn_execution_scope: TurnExecutionScope,
) -> None:
    stream = BlockingAsyncStream(first_item="delta")
    processing_started = asyncio.Event()
    processing_release = asyncio.Event()
    processed: list[str] = []

    async def consume() -> None:
        async with CancelableStream(
            stream, turn_execution_scope.cancellation_signal
        ) as reader:
            item = await reader.__anext__()
            processing_started.set()
            await processing_release.wait()
            processed.append(item)
            await reader.__anext__()

    consume_task = asyncio.create_task(consume())
    await processing_started.wait()
    assert await turn_execution_scope.cancel("user_requested") is True
    processing_release.set()

    with pytest.raises(ScopeCancelledError, match="user_requested"):
        await consume_task
    assert processed == ["delta"]
    assert stream.close_count == 1


@pytest.mark.asyncio
async def test_cancelable_stream_closes_when_reader_task_is_cancelled(
    turn_execution_scope: TurnExecutionScope,
) -> None:
    stream = BlockingAsyncStream()

    async with CancelableStream(
        stream, turn_execution_scope.cancellation_signal
    ) as reader:
        read_task = asyncio.create_task(reader.__anext__())
        await stream.read_started.wait()
        read_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await read_task
        await stream.closed.wait()

    assert stream.read_cancelled is True
    assert stream.close_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("close_fails", [False, True])
async def test_repeated_cancel_waits_for_the_only_upstream_close(close_fails: bool) -> None:
    stream = BlockingAsyncStream()
    closing, release = asyncio.Event(), asyncio.Event()
    failure = RuntimeError("原流关闭失败")

    async def close() -> None:
        closing.set()
        await release.wait()
        await stream.aclose()
        if close_fails:
            raise failure

    reader = CancelableStream(stream, None, close_upstream_stream=close)
    first = asyncio.create_task(reader.close())
    await closing.wait()
    second = asyncio.create_task(reader.close())
    for index in range(2):
        first.cancel(f"cancel-{index}")
        await asyncio.sleep(0)
        assert not first.done() and not second.done()
    release.set()
    with pytest.raises(asyncio.CancelledError, match="cancel-0") as cancelled:
        await first
    if close_fails:
        with pytest.raises(RuntimeError) as second_error:
            await second
        assert cancelled.value.__cause__ is second_error.value is failure
    else:
        await second
    assert stream.closed.is_set() and stream.close_count == 1
