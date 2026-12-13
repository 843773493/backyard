"""独立POSIX命令监督器：资源限额、期限与进程组回收不依赖Backend存活。"""

from __future__ import annotations

import argparse
import os
import resource
import signal
import subprocess
import sys
import time
from pathlib import Path


def run_posix_job(command: list[str], *, memory_bytes: int | None, timeout_seconds: float,
                  cancel_file: Path | None = None, timeout_marker: Path | None = None) -> int:
    if not command or (memory_bytes is not None and memory_bytes <= 0) or timeout_seconds <= 0:
        raise ValueError("POSIX命令保护需要非空命令及正内存/时间限额")
    # 先限制监督器，命令及其后代继承每进程数据段限额。
    if memory_bytes is not None:
        resource.setrlimit(resource.RLIMIT_DATA, (memory_bytes, memory_bytes))
    stopped = False

    def interrupted(_signum: int, _frame: object) -> None:
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    deadline = time.monotonic() + timeout_seconds
    if cancel_file is not None and cancel_file.exists():
        return 130
    process = subprocess.Popen(command, start_new_session=True)
    try:
        while True:
            if stopped or (cancel_file is not None and cancel_file.exists()):
                if (code := process.poll()) is not None:
                    return code
                return 130
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if timeout_marker is None:
                    print("命令超过执行期限", file=sys.stderr, flush=True)
                else:
                    timeout_marker.touch()
                return 124
            try:
                return process.wait(timeout=min(0.1, remaining))
            except subprocess.TimeoutExpired:
                continue
    finally:
        # 即使根命令已退出，也回收仍继承该进程组的后代。
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=10)


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--memory-limit-kb", type=int)
    parser.add_argument("--timeout-seconds", type=float, required=True)
    parser.add_argument("--cancel-file", type=Path)
    parser.add_argument("--timeout-marker", type=Path)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    options = parser.parse_args(arguments)
    command = options.command[1:] if options.command[:1] == ["--"] else options.command
    try:
        memory_bytes = None if options.memory_limit_kb is None else options.memory_limit_kb * 1024
        return run_posix_job(
            command, memory_bytes=memory_bytes, timeout_seconds=options.timeout_seconds,
            cancel_file=options.cancel_file, timeout_marker=options.timeout_marker,
        )
    except OSError as error:
        # 真实命令参数和cwd不作为原生错误路径回传；调用方已有原始配置。
        print(f"命令启动或监督失败: {type(error).__name__}, errno={error.errno}", file=sys.stderr, flush=True)
        return 125


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
