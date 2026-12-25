from __future__ import annotations

import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from app.core.filesystem import restrict_private_path_access
from app.gateway.runtime.process_lifecycle import ManagedProcess, _spawn_logged_process
from app.gateway.runtime.process_logs import ProcessLogStore
from app.gateway.service_types import LocalForwardSpec
from app.gateway.ssh_command import (
    build_ssh_command,
    capture_ssh_command,
    ssh_executable,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SshPortForwardSpec:
    direction: str
    listen_address: str
    listen_port: int
    destination_address: str
    destination_port: int

    def argument(self) -> str:
        def address(value: str) -> str:
            return f"[{value}]" if ":" in value else value
        return (
            f"{address(self.listen_address)}:{self.listen_port}:"
            f"{address(self.destination_address)}:{self.destination_port}"
        )


def start_ssh_tunnel_process(
    *,
    host: str,
    port: int,
    username: str,
    private_key_path: Path | None,
    ssh_config_host: str | None,
    forwards: tuple[LocalForwardSpec, ...],
    log_dir: Path,
) -> ManagedProcess:
    if not forwards:
        raise ValueError("SSH 隧道至少需要一个端口转发")
    process, _, _ = _start_ssh_forward_process(
        host=host,
        port=port,
        username=username,
        private_key_path=private_key_path,
        ssh_config_host=ssh_config_host,
        forwards=tuple(
            SshPortForwardSpec(
                "L", "127.0.0.1", forward.local_port, forward.remote_host, forward.remote_port,
            )
            for forward in forwards
        ),
        log_dir=log_dir,
        log_role="ssh-tunnel",
        log_instance=forwards[0].local_port,
        verbose=False,
    )
    return process


def _effective_forward_config(
    *,
    host: str,
    port: int,
    username: str,
    private_key_path: Path | None,
    ssh_config_host: str | None,
) -> str:
    command = build_ssh_command(
        host=host,
        port=port,
        username=username,
        private_key_path=(
            str(private_key_path) if private_key_path is not None else None
        ),
        ssh_config_host=ssh_config_host,
        extra_arguments=["-G"],
    )
    result = capture_ssh_command(command)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "ssh -G 没有输出"
        raise RuntimeError(f"无法检查 SSH 有效配置: {detail}")
    # 只剔除已有转发；保留 ssh -G 已解析的 ProxyJump、认证、端口及已知主机规则。
    # 使用独立配置，避免 Host 自带的 LocalForward／RemoteForward 干扰本条规则。
    target = ssh_config_host or host
    lines = [f"Host {target}"]
    single_path_options = {"identityfile", "certificatefile", "identityagent", "controlpath",
                           "revokedhostkeys", "securitykeyprovider", "pkcs11provider", "xauthlocation"}
    has_proxy_jump = False
    for line in result.stdout.splitlines():
        key, _, value = line.partition(" ")
        option = key.lower()
        if option in {"host", "localforward", "remoteforward", "dynamicforward"}:
            continue
        if option == "proxyjump" and value.lower() != "none":
            has_proxy_jump = True
        if option in single_path_options:
            value = '"' + value.replace('"', '\\"') + '"'
        lines.append(f"{key} {value}")
    if has_proxy_jump:
        # ProxyJump 子 SSH 继承 -F，跳板机仍读取原配置。直连只读取已解析的快照。
        lines.append(f"Host * !{target}")
        system_config = (Path(os.environ["PROGRAMDATA"]) / "ssh/ssh_config"
                         if os.name == "nt" else Path("/etc/ssh/ssh_config"))
        for original in (Path.home() / ".ssh/config", system_config):
            lines.append('Include "' + original.as_posix().replace('"', '\\"') + '"')
    return "\n".join(lines) + "\n"


@dataclass(slots=True)
class _SshForwardProcess(ManagedProcess):
    configuration_path: Path | None = None

    def _release_log(self) -> None:
        ManagedProcess._release_log(self)
        if self.configuration_path is not None:
            self.configuration_path.unlink(missing_ok=True)


def start_ssh_port_forward_process(
    *,
    host: str,
    port: int,
    username: str,
    private_key_path: Path | None,
    ssh_config_host: str | None,
    forward: SshPortForwardSpec,
    log_dir: Path,
    forward_id: str,
) -> tuple[ManagedProcess, Path, int]:
    return _start_ssh_forward_process(
        host=host,
        port=port,
        username=username,
        private_key_path=private_key_path,
        ssh_config_host=ssh_config_host,
        forwards=(forward,),
        log_dir=log_dir,
        log_role="ssh-port-forward",
        log_instance=forward_id,
        verbose=True,
    )


def _start_ssh_forward_process(
    *,
    host: str,
    port: int,
    username: str,
    private_key_path: Path | None,
    ssh_config_host: str | None,
    forwards: tuple[SshPortForwardSpec, ...],
    log_dir: Path,
    log_role: str,
    log_instance: str | int,
    verbose: bool,
) -> tuple[ManagedProcess, Path, int]:
    configuration = _effective_forward_config(
        host=host,
        port=port,
        username=username,
        private_key_path=private_key_path,
        ssh_config_host=ssh_config_host,
    )
    forward_arguments = [
        "-N",
        "-T",
        # 快照已移除外部转发。ClearAllForwardings=yes 也会清除这里显式传入的规则。
        "-o",
        "ClearAllForwardings=no",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=3",
        "-o",
        "ControlMaster=no",
        "-o",
        "ControlPath=none",
        "-o",
        "CanonicalizeHostname=no",
        "-o",
        "ForkAfterAuthentication=no",
    ]
    if verbose:
        forward_arguments.append("-v")
    for forward in forwards:
        forward_arguments.extend([f"-{forward.direction}", forward.argument()])

    log_store = ProcessLogStore(log_dir)
    log_path = log_store.path_for(log_role, log_instance)
    log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, filename = tempfile.mkstemp(prefix=f"{log_instance}-", suffix=".ssh-config", dir=log_dir)
    configuration_path = Path(filename)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            restrict_private_path_access(configuration_path, descriptor=stream.fileno())
            stream.write(configuration)
        command = [ssh_executable(), "-F", str(configuration_path), *forward_arguments, "--", ssh_config_host or f"{username}@{host}"]
        log_file = log_store.open(log_role, log_instance, inherited_stream=True)
        log_start = os.fstat(log_file.fileno()).st_size if verbose else 0
        # Windows 会保持工作目录句柄。SSH 的配置和日志均属于运行时数据，不能占用安装目录。
        process = _spawn_logged_process(
            command, log_file=log_file, cwd=log_dir.resolve() if os.name == "nt" else None,
            owned_by_gateway=True,
        )
    except BaseException as error:
        try:
            configuration_path.unlink()
        except OSError as cleanup_error:
            error.add_note(f"SSH 转发启动失败后的配置清理失败: {cleanup_error!r}")
        raise
    logger.info(
        "启动 SSH 转发: pid=%s destination=%s forwards=%s log=%s",
        process.pid,
        ssh_config_host or host,
        len(forwards),
        log_path,
    )
    return _SshForwardProcess(process=process, log_file=log_file, configuration_path=configuration_path), log_path, log_start
