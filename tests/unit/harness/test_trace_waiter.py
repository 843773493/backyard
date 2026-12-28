from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator, Callable

import httpx
import pytest

from tests.support.trace import read_trace_events_until


@pytest.fixture
async def trace_response_factory() -> AsyncIterator[
    Callable[[AsyncGenerator[bytes, None]], httpx.Response]
]:
    tracked_responses: list[tuple[AsyncGenerator[bytes, None], httpx.Response]] = []

    def build_response(source_stream: AsyncGenerator[bytes, None]) -> httpx.Response:
        response = httpx.Response(200, headers={"Content-Type": "application/x-ndjson"}, content=source_stream)
        tracked_responses.append((source_stream, response))
        return response

    yield build_response

    # Response.aclose 不会替输入生成器收尾，两个资源需要分别关闭。
    for source_stream, response in reversed(tracked_responses):
        await source_stream.aclose()
        await response.aclose()


@pytest.mark.parametrize("prefix", [b"", b'{"type": "unfinished"}'])
async def test_timeout_covers_silent_stream_and_incomplete_line(
    trace_response_factory: Callable[[AsyncGenerator[bytes, None]], httpx.Response],
    prefix: bytes,
) -> None:
    closed = asyncio.Event()

    async def source_chunks() -> AsyncGenerator[bytes, None]:
        try:
            yield prefix
            await asyncio.Event().wait()
        finally:
            closed.set()

    # 外层期限必须在 raises 之外，避免把测试兜底超时误当成 helper 正确超时。
    async with asyncio.timeout(1):
        with pytest.raises(TimeoutError):
            await read_trace_events_until(
                trace_response_factory(source_chunks()),
                lambda event: False,
                timeout_seconds=0.02,
            )
    assert closed.is_set()


async def test_returns_events_through_match_without_consuming_later_event(
    trace_response_factory: Callable[[AsyncGenerator[bytes, None]], httpx.Response],
) -> None:
    async def source_chunks() -> AsyncGenerator[bytes, None]:
        yield b'{"type":"heartbeat"}\n{"type":"event","event":"trace","data":{"type":"start"}}\n'
        yield b'{"type":"event","event":"trace","data":{"type":"agent_end"}}\n'
        raise AssertionError("匹配后不应再读取下一条事件")

    events = await read_trace_events_until(
        trace_response_factory(source_chunks()),
        lambda event: event.get("type") == "agent_end",
    )
    assert events == [{"type": "start"}, {"type": "agent_end"}]


async def test_finite_stream_returns_events_when_predicate_does_not_match(
    trace_response_factory: Callable[[AsyncGenerator[bytes, None]], httpx.Response],
) -> None:
    async def source_chunks() -> AsyncGenerator[bytes, None]:
        yield b'{"type":"event","event":"trace","data":{"type":"start"}}\n'

    assert await read_trace_events_until(
        trace_response_factory(source_chunks()),
        lambda event: False,
    ) == [{"type": "start"}]


@pytest.mark.parametrize(
    ("body", "error"),
    [(b"{broken", json.JSONDecodeError), (b"[]", TypeError),
     (b'{"type":"event","event":"trace","data":null}', TypeError),
     (b'{"type":"event","event":"other","data":{}}', AssertionError)],
)
async def test_invalid_event_is_reported(
    trace_response_factory: Callable[[AsyncGenerator[bytes, None]], httpx.Response],
    body: bytes,
    error: type[Exception],
) -> None:
    async def source_chunks() -> AsyncGenerator[bytes, None]:
        yield body + b"\n"

    with pytest.raises(error):
        await read_trace_events_until(
            trace_response_factory(source_chunks()), lambda event: False
        )


async def test_caller_cancellation_propagates(
    trace_response_factory: Callable[[AsyncGenerator[bytes, None]], httpx.Response],
) -> None:
    entered = asyncio.Event()

    async def source_chunks() -> AsyncGenerator[bytes, None]:
        entered.set()
        await asyncio.Event().wait()
        yield b""

    task = asyncio.create_task(
        read_trace_events_until(
            trace_response_factory(source_chunks()),
            lambda event: False,
        )
    )
    try:
        async with asyncio.timeout(1):
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_transport_failure_propagates(
    trace_response_factory: Callable[[AsyncGenerator[bytes, None]], httpx.Response],
) -> None:
    failure = httpx.ReadError("测试连接读取失败")

    async def source_chunks() -> AsyncGenerator[bytes, None]:
        raise failure
        yield b""

    with pytest.raises(httpx.ReadError) as captured:
        await read_trace_events_until(
            trace_response_factory(source_chunks()), lambda event: False
        )
    assert captured.value is failure
