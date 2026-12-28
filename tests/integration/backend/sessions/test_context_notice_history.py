"""真实消息与 pending reminder 经派发后产生轻量标记，详情仍读原 Item。"""

import asyncio
import base64
import json
from contextlib import aclosing
from functools import partial
from threading import Event

import httpx
import pytest
from fastapi import HTTPException

from app.api.deps import get_llm_request_log_reader
from app.core.path_utils import workspace_context
from app.core.trace_middleware import TraceMiddleware
from app.domain.itemized.hashing import contribution_content_hash_and_length
from app.prompting import internal_message_factory
from app.prompting.validation import parse_root_section
from app.schemas.internal_v2.session import SessionCreateRequest
from app.schemas.internal_v2.turn import (
    TranscriptContextNoticesDTO,
    TurnHistoryLoadRequest,
)
from app.services.business.runtime_reminder import submit_runtime_reminder
from app.services.infrastructure.message_stream_store import MessageStreamWriter
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.store import (
    dispatched_reminder_anchors,
)
from tests.integration.backend.sessions.fork_execution_source import (
    fork_execution_message as fork_execution_message,  # noqa: PLC0414
)
from tests.integration.backend.sessions.test_cold_rollout_history import (
    history_client as history_client,  # noqa: PLC0414
)
from tests.integration.backend.sessions.test_rollout_fork_modes import (
    _fork_request,
    _production_fork_context,
)
from tests.integration.backend.sessions.test_rollout_fork_modes import (
    fork_gateway_request_context as fork_gateway_request_context,  # noqa: PLC0414
)
from tests.integration.backend.sessions.test_rollout_fork_modes import (
    production_fork_container as production_fork_container,  # noqa: PLC0414
)
from tests.integration.backend.sessions.test_thread_runtime_runner import (
    RuntimeCase,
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


@pytest.fixture
async def notice_client(history_client: httpx.AsyncClient, recording_runtime_case: RuntimeCase):
    from app.main import app as workspace_app

    application = history_client._transport.app
    application.add_middleware(TraceMiddleware, component="workspace_backend")
    application.add_exception_handler(HTTPException, workspace_app.exception_handlers[HTTPException])
    container = recording_runtime_case.runner.container
    application.dependency_overrides[get_llm_request_log_reader] = lambda: container.llm_request_log_reader
    yield history_client


@pytest.mark.parametrize("mode", ["last_completed_turn_fork", "view_prefix_fork", "full_rollout_copy"])
async def test_fork_retains_context_metadata_and_frozen_body_after_source_deletion(
    production_fork_container, fork_execution_message, mode,
) -> None:
    container = production_fork_container
    context = _production_fork_context(container)
    guidance = container.workspace_root / "AGENTS.md"
    guidance.write_text("# 冻结来源\n\nFORK_CONTEXT_SOURCE：历史应保留此版本。\n", encoding="utf-8")
    source = await container.session_service.create(SessionCreateRequest(title="上下文历史来源"))
    await fork_execution_message(container, source.session_id, content="生成可独立继承的上下文历史")
    source_thread = container.session_service.path_resolver.main_thread_id(source.session_id)
    page_request = TurnHistoryLoadRequest(direction="tail")
    original = container.checkpointer.load_history(source.session_id, source_thread, page_request)
    markers = [part for turn in original.items for part in turn.response_items if part.kind == "context_notice"]
    workspace_marker = next(part for part in markers if part.context_source_id == "agents:workspace")
    assert workspace_marker.context_source_tracking_at_seal == "tracked"
    frozen = {}
    for marker in markers:
        reference = marker.context_content_ref
        assert reference.kind == "sealed_contribution"
        frozen[marker.id] = container.checkpointer.read_context_contribution(
            source.session_id, source_thread, historical_owner=(reference.session_id, reference.thread_id),
            assembly_id=reference.assembly_id, contribution_id=reference.contribution_id,
        )
    assert any("FORK_CONTEXT_SOURCE" in body for body in frozen.values() if isinstance(body, str))
    request = await _fork_request(context, source.session_id, creation_kind="new_session_main", mode=mode)
    result = await container.session_context_fork_service.fork(request)
    guidance.write_text("当前版本不应替代冻结来源。\n", encoding="utf-8")
    await container.session_service.path_resolver.delete_subtree(
        idempotency_key=f"delete-marker-source:{source.session_id}", root_node_id=source.session_id,
    )
    with RolloutCheckpointSaver(container.session_service.path_resolver.sessions_root) as cold:
        restored = cold.load_history(result.session.session_id, result.thread_id, page_request)
        inherited = [part for turn in restored.items for part in turn.response_items if part.kind == "context_notice"]
        assert inherited == markers
        for marker in inherited:
            reference = marker.context_content_ref
            assert reference.kind == "sealed_contribution"
            assert cold.read_context_contribution(
                result.session.session_id, result.thread_id,
                historical_owner=(reference.session_id, reference.thread_id),
                assembly_id=reference.assembly_id, contribution_id=reference.contribution_id,
            ) == frozen[marker.id]


async def test_slow_model_registration_shares_committed_notices_before_frame_and_snapshot(
    recording_runtime_case: RuntimeCase, notice_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = recording_runtime_case
    container = case.runner.container
    (case.runner.workspace / "AGENTS.md").write_text("# 慢写时仍须交接工作区指引", encoding="utf-8")
    session, thread = await _session(case.runner)
    store, history = container.message_stream_store, container.session_turn_history_service
    release = Event()
    reply, model_requested = asyncio.Event(), asyncio.Event()
    started = asyncio.get_running_loop().create_future()
    register = container.checkpointer.register_model_call
    commit = MessageStreamWriter.commit

    def slow_register(*args, **kwargs):
        assert release.wait(15)
        return register(*args, **kwargs)

    async def record_event(writer, kind, *args, **kwargs):
        event = await commit(writer, kind, *args, **kwargs)
        if kind == "model.started":
            started.set_result(event)
        return event

    async def hold_reply():
        model_requested.set()
        await reply.wait()

    monkeypatch.setattr(container.checkpointer, "register_model_call", slow_register)
    monkeypatch.setattr(MessageStreamWriter, "commit", record_event)
    case.before_model_reply = hold_reply
    with workspace_context(container.workspace_id, case.runner.workspace, session_catalog=container.session_catalog):
        response = await notice_client.post(f"/api/v1/sessions/{session}/threads/{thread}/messages",
            json=with_message_run_operation_id({"message": {"content": "核对慢写虚线"}, "run": {}}))
        assert response.status_code == 200, response.text
        job = container.job_service._jobs[response.json()["data"]["job_id"]]
        try:
            async with asyncio.timeout(12):
                event = await started
                await model_requested.wait()
                # 已发出真实模型请求，消息流也已提交，但此时直接查询仍会得到空投影。
                assert await history.transcript_context_notices(session, thread, event) is None

                def observe(cursor):
                    return aclosing(store.thread_records(
                        session_id=session, thread_id=thread, turn_stream_id=event["turn_stream_id"],
                        stream_epoch=store.stream_epoch(event["turn_stream_id"]) if cursor else None,
                        after_seq=cursor, read_history_version=partial(history.transcript_version, session, thread),
                        read_context_notices=partial(history.transcript_context_notices, session, thread),
                    ))

                async with observe(event["event_seq"] - 1) as live, observe(0) as snapshot:
                    assert await anext(live) == await anext(snapshot)
                    async with asyncio.TaskGroup() as group:
                        first = group.create_task(anext(live))
                        second = group.create_task(anext(snapshot))
                        done, _ = await asyncio.wait((first, second), timeout=0.25)
                        release.set()
                    assert not done, "登记提交前已越过上下文标记"
                    for marker in (first.result(), second.result()):
                        assert isinstance(marker, TranscriptContextNoticesDTO)
                        assert sum(item.context_source_id == "agents:workspace" for item in marker.items) == 1
                    assert first.result().items == second.result().items
                    assert await anext(live) == event
                    assert (await anext(snapshot))["type"] == "stream.snapshot"
        finally:
            release.set()
            reply.set()
            await asyncio.wait_for(asyncio.shield(job.task), 20)
        assert job.status.value == "completed", job.error_message


async def test_inspect_frozen_contribution_from_real_dispatched_request(
    recording_runtime_case: RuntimeCase, notice_client: httpx.AsyncClient,
) -> None:
    case = recording_runtime_case
    container = case.runner.container
    guidance = case.runner.workspace / "AGENTS.md"
    guidance.write_text("# 真实冻结来源\n\nCONTEXT_SOURCE_BEFORE_REMOVAL\n", encoding="utf-8")
    session_id, thread_id = await _session(case.runner)
    base = f"/api/v1/sessions/{session_id}/threads/{thread_id}"
    with workspace_context(container.workspace_id, case.runner.workspace, session_catalog=container.session_catalog):
        response = await notice_client.post(base + "/messages", json=with_message_run_operation_id({
            "message": {"content": "检查真实来源正文"}, "run": {},
        }))
        assert response.status_code == 200, response.text
        job = container.job_service._jobs[response.json()["data"]["job_id"]]
        await asyncio.wait_for(asyncio.shield(job.task), 20)
        assert job.status.value == "completed", job.error_message
        snapshot = case.model_dispatches[-1].snapshot
        history = await notice_client.post(base + "/history", json={"direction": "tail"})
        assert history.status_code == 200, history.text
        parts = [part for turn in history.json()["data"]["items"] for part in turn["response_items"]
                 if part["kind"] == "context_notice"]
        assert parts
        assert all(part["context_model_call_id"] == snapshot.model_call_id for part in parts)
        turn = history.json()["data"]["items"][0]
        marker = next(part for part in parts if part["context_source_id"] == "agents:workspace")
        goal = next(part for part in parts if part["context_source_id"] == "instruction:persistent-tasks")
        assert marker["context_source_tracking_at_seal"] == "tracked"
        assert goal["context_source_tracking_at_seal"] == "tracked"
        assert next(part for part in parts if part["context_source_id"] == "mcp-tool-guidance:v1")[
            "context_source_tracking_at_seal"] == "tracked"
        assert not any(part["context_source_id"] == "instruction:goal-control" for part in parts)
        assert marker["context_anchor"] == "before_user_message"
        assert marker["context_anchor_ordinal"] == turn["root_logical_item_ordinal"]
        assert goal["context_anchor"] == "before_user_message"
        assert goal["context_anchor_ordinal"] == turn["root_logical_item_ordinal"]
        assert goal["context_call_order"] == marker["context_call_order"]
        assert marker["source"]["item_id"] is None
        assert marker["text"] == ""
        selected = next(entry for entry in snapshot.selection
                        if entry.contribution_id == marker["context_content_ref"]["contribution_id"])
        source = next(value for value in snapshot.contributions if value.contribution_id == selected.contribution_id)
        reference = {"kind": "sealed_contribution", "session_id": snapshot.session_id,
                     "thread_id": snapshot.thread_id, "assembly_id": snapshot.assembly_id,
                     "contribution_id": source.contribution_id}
        assert marker["context_content_ref"] == reference
        assert marker["context_source_revision"] == source.source_revision
        assert marker["context_content_length"] == source.content_length
        response = await notice_client.post(base + "/items/inspect", json={"operation": "content", "content_ref": reference})
        assert response.status_code == 200, response.text
        result = response.json()["data"]
        assert result["location"] is None
        assert result["content_ref"] == reference
        assert len(result["contents"]) == 1
        body = result["contents"][0]["content"]
        assert result["contents"][0]["language"] == "plaintext"
        assert contribution_content_hash_and_length(source.contribution_kind, body) == (source.content_hash, source.content_length)
        # 同时核对真正发送的 wire，不仅验证读取 helper 消费了手工 manifest。
        envelopes = [parse_root_section(message["content"], tag="context_sources") for message in case.model_requests[-1]["messages"]
                     if isinstance(message["content"], str) and message["content"].startswith('<context_sources ')]
        assert any(value["body"] == body for envelope in envelopes for value in envelope["sources"])
        assert "CONTEXT_SOURCE_BEFORE_REMOVAL" in body
        guidance.write_text("当前来源已更改，不得替代历史正文。\n", encoding="utf-8")
        guidance.unlink()
        after_removal = await notice_client.post(base + "/items/inspect", json={"operation": "content", "content_ref": reference})
        assert after_removal.status_code == 200, after_removal.text
        assert after_removal.json()["data"] == result
        for payload in (
            {"operation": "content", "content_ref": reference, "item_id": "not-an-item"},
            {"operation": "location", "content_ref": reference},
            {"operation": "content", "content_ref": {**reference, "item_id": "not-an-item"}},
        ):
            rejected = await notice_client.post(base + "/items/inspect", json=payload)
            assert rejected.status_code == 422, rejected.text


@pytest.mark.parametrize("existing", [False, True], ids=["new-file", "edited-file"])
async def test_agents_change_marker_follows_the_user_whose_request_consumed_it(
    recording_runtime_case: RuntimeCase, notice_client: httpx.AsyncClient, existing: bool,
) -> None:
    case = recording_runtime_case
    container = case.runner.container
    guidance = case.runner.workspace / "AGENTS.md"
    if existing:
        guidance.write_text("# AGENTS\n\nCAUSAL_AGENTS_BASE\n", encoding="utf-8")
    else:
        guidance.unlink(missing_ok=True)
    session_id, thread_id = await _session(case.runner)
    base = f"/api/v1/sessions/{session_id}/threads/{thread_id}"

    async def send(content: str):
        response = await notice_client.post(base + "/messages", json=with_message_run_operation_id({
            "message": {"content": content}, "run": {},
        }))
        assert response.status_code == 200, response.text
        result = response.json()["data"]
        job = container.job_service._jobs[result["job_id"]]
        await asyncio.wait_for(asyncio.shield(job.task), 20)
        assert job.status.value == "completed", job.error_message
        return result["turn_id"]

    with workspace_context(container.workspace_id, case.runner.workspace, session_catalog=container.session_catalog):
        first_turn = await send("先建立旧上下文")
        updated_body = "# AGENTS\n\nCAUSAL_AGENTS_UPDATED\n"
        guidance.write_text(updated_body, encoding="utf-8")
        user_text = "本轮使用新的工作区指引"
        changed_turn = await send(user_text)
        snapshot = case.model_dispatches[-1].snapshot
        wire = case.model_requests[-1]["messages"]
        user_index = next(index for index, message in enumerate(wire) if message["content"] == user_text)
        source_index, block = next(
            (index, block) for index, message in enumerate(wire)
            if isinstance(message["content"], str) and message["content"].startswith("<context_sources ")
            for block in parse_root_section(message["content"], tag="context_sources")["sources"]
            if block["source_identity"] == "agents:workspace" and "CAUSAL_AGENTS_UPDATED" in block["body"]
        )
        assert user_index < source_index and wire[source_index]["role"] == "user"
        assert block["operation"] == ("update" if existing else "activate")
        assert block["representation"] == ("unified_diff" if existing else "full")
        assert "revision" not in block and "base_revision" not in block
        applied, = [source for source in snapshot.seal_binding.source_revisions
                    if source.source_id == "agents:workspace"]

        # 确认后续同版本请求不会复制旧标记；冷历史仍锚定首次消费的那一轮。
        await send("继续沿用同一版本")
        response = await notice_client.post(base + "/history", json={"direction": "tail"})
        assert response.status_code == 200, response.text
        turns = response.json()["data"]["items"]
        consuming = next(turn for turn in turns if turn["turn_id"] == changed_turn)
        matching = [(turn["turn_id"], part) for turn in turns for part in turn["response_items"]
                    if part["context_source_id"] == "agents:workspace"
                    and part["context_source_revision"] == applied.revision]
        assert len(matching) == 1 and matching[0][0] == changed_turn
        marker = matching[0][1]
        assert marker["context_model_call_id"] == snapshot.model_call_id
        assert marker["context_anchor"] == "before_model_call"
        assert marker["context_anchor_ordinal"] == consuming["root_logical_item_ordinal"] + 1
        assert marker["context_call_order"] > 0
        if existing:
            guidance.write_text("# AGENTS\n\nCAUSAL_AGENTS_BASE\n", encoding="utf-8")
            reverted_turn = await send("恢复最初的工作区指引")
            response = await notice_client.post(base + "/history", json={"direction": "tail"})
            assert response.status_code == 200, response.text
            restored_turns = {turn["turn_id"]: turn for turn in response.json()["data"]["items"]}
            initial_marker, reverted_marker = [
                next(part for part in restored_turns[turn]["response_items"]
                     if part["context_source_id"] == "agents:workspace")
                for turn in (first_turn, reverted_turn)
            ]
            assert reverted_marker["context_source_revision"] == initial_marker["context_source_revision"]
            assert reverted_marker["context_content_ref"] != initial_marker["context_content_ref"]


async def test_pending_reminders_are_displayed_once_at_the_consuming_request(
    recording_runtime_case: RuntimeCase, notice_client: httpx.AsyncClient,
) -> None:
    case = recording_runtime_case
    container = case.runner.container
    session_id, thread_id = await _session(case.runner)
    base = f"/api/v1/sessions/{session_id}/threads/{thread_id}"

    async def send(content: str):
        response = await notice_client.post(base + "/messages", json=with_message_run_operation_id({
            "message": {"content": content}, "run": {},
        }))
        assert response.status_code == 200, response.text
        result = response.json()["data"]
        job = container.job_service._jobs[result["job_id"]]
        await asyncio.wait_for(asyncio.shield(job.task), 20)
        assert job.status.value == "completed", job.error_message
        return result

    async def history():
        response = await notice_client.post(base + "/history", json={"direction": "tail"})
        assert response.status_code == 200, response.text
        return response.json()["data"]

    def markers(page):
        return [(turn, part) for turn in page["items"] for part in turn["response_items"]
                if part["kind"] == "context_notice" and "notice-ui-" in part["context_source_id"]]

    with workspace_context(container.workspace_id, case.runner.workspace, session_catalog=container.session_catalog):
        await send("先建立真实执行")
        admission = case.model_admissions[-1]
        for index in range(2):
            reminder = f"保留 <system_reminder> 原文 notice-ui-{index}"
            if index == 1:
                # 长提示用于区分聊天有限预览与 Item 全文读取，不截断持久化原文。
                reminder += "".join(f"\n上下文第 {line} 行：保留这条说明的完整原文。" for line in range(1, 81))
                reminder += "\nCOMPLETE_CONTEXT_TAIL"
            submit_runtime_reminder(checkpointer=container.checkpointer, session_id=session_id, thread_id=thread_id,
                reminder=reminder,
                response_metadata={"source": "interrupt"}, checkpoint_source="interrupt",
                event_identity=f"notice-ui-{index}", execution_id=admission.execution_id)
        assert markers(await history()) == []
        second = await send("继续处理")
        second_call = case.model_dispatches[-1].snapshot.model_call_id
        page = await history()
        notices = markers(page)
        assert len(notices) == 2
        assert {turn["turn_id"] for turn, _ in notices} == {second["turn_id"]}
        assert {part["context_model_call_id"] for _, part in notices} == {second_call}
        assert all(part["context_anchor"] == "before_user_message" for _, part in notices)
        assert all(part["context_anchor_ordinal"] == turn["root_logical_item_ordinal"] for turn, part in notices)
        for _, part in notices:
            assert part["text"] == "" and part["projection"] == "summary"
            response = await notice_client.post(base + "/items/inspect", json={
                "operation": "content", "item_id": part["source"]["item_id"],
            })
            assert response.status_code == 200, response.text
            inspected = response.json()["data"]
            assert inspected["location"]["model_call_id"] == second_call
            assert inspected["location"]["turn_id"] == second["turn_id"]
            assert inspected["contents"][0]["language"] == "plaintext"
            assert "<system_reminder>" in inspected["contents"][0]["content"]
            if "notice-ui-1" in part["context_source_id"]:
                assert "COMPLETE_CONTEXT_TAIL" in inspected["contents"][0]["content"]
        item_id = notices[-1][1]["source"]["item_id"]
        for operation, field in (("request", "request_log"), ("trace", "trace")):
            response = await notice_client.post(base + "/items/inspect", json={
                "operation": operation, "item_id": item_id,
            })
            assert response.status_code == 200, response.text
            inspected = response.json()["data"]
            assert inspected["location"]["model_call_id"] == second_call
            assert inspected[field] is not None
        await send("再次继续，不重复标记旧提示")
        assert len(markers(await history())) == 2
        # 后一轮也包含这批历史，定位仍取首次派发前的顺序及当时的根。
        storage = container.checkpointer._storage
        ids = tuple(part["source"]["item_id"] for _, part in notices)
        with storage.storage.open_read_snapshot(session_id, thread_id) as read:
            anchor = storage.checkpoints.resolve_turn_anchor(read, second["turn_id"], anchor_mode="before")
            assert anchor.prefix.retained_notice_ids == ids
            anchors = dispatched_reminder_anchors(read.connection, anchor.view_id, (*ids, "missing-notice"))
            assert set(anchors) == set(ids)
            assert {root for root, _ in anchors.values()} == {anchor.prefix.item_id}
            assert anchors[ids[0]][1] < anchors[ids[1]][1]


async def test_context_metadata_continuation_keeps_turn_page_and_does_not_read_bodies(
    recording_runtime_case: RuntimeCase, notice_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = recording_runtime_case
    container = case.runner.container
    session_id, thread_id = await _session(case.runner)
    base = f"/api/v1/sessions/{session_id}/threads/{thread_id}"

    async def send(content: str):
        response = await notice_client.post(base + "/messages", json=with_message_run_operation_id({
            "message": {"content": content}, "run": {},
        }))
        assert response.status_code == 200, response.text
        job = container.job_service._jobs[response.json()["data"]["job_id"]]
        await asyncio.wait_for(asyncio.shield(job.task), 20)
        assert job.status.value == "completed", job.error_message
        return response.json()["data"]

    with workspace_context(container.workspace_id, case.runner.workspace, session_catalog=container.session_catalog):
        await send("建立提醒来源执行")
        for index in range(133):
            submit_runtime_reminder(checkpointer=container.checkpointer, session_id=session_id, thread_id=thread_id,
                reminder=f"元数据续页来源 {index}", response_metadata={"source": "interrupt"},
                checkpoint_source="interrupt", event_identity=f"continuation-{index}",
                execution_id=case.model_admissions[-1].execution_id)
        consumed = await send("消费全部提醒")
        response = await notice_client.post(base + "/history", json={"direction": "tail", "turns": 1})
        assert response.status_code == 200, response.text
        page = response.json()["data"]
        assert [turn["turn_id"] for turn in page["items"]] == [consumed["turn_id"]]
        markers = [part for turn in page["items"] for part in turn["response_items"] if part["kind"] == "context_notice"]
        assert len(markers) == 128
        cursor = markers[-1]["context_cursor"]
        assert cursor and not any(part["truncated"] for part in markers)

        def unexpected_body_read(*args, **kwargs):
            pytest.fail("上下文元数据续页不应重读消息或来源正文")

        reader = container.checkpointer._history_reader._context_reader
        with monkeypatch.context() as guard:
            guard.setattr(reader, "read_projection_records_batch", unexpected_body_read)
            guard.setattr(reader, "read_canonical_items", unexpected_body_read)
            response = await notice_client.post(base + "/history", json={"context_cursor": cursor})
        assert response.status_code == 200, response.text
        more = response.json()["data"]
        assert more["items"] == more["summaries"] == more["internal_executions"] == []
        assert more["next_cursor"] is None and not more["has_more"]
        assert more["source_view_revision"] == page["source_view_revision"]
        assert more["context_notices"][0]["owner_id"] == consumed["turn_id"]
        assert more["context_notices"][0]["owner_kind"] == "turn"
        remaining = [part for batch in more["context_notices"] for part in batch["items"]]
        assert len(remaining) == 5
        assert all(part["context_cursor"] is None for part in remaining)
        assert len({part["id"] for part in [*markers, *remaining]}) == 133
        assert [part["context_plan_ordinal"] for part in markers] + [part["context_plan_ordinal"] for part in remaining] == sorted(
            part["context_plan_ordinal"] for part in [*markers, *remaining])
        assert page["before_cursor"] and page["has_before"]

        invalid = await notice_client.post(base + "/history", json={"context_cursor": cursor, "turns": 1})
        assert invalid.status_code == 422
        decoded = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        for field, value, status in (("thread_id", "other-thread", 400),
                                     ("history_view_revision", decoded["history_view_revision"] + 1, 409)):
            changed = base64.urlsafe_b64encode(json.dumps({**decoded, field: value}).encode()).decode().rstrip("=")
            invalid = await notice_client.post(base + "/history", json={"context_cursor": changed})
            assert invalid.status_code == status, invalid.text


async def test_context_marker_after_metadata_first_page_is_located_in_original_history(
    recording_runtime_case: RuntimeCase, notice_client: httpx.AsyncClient,
) -> None:
    case = recording_runtime_case
    container = case.runner.container
    session_id, thread_id = await _session(case.runner)
    base = f"/api/v1/sessions/{session_id}/threads/{thread_id}"
    (case.runner.workspace / "context-anchor.txt").write_text("上下文定位工具步骤", encoding="utf-8")

    async def send(content: str):
        response = await notice_client.post(base + "/messages", json=with_message_run_operation_id({
            "message": {"content": content}, "run": {},
        }))
        assert response.status_code == 200, response.text
        job = container.job_service._jobs[response.json()["data"]["job_id"]]
        await asyncio.wait_for(asyncio.shield(job.task), 20)
        assert job.status.value == "completed", job.error_message
        return response.json()["data"]

    with workspace_context(container.workspace_id, case.runner.workspace, session_catalog=container.session_catalog):
        await send("建立提醒来源")
        for index in range(133):
            submit_runtime_reminder(checkpointer=container.checkpointer, session_id=session_id, thread_id=thread_id,
                reminder=f"首个请求的上下文 {index}", response_metadata={"source": "interrupt"},
                checkpoint_source="interrupt", event_identity=f"anchor-first-{index}",
                execution_id=case.model_admissions[-1].execution_id)
        first_call = True

        def model_reply(_payload):
            nonlocal first_call
            if first_call:
                first_call = False
                # 本次响应尚未收口，多个来源只应在下一次真实派发时按原顺序出现。
                for source_id in ("anchor-later", "anchor-next"):
                    container.checkpointer.register_execution_source(
                        case.model_admissions[-1], source_id=source_id, message_id=source_id,
                        message=internal_message_factory.build(kind="checkpoint_reminder", control=f"定位到第二个请求 {source_id}"),
                    )
                return [
                    {"choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [{
                        "index": 0, "id": "context-anchor-read", "type": "function",
                        "function": {"name": "read_file", "arguments": json.dumps({"path": "context-anchor.txt"})},
                    }]}}]},
                    {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
                ]
            return [
                {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "定位样本完成"}}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            ]

        case.response_chunks = model_reply
        first_dispatch = len(case.model_dispatches)
        consumed = await send("消费来源并继续一个工具步骤")
        calls = [value.snapshot.model_call_id for value in case.model_dispatches[first_dispatch:]]
        assert len(calls) == len(set(calls)) == 2
        window = {"direction": "around", "anchor_turn_id": consumed["turn_id"], "before_turns": 0, "after_turns": 0}
        response = await notice_client.post(base + "/history", json=window)
        assert response.status_code == 200, response.text
        original = response.json()["data"]
        markers = [part for turn in original["items"] for part in turn["response_items"] if part["kind"] == "context_notice"]
        assert len(markers) == 128 and markers[-1]["context_cursor"]
        assert all(part["context_model_call_id"] == calls[0] and part["context_anchor"] == "before_user_message"
                   for part in markers)

        # 同轮来源定位到实际派发的第二个请求，首个请求保持原标记。
        reference = {"model_call_id": calls[1], "anchor": "before_model_call"}
        response = await notice_client.post(base + "/history", json={**window, "anchor_context": reference})
        assert response.status_code == 200, response.text
        located = response.json()["data"]
        target = [part for turn in located["items"] for part in turn["response_items"] if part["kind"] == "context_notice"]
        assert [part["context_source_id"] for part in target] == ["anchor-later", "anchor-next"]
        assert all(part["context_model_call_id"] == calls[1] and part["context_anchor"] == "before_model_call"
                   for part in target)
        turn = located["items"][0]
        final = next(part for part in turn["response_items"] if part["kind"] == "final_text")
        # 首个可见的调用输出也可能是最终消息之前封存的流式 Item。
        assert target[0]["context_before_item_id"]
        assert turn["root_logical_item_ordinal"] < target[0]["context_anchor_ordinal"] <= final["source"]["logical_item_ordinal"]
        assert target[0]["text"] == "" and target[0]["context_cursor"] is None
        assert located["before_cursor"] == original["before_cursor"]
        assert located["after_cursor"] == original["after_cursor"]
        for missing in ({**reference, "anchor": "before_user_message"},
                        {**reference, "model_call_id": case.model_dispatches[0].snapshot.model_call_id}):
            response = await notice_client.post(base + "/history", json={**window, "anchor_context": missing})
            assert response.status_code == 404, response.text
            context = json.loads(response.headers["X-Backyard-Error-Context"])
            assert context["stage"] == "history_locate"
            assert context["target"]["model_call_id"] == missing["model_call_id"]
        # 定点补读的 continuation 仍只服务这个请求／标记，不越界到后面的消费请求。
        response = await notice_client.post(base + "/history", json={**window, "anchor_context": {
            "model_call_id": calls[0], "anchor": "before_user_message",
        }})
        assert response.status_code == 200, response.text
        first = [part for turn in response.json()["data"]["items"] for part in turn["response_items"] if part["kind"] == "context_notice"]
        response = await notice_client.post(base + "/history", json={"context_cursor": first[-1]["context_cursor"]})
        assert response.status_code == 200, response.text
        remaining = [part for batch in response.json()["data"]["context_notices"] for part in batch["items"]]
        assert len(remaining) == 5
        assert all(part["context_model_call_id"] == calls[0] and part["context_cursor"] is None for part in remaining)
