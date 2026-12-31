"""真实 Gateway 和 Backend 硬重启，模型边界使用 model_stream 回放。"""

import asyncio
import json
import multiprocessing
import os
import sqlite3
import subprocess
import sys
from collections import Counter
from contextlib import ExitStack, closing
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage

from app.core.checkpoint_config import build_checkpoint_config
from app.core.path_utils import get_session_path_resolver
from app.core.resource_uri import thread_resource_uri
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.services.infrastructure.message_stream_store import MessageStreamStore
from app.services.infrastructure.rollout_context.checkpoint.codec.pending_messages import (
    MESSAGE_REFERENCE_SERIALIZER,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.mapping.itemized.canonical_langchain import project_canonical_items
from app.services.orchestration.message_stream.runtime import MessageStreamRuntime
from tests.integration.backend.sessions.rollout_context.test_crash_reader import (
    ReaderCase,
)
from tests.integration.backend.sessions.rollout_context.test_crash_reader import (
    reader_case as reader_case,  # noqa: PLC0414 - 复用真实会话和已提交前缀。
)
from tests.integration.backend.sessions.rollout_context.test_execution_input_transaction import (
    _durable_rows,
)
from tests.integration.backend.sessions.rollout_context.test_rollout_checkpoint_saver import (
    _checkpoint,
    _execution_scope,
)
from tests.integration.backend.sessions.test_communication_observation_recovery import (
    _message,
    _tool_results,
)
from tests.integration.backend.sessions.test_persistent_tasks import _sql
from tests.support.api_helpers import create_session
from tests.support.communication.cases import CommunicationCase, _completed, _tool
from tests.support.communication.cases import (
    communication_case as communication_case,  # noqa: PLC0414 - 按当前文件隔离真实进程。
)
from tests.support.processes.workspace import (
    close_backend_process,
    server_pid,
    start_backend_process,
    terminate_process,
)
from tests.support.session_catalog_owner import fixture_catalog_scope


async def _restart_during_recovery(case: CommunicationCase, session: str, accepted: dict) -> dict:
    """第一次在业务窗口杀进程，第二次在启动恢复写完权威终态后退出。"""
    await asyncio.to_thread(terminate_process, case.backend.process, force=True)
    # 目标 Thread 的恢复独立于服务就绪；两个顺序都必须观察到注入的进程退出码。
    try:
        recovering = await asyncio.to_thread(
            start_backend_process, workspace_root=str(case.workspace), port=case.backend.port,
            log_name="recovery-before-mirror", artifacts_dir=case.artifacts,
            asgi_app="tests.integration.backend.sessions.rollout_context._recovery_exit_app:app",
            env_overrides={**case.replay.environment, "LITELLM_LOCAL_MODEL_COST_MAP": "true",
                           "BACKYARD_GATEWAY_URL": f"http://127.0.0.1:{case.gateway.port}"},
        )
    except RuntimeError as error:
        if "后端进程提前退出:" not in str(error) or "returncode=68," not in str(error):
            raise
    else:
        try:
            assert await asyncio.to_thread(recovering.process.wait, timeout=20) == 68
        finally:
            await asyncio.to_thread(close_backend_process, recovering)
    marker, = [event for event in case.replay.control.events if event["phase"] == "test.recovery.before_mirror"]
    details = marker["details"]
    assert (marker["operation_id"], details["execution"]) == (accepted["job_id"], accepted["execution_id"])
    sessions = case.workspace / ".bkyd/sessions"
    with RolloutCheckpointSaver(sessions) as saver:
        admission = saver.execution_admission_for_job(session, thread_id=accepted["thread_id"], job_id=accepted["job_id"])
        terminal = saver.execution_terminal_result(admission)
        assert (terminal.outcome, terminal.commit_id) == ("execution_lost", details["commit"])
    before = await MessageStreamStore(path_resolver=get_session_path_resolver(sessions)).list_events(
        session_id=session, turn_stream_id=details["stream"],
    )
    assert not any(event["type"] == "stream.failed" for event in before)
    await case.hard_restart()
    with RolloutCheckpointSaver(sessions) as cold:
        assert cold.execution_terminal_result(admission) == terminal
    async with asyncio.timeout(15):
        while True:
            after = await MessageStreamStore(path_resolver=get_session_path_resolver(sessions)).list_events(
                session_id=session, turn_stream_id=details["stream"],
            )
            if after and after[-1]["type"] == "stream.failed":
                break
            await asyncio.sleep(0.05)
    assert after[:-1] == before and after[-1]["type"] == "stream.failed"
    assert after[-1]["payload"]["terminal_commit_id"] == terminal.commit_id
    case.record("recovery-window", {"marker": marker, "failure": after[-1]})
    return after[-1]["payload"]


async def _wait_pending_result(case: CommunicationCase, thread: str, database: Path) -> None:
    """原图已交出工具结果，但后继检查点不得推进活动分支的 head。"""
    phase = "test.tool_checkpoint.before_accept"
    control = case.replay.control
    await asyncio.to_thread(control.acknowledged, thread, phase, 40)
    marker, = [event for event in control.events if event["phase"] == phase and event["operation_id"] == thread]
    async with asyncio.timeout(20):
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
            while not connection.execute(
                "SELECT 1 FROM pending_writes p JOIN branches b ON b.head_checkpoint_id=p.checkpoint_id "
                "WHERE b.status='active' AND p.channel='messages' AND p.status='pending' AND p.checkpoint_id=?",
                (marker["details"]["parent"],),
            ).fetchone():
                await asyncio.sleep(0.05)


@pytest.mark.parametrize(("window", "communication_case"), [
    pytest.param("sent", {
        "backend_asgi_app": "tests.integration.backend.sessions.rollout_context._pending_write_app:app",
    }, id="sent"),
    *(pytest.param(window, {}, id=window) for window in ("committed", "unsent", "unregistered", "dispatched")),
], indirect=["communication_case"])
async def test_send_once_across_tool_continuation_restart(communication_case: CommunicationCase, window: str) -> None:
    case = communication_case
    source = await create_session(case.client, "原调用")
    target = await create_session(case.client, "单次投递目标")
    target_call, = await case.plan(target, [{"content": "目标已处理"}])
    target_thread = case.planned_calls[target_call]["thread_id"]
    first, final = await case.plan(source, [
        _tool("send_message_to_thread", {
            "target_thread_uri": thread_resource_uri(case.backend.workspace_id, target, target_thread),
            "content": "唯一的投递正文", "delivery": "queue",
        }, "send-once"),
        {"content": "原投递已确认"},
    ])
    thread = case.planned_calls[first]["thread_id"]
    scoped_call = first + ":tool-call:send-once"
    control = case.replay.control
    before = "canonical.tool_result.before_commit"
    received = window in {"unregistered", "dispatched"}
    with ExitStack() as barriers:
        control.arm(scoped_call, before)
        barriers.callback(control.release, scoped_call, before)
        if window == "sent":
            checkpoint_phase = "test.tool_checkpoint.before_accept"
            control.arm(thread, checkpoint_phase)
            barriers.callback(control.release, thread, checkpoint_phase)
        if window == "unregistered":
            # 请求接收与回调登记独立推进，固定已实收、尚未写入尝试的窗口。
            control.arm(final, "model.before_dispatch")
            barriers.callback(control.release, final, "model.before_dispatch")
        if received or window == "unsent":
            phase = "model.response_ready" if received else "model.transport.before_invoke"
            control.arm(final, phase)
            barriers.callback(control.release, final, phase)
        dispatch = await _message(case, source, "只投递一次")
        database = case.main_thread_node(source) / "rollout/index.sqlite"
        if window == "sent":
            await _wait_pending_result(case, thread, database)
        else:
            await asyncio.to_thread(control.acknowledged, scoped_call, before, 40)
        assert not _tool_results(database, scoped_call)
        # 目标实际完成后再杀来源进程，避免把目标自身执行中断混入恢复验收。
        async with asyncio.timeout(40):
            while not (case.replay.artifacts / f"{target_call}.json").exists():
                await asyncio.sleep(0.05)
        (target_job,), = _sql(case.workspace, target, target_thread, "SELECT job_id FROM executions")
        await _completed(case.client, target_job)
        assert "唯一的投递正文" in json.dumps(case.request(target_call)["messages"], ensure_ascii=False)
        target_database = await case.session_node(target) / CONTROL_DATABASE_NAME
        with closing(sqlite3.connect(target_database.as_uri() + "?mode=ro", uri=True)) as store:
            (communication_id,), = store.execute("SELECT communication_id FROM communication_inbox")
        if window != "sent":
            if window == "committed":
                phase = "test.tool_result.accepted"
                control.arm(scoped_call, phase)
                barriers.callback(control.release, scoped_call, phase)
            control.release(scoped_call, before)
            await asyncio.to_thread(control.acknowledged, scoped_call if window == "committed" else final, phase, 40)
            # 续跑沿用当前执行的准入。观察到结果交接不代表异步批次已提交。
            async with asyncio.timeout(20):
                while not _tool_results(database, scoped_call):
                    await asyncio.sleep(0.02)
        committed = _tool_results(database, scoped_call)
        assert len(committed) == int(window != "sent")

        def last_attempt() -> list[tuple]:
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
                return connection.execute(
                    "SELECT outcome, dispatch_state FROM model_calls WHERE model_call_id=?", (final,),
                ).fetchall()

        if window == "dispatched":
            async with asyncio.timeout(20):
                while not last_attempt():
                    await asyncio.sleep(0.02)
            assert last_attempt() == [("unknown", "dispatched")]
        else:
            assert last_attempt() == []
        if window == "unregistered":
            await asyncio.to_thread(control.acknowledged, final, "model.before_dispatch", 20)
        assert (case.replay.artifacts / f"{final}.json").exists() == received
        if window == "sent":
            # 节点输出已经写入调度头，但 canonical 工具结果尚未提交。续接须采用
            # 原 pending write，不能仅凭目标端幂等就重复调用已完成的发送节点。
            await case.hard_restart()
            # 原检查点续接同一发送操作，再在同一结果提交前丢失第二个进程。
            resumed_pid = server_pid(case.backend)
            case.record("resumed-backend", {"launcher": case.backend.process.pid, "listener": resumed_pid})
            async with asyncio.timeout(40):
                while not any(event["pid"] == resumed_pid and event["operation_id"] == scoped_call
                              and event["phase"] == before for event in control.events):
                    await asyncio.sleep(0.05)
            assert not _tool_results(database, scoped_call)
            await case.hard_restart()
        else:
            await _restart_during_recovery(case, source, dispatch)

    expected = [first, final] if received else [first]
    if window == "sent":
        async with asyncio.timeout(15):
            while (await case.client.get(f"/api/v1/jobs/{dispatch['job_id']}")).status_code == 404:
                await asyncio.sleep(0.05)
        await _completed(case.client, dispatch["job_id"])
        expected.append(final)
    assert sum(event["operation_id"] == scoped_call and event["phase"] == "agent.tool.before_invoke"
               for event in control.events) == 1
    assert _sql(case.workspace, source, thread, "SELECT job_id,outcome FROM executions") == [
        (dispatch["job_id"], "completed" if window == "sent" else "execution_lost"),
    ]
    if window != "sent":
        assert last_attempt() == ([("unknown", "unknown")] if window == "dispatched" else [])
        assert _sql(case.workspace, source, thread, "SELECT status,final_item_id FROM turn_records") == [("unknown", None)]
    assert Counter(event["operation_id"] for event in control.events if event["phase"] == "model.request_received") == Counter(
        [target_call, *expected]
    )
    with closing(sqlite3.connect(target_database.as_uri() + "?mode=ro", uri=True)) as store:
        assert store.execute("SELECT communication_id FROM communication_inbox").fetchall() == [(communication_id,)]
    assert _sql(case.workspace, target, target_thread, "SELECT job_id,outcome FROM executions") == [(target_job, "completed")]
    canonical, = _tool_results(database, scoped_call)
    assert canonical[1] == "completed"
    if committed:
        assert committed == [canonical]
    with RolloutCheckpointSaver(case.workspace / ".bkyd/sessions") as saver:
        items = saver._storage.storage.read_items(source, thread)
        result, = [message for message in project_canonical_items(items, preserve_order=True) if isinstance(message, ToolMessage)]
        assert result.tool_call_id == "send-once"
        assert json.loads(result.content)["result"]["communication_id"] == communication_id
        notices = [item.item_id for item in items if item.item_id.startswith("item-checkpoint:execution_lost:")]
        assert notices == ([] if window == "sent" else [f"item-checkpoint:execution_lost:{dispatch['execution_id']}"])
        if final in expected:
            assert "上一次执行异常中止" not in str(case.request(final)["messages"])
            wire, = [entry for entry in case.request(final)["messages"] if entry["role"] == "tool"]
            assert (wire["tool_call_id"], wire["content"]) == (result.tool_call_id, result.content)
    history = await case.client.post(f"/api/v1/sessions/{source}/history", json={})
    assert history.status_code == 200 and history.json()["data"]["thread_id"] == thread
    turn, = history.json()["data"]["items"]
    assert (turn["job_id"], turn["execution_id"]) == (dispatch["job_id"], canonical[2])
    visible, = [item for item in turn["response_items"] if item["kind"] == "tool_result"]
    assert (visible["source"]["model_call_id"], visible["tool_call_id"].removeprefix(first + ":tool-call:")) == (
        first, "send-once",
    )
    assert (visible["status"], visible["tool_outcome"]) == ("completed", "success")
    assert turn["final_response"] == ("原投递已确认" if window == "sent" else "")
    case.record("recovered-history", history.json())
    if received:
        followup, = await case.plan(source, [{"content": "仅核对原投递"}])
        assert followup not in expected
        continued = await _message(case, source, "请核对既有回执，不要再次投递")
        await _completed(case.client, continued["job_id"])
        messages = case.request(followup)["messages"]
        previous, = [entry for entry in messages if entry["role"] == "tool"]
        assert previous == wire
        assert str(messages).count("上一次执行异常中止") == 1
        assert sum(entry["role"] == "user" and entry["content"] == "只投递一次" for entry in messages) == 1
        assert Counter(event["operation_id"] for event in control.events if event["phase"] == "model.request_received") == Counter(
            [target_call, *expected, followup]
        )
        assert _tool_results(database, scoped_call) == [canonical]


def test_process_exit_after_jsonl_append_before_sqlite_commit(reader_case: ReaderCase) -> None:
    """真实进程退出绕过 Python 回滚；未提交的完整行不能被采纳为输入。"""
    case = reader_case
    path = case.index.with_name("rollout.jsonl")
    prefix = path.read_bytes()
    rows = _durable_rows(case)
    sessions = case.saver._storage.storage.sessions_dir
    writer = """
import os
import sys
from app.services.infrastructure.rollout_context.checkpoint.saver import RolloutCheckpointSaver
from tests.support.session_catalog_owner import fixture_catalog_scope

with fixture_catalog_scope():
    saver = RolloutCheckpointSaver(sys.argv[1])
    session, thread = sys.argv[2:]
    with saver._storage.storage.write_connection(session, thread) as connection:
        connection.execute("BEGIN IMMEDIATE")
        saver._storage.executions.accept_turn(
            session, thread_id=thread, accepted_ingress_id="inflight-input",
            acceptance_idempotency_key="inflight-accept", admission_idempotency_key="inflight-admit",
            job_id="inflight-job", payload="uncommitted-tail", writer_connection=connection,
        )
        assert connection.in_transaction
        os._exit(66)
"""
    child = subprocess.run(
        [sys.executable, "-c", writer, str(sessions), case.session, case.thread],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert child.returncode == 66, child.stdout + child.stderr
    appended = path.read_bytes()
    assert appended.startswith(prefix)
    assert json.loads(appended[len(prefix):])["payload"] == "uncommitted-tail"
    assert _durable_rows(case) == rows
    for _ in range(2):
        with RolloutCheckpointSaver(sessions) as cold:
            cold._storage.storage.initialize(case.session, thread_id=case.thread)
            item, = cold._storage.storage.read_items(case.session, case.thread)
            assert item.item_id == case.accepted["root_input_item_id"]
        assert path.read_bytes() == prefix
        assert _durable_rows(case) == rows


def _exit_during_message_publish(sessions: Path, session: str, thread: str, staged: bool, committed: bool) -> None:
    async def publish(saver: RolloutCheckpointSaver) -> None:
        admission = saver.execution_admission_for_job(session, thread_id=thread, job_id="reader-job")
        storage = saver._storage.storage
        commit = storage._commit_connection

        def crash(connection: sqlite3.Connection) -> None:
            assert connection.in_transaction
            assert connection.execute("SELECT head_checkpoint_id FROM branches WHERE status='active'").fetchone() == ("child",)
            row, = connection.execute("SELECT serializer_name FROM pending_writes WHERE channel='messages'")
            assert row[0].startswith(MESSAGE_REFERENCE_SERIALIZER)
            if committed:
                commit(connection)
            os._exit(66)

        with _execution_scope(admission):
            async with saver.execution_connections(session, thread):
                parent = await saver.aget_tuple(build_checkpoint_config(thread))
                result = ToolMessage(id="read-result", tool_call_id="read", content="已完成的读取")
                if not staged:
                    await saver.aput_writes(parent.config, [("messages", [result])], "task", "tools")
                patch.setattr(storage, "_commit_connection", crash)
                await saver.aput(parent.config, _checkpoint("child", [
                    *parent.checkpoint["channel_values"]["messages"], result,
                ]), {"source": "loop"}, {"messages": "child"})
                await saver.flush_writes()

    with fixture_catalog_scope(), RolloutCheckpointSaver(sessions) as saver, pytest.MonkeyPatch.context() as patch:
        patch.setattr("app.services.infrastructure.rollout_context.checkpoint.write_queue._BATCH_INTERVAL_SECONDS", 60)
        asyncio.run(publish(saver))
        raise AssertionError("未到达消息引用提交边界")


@pytest.mark.parametrize("staged", [False, True], ids=["same-batch", "staged"])
@pytest.mark.parametrize("committed", [False, True], ids=["before-commit", "after-commit"])
def test_message_reference_survives_hard_exit(reader_case: ReaderCase, staged: bool, committed: bool):
    case = reader_case
    sessions = case.saver._storage.storage.sessions_dir
    config = build_checkpoint_config(case.thread)
    admission = case.saver.execution_admission_for_job(case.session, thread_id=case.thread, job_id="reader-job")
    calls = AIMessage(id="calls", content="", response_metadata={"model_call_id": "call"},
                      tool_calls=[{"id": "read", "name": "read_file", "args": {}}])
    result = ToolMessage(id="read-result", tool_call_id="read", content="已完成的读取")
    with _execution_scope(admission):
        original = project_canonical_items(case.saver.read_canonical_items(case.session, case.thread))
        parent = case.saver.put(config, _checkpoint("parent", [*original, calls]), {"source": "input"}, {"messages": "parent"})
        if staged:
            case.saver.put_writes(parent, [("messages", [result])], "task", "tools")
    path = case.index.with_name("rollout.jsonl")
    prefix = path.read_bytes()
    worker = multiprocessing.get_context("spawn").Process(
        target=_exit_during_message_publish, args=(sessions, case.session, case.thread, staged, committed),
    )
    worker.start()
    worker.join(60)
    if worker.is_alive():
        worker.kill()
        worker.join()
    assert worker.exitcode == 66
    assert path.stat().st_size > len(prefix)
    for _ in range(2):
        with RolloutCheckpointSaver(sessions) as cold, _execution_scope(admission):
            cold._storage.storage.initialize(case.session, thread_id=case.thread)
            pending = cold.get_tuple(parent).pending_writes
            assert pending == ([("task", "messages", [result])] if committed or staged else [])
            head = cold.get_tuple(config)
            assert head.checkpoint["id"] == ("child" if committed else "parent")
            assert [m.id for m in head.checkpoint["channel_values"]["messages"] if isinstance(m, ToolMessage)] == (
                ["read-result"] if committed else []
            )
            if not committed:
                assert path.read_bytes() == prefix
            with closing(sqlite3.connect(case.index)) as connection:
                rows = connection.execute("SELECT serializer_name FROM pending_writes WHERE channel='messages'").fetchall()
                assert [name.startswith(MESSAGE_REFERENCE_SERIALIZER) for name, in rows] == ([committed] if pending else [])


def _crash_checkpoint_worker(sessions: Path, session: str, thread: str, *, recovering: bool) -> None:
    async def write_tail(saver: RolloutCheckpointSaver) -> None:
        admission = saver.execution_admission_for_job(session, thread_id=thread, job_id="reader-job")
        store = MessageStreamStore(path_resolver=get_session_path_resolver(sessions))
        stream = await store.open(
            session_id=session, thread_id=thread, turn_id=admission.turn_id, job_id=admission.job_id,
        )
        runtime = MessageStreamRuntime(stream)
        await runtime.start_model("tail-model", "test")
        await runtime.accept_message_chunk(AIMessageChunk(content="未提交的展示"))
        assert (await stream.snapshot())["payload"]["blocks"][0]["text"] == "未提交的展示"
        config = build_checkpoint_config(thread)
        active = None

        def before_commit(connection: sqlite3.Connection) -> None:
            # 异常退出作用域也会刷盘。只有前台确实读到 C，才算到达预定窗口。
            assert active is not None and active.checkpoint["id"] == "C"
            assert connection.in_transaction
            assert connection.execute("SELECT head_checkpoint_id FROM branches WHERE status='active'").fetchall() == [("B",)]
            os._exit(66)

        with _execution_scope(admission):
            async with saver.execution_connections(session, thread):
                head = await saver.aget_tuple(config)
                assert head.checkpoint["id"] == "A"
                parent = head.config
                messages = project_canonical_items(saver.read_canonical_items(session, thread))
                patch.setattr(saver._storage.storage, "_commit_connection", before_commit)
                for key in ("B", "C"):
                    messages.append(AIMessage(id=key, content=f"未提交的正文 {key}"))
                    parent = await saver.aput(parent, _checkpoint(key, messages), {"source": "loop"}, {"messages": key})
                active = await saver.aget_tuple(config)
                await saver.flush_writes()

    with fixture_catalog_scope(), RolloutCheckpointSaver(sessions) as saver, pytest.MonkeyPatch.context() as patch:
        if not recovering:
            asyncio.run(write_tail(saver))
            raise AssertionError("未到达检查点提交边界")

        path = saver._storage.storage.jsonl_path(session, thread_id=thread)
        fsync = os.fsync

        def before_tail_sync(fd: int) -> None:
            if os.path.samestat(os.fstat(fd), path.stat()):
                os._exit(67)
            fsync(fd)

        patch.setattr(os, "fsync", before_tail_sync)
        saver._storage.storage.initialize(session, thread_id=thread)
        raise AssertionError("未到达截尾后的同步边界")


async def test_crash_during_tail_recovery_keeps_only_committed_checkpoint(reader_case: ReaderCase) -> None:
    """A 已提交、B 正文已追加、C 仅在活动图。截尾后同步前再退，展示不成为续聊输入。"""
    case = reader_case
    sessions = case.saver._storage.storage.sessions_dir
    path = case.index.with_name("rollout.jsonl")
    config = build_checkpoint_config(case.thread)
    admission = case.saver.execution_admission_for_job(case.session, thread_id=case.thread, job_id="reader-job")
    original, = case.saver.read_canonical_items(case.session, case.thread)
    with _execution_scope(admission):
        case.saver.put(config, _checkpoint("A", project_canonical_items([original])), {"source": "input"}, {"messages": "A"})
    rows = _durable_rows(case)
    prefix = path.read_bytes()
    for recovering, code in ((False, 66), (True, 67)):
        child = multiprocessing.get_context("spawn").Process(
            target=_crash_checkpoint_worker, args=(sessions, case.session, case.thread), kwargs={"recovering": recovering},
        )
        child.start()
        await asyncio.to_thread(child.join, 60)
        if child.is_alive():
            child.kill()
            child.join()
        assert child.exitcode == code
        assert _durable_rows(case) == rows
        if not recovering:
            appended = path.read_bytes()
            assert appended.startswith(prefix)
            assert json.loads(appended[len(prefix):])["payload"] == "未提交的正文 B"
    assert path.read_bytes() == prefix
    store = MessageStreamStore(path_resolver=get_session_path_resolver(sessions))
    stream = await store.open_existing(session_id=case.session, thread_id=case.thread, turn_id=admission.turn_id)
    events = await store.list_events(session_id=case.session, turn_stream_id=stream.turn_stream_id)
    assert events == []
    assert (await stream.snapshot())["payload"]["blocks"] == []
    with RolloutCheckpointSaver(sessions) as cold:
        cold._storage.storage.initialize(case.session, thread_id=case.thread)
        with _execution_scope(admission):
            assert cold.get_tuple(config).checkpoint["id"] == "A"
        assert await store.reconcile_thread(case.session, case.thread, terminal_status_writer=cold) == 1
        assert await store.reconcile_thread(case.session, case.thread, terminal_status_writer=cold) == 0
        assert cold.execution_terminal_result(admission).outcome == "execution_lost"
        following = cold.accept_turn(
            case.session, thread_id=case.thread, accepted_ingress_id="followup",
            acceptance_idempotency_key="next-accept", admission_idempotency_key="next-admission",
            job_id="next-job", payload="新输入",
        )
    with RolloutCheckpointSaver(sessions) as reopened:
        first, notice, last = reopened.read_canonical_items(case.session, case.thread)
        assert first == original
        assert notice.item_id == f"item-checkpoint:execution_lost:{admission.execution_id}"
        assert "上一次执行异常中止" in str(notice.payload)
        assert (last.item_id, last.payload) == (following["root_input_item_id"], "新输入")
        raw = path.read_bytes()
        assert raw.startswith(prefix)
        reminder, user = map(json.loads, raw[len(prefix):].splitlines())
        assert reminder["item_id"] == notice.item_id
        assert user["payload"] == "新输入"


@pytest.mark.parametrize("order", [("fast", "slow"), ("slow", "fast")])
async def test_partial_read_batch_after_hard_restart(
    communication_case: CommunicationCase, order: tuple[str, str],
) -> None:
    case = communication_case
    session = await create_session(case.client, "并发工具只完成一项")
    (case.workspace / "recovery-fast.txt").write_text("committed-before-restart", encoding="utf-8")
    (case.workspace / "recovery-slow.txt").write_text("must-not-be-read", encoding="utf-8")
    calls = [
        {**_tool("read_file", {"path": f"recovery-{name}.txt"}, name)["tool_calls"][0], "index": index}
        for index, name in enumerate(order)
    ]
    first, followup = await case.plan(session, [{"tool_calls": calls}, {"content": "已核对原结果"}])
    thread = case.planned_calls[first]["thread_id"]
    control = case.replay.control
    fast = first + ":tool-call:fast"
    slow = first + ":tool-call:slow"
    with ExitStack() as barriers:
        for operation, phase in ((slow, "agent.tool.before_invoke"), (fast, "test.tool_result.accepted")):
            control.arm(operation, phase)
            barriers.callback(control.release, operation, phase)
        accepted = await _message(case, session, "读取两个文件")
        await asyncio.to_thread(control.acknowledged, slow, "agent.tool.before_invoke", 40)
        await asyncio.to_thread(control.acknowledged, fast, "test.tool_result.accepted", 40)
        database = case.main_thread_node(session) / "rollout/index.sqlite"
        async with asyncio.timeout(20):
            while not _tool_results(database, fast):
                await asyncio.sleep(0.02)
        original, = _tool_results(database, fast)
        assert not _tool_results(database, slow)
        await _restart_during_recovery(case, session, accepted)
    assert _sql(case.workspace, session, thread, "SELECT job_id,outcome FROM executions") == [
        (accepted["job_id"], "execution_lost")
    ]
    assert _tool_results(database, fast) == [original]
    history = (await case.client.post(f"/api/v1/sessions/{session}/history", json={})).raise_for_status()
    case.record("partial-history", history.json())
    continued = await _message(case, session, "核对已完成的一项，不重新执行")
    await _completed(case.client, continued["job_id"])
    messages = case.request(followup)["messages"]
    results = [item for item in messages if item["role"] == "tool"]
    assert Counter(event["operation_id"] for event in control.events if event["phase"] == "model.request_received") == Counter(
        [first, followup]
    )
    assert [item["tool_call_id"] for item in results] == list(order)
    assert Counter(event["operation_id"] for event in control.events if event["phase"] == "agent.tool.before_invoke") == Counter(
        [fast, slow]
    )
    assert sum(entry["role"] == "user" and entry["content"] == "读取两个文件" for entry in messages) == 1
    replies = {item["tool_call_id"]: item["content"] for item in results}
    assert "committed-before-restart" in replies["fast"]
    assert "must-not-be-read" not in replies["slow"]
    assert json.loads(replies["slow"])["error"]["code"] == "tool_not_started"
    assert str(messages).count("上一次执行异常中止") == 1
    assert history.json()["data"]["items"][0]["activity_stats"]["counts"]["tool_count"] == 2
    turn, = history.json()["data"]["items"]
    assert turn["activity_stats"]["item_count"] == 3
    assert {item["tool_call_id"]: item.get("tool_outcome") for item in turn["response_items"]
            if item["kind"] == "tool_call"} == {"fast": "success", "slow": None}
    visible, = [item for item in turn["response_items"] if item["kind"] == "tool_result"]
    assert visible["tool_call_id"].removeprefix(first + ":tool-call:") == "fast"
    assert not _tool_results(database, slow)
