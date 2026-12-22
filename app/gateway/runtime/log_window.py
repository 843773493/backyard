"""受管日志实时窗口与分页共用的原文件字节边界。"""

from __future__ import annotations

import codecs
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal

from backyard_plugin_sdk.logging import runtime_log_path_identity

from app.gateway.runtime.log_query import (
    LogFileObservation,
    LogRecordReference,
    RuntimeLogQueryError,
    open_runtime_log,
    open_runtime_log_record,
)

PAGE_BYTES = 64 * 1024
WINDOW_LINES = 300
WITNESS_BYTES = 32


@dataclass(frozen=True, slots=True)
class LogBoundary:
    offset: int
    witness: str


@dataclass(frozen=True, slots=True)
class LogCut:
    boundary: LogBoundary
    codepoints: int


@dataclass(frozen=True, slots=True)
class LogWindow:
    identity: tuple[str, str]
    text: str
    start: LogBoundary
    end: LogBoundary
    has_newer: bool
    cuts: tuple[LogCut, ...] = ()


def _bytes_at(stream: BinaryIO, start: int, end: int) -> bytes:
    stream.seek(start)
    return stream.read(end - start)


def boundary_at(stream: BinaryIO, offset: int) -> LogBoundary:
    adjacent = _bytes_at(stream, max(0, offset - WITNESS_BYTES), offset)
    return LogBoundary(offset, hashlib.sha256(adjacent).hexdigest())


def _complete_prefix(raw: bytes, offset: int, *, hold_cr: bool) -> int:
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    decoder.decode(raw[max(0, offset - 4):offset])
    offset -= len(decoder.getstate()[0])
    if offset and raw[offset - 1] == 13 and (raw[offset:offset + 1] == b"\n" or hold_cr and offset == len(raw)):
        offset -= 1
    return offset


def readable_end(stream: BinaryIO, observed_size: int) -> int:
    start = max(0, observed_size - 5)
    raw = _bytes_at(stream, start, observed_size)
    return start + _complete_prefix(raw, len(raw), hold_cr=True)


def _align_start(raw: bytes, offset: int) -> int:
    for position in range(offset, min(len(raw), offset + 4) + 1):
        if _complete_prefix(raw, position, hold_cr=False) == position:
            return position
    return len(raw)


def take_before(
    stream: BinaryIO, end: int, limit: int, *, floor: int = 0, line_limit: int = WINDOW_LINES,
) -> tuple[int, bytes]:
    start = max(0, end - limit - 5)
    probe = _bytes_at(stream, start, end)
    begin, raw = trim_tail(start, probe, limit, floor=floor, line_limit=line_limit)
    if begin > floor and probe[begin - start - 1:begin - start] != b"\n":
        newline = raw.find(b"\n")
        if 0 <= newline < len(raw) - 1:
            return begin + newline + 1, raw[newline + 1:]
    return begin, raw


def trim_tail(
    start: int, raw: bytes, limit: int, *, floor: int = 0, line_limit: int = WINDOW_LINES,
) -> tuple[int, bytes]:
    offset = _align_start(raw, max(0, floor - start, len(raw) - limit))
    start += offset
    raw = raw[offset:]
    suffix = raw[:-1] if raw.endswith(b"\n") else raw
    lines = suffix.rsplit(b"\n", line_limit)
    if len(lines) > line_limit:
        skipped = len(lines[0]) + 1
        return start + skipped, raw[skipped:]
    return start, raw


def _take_after(stream: BinaryIO, start: int, end: int) -> bytes:
    stop = min(end, start + PAGE_BYTES)
    raw = _bytes_at(stream, start, min(end, stop + 1))
    end_index = _complete_prefix(raw, stop - start, hold_cr=False)
    page = raw[:end_index]
    lines = page.split(b"\n", WINDOW_LINES)
    if len(lines) > WINDOW_LINES:
        page = page[:len(page) - len(lines[-1])]
    elif stop < end and (newline := page.rfind(b"\n")) >= 0:
        page = page[:newline + 1]
    return page


def make_window(
    stream: BinaryIO, identity: tuple[str, str], start: int, raw: bytes, *, readable: int,
) -> LogWindow:
    cuts: list[LogCut] = []
    segment_start = 0
    codepoints = 0
    while len(raw) - segment_start > PAGE_BYTES:
        cut = _complete_prefix(raw, segment_start + PAGE_BYTES, hold_cr=False)
        codepoints += len(raw[segment_start:cut].decode("utf-8", errors="replace"))
        cuts.append(LogCut(boundary_at(stream, start + cut), codepoints))
        segment_start = cut
    end = start + len(raw)
    return LogWindow(identity, raw.decode("utf-8", errors="replace"),
                     boundary_at(stream, start), boundary_at(stream, end), end < readable, tuple(cuts))


def verify_window(path: Path, stream: BinaryIO, observation: LogFileObservation, window: LogWindow) -> None:
    try:
        identity = runtime_log_path_identity(path)
    except FileNotFoundError as error:
        raise RuntimeLogQueryError("stale_runtime_log_cursor", "file_deleted", "运行日志已删除") from error
    if identity != observation.identity or os.fstat(stream.fileno()).st_size < window.end.offset:
        raise RuntimeLogQueryError("stale_runtime_log_cursor", "file_changed", "运行日志已轮转或裁剪")


def read_log_window(
    path: Path, identity: tuple[str, str], boundary: LogBoundary, direction: Literal["before", "after"],
    *, floor: int = 0,
) -> LogWindow:
    try:
        with open_runtime_log(path) as (stream, observation):
            if observation.identity != identity or boundary.offset > observation.size:
                raise RuntimeLogQueryError("stale_runtime_log_cursor", "file_changed", "运行日志已轮转或裁剪")
            end = readable_end(stream, observation.size)
            if boundary.offset > end or boundary_at(stream, boundary.offset) != boundary:
                raise RuntimeLogQueryError("stale_runtime_log_cursor", "boundary_changed", "运行日志翻页边界已改写")
            if direction == "before":
                start, raw = take_before(stream, boundary.offset, PAGE_BYTES, floor=floor)
            else:
                start = boundary.offset
                raw = _take_after(stream, start, end)
            window = make_window(stream, identity, start, raw, readable=end)
            verify_window(path, stream, observation, window)
            if boundary_at(stream, boundary.offset) != boundary:
                raise RuntimeLogQueryError("stale_runtime_log_cursor", "boundary_changed", "运行日志翻页时边界已改写")
            return window
    except FileNotFoundError as error:
        raise RuntimeLogQueryError("stale_runtime_log_cursor", "file_deleted", "运行日志已删除") from error


def _byte_at_codepoint(raw: bytes, text: str, index: int) -> int:
    if index == 0:
        return 0
    if "\ufffd" not in text:
        return len(text[:index].encode())
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    count = 0
    for offset, value in enumerate(raw):
        count += len(decoder.decode(bytes((value,))))
        if count >= index:
            return offset if count > index else offset + 1 - len(decoder.getstate()[0])
    return len(raw)


def locate_log_window(path: Path, reference: LogRecordReference) -> tuple[LogWindow, int, int]:
    with open_runtime_log_record(path, reference) as (stream, observation, raw, text):
        start = reference.offset + _byte_at_codepoint(raw, text, reference.start)
        end = reference.offset + _byte_at_codepoint(raw, text, reference.end)
        readable = readable_end(stream, observation.size)
        if end > readable:
            raise RuntimeLogQueryError("stale_runtime_log_reference", "boundary_pending", "运行日志末端尚未完整写入")
        if end - start > PAGE_BYTES:
            raise RuntimeLogQueryError("delivery_limit", "match_size_limit", "运行日志命中超出上下文窗口")
        leading, before = take_before(stream, start, (PAGE_BYTES - end + start) // 2, line_limit=WINDOW_LINES // 2)
        # 为命中所在行保留一个行片段配额，其余配额由前后正文共享。
        lines_left = WINDOW_LINES - before.count(b"\n")
        stop = min(readable, leading + PAGE_BYTES)
        after = _bytes_at(stream, end, min(readable, stop + 1))
        after = after[:_complete_prefix(after, stop - end, hold_cr=False)]
        lines = after.split(b"\n", lines_left)
        if len(lines) > lines_left:
            after = after[:len(after) - len(lines[-1])]
        selected = _bytes_at(stream, start, end)
        window = make_window(stream, observation.identity, leading, before + selected + after, readable=readable)
        verify_window(path, stream, observation, window)
        selection_start = len(before.decode("utf-8", errors="replace"))
        return window, selection_start, selection_start + reference.end - reference.start
