"""rg 原始字节坐标的统一投影；不重复运行 Python 正则搜索。"""
from __future__ import annotations

import base64
import bisect
import codecs
import re
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import pairwise

from app.schemas.internal_v2.resource_navigation import (
    ResourceNavigationContextDTO,
    ResourceNavigationMatchDTO,
    ResourceNavigationRequest,
)


@dataclass(frozen=True, slots=True)
class ContentMatch:
    match: ResourceNavigationMatchDTO
    context: tuple[ResourceNavigationContextDTO, ...] = ()


def event_bytes(value: dict) -> bytes:
    if "text" in value:
        return value["text"].encode("utf-8")
    return base64.b64decode(value["bytes"], validate=True)


def clip(text: str, maximum: int) -> tuple[str, bool]:
    raw = text[:maximum + 1].encode("utf-8")
    return codecs.getincrementaldecoder("utf-8")().decode(raw[:maximum], final=False), len(raw) > maximum


def context_from_event(uri: str, data: dict, maximum: int) -> ResourceNavigationContextDTO:
    text, truncated = clip(event_bytes(data["lines"]).decode("utf-8").rstrip("\r\n"), maximum)
    return ResourceNavigationContextDTO(uri=uri, line=data["line_number"], text=text, truncated=truncated)


def matches_from_event(uri: str, data: dict, request: ResourceNavigationRequest) -> Iterator[ContentMatch]:
    raw = event_bytes(data["lines"])
    content = raw.decode("utf-8")
    starts = [0, *(match.end() for match in re.finditer(r"\n", content))]
    options = request.search_options
    # 原生区间按字节递增且不重叠；只解码尚未消费的片段，避免长行多命中的二次方开销。
    utf16_starts = [0]
    for left, right in pairwise(starts):
        utf16_starts.append(utf16_starts[-1] + len(content[left:right].encode('utf-16-le')) // 2)
    byte_offset = char_offset = utf16_offset = 0
    def position(offset: int) -> tuple[int, int]:
        nonlocal byte_offset, char_offset, utf16_offset
        text = raw[byte_offset:offset].decode('utf-8')
        char_offset += len(text)
        utf16_offset += len(text.encode('utf-16-le')) // 2
        byte_offset = offset
        return char_offset, utf16_offset
    last_row = cached_row = -1
    line = ''
    for hit in data["submatches"]:
        begin, begin_utf16 = position(hit["start"])
        end, end_utf16 = position(hit["end"])
        row, end_row = bisect.bisect_right(starts, begin) - 1, bisect.bisect_right(starts, end) - 1
        if row == last_row and (options is None or not options.all_matches):
            continue
        last_row = row
        column = begin - starts[row]
        start = max(0, column - request.max_snippet_bytes // 8)
        if row != cached_row:
            line_end = starts[row + 1] if row + 1 < len(starts) else len(content)
            line = content[starts[row]:line_end].rstrip("\r\n")
            cached_row = row
        snippet, truncated = clip(line[start:start + request.max_snippet_bytes + 1], request.max_snippet_bytes)
        match = ResourceNavigationMatchDTO(uri=uri, line=data["line_number"] + row, column=column + 1,
            end_line=data["line_number"] + end_row, end_column=end - starts[end_row] + 1,
            utf16_column=begin_utf16 - utf16_starts[row] + 1, utf16_end_column=end_utf16 - utf16_starts[end_row] + 1,
            snippet_start_column=start + 1, snippet_start_utf16_column=begin_utf16 - utf16_starts[row]
                - len(line[start:column].encode('utf-16-le')) // 2 + 1,
            text=snippet, truncated=start > 0 or truncated)
        context = []
        context_lines = options.context_lines if options is not None else 0
        for index in (*range(max(0, row - context_lines), row), *range(end_row + 1, min(len(starts), end_row + context_lines + 1))):
            line_end = starts[index + 1] if index + 1 < len(starts) else len(content)
            text, clipped = clip(content[starts[index]:line_end].rstrip("\r\n"), request.max_snippet_bytes)
            context.append(ResourceNavigationContextDTO(uri=uri, line=data["line_number"] + index, text=text, truncated=clipped))
        yield ContentMatch(match, tuple(context))


def count_event_lines(data: dict, previous_end: int) -> tuple[int, int]:
    """多行 count 只投影原生字节范围，不生成文本片段或匹配 DTO。"""
    raw = event_bytes(data["lines"])
    raw.decode("utf-8")
    starts = [0, *(match.end() for match in re.finditer(b"\n", raw))]
    added = 0
    for hit in data["submatches"]:
        first = data["line_number"] + bisect.bisect_right(starts, hit["start"]) - 1
        last = data["line_number"] + bisect.bisect_right(starts, hit["end"]) - 1
        if hit["end"] > hit["start"] and raw[hit["end"] - 1:hit["end"]] == b"\n":
            last -= 1
        added += max(0, last - max(previous_end, first - 1))
        previous_end = max(previous_end, last)
    return previous_end, added
