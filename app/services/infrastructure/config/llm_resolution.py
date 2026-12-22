from __future__ import annotations

import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, cast

from jsonschema import Draft202012Validator, ValidationError
from referencing import Registry

from app.agents.provider_api_mode import ApiProtocol, parse_provider_api_mode
from app.agents.providers.request_parameters import (
    merge_request_parameter_layers,
    normalize_request_headers,
    output_token_reservation,
    request_parameter_key,
    validate_configured_parameters,
    validate_extra_body,
)
from app.runtime.model_metadata import apply_model_metadata, model_metadata
from app.schemas.gateway.secrets import ResolvedSecret
from app.schemas.internal_v2.config import (
    ConfigModelInspectionDTO,
    ConfigModelOptionOriginDTO,
    ConfigPlanModelOptionsDTO,
    ConfigProviderInspectionDTO,
)
from app.schemas.internal_v2.model_reference import ModelReferenceDTO
from app.services.infrastructure.config.llm_catalog import (
    model_catalog_url,
    public_endpoint,
)
from app.services.infrastructure.config.source_document import (
    inspect_config_nodes,
    redact_source_payload,
)
from configs.inheritance import ConfigGraph
from configs.inheritance.values import ConfigValue, ResolvedNode, json_pointer, thaw
from configs.network import ExplicitProxy, NetworkSettings

_REASONING_FORMAT = ("model_options", "api_mode", "supports_reasoning")
_REASONING_CAPABILITY = ("model_options", "api_mode", "model_info", "supports_reasoning")
_REQUEST_PARAMETERS = ("model_options", "request_options", "parameters")


def _reasoning_format_overrides_inherited_capability(node: ResolvedNode) -> bool:
    """更具体的线格式替换旧的继承能力；同一节点显式声明冲突仍由解析器拒绝。"""
    try:
        format_owner = node.origins.locate(_REASONING_FORMAT).node_id
        capability_owner = node.origins.locate(_REASONING_CAPABILITY).node_id
    except KeyError:
        return False
    if format_owner == capability_owner:
        return False
    return next(parent.node_id for parent in reversed(node.chain)
                if parent.node_id in {format_owner, capability_owner}) == format_owner


def _parameter_source_keys(
    node: ResolvedNode, parameters: Mapping[str, Any], protocol: ApiProtocol,
) -> dict[str, str]:
    """配置图保留通用键和原始来源；同一线上键取叶子协议下最近的声明。"""
    keys: dict[str, str] = {}
    for key in parameters:
        wire_key = request_parameter_key(key, protocol=protocol)
        if wire_key in keys:
            previous = keys[wire_key]
            origin = node.origins.locate((*_REQUEST_PARAMETERS, key))
            previous_origin = node.origins.locate((*_REQUEST_PARAMETERS, previous))
            if origin.node_id == previous_origin.node_id:
                raise ValueError(f"请求参数别名重复: {origin.pointer} 与 {previous_origin.pointer}")
            latest = next(layer for layer in reversed(node.chain)
                          if layer.node_id in {origin.node_id, previous_origin.node_id})
            if latest.node_id == previous_origin.node_id:
                continue
        keys[wire_key] = key
    return keys


@dataclass(slots=True)
class _ModelOptions:
    values: dict[str, Any]
    protocol: ApiProtocol
    parameter_keys: dict[str, str]


class LlmResolution:
    """模型身份来自目录；选项、网络与来源只消费同一快照中的已解析节点。"""

    def __init__(
        self, *, graph_provider: Callable[[], ConfigGraph],
        schema_provider: Callable[[], Mapping[str, Any]],
    ) -> None:
        self._graph_provider = graph_provider
        self._schema_provider = schema_provider
        self._resolved_validator: Draft202012Validator | None = None
        self._secrets: ContextVar[dict[str, ResolvedSecret] | None] = ContextVar(
            f"llm_secrets_{id(self)}", default=None,
        )

    @contextmanager
    def use_secrets(self, secrets: dict[str, ResolvedSecret]) -> Iterator[None]:
        token = self._secrets.set(secrets)
        try:
            yield
        finally:
            self._secrets.reset(token)

    @staticmethod
    def _workspace(graph: ConfigGraph) -> Mapping[str, ConfigValue]:
        workspace = graph.resolve_scope().settings["workspace"]
        if not isinstance(workspace, Mapping):
            raise TypeError("Workspace 配置命名空间必须是对象")
        return workspace

    def resolve_default_model(self, graph: ConfigGraph) -> str | None:
        config = self._workspace(graph)
        default_agent_id = config["default_agent"]
        agents = config["agents"]
        if not isinstance(agents, Mapping) or default_agent_id not in agents:
            raise ValueError(f"default_agent 引用了不存在的 Agent: {default_agent_id}")
        plan_id = agents[default_agent_id].get("model_plan_id")
        if plan_id is None:
            return None
        primary, _ = self.plan_members(config, plan_id)[0]
        return self.model_definition(graph, primary)["model"]

    @staticmethod
    def member_reference(member: Mapping[str, Any]) -> ModelReferenceDTO:
        return ModelReferenceDTO.model_validate({key: member[key] for key in ModelReferenceDTO.model_fields if key in member})

    @staticmethod
    def plan_members(workspace: Mapping[str, Any], plan_id: str) -> tuple[tuple[ModelReferenceDTO, Mapping[str, Any]], ...]:
        plans = workspace["llm"]["model_plans"]
        if plan_id not in plans:
            raise ValueError(f"模型方案不存在: model_plan_id={plan_id}")
        plan = plans[plan_id]
        members = tuple((LlmResolution.member_reference(member), member.get("request_options", {}).get("parameters", {}))
                        for member in (plan["primary"], *plan.get("fallbacks", ())))
        if len({reference for reference, _ in members}) != len(members):
            raise ValueError(f"模型方案包含重复候选: model_plan_id={plan_id}")
        return members

    def resolve_plan_member(
        self, graph: ConfigGraph, reference: ModelReferenceDTO, parameters: Mapping[str, Any],
    ) -> dict[str, Any]:
        return self.apply_plan_member_parameters(
            self.resolve_model_reference(graph, reference, expand_credentials=False), parameters,
        )

    @staticmethod
    def apply_plan_member_parameters(recipe: dict[str, Any], parameters: Mapping[str, Any]) -> dict[str, Any]:
        protocol = parse_provider_api_mode(recipe).protocol
        request = recipe.get("request_options", {})
        effective = request.get("parameters", {})
        if parameters:
            effective = merge_request_parameter_layers(effective, parameters, protocol=protocol)
            validate_configured_parameters(effective)
            validate_extra_body(effective, protocol=protocol)
            recipe = {**recipe, "request_options": {**request, "parameters": effective}}
        output_token_reservation(effective, protocol=protocol)
        return recipe

    def model_definition(self, graph: ConfigGraph, reference: ModelReferenceDTO) -> Mapping[str, Any]:
        provider = self._provider_definition(graph, reference.provider_id)
        models = provider["models"]
        if not isinstance(models, Mapping) or reference.model_id not in models:
            raise ValueError(f"ModelReference 引用了不存在的 Model: provider_id={reference.provider_id}, model_id={reference.model_id}")
        return models[reference.model_id]

    def resolve_model_reference(
        self, graph: ConfigGraph, reference: ModelReferenceDTO | Mapping[str, object],
        *, expand_credentials: bool = True,
    ) -> dict[str, Any]:
        model_ref = reference if isinstance(reference, ModelReferenceDTO) else ModelReferenceDTO.model_validate(dict(reference))
        options, _, _ = self._resolve_model(graph, model_ref)
        return self._expand_model_credentials(options.values) if expand_credentials else options.values

    def _resolve_model(
        self, graph: ConfigGraph, reference: ModelReferenceDTO,
    ) -> tuple[_ModelOptions, ResolvedNode, Mapping[str, Any]]:
        definition = self.model_definition(graph, reference)
        if not isinstance(definition, Mapping) or not isinstance(definition.get("model"), str) or not definition["model"]:
            raise ValueError(f"Model 缺少有效服务端名称: provider_id={reference.provider_id}, model_id={reference.model_id}")
        node = graph.resolve_model(reference.provider_id, reference.model_id)
        options = self._node_options(graph, node, model_name=definition["model"])
        resolved = options.values
        resolved["proxy_environment"] = graph.proxy_environment
        if resolved.get("auth") is not None:
            resolved["auth_network"] = thaw(graph.resolve_provider(reference.provider_id).settings["network"])
        resolved.update(provider_id=reference.provider_id, model_id=reference.model_id, model=definition["model"])
        return options, node, definition

    def resolve_provider(self, graph: ConfigGraph, provider_id: str) -> dict[str, Any]:
        """发现只消费 Provider 节点，不借用任意 Model。"""
        self._provider_definition(graph, provider_id)
        resolved = self._node_options(graph, graph.resolve_provider(provider_id)).values
        resolved["proxy_environment"] = graph.proxy_environment
        resolved["provider_id"] = provider_id
        return self._expand_model_credentials(resolved)

    @staticmethod
    def _provider_definition(graph: ConfigGraph, provider_id: str) -> Mapping[str, ConfigValue]:
        providers = LlmResolution._workspace(graph)["llm"]["providers"]
        if not isinstance(providers, Mapping) or provider_id not in providers:
            raise ValueError(f"引用了不存在的 Provider: {provider_id}")
        provider = providers[provider_id]
        if not isinstance(provider, Mapping):
            raise TypeError(f"Provider {provider_id} 必须是对象")
        return provider

    def list_models(self, graph: ConfigGraph, *, expand_credentials: bool = True) -> list[dict[str, Any]]:
        providers = self._workspace(graph)["llm"]["providers"]
        return [self.resolve_model_reference(graph, ModelReferenceDTO(provider_id=provider_id, model_id=model_id),
                                             expand_credentials=expand_credentials)
                for provider_id, provider in providers.items() for model_id in provider["models"]]

    def get_model(self, reference: ModelReferenceDTO | Mapping[str, object]) -> dict[str, Any]:
        return self.resolve_model_reference(self._graph_provider(), reference)

    def _node_options(self, graph: ConfigGraph, node: ResolvedNode, *, model_name: str | None = None) -> _ModelOptions:
        options = node.settings["model_options"]
        if not isinstance(options, Mapping):
            raise TypeError("模型节点 model_options 必须是对象")
        base = cast(dict[str, Any], thaw(options))
        api_mode = base.get("api_mode")
        declared_reasoning_format = isinstance(api_mode, dict) and "supports_reasoning" in api_mode
        if declared_reasoning_format and _reasoning_format_overrides_inherited_capability(node):
            del api_mode["model_info"]["supports_reasoning"]
        resolved = apply_model_metadata(base, model_name, owner_key=graph.owner_id)
        mode = parse_provider_api_mode(resolved)
        if declared_reasoning_format:
            resolved["api_mode"]["model_info"]["supports_reasoning"] = mode.model_info.supports_reasoning
        request = resolved.get("request_options", {})
        if not isinstance(request, dict):
            raise TypeError("request_options 必须是对象")
        parameter_keys = {}
        if "parameters" in request:
            parameters = request["parameters"]
            parameter_keys = _parameter_source_keys(node, parameters, mode.protocol)
            request["parameters"] = {wire: parameters[key] for wire, key in parameter_keys.items()}
            validate_configured_parameters(request["parameters"])
            validate_extra_body(request["parameters"], protocol=mode.protocol)
        if "default_headers" in request:
            request["default_headers"] = normalize_request_headers(request["default_headers"])
        if self._resolved_validator is None:
            self._resolved_validator = Draft202012Validator({
                "$ref": "#/$defs/resolvedModelOptions", "$defs": self._schema_provider()["$defs"],
            }, registry=Registry())
        try:
            self._resolved_validator.validate(resolved)
        except ValidationError as error:
            raise ValueError(f"模型选项校验失败: field={json_pointer(tuple(str(key) for key in error.absolute_path))}, rule={error.validator}") from error
        resolved["network"] = thaw(node.settings["network"])
        return _ModelOptions(resolved, mode.protocol, parameter_keys)

    def inspect_model_reference(self, graph: ConfigGraph, reference: ModelReferenceDTO) -> ConfigModelInspectionDTO:
        options, node, definition = self._resolve_model(graph, reference)
        return ConfigModelInspectionDTO(
            model_ref=reference, model=options.values["model"],
            **self._inspect_node(graph, node, options, config_ref=definition["config_ref"]),
        )

    def inspect_provider(self, graph: ConfigGraph, provider_id: str) -> ConfigProviderInspectionDTO:
        definition = self._provider_definition(graph, provider_id)
        node = graph.resolve_provider(provider_id)
        resolved = self._node_options(graph, node)
        return ConfigProviderInspectionDTO(provider_id=provider_id,
            **self._inspect_node(graph, node, resolved, config_ref=definition["config_ref"]))

    def inspect_plan_models(self, graph: ConfigGraph, plan_id: str) -> list[ConfigPlanModelOptionsDTO]:
        result = []
        for reference, _ in self.plan_members(self._workspace(graph), plan_id):
            options, node, _ = self._resolve_model(graph, reference)
            sources = {wire: graph.source_keys[node.origins.locate((*_REQUEST_PARAMETERS, key)).source_uri]
                       for wire, key in options.parameter_keys.items()}
            parameters = options.values.get("request_options", {}).get("parameters", {})
            result.append(ConfigPlanModelOptionsDTO(
                model_ref=reference, protocol=options.protocol, parameter_sources=sources,
                parameters=cast(dict[str, object], redact_source_payload(parameters, ("settings", *_REQUEST_PARAMETERS))),
            ))
        return result

    def _inspect_node(self, graph: ConfigGraph, node: ResolvedNode, model_options: _ModelOptions, *, config_ref: str) -> dict[str, Any]:
        resolved = model_options.values
        options = {key: value for key, value in resolved.items()
                   if key not in {"provider_id", "model_id", "model", "credential_source", "network", "proxy_environment", "proxy_routes", "auth_network", "auth_proxy_routes"}}
        protocol = model_options.protocol
        parameter_keys = model_options.parameter_keys
        origins: list[ConfigModelOptionOriginDTO] = []
        catalog = model_metadata(resolved["custom_llm_provider"], resolved["model"], owner_key=graph.owner_id) if "model" in resolved else None
        raw_mode = node.settings["model_options"]["api_mode"]
        derived_capability = "supports_reasoning" in raw_mode and (
            "supports_reasoning" not in raw_mode.get("model_info", {}) or _reasoning_format_overrides_inherited_capability(node)
        )

        def visit(value: object, path: tuple[str, ...]) -> None:
            if isinstance(value, dict) and value:
                for key, item in value.items():
                    visit(item, (*path, key))
                return
            source_path = (path[:2] + (parameter_keys[path[2]],) + path[3:]
                           if path[:2] == _REQUEST_PARAMETERS[1:] and len(path) >= 3 else path)
            if path == _REASONING_CAPABILITY[1:] and derived_capability:
                origins.append(ConfigModelOptionOriginDTO(path=json_pointer(path), source_key="api_mode.supports_reasoning",
                    definition="builtin", definition_path="/api_mode/supports_reasoning"))
                return
            try:
                origin = node.origins.locate(("model_options", *source_path))
            except KeyError:
                if path[:2] not in {("api_mode", "model_info"), ("api_mode", "supports_reasoning")}:
                    raise ValueError(f"模型选项缺少可核对来源: {json_pointer(path)}") from None
                automatic = bool(catalog) and (path[:2] == ("api_mode", "supports_reasoning") or len(path) == 3 and path[2] in catalog)
                origins.append(ConfigModelOptionOriginDTO(path=json_pointer(path), source_key="LiteLLM" if automatic else "builtin",
                    definition="catalog" if automatic else "builtin", definition_path=resolved["custom_llm_provider"] + "/" + resolved.get("model", "")))
            else:
                origins.append(ConfigModelOptionOriginDTO(path=json_pointer(path), source_key=graph.source_keys[origin.source_uri],
                    definition="node", node_id=origin.node_id, definition_path=origin.pointer))

        visit(options, ())
        options["endpoint"] = public_endpoint(options["endpoint"])
        chain = inspect_config_nodes(graph, node.chain)
        local = graph.local_settings(node)
        def public_settings(settings: Mapping[str, ConfigValue]) -> dict[str, Any]:
            selected = {key: thaw(value) for key, value in settings.items() if key in {"network", "model_options"}}
            return cast(dict[str, Any], redact_source_payload({"settings": selected})["settings"])

        inherited = public_settings(node.parent.settings) if node.parent is not None else {}
        inherited_request = inherited.get("model_options", {}).get("request_options", {})
        if node.parent is not None and "parameters" in inherited_request:
            parameters = inherited_request["parameters"]
            inherited_request["parameters"] = {
                wire: parameters[key] for wire, key in _parameter_source_keys(node.parent, parameters, protocol).items()
            }

        providers = self._workspace(graph)["llm"]["providers"]
        selected_count = 0
        for provider_id, provider in providers.items():
            selected_count += graph.resolve_provider(provider_id).node_id == node.node_id
            selected_count += sum(graph.resolve_model(provider_id, model_id).node_id == node.node_id
                                  for model_id in provider["models"])
        return {"config_ref": config_ref, "node_id": node.node_id, "chain": chain, "shared": selected_count > 1,
            "local_settings": public_settings(local), "inherited_settings": inherited,
            "options": redact_source_payload(options, ("settings", "model_options")), "origins": origins,
            "network": public_settings(node.settings)["network"],
            "catalog_url": None if resolved.get("auth") is not None else public_endpoint(str(model_catalog_url(resolved)))}

    def expand_model(self, model: Mapping[str, Any]) -> dict[str, Any]:
        """在已绑定的执行凭据作用域内展开单个已解析模型。"""
        return self._expand_model_credentials(dict(model))

    def _expand_model_credentials(self, model: dict[str, Any]) -> dict[str, Any]:
        api_key = model.get("api_key", "")
        if not isinstance(api_key, str):
            raise TypeError("Model api_key 必须是字符串")
        expanded = model.copy()
        if api_key.startswith("secret:"):
            expanded["credential_source"] = api_key
        elif api_key.startswith("${") and api_key.endswith("}"):
            expanded["credential_source"] = "env:" + api_key[2:-1]
        elif "auth" not in model and api_key == "" and "credential_source" not in model:
            expanded["credential_source"] = "none"
        prepared = self._secrets.get()
        if prepared is None:
            return expanded
        if api_key.startswith("secret:"):
            secret_id = api_key.removeprefix("secret:")
            if secret_id not in prepared:
                raise ValueError(f"模型所需命名密钥未准备: {secret_id}")
            expanded["api_key"] = prepared[secret_id].value.get_secret_value()
        elif api_key.startswith("${") and api_key.endswith("}"):
            var_name = api_key[2:-1]
            env_value = os.environ.get(var_name)
            if env_value is None:
                raise ValueError(f"环境变量 {var_name} 未设置")
            expanded["api_key"] = env_value
        from app.runtime.network_proxy import ProxyRoutes

        for network_key, routes_key in (("network", "proxy_routes"), ("auth_network", "auth_proxy_routes")):
            if network_key not in model:
                continue
            proxy = NetworkSettings.model_validate(model[network_key]).proxy
            password = None
            if isinstance(proxy, ExplicitProxy) and proxy.auth is not None:
                secret_id = proxy.auth.password.removeprefix("secret:")
                if secret_id not in prepared:
                    raise ValueError(f"代理所需命名密钥未准备: {secret_id}")
                password = prepared[secret_id].value.get_secret_value()
            expanded[routes_key] = ProxyRoutes.from_configuration(proxy, environment=model["proxy_environment"], password=password)
        return expanded


__all__ = ["LlmResolution"]
