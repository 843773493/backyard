"""Provider 本地校验与按需模型构造，普通列表不加载 Agent 图或模型 SDK。"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from hashlib import sha256
from typing import TYPE_CHECKING, Any

import httpx

from app.agents.provider_api_mode import ProviderApiMode, parse_provider_api_mode
from app.agents.providers.request_parameters import (
    merge_request_parameters,
    normalize_request_headers,
    normalize_request_parameters,
    output_token_reservation,
    validate_configured_parameters,
)
from app.core.execution_identity import get_current_gateway_id
from app.core.failures import (
    execution_failure_message,
    public_failure_message,
    report_failure,
)
from app.core.path_utils import get_workspace_id
from app.domain.context_compaction import ModelCapacity
from app.domain.itemized.identity.model_source import ModelSource

if TYPE_CHECKING:
    from langchain_core.messages import BaseMessage

    from app.agents.sealed_assembly_dispatch import ProviderInvocationPurpose
    from app.services.infrastructure.compaction_policy.models import EndpointIdentity


PROVIDER_REQUEST_OPTION_KEYS = {"parameters", "default_headers"}


def encode_responses_payload(
    messages: Sequence[BaseMessage], parameters: dict[str, Any],
) -> dict[str, Any]:
    """只在构造 Responses 请求时加载官方编码器，不在按其他协议执行或读取配置时预载。"""
    from langchain_openai.chat_models.base import _construct_responses_api_payload

    if parameters.get("stop") is not None:
        raise ValueError("Responses API 不支持 stop 参数")
    # 历史已按目标能力和来源完成投影。store 只控制服务端存储，
    # 不让 SDK 再按 store=False 丢弃可重放的摘要。
    store = parameters.pop("store", None) if messages else None
    body = _construct_responses_api_payload(messages, parameters)
    if store is not None:
        body["store"] = store
    return body


def provider_model_capacity(
    provider: dict[str, Any], *, request_parameters: Mapping[str, object] | None = None,
) -> ModelCapacity:
    """只读已解析模型；传入最终参数时，R 完全以该次覆盖后的参数为准。"""
    mode = parse_provider_api_mode(provider)
    parameters = (
        _get_provider_request_options(provider, api_mode=mode)["parameters"]
        if request_parameters is None
        else normalize_request_parameters(request_parameters, protocol=mode.protocol)
    )
    return ModelCapacity(
        max_input_tokens=mode.model_info.max_input_tokens,
        context_window=mode.model_info.context_window,
        output_reservation_tokens=output_token_reservation(parameters, protocol=mode.protocol),
    )


def validate_provider_configuration(
    provider: dict[str, Any],
) -> tuple[ProviderApiMode, dict[str, Any]]:
    """列表与执行共用本地配置和凭据校验，不导入或构造模型 SDK。"""
    api_mode = parse_provider_api_mode(provider)
    custom_llm_provider = provider.get("custom_llm_provider")
    if not isinstance(custom_llm_provider, str) or not custom_llm_provider:
        raise ValueError(
            f"模型 {provider.get('provider_id')!r}/{provider.get('model_id')!r} "
            "缺少 custom_llm_provider 配置"
        )

    if custom_llm_provider == "chatgpt":
        from app.runtime.chatgpt_auth import (
            is_chatgpt_oauth_provider,
        )

        if not is_chatgpt_oauth_provider(provider):
            raise ValueError(
                "ChatGPT provider 必须配置 auth.type='oauth' 和 "
                "auth.method='chatgpt'"
            )
        if api_mode.protocol != "responses":
            raise ValueError(
                "ChatGPT OAuth provider 必须配置 api_mode.protocol='responses'"
            )
        if not api_mode.streaming:
            raise ValueError("ChatGPT OAuth 当前仅支持流式请求，不能以聚合流代替非流式调用")
    elif api_mode.protocol == "anthropic_messages" and custom_llm_provider != "anthropic":
        raise ValueError(
            "Anthropic Messages provider 必须配置 "
            "custom_llm_provider='anthropic'"
        )

    return api_mode, _get_provider_request_options(provider, api_mode=api_mode)


def build_model_from_provider(
    provider: dict[str, Any],
    request_overrides: Mapping[str, Any],
    *,
    prompt_cache_key: str | None = None,
    invocation_purpose: ProviderInvocationPurpose = "agent",
    gateway_id: str | None = None,
) -> Any:
    """从 provider 构建模型；SDK 初始化与构造错误只在执行入口报告。"""
    if isinstance(provider.get("api_key"), str) and provider["api_key"].startswith(("secret:", "${")):
        raise ValueError("模型凭据引用尚未解析，不能把引用作为 API Key 发送")
    api_mode, request_options = validate_provider_configuration(provider)
    from app.runtime.litellm_runtime import validate_reasoning_effort_supported

    parameters = merge_request_parameters(
        request_options["parameters"],
        request_overrides,
        protocol=api_mode.protocol,
    )
    chatgpt_account = None
    if provider["custom_llm_provider"] == "chatgpt":
        from app.runtime.chatgpt_auth import (
            bind_chatgpt_account,
            ensure_litellm_chatgpt_model_capabilities,
            resolve_chatgpt_auth_files,
        )

        chatgpt_account = bind_chatgpt_account(resolve_chatgpt_auth_files(provider), routes=provider["auth_proxy_routes"])
        ensure_litellm_chatgpt_model_capabilities(provider["model"])

    validate_reasoning_effort_supported(
        model=provider["model"], custom_llm_provider=provider["custom_llm_provider"], parameters=parameters,
    )
    if api_mode.protocol == "responses":
        from app.agents.providers.openai_responses import build_openai_responses_model

        model = build_openai_responses_model(
            provider=provider,
            request_parameters=parameters,
            extra_headers=request_options["default_headers"],
            prompt_cache_key=prompt_cache_key,
            invocation_purpose=invocation_purpose,
            chatgpt_account=chatgpt_account,
        )
    else:
        from app.agents.providers.litellm_chat import build_litellm_chat_model

        model = build_litellm_chat_model(
            provider=provider,
            request_parameters=parameters,
            extra_headers=request_options["default_headers"],
            prompt_cache_key=prompt_cache_key,
            invocation_purpose=invocation_purpose,
        )
    authentication = _authentication_identity(provider, chatgpt_account.account_id if chatgpt_account else None)
    from app.services.infrastructure.provider_usage.capture import UsageTarget
    model._usage_target = UsageTarget.resolve(provider, invocation_purpose)
    model.cooldown_identity = _cooldown_identity(provider, api_mode, authentication)
    source_gateway = gateway_id or get_current_gateway_id()
    if source_gateway and authentication and provider.get("endpoint"):
        endpoint = httpx.URL(provider["endpoint"])
        # TODO: 明确带 userinfo／query 的来源身份合同后接入；当前明确记录来源未知，禁止私有块回放。
        if not endpoint.userinfo and not endpoint.query:
            model.model_source = ModelSource(
                gateway_id=source_gateway, workspace_id=get_workspace_id(),
                provider_id=provider["provider_id"], model_id=provider["model_id"],
                protocol=api_mode.protocol, endpoint=str(endpoint).rstrip("/"),
                model=provider["model"], authentication=authentication,
            )
    model.profile = {
        **(model.profile or {}),
        "image_inputs": api_mode.model_info.supports_vision,
        "audio_inputs": api_mode.model_info.supports_audio_input,
        "video_inputs": api_mode.model_info.supports_video_input,
        **{
            name: capacity for name, capacity in (
                ("max_input_tokens", api_mode.model_info.max_input_tokens),
                ("context_window", api_mode.model_info.context_window),
            ) if capacity is not None
        },
    }
    if invocation_purpose == "composer_prediction":
        model.cache = False
    endpoint = compaction_endpoint(provider, invocation_purpose=invocation_purpose)
    model.compaction_endpoint = None if endpoint is None else endpoint.model_dump(exclude_none=True)
    return model


def _authentication_identity(provider: Mapping[str, Any], account_id: str | None) -> str | None:
    if provider["custom_llm_provider"] == "chatgpt":
        return f"oauth:chatgpt:{account_id}" if account_id else None
    return provider.get("credential_source")


def read_candidate_cooldown_identities(providers: Sequence[dict[str, Any]]) -> list[str] | None:
    """读取与正式模型相同的身份；认证未知时交正式装配处理。"""
    from app.runtime.chatgpt_auth import (
        read_ready_chatgpt_account,
        resolve_chatgpt_auth_files,
    )

    identities = []
    for provider in providers:
        api_mode, _ = validate_provider_configuration(provider)
        account_id = None
        if provider["custom_llm_provider"] == "chatgpt":
            account_id = read_ready_chatgpt_account(resolve_chatgpt_auth_files(provider))
            if account_id is None:
                return None
        identities.append(_cooldown_identity(provider, api_mode, _authentication_identity(provider, account_id)))
    return identities


def read_candidate_chatgpt_accounts(providers: Sequence[dict[str, Any]]) -> tuple[str | None, ...]:
    """按模型方案顺序读取 OAuth 运行代身份，候选错误由正式装配处理。"""
    from app.runtime.chatgpt_auth import (
        installed_chatgpt_account,
        resolve_chatgpt_auth_files,
    )

    accounts = []
    for provider in providers:
        if provider.get("custom_llm_provider") != "chatgpt":
            continue
        try:
            validate_provider_configuration(provider)
            account_id = installed_chatgpt_account(resolve_chatgpt_auth_files(provider))
        except (OSError, RuntimeError, TypeError, ValueError):
            account_id = None
        accounts.append(account_id)
    return tuple(accounts)


def _cooldown_identity(
    provider: Mapping[str, Any], api_mode: ProviderApiMode, authentication: str | None,
) -> str:
    proxy = provider.get("proxy_routes")
    auth_proxy = provider.get("auth_proxy_routes")
    return sha256(json.dumps((
        provider["provider_id"], provider["model_id"], provider["model"], provider.get("endpoint"),
        provider["custom_llm_provider"], api_mode.protocol, provider.get("api_key"), authentication,
        proxy.revision if proxy is not None else None, auth_proxy.revision if auth_proxy is not None else None,
    )).encode()).hexdigest()


def compaction_endpoint(provider: Mapping[str, Any], *, invocation_purpose: str = "agent") -> EndpointIdentity | None:
    """从已经解析的实际配置生成稳定身份；设置读取不构造模型 SDK。"""
    from app.services.infrastructure.compaction_policy.models import (
        EndpointIdentity,
        stable_digest,
    )

    if not provider.get("endpoint"):
        return None
    endpoint = httpx.URL(provider["endpoint"])
    if endpoint.userinfo or endpoint.query or endpoint.fragment:
        return None
    mode = parse_provider_api_mode(provider)
    parameters = provider.get("request_options", {}).get("parameters", {})
    return EndpointIdentity.from_api_base(
        provider_id=provider["provider_id"], model_id=provider["model_id"],
        protocol=mode.protocol, api_base=provider["endpoint"],
        capability_generation=stable_digest("compaction-capabilities:v1", {
            "mode": asdict(mode), "model": provider["model"],
            "parameters": normalize_request_parameters(parameters, protocol=mode.protocol),
        }),
        prompt_contract_version="context-compaction-v1" if invocation_purpose == "compaction" else "itemized-context-provider:v7",
    )


def provider_configuration_error(
    provider: dict[str, Any],
) -> str | None:
    """返回本地配置及必要凭据错误；SDK 可构造性留到实际执行时校验。"""
    try:
        validate_provider_configuration(provider)
        if provider["custom_llm_provider"] == "chatgpt":
            from app.runtime.chatgpt_auth import (
                ensure_chatgpt_oauth_ready,
                resolve_chatgpt_auth_files,
            )

            ensure_chatgpt_oauth_ready(resolve_chatgpt_auth_files(provider))
    except Exception as error:  # noqa: BLE001 - 配置错误需要逐 provider 隔离展示
        return provider_build_failure(provider, error)
    return None


def provider_build_failure(provider: Mapping[str, object], error: Exception) -> str:
    """原生错误先分离诊断，再由列表或首选模型入口发布，保留业务拒绝说明。"""
    if (message := public_failure_message(error)) is not None:
        return message
    error.add_note(f"模型配置构建失败: provider_id={provider.get('provider_id')}, model_id={provider.get('model_id')}")
    return report_failure(error, detail=execution_failure_message(error) or type(error).__name__)


def _get_provider_request_options(
    provider: dict[str, Any], *, api_mode: ProviderApiMode,
) -> dict[str, Any]:
    """读取 provider 级请求选项，并在拼错字段时直接报错。"""
    request_options = provider.get("request_options") or {}
    if not isinstance(request_options, dict):
        raise TypeError("provider.request_options 必须是对象")

    unknown_keys = sorted(set(request_options) - PROVIDER_REQUEST_OPTION_KEYS)
    if unknown_keys:
        raise ValueError(f"provider.request_options 包含不支持的字段: {', '.join(unknown_keys)}")

    parameters = request_options.get("parameters", {})
    if not isinstance(parameters, dict):
        raise TypeError("provider.request_options.parameters 必须是对象")
    parameters = normalize_request_parameters(parameters, protocol=api_mode.protocol)
    validate_configured_parameters(parameters)
    default_headers = request_options.get("default_headers") or {}
    if not isinstance(default_headers, dict):
        raise TypeError("provider.request_options.default_headers 必须是对象")
    normalized_headers = normalize_request_headers(default_headers)
    return {
        "parameters": parameters,
        "default_headers": normalized_headers,
    }


