"""在原生 Windows Job Object 中验证 runtime postinstall 文件生命周期。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from boxteam_process_runtime import run_bounded_command

pytestmark = pytest.mark.skipif(
    sys.platform != "win32",
    reason="需要原生 Windows 文件路径和进程语义",
)


def test_windows_runtime_postinstall_is_bounded() -> None:
    exit_code = run_bounded_command(
        Path.cwd(), ["bun", "test", "scripts/install/runtime-postinstall.test.mjs"],
        timeout_seconds=120,
        memory_limit_kb=1024**2,
    )

    assert exit_code == 0
