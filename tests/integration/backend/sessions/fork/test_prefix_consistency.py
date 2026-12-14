"""通过真实消息、回放与写锁屏障验证前缀捕获的一致性。"""

from __future__ import annotations

import asyncio
import io
import json
import math
import shutil
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

import pytest

from app.core.filesystem import native_io_path
from app.domain.itemized.epoch.source_protocol import parse_source_blocks
from app.schemas.internal_v2.message import MessageReplayAccepted
from app.schemas.internal_v2.session import (
    SessionForkResultDTO,
    SessionForkSourcePointDTO,
)
from app.services.infrastructure.rollout_context.fork import (
    prefix_artifact,
    snapshot_copy,
    source_snapshot,
)
from app.services.infrastructure.rollout_context.storage.catalog.view_items.store import (
    append_members,
)
from app.services.infrastructure.rollout_context.storage.checkpoint_lineage import (
    DeltaHistoryReader,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    _RolloutFileLock,
)
from tests.integration.backend.sessions.fork.test_task_context import (
    _first_response_item,
    _send_thread,
    _wire_text,
)
from tests.integration.backend.sessions.fork.test_task_context import (
    deadlines as deadlines,  # noqa: PLC0414 - 复用固定60秒fork监督器
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    RuntimeSourceCase,
    _job,
    _send,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    source_case as source_case,  # noqa: PLC0414 - 复用真实服务及model_stream
)
from tests.support.api_helpers import create_session
from tests.support.fork_deadline import ForkDeadlineRegistry


@pytest.mark.parametrize("source_case", [
    {"managed_gateway": True},
    {"managed_gateway": True, "model_protocol": "responses", "responses_prefix_features": True},
], ids=["chat", "responses"], indirect=True)
async def test_fork_first_turn_pre_dispatch_failure_replay_preserves_wire_prefix(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    source = await create_session(case.client, "保留已派发前缀")
    config = json.loads((case.workspace / ".boxteam/workspace.jsonc").read_text())
    api_mode = config["profiles"]["provider.primary"]["settings"]["model_options"]["api_mode"]
    native = api_mode["protocol"] == "responses"
    first_answer: dict[str, object] = {"content": "冻结截点回答"}
    if native:
        first_answer["reasoning"] = {
            "type": "reasoning", "id": "rs_frozen_fork_prefix", "summary": [],
            "encrypted_content": "synthetic-encrypted-fork-reasoning",
        }
    _, tail_call = await case.plan(source, [first_answer, {"content": "截点外回答"}])
    initial = await _send(case, source, "冻结截点提问")
    source_thread = (await _job(case, initial["job_id"]))["thread_id"]
    anchor = _first_response_item(case, source, source_thread)
    tail = await _send(case, source, "截点外提问")
    await _job(case, tail["job_id"])
    point_response = await case.client.get(f"/api/v1/sessions/{source}/fork-source-point", params={
        "thread_id": source_thread, "item_id": anchor, "anchor_mode": "inclusive",
    })
    assert point_response.status_code == 200, point_response.text
    point = SessionForkSourcePointDTO.model_validate(point_response.json()["data"])
    fork_response = await case.client.post(f"/api/v1/sessions/{source}/fork-context", json={
        "idempotency_key": "fork-first-turn-failure-replay",
        "source_uri": point.source_uri, "source_view_id": point.source_view_id,
        "source_view_revision": point.source_view_revision, "anchor_item_id": point.anchor_item_id,
        "target_container_uri": point.main_container_uri, "anchor_mode": "inclusive",
        "mode": "view_prefix_fork", "creation_kind": "new_session_main",
    })
    assert fork_response.status_code == 200, fork_response.text
    forked = SessionForkResultDTO.model_validate(fork_response.json()["data"])
    target, target_thread = forked.session.session_id, forked.thread_id
    assert target != source and target_thread != source_thread

    def fail_model_build(*_args: object, **_kwargs: object) -> None:
        raise OSError("fork 首发模型构建失败")

    with monkeypatch.context() as patch:
        patch.setattr("app.runtime.provider_model.build_model_from_provider", fail_model_build)
        failed = await _send(case, target, "回退前失败输入")
        job = await _job(case, failed["job_id"], "failed")
        assert "provider_id=primary, model_id=default" in job["error_message"]
        assert "error=OSError" in job["error_message"]
    assert case.call_count(target, target_thread) == 0
    assert case.sql(target, target_thread, "SELECT assembly_id FROM context_assemblies WHERE session_id=?", (target,)) == []

    replay_call, = await case.plan(target, [{"content": "回退后正常回答"}], thread_id=target_thread)
    response = await case.client.post(f"/api/v1/sessions/{target}/messages/{failed['message_id']}/replay", json={
        "action": "edit_and_continue", "content": "回退后新输入", "acknowledge_context_only": True,
    })
    assert response.status_code == 200, response.text
    replayed = MessageReplayAccepted.model_validate(response.json()["data"])
    assert replayed.thread_id == target_thread
    await _job(case, replayed.job_id)

    source_request, replay_request = case.request(tail_call), case.request(replay_call)
    if native:
        source_wire = source_request["input"]
        cut, = (index for index, message in enumerate(source_wire)
                if message == {"role": "user", "content": [{"type": "input_text", "text": "截点外提问"}]})
        assert any(message.get("encrypted_content") == "synthetic-encrypted-fork-reasoning"
                   for message in source_wire[:cut])
        assert replay_request["input"][:cut] == source_wire[:cut]
        assert replay_request["input"][cut:] == [
            {"role": "user", "content": [{"type": "input_text", "text": "回退后新输入"}]},
        ]
        assert replay_request["tools"] == source_request["tools"]
        assert replay_request["prompt_cache_key"] == source_request["prompt_cache_key"] == source
        return
    source_wire = source_request["messages"]
    cut, = (index for index, message in enumerate(source_wire)
            if message == {"role": "user", "content": "截点外提问"})
    original = source_wire[:cut]
    replay = replay_request["messages"]
    assert original[0]["role"] == "system"
    assert {block.operation for block in parse_source_blocks(original[0]["content"])} == {"activate"}
    assert any(message["role"] == "user" and message["content"].startswith("<context_sources ")
               for message in original[1:-1])
    assert replay[:len(original)] == original
    assert replay[len(original):] == [{"role": "user", "content": "回退后新输入"}]


@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_prefix_fork_does_not_read_unrelated_tail_or_clone_source_databases(
    source_case: RuntimeSourceCase, deadlines: ForkDeadlineRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session = await create_session(case.client, "旧回复分支 I/O")
    await case.plan(session, [{"content": "kept-prefix-answer"},
                              {"content": "excluded-tail-answer " + "无关后续正文。" * 4096}])
    first = await _send(case, session, "kept-prefix-question")
    thread = (await _job(case, first["job_id"]))["thread_id"]
    anchor = _first_response_item(case, session, thread)
    tail = await _send(case, session, "excluded-tail-question")
    await _job(case, tail["job_id"])
    tail_item, tail_offset, tail_length = case.sql(
        session, thread,
        "SELECT item_id,jsonl_offset,jsonl_length FROM item_catalog "
        "WHERE semantic_kind='assistant_output' AND item_id<>? ORDER BY item_sequence DESC LIMIT 1",
        (anchor,),
    )[0]
    storage = case.container.checkpointer._storage.storage
    source_root = storage.root(session, thread_id=thread)
    source_session_node = storage.fork_paths.session_node(session)
    jsonl = native_io_path(source_root / "rollout.jsonl")
    with jsonl.open("rb") as stream:
        stream.seek(tail_offset)
        assert b"excluded-tail-answer" in stream.read(tail_length)
    point = await case.client.get(
        f"/api/v1/sessions/{session}/fork-source-point",
        params={"thread_id": thread, "item_id": anchor, "quick": True},
    )
    assert point.status_code == 200, point.text
    source_point = point.json()["data"]
    assert source_point["anchor_item_id"] == anchor
    assert source_point["resource_anchor_mode"] == "inclusive"
    child_container_uri = source_point["child_container_uri"]
    key = "old-reply-prefix-source-io"
    body = {
        "idempotency_key": key, "mode": "view_prefix_fork", "creation_kind": "new_session_main",
        "source_uri": source_point["source_uri"], "target_container_uri": child_container_uri,
        "source_view_id": source_point["source_view_id"],
        "source_view_revision": source_point["source_view_revision"],
        "anchor_item_id": anchor, "anchor_mode": "inclusive",
    }

    tail_reads: list[tuple[int, int]] = []
    whole_jsonl_copies: list[int] = []
    database_copies: list[str] = []
    noise_detail_reads: list[str] = []
    source_reads: dict[str, list[tuple[int, int]]] = {}
    source_buffered_reads: list[str] = []
    sqlite_steps: dict[str, int] = {}
    stage = ""
    open_path, copyfile = Path.open, shutil.copyfile
    sqlite_snapshot = source_snapshot.copy_live_sqlite_snapshot
    connect = storage._connect
    catalog = case.container.session_service.path_resolver.catalog_store
    reserve_creation = catalog.create_or_get_creation_record
    creation_reservations: Counter[str] = Counter()

    def observe_creation_reservation(**kwargs):
        creation_reservations[stage] += 1
        return reserve_creation(**kwargs)

    def observe_connect(thread_id, checkpoint_ns, *, session_id, **kwargs):
        connection = connect(thread_id, checkpoint_ns, session_id=session_id, **kwargs)
        if session_id == session and thread_id == thread and kwargs.get("read_only"):
            def count():
                sqlite_steps[stage] = sqlite_steps.get(stage, 0) + 10
                return 0
            connection.set_progress_handler(count, 10)
        return connection

    def observe_open(path, mode="r", *args, **kwargs):
        if "noise-detail" in path.name and mode == "rb":
            noise_detail_reads.append(str(path))
        stream = open_path(path, mode, *args, **kwargs)
        if native_io_path(path) == jsonl and mode == "rb":
            if not isinstance(stream, io.FileIO):
                source_buffered_reads.append(stage)
            read = stream.read

            def observe_read(size=-1):
                position = stream.tell()
                data = read(size)
                source_reads.setdefault(stage, []).append((position, len(data)))
                start = max(position, tail_offset)
                end = min(position + len(data), tail_offset + tail_length)
                if start < end:
                    tail_reads.append((start, end))
                return data

            stream.read = observe_read
        return stream

    def observe_copyfile(source, destination, **kwargs):
        if native_io_path(Path(source)) == jsonl:
            whole_jsonl_copies.append(jsonl.stat().st_size)
        return copyfile(source, destination, **kwargs)

    def observe_sqlite_snapshot(source, destination, **kwargs):
        if source in {source_root, source_session_node}:
            database_copies.append("rollout-index" if source == source_root else "session-control")
        return sqlite_snapshot(source, destination, **kwargs)

    clock = asyncio.get_running_loop().time
    samples = []
    anchor_queries = {
        "explicit": {"thread_id": thread, "item_id": anchor, "quick": True,
                     "source_view_id": source_point["source_view_id"]},
        "item-only": {"thread_id": thread, "item_id": anchor, "quick": True},
    }
    durable = []
    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", observe_open)
        patch.setattr(shutil, "copyfile", observe_copyfile)
        patch.setattr(source_snapshot, "copy_live_sqlite_snapshot", observe_sqlite_snapshot)
        patch.setattr(storage, "_connect", observe_connect)
        patch.setattr(catalog, "create_or_get_creation_record", observe_creation_reservation)
        for size in (0, 2048):
            if size:
                _add_unrelated_history(source_root, source_point["source_view_id"], anchor, size)
            for scope, query in anchor_queries.items():
                stage = f"preflight-{scope}-{size}"
                for _ in range(20):
                    sqlite_steps[stage] = 0
                    started = clock()
                    checked = await case.client.get(f"/api/v1/sessions/{session}/fork-source-point", params=query)
                    elapsed = clock() - started
                    assert checked.status_code == 200, checked.text
                    expected_title = f"旧回复分支 I/O-{len(durable) + 1}"
                    assert checked.json()["data"] == {**source_point, "title": expected_title}
                    samples.append({"stage": stage, "seconds": elapsed, "vm_steps": sqlite_steps[stage],
                                    "request_id": checked.headers["X-Request-ID"]})
                stage = f"capture-{scope}-{size}"
                operation = f"{key}-{scope}-{size}"
                deadline = deadlines.for_operation(target=child_container_uri, operation_key=operation)
                submit = {**body, "idempotency_key": operation}
                if scope == "item-only":
                    del submit["source_view_id"]
                started = clock()
                response = await deadline.wait(
                    case.client.post(f"/api/v1/sessions/{session}/fork-context", json=submit), "发布旧回复前缀",
                )
                assert response.status_code == 200, response.text
                deadline.complete()
                result = response.json()["data"]
                durable.append({"stage": stage, "request_id": response.headers["X-Request-ID"],
                                "seconds": clock() - started, "vm_steps": sqlite_steps[stage], "result": result})

    for entry in durable:
        result = entry["result"]
        assert creation_reservations[entry["stage"]] == 1, creation_reservations
        assert result["anchor_item_id"] == anchor
        target_session, target_thread = result["session"]["session_id"], result["thread_id"]
        assert result["session"]["parent_session_id"] == session
        target_items = {item.item_id for item in storage.read_items(target_session, target_thread)}
        assert anchor in target_items and tail_item not in target_items
        assert not case.sql(target_session, target_thread, "SELECT checkpoint_id FROM checkpoints WHERE checkpoint_id LIKE 'noise-%'")
        assert not case.sql(target_session, target_thread, "SELECT control_id FROM control_events WHERE control_id LIKE 'noise-%'")
        assert not case.sql(target_session, target_thread, "SELECT detail_ref FROM context_plan_details WHERE detail_id LIKE 'noise-%'")
    warm = {}
    for scope in anchor_queries:
        for size in (0, 2048):
            stage = f"preflight-{scope}-{size}"
            times = sorted(row["seconds"] for row in samples if row["stage"] == stage)
            warm[stage] = {"p50": times[math.ceil(len(times) * .5) - 1],
                           "p95": times[math.ceil(len(times) * .95) - 1], "max": times[-1]}
    measured = {
        "anchor_item_id": anchor, "warm_preflight": warm, "preflight_samples": samples, "publications": durable,
        "source_reads": source_reads,
        "source_jsonl_bytes": jsonl.stat().st_size, "unrelated_item_range": [tail_offset, tail_offset + tail_length],
        "unrelated_item_reads": tail_reads, "whole_source_jsonl_copies": whole_jsonl_copies,
        "source_sqlite_snapshots": database_copies, "noise_detail_reads": noise_detail_reads,
        "source_buffered_reads": source_buffered_reads,
        "target_creation_reservations": dict(creation_reservations),
    }
    case.write_actual("prefix-fork-source-io", measured)
    assert not (tail_reads or whole_jsonl_copies or database_copies or noise_detail_reads or source_buffered_reads), measured
    for scope in anchor_queries:
        for phase in ("preflight", "capture"):
            small, large = (f"{phase}-{scope}-{size}" for size in (0, 2048))
            assert sqlite_steps[large] <= sqlite_steps[small] + 1000, (small, sqlite_steps)
        reads = source_reads[f"capture-{scope}-2048"]
        assert reads == source_reads[f"capture-{scope}-0"]
        assert len(reads) == len(set(reads)), reads
    assert all(result["p95"] <= .5 and result["max"] <= 1.5 for result in warm.values()), warm


@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_prefix_fork_reuses_shared_assembly_nodes_and_checkpoint_bases(
    source_case: RuntimeSourceCase, deadlines: ForkDeadlineRegistry, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = source_case
    session = await create_session(case.client, "共享正文前缀")
    long_reply = "共享封存节点的正文 " * 64
    await case.plan(session, [{"content": f"selected-answer-{n} " + long_reply} for n in range(6)])
    evidence = []
    for size, extra in ((2, 2), (6, 4)):
        for number in range(size - extra, size):
            sent = await _send(case, session, f"selected-question-{number}")
            thread = (await _job(case, sent["job_id"]))["thread_id"]
        point_response = await case.client.get(f"/api/v1/sessions/{session}/fork-source-point",
                                               params={"thread_id": thread, "mode": "last_completed_turn_fork"})
        assert point_response.status_code == 200, point_response.text
        point = point_response.json()["data"]
        operation = f"shared-prefix-dependencies-{size}"
        body = {**{field: point[field] for field in ("source_uri", "source_view_id", "source_view_revision")},
                "idempotency_key": operation, "mode": "last_completed_turn_fork", "creation_kind": "new_child_thread",
                "target_container_uri": point["child_container_uri"]}
        target, measured = await _measure_shared_capture(case, session, thread, body, deadlines, monkeypatch)
        call, = await case.plan(session, [{"content": "shared-prefix-successor-answer"}], thread_id=target)
        sent = await _send_thread(case, session, target, "shared-prefix-successor-question")
        await _job(case, sent["job_id"])
        text = _wire_text(case.request(call)["messages"])
        assert all(f"selected-answer-{number} " in text for number in range(size))
        assert "shared-prefix-successor-question" in text
        evidence.append({**measured, "turns": size, "successor_call": call, "successor_job_id": sent["job_id"]})
    case.write_actual("prefix-fork-shared-dependencies", {"cases": evidence})
    assert len(evidence[1]["canonical_node_reads"]) > len(evidence[0]["canonical_node_reads"])
    smaller, larger = (sum(count - 1 for count in item["checkpoint_references"].values()) for item in evidence)
    assert larger > smaller > 0


async def _measure_shared_capture(case, session, thread, body, deadlines, monkeypatch):
    storage = case.container.checkpointer._storage.storage
    source_connections = set()
    deadline = deadlines.for_operation(target=body["target_container_uri"], operation_key=body["idempotency_key"])
    canonical = {row[0] for row in case.sql(session, thread,
        "SELECT node_id FROM assembly_content_nodes WHERE json_extract(body_json,'$.kind')='canonical'")}
    canonical_reads = Counter()
    checkpoint_reads = Counter()
    checkpoint_requests = Counter()
    source_select, target_select, target_prune = [], [], []
    connect, read_step, step_path = storage._connect, DeltaHistoryReader._read_step, DeltaHistoryReader.path
    select, select_again, prune = prefix_artifact.select_view_prefix, snapshot_copy.select_view_prefix, snapshot_copy.prune_view_prefix

    def trace(statement):
        if statement.startswith("SELECT body_json FROM assembly_content_nodes"):
            node = statement.rsplit("'", 2)[1]
            if node in canonical:
                canonical_reads[node] += 1

    def observe_connect(thread_id, checkpoint_ns, *, session_id, **kwargs):
        connection = connect(thread_id, checkpoint_ns, session_id=session_id, **kwargs)
        if (session_id, thread_id) == (session, thread) and kwargs.get("read_only"):
            source_connections.add(connection)
            connection.set_trace_callback(trace)
        return connection

    def observe_read(reader, namespace, checkpoint_id):
        if reader.connection in source_connections:
            checkpoint_reads[checkpoint_id] += 1
        return read_step(reader, namespace, checkpoint_id)

    def observe_path(reader, checkpoint_id, **kwargs):
        result = step_path(reader, checkpoint_id, **kwargs)
        if reader.connection in source_connections:
            checkpoint_requests.update(result)
        return result

    def observe_select(*args, **kwargs):
        source_select.append(1)
        return select(*args, **kwargs)

    def observe_target_select(*args, **kwargs):
        target_select.append(1)
        return select_again(*args, **kwargs)

    def observe_prune(*args, **kwargs):
        target_prune.append(1)
        return prune(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(storage, "_connect", observe_connect)
        patch.setattr(DeltaHistoryReader, "_read_step", observe_read)
        patch.setattr(DeltaHistoryReader, "path", observe_path)
        patch.setattr(prefix_artifact, "select_view_prefix", observe_select)
        patch.setattr(snapshot_copy, "select_view_prefix", observe_target_select)
        patch.setattr(snapshot_copy, "prune_view_prefix", observe_prune)
        response = await deadline.wait(case.client.post(f"/api/v1/sessions/{session}/fork-context", json=body),
                                       "发布共享依赖前缀")
        assert response.status_code == 200, response.text
        deadline.complete()
    target = response.json()["data"]["thread_id"]
    assert source_select == [1] and not target_select and not target_prune
    assert canonical_reads and max(canonical_reads.values()) == 1, canonical_reads
    assert checkpoint_reads and max(checkpoint_reads.values()) == 1, checkpoint_reads
    assert max(checkpoint_requests.values()) > 1, checkpoint_requests
    return target, {
        "canonical_node_reads": dict(canonical_reads),
        "checkpoint_step_reads": dict(checkpoint_reads),
        "checkpoint_references": dict(checkpoint_requests),
        "request_id": response.headers["X-Request-ID"],
        "target_reselection": len(target_select),
        "target_prune": len(target_prune),
    }


def _add_unrelated_history(rollout: Path, view_id: str, anchor: str, count: int) -> None:
    """同时放大当前视图尾部的成员块和独立分支索引，不改变所选范围。"""
    with closing(sqlite3.connect(rollout / "index.sqlite")) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        logical_start, context_start = connection.execute(
            "SELECT MAX(logical_item_ordinal)+1,MAX(context_ordinal)+1 FROM context_view_items WHERE view_id=?",
            (view_id,),
        ).fetchone()
        # 真实无关正文已由普通聊天写入。放大尾部只注入定位索引；越界物化必然失败。
        append_members(connection, view_id, (
            (f"noise-tail-{i}", logical_start + i, 1, "canonical", 1, context_start + i) for i in range(count)
        ))
        columns = [row[1] for row in connection.execute("PRAGMA table_info(checkpoints)")]
        expressions = ("?" if column in {"checkpoint_id", "branch_id", "view_id"} else column for column in columns)
        template = connection.execute(
            "SELECT checkpoint_id FROM checkpoints ORDER BY commit_id LIMIT 1",
        ).fetchone()[0]
        connection.executemany(
            "INSERT INTO context_views(view_id,branch_id,view_kind,head_message_sequence,logical_turn_count,created_at) "
            "VALUES (?,?,'checkpoint_messages',0,0,'2026-01-01')",
            ((f"noise-{i}", f"noise-{i}") for i in range(count)),
        )
        # 分支可共享合法的早期成员块。即使没有锚点也不能逐个访问它们。
        shared_block = connection.execute(
            "SELECT early.block_id FROM context_view_items current "
            "JOIN context_membership_items early USING(item_id) "
            "WHERE current.view_id=? AND current.context_ordinal=0 AND NOT EXISTS("
            "SELECT 1 FROM context_membership_items member WHERE member.block_id=early.block_id AND member.item_id=?) "
            "ORDER BY early.block_id LIMIT 1", (view_id, anchor),
        ).fetchone()
        assert shared_block is not None
        connection.executemany(
            "INSERT INTO context_view_item_blocks(view_id,block_ordinal,block_id) VALUES (?,0,?)",
            ((f"noise-{i}", shared_block[0]) for i in range(count)),
        )
        connection.executemany(
            "INSERT INTO branches(branch_id,branch_kind,status,head_view_id,created_at,updated_at) "
            "VALUES (?,'fork','active',?,'2026-01-01','2026-01-01')",
            ((f"noise-{i}", f"noise-{i}") for i in range(count)),
        )
        connection.executemany(
            f"INSERT INTO checkpoints({','.join(columns)}) SELECT {','.join(expressions)} "
            "FROM checkpoints WHERE checkpoint_id=?",
            ((*[f"noise-{i}"] * 3, template) for i in range(count)),
        )
        connection.executemany(
            "INSERT INTO control_events(control_id,control_kind,entity_type,entity_id,branch_id,view_id,"
            "checkpoint_id,payload_json,transaction_id,event_hash,created_at) "
            "VALUES (?,'fork','view',?,?,?,?,'{}',?,?, '2026-01-01')",
            ((f"noise-{i}",) * 7 for i in range(count)),
        )
        sample = connection.execute(
            "SELECT detail_ref,relative_path FROM context_plan_details WHERE availability='available' LIMIT 1",
        ).fetchone()
        assert sample is not None
        detail_ref, relative = sample
        detail = rollout / Path(relative).relative_to("rollout")
        raw = detail.read_bytes()
        # 仅复制真实 detail 的字节作 I/O 干扰。独立分支的 fixture 不参与语义读取。
        columns = [row[1] for row in connection.execute("PRAGMA table_info(context_plan_details)")]
        expressions = tuple("?" if column in {"detail_ref", "detail_id", "relative_path"} else column for column in columns)
        for i in range(count):
            name = f"noise-detail-{i}"
            clone = detail.with_name(f"{name}.json")
            clone.write_bytes(raw)
            ref = json.loads(detail_ref)
            ref["detail_id"] = name
            connection.execute(
                f"INSERT INTO context_plan_details({','.join(columns)}) SELECT {','.join(expressions)} "
                "FROM context_plan_details WHERE detail_ref=?",
                (json.dumps(ref), name, f"rollout/{clone.relative_to(rollout).as_posix()}", detail_ref),
            )


@pytest.mark.parametrize("source_case", [{
    "managed_gateway": True, "terminal": True, "browser": True,
    "workspace_template": "model_tool_test_workspace",
}], indirect=True)
@pytest.mark.parametrize("change,anchor_mode", [("append", "inclusive"), ("replay", "before")])
async def test_prefix_capture_serializes_source_changes_and_reuses_original_point(
    source_case: RuntimeSourceCase, deadlines: ForkDeadlineRegistry,
    change: str, anchor_mode: str,
) -> None:
    case = source_case
    session = await create_session(case.client, "并发前缀冻结")
    await case.plan(session, [{"content": text} for text in (
        "consistent-first-answer", "consistent-second-answer",
        "consistent-before-capture-answer", "consistent-after-capture-answer",
    )])
    first = await _send(case, session, "consistent-first-question")
    thread = (await _job(case, first["job_id"]))["thread_id"]
    second = await _send(case, session, "consistent-second-question")
    await _job(case, second["job_id"])
    item_id = _first_response_item(case, session, thread)
    endpoint = f"/api/v1/sessions/{session}/fork-source-point"
    params = {"thread_id": thread, "item_id": item_id}
    observed_response = await case.client.get(endpoint, params=params)
    assert observed_response.status_code == 200, observed_response.text
    observed = observed_response.json()["data"]
    key = f"consistent-prefix-{change}-{anchor_mode}"
    creation_key = case.container.session_context_fork_service._creation_key(key)
    body = {
        "idempotency_key": key, "mode": "view_prefix_fork",
        "source_uri": observed["source_uri"], "target_container_uri": observed["child_container_uri"],
        "source_view_revision": observed["source_view_revision"],
        "anchor_item_id": item_id, "anchor_mode": anchor_mode,
    }
    phases = ("thread.creation.prepared", "copy.source.partial")
    for phase in phases:
        case.control.arm(creation_key, phase)
    deadline = deadlines.for_operation(target=observed["child_container_uri"], operation_key=key)
    fork = asyncio.create_task(case.client.post(f"/api/v1/sessions/{session}/fork-context", json=body))
    writer = None
    try:
        await deadline.wait(asyncio.to_thread(case.control.acknowledged, creation_key, phases[0]), "原创建记录准备")
        factory = case.container.thread_initial_execution_service._factory
        catalog = case.container.session_service.path_resolver.catalog_store
        with factory.for_owner_session(session) as owner:
            prepared = owner.control_store.get_thread_creation_record(creation_key)
            assert json.loads(prepared.request_intent_json)["source_point"] is None
            assert not owner.control_store.list_child_thread_rows()
        assert catalog.get_fork_source_capture(creation_key=creation_key) is None

        # 创建 intent 后、捕获前，通过产品入口推进 revision 或切换来源分支。
        if change == "append":
            changed = await deadline.wait(_send(case, session, "consistent-before-capture-question"), "捕获前追加")
        else:
            replay = await deadline.wait(case.client.post(
                f"/api/v1/sessions/{session}/messages/{second['message_id']}/replay", json={
                    "action": "edit_and_continue", "content": "consistent-before-capture-question",
                    "acknowledge_context_only": True,
                },
            ), "捕获前切换分支")
            assert replay.status_code == 200, replay.text
            changed = replay.json()["data"]
        await deadline.wait(_job(case, changed["job_id"]), "捕获前执行完成")
        candidate_response = await deadline.wait(case.client.get(endpoint, params=params), "读取捕获前候选")
        assert candidate_response.status_code == 200, candidate_response.text
        candidate = candidate_response.json()["data"]
        assert candidate["source_view_id"] != observed["source_view_id"]
        assert candidate["source_view_revision"] > observed["source_view_revision"]
        case.control.release(creation_key, phases[0])
        await deadline.wait(asyncio.to_thread(case.control.acknowledged, creation_key, phases[1]), "私有快照已复制")

        source_root = case.container.checkpointer._storage.storage.root(session, thread_id=thread)
        lock_path = (source_root.parent / ".rollout.write.lock").resolve()
        writer_attempted, writer_acquired = asyncio.Event(), asyncio.Event()

        async def append_after_capture():
            # 直接验证共享 guard 与真实独占锁竞争。消息请求还可能在上游准入等待。
            writer_attempted.set()
            async with _RolloutFileLock(lock_path, exclusive=True):
                writer_acquired.set()
            return await _send(case, session, "consistent-after-capture-question")

        writer = asyncio.create_task(append_after_capture())
        await deadline.wait(writer_attempted.wait(), "来源 writer 已尝试独占锁")
        assert not writer_acquired.is_set()
        assert not writer.done()
        assert case.sql(session, thread, "SELECT history_view_revision FROM database_meta WHERE singleton_id=1") == [
            (candidate["source_view_revision"],),
        ]
        case.control.release(creation_key, phases[1])
        response = await deadline.wait(fork, "发布原前缀")
        assert response.status_code == 200, response.text
        deadline.complete()
        after = await writer
        await _job(case, after["job_id"])
    finally:
        for phase in phases:
            case.control.release(creation_key, phase)
        for task in (fork, writer):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in (fork, writer) if task is not None), return_exceptions=True)

    result = response.json()["data"]
    capture = catalog.get_fork_source_capture(creation_key=creation_key)
    assert capture.captured_point.source_view_id == result["source_view_id"] == candidate["source_view_id"]
    assert capture.captured_point.source_view_revision == result["source_view_revision"] == candidate["source_view_revision"]
    assert capture.captured_point.anchor_item_id == result["anchor_item_id"] == item_id
    assert json.loads(capture.request_json)["source_view_revision"] == observed["source_view_revision"]
    comparison = "<=" if anchor_mode == "inclusive" else "<"
    expected = case.sql(session, thread,
        "SELECT item_id FROM context_view_items WHERE view_id=? AND visible=1 AND context_selected=1 "
        f"AND context_ordinal{comparison}(SELECT context_ordinal FROM context_view_items WHERE view_id=? AND item_id=?) "
        "ORDER BY context_ordinal", (candidate["source_view_id"], candidate["source_view_id"], item_id))
    actual = case.sql(session, result["thread_id"],
        "SELECT member.item_id FROM checkpoint_namespace_state namespace JOIN branches branch "
        "ON branch.branch_id=namespace.active_branch_id JOIN context_view_items member ON member.view_id=branch.head_view_id "
        "WHERE namespace.checkpoint_ns='' AND member.visible=1 AND member.context_selected=1 ORDER BY member.context_ordinal")
    assert actual == expected
    latest = await case.client.get(endpoint, params=params)
    assert latest.status_code == 200, latest.text
    assert latest.json()["data"]["source_view_id"] != candidate["source_view_id"]
    retry_deadline = deadlines.for_operation(target=observed["child_container_uri"], operation_key=key + "-retry")
    retry = await retry_deadline.wait(case.client.post(f"/api/v1/sessions/{session}/fork-context", json=body), "重试原冻结结果")
    assert retry.status_code == 200, retry.text
    retry_deadline.complete()
    assert retry.json()["data"] == result
    assert catalog.get_fork_source_capture(creation_key=creation_key) == capture
    conflicts = {
        "view": {"source_view_id": observed["source_view_id"]},
        "item": {"anchor_item_id": "missing-conflicting-item"},
        "direction": {"anchor_mode": "before" if anchor_mode == "inclusive" else "inclusive"},
        "mode": {"mode": "full_rollout_copy", "source_view_id": candidate["source_view_id"],
                 "source_view_revision": candidate["source_view_revision"], "anchor_item_id": None, "anchor_mode": "inclusive"},
    }
    for field, changed in conflicts.items():
        conflict_deadline = deadlines.for_operation(target=observed["child_container_uri"], operation_key=f"{key}-conflict-{field}")
        rejected = await conflict_deadline.wait(case.client.post(
            f"/api/v1/sessions/{session}/fork-context", json={**body, **changed},
        ), f"拒绝改变{field}的同键请求")
        assert rejected.status_code == 409, rejected.text
        conflict_deadline.complete()
        assert rejected.headers["X-Request-ID"] == rejected.json()["request_id"]
        assert "fork request conflict" in rejected.json()["detail"]
        assert catalog.get_fork_source_capture(creation_key=creation_key) == capture
    with factory.for_owner_session(session) as owner:
        record = owner.control_store.get_thread_creation_record(creation_key)
        assert record.child_thread_id == prepared.child_thread_id == result["thread_id"]
        assert record.request_intent_json == prepared.request_intent_json
        assert len(owner.control_store.list_child_thread_rows()) == 1
        assert not owner.control_store.list_initial_execution_intents()

    child_call, = await case.plan(session, [{"content": "consistent-child-answer"}], thread_id=result["thread_id"])
    child = await _send_thread(case, session, result["thread_id"], "consistent-child-question")
    await _job(case, child["job_id"])
    wire = _wire_text(case.request(child_call)["messages"])
    assert "consistent-first-question" in wire
    assert ("consistent-first-answer" in wire) == (anchor_mode == "inclusive")
    for excluded in ("consistent-second", "consistent-before-capture", "consistent-after-capture"):
        assert excluded not in wire
    case.write_actual(f"prefix-consistency-{change}-{anchor_mode}", {
        "observed": observed, "candidate": candidate, "result": result,
        "later": latest.json()["data"], "capture_id": capture.snapshot_id,
        "marker_hash": capture.marker_sha256, "expected": expected, "actual": actual,
        "writer_waited_for_capture": writer_acquired.is_set(), "child_call": child_call,
    })
