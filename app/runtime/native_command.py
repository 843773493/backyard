"""通过唯一平台监督器执行命令，并有界收集标准流。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from backyard_process_runtime import bounded_command_args

from app.core.env import get_project_root

_GUARD_DRAIN_SECONDS = 25


class CommandOutputLimitError(ValueError):
    pass


@dataclass(frozen=True)
class NativeCommandResult:
    returncode: int
    stdout: bytes
    stderr: bytes
    timed_out: bool = False


async def run_native_command(
    command: list[str], *, workspace: Path, stdin: bytes, timeout_seconds: float,
    memory_limit_mb: int | None = None, output_limit_bytes: int | None = None,
    environment: dict[str, str] | None = None, cancel_file: Path | None = None, capture_timeout: bool = False,
    observe_wait: Callable[[float], AbstractContextManager[None]] | None = None,
) -> NativeCommandResult:
    wait_seconds = timeout_seconds + _GUARD_DRAIN_SECONDS
    registration = observe_wait(wait_seconds) if observe_wait is not None else nullcontext()
    directory = TemporaryDirectory(prefix="backyard-command-") if cancel_file is None or capture_timeout else nullcontext()
    with directory as temporary, registration:
        stop_path = Path(temporary) / "stop" if cancel_file is None else cancel_file
        timeout_marker = Path(temporary) / "timed-out" if capture_timeout else None
        task = asyncio.create_task(_run_guard(
            command, workspace=workspace, stdin=stdin, timeout_seconds=timeout_seconds, wait_seconds=wait_seconds,
            memory_limit_mb=memory_limit_mb, output_limit_bytes=output_limit_bytes,
            environment=environment, cancel_file=stop_path, timeout_marker=timeout_marker,
        ))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError as original:
            async def settle() -> None:
                try:
                    stop_path.touch()
                finally:
                    await task

            try:
                await run_cleanup_shielded(settle)
            except BaseException as cleanup_error:
                raise original from cleanup_error
            raise


async def _run_guard(command: list[str], *, workspace: Path, stdin: bytes, timeout_seconds: float,
                     wait_seconds: float,
                     memory_limit_mb: int | None, output_limit_bytes: int | None,
                     environment: dict[str, str] | None, cancel_file: Path,
                     timeout_marker: Path | None) -> NativeCommandResult:
    memory_option = ("--memory-limit-kb", str(memory_limit_mb * 1024)) if memory_limit_mb is not None else ()
    timeout_option = ("--timeout-marker", str(timeout_marker)) if timeout_marker is not None else ()
    process = await asyncio.create_subprocess_exec(
        *bounded_command_args(get_project_root()), *memory_option, "--timeout-seconds", str(timeout_seconds),
        "--cancel-file", str(cancel_file), *timeout_option, "--", *command,
        cwd=workspace, env=environment, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    total = 0
    exceeded = False

    async def collect(stream: asyncio.StreamReader | None) -> bytes:
        nonlocal total, exceeded
        assert stream is not None
        chunks: list[bytes] = []
        while chunk := await stream.read(8192):
            total += len(chunk)
            if output_limit_bytes is not None and total > output_limit_bytes:
                if not exceeded:
                    exceeded = True
                    cancel_file.touch()
                # 保持排空管道，避免退出回收被StreamReader反压阻塞。
            else:
                chunks.append(chunk)
        return b"".join(chunks)

    async def write_input() -> None:
        assert process.stdin is not None
        try:
            process.stdin.write(stdin)
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            # 命令可以在读完输入前明确退出；实际退出码仍由监督器返回。
            pass
        finally:
            process.stdin.close()

    readers = [asyncio.create_task(collect(process.stdout)), asyncio.create_task(collect(process.stderr))]
    writer = asyncio.create_task(write_input())
    completion = asyncio.gather(*readers, writer, process.wait(), return_exceptions=True)
    try:
        stdout, stderr, input_result, code = await asyncio.wait_for(
            asyncio.shield(completion), timeout=wait_seconds,
        )
    except TimeoutError:
        cancel_file.touch()
        # 先请求监督器回收原进程树，再等待同一组读写任务排空。
        await completion
        raise
    for outcome in (stdout, stderr, input_result, code):
        if isinstance(outcome, BaseException):
            raise outcome
    assert isinstance(stdout, bytes) and isinstance(stderr, bytes) and isinstance(code, int)
    if exceeded:
        raise CommandOutputLimitError("脚本标准输出与错误输出总量超过配置上限")
    timed_out = code == 124 and timeout_marker is not None and timeout_marker.exists()
    return NativeCommandResult(code, stdout, stderr, timed_out)
