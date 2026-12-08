"""自有常驻事件的唯一线格式；Backend、Gateway 共用 NDJSON，WS 直接交付事件对象。"""
from __future__ import annotations

import json
from functools import partial

from pydantic import BaseModel

from app.protocol.stream_heartbeat import stream_with_heartbeat

EVENT_MEDIA_TYPE = "application/x-ndjson"
EVENT_HEARTBEAT_INTERVAL_SECONDS = 15.0
EVENT_HEARTBEAT = '{"type":"heartbeat"}\n'
EVENT_NO_CACHE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
stream_events_with_heartbeat = partial(stream_with_heartbeat, heartbeat=EVENT_HEARTBEAT)


def encode_event(event: str, data: object, *, id: str | int | None = None) -> str:
    if isinstance(data, BaseModel):
        data = data.model_dump(mode="json")
    return json.dumps({"type": "event", "event": event, "id": str(id) if id is not None else None,
                       "data": data}, ensure_ascii=False, separators=(",", ":")) + "\n"
