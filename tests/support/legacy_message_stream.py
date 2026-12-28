"""按 1.0.23 Insiders 的文件格式固化测试中真实产生的短流，供旧流读取和损坏测试。"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from app.services.infrastructure.message_stream_store import MessageStreamStore


async def seed_legacy_stream(store: MessageStreamStore, stream_id: str, *, archived_id: str | None = None) -> None:
    state = await store.get_state(stream_id)
    session = state["session_id"]
    events = await store.list_events(session_id=session, turn_stream_id=stream_id)
    write_legacy_stream(store._stream_dir(session), state, events, archived_id=archived_id)


def write_legacy_stream(
    directory: Path, state: dict[str, Any], events: list[dict[str, Any]], *, archived_id: str | None = None,
) -> None:
    stream_id = state["turn_stream_id"]
    assert events[-1]["event_seq"] == state["snapshot_seq"]
    log = directory / f"{stream_id}.jsonl"
    snapshot = directory / f"{stream_id}.state.json"
    archive = directory / f"{stream_id}.applied-event-ids.json"
    if archived_id:
        original = next(event for event in events if event["event_id"] == archived_id)
        archive.write_text(json.dumps({archived_id: original}), encoding="utf-8")
        events = events[original["event_seq"]:]
    log.write_text("".join(json.dumps({"event": event, "checkpoint": {}}, ensure_ascii=False) + "\n" for event in events), encoding="utf-8")
    snapshot.write_text(json.dumps(state), encoding="utf-8")
    with closing(sqlite3.connect(directory / "activity-index.sqlite")) as connection, connection:
        connection.execute("DELETE FROM stream_pending_tools WHERE stream_id=?", (stream_id,))
        connection.execute("DELETE FROM stream_receipts WHERE stream_id=?", (stream_id,))
        connection.execute(
            "UPDATE activity_streams SET process_format='jsonl', terminal_fact=NULL, interrupt_fact=NULL, "
            "process_files=CASE WHEN terminal_commit_id IS NOT NULL THEN 3 END WHERE stream_id=?", (stream_id,),
        )
