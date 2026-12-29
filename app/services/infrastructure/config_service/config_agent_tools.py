"""解析 Agent 工具策略与 MCP 配置。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from typing import TYPE_CHECKING, Any

from backyard_plugin_sdk.tool_ui import ToolUi

from app.agents.custom_tools import load_custom_tool_factory
from app.agents.policy import (
    ResolvedToolPolicy,
    ToolPolicyResolver,
    build_agent_tool_universe,
    parse_custom_tool_specs,
    resolve_tool_policy,
    resolve_tool_selectors,
)
from app.agents.policy.custom_tool_spec import configured_custom_tool_names
from app.agents.policy.tool_capability import metadata_for_custom_tool
from app.schemas.gateway.service_plugin import PluginBinding, PluginBindingUi
from app.schemas.internal_v2.config import McpCleanupDTO
from configs.inheritance.values import thaw
from configs.runtime import merge_json_objects


class ConfigAgentToolsMixin:
    if TYPE_CHECKING:
        _plugin_service_ui: tuple[PluginBindingUi, ...]
        _mcp_cleanup_provider: Callable[[], tuple[McpCleanupDTO, ...]] | None
        _mcp_configuration_guard: Callable[[object, object], AbstractContextManager[None]]

    def set_plugin_service_ui(self, declarations: list[PluginBindingUi]) -> None:
        """原绑定交接的临时展示值，不参与配置与执行版本。"""
        self._plugin_service_ui = tuple(declarations)

    def get_plugin_tool_ui(self, tool_id: str, *, binding: PluginBinding | None = None,
                           service_id: str, plugin_id: str | None = None) -> ToolUi | None:
        declarations = self._plugin_service_ui
        if not declarations:
            return None
        active = self._workspace_plugin_bindings()
        for declaration in declarations:
            if not declaration.binding.enabled or not any(declaration.binding.same_execution(item) for item in active):
                continue
            if binding is not None:
                if not declaration.binding.same_execution(binding):
                    continue
            elif (declaration.binding.package_id, declaration.binding.plugin_id) != ("backyard.developer-tools", plugin_id):
                continue
            service = declaration.services.get(service_id)
            if service is not None:
                return service.tools.get(tool_id)
        return None

    def set_mcp_configuration_guard(self, guard: Callable[[object, object], AbstractContextManager[None]]) -> None:
        """来源 writer 复用原 MCP owner 的版本切换准入，不持有第二份连接状态。"""
        self._mcp_configuration_guard = guard

    def set_mcp_cleanup_provider(self, provider: Callable[[], tuple[McpCleanupDTO, ...]]) -> None:
        """装配只读诊断端口，原 MCP Owner 仍独占运行态。"""
        if self._mcp_cleanup_provider is not None:
            raise RuntimeError("MCP 清理诊断端口不允许重复绑定")
        self._mcp_cleanup_provider = provider

    def _tool_inputs(self, agent_id: str | None) -> tuple[Mapping[str, Any], str, dict[str, Any]]:
        """只物化选中 Agent 的工具规则；解析器返回的可变对象由本次调用独占。"""
        config = self.get_snapshot().read_only
        selected = config["default_agent"] if agent_id is None else agent_id
        agents = config.get("agents", {})
        if not isinstance(agents, Mapping):
            raise TypeError("agents 配置必须是对象")
        if selected not in agents:
            raise ValueError(f"agent {selected} 不存在")
        agent = agents[selected]
        if not isinstance(agent, Mapping):
            raise TypeError(f"agent {selected} 的配置必须是对象")
        tools = thaw(agent.get("tools", {}))
        if tools is None:
            tools = {}
        if not isinstance(tools, dict):
            raise TypeError(f"agent {selected} 的 tools 配置必须是对象")
        return config, selected, tools

    def get_agent_tool_config(self, agent_id: str | None = None) -> dict[str, Any]:
        _, selected, tools = self._tool_inputs(agent_id)
        return self._parse_agent_tool_config(tools, agent_id=selected)

    _last_enabled_custom: tuple[tuple[str, str, frozenset[str] | None], frozenset[str]] | None = None

    def enabled_custom_tool_names(self, agent_id: str) -> frozenset[str]:
        """只复用静态策略命中的声明名。运行时禁用项与本次请求的实际可见工具另行裁决。"""
        snapshot = self.get_snapshot()
        key = snapshot.revision, agent_id, self._mcp_tool_names
        cached = self._last_enabled_custom
        if cached is not None and cached[0] == key:
            return cached[1]
        with self.use_snapshot(snapshot):
            tools = self.get_agent_tool_config(agent_id)
            resolver = self.get_tool_policy_resolver(agent_id)
            names = frozenset(
                spec.name for spec in parse_custom_tool_specs(
                    tools["custom"], context=f"agent {agent_id} 的 tools.custom",
                )
                if resolver.resolve(metadata_for_custom_tool(spec)).execution_enabled
            )
        self._last_enabled_custom = key, names
        return names

    def get_tool_policy_resolver(
        self,
        agent_id: str | None = None,
    ) -> ToolPolicyResolver:
        """返回当前 Workspace 和 Agent 合并后的唯一工具策略解析器。"""

        config, resolved_agent_id, agent_tools = self._tool_inputs(agent_id)
        tool_config = self._parse_agent_tool_config(agent_tools, agent_id=resolved_agent_id)
        tooling = thaw(config.get("tooling", {}))
        if tooling is None:
            tooling = {}
        if not isinstance(tooling, dict):
            raise TypeError("tooling 配置必须是对象")
        agent_policy = agent_tools.get("policy", {})
        if agent_policy is None:
            agent_policy = {}
        if not isinstance(agent_policy, dict):
            raise TypeError(f"agent {resolved_agent_id} 的 tools.policy 必须是对象")

        defaults = tooling.get("policy_defaults", {})
        if not isinstance(defaults, dict):
            raise TypeError("tooling.policy_defaults 必须是对象")
        global_rules = tooling.get("policy_rules", {})
        if not isinstance(global_rules, dict):
            raise TypeError("tooling.policy_rules 必须是对象")
        agent_rules = agent_policy.get("rules", {})
        if not isinstance(agent_rules, dict):
            raise TypeError(f"agent {resolved_agent_id} 的 tools.policy.rules 必须是对象")
        rules = merge_json_objects(global_rules, agent_rules)

        global_restrictions = tooling.get("restrictions", {})
        if not isinstance(global_restrictions, dict):
            raise TypeError("tooling.restrictions 必须是对象")
        agent_restrictions = agent_policy.get("restrictions", {})
        if not isinstance(agent_restrictions, dict):
            raise TypeError(
                f"agent {resolved_agent_id} 的 tools.policy.restrictions 必须是对象"
            )
        restrictions = dict(global_restrictions)
        for name in (
            "execution_disabled",
            "model_hidden",
            "confirmation_required",
        ):
            merged = list(global_restrictions.get(name, []))
            merged.extend(agent_restrictions.get(name, []))
            restrictions[name] = list(dict.fromkeys(merged))

        # 现有 allowlist/denylist 和 confirmation_required 继续作为静态限制，
        # 但统一转换到 ToolPolicyResolver，不再由各个运行时调用方分别解释。
        selection_policy = self._resolve_agent_tool_policy_from_loaded(
            config,
            agent_id=resolved_agent_id,
            tool_config=tool_config,
        )
        restrictions["execution_disabled"] = list(
            dict.fromkeys(
                [
                    *restrictions.get("execution_disabled", []),
                    *selection_policy.disabled_names,
                ]
            )
        )
        restrictions["confirmation_required"] = list(
            dict.fromkeys(
                [
                    *restrictions.get("confirmation_required", []),
                    *tool_config["confirmation_required"],
                ]
            )
        )
        return ToolPolicyResolver(
            policy_defaults=defaults,
            policy_rules=rules,
            restrictions=restrictions,
        )

    def get_mcp_config(self) -> dict[str, Any]:
        raw_mcp_config = thaw(self.get_snapshot().read_only.get("mcp", {}))
        if not isinstance(raw_mcp_config, dict):
            raise TypeError("mcp 配置必须是对象")
        return raw_mcp_config

    def set_mcp_tool_names(self, tool_names: frozenset[str]) -> None:
        """注册当前进程实际发现的 MCP 工具，并重新严格校验工具策略。"""

        previous_tool_names = self._mcp_tool_names
        self._mcp_tool_names = frozenset(tool_names)
        try:
            config = self.get_snapshot().read_only
            self._validate_agent_tool_policies({key: thaw(config[key]) for key in ("agents", "development") if key in config})
        except Exception:
            self._mcp_tool_names = previous_tool_names
            raise

    def resolve_agent_tool_policy(
        self,
        agent_id: str | None = None,
    ) -> ResolvedToolPolicy:
        """返回配置、目录展示和运行时共同使用的权威工具策略。"""

        config, resolved_agent_id, agent_tools = self._tool_inputs(agent_id)
        tool_config = self._parse_agent_tool_config(agent_tools, agent_id=resolved_agent_id)
        return self._resolve_agent_tool_policy_from_loaded(
            config,
            agent_id=resolved_agent_id,
            tool_config=tool_config,
        )

    def _resolve_agent_tool_policy_from_loaded(
        self,
        config: Mapping[str, Any],
        *,
        agent_id: str,
        tool_config: dict[str, Any],
    ) -> ResolvedToolPolicy:
        custom_tool_names = configured_custom_tool_names(
            tool_config["custom"], context=f"agent {agent_id} 的 tools.custom",
        )
        extension_names = custom_tool_names | self._resolved_mcp_tool_names(tool_config)
        development = config.get("development") or {}
        universe = build_agent_tool_universe(
            extension_names=extension_names,
            include_test_tools=development.get("test_tools", False),
        )
        return resolve_tool_policy(
            universe_names=universe,
            extension_names=extension_names,
            allowlist=tool_config["allowlist"],
            denylist=tool_config["denylist"],
            context=f"agent {agent_id} 的工具策略",
        )

    def resolve_agent_confirmation_tool_names(
        self,
        agent_id: str | None = None,
    ) -> frozenset[str]:
        config, resolved_agent_id, agent_tools = self._tool_inputs(agent_id)
        tool_config = self._parse_agent_tool_config(agent_tools, agent_id=resolved_agent_id)
        custom_tool_names = configured_custom_tool_names(
            tool_config["custom"], context=f"agent {resolved_agent_id} 的 tools.custom",
        )
        extension_names = custom_tool_names | self._resolved_mcp_tool_names(tool_config)
        development = config.get("development") or {}
        universe = build_agent_tool_universe(
            extension_names=extension_names,
            include_test_tools=development.get("test_tools", False),
        )
        return resolve_tool_selectors(
            selectors=tool_config["confirmation_required"],
            universe_names=universe,
            extension_names=extension_names,
            context=f"agent {resolved_agent_id} 的 tools.confirmation_required",
        )

    def _validate_agent_tool_policies(
        self,
        config: dict[str, Any],
        *,
        mcp_tool_names: frozenset[str] | None = None,
    ) -> None:
        agents = config.get("agents", {})
        if agents is None:
            return
        if not isinstance(agents, dict):
            raise ValueError("agents 配置必须是对象")
        development = config.get("development", {})
        if development is None:
            development = {}
        if not isinstance(development, dict):
            raise ValueError("development 配置必须是对象")
        include_test_tools = development.get("test_tools", False)
        if not isinstance(include_test_tools, bool):
            raise ValueError("development.test_tools 必须是布尔值")

        for agent_id, agent_config in agents.items():
            if not isinstance(agent_id, str) or not agent_id:
                raise ValueError("agents 的键必须是非空字符串")
            if not isinstance(agent_config, dict):
                raise ValueError(f"agent {agent_id} 的配置必须是对象")
            tool_config = self._parse_agent_tool_config(
                agent_config.get("tools", {}),
                agent_id=agent_id,
            )
            raw_tools_config = agent_config.get("tools")
            if isinstance(raw_tools_config, dict) and "custom" in raw_tools_config:
                # ConfigService 返回的配置即为运行时权威配置，因此在校验入口
                # 写回共享解析器产生的 strip/类型归一化结果，避免 schema、
                # 工具目录和 factory 分别观察到不同的扩展工具声明。
                raw_tools_config["custom"] = tool_config["custom"]
            custom_tool_names = configured_custom_tool_names(
                tool_config["custom"], context=f"agent {agent_id} 的 tools.custom",
            )
            extension_names = custom_tool_names | self._resolved_mcp_tool_names(
                tool_config,
                mcp_tool_names=mcp_tool_names,
            )
            universe = build_agent_tool_universe(
                extension_names=extension_names,
                include_test_tools=include_test_tools,
            )
            resolve_tool_policy(
                universe_names=universe,
                extension_names=extension_names,
                allowlist=tool_config["allowlist"],
                denylist=tool_config["denylist"],
                context=f"agent {agent_id} 的工具策略",
            )
            resolve_tool_selectors(
                selectors=tool_config["confirmation_required"],
                universe_names=universe,
                extension_names=extension_names,
                context=f"agent {agent_id} 的 tools.confirmation_required",
            )

    @staticmethod
    def _preflight_custom_tool_factories(config: dict[str, Any]) -> None:
        """只校验内存声明和工厂；公开诊断使用结构位置，原始原因留在异常链。"""
        agents = config.get("agents")
        if agents is None:
            return
        if not isinstance(agents, dict):
            raise ValueError("配置源 agents 必须是对象")
        for agent_ordinal, agent_config in enumerate(agents.values()):
            if not isinstance(agent_config, dict):
                continue
            tools = agent_config.get("tools")
            if not isinstance(tools, dict) or "custom" not in tools:
                continue
            location = f"agents[{agent_ordinal}].tools.custom"
            raw_custom = tools["custom"]
            if not isinstance(raw_custom, list):
                raise ValueError(f"配置源 {location} 必须是数组")
            try:
                specs = parse_custom_tool_specs(raw_custom, context=location)
            except (TypeError, ValueError) as error:
                raise type(error)(
                    f"配置源扩展工具声明无效: field={location}; cause_type={type(error).__name__}"
                ) from error
            for spec in specs:
                try:
                    load_custom_tool_factory(spec.factory_path)
                except Exception as error:
                    # 名称与 factory 已通过闭合字符集校验，不回显原生来源或任意输入。
                    raise ValueError(
                        "配置源扩展工具预检失败: "
                        f"field={location}, tool={spec.name}, factory={spec.factory_path}, "
                        f"cause_type={type(error).__name__}"
                    ) from error

    def _resolved_mcp_tool_names(
        self,
        tool_config: dict[str, Any],
        *,
        mcp_tool_names: frozenset[str] | None = None,
    ) -> frozenset[str]:
        if mcp_tool_names is not None:
            return mcp_tool_names
        if self._mcp_tool_names is not None:
            return self._mcp_tool_names
        referenced_names = {
            name
            for field_name in ("allowlist", "denylist", "confirmation_required")
            for name in tool_config[field_name]
            if isinstance(name, str) and name.startswith("mcp__")
        }
        return frozenset(referenced_names)

    @staticmethod
    def _parse_agent_tool_config(
        raw_tools_config: object,
        *,
        agent_id: str,
    ) -> dict[str, Any]:
        if raw_tools_config is None:
            raw_tools_config = {}
        if not isinstance(raw_tools_config, dict):
            raise ValueError(f"agent {agent_id} 的 tools 配置必须是对象")

        result: dict[str, Any] = {}
        for field_name in ("allowlist", "denylist", "confirmation_required"):
            value = raw_tools_config.get(field_name, [])
            if not isinstance(value, list):
                raise ValueError(f"agent {agent_id} 的 tools.{field_name} 必须是数组")
            result[field_name] = list(value)
        raw_custom = raw_tools_config.get("custom", [])
        if not isinstance(raw_custom, list):
            raise ValueError(f"agent {agent_id} 的 tools.custom 必须是数组")
        result["custom"] = [
            spec.to_config()
            for spec in parse_custom_tool_specs(
                raw_custom,
                context=f"agent {agent_id} 的 tools.custom",
            )
        ]
        return result


__all__ = ["ConfigAgentToolsMixin"]
