from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable

import httpx


async def trace_events(response: httpx.Response) -> AsyncIterator[dict[str, object]]:
    """按工作区 Trace 的 NDJSON 合同读取，只有心跳可以跳过。"""
    assert response.headers["content-type"].startswith("application/x-ndjson")
    async for line in response.aiter_lines():
        frame = json.loads(line)
        if not isinstance(frame, dict):
            raise TypeError("Trace 帧必须是 JSON 对象")
        if frame["type"] == "heartbeat":
            continue
        assert frame["type"] == "event" and frame["event"] == "trace", frame
        event = frame["data"]
        if not isinstance(event, dict):
            raise TypeError("Trace 事件必须是 JSON 对象")
        yield event


async def read_trace_events_until(
    response: httpx.Response,
    predicate: Callable[[dict[str, object]], bool],
    timeout_seconds: float = 30.0,
) -> list[dict[str, object]]:
    events = []
    async with asyncio.timeout(timeout_seconds):
        async for event in trace_events(response):
            events.append(event)
            if predicate(event):
                break
    return events


def get_trace_payload(trace_event: dict) -> dict:
    """从 TraceEventDTO 的 raw 字段中提取 payload。"""

    raw = trace_event.get("raw") or {}
    payload = raw.get("payload") or {}
    return payload if isinstance(payload, dict) else {}
