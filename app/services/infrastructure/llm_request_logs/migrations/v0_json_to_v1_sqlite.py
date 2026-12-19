"""接入固定 dev 来源的无版本号 JSON 请求日志，正文不搬动。"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.schemas.internal_v2.llm_request_log import (
    LLMRequestLogMatchDTO,
    LLMRequestLogRecordDTO,
)

DEV_LOG_SOURCE = "acd717d86b0882b348cf3653ec3399c027472726"
FLAT_INDEX = "model-call-index"
FLAT_BACKUP = ".model-call-index.dev-backup"
LEGACY_FILE = re.compile(r"[1-8][0-9]{18}\.json\Z")
MAX_DEV_FILES = 128
IMPORT_BATCH = 8


def import_dev_batch(
    connection: sqlite3.Connection, *, directory: Path, session_id: str, files: list[Path],
    read: Callable[[Path, int], bytes], decode: Callable[[bytes, Path, str], LLMRequestLogRecordDTO],
    record_limit: int,
) -> bool:
    """只发布本批元数据到私有库。失败时该批与进度一起回滚。"""
    index = directory / FLAT_INDEX
    backup = directory / FLAT_BACKUP
    if index.exists() and backup.exists():
        raise ValueError("旧请求日志同时存在原定位索引及备份")
    source = index if index.exists() else backup
    by_file: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    names = {path.name for path in files}
    if source.exists():
        flat = json.loads(read(source, 8 * record_limit))
        if not isinstance(flat, dict):
            raise TypeError("旧定位索引必须是对象")
        for key, value in flat.items():
            thread, call = json.loads(key)
            match = LLMRequestLogMatchDTO.model_validate(value)
            reference = match.reference
            if (not isinstance(thread, str) or not thread or not isinstance(call, str) or not call
                    or reference.session_id != session_id or reference.file_name not in names):
                raise ValueError("旧定位索引缺少可核验的会话、Thread 或文件")
            by_file[reference.file_name].append((thread, call, reference.content_version))

    last = connection.execute("SELECT last_file_ns FROM metadata WHERE singleton=1").fetchone()[0]
    remaining = [file for file in files if int(file.stem) > last]
    with connection:
        for path in remaining[:IMPORT_BATCH]:
            raw = read(path, record_limit)
            envelope = json.loads(raw)
            log = decode(raw, path, session_id)
            if (set(envelope) != {"timestamp", "session_id", "job_id", "request", "response", "upstream"}
                    or envelope.get("session_id") != session_id or not log.job_id
                    or "task_type" in log.request):
                raise ValueError(f"旧日志缺少原 writer 登记的会话和任务: {path.name}")
            thread_field = log.request.get("thread_id")
            thread = thread_field if isinstance(thread_field, str) and thread_field else ""
            raw_purpose = log.request.get("purpose")
            purpose = raw_purpose if thread and raw_purpose in ("agent", "compaction") else "legacy"
            version = hashlib.sha256(raw).hexdigest()
            references = by_file[path.name]
            if any(version != old or thread and thread != owner for owner, _, old in references):
                raise ValueError(f"旧请求日志正文与原定位身份不一致: {path.name}")
            ns = int(path.stem)
            connection.execute(
                "INSERT OR IGNORE INTO log_groups(thread_id, purpose) VALUES (?, ?)", (thread, purpose),
            )
            sequence = connection.execute(
                """INSERT INTO records(file_name, recorded_at, logged_at, size_bytes, content_version,
                   thread_id, purpose, job_id, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'staging')""",
                (path.name, ns // 1_000_000, log.timestamp, len(raw), version, thread, purpose, log.job_id),
            ).lastrowid
            locations = {(owner, "model_call", call) for owner, call, _ in references}
            if thread:
                for attempt in _objects(log.upstream.get("attempts")):
                    dispatch = attempt.get("sealed_dispatch")
                    call = attempt.get("model_call_id") or (
                        dispatch.get("callback_model_call_id") if isinstance(dispatch, dict) else None
                    )
                    if isinstance(call, str) and call:
                        locations.add((thread, "model_call", call))
                for message in _objects(log.response.get("result")):
                    metadata = message.get("response_metadata")
                    call = metadata.get("model_call_id") if isinstance(metadata, dict) else None
                    if isinstance(call, str) and call:
                        locations.add((thread, "model_call", call))
                    identity = message.get("id")
                    if isinstance(identity, str) and identity:
                        locations.add((thread, "message", identity))
            connection.executemany(
                "INSERT INTO locations(sequence, thread_id, kind, identity) VALUES (?, ?, ?, ?)",
                ((sequence, *location) for location in locations),
            )
            connection.execute("UPDATE metadata SET last_file_ns=?, revision=revision+1 WHERE singleton=1", (ns,))
            connection.execute(
                """UPDATE records SET state='visible', published_revision=(
                       SELECT revision FROM metadata WHERE singleton=1) WHERE sequence=?""", (sequence,),
            )
    return len(remaining) <= IMPORT_BATCH


def _objects(items: Any) -> list[dict[str, Any]]:
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []
