from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, cast

from app.core.config_sources import ConfigSource, config_revision
from app.core.history_loading import HistoryLoadingConfig
from app.runtime.network_proxy import ProxyRoutes, browser_network_binding
from configs.inheritance import ConfigGraph
from configs.inheritance.values import ConfigValue, freeze, thaw
from configs.network import (
    DirectProxy,
    EnvironmentProxy,
    ExplicitProxy,
    NetworkSettings,
    ProxyConfiguration,
)

ConfigReloadFailureReason = Literal[
    "invalid_config",
    "restart_required",
    "apply_failed",
    "conflict",
    "rejected",
    "recovery_required",
]


@dataclass(frozen=True, slots=True)
class ConfigSnapshot:
    revision: str = field(init=False)
    canonical_json: str
    source_paths: tuple[Path, ...]
    loaded_at: datetime
    graph: ConfigGraph
    source_details: tuple[ConfigSource, ...] = ()
    schema_path: Path | None = None
    origins_json: str = "[]"
    read_only: Mapping[str, ConfigValue] = field(init=False, repr=False, compare=False)
    effective_values: Mapping[str, ConfigValue] = field(init=False, repr=False, compare=False)
    history_loading: HistoryLoadingConfig = field(init=False, repr=False, compare=False)
    tool_proxies: Mapping[str, ProxyConfiguration] = field(init=False, repr=False)
    network_revision: str = field(init=False)
    graph_revision: str = field(init=False)
    agent_tool_revisions: Mapping[str, str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        """同一不可变快照只解析一次；模型暖读不复制整份工作区配置。"""
        payload = self.to_dict()
        object.__setattr__(self, "read_only", cast(Mapping[str, ConfigValue], freeze(payload)))
        history = payload["session_history"]["loading"]
        object.__setattr__(self, "history_loading", HistoryLoadingConfig(
            initial_turns=history["initial"]["turns"],
            initial_include=tuple(history["initial"]["include"]),
            anchor_before_turns=history["anchor"]["before_turns"],
            anchor_after_turns=history["anchor"]["after_turns"],
            anchor_include=tuple(history["anchor"]["include"]),
        ))
        def options(node):
            return {key: thaw(value) for key, value in node.settings.items()
                    if key in {"model_options", "network"}}

        providers = {}
        for provider_id, definition in payload["llm"]["providers"].items():
            providers[provider_id] = {
                **{key: value for key, value in definition.items() if key not in {"config_ref", "models"}},
                "options": options(self.graph.resolve_provider(provider_id)),
                "models": {model_id: {**{key: value for key, value in model.items() if key != "config_ref"},
                    "options": options(self.graph.resolve_model(provider_id, model_id))}
                    for model_id, model in definition["models"].items()},
            }
        effective = {**payload, "llm": {**payload["llm"], "providers": providers}}
        tooling = payload.get("tooling", {})
        policy = tooling.get("network", {})
        proxies = {"workspace": NetworkSettings.model_validate(payload["network"]).proxy,
                   "direct": DirectProxy(), "environment": EnvironmentProxy()}
        named = {}
        for key, profile in policy.get("profiles", {}).items():
            node = self.graph.resolve_tool_network(key)
            if "network" not in node.settings:
                raise ValueError(f"工具网络出口 {key} 引用的节点缺少 network.proxy")
            network = thaw(node.settings["network"])
            proxies[key] = NetworkSettings.model_validate(network).proxy
            named[key] = {**profile, "network": network}
        object.__setattr__(self, "tool_proxies", MappingProxyType(proxies))
        for tool, selected in policy.get("defaults", {}).items():
            if tool == "openBrowserPage":
                self.browser_network(selected)
            else:
                self.select_tool_network(tool, selected)
        if named:
            effective["tooling"] = {**tooling, "network": {**policy, "profiles": named}}
        object.__setattr__(self, "effective_values", MappingProxyType({
            **self.read_only,
            **({"tooling": freeze(effective["tooling"])} if named else {}),
            "llm": MappingProxyType({**self.read_only["llm"], "providers": freeze(providers)}),
        }))
        networks = [payload["network"], *(provider["options"]["network"] for provider in providers.values()),
            *(model["options"]["network"] for provider in providers.values() for model in provider["models"].values())]
        routes = (ProxyRoutes.from_configuration(EnvironmentProxy(), environment=self.graph.proxy_environment)
                  if any(network["proxy"]["mode"] == "environment" for network in networks) else ProxyRoutes(()))
        object.__setattr__(self, "network_revision", routes.revision)
        object.__setattr__(self, "revision", config_revision(effective))
        # 只有随附组在建图时选定。远端来源由原目录持续发布，激活策略由每次执行冻结。
        agents = payload["agents"]
        object.__setattr__(self, "graph_revision", config_revision({
            "tooling": {key: value for key, value in tooling.items() if key != "network"},
            "plugins": payload.get("plugins"),
            "bundled_groups": payload["resources"]["skill_sources"]["bundled_groups"],
            "test_tools": payload.get("development", {}).get("test_tools", False),
            "delegation": {key: (agent.get("name"), agent.get("description")) for key, agent in agents.items()},
        }))
        object.__setattr__(self, "agent_tool_revisions", MappingProxyType({
            key: config_revision(agent.get("tools", {})) for key, agent in agents.items()
        }))

    def select_tool_network(self, tool: str, profile: str | None) -> str:
        if tool not in {"web_search", "fetch_webpage", "openBrowserPage"}:
            raise ValueError("工具不支持选择网络出口")
        browser = tool == "openBrowserPage"
        if profile is None:
            defaults = self.read_only.get("tooling", {}).get("network", {}).get("defaults", {})
            profile = defaults.get(tool, "native" if browser else "workspace")
        if profile not in self.tool_proxies and not (browser and profile == "native"):
            raise ValueError(f"{tool} 的网络出口不可用，请通过 read_settings 查询目标工作区的工具网络")
        return profile

    def browser_network(self, profile: str | None) -> dict[str, object] | None:
        selected = self.select_tool_network("openBrowserPage", profile)
        if selected == "native":
            return None
        proxy = self.tool_proxies[selected]
        if isinstance(proxy, ExplicitProxy) and proxy.auth is not None:
            raise ValueError("浏览器不支持带认证的代理")
        routes = ProxyRoutes.from_configuration(proxy, environment=self.graph.proxy_environment)
        return browser_network_binding(selected, routes)

    def tool_network_summary(self) -> dict[str, object]:
        """只提供可展示的地址，不为查询解密或探测。"""
        policy = self.read_only.get("tooling", {}).get("network", {})
        profiles = {"native": {"mode": "native", "browser_only": True}}
        for key, proxy in self.tool_proxies.items():
            details = {"mode": proxy.mode}
            profile = policy.get("profiles", {}).get(key)
            if profile:
                details["label"] = profile["label"]
                origin = self.graph.resolve_scope().origins.locate(("workspace", "tooling", "network", "profiles", key))
                details["source_key"] = self.graph.source_keys[origin.source_uri]
            if isinstance(proxy, ExplicitProxy) and proxy.auth is not None:
                details["authenticated"] = True
            else:
                try:
                    routes = ProxyRoutes.from_configuration(proxy, environment=self.graph.proxy_environment)
                    addresses = {}
                    for pattern, route in routes.routes:
                        if route is None:
                            continue
                        if route.raw_auth is not None:
                            details["authenticated"] = True
                            continue
                        addresses[pattern.removesuffix("://")] = str(route.url)
                    if addresses:
                        details["addresses"] = addresses
                except ValueError:
                    details["unavailable"] = "目标代理配置无效或类型暂不支持"
            try:
                self.browser_network(key)
            except ValueError:
                details["browser_unavailable"] = "浏览器不支持认证、分协议代理或无法等价应用的绕过规则"
            profiles[key] = details
        return {"profiles": profiles, "connectivity": "untested", "defaults": {
            tool: self.select_tool_network(tool, None) for tool in ("web_search", "fetch_webpage", "openBrowserPage")
        }}

    def graph_model_inputs(self, binding: Mapping[str, Any]) -> tuple[str, dict[str, str | None]]:
        """驻留键只含凭据摘要；另交编译作用域本次读取的环境值，避免排空旧代期间发生轮换。"""
        models = []
        credentials: dict[str, str | None] = {}
        for recipe in binding["models"]:
            model = dict(recipe)
            environment = model.pop("proxy_environment", None)
            if any(model.get(key, {}).get("proxy", {}).get("mode") == "environment"
                   for key in ("network", "auth_network")):
                if binding["config_revision"] == self.revision and environment == self.graph.proxy_environment:
                    model["proxy_environment"] = self.network_revision
                else:
                    model["proxy_environment"] = ProxyRoutes.from_configuration(
                        EnvironmentProxy(), environment=recipe["proxy_environment"],
                    ).revision
            key = model.get("api_key", "")
            if key.startswith("${") and key.endswith("}"):
                name = key[2:-1]
                if name not in credentials:
                    credentials[name] = os.environ.get(name)
                value = credentials[name]
                model["credential_version"] = sha256(value.encode()).hexdigest() if value is not None else None
            elif key and not key.startswith("secret:"):
                model["api_key"] = sha256(key.encode()).hexdigest()
            models.append(model)
        # 请求扩展允许布尔和数字，不能用 Python 的 True == 1 判断线上等价。
        inputs = {key: value for key, value in binding.items() if key not in {"models", "config_revision", "model_plan_name"}}
        return json.dumps({**inputs, "models": models}, ensure_ascii=False, sort_keys=True, separators=(",", ":")), credentials

    def to_dict(self) -> dict[str, Any]:
        value = json.loads(self.canonical_json)
        if not isinstance(value, dict):
            raise TypeError("配置快照根节点必须是对象")
        return value

    def source_origins(self) -> list[dict[str, object]]:
        return json.loads(self.origins_json)


@dataclass(frozen=True, slots=True)
class ConfigReloadStatus:
    healthy: bool
    revision: str
    last_success_at: datetime
    last_attempt_at: datetime
    last_error: str | None
    restart_required: bool = False
    reason: ConfigReloadFailureReason | None = None
    changed_sections: tuple[str, ...] = ()
    state: str | None = None
    active_revision: int | None = None
    pending_revision: int | None = None
    candidate_id: str | None = None
    candidate_ref: str | None = None
    attempt_id: str | None = None
    apply_id: str | None = None
    layer_digests: dict[str, str | None] | None = None
    applied_paths: tuple[str, ...] = ()
    deferred_paths: tuple[str, ...] = ()


class ConfigRestartRequiredError(RuntimeError):
    def __init__(self, message: str, *, changed_sections: tuple[str, ...]) -> None:
        super().__init__(message)
        if not changed_sections:
            raise ValueError("需要重启时必须提供至少一个配置 section")
        self.changed_sections = tuple(dict.fromkeys(changed_sections))


def build_config_snapshot(
    config: dict[str, Any],
    *,
    source_paths: tuple[Path, ...],
    graph: ConfigGraph,
    source_details: tuple[ConfigSource, ...] = (),
    schema_path: Path | None = None,
    origins: list[dict[str, object]] | None = None,
) -> ConfigSnapshot:
    canonical_json = json.dumps(
        config,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return ConfigSnapshot(
        canonical_json=canonical_json,
        source_paths=source_paths,
        loaded_at=datetime.now(UTC),
        graph=graph,
        source_details=source_details,
        schema_path=schema_path,
        origins_json=json.dumps(sorted(origins or [], key=lambda origin: str(origin["path"])),
                                ensure_ascii=False, sort_keys=True, separators=(",", ":")),
    )
