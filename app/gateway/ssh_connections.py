from __future__ import annotations

from dataclasses import dataclass

from app.gateway.config import ConfiguredRemoteGateway
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.ssh_config import (
    UserSshHost,
    list_user_ssh_hosts,
    resolve_user_ssh_host,
)
from app.schemas.gateway.ssh import AddRemoteGatewayRequest, SshConnectionOptionDTO


@dataclass(frozen=True, slots=True)
class ResolvedSshConnection:
    host: str
    port: int
    username: str
    private_key_path: str | None
    ssh_config_host: str | None
    remote_gateway_port: int
    remote_pair_command: str | None = None


def _configured_pairing_command(host: UserSshHost, configured_connections: tuple[ConfiguredRemoteGateway, ...], remote_gateway_port: int) -> str | None:
    """只使用调用方已取得的 active 配置，不在解析连接时重新加载配置图。"""
    for configured in configured_connections:
        if configured.remote_gateway_port != remote_gateway_port:
            continue
        if configured.ssh_config_host == host.alias:
            return configured.remote_pair_command
        if (
            configured.ssh_config_host is None
            and configured.host == host.hostname
            and configured.port == host.port
            and configured.username == host.username
        ):
            return configured.remote_pair_command
    return None


def list_ssh_connection_options(
    registry: GatewayWorkspaceRegistry,
) -> list[SshConnectionOptionDTO]:
    options: list[SshConnectionOptionDTO] = []
    for connection in registry.remote_gateway_connections():
        options.append(SshConnectionOptionDTO(
            connection_id=connection.connection_id, source="backyard", label=connection.name,
            host=connection.host, port=connection.port, username=connection.username,
            ssh_config_host=connection.ssh_config_host,
        ))
    for alias in list_user_ssh_hosts():
        options.append(
            SshConnectionOptionDTO(
                connection_id=f"ssh-config:{alias}",
                source="ssh_config",
                label=alias,
                ssh_config_host=alias,
            )
        )
    return options


def resolve_ssh_connection_request(
    payload: AddRemoteGatewayRequest,
    registry: GatewayWorkspaceRegistry,
    configured_connections: tuple[ConfiguredRemoteGateway, ...],
) -> ResolvedSshConnection:
    if payload.connection_id:
        connection = registry.remote_gateway_connection(payload.connection_id)
        return ResolvedSshConnection(
            host=connection.host,
            port=connection.port,
            username=connection.username,
            private_key_path=connection.private_key_path,
            ssh_config_host=connection.ssh_config_host,
            remote_gateway_port=payload.remote_gateway_port,
            remote_pair_command=connection.remote_pair_command,
        )
    if payload.ssh_config_host:
        host = resolve_user_ssh_host(payload.ssh_config_host)
        return ResolvedSshConnection(
            host=host.hostname,
            port=host.port,
            username=host.username,
            private_key_path=None,
            ssh_config_host=host.alias,
            remote_gateway_port=payload.remote_gateway_port,
            remote_pair_command=_configured_pairing_command(host, configured_connections, payload.remote_gateway_port),
        )
    if payload.host and payload.username and payload.private_key_path:
        return ResolvedSshConnection(
            host=payload.host,
            port=payload.port,
            username=payload.username,
            private_key_path=payload.private_key_path,
            ssh_config_host=None,
            remote_gateway_port=payload.remote_gateway_port,
        )
    raise RuntimeError("AddRemoteGatewayRequest 连接来源未通过校验")
