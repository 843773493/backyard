"""模型屏障内仅替换读取 owner，模拟同一日志不同掉电尾部。"""

from types import SimpleNamespace

from fastapi import Depends, Request

from app.api import message_stream
from app.api.deps import (
    get_message_stream_store,
    get_session_turn_history_service,
    verify_local_token,
    workspace_container_scope,
)
from app.services.infrastructure.message_stream_store import MessageStreamStore
from tests.support.e2e_control.backend_app import app

# 单次受控实验仅将正文引用阈值调低，实际 Gateway 帧与 HTTP 交付路径不变。
message_stream.REALTIME_MAX_LINE_BYTES = 16 * 1024
_observer: MessageStreamStore | None = None
_prefix: bytes | None = None


def _reader(request: Request) -> MessageStreamStore:
    return _observer or get_message_stream_store(request)


app.dependency_overrides[get_message_stream_store] = _reader


_samples = 0


def _history(request: Request):
    history = get_session_turn_history_service(request)
    if not request.url.path.endswith("/transcript/events"):
        return history

    async def read_version(session_id: str, thread_id: str):
        global _samples
        _samples += 1
        return await history.transcript_version(session_id, thread_id)

    return SimpleNamespace(transcript_version=read_version, transcript_context_notices=history.transcript_context_notices)


app.dependency_overrides[get_session_turn_history_service] = _history


@app.get("/api/internal/test-stream-observers", include_in_schema=False,
         dependencies=[Depends(verify_local_token), Depends(workspace_container_scope)])
async def observers(request: Request, session_id: str, thread_id: str):
    observation = _reader(request)._thread_observers.get((session_id, thread_id))
    return {"samples": _samples, "listeners": len(observation.live_listeners) if observation else 0,
            "retained": observation is not None}


@app.post("/api/internal/test-stream-recovery", include_in_schema=False,
          dependencies=[Depends(verify_local_token), Depends(workspace_container_scope)])
async def replace_reader(
    session_id: str, thread_id: str, turn_id: str, label: str, count: int,
    request: Request,
):
    global _observer, _prefix
    original = get_message_stream_store(request)
    scope = {"session_id": session_id, "thread_id": thread_id, "turn_id": turn_id}
    source = await original.open_existing(**scope)
    log = original._stream_path(session_id, source.turn_stream_id)
    if _prefix is None:
        _prefix = log.read_bytes()
    else:
        log.write_bytes(_prefix)
    if count:
        current = MessageStreamStore(path_resolver=original._path_resolver, workspace_id=original._workspace_id)
        writer = await current.open(**scope)
        for index in range(count):
            event = await writer.commit("block.delta", {
                "block_id": "test_recovery", "carrier_type": "text", "operation": "append",
                "text": (label if not index else "续") + ("文" * 3000 + label if label.startswith("引用") else ""),
            })
        _observer = current
        seq = event["event_seq"]
    else:
        _observer = None
        seq = (await source.snapshot())["event_seq"]
    return {"event_seq": seq, "turn_stream_id": source.turn_stream_id}
