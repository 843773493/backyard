from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import subprocess
import sys
import time
from pathlib import Path, PureWindowsPath

import httpx
from backyard_process_runtime import (
    OwnedProcess,
    process_supervisor_path,
    spawn_owned_process,
)

from app.core.gateway_credentials import get_gateway_local_token
from app.core.mounted_workspaces import MountedWorkspace, MountedWorkspaceRegistry
from app.core.workspace_identity import (
    WORKSPACE_IDENTITY_PERMISSION_EXIT_CODE,
    WorkspaceIdentityAccessDenied,
    validate_workspace_id,
)
from app.gateway.runtime.process_lifecycle import ManagedProcess, _spawn_logged_process
from app.gateway.runtime.process_logs import ProcessLogStore

GATEWAY_PROCESS_READY_TIMEOUT_SECONDS = 120
WORKSPACE_BACKEND_CONNECTION_DRAIN_TIMEOUT_SECONDS = 2
_WORKSPACE_IDENTITY_TIMEOUT = 30
_GATEWAY_STARTUP_ENVIRONMENT_KEYS = (
    "BACKYARD_CONFIG_CANDIDATE_REF",
    "BACKYARD_CONFIG_GENERATION",
    "BACKYARD_CONFIG_FENCING_TOKEN",
)

logger = logging.getLogger(__name__)


def _local_child_environment() -> dict[str, str]:
    """构造本地子进程环境，隔离 Gateway 自身的 pending 启动契约。"""
    environment = os.environ.copy()
    for key in _GATEWAY_STARTUP_ENVIRONMENT_KEYS:
        environment.pop(key, None)
    environment.pop("BACKYARD_RUNTIME_CONTROL_TOKEN", None)
    environment.pop("BACKYARD_RUNTIME_LOG_SINK", None)
    environment.pop("BACKYARD_RUNTIME_LOGGING", None)
    environment.pop("BACKYARD_LAUNCHER_CONTROL", None)
    return environment


# Uvicorn 命令行只接受整数秒；向上取整，避免缩短配置的优雅关闭期限。
def _uvicorn_graceful_shutdown_timeout_arg(timeout_seconds: float) -> str:
    return str(max(1, math.ceil(timeout_seconds)))


def resolve_python_executable() -> Path:
    configured = os.environ.get("BACKYARD_PYTHON_BIN")
    if configured:
        executable = Path(configured).expanduser()
        is_absolute = (
            PureWindowsPath(executable).is_absolute()
            if os.name == "nt"
            else executable.is_absolute()
        )
        if not is_absolute:
            raise ValueError(f"BACKYARD_PYTHON_BIN 必须是绝对路径: {configured}")
        # 不解引用 venv 的 python 符号链接；真实路径会丢失 pyvenv.cfg 上下文。
        return executable
    return Path(sys.executable).absolute()


def resolve_backend_workspace_ids(
    project_root: Path,
    workspace_roots: tuple[Path, ...],
    *,
    initialize: bool = True,
    check_mount_access: bool = False,
) -> tuple[str, ...]:
    """通过一次 Workspace CLI 调用取得多份 UUID；恢复必须只读。"""
    return _query_backend_workspace_ids(project_root, workspace_roots,
        initialize=initialize, check_mount_access=check_mount_access)


def _query_backend_workspace_ids(
    project_root: Path,
    workspace_roots: tuple[Path, ...],
    *,
    initialize: bool,
    check_mount_access: bool = False,
    allow_missing: bool = False,
) -> tuple[str, ...]:
    if not workspace_roots:
        return ()

    try:
        resolved_project_root = project_root.expanduser().resolve(strict=True)
        resolved_workspace_roots = tuple(
            workspace_root.expanduser().resolve(strict=True)
            for workspace_root in workspace_roots
        )
    except OSError as error:
        logger.exception("Workspace backend UUID CLI 目录访问失败")
        raise type(error)(error.errno, "Workspace backend UUID CLI 目录访问失败") from error
    for workspace_root in resolved_workspace_roots:
        if not workspace_root.is_dir():
            logger.error("工作区根不是目录: %s", workspace_root)
            raise NotADirectoryError("工作区根不是目录")

    command = [str(resolve_python_executable()), "-m", "app.core.workspace_identity"]
    cli_input = None
    if len(resolved_workspace_roots) == 1:
        command.extend(("--workspace-root", str(resolved_workspace_roots[0])))
    else:
        command.append("--workspace-roots-stdin")
        cli_input = json.dumps([str(root) for root in resolved_workspace_roots]).encode()
    if not initialize:
        command.append("--read-only")
    if allow_missing:
        command.append("--allow-missing")
    if check_mount_access:
        command.append("--check-mount-access")

    try:
        deadline = time.monotonic() + _WORKSPACE_IDENTITY_TIMEOUT
        process = spawn_owned_process(
            process_supervisor_path(resolved_project_root), command,
            cwd=resolved_project_root,
            env=_local_child_environment(),
            stdin=subprocess.PIPE if cli_input is not None else None,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            startup_timeout=_WORKSPACE_IDENTITY_TIMEOUT,
        )
        code, stdout, stderr = process.capture(timeout=max(0, deadline - time.monotonic()), stdin=cli_input)
    except OSError as error:
        logger.exception("Workspace backend UUID CLI 启动失败")
        raise type(error)(error.errno, "Workspace backend UUID CLI 启动失败") from error
    except subprocess.TimeoutExpired as error:
        logger.exception(
            "Workspace backend UUID CLI 超时: stdout=%r, stderr=%r",
            error.stdout, error.stderr,
        )
        raise subprocess.TimeoutExpired("Workspace backend UUID CLI", _WORKSPACE_IDENTITY_TIMEOUT) from error
    output = stdout.decode(errors="replace")
    diagnostics = stderr.decode(errors="replace")
    try:
        if code != 0:
            operation = "Workspace 新挂载预检" if check_mount_access else "Workspace backend UUID CLI 执行"
            if code == WORKSPACE_IDENTITY_PERMISSION_EXIT_CODE:
                raise WorkspaceIdentityAccessDenied(f"{operation}遇到文件系统权限拒绝")
            raise RuntimeError(f"{operation}失败: exit={code}")
        if diagnostics:
            raise RuntimeError(
                "Workspace backend UUID CLI 成功时 stderr 必须为空: "
                "收到非空诊断输出"
            )
        workspace_ids = output.splitlines()
        if not output.endswith("\n") or len(workspace_ids) != len(
            resolved_workspace_roots
        ):
            expected_output = (
                "只输出一行 UUID"
                if len(resolved_workspace_roots) == 1
                else f"只输出 {len(resolved_workspace_roots)} 行 UUID"
            )
            raise TypeError(
                f"Workspace backend UUID CLI 必须{expected_output}: "
                "输出行数或换行符不符合协议"
            )

        for workspace_id in workspace_ids:
            if not workspace_id and allow_missing:
                continue
            try:
                validate_workspace_id(workspace_id)
            except RuntimeError as error:
                raise ValueError(
                    f"Workspace backend UUID CLI 输出成员身份不符合协议: {error}"
                ) from error
        return tuple(workspace_ids)
    except (RuntimeError, TypeError, ValueError):
        logger.error(
            "Workspace backend UUID CLI 输出无效: roots=%s, exit=%s, stdout=%r, stderr=%r",
            resolved_workspace_roots, code, output, diagnostics,
        )
        raise


def resolve_backend_workspace_id(
    project_root: Path,
    workspace_root: Path,
    *,
    initialize: bool = True,
) -> str:
    """取得单个 Workspace UUID；恢复必须只读，不得重建缺失身份。"""
    return resolve_backend_workspace_ids(
        project_root,
        (workspace_root,),
        initialize=initialize,
    )[0]


def find_backend_workspace_id(project_root: Path, workspace_root: Path) -> str | None:
    """由原 Workspace 身份 owner 区分尚未初始化和读取失败。"""
    workspace_id, = _query_backend_workspace_ids(project_root, (workspace_root,),
        initialize=False, allow_missing=True)
    return workspace_id or None


async def wait_for_http_ok(
    url: str,
    process: subprocess.Popen[str] | OwnedProcess | None = None,
    *,
    request_timeout_seconds: float = 2,
    poll_interval_seconds: float = 0.5,
) -> None:
    deadline = asyncio.get_running_loop().time() + GATEWAY_PROCESS_READY_TIMEOUT_SECONDS
    last_error: Exception | None = None
    async with httpx.AsyncClient(timeout=request_timeout_seconds, trust_env=False) as client:
        while asyncio.get_running_loop().time() < deadline:
            if process is not None and (exit_code := process.poll()) is not None:
                raise RuntimeError(
                    "进程提前退出: "
                    f"pid={process.pid}, returncode={exit_code}, url={url}"
                )
            try:
                response = await client.get(
                    url,
                    headers={"X-Local-Token": "local-dev-token"},
                )
                if response.status_code == 200:
                    return
                last_error = RuntimeError(
                    f"健康检查返回 {response.status_code}: {response.text[:300]}"
                )
            except (httpx.HTTPError, RuntimeError) as error:
                last_error = error
            await asyncio.sleep(poll_interval_seconds)

    detail = f"，最后错误: {last_error}" if last_error else ""
    raise TimeoutError(
        f"目标服务在 {GATEWAY_PROCESS_READY_TIMEOUT_SECONDS} 秒内未就绪: {url}{detail}"
    )


def start_local_backend_process(
    *,
    project_root: Path,
    mounts: tuple[MountedWorkspace, ...],
    backend_generation: str,
    port: int,
    log_dir: Path,
    extra_env: dict[str, str] | None = None,
    logging_startup: dict[str, object] | None = None,
    debug_port: int | None = None,
    asgi_app: str = "app.main:app",
    connection_drain_timeout_seconds: float = (
        WORKSPACE_BACKEND_CONNECTION_DRAIN_TIMEOUT_SECONDS
    ),
) -> ManagedProcess:
    if not mounts:
        raise ValueError("启动 Backend 必须提供工作区挂载集合")
    if not backend_generation.strip():
        raise ValueError("启动 Backend 必须提供 generation")
    python_executable = resolve_python_executable()
    env = _local_child_environment()
    env["BACKYARD_PROJECT_ROOT"] = str(project_root)
    env["BACKYARD_BACKEND_GENERATION"] = backend_generation
    env[MountedWorkspaceRegistry.ENVIRONMENT_VARIABLE] = json.dumps(
        [mount.to_payload() for mount in mounts], separators=(",", ":"),
    )
    env["PYTHONUNBUFFERED"] = "1"
    if extra_env:
        env.update(extra_env)
    env["BACKYARD_RUNTIME_CONTROL_TOKEN"] = get_gateway_local_token()
    if logging_startup is not None:
        env["BACKYARD_RUNTIME_LOGGING"] = json.dumps(logging_startup, separators=(",", ":"))
    command = [str(python_executable)]
    if debug_port is not None:
        command.extend(
            [
                "-m",
                "debugpy",
                "--listen",
                f"127.0.0.1:{debug_port}",
            ]
        )
    command.extend(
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
            "--timeout-graceful-shutdown",
            _uvicorn_graceful_shutdown_timeout_arg(connection_drain_timeout_seconds),
        ]
    )
    log_store = ProcessLogStore(log_dir)
    log_path = log_store.path_for("backend", port)
    log_file = log_store.open("backend", port)
    process = _spawn_logged_process(
        command,
        log_file=log_file,
        cwd=project_root,
        env=env,
    )
    logger.info(
        "启动工作区后端: pid=%s port=%s workspace=%s log=%s",
        process.pid,
        port,
        ",".join(mount.workspace_id for mount in mounts),
        log_path,
    )
    return ManagedProcess(process=process, log_file=log_file)
