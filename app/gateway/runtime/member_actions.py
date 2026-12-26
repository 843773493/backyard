"""同一 Backend 进程内的工作区成员变更；不拥有共享进程。"""

from __future__ import annotations

import asyncio
from dataclasses import replace

import httpx
from backyard_plugin_sdk.lifecycle import run_cleanup_shielded

from app.core.failures import failure_detail, mark_public_failure
from app.core.gateway_credentials import get_gateway_local_token
from app.core.mounted_workspaces import mounted_workspace_manifest_digest
from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.registry import WorkspaceTarget
from app.gateway.runtime.managed_backend import (
    ManagedBackendContract,
    ManagedBackendMember,
    ManagedBackendOwner,
)
from app.gateway.runtime.workspace import WorkspaceRuntime
from app.schemas.internal_v2.common import APIResponse
from app.schemas.runtime_control import (
    RuntimeShutdownRequest,
    RuntimeWorkspaceMembership,
    RuntimeWorkspaceMountRequest,
)


class ManagedWorkspaceMemberActions:
    async def _request_membership(
        self, owner: ManagedBackendOwner, candidate: ManagedBackendContract, workspace_id: str,
        *, adding: bool, request_id: str,
    ) -> None:
        owner.assert_healthy()
        assert owner.process is not None
        payload = RuntimeShutdownRequest(process_id=owner.process.pid, backend_generation=candidate.generation)
        if adding:
            payload = RuntimeWorkspaceMountRequest(
                **payload.model_dump(), workspace_root=str(self._registry.local_workspace_root(workspace_id)),
                plugin_creation=self._registry.resolve(workspace_id).plugin_creation,
            )
        async with httpx.AsyncClient(timeout=120, trust_env=False) as client:
            # 请求超时不代表操作未执行；重复相同目标操作会等待原工作区 owner 结算。
            for attempt in range(2):
                try:
                    response = await client.request(
                        "PUT" if adding else "DELETE",
                        f"{candidate.backend_url}/api/internal/runtime/mounts/{workspace_id}",
                        json=payload.model_dump(), headers={
                            **self._backend_headers(request_id, workspace_id),
                            "X-Local-Token": get_gateway_local_token(),
                        },
                    )
                    break
                except httpx.TransportError:
                    if attempt:
                        raise
            response.raise_for_status()
        receipt = APIResponse[RuntimeWorkspaceMembership].model_validate_json(response.content)
        if response.headers.get("X-Request-ID") != request_id or receipt.request_id != request_id:
            raise RuntimeError("在线工作区挂载回执 request_id 不一致")
        settled = receipt.data
        mounts = self._registry.resolve_backend_mounts(candidate)
        if (
            receipt.code != 0 or settled is None
            or settled.process_id != payload.process_id or settled.backend_generation != payload.backend_generation
            or set(settled.workspace_ids) != set(candidate.workspace_ids)
            or settled.mount_manifest_digest != mounted_workspace_manifest_digest(mounts)
        ):
            raise RuntimeError("在线工作区挂载回执与原 Backend 和目标集合不匹配")

    async def _mount_managed_member(self, target: WorkspaceTarget, owner: ManagedBackendOwner, *, request_id: str):
        workspace_id = target.workspace_id
        async def mount() -> None:
            contract = replace(owner.contract, members=(*owner.contract.members, ManagedBackendMember(workspace_id)))
            owner.editing_member = owner.unsettled_mount = workspace_id
            owner.starting_contract = contract
            try:
                await self._request_membership(owner, contract, workspace_id, adding=True, request_id=request_id)
                runtime = WorkspaceRuntime(service_urls={}, workspace_id=workspace_id)
                self._registry.publish_backend_runtime(owner, contract, {workspace_id: runtime}, changed_member_id=workspace_id)
            except httpx.HTTPStatusError as error:
                if error.response.status_code == 409:
                    owner.unsettled_mount = None
                    detail = error.response.json().get("detail")
                    if isinstance(detail, str) and detail:
                        mark_public_failure(error, detail)
                raise
            finally:
                owner.starting_contract = None
                owner.editing_member = None
                if owner.contract is contract:
                    owner.unsettled_mount = None
        self._registry.begin_workspace_startup((workspace_id,))
        try:
            await run_cleanup_shielded(mount)
        except (OSError, ValueError, RuntimeError, httpx.HTTPError) as error:
            if self._registry.backend_owner(workspace_id) is None:
                detail = failure_detail(error, stage="workspace_mount", label="工作区挂载失败")
                try:
                    self._registry.mark_connection_error(workspace_id, detail)
                except Exception as record_error:  # noqa: BLE001 — 状态写入失败不能掩盖原挂载错误。
                    error.add_note(f"记录工作区挂载失败状态出错: {record_error}")
            raise
        finally:
            self._registry.finish_workspace_startup((workspace_id,))
        return await self._group_result(workspace_id, "started", owner, [workspace_id])

    async def _unmount_managed_member(
        self, target: WorkspaceTarget, owner: ManagedBackendOwner, *, request_id: str, remove: bool, force: bool,
    ):
        workspace_id = target.workspace_id
        result = None

        async def unmount() -> None:
            nonlocal result
            owner.editing_member = workspace_id
            try:
                result = await self._drain_managed_member(target, owner, request_id=request_id, remove=remove, force=force)
            finally:
                owner.editing_member = None

        await run_cleanup_shielded(unmount)
        assert result is not None
        return result

    async def _drain_managed_member(
        self, target: WorkspaceTarget, owner: ManagedBackendOwner, *, request_id: str, remove: bool, force: bool,
    ):
        workspace_id = target.workspace_id
        blockers = []
        if owner.sealed_member != workspace_id:
            try:
                await self._runtime_action(target, "/api/v1/runtime/drain", request_id=request_id)
                deadline = asyncio.get_running_loop().time() + self._drain_timeout_seconds
                while True:
                    status = await self._runtime_status(target, request_id=request_id)
                    blockers = self._parse_blockers(status.get("blockers"), target) + self._route_reference_blockers(workspace_id)
                    if force or not blockers:
                        break
                    if asyncio.get_running_loop().time() >= deadline:
                        await self._cancel_group_drain([target], request_id=request_id)
                        return await self._group_result(workspace_id, "blocked", owner, [workspace_id],
                                                        restart=remove, forced=force, blockers=blockers)
                    await asyncio.sleep(self._drain_poll_interval_seconds)
                if force:
                    await self._runtime_action(target, "/api/v1/runtime/drain/force", request_id=request_id)
                owner.sealed_member = workspace_id
                if force:
                    await self._invalidate_and_drain_group_routes([workspace_id])
            except BaseException as error:
                owner.sealed_member = None
                try:
                    await self._cancel_group_drain([target], request_id=request_id)
                except Exception as rollback_error:  # noqa: BLE001 — 显式保留原排空失败与撤销失败。
                    error.add_note(f"撤销目标工作区排空失败: {rollback_error}")
                raise
        contract = replace(owner.contract, members=tuple(
            member for member in owner.contract.members if member.workspace_id != workspace_id
        ))
        try:
            await self._request_membership(owner, contract, workspace_id, adding=False, request_id=request_id)
            await run_sync_shielded(self._registry.managed_runtime(workspace_id).close)
            # Backend 已确认卸载。未结清时公布停机并保留登记，允许原工作区重挂补交。
            removed_target_id = None
            try:
                if remove:
                    await self._registry.provider_usage.require_settled(workspace_id, force)
                    removed_target_id = workspace_id
            finally:
                self._registry.publish_backend_runtime(
                    owner, contract, {}, changed_member_id=workspace_id, removed_target_id=removed_target_id,
                )
        except httpx.HTTPStatusError as error:
            if error.response.status_code == 409 and not force:
                await self._cancel_group_drain([target], request_id=request_id)
                owner.sealed_member = None
            raise
        finally:
            if owner.contract is contract:
                owner.sealed_member = None
        return await self._group_result(workspace_id, "stopped", owner, [workspace_id],
                                        restart=remove, forced=force, blockers=blockers if force else None)
