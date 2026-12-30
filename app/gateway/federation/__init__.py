from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import shlex
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal, cast

import httpx
from backyard_plugin_sdk.lifecycle import run_cleanup_shielded

from app.core.identifier import create_prefixed_id, validate_gateway_id
from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.credentials import FederationCredential
from app.gateway.proxy_upstream import send_upstream_request
from app.gateway.runtime.process_lifecycle import ManagedProcess
from app.gateway.runtime.process_ports import allocate_ssh_tunnel_port
from app.gateway.runtime.ssh_process import start_ssh_tunnel_process
from app.gateway.runtime.workspace import WorkspaceRuntime
from app.gateway.runtime.workspace_process import wait_for_http_ok
from app.gateway.service_types import LocalForwardSpec
from app.gateway.ssh_command import build_ssh_command, capture_ssh_command
from app.protocol.federation import (
    FEDERATION_DEADLINE_EXCEEDED,
    FederationError,
)
from app.schemas.gateway.federation import FederationWorkspaceDTO

logger = logging.getLogger(__name__)

FEDERATION_PROTOCOL_VERSION = 2
#: SSH 环境探测与签发共享同一有限期限。
PAIRING_SSH_TIMEOUT_SECONDS = 30.0
# CMD 和 PowerShell 分别展开一个变量，POSIX shell 不会把它们展开为 Windows_NT。
PAIRING_OS_PROBE = "echo %OS% $env:OS"
_PAIRING_CLI_MISSING = "未找到支持目标运行时签发的 Backyard CLI，请升级 CLI 或配置 remote_pair_command"


def _installed_pairing_command(*, windows: bool, arguments: list[str]) -> str:
    arguments = ["--owner-runtime=delegate", *arguments]
    if not windows:
        script = """
for cli in "$(command -v bkyd)" "$(command -v bkyd-insiders)" \
    "$HOME/.local/bin/bkyd" "$HOME/.local/bin/bkyd-insiders"; do
    if [ ! -x "$cli" ]; then continue; fi
    help=$("$cli" gateway issue-federation-token --help 2>/dev/null) || continue
    case "$help" in
        *--owner-runtime*) exec "$cli" gateway issue-federation-token "$@" ;;
    esac
done
printf '%s\\n' "$0" >&2
exit 127
"""
        return shlex.join(["sh", "-c", script, _PAIRING_CLI_MISSING, *arguments])

    # 桌面安装器将自定义安装位置登记到当前用户；两个发行版均提供 bkyd.cmd。
    # EncodedCommand 让 CMD 和 PowerShell 默认 shell 使用完全相同的引号语义。
    parameters = " ".join("'" + value.replace("'", "''") + "'" for value in arguments)
    script = rf"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$candidates = @(Get-Command bkyd.cmd,bkyd-insiders.cmd -All -CommandType Application -ErrorAction Ignore |
    Select-Object -ExpandProperty Source)
foreach ($product in 'Backyard', 'Backyard Insiders') {{
    $key = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\$product"
    if (-not (Test-Path -LiteralPath $key)) {{ continue }}
    $root = (Get-Item -LiteralPath $key).GetValue('InstallLocation')
    if (-not $root) {{ continue }}
    $candidates += Join-Path $root 'bkyd.cmd'
}}
foreach ($cli in ($candidates | Select-Object -Unique)) {{
    if (-not (Test-Path -LiteralPath $cli -PathType Leaf)) {{ continue }}
    $ErrorActionPreference = 'SilentlyContinue'
    $help = (& $cli gateway issue-federation-token --help 2>$null) -join "`n"
    $ErrorActionPreference = 'Stop'
    if ($LASTEXITCODE -ne 0 -or -not $help.Contains('--owner-runtime')) {{ continue }}
    & $cli gateway issue-federation-token {parameters}
    exit $LASTEXITCODE
}}
[Console]::Error.WriteLine('{_PAIRING_CLI_MISSING}')
exit 127
"""
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return f"powershell.exe -NoProfile -NonInteractive -EncodedCommand {encoded}"


@dataclass(frozen=True, slots=True)
class ReverseGatewayAccess:
    fingerprint: str
    revision: str
    status: Literal["unconfirmed", "pending", "allowed", "blocked"]

    @classmethod
    def from_registry_record(cls, value: object) -> ReverseGatewayAccess:
        if isinstance(value, dict):
            fingerprint, revision, status = (value.get(key) for key in ("fingerprint", "revision", "status"))
            if isinstance(fingerprint, str) and isinstance(revision, str) and status in ("unconfirmed", "pending", "allowed", "blocked"):
                return cls(fingerprint, revision, status)
        raise ValueError("Gateway registry 反向访问授权记录无效")


@dataclass(frozen=True, slots=True)
class RemoteGatewayConnection:
    connection_id: str
    name: str
    host: str
    port: int
    username: str
    private_key_path: str | None
    ssh_config_host: str | None
    remote_gateway_port: int
    remote_gateway_id: str
    protocol_version: int
    source_owner: Literal["config", "manual"]
    connection_error: str | None = None
    remote_pair_command: str | None = None
    remote_config_event_cursor: int | None = None
    remote_config_state: str | None = None
    remote_restart_required: bool = False
    remote_candidate_ref: str | None = None
    enabled: bool = True
    reverse_access: ReverseGatewayAccess | None = None
    # 配对候选没有登记身份。只有注册表提交时分配，连接参数相等不能证明是原登记。
    registration_id: str = field(default="", compare=False)

    @classmethod
    def from_registry_record(cls, item: dict[str, object]) -> RemoteGatewayConnection:
        """运行恢复与显式预检共用同一连接记录合同。"""
        source_owner = item.get("source_owner")
        if source_owner not in {"config", "manual"}:
            raise ValueError(
                "Gateway registry 远程 Gateway 连接 source_owner 非法，"
                "只接受 config 或 manual: "
                f"connection_id={item.get('connection_id')}, "
                f"source_owner={source_owner!r}"
            )
        remote_config_event_cursor = item.get("remote_config_event_cursor")
        if remote_config_event_cursor is not None and (
            isinstance(remote_config_event_cursor, bool)
            or not isinstance(remote_config_event_cursor, int)
            or remote_config_event_cursor < 0
        ):
            raise ValueError(
                "Gateway registry 远程连接 remote_config_event_cursor 必须是非负整数或 null"
            )
        for key in ("remote_config_state", "remote_candidate_ref"):
            if item.get(key) is not None and not isinstance(item[key], str):
                raise ValueError(
                    f"Gateway registry 远程连接 {key} 必须是字符串或 null"
                )
        remote_restart_required = item.get("remote_restart_required", False)
        if not isinstance(remote_restart_required, bool):
            raise ValueError(
                "Gateway registry 远程连接 remote_restart_required 必须是布尔值"
            )
        enabled = item.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError("Gateway registry 远程连接 enabled 必须是布尔值")
        return cls(
            connection_id=str(item["connection_id"]),
            name=str(item["name"]),
            host=str(item["host"]),
            port=int(cast(int | str, item["port"])),
            username=str(item["username"]),
            private_key_path=(
                str(item["private_key_path"])
                if item.get("private_key_path") is not None
                else None
            ),
            ssh_config_host=(
                str(item["ssh_config_host"])
                if item.get("ssh_config_host") is not None
                else None
            ),
            remote_gateway_port=int(cast(int | str, item["remote_gateway_port"])),
            remote_gateway_id=str(item["remote_gateway_id"]),
            protocol_version=int(cast(int | str, item["protocol_version"])),
            connection_error=(
                str(item["connection_error"])
                if item.get("connection_error") is not None
                else None
            ),
            remote_pair_command=(
                str(item["remote_pair_command"])
                if item.get("remote_pair_command") is not None
                else None
            ),
            source_owner=cast(Literal["config", "manual"], source_owner),
            remote_config_event_cursor=remote_config_event_cursor,
            remote_config_state=cast(str | None, item.get("remote_config_state")),
            remote_restart_required=remote_restart_required,
            remote_candidate_ref=cast(str | None, item.get("remote_candidate_ref")),
            enabled=enabled,
            reverse_access=(ReverseGatewayAccess.from_registry_record(item["reverse_access"])
                            if item.get("reverse_access") is not None else None),
        )


def build_remote_gateway_connection_id(
    *,
    host: str,
    port: int,
    username: str,
    remote_gateway_port: int,
) -> str:
    digest = hashlib.sha256(
        f"remote-gateway\0{username}@{host}:{port}\0{remote_gateway_port}".encode()
    ).hexdigest()
    return f"rgw_{digest[:32]}"


class RemotePairingRequired(PermissionError):
    """原 SSH 授权无法恢复，只有用户明确选择重新配对才能重新授权。"""


def obtain_pairing_credential_over_ssh(
    *,
    connection_id: str,
    local_gateway_id: str,
    host: str,
    port: int,
    remote_gateway_port: int,
    username: str,
    private_key_path: Path | None,
    ssh_config_host: str | None,
    remote_pair_command: str | None = None,
    expected_gateway_id: str | None = None,
    re_pair: bool = False,
) -> FederationCredential:
    pairing_command = remote_pair_command.strip() if remote_pair_command is not None else None
    if pairing_command == "":
        raise ValueError("远端 Gateway 配对命令不能为空")
    arguments = [
        "--gateway-port", str(remote_gateway_port),
        "--connection-id", f"{connection_id}:{local_gateway_id}",
        "--peer-gateway-id", local_gateway_id, "--json",
    ]
    if re_pair and not expected_gateway_id:
        raise ValueError("重新配对必须指定原 Gateway 身份")
    if expected_gateway_id is not None:
        if not re_pair:
            arguments.append("--renew")
        arguments.extend(["--expected-gateway-id", validate_gateway_id(expected_gateway_id)])
    command = build_ssh_command(
        host=host,
        port=port,
        username=username,
        private_key_path=str(private_key_path) if private_key_path is not None else None,
        ssh_config_host=ssh_config_host,
        extra_arguments=["-n", "-o", "ClearAllForwardings=yes"],
    )
    deadline = time.monotonic() + PAIRING_SSH_TIMEOUT_SECONDS
    try:
        remaining = PAIRING_SSH_TIMEOUT_SECONDS
        if pairing_command is None:
            probe = capture_ssh_command([*command, PAIRING_OS_PROBE], timeout=remaining, encoding="utf-8")
            if probe.returncode != 0:
                detail = probe.stderr.strip() or f"退出码 {probe.returncode}，无 SSH 错误输出"
                raise RuntimeError(f"远程 Gateway SSH 配对探测失败: {detail}")
            remote_command = _installed_pairing_command(
                windows="Windows_NT" in probe.stdout.split(), arguments=arguments,
            )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command, PAIRING_SSH_TIMEOUT_SECONDS)
        else:
            pairing_args = " ".join(arguments)
            remote_command = (
                pairing_command.replace("{pairing_args}", pairing_args)
                if "{pairing_args}" in pairing_command
                else f"{pairing_command} {pairing_args}"
            )
        result = capture_ssh_command([*command, remote_command], timeout=remaining, encoding="utf-8")
    except subprocess.TimeoutExpired as error:
        # 复用联邦既有稳定错误码，与 channel 超时同一口径；不新造第二条超时语义。
        raise FederationError(
            FEDERATION_DEADLINE_EXCEEDED,
            "远程 Gateway SSH 配对在有界超时内未完成",
            detail={
                "connection_id": connection_id,
                "timeout_seconds": PAIRING_SSH_TIMEOUT_SECONDS,
            },
        ) from error
    if result.returncode != 0:
        # stdout 是签发结果通道，失败时也可能含有未完成输出的凭据。
        detail = result.stderr.strip() or f"退出码 {result.returncode}，无 SSH 错误输出"
        if result.returncode == 255:
            raise ConnectionError(f"远程 Gateway SSH 连接失败: {detail}")
        if expected_gateway_id and not re_pair:
            raise RemotePairingRequired(f"原 SSH 配对无法续期，请核对目标和授权后重新配对。{detail}")
        raise PermissionError(f"远程 Gateway SSH 配对失败: {detail}")
    try:
        payload = json.loads(result.stdout)
        if (payload["connection_id"] != f"{connection_id}:{local_gateway_id}"
                or payload["peer_gateway_id"] != local_gateway_id):
            raise RemoteIdentityError("SSH 配对回执与连接或入口 Gateway 身份不一致")
        if not isinstance(payload["token"], str) or not payload["token"].strip():
            raise ValueError("配对凭据为空")
        credential = FederationCredential(
            connection_id=connection_id,
            peer_gateway_id=local_gateway_id,
            token=payload["token"],
            expires_at=datetime.fromisoformat(str(payload["expires_at"])),
        )
        if credential.expired:
            raise PermissionError("SSH 配对返回的凭据已过期")
        return credential
    except (KeyError, TypeError, ValueError):
        raise PermissionError("远程 Gateway 配对响应不是有效凭据 JSON") from None


async def start_remote_gateway_tunnel(
    *,
    connection: RemoteGatewayConnection,
    log_dir: Path,
    health_request_timeout_seconds: float = 2,
    health_poll_interval_seconds: float = 0.5,
) -> WorkspaceRuntime:
    local_port = allocate_ssh_tunnel_port()
    forward = LocalForwardSpec(
        name="workspace_api",
        local_port=local_port,
        remote_host="127.0.0.1",
        remote_port=connection.remote_gateway_port,
    )
    tunnel: ManagedProcess | None = None

    def spawn_owned() -> None:
        nonlocal tunnel
        # worker 结算前记录句柄，等待期间取消时仍由当前调用回收。
        tunnel = start_ssh_tunnel_process(
            host=connection.host,
            port=connection.port,
            username=connection.username,
            private_key_path=(
                Path(connection.private_key_path)
                if connection.private_key_path is not None
                else None
            ),
            ssh_config_host=connection.ssh_config_host,
            forwards=(forward,),
            log_dir=log_dir,
        )

    try:
        await run_sync_shielded(spawn_owned)
        assert tunnel is not None
        await wait_for_http_ok(
            f"{forward.local_url}/api/gateway/health",
            tunnel.process,
            request_timeout_seconds=health_request_timeout_seconds,
            poll_interval_seconds=health_poll_interval_seconds,
        )
    except BaseException as failure:
        if tunnel is not None:
            try:
                await run_cleanup_shielded(lambda: asyncio.to_thread(tunnel.close))
            except BaseException as cleanup_error:
                raise failure from cleanup_error
        raise
    return WorkspaceRuntime(
        service_urls={"workspace_api": forward.local_url},
        processes={"ssh_tunnel": tunnel},
    )


class RemoteIdentityError(RuntimeError):
    """对端身份或协议验证失败，禁止自动重拨。"""


async def discover_remote_gateway(
    *,
    gateway_url: str,
    credential: FederationCredential,
    expected_remote_gateway_id: str | None = None,
    verify_identity: bool = False,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    headers = {
        "X-Backyard-Federation-Token": credential.token,
    }
    async with httpx.AsyncClient(timeout=10, trust_env=False, verify=httpx.create_ssl_context(trust_env=True)) as client:
        manifest_response, workspaces_response = await asyncio.gather(
            client.get(
                f"{gateway_url}/api/gateway/federation/manifest",
                headers={**headers, "X-Request-ID": create_prefixed_id("req")},
            ),
            client.get(
                f"{gateway_url}/api/gateway/federation/workspaces" + ("?verify_identity=true" if verify_identity else ""),
                headers={**headers, "X-Request-ID": create_prefixed_id("req")},
            ),
        )
    manifest_response.raise_for_status()
    workspaces_response.raise_for_status()
    manifest = _response_data(manifest_response)
    workspaces = _response_data(workspaces_response)
    remote_version = manifest.get("protocol_version")
    if remote_version != FEDERATION_PROTOCOL_VERSION:
        raise RemoteIdentityError(
            "远程 Gateway 协议不兼容: "
            f"local={FEDERATION_PROTOCOL_VERSION}, remote={remote_version}"
        )
    remote_gateway_id = manifest.get("gateway_id")
    if not isinstance(remote_gateway_id, str):
        raise RemoteIdentityError("远程 Gateway manifest 缺少 gateway_id")
    if expected_remote_gateway_id and remote_gateway_id != expected_remote_gateway_id:
        raise RemoteIdentityError(
            "远程 Gateway 身份发生变化: "
            f"expected={expected_remote_gateway_id}, actual={remote_gateway_id}"
        )
    if remote_gateway_id == credential.peer_gateway_id:
        raise RemoteIdentityError("拒绝连接自身 Gateway，联邦连接会形成循环")
    if verify_identity and (
        workspaces.get("identities_verified") is not True
        or workspaces.get("gateway_id") != remote_gateway_id
        or workspaces.get("protocol_version") != remote_version
    ):
        raise RemoteIdentityError("远端未提供同一 Gateway／协议的原生身份核验结果，不能以缓存登记替代")
    raw_items = workspaces.get("items")
    if not isinstance(raw_items, list):
        raise RemoteIdentityError("远程 Gateway workspaces 响应缺少 items 数组")
    direct_items: list[dict[str, object]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            raise RemoteIdentityError("远程 Gateway workspace 项必须是对象")
        if item.get("connection_kind") != "local":
            continue
        direct_items.append(FederationWorkspaceDTO.model_validate(item).model_dump())
    return manifest, direct_items


class _ManagementResponse(httpx.Response):
    """EOF 自动关闭与代理关闭共同等待原响应、客户端的唯一清理任务。"""

    def __init__(self, response: httpx.Response, client: httpx.AsyncClient) -> None:
        super().__init__(
            response.status_code, headers=response.headers, stream=response.stream,
            request=response.request, extensions=response.extensions,
        )
        self._client = client
        self._close_task: asyncio.Task[None] | None = None

    async def _close(self) -> None:
        try:
            await super().aclose()
        finally:
            await self._client.aclose()

    async def aclose(self) -> None:
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close())
        close_task = self._close_task
        try:
            await asyncio.shield(close_task)
        except asyncio.CancelledError:
            await run_cleanup_shielded(lambda: close_task)
            raise


async def send_remote_gateway_management(
    *,
    gateway_url: str,
    credential: FederationCredential,
    method: Literal["GET", "POST", "PUT", "DELETE"],
    path: str,
    request_id: str,
    payload: dict[str, object] | None = None,
    content: bytes | None = None,
    content_type: str | None = None,
    target_gateway_id: str | None = None,
    sender_gateway_id: str | None = None,
    last_event_id: str | None = None,
    stream: bool = False,
    timeout_seconds: float = 45,
    read_deadline: str | None = None,
) -> httpx.Response:
    """管理调用共用唯一发送入口；流响应把原客户端交给响应关闭链。"""
    from app.protocol.gateway_http import GATEWAY_READ_DEADLINE_HEADER

    if content is not None and payload is not None:
        raise ValueError("Gateway 管理请求不能同时提供 JSON 对象与原始正文")
    headers = {
        "X-Backyard-Federation-Token": credential.token,
        "X-Request-ID": request_id,
    }
    if target_gateway_id is not None:
        headers["X-Backyard-Target-Gateway-Id"] = target_gateway_id
    if sender_gateway_id is not None:
        headers["X-Backyard-Gateway-Id"] = sender_gateway_id
    if read_deadline is not None:
        headers[GATEWAY_READ_DEADLINE_HEADER] = read_deadline
    if content_type is not None:
        headers["Content-Type"] = content_type
    if last_event_id is not None:
        headers["Last-Event-ID"] = last_event_id
    if stream:
        headers["Accept-Encoding"] = "identity"
    client = httpx.AsyncClient(timeout=httpx.Timeout(timeout_seconds, read=None if stream else timeout_seconds),
                               trust_env=False, verify=httpx.create_ssl_context(trust_env=True))
    response: httpx.Response | None = None
    handed_off = False

    async def close() -> None:
        try:
            if response is not None:
                await response.aclose()
        finally:
            await client.aclose()

    try:
        forwarded = client.build_request(
            method,
            f"{gateway_url.rstrip('/')}{path}",
            headers=headers,
            json=payload,
            content=content,
        )
        try:
            response = await send_upstream_request(
                client, forwarded, response_headers_timeout_seconds=timeout_seconds,
            )
        except TimeoutError as error:
            raise httpx.ReadTimeout("远端 Gateway 在管理请求期限内未返回响应头", request=forwarded) from error
        if not stream:
            await response.aread()
            return response
        owned_response = _ManagementResponse(response, client)
        handed_off = True
        return owned_response
    finally:
        if not handed_off:
            await run_cleanup_shielded(close)


async def request_remote_gateway_management(
    *,
    gateway_url: str,
    credential: FederationCredential,
    method: Literal["GET", "POST", "PUT", "DELETE"],
    path: str,
    request_id: str,
    payload: dict[str, object] | None = None,
    timeout_seconds: float = 45,
    read_deadline: str | None = None,
) -> dict[str, object]:
    response = await send_remote_gateway_management(
        gateway_url=gateway_url,
        credential=credential,
        method=method,
        path=path,
        request_id=request_id,
        payload=payload,
        timeout_seconds=timeout_seconds,
        read_deadline=read_deadline,
    )
    response.raise_for_status()
    return _response_data(response)


def _response_data(response: httpx.Response) -> dict[str, object]:
    payload = response.json()
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        logger.error(
            "远程 Gateway 响应缺少 data 对象: status=%s, request_id=%s, body=%r",
            response.status_code,
            response.request.headers.get("X-Request-ID"),
            response.text,
        )
        raise RuntimeError(
            f"远程 Gateway 响应缺少 data 对象: status={response.status_code}"
        )
    return data
