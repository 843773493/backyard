"""模型屏障内仅替换读取 owner，模拟同一流在 Backend 换代后重新接纳展示片段。"""

from types import SimpleNamespace

from fastapi import Depends, Request

from app.api.deps import (
    get_message_stream_store,
    get_session_turn_history_service,
    verify_local_token,
    workspace_container_scope,
)
from app.services.infrastructure.message_stream_store import MessageStreamStore
from tests.support.e2e_control.backend_app import app

_observer: MessageStreamStore | None = None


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
    request: Request, append: bool = False, width: int = 0,
):
    global _observer
    original = get_message_stream_store(request)
    scope = {"session_id": session_id, "thread_id": thread_id, "turn_id": turn_id}
    source = await original.open_existing(**scope)
    if append:
        assert _observer is not None
        assert 1 <= count <= 33 and 0 <= width <= 45_000
        writer = await _observer.open_existing(**scope)
        for index in range(count):
            event = await writer.commit("block.delta", {
                "block_id": "test_recovery", "carrier_type": "text", "operation": "append",
                # 非 BMP 字符在 Python 和 UTF-8 中均占四字节，确保两种口径都越界。
                "text": "🌍" * width + (label if index == count - 1 else "续"),
            })
        return {"event_seq": event["event_seq"], "turn_stream_id": source.turn_stream_id,
                "stream_epoch": _observer.stream_epoch(source.turn_stream_id)}
    assert not any(path.exists() for path in original._process_paths(session_id, source.turn_stream_id))
    if count:
        current = MessageStreamStore(path_resolver=original._path_resolver, workspace_id=original._workspace_id)
        writer = await current.open(**scope)
        reasoning = label == "折叠观察"
        for index in range(count):
            if reasoning:
                event = await writer.commit("block.delta", {
                    "block_id": "active_reasoning", "carrier_type": "reasoning", "operation": "append",
                    "text": f"过程开始{index}" + "继续检查 " * 15_000 + f"过程结尾{index}",
                })
                continue
            event = await writer.commit("block.delta", {
                "block_id": "test_recovery", "carrier_type": "text", "operation": "append",
                # 两片合计约 600 KiB，真实超过展示交付上限，仍小于投影的字符上限。
                "text": (label if not index else "续") + ("🌍" * 75_000 + label if label.startswith("引用") else ""),
            })
        _observer = current
        seq = event["event_seq"]
    else:
        _observer = None
        seq = (await source.snapshot())["event_seq"]
    return {"event_seq": seq, "turn_stream_id": source.turn_stream_id,
            "stream_epoch": _reader(request).stream_epoch(source.turn_stream_id)}
