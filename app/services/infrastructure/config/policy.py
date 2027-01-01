from __future__ import annotations

from dataclasses import dataclass
from functools import cache
from typing import Literal

from app.services.infrastructure.config.state import changed_json_paths

ConfigActivationPolicy = Literal[
    "immediate_read",
    "next_job",
    "next_session",
    "restart_workspace",
    "restart_gateway",
    "rejected",
]
ConfigActivationScope = Literal[
    "current",
    "next_job",
    "next_session",
    "restart_workspace",
    "restart_gateway",
]


@dataclass(frozen=True, slots=True)
class ConfigPolicyRule:
    """JSON Pointer 策略：`*` 匹配一层，末尾 `**` 匹配后代路径。"""

    pattern: str
    policy: ConfigActivationPolicy
    activation_scope: ConfigActivationScope
    identity_key: str | None = None

    def matches(self, path: str) -> bool:
        return _pointer_pattern_matches(
            _pointer_parts(self.pattern), _pointer_parts(path)
        )


def _pointer_pattern_matches(
    pattern_parts: tuple[str, ...], path_parts: tuple[str, ...]
) -> bool:
    if pattern_parts and pattern_parts[-1] == "**":
        prefix = pattern_parts[:-1]
        return len(path_parts) > len(prefix) and all(
            pattern_part == "*" or pattern_part == path_part
            for pattern_part, path_part in zip(prefix, path_parts, strict=False)
        )
    return len(pattern_parts) == len(path_parts) and all(
        pattern_part == "*" or pattern_part == path_part
        for pattern_part, path_part in zip(pattern_parts, path_parts, strict=True)
    )


@dataclass(frozen=True, slots=True)
class ConfigPolicyDecision:
    path: str
    policy: ConfigActivationPolicy
    activation_scope: ConfigActivationScope | Literal["mixed", "unknown"]
    rule_pattern: str | None
    policy_missing: bool


class ConfigPolicyRegistry:
    def __init__(
        self,
        *,
        domain: Literal["workspace", "gateway"],
        default_policy: Literal["restart_workspace", "restart_gateway"],
        rules: tuple[ConfigPolicyRule, ...],
    ) -> None:
        self.domain = domain
        self.default_policy: Literal["restart_workspace", "restart_gateway"] = default_policy
        seen: set[str] = set()
        for rule in rules:
            if not rule.pattern.startswith("/"):
                raise ValueError(f"配置策略必须是 JSON Pointer: {rule.pattern}")
            if rule.pattern in seen:
                raise ValueError(f"配置策略重复登记: {rule.pattern}")
            seen.add(rule.pattern)
        for rule in rules:
            parts = _pointer_parts(rule.pattern)
            if "**" in parts[:-1]:
                raise ValueError(f"递归配置通配符只能位于末尾: {rule.pattern}")
            if rule.activation_scope not in {
                "current",
                "next_job",
                "next_session",
                "restart_workspace",
                "restart_gateway",
            }:
                raise ValueError(
                    f"配置策略 activation_scope 无效: {rule.pattern}={rule.activation_scope}"
                )
            if rule.policy == "restart_gateway" and domain != "gateway":
                raise ValueError("Workspace 策略不能声明 restart_gateway")
            if rule.policy == "restart_workspace" and domain != "workspace":
                raise ValueError("Gateway 策略不能声明 restart_workspace")
            if (
                rule.policy != "rejected"
                and rule.activation_scope != rule.policy
                and not (
                    rule.policy == "immediate_read"
                    and rule.activation_scope == "current"
                )
            ):
                raise ValueError(
                    "配置策略 policy 与 activation_scope 不一致: "
                    f"{rule.pattern}={rule.policy}/{rule.activation_scope}"
                )
            if rule.identity_key is not None and parts[-1:] not in (("*",), ("**",)):
                raise ValueError(
                    f"数组 identity key 只能登记在对象通配符路径: {rule.pattern}"
                )
        for index, left in enumerate(rules):
            for right in rules[index + 1 :]:
                if _patterns_overlap(left.pattern, right.pattern):
                    raise ValueError(
                        f"同优先级配置策略重叠: {left.pattern} 与 {right.pattern}"
                    )
        self.rules = rules
        # 深路径优先等价于原来的最大深度选择；稳定排序保留等深规则的声明顺序。
        self._compiled_rules_by_specificity = tuple(
            sorted(
                ((rule, _pointer_parts(rule.pattern)) for rule in rules),
                key=lambda item: len(item[1]),
                reverse=True,
            )
        )

    def classify(self, paths: tuple[str, ...]) -> tuple[ConfigPolicyDecision, ...]:
        if not paths:
            return ()
        decisions: list[ConfigPolicyDecision] = []
        for path in paths:
            path_parts = (
                _pointer_parts(path) if self._compiled_rules_by_specificity else ()
            )
            rule: ConfigPolicyRule | None = None
            for candidate, pattern_parts in self._compiled_rules_by_specificity:
                if _pointer_pattern_matches(pattern_parts, path_parts):
                    rule = candidate
                    break
            if rule is None:
                decisions.append(
                    ConfigPolicyDecision(
                        path=path,
                        policy=self.default_policy,
                        activation_scope=self.default_policy,
                        rule_pattern=None,
                        policy_missing=True,
                    )
                )
            else:
                decisions.append(
                    ConfigPolicyDecision(
                        path=path,
                        policy=rule.policy,
                        activation_scope=rule.activation_scope,
                        rule_pattern=rule.pattern,
                        policy_missing=False,
                    )
                )
        return tuple(decisions)

    def restart_paths(self, paths: tuple[str, ...]) -> tuple[str, ...]:
        restart_policy = (
            "restart_workspace" if self.domain == "workspace" else "restart_gateway"
        )
        return tuple(
            decision.path
            for decision in self.classify(paths)
            if decision.policy == restart_policy
        )

    def changed_paths(self, previous: object, candidate: object) -> tuple[str, ...]:
        """没有显式策略的对象增删按实际字段判断；显式登记的对象边界保持不变。"""
        return changed_json_paths(
            previous,
            candidate,
            expand_object=lambda path: self.classify((path,))[0].policy_missing,
        )

    def activation_scope_for(self, paths: tuple[str, ...]) -> str:
        """返回整个候选的生效范围；混合范围必须显式暴露给调用方。"""

        decisions = self.classify(paths)
        if not decisions:
            return "unknown"
        restart_policy = (
            "restart_workspace" if self.domain == "workspace" else "restart_gateway"
        )
        if any(decision.policy == restart_policy for decision in decisions):
            return restart_policy
        scopes = {decision.activation_scope for decision in decisions}
        return next(iter(scopes)) if len(scopes) == 1 else "mixed"

    def array_identity_keys(self) -> dict[str, str]:
        """导出策略声明的数组 identity key，供候选 diff 使用。"""

        return {
            rule.pattern.rsplit("/", 1)[0]: rule.identity_key
            for rule in self.rules
            if rule.identity_key is not None
        }

    def policy_manifest(self) -> tuple[dict[str, object], ...]:
        """导出策略事实源，供 schema 注释、诊断和契约测试校验。"""

        return tuple(
            {
                "pattern": rule.pattern,
                "policy": rule.policy,
                "activation_scope": rule.activation_scope,
                "identity_key": rule.identity_key,
            }
            for rule in self.rules
        )


def validate_policy_manifest(
    schema: dict[str, object],
    registry: ConfigPolicyRegistry,
) -> None:
    """校验 schema 中声明的策略事实源没有脱离运行时策略表。"""

    manifest = schema.get("x-backyard-policy-manifest")
    if manifest is None:
        return
    if not isinstance(manifest, list):
        raise TypeError("schema 的 x-backyard-policy-manifest 必须是数组")
    expected = list(registry.policy_manifest())
    if manifest != expected:
        raise ValueError(
            "schema 的 x-backyard-policy-manifest 与运行时策略表不一致: "
            f"expected={expected!r}, actual={manifest!r}"
        )


def _pointer_parts(path: str) -> tuple[str, ...]:
    if path == "/":
        return ()
    if not path.startswith("/"):
        raise ValueError(f"配置路径不是 JSON Pointer: {path}")
    return tuple(
        item.replace("~1", "/").replace("~0", "~") for item in path[1:].split("/")
    )


def _patterns_overlap(left: str, right: str) -> bool:
    left_parts = _pointer_parts(left)
    right_parts = _pointer_parts(right)
    if len(left_parts) != len(right_parts):
        return False
    return all(
        left_part == right_part or left_part in {"*", "**"} or right_part in {"*", "**"}
        for left_part, right_part in zip(left_parts, right_parts, strict=True)
    )


@cache
def workspace_config_policy() -> ConfigPolicyRegistry:
    return ConfigPolicyRegistry(
        domain="workspace",
        default_policy="restart_workspace",
        rules=(
            ConfigPolicyRule("/network", "next_job", "next_job"),
            ConfigPolicyRule("/network/**", "next_job", "next_job"),
            ConfigPolicyRule("/tooling/network", "next_job", "next_job"),
            ConfigPolicyRule("/tooling/network/**", "next_job", "next_job"),
            ConfigPolicyRule("/logging/llm_requests/retention/**", "immediate_read", "current"),
            ConfigPolicyRule("/runtime/workspace/git/realtime_worktrees", "immediate_read", "current"),
            ConfigPolicyRule("/runtime/workspace/git/realtime_worktrees/**", "immediate_read", "current"),
            ConfigPolicyRule("/runtime/session_stop/**", "immediate_read", "current"),
            ConfigPolicyRule("/runtime/browser/recording_max_bytes", "immediate_read", "current"),
            ConfigPolicyRule("/ui/default_model", "next_session", "next_session"),
            ConfigPolicyRule("/ui/default_orchestration", "next_session", "next_session"),
            ConfigPolicyRule("/ui/max_concurrent_agents", "next_session", "next_session"),
            ConfigPolicyRule("/ui/allow_shell_tools", "next_session", "next_session"),
            ConfigPolicyRule("/ui/ignored_paths", "next_session", "next_session"),
            ConfigPolicyRule("/ui/ignored_paths/**", "next_session", "next_session"),
            ConfigPolicyRule("/ui/auto_summarize", "next_job", "next_job"),
            ConfigPolicyRule("/llm/providers", "next_job", "next_job"),
            ConfigPolicyRule("/llm/providers/**", "next_job", "next_job"),
            ConfigPolicyRule("/llm/model_plans", "next_job", "next_job"),
            ConfigPolicyRule("/llm/model_plans/**", "next_job", "next_job"),
            ConfigPolicyRule("/voice", "immediate_read", "current"),
            ConfigPolicyRule("/voice/**", "immediate_read", "current"),
            ConfigPolicyRule("/default_agent", "next_session", "next_session"),
            ConfigPolicyRule("/agents", "next_job", "next_job"),
            ConfigPolicyRule("/agents/**", "next_job", "next_job"),
            ConfigPolicyRule(
                "/runtime/agent/run/timeout_seconds", "next_job", "next_job"
            ),
            ConfigPolicyRule("/runtime/gateway/connection/**", "next_job", "next_job"),
            ConfigPolicyRule(
                "/runtime/compaction/catalog/trusted_sources",
                "restart_workspace",
                "restart_workspace",
            ),
            ConfigPolicyRule(
                "/runtime/compaction/catalog/trusted_sources/**",
                "restart_workspace",
                "restart_workspace",
            ),
            ConfigPolicyRule("/context/resource_activation", "next_job", "next_job"),
            ConfigPolicyRule("/context/resource_activation/**", "next_job", "next_job"),
            ConfigPolicyRule("/context/compaction", "next_job", "next_job"),
            ConfigPolicyRule("/context/compaction/**", "next_job", "next_job"),
            ConfigPolicyRule("/context/source_messages/grouping", "immediate_read", "current"),
            ConfigPolicyRule("/session_history/loading/**", "immediate_read", "current"),
            ConfigPolicyRule("/resources/skill_sources/bundled_groups", "next_job", "next_job"),
            ConfigPolicyRule("/resources/skill_sources/gateway_updates/**", "immediate_read", "current"),
            ConfigPolicyRule("/resources/skill_sources/sources", "immediate_read", "current"),
            ConfigPolicyRule("/resources/skill_sources/sources/**", "immediate_read", "current"),
            ConfigPolicyRule("/plugins", "immediate_read", "current"),
            ConfigPolicyRule("/plugins/**", "immediate_read", "current"),
            ConfigPolicyRule("/mcp/supervision", "restart_workspace", "restart_workspace"),
            ConfigPolicyRule("/mcp/supervision/**", "restart_workspace", "restart_workspace"),
            ConfigPolicyRule("/mcp/servers", "immediate_read", "current"),
            ConfigPolicyRule("/mcp/servers/*", "immediate_read", "current"),
            ConfigPolicyRule("/mcp/servers/*/enabled", "immediate_read", "current"),
            ConfigPolicyRule("/mcp/servers/*/registration", "immediate_read", "current"),
            ConfigPolicyRule("/mcp/servers/*/registration/**", "immediate_read", "current"),
            ConfigPolicyRule("/mcp/servers/*/stdio", "immediate_read", "current"),
            ConfigPolicyRule("/mcp/servers/*/stdio/**", "immediate_read", "current"),
            ConfigPolicyRule("/mcp/servers/*/transport", "immediate_read", "current"),
            ConfigPolicyRule("/mcp/servers/*/service", "immediate_read", "current"),
            ConfigPolicyRule("/mcp/servers/*/service/**", "immediate_read", "current"),
            ConfigPolicyRule("/mcp/servers/*/url", "immediate_read", "current"),
            ConfigPolicyRule("/mcp/servers/*/headers", "immediate_read", "current"),
            ConfigPolicyRule("/mcp/servers/*/headers/*", "immediate_read", "current"),
            ConfigPolicyRule("/mcp/servers/*/headers/*/*", "immediate_read", "current"),
        ),
    )


@cache
def gateway_config_policy() -> ConfigPolicyRegistry:
    return ConfigPolicyRegistry(
        domain="gateway",
        default_policy="restart_gateway",
        rules=(
            ConfigPolicyRule("/auxiliary_windows", "immediate_read", "current"),
            ConfigPolicyRule("/auxiliary_windows/**", "immediate_read", "current"),
            ConfigPolicyRule("/network", "immediate_read", "current"),
            ConfigPolicyRule("/network/**", "immediate_read", "current"),
            ConfigPolicyRule("/user_data", "immediate_read", "current"),
            ConfigPolicyRule("/user_data/**", "immediate_read", "current"),
            ConfigPolicyRule("/resources", "immediate_read", "current"),
            ConfigPolicyRule("/resources/skill_sources", "immediate_read", "current"),
            ConfigPolicyRule("/resources/skill_sources/local_updates", "immediate_read", "current"),
            ConfigPolicyRule("/resources/skill_sources/local_updates/**", "immediate_read", "current"),
            ConfigPolicyRule("/resources/skill_sources/sources", "immediate_read", "current"),
            ConfigPolicyRule("/resources/skill_sources/sources/**", "immediate_read", "current"),
            ConfigPolicyRule("/plugins", "immediate_read", "current"),
            ConfigPolicyRule("/plugins/**", "immediate_read", "current"),
            ConfigPolicyRule("/logging/retention/**", "immediate_read", "current"),
            ConfigPolicyRule("/logging/runtime/**", "immediate_read", "current"),
            ConfigPolicyRule("/telemetry/**", "immediate_read", "current"),
            ConfigPolicyRule("/statistics/**", "immediate_read", "current"),
            ConfigPolicyRule("/permissions", "immediate_read", "current"),
            ConfigPolicyRule("/permissions/federation", "immediate_read", "current"),
            ConfigPolicyRule("/permissions/federation/**", "immediate_read", "current"),
            ConfigPolicyRule("/features/session_catalog/**", "next_job", "next_job"),
            ConfigPolicyRule(
                "/runtime/gateway/process/**", "restart_gateway", "restart_gateway"
            ),
            ConfigPolicyRule("/workspaces", "restart_gateway", "restart_gateway"),
            ConfigPolicyRule(
                "/workspaces/**",
                "restart_gateway",
                "restart_gateway",
                identity_key="connection_id",
            ),
        ),
    )
