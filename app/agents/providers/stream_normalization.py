"""Provider 流式 block 的无状态归一化。"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from app.agents.providers.output_normalization import (
    as_block,
    content_blocks,
    reasoning_content_block,
    reasoning_items_block,
)

_GENERATED_PART_PREFIX = "part_"


def message_chunk_has_semantic_delta(message: object) -> bool:
    content = getattr(message, "content", None)
    if isinstance(content, (str, list)) and any(content):
        return True
    return bool(getattr(message, "tool_call_chunks", None))


def append_stream_block(blocks: list[dict[str, Any]], block: dict[str, Any]) -> None:
    """合并相邻 reasoning delta，并按 provider item id 幂等更新。"""
    block_type = block.get("type")
    if blocks and block_type == "reasoning_content":
        previous = blocks[-1]
        if previous.get("type") == "reasoning_content":
            previous_text = previous.get("reasoning_content")
            current_text = block.get("reasoning_content")
            if isinstance(previous_text, str) and isinstance(current_text, str):
                previous["reasoning_content"] = previous_text + current_text
                return
    if blocks and block_type == "reasoning_items":
        previous = blocks[-1]
        if previous.get("type") == "reasoning_items":
            previous_items = previous.get("reasoning_items")
            current_items = block.get("reasoning_items")
            if isinstance(previous_items, list) and isinstance(current_items, list):
                previous_item_indexes: dict[str, int] = {}
                for item_position, previous_item in enumerate(previous_items):
                    previous_id = (
                        previous_item.get("id")
                        if isinstance(previous_item, Mapping)
                        else None
                    )
                    if isinstance(previous_id, str):
                        previous_item_indexes.setdefault(previous_id, item_position)
                for item in current_items:
                    item_id = item.get("id") if isinstance(item, Mapping) else None
                    if isinstance(item_id, str):
                        item_position = previous_item_indexes.get(item_id)
                        if item_position is not None:
                            previous_items[item_position] = copy.deepcopy(item)
                        else:
                            item_position = len(previous_items)
                            previous_items.append(copy.deepcopy(item))
                            previous_item_indexes[item_id] = item_position
                        continue
                    previous_items.append(copy.deepcopy(item))
                return
    # 没有命中相邻 carrier 合并规则的独立 part 必须保留，即使正文相同。
    blocks.append(copy.deepcopy(block))


def _is_generated_part_id(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(_GENERATED_PART_PREFIX)


def clean_stream_block(block: Mapping[str, Any]) -> dict[str, Any]:
    """去除流式临时 part/index/extras，保留 provider item identity。"""
    result = {str(key): copy.deepcopy(value) for key, value in block.items()}
    _normalize_stream_block_fields(result)
    return result


def _normalize_stream_block_fields(block: dict[str, Any]) -> None:
    """原地清理已隔离的 block，保留 provider item identity。"""
    extras = block.get("extras")
    provider_part_id = (
        extras.get("provider_part_id") if isinstance(extras, Mapping) else None
    )
    generated_id = _is_generated_part_id(block.get("id"))
    if generated_id:
        block.pop("id", None)
    if generated_id or provider_part_id is not None:
        block.pop("index", None)
    if isinstance(provider_part_id, str) and block.get("type") in {
        "reasoning", "thinking", "redacted_thinking",
    }:
        block["id"] = provider_part_id


def stream_content_blocks(content: Any) -> list[dict[str, Any]]:
    """把已接收的 provider block 重新线性化为 canonical stream carrier。"""
    blocks: list[dict[str, Any]] = []
    for block in content_blocks(content):
        # content_blocks 已隔离 Provider 输入；直接整理该副本，避免再次递归复制。
        _normalize_stream_block_fields(block)
        block_type = block.get("type")
        extras = block.get("extras")
        if block_type == "reasoning" and isinstance(extras, Mapping):
            response_item = as_block(extras.get("response_item"))
            thinking_block = as_block(extras.get("thinking_block"))
            if response_item is not None:
                append_stream_block(blocks, reasoning_items_block([response_item]))
                continue
            if thinking_block is not None:
                blocks.append(thinking_block)
                continue
        block.pop("extras", None)
        if block_type == "reasoning" and isinstance(block.get("reasoning"), str):
            append_stream_block(blocks, reasoning_content_block(block["reasoning"]))
            continue
        if block_type == "reasoning":
            append_stream_block(blocks, reasoning_items_block([block]))
            continue
        if isinstance(block_type, str) and block_type not in {"tool_call", "tool_call_chunk"}:
            append_stream_block(blocks, block)
    return blocks


__all__ = ["append_stream_block", "clean_stream_block", "message_chunk_has_semantic_delta", "stream_content_blocks"]
