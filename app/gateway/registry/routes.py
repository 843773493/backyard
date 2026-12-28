from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, TypeVar, cast

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded

from app.core.backend_identity import validate_backend_id
from app.core.path_utils import get_gateway_root
from app.core.workspace_identity import validate_workspace_id
from app.gateway.auth import LOCAL_TOKEN
from app.gateway.credentials import FederationCredentialStore
from app.gateway.runtime.managed_backend import (
    ManagedBackendOwner,
    ManagedBackendUnavailableError,
)
from app.gateway.service_types import GatewayServiceName
from app.protocol.gateway_http import TARGET_GATEWAY_ID_HEADER

from .core import (
    RemoteGatewayReference,
    WorkspaceRouteLease,
    WorkspaceSelector,
    WorkspaceTarget,
)
from .remote import RemoteGatewayUnavailable

if TYPE_CHECKING:
    from . import GatewayWorkspaceRegistry

_QueryResult = TypeVar("_QueryResult")


class WorkspaceQueryRouteInvalidated(LookupError):
    """原查询路由已失效，本次查询不得再派发。"""


@dataclass(frozen=True, slots=True)
class WorkspaceQueryRoute:
    base_url: str
    lease: WorkspaceRouteLease
    headers: dict[str, str] = field(repr=False)

    @property
    def connection_id(self) -> str | None:
        return self.lease.remote.connection_id if self.lease.remote is not None else None

    @property
    def read_scope(self) -> tuple[str, str | None, str, frozenset[tuple[str, str]]]:
        return (self.lease.token, self.connection_id, self.base_url,
                frozenset((key, value) for key, value in self.headers.items() if key != "X-Request-ID"))

    def require_active(self) -> None:
        if self.lease.invalidated.is_set():
            raise WorkspaceQueryRouteInvalidated("查询期间目标路由失效，请重试原目标")

    async def read(self, operation: Callable[[], Coroutine[Any, Any, _QueryResult]]) -> _QueryResult:
        self.require_active()
        request = asyncio.create_task(operation())
        invalidated = asyncio.create_task(self.lease.invalidated.wait())

        async def settle() -> None:
            for task in (request, invalidated):
                if not task.done():
                    task.cancel()
            await asyncio.gather(request, invalidated, return_exceptions=True)

        try:
            await asyncio.wait((request, invalidated), return_when=asyncio.FIRST_COMPLETED)
        finally:
            await run_cleanup_shielded(settle, propagate_cancel=True)
        self.require_active()
        return request.result()


@dataclass(frozen=True, slots=True)
class BackendManagementRoute:
    """同一已登记进程组的短请求路由；稳定安装域仍由目标 Backend 回执确认。"""

    base_url: str
    preferred: bool
    leases: tuple[WorkspaceRouteLease, ...]
    backend_id: str | None
    owner: ManagedBackendOwner | None = None
    target: WorkspaceTarget | None = None
    backend_generation: str | None = None
    member_targets: tuple[WorkspaceTarget, ...] = ()
    member_owners: tuple[ManagedBackendOwner | None, ...] = ()


class RegistryRoutesMixin:
    @contextmanager
    def native_directory_query_route(
        self, workspace_id: str | None, *, request_id: str,
    ) -> Iterator[WorkspaceQueryRoute]:
        """原生目录沿显式同机路由读取。无显式路由时按稳定身份选可用服务。"""
        candidates = (self.resolve((self.gateway_id, workspace_id)),) if workspace_id is not None else sorted(
            self.targets(), key=lambda target: target.workspace_id,
        )
        with ExitStack() as references:
            for target in candidates:
                if target.connection_kind != "local" or target.gateway_id != self.gateway_id:
                    continue
                try:
                    route = references.enter_context(self.workspace_query_route(target, request_id=request_id))
                except (LookupError, ManagedBackendUnavailableError) as error:
                    if workspace_id is not None:
                        raise LookupError(str(error)) from error
                    continue
                yield route
                return
        raise LookupError("原生目录没有可用的同机文件服务")

    @contextmanager
    def workspace_query_route(
        self, target: WorkspaceTarget, *, request_id: str, gateway_connection_id: str | None = None,
    ) -> Iterator[WorkspaceQueryRoute]:
        """一次准入冻结有限查询的连接、地址和凭据，直到读取和取消收尾均已完成。"""
        if self.resolve(target.key) is not target:
            raise LookupError("工作区登记已更换")
        base_url = self.resolve_service_url(target.key, "workspace_api", gateway_connection_id=gateway_connection_id)
        lease = self.acquire_route_reference(target.key, streaming=False, gateway_connection_id=gateway_connection_id)
        try:
            if lease.remote is not None:
                base_url = lease.remote.base_url
                gateway_connection_id = lease.remote.connection_id
            headers = self.target_request_headers(target, gateway_connection_id=gateway_connection_id)
            headers.update({"X-Backyard-Gateway-Id": self.gateway_id, "X-Request-ID": request_id})
            yield WorkspaceQueryRoute(base_url.rstrip("/"), lease, headers)
        finally:
            self.release_route_reference(lease, streaming=False)

    def require_remote_gateway_reference(self, reference: RemoteGatewayReference) -> None:
        self.require_connection_access(reference.connection_id, expected_registration_id=reference.registration_id)
        if self._remote_gateway_runtimes.get(reference.connection_id) is not reference.runtime:
            raise LookupError("远端 Gateway 管理路由已换代，请重新发现原目标")

    @contextmanager
    def backend_management_routes(self, *, backend_id: str | None = None,
                                  workspace_ids: tuple[str, ...] = (), streaming: bool = False,
                                  allow_starting: bool = False) -> Iterator[tuple[BackendManagementRoute, ...]]:
        """从正式或启动合同取得管理入口，不借用活动工作区或按 URL 合并身份。"""
        registry = cast("GatewayWorkspaceRegistry", self)
        owners = registry.backend_owners()
        owned_members = {member_id for owner in owners for member_id in owner.contract.workspace_ids}
        starting_owners = {
            member_id: owner
            for owner in owners if allow_starting and owner.starting_contract is not None
            for member_id in owner.starting_contract.workspace_ids
        }
        candidates: list[tuple[
            ManagedBackendOwner | None, tuple[WorkspaceTarget, ...], str | None, str, str | None,
        ]] = []
        for owner in owners:
            contract = owner.starting_contract if allow_starting and owner.starting_contract is not None else owner.contract
            if allow_starting and owner.starting_contract is not None:
                owned_members.update(owner.starting_contract.workspace_ids)
            if any(starting_owners.get(member_id) not in (None, owner) for member_id in workspace_ids):
                continue
            if backend_id is not None and owner.backend_id != backend_id:
                continue
            if not set(workspace_ids).issubset(contract.workspace_ids):
                continue
            members = tuple(registry.resolve(member_id) for member_id in contract.workspace_ids)
            candidates.append((owner, members, owner.backend_id, contract.backend_url, contract.generation))
        for target in registry.targets():
            if (target.gateway_id != registry.gateway_id or target.connection_kind != "local"
                or target.managed
                or target.workspace_id in owned_members or backend_id is not None and target.backend_id != backend_id):
                continue
            if workspace_ids and not set(workspace_ids).issubset((target.workspace_id,)):
                continue
            candidates.append((None, (target,), target.backend_id, target.backend_url, None))
        if backend_id is not None and len(candidates) > 1:
            preferred = [candidate for candidate in candidates if any(member.system_default for member in candidate[1])]
            if len(preferred) != 1:
                raise ValueError("同一 Backend 安装域未明确唯一管理路由或来源上下文")
            candidates = preferred
        if backend_id is not None and not candidates:
            raise LookupError("原 Gateway 未登记请求的稳定 Backend 安装域或来源上下文；请先显式发现目标")
        with ExitStack() as references:
            routes = []
            for owner, members, confirmed_id, base_url, generation in candidates:
                selected_members = tuple(member for member in members
                                         if not workspace_ids or member.workspace_id in workspace_ids)
                if owner is not None:
                    if owner.lock.locked() and owner.editing_member is None and not (
                        allow_starting and owner.starting_contract is not None
                    ):
                        raise LookupError("Backend 完整组正在切换管理路由")
                    registry.assert_backend_route_healthy(owner)
                # 启动合同已绑定新进程，旧连接错误需等健康验证后才清除；不能阻断认证配置交接。
                starting = allow_starting and owner is not None and owner.starting_contract is not None
                if not base_url or (not starting and any(member.connection_error is not None for member in selected_members)):
                    raise LookupError("所选 Backend 管理路由不可用")
                leases = []
                for member in selected_members:
                    lease = registry.acquire_route_reference(member.key, streaming=streaming)
                    leases.append(lease)
                    references.callback(registry.release_route_reference, lease, streaming=streaming)
                member_owners = tuple(registry.backend_owner(member.key) for member in selected_members)
                routes.append(BackendManagementRoute(base_url, any(member.system_default for member in members),
                    tuple(leases), confirmed_id, owner, None if owner is not None else members[0], generation,
                    selected_members, member_owners))
            yield tuple(routes)

    def confirm_backend_management_identity(self, route: BackendManagementRoute, backend_id: object) -> None:
        """仅在已认证发现后填原 owner 的运行投影；身份冲突不能改绑。"""
        registry = cast("GatewayWorkspaceRegistry", self)
        confirmed_id = validate_backend_id(backend_id)
        if any(lease.invalidated.is_set() for lease in route.leases):
            raise LookupError("Backend 管理路由在身份确认前已失效")
        if route.owner is not None:
            if route.owner not in registry.backend_owners():
                raise LookupError("Backend 原 owner 在身份确认前已替换")
            if len(route.member_targets) != len(route.leases) or len(route.member_owners) != len(route.leases):
                raise RuntimeError("Backend 管理路由缺少冻结成员身份")
            for lease, target, owner in zip(route.leases, route.member_targets, route.member_owners, strict=True):
                key = (lease.gateway_id, lease.workspace_id)
                if registry.resolve(key) is not target or registry.backend_owner(key) is not owner:
                    raise LookupError("Backend 原目标或成员 owner 在身份确认前已替换")
            previous = route.owner.backend_id
            if previous is not None and previous != confirmed_id:
                raise ValueError("Backend 安装域身份与原 owner 不匹配")
            route.owner.backend_id = confirmed_id
        elif route.target is not None:
            if (registry.resolve(route.target.key) is not route.target
                    or not any((lease.gateway_id, lease.workspace_id) == route.target.key
                               for lease in route.leases)):
                raise LookupError("外部 Backend 登记在身份确认前已替换")
            previous = route.target.backend_id
            if previous is not None and previous != confirmed_id:
                raise ValueError("Backend 安装域身份与原登记不匹配")
            route.target.backend_id = confirmed_id

    def acquire_remote_gateway_reference(
        self, connection_id: str, *, streaming: bool = False, expected_registration_id: str | None = None,
    ) -> RemoteGatewayReference:
        """冻结管理请求的当前隧道，换代后仍持有原运行时直到请求结束。"""
        registry = cast("GatewayWorkspaceRegistry", self)
        connection = registry.remote_gateway_connection(connection_id)
        registry.require_connection_access(connection_id, expected_registration_id=expected_registration_id)
        runtime = registry._remote_gateway_runtimes.get(connection_id)
        if not connection.enabled or connection.connection_error is not None or runtime is None:
            raise RemoteGatewayUnavailable(f"远程 Gateway 连接不可用: {connection_id}")
        runtime.assert_healthy()
        reference = RemoteGatewayReference(connection_id, runtime, connection.registration_id)
        self._hold_remote_gateway_reference(reference, streaming=streaming)
        return reference

    def _hold_remote_gateway_reference(self, reference: RemoteGatewayReference, *, streaming: bool) -> None:
        requests, streams = self._remote_gateway_reference_counts.get(reference.key, (0, 0))
        self._remote_gateway_reference_counts[reference.key] = (requests + (not streaming), streams + streaming)

    def release_remote_gateway_reference(self, reference: RemoteGatewayReference, *, streaming: bool = False) -> None:
        """只归还原隧道代次，新旧观察可独立结清。"""
        requests, streams = self._remote_gateway_reference_counts.get(reference.key, (0, 0))
        count = streams if streaming else requests
        if count == 0:
            raise RuntimeError(f"Gateway 远程路由引用重复释放: {reference.connection_id}")
        remaining = (requests - (not streaming), streams - streaming)
        if any(remaining):
            self._remote_gateway_reference_counts[reference.key] = remaining
        else:
            self._remote_gateway_reference_counts.pop(reference.key)
            self._cleanup_remote_gateway_if_unused(reference.connection_id)

    @staticmethod
    def _route_signature(target: WorkspaceTarget) -> tuple[object, ...]:
        return (
            target.connection_kind,
            target.remote_backend_generation if target.connection_kind == "remote_gateway" else target.backend_url.rstrip("/"),
            target.key,
            target.remote_gateway_connection_ids,
        )
    def route_lease(self, workspace_id: WorkspaceSelector, *, connection_id: str | None = None) -> WorkspaceRouteLease:
        workspace_id = self.workspace_key(workspace_id)
        target = self.resolve(workspace_id)
        if connection_id is None and len(target.remote_gateway_connection_ids) == 1:
            connection_id = target.remote_gateway_connection_ids[0]
        key = (workspace_id, connection_id)
        invalidated = self._route_change_events.get(key)
        if invalidated is None:
            invalidated = asyncio.Event()
            self._route_change_events[key] = invalidated
        return WorkspaceRouteLease(
            gateway_id=workspace_id[0], workspace_id=workspace_id[1],
            revision=self._route_revisions.get(key, 0), invalidated=invalidated,
        )

    def acquire_route_reference(
        self,
        workspace_id: WorkspaceSelector,
        *,
        streaming: bool,
        gateway_connection_id: str | None = None,
        expected_registration_id: str | None = None,
    ) -> WorkspaceRouteLease:
        """为代理请求保留路由引用，直到响应体或长连接真正结束。"""

        workspace_id = self.workspace_key(workspace_id)
        target = self.resolve(workspace_id)
        owner = self.backend_owner(workspace_id) if target.managed and target.connection_kind == "local" else None
        if owner is not None and owner.sealed_member == target.workspace_id:
            raise LookupError(f"工作区正在卸载: {target.workspace_id}")
        if target.connection_kind == "remote_gateway":
            connection = self.remote_connection_for_target(target, connection_id=gateway_connection_id)
            self.require_connection_access(connection.connection_id, expected_registration_id=expected_registration_id)
            lease = self.route_lease(workspace_id, connection_id=connection.connection_id)
            runtime = self._remote_gateway_runtimes.get(connection.connection_id)
            # 离线目录镜像仍保留工作区引用，但没有隧道可引用。
            if connection.enabled and runtime is not None:
                reference = RemoteGatewayReference(connection.connection_id, runtime, connection.registration_id)
                self._hold_remote_gateway_reference(reference, streaming=streaming)
                lease = replace(lease, remote=reference)
        else:
            if expected_registration_id is not None:
                raise LookupError("本地工作区不接受远端 Gateway 登记")
            lease = self.route_lease(workspace_id)
        requests, streams, observations = self._route_reference_counts.get(workspace_id, (0, 0, 0))
        if streaming:
            streams += 1
        else:
            requests += 1
        self._route_reference_counts[workspace_id] = (requests, streams, observations)
        return lease
    def promote_route_reference(self, lease: WorkspaceRouteLease, *, observation: bool = False) -> None:
        """已打开上游的普通引用转成长流，保留原代次及连接引用。"""
        key = (lease.gateway_id, lease.workspace_id)
        requests, streams, observations = self._route_reference_counts.get(key, (0, 0, 0))
        if requests == 0:
            raise RuntimeError(f"Gateway 路由引用不存在: {key}")
        if lease.remote is not None:
            self._hold_remote_gateway_reference(lease.remote, streaming=True)
            self.release_remote_gateway_reference(lease.remote, streaming=False)
        self._route_reference_counts[key] = (
            (requests - 1, streams, observations + 1) if observation
            else (requests - 1, streams + 1, observations)
        )
    def release_route_reference(
        self,
        lease: WorkspaceRouteLease,
        *,
        streaming: bool,
        observation: bool = False,
    ) -> None:
        """释放代理请求引用；计数不写入 registry 持久化快照。"""

        workspace_id = (lease.gateway_id, lease.workspace_id)
        requests, streams, observations = self._route_reference_counts.get(workspace_id, (0, 0, 0))
        if observation:
            if observations == 0:
                raise RuntimeError(f"Gateway 观察引用重复释放: {workspace_id}")
            observations -= 1
        elif streaming:
            if streams == 0:
                raise RuntimeError(f"Gateway 流引用重复释放: {workspace_id}")
            streams -= 1
        else:
            if requests == 0:
                raise RuntimeError(f"Gateway 请求引用重复释放: {workspace_id}")
            requests -= 1
        if requests or streams or observations:
            self._route_reference_counts[workspace_id] = (requests, streams, observations)
        else:
            self._route_reference_counts.pop(workspace_id, None)
        if lease.remote is not None:
            self.release_remote_gateway_reference(lease.remote, streaming=streaming)
    def route_reference_counts(
        self, workspace_id: WorkspaceSelector, *, include_observations: bool = True,
    ) -> tuple[int, int]:
        """返回当前 Gateway 代理持有的普通请求数与长连接数。"""

        workspace_id = self.workspace_key(workspace_id)
        self.resolve(workspace_id)
        requests, streams, observations = self._route_reference_counts.get(workspace_id, (0, 0, 0))
        return requests, streams + (observations if include_observations else 0)
    def _has_route_references(self, workspace_id: WorkspaceSelector) -> bool:
        workspace_id = self.workspace_key(workspace_id)
        return workspace_id in self._route_reference_counts
    def _assert_route_references_drained(self, workspace_id: WorkspaceSelector) -> None:
        workspace_id = self.workspace_key(workspace_id)
        request_count, stream_count, observation_count = self._route_reference_counts.get(
            workspace_id,
            (0, 0, 0),
        )
        stream_count += observation_count
        if request_count or stream_count:
            raise RuntimeError(
                "Gateway 不能关闭仍有代理引用的工作区运行时，请先完成排空: "
                f"workspace_id={workspace_id}, requests={request_count}, "
                f"streams={stream_count}"
            )
    def invalidate_connection_routes(self, connection_id: str) -> None:
        for target in self._targets.values():
            if connection_id in target.remote_gateway_connection_ids:
                self.invalidate_route(target.key, connection_id=connection_id)

    def invalidate_route(self, workspace_id: WorkspaceSelector, *, connection_id: str | None = None) -> None:
        workspace = self.workspace_key(workspace_id)
        for key in tuple(self._route_change_events):
            if key[0] == workspace and (connection_id is None or key[1] in (None, connection_id)):
                self._route_revisions[key] = self._route_revisions.get(key, 0) + 1
                self._route_change_events.pop(key).set()

    def resolve_service_url(
        self,
        workspace_id: WorkspaceSelector,
        service: GatewayServiceName,
        *,
        gateway_connection_id: str | None = None,
    ) -> str:
        target = self.resolve(workspace_id)
        if target.connection_kind == "remote_gateway":
            connection_id = self.remote_connection_for_target(target, connection_id=gateway_connection_id).connection_id
            gateway_url = self.remote_gateway_url(connection_id)
            if service not in target.remote_service_names:
                raise LookupError(
                    f"远程工作区未提供服务: workspace_id={workspace_id}, service={service}"
                )
            if service == "workspace_api":
                return gateway_url
            raise LookupError(f"插件服务不再作为工作区辅助服务公开: service={service}")
        if (
            not target.managed
            and service == "workspace_api"
            and target.backend_url
        ):
            # 外部编排的本地后端没有 Gateway runtime，但仍然可以直接通过
            # 持久化的 backend_url 代理工作区 API。
            return target.backend_url
        runtime = self._runtimes.get(target.workspace_id)
        if runtime is None:
            raise LookupError(f"工作区运行时尚未连接: {workspace_id}")
        if target.managed:
            owner = runtime.backend_owner
            if owner is None or self.backend_owner(target.key) is not owner:
                raise RuntimeError("managed target 缺少唯一完整 Backend owner")
            if owner.sealed_member == target.workspace_id or (owner.lock.locked() and owner.editing_member is None):
                raise LookupError(f"Backend 完整组正在切换路由: workspace_id={workspace_id}")
            self.assert_backend_route_healthy(owner)
            if service == "workspace_api":
                return owner.contract.backend_url
        service_url = runtime.service_urls.get(service)
        if service_url is None:
            raise LookupError(
                f"工作区未提供服务: workspace_id={workspace_id}, service={service}"
            )
        return service_url
    def resolve_request_target(self, workspace_id: str | None, gateway_id: str | None = None) -> WorkspaceTarget:
        """请求中的裸 UUID 使用本机语义，目标头只补充明确的原生归属。"""
        target = self.resolve((gateway_id, workspace_id) if gateway_id is not None and workspace_id is not None else workspace_id)
        if gateway_id is not None and target.gateway_id != gateway_id:
            raise ValueError("目标 Gateway 与选定工作区归属冲突")
        return target

    def targets(self) -> tuple[WorkspaceTarget, ...]:
        return tuple(self._targets.values())
    def has_target(self, workspace_id: WorkspaceSelector) -> bool:
        workspace_id = self.workspace_key(workspace_id)
        return workspace_id in self._targets
    def mark_connection_error(self, workspace_id: WorkspaceSelector, error: str) -> None:
        backend_owner = self.backend_owner(workspace_id)
        if backend_owner is not None:
            self.mark_backend_error(backend_owner, error)
        else:
            self.mark_workspace_connection_error(workspace_id, error)

    def mark_workspace_connection_error(self, workspace_id: WorkspaceSelector, error: str) -> None:
        """工作区自己的错误不改变 Backend owner 的健康或 sibling 的路由。"""
        target = self.resolve(workspace_id)
        targets = {**self._targets, target.key: replace(target, connection_error=error)}
        self._save(
            owner=target.owner, remote_gateway_connection_ids=target.remote_gateway_connection_ids,
            targets=targets, publish=lambda: setattr(target, "connection_error", error),
        )
    def target_request_headers(self, target: WorkspaceTarget, *, gateway_connection_id: str | None = None) -> dict[str, str]:
        """统一查询的定位和凭据；发送方身份与 request_id 由原调用方提供。"""
        validate_workspace_id(target.workspace_id)
        if target.connection_kind == "local":
            if target.gateway_id != self.gateway_id:
                raise ValueError("本机工作区归属不属于当前 Gateway")
            return {
                "X-Local-Token": LOCAL_TOKEN,
                "X-Backyard-Workspace-Id": target.workspace_id,
            }
        connection = self.remote_connection_for_target(target, connection_id=gateway_connection_id)
        credential = FederationCredentialStore(
            storage_path=get_gateway_root() / "credentials" / "federation.json"
        ).get(connection.connection_id)
        return {
            "X-Backyard-Federation-Token": credential.token,
            "X-Backyard-Workspace-Id": target.workspace_id,
            TARGET_GATEWAY_ID_HEADER: target.gateway_id,
        }
