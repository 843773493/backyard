"""同一模型节点内，退避结束不能越过暂停直接重发。"""

import asyncio
from types import SimpleNamespace

import pytest

from app.agents import model_retry_policy
from app.core.execution_pause import (
    ExecutionPause,
    bind_execution_pause,
    execution_pause_boundary,
)
from app.core.failures import mark_provider_failure


@pytest.mark.parametrize("action", ["resume", "cancel"])
async def test_retry_rechecks_pause_after_backoff(monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    pause = ExecutionPause()
    waiting, release, elapsed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    sends = []

    async def backoff(seconds: float) -> None:
        assert seconds == 4
        waiting.set()
        await release.wait()
        elapsed.set()

    async def send() -> str:
        sends.append(pause.state)
        if len(sends) == 1:
            raise mark_provider_failure(TimeoutError("上游首次尝试超时"))
        return "重试成功"

    async def model_node() -> str:
        with bind_execution_pause(pause):
            async with execution_pause_boundary():
                return await model_retry_policy.asend_model_request(send, limit=2, delay=4)

    monkeypatch.setattr(model_retry_policy, "asyncio", SimpleNamespace(sleep=backoff))
    async with asyncio.timeout(5):
        task = asyncio.create_task(model_node())
        try:
            await waiting.wait()
            pause.request()
            release.set()
            await elapsed.wait()
            assert sends == ["running"]
            assert pause.state == "paused" and not task.done()
            if action == "resume":
                pause.resume()
                assert await task == "重试成功"
                assert sends == ["running", "running"]
            else:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert sends == ["running"]
            assert pause.active_count == 0
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


async def test_pause_during_auth_rechecks_credentials_without_spending_stream_timeout() -> None:
    pause = ExecutionPause()
    auth_read = asyncio.Event()
    reads = []
    sends = []

    async def prepare() -> None:
        reads.append(len(reads) + 1)
        if len(reads) == 1:
            pause.request()
            auth_read.set()

    async def send() -> None:
        sends.append((reads[-1], pause.state))

    async def model_node() -> None:
        with bind_execution_pause(pause):
            async with execution_pause_boundary(), asyncio.timeout(0.1) as deadline:
                await model_retry_policy.asend_model_request(
                    send, limit=1, prepare=prepare, open_timeout=deadline,
                )
                assert deadline.when() is not None

    async with asyncio.timeout(5):
        task = asyncio.create_task(model_node())
        try:
            await auth_read.wait()
            await asyncio.sleep(0.15)
            assert pause.state == "paused" and not sends and not task.done()
            pause.resume()
            await task
            assert sends == [(2, "running")]
            assert pause.active_count == 0
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
