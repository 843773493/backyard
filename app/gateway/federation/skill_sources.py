"""通过已登记的直连 channel 读取用户自有 Skill 或指定工作区的发布快照。"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from app.core.identifier import create_uuid_hex
from app.core.in_flight_read import start_in_flight_read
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
from app.gateway.user_data import (
    GatewayUserData,
    UserDataBinding,
    UserDataDisabled,
    UserDataUnavailable,
)
from app.protocol.federation import (
    FEDERATION_CAPABILITY_DENIED,
    FEDERATION_MALFORMED_FRAME,
    FEDERATION_UNKNOWN_PEER,
    FederationError,
)
from app.schemas.gateway.management_targets import GatewayUserDataResourceDTO
from app.schemas.gateway.skill_sources import (
    GatewaySkillPublicationRequest,
    GatewaySkillSourceMetadataDTO,
    GatewaySkillSourcesMetadataDTO,
    GatewayUserSkillPublicationDTO,
    GatewayUserSkillsDTO,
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
    from app.gateway.registry import WorkspaceTarget

logger = logging.getLogger(__name__)


class GatewayUserSkillLink:
    """每个消费 Gateway 共享一个用户范围。仅实际快照与事件等待触发远端读取。"""

    def __init__(self, owner: GatewaySkillSourceOwner, service: FederationRpcService, user_data: GatewayUserData) -> None:
        self._owner = owner
        self._service = service
        self._user_data = user_data
        self._reads: dict[str, asyncio.Task[None]] = {}
        self._binding: UserDataBinding | None = None
        self._cursor: str | None = None
        self._unsubscribe = user_data.subscribe("skills", self._bind)
        self._unsubscribe_local = owner.subscribe_user_publication(self._local_status)
        self._bind()

    def _bind(self) -> None:
        for task in self._reads.values():
            task.cancel()
        self._reads.clear()
        self._cursor = None
        self._binding = None
        try:
            binding = self._user_data.resolve("skills")
        except UserDataDisabled:
            self._owner.bind_user_skills(gateway_id=None, generation=create_uuid_hex())
        except UserDataUnavailable:
            self._owner.bind_user_skills(gateway_id=self._user_data.selected_gateway_id, generation=create_uuid_hex())
        else:
            self._binding = binding
            self._owner.bind_user_skills(gateway_id=binding.gateway_id, generation=binding.generation)
            if binding.connection_id is None:
                self._local_status(self._owner.user_snapshot())

    def _local_status(self, snapshot: GatewayUserSkillsDTO) -> None:
        if self._binding is not None and self._binding.connection_id is None:
            self._status(self._binding, snapshot.available)

    def _status(self, binding: UserDataBinding, available: bool) -> None:
        self._user_data.publish("skills", binding, GatewayUserDataResourceDTO(
            enabled=True, state="ready" if available else "unavailable", readable=available,
            writable=available and self._user_data.file_writable("skills"),
            reason=None if available else "用户 Skill 来源不可用，请检查来源文件及连接授权",
        ))

    async def close(self) -> None:
        self._unsubscribe()
        self._unsubscribe_local()
        self._binding = None
        tasks = tuple(self._reads.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def check_access(self, session: FederationChannelSession | None = None) -> None:
        binding = self._binding
        if binding is None or binding.connection_id is None:
            return
        if session is not None and binding.gateway_id != session.peer_gateway_id:
            self._service._require_transit(session.peer_gateway_id, session)
        try:
            self._channel(binding)
        except FederationError:
            self._invalidate(binding)
            raise

    def _invalidate(self, binding: UserDataBinding) -> None:
        self._cursor = None
        self._owner.invalidate_user_skills(generation=binding.generation)
        self._status(binding, False)

    def _channel(self, binding: UserDataBinding) -> FederationChannelSession:
        return self._service.channel_to(binding.gateway_id, qualified=True, connection_id=binding.connection_id)

    async def _read(self, binding: UserDataBinding, request_id: str, query: GatewaySkillPublicationRequest | None) -> None:
        channel = self._channel(binding)
        payload: dict[str, object] = {
            "gateway_id": binding.gateway_id, "origin_gateway_id": self._owner.gateway_id,
            "nonce": new_origin_nonce(), "request_id": request_id,
        }
        if query is None:
            payload["kind"] = "user_snapshot"
        else:
            payload["kind"] = "user_publication"
            payload["publication"] = query.model_dump(mode="json")
        result = await channel.request(method=METHOD_SKILL_SOURCES, request=payload,
            timeout=FEDERATION_DEADLINE_SECONDS, deadline_at=time.time() + FEDERATION_DEADLINE_SECONDS)
        if binding != self._binding:
            return
        if self._channel(binding) is not channel:
            raise FederationError(FEDERATION_UNKNOWN_PEER, "用户 Skill 返回前 channel 已更换")
        if result.get("request_id") != request_id or result.get("gateway_id") != binding.gateway_id:
            raise FederationError(FEDERATION_MALFORMED_FRAME, "用户 Skill 回执身份不符")
        if result.get("status") != 200:
            raise GatewaySkillPublicationsClosed("用户 Skill 来源已停止发布")
        if query is None:
            snapshot = GatewayUserSkillsDTO.model_validate(result.get("data"))
            if self._owner.accept_user_skills(snapshot, generation=binding.generation):
                self._status(binding, snapshot.available)
        else:
            notice = GatewayUserSkillPublicationDTO.model_validate(result.get("data"))
            if (notice.gateway_id != binding.gateway_id or notice.changed != (notice.cursor != query.after_cursor)
                    or (notice.gap and not notice.changed)):
                raise FederationError(FEDERATION_MALFORMED_FRAME, "用户 Skill 通知的来源或游标不符")
            if notice.changed:
                if query.after_cursor is None:
                    notice = notice.model_copy(update={"gap": False})
                self._owner.notify_user_publication(notice, generation=binding.generation)
            self._cursor = notice.cursor

    def start_read(
        self, request_id: str, query: GatewaySkillPublicationRequest | None = None,
    ) -> asyncio.Task[None] | None:
        binding = self._binding
        if binding is None or binding.connection_id is None:
            return None
        if query is not None:
            if query.binding_only:
                self.check_access()
                return None
            query = GatewaySkillPublicationRequest(after_cursor=self._cursor, wait_ms=query.wait_ms)

        async def read() -> None:
            try:
                await self._read(binding, request_id, query)
            except (FederationError, GatewaySkillPublicationsClosed, OSError, ValueError) as error:
                if binding == self._binding:
                    self._invalidate(binding)
                    logger.exception("用户 Skill 来源读取失败: gateway_id=%s", binding.gateway_id)
                    raise GatewaySkillPublicationsClosed("用户 Skill 来源读取失败") from error

        key = "snapshot" if query is None else "publication"
        return start_in_flight_read(self._reads, key, read, name=f"user-skills:{key}")

    @staticmethod
    async def finish_read(task: asyncio.Task[None]) -> None:
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if not task.cancelled() or ((caller := asyncio.current_task()) is not None and caller.cancelling()):
                raise
            raise GatewaySkillPublicationsClosed("用户 Skill 来源已切换") from None


class GatewaySkillSourcePort:
    """只暴露本 owner 的固定来源和本机 Workspace audience，不接受 endpoint。"""

    def __init__(self, *, owner: GatewaySkillSourceOwner, registry: GatewayWorkspaceRegistry,
                 workspace_bindings: Callable[[WorkspaceTarget], object | None] | None = None) -> None:
        self._workspace_bindings = workspace_bindings
        self.owner = owner
        self._registry = registry
        self.user_skills: GatewayUserSkillLink | None = None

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
        link = self.user_skills
        local = "origin_gateway_id" not in request
        if kind == "metadata" and link is not None and local:
            link.check_access()
        if kind == "snapshot" and link is not None and local and (read := link.start_read(identity["request_id"])):
            await link.finish_read(read)
            if not self.accepts_workspace(workspace_id):
                return {**identity, "status": 403, "detail": "Workspace is outside Gateway Skill source audience"}
        if kind in {"snapshot", "metadata", "navigation"} and self._workspace_bindings is not None:
            target = self._registry.resolve((gateway_id, workspace_id))
            if self._workspace_bindings(target) is None:
                return {**identity, "status": 503, "detail": "工作区插件配置尚未完成当前 Backend 的交接"}
        if kind == "publication":
            query = GatewaySkillPublicationRequest.model_validate(request.get("publication"))
            try:
                pending = link.start_read(identity["request_id"], query) if link is not None and local else None
                result = await self.owner.wait_for_publication(query, workspace_id=workspace_id)
                # 本机变化可立即交付；无变化的心跳不能早于本项上游的进展。
                if link is not None and pending is not None and (not result.changed or pending.done()):
                    await link.finish_read(pending)
            except GatewaySkillPublicationsClosed as error:
                return {**identity, "status": 503, "detail": str(error)}
            if not self.accepts_workspace(workspace_id):
                return {**identity, "status": 403, "detail": "Workspace is outside Gateway Skill source audience"}
            return {**identity, "status": 200, "data": result.model_dump(mode="json")}
        if kind == "snapshot":
            snapshot = self.owner.snapshot(workspace_id=workspace_id)
            # 重启或切回同一来源时内容修订可不变，但客户端必须重新接受本次绑定。
            binding = f":{snapshot.user_binding_cursor}" if snapshot.user_binding_cursor is not None else ""
            etag = f'"{snapshot.revision}{binding}"'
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
    deadline = time.time() + FEDERATION_DEADLINE_SECONDS
    if request.get("kind") == "navigation":
        navigation = ResourceNavigationRequest.model_validate(request.get("navigation"))
        deadline = min(deadline, time.time() + navigation.timeout_ms / 1000)
    if deadline_at is not None:
        deadline = min(deadline, deadline_at)
    if service.admit_rpc is not None:
        await service.admit_rpc(gateway_id, None, deadline, True)
    channel = _registered_owner_channel(service, gateway_id)
    # 这是独立的 Gateway 来源读取协议；不把 Skill 伪装成 Session read grant。
    service._check_channel(channel)
    result = await channel.request(
        method=METHOD_SKILL_SOURCES,
        request={**request, "origin_gateway_id": service.gateway_id, "nonce": new_origin_nonce()},
        timeout=remaining_deadline(deadline), deadline_at=deadline,
    )
    if _registered_owner_channel(service, gateway_id) is not channel:
        raise FederationError(FEDERATION_UNKNOWN_PEER, "Gateway Skill source 返回前 channel 已更换")
    service._check_channel(channel)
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
    service._check_channel(session)
    service._record_origin_first_use(request=request, session=session, grant_kind="gateway_skill_sources")
    if service.gateway_skill_sources is None:
        raise FederationError(FEDERATION_CAPABILITY_DENIED, "Gateway Skill source owner 未装配")
    deadline = None
    if request.get("kind") == "navigation":
        deadline = navigation_deadline(ResourceNavigationRequest.model_validate(request.get("navigation")), deadline_at=deadline_at)
    # 长轮询和导航都受原 RPC 总期限约束，不能在 owner 内重新获得预算。
    async with asyncio.timeout(remaining_deadline(deadline_at)):
        port = service.gateway_skill_sources
        kind = require_str(request, "kind")
        if kind in ("user_snapshot", "user_publication"):
            identity = {"gateway_id": service.gateway_id, "request_id": require_str(request, "request_id")}
            try:
                if kind == "user_snapshot":
                    data = port.owner.user_snapshot()
                else:
                    query = GatewaySkillPublicationRequest.model_validate(request.get("publication"))
                    data = await port.owner.wait_for_user_publication(query)
            except GatewaySkillPublicationsClosed as error:
                result = {**identity, "status": 503, "detail": str(error)}
            else:
                result = {**identity, "status": 200, "data": data.model_dump(mode="json")}
        else:
            if port.user_skills is not None and kind != "navigation":
                port.user_skills.check_access(session)
            result = await port.execute(request, deadline=deadline)
            if port.user_skills is not None and kind != "navigation":
                port.user_skills.check_access(session)
    remaining_deadline(deadline_at)
    service._check_channel(session)
    return result
