"""在 Windows Job Object 内运行 npm.cmd 安装执行链路测试。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from backyard_process_runtime import run_bounded_command

pytestmark = pytest.mark.skipif(
    sys.platform != "win32",
    reason="需要原生 Windows .cmd 执行语义",
)


def test_windows_npm_cmd_execution_is_bounded() -> None:
    exit_code = run_bounded_command(
        Path.cwd(), ["bun", "test", "scripts/install/windows-npm-execution.test.mjs"],
        timeout_seconds=60,
        memory_limit_kb=1024**2,
    )

    assert exit_code == 0
