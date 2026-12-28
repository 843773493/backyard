"""从真实消息入口生成 main/child 历史，验证 canonical 正文查询和原 around 读取。"""

import asyncio
import json
from contextlib import closing

import httpx
import pytest

from app.core.path_utils import workspace_context
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import SessionControlStore
from app.domain.itemized.identity.refs import ContextRef, ref_identity
from app.domain.session_catalog import (
    SharedForkPrefix,
    SharedForkSegment,
    ThreadForkCompletion,
)
from app.services.infrastructure.rollout_history import message_search
from tests.integration.backend.sessions.test_cold_rollout_history import (
    history_client as history_client,  # noqa: PLC0414
)
from tests.integration.backend.sessions.test_thread_runtime_runner import (
    RuntimeCase,
    _child,
    _session,
)
from tests.integration.backend.sessions.test_thread_runtime_runner import (
    recording_runtime_case as recording_runtime_case,  # noqa: PLC0414
)
from tests.integration.backend.sessions.test_thread_runtime_runner import (
    runner_case as runner_case,  # noqa: PLC0414
)
from tests.integration.backend.sessions.test_thread_runtime_runner import (
    runtime_case as runtime_case,  # noqa: PLC0414
)
from tests.support.api_helpers import with_message_run_operation_id
from tests.support.sealed_request_audit import assert_ordinary_dispatch


@pytest.fixture
async def search_history(recording_runtime_case: RuntimeCase, history_client: httpx.AsyncClient):
    case = recording_runtime_case
    container = case.runner.container
    session_id, main = await _session(case.runner)
    child = await _child(case, session_id)
    cold = await _child(case, session_id, creation_key="search-cold-child")
    base = f"/api/v1/sessions/{session_id}/threads"
    contents = {
        main: ["只属于 main 的正文"],
        child: ["前缀😀\n" + "长" * 66000 + "定位词\n😀定位词", "第二轮😀定位词" + "后续" * 24],
    }
    accepted = {}
    with workspace_context(container.workspace_id, case.runner.workspace, session_catalog=container.session_catalog):
        for thread_id, values in contents.items():
            for index, content in enumerate(values):
                response = await history_client.post(f"{base}/{thread_id}/messages", json=with_message_run_operation_id({
                    "message": {"content": content}, "run": {},
                }))
                assert response.status_code == 200, response.text
                result = response.json()["data"]
                job = container.job_service._jobs[result["job_id"]]
                await asyncio.wait_for(asyncio.shield(job.task), 20)
                assert job.status.value == "completed", job.error_message
                accepted[thread_id, index] = result
        yield session_id, base, main, child, cold, contents, accepted


async def test_history_skips_damaged_visible_rows_without_losing_the_next_turn(
    runtime_case: RuntimeCase, history_client: httpx.AsyncClient, search_history,
) -> None:
    session_id, base, _main, child, _cold, contents, accepted = search_history
    reader = runtime_case.runner.saver._context_reader
    endpoint = f"{base}/{child}/history"

    async def page(**payload):
        response = await history_client.post(endpoint, json=payload)
        assert response.status_code == 200, response.text
        return response.json()["data"]

    first = accepted[child, 0]["turn_id"]
    second = accepted[child, 1]["turn_id"]
    original = await page(direction="tail", turns=2)
    previous, latest = original["items"]
    assert not previous["history_gaps"] and latest["turn_id"] == second
    ids = [previous["root_input_item_id"], next(part["id"] for part in previous["response_items"] if part["final"])]
    with reader.open_snapshot(session_id, child) as snapshot:
        offsets = dict(snapshot.connection.execute(
            "SELECT item_id,jsonl_offset FROM item_catalog WHERE item_id IN (?,?)", ids,
        ))
        path = snapshot.jsonl_path
    undamaged = path.read_bytes()
    try:
        with path.open("r+b") as stream:
            for item_id in ids:
                stream.seek(offsets[item_id])
                stream.write(b"\xff")
        damaged = path.read_bytes()
        tail = await page(direction="tail", turns=1)
        assert tail["items"] == [latest] and tail["has_before"]
        older = await page(direction="before", cursor=tail["before_cursor"], turns=1)
        assert not older["has_before"]
        detail, = older["items"]
        assert detail["turn_id"] == first and not detail["user_messages"] and not detail["final_response"]
        assert not any(part["id"] in ids for part in detail["response_items"])
        gaps = detail["history_gaps"]
        assert {entry["item_id"] for entry in gaps} == set(ids)
        assert all(entry["reason"] == "invalid_record" and entry["logical_item_ordinal"] is not None for entry in gaps)
        assert older["summaries"][0]["history_gaps"] == gaps
        reopened = await page(direction="tail", turns=2)
        assert reopened["items"] == [detail, latest]
        assert latest["user_messages"][0]["content"] == contents[child][1]
        selected = await page(direction="tail", turns=2, include=["input_preview"])
        assert [entry["item_id"] for entry in selected["summaries"][0]["history_gaps"]] == ids[:1]
        assert path.read_bytes() == damaged
    finally:
        path.write_bytes(undamaged)


async def test_message_search_uses_exact_canonical_owner_and_resumes_positions(
    runtime_case: RuntimeCase, history_client: httpx.AsyncClient, search_history,
) -> None:
    session_id, base, main, child, cold, contents, accepted = search_history
    saver = runtime_case.runner.saver
    cold_root = saver._storage.storage.root(session_id, thread_id=cold)
    assert not cold_root.exists()
    cold_response = await history_client.post(f"{base}/{cold}/history/search", json={"query": "定位词"})
    assert cold_response.status_code == 200, cold_response.text
    assert cold_response.json()["data"] == {
        "session_id": session_id, "thread_id": cold, "items": [],
        "cursor": None, "complete": True, "limited_reason": None, "scanned_items": 0, "scanned_bytes": 0,
    }
    assert not cold_root.exists()
    main_response = await history_client.post(f"{base}/{main}/history/search", json={"query": "定位词"})
    assert main_response.status_code == 200, main_response.text
    assert main_response.json()["data"]["items"] == []
    assert main_response.json()["data"]["complete"]

    all_hits, cursor = [], None
    for _ in range(4):
        response = await history_client.post(f"{base}/{child}/history/search", json={
            "query": "定位词", "limit": 1, **({"cursor": cursor} if cursor else {}),
        })
        assert response.status_code == 200, response.text
        envelope = response.json()
        assert envelope["request_id"] == "request-cold-history"
        page = envelope["data"]
        assert page["thread_id"] == child
        assert page["scanned_bytes"] <= message_search.MAX_SEARCH_BYTES
        all_hits.extend(page["items"])
        cursor = page["cursor"]
        if page["complete"]:
            assert cursor is None and page["limited_reason"] is None
            break
        assert cursor and page["limited_reason"] == "result_limit"
    else:
        pytest.fail("三处命中的独立正文游标未能收敛")
    assert len(all_hits) == 3
    assert [hit["message_id"] for hit in all_hits] == [accepted[child, 0]["message_id"]] * 2 + [accepted[child, 1]["message_id"]]
    for index, hit in enumerate(all_hits):
        source = contents[child][0 if index < 2 else 1]
        reference = hit["reference"]
        assert source[reference["start_codepoint"]:reference["end_codepoint"]] == "定位词"
        assert len(hit["preview"]) <= 240
        assert source[hit["preview_start_codepoint"]:][:len(hit["preview"])] == hit["preview"]
        response = await history_client.post(f"{base}/{child}/history", json={
            "direction": "around", "anchor_turn_id": hit["turn_id"], "anchor_message": reference,
            "before_turns": 0, "after_turns": 0,
        })
        assert response.status_code == 200, response.text
        located = response.json()["data"]
        assert located["thread_id"] == child
        assert located["located_message"] == {
            "turn_id": hit["turn_id"], "message_id": hit["message_id"], "role": "user",
            "reference": reference, "content": source,
            "tool_call_id": None, "tool_name": None,
        }
        assert [turn["turn_id"] for turn in located["items"]] == [hit["turn_id"]]
    assert all_hits[0]["reference"]["start_codepoint"] > 65536
    assistant = await history_client.post(f"{base}/{child}/history/search", json={"query": "真实编译图回复"})
    assert assistant.status_code == 200, assistant.text
    assert [hit["role"] for hit in assistant.json()["data"]["items"]] == ["assistant", "assistant"]
    assert len(runtime_case.model_admissions) == 3


async def test_message_search_limits_and_stale_references_are_explicit(
    runtime_case: RuntimeCase, history_client: httpx.AsyncClient, search_history, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _session_id, base, main, child, _cold, _contents, accepted = search_history
    query = {"query": "定位词", "limit": 1}
    response = await history_client.post(f"{base}/{child}/history/search", json=query)
    assert response.status_code == 200, response.text
    page = response.json()["data"]
    cursor, hit = page["cursor"], page["items"][0]
    for thread, payload in ((main, {**query, "cursor": cursor}), (child, {**query, "query": "其它", "cursor": cursor})):
        rejected = await history_client.post(f"{base}/{thread}/history/search", json=payload)
        assert rejected.status_code == 400, rejected.text
    for thread, turn, reference in (
        (main, hit["turn_id"], hit["reference"]),
        (child, accepted[child, 1]["turn_id"], hit["reference"]),
        (child, hit["turn_id"], {**hit["reference"], "item_sequence": hit["reference"]["item_sequence"] + 1}),
        (child, hit["turn_id"], {**hit["reference"], "end_codepoint": 999999}),
    ):
        rejected = await history_client.post(f"{base}/{thread}/history", json={
            "direction": "around", "anchor_turn_id": turn, "anchor_message": reference,
        })
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["detail"]["code"] == "stale_turn_reference"
    with monkeypatch.context() as patch:
        patch.setattr(message_search, "MAX_SEARCH_ITEMS", 1)
        limited = await history_client.post(f"{base}/{child}/history/search", json={"query": "不存在"})
        assert limited.status_code == 200, limited.text
        assert limited.json()["data"]["limited_reason"] == "scan_limit"
        assert limited.json()["data"]["cursor"] and not limited.json()["data"]["complete"]
    with monkeypatch.context() as patch:
        patch.setattr(message_search, "MAX_SEARCH_BYTES", 64)
        limited = await history_client.post(f"{base}/{child}/history/search", json=query)
        assert limited.status_code == 200, limited.text
        assert limited.json()["data"]["limited_reason"] == "item_size_limit"
        assert limited.json()["data"]["cursor"] is None and not limited.json()["data"]["complete"]
        assert limited.json()["data"]["scanned_bytes"] == 0
    # 新输入必须走产品入口推进历史版本，不能手改数据库来制造 stale。
    container = runtime_case.runner.container
    next_message = await history_client.post(f"{base}/{child}/messages", json=with_message_run_operation_id({"message": {"content": "新输入"}, "run": {}}))
    assert next_message.status_code == 200, next_message.text
    job = container.job_service._jobs[next_message.json()["data"]["job_id"]]
    await asyncio.wait_for(asyncio.shield(job.task), 20)
    assert job.status.value == "completed", job.error_message
    stale = await history_client.post(f"{base}/{child}/history/search", json={**query, "cursor": cursor})
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "stale_turn_cursor"


async def test_thread_find_walks_both_directions_with_scoped_cursors(
    history_client: httpx.AsyncClient, search_history, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _session_id, base, _main, child, _cold, contents, accepted = search_history
    endpoint = f"{base}/{child}/history/search"

    async def find(query="定位词", *, direction="before", scopes=("user",), anchor=None, cursor=None):
        navigation = {"direction": direction, "scopes": list(scopes)}
        if anchor is not None:
            navigation["anchor"] = anchor
        response = await history_client.post(endpoint, json={
            "query": query, "limit": 1, "navigation": navigation, **({"cursor": cursor} if cursor else {}),
        })
        assert response.status_code == 200, response.text
        return response.json()["data"]

    def anchor_at(hit, edge):
        reference = hit["reference"]
        return {"item_id": reference["item_id"], "codepoint": reference[f"{edge}_codepoint"]}

    newest, = (await find())["items"]
    assert newest["message_id"] == accepted[child, 1]["message_id"]
    last, = (await find(anchor=anchor_at(newest, "start")))["items"]
    assert last["message_id"] == accepted[child, 0]["message_id"]
    assert last["reference"]["start_codepoint"] == contents[child][0].rindex("定位词")
    first, = (await find(anchor=anchor_at(last, "start")))["items"]
    assert first["reference"]["start_codepoint"] == contents[child][0].index("定位词")
    assert (await find(direction="after", anchor=anchor_at(first, "end")))["items"] == [last]
    assert (await find(anchor=anchor_at(first, "start")))["complete"]
    assert (await find(anchor={"turn_id": last["turn_id"]}))["items"] == [last]

    final, = (await find("真实编译图回复", scopes=("final",)))["items"]
    assert final["role"] == "assistant"
    assert (await find("真实编译图回复", scopes=("assistant",)))["items"] == []
    assert (await find("真实编译图回复", scopes=("user",)))["items"] == []

    with monkeypatch.context() as patch:
        patch.setattr(message_search, "MAX_SEARCH_ITEMS", 1)
        partial = await find("不存在")
        assert partial["limited_reason"] == "scan_limit"
        assert partial["scanned_items"] == 1 and partial["items"] == []
        finished = await find("不存在", cursor=partial["cursor"])
        assert finished["complete"] and finished["scanned_items"] == 1
        rejected = await history_client.post(endpoint, json={
            "query": "不存在", "cursor": partial["cursor"],
            "navigation": {"direction": "after", "scopes": ["user"]},
        })
        assert rejected.status_code == 400, rejected.text


@pytest.mark.parametrize("runner_case", [{"request_log_records": 2}], indirect=True)
async def test_item_inspection_uses_exact_owner_and_reads_only_selected_body(
    runtime_case: RuntimeCase, history_client: httpx.AsyncClient, search_history, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.deps import get_llm_request_log_reader

    _session_id, base, main, child, _cold, contents, accepted = search_history
    case = runtime_case
    container = case.runner.container
    history_client._transport.app.dependency_overrides[get_llm_request_log_reader] = lambda: container.llm_request_log_reader
    reader = case.runner.saver._context_reader
    original = reader.read_canonical_items
    reads = []

    def read_selected(snapshot, *, item_ids=None, max_item_bytes=None):
        assert item_ids is not None, "Item 操作不得物化整段历史"
        reads.append(tuple(item_ids))
        return original(snapshot, item_ids=item_ids, max_item_bytes=max_item_bytes)

    monkeypatch.setattr(reader, "read_canonical_items", read_selected)
    with workspace_context(container.workspace_id, case.runner.workspace, session_catalog=container.session_catalog):
        endpoint = f"{base}/{child}/items/inspect"
        response = await history_client.post(endpoint, json={
            "operation": "location", "message_id": accepted[child, 0]["message_id"],
        })
        assert response.status_code == 200, response.text
        location = response.json()["data"]["location"]
        assert location["item_id"] and location["turn_id"]
        assert location["semantic_kind"] == "user_input"
        assert reads == [], "复制定位地址只查身份索引"
        metadata = await history_client.post(endpoint, json={"operation": "content_metadata", "item_id": location["item_id"]})
        assert metadata.status_code == 200, metadata.text
        assert metadata.json()["data"]["contents"] == [{
            "name": "content", "language": "markdown", "encoding": "utf-8",
            "content": None, "uri": None, "mime_type": None,
        }]
        assert reads == [(location["item_id"],)], "仅定点解析所选 Item 的格式"
        reads.clear()
        response = await history_client.post(endpoint, json={"operation": "content", "item_id": location["item_id"]})
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["contents"][0]["content"] == contents[child][0]
        assert reads == [(location["item_id"],)]
        raw = await history_client.post(endpoint, json={"operation": "raw_content", "item_id": location["item_id"]})
        assert raw.status_code == 200, raw.text
        assert raw.json()["data"]["contents"][0]["content"] == contents[child][0]
        assert raw.json()["data"]["contents"][0]["language"] == "plaintext"
        assert reads == [(location["item_id"],)] * 2
        wrong = await history_client.post(f"{base}/{main}/items/inspect", json={"operation": "raw_content", "item_id": location["item_id"]})
        assert wrong.status_code == 404, wrong.text
        assert reads == [(location["item_id"],)] * 2
        both = await history_client.post(endpoint, json={"operation": "location", "item_id": location["item_id"], "message_id": "wrong"})
        assert both.status_code == 422
        request = await history_client.post(endpoint, json={"operation": "request", "item_id": location["item_id"]})
        assert request.status_code == 200, request.text
        from app.schemas.internal_v2.llm_request_log import LLMRequestLogReferenceDTO
        reference = LLMRequestLogReferenceDTO.model_validate(request.json()["data"]["request_log"]["reference"])
        assert container.llm_request_log_reader.locate(reference).record.job_id == location["job_id"]
        trace = await history_client.post(endpoint, json={"operation": "trace", "item_id": location["item_id"]})
        assert trace.status_code == 200, trace.text
        from app.schemas.internal_v2.trace_search import TraceReferenceDTO
        reference = TraceReferenceDTO.model_validate(trace.json()["data"]["trace"]["reference"])
        located = container.trace_event_store.locate(reference)
        assert located.record.thread_id == child and located.record.type == "job_started"
        assert reads == [(location["item_id"],)] * 2, "请求和 Trace 定位不补读 Item 正文"


async def test_inherited_item_inspection_reads_only_frozen_members(
    runtime_case: RuntimeCase, history_client: httpx.AsyncClient, search_history, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.deps import (
        get_llm_request_log_reader,
        get_session_context_fork_service,
    )
    from app.core.execution_identity import (
        reset_current_gateway_id,
        set_current_gateway_id,
    )

    session_id, base, main, child, cold, contents, accepted = search_history
    container = runtime_case.runner.container
    history_client._transport.app.dependency_overrides[get_llm_request_log_reader] = lambda: container.llm_request_log_reader
    history_client._transport.app.dependency_overrides[get_session_context_fork_service] = (
        lambda: container.session_context_fork_service
    )
    saver = runtime_case.runner.saver
    reader = saver._context_reader
    cold_root = saver._storage.storage.root(session_id, thread_id=cold)

    async def locate(thread_id, message_id):
        response = await history_client.post(f"{base}/{thread_id}/items/inspect", json={
            "operation": "location", "message_id": message_id,
        })
        assert response.status_code == 200, response.text
        return response.json()["data"]["location"]["item_id"]

    def segment(thread_id, item_id):
        with reader.open_snapshot(session_id, thread_id) as snapshot:
            view_id = reader.active_view_id(snapshot)
            (cutoff,) = snapshot.connection.execute(
                "SELECT context_ordinal FROM context_view_items WHERE view_id=? AND item_id=?",
                (view_id, item_id),
            ).fetchone()
            (commit_cutoff,) = snapshot.connection.execute(
                "SELECT MAX(commit_id) FROM storage_commits WHERE status='committed'",
            ).fetchone()
            return SharedForkSegment(thread_id=thread_id, rollout_id=snapshot.rollout_id, view_id=view_id,
                                     context_cutoff=cutoff, commit_cutoff=commit_cutoff)

    original = reader.read_canonical_items
    reads = []

    def read_selected(snapshot, *, item_ids=None, max_item_bytes=None):
        assert item_ids is not None
        reads.append((snapshot.thread_id, tuple(item_ids)))
        return original(snapshot, item_ids=item_ids, max_item_bytes=max_item_bytes)

    monkeypatch.setattr(reader, "read_canonical_items", read_selected)
    with workspace_context(container.workspace_id, runtime_case.runner.workspace, session_catalog=container.session_catalog):
        main_item = await locate(main, accepted[main, 0]["message_id"])
        selected = await locate(child, accepted[child, 0]["message_id"])
        excluded = await locate(child, accepted[child, 1]["message_id"])
        first = accepted[main, 0]["turn_id"]
        with reader.open_snapshot(session_id, main) as snapshot:
            main_final = reader.read_turn_projections(snapshot, reader.resolve_chain(snapshot), [first])[first]["final_item_id"]
        ancestry = (segment(main, main_final), segment(child, selected))
        source = ancestry[-1]
        selected_turn = accepted[child, 0]["turn_id"]
        excluded_turn = accepted[child, 1]["turn_id"]
        with reader.open_frozen_segment(session_id, source) as (snapshot, chain):
            bounds = reader.read_history_snapshot_bounds(snapshot, chain)
            assert bounds.upper_turn_ordinal == 1
            rows, has_more = reader.read_context_turn_page(
                snapshot, chain, direction="tail", anchor_ordinal=None, upper_ordinal=bounds.upper_turn_ordinal, limit=2,
            )
            assert [row[0] for row in rows] == [selected_turn]
            assert not has_more
            assert [row[0] for row in reader.read_context_turn_ids(
                snapshot, chain, [selected_turn, excluded_turn],
            )] == [selected_turn]
            projection = reader.read_turn_projections(snapshot, chain, [selected_turn])[selected_turn]
            assert projection["status"] == "truncated"
            live = reader.read_turn_projections(
                snapshot, reader.resolve_chain(snapshot), [selected_turn],
            )[selected_turn]
            assert live["status"] == "completed"
            assert projection["updated_at"] < live["updated_at"]
            assert projection["activity_stats"]["duration_ms"] is None
            assert not projection["final_items"]
            assert projection["final_message_sequence"] is None
            assert "first_model_request" not in projection
            assert not reader.read_context_notices(snapshot, chain, turn_ids=[selected_turn], execution_ids=[])
            records = reader.read_projection_records_batch(snapshot, chain=chain, turn_ids=[selected_turn])
            assert len(records[selected_turn]) == 1
            assert records[selected_turn][0]["message_id"] == accepted[child, 0]["message_id"]
            final_item_id = live["final_item_id"]
        through_final = segment(child, final_item_id)
        with reader.open_frozen_segment(session_id, through_final) as (snapshot, chain):
            projection = reader.read_turn_projections(snapshot, chain, [selected_turn])[selected_turn]
            assert projection["status"] == "completed"
            assert projection["final_item_id"] == final_item_id
            call_id = projection["first_model_request"]["model_call_id"]
            assert call_id == live["first_model_request"]["model_call_id"]
            notices = reader.read_context_notices(snapshot, chain, turn_ids=[selected_turn], execution_ids=[])
            assert notices and {notice.model_call_id for notice in notices} == {call_id}
            (root_commit,) = snapshot.connection.execute(
                "SELECT commit_id FROM item_catalog WHERE item_id=?", (selected,),
            ).fetchone()
        # 让 context 范围覆盖较晚的载体，确认所有实际读入口还受冻结提交边界约束。
        source = through_final.model_copy(update={"commit_cutoff": root_commit})
        ancestry = (*ancestry[:-1], source)
        prefix = SharedForkPrefix(
            source_thread_id=child, source_rollout_id=source.rollout_id, source_view_id=source.view_id,
            source_view_revision=0, anchor_item_id=selected, anchor_mode="inclusive",
            has_dependencies=True, segments=ancestry,
        )
        completion = ThreadForkCompletion(
            target_session_id=session_id, target_thread_id=cold, shared_prefix=prefix,
        )
        # 只预置原发布回执。源数据和目标 HTTP 读取走实际 Catalog、SQLite 与 JSONL。
        session_node = container.session_service.path_resolver.resolve_session_node(session_id)
        with closing(SessionControlStore(session_node / CONTROL_DATABASE_NAME)) as control, control.connection:
            control.connection.execute(
                "UPDATE thread_creation_records SET purpose='fork',request_intent_json=?,fork_completion_json=? "
                "WHERE child_thread_id=?",
                (json.dumps({
                    "source_session_id": session_id, "source_thread_id": child, "storage_mode": "shared_prefix",
                    "request": {"mode": "view_prefix_fork", "anchor_item_id": selected, "anchor_mode": "inclusive"},
                }), completion.frozen_json(), cold),
            )

        assert await locate(cold, accepted[main, 0]["message_id"]) == main_item
        assert reads == []
        response = await history_client.post(f"{base}/{cold}/items/inspect", json={
            "operation": "raw_content", "item_id": selected,
        })
        assert response.status_code == 200, response.text
        assert response.json()["data"]["contents"][0]["content"] == contents[child][0]
        response = await history_client.post(f"{base}/{cold}/items/inspect", json={
            "operation": "content", "item_id": excluded,
        })
        assert response.status_code == 404, response.text
        assert reads == [(child, (selected,))]
        assert not cold_root.exists()

        response = await history_client.post(f"{base}/{cold}/history/search", json={"query": "正文"})
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["thread_id"] == cold and data["complete"]
        assert [hit["reference"]["item_id"] for hit in data["items"]] == [main_item]
        assert (child, (excluded,)) not in reads
        assert not cold_root.exists()

        async def history(**payload):
            response = await history_client.post(f"{base}/{cold}/history", json=payload)
            assert response.status_code == 200, response.text
            data = response.json()["data"]
            assert data["thread_id"] == cold
            return data

        trace = await history_client.post(f"{base}/{cold}/items/inspect", json={
            "operation": "trace", "item_id": main_final,
        })
        assert trace.status_code == 200, trace.text
        assert trace.json()["data"]["trace"]["reference"]["thread_id"] == main
        def forbid_log_body_scan(*_args):
            pytest.fail("已登记的原 ModelCall 应直接定位请求日志")

        with monkeypatch.context() as patch:
            patch.setattr(container.llm_request_log_reader, "_read_bytes", forbid_log_body_scan)
            for item_id in (main_item, main_final):
                request_payload = {"operation": "request", "item_id": item_id}
                original_request = await history_client.post(f"{base}/{main}/items/inspect", json=request_payload)
                frozen_request = await history_client.post(f"{base}/{cold}/items/inspect", json=request_payload)
                assert original_request.status_code == 200, original_request.text
                assert frozen_request.status_code == 200, frozen_request.text
                assert frozen_request.json()["data"]["request_log"] == original_request.json()["data"]["request_log"]
        for item_id, operation in ((selected, "request"), (final_item_id, "content")):
            outside_item = await history_client.post(f"{base}/{cold}/items/inspect", json={
                "operation": operation, "item_id": item_id,
            })
            assert outside_item.status_code == 404, outside_item.text
        response = await history_client.post(f"{base}/{cold}/history/search", json={"query": "真实编译图回复"})
        assert response.status_code == 200, response.text
        assert {hit["turn_id"] for hit in response.json()["data"]["items"]} == {first}
        assert (child, (final_item_id,)) not in reads
        with reader.open_snapshot(session_id, child) as snapshot:
            notices = reader.read_context_notices(snapshot, reader.resolve_chain(snapshot), turn_ids=[selected_turn], execution_ids=[])
        excluded_notice = next(notice for notice in notices if notice.contribution_id)
        inherited = await history(turn_ids=[first])
        marker = next(part for part in inherited["items"][0]["response_items"]
            if part["kind"] == "context_notice" and part["context_content_ref"]["kind"] == "sealed_contribution")
        payload = {"operation": "content", "content_ref": marker["context_content_ref"]}
        original_body = await history_client.post(f"{base}/{main}/items/inspect", json=payload)
        assert original_body.status_code == 200, original_body.text
        frozen_body = await history_client.post(f"{base}/{cold}/items/inspect", json=payload)
        assert frozen_body.status_code == 200, frozen_body.text
        assert frozen_body.json()["data"] == original_body.json()["data"]
        outside_body = await history_client.post(f"{base}/{cold}/items/inspect", json={
            "operation": "content", "content_ref": {
                "kind": "sealed_contribution", "session_id": session_id, "thread_id": child,
                "assembly_id": excluded_notice.assembly_id, "contribution_id": excluded_notice.contribution_id,
            },
        })
        assert outside_body.status_code == 404, outside_body.text
        tail = await history(direction="tail", turns=1)
        assert [(row["turn_id"], row["ordinal"], row["status"]) for row in tail["items"]] == [
            (selected_turn, 2, "truncated"),
        ]
        assert tail["items"][0]["started_at"] is None
        assert tail["items"][0]["completed_at"] is None
        before = await history(direction="before", turns=1, cursor=tail["before_cursor"])
        assert [(row["turn_id"], row["ordinal"]) for row in before["items"]] == [(first, 1)]
        assert not before["has_before"]
        bootstrap = await history_client.get(f"/api/v1/sessions/{session_id}/bootstrap", params={"thread_id": cold})
        assert bootstrap.status_code == 200, bootstrap.text
        assert bootstrap.json()["data"]["latest_turn"]["turn_id"] == selected_turn
        detail = await history(turn_ids=[selected_turn], include=["user", "final_response"],
            source_view_id=tail["source_view_id"], source_view_revision=tail["source_view_revision"])
        assert detail["items"][0]["final_response"] == ""
        assert detail["items"][0]["user_messages"][0]["content"].startswith("前缀")
        # 截点后的输出和下一轮用户输入均无读取资格。损坏这两行也不能泄露缺口身份。
        with reader.open_snapshot(session_id, child) as snapshot:
            path = snapshot.jsonl_path
            offsets = snapshot.connection.execute(
                "SELECT jsonl_offset FROM item_catalog WHERE item_id IN (?,?)", (final_item_id, excluded),
            ).fetchall()
        assert len(offsets) == 2
        original_bytes = path.read_bytes()
        try:
            with path.open("r+b") as stream:
                for offset, in offsets:
                    stream.seek(offset)
                    stream.write(b"\xff")
            frozen = await history(turn_ids=[selected_turn], include=["user", "final_response"],
                source_view_id=tail["source_view_id"], source_view_revision=tail["source_view_revision"])
            assert frozen == detail
            assert frozen["items"][0]["history_gaps"] == []
        finally:
            path.write_bytes(original_bytes)

        around = await history(direction="around", anchor_item_id=selected, before_turns=1, after_turns=0)
        assert [row["turn_id"] for row in around["items"]] == [first, selected_turn]
        assert around["located_item"]["item_id"] == selected
        outline = await history(turn_ids=[selected_turn], include=["activity_outline"],
            source_view_id=tail["source_view_id"], source_view_revision=tail["source_view_revision"])
        assert outline["items"][0]["response_items"] == []
        outside = await history_client.post(f"{base}/{cold}/history", json={"direction": "around", "anchor_item_id": excluded})
        assert outside.status_code == 404, outside.text
        assert not cold_root.exists()

        fork_source = f"/api/v1/sessions/{session_id}/fork-source-point"
        for field, anchor in (("item_id", selected), ("turn_id", selected_turn), ("upper_bound_item_id", selected)):
            response = await history_client.get(fork_source, params={
                "thread_id": cold, "source_view_id": tail["source_view_id"], "quick": "true", field: anchor,
            })
            assert response.status_code == 200, response.text
            point = response.json()["data"]
            assert point["anchor_item_id"] == selected and point["source_view_id"] == source.view_id
        outside_fork = await history_client.get(fork_source, params={
            "thread_id": cold, "source_view_id": tail["source_view_id"], "item_id": final_item_id, "quick": "true",
        })
        assert outside_fork.status_code == 400, outside_fork.text
        assert not cold_root.exists()

        # 只预置祖先的测试坐标。再次分支走实际创建、发布和幂等回执。
        gateway = set_current_gateway_id("gateway_6c8b2f9317a5a2c6c4569958b1e23d84")
        try:
            fork_url = f"/api/v1/sessions/{session_id}/fork-context"
            request_body = {
                "idempotency_key": "publish-inherited-prefix",
                "source_uri": point["source_uri"], "target_container_uri": point["child_container_uri"],
                "source_view_id": point["source_view_id"], "anchor_item_id": selected,
            }
            created = await history_client.post(fork_url, json=request_body)
            assert created.status_code == 200, created.text
            published = created.json()["data"]
            retry = await history_client.post(fork_url, json=request_body)
            assert retry.status_code == 200, retry.text
            assert retry.json()["data"] == published
            conflict = await history_client.post(fork_url, json={**request_body, "relationship": "detached"})
            assert conflict.status_code == 409, conflict.text
            grandchild = published["thread_id"]
            assert not saver._storage.storage.root(session_id, thread_id=grandchild).exists()
            assert await locate(grandchild, accepted[main, 0]["message_id"]) == main_item
            assert await locate(grandchild, accepted[child, 0]["message_id"]) == selected
            lineage = await history_client.get(f"{base}/{grandchild}/fork-origin")
            assert lineage.status_code == 200, lineage.text
            assert lineage.json()["data"]["anchor_preview"].startswith("前缀")
            prefix = reader.shared_fork_segments(session_id, grandchild)
            assert [entry.thread_id for entry in prefix] == [main, child]
            assert prefix[1].commit_cutoff == root_commit
        finally:
            reset_current_gateway_id(gateway)

        response = await history_client.post(f"{base}/{cold}/history/search", json={"query": "定位词", "limit": 1})
        assert response.status_code == 200, response.text
        cold_cursor = response.json()["data"]["cursor"]
        assert cold_cursor

        response = await history_client.post(f"{base}/{cold}/messages", json=with_message_run_operation_id({
            "message": {"content": "本地定位词"}, "run": {},
        }))
        assert response.status_code == 200, response.text
        queued = response.json()["data"]
        job = container.job_service._jobs[queued["job_id"]]
        await asyncio.wait_for(asyncio.shield(job.task), 20)
        assert job.status.value == "completed", job.error_message
        local_item = await locate(cold, queued["message_id"])
        request = json.dumps(runtime_case.model_requests[-1], ensure_ascii=False)
        selected_positions = [request.index(value) for value in (
            contents[main][0], "😀定位词", "本地定位词",
        )]
        assert selected_positions == sorted(selected_positions)
        assert "第二轮😀定位词" not in request
        storage = saver._storage.storage
        # 正式封存读取目标上下文 refs，冻结可见性仍由实际物理段决策。
        local_body, = storage.read_items(session_id, cold, item_ids=[local_item])
        first_body, = storage.read_items(session_id, main, item_ids=[main_item])
        selected_body, excluded_body = storage.read_items(session_id, child, item_ids=[selected, excluded])
        bodies = (first_body, selected_body, local_body)
        refs = tuple(ContextRef.canonical_item(body, session_id=session_id, thread_id=cold) for body in bodies)
        resolved = storage.read_ref_items(session_id, cold, refs=refs)
        assert tuple(resolved[ref_identity(ref)] for ref in refs) == bodies
        excluded_ref = ContextRef.canonical_item(excluded_body, session_id=session_id, thread_id=cold)
        with pytest.raises(KeyError, match=excluded):
            storage.read_ref_items(session_id, cold, refs=(*refs, excluded_ref))
        # 读取真实续聊已提交的选集，核对继承成员及当前请求，排除切点之后的来源。
        summary, = saver.list_context_assembly_summaries(session_id, cold)
        sealed = saver.get_context_assembly(session_id, cold, assembly_id=summary.assembly_id)
        selected_refs = {entry.ref.ref_id: entry.ref for entry in sealed.selection
                         if entry.included and entry.ref.ref_type == "canonical_item"}
        assert excluded not in selected_refs
        for body in bodies:
            ref = selected_refs[body.item_id]
            assert ref.item_sequence == body.item_sequence
            assert "content_hash" not in ref.to_dict()
        assert_ordinary_dispatch(saver, sealed, runtime_case.model_requests[-1])
        stale = await history_client.post(f"{base}/{cold}/history/search", json={
            "query": "定位词", "limit": 1, "cursor": cold_cursor,
        })
        assert stale.status_code == 409, stale.text

        local_turn = queued["turn_id"]
        head = await history(direction="head", turns=1)
        middle = await history(direction="after", turns=1, cursor=head["after_cursor"])
        last = await history(direction="after", turns=1, cursor=middle["after_cursor"])
        assert [page["items"][0]["turn_id"] for page in (head, middle, last)] == [first, selected_turn, local_turn]
        assert [page["items"][0]["ordinal"] for page in (head, middle, last)] == [1, 2, 3]
        assert sorted({page["items"][0]["root_logical_item_ordinal"] for page in (head, middle, last)}) == [
            page["items"][0]["root_logical_item_ordinal"] for page in (head, middle, last)
        ]
        assert not last["has_after"]
        stream = await container.message_stream_store.open_existing(
            session_id=session_id, thread_id=cold, turn_id=local_turn,
        )
        events = await container.message_stream_store.list_events(
            session_id=session_id, turn_stream_id=stream.turn_stream_id,
        )
        dispatch = next(event for event in events if event["type"] == "model.started")
        live_notices = await container.session_turn_history_service.transcript_context_notices(session_id, cold, dispatch)
        assert live_notices is not None and live_notices.items
        persisted_notices = {part["id"]: part for part in last["items"][0]["response_items"] if part["kind"] == "context_notice"}
        for part in live_notices.items:
            assert part.context_anchor_ordinal == persisted_notices[part.id]["context_anchor_ordinal"]
            assert part.context_anchor_ordinal >= last["items"][0]["root_logical_item_ordinal"]
        stale_history = await history_client.post(f"{base}/{cold}/history", json={
            "direction": "before", "cursor": tail["before_cursor"],
        })
        assert stale_history.status_code == 409, stale_history.text

        cursor = None
        for expected in (selected, selected, local_item):
            response = await history_client.post(f"{base}/{cold}/history/search", json={
                "query": "定位词", "limit": 1, "cursor": cursor,
            })
            assert response.status_code == 200, response.text
            data = response.json()["data"]
            assert data["thread_id"] == cold and data["cursor"]
            assert [hit["reference"]["item_id"] for hit in data["items"]] == [expected]
            cursor = data["cursor"]
            if expected == selected:
                match, = data["items"]
                located = await history(direction="around", anchor_turn_id=match["turn_id"],
                    anchor_message=match["reference"], before_turns=1, after_turns=1)
                assert [row["turn_id"] for row in located["items"]] == [first, selected_turn, local_turn]
                assert located["located_message"]["content"] == contents[child][0]
        response = await history_client.post(f"{base}/{cold}/history/search", json={
            "query": "定位词", "navigation": {
                "direction": "before", "scopes": ["user"],
                "anchor": {"item_id": local_item, "codepoint": 0},
            },
        })
        assert response.status_code == 200, response.text
        assert [hit["reference"]["item_id"] for hit in response.json()["data"]["items"]] == [selected]
        assert (child, (excluded,)) not in reads

        response = await history_client.post(f"{base}/{cold}/messages", json=with_message_run_operation_id({
            "message": {"content": "共享分支第二次续聊"}, "run": {},
        }))
        assert response.status_code == 200, response.text
        job = container.job_service._jobs[response.json()["data"]["job_id"]]
        await asyncio.wait_for(asyncio.shield(job.task), 20)
        assert job.status.value == "completed", job.error_message
        request = json.dumps(runtime_case.model_requests[-1], ensure_ascii=False)
        selected_positions = [request.index(value) for value in (
            contents[main][0], "😀定位词", "本地定位词", "共享分支第二次续聊",
        )]
        assert selected_positions == sorted(selected_positions)
        assert "第二轮😀定位词" not in request
        with storage.open_read_snapshot(session_id, cold) as snapshot:
            inherited_ids = snapshot.connection.execute(
                "SELECT item_id FROM item_catalog WHERE item_id IN (?, ?)", (main_item, selected),
            ).fetchall()
        assert inherited_ids == []
