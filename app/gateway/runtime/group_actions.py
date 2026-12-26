"""唯一 Backend owner 的完整成员生命周期动作。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse
from uuid import uuid4

from app.core.failures import failure_detail
from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.registry import (
    GatewayWorkspaceRegistry,
    WorkspaceSelector,
    WorkspaceTarget,
)
from app.gateway.runtime.local_workspace import (
    rebuild_managed_backend_runtime,
    start_managed_backend_runtime,
    validate_managed_backend_bindings,
    verify_managed_backend_group,
)
from app.gateway.runtime.managed_backend import (
    ManagedBackendContract,
    ManagedBackendMember,
    ManagedBackendOwner,
)
from app.gateway.runtime.member_actions import ManagedWorkspaceMemberActions
from app.schemas.gateway.lifecycle import (
    GatewayRuntimeBlockerDTO,
    GatewayRuntimeGroupRequest,
    GatewayRuntimeRestartResultDTO,
    GatewayRuntimeStateResultDTO,
)


class ManagedBackendGroupActions(ManagedWorkspaceMemberActions):
    """由 controller 共享同一注册表、启动参数和配置 owner 调用。"""

    _installation_stopping: bool
    _registry: GatewayWorkspaceRegistry
    _project_root: Path
    _log_dir: Path

    def _validate_group_request(
        self, owner: ManagedBackendOwner, request: GatewayRuntimeGroupRequest | None,
    ) -> bool:
        contract = owner.contract
        if request is None or request.expected_backend_generation is None:
            return len(contract.members) == 1
        if request.expected_backend_generation != contract.generation:
            raise ValueError("managed Backend generation 已陈旧；重新获取完整组状态")
        if set(request.expected_workspace_ids or ()) != set(contract.workspace_ids):
            raise ValueError("expected_workspace_ids 必须精确匹配 Backend owner 完整成员")
        return True

    async def _managed_group_action(
        self, workspace_id: WorkspaceSelector, action: Literal["start", "stop", "restart-safe", "restart-force"],
        *, request_id: str, group_request: GatewayRuntimeGroupRequest | None,
        gateway_connection_id: str | None = None,
        remove_target: bool = False,
    ) -> GatewayRuntimeStateResultDTO | GatewayRuntimeRestartResultDTO:
        target = self._registry.resolve(workspace_id)
        if remove_target and target.connection_kind != "local":
            raise ValueError("成员受控删除只能操作当前 Gateway 的本地托管目标")
        if target.connection_kind == "remote_gateway":
            connection_id = self._registry.remote_connection_for_target(target, connection_id=gateway_connection_id).connection_id
            if action in {"start", "stop"}:
                return await self._delegated_runtime_state(
                    target, action, connection_id=connection_id, request_id=request_id, group_request=group_request,
                )
            return await self._delegated_restart(
                target, connection_id=connection_id, request_id=request_id,
                forced=action == "restart-force", group_request=group_request,
            )
        if gateway_connection_id is not None:
            raise ValueError("本机工作区运行时操作不能指定远端 Gateway 连接")
        if target.gateway_id != self._registry.gateway_id or target.connection_kind != "local" or not target.managed:
            raise ValueError("只有 Gateway 托管本地工作区可以操作 Backend")
        if group_request is not None and group_request.desired_workspace_ids is not None:
            raise ValueError("不再支持整组变更成员，请通过逐工作区启动或停止操作")
        workspace_id = target.workspace_id
        # 拓扑操作先串行，随后在唯一 owner 锁内重核合同；成员不能各拿 shard 锁。
        async with self._registry.backend_topology_lock:
            if self._installation_stopping:
                raise RuntimeError("本机正在关闭以应用组件更新")
            target = self._registry.resolve(workspace_id)
            if remove_target:
                self._registry.validate_target_removal(workspace_id, owner="manual_crud")
            owner = self._registry.backend_owner(workspace_id)
            if owner is None and group_request is not None:
                raise ValueError("工作区未挂载；重新获取工作区状态")
            if owner is None and remove_target:
                if self._registry.has_runtime(workspace_id):
                    raise RuntimeError("managed 成员运行时缺少唯一 Backend owner")
                if any(candidate.unsettled_mount == workspace_id for candidate in self._registry.backend_owners()):
                    raise ValueError("原工作区挂载结果尚未结算，请先重试原启动操作")
                await self._registry.provider_usage.require_settled(workspace_id, action == "restart-force")
                self._registry.remove(workspace_id, owner="manual_crud")
                return await self._group_result(workspace_id, "stopped", None, [workspace_id], restart=True, forced=action == "restart-force")
            if owner is None:
                if action != "start":
                    raise ValueError("工作区未挂载；请先启动工作区")
                shared = self._registry.shared_backend_owner()
                if shared is not None and shared.process is not None and shared.process.is_alive():
                    async with shared.lock:
                        if shared.sealed_member is not None or shared.unsettled_mount not in (None, workspace_id):
                            raise ValueError("原工作区挂载或卸载尚未结算，请先重试原操作")
                        return await self._mount_managed_member(target, shared, request_id=request_id)
                if shared is not None:
                    owner = shared
                else:
                    owner = ManagedBackendOwner(ManagedBackendContract(
                        gateway_id=target.gateway_id,
                        owner_id=f"backend_owner_{uuid4().hex}", generation=f"backend_generation_{uuid4().hex}",
                        members=(ManagedBackendMember(workspace_id),), backend_url=target.backend_url,
                    ))
                    self._registry.register_backend_owner(owner)
            async with owner.lock:
                if owner.contract.gateway_id != self._registry.gateway_id:
                    raise RuntimeError("managed Backend 完整组不属于当前 Gateway")
                if owner.process is not None and not owner.process.is_alive():
                    await run_sync_shielded(owner.close, for_start=action == "start")
                if owner.unsettled_mount is not None and owner.process is not None and owner.process.is_alive():
                    raise ValueError("原工作区挂载尚未结算，请先重试原启动操作")
                if owner.sealed_member is not None and not (
                    owner.sealed_member == workspace_id and (remove_target or action == "stop")
                ):
                    raise ValueError("原工作区卸载尚未结算，请先重试原操作")
                single_stop = action == "stop" and group_request is None
                if remove_target or single_stop:
                    if target.system_default or not target.removable:
                        raise PermissionError(f"默认或受保护工作区不能停止或移除: {target.name}")
                    if group_request is not None:
                        self._validate_group_request(owner, group_request)
                    if action == "restart-force" and (
                        group_request is None or group_request.expected_backend_generation is None
                    ):
                        raise ValueError("强制移除须明确确认当前 Backend generation 和成员")
                    if len(owner.contract.members) > 1 and owner.process is not None and owner.process.is_alive():
                        return await self._unmount_managed_member(
                            target, owner, request_id=request_id, remove=remove_target, force=action == "restart-force",
                        )
                new_member = action == "start" and workspace_id not in owner.contract.workspace_ids
                allowed = new_member or remove_target or single_stop or (
                    action == "start" and group_request is None and owner.process is None
                ) or self._validate_group_request(owner, group_request)
                affected = list(owner.contract.workspace_ids)
                restart = action.startswith("restart")
                forced = action == "restart-force"
                if not allowed:
                    blockers = [GatewayRuntimeBlockerDTO(
                        gateway_id=target.gateway_id,
                        workspace_id=workspace_id, kind="backend_group", resource_id=owner.contract.owner_id,
                        session_id="gateway-runtime", status="confirmation_required",
                        detail="共享 Backend 需要确认完整成员与 generation",
                    )]
                    return await self._group_result(workspace_id, "blocked", owner, affected, restart=restart, forced=forced, blockers=blockers)
                exiting_member = remove_target or (single_stop and owner.process is None)
                members = tuple(member for member in owner.contract.members
                                if not exiting_member or member.workspace_id != workspace_id)
                desired_ids = tuple(member.workspace_id for member in members)
                affected = [workspace_id] if exiting_member else list(owner.contract.workspace_ids)
                if action == "start":
                    if owner.process is not None and owner.process.is_alive() and owner.error is None:
                        raise ValueError("Backend 完整组已经启动")
                    old_contract = owner.contract
                    startup_members = old_contract.members
                    if group_request is None:
                        startup_members = tuple(
                            member for member in startup_members if member.workspace_id == workspace_id
                            or self._registry.resolve(member.workspace_id).desired_running
                        )
                    if new_member:
                        startup_members = (*startup_members, ManagedBackendMember(workspace_id))
                    start_contract = replace(old_contract, members=startup_members)
                    previous_runtimes = {
                        member_id: self._registry.managed_runtime(member_id)
                        for member_id in old_contract.workspace_ids if self._registry.has_runtime(member_id)
                    }
                    contract = None
                    self._registry.begin_workspace_startup(start_contract.workspace_ids)
                    try:
                        # start 的目录/身份校验也由唯一 owner 结算，不由创建入口补写状态。
                        await run_sync_shielded(owner.close)
                        startup = await start_managed_backend_runtime(
                            owner=owner, registry=self._registry, project_root=self._project_root, log_dir=self._log_dir,
                            mount_contract=start_contract,
                            reusable_runtimes=previous_runtimes, **self._startup_options(),
                        )
                        contract = startup.contract
                        self._registry.publish_backend_runtime(owner, contract, startup.runtimes)
                    except BaseException as start_error:
                        if contract is not None and owner.contract is contract:
                            # 发布已提交时只报告观察者错误，不能关闭已公布的完整组。
                            raise
                        try:
                            await run_sync_shielded(owner.close)
                        except BaseException as cleanup_error:  # noqa: BLE001 — 未关闭句柄留在唯一 owner 供重试。
                            start_error.add_note(f"启动发布失败清理错误: {cleanup_error}")
                        try:
                            self._registry.mark_backend_error(owner, failure_detail(
                                start_error, stage="backend_start", label=f"Backend 启动失败: owner={owner.contract.owner_id}",
                            ))
                        except BaseException as record_error:  # noqa: BLE001 — 状态记录失败不能替换启动或取消原异常。
                            start_error.add_note(f"记录Backend启动失败状态出错: {record_error}")
                        raise
                    finally:
                        self._registry.finish_workspace_startup(start_contract.workspace_ids)
                    return await self._group_result(workspace_id, "started", owner, list(contract.workspace_ids))
                for member in owner.contract.members if not exiting_member else ():
                    member_id = member.workspace_id
                    member_target = self._registry.resolve(member_id)
                    if (action == "stop" or member_id not in desired_ids) and (
                        member_target.system_default or not member_target.removable
                    ):
                        raise PermissionError(
                            f"请先将其他工作区设为默认: {member_target.name}"
                            if member_target.system_default else f"此工作区不可关闭或移出: {member_target.name}"
                        )
                if owner.process is None:
                    if not exiting_member:
                        raise ValueError("Backend 完整组尚未启动；使用完整组 start 恢复")
                    if remove_target:
                        await validate_managed_backend_bindings(
                            self._registry.resolve_backend_mounts(owner.contract), self._project_root,
                        )
                    blockers = [blocker for member_id in affected for blocker in self._route_reference_blockers(member_id)]
                    if blockers and not forced:
                        return await self._group_result(workspace_id, "blocked", owner, affected, restart=remove_target, blockers=blockers)
                    old_contract = owner.contract
                    changed = set(desired_ids) != set(old_contract.workspace_ids)
                    candidate_contract = replace(
                        old_contract, members=tuple(members) if changed else old_contract.members,
                        generation=f"backend_generation_{uuid4().hex}" if changed else old_contract.generation,
                    ) if desired_ids else None
                    try:
                        if forced:
                            await self._invalidate_and_drain_group_routes(affected)
                        await run_sync_shielded(owner.close)
                        if remove_target:
                            await self._registry.provider_usage.require_settled(workspace_id, forced)
                        self._registry.publish_backend_runtime(
                            owner, candidate_contract, None if desired_ids else {},
                            removed_target_id=workspace_id if remove_target else None,
                            changed_member_id=workspace_id if candidate_contract is not None else None,
                        )
                    except BaseException as exit_error:
                        if owner in self._registry.backend_owners() and owner.contract is not candidate_contract:
                            try:
                                self._registry.mark_workspace_connection_error(workspace_id, failure_detail(
                                    exit_error, stage="backend_stopped_exit", label=f"Backend 停机成员退出失败: workspace={workspace_id}",
                                ))
                            except BaseException as record_error:  # noqa: BLE001 — 记录失败不能掩盖退出/CAS 的原异常。
                                exit_error.add_note(f"记录停机成员退出失败状态出错: {record_error}")
                        raise
                    return await self._group_result(
                        workspace_id, "stopped", owner, affected, restart=remove_target, forced=forced, blockers=blockers if forced else None,
                    )
                if restart and desired_ids:
                    # 换代前请 Workspace 检查新挂载，纯停止沿原进程与成员合同排空。
                    desired_contract = replace(owner.contract, members=members)
                    await validate_managed_backend_bindings(
                        self._registry.resolve_backend_mounts(desired_contract), self._project_root,
                        check_mount_access=True,
                    )
                prepared_config = await self._prepare_config_restart(
                    target, request_id=request_id,
                ) if restart and workspace_id in desired_ids and not remove_target else None
                targets = [self._registry.resolve(member_id) for member_id in owner.contract.workspace_ids]
                drained: list[WorkspaceTarget] = []
                candidate_contract = None
                startup_contract = None
                starting_members = desired_ids if action != "stop" else ()
                self._registry.begin_workspace_startup(starting_members)
                try:
                    for member_target in targets:
                        await self._runtime_action(member_target, "/api/v1/runtime/drain", request_id=request_id)
                        drained.append(member_target)
                    deadline = asyncio.get_running_loop().time() + self._drain_timeout_seconds
                    while True:
                        blockers = []
                        for member_target in targets:
                            status = await self._runtime_status(member_target, request_id=request_id)
                            blockers.extend(self._parse_blockers(status.get("blockers"), member_target))
                        for member_id in affected:
                            blockers.extend(self._route_reference_blockers(member_id))
                        if not blockers or forced:
                            break
                        if asyncio.get_running_loop().time() >= deadline:
                            await self._cancel_group_drain(drained, request_id=request_id)
                            return await self._group_result(workspace_id, "blocked", owner, affected, restart=restart, forced=forced, blockers=blockers)
                        await asyncio.sleep(self._drain_poll_interval_seconds)
                    if prepared_config is not None:
                        startup_contract = await self._start_config_restart(target, prepared_config, request_id=request_id)
                    if forced:
                        # 所有 mount 的 interrupted durable 提交成功之后，才能关闭唯一 Backend。
                        for member_target in targets:
                            await self._runtime_action(member_target, "/api/v1/runtime/drain/force", request_id=request_id)
                        await self._invalidate_and_drain_group_routes(affected)
                    if action == "stop":
                        await self._registry.stop_backend_owner(owner)
                        return await self._group_result(workspace_id, "stopped", owner, affected)
                    old_contract = owner.contract
                    old_runtimes = {member_id: self._registry.managed_runtime(member_id) for member_id in old_contract.workspace_ids}
                    try:
                        if not desired_ids:
                            await run_sync_shielded(owner.close)
                            if remove_target:
                                await self._registry.provider_usage.require_settled(workspace_id, forced)
                            self._registry.publish_backend_runtime(
                                owner, None, {}, removed_target_id=workspace_id if remove_target else None,
                            )
                            return await self._group_result(workspace_id, "stopped", owner, affected, restart=True, forced=forced, blockers=blockers if forced else None)
                        startup = await rebuild_managed_backend_runtime(
                            owner=owner, registry=self._registry, desired_members=tuple(members), runtimes=old_runtimes,
                            project_root=self._project_root, log_dir=self._log_dir,
                            startup_contracts={workspace_id: startup_contract} if startup_contract is not None else None,
                            **self._startup_options(),
                        )
                        candidate_contract = startup.contract
                        if startup_contract is not None:
                            candidate_target = replace(target, backend_url=candidate_contract.backend_url)
                            await self._resolve_pending_restart(
                                candidate_target, candidate_ref=startup_contract.candidate_ref,
                                health_proof=startup.config_proofs[workspace_id], request_id=request_id,
                            )
                        if remove_target:
                            await self._registry.provider_usage.require_settled(workspace_id, forced)
                        self._registry.publish_backend_runtime(
                            owner, candidate_contract, startup.runtimes,
                            removed_target_id=workspace_id if remove_target else None,
                        )
                    except BaseException as publish_error:
                        if owner not in self._registry.backend_owners() or candidate_contract is not None and owner.contract is candidate_contract:
                            # 已提交后的观察者错误仍明确抛出，权威合同不能倒退。
                            raise
                        # 候选未公布时恢复原完整拓扑；配置提交结果由配置 owner 保持权威。
                        try:
                            await run_sync_shielded(owner.close)
                            restored = await start_managed_backend_runtime(
                                owner=owner, registry=self._registry, mount_contract=old_contract, reusable_runtimes=old_runtimes,
                                preferred_backend_port=urlparse(old_contract.backend_url).port,
                                preserve_generation=True, project_root=self._project_root,
                                log_dir=self._log_dir, **self._startup_options(),
                            )
                            self._registry.publish_backend_runtime(owner, restored.contract, restored.runtimes)
                        except BaseException as recovery_error:  # noqa: BLE001 — 原候选失败仍为主异常。
                            self._registry.mark_backend_error(owner, failure_detail(
                                recovery_error, stage="backend_recovery", label=f"Backend 完整组恢复失败: owner={owner.contract.owner_id}",
                            ))
                            publish_error.add_note(str(recovery_error))
                        raise
                    self._registry.finish_workspace_startup(starting_members)
                    starting_members = ()
                    return await self._group_result(
                        workspace_id, "restarted", owner, affected, restart=True, forced=forced,
                        blockers=blockers if forced else None,
                        committed_config_candidate_id=(
                            startup.config_proofs[workspace_id].candidate_id if startup_contract is not None else None
                        ),
                    )
                except BaseException as error:
                    if owner not in self._registry.backend_owners() or candidate_contract is not None and owner.contract is candidate_contract:
                        raise
                    recovered = owner.process is not None and owner.process.is_alive() and owner.error is None
                    if recovered:
                        try:
                            await verify_managed_backend_group(owner.contract, mounts=self._registry.resolve_backend_mounts(owner.contract))
                            await self._cancel_group_drain(drained, request_id=request_id)
                        except Exception as recovery_error:  # noqa: BLE001 — 全组恢复证据失败必须 fail-closed。
                            recovered = False
                            error.add_note(f"完整组恢复验证失败: {recovery_error}")
                    if not recovered:
                        self._registry.mark_backend_error(owner, failure_detail(
                            error, stage="backend_group_action", label=f"Backend 动作失败: owner={owner.contract.owner_id}, action={action}",
                        ))
                    if startup_contract is not None:
                        try:
                            await self._record_pending_restart_failure(
                                target, candidate_ref=startup_contract.candidate_ref, error=error,
                                old_runtime_recovered=recovered, request_id=request_id,
                            )
                        except Exception as record_error:  # noqa: BLE001 — 失败记录不能覆盖主异常。
                            error.add_note(f"配置失败记录失败: {record_error}")
                    raise
                finally:
                    self._registry.finish_workspace_startup(starting_members)

    def _startup_options(self) -> dict[str, object]:
        return {
            "health_request_timeout_seconds": self._health_request_timeout_seconds,
            "health_poll_interval_seconds": self._health_poll_interval_seconds,
            "connection_drain_timeout_seconds": self._connection_drain_timeout_seconds,
        }

    async def _invalidate_and_drain_group_routes(self, affected: list[str]) -> None:
        for member_id in affected:
            self._registry.invalidate_route(member_id)
        deadline = asyncio.get_running_loop().time() + self._connection_drain_timeout_seconds
        while blockers := [blocker for member_id in affected for blocker in self._route_reference_blockers(member_id)]:
            if asyncio.get_running_loop().time() >= deadline:
                raise RuntimeError("强制重启旧路由引用未释放: " + "; ".join(
                    f"{blocker.workspace_id}: {blocker.detail}" for blocker in blockers
                ))
            await asyncio.sleep(self._drain_poll_interval_seconds)

    async def _cancel_group_drain(self, targets: list[WorkspaceTarget], *, request_id: str) -> None:
        errors = []
        for target in targets:
            try:
                status = await self._runtime_status(target, request_id=request_id)
                if status.get("lifecycle_state") == "draining":
                    await self._runtime_action(target, "/api/v1/runtime/drain/cancel", request_id=request_id)
                elif status.get("lifecycle_state") != "ready" or status.get("accepting_jobs") is not True:
                    raise RuntimeError(f"成员未恢复 Job 准入: {status}")
            except Exception as error:  # noqa: BLE001 — 所有成员都尝试取消 drain，失败聚合暴露。
                errors.append(f"{target.workspace_id}: {error}")
        if errors:
            raise RuntimeError("完整组撤销 drain 失败: " + "; ".join(errors))

    async def _group_result(
        self, workspace_id: str, status: str, owner: ManagedBackendOwner | None, affected: list[str],
        *, restart: bool = False, forced: bool = False,
        blockers: list[GatewayRuntimeBlockerDTO] | None = None,
        committed_config_candidate_id: str | None = None,
    ) -> GatewayRuntimeStateResultDTO | GatewayRuntimeRestartResultDTO:
        data = {
            "gateway_id": self._registry.gateway_id,
            "workspace_id": workspace_id, "status": status, "backend_generation": owner.contract.generation if owner is not None else None,
            "affected_workspace_ids": affected, "blockers": blockers or [],
            "workspaces": await self._registry.workspace_directory(check_health=False),
        }
        if restart:
            return GatewayRuntimeRestartResultDTO.model_validate({
                **data, "forced": forced, "committed_config_candidate_id": committed_config_candidate_id,
            })
        return GatewayRuntimeStateResultDTO.model_validate(data)
