"""用共享 Windows Job Object helper 限制测试并回收全部后代。"""

from __future__ import annotations

import sys
from pathlib import Path

from backyard_process_runtime import run_bounded_command

TIMEOUT_SECONDS = 600
MEMORY_BYTES = 4 * 1024**3


def run_command(
    command: list[str],
    *,
    timeout_seconds: float = TIMEOUT_SECONDS,
    memory_bytes: int = MEMORY_BYTES,
) -> int:
    return run_bounded_command(
        Path.cwd(), command,
        timeout_seconds=timeout_seconds,
        memory_limit_kb=memory_bytes // 1024,
    )


if __name__ == "__main__":
    raise SystemExit(run_command([sys.executable, "-m", "pytest", *sys.argv[1:]]))
