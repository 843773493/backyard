"""共享入口与插件代理共用的 NDJSON 分帧。"""

from __future__ import annotations

import json
from collections.abc import Iterator

PLUGIN_REALTIME_MAX_LINE_BYTES = 64 * 1024
# 既有生成流包含完整快照，窗口允许单条大事件独占。
REALTIME_MAX_LINE_BYTES = 8 * 1024 * 1024
REALTIME_MAX_BATCH_BYTES = 16 * 1024 * 1024
REALTIME_MAX_ERROR_BYTES = 64 * 1024
REALTIME_MAX_CONTROL_BYTES = 512 * 1024
REALTIME_MAX_CONNECTION_BYTES = 48 * 1024 * 1024
# 工作台的每个会话编辑器、面板和插件观察者各持一条常驻逻辑订阅，常态用量即超过 32；
# 内存边界由连接字节预算与单条行上限承担，计数上限只用于挡住失控客户端。
REALTIME_MAX_SUBSCRIPTIONS = 128
REALTIME_STALL_SECONDS = 30
REALTIME_TERMINAL_EVENT = "realtime_error"


class RealtimeLines:
    def __init__(self, limit: int = REALTIME_MAX_LINE_BYTES) -> None:
        self.limit = limit
        self._remainder = bytearray()

    @property
    def buffered_bytes(self) -> int:
        return len(self._remainder)

    def feed(self, chunk: bytes) -> Iterator[bytes]:
        if len(chunk) > REALTIME_MAX_BATCH_BYTES:
            raise ValueError("实时订阅源 JSON 批次超出字节预算")
        start = 0
        while start < len(chunk):
            newline = chunk.find(b"\n", start)
            end = len(chunk) if newline == -1 else newline
            if len(self._remainder) + end - start >= self.limit:
                raise ValueError("实时订阅源 JSON 行超出字节预算")
            if newline == -1:
                self._remainder.extend(chunk[start:end])
                return
            if self._remainder:
                self._remainder.extend(chunk[start:end])
                line = bytes(self._remainder)
                self._remainder.clear()
            else:
                line = chunk[start:end]
            start = newline + 1
            yield line

    def finish(self) -> None:
        if self._remainder:
            raise ValueError("实时订阅源在未完成 JSON 行时结束")


def realtime_frame(line: bytes) -> dict:
    try:
        frame = json.loads(line)
    except RecursionError as error:
        raise ValueError("实时订阅事件 JSON 嵌套超出解码范围") from error
    if not isinstance(frame, dict) or frame.get("type") not in ("event", "heartbeat"):
        raise ValueError("实时订阅源返回了无效的事件信封")
    if frame["type"] == "event" and (
        not isinstance(frame.get("event"), str) or "data" not in frame
        or frame.get("id") is not None and not isinstance(frame["id"], str)
    ):
        raise ValueError("实时事件的 event、id 或 data 无效")
    return frame
