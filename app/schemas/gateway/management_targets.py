"""原 Gateway registry 的管理入口投影，不持有另一套目标登记。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.canonical_params import CanonicalGatewayId


class GatewayConnectionStateDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    status: Literal["connecting", "connected", "reconnecting", "offline", "blocked", "disabled"]
    failure_scope: Literal["ssh", "gateway", "rpc"] | None = None
    generation: int = Field(ge=0)
    attempt: int = Field(ge=0)
    retry_after_ms: int | None = Field(default=None, ge=0)
    actions: list[Literal["reconnect", "re_pair", "enable", "edit"]]
    connection_error: str | None = None


class GatewayManagementTargetDTO(GatewayConnectionStateDTO):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    gateway_id: CanonicalGatewayId
    name: str
    connection_kind: Literal["local", "remote_gateway"]
    gateway_connection_id: str | None = None
    registration_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    source_owner: Literal["config", "manual"] | None = None
    remote_gateway_port: int | None = Field(default=None, ge=1, le=65535)
    host: str | None = None
    port: int | None = None
    username: str | None = None
    ssh_config_host: str | None = None
    private_key_path: str | None = None
    configuration_revision: str | None = None
    enabled: bool | None = None
    reverse_access_status: Literal["unconfirmed", "pending", "allowed", "blocked"] | None = None
    reverse_access_revision: str | None = None


class UpdateReverseGatewayAccessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    expected_revision: str = Field(pattern=r"^[0-9a-f]{32}$")
    allowed: bool


class GatewayManagementDirectoryDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    instance_id: str = Field(min_length=1)
    sequence: int = Field(ge=0)
    local_gateway_id: CanonicalGatewayId
    items: list[GatewayManagementTargetDTO]
    revision: int = Field(default=0, ge=0)


class GatewayUserDataSourceDTO(BaseModel, extra="forbid", frozen=True):
    gateway_id: CanonicalGatewayId | None
    connection_id: str | None


class GatewayUserDataResourceDTO(BaseModel, extra="forbid", frozen=True):
    enabled: bool
    state: Literal["disabled", "unavailable", "pending", "ready"]
    readable: bool
    writable: bool
    reason: str | None


class GatewayUserDataStatusDTO(BaseModel, extra="forbid", frozen=True):
    directory: GatewayManagementDirectoryDTO
    source: GatewayUserDataSourceDTO
    memory: GatewayUserDataResourceDTO
    skills: GatewayUserDataResourceDTO
    instructions: GatewayUserDataResourceDTO
