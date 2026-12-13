"""请求参数按层归一；SDK 正式字段与扩展正文不允许互相覆盖。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, get_args

from app.agents.provider_api_mode import ApiProtocol
from app.domain.reasoning_effort import REASONING_EFFORTS

# 认证与本地传输只属于连接本身，不进入 request hash；其余真实语义参数
# （含 model_kwargs 展开的 temperature/max_tokens/extra_body 等）必须参与。
WIRE_EXCLUDED_KEYS = frozenset(
    {
        "api_key",
        "api_base",
        "organization",
        "extra_headers",
        "timeout",
        # LiteLLM 内部路由键：真实 HTTP body 中不存在，归 profile，不进 wire。
        "custom_llm_provider",
        "base_model",
    }
)

# 这些字段由连接、封存正文或执行生命周期持有，不是模型采样参数。
CONFIGURATION_OWNED_PARAMETERS = frozenset({
    "model", "messages", "input", "instructions", "tools", "functions",
    "api_key", "api_base", "base_url", "base_model", "custom_llm_provider",
    "organization", "api_version", "deployment_id", "headers", "extra_headers",
    "default_headers", "timeout", "request_timeout", "max_retries", "num_retries",
    "stream", "stream_options", "include", "store", "previous_response_id",
    "prompt", "client", "async_client", "litellm_session_id",
})

OUTPUT_LENGTH_PARAMETERS = frozenset({"max_tokens", "max_output_tokens", "max_completion_tokens"})


def request_parameter_key(key: str, *, protocol: ApiProtocol) -> str:
    if protocol == "responses":
        return "max_output_tokens" if key in OUTPUT_LENGTH_PARAMETERS else key
    return "max_tokens" if key == "max_output_tokens" else key


REQUEST_PARAMETER_PROTOCOL_ALIASES = {
    protocol: {key: wire_key for key in sorted(OUTPUT_LENGTH_PARAMETERS)
               if (wire_key := request_parameter_key(key, protocol=protocol)) != key}
    for protocol in get_args(ApiProtocol)
}


def normalize_request_parameters(
    parameters: Mapping[str, Any], *, protocol: ApiProtocol,
) -> dict[str, Any]:
    """同一层先映射已有输出长度别名，再检查歧义；null 留给最终合并。"""
    result: dict[str, Any] = {}
    for key, value in parameters.items():
        canonical = request_parameter_key(key, protocol=protocol)
        if canonical in result:
            previous = next(name for name in parameters if request_parameter_key(name, protocol=protocol) == canonical)
            raise ValueError(f"请求参数别名重复: {previous} 与 {key}")
        result[canonical] = value
    return result


def output_token_reservation(parameters: Mapping[str, object], *, protocol: ApiProtocol) -> int | None:
    """输出预算只取真实请求中的非空长度，别名与冲突沿同一参数合同处理。"""
    normalized = normalize_request_parameters(parameters, protocol=protocol)
    fields = ("max_output_tokens",) if protocol == "responses" else ("max_tokens", "max_completion_tokens")
    configured = [normalized[field] for field in fields if normalized.get(field) is not None]
    if len(configured) > 1:
        raise ValueError("输出预留存在多个非空长度参数，不能确定本次真实输出预算")
    return configured[0] if configured else None


def merge_request_parameter_layers(
    *layers: Mapping[str, Any], protocol: ApiProtocol,
) -> dict[str, Any]:
    """按最终协议的参数身份逐层替换，保留显式 null。"""
    result: dict[str, Any] = {}
    for layer in layers:
        result.update(normalize_request_parameters(layer, protocol=protocol))
    return result


def merge_request_parameters(
    *layers: Mapping[str, Any], protocol: ApiProtocol,
) -> dict[str, Any]:
    """按同一最终协议合并所有层，发送时省略 null。"""
    values = merge_request_parameter_layers(*layers, protocol=protocol)
    validate_semantic_parameters(values)
    validate_extra_body(values, protocol=protocol)
    output_token_reservation(values, protocol=protocol)
    return {key: value for key, value in values.items() if value is not None}


def normalize_request_headers(headers: Mapping[str, object]) -> dict[str, str]:
    """同层大小写重复直接拒绝，跨层按同一 HTTP 名称覆盖。"""
    result: dict[str, str] = {}
    for name, value in headers.items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise TypeError("request_options.default_headers 必须是字符串映射")
        folded = name.casefold()
        if folded in result:
            raise ValueError(f"request_options.default_headers 大小写重复: {name}")
        if folded in {"authorization", "proxy-authorization", "api-key", "x-api-key"}:
            raise ValueError(f"request_options.default_headers 不能提供认证凭据: {name}")
        result[folded] = value
    return result


def validate_configured_parameters(parameters: Mapping[str, Any]) -> None:
    """纯本地预检不加载模型 SDK，也不解析凭据。"""
    forbidden = sorted(parameters.keys() & CONFIGURATION_OWNED_PARAMETERS)
    if forbidden:
        raise ValueError("request_options.parameters 不允许覆盖: " + ", ".join(forbidden))
    validate_semantic_parameters(parameters)
    extra = parameters.get("extra_body")
    if extra is not None and not isinstance(extra, Mapping):
        raise TypeError("request_options.parameters.extra_body 必须是对象")
    if isinstance(extra, Mapping):
        forbidden = sorted(extra.keys() & CONFIGURATION_OWNED_PARAMETERS)
        if forbidden:
            raise ValueError("request_options.parameters.extra_body 不允许覆盖: " + ", ".join(forbidden))


def validate_semantic_parameters(parameters: Mapping[str, Any]) -> None:
    """统一语义参数只允许一个思考强度键；协议专属字段不得与它并存。"""
    effort = parameters.get("reasoning_effort")
    if effort is None:
        return
    if not isinstance(effort, str) or effort not in REASONING_EFFORTS:
        raise ValueError(
            "request_options.parameters.reasoning_effort 必须是以下之一: "
            + ", ".join(REASONING_EFFORTS)
        )
    conflicts = sorted(key for key in ("reasoning", "thinking") if parameters.get(key) is not None)
    if conflicts:
        raise ValueError(
            "reasoning_effort 不能与协议专属思考参数同时配置: " + ", ".join(conflicts)
        )


def formal_request_parameter_names(protocol: ApiProtocol) -> set[str]:
    """迁移和运行时校验复用 SDK 的正式字段，不维护第二套参数清单。"""
    from app.runtime.litellm_runtime import _import_litellm

    # 本地字段校验只读 SDK 声明，不启动模型目录刷新或等待其网络结果。
    litellm = _import_litellm()

    if protocol == "responses":
        # LangChain 在 LiteLLM 之前消费的 Responses 编码参数。
        return set(litellm.types.llms.openai.ResponsesAPIRequestParams.__annotations__) | {
            "reasoning_effort", "verbosity", "response_format", "strict", "text_format",
        }
    return set(litellm.OPENAI_CHAT_COMPLETION_PARAMS)


def validate_extra_body(parameters: Mapping[str, Any], *, protocol: ApiProtocol) -> None:
    """复用当前 SDK 的正式参数声明，不维护另一套厂商参数注册表。"""
    extra = parameters.get("extra_body")
    if extra is None:
        return
    if not isinstance(extra, Mapping):
        raise TypeError("request_options.parameters.extra_body 必须是对象")
    formal = formal_request_parameter_names(protocol)
    conflicts = sorted(extra.keys() & (formal | CONFIGURATION_OWNED_PARAMETERS | OUTPUT_LENGTH_PARAMETERS | parameters.keys()))
    if conflicts:
        raise ValueError(
            "request_options.parameters.extra_body 重复正式参数，请改用 parameters: "
            + ", ".join(conflicts)
        )
