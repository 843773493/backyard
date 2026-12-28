"""复用 registry 隧道和凭据的唯一长期 channel 生命周期。"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import httpx
from websockets.exceptions import InvalidStatus

from app.core.failures import failure_detail
from app.gateway.credentials import FederationCredentialStore
from app.gateway.federation import RemoteIdentityError, RemotePairingRequired
from app.gateway.federation.channel import FederationChannelSession
from app.gateway.federation.dialer import HubDialRequest, dial_spoke_channel
from app.gateway.federation.ports import FederationSpoke
from app.gateway.federation.rpc import FederationRpcService
from app.gateway.registry import (
    GatewayWorkspaceRegistry,
    RemoteProjectionPublishedError,
    WorkspaceTarget,
)
from app.gateway.remote_gateway import restore_remote_gateway
from app.protocol.federation import (
    FEDERATION_AUTHORIZATION_REVOKED,
    FEDERATION_INVALID_CREDENTIAL,
    FEDERATION_MALFORMED_FRAME,
    FEDERATION_MISSING_CREDENTIAL,
    FEDERATION_UNKNOWN_PEER,
    FederationError,
)
from app.schemas.gateway.management_targets import GatewayConnectionStateDTO

logger = logging.getLogger(__name__)


def registered_spokes(registry: GatewayWorkspaceRegistry) -> tuple[FederationSpoke, ...]:
    return tuple(FederationSpoke(item.remote_gateway_id, item.connection_id)
                 for item in registry.remote_gateway_connections() if item.enabled)


@dataclass(slots=True)
class _Recovery:
    generation: int
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    result: asyncio.Future[tuple[WorkspaceTarget, ...]] | None = None
    online_since: float | None = None
    failures: int = 0
    verifying: bool = False
    re_pair_revision: str | None = None

    def settle(self, *, targets: tuple[WorkspaceTarget, ...] = (), error: Exception | None = None) -> None:
        if self.result is None:
            return
        if error is None:
            self.result.set_result(targets)
        else:
            self.result.set_exception(error)
            self.result.exception()  # 所有手动等待者都可能已取消。
        self.result = None
        self.re_pair_revision = None

    def disconnected(self, now: float) -> None:
        if self.online_since is not None and now - self.online_since >= 30:
            self.failures = 0
        self.online_since = None

    def backoff(self) -> int:
        self.failures += 1
        return (1, 2, 4, 8, 16, 30)[min(5, self.failures - 1)]


def _blocked(error: Exception) -> bool:
    if isinstance(error, (PermissionError, RemoteIdentityError, ValueError, FileNotFoundError)):
        return True
    if isinstance(error, (httpx.HTTPStatusError, InvalidStatus)):
        return error.response.status_code in (401, 403)
    return isinstance(error, FederationError) and error.code in {
        FEDERATION_AUTHORIZATION_REVOKED, FEDERATION_INVALID_CREDENTIAL, FEDERATION_MISSING_CREDENTIAL,
        FEDERATION_MALFORMED_FRAME, FEDERATION_UNKNOWN_PEER,
    }


class FederationChannelOwner:
    def __init__(
        self, *, registry: GatewayWorkspaceRegistry, credentials: FederationCredentialStore,
        gateway_root: Path, service: FederationRpcService, log_dir: Path,
        health_request_timeout_seconds: float, health_poll_interval_seconds: float,
    ) -> None:
        self._registry = registry
        self._credentials = credentials
        self._root = gateway_root
        self._service = service
        self._log_dir = log_dir
        self._health_timeout = health_request_timeout_seconds
        self._health_poll = health_poll_interval_seconds
        self._recoveries: dict[str, _Recovery] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._sessions: dict[str, FederationChannelSession] = {}
        self._changed = asyncio.Event()
        self._runner: asyncio.Task[None] | None = None
        self._failure: BaseException | None = None

    def registry_committed(self) -> None:
        self._changed.set()

    async def start(self) -> None:
        if self._registry.connection_owner is not None:
            raise RuntimeError("FederationChannelOwner 不允许重复启动")
        self._registry.connection_owner = self
        self._registry.add_commit_observer(self.registry_committed)
        self._reconcile()
        self._runner = asyncio.create_task(self._run(), name="federation-channel-owner")
        self._runner.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            self._failure = error
            logger.error("联邦 channel owner 失败", exc_info=(type(error), error, error.__traceback__))

    async def _run(self) -> None:
        while True:
            await self._changed.wait()
            self._changed.clear()
            self._reconcile()

    def _reconcile(self) -> None:
        desired = {item.connection_id: self._registry.connection_generation(item.connection_id)
                   for item in self._registry.remote_gateway_connections() if item.enabled}
        for key, task in tuple(self._tasks.items()):
            if self._recoveries[key].generation == desired.get(key):
                continue
            if not task.done():
                if not task.cancelling():
                    task.cancel()
                continue
            self._tasks.pop(key)
            self._recoveries.pop(key).settle(error=LookupError("原连接登记已失效"))
        for key, generation in desired.items():
            if key in self._tasks:
                continue
            state = self._recoveries[key] = _Recovery(generation)
            task = asyncio.create_task(self._recover(key, state), name=f"federation-recovery:{key}")
            task.add_done_callback(self._finished)
            task.add_done_callback(lambda _: self._changed.set())
            self._tasks[key] = task

    async def reconnect(self, key: str, *, re_pair_revision: str | None = None) -> tuple[WorkspaceTarget, ...]:
        self.assert_healthy()
        self._reconcile()
        state = self._recoveries.get(key)
        if state is None or state.generation != self._registry.connection_generation(key):
            raise LookupError("连接已停用或正在换代")
        if re_pair_revision is not None:
            if self._registry.remote_connection_revision(key) != re_pair_revision:
                raise ValueError("连接参数已变化，请核对后重新配对")
            if state.result is not None:
                if re_pair_revision != state.re_pair_revision:
                    raise ValueError("连接正在恢复，请等待本次核验完成")
            elif "re_pair" not in self._registry.connection_state(key).actions:
                raise ValueError("当前连接不需要重新配对")
            state.re_pair_revision = re_pair_revision
        if state.result is None:
            state.result = asyncio.get_running_loop().create_future()
            if not state.verifying:
                state.wake.set()
        return await asyncio.shield(state.result)

    def verify_after_transport_error(self, key: str, runtime: object) -> None:
        state = self._recoveries.get(key)
        if (state is not None and state.online_since is not None and not state.verifying
                and self._registry.connection_generation(key) == state.generation
                and self._registry.reusable_tunnel(key) is runtime):
            state.wake.set()

    async def _restore(self, key: str, *, re_pair_revision: str | None = None) -> tuple[WorkspaceTarget, ...]:
        return await restore_remote_gateway(
            registry=self._registry, connection_id=key, log_dir=self._log_dir, re_pair_revision=re_pair_revision,
            health_request_timeout_seconds=self._health_timeout, health_poll_interval_seconds=self._health_poll,
        )

    async def _recover(self, key: str, state: _Recovery) -> None:
        loop = asyncio.get_running_loop()
        interrupted = loop.time()
        immediate = True
        initial = self._registry.reusable_tunnel(key) is None
        verify = initial
        targets: tuple[WorkspaceTarget, ...] = ()
        scope: Literal["ssh", "gateway", "rpc"] = "ssh" if initial else "rpc"
        detail = None

        def publish(*, retry: int | None = None, blocked: bool = False, re_pair: bool = False) -> None:
            offline = loop.time() - interrupted >= 40
            self._registry.publish_connection_state(key, GatewayConnectionStateDTO(
                generation=state.generation, attempt=state.failures + (retry is None),
                status="blocked" if blocked else "offline" if offline else "connecting" if initial else "reconnecting",
                failure_scope=scope, connection_error=detail, retry_after_ms=None if retry is None else retry * 1000,
                actions=["re_pair", "edit"] if re_pair else ["edit"] if blocked else ["reconnect"],
            ))

        def mark_offline() -> None:
            if state.online_since is None and self._recoveries.get(key) is state and any(
                item.connection_id == key for item in self._registry.remote_gateway_connections()
            ):
                current = self._registry.connection_state(key)
                if current.generation == state.generation:
                    self._registry.publish_connection_state(key, current.model_copy(update={"status": "offline"}))

        while True:
            state.wake.clear()
            timer = loop.call_at(interrupted + 40, mark_offline) if loop.time() - interrupted < 40 else None
            try:
                if self._registry.reusable_tunnel(key) is None:
                    scope, verify = "ssh", True
                publish()
                deadline = loop.time() + 60
                async with asyncio.timeout_at(deadline) as attempt:
                    if verify:
                        if self._registry.reusable_tunnel(key) is not None:
                            scope = "gateway"
                        try:
                            targets = await self._restore(key, re_pair_revision=state.re_pair_revision)
                        except RemoteProjectionPublishedError as error:
                            state.settle(error=error)
                            logger.exception("连接投影已提交，后续处理失败: %s", key)
                            targets = error.publication.targets
                        state.generation = self._registry.connection_generation(key)
                        verify = False
                    route = self._registry.remote_gateway_route(key, check_health=True)
                    credential = self._credentials.get(key)
                    if credential.peer_gateway_id != self._service.gateway_id:
                        raise PermissionError("outbound federation credential 不属于当前 hub")
                    scope = "rpc"
                    publish()
                    request = HubDialRequest(route.base_url, credential.token, route.connection.remote_gateway_id,
                                             key, route.generation)
                    expiry = loop.call_later(max(0, credential.expires_at.timestamp() - time.time()), state.wake.set)
                    try:
                        reason = await self._keep_channel(request, state, targets, attempt)
                    finally:
                        expiry.cancel()
                interrupted = loop.time()
                if state.online_since is not None and interrupted - state.online_since >= 30:
                    immediate = True
                state.disconnected(interrupted)
                initial = False
                detail = None
                if isinstance(reason, tuple):
                    # 已用新凭据核实并发布目标。只切换 RPC 通道，不再请求目录或消耗重试次数。
                    targets, verify = reason, False
                    continue
                if reason is not None and _blocked(reason):
                    raise reason
                # 通道断开后只核实这一路的控制面。复用健康隧道，区分目标停止与单独 RPC 失败。
                verify = True
                if immediate and not state.failures:
                    immediate = False
                    continue
                raise reason or ConnectionError("联邦通道短时恢复后再次中断")
            except asyncio.CancelledError:
                raise
            except Exception as error:
                if self._failure is error:
                    raise
                if self._tasks.get(key) is not asyncio.current_task() or not any(
                    item.connection_id == key and item.enabled for item in self._registry.remote_gateway_connections()
                ) or state.generation != self._registry.connection_generation(key):
                    return
                if state.online_since is not None:
                    interrupted = loop.time()
                    state.disconnected(interrupted)
                    verify, initial = True, False
                if verify and scope != "rpc" and self._registry.reusable_tunnel(key) is not None:
                    scope = "gateway"
                blocked = _blocked(error)
                if blocked and (scope == "rpc" or isinstance(error, (
                    PermissionError, RemoteIdentityError, httpx.HTTPStatusError,
                ))):
                    scope = "gateway"
                detail = failure_detail(error, stage=f"remote_{scope}", label="远端连接恢复失败")
                if isinstance(error, RemotePairingRequired):
                    detail = "原 SSH 配对凭据不可用，请在连接管理中核对目标并重新配对。"
                state.settle(error=error if isinstance(error, (LookupError, ValueError, OSError, RuntimeError, httpx.HTTPError))
                             else RuntimeError(detail))
                if blocked:
                    publish(blocked=True, re_pair=isinstance(error, RemotePairingRequired))
                    if timer is not None:
                        timer.cancel()
                    state.wake.clear()
                    await state.wake.wait()
                    interrupted = loop.time()
                    verify = True
                    continue
                delay = state.backoff()
                publish(retry=delay)
                state.wake.clear()
                try:
                    async with asyncio.timeout(delay):
                        await state.wake.wait()
                except TimeoutError:
                    pass
            finally:
                if timer is not None:
                    timer.cancel()

    async def _keep_channel(
        self, request: HubDialRequest, state: _Recovery,
        targets: tuple[WorkspaceTarget, ...], attempt: asyncio.Timeout,
    ) -> FederationError | tuple[WorkspaceTarget, ...] | None:
        epoch = max((item.channel_epoch for item in self._service.control_store.active_channels()), default=0)
        session = None
        try:
            session = await dial_spoke_channel(
                request=request, local_gateway_id=self._service.gateway_id, gateway_root=self._root,
                handler=self._service.request_handler(), channel_epoch=max(epoch + 1, time.time_ns()),
            )
            key = request.connection_id
            if self._registry.connection_generation(key) != state.generation:
                raise LookupError("联邦握手期间连接已换代")
            await self._service.adopt_outbound_channel(session)
            peer = session.handshake.peer
            self._registry.observe_reverse_access(peer.connection_id, peer.gateway_id, peer.signing_key_fingerprint)
            self._sessions[key] = session
            attempt.reschedule(None)
            state.online_since = asyncio.get_running_loop().time()
            self._registry.publish_connection_state(key, GatewayConnectionStateDTO(
                generation=state.generation, attempt=0, status="connected", actions=["reconnect"],
            ))
            state.wake.clear()
            state.settle(targets=targets)
            reason = await self._monitor(key, state, session, request.credential_token)
            if not isinstance(reason, tuple):
                logger.warning("联邦 spoke channel 断开: peer=%s, reason=%s", request.expected_peer_gateway_id, reason)
            return reason
        finally:
            if session is not None:
                self._sessions.pop(request.connection_id, None)
                active_error = sys.exception()
                cancellation_error = (
                    active_error
                    if isinstance(active_error, asyncio.CancelledError)
                    else None
                )
                cleanup_error: BaseException | None = None
                try:
                    self._service.unregister_channel(session.channel_instance_id)
                except BaseException as error:  # noqa: BLE001 - 后续仍须关闭并 join 已取得的 session
                    if isinstance(error, asyncio.CancelledError):
                        cancellation_error = cancellation_error or error
                    else:
                        cleanup_error = error
                for action, cleanup in (
                    ("关闭联邦 channel", session.close),
                    ("等待联邦 channel 任务结束", session.join),
                ):
                    try:
                        await cleanup()
                    except BaseException as error:  # noqa: BLE001 - 一项清理失败后仍执行后续清理
                        if isinstance(error, asyncio.CancelledError):
                            cancellation_error = cancellation_error or error
                        elif cleanup_error is None:
                            cleanup_error = error
                        else:
                            cleanup_error.add_note(
                                f"{action}也失败：{type(error).__name__}: {error}"
                            )
                if cleanup_error is not None:
                    self._failure = cleanup_error
                    if active_error is not None:
                        active_error.add_note(
                            "清理已取得的联邦 channel 时失败："
                            f"{type(cleanup_error).__name__}: {cleanup_error}"
                        )
                    elif cancellation_error is not None:
                        cancellation_error.add_note(
                            "取消时联邦 channel 清理也失败："
                            f"{type(cleanup_error).__name__}: {cleanup_error}"
                        )
                        raise cancellation_error
                    else:
                        raise cleanup_error
                elif active_error is None and cancellation_error is not None:
                    raise cancellation_error

    async def _monitor(
        self, key: str, state: _Recovery, session: FederationChannelSession, original_token: str,
    ) -> FederationError | tuple[WorkspaceTarget, ...] | None:
        # 健康期间只等通道关闭或显式核实，不定时请求远端。人工与代理疑似断连共享本次核实。
        closed = asyncio.create_task(session.wait_closed())
        try:
            while not closed.done():
                wake = asyncio.create_task(state.wake.wait())
                try:
                    await asyncio.wait((wake, closed), return_when=asyncio.FIRST_COMPLETED)
                finally:
                    wake.cancel()
                    await asyncio.gather(wake, return_exceptions=True)
                if closed.done() or self._registry.reusable_tunnel(key) is None:
                    break
                state.wake.clear()
                state.verifying = True
                try:
                    async with asyncio.timeout(60):
                        targets = await self._restore(key)
                        if self._credentials.get(key).token != original_token:
                            return targets
                        state.settle(targets=targets)
                except RemoteProjectionPublishedError as error:
                    state.settle(error=error)
                    logger.exception("连接投影已提交，后续处理失败: %s", key)
                finally:
                    state.verifying = False
            return closed.result() if closed.done() else None
        finally:
            closed.cancel()
            await asyncio.gather(closed, return_exceptions=True)

    def assert_healthy(self) -> None:
        if self._failure is not None:
            raise RuntimeError(f"联邦 channel owner 已失败: {self._failure}") from self._failure

    async def stop(self) -> None:
        tasks = list(self._tasks.values())
        if self._runner is not None:
            tasks.append(self._runner)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        for state in self._recoveries.values():
            state.settle(error=LookupError("Gateway 已关闭"))
        self._recoveries.clear()
        self._registry.connection_owner = None
        self._runner = None
        self._registry.remove_commit_observer(self.registry_committed)
        await self._service.close_channels()
        self.assert_healthy()
