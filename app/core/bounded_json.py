from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from pydantic_core import to_json


def _encoded(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _truncated_text(value: str, max_bytes: int, *, digest: bool) -> str:
    """截断文本；结果按 JSON 字符串编码后不超过 ``max_bytes``。

    ``max_bytes`` 是 JSON 形态的字节预算，所以先扣掉两侧引号再裁剪文本，
    否则截断结果会被引号顶出上限。
    """
    encoded_value = value.encode("utf-8")
    original_bytes = len(encoded_value)
    suffix = f"，sha256={hashlib.sha256(encoded_value).hexdigest()}" if digest else ""
    marker = f"...[Backyard 已截断，原始字节数={original_bytes}{suffix}]"
    text_budget = max_bytes - 2
    encoded_marker = marker.encode("utf-8")
    marker_bytes = len(encoded_marker)
    if marker_bytes >= text_budget:
        return encoded_marker[:text_budget].decode("utf-8", errors="ignore")
    prefix = encoded_value[: text_budget - marker_bytes]
    return prefix.decode("utf-8", errors="ignore") + marker


def _truncation_fallback(serialized_source: bytes, max_bytes: int, *, digest: bool) -> object:
    """预算不足以容纳结构化标记时，退化为有界的文本截断标记。

    结构化标记固定占用百余字节，小预算下自身即超限；此时改用文本形态，
    由 :func:`_truncated_text` 保证严格落在预算内。
    """
    source_byte_count = len(serialized_source)
    marker = {"__backyard_truncated__": True, "__backyard_original_bytes__": source_byte_count}
    if not digest:
        return marker
    source_sha256 = hashlib.sha256(serialized_source).hexdigest()
    marker["__backyard_sha256__"] = source_sha256
    if len(_encoded(marker)) <= max_bytes:
        return marker
    return _truncated_text(
        "...[Backyard JSON payload 已截断，原始字节数="
        f"{source_byte_count}，sha256={source_sha256}]",
        max_bytes, digest=True,
    )


def _compact_text(
    value: str,
    max_bytes: int,
    *,
    digest: bool,
    serialized_source: bytes | None = None,
) -> tuple[object, int]:
    compacted = _truncated_text(value, max_bytes, digest=digest)
    compacted_byte_count = len(_encoded(compacted))
    if compacted_byte_count <= max_bytes:
        return compacted, compacted_byte_count
    source = _encoded(value) if serialized_source is None else serialized_source
    fallback = _truncation_fallback(source, max_bytes, digest=digest)
    return fallback, len(_encoded(fallback))


def _compact(
    value: object,
    max_bytes: int,
    *,
    digest: bool,
    serialized_source: bytes | None = None,
) -> tuple[object, int]:
    if max_bytes < 64:
        compacted = "...[Backyard JSON payload 已截断]"
        return compacted, len(_encoded(compacted))
    if isinstance(value, str) and len(value) + 2 > max_bytes:
        return _compact_text(value, max_bytes, digest=digest, serialized_source=serialized_source)
    serialized_value = (
        _encoded(value) if serialized_source is None else serialized_source
    )
    if len(serialized_value) <= max_bytes:
        return value, len(serialized_value)
    if isinstance(value, str):
        return _compact_text(value, max_bytes, digest=digest, serialized_source=serialized_value)
    if isinstance(value, Mapping):
        source_item_count = len(value)
        result: dict[str, object] = {}
        result_json_bytes = 2
        child_budget = max(64, max_bytes // max(source_item_count, 1))
        # 先合并字符串化后重名的键，保持原先“最后一个值覆盖”的语义；
        # 前缀放不下时直接停止，不再递归压缩最终会丢弃的尾部值。
        for result_key, child in {str(key): child for key, child in value.items()}.items():
            compacted_child, child_json_bytes = _compact(child, child_budget, digest=digest)
            key_json_bytes = len(_encoded(result_key))
            member_bytes = key_json_bytes + 1 + child_json_bytes + bool(result)
            if result_json_bytes + member_bytes > max_bytes:
                break
            result[result_key] = compacted_child
            result_json_bytes += member_bytes
        if len(result) < source_item_count:
            result["__backyard_truncated__"] = True
            result_json_bytes = len(_encoded(result))
        if result_json_bytes <= max_bytes:
            return result, result_json_bytes
        fallback = _truncation_fallback(serialized_value, max_bytes, digest=digest)
        return fallback, len(_encoded(fallback))
    if isinstance(value, (list, tuple)):
        source_item_count = len(value)
        child_budget = max(64, max_bytes // max(source_item_count, 1))
        result: list[object] = []
        result_json_bytes = 2
        for item in value:
            compacted_item, item_byte_count = _compact(item, child_budget, digest=digest)
            if result:
                result_json_bytes += 1
            result.append(compacted_item)
            result_json_bytes += item_byte_count
            if result_json_bytes > max_bytes:
                result.pop()
                result_json_bytes -= item_byte_count
                if result:
                    result_json_bytes -= 1
                break
        if len(result) < source_item_count:
            marker = "...[Backyard list items 已截断]"
            if result:
                result_json_bytes += 1
            result.append(marker)
            result_json_bytes += len(_encoded(marker))
        if result_json_bytes <= max_bytes:
            return result, result_json_bytes
        fallback = _truncation_fallback(serialized_value, max_bytes, digest=digest)
        return fallback, len(_encoded(fallback))
    return value, len(serialized_value)


def bound_json_value(value: Any, *, max_bytes: int) -> object:
    """消息流重读时要能复算原有截断标记，保留原文摘要。"""
    if max_bytes < 128:
        raise ValueError("JSON payload 上限至少需要 128 字节")
    bounded, size = _compact(value, max_bytes, digest=True)
    if size <= max_bytes:
        return bounded
    return _truncation_fallback(_encoded(value), max_bytes, digest=True)


def encode_bounded_json_value(value: Any, *, max_bytes: int) -> bytes:
    """诊断只对最终文件计算版本。截断标记记录字节数，不散列被省略的正文。"""
    if max_bytes < 128:
        raise ValueError("JSON payload 上限至少需要 128 字节")
    # 日志视图已隔离为 JSON 值。直接编码到字节，避免为整节诊断再分配一份 Unicode 文本。
    # 保留大整数及非有限数字的原有语义。消息流摘要仍按 _encoded 的原始字节计算。
    serialized = None if isinstance(value, str) and len(value) + 2 > max_bytes else to_json(value)
    if serialized is not None and len(serialized) <= max_bytes:
        return serialized
    bounded, size = _compact(value, max_bytes, digest=False, serialized_source=serialized)
    if size <= max_bytes:
        return _encoded(bounded)
    return _encoded(_truncation_fallback(serialized or _encoded(value), max_bytes, digest=False))
