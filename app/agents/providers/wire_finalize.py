"""真实 Provider wire 的唯一纯 finalize 转换与 profile/params 提取。

本模块是请求编码面的唯一 owner：Chat Completions 与 Responses 的最终发送体、
profile 身份和可哈希参数只在这里构造一次。它不读取 storage、不导入动态模型或
容器，也不实现 ToolSet 投影；调用方（Saver 编排与 provider adapter）必须传入
同一份 sealed tools 与已冻结参数，保证封存与发送使用同一转换。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from langchain_core.messages import BaseMessage

from app.agents.provider_capabilities import (
    ProviderCapability,
    detect_wire_input_capabilities,
)
from app.agents.providers.chat_history_projection import finalize_chat_messages
from app.agents.providers.request_parameters import (
    WIRE_EXCLUDED_KEYS,
    merge_request_parameters,
)
from app.agents.providers.request_validation import (
    reject_sealed_overrides,
    validate_provider_system_scope,
)
from app.domain.itemized.hashing import (
    canonical_json_bytes,
    extend_frozen_history,
    is_frozen_json_container,
    prepend_frozen_history,
)
from app.domain.itemized.identity.model_source import ModelSource

# 最终 wire 转换算法身份独立于 provider/model/capability profile。
WIRE_PROJECTOR_ID = "itemized-context-provider"
WIRE_PROJECTOR_VERSION = "v9"

# 封存正文的 wire 字段只能来自 Saver 已投影结果；模型实例参数携带这些字段
# 必须显式拒绝，避免出现“发送一份、哈希另一份”。
CHAT_SEALED_KEYS = frozenset({"messages", "tools"})
# Responses 边界与迁移前 native 绑定校验（已物理下线）的 forbidden 集合逐字
# 一致：input/tools/include/store 由封存投影显式传入并按 §2.2 覆盖参数
# （native 覆盖 parameters），因此不能拒绝 LangChain bind_tools 经 kwargs
# 转发的 tools；其余指令位置仍必须拒绝，不能放宽。
RESPONSES_SEALED_KEYS = frozenset({
    "input", "messages", "instructions", "previous_response_id", "prompt",
})


@dataclass(frozen=True, slots=True)
class ChatWireProfile:
    """Chat Completions 请求的能力与身份事实；由模型实例冻结后进入 provider_version。"""

    provider_id: str | None
    custom_llm_provider: str
    model: str
    reasoning_content_replay: bool = False
    thinking_blocks_replay: bool = False
    redacted_thinking_replay: bool = False
    image_input_replay: bool = False
    streaming: bool = True
    model_source: ModelSource | None = None
    audio_input_replay: bool = False

    def replay_capabilities(self) -> frozenset[str]:
        return frozenset(name for name, enabled in (
            ("reasoning_content_replay", self.reasoning_content_replay),
            ("thinking_blocks", self.thinking_blocks_replay),
            ("encrypted_reasoning_replay", self.redacted_thinking_replay),
        ) if enabled)

    def capabilities(self) -> dict[str, bool]:
        return {
            "reasoning_content_replay": self.reasoning_content_replay,
            "thinking_blocks_replay": self.thinking_blocks_replay,
            "redacted_thinking_replay": self.redacted_thinking_replay,
            "image_input_replay": self.image_input_replay,
            **({"audio_input_replay": True} if self.audio_input_replay else {}),
            "streaming": self.streaming,
        }

    def identity(self) -> str:
        return wire_profile_identity(
            protocol="anthropic_messages" if self.custom_llm_provider == "anthropic" else "chat_completions",
            provider_id=self.provider_id,
            custom_llm_provider=self.custom_llm_provider,
            model=self.model,
            capabilities=self.capabilities(),
            model_source=self.model_source,
        )


@dataclass(frozen=True, slots=True)
class ResponsesWireProfile:
    """Responses API 请求的能力与身份事实；include/store 是真实 payload 语义。"""

    provider_id: str | None
    custom_llm_provider: str
    model: str
    include: tuple[str, ...] = ()
    store: bool = False
    reasoning_items_summary_replay: bool = False
    reasoning_items_encrypted_replay: bool = False
    image_input_replay: bool = False
    streaming: bool = True
    model_source: ModelSource | None = None

    def replay_capabilities(self) -> frozenset[str]:
        return frozenset(name for name, enabled in (
            ("reasoning_items", self.reasoning_items_summary_replay or self.reasoning_items_encrypted_replay),
            ("reasoning_summary", self.reasoning_items_summary_replay),
            ("encrypted_reasoning_replay", self.reasoning_items_encrypted_replay),
            ("image_input", self.image_input_replay),
        ) if enabled)

    def capabilities(self) -> dict[str, bool]:
        return {
            "store": self.store,
            "reasoning_items_summary_replay": self.reasoning_items_summary_replay,
            "reasoning_items_encrypted_replay": self.reasoning_items_encrypted_replay,
            "image_input_replay": self.image_input_replay,
            "streaming": self.streaming,
            **{f"include:{value}": True for value in self.include},
        }

    def identity(self) -> str:
        identity = wire_profile_identity(
            protocol="responses",
            provider_id=self.provider_id,
            custom_llm_provider=self.custom_llm_provider,
            model=self.model,
            capabilities=self.capabilities(),
            model_source=self.model_source,
        )
        if self.custom_llm_provider == "chatgpt":
            # 只有 Codex 正文换了前缀布局；已有会话沿 Provider 重投影切换 epoch。
            return f"{identity}|instructions=developer:v1"
        return identity


def wire_profile_identity(
    *,
    protocol: str,
    provider_id: str | None,
    custom_llm_provider: str,
    model: str,
    capabilities: Mapping[str, bool],
    model_source: ModelSource | None = None,
) -> str:
    """profile 字符串：只标识 provider/model 能力身份，不代表投影算法版本。"""
    if not protocol or not model:
        raise ValueError("provider wire profile 缺少 protocol/model")
    flags = ",".join(
        f"{name}=1" for name, enabled in sorted(capabilities.items()) if enabled
    )
    return (
        f"{protocol}|"
        f"provider={provider_id or ''}|custom={custom_llm_provider}"
        f"|model={model}|caps={flags}"
        f"|source={canonical_json_bytes(model_source.to_dict()).decode('utf-8') if model_source is not None else 'unknown'}"
    )


def provider_wire_params(params: Mapping[str, Any]) -> dict[str, Any]:
    """从实际发送参数归一：None 省略，认证/传输键剔除，其余真实语义参数保留。"""
    return {
        key: value
        for key, value in params.items()
        if value is not None and key not in WIRE_EXCLUDED_KEYS
    }


@dataclass(frozen=True, slots=True, init=False)
class ProjectedHistory:
    """已按目标转换的冻结元素。范围校验和媒体能力只随相同元素沿直接前驱延续。"""

    items: list[dict]
    sent: frozenset[ProviderCapability]

    def __init__(self, additions: Sequence[object], previous: ProjectedHistory | None) -> None:
        items = extend_frozen_history(previous.items if previous else None, additions)
        delta = {"input": items[len(previous.items):] if previous else items}
        validate_provider_system_scope(delta)
        sent = detect_wire_input_capabilities(delta)
        object.__setattr__(self, "items", items)
        object.__setattr__(self, "sent", sent | previous.sent if previous else sent)


def _wire_tools(tools: Sequence[Mapping[str, Any]], history: object, provider: str) -> Sequence[Mapping[str, Any]]:
    # 直接发送的投影保留同一份冻结工具。Anthropic 仍需重组正文，沿用可写副本。
    if isinstance(history, ProjectedHistory) and provider != "anthropic" and is_frozen_json_container(tools):
        return tools
    return [dict(tool) for tool in tools]


def finalize_chat_wire(
    *,
    messages: Sequence[Mapping[str, Any]] | ProjectedHistory,
    tools: Sequence[Mapping[str, Any]] | None,
    params: Mapping[str, Any],
    custom_llm_provider: str,
    allow_reasoning_params: bool = False,
) -> dict[str, Any]:
    """Chat Completions 最终 wire：真实消息、sealed tools 与剩余请求参数。"""
    reject_sealed_overrides(params, CHAT_SEALED_KEYS, protocol="Chat Completions")
    payload: dict[str, Any] = {"messages": messages if isinstance(messages, ProjectedHistory) else list(messages)}
    if tools is not None:
        payload["tools"] = _wire_tools(tools, messages, custom_llm_provider)
    payload.update(params)
    if isinstance(messages, ProjectedHistory):
        validate_provider_system_scope(params)
        payload["messages"] = messages.items
    else:
        validate_provider_system_scope(payload)
    if custom_llm_provider == "anthropic":
        from app.runtime.litellm_runtime import anthropic_request_body

        if isinstance(messages, ProjectedHistory):
            payload["messages"] = list(messages.items)
        return anthropic_request_body(payload, allow_reasoning_params=allow_reasoning_params)
    return payload


def _ordered_fields(value: Mapping, fields: tuple[str, ...]) -> bool:
    # SDK 按插入顺序编码，键集合相同但顺序不同也要按协议顺序重排。
    return len(value) <= len(fields) and tuple(value) == tuple(key for key in fields if key in value)


def project_responses_items(items: Sequence[object], *, custom_llm_provider: str) -> list[object]:
    """按原顺序转换当前批次。已符合协议的冻结推理项与原生诊断共享正文。"""
    projected = list(items)
    chatgpt = custom_llm_provider == "chatgpt"
    reasoning_fields = ("type", "summary", "encrypted_content")
    summary_fields = ("type", "text")
    for position, item in enumerate(items):
        if not isinstance(item, Mapping) or item.get("type") != "reasoning":
            if chatgpt and isinstance(item, dict) and item.get("role") == "system":
                projected[position] = {**item, "role": "developer"}
            continue
        # 本地流式载体的 reasoning 文本及服务端字段只留在历史，
        # 不属于 Responses 可重放输入；封存与常规继续必须发送同一形状。
        summary = item.get("summary")
        if (is_frozen_json_container(item) and _ordered_fields(item, reasoning_fields)
                and (not isinstance(summary, list) or all(
                    isinstance(part, Mapping) and _ordered_fields(part, summary_fields) for part in summary
                ))):
            continue
        reasoning = {key: item[key] for key in reasoning_fields if key in item}
        if isinstance(summary, list):
            # 请求摘要片段只接受 type 和 text，流式拼接位置由列表顺序表达。
            reasoning["summary"] = [
                {key: part[key] for key in summary_fields if key in part} if isinstance(part, Mapping) else part
                for part in summary
            ]
        projected[position] = reasoning
    return projected


def _prepend_chatgpt_instructions(body: dict[str, Any]) -> None:
    """LiteLLM 默认说明可由环境改变，须在每次组装时核对。"""
    from app.runtime.litellm_runtime import chatgpt_default_instructions

    instructions = body.get("instructions", "")
    if not isinstance(instructions, str):
        raise TypeError("Responses instructions 必须是字符串")
    default = chatgpt_default_instructions()
    preamble = instructions if default in instructions else "\n\n".join(filter(None, (default, instructions)))
    header = {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": preamble}]}
    items = body["input"]
    if isinstance(items, ProjectedHistory):
        validate_provider_system_scope({"input": [header]})
        body["input"] = prepend_frozen_history(header, items.items)
    else:
        body["input"] = [header, *items]
    body["instructions"] = ""


def finalize_responses_body(
    payload: Mapping[str, Any],
    *,
    messages: Sequence[BaseMessage] | None = None,
    custom_llm_provider: str = "",
) -> dict[str, Any]:
    """Responses 最终正文：封存与发送共用 SDK 参数映射及正文清洗。

    SDK 负责 response_format→text.format、tool_choice、reasoning、verbosity
    与显式输出参数的映射；复制参数后调用，避免 SDK 原地修改冻结的输入。
    Saver 提供的 input/tools 直接用于最终协议投影，无需用 SDK 重建；
    非 Agent 调用显式传入历史消息，继续使用原 SDK 输入与工具构造。
    """
    from app.runtime.provider_model import encode_responses_payload

    params = dict(payload)
    sealed_fields = (
        {key: params.pop(key) for key in ("input", "tools") if key in params}
        if messages is None
        else {}
    )
    params = deepcopy(params)
    extra_body = params.pop("extra_body", None)
    temperature = params.get("temperature")
    body = encode_responses_payload(
        messages if messages is not None else (), params
    )
    if temperature is not None and "temperature" not in body:
        raise ValueError("当前 Responses 模型与推理设置不支持显式 temperature")
    if messages is None:
        body.pop("input")
        body.update(sealed_fields)
    items = body.get("input")
    if isinstance(items, list):
        body["input"] = project_responses_items(items, custom_llm_provider=custom_llm_provider)
    if custom_llm_provider == "chatgpt":
        _prepend_chatgpt_instructions(body)
    elif isinstance(items, ProjectedHistory):
        body["input"] = items.items
    if isinstance(items, ProjectedHistory):
        validate_provider_system_scope({key: value for key, value in body.items() if key != "input"})
    else:
        validate_provider_system_scope(body)
    if extra_body is not None:
        body["extra_body"] = extra_body
    return body


def finalize_responses_wire(
    *,
    input_items: Sequence[object] | ProjectedHistory,
    tools: Sequence[Mapping[str, Any]] | None,
    params: Mapping[str, Any],
    include: Sequence[str],
    store: bool,
    instructions: str | None = None,
    custom_llm_provider: str = "",
) -> dict[str, Any]:
    """Responses 最终 wire：input/tools/include/store 与真实语义参数合并。

    SDK 参数映射、reasoning 输入投影和 Codex 指令的位置由同一转换确定。
    """
    reject_sealed_overrides(params, RESPONSES_SEALED_KEYS, protocol="Responses")
    payload: dict[str, Any] = {
        **params,
        "input": input_items if isinstance(input_items, ProjectedHistory) else list(input_items),
        "include": list(include),
        "store": store,
    }
    if tools is not None:
        payload["tools"] = _wire_tools(tools, input_items, custom_llm_provider)
    if instructions is not None:
        payload["instructions"] = instructions
    body = finalize_responses_body(
        payload,
        custom_llm_provider=custom_llm_provider,
    )
    body.update(body.pop("extra_body", {}))
    return body


def finalize_provider_wire(
    *,
    messages: Sequence[BaseMessage],
    tools: Sequence[Mapping[str, Any]],
    native_request: Mapping[str, Any] | None,
    profile: ChatWireProfile | ResponsesWireProfile,
    params: Mapping[str, Any],
    omitted_required: set[ProviderCapability] | None = None,
    chat_messages: Sequence[Mapping[str, Any]] | ProjectedHistory | None = None,
) -> dict[str, Any]:
    """消费 Saver 已解析的投影与纯值配置，生成完整实际 wire 正文。

    ToolSetRef 编码由原 bridge 完成；这里不读取 plan/storage，也不接收模型实例。
    None/空工具清单按真实 LangChain 调用行为省略，避免封存额外的 tools=[]。
    """
    if isinstance(profile, ChatWireProfile):
        if native_request is not None:
            raise ValueError("source-mismatch: Chat wire 不接受 Responses input")
        return finalize_chat_wire(
            messages=chat_messages if chat_messages is not None else finalize_chat_messages(
                messages, profile=profile, omitted_required=omitted_required,
            ),
            tools=tools or None,
            params=params,
            custom_llm_provider=profile.custom_llm_provider,
            allow_reasoning_params=profile.thinking_blocks_replay,
        )
    if not isinstance(profile, ResponsesWireProfile):
        raise TypeError("source-mismatch: Provider wire 需要纯值 profile")
    if not isinstance(native_request, Mapping):
        raise TypeError("source-mismatch: Responses wire 缺少 sealed native request")
    if "input" not in native_request or "tools" not in native_request:
        raise TypeError("source-mismatch: native request 缺少 input/tools")
    return finalize_responses_wire(
        input_items=native_request["input"],
        tools=native_request["tools"],
        params={**params, "stream": profile.streaming},
        include=profile.include,
        store=profile.store,
        custom_llm_provider=profile.custom_llm_provider,
    )


def chat_wire_profile(model: object) -> ChatWireProfile:
    """从模型实例只读提取 Chat profile；不持有实例引用、不触发网络。"""
    provider = str(getattr(model, "custom_llm_provider", "") or "")
    profile = getattr(model, "profile", None)
    return ChatWireProfile(
        provider_id=getattr(model, "provider_id", None),
        custom_llm_provider=provider,
        model=str(getattr(model, "model_name", None) or getattr(model, "model", "") or ""),
        reasoning_content_replay=bool(getattr(model, "reasoning_content_replay", False)),
        thinking_blocks_replay=bool(getattr(model, "thinking_blocks_replay", False)),
        redacted_thinking_replay=bool(getattr(model, "redacted_thinking_replay", False)),
        image_input_replay=bool(getattr(model, "image_input_replay", False)),
        streaming=bool(getattr(model, "streaming", True)),
        model_source=getattr(model, "model_source", None),
        audio_input_replay=provider != "anthropic" and isinstance(profile, Mapping) and profile.get("audio_inputs") is True,
    )


def responses_wire_profile(model: object) -> ResponsesWireProfile:
    """从模型实例只读提取 Responses profile；capability 漂移必须改变身份。"""
    include = getattr(model, "responses_include", ()) or ()
    if not isinstance(include, (list, tuple)) or not all(
        isinstance(value, str) for value in include
    ):
        raise TypeError("Responses include 必须是字符串序列")
    return ResponsesWireProfile(
        provider_id=getattr(model, "provider_id", None),
        custom_llm_provider=str(getattr(model, "custom_llm_provider", "") or ""),
        model=str(getattr(model, "model_name", None) or getattr(model, "model", "") or ""),
        include=tuple(include),
        store=bool(getattr(model, "responses_store", False)),
        reasoning_items_summary_replay=bool(
            getattr(model, "reasoning_items_summary_replay", False)
        ),
        reasoning_items_encrypted_replay=bool(
            getattr(model, "reasoning_items_encrypted_replay", False)
        ),
        image_input_replay=bool(getattr(model, "image_input_replay", False)),
        streaming=bool(getattr(model, "streaming", True)),
        model_source=getattr(model, "model_source", None),
    )


def _client_params(model: object) -> Mapping[str, Any]:
    params = getattr(model, "_client_params", None)
    if not isinstance(params, Mapping):
        raise TypeError("provider 实例缺少 _client_params 只读视图")
    return params


def chat_send_params(
    model: object,
    *,
    stop: Sequence[str] | None = None,
    kwargs: Mapping[str, Any] | None = None,
    stream: bool | None = None,
) -> dict[str, Any]:
    """合并完调用参数后省略 null；传输选择由冻结的模型配置提供。

    只有流式请求携带 stream_options，凭据和本地传输参数保留给 SDK 建连。
    """
    params = dict(_client_params(model))
    if stop is not None:
        if "stop" in params:
            raise ValueError("`stop` 同时出现在输入和默认参数中")
        params["stop"] = list(stop)
    protocol = "anthropic_messages" if getattr(model, "custom_llm_provider", None) == "anthropic" else "chat_completions"
    params = merge_request_parameters(params, kwargs or {}, protocol=protocol)
    if stream is not None:
        if stream:
            params["stream"] = True
            stream_options = getattr(model, "stream_options", None)
            params["stream_options"] = (
                dict(stream_options) if stream_options else {"include_usage": True}
            )
        else:
            # LiteLLM 对 Chat／Anthropic 的 False 使用协议默认值，不写入真实正文。
            params.pop("stream", None)
            params.pop("stream_options", None)
    return params


def wire_request_params(
    model: object,
    params: Mapping[str, Any],
    *,
    preserve_extra_body: bool = False,
) -> dict[str, Any]:
    """把 adapter 发送参数归一成真实 HTTP body 的语义视图。

    本地回环实测（litellm-http-body-probe）：LiteLLM 在真实请求里 ① 去掉
    常规路由的 "<custom_llm_provider>/" 前缀，OpenRouter Chat 另由 SDK 解析；② OpenAI 将 ``extra_body`` 展开为顶层键，
    Anthropic 保留该对象，Responses 在正式参数完成编码后展开；
    ③ 丢弃 ``api_key``/``api_base``/``organization``/``extra_headers``/``timeout``
    与路由键 ``custom_llm_provider``/``base_model``；④ 丢弃 None 值。封存 preimage
    必须与真实 body 同形，否则发送侧与封存侧会出现第二份事实。
    """
    merged = provider_wire_params({key: value for key, value in params.items() if key != "extra_body"})
    extra_body = params.get("extra_body")
    if extra_body is not None:
        if not isinstance(extra_body, Mapping):
            raise TypeError("provider extra_body 必须是对象")
        if preserve_extra_body or getattr(model, "custom_llm_provider", None) == "anthropic":
            merged["extra_body"] = dict(extra_body)
        else:
            merged.update(extra_body)
    name = str(params.get("model") or getattr(model, "model", "") or "")
    custom = str(getattr(model, "custom_llm_provider", "") or "")
    if custom == "openrouter" and not preserve_extra_body:
        from app.runtime.litellm_runtime import openrouter_chat_defaults

        # OpenRouter 的原生模型名也可能带路由前缀，显式扩展仍优先于 SDK 默认值。
        merged.pop("model", None)
        return openrouter_chat_defaults(name) | merged
    merged["model"] = name.removeprefix(custom + "/") if custom else name
    # 扩展的 JSON null 有业务语义，不能按正式可省略参数再次过滤。
    return merged


def chat_wire_request_params(model: object, send_params: Mapping[str, Any]) -> dict[str, Any]:
    """封存和发送校验共用 SDK 映射后的参数视图。"""
    if getattr(model, "custom_llm_provider", None) != "anthropic":
        from app.runtime.litellm_runtime import mapped_chat_parameters

        send_params = mapped_chat_parameters(
            model=str(getattr(model, "model_name", None) or getattr(model, "model", "")),
            custom_llm_provider=str(getattr(model, "custom_llm_provider", "") or ""),
            parameters=send_params,
        )
    return wire_request_params(model, send_params)


def chat_wire_params(
    model: object,
    *,
    stop: Sequence[str] | None = None,
    kwargs: Mapping[str, Any] | None = None,
    stream: bool | None = None,
) -> dict[str, Any]:
    """Chat 封存仅从上下文投影接收消息和工具。"""
    params = chat_wire_request_params(model, chat_send_params(model, stop=stop, kwargs=kwargs, stream=stream))
    reject_sealed_overrides(params, CHAT_SEALED_KEYS, protocol="Chat Completions")
    return params


def responses_send_params(
    model: object,
    *,
    kwargs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Responses 发送与封存共用同一参数合并，凭据保留给 SDK 建连。"""
    return merge_request_parameters(_client_params(model), kwargs or {}, protocol="responses")


def responses_wire_params(
    model: object,
    *,
    kwargs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Responses 封存参数视图：真实发送参数归一成 HTTP body 语义后再进 request hash。"""
    profile = responses_wire_profile(model)
    params = wire_request_params(
        model,
        {
            **responses_send_params(model, kwargs=kwargs),
            "stream": profile.streaming,
            "include": list(profile.include),
            "store": profile.store,
        },
        preserve_extra_body=True,
    )
    reject_sealed_overrides(params, RESPONSES_SEALED_KEYS, protocol="Responses")
    return params

__all__ = [
    "CHAT_SEALED_KEYS",
    "RESPONSES_SEALED_KEYS",
    "WIRE_PROJECTOR_ID",
    "WIRE_PROJECTOR_VERSION",
    "ChatWireProfile",
    "ProjectedHistory",
    "ResponsesWireProfile",
    "chat_send_params",
    "chat_wire_params",
    "chat_wire_profile",
    "chat_wire_request_params",
    "finalize_chat_wire",
    "finalize_provider_wire",
    "finalize_responses_body",
    "finalize_responses_wire",
    "project_responses_items",
    "provider_wire_params",
    "responses_send_params",
    "responses_wire_params",
    "responses_wire_profile",
    "wire_profile_identity",
    "wire_request_params",
]
