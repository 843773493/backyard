"""provider request 的无 I/O content 投影。"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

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

_TOOL_IMAGE_BLOCK_TYPES = frozenset({"image", "image_url", "input_image"})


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
        if block_type not in _TOOL_IMAGE_BLOCK_TYPES:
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
        if not image_input:
            diagnostics.append(
                {
                    "block_index": index,
                    "block_type": block_type,
                    "status": "not_sent",
                    "detail": "目标 provider 未声明 image_input 能力",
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
    media_counts: dict[str, int] = {}
    link_count = 0
    parts: list[dict[str, str]] = []
    for block in content:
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
        if image_input and isinstance(kind, str) and kind in _TOOL_IMAGE_BLOCK_TYPES:
            url = block.get("image_url", block.get("url"))
            if isinstance(url, Mapping):
                url = url.get("url")
            if url is None and isinstance(data := block.get("base64"), str) and isinstance(mime := block.get("mime_type"), str):
                url = f"data:{mime};base64,{data}"
            if not isinstance(url, str) or not url:
                raise ValueError("Responses 工具图片缺少有效内容")
            parts.append({"type": "input_image", "image_url": url})
            continue
        media_kind = {
            "image": "图片", "image_url": "图片", "input_image": "图片",
            "audio": "音频", "input_audio": "音频", "audio_url": "音频",
            "video": "视频", "video_url": "视频", "input_video": "视频", "file": "文件",
        }.get(kind) if isinstance(kind, str) else None
        if media_kind is not None:
            media_counts[media_kind] = media_counts.get(media_kind, 0) + 1
        elif kind in {"text", "input_text", "output_text"} and isinstance(block.get("text"), str):
            parts.append({"type": "input_text", "text": block["text"]})
        else:
            parts.append({"type": "input_text", "text": canonical_json_bytes(dict(block)).decode("utf-8")})
    has_image = any(part["type"] == "input_image" for part in parts)
    if not media_counts and not link_count and not has_image:
        return content
    for kind, count in media_counts.items():
        parts.append({"type": "input_text", "text": tool_media_placeholder_text(
            media_count=count, media_kind=kind, path=path,
            note=f"{kind}仍保留在会话记录中；本次 Responses 请求将其按文本占位符回放，"
                 "以兼容仅接受字符串 function_call_output 的 provider。",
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
    path: str | None = None,
) -> dict[str, Any]:
    """按目标 provider 的 image_input 能力投影工具结果 content。

    工具结果里的图片以 ``image``/``image_url`` block 形式进入 checkpoint。
    不支持 vision 的 provider 收到这些 block 时，部分兼容后端会直接拒绝请求。
    此处把不支持的图片 block 合并成一个文本占位符，保留图片数量和路径线索；
    消息在会话记录中的原始形态不变。

    音频／视频由完整上下文的能力路由选择 provider；此处保留既有图片占位行为。
    """
    if image_input or not isinstance(content, list):
        return {"content": content, "diagnostics": []}

    projected: list[Any] = []
    diagnostics: list[dict[str, Any]] = []
    media_count = 0
    for index, block in enumerate(content):
        if not isinstance(block, Mapping):
            projected.append(copy.deepcopy(block))
            continue
        block_type = block.get("type")
        if isinstance(block_type, str) and block_type in _TOOL_IMAGE_BLOCK_TYPES:
            media_count += 1
            diagnostics.append(
                {
                    "block_index": index,
                    "block_type": block_type,
                    "status": "not_sent",
                    "detail": "目标 provider 未声明 image_input 能力",
                }
            )
            continue
        projected.append(copy.deepcopy(dict(block)))

    if media_count == 0:
        return {"content": content, "diagnostics": []}

    projected.append(
        {
            "type": "text",
            "text": tool_media_placeholder_text(
                media_count=media_count,
                path=path,
                note=_TOOL_MEDIA_UNSUPPORTED_NOTE,
            ),
        }
    )
    return {"content": projected, "diagnostics": diagnostics}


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
    "tool_media_placeholder_text",
    "tool_resource_link_text",
]
