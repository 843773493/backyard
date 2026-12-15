"""从图的受信注册目录正向生产 Provider ToolSet，不读取请求工具列表。"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool

from app.abstractions.tool_selection import ToolSelectionReader, ToolSelectionSnapshot
from app.agents.instruction_producers import build_toolset_policy_keys
from app.agents.model_tool_schema import export_model_tool_json_schema
from app.agents.policy import ToolMetadata, ToolPolicyResolver
from app.agents.tool_identity import (
    EXTENSION_TOOL_INVOKER_NAME,
    TOOL_DISCOVERY_NAME,
    ToolDefinitionLike,
    tool_definition_name,
)
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.hashing import canonical_json_bytes

_TEAM_COORDINATION_TOOLS = {"create_team", "create_team_member", "assign_team_task", "get_team_board"}


class RegisteredToolSetProducer:
    """schema 在图注册边界冻结；每次新 assembly 只原子读取 selection。"""

    def __init__(
        self,
        *,
        agent_id: str,
        selection_reader: ToolSelectionReader,
        policy_resolver: ToolPolicyResolver,
        tools: Sequence[ToolDefinitionLike],
        metadata: Mapping[str, ToolMetadata],
        task_policy_revision: str | None = None,
        team_tool_metadata: Sequence[ToolMetadata] = (),
    ) -> None:
        self._agent_id = agent_id
        self._selection_reader = selection_reader
        self._policy_resolver = policy_resolver
        self._task_policy_revision = task_policy_revision
        self._team_tool_metadata = tuple(team_tool_metadata)
        names = [tool_definition_name(tool) for tool in tools]
        if (
            not all(names)
            or len(set(names)) != len(names)
            or set(names) != set(metadata)
        ):
            raise ValueError("受信工具注册目录必须具备唯一工具名与完整 policy metadata")
        self._metadata = dict(metadata)
        self._default_model_visibility: dict[str, bool] = {}
        self._last_snapshot: tuple[tuple[str, bool, bool], ToolSetSnapshot] | None = None
        schemas = []
        for tool in tools:
            # 先准备共享公开模型，SDK 转换直接复用工具原 memo。
            parameters = export_model_tool_json_schema(tool) if isinstance(tool, BaseTool) else None
            schema = convert_to_openai_tool(tool)
            if parameters is not None and schema.get("type") == "function":
                schema["function"]["parameters"] = parameters
            schemas.append(schema)
        schemas_json = canonical_json_bytes(schemas)
        # 解析模板不对外暴露；ToolSetSnapshot 会把输入复制到独立的规范 JSON。
        self._registered_tool_schemas: tuple[dict[str, Any], ...] = tuple(
            json.loads(schemas_json)
        )
        # None 表示尚未冻结；空 tuple 表示图已确认没有结构化输出工具。
        self._structured_output_schemas: tuple[dict[str, Any], ...] | None = None

    def freeze_structured_output_tools(self, tools: Mapping[str, BaseTool]) -> None:
        """只冻结图已经注册的结构化输出工具，不从请求或绑定结果补造 schema。"""
        if self._structured_output_schemas is not None:
            raise RuntimeError("ToolSet producer 的图结构化输出注册表已冻结")
        if any(name != tool.name for name, tool in tools.items()):
            raise ValueError("source-mismatch: 图结构化输出工具名与注册表不一致")
        normal_names = {schema["function"]["name"] for schema in self._registered_tool_schemas}
        if normal_names.intersection(tools):
            raise ValueError("source-mismatch: 结构化输出工具与普通工具名称重复")
        structured_tools_json = canonical_json_bytes(
            [convert_to_openai_tool(tool) for tool in tools.values()]
        )
        self._structured_output_schemas = tuple(json.loads(structured_tools_json))

    def snapshot(
        self, include_structured_output: bool = False, *, tools_enabled: bool = True
    ) -> ToolSetSnapshot:
        if self._structured_output_schemas is None:
            raise RuntimeError("ToolSet producer 尚未绑定图结构化输出注册表")
        selection_snapshot = self._selection_reader.snapshot(self._agent_id)
        if (
            not isinstance(selection_snapshot, ToolSelectionSnapshot)
            or selection_snapshot.agent_id != self._agent_id
        ):
            raise TypeError("ToolSelectionReader 返回了不匹配的原子选择快照")
        selection_revision = selection_snapshot.revision
        snapshot_key = (
            selection_revision,
            include_structured_output,
            tools_enabled,
        )
        cached_snapshot = self._last_snapshot
        if cached_snapshot is not None and cached_snapshot[0] == snapshot_key:
            return cached_snapshot[1]
        if not tools_enabled:
            snapshot = ToolSetSnapshot(
                selection_revision=selection_revision,
                tools=(),
                policy_keys=(),
            )
            self._last_snapshot = (snapshot_key, snapshot)
            return snapshot
        execution_overrides = selection_snapshot.execution_overrides
        model_visibility_overrides = selection_snapshot.model_visibility_overrides
        visible_tool_schemas = []
        for schema in self._registered_tool_schemas:
            tool_name = schema["function"]["name"]
            # 固定扩展信封不依赖内部 target 的数量或开关。
            if tool_name in {EXTENSION_TOOL_INVOKER_NAME, TOOL_DISCOVERY_NAME}:
                visible_tool_schemas.append(schema)
                continue
            execution_override = execution_overrides.get(tool_name)
            model_visibility_override = model_visibility_overrides.get(tool_name)
            if execution_override is None and model_visibility_override is None:
                model_visible = self._default_model_visibility.get(tool_name)
                if model_visible is None:
                    model_visible = self._policy_resolver.resolve(
                        self._metadata[tool_name]
                    ).model_visible
                    self._default_model_visibility[tool_name] = model_visible
            else:
                model_visible = self._policy_resolver.resolve(
                    self._metadata[tool_name],
                    execution_override=execution_override,
                    model_visibility_override=model_visibility_override,
                ).model_visible
            if model_visible:
                visible_tool_schemas.append(schema)
        # 普通工具维持既有 sealed wire 的稳定名称顺序，再由框架追加结构化工具。
        visible_tool_schemas.sort(key=lambda schema: schema["function"]["name"])
        visible_tool_names = [schema["function"]["name"] for schema in visible_tool_schemas]
        team_workflow_available = {TOOL_DISCOVERY_NAME, EXTENSION_TOOL_INVOKER_NAME}.issubset(visible_tool_names)
        policy_keys = build_toolset_policy_keys(
            visible_tool_names,
            persistent_tasks=self._task_policy_revision is not None,
            team_tools_discoverable=team_workflow_available and _TEAM_COORDINATION_TOOLS <= {
                tool.tool_id for tool in self._team_tool_metadata
                if tool.tool_id in _TEAM_COORDINATION_TOOLS and self._policy_resolver.resolve(
                    tool,
                    execution_override=execution_overrides.get(tool.tool_id),
                    model_visibility_override=model_visibility_overrides.get(tool.tool_id),
                ).model_discoverable
            },
        )
        if include_structured_output:
            # 输出 schema 不属于可执行工具 policy，沿用图注册顺序与框架策略。
            visible_tool_schemas.extend(self._structured_output_schemas)
        snapshot = ToolSetSnapshot(
            selection_revision=selection_revision,
            tools=visible_tool_schemas,
            policy_keys=policy_keys,
            # 软件规则升级只在原 ToolSet epoch 边界生效，不作为 user-role 增量。
            policy_version=f"v1/persistent-tasks:{self._task_policy_revision}" if "persistent_tasks" in policy_keys else "v1",
        )
        self._last_snapshot = (snapshot_key, snapshot)
        return snapshot


__all__ = ["RegisteredToolSetProducer"]
