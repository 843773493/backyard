from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

import app.services.infrastructure.llm_request_log_reader as log_module
from app.core.exceptions import NotFoundError
from app.schemas.internal_v2.llm_request_log import LLMRequestLogReferenceDTO
from app.services.infrastructure.llm_request_log_reader import (
    MAX_LOG_RECORD_BYTES,
    MAX_SEARCH_BYTES,
    MAX_SEARCH_RECORDS,
    LLMRequestLogError,
    LLMRequestLogReader,
    LLMRequestLogSearchBudget,
    LLMRequestLogUnavailable,
)

SESSION = "ses_019c257bff2c7c6989d1c38a6ae7fbf2"


@pytest.fixture
def store(tmp_path, session_bundle_factory):
    directory = session_bundle_factory(tmp_path, SESSION) / "logs" / "llm_requests"
    policy = SimpleNamespace(limits=(1024, 64 * 1024**2))
    return LLMRequestLogReader(tmp_path, limits=lambda _: policy.limits), directory, policy


def put(owner, text="请求词😀，再来请求词😀", *, thread="main", purpose="agent", job="job", call="call", message="message"):
    body = json.dumps({"timestamp": 100, "session_id": SESSION, "job_id": job,
                       "request": {"input": text}, "response": {}}, ensure_ascii=False).encode()
    return owner.append(SESSION, thread, purpose, job, body, logged_at=100, model_call_ids={call}, message_ids={message})


def summary(owner, *, limit=128, cursor=None):
    return owner.list_session_log_summaries(SESSION, gateway_id="gateway", workspace_id="workspace",
                                            cursor=cursor, limit=limit)


def find(owner, *, thread="main", job=None, call=None, message=None):
    return owner.find_item_request(SESSION, thread_id=thread, model_call_id=call, message_id=message, job_id=job)


def search(owner, *, position=None, limit=1, budget=None, query="请求词😀"):
    return owner.search_session_logs(SESSION, query, limit=limit, position=position,
                                     budget=budget or LLMRequestLogSearchBudget(check=lambda: None))


def test_item_request_uses_exact_call_message_thread_and_job(store):
    owner, _, _ = store
    put(owner, "目标", job="target")
    put(owner, "其它执行", job="other")
    put(owner, "其它 Thread", thread="child", job="target")
    for identity in ({"call": "call"}, {"message": "message"}):
        match = find(owner, job="target", **identity)
        assert owner.locate(match.reference).record.request["input"] == "目标"
    with pytest.raises(NotFoundError):
        find(owner, call="missing", job="target")


def test_summary_keyset_ignores_new_entries_and_retired_records(store, monkeypatch):
    owner, _, policy = store
    assert summary(owner).items == []
    for _ in range(6):
        put(owner)
    monkeypatch.setattr(owner, "_read_bytes", lambda *_: pytest.fail("摘要不能读取正文"))
    first = summary(owner, limit=2)
    assert first.next_cursor
    policy.limits = (5, 64 * 1024**2)
    put(owner, "首屏之后")
    second = summary(owner, cursor=first.next_cursor)
    assert len(second.items) == 2
    assert not second.next_cursor
    assert {row.file_name for row in second.items}.isdisjoint(row.file_name for row in first.items)
    assert all(row.file_name < first.items[-1].file_name for row in second.items)
    with pytest.raises(LLMRequestLogError, match="不属于"):
        owner.list_session_log_summaries(SESSION, gateway_id="other", workspace_id="workspace", cursor=first.next_cursor)


def test_quota_uses_actual_bytes_and_keeps_other_groups(store):
    owner, directory, policy = store
    put(owner, "压缩", purpose="compaction", call="summary")
    put(owner, "子 Thread", thread="child", call="child")
    put(owner, "旧正文", call="old")
    old = find(owner, call="old").reference
    old_size = (directory / old.file_name).stat().st_size
    policy.limits = (128, old_size + 3)
    put(owner, "新正文", call="new")
    assert (directory / old.file_name).exists() is False
    with pytest.raises(NotFoundError):
        find(owner, call="old")
    with pytest.raises(LLMRequestLogUnavailable, match="超"):
        put(owner, "x" * (MAX_LOG_RECORD_BYTES + 1), call="oversize")
    assert len(summary(owner).items) == 3
    assert find(owner, call="new")
    assert find(owner, call="summary")
    owner.delete_thread(SESSION, "child")
    assert len(summary(owner).items) == 2
    with pytest.raises(NotFoundError):
        find(owner, call="child", thread="child")


def test_pending_rotation_survives_index_retire_and_file_unlink_failure(store, tmp_path):
    owner, directory, policy = store
    put(owner, "将淘汰", call="old")
    old = find(owner, call="old").reference
    path = directory / old.file_name
    path.unlink()
    path.mkdir()
    policy.limits = (1, 1024**2)
    with pytest.raises((IsADirectoryError, PermissionError)):
        put(owner, "新记录", call="new")
    assert path.is_dir()
    assert summary(owner).items == []
    with pytest.raises(NotFoundError):
        owner.read_session_log(SESSION, old.file_name)
    with pytest.raises(LLMRequestLogError, match="已删除"):
        owner.locate(old)
    put(owner, "兄弟 Thread", thread="child", call="child")
    path.rmdir()
    reopened = LLMRequestLogReader(tmp_path, limits=lambda _: (1, 1024**2))
    reopened.recover_session(SESSION)
    assert len(summary(reopened).items) == 2
    assert find(reopened, call="new")
    assert not path.exists()


def test_publication_failure_keeps_unlinked_retirement_for_same_recovery(store, tmp_path):
    owner, directory, policy = store
    policy.limits = (1, 1024**2)
    put(owner, call="old")
    old = directory / find(owner, call="old").reference.file_name
    with closing(sqlite3.connect(directory / "index.sqlite")) as db:
        db.execute("""
            CREATE TRIGGER refuse_publish BEFORE UPDATE OF state ON records
            WHEN NEW.state='visible' BEGIN SELECT RAISE(ABORT, 'publish interrupted'); END
        """)
        with pytest.raises(sqlite3.IntegrityError, match="publish interrupted"):
            put(owner, call="new")
        assert not old.exists()
        assert db.execute("SELECT state FROM records ORDER BY sequence").fetchall() == [("retired",), ("staging",)]
        assert not summary(owner).items
        db.execute("DROP TRIGGER refuse_publish")
    reopened = LLMRequestLogReader(tmp_path, limits=lambda _: policy.limits)
    reopened.recover_session(SESSION)
    reopened.recover_session(SESSION)
    assert [row.file_name for row in summary(reopened).items] == [find(reopened, call="new").reference.file_name]
    assert len(list(directory.glob("*.json"))) == 1


def test_downgrade_is_batched_and_resumes_without_another_model_result(store):
    owner, directory, policy = store
    for n in range(40):
        put(owner, str(n), call=str(n))
    policy.limits = (1, 1024**2)
    assert put(owner, "最新", call="latest")
    assert len(list(directory.glob("*.json"))) > 1
    put(owner, "其它用途", purpose="compaction", call="compact")
    for _ in range(4):
        owner.recover_session(SESSION)
    assert len(list(directory.glob("*.json"))) == 2
    assert find(owner, call="latest")
    assert find(owner, call="compact")


def test_delayed_publication_preserves_record_time_and_first_page_snapshot(store, monkeypatch):
    owner, _, policy = store
    monkeypatch.setattr(log_module, "_RETIRE_BATCH", 1)
    for call in ("a", "b", "c"):
        put(owner, call=call)
    policy.limits = (1, 1024**2)
    assert put(owner, call="delayed")
    put(owner, call="later", purpose="compaction")
    first = summary(owner, limit=1)
    assert first.next_cursor
    owner.recover_session(SESSION)
    owner.recover_session(SESSION)
    current = summary(owner)
    assert [row.file_name for row in current.items] == [
        find(owner, call=call).reference.file_name for call in ("later", "delayed")
    ]
    assert summary(owner, cursor=first.next_cursor).items == []


def test_recovery_moves_a_blocked_group_behind_other_pending_groups(store, monkeypatch):
    owner, directory, policy = store
    monkeypatch.setattr(log_module, "_RETIRE_BATCH", 1)
    put(owner, thread="a", call="old")
    blocked = directory / find(owner, call="old", thread="a").reference.file_name
    blocked.unlink()
    blocked.mkdir()
    for call in ("first", "second", "third"):
        put(owner, thread="b", call=call)
    policy.limits = (1, 1024**2)
    with pytest.raises((IsADirectoryError, PermissionError)):
        put(owner, thread="a", call="blocked")
    assert put(owner, thread="b", call="latest")
    for _ in range(4):
        owner.recover_session(SESSION)
    assert find(owner, thread="b", call="latest")
    assert blocked.is_dir()


def test_recovery_discards_partial_write_without_retiring_previous_record(store, monkeypatch):
    owner, directory, policy = store
    policy.limits = (1, 1024**2)
    put(owner, call="old")
    original = find(owner, call="old").reference.file_name
    with monkeypatch.context() as failure:
        def interrupt(*args, **kwargs):
            raise OSError("写完正文但索引尚未发布")

        failure.setattr(owner, "_settle_group", interrupt)
        with pytest.raises(OSError, match="尚未发布"):
            put(owner, call="partial")
    partial, = [path for path in directory.glob("*.json") if path.name != original]
    partial.write_bytes(b"{")
    owner.recover_session(SESSION)
    assert [item.file_name for item in summary(owner).items] == [original]
    assert not partial.exists()
    with pytest.raises(NotFoundError):
        find(owner, call="partial")


def test_unregistered_legacy_directory_is_preserved_and_reported(store):
    owner, directory, _ = store
    directory.mkdir(parents=True)
    legacy = directory / "1000.json"
    legacy.write_text("旧日志", encoding="utf-8")
    with pytest.raises(LLMRequestLogUnavailable, match="旧版"):
        summary(owner)
    with pytest.raises(LLMRequestLogUnavailable):
        put(owner)
    owner.delete_thread(SESSION, "main")
    assert list(directory.iterdir()) == [legacy]
    assert legacy.read_text(encoding="utf-8") == "旧日志"


def test_first_write_restarts_after_index_initialization_interruption(store):
    owner, directory, _ = store
    directory.mkdir(parents=True)
    preparing = directory / log_module._PREPARING_INDEX
    preparing.touch()
    assert summary(owner).items == []
    put(owner, call="first")
    assert find(owner, call="first")
    assert not preparing.exists()


def test_search_and_location_preserve_unicode_and_reject_changed_body(store):
    owner, directory, _ = store
    put(owner)
    first = search(owner)
    hit, = first.items
    assert not first.complete and first.position
    second = search(owner, position=first.position)
    assert second.complete and second.items[0].reference.start_codepoint > hit.reference.start_codepoint
    location = owner.locate(hit.reference)
    assert location.text[hit.reference.start_codepoint:hit.reference.end_codepoint] == "请求词😀"
    path = directory / hit.reference.file_name
    path.write_bytes(path.read_bytes().replace("请求词".encode(), "已改变".encode()))
    with pytest.raises(LLMRequestLogError, match="已变化"):
        owner.locate(hit.reference)
    with pytest.raises(LLMRequestLogError, match="已变化"):
        search(owner, position=first.position)
    with pytest.raises(ValidationError):
        LLMRequestLogReferenceDTO(session_id=SESSION, file_name="../1000.json", content_version="a" * 64,
                                 start_codepoint=0, end_codepoint=1)


def test_log_scan_limits_and_continuation(store, monkeypatch):
    owner, _, _ = store
    put(owner, "第一条")
    put(owner, "第二条", call="second")
    budget = LLMRequestLogSearchBudget(check=lambda: None, scanned_records=MAX_SEARCH_RECORDS)
    page = search(owner, budget=budget)
    assert not page.complete and page.limited_reason == "scan_limit" and not page.items
    budget = LLMRequestLogSearchBudget(check=lambda: None, scanned_bytes=MAX_SEARCH_BYTES - 1)
    page = search(owner, budget=budget)
    assert page.limited_reason == "byte_limit" and page.position and not page.items
    monkeypatch.setattr(log_module, "MAX_SEARCH_RECORDS", 1)
    page = search(owner, query="第二条")
    assert page.limited_reason == "scan_limit" and page.position and not page.items
    hit, = search(owner, position=page.position, query="第二条").items
    assert hit.reference == find(owner, call="second").reference.model_copy(
        update={"start_codepoint": hit.reference.start_codepoint, "end_codepoint": hit.reference.end_codepoint},
    )


@pytest.mark.parametrize("body", [
    b"[]",
    b'{"timestamp":100, "request":{}}',
    b'{"timestamp":true, "request":{}, "response":{}}',
])
def test_detail_applies_original_body_validation(store, body):
    owner, _, _ = store
    owner.append(SESSION, "main", "agent", "job", body, logged_at=100, model_call_ids=set(), message_ids=set())
    record, = summary(owner).items
    with pytest.raises(TypeError):
        owner.read_session_log(SESSION, record.file_name)


def test_search_and_summary_can_cross_512_records(store):
    owner, _, _ = store
    for n in range(515):
        put(owner, f"流水-{n:03d}", call=str(n))
    cursor = None
    records = []
    while True:
        result = summary(owner, cursor=cursor)
        records.extend(result.items)
        cursor = result.next_cursor
        if not cursor:
            break
    assert len({record.file_name for record in records}) == 515
    position = None
    for _ in range(6):
        page = search(owner, query="流水-514", position=position)
        position = page.position
        if page.complete:
            break
    hit, = page.items
    assert hit.reference.file_name == records[0].file_name
    assert find(owner, call="514").reference.file_name == records[0].file_name


def test_pending_diagnostics_share_memory_and_recheck_limits_without_losing_old_records(store, monkeypatch):
    from threading import Event

    from app.services.infrastructure.llm_request_logs import pending

    owner, _, policy = store
    policy.limits = (3, 1024**2)
    put(owner, "旧记录", job="old")
    blocked, release = Event(), Event()
    encoded = []

    def enqueue(name, *, thread="main", purpose="agent"):
        def encode(maximum):
            encoded.append((name, maximum))
            if name == "A":
                blocked.set()
                assert release.wait(10)
            if name == "bad":
                raise ValueError("无法编码")
            return json.dumps({"timestamp": 10, "job_id": name, "request": {"name": name}, "response": {}}).encode()

        owner.pending.submit(pending.LogCandidate(
            SESSION, thread, purpose, name, 10, frozenset(), frozenset(), 1000, encode,
        ), policy.limits[0])

    monkeypatch.setattr(pending, "_MAX_BYTES", 4000)
    try:
        enqueue("A", thread="other")
        assert blocked.wait(5)
        enqueue("B")
        enqueue("C")
        enqueue("独立用途", purpose="summary")
        enqueue("超额", thread="overflow")
        assert owner.pending.counts["capacity"] == 1
        policy.limits = (1, 4096)
        enqueue("bad")
        assert owner.pending.counts["merged"] == 2
    finally:
        release.set()
        owner.pending.flush()
    assert encoded == [("A", 1024**2), ("独立用途", 4096), ("bad", 4096)]
    assert owner.pending.counts["failed"] == 1
    assert {owner.read_session_log(SESSION, item.file_name).job_id for item in summary(owner).items} == {"old", "A", "独立用途"}
    assert pending.PendingLogs._records == pending.PendingLogs._bytes == 0


def test_thread_delete_waits_for_inflight_and_rejects_late_diagnostics(store):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from app.services.infrastructure.llm_request_logs.pending import LogCandidate

    owner, _, _ = store
    put(owner, "其他线程", thread="other", job="sibling")
    blocked, release = Event(), Event()
    encoded = []

    def enqueue(name):
        def encode(_):
            encoded.append(name)
            blocked.set()
            assert release.wait(10)
            return b'{"timestamp":1,"request":{},"response":{}}'

        owner.pending.submit(LogCandidate(
            SESSION, "main", "agent", name, 10, frozenset(), frozenset(), 1000, encode,
        ), 1)

    with ThreadPoolExecutor(max_workers=1) as executor:
        try:
            enqueue("writing")
            assert blocked.wait(5)
            enqueue("queued")
            deletion = executor.submit(owner.delete_thread, SESSION, "main")
            from app.services.infrastructure.llm_request_logs import pending

            with pending._changed:
                assert pending._changed.wait_for(lambda: owner.pending.counts["deleted"] == 1, timeout=3)
            assert not deletion.done()
            enqueue("during-delete")
        finally:
            release.set()
        deletion.result(timeout=5)
    enqueue("late")
    owner.pending.flush()
    assert encoded == ["writing"]
    assert owner.pending.counts["closed"] == 2
    assert [owner.read_session_log(SESSION, item.file_name).job_id for item in summary(owner).items] == ["sibling"]


@pytest.mark.parametrize("text", ["正常正文", "多字节正文" * 2000, '\n"\\' * 2000], ids=["short", "utf8", "escaped"])
def test_async_publication_hashes_only_final_file_bytes(store, monkeypatch, text):
    from functools import partial
    from hashlib import sha256

    from app.agents.llm_log_view import encode_log
    from app.core import bounded_json
    from app.services.infrastructure.llm_request_logs.pending import LogCandidate

    owner, directory, policy = store
    policy.limits = (1, 1024)
    hashed = []

    def record(body):
        hashed.append(body)
        return sha256(body)

    for module in (log_module, bounded_json):
        monkeypatch.setattr(module, "hashlib", SimpleNamespace(sha256=record))
    sections = {"request": {"input": text}, "response": {}, "upstream": {}}
    owner.pending.submit(LogCandidate(
        SESSION, "main", "agent", "job", 10, frozenset({"call"}), frozenset(), len(text.encode()),
        partial(encode_log, {"timestamp": 10}, sections),
    ), 1)
    owner.pending.flush()
    file, = directory.glob("*.json")
    body = file.read_bytes()
    assert len(body) <= 1024
    assert hashed == [body]
    assert find(owner, call="call").reference.content_version == sha256(body).hexdigest()
    request = json.loads(body)["request"]
    if len(text) < 1024:
        assert request == {"input": text}
    else:
        assert "截断" in str(request) or "__backyard_truncated__" in str(request)


def test_tiny_budget_settles_existing_group_even_when_no_header_fits(store):
    from functools import partial

    from app.agents.llm_log_view import encode_log
    from app.services.infrastructure.llm_request_logs.pending import LogCandidate

    owner, directory, policy = store
    put(owner)
    put(owner, purpose="summary", job="sibling")
    policy.limits = (1, 1)
    owner.pending.submit(LogCandidate(
        SESSION, "main", "agent", "tiny", 10, frozenset(), frozenset(), 1000,
        partial(encode_log, {"timestamp": 10}, {"request": {}, "response": {}, "upstream": {}}),
    ), 1)
    owner.pending.flush()
    assert owner.pending.counts == {"failed": 1}
    row, = summary(owner).items
    assert owner.read_session_log(SESSION, row.file_name).job_id == "sibling"
    assert list(directory.glob("*.json")) == [directory / row.file_name]


def test_budget_change_after_write_does_not_publish_or_evict_valid_previous_log(store, monkeypatch):
    from app.services.infrastructure.llm_request_logs.pending import LogCandidate

    owner, directory, _ = store
    put(owner, job="old")
    old_file, = directory.glob("*.json")
    body = json.dumps({"timestamp": 1, "request": {"input": "x" * 2048}, "response": {}}).encode()
    observed = []

    def limits(_):
        observed.append(len(list(directory.glob("*.json"))))
        return 1, 1024 if observed[-1] == 2 else 4096

    monkeypatch.setattr(owner, "_limits", limits)
    owner.pending.submit(LogCandidate(
        SESSION, "main", "agent", "hot", 10, frozenset(), frozenset(), len(body), lambda _: body,
    ), 1)
    owner.pending.flush()
    assert observed == [1, 1, 2]
    assert owner.pending.counts == {"failed": 1}
    assert list(directory.glob("*.json")) == [old_file]
    assert [row.file_name for row in summary(owner).items] == [old_file.name]


def test_two_workspaces_share_capacity_without_serializing_writes(store, tmp_path, session_bundle_factory, monkeypatch):
    from threading import Event

    from app.services.infrastructure.llm_request_logs import pending

    first, _, _ = store
    other_path = tmp_path / "other"
    session_bundle_factory(other_path, SESSION)
    second = LLMRequestLogReader(other_path, limits=lambda _: (1, 4096))
    entered, release = Event(), Event()
    monkeypatch.setattr(pending, "_MAX_BYTES", 2000)

    def enqueue(owner, name, size):
        def encode(_):
            if name == "A":
                entered.set()
                assert release.wait(10)
            return json.dumps({"timestamp": 1, "job_id": name, "request": {}, "response": {}}).encode()

        owner.pending.submit(pending.LogCandidate(
            SESSION, "main", "agent", name, 1, frozenset(), frozenset(), size, encode,
        ), 1)

    try:
        enqueue(first, "A", 1000)
        assert entered.wait(5)
        enqueue(second, "overflow", 1001)
        assert second.pending.counts == {"capacity": 1}
        enqueue(second, "B", 1000)
        second.pending.flush()
        row, = summary(second).items
        assert second.read_session_log(SESSION, row.file_name).job_id == "B"
        assert pending.PendingLogs._bytes == 1000
    finally:
        release.set()
        first.pending.flush()
        second.pending.flush()
    row, = summary(first).items
    assert first.read_session_log(SESSION, row.file_name).job_id == "A"
    assert pending.PendingLogs._records == pending.PendingLogs._bytes == 0


def test_zero_limit_skips_body_and_retires_only_this_purpose(store):
    owner, directory, policy = store
    put(owner, "保留", purpose="compaction")
    put(owner, "旧命名", purpose="session_naming")
    policy.limits = (0, 1024**2)
    assert not put(owner, "关闭期间", purpose="session_naming")
    assert len(summary(owner).items) == 1
    assert len(list(directory.glob("*.json"))) == 1
    policy.limits = (1, 1024**2)
    put(owner, "恢复", purpose="session_naming")
    assert len(summary(owner).items) == 2
