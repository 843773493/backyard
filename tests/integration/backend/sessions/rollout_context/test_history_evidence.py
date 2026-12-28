"""时间取材只消费原历史 owner 的已提交、已可见范围。"""

from datetime import datetime

import pytest
from langchain_core.messages import AIMessage

from app.core.execution_admission_context import execution_admission_scope
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.schemas.internal_v2.history_evidence import HistoryEvidenceRequest
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_time import (
    history_time_candidates,
)
from tests.support.rollout.context_registry import (
    registry_db as registry_db,  # noqa: PLC0414 - 显式注入 pytest fixture
)


@pytest.fixture
def committed_evidence(registry_db):
    saver, session_id, connection, accepted = registry_db
    thread_id = saver._storage.storage.main_thread_id(session_id)
    admission = saver.execution_admission(
        session_id, thread_id=thread_id, execution_id=accepted["initial_execution_id"],
    )
    codec = LangChainMessageCodec()

    def append(*messages: tuple[AIMessage, str]) -> tuple[str, ...]:
        items = tuple(
            item
            for message, timestamp in messages
            for item in codec.items_for_message(
                message, item_sequence=1, message_id=message.id,
                turn_id=accepted["turn_id"], execution_id=accepted["initial_execution_id"], timestamp=timestamp,
            )
        )
        with (
            session_thread_owner_scope(MutationIntentOwner(session_id, thread_id), langgraph_thread_id=thread_id),
            execution_admission_scope(admission, langgraph_thread_id=thread_id),
        ):
            saver.append_items(session_id, items, thread_id=thread_id)
        return tuple(item.item_id for item in items)

    return append, connection, lambda payload: saver.read_history_evidence(session_id, thread_id, payload)


def test_time_evidence_freezes_visibility_and_preserves_same_timestamp_order(committed_evidence):
    append, connection, read = committed_evidence

    append(
        (AIMessage(id="previous-week", content="上一周不在范围内"), "2025-12-28T23:59:59.999999Z"),
        (AIMessage(id="next-week", content="下一周边界不在范围内"), "2026-01-05T08:00:00+08:00"),
    )
    first, second, third, fourth = append(*(
        (AIMessage(id=text, content=text), timestamp)
        for text, timestamp in (
            ("前一微秒", "2025-12-30T00:00:00.999998Z"),
            ("同时刻第一条", "2025-12-31T00:00:00.999999+00:00"),
            ("同时刻第二条", "2025-12-31T08:00:00.999999+08:00"),
            ("后一微秒", "2025-12-31T00:00:01Z"),
        )
    ))
    request = HistoryEvidenceRequest(
        mode="time_range", start=datetime.fromisoformat("2025-12-29T00:00:00+00:00"),
        end=datetime.fromisoformat("2026-01-05T00:00:00+00:00"), limit=2,
    )
    page = read(request)
    assert [item.item_id for item in page.items] == [first, second]
    assert page.next_cursor and not page.complete
    assert connection.execute(
        "SELECT created_at_utc_us FROM item_catalog WHERE item_id IN (?,?,?) ORDER BY item_sequence",
        (second, third, fourth),
    ).fetchall() == [(1767139200999999,), (1767139200999999,), (1767139201000000,)]

    append((AIMessage(id="late", content="回填时间仍晚于冻结提交"), "2025-12-31T00:00:01.001Z"))
    final = read(request.model_copy(update={"cursor": page.next_cursor}))
    assert [item.item_id for item in final.items] == [third, fourth]
    assert final.boundary == page.boundary
    assert final.complete and final.next_cursor is None


def test_evidence_version_must_match_the_visible_item_sequence(committed_evidence, registry_db):
    append, _, read = committed_evidence
    saver, session_id, _, _ = registry_db
    thread_id = saver._storage.storage.main_thread_id(session_id)
    item_id, = append((AIMessage(id="proof", content="原始证据"), "2025-12-31T00:00:00Z"))
    page = read(HistoryEvidenceRequest(
        mode="time_range", start=datetime.fromisoformat("2025-12-30T00:00:00Z"),
        end=datetime.fromisoformat("2026-01-01T00:00:00Z"), limit=1,
    ))
    proof, = page.items
    stale = (item_id, str(int(proof.version) + 1))
    assert saver.missing_history_evidence(session_id, thread_id, ((item_id, proof.version), stale)) == (stale,)


def test_filtered_pages_advance_and_uncovered_large_item_is_reported(committed_evidence):
    append, _connection, read = committed_evidence
    timestamp = "2025-12-31T00:00:00Z"
    append(*(
        (AIMessage(id=f"reasoning-{index}", content=[{"type": "thinking", "thinking": "内部推理"}]), timestamp)
        for index in range(258)
    ))
    oversized, following = append(
        (AIMessage(id="large", content="很长" * (128 * 1024)), timestamp),
        (AIMessage(id="next", content="预算之后仍有正文"), timestamp),
    )
    request = HistoryEvidenceRequest(
        mode="time_range", start=datetime.fromisoformat("2025-12-29T00:00:00+00:00"),
        end=datetime.fromisoformat("2026-01-05T00:00:00+00:00"),
    )
    page = read(request)
    assert page.scanned_candidates == 256 and page.read_bytes == 0
    assert not page.items and page.next_cursor and not page.complete
    final = read(request.model_copy(update={"cursor": page.next_cursor}))
    assert final.oversized_item_ids == (oversized,)
    assert [item.item_id for item in final.items] == [following]
    assert not final.complete and final.next_cursor is None


def test_time_evidence_seeks_first_and_last_page_in_one_large_thread(committed_evidence, monkeypatch, perf):
    append, connection, read = committed_evidence
    count = 2048
    index_name = "item_catalog_created_at_seek"
    first, *_, last = append(*(
        (AIMessage(id=f"seek-{index}", content=f"取材 {index} " + "x" * 256), "2025-12-31T00:00:00Z")
        for index in range(count)
    ))
    access = []

    def observe(database, **kwargs):
        statements = []
        database.set_trace_callback(statements.append)
        try:
            result = history_time_candidates(database, **kwargs)
        finally:
            database.set_trace_callback(None)
        query, = statements
        access[:] = [row[3] for row in database.execute("EXPLAIN QUERY PLAN " + query)]
        return result

    workload = {"items": count, "index_bytes": connection.execute(
        "SELECT SUM(pgsize) FROM dbstat WHERE name=?", (index_name,),
    ).fetchone()[0]}
    request = HistoryEvidenceRequest(
        mode="time_range", start=datetime.fromisoformat("2025-12-29T00:00:00+00:00"),
        end=datetime.fromisoformat("2026-01-05T00:00:00+00:00"), limit=64,
    )
    page = read(request)
    while page.next_cursor is not None:
        tail = request.model_copy(update={"cursor": page.next_cursor})
        page = read(tail)
    assert page.complete and page.items[-1].item_id == last
    assert workload["index_bytes"] > 0

    with monkeypatch.context() as trace:
        trace.setattr("app.services.infrastructure.rollout_history.evidence.history_time_candidates", observe)
        for query in (request, tail):
            read(query)
            seeks = [step for step in access if "SEARCH item_catalog USING INDEX " + index_name in step]
            assert len(seeks) == 2
            assert any("created_at_utc_us=? AND item_sequence>" in step for step in seeks)
            perf.record("metric", "history.evidence.plan", plan="\n".join(access), workload=workload)

    for name, query, expected in (("first", request, first), ("last", tail, last)):
        for sample in range(20):
            with perf.stage(f"history.evidence.{name}", workload=workload) as stats:
                page = read(query)
                stats.update(sample=sample, candidates=page.scanned_candidates, body_bytes=page.read_bytes)
            assert page.items[0 if name == "first" else -1].item_id == expected
            assert page.scanned_candidates <= 256 and page.read_bytes <= 256 * 1024


def test_recent_evidence_rechecks_the_prepared_input_after_an_append(committed_evidence):
    append, _connection, read = committed_evidence
    first, = append((AIMessage(id="before", content="准备时的正文"), "2100-01-01T00:00:00Z"))
    request = HistoryEvidenceRequest(mode="recent", limit=1)
    prepared = read(request)
    assert prepared.boundary and prepared.next_cursor is None
    assert [item.item_id for item in prepared.items] == [first]

    later = append(*(
        (AIMessage(id=f"after-{index}", content="准备之后的正文"), "2100-01-02T00:00:00Z")
        for index in range(257)
    ))
    assert [item.item_id for item in read(request).items] == [later[-1]]
    checked = read(request.model_copy(update={"cursor": prepared.boundary}))
    assert (checked.items, checked.input_id, checked.boundary) == (
        prepared.items, prepared.input_id, prepared.boundary,
    )
