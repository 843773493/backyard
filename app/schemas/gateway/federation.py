from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.canonical_params import CanonicalWorkspaceId
from app.schemas.gateway.workspaces import GatewayWorkspaceStatus


class FederationProtocolManifestDTO(BaseModel):
    protocol_version: int
    gateway_id: str
    federation_depth: Literal[0] = 0
    capabilities: list[str] = Field(default_factory=list)
    managed_workspace_admin_allowed: bool | None = None
    config_event_cursor: int = Field(default=0, ge=0)
    config_reload_state: str | None = None
    config_reload_restart_required: bool = False
    config_reload_candidate_ref: str | None = None


class FederationWorkspaceDTO(BaseModel):
    backend_id: str | None = None
    model_config = ConfigDict(extra="forbid")

    workspace_id: CanonicalWorkspaceId
    backend_generation: str | None = None
    affected_workspace_ids: list[str] = Field(default_factory=list)
    name: str
    managed: bool
    connection_kind: Literal["local"]
    services: list[Literal["workspace_api"]] = (
        Field(default_factory=list)
    )


class FederationWorkspaceListDTO(BaseModel):
    protocol_version: int
    gateway_id: str
    items: list[FederationWorkspaceDTO] = Field(default_factory=list)
    excluded: list[str] = Field(default_factory=list)
    identities_verified: bool = False


class GatewayInboundPeerDTO(BaseModel):
    connection_id: str
    peer_gateway_id: str
    credential_expires_at: str


class GatewayInboundWorkspaceDTO(BaseModel):
    workspace_id: str
    name: str
    status: GatewayWorkspaceStatus
    managed: bool
    system_default: bool


class GatewayInboundAccessListDTO(BaseModel):
    gateway_id: str
    peers: list[GatewayInboundPeerDTO] = Field(default_factory=list)
    items: list[GatewayInboundWorkspaceDTO] = Field(default_factory=list)
