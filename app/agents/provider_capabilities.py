from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from app.agents.provider_api_mode import parse_provider_api_mode

ProviderCapability = str

TEXT_INPUT = "text_input"
IMAGE_INPUT = "image_input"
VIDEO_INPUT = "video_input"
AUDIO_INPUT = "audio_input"
PROMPT_CACHE_KEY = "prompt_cache_key"

_MEDIA_INPUT_CAPABILITIES = {
    "image": IMAGE_INPUT,
    "image_url": IMAGE_INPUT,
    "input_image": IMAGE_INPUT,
    "video": VIDEO_INPUT,
    "video_url": VIDEO_INPUT,
    "input_video": VIDEO_INPUT,
    "audio": AUDIO_INPUT,
    "audio_url": AUDIO_INPUT,
    "input_audio": AUDIO_INPUT,
}


class ProviderCapabilityError(RuntimeError):
    """当前候选无法发送请求所需的输入。"""


@dataclass(frozen=True, slots=True)
class ProviderInputRequirements:
    sent: frozenset[ProviderCapability]
    omitted_required: frozenset[ProviderCapability] = frozenset()

    def require_encodable(self) -> None:
        if self.omitted_required:
            media = ", ".join(sorted(self.omitted_required))
            raise ProviderCapabilityError(f"provider-capability-insufficient: 当前模型与协议无法发送必需输入 [{media}]")


def media_input_capability(block_type: object) -> ProviderCapability | None:
    return _MEDIA_INPUT_CAPABILITIES.get(block_type) if isinstance(block_type, str) else None


def is_attachment_preview(block: Mapping[str, object]) -> bool:
    metadata = block.get("metadata")
    return (
        isinstance(metadata, Mapping)
        and metadata.get("origin") == "generated"
        and metadata.get("kind") == "attachment_preview"
    )


def parse_provider_capabilities(provider: dict[str, Any]) -> set[ProviderCapability]:
    """从结构化 api_mode 派生输入能力和请求特性。"""
    api_mode = parse_provider_api_mode(provider)
    capabilities: set[ProviderCapability] = {TEXT_INPUT}
    model_info = api_mode.model_info
    if model_info.supports_vision:
        capabilities.add(IMAGE_INPUT)
    if model_info.supports_video_input:
        capabilities.add(VIDEO_INPUT)
    if model_info.supports_audio_input:
        capabilities.add(AUDIO_INPUT)
    if api_mode.request_features.prompt_cache_key:
        capabilities.add(PROMPT_CACHE_KEY)
    return capabilities


def _add_content_capabilities(
    content: object,
    required: set[ProviderCapability],
) -> None:
    if not isinstance(content, list):
        return

    for part in content:
        if not isinstance(part, Mapping):
            continue
        if capability := media_input_capability(part.get("type")):
            required.add(capability)


def detect_wire_input_capabilities(wire_request: Mapping[str, object]) -> frozenset[ProviderCapability]:
    """根据最终请求的公开协议字段检测实际发送的媒体。"""
    required: set[ProviderCapability] = {TEXT_INPUT}
    messages = wire_request.get("input", wire_request.get("messages"))
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, Mapping):
                continue
            content = message.get("content")
            _add_content_capabilities(content, required)
            if message.get("type") == "function_call_output":
                _add_content_capabilities(message.get("output"), required)
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, Mapping) and block.get("type") == "tool_result":
                        _add_content_capabilities(block.get("content"), required)
    return frozenset(required)
