"""原 Gateway registry 的管理入口投影，不持有另一套目标登记。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.canonical_params import CanonicalGatewayId


class GatewayManagementTargetDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    gateway_id: CanonicalGatewayId
    name: str
    connection_kind: Literal["local", "remote_gateway"]
    gateway_connection_id: str | None = None
    connection_error: str | None = None
    source_owner: Literal["config", "manual"] | None = None
    remote_gateway_port: int | None = Field(default=None, ge=1, le=65535)
    host: str | None = None
    port: int | None = None
    username: str | None = None
    ssh_config_host: str | None = None
    private_key_path: str | None = None
    configuration_revision: str | None = None
    status: Literal["connected", "disconnected", "error"] | None = None
    enabled: bool | None = None
    reverse_access_status: Literal["unconfirmed", "pending", "allowed", "blocked"] | None = None
    reverse_access_revision: str | None = None


class UpdateReverseGatewayAccessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    expected_revision: str = Field(pattern=r"^[0-9a-f]{32}$")
    allowed: bool


class GatewayManagementDirectoryDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    local_gateway_id: CanonicalGatewayId
    items: list[GatewayManagementTargetDTO]
    revision: int = Field(default=0, ge=0)
