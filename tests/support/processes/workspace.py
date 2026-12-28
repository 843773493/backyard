from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, TYPE_CHECKING
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

import psutil

from app.core.mounted_workspaces import MountedWorkspace
from app.gateway.runtime.workspace_process import resolve_backend_workspace_id
from tests.harness.python.run_context import observe_test_path
from tests.support.gateway_config import prepare_test_home
from tests.support.processes.scope import (
    register_test_process,
    unregister_test_process,
)

if TYPE_CHECKING:
    from tests.support.processes.gateway import GatewayProcess

TEST_READY_TIMEOUT_SECONDS = 60
TEST_LISTENER_POLL_SECONDS = 0.2
TEST_LOCAL_CONTROL_TOKEN = "local-dev-token"


@dataclass(frozen=True, slots=True)
class BackendProcess:
    process: subprocess.Popen[str]
    stdout_file: IO[str]
    stderr_file: IO[str]
    port: int
    workspace_root: str
    workspace_id: str


def terminate_process(
    process: subprocess.Popen[str], *, force: bool = False,
    timeout_seconds: float = 10, stdin_eof: bool = False,
    owned_children: list[psutil.Process] | None = None,
) -> None:
    if stdin_eof and process.stdin is None:
        raise ValueError("stdin EOF 停机要求启动时持有 stdin 管道")
    deadline = time.monotonic() + timeout_seconds
    already_exited = process.poll() is not None
    if already_exited and not owned_children:
        if stdin_eof and process.stdin is not None:
            process.stdin.close()
        unregister_test_process(process)
        if stdin_eof and not force and process.returncode != 0:
            raise RuntimeError(f"stdin EOF 停机失败: pid={process.pid}, returncode={process.returncode}")
        return

    children: list[psutil.Process] = owned_children if owned_children is not None else []
    if sys.platform == "win32" and not already_exited:
        try:
            # venv 启动器可能先于实际服务器退出；停止前冻结归属，不能等父进程消失后再查。
            owner = psutil.Process(process.pid)
            children.extend(child for child in owner.children(recursive=True) if child not in children)
        except psutil.NoSuchProcess:
            # 启动器与捕获发生竞态，仍须结算此前已捕获的句柄。
            pass
    if force and sys.platform == "win32":
        # 崩溃恢复场景明确要求硬终止整棵已持有的进程树。
        for child in reversed(children):
            try:
                child.kill()
            except psutil.NoSuchProcess:
                continue
    if stdin_eof and not force:
        assert process.stdin is not None
        process.stdin.close()
        try:
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired as error:
            raise TimeoutError(
                f"stdin EOF 正常停机尚未完成: pid={process.pid}, timeout_seconds={timeout_seconds}"
            ) from error
    else:
        try:
            (process.kill if force else process.terminate)()
            try:
                process.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
        except ProcessLookupError:
            pass
        except Exception as error:
            raise RuntimeError(
                f"无法终止进程: pid={process.pid}, returncode={process.poll()}"
            ) from error
        finally:
            if stdin_eof and process.stdin is not None:
                process.stdin.close()
    if children:
        # 正常关闭时启动器退出不代表服务器已释放监听端口，等待已持有的子进程。
        _, alive = psutil.wait_procs(
            children,
            timeout=max(0, deadline - time.monotonic()) if stdin_eof and not force else timeout_seconds,
        )
        if alive:
            raise RuntimeError(
                f"测试服务器子进程尚未退出: launcher_pid={process.pid}, "
                f"child_pids={[child.pid for child in alive]}"
            )
    if stdin_eof and not force and process.returncode != 0:
        raise RuntimeError(f"stdin EOF 停机失败: pid={process.pid}, returncode={process.returncode}")
    if owned_children is not None:
        owned_children.clear()
    unregister_test_process(process)


def ensure_local_port_available(
    port: int, *, service_name: str, host: str = "127.0.0.1",
) -> None:
    # 只解析主机；原始端口交给bind校验，避免getaddrinfo将越界端口截断为其他端口。
    for family, _, _, _, address in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM):
        with socket.socket(family, socket.SOCK_STREAM) as listener:
            # Windows的REUSEADDR允许重复绑定，空闲检查必须使用独占地址语义。
            port_binding_option = (
                socket.SO_EXCLUSIVEADDRUSE if sys.platform == "win32" else socket.SO_REUSEADDR
            )
            listener.setsockopt(socket.SOL_SOCKET, port_binding_option, 1)
            if family == socket.AF_INET6:
                # 与Node默认双栈监听一致，通配IPv6也须检查IPv4端口冲突。
                listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            try:
                listener.bind((address[0], port, *address[2:]))
            except OSError as error:
                raise RuntimeError(
                    f"{service_name} 测试端口已被占用，拒绝终止未知进程: host={host}, port={port}"
                ) from error


def resolve_workspace_python_executable(project_root: Path) -> Path:
    """只选择当前平台的虚拟环境文件，不回退到其他平台残留的解释器。"""
    executable = project_root / ".venv" / (
        "Scripts/python.exe" if sys.platform == "win32" else "bin/python"
    )
    if executable.is_file():
        return executable

    raise FileNotFoundError(
        f"未找到当前平台的工作区虚拟环境 Python: platform={sys.platform}, expected={executable}"
    )


def workspace_backend_id_for_root(workspace_root: str | Path) -> str:
    project_root = Path.cwd().resolve()
    return resolve_backend_workspace_id(project_root, Path(workspace_root))


def _listener_pid(process: subprocess.Popen[str], port: int, addresses: set[str]) -> int | None:
    """Windows venv 可能由子解释器监听。只认测试持有的进程树。"""
    owner = psutil.Process(process.pid)
    children = owner.children(recursive=True) if sys.platform == "win32" else ()
    for candidate in (owner, *children):
        try:
            connections = candidate.net_connections(kind="tcp")
        except psutil.NoSuchProcess:
            if candidate is owner:
                raise
            continue
        if any(
            connection.status == psutil.CONN_LISTEN
            and connection.laddr.ip in addresses
            and connection.laddr.port == port
            for connection in connections
        ):
            return candidate.pid
    return None


def server_pid(handle: BackendProcess | GatewayProcess) -> int:
    """取就绪服务的事件发布进程，启停仍使用原 Popen 句柄。"""
    pid = _listener_pid(handle.process, handle.port, {"127.0.0.1"})
    if pid is None:
        raise RuntimeError(f"测试服务没有对应监听进程: launcher={handle.process.pid}, port={handle.port}")
    return pid


def wait_for_backend_ready(
    port: int,
    process: subprocess.Popen[str],
    workspace_id: str,
) -> None:
    """在总等待预算内取得 200 健康响应，并核对实际后端的工作区身份。"""
    started = time.monotonic()
    deadline = started + TEST_READY_TIMEOUT_SECONDS
    url = f"http://127.0.0.1:{port}/api/v1/health"
    request = Request(url, headers={"X-Backyard-Workspace-Id": workspace_id})
    last_error: OSError | None = None

    def early_exit(returncode: int) -> RuntimeError:
        return RuntimeError(f"后端进程提前退出: pid={process.pid}, returncode={returncode}, port={port}")

    while (remaining := deadline - time.monotonic()) > 0:
        if (returncode := process.poll()) is not None:
            raise early_exit(returncode)
        # uvicorn 在 lifespan 完成后才监听。提前连接可能选中同一源端口，形成
        # TCP 自连接并留下 TIME_WAIT，反而阻止本次后端绑定正式测试端口。
        try:
            listening = _listener_pid(process, port, {"127.0.0.1"})
        except (psutil.NoSuchProcess, psutil.AccessDenied) as error:
            # 进程退出时 /proc 的 fd 可能先于退出码消失。只用持有的 Popen 确认退出。
            try:
                returncode = process.wait(timeout=min(TEST_LISTENER_POLL_SECONDS, max(0, deadline - time.monotonic())))
            except subprocess.TimeoutExpired:
                raise error from None
            raise early_exit(returncode) from error
        if not listening:
            time.sleep(min(TEST_LISTENER_POLL_SECONDS, max(0, deadline - time.monotonic())))
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            with urlopen(request, timeout=min(1, remaining)) as response:
                if response.status != 200:
                    raise RuntimeError(
                        "Workspace 健康响应不是 200: "
                        f"status={response.status}, workspace_id={workspace_id}, url={url}"
                    )
                payload = json.loads(response.read())
                if not isinstance(payload, dict):
                    raise TypeError("Workspace 健康响应必须是 JSON 对象")
                if payload.get("workspace_id") != workspace_id:
                    raise RuntimeError(
                        "Workspace 测试后端 UUID 不匹配: "
                        f"expected={workspace_id}, "
                        f"actual={payload.get('workspace_id')!r}"
                    )
                return
        except HTTPError as error:
            with error:
                detail = error.read(1200).decode("utf-8", errors="replace")[:300]
            raise RuntimeError(
                "Workspace 健康探针被拒绝: "
                f"status={error.code}, workspace_id={workspace_id}, body={detail}"
            ) from error
        except OSError as error:
            last_error = error
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(0.05, remaining))

    raise TimeoutError(
        f"后端在 {TEST_READY_TIMEOUT_SECONDS} 秒内未就绪，端口: {port}; "
        f"pid={process.pid}, returncode={process.poll()}, elapsed={time.monotonic() - started:.3f}s, "
        f"health={url}, last_error={last_error!r}"
    ) from last_error


def wait_for_http_ok(
    url: str,
    process: subprocess.Popen[str],
    *,
    timeout_seconds: float = TEST_READY_TIMEOUT_SECONDS,
    headers: dict[str, str] | None = None,
) -> None:
    """先确认本地进程监听，再取得 200；监听和 HTTP 共用原总期限。"""
    if timeout_seconds <= 0:
        raise ValueError("HTTP 就绪期限必须大于零")
    started = time.monotonic()
    deadline = started + timeout_seconds
    target = urlsplit(url)
    if target.hostname is None:
        raise ValueError(f"HTTP 就绪地址缺少目标主机: {url}")
    port = target.port or (443 if target.scheme == "https" else 80)
    addresses = {str(address[4][0]) for address in socket.getaddrinfo(target.hostname, port, type=socket.SOCK_STREAM)}
    addresses.update({"0.0.0.0", "::"})
    request = Request(url, headers=headers) if headers is not None else url
    last_error: OSError | None = None
    while (remaining := deadline - time.monotonic()) > 0:
        returncode = process.poll()
        if returncode is not None:
            capture_error: subprocess.TimeoutExpired | None = None
            try:
                stdout, stderr = process.communicate(timeout=min(1, remaining))
            except subprocess.TimeoutExpired as error:
                # 进程已退出不代表派生进程也关闭了管道；诊断超时不能覆盖退出事实。
                capture_error = error
                stdout, stderr = error.output, error.stderr
            stdout, stderr = (
                value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value or ""
                for value in (stdout, stderr)
            )
            failure = RuntimeError(
                "测试进程提前退出: "
                f"pid={process.pid}, returncode={returncode}, url={url}\n"
                f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"
            )
            if capture_error is not None:
                failure.add_note("输出采集超时；以上仅包含当前已捕获的输出，进程退出码来自 poll()。")
            raise failure from capture_error
        try:
            listening = _listener_pid(process, port, addresses)
        except psutil.NoSuchProcess as error:
            raise RuntimeError(f"测试进程在监听前退出: pid={process.pid}, url={url}") from error
        if not listening:
            time.sleep(min(TEST_LISTENER_POLL_SECONDS, max(0, deadline - time.monotonic())))
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            with urlopen(request, timeout=min(1, remaining)) as response:
                if response.status == 200:
                    return
                raise RuntimeError(
                    f"测试健康响应不是 200: status={response.status}, url={url}"
                )
        except HTTPError as error:
            error.close()
            raise RuntimeError(
                f"测试健康探针被拒绝: status={error.code}, url={url}"
            ) from error
        except OSError as error:
            last_error = error
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(0.05, remaining))

    raise TimeoutError(
        f"测试服务在 {timeout_seconds} 秒内未就绪: {url}; "
        f"pid={process.pid}, elapsed={time.monotonic() - started:.3f}s, "
        f"last_error={last_error}"
    ) from last_error


def start_backend_process(
    *,
    workspace_root: str,
    port: int,
    log_name: str,
    debugpy_port: int | None = None,
    asgi_app: str = "app.main:app",
    env_overrides: dict[str, str] | None = None,
    startup_mount: MountedWorkspace | None = None,
    backend_generation: str | None = None,
    env_unset: Sequence[str] = (),
    refresh_user_configuration: bool = True,
    backyard_home: Path | None = None,
    artifacts_dir: Path | None = None,
) -> BackendProcess:
    ensure_local_port_available(port, service_name="Workspace 后端")
    if debugpy_port is not None:
        ensure_local_port_available(debugpy_port, service_name="Workspace debugpy")

    project_root = Path.cwd().resolve()
    python_executable = resolve_workspace_python_executable(project_root)
    backyard_home = (backyard_home or Path(workspace_root).resolve().parent / "backyard-home").resolve()
    observe_test_path(Path(workspace_root), "workspace")
    prepare_test_home(backyard_home, force=refresh_user_configuration)
    workspace_config_path = Path(workspace_root) / ".bkyd" / "workspace.jsonc"
    if not workspace_config_path.is_file():
        raise FileNotFoundError(
            f"启动测试后端前必须先复制工作区配置: {workspace_config_path}"
        )
    env = os.environ.copy()
    env.pop("WORKSPACE_ROOT", None)
    env["PYTHONUNBUFFERED"] = "1"
    env["BACKYARD_RUNTIME_CONTROL_TOKEN"] = TEST_LOCAL_CONTROL_TOKEN
    for name in env_unset:
        env.pop(name, None)
    if env_overrides:
        env.update(env_overrides)
    env["BACKYARD_HOME"] = str(backyard_home)
    backend_workspace_id = resolve_backend_workspace_id(
        project_root,
        Path(workspace_root),
    )
    mount = startup_mount or MountedWorkspace(
        backend_workspace_id, Path(workspace_root).resolve(),
    )
    if mount.workspace_id != backend_workspace_id or mount.workspace_root != Path(workspace_root).resolve():
        raise ValueError("测试 Backend 的 startup mount 与指定工作区身份不一致")
    env["BACKYARD_MOUNTED_WORKSPACES"] = json.dumps(
        [mount.to_payload()], separators=(",", ":"),
    )
    env["BACKYARD_BACKEND_GENERATION"] = backend_generation or f"test_backend_{uuid4().hex}"

    cmd = [str(python_executable)]
    if debugpy_port is not None:
        cmd.extend(
            [
                "-m",
                "debugpy",
                "--listen",
                f"127.0.0.1:{debugpy_port}",
                "--wait-for-client",
            ]
        )
    cmd.extend(
        [
            "-m",
            "app.runtime.http_server",
            asgi_app,
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ]
    )

    log_dir = artifacts_dir or Path(workspace_root) / ".bkyd" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    # 创建失败时回收已打开的日志；成功后交给 BackendProcess 持有。
    with ExitStack() as log_files:
        stdout_file = log_files.enter_context(open(
            log_dir / f"{log_name}.stdout.log", "a", encoding="utf-8",
        ))
        stderr_file = log_files.enter_context(open(
            log_dir / f"{log_name}.stderr.log", "a", encoding="utf-8",
        ))
        popen_at = datetime.now(UTC).isoformat()
        popen_started = time.monotonic()
        process = subprocess.Popen(
            cmd,
            cwd=project_root,
            env=env,
            stdout=stdout_file,
            stderr=stderr_file,
            text=True,
        )
        handle = BackendProcess(
            process=process,
            stdout_file=stdout_file,
            stderr_file=stderr_file,
            port=port,
            workspace_root=workspace_root,
            workspace_id=backend_workspace_id,
        )
        log_files.pop_all()
    register_test_process(handle, lambda: close_backend_process(handle))
    try:
        wait_for_backend_ready(port, process, backend_workspace_id)
    except BaseException as startup_error:
        startup_error.add_note(
            f"Workspace 测试后端启动诊断: pid={process.pid}, Popen_utc={popen_at}, "
            f"elapsed={time.monotonic() - popen_started:.3f}s, workspace={workspace_root}, "
            f"stdout={log_dir / f'{log_name}.stdout.log'}, stderr={log_dir / f'{log_name}.stderr.log'}"
        )
        try:
            close_backend_process(handle)
        except BaseException as cleanup_error:  # noqa: BLE001 - 启动和清理错误一并保留
            raise BaseExceptionGroup(
                "Workspace 测试后端启动失败且清理已启动进程失败",
                [startup_error, cleanup_error],
            ) from None
        raise

    return handle


def close_backend_process(handle: BackendProcess) -> None:
    errors: list[BaseException] = []
    for cleanup in (
        lambda: terminate_process(handle.process),
        handle.stdout_file.close,
        handle.stderr_file.close,
    ):
        try:
            cleanup()
        except BaseException as error:  # noqa: BLE001 - 中断也须释放其余资源，再报告全部错误。
            errors.append(error)
    if errors:
        raise BaseExceptionGroup("Workspace 测试进程及日志清理失败", errors)
    unregister_test_process(handle)
