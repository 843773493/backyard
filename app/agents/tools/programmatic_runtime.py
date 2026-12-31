"""Backend 共享 Monty 进程池。程序、宿主绑定与预算仅存在于本次取用期间。"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import hashlib
import json
import os
import sysconfig
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from importlib.metadata import distribution
from pathlib import Path
from typing import TYPE_CHECKING

from app.core.execution_pause import execution_timeout
from app.core.process_exit import wait_process_exit

if TYPE_CHECKING:
    from pydantic_monty import AsyncMonty, AsyncMontySession

MAX_SOURCE_LENGTH = 32_000
MAX_MESSAGE_BYTES = 2 * 1024**2
MAX_INTERMEDIATE_BYTES = 8 * 1024**2
MAX_OUTPUT_BYTES = 256_000
MAX_TOTAL_SECONDS = 120
IDLE_SECONDS = 60


class ProgramError(ValueError):
    """程序或执行环境失败，不重放已派发的操作。"""


class ProgramInterrupted(ProgramError):
    """Worker 已退出，按原身份核对未结操作。"""


def _worker_path(version: str) -> Path:
    runtime = distribution("pydantic-monty-runtime")
    if runtime.version != version:
        raise ProgramError(f"Monty Worker 版本不匹配: {runtime.version}，客户端 {version}")
    name = "monty.exe" if os.name == "nt" else "monty"
    binaries = [entry for entry in runtime.files or () if entry.name == name]
    if len(binaries) != 1:
        raise ProgramError(f"Monty Worker 缺失或安装记录不唯一: {name}")
    binary = binaries[0]
    path = Path(binary.locate()).resolve(strict=True)
    if path not in {
        Path(sysconfig.get_path("scripts")).resolve() / name,
        Path(runtime.locate_file("libexec")).resolve() / name,
    }:
        raise ProgramError(f"Monty Worker 不是安装目录内的文件: {path}")
    with path.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").digest()
    if binary.hash is None or binary.hash.mode != "sha256" or binary.hash.value != base64.urlsafe_b64encode(digest).decode().rstrip("="):
        raise ProgramError(f"Monty Worker 完整性校验失败: {path}")
    return path


class ProgramPool:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._pool: AsyncMonty | None = None
        self._users = 0
        self._idle: asyncio.TimerHandle | None = None
        self._closing: asyncio.Task[None] | None = None
        self._closed = False

    async def _release(self) -> None:
        async with self._lock:
            if self._users == 0 and self._pool is not None:
                await self._pool.__aexit__(None, None, None)
                self._pool = None

    def _expire(self) -> None:
        self._idle = None
        self._closing = asyncio.create_task(self._release())

    async def close(self) -> None:
        self._closed = True
        if self._idle is not None:
            self._idle.cancel()
        if self._closing is not None:
            await self._closing
        await self._release()

    @asynccontextmanager
    async def checkout(self) -> AsyncIterator[AsyncMontySession]:
        from pydantic_monty import AsyncMonty, __version__

        async with self._lock:
            if self._closed:
                raise ProgramError("Backend 已关闭编排入口")
            if self._idle is not None:
                self._idle.cancel()
                self._idle = None
            if self._pool is None:
                binary = await asyncio.to_thread(_worker_path, __version__)
                pool = AsyncMonty(binary_path=binary, min_processes=0, max_processes=4, request_timeout=8)
                self._pool = await pool.__aenter__()
            self._users += 1
            pool = self._pool
        try:
            async with pool.checkout(limits={
                "max_memory": 64 * 1024**2, "max_feed_duration_secs": 5, "max_recursion_depth": 128,
                "max_suspensions": 512, "max_total_sleep_secs": 2,
            }) as session:
                yield session
        finally:
            self._users -= 1
            if self._users == 0:
                if self._closed:
                    await self._release()
                else:
                    # 空闲回调不保留 Thread、工具或凭据所在的上下文。
                    self._idle = asyncio.get_running_loop().call_later(
                        IDLE_SECONDS, self._expire, context=contextvars.Context(),
                    )


def _size(value: object, limit: int, label: str) -> int:
    size = len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode())
    if size > limit:
        raise ProgramError(f"{label}超过 {limit} 字节")
    return size


async def execute_program(
    code: str, *, pool: ProgramPool, dispatch: Callable[[str, dict[str, object]], Awaitable[dict[str, object]]],
) -> object:
    if len(code) > MAX_SOURCE_LENGTH:
        raise ProgramError("程序源码超过 32000 字符")
    total = 0
    closed = False
    pending: set[asyncio.Task] = set()

    async def call(name: str, arguments: dict[str, object]) -> dict[str, object]:
        nonlocal total
        if closed:
            raise ProgramError("编排已结束")
        if not isinstance(name, str) or not name or not isinstance(arguments, dict):
            raise ProgramError("call 需要工具名称和参数对象")
        if name == "run_code":
            raise ProgramError("不能递归执行 run_code")
        task = asyncio.current_task()
        pending.add(task)
        try:
            incoming = _size([name, arguments], MAX_MESSAGE_BYTES, "子调用参数")
            total += incoming
            if total > MAX_INTERMEDIATE_BYTES:
                raise ProgramError("累计中间数据超限")
            result = await dispatch(name, arguments)
            total += _size(result, MAX_MESSAGE_BYTES, "子调用结果")
            if total > MAX_INTERMEDIATE_BYTES:
                raise ProgramError("累计中间数据超限")
            return result
        finally:
            pending.discard(task)

    try:
        from pydantic_monty import CollectString, MontyCrashedError, MontyError
    except ImportError as error:
        raise ProgramError(f"Monty 客户端不可用: {error}") from error
    try:
        async with execution_timeout(MAX_TOTAL_SECONDS), pool.checkout() as session:
            exited = asyncio.create_task(wait_process_exit(session.worker_pid))
            feed = asyncio.ensure_future(session.feed_run(
                code, external_lookup={"call": call}, print_callback=CollectString(max_bytes=16_384),
            ))
            try:
                await asyncio.wait((feed, exited), return_when=asyncio.FIRST_COMPLETED)
                if exited.done():
                    exited.result()
                    raise ProgramInterrupted("Monty Worker 已退出")
                result = feed.result()
            finally:
                closed = True
                remaining = (feed, exited, *pending)
                for task in remaining:
                    task.cancel()
                await asyncio.gather(*remaining, return_exceptions=True)
            _size(result, MAX_OUTPUT_BYTES, "程序返回值")
            return result
    except ProgramError:
        raise
    except MontyCrashedError as error:
        raise ProgramInterrupted(f"Monty Worker 失联: {error}") from error
    except TimeoutError as error:
        raise ProgramError("程序总等待超时") from error
    except (MontyError, OSError, RuntimeError, TypeError, ValueError, ImportError) as error:
        raise ProgramError(f"{type(error).__name__}: {error}") from error
