"""Workspace 消费真实 Gateway owner 的认证原始 Skill 快照。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Callable
from contextvars import Context
from dataclasses import dataclass, field

import httpx
from boxteam_plugin_sdk.lifecycle import LifetimeScope
from boxteam_plugin_sdk.request_context import require_current_request_id
from pydantic import ValidationError

from app.core.resource_uri import (
    ParsedResourceUri,
    parse_resource_uri,
    skill_display_uri,
)
from app.schemas.gateway.skill_sources import (
    GatewaySkillPublicationDTO,
    GatewaySkillSourcesDTO,
    GatewaySkillSourcesMetadataDTO,
)
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.resource_navigation import (
    ResourceNavigationRequest,
    ResourceNavigationResultDTO,
)
from app.services.infrastructure.gateway_client_common import GatewayTransportConnection
from app.services.infrastructure.resource_platform.observation.resource_observation_channel import (
    ResourceObservation,
    ResourceObservationChannel,
)
from app.services.infrastructure.resource_platform.observation.source_update_policy import (
    SourceUpdatePolicy,
)
from app.services.infrastructure.resource_platform.sources.gateway_resource_navigation import (
    send_navigation_request,
    send_navigation_request_sync,
)
from app.services.infrastructure.resource_platform.sources.resource_navigation import (
    NAVIGATION_DEADLINE_HEADER,
    ResourceFileOperationError,
    ResourceNavigation,
    navigation_deadline,
    navigation_deadline_at,
)
from app.services.infrastructure.resource_platform.sources.skill_source_identity import (
    configured_skill_identity,
    gateway_skill_revision,
    plugin_skill_identity,
)
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    ResourceUriResolveError,
)

logger = logging.getLogger(__name__)


def _connection_refused(error: BaseException) -> bool:
    cause: BaseException | None = error
    while cause is not None:
        # Windows Proactor 的拒绝连接可携带 errno=EINVAL 和 winerror=1225。
        if isinstance(cause, ConnectionRefusedError):
            return True
        cause = cause.__cause__ or cause.__context__
    return False


@dataclass(slots=True)
class _GatewaySkillState:
    gateway_id: str
    snapshot: GatewaySkillSourcesDTO | None = None
    error: str | None = "not-ready"
    etag: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    reconcile_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    task: asyncio.Task[None] | None = None
    client: httpx.AsyncClient | None = None
    bound: bool = False


@dataclass(slots=True, eq=False)
class _ObservationGeneration:
    policy: SourceUpdatePolicy
    scope: LifetimeScope
    activated: asyncio.Event = field(default_factory=asyncio.Event)
    tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)


class GatewaySkillSources:
    """按真实 Gateway owner 共享来源；请求准备只读取该 owner 的 accepted 事实。"""

    def __init__(
        self, *, workspace_id: str, connection: GatewayTransportConnection,
        local_token_supplier: Callable[[], str], observation_channel: ResourceObservationChannel,
        update_policy: SourceUpdatePolicy | None = None,
    ) -> None:
        self._workspace_id = workspace_id
        self._connection = connection
        self._local_token_supplier = local_token_supplier
        self._channel = observation_channel
        self._owners: dict[str, _GatewaySkillState] = {}
        self._generation = _ObservationGeneration(
            policy=update_policy if update_policy is not None else SourceUpdatePolicy(),
            scope=LifetimeScope("gateway-skill-observation-initial"),
        )
        self._generation.activated.set()
        self._generations = {self._generation}

    def prepare_update_policy(self, policy: SourceUpdatePolicy, scope: LifetimeScope) -> Callable[[], None]:
        """准备休眠观察任务；配置提交前不触碰当前订阅或 accepted 快照。"""
        generation = _ObservationGeneration(policy=policy, scope=LifetimeScope("gateway-skill-observation"))
        self._generations.add(generation)

        async def close_generation() -> None:
            await self._close_generation(generation)

        scope.register(close_generation, label="gateway-skill-update-policy")
        for state in self._owners.values():
            if state.bound:
                self._prepare_observer(state, generation)

        def activate() -> None:
            previous = self._generation
            # 取消先于新任务恢复，旧响应不能在发布后继续接受或发布错误状态。
            for task in previous.tasks.values():
                task.cancel()
            self._generation = generation
            for state in self._owners.values():
                if state.bound:
                    self._prepare_observer(state, generation)
                    state.task = generation.tasks.get(state.gateway_id)
            generation.activated.set()

        return activate

    def _prepare_observer(self, state: _GatewaySkillState, generation: _ObservationGeneration) -> None:
        if not generation.policy.automatic or state.gateway_id in generation.tasks:
            return

        async def observe() -> None:
            await generation.activated.wait()
            await self._observe(state.gateway_id, generation)

        task = asyncio.create_task(
            observe(), name=f"workspace-gateway-skill-sources:{state.gateway_id}", context=Context(),
        )
        generation.tasks[state.gateway_id] = task

        async def stop() -> None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        generation.scope.register(stop, label=f"gateway-skill-observer:{state.gateway_id}")

    async def _close_generation(self, generation: _ObservationGeneration) -> None:
        await generation.scope.close()
        for state in self._owners.values():
            if state.task is not None and state.task is generation.tasks.get(state.gateway_id):
                state.task = None
        self._generations.discard(generation)

    def _state(self, gateway_id: str) -> _GatewaySkillState:
        if not gateway_id:
            raise ValueError("Gateway Skill source 必须显式指定真实 owner")
        state = self._owners.get(gateway_id)
        if state is None:
            state = _GatewaySkillState(gateway_id)
            self._owners[gateway_id] = state
        return state

    def directory_id(self, *, gateway_id: str) -> str:
        return "skill-directory:" + hashlib.sha256(f"gateway-skill-sources:{gateway_id}".encode()).hexdigest()

    def snapshot(self, *, gateway_id: str) -> GatewaySkillSourcesDTO:
        state = self._owners.get(gateway_id)
        if state is None or state.error is not None or state.snapshot is None:
            raise RuntimeError(f"Gateway Skill source unavailable: gateway_id={gateway_id}, error={state.error if state is not None else 'not-ready'}")
        return state.snapshot

    async def metadata(self, *, gateway_id: str) -> GatewaySkillSourcesMetadataDTO:
        """发现只读取原 Gateway 发布的投影，不绑定来源或启动观察。"""
        request_id = require_current_request_id("Gateway Skill metadata")
        timeout = self._connection.resolve_timeout_seconds()
        outgoing = httpx.Request("GET", self._connection.resolve_gateway_url()
            + f"/api/gateway/skill-source-connections/{gateway_id}/workspaces/{self._workspace_id}/metadata",
            headers={"X-Local-Token": self._local_token_supplier(), "X-Request-ID": request_id},
            extensions={"timeout": httpx.Timeout(timeout).as_dict()})
        response = await send_navigation_request(outgoing, deadline=time.monotonic() + timeout)
        response.raise_for_status()
        envelope = APIResponse[GatewaySkillSourcesMetadataDTO].model_validate_json(response.content)
        result = envelope.data
        if response.headers.get("X-Request-ID") != request_id or envelope.request_id != request_id:
            raise ValueError("Gateway Skill metadata 响应 request_id 与原请求不一致")
        if envelope.code != 0 or result is None or (result.gateway_id, result.workspace_id) != (gateway_id, self._workspace_id):
            raise ValueError("Gateway Skill metadata 响应与原 Gateway／工作区归属不匹配")
        return result

    def _navigation_request(
        self, request: ResourceNavigationRequest, *, gateway_id: str, deadline: float,
    ) -> tuple[ParsedResourceUri, httpx.Request]:
        parsed = parse_resource_uri(request.uri, local_gateway_id=gateway_id)
        if parsed.gateway_authority is not None or parsed.scope != "gateway" or parsed.scope_id != gateway_id or parsed.kind != "skills":
            raise ResourceUriResolveError("scope_mismatch", "Gateway Skill 导航目标与固定 owner 不符")
        request_id = require_current_request_id("Gateway Skill navigation")
        outgoing = httpx.Request("POST",
            self._connection.resolve_gateway_url()
            + f"/api/gateway/skill-source-connections/{gateway_id}/workspaces/{self._workspace_id}/navigation",
            headers={
                "X-Local-Token": self._local_token_supplier(),
                "X-Request-ID": request_id,
                NAVIGATION_DEADLINE_HEADER: str(navigation_deadline_at(deadline)),
            },
            json=request.model_copy(update={"uri": parsed.display_uri}).model_dump(),
            extensions={"timeout": httpx.Timeout(min(
                self._connection.resolve_timeout_seconds(), max(0, deadline - time.monotonic()),
            )).as_dict()},
        )
        return parsed, outgoing

    def navigate_sync(
        self, request: ResourceNavigationRequest, *, gateway_id: str, deadline: float | None = None,
    ) -> ResourceNavigationResultDTO:
        deadline = navigation_deadline(request, deadline=deadline)
        parsed, outgoing = self._navigation_request(request, gateway_id=gateway_id, deadline=deadline)
        response = send_navigation_request_sync(outgoing, deadline=deadline)
        result = self._navigation_response(response, parsed, outgoing.headers["X-Request-ID"], gateway_id)
        ResourceNavigation._check_deadline(deadline)
        return result

    async def navigate(
        self, request: ResourceNavigationRequest, *, gateway_id: str, deadline: float | None = None,
    ) -> ResourceNavigationResultDTO:
        """只读传输不建立 source owner，也不复用绑定其它事件循环的观察连接。"""
        deadline = navigation_deadline(request, deadline=deadline)
        parsed, outgoing = self._navigation_request(request, gateway_id=gateway_id, deadline=deadline)
        response = await send_navigation_request(outgoing, deadline=deadline)
        result = self._navigation_response(response, parsed, outgoing.headers["X-Request-ID"], gateway_id)
        ResourceNavigation._check_deadline(deadline)
        return result

    @staticmethod
    def _navigation_response(
        response: httpx.Response, parsed: ParsedResourceUri, request_id: str, gateway_id: str,
    ) -> ResourceNavigationResultDTO:
        if response.headers.get("X-Request-ID") != request_id:
            raise ValueError("Gateway Skill navigation 响应头 request_id 与创建请求不一致")
        if response.status_code in {400, 403, 404}:
            detail = response.json().get("detail")
            if isinstance(detail, dict) and detail.get("owner") == "resource_uri_resolver":
                raise ResourceUriResolveError(detail["code"], detail["message"])
            if isinstance(detail, dict) and detail.get("owner") == "resource_file_operations":
                raise ResourceFileOperationError(detail["code"], detail["message"], reason=detail["reason"])
        response.raise_for_status()
        try:
            envelope = APIResponse[ResourceNavigationResultDTO].model_validate_json(response.content)
        except ValidationError as error:
            raise ValueError("Gateway Skill navigation 响应不符合目标 owner 合同") from error
        if envelope.request_id != request_id:
            raise ValueError("Gateway Skill navigation 响应正文 request_id 与创建请求不一致")
        result = envelope.data
        if envelope.code != 0 or result is None or result.node.uri != parsed.display_uri:
            raise ValueError("Gateway Skill navigation 响应目标不一致")
        for node in (result.node, *result.entries):
            child = parse_resource_uri(node.uri, local_gateway_id=gateway_id)
            if (
                child.gateway_authority is not None or child.scope != parsed.scope
                or child.scope_id != parsed.scope_id or child.kind != parsed.kind
                or child.tail_segments[:len(parsed.tail_segments)] != parsed.tail_segments
            ):
                raise ValueError("Gateway Skill navigation 返回了另一根的节点")
        return result

    async def ensure_bound(self, gateway_id: str) -> None:
        """真实 runtime 编译前建立来源；不参与 prepare 或 skill_load。"""
        require_current_request_id("Gateway Skill source binding")
        state = self._state(gateway_id)
        async with state.lock:
            if state.bound:
                if state.task is not None and state.task.done():
                    state.task.result()
                    raise RuntimeError("Gateway Skill source observation 意外退出")
                self.snapshot(gateway_id=gateway_id)
                return
            await self.reconcile(gateway_id=gateway_id, wait_for_connection=True)
            self.snapshot(gateway_id=gateway_id)
            # 观察是独立 HTTP 请求，由 Gateway TraceMiddleware 创建每轮身份。
            state.bound = True
            self._prepare_observer(state, self._generation)
            state.task = self._generation.tasks.get(gateway_id)

    def _client(self, state: _GatewaySkillState) -> httpx.AsyncClient:
        if state.client is None:
            state.client = httpx.AsyncClient(trust_env=False)
        return state.client

    async def reconcile(
        self, *, gateway_id: str, wait_for_connection: bool = False, independent_poll: bool = False,
        observation_generation: _ObservationGeneration | None = None,
    ) -> None:
        """唯一接受入口；独立观察由 Gateway 的 HTTP 入口创建请求身份。"""
        state = self._state(gateway_id)
        # 条件请求、验证、接受与错误发布属于同一次 owner 对账，迟到结果不得越过新版。
        async with state.reconcile_lock:
            if observation_generation is not None and observation_generation is not self._generation:
                return
            try:
                request_id = None if independent_poll else require_current_request_id("Gateway Skill source snapshot")
                headers = {"X-Local-Token": self._local_token_supplier()}
                if request_id is not None:
                    headers["X-Request-ID"] = request_id
                if state.etag is not None and state.snapshot is not None:
                    headers["If-None-Match"] = state.etag
                timeout = self._connection.resolve_timeout_seconds()
                loop = asyncio.get_running_loop()
                deadline = loop.time() + timeout
                # HTTPX 的 timeout 按网络阶段计时；首次绑定还须共享总墙钟预算。
                async with asyncio.timeout_at(deadline if wait_for_connection else None):
                    while True:
                        remaining = deadline - loop.time() if wait_for_connection else timeout
                        if wait_for_connection and remaining <= 0:
                            raise TimeoutError("Gateway Skill source 首次绑定超时")
                        try:
                            response = await self._client(state).get(
                                self._connection.resolve_gateway_url()
                                + f"/api/gateway/skill-source-connections/{gateway_id}/workspaces/{self._workspace_id}",
                                headers=headers,
                                timeout=remaining,
                            )
                        except (httpx.ConnectError, httpx.ConnectTimeout) as error:
                            # 冷启动只等连接拒绝或建立超时；DNS、网络、TLS 等错误立即失败。
                            if not wait_for_connection or not (
                                isinstance(error, httpx.ConnectTimeout) or _connection_refused(error)
                            ):
                                raise
                            await asyncio.sleep(min(0.1, max(deadline - loop.time(), 0)))
                            continue
                        break
                if observation_generation is not None and observation_generation is not self._generation:
                    return
                if response.status_code != 304:
                    response.raise_for_status()
                response_request_id = response.headers.get("X-Request-ID")
                if not response_request_id or not response_request_id.strip() or (
                    request_id is not None and response_request_id != request_id
                ):
                    raise ValueError("Gateway Skill source 响应头 request_id 无效或与创建请求不一致")
                if response.status_code == 304:
                    if response.content:
                        raise ValueError("Gateway Skill source 304 响应正文必须为空")
                    if state.snapshot is None:
                        raise ValueError("Gateway Skill source 304 缺少 accepted revision")
                    recovered = state.error is not None
                    state.error = None
                    if recovered:
                        self._notify(state)
                    return
                envelope = APIResponse[GatewaySkillSourcesDTO].model_validate_json(response.content)
                if envelope.request_id != response_request_id:
                    raise ValueError("Gateway Skill source 响应正文 request_id 与响应头不一致")
                snapshot = envelope.data
                if envelope.code != 0 or snapshot is None:
                    raise ValueError("Gateway Skill source 缺少有效 data")
                self._accept_snapshot(snapshot, gateway_id=gateway_id)
                state.etag = response.headers.get("ETag")
            except (httpx.HTTPError, OSError, RuntimeError, ValueError) as error:
                if observation_generation is not None and observation_generation is not self._generation:
                    return
                # 内部日志保留详细原因；公开观察只发布 owner 可用性，不泄漏凭据或路径。
                state.error = type(error).__name__
                self._notify(state)
                logger.error("Gateway Skill source 对账失败: gateway_id=%s error=%s", gateway_id, error)

    def _accept_snapshot(self, snapshot: GatewaySkillSourcesDTO, *, gateway_id: str) -> None:
        if snapshot.gateway_id != gateway_id or snapshot.workspace_id != self._workspace_id:
            raise ValueError("Gateway Skill source owner/audience mismatch")
        identities: set[str] = set()
        for entry in snapshot.entries:
            if entry.entry_identity in identities or entry.name in {".", ".."} or "/" in entry.name or "\\" in entry.name:
                raise ValueError("Gateway Skill source entry identity 无效")
            identities.add(entry.entry_identity)
            if entry.plugin is not None:
                if entry.layer != "gateway" or entry.plugin.workspace_id not in {None, self._workspace_id}:
                    raise ValueError("插件 Skill 来源与固定 Workspace audience 不符")
                expected_source, expected_identity, expected_uri = plugin_skill_identity(gateway_id, entry.plugin)
            elif entry.layer == "network":
                parsed = parse_resource_uri(entry.display_uri)
                source_key = parsed.tail_segments[0].removeprefix("http_")
                expected_source, expected_identity, expected_uri = configured_skill_identity("gateway", gateway_id, source_key)
            else:
                expected_source, expected_identity, expected_uri = (
                    f"gateway-skill-source:{gateway_id}:{entry.name}",
                    f"skill-entry:gateway:{gateway_id}:{entry.name}",
                    skill_display_uri(scope="gateway", scope_id=gateway_id, skill_name=entry.name),
                )
            if (
                entry.entry_identity != expected_identity or entry.source_id != expected_source
                or entry.display_uri != expected_uri
            ):
                raise ValueError("Gateway Skill source entry provenance mismatch")
            raw = entry.content.encode("utf-8")
            if len(raw) != entry.byte_length or (
                entry.available and entry.revision != "sha256:" + hashlib.sha256(raw).hexdigest()
            ):
                raise ValueError("Gateway Skill source byte revision mismatch")
        expected_revision = gateway_skill_revision(gateway_id, snapshot.available, snapshot.entries)
        if snapshot.revision != expected_revision:
            raise ValueError("Gateway Skill source publication revision mismatch")
        state = self._state(gateway_id)
        changed = snapshot != state.snapshot or state.error is not None
        state.snapshot = snapshot
        state.error = None
        if changed:
            self._notify(state)

    def _notify(self, state: _GatewaySkillState) -> None:
        self._channel.notify(ResourceObservation(
            uri=None, directory_id=self.directory_id(gateway_id=state.gateway_id),
            revision=state.snapshot.revision if state.snapshot is not None else None,
            available=state.error is None and state.snapshot is not None and state.snapshot.available,
        ))

    async def _observe(self, gateway_id: str, generation: _ObservationGeneration) -> None:
        state = self._state(gateway_id)
        policy = generation.policy
        interval = policy.poll_seconds
        if not policy.uses_events:
            assert interval is not None
            while generation is self._generation:
                await asyncio.sleep(interval)
                if generation is not self._generation:
                    return
                await self.reconcile(gateway_id=gateway_id, independent_poll=True, observation_generation=generation)
        cursor: str | None = None
        next_poll = time.monotonic() + interval if interval is not None else None
        while generation is self._generation:
            try:
                remaining = max(0, next_poll - time.monotonic()) if next_poll is not None else None
                publication = await self._wait_for_publication(state, cursor, remaining=remaining)
                if generation is not self._generation:
                    return
                if publication.changed or state.error is not None or (
                    next_poll is not None and time.monotonic() >= next_poll
                ):
                    await self.reconcile(gateway_id=gateway_id, independent_poll=True, observation_generation=generation)
                    next_poll = time.monotonic() + interval if interval is not None else None
                cursor = publication.cursor
            except (httpx.HTTPError, OSError, RuntimeError, ValueError) as error:
                if generation is not self._generation:
                    return
                state.error = type(error).__name__
                self._notify(state)
                logger.error("Gateway Skill 发布通知失败: gateway_id=%s error=%s", gateway_id, error)
                cursor = None
            if state.error is not None:
                # 重连只恢复同一通知协议，不静默切成正文轮询。
                cursor = None
                await asyncio.sleep(1)

    async def _wait_for_publication(
        self, state: _GatewaySkillState, cursor: str | None, *, remaining: float | None = None,
    ) -> GatewaySkillPublicationDTO:
        timeout = self._connection.resolve_timeout_seconds()
        wait = min(4, timeout / 2, remaining if remaining is not None else 4)
        response = await self._client(state).post(
            self._connection.resolve_gateway_url()
            + f"/api/gateway/skill-source-connections/{state.gateway_id}/workspaces/{self._workspace_id}/publications/wait",
            headers={"X-Local-Token": self._local_token_supplier()},
            json={"after_cursor": cursor, "wait_ms": max(1, int(wait * 1000))},
            timeout=timeout,
        )
        response.raise_for_status()
        request_id = response.headers.get("X-Request-ID")
        envelope = APIResponse[GatewaySkillPublicationDTO].model_validate_json(response.content)
        if not request_id or not request_id.strip() or envelope.request_id != request_id:
            raise ValueError("Gateway Skill 发布通知 request_id 无效或不一致")
        publication = envelope.data
        if envelope.code != 0 or publication is None:
            raise ValueError("Gateway Skill 发布通知缺少有效 data")
        if publication.gateway_id != state.gateway_id or publication.workspace_id != self._workspace_id:
            raise ValueError("Gateway Skill 发布通知 owner/audience mismatch")
        if publication.changed != (publication.cursor != cursor) or (publication.gap and not publication.changed):
            raise ValueError("Gateway Skill 发布通知 cursor/changed/gap 不一致")
        return publication

    async def close(self) -> None:
        try:
            results = await asyncio.gather(
                *(self._close_generation(generation) for generation in tuple(self._generations)),
                return_exceptions=True,
            )
            failures = [result for result in results if isinstance(result, Exception)]
            if failures:
                raise ExceptionGroup("Gateway Skill source observation 清理失败", failures)
        finally:
            for state in self._owners.values():
                state.bound = False
            await asyncio.gather(*(state.client.aclose() for state in self._owners.values() if state.client is not None))
