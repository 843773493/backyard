"""有界连接测试；复用 SSH／隧道 owner，不签发或保存联邦凭据。"""

from __future__ import annotations

import asyncio
import subprocess
import time
from pathlib import Path

import httpx

from app.core.failures import failure_detail
from app.core.path_utils import get_gateway_root
from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.config import ConfiguredRemoteGateway
from app.gateway.credentials import FederationCredentialStore
from app.gateway.federation import (
    FEDERATION_PROTOCOL_VERSION,
    RemoteGatewayConnection,
    discover_remote_gateway,
    start_remote_gateway_tunnel,
)
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.ssh_command import build_ssh_command, capture_ssh_command
from app.gateway.ssh_connections import resolve_ssh_connection_request
from app.schemas.gateway.ssh import (
    RemoteGatewayTestRequest,
    RemoteGatewayTestResultDTO,
    RemoteGatewayTestStageDTO,
)


async def test_remote_connection(
    payload: RemoteGatewayTestRequest, registry: GatewayWorkspaceRegistry, log_dir: Path,
    configured_connections: tuple[ConfiguredRemoteGateway, ...],
) -> RemoteGatewayTestResultDTO:
    started = time.monotonic()
    stage_started = started
    stage = "ssh"
    stages: list[RemoteGatewayTestStageDTO] = []
    runtime = None

    def record(status: str, detail: str) -> None:
        nonlocal stage_started
        now = time.monotonic()
        stages.append(RemoteGatewayTestStageDTO(stage=stage, status=status, elapsed_ms=round((now - stage_started) * 1000), detail=detail))
        stage_started = now

    try:
        # 总期限覆盖解析、认证、隧道和授权；阶段内不重试配对或重发业务请求。
        async with asyncio.timeout(25):
            resolved = await run_sync_shielded(resolve_ssh_connection_request, payload.connection, registry, configured_connections)
            command = build_ssh_command(host=resolved.host, port=resolved.port, username=resolved.username,
                private_key_path=resolved.private_key_path, ssh_config_host=resolved.ssh_config_host,
                extra_arguments=["-n", "-o", "ConnectTimeout=8", "-o", "ClearAllForwardings=yes"], remote_command="exit 0")
            result = await run_sync_shielded(capture_ssh_command, command)
            if result.returncode:
                raise RuntimeError(result.stderr.strip() or f"SSH 退出码 {result.returncode}")
            record("passed", "SSH 认证成功")
            stage = "gateway"
            saved_id = payload.gateway_connection_id or payload.connection.connection_id
            saved = registry.remote_gateway_connection(saved_id) if saved_id else None
            provisional = RemoteGatewayConnection(connection_id="connection-test", name="连接测试", host=resolved.host,
                port=resolved.port, username=resolved.username, private_key_path=resolved.private_key_path,
                ssh_config_host=resolved.ssh_config_host, remote_gateway_port=resolved.remote_gateway_port,
                remote_gateway_id=saved.remote_gateway_id if saved else "pending", protocol_version=FEDERATION_PROTOCOL_VERSION, source_owner="manual")
            runtime = await start_remote_gateway_tunnel(connection=provisional, log_dir=log_dir)
            record("passed", "远端 Gateway 健康接口可达")
            stage = "authorization"
            if saved is None:
                record("not_tested", "尚未配对；添加并连接时才建立授权关系")
            else:
                credential = FederationCredentialStore(storage_path=get_gateway_root() / "credentials" / "federation.json").get(saved.connection_id)
                manifest, workspaces = await discover_remote_gateway(gateway_url=runtime.service_urls["workspace_api"], credential=credential,
                    expected_remote_gateway_id=saved.remote_gateway_id)
                detail = f"身份、协议验证成功，可读取 {len(workspaces)} 个工作区"
                admin = manifest.get("managed_workspace_admin_allowed")
                if admin is True:
                    record("passed", f"{detail}，可管理工作区")
                elif admin is False:
                    record("failed", f"{detail}，目标 Gateway 未授权工作区管理")
                else:
                    record("not_tested", f"{detail}，目标 Gateway 未报告工作区管理授权")
    except (OSError, RuntimeError, ValueError, LookupError, httpx.HTTPError, subprocess.SubprocessError, TimeoutError) as error:
        record("failed", failure_detail(error, stage=f"connection_test_{stage}", label="连接测试失败"))
    finally:
        if runtime is not None:
            await run_sync_shielded(runtime.close)
    return RemoteGatewayTestResultDTO(stages=stages, elapsed_ms=round((time.monotonic() - started) * 1000))
