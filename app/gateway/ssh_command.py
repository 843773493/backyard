from __future__ import annotations

import errno
import os
import shutil
import subprocess
import sys
import time
from io import BytesIO, TextIOWrapper
from pathlib import Path

from backyard_process_runtime import process_supervisor_path, spawn_owned_process

from app.core.env import get_project_root


def ssh_executable() -> str:
    if sys.platform != "win32":
        return "ssh"
    if executable := shutil.which("ssh.exe"):
        return str(Path(executable).absolute())
    if system_root := os.environ.get("SystemRoot"):
        executable = Path(system_root) / "System32" / "OpenSSH" / "ssh.exe"
        if executable.is_file():
            return str(executable)
    raise FileNotFoundError(errno.ENOENT, "找不到 Windows OpenSSH 客户端", "ssh.exe")


def _capture_windows_ssh(command: list[str], deadline: float) -> tuple[int, bytes, bytes]:
    # Windows OpenSSH 向同步匿名管道写完第一段后可能一直等待。两个写端均须支持重叠 I/O。
    import msvcrt
    from asyncio.windows_utils import pipe
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import ExitStack

    with ExitStack() as streams:
        def output_pipe():
            reader, writer = pipe(overlapped=(False, True))
            return (
                streams.enter_context(os.fdopen(msvcrt.open_osfhandle(reader, os.O_RDONLY | os.O_BINARY), "rb")),
                streams.enter_context(os.fdopen(msvcrt.open_osfhandle(writer, os.O_WRONLY | os.O_BINARY), "wb")),
            )

        stdout, out_writer = output_pipe()
        stderr, err_writer = output_pipe()
        with ThreadPoolExecutor(max_workers=2) as readers:
            with out_writer, err_writer:
                out = readers.submit(stdout.read)
                err = readers.submit(stderr.read)
                process = spawn_owned_process(
                    process_supervisor_path(get_project_root()), command, stdin=subprocess.DEVNULL,
                    stdout=out_writer, stderr=err_writer, startup_timeout=max(0, deadline - time.monotonic()),
                )
            try:
                code = process.wait(timeout=max(0, deadline - time.monotonic()))
            except BaseException:
                process.close_owner()
                process.wait(timeout=3)
                raise
            return code, out.result(), err.result()


def capture_ssh_command(
    command: list[str], *, timeout: float = 10, encoding: str | None = None,
) -> subprocess.CompletedProcess[str]:
    deadline = time.monotonic() + timeout
    if sys.platform == "win32":
        code, stdout, stderr = _capture_windows_ssh(command, deadline)
    else:
        process = spawn_owned_process(
            process_supervisor_path(get_project_root()), command, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            startup_timeout=timeout,
        )
        code, stdout, stderr = process.capture(timeout=max(0, deadline - time.monotonic()))
    with (
        TextIOWrapper(BytesIO(stdout), encoding=encoding) as out,
        TextIOWrapper(BytesIO(stderr), encoding=encoding, errors="replace" if encoding else None) as err,
    ):
        return subprocess.CompletedProcess(command, code, out.read(), err.read())


def ssh_path_option(name: str, value: str) -> str:
    # OpenSSH 没有字面 ${...} 的转义语法，禁止静默改读环境变量展开后的路径。
    if "${" in value:
        raise ValueError(f"{name} 路径不支持 OpenSSH 环境变量语法: {value}")
    if os.name == "nt":
        value = value.replace("\\", "/")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    # Git for Windows 的 OpenSSH 会拒绝不含空白、却额外包了引号的选项值。
    if '"' in value or any(character.isspace() for character in value):
        escaped = f'"{escaped}"'
    return f"{name}={escaped}"


def build_ssh_command(
    *,
    host: str,
    port: int,
    username: str,
    private_key_path: str | None,
    ssh_config_host: str | None,
    extra_arguments: list[str] | None = None,
    remote_command: str | None = None,
) -> list[str]:
    command = [ssh_executable()]
    if extra_arguments:
        command.extend(extra_arguments)
    if ssh_config_host:
        destination = ssh_config_host
    else:
        if not private_key_path:
            raise ValueError("显式 SSH 连接缺少 private_key_path")
        command.extend(
            [
                "-o",
                ssh_path_option("IdentityFile", str(Path(private_key_path).expanduser().resolve())),
                "-p",
                str(port),
            ]
        )
        destination = f"{username}@{host}"
    command.extend(["-o", "BatchMode=yes"])
    known_hosts_file = os.environ.get("BACKYARD_GATEWAY_SSH_KNOWN_HOSTS_FILE")
    if known_hosts_file:
        command.extend(
            [
                "-o",
                ssh_path_option("UserKnownHostsFile", str(Path(known_hosts_file).expanduser().resolve())),
                "-o",
                "StrictHostKeyChecking=accept-new",
            ]
        )
    command.append(destination)
    if remote_command is not None:
        command.append(remote_command)
    return command
