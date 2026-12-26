"""MCP Header 由原 Gateway 密钥库加密，工作区只发布精确不可变引用。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import SecretStr, TypeAdapter

from app.core.identifier import create_uuid_hex
from app.core.workspace_identity import read_workspace_id
from app.schemas.gateway.secrets import SecretBinding, SecretUse
from app.schemas.internal_v2.mcp import (
    McpPrivateHeaderRefDTO,
    McpPrivateHeaderValue,
)
from app.services.infrastructure.gateway_client_common import GatewayTransportConnection
from app.services.infrastructure.gateway_secrets.client import GatewaySecretsClient

if TYPE_CHECKING:
    from app.services.infrastructure.config_service import ConfigService

_HEADER_VALUE = TypeAdapter(McpPrivateHeaderValue)


def require_header_binding(reference: McpPrivateHeaderRefDTO, *, workspace_root: Path, server_id: str,
                           header_name: str, endpoint: str) -> None:
    expected = (read_workspace_id(workspace_root), server_id, header_name, endpoint)
    actual = (reference.workspace_id, reference.server_id, reference.header_name, reference.endpoint)
    if actual != expected:
        raise ValueError("MCP 私有 header 引用不属于当前工作区、Server、header 或精确 endpoint")


def _use(reference: McpPrivateHeaderRefDTO) -> SecretUse:
    return SecretUse(
        id="sec_" + reference.version,
        binding=SecretBinding(
            purpose="mcp_header", workspace_id=reference.workspace_id, server_id=reference.server_id,
            header_name=reference.header_name, target=reference.endpoint, version=reference.version,
        ),
    )


class McpPrivateInputStore:
    def __init__(self, *, workspace_root: Path, config_service: ConfigService) -> None:
        self._workspace_root = workspace_root
        self._client = GatewaySecretsClient(GatewayTransportConnection(
            config_service=config_service, gateway_url=os.environ.get("BACKYARD_GATEWAY_URL"),
        ))

    async def write(self, *, gateway_id: str, server_id: str, header_name: str, endpoint: str,
                    value: SecretStr) -> McpPrivateHeaderRefDTO:
        reference = McpPrivateHeaderRefDTO(
            gateway_id=gateway_id, workspace_id=read_workspace_id(self._workspace_root),
            server_id=server_id, header_name=header_name, endpoint=endpoint, version=create_uuid_hex(),
        )
        use = _use(reference)
        await self._client.create_bound(
            use, name=f"MCP {server_id} {header_name[:32]} {reference.version[:12]}",
            value=_HEADER_VALUE.validate_python(value), gateway_id=gateway_id,
        )
        return reference

    async def resolve(self, reference: McpPrivateHeaderRefDTO, *, server_id: str, header_name: str, endpoint: str) -> str:
        require_header_binding(reference, workspace_root=self._workspace_root, server_id=server_id,
                               header_name=header_name, endpoint=endpoint)
        secret = await self._client.resolve_bound(_use(reference), gateway_id=reference.gateway_id)
        return _HEADER_VALUE.validate_python(secret.value).get_secret_value()
