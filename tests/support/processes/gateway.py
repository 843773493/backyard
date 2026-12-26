from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO
from urllib.request import Request, urlopen

import commentjson
import httpx
import psutil

from app.core.filesystem import atomic_write_private
from tests.harness.python.run_context import observe_test_path
from tests.support.gateway_config import prepare_test_home
from tests.support.processes.scope import register_test_process, unregister_test_process
from tests.support.processes.workspace import (
    TEST_LOCAL_CONTROL_TOKEN,
    ensure_local_port_available,
    resolve_workspace_python_executable,
    terminate_process,
    wait_for_http_ok,
)

LOCAL_TOKEN_HEADERS = {"X-Local-Token": TEST_LOCAL_CONTROL_TOKEN}


def _test_backyard_home(workspace_root: Path) -> Path:
    return workspace_root.resolve().parent / "backyard-home"


def reset_gateway_persistent_state(*, workspace_root: Path, backyard_home: Path | None = None) -> None:
    """删除隔离工作区旁的 BACKYARD_HOME，清空 Gateway 跨运行持久状态。

    工作区注册表（gateway.sqlite）、导航树、会话目录缓存和生成器定义都持久化在
    ``<backyard-home>/state/gateway``，与工作区一样跨测试运行存活。工作区后端端口
    由测试文件在 ``tests/`` 下的排序位置决定，测试文件集合变化会让同一工作区路径
    产生不同的 workspace_id 注册项；上一次运行遗留的注册项被本次 Gateway 加载后，
    导航节点集合与跨工作区目录聚合结果会多算一份。重建工作区前必须清掉它。

    这里整体删除 BACKYARD_HOME 而不是只删 ``state/gateway``：``config/gateway.jsonc``
    同样跨运行留存，测试会把它改成非默认值（poll_interval_seconds、远程 Gateway
    声明等），只清 state 会让这些残留继续被下一次运行加载。``auth/`` 属附带删除，
    integration 用例不配置 ChatGPT OAuth provider，凭据目录按需重新迁移。
    """

    backyard_home = (backyard_home or _test_backyard_home(workspace_root)).resolve()
    observe_test_path(backyard_home, "workspace")
    if backyard_home.exists():
        shutil.rmtree(backyard_home)


@dataclass(slots=True)
class GatewayProcess:
    process: subprocess.Popen[str]
    stdout_file: IO[str]
    stderr_file: IO[str]
    port: int
    shutdown_children: list[psutil.Process] = field(default_factory=list)
    closed: bool = field(default=False, init=False)


def read_gateway_json(
    url: str,
    token: str,
    *,
    cookie: str | None = None,
) -> dict[str, object]:
    headers = {"X-Local-Token": token}
    if cookie is not None:
        headers["Cookie"] = cookie
    request = Request(url, headers=headers)
    with urlopen(request, timeout=2) as response:
        payload = json.loads(response.read().decode("utf-8"))
        if not isinstance(payload, dict):
            raise TypeError(f"Gateway 响应必须是对象: url={url}")
        request_id = payload.get("request_id")
        if response.headers.get("X-Request-ID") != request_id:
            raise AssertionError(f"Gateway request_id 头体不一致: payload={payload}")
        return payload



def wait_for_gateway_json(
    url: str,
    token: str,
    process: subprocess.Popen[str],
    predicate: Callable[[dict[str, object]], bool],
    *,
    timeout_seconds: float = 120,
    cookie: str | None = None,
) -> dict[str, object]:
    deadline = time.monotonic() + timeout_seconds
    last_error: Exception | None = None
    last_payload: dict[str, object] | None = None
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(
                f"Launcher 提前退出: pid={process.pid}, returncode={process.returncode}"
            )
        try:
            payload = read_gateway_json(url, token, cookie=cookie)
            last_payload = payload
            if predicate(payload):
                return payload
        except (OSError, TypeError, ValueError, AssertionError) as error:
            last_error = error
        time.sleep(0.5)
    raise TimeoutError(
        f"Gateway 响应在 {timeout_seconds} 秒内未满足条件: "
        f"url={url}, last_payload={last_payload}, last_error={last_error}"
    )



def wait_for_gateway_ready(port: int, process: subprocess.Popen[str]) -> None:
    wait_for_http_ok(
        f"http://127.0.0.1:{port}/api/gateway/health",
        process,
        headers=LOCAL_TOKEN_HEADERS,
    )


def start_gateway_process(
    *,
    workspace_root: Path,
    default_backend_url: str | None,
    port: int,
    ssh_tunnel_port_range: tuple[int, int] | None = None,
    extra_env: dict[str, str] | None = None,
    refresh_config: bool = False,
    backyard_home: Path | None = None,
    artifacts_dir: Path | None = None,
    asgi_app: str = "app.gateway.main:app",
    bootstrap_workspace: bool = True,
) -> GatewayProcess:
    ensure_local_port_available(port, service_name="Gateway")
    project_root = Path.cwd().resolve()
    python_executable = resolve_workspace_python_executable(project_root)
    workspace_root = workspace_root.resolve()
    backyard_home = (backyard_home or _test_backyard_home(workspace_root)).resolve()
    observe_test_path(workspace_root, "workspace")
    prepare_test_home(backyard_home, force=refresh_config)
    overrides = extra_env or {}
    env = os.environ | overrides
    env["WORKSPACE_ROOT"] = str(workspace_root)
    env["BACKYARD_HOME"] = str(backyard_home)
    # 测试 Gateway 的全局状态必须跟随隔离的 BACKYARD_HOME，不能继承宿主环境的路径。
    env.pop("BACKYARD_GATEWAY_ROOT", None)
    env["BACKYARD_PROJECT_ROOT"] = str(project_root)
    if bootstrap_workspace:
        env["BACKYARD_DEFAULT_USER_WORKSPACE_ROOT"] = str(workspace_root)
    else:
        env.pop("BACKYARD_DEFAULT_USER_WORKSPACE_ROOT", None)
        env.pop("BACKYARD_USER_WORKSPACE_ROOT", None)
    env["BACKYARD_GATEWAY_URL"] = f"http://127.0.0.1:{port}"
    env.pop("BACKYARD_DEFAULT_BACKEND_URL", None)
    env["PYTHONUNBUFFERED"] = "1"
    env["BACKYARD_PYTHON_BIN"] = overrides.get("BACKYARD_PYTHON_BIN", str(python_executable))
    if "BACKYARD_NODE_BIN" not in overrides:
        node_executable = shutil.which("node", path=env.get("PATH"))
        if node_executable is None:
            raise RuntimeError("Gateway 测试需要 PATH 中存在 node")
        env["BACKYARD_NODE_BIN"] = node_executable
    gateway_root = backyard_home / "state" / "gateway"
    credential_path = gateway_root / "credentials" / "local-token"
    credential_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_private(credential_path, f"{TEST_LOCAL_CONTROL_TOKEN}\n")
    if ssh_tunnel_port_range is not None:
        env["BACKYARD_GATEWAY_SSH_TUNNEL_PORT_MIN"] = str(ssh_tunnel_port_range[0])
        env["BACKYARD_GATEWAY_SSH_TUNNEL_PORT_MAX"] = str(ssh_tunnel_port_range[1])
    if default_backend_url is not None:
        if not default_backend_url.strip():
            raise ValueError("Gateway attached backend URL 不能为空")
        env["BACKYARD_DEFAULT_BACKEND_URL"] = default_backend_url
    else:
        env.pop("BACKYARD_DEFAULT_BACKEND_URL", None)
    cmd = [
        str(python_executable),
        "-m",
        "app.runtime.http_server",
        asgi_app,
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--shutdown-on-stdin-eof",
        "--timeout-graceful-shutdown",
        "2",
        "--log-level",
        "warning",
    ]
    log_dir = artifacts_dir or workspace_root / ".bkyd" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    # 输入检查完成后才打开日志；进程创建成功后再移交给 GatewayProcess。
    with ExitStack() as log_files:
        stdout_file = log_files.enter_context(open(
            log_dir / "gateway.stdout.log", "a", encoding="utf-8",
        ))
        stderr_file = log_files.enter_context(open(
            log_dir / "gateway.stderr.log", "a", encoding="utf-8",
        ))
        process = subprocess.Popen(
            cmd,
            cwd=project_root,
            env=env,
            stdin=subprocess.PIPE,
            text=True,
            stdout=stdout_file,
            stderr=stderr_file,
        )
        handle = GatewayProcess(
            process=process,
            stdout_file=stdout_file,
            stderr_file=stderr_file,
            port=port,
        )
        log_files.pop_all()
    register_test_process(handle, lambda: close_gateway_process(handle))
    try:
        wait_for_gateway_ready(port, process)
    except BaseException as startup_error:
        try:
            # 就绪检查已报告退出码；已退出的候选只需结清已登记的资源。
            close_gateway_process(handle, force=process.poll() is not None)
        except BaseException as cleanup_error:  # noqa: BLE001 - 启动和清理错误一并保留
            raise BaseExceptionGroup(
                "Gateway 测试进程启动失败且清理已启动进程失败",
                [startup_error, cleanup_error],
            ) from None
        raise
    return handle


def close_gateway_process(handle: GatewayProcess, *, force: bool = False) -> None:
    if handle.closed:
        return
    errors: list[BaseException] = []
    for cleanup in (
        # 管理停机总期限120秒，另留普通HTTP连接drain余量；非慢浏览器整组回收上界。
        lambda: terminate_process(
            handle.process, force=force, timeout_seconds=10 if force else 150,
            stdin_eof=True, owned_children=handle.shutdown_children,
        ),
        handle.stdout_file.close,
        handle.stderr_file.close,
    ):
        try:
            cleanup()
        except BaseException as error:  # noqa: BLE001 - 中断也须释放其余资源，再报告全部错误。
            errors.append(error)
    if errors:
        raise BaseExceptionGroup("Gateway 测试进程及日志清理失败", errors)
    handle.closed = True
    unregister_test_process(handle)


def workspace_id_from_response(response: httpx.Response) -> str:
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert "root_path" not in data
    assert "root" not in data["git"]
    return str(data["workspace_id"])


def reset_gateway_user_configuration(*, workspace_root: Path, backyard_home: Path | None = None) -> None:
    """重建测试 BACKYARD_HOME 的用户配置，移除测试写入的远程 Gateway 声明。

    测试声明的远程 Gateway 会留在用户配置里跨运行生效；只有显式重建用户配置
    才能让它不再被后续 Gateway 启动重新加载。
    """

    home = (backyard_home or _test_backyard_home(workspace_root)).resolve()
    prepare_test_home(home, force=True)


def write_gateway_remote_gateway_config(
    *,
    workspace_root: Path,
    ssh_port: int,
    username: str,
    remote_gateway_port: int,
    private_key_path: Path,
    remote_pair_command: str,
    backyard_home: Path | None = None,
) -> None:
    home = (backyard_home or _test_backyard_home(workspace_root)).resolve()
    config_path = prepare_test_home(home)
    payload = commentjson.loads(config_path.read_text(encoding="utf-8"))
    payload.setdefault("settings", {}).setdefault("gateway", {})["workspaces"] = [
        {
            "kind": "remote_gateway",
            "name": "remote docker gateway",
            "host": "127.0.0.1",
            "port": ssh_port,
            "username": username,
            "private_key_path": str(private_key_path.resolve()),
            "remote_pair_command": remote_pair_command,
            "remote_gateway_port": remote_gateway_port,
            "activate": False,
        }
    ]
    config_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
