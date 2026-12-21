"""从目标主机的 TCP 监听套接字取得可展示的进程身份。"""

from __future__ import annotations

import asyncio
import logging
import re
import subprocess
import sys
import time
from ipaddress import IPv4Address, IPv6Address, ip_address
from pathlib import Path

import psutil
from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from backyard_process_runtime import (
    OwnedProcess,
    process_supervisor_path,
    spawn_owned_process,
)

from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.ssh_command import build_ssh_command
from app.schemas.gateway.port_forwarding import PortForwardProcessDTO

from .hosts import SshHost

logger = logging.getLogger(__name__)
Endpoint = tuple[str, str, int]
Listener = tuple[str, int, PortForwardProcessDTO]
_SS_PROCESS = re.compile(r'"([^"]+)",pid=(\d+)')
_REMOTE_OUTPUT_LIMIT = 1024 * 1024


def _ip(value: str) -> IPv4Address | IPv6Address | None:
    try:
        result = ip_address(value.strip("[]").split("%", 1)[0])
    except ValueError:
        return None
    return (result.ipv4_mapped or result) if isinstance(result, IPv6Address) else result


def _match(target: str, bound: str, local_addresses: set[str]) -> bool:
    if bound == "*":
        return target == "localhost" or target in local_addresses or bool((address := _ip(target)) and address.is_loopback)
    address, listener = _ip(target), _ip(bound)
    if listener is None:
        return False
    if target == "localhost":
        return listener.is_loopback or listener.is_unspecified
    if address is None:
        return False
    return address == listener or (
        listener.is_unspecified and listener.version == address.version
        and (address.is_loopback or target in local_addresses)
    )


def _local_listeners(ports: set[int]) -> tuple[list[Listener], set[str]]:
    names: dict[int, str] = {}
    listeners: list[Listener] = []
    for connection in psutil.net_connections(kind="tcp"):
        if connection.status != psutil.CONN_LISTEN or connection.pid is None or connection.laddr.port not in ports:
            continue
        pid = connection.pid
        if pid not in names:
            try:
                names[pid] = psutil.Process(pid).name()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                names[pid] = ""
        if names[pid]:
            listeners.append((connection.laddr.ip, connection.laddr.port, PortForwardProcessDTO(name=names[pid], pid=pid)))
    addresses = {entry.address for entries in psutil.net_if_addrs().values() for entry in entries}
    return listeners, addresses


def _remote_listeners(format_name: str, body: str) -> list[Listener]:
    listeners: list[Listener] = []
    pid, name = 0, ""
    for line in body.splitlines():
        if format_name == "ss":
            fields = line.split(maxsplit=5)
            if len(fields) < 6 or fields[0] != "LISTEN":
                continue
            endpoint, processes = fields[3], _SS_PROCESS.findall(fields[5])
        else:
            key, value = line[:1], line[1:]
            if key == "p":
                pid, name = (int(value) if value.isdecimal() else 0), ""
            if key == "c":
                name = value
            if key != "n" or not pid or not name:
                continue
            endpoint, processes = value, [(name, str(pid))]
        address, _, port = endpoint.rpartition(":")
        if not port.isdecimal():
            continue
        for process_name, process_pid in processes:
            name_for_display = "".join(char for char in process_name if char.isprintable())[:120]
            if name_for_display:
                listeners.append((address, int(port), PortForwardProcessDTO(name=name_for_display, pid=int(process_pid))))
    return listeners


async def _scan_ssh(host: SshHost, ports: set[int]) -> list[Listener]:
    ss_filter = " or ".join(f"sport = :{port}" for port in sorted(ports))
    lsof_filters = " ".join(f"-iTCP:{port}" for port in sorted(ports))
    # 从已验证的目标端口号生成过滤表达式，远端命令不包含用户输入的地址或名称。
    remote_command = (
        f"if command -v ss >/dev/null 2>&1; then printf 'ss\\n'; LC_ALL=C ss -H -ltnp '( {ss_filter} )'; "
        "elif command -v lsof >/dev/null 2>&1; then printf 'lsof\\n'; "
        f"LC_ALL=C lsof -nP -a {lsof_filters} -sTCP:LISTEN -Fpcn; else exit 127; fi"
    )
    command = build_ssh_command(
        host=host.host, port=host.port, username=host.username,
        private_key_path=str(host.private_key_path) if host.private_key_path else None,
        ssh_config_host=host.ssh_config_host,
        extra_arguments=["-T", "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=4",
                         "-o", "RemoteCommand=none", "-o", "ForkAfterAuthentication=no"],
        remote_command=remote_command,
    )
    code, output = await _run_scan(command)
    format_name, _, body = output.partition("\n")
    if (format_name, code) not in {("ss", 0), ("lsof", 0), ("lsof", 1)}:
        raise OSError(f"目标主机进程查询失败，SSH 退出码 {code}")
    return _remote_listeners(format_name, body)


async def _run_scan(command: list[str]) -> tuple[int, str]:
    timeout = 8
    deadline = time.monotonic() + timeout
    process: OwnedProcess | None = None
    reader: asyncio.Task[tuple[int, bytes]] | None = None

    def start() -> OwnedProcess:
        nonlocal process
        # 线程创建成功即登记，取消启动的调用方也能收回原进程。
        process = spawn_owned_process(
            process_supervisor_path(Path.cwd()), command, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, startup_timeout=timeout,
        )
        return process

    try:
        child = await run_sync_shielded(start)
        reader = asyncio.create_task(asyncio.to_thread(
            child.capture_stdout, limit=_REMOTE_OUTPUT_LIMIT, deadline=deadline,
        ))
        code, output = await asyncio.shield(reader)
    except asyncio.CancelledError as cancelled:
        if process is None:
            raise
        owned = process

        async def settle() -> None:
            owned.close_owner()
            if reader is not None:
                await reader
            else:
                assert owned.stdout is not None
                with owned.stdout:
                    await asyncio.to_thread(owned.wait, timeout=3)

        try:
            await run_cleanup_shielded(settle)
        except Exception as cleanup_error:
            raise cancelled from cleanup_error
        raise
    return code, output.decode(errors="replace")


async def inspect_processes(host: SshHost | None, endpoints: set[Endpoint]) -> dict[Endpoint, PortForwardProcessDTO]:
    ports = {endpoint[2] for endpoint in endpoints}
    if host is not None:
        listeners, local_addresses = await _scan_ssh(host, ports), set()
    elif sys.platform == "darwin":
        # macOS 的系统连接表通常要求 root；lsof 可以读取当前用户的监听套接字。
        code, body = await _run_scan(["lsof", "-nP", "-a", *(f"-iTCP:{port}" for port in sorted(ports)), "-sTCP:LISTEN", "-Fpcn"])
        if code not in {0, 1}:
            raise OSError(f"本机进程查询失败，lsof 退出码 {code}")
        listeners, local_addresses = _remote_listeners("lsof", body), set()
    else:
        listeners, local_addresses = await run_sync_shielded(_local_listeners, ports)
    by_port: dict[int, list[tuple[str, PortForwardProcessDTO]]] = {}
    for bound, port, process in listeners:
        by_port.setdefault(port, []).append((bound, process))
    results: dict[Endpoint, PortForwardProcessDTO] = {}
    for endpoint in endpoints:
        _, address, port = endpoint
        matches = {process.pid: process for bound, process in by_port.get(port, ())
                   if _match(address.lower(), bound, local_addresses)}
        if len(matches) == 1:
            results[endpoint] = next(iter(matches.values()))
    return results
