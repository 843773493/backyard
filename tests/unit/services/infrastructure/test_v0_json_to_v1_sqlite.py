"""旧 dev 日志正文保留原位，分批索引可从中断位置继续。"""

import hashlib
import json

import pytest

from app.core.exceptions import NotFoundError
from app.services.infrastructure.llm_request_log_reader import (
    LLMRequestLogReader,
    LLMRequestLogUnavailable,
)
from app.services.infrastructure.llm_request_logs.migrations import (
    v0_json_to_v1_sqlite as migration,
)
from tests.unit.services.infrastructure.test_llm_request_log_reader import (
    SESSION,
    find,
    put,
    summary,
)
from tests.unit.services.infrastructure.test_llm_request_log_reader import (
    store as store,  # noqa: PLC0414
)


def test_dev_log_import_preserves_names_and_original_precise_references(store, tmp_path, monkeypatch):
    owner, directory, policy = store
    directory.mkdir(parents=True)
    files = {}
    index = {}
    for i, purpose in enumerate(("agent", "derived", "agent", "compaction")):
        timestamp = 1797650000000000000 + i
        name = f"{timestamp}.json"
        body = {
            "timestamp": timestamp // 1_000_000 - 20, "session_id": SESSION, "job_id": f"old-{i}",
            "request": {"thread_id": "main", "purpose": purpose},
            "response": {"result": [{"id": f"message-{i}", "content": "旧版诊断原文"}]},
            "upstream": {"attempts": []},
        }
        if purpose == "compaction":
            del body["request"]["thread_id"]
        raw = json.dumps(body).encode()
        (directory / name).write_bytes(raw)
        files[name] = raw
        index[json.dumps(["main", f"old-{i}"])] = {
            "reference": {"session_id": SESSION, "file_name": name, "content_version": hashlib.sha256(raw).hexdigest(),
                          "start_codepoint": 0, "end_codepoint": 1},
            "timestamp": body["timestamp"], "preview": "", "preview_start_codepoint": 0,
        }
    flat = directory / migration.FLAT_INDEX
    flat.write_text(json.dumps(index), encoding="utf-8")
    original = flat.read_bytes()
    monkeypatch.setattr(migration, "IMPORT_BATCH", 2)

    with pytest.raises(LLMRequestLogUnavailable, match="正在准备"):
        summary(owner)
    assert flat.read_bytes() == original
    assert not (directory / "index.sqlite").exists()
    reopened = LLMRequestLogReader(tmp_path, limits=lambda _: policy.limits)
    reopened.recover_session(SESSION)
    assert [item.file_name for item in summary(reopened).items] == list(reversed(files))
    assert {name: (directory / name).read_bytes() for name in files} == files
    assert not flat.exists() and (directory / migration.FLAT_BACKUP).read_bytes() == original
    legacy = find(reopened, call="old-1")
    assert legacy.timestamp == 1797650000000 - 20
    assert reopened.locate(legacy.reference).record.file_name == list(files)[1]

    policy.limits = (1, 1024**2)
    put(reopened, "新版诊断", call="new")
    with pytest.raises(NotFoundError):
        find(reopened, call="old-0")
    assert find(reopened, call="old-1") == legacy
    assert len(summary(reopened).items) == 3
    reopened.delete_thread(SESSION, "main")
    unverified = next(reversed(files))
    assert [item.file_name for item in summary(reopened).items] == [unverified]
    assert (directory / unverified).read_bytes() == files[unverified]
