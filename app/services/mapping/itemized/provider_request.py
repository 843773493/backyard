"""provider request 的无 I/O content 投影。"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from app.agents.provider_capabilities import (
    AUDIO_INPUT,
    IMAGE_INPUT,
    VIDEO_INPUT,
    ProviderCapability,
    ProviderInputRequirements,
    is_attachment_preview,
    media_input_capability,
)
from app.domain.itemized.hashing import canonical_json_bytes
from app.domain.itemized.identity.model_source import ModelSource
from app.domain.itemized.records import RuntimeNoticePayload
from app.services.mapping.itemized.content_blocks import (
    iter_direct_content_blocks,
    reasoning_content_text,
)

_SERVER_OWNED_FIELDS = {
    "id",
    "status",
    "index",
    "session_id",
    "response_id",
    "conversation_id",
}

_RUNTIME_NOTICE_TEXT_TYPES = frozenset({"text", "input_text", "output_text"})

_TOOL_MEDIA_NAMES = {IMAGE_INPUT: "图片", AUDIO_INPUT: "音频", VIDEO_INPUT: "视频"}


def project_runtime_notice_content(content: object) -> str | list[dict[str, object]]:
    """投影冻结的私有 prompt 与附件块；媒体沿普通用户消息的编码链路。"""
    if isinstance(content, Mapping) and set(content) & {"prompt", "display_part"}:
        notice = RuntimeNoticePayload.from_dict(content)
        if notice.attachment_blocks:
            return [{"type": "text", "text": notice.prompt}, *copy.deepcopy(notice.attachment_blocks)]
        return notice.prompt
    if isinstance(content, str):
        return content
    values = content if isinstance(content, (list, tuple)) else [content]
    blocks: list[dict[str, object]] = []
    for value in values:
        if isinstance(value, str):
            blocks.append({"type": "text", "text": value})
            continue
        if not isinstance(value, Mapping):
            raise TypeError(
                "source-mismatch: runtime_notice 包含无法编码的 user text block"
            )
        block_type = value.get("type")
        text = value.get("text")
        if block_type is not None and block_type not in _RUNTIME_NOTICE_TEXT_TYPES:
            raise ValueError(
                "source-mismatch: runtime_notice 包含无法编码的 user text block"
            )
        if not isinstance(text, str):
            raise TypeError(
                "source-mismatch: runtime_notice 包含无法编码的 user text block"
            )
        blocks.append({"type": "text", "text": text})
    return blocks


def project_user_message_content(
    content: Any,
    *,
    target_format: str,
    image_input: bool,
) -> dict[str, Any]:
    """把 canonical HumanMessage content 投影为目标 provider blocks。"""
    if target_format not in {"chat_completions", "responses"}:
        raise ValueError(
            "用户 content 投影只接受 LiteLLM 的 chat_completions 或 responses 形状，"
            f"不支持: {target_format!r}"
        )

    if isinstance(content, Mapping) and "attachments" in content and "content" in content:
        content = content["content"]
    source_blocks = iter_direct_content_blocks(content)
    projected: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    for index, source in enumerate(source_blocks):
        block_type = source.get("type")
        if block_type in _RUNTIME_NOTICE_TEXT_TYPES:
            text = source.get("text")
            if isinstance(text, str):
                projected.append(
                    {
                        "type": "input_text" if target_format == "responses" else "text",
                        "text": text,
                    }
                )
            continue
        if block_type == "refusal":
            projected.append(
                {
                    key: copy.deepcopy(value)
                    for key, value in source.items()
                    if key != "metadata"
                }
            )
            continue
        media = media_input_capability(block_type)
        if media is not None and (media != IMAGE_INPUT or not image_input):
            diagnostic = {
                "block_index": index,
                "block_type": block_type,
                "status": "not_sent",
                "detail": f"当前模型与协议无法发送 {media}",
            }
            if not is_attachment_preview(source):
                diagnostic["required_capability"] = media
            diagnostics.append(diagnostic)
            continue
        if media != IMAGE_INPUT:
            if isinstance(block_type, str) and block_type not in {
                "reasoning",
                "thinking",
                "redacted_thinking",
                "reasoning_content",
                "reasoning_items",
            }:
                diagnostics.append(
                    {
                        "block_index": index,
                        "block_type": block_type,
                        "status": "projection_failed",
                        "detail": f"目标 provider 未定义用户 block 类型: {block_type}",
                    }
                )
            continue
        image_url = source.get("image_url")
        if block_type in {"image_url", "input_image"}:
            image_url = (
                image_url.get("url") if isinstance(image_url, Mapping) else image_url
            )
        if target_format == "responses":
            if not isinstance(image_url, str) or not image_url:
                diagnostics.append(
                    {
                        "block_index": index,
                        "block_type": block_type,
                        "status": "projection_failed",
                        "detail": "Responses image block 缺少非空 image_url",
                    }
                )
                continue
            projected.append({"type": "input_image", "image_url": image_url})
            continue
        if block_type == "image":
            diagnostics.append(
                {
                    "block_index": index,
                    "block_type": block_type,
                    "status": "projection_failed",
                    "detail": (
                        "应用层不接受 provider 原生 image/source block；"
                        "canonical 用户图片必须使用 image_url 形状"
                    ),
                }
            )
            continue
        if not isinstance(image_url, str) or not image_url:
            diagnostics.append(
                {
                    "block_index": index,
                    "block_type": block_type,
                    "status": "projection_failed",
                    "detail": "image block 缺少可发送的 URL",
                }
            )
            continue
        projected.append({"type": "image_url", "image_url": {"url": image_url}})

    return {
        "content": content if isinstance(content, str) else projected or "",
        "diagnostics": diagnostics,
    }


def project_user_request_content(
    content: object, *, target_format: str, image_input: bool,
    omitted_required: set[ProviderCapability] | None = None,
) -> str | list[dict[str, object]]:
    """必需媒体缺失随正文投影报告；预算准备仍可模拟用摘要替代旧媒体。"""
    projected = project_user_message_content(content, target_format=target_format, image_input=image_input)
    missing: set[ProviderCapability] = set()
    for diagnostic in projected["diagnostics"]:
        if required := diagnostic.get("required_capability"):
            missing.add(required)
        elif diagnostic["status"] == "projection_failed" and (
            target_format == "responses" or media_input_capability(diagnostic["block_type"])
        ):
            raise ValueError(f"source-mismatch: {target_format} user content: {diagnostic['detail']}")
    if missing:
        if omitted_required is None:
            ProviderInputRequirements(frozenset(), frozenset(missing)).require_encodable()
        else:
            omitted_required.update(missing)
    return projected["content"]


_TOOL_MEDIA_UNSUPPORTED_NOTE = (
    "图片仍保留在会话记录中；本次请求将其按文本占位符回放，"
    "以兼容未声明 vision 能力的 provider。"
)


def tool_media_placeholder_text(
    *,
    media_count: int,
    path: str | None,
    note: str,
    media_kind: str = "图片",
) -> str:
    """构造工具结果媒体被降级后的文本占位符。"""
    path_hint = f"，路径：{path}" if path else ""
    return f"[工具结果包含 {media_count} 个{media_kind}媒体{path_hint}。{note}]"


def tool_resource_link_text(block: Mapping[str, object]) -> str:
    """只有引用而没有正文的资源按 URI 提示，不临时读取远端内容。"""
    uri = block.get("url")
    if not isinstance(uri, str) or not uri:
        raise ValueError("工具资源链接缺少非空 URL")
    mime = block.get("mime_type")
    return f"[资源引用：{uri}，类型：{mime}]" if mime else f"[资源引用：{uri}]"


def project_responses_tool_content(content: object, *, path: str | None = None, image_input: bool = False) -> object:
    """支持视觉的 Responses 工具回执保留图片，其余媒体使用有界文本。"""
    if not isinstance(content, list):
        return content
    projected = project_tool_message_content(content, image_input=image_input, path=path)["content"]
    file_count = 0
    link_count = 0
    parts: list[dict[str, str]] = []
    for block in projected:
        if isinstance(block, str):
            parts.append({"type": "input_text", "text": block})
            continue
        if not isinstance(block, Mapping):
            raise TypeError("Responses 工具结果包含非法内容块")
        kind = block.get("type")
        if kind == "file" and "url" in block:
            parts.append({"type": "input_text", "text": tool_resource_link_text(block)})
            link_count += 1
            continue
        if media_input_capability(kind) == IMAGE_INPUT:
            url = block.get("image_url", block.get("url"))
            if isinstance(url, Mapping):
                url = url.get("url")
            if url is None and isinstance(data := block.get("base64"), str) and isinstance(mime := block.get("mime_type"), str):
                url = f"data:{mime};base64,{data}"
            if not isinstance(url, str) or not url:
                raise ValueError("Responses 工具图片缺少有效内容")
            parts.append({"type": "input_image", "image_url": url})
            continue
        if kind == "file":
            file_count += 1
        elif kind in {"text", "input_text", "output_text"} and isinstance(block.get("text"), str):
            parts.append({"type": "input_text", "text": block["text"]})
        else:
            parts.append({"type": "input_text", "text": canonical_json_bytes(dict(block)).decode("utf-8")})
    has_image = any(part["type"] == "input_image" for part in parts)
    if projected is content and not file_count and not link_count and not has_image:
        return content
    if file_count:
        parts.append({"type": "input_text", "text": tool_media_placeholder_text(
            media_count=file_count, media_kind="文件", path=path,
            note="文件仍保留在会话记录中；本次 Responses 请求将其按文本占位符回放。",
        )})
    return parts if has_image else "\n".join(part["text"] for part in parts)


def responses_tool_output(content: object, *, image_input: bool) -> object:
    projected = project_responses_tool_content(content, image_input=image_input)
    if isinstance(projected, str) or (
        isinstance(projected, list) and any(
            isinstance(block, Mapping) and block.get("type") == "input_image" for block in projected
        )
    ):
        return projected
    return canonical_json_bytes(projected).decode("utf-8")


def project_tool_message_content(
    content: Any,
    *,
    image_input: bool,
    audio_input: bool = False,
    path: str | None = None,
) -> dict[str, Any]:
    """工具媒体按实际协议的可发送形态投影；缺失的媒体合并成文本占位符。"""
    if not isinstance(content, list):
        return {"content": content, "diagnostics": []}

    projected: list[Any] = []
    diagnostics: list[dict[str, Any]] = []
    media_counts: dict[ProviderCapability, int] = {}
    audio_encoded = False
    for index, block in enumerate(content):
        block_type = block.get("type") if isinstance(block, Mapping) else None
        capability = media_input_capability(block_type)
        if capability == AUDIO_INPUT and audio_input and isinstance(block, Mapping) and (encoded := _chat_tool_audio(block)):
            projected.append(encoded)
            audio_encoded = True
            continue
        if capability is not None and not (capability == IMAGE_INPUT and image_input):
            media_counts[capability] = media_counts.get(capability, 0) + 1
            diagnostics.append(
                {
                    "block_index": index,
                    "block_type": block_type,
                    "status": "not_sent",
                    "detail": f"当前模型与协议无法发送 {capability}",
                }
            )
            continue
        projected.append(block)

    if not media_counts and not audio_encoded:
        return {"content": content, "diagnostics": []}

    for capability, count in media_counts.items():
        kind = _TOOL_MEDIA_NAMES[capability]
        projected.append({
            "type": "text",
            "text": tool_media_placeholder_text(
                media_count=count,
                media_kind=kind,
                path=path,
                note=_TOOL_MEDIA_UNSUPPORTED_NOTE if capability == IMAGE_INPUT else (
                    f"{kind}仍保留在会话记录中；当前模型与协议通过文本占位符接收此结果。"
                ),
            ),
        })
    return {"content": projected, "diagnostics": diagnostics}


def _chat_tool_audio(block: Mapping[str, object]) -> dict[str, object] | None:
    """Chat Completions 接受内嵌 WAV／MP3；其它音频形态保留为工具文本占位。"""
    audio = block.get("input_audio")
    if block.get("type") == "input_audio" and isinstance(audio, Mapping):
        data, audio_format = audio.get("data"), audio.get("format")
    else:
        mime = block.get("mime_type")
        audio_format = {
            "audio/wav": "wav", "audio/x-wav": "wav", "audio/mpeg": "mp3", "audio/mp3": "mp3",
        }.get(mime) if isinstance(mime, str) else None
        data = block.get("data") if block.get("source_type") == "base64" else block.get("base64")
    if isinstance(data, str) and data and audio_format in ("wav", "mp3"):
        return {"type": "input_audio", "input_audio": {"data": data, "format": audio_format}}
    return None


def _summary_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return "".join(
            str(item.get("text"))
            for item in value
            if isinstance(item, Mapping) and isinstance(item.get("text"), str)
        ).strip()
    return ""


def _without_server_state(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        str(key): copy.deepcopy(value)
        for key, value in item.items()
        if key not in _SERVER_OWNED_FIELDS and key != "extras"
    }


def _reasoning_item_for_replay(
    block: Mapping[str, Any],
    *,
    can_replay_encrypted: bool,
) -> dict[str, Any]:
    projected = _without_server_state(block)
    projected.pop("content", None)
    encrypted = projected.get("encrypted_content")
    if isinstance(encrypted, str) and not can_replay_encrypted:
        projected.pop("encrypted_content", None)
    return projected


def project_ai_message_content(
    content: Any,
    *,
    target_source: ModelSource | None,
    target_capabilities: set[str] | frozenset[str],
    response_metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """按目标 provider 能力投影已规范化的 AIMessage content。"""
    blocks = iter_direct_content_blocks(content)
    source = ModelSource.from_dict(response_metadata.get("model_source")) if response_metadata is not None else None
    same_source = target_source is not None and source == target_source
    can_replay_encrypted = (
        "encrypted_reasoning_replay" in target_capabilities and same_source
    )

    visible_blocks: list[dict[str, Any]] = []
    reasoning_content: list[str] = []
    thinking_blocks: list[dict[str, Any]] = []
    reasoning_items: list[dict[str, Any]] = []
    diagnostics: list[dict[str, str]] = []

    def private_not_sent() -> None:
        if source is None or target_source is None:
            reason = "missing_model_source"
        elif source != target_source:
            reason = "different_model_source"
        else:
            reason = "unsupported_reasoning_replay"
        diagnostics.append({"status": "not_sent", "detail": reason})

    def add_reasoning_item(item: Mapping[str, Any]) -> None:
        text = reasoning_content_text(item)
        summary = _summary_text(item.get("summary"))
        if text:
            reasoning_content.append(text)
        elif summary:
            reasoning_content.append(summary)
        projected_item = _reasoning_item_for_replay(
            item,
            can_replay_encrypted=can_replay_encrypted,
        )
        if item.get("encrypted_content") and not can_replay_encrypted:
            private_not_sent()
        if "reasoning_items" in target_capabilities and (
            projected_item.get("content")
            or projected_item.get("summary")
            or projected_item.get("encrypted_content")
        ):
            reasoning_items.append(projected_item)
        elif summary and "reasoning_content_replay" not in target_capabilities:
            visible_blocks.append({"type": "text", "text": summary})

    for block in blocks:
        block_type = block.get("type")
        if block_type in {"text", "output_text", "refusal", "image", "image_url"}:
            visible_blocks.append(_without_server_state(block))
            continue
        if block_type == "reasoning_content":
            text = block.get("reasoning_content")
            if isinstance(text, str) and text:
                reasoning_content.append(text)
            continue
        if block_type == "reasoning_items":
            items = block.get("reasoning_items")
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, Mapping):
                        add_reasoning_item(item)
            continue
        if block_type == "reasoning":
            add_reasoning_item(block)
            continue
        if block_type in {"thinking", "redacted_thinking"}:
            if (
                "thinking_blocks" in target_capabilities
                and same_source
                and (block_type != "redacted_thinking" or can_replay_encrypted)
            ):
                thinking_blocks.append(copy.deepcopy(block))
            else:
                if block_type == "thinking":
                    text = block.get("thinking")
                    if isinstance(text, str) and text:
                        if "reasoning_content_replay" in target_capabilities:
                            reasoning_content.append(text)
                        else:
                            visible_blocks.append({"type": "text", "text": text})
                if block.get("signature") or block_type == "redacted_thinking":
                    private_not_sent()
            continue

    if isinstance(content, str):
        visible: Any = content
    elif not visible_blocks:
        visible = ""
    else:
        visible = visible_blocks

    result: dict[str, Any] = {"content": visible, "diagnostics": diagnostics}
    if "reasoning_content_replay" in target_capabilities and reasoning_content:
        result["reasoning_content"] = "\n".join(reasoning_content)
    if "thinking_blocks" in target_capabilities and thinking_blocks:
        result["thinking_blocks"] = thinking_blocks
    if "reasoning_items" in target_capabilities and reasoning_items:
        result["reasoning_items"] = reasoning_items
    return result


__all__ = [
    "project_ai_message_content",
    "project_responses_tool_content",
    "project_tool_message_content",
    "project_user_message_content",
    "project_user_request_content",
    "tool_media_placeholder_text",
    "tool_resource_link_text",
]
