"""Node Debug 调试方案配置控制链路。

承载方案能力投影、profile 名称解析，以及方案列表/读取/创建/更新/激活/删除/
导入/复制这一条完整的产品入口链路，连同它独占的运行中阻断断言与动作记录收口。
由 NodeDebugService 继承（宿主必须提供 _runtimes、_session_state、
_configuration_registry、_owner_key、_resolve_owner、_admit_mutation、
_append_action、_assert_no_unsettled_claim、_get_typed_debug_runtime_config
与已准入入口 _get_state_admitted），不反向依赖顶层 service.py。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Literal

from app.schemas.internal_v2.node_debug import (
    NodeDebugCapabilitiesDTO,
    NodeDebugConfigurationCreateRequest,
    NodeDebugConfigurationDraftRequest,
    NodeDebugConfigurationDTO,
    NodeDebugConfigurationInput,
    NodeDebugConfigurationUpdateRequest,
    NodeDebugLaunchProfileDTO,
    NodeDebugStateDTO,
)
from app.services.infrastructure.node_debug.runtime_state import (
    ACTIVE_NODE_DEBUG_RUNTIME_STATUSES,
    LIVE_NODE_DEBUG_RUNTIME_STATUSES,
)
from app.services.infrastructure.node_debug.session.snapshot import (
    MAX_NODE_DEBUG_ACTIONS,
)
from app.services.infrastructure.node_debug.session.thread_owner import (
    NodeDebugOwner,
)


class NodeDebugConfigurationControlMixin:
    """调试方案配置控制链路的方法族（由 NodeDebugService 继承）。"""

    def workspace_relative_path(self, raw_path: str, field_name: str = "path") -> str:
        """工具参数与启动配置共享目标文件 owner，不自行读取工作区身份。"""
        return self._configuration_factory.workspace_relative_path(raw_path, field_name)

    def list_workspace_configurations(self) -> list[NodeDebugConfigurationDTO]:
        registry = self._configuration_registry
        registry.ensure_loaded(None, None)
        return registry.list(None, None)

    def get_workspace_configuration(self, configuration_id: str) -> NodeDebugConfigurationDTO:
        registry = self._configuration_registry
        registry.ensure_loaded(None, None)
        return registry.get(None, None, configuration_id).model_copy(deep=True)

    def create_workspace_configuration(self, draft: NodeDebugConfigurationDraftRequest) -> NodeDebugConfigurationDTO:
        self._require_configuration_writer()
        return self._configuration_registry.create(draft, session_id=None, thread_id=None)

    async def update_workspace_configuration(
        self, configuration_id: str, draft: NodeDebugConfigurationDraftRequest, expected_revision: int,
    ) -> NodeDebugConfigurationDTO:
        owner = (None, configuration_id)
        async with self._admit_run(owner), self._owner_lock(owner):
            return self._configuration_registry.update(
                configuration_id, draft, session_id=None, thread_id=None, expected_revision=expected_revision,
            )

    def copy_workspace_configuration(self, configuration_id: str, name: str) -> NodeDebugConfigurationDTO:
        self._require_configuration_writer()
        return self._configuration_registry.copy_configuration(
            source_configuration=self.get_workspace_configuration(configuration_id),
            target_session_id=None, target_thread_id=None, name=name,
        )

    async def delete_workspace_configuration(self, configuration_id: str, expected_revision: int) -> NodeDebugConfigurationDTO:
        owner = (None, configuration_id)
        async with self._admit_run(owner), self._owner_lock(owner):
            current = self.get_workspace_configuration(configuration_id)
            if current.revision != expected_revision:
                raise RuntimeError("调试方案已被修改；请重新加载后再删除")
            runtime = self._runtimes.get(owner)
            claim = self._claim_runtime.read_run_claim(owner)
            if ((runtime is not None and not runtime.target_exited)
                    or (claim is not None and claim.phase != "settled")):
                raise RuntimeError("调试运行尚未结清；请先停止再删除方案")
            return self._configuration_registry.remove(None, configuration_id, None)

    def _require_configuration_writer(self) -> None:
        if self._closing:
            raise RuntimeError("工作区调试服务正在关闭，不能修改方案")

    async def observe_configuration(
        self, session_id: str | None, thread_id: str | None, configuration_id: str,
    ) -> AsyncIterator[NodeDebugConfigurationDTO | None]:
        registry = self._configuration_registry
        async with aclosing(registry.changes(session_id, thread_id, configuration_id)) as changes:
            async for _ in changes:
                if session_id is not None:
                    self._resolve_owner(session_id, thread_id)
                registry.ensure_loaded(session_id, thread_id)
                try:
                    yield registry.get(session_id, thread_id, configuration_id)
                except FileNotFoundError:
                    yield None
                    return

    def get_capabilities(self) -> NodeDebugCapabilitiesDTO:
        """返回供客户端选择的启动配置，文件引用只发布目标 URI。"""
        debug_config = self._get_typed_debug_runtime_config()
        profiles: list[NodeDebugLaunchProfileDTO] = []
        for name, profile in debug_config.launch_profiles.items():
            profiles.append(
                NodeDebugLaunchProfileDTO(
                    name=name,
                    adapter=profile.adapter,
                    runtime=profile.runtime,
                    supported=(
                        profile.adapter == "node_inspector"
                        and profile.runtime == "node"
                    ),
                    program=(self._configuration_factory.resolve_workspace_path(
                        profile.program, script=True,
                    )[1] if profile.program.strip() else ""),
                    working_directory=(self._configuration_factory.resolve_workspace_path(
                        profile.working_directory,
                    )[1] if profile.working_directory.strip() else ""),
                    args=list(profile.args),
                )
            )
        return NodeDebugCapabilitiesDTO(
            enabled=debug_config.enabled,
            default_adapter=debug_config.default_adapter,
            supported_adapters=["node_inspector"],
            launch_profiles=profiles,
        )

    def resolve_launch_profile_name(self, launch_profile_name: str | None) -> str:
        """把方案/请求里的 profile 名称解析为实际生效的 profile 名称。

        Agent 工具面需要在启动前核对“显式 profile 与方案解析结果一致”，
        因此复用唯一的 typed 启动配置解析规则，避免在工具层
        复制默认 profile 名称形成第二套语义。本方法只读配置，不触碰运行时。
        """
        resolved_name, _ = self._get_typed_debug_runtime_config().resolve_profile(
            launch_profile_name
        )
        return resolved_name

    def list_configurations(
        self,
        session_id: str,
        thread_id: str | None = None,
    ) -> list[NodeDebugConfigurationDTO]:
        session_id, thread_id = self._resolve_owner(session_id, thread_id)
        self._session_state.ensure_loaded(session_id, thread_id)
        self._configuration_registry.refresh_new_files(session_id, thread_id)
        return self._configuration_registry.list(session_id, thread_id)

    def get_configuration(
        self,
        session_id: str,
        configuration_id: str,
        thread_id: str | None = None,
    ) -> NodeDebugConfigurationDTO:
        session_id, thread_id = self._resolve_owner(session_id, thread_id)
        self._session_state.ensure_loaded(session_id, thread_id)
        self._configuration_registry.refresh_new_files(session_id, thread_id)
        return self._configuration_registry.get(
            session_id, thread_id, configuration_id
        ).model_copy(deep=True)

    async def create_configuration(
        self,
        request: NodeDebugConfigurationCreateRequest,
        *,
        actor: Literal["human", "ai", "system"] = "human",
        tool_name: str | None = None,
        tool_call_id: str | None = None,
    ) -> NodeDebugStateDTO:
        async with self._admit_mutation(
            request.session_id, request.thread_id
        ) as admitted_owner, self._owner_lock(admitted_owner):
            session_id, thread_id = admitted_owner
            self._session_state.ensure_loaded(session_id, thread_id)
            if request.activate:
                self._assert_no_running_target(session_id, thread_id)
            configuration = self._configuration_registry.create(
                request, session_id=session_id, thread_id=thread_id, activate=request.activate,
            )
            if request.activate:
                self._drop_inactive_runtime((session_id, thread_id))
            self._record_session_action(
                session_id,
                "create_configuration",
                f"已创建调试方案 {configuration.name}",
                actor=actor,
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                thread_id=thread_id,
            )
            self._session_state.write_session_manifest(session_id, thread_id)
            return await self._get_state_admitted(session_id, thread_id)

    async def update_configuration(
        self,
        configuration_id: str,
        request: NodeDebugConfigurationUpdateRequest,
        *,
        expected_revision: int | None = None,
        actor: Literal["human", "ai", "system"] = "human",
        tool_name: str | None = None,
        tool_call_id: str | None = None,
    ) -> NodeDebugStateDTO:
        async with self._admit_mutation(
            request.session_id, request.thread_id
        ) as admitted_owner, self._owner_lock(admitted_owner):
            session_id, thread_id = admitted_owner
            self._session_state.ensure_loaded(session_id, thread_id)
            self._configuration_registry.get(session_id, thread_id, configuration_id)
            self._assert_configuration_not_running(
                session_id, thread_id, configuration_id
            )
            replacement = self._configuration_registry.update(
                configuration_id, request, session_id=session_id, thread_id=thread_id,
                expected_revision=expected_revision,
            )
            self._record_session_action(
                session_id,
                "update_configuration",
                f"已更新调试方案 {replacement.name}",
                actor=actor,
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                thread_id=thread_id,
            )
            self._session_state.write_session_manifest(session_id, thread_id)
            return await self._get_state_admitted(session_id, thread_id)

    async def activate_configuration(
        self,
        session_id: str,
        configuration_id: str,
        *,
        thread_id: str | None = None,
        actor: Literal["human", "ai", "system"] = "human",
        tool_name: str | None = None,
        tool_call_id: str | None = None,
    ) -> NodeDebugStateDTO:
        async with self._admit_mutation(session_id, thread_id) as admitted_owner, self._owner_lock(admitted_owner):
            session_id, thread_id = admitted_owner
            self._session_state.ensure_loaded(session_id, thread_id)
            configuration = self._configuration_registry.get(
                session_id, thread_id, configuration_id
            )
            self._assert_no_running_target(session_id, thread_id)
            self._configuration_registry.activate(
                session_id,
                configuration_id,
                thread_id=thread_id,
            )
            self._drop_inactive_runtime((session_id, thread_id))
            self._record_session_action(
                session_id,
                "activate_configuration",
                f"已激活调试方案 {configuration.name}",
                actor=actor,
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                thread_id=thread_id,
            )
            self._session_state.write_session_manifest(session_id, thread_id)
            return await self._get_state_admitted(session_id, thread_id)

    async def delete_configuration(
        self,
        session_id: str,
        configuration_id: str,
        *,
        thread_id: str | None = None,
        expected_revision: int | None = None,
        actor: Literal["human", "ai", "system"] = "human",
        tool_name: str | None = None,
        tool_call_id: str | None = None,
    ) -> NodeDebugStateDTO:
        async with self._admit_mutation(session_id, thread_id) as admitted_owner, self._owner_lock(admitted_owner):
            session_id, thread_id = admitted_owner
            self._session_state.ensure_loaded(session_id, thread_id)
            configuration = self._configuration_registry.get(
                session_id, thread_id, configuration_id
            )
            if expected_revision is not None and configuration.revision != expected_revision:
                raise RuntimeError("调试方案已被修改；请重新加载后再删除")
            self._assert_configuration_not_running(
                session_id, thread_id, configuration_id
            )
            was_active = (
                self._configuration_registry.active_id(session_id, thread_id)
                == configuration_id
            )
            self._configuration_registry.remove(
                session_id,
                configuration_id,
                thread_id,
            )
            if was_active:
                self._drop_inactive_runtime((session_id, thread_id))
            self._record_session_action(
                session_id,
                "delete_configuration",
                f"已删除调试方案 {configuration.name}",
                actor=actor,
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                thread_id=thread_id,
            )
            self._session_state.write_session_manifest(session_id, thread_id)
            return await self._get_state_admitted(session_id, thread_id)

    async def import_configuration(
        self,
        session_id: str,
        configuration: NodeDebugConfigurationInput | NodeDebugConfigurationDTO,
        *,
        thread_id: str | None = None,
        activate: bool = False,
        actor: Literal["human", "ai", "system"] = "human",
    ) -> NodeDebugStateDTO:
        async with self._admit_mutation(session_id, thread_id) as admitted_owner, self._owner_lock(admitted_owner):
            session_id, thread_id = admitted_owner
            self._session_state.ensure_loaded(session_id, thread_id)
            if activate:
                self._assert_no_running_target(session_id, thread_id)
            imported = self._configuration_registry.import_configuration(
                session_id,
                configuration,
                thread_id=thread_id,
                activate=activate,
            )
            if activate:
                self._drop_inactive_runtime((session_id, thread_id))
            self._record_session_action(
                session_id,
                "import_configuration",
                f"已导入调试方案 {imported.name}",
                actor=actor,
                thread_id=thread_id,
            )
            self._session_state.write_session_manifest(session_id, thread_id)
            return await self._get_state_admitted(session_id, thread_id)

    async def copy_configuration(
        self,
        *,
        source_session_id: str,
        target_session_id: str,
        configuration_id: str,
        source_thread_id: str,
        target_thread_id: str,
        name: str | None = None,
        activate: bool = False,
    ) -> NodeDebugConfigurationDTO:
        if source_session_id == target_session_id:
            async with self._admit_mutation(
                source_session_id, source_thread_id
            ) as source_owner:
                source = self.get_configuration(
                    source_owner[0], configuration_id, source_owner[1]
                )
                target_owner = (
                    source_owner
                    if target_thread_id == source_owner[1]
                    else self._resolve_copy_target_owner(
                        target_session_id, target_thread_id
                    )
                )
                if target_owner != source_owner:
                    await self._lifecycle.reconcile_persisted_claim(target_owner)
                async with self._owner_lock(target_owner):
                    return self._copy_configuration_snapshot_admitted(
                        source_owner, target_owner, source, name=name, activate=activate,
                    )

        async with self._admit_mutation(
            source_session_id, source_thread_id
        ) as source_owner:
            source = self.get_configuration(
                source_owner[0], configuration_id, source_owner[1]
            )
        async with self._admit_mutation(
            target_session_id, target_thread_id
        ) as target_owner, self._owner_lock(target_owner):
            return self._copy_configuration_snapshot_admitted(
                source_owner,
                target_owner,
                source,
                name=name,
                activate=activate,
            )

    def _copy_configuration_snapshot_admitted(
        self,
        source_owner: NodeDebugOwner,
        target_owner: NodeDebugOwner,
        source: NodeDebugConfigurationDTO,
        *,
        name: str | None,
        activate: bool,
    ) -> NodeDebugConfigurationDTO:
        source_session_id, _source_thread_id = source_owner
        target_session_id, target_thread_id = target_owner
        self._session_state.ensure_loaded(target_session_id, target_thread_id)
        if activate:
            self._assert_no_running_target(target_session_id, target_thread_id)
        copied = self._configuration_registry.copy_configuration(
            source_configuration=source,
            target_session_id=target_session_id,
            target_thread_id=target_thread_id,
            name=name,
            activate=activate,
        )
        if activate:
            self._drop_inactive_runtime((target_session_id, target_thread_id))
        self._record_session_action(
            target_session_id,
            "copy_configuration",
            f"已从会话 {source_session_id} 复制调试方案 {copied.name}",
            actor="human",
            thread_id=target_thread_id,
        )
        self._session_state.write_session_manifest(target_session_id, target_thread_id)
        return copied.model_copy(deep=True)

    def _resolve_copy_target_owner(
        self, session_id: str, thread_id: str
    ) -> NodeDebugOwner:
        try:
            return self._resolve_owner(session_id, thread_id)
        except KeyError as error:
            raise FileNotFoundError(
                "调试目标 thread 不存在: "
                f"session_id={session_id}, thread_id={thread_id}"
            ) from error

    def _record_session_action(
        self,
        session_id: str,
        action: str,
        message: str,
        *,
        thread_id: str,
        actor: Literal["human", "ai", "system"],
        tool_name: str | None = None,
        tool_call_id: str | None = None,
    ) -> None:
        owner = self._owner_key(session_id, thread_id)
        runtime = self._runtimes.get(owner)
        if runtime is not None:
            self._append_action(
                runtime,
                action,
                message,
                actor=actor,
                tool_name=tool_name,
                tool_call_id=tool_call_id,
            )
            self._session_state.set_pending_actions(
                owner,
                runtime.actions[-MAX_NODE_DEBUG_ACTIONS:],
            )
            return
        self._session_state.append_pending_action(
            session_id,
            thread_id,
            action,
            message,
            actor=actor,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
        )

    def _drop_inactive_runtime(self, owner: NodeDebugOwner) -> None:
        runtime = self._runtimes.get(owner)
        if (
            runtime is not None
            and runtime.status not in LIVE_NODE_DEBUG_RUNTIME_STATUSES
        ):
            self._runtimes.pop(owner, None)

    def _assert_no_running_target(self, session_id: str, thread_id: str) -> None:
        owner = self._owner_key(session_id, thread_id)
        runtime = self._runtimes.get(owner)
        if runtime is not None and runtime.status in ACTIVE_NODE_DEBUG_RUNTIME_STATUSES:
            raise RuntimeError("目标程序运行中，停止后才能切换调试方案")
        self._assert_no_unsettled_claim(owner, operation="切换调试方案")

    def _assert_configuration_not_running(
        self,
        session_id: str,
        thread_id: str,
        configuration_id: str,
    ) -> None:
        owner = self._owner_key(session_id, thread_id)
        runtime = self._runtimes.get(owner)
        if (
            runtime is not None
            and runtime.configuration_id == configuration_id
            and runtime.status in ACTIVE_NODE_DEBUG_RUNTIME_STATUSES
        ):
            raise RuntimeError("目标程序运行中，不能修改或删除当前调试方案")
        # 与 _assert_no_running_target 的阻面对齐（R3b 建议 3）：冷场景（backend
        # 重启后无在册 runtime）下，未结清的 durable claim（含 reconcile_required）
        # 同样必须阻断方案修改/删除。
        self._assert_no_unsettled_claim(owner, operation="修改或删除当前调试方案")
