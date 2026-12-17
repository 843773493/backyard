"""从浏览器驱动触发已核验归属的测试 Backend 崩溃。"""

from __future__ import annotations

import json
import os
import sys
import time

import psutil

from tests.support.processes.scope import process_is_alive


def terminate_test_backend(backend_pid: int, gateway_pid: int, gateway_created_at: float) -> None:
    gateway = psutil.Process(gateway_pid)
    assert gateway.create_time() == gateway_created_at, "Gateway 原生身份已改变，拒绝终止"
    backend = psutil.Process(backend_pid)
    assert gateway in backend.parents(), "目标不属于本次 Gateway"
    command = backend.cmdline()
    assert "tests.support.e2e_control.backend_app:app" in command, "目标不是隔离测试 Backend"
    created_at = backend.create_time()
    backend.kill()
    deadline = time.monotonic() + 5
    while process_is_alive(backend):
        assert time.monotonic() < deadline, "Backend 强制终止后仍在运行"
        time.sleep(0.01)
    print(json.dumps({
        "pid": backend_pid, "gateway_pid": gateway_pid, "created_at": created_at,
        "command": command, "alive": False,
        "mechanism": "SIGKILL" if os.name == "posix" else "TerminateProcess",
    }))


if __name__ == "__main__":
    backend_arg, gateway_arg, created_arg = sys.argv[1:]
    terminate_test_backend(int(backend_arg), int(gateway_arg), float(created_arg))
