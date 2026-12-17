from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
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
    FederationError,
)

from .core import RemoteGatewayRoute, WorkspaceTarget

if TYPE_CHECKING:
    from . import GatewayWorkspaceRegistry

logger = logging.getLogger(__name__)


class RemoteGatewayConfigOwnedError(PermissionError):
    """连接由配置来源管理，不能通过手动登记入口修改。"""


def preserve_reverse_access(
    current: RemoteGatewayConnection | None, proposed: RemoteGatewayConnection,
) -> RemoteGatewayConnection:
    access = current.reverse_access if current is not None and current.remote_gateway_id == proposed.remote_gateway_id else None
    return replace(proposed, reverse_access=access)


class RegistryRemoteMixin:
    @asynccontextmanager
    async def authorize_reverse_access(
        self, connection_id: str, gateway_id: str, fingerprint: str, interrupt_wait: bool,
    ) -> AsyncIterator[None]:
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
                    yield
                finally:
                    if interrupt_wait:
                        self.remove_commit_observer(check_commit)
        except TimeoutError as error:
            if not authorization.expired():
                raise
            raise FederationError(FEDERATION_AUTHORIZATION_REVOKED, "反向访问授权已撤销", detail={"reason": "reverse_access_revoked"}) from error
        if not is_current():
            raise FederationError(FEDERATION_AUTHORIZATION_REVOKED, "反向访问授权已撤销", detail={"reason": "reverse_access_revoked"})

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
        fields = (connection.name, connection.host, connection.port, connection.username,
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
        self._remote_gateway_connections[connection.connection_id] = replace(current,
            name=connection.name, host=connection.host, port=connection.port, username=connection.username,
            private_key_path=connection.private_key_path, ssh_config_host=connection.ssh_config_host,
            remote_gateway_port=connection.remote_gateway_port, remote_pair_command=connection.remote_pair_command)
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
        self._remote_gateway_connections[connection.connection_id] = preserve_reverse_access(existing_connection, connection)
        if runtime is not None:
            previous_runtime = self._remote_gateway_runtimes.get(
                connection.connection_id
            )
            if previous_runtime is not None and previous_runtime is not runtime:
                self._retire_remote_gateway_runtime(connection.connection_id, previous_runtime)
            self._remote_gateway_runtimes[connection.connection_id] = runtime
            for target in self._targets.values():
                if connection.connection_id in target.remote_gateway_connection_ids:
                    self.invalidate_route(target.key)
        self._save(
            owner="remote_projection",
            remote_gateway_connection_ids=(connection.connection_id,),
        )

    def remote_connection_for_target(self, target: WorkspaceTarget, *, connection_id: str | None = None) -> RemoteGatewayConnection:
        """连接关系不是资源身份；多条关系不能隐式选第一条或故障切换。"""
        identities = target.remote_gateway_connection_ids
        if target.connection_kind != "remote_gateway" or (connection_id is None and len(identities) != 1):
            raise LookupError(f"工作区远端连接不能唯一确定: owner={target.key}, connections={identities}")
        if connection_id is not None and connection_id not in identities:
            raise LookupError("明确 Gateway 连接不属于所选工作区")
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
        return self.remote_gateway_route(connection_id).base_url
    def remote_gateway_connections(self) -> tuple[RemoteGatewayConnection, ...]:
        return tuple(self._remote_gateway_connections.values())

    def disable_remote_gateway(self, connection_id: str, expected_revision: str) -> WorkspaceRuntime | None:
        connection = self.assert_remote_connection_revision(connection_id, expected_revision)
        registry = cast("GatewayWorkspaceRegistry", self)
        if any(requests for (identity, _), (requests, _) in registry._remote_gateway_reference_counts.items()
               if identity == connection_id):
            raise ValueError("连接仍有活动请求，请结束相关操作后停用")
        self._remote_gateway_connections[connection_id] = replace(connection, enabled=False, connection_error=None)
        self._save(owner="remote_projection", remote_gateway_connection_ids=(connection_id,))
        # 观察只持有本入口的租约；停用不向远端 Backend 发送停止业务任务的命令。
        for target in self._targets.values():
            if connection_id in target.remote_gateway_connection_ids:
                self.invalidate_route(target.key)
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
                    self.invalidate_route(target.key)
                self._route_signatures = {key: self._route_signature(target) for key, target in self._targets.items()}
        self._cleanup_remote_gateway_if_unused(connection_id)
