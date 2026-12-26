"""工作区调试配置、观察与启动能力。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import aclosing
from pathlib import Path
from typing import TypeVar

from app.core.execution_identity import get_current_gateway_id
from app.core.resource_uri import resource_display_uri
from app.schemas.internal_v2.node_debug import (
    NodeDebugCapabilitiesDTO,
    NodeDebugConfigurationDraftRequest,
    NodeDebugConfigurationDTO,
    NodeDebugConfigurationInput,
    NodeDebugConfigurationsSnapshotDTO,
    NodeDebugLaunchProfileDTO,
)

_Draft = TypeVar("_Draft", NodeDebugConfigurationDraftRequest, NodeDebugConfigurationInput, NodeDebugConfigurationDTO)


class NodeDebugConfigurationControlMixin:
    """调试方案配置控制链路的方法族（由 NodeDebugService 继承）。"""

    def workspace_relative_path(self, raw_path: str, field_name: str = "path") -> str:
        """工具参数与启动配置共享目标文件 owner，不自行读取工作区身份。"""
        return self._configuration_factory.workspace_relative_path(raw_path, field_name)

    def workspace_file_uri(self, path: str) -> str:
        """发布已由调试 owner 验证的相对路径，回执构造不重新访问文件。"""
        return resource_display_uri(
            scope="workspace", scope_id=self._file_paths.workspace_id, kind="files",
            tail_segments=("root", *Path(path).parts),
            gateway_authority=get_current_gateway_id(),
        )

    def list_workspace_configurations(
        self, query: str = "", *, limit: int | None = None,
    ) -> list[NodeDebugConfigurationDTO]:
        return self._configuration_registry.list(query, limit=limit)

    def get_workspace_configuration(self, configuration_id: str) -> NodeDebugConfigurationDTO:
        return self._configuration_registry.get(configuration_id)

    def _resolve_draft(self, draft: _Draft) -> _Draft:
        if not draft.script_path and not draft.launch_profile_name:
            return draft
        _, profile = self._get_typed_debug_runtime_config().resolve_profile(
            draft.launch_profile_name, draft.script_path,
        )
        if draft.script_path:
            return draft
        if not profile.program:
            raise ValueError(f"调试模板 {draft.launch_profile_name} 缺少 program，请指定目标文件")
        return draft.model_copy(update={"script_path": profile.program})

    def create_workspace_configuration(self, draft: NodeDebugConfigurationDraftRequest) -> NodeDebugConfigurationDTO:
        self._require_configuration_writer()
        return self._configuration_registry.create(self._resolve_draft(draft))

    async def update_workspace_configuration(
        self, configuration_id: str, draft: NodeDebugConfigurationDraftRequest, expected_revision: int,
    ) -> NodeDebugConfigurationDTO:
        owner = (None, configuration_id)
        async with self._admit_run(owner), self._owner_lock(owner):
            saved = self._configuration_registry.update(
                configuration_id, self._resolve_draft(draft), expected_revision=expected_revision,
            )
            if saved.revision != expected_revision:
                self._notify_configuration_summary(configuration_id)
            return saved

    def copy_workspace_configuration(self, configuration_id: str, name: str) -> NodeDebugConfigurationDTO:
        return self.import_workspace_configuration(self.get_workspace_configuration(configuration_id), name=name)

    def import_workspace_configuration(
        self, configuration: NodeDebugConfigurationInput | NodeDebugConfigurationDTO, *, name: str | None = None,
    ) -> NodeDebugConfigurationDTO:
        self._require_configuration_writer()
        return self._configuration_registry.import_configuration(self._resolve_draft(configuration), name=name or configuration.name)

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
            removed = self._configuration_registry.remove(configuration_id)
            self._notify_configuration_summary(configuration_id)
            return removed

    def _notify_configuration_summary(self, configuration_id: str) -> None:
        for caller, (owner, _) in self._agent_run_selections.items():
            if owner == (None, configuration_id):
                self._session_state.notify(*caller)

    def _require_configuration_writer(self) -> None:
        if self._closing:
            raise RuntimeError("工作区调试服务正在关闭，不能修改方案")

    async def observe_configuration(
        self, configuration_id: str,
    ) -> AsyncIterator[NodeDebugConfigurationDTO | None]:
        registry = self._configuration_registry
        async with aclosing(registry.changes(configuration_id)) as changes:
            async for _ in changes:
                try:
                    yield registry.get(configuration_id)
                except FileNotFoundError:
                    yield None
                    return

    async def observe_workspace_configurations(
        self, gateway_id: str, query: str,
    ) -> AsyncIterator[NodeDebugConfigurationsSnapshotDTO]:
        previous = None
        async with aclosing(self._configuration_registry.changes()) as changes:
            async for _ in changes:
                snapshot = NodeDebugConfigurationsSnapshotDTO(
                    configurations=self.list_workspace_configurations(query),
                    runs=self.list_attachable_runs(gateway_id, limit=None),
                )
                if snapshot != previous:
                    previous = snapshot
                    yield snapshot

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
                    supported=debug_config.supports(profile),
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
            supported_adapters=[adapter for adapter in ("node_inspector", "debugpy")
                                if any(p.supported and p.adapter == adapter for p in profiles)],
            launch_profiles=profiles,
        )

    def resolve_launch_profile_name(self, launch_profile_name: str | None, path: str | None = None) -> str:
        """把方案/请求里的 profile 名称解析为实际生效的 profile 名称。

        Agent 工具面需要在启动前核对“显式 profile 与方案解析结果一致”，
        因此复用唯一的 typed 启动配置解析规则，避免在工具层
        复制默认 profile 名称形成第二套语义。本方法只读配置，不触碰运行时。
        """
        resolved_name, _ = self._get_typed_debug_runtime_config().resolve_profile(
            launch_profile_name, path
        )
        return resolved_name
