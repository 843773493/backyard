from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING, cast
from uuid import uuid4

from app.core.failures import failure_detail
from app.core.path_utils import get_gateway_root
from app.gateway.credentials import FederationCredentialStore
from app.gateway.federation import RemoteGatewayConnection, ReverseGatewayAccess
from app.gateway.runtime.workspace import WorkspaceRuntime
from app.protocol.federation import (
    FEDERATION_AUTHORIZATION_REVOKED,
    FEDERATION_CAPABILITY_DENIED,
    FEDERATION_CHANNEL_CLOSED,
    FEDERATION_DEADLINE_EXCEEDED,
    FEDERATION_TARGET_AMBIGUOUS,
    FEDERATION_UNKNOWN_PEER,
    FederationError,
)
from app.schemas.gateway.management_targets import GatewayConnectionStateDTO

from .core import RemoteGatewayRoute, WorkspaceTarget

if TYPE_CHECKING:
    from . import GatewayWorkspaceRegistry

logger = logging.getLogger(__name__)


class GatewayRouteConflict(LookupError):
    """目标已登记，但选择有歧义或显式连接不属于该目标。"""


class RemoteGatewayUnavailable(LookupError):
    """连接已登记，但当前运行代次不能接收业务请求。"""


class RemoteGatewayConfigOwnedError(PermissionError):
    """连接由配置来源管理，不能通过手动登记入口修改。"""


def register_connection(
    current: RemoteGatewayConnection | None, proposed: RemoteGatewayConnection,
) -> RemoteGatewayConnection:
    # 候选可能来自旧快照或调用方缓存，不能把它携带的身份用于新登记。
    if current == proposed:
        return current
    if current is not None and (current.remote_gateway_id, current.username) == (proposed.remote_gateway_id, proposed.username):
        return replace(proposed, registration_id=current.registration_id, reverse_access=current.reverse_access)
    return replace(proposed, registration_id=uuid4().hex, reverse_access=None)


class RegistryRemoteMixin:
    @contextmanager
    def reserve_pairing(self, *connection_ids: str) -> Iterator[None]:
        # 只排斥同一连接的并发签发，不让慢 SSH 阻塞无关连接。
        if self._pairing_connections.intersection(connection_ids):
            raise ValueError("同一连接正在配对或续期，请等待原操作完成")
        self._pairing_connections.update(connection_ids)
        try:
            yield
        finally:
            self._pairing_connections.difference_update(connection_ids)

    @property
    def directory_version(self) -> tuple[str, int]:
        return self._directory_epoch, self._directory_sequence

    def _sync_connection_generations(self) -> None:
        # 删除重建、启停、参数和物理隧道变动才换代。显示名、游标、反向授权独立。
        for key in self._connection_generations.keys() - self._remote_gateway_connections.keys():
            del self._connection_generations[key]
            self._connection_states.pop(key, None)
        for key, item in self._remote_gateway_connections.items():
            identity = (item.registration_id, item.remote_gateway_id, item.enabled, item.host, item.port, item.username,
                        item.ssh_config_host, item.private_key_path, item.remote_gateway_port,
                        item.remote_pair_command, item.protocol_version, item.source_owner,
                        id(self._remote_gateway_runtimes.get(key)) if item.enabled else None)
            if key not in self._connection_generations or self._connection_generations[key][0] != identity:
                self._connection_generations[key] = identity, self._directory_sequence + 1
                self._connection_states.pop(key, None)

    def connection_generation(self, connection_id: str) -> int:
        self.remote_gateway_connection(connection_id)
        return self._connection_generations[connection_id][1]

    def connection_registration_id(self, connection_id: str) -> str:
        return self.remote_gateway_connection(connection_id).registration_id

    def publish_connection_state(self, connection_id: str, state: GatewayConnectionStateDTO) -> None:
        if self.connection_generation(connection_id) != state.generation:
            raise LookupError("连接代次已失效")
        retry_at = None if state.retry_after_ms is None else time.monotonic() + state.retry_after_ms / 1000
        if self._connection_states.get(connection_id) == (state, retry_at):
            return
        self._connection_states[connection_id] = state, retry_at
        self._notify_directory_observers()

    def connection_state(self, connection_id: str) -> GatewayConnectionStateDTO:
        item = self.remote_gateway_connection(connection_id)
        if connection_id in self._connection_states:
            state, retry_at = self._connection_states[connection_id]
            if retry_at is None:
                return state
            return state.model_copy(update={"retry_after_ms": max(0, round((retry_at - time.monotonic()) * 1000))})
        return GatewayConnectionStateDTO(
            generation=self.connection_generation(connection_id), attempt=0,
            status="disabled" if not item.enabled else "connected" if connection_id in self._remote_gateway_runtimes and not item.connection_error else "connecting",
            connection_error=item.connection_error,
            actions=["reconnect"] if item.enabled else ["enable"] if item.source_owner == "manual" else [],
        )

    def reusable_tunnel(self, connection_id: str) -> WorkspaceRuntime | None:
        runtime = self._remote_gateway_runtimes.get(connection_id)
        if runtime is not None:
            try:
                runtime.assert_healthy()
            except RuntimeError:
                return None
        return runtime

    def require_connection_access(self, connection_id: str, *, expected_registration_id: str | None = None) -> None:
        if expected_registration_id is not None:
            connection = self.remote_gateway_connection(connection_id)
            if connection.registration_id != expected_registration_id or not connection.enabled:
                raise LookupError("原远端 Gateway 连接登记已失效或停用")
        current = self._connection_states.get(connection_id)
        if current is not None and current[0].status != "connected" and current[0].failure_scope != "rpc":
            raise RemoteGatewayUnavailable(current[0].connection_error or "远程 Gateway 正在恢复")

    async def wait_for_connection_read(
        self, connection_id: str, *, registration_id: str, deadline: float, rpc: bool = False,
    ) -> None:
        """只等原登记正在进行的连接恢复。等待期间不占用路由引用，也不唤醒重拨。"""
        registry = cast("GatewayWorkspaceRegistry", self)
        changed = asyncio.Event()
        loop = asyncio.get_running_loop()
        registry.add_directory_observer(changed.set)
        try:
            async with asyncio.timeout_at(deadline):
                while True:
                    if loop.time() >= deadline:
                        raise TimeoutError("等待原 Gateway 连接超时")
                    connection = self.remote_gateway_connection(connection_id)
                    if connection.registration_id != registration_id or not connection.enabled:
                        raise LookupError("原远端 Gateway 连接登记已失效或停用")
                    state = self.connection_state(connection_id)
                    if state.status == "connected" or (not rpc and state.failure_scope == "rpc"):
                        return
                    if state.status not in ("connecting", "reconnecting") or registry.connection_owner is None:
                        raise RemoteGatewayUnavailable(state.connection_error or "远程 Gateway 连接不可用")
                    changed.clear()
                    await changed.wait()
        finally:
            registry.remove_directory_observer(changed.set)

    async def admit_rpc(self, gateway_id: str, connection_id: str | None, deadline_at: float, read: bool) -> None:
        """直连 RPC 只等原登记，未显式选路时在就绪后再次核对唯一性。"""
        try:
            selected = self.connection_for_gateway(gateway_id, connection_id=connection_id)
            state = self.connection_state(selected.connection_id)
            if state.status != "connected":
                if not read:
                    raise RemoteGatewayUnavailable(state.connection_error or "RPC 通道不可用")
                await self.wait_for_connection_read(
                    selected.connection_id, registration_id=selected.registration_id,
                    deadline=asyncio.get_running_loop().time() + deadline_at - time.time(), rpc=True,
                )
                if self.connection_for_gateway(gateway_id, connection_id=connection_id).registration_id != selected.registration_id:
                    raise LookupError("RPC 连接登记已更换")
        except TimeoutError as error:
            raise FederationError(FEDERATION_DEADLINE_EXCEEDED, "等待原 RPC 通道已到期") from error
        except RemoteGatewayUnavailable as error:
            raise FederationError(FEDERATION_CHANNEL_CLOSED, str(error)) from error
        except GatewayRouteConflict as error:
            raise FederationError(FEDERATION_TARGET_AMBIGUOUS if connection_id is None else FEDERATION_UNKNOWN_PEER, str(error)) from error
        except LookupError as error:
            raise FederationError(FEDERATION_UNKNOWN_PEER, str(error)) from error

    @asynccontextmanager
    async def authorize_reverse_access(
        self, connection_id: str, gateway_id: str, fingerprint: str, interrupt_wait: bool,
    ) -> AsyncIterator[Callable[[], None]]:
        try:
            access = self.observe_reverse_access(connection_id, gateway_id, fingerprint, attempted=True)
        except (LookupError, PermissionError) as error:
            raise FederationError(FEDERATION_AUTHORIZATION_REVOKED, "反向访问连接已停用或身份已变更") from error
        if access.status != "allowed":
            raise FederationError(
                FEDERATION_CAPABILITY_DENIED,
                "反向访问需要目标 Gateway 的本机用户授权",
                detail={"reason": "reverse_access_confirmation_required" if access.status == "pending" else "reverse_access_blocked"},
            )

        def is_current() -> bool:
            connection = self._remote_gateway_connections.get(connection_id)
            return (connection is not None and connection.enabled and connection.remote_gateway_id == gateway_id
                    and connection.reverse_access == access)

        def require_current() -> None:
            if not is_current():
                raise FederationError(FEDERATION_AUTHORIZATION_REVOKED, "反向访问授权已撤销", detail={"reason": "reverse_access_revoked"})

        loop = asyncio.get_running_loop()
        authorization = asyncio.timeout(None)

        def check_commit() -> None:
            if not is_current() and not authorization.expired():
                authorization.reschedule(loop.time())

        try:
            async with authorization:
                if interrupt_wait:
                    self.add_commit_observer(check_commit)
                try:
                    yield require_current
                finally:
                    if interrupt_wait:
                        self.remove_commit_observer(check_commit)
        except TimeoutError as error:
            if not authorization.expired():
                raise
            raise FederationError(FEDERATION_AUTHORIZATION_REVOKED, "反向访问授权已撤销", detail={"reason": "reverse_access_revoked"}) from error
        require_current()

    def observe_reverse_access(
        self, connection_id: str, gateway_id: str, fingerprint: str, *, attempted: bool = False,
    ) -> ReverseGatewayAccess:
        connection = self.remote_gateway_connection(connection_id)
        if not connection.enabled or connection.remote_gateway_id != gateway_id:
            raise PermissionError("反向访问连接已停用或对端身份已变更")
        access = connection.reverse_access
        if access is not None and access.fingerprint == fingerprint and (access.status != "unconfirmed" or not attempted):
            return access
        access = ReverseGatewayAccess(fingerprint, uuid4().hex, "pending" if attempted else "unconfirmed")
        self._remote_gateway_connections[connection_id] = replace(connection, reverse_access=access)
        self._save(owner="remote_projection", remote_gateway_connection_ids=(connection_id,))
        return access

    def decide_reverse_access(self, connection_id: str, expected_revision: str, allowed: bool) -> None:
        connection = self.remote_gateway_connection(connection_id)
        current = connection.reverse_access
        if current is None or current.revision != expected_revision:
            raise ValueError("反向访问状态已变更，请根据最新状态操作")
        if allowed and not connection.enabled:
            raise ValueError("停用的连接不能允许反向访问")
        access = ReverseGatewayAccess(current.fingerprint, uuid4().hex, "allowed" if allowed else "blocked")
        self._remote_gateway_connections[connection_id] = replace(connection, reverse_access=access)
        self._save(owner="remote_projection", remote_gateway_connection_ids=(connection_id,))

    def remote_connection_revision(self, connection_id: str) -> str:
        connection = self.remote_gateway_connection(connection_id)
        fields = (connection.registration_id, connection.name, connection.host, connection.port, connection.username,
                  connection.private_key_path, connection.ssh_config_host, connection.remote_gateway_port, connection.enabled,
                  connection.remote_pair_command, connection.remote_gateway_id, connection.protocol_version, connection.source_owner)
        return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()

    def assert_remote_connection_revision(self, connection_id: str, expected: str) -> RemoteGatewayConnection:
        connection = self.remote_gateway_connection(connection_id)
        if connection.source_owner != "manual":
            raise RemoteGatewayConfigOwnedError("配置管理的连接必须通过原配置来源保存")
        if self.remote_connection_revision(connection_id) != expected:
            raise ValueError("连接已被其它客户端修改；草稿已保留，请重新读取后保存")
        return connection

    def update_remote_gateway_metadata(self, connection: RemoteGatewayConnection, expected_revision: str) -> None:
        current = self.assert_remote_connection_revision(connection.connection_id, expected_revision)
        # 草稿只能修改连接参数；异步解析期间产生的运行状态和远端配置游标继续归原 owner。
        proposed = replace(current,
            name=connection.name, host=connection.host, port=connection.port, username=connection.username,
            private_key_path=connection.private_key_path, ssh_config_host=connection.ssh_config_host,
            remote_gateway_port=connection.remote_gateway_port, remote_pair_command=connection.remote_pair_command)
        self._remote_gateway_connections[connection.connection_id] = register_connection(current, proposed)
        self._save(owner="remote_projection", remote_gateway_connection_ids=(connection.connection_id,))

    def mark_remote_gateway_error(self, connection_id: str, detail: str) -> None:
        connection = self.remote_gateway_connection(connection_id)
        if connection.connection_error == detail:
            return
        self._remote_gateway_connections[connection_id] = replace(connection, connection_error=detail)
        self._save(owner="remote_projection", remote_gateway_connection_ids=(connection_id,))

    def upsert_remote_gateway(
        self,
        connection: RemoteGatewayConnection,
        *,
        runtime: WorkspaceRuntime | None = None,
    ) -> None:
        existing_connection = self._remote_gateway_connections.get(
            connection.connection_id
        )
        if (
            existing_connection is not None
            and existing_connection.source_owner != connection.source_owner
        ):
            raise PermissionError(
                "Gateway 远程连接 source owner 不允许通过 upsert 改变: "
                f"connection_id={connection.connection_id}, "
                f"current={existing_connection.source_owner}, "
                f"requested={connection.source_owner}"
            )
        key = connection.connection_id
        self._remote_gateway_connections[key] = register_connection(existing_connection, connection)
        self._save(owner="remote_projection", remote_gateway_connection_ids=(key,), notify=False)
        previous_runtime = self._remote_gateway_runtimes.get(key)
        if runtime is not None and previous_runtime is not runtime:
            self._remote_gateway_runtimes[key] = runtime
            self.invalidate_connection_routes(key)
            if previous_runtime is not None:
                self._retire_remote_gateway_runtime(key, previous_runtime)
        self._notify_commit_observers()

    def connection_for_gateway(self, gateway_id: str, *, connection_id: str | None = None) -> RemoteGatewayConnection:
        """按实际登记选择一跳，不因另一条连接离线而忽略歧义。"""
        if connection_id is not None:
            connection = self.remote_gateway_connection(connection_id)
            if connection.remote_gateway_id != gateway_id:
                raise GatewayRouteConflict("远端连接与稳定目标 Gateway 归属不匹配")
            return connection
        matches = [item for item in self.remote_gateway_connections() if item.remote_gateway_id == gateway_id]
        if not matches:
            raise LookupError("当前入口没有登记到目标 Gateway 的管理连接")
        if len(matches) > 1:
            raise GatewayRouteConflict("目标 Gateway 管理连接不能唯一确定，请明确 gateway_connection_id")
        return matches[0]

    def remote_connection_for_target(self, target: WorkspaceTarget, *, connection_id: str | None = None) -> RemoteGatewayConnection:
        """连接关系不是资源身份；多条关系不能隐式选第一条或故障切换。"""
        identities = target.remote_gateway_connection_ids
        if target.connection_kind != "remote_gateway" or (connection_id is None and len(identities) != 1):
            raise GatewayRouteConflict(f"工作区远端连接不能唯一确定: owner={target.key}, connections={identities}")
        if connection_id is not None and connection_id not in identities:
            raise GatewayRouteConflict("明确 Gateway 连接不属于所选工作区")
        connection = self.remote_gateway_connection(connection_id if connection_id is not None else identities[0])
        if connection.remote_gateway_id != target.gateway_id:
            raise RuntimeError(f"工作区连接归属不匹配: owner={target.key}, connection={connection.connection_id}")
        return connection

    def remote_gateway_connection(
        self,
        connection_id: str,
    ) -> RemoteGatewayConnection:
        connection = self._remote_gateway_connections.get(connection_id)
        if connection is None:
            error = LookupError(f"未知远程 Gateway 连接: {connection_id}")
            raise LookupError(failure_detail(error, stage="gateway-remote-connection", label="未知远程 Gateway 连接")) from error
        return connection
    def remote_gateway_route(self, connection_id: str, *, check_health: bool = False) -> RemoteGatewayRoute:
        connection = self.remote_gateway_connection(connection_id)
        if not connection.enabled:
            raise LookupError("远程 Gateway 连接已停用")
        runtime = self._remote_gateway_runtimes.get(connection_id)
        if runtime is None:
            error = LookupError(f"远程 Gateway 隧道尚未连接: {connection_id}")
            raise LookupError(failure_detail(error, stage="gateway-remote-url", label="远程 Gateway 隧道尚未连接")) from error
        if check_health:
            runtime.assert_healthy()
        return RemoteGatewayRoute(connection, runtime.service_urls["workspace_api"], runtime.route_generation)

    def remote_gateway_url(self, connection_id: str) -> str:
        self.require_connection_access(connection_id)
        return self.remote_gateway_route(connection_id).base_url
    def remote_gateway_connections(self) -> tuple[RemoteGatewayConnection, ...]:
        return tuple(self._remote_gateway_connections.values())

    def assert_connection_requests_drained(self, connection_id: str) -> None:
        registry = cast("GatewayWorkspaceRegistry", self)
        if any(requests for (identity, _), (requests, _) in registry._remote_gateway_reference_counts.items()
               if identity == connection_id):
            raise ValueError("连接仍有活动请求，请结束相关操作后停用或编辑")

    def disable_remote_gateway(self, connection_id: str, expected_revision: str) -> WorkspaceRuntime | None:
        connection = self.assert_remote_connection_revision(connection_id, expected_revision)
        self.assert_connection_requests_drained(connection_id)
        self._remote_gateway_connections[connection_id] = replace(connection, enabled=False, connection_error=None)
        self._save(owner="remote_projection", remote_gateway_connection_ids=(connection_id,))
        # 观察只持有本入口的租约；停用不向远端 Backend 发送停止业务任务的命令。
        self.invalidate_connection_routes(connection_id)
        runtime = self._remote_gateway_runtimes.pop(connection_id, None)
        if runtime is not None:
            self._register_retired_remote_gateway_runtime(connection_id, runtime)
        return runtime
    def _close_unused_remote_gateway(self, connection_id: str | None) -> None:
        if connection_id is None:
            return
        if any(
            connection_id in target.remote_gateway_connection_ids
            for target in self._targets.values()
        ):
            return
        self._cleanup_remote_gateway_if_unused(connection_id)
    def _cleanup_remote_gateway_if_unused(self, connection_id: str) -> None:
        self._close_retired_remote_gateway_runtimes(connection_id)
        if self._has_route_references_for_connection(connection_id):
            return
        # 已登记的空 Gateway 仍是一条有效连接；工作区数量不决定连接生命周期。
        if connection_id in self._remote_gateway_connections:
            return
        if any(
            connection_id in target.remote_gateway_connection_ids
            for target in self._targets.values()
        ):
            return
        active_runtime = self._remote_gateway_runtimes.get(connection_id)
        if active_runtime is not None:
            active_runtime.close()
            self._remote_gateway_runtimes.pop(connection_id)
        self._remote_gateway_connections.pop(connection_id, None)
        FederationCredentialStore(
            storage_path=get_gateway_root() / "credentials" / "federation.json"
        ).remove(connection_id)

    def _register_retired_remote_gateway_runtime(
        self,
        connection_id: str,
        retired_runtime: WorkspaceRuntime,
    ) -> None:
        retired_runtimes = self._retired_remote_gateway_runtimes.get(connection_id)
        if retired_runtimes is None:
            self._retired_remote_gateway_runtimes[connection_id] = [retired_runtime]
        else:
            retired_runtimes.append(retired_runtime)

    def _retire_remote_gateway_runtime(self, connection_id: str, runtime: WorkspaceRuntime, *, defer: bool = False) -> None:
        if not defer and not self._has_remote_runtime_references(connection_id, runtime):
            try:
                runtime.close()
            except Exception:
                logger.exception("远端 Gateway 旧隧道释放失败: connection_id=%s", connection_id)
            else:
                return
        self._register_retired_remote_gateway_runtime(connection_id, runtime)

    def _has_route_references_for_connection(self, connection_id: str) -> bool:
        return any(identity == connection_id for identity, _ in self._remote_gateway_reference_counts)

    def _has_remote_runtime_references(self, connection_id: str, runtime: WorkspaceRuntime) -> bool:
        return (connection_id, id(runtime)) in self._remote_gateway_reference_counts

    def _close_retired_remote_gateway_runtimes(self, connection_id: str) -> None:
        retired_runtimes = tuple(
            self._retired_remote_gateway_runtimes.get(connection_id, [])
        )
        successfully_closed_runtimes: list[WorkspaceRuntime] = []
        try:
            for retired_runtime in retired_runtimes:
                if (self._has_remote_runtime_references(connection_id, retired_runtime)
                    or self._remote_runtime_retirement_deferred(retired_runtime)):
                    continue
                retired_runtime.close()
                successfully_closed_runtimes.append(retired_runtime)
        finally:
            if successfully_closed_runtimes:
                self._remove_retired_runtime_instances(
                    tuple(
                        (connection_id, retired_runtime)
                        for retired_runtime in successfully_closed_runtimes
                    )
                )

    def _remote_runtime_retirement_deferred(self, runtime: WorkspaceRuntime) -> bool:
        """待决 batch 仍需旧代完成回滚，普通请求释放不能先关闭它。"""
        registry = cast("GatewayWorkspaceRegistry", self)
        return any(
            retired_runtime is runtime
            for batch in registry._deferred_registry_batches.values()
            for _, retired_runtime in batch.retired_runtimes
        )

    def _remove_retired_runtime_instances(
        self,
        retired_runtime_entries: tuple[tuple[str, WorkspaceRuntime], ...],
    ) -> None:
        runtime_ids_by_connection: dict[str, set[int]] = {}
        for connection_id, runtime_to_remove in retired_runtime_entries:
            runtime_ids = runtime_ids_by_connection.get(connection_id)
            if runtime_ids is None:
                runtime_ids = set()
                runtime_ids_by_connection[connection_id] = runtime_ids
            runtime_ids.add(id(runtime_to_remove))

        for connection_id, runtime_ids in runtime_ids_by_connection.items():
            retired_runtimes = self._retired_remote_gateway_runtimes.get(connection_id)
            if retired_runtimes is None:
                continue
            retained_runtimes = [
                retired_runtime
                for retired_runtime in retired_runtimes
                if id(retired_runtime) not in runtime_ids
            ]
            if retained_runtimes:
                self._retired_remote_gateway_runtimes[
                    connection_id
                ] = retained_runtimes
            else:
                self._retired_remote_gateway_runtimes.pop(connection_id, None)

    def validate_remote_gateway_removal(self, connection_id: str) -> tuple[WorkspaceTarget, ...]:
        """清理转发与提交解绑共用同一份 owner、活动引用校验。"""
        connection = self.remote_gateway_connection(connection_id)
        if connection.source_owner != "manual":
            raise RemoteGatewayConfigOwnedError("配置管理的远端连接必须通过配置 owner 删除")
        if self._has_route_references_for_connection(connection_id):
            raise RuntimeError(f"Gateway 不能删除仍有管理请求引用的远端连接: {connection_id}")
        affected = tuple(target for target in self._targets.values() if connection_id in target.remote_gateway_connection_ids)
        for target in affected:
            if len(target.remote_gateway_connection_ids) == 1:
                self._assert_route_references_drained(target.key)
        return affected

    def remove_remote_gateway(self, connection_id: str) -> None:
        """只解绑指定连接；其它连接仍引用的资源记录保持原 owner。"""
        from dataclasses import replace

        affected = self.validate_remote_gateway_removal(connection_id)
        previous = self._capture_registry_state()
        previous_commit = self._last_committed_snapshot
        for target in affected:
            remaining = tuple(identity for identity in target.remote_gateway_connection_ids if identity != connection_id)
            if remaining:
                self._targets[target.key] = replace(target, remote_gateway_connection_ids=remaining)
            else:
                del self._targets[target.key]
        for target in self._targets.values():
            if target.parent_workspace is not None and target.parent_workspace not in self._targets:
                target.parent_workspace = None
        self._remote_gateway_connections.pop(connection_id)
        if self._active_workspace not in self._targets:
            self._active_workspace = self._default_workspace_key()
        try:
            self._save(owner="remote_projection", remote_gateway_connection_ids=(connection_id,))
        except BaseException:
            if self._last_committed_snapshot is previous_commit:
                self._restore_registry_state(previous)
            raise
        finally:
            if self._last_committed_snapshot is not previous_commit:
                for target in affected:
                    self.invalidate_route(target.key, connection_id=connection_id)
                self._route_signatures = {key: self._route_signature(target) for key, target in self._targets.items()}
        self._cleanup_remote_gateway_if_unused(connection_id)
