"""同一 Workspace 经已登记的直连 Gateway channel 读取真实 Skill owner。"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from app.core.resource_uri import ResourceUriGrammarError
from app.gateway.federation.messages import (
    FEDERATION_DEADLINE_SECONDS,
    remaining_deadline,
)
from app.gateway.federation.ports import new_origin_nonce
from app.gateway.federation.protocol import METHOD_SKILL_SOURCES, require_str
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.runtime.skill_sources import (
    GatewaySkillPublicationsClosed,
    GatewaySkillSourceOwner,
)
from app.protocol.federation import (
    FEDERATION_CAPABILITY_DENIED,
    FEDERATION_MALFORMED_FRAME,
    FEDERATION_UNKNOWN_PEER,
    FederationError,
)
from app.schemas.gateway.skill_sources import (
    GatewaySkillPublicationRequest,
    GatewaySkillSourceMetadataDTO,
    GatewaySkillSourcesMetadataDTO,
)
from app.schemas.internal_v2.resource_navigation import ResourceNavigationRequest
from app.services.infrastructure.resource_platform.navigation_contract import (
    ResourceFileOperationError,
    navigation_deadline,
)
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    ResourceUriResolveError,
)

if TYPE_CHECKING:
    from app.gateway.federation.channel import FederationChannelSession
    from app.gateway.federation.rpc import FederationRpcService


class GatewaySkillSourcePort:
    """只暴露本 owner 的固定来源和本机 Workspace audience，不接受 endpoint。"""

    def __init__(self, *, owner: GatewaySkillSourceOwner, registry: GatewayWorkspaceRegistry) -> None:
        self.owner = owner
        self._registry = registry

    def accepts_workspace(self, workspace_id: str) -> bool:
        return any(
            target.connection_kind == "local" and target.workspace_id == workspace_id
            for target in self._registry.targets()
        )

    async def execute(self, request: dict[str, object], *, deadline: float | None = None) -> dict[str, object]:
        gateway_id = require_str(request, "gateway_id")
        workspace_id = require_str(request, "workspace_id")
        identity = {
            "gateway_id": self.owner.gateway_id, "workspace_id": workspace_id,
            "request_id": require_str(request, "request_id"),
        }
        if gateway_id != self.owner.gateway_id:
            return {**identity, "status": 409, "detail": "Gateway Skill source owner mismatch"}
        if not self.accepts_workspace(workspace_id):
            return {**identity, "status": 403, "detail": "Workspace is outside Gateway Skill source audience"}
        kind = require_str(request, "kind")
        if kind == "publication":
            query = GatewaySkillPublicationRequest.model_validate(request.get("publication"))
            try:
                result = await self.owner.wait_for_publication(query, workspace_id=workspace_id)
            except GatewaySkillPublicationsClosed as error:
                return {**identity, "status": 503, "detail": str(error)}
            if not self.accepts_workspace(workspace_id):
                return {**identity, "status": 403, "detail": "Workspace is outside Gateway Skill source audience"}
            return {**identity, "status": 200, "data": result.model_dump(mode="json")}
        if kind == "snapshot":
            snapshot = self.owner.snapshot(workspace_id=workspace_id)
            etag = '"' + snapshot.revision + '"'
            if request.get("if_none_match") == etag:
                return {**identity, "status": 304, "etag": etag}
            return {**identity, "status": 200, "etag": etag, "data": snapshot.model_dump(mode="json")}
        if kind == "metadata":
            snapshot = self.owner.snapshot(workspace_id=workspace_id)
            metadata = GatewaySkillSourcesMetadataDTO(
                gateway_id=snapshot.gateway_id, workspace_id=snapshot.workspace_id,
                revision=snapshot.revision, available=snapshot.available, error_code=snapshot.error_code,
                entries=tuple(GatewaySkillSourceMetadataDTO.model_validate(entry, from_attributes=True)
                              for entry in snapshot.entries),
            )
            return {**identity, "status": 200, "data": metadata.model_dump(mode="json")}
        if kind != "navigation":
            raise FederationError(FEDERATION_MALFORMED_FRAME, "Gateway Skill source 请求类型无效")
        navigation = ResourceNavigationRequest.model_validate(request.get("navigation"))
        try:
            result = await self.owner.navigate(navigation, deadline=deadline, workspace_id=workspace_id)
        except ResourceUriGrammarError as error:
            return {**identity, "status": 400, "detail": {"owner": "resource_uri_grammar", "code": error.reason_code, "message": str(error)}}
        except ResourceUriResolveError as error:
            return {**identity, "status": 404 if error.reason_code == "unknown_resource" else 403,
                    "detail": {"owner": "resource_uri_resolver", "code": error.reason_code, "message": str(error)}}
        except ResourceFileOperationError as error:
            return {**identity, "status": 400, "detail": error.detail()}
        except (OSError, UnicodeError) as error:
            return {**identity, "status": 400, "detail": {"owner": "resource_navigation", "type": type(error).__name__, "errno": getattr(error, "errno", None)}}
        return {**identity, "status": 200, "data": result.model_dump(mode="json")}


async def relay_gateway_skill_sources(
    service: FederationRpcService, request: dict[str, object], *, deadline_at: float | None = None,
) -> dict[str, object]:
    """可信入口只向 registry 唯一登记的直接 spoke 发起请求，绝不猜 URL。"""
    gateway_id = require_str(request, "gateway_id")
    workspace_id = require_str(request, "workspace_id")
    port = service.gateway_skill_sources
    if port is None or not port.accepts_workspace(workspace_id):
        raise FederationError(FEDERATION_CAPABILITY_DENIED, "源 Workspace 不属于可信入口 Gateway 的本机 audience")
    channel = _registered_owner_channel(service, gateway_id)
    # 这是独立的 Gateway 来源读取协议；不把 Skill 伪装成 Session read grant。
    service._require_current_policy(capability="read", origin=service.gateway_id, session=channel)
    deadline = time.time() + FEDERATION_DEADLINE_SECONDS
    if request.get("kind") == "navigation":
        navigation = ResourceNavigationRequest.model_validate(request.get("navigation"))
        deadline = min(deadline, time.time() + navigation.timeout_ms / 1000)
    if deadline_at is not None:
        deadline = min(deadline, deadline_at)
    result = await channel.request(
        method=METHOD_SKILL_SOURCES,
        request={**request, "origin_gateway_id": service.gateway_id, "nonce": new_origin_nonce()},
        timeout=remaining_deadline(deadline), deadline_at=deadline,
    )
    if _registered_owner_channel(service, gateway_id) is not channel:
        raise FederationError(FEDERATION_UNKNOWN_PEER, "Gateway Skill source 返回前 channel 已更换")
    service._require_current_policy(capability="read", origin=service.gateway_id, session=channel)
    for field in ("gateway_id", "workspace_id", "request_id"):
        if result.get(field) != request.get(field):
            raise FederationError(FEDERATION_MALFORMED_FRAME, f"Gateway Skill source 回执 {field} 漂移")
    return result


def _registered_owner_channel(service: FederationRpcService, gateway_id: str) -> FederationChannelSession:
    directory = service.spoke_directory
    matches = [spoke for spoke in directory.active_spokes() if spoke.gateway_id == gateway_id] if directory is not None else []
    if len(matches) != 1:
        raise FederationError(FEDERATION_UNKNOWN_PEER, "Gateway Skill owner 未唯一登记为直接 spoke")
    channel = service.channel_to(gateway_id, qualified=True)
    if channel.local_role != "hub" or channel.handshake.peer.connection_id != matches[0].connection_id:
        raise FederationError(FEDERATION_UNKNOWN_PEER, "Gateway Skill owner 的 channel 与登记连接不一致")
    return channel


async def serve_gateway_skill_sources(
    service: FederationRpcService, request: dict[str, object],
    *, session: FederationChannelSession, deadline_at: float | None,
) -> dict[str, object]:
    """目标只接受已登记入口直达自己的来源读取，不转发到任何 Gateway。"""
    remaining_deadline(deadline_at)
    if session.local_role != "spoke":
        raise FederationError(FEDERATION_CAPABILITY_DENIED, "Gateway Skill source 只允许已登记入口直达 owner")
    if request.get("origin_gateway_id") != session.peer_gateway_id or request.get("gateway_id") != service.gateway_id:
        raise FederationError(FEDERATION_UNKNOWN_PEER, "Gateway Skill source origin/target owner mismatch")
    service._require_current_policy(capability="read", origin=session.peer_gateway_id, session=session)
    service._record_origin_first_use(request=request, session=session, grant_kind="gateway_skill_sources")
    if service.gateway_skill_sources is None:
        raise FederationError(FEDERATION_CAPABILITY_DENIED, "Gateway Skill source owner 未装配")
    deadline = None
    if request.get("kind") == "navigation":
        deadline = navigation_deadline(ResourceNavigationRequest.model_validate(request.get("navigation")), deadline_at=deadline_at)
    # 长轮询和导航都受原 RPC 总期限约束，不能在 owner 内重新获得预算。
    async with asyncio.timeout(remaining_deadline(deadline_at)):
        result = await service.gateway_skill_sources.execute(request, deadline=deadline)
    remaining_deadline(deadline_at)
    service._require_current_policy(capability="read", origin=session.peer_gateway_id, session=session)
    return result
