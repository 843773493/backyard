"""同一 Thread 连续采用 100 份摘要的真实工作区容量验收。"""

import asyncio
import json
import random
import sqlite3
from contextlib import closing
from pathlib import Path
from time import monotonic
from uuid import uuid4

import httpx
import pytest

from app.core.path_utils import get_session_path_resolver
from tests.harness.python.run_context import TestRunContext
from tests.integration.backend.sessions.rollout_context.test_execution_history_storage import (
    LOCAL_TOKEN_HEADERS,
    HistoryTarget,
    _complete,
    _fork,
    _interaction,
    _submit,
    create_session,
)
from tests.integration.backend.sessions.rollout_context.test_execution_history_storage import (
    history_target as history_target,  # noqa: PLC0414 - 显式注入 pytest fixture
)
from tests.support.api_helpers import wait_for_opened_message
from tests.support.api_waiters import wait_for_job_done
from tests.support.fork_deadline import ForkDeadlineRegistry
from tests.support.processes.workspace import terminate_process

_CYCLES = 100
_MAX_HISTORY_GROWTH_RATIO = 2


def _material(rng: random.Random, label: str, lines: int) -> str:
    components = ("storage", "search", "pipeline", "checkout", "dispatch", "catalog", "network", "editor")
    return "\n".join(
        f"{label} {i:03d}: {rng.choice(components)} shard {rng.randrange(1000, 9999)} "
        f"has revision {rng.getrandbits(48):012x}; verify {rng.choice(components)} before the integration run."
        for i in range(lines)
    )


def _request(target: HistoryTarget, call_id: str) -> dict:
    return json.loads((target.replay.artifacts / f"{call_id}.json").read_text(encoding="utf-8"))["request"]


def _capacity(index: Path) -> dict[str, int]:
    with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True)) as connection:
        wal = index.with_name("index.sqlite-wal")
        pages = {
            key: connection.execute(f"PRAGMA {key}").fetchone()[0]
            for key in ("page_size", "page_count", "freelist_count")
        }
        return {
            "sqlite_bytes": index.stat().st_size,
            "sqlite_used_bytes": (pages["page_count"] - pages["freelist_count"]) * pages["page_size"],
            "wal_bytes": wal.stat().st_size if wal.exists() else 0,
            "jsonl_bytes": index.with_name("rollout.jsonl").stat().st_size,
            "adopted": connection.execute(
                "SELECT count(*) FROM item_catalog WHERE semantic_kind='compaction_summary'",
            ).fetchone()[0],
            **pages,
        }


def _assert_growth(baseline: dict[str, int], sample: dict[str, int]) -> None:
    sqlite_growth = sample["sqlite_used_bytes"] - baseline["sqlite_used_bytes"]
    jsonl_growth = sample["jsonl_bytes"] - baseline["jsonl_bytes"]
    assert jsonl_growth > 0 and sqlite_growth <= _MAX_HISTORY_GROWTH_RATIO * jsonl_growth, (
        sample["adopted"], sqlite_growth, jsonl_growth,
    )


@pytest.mark.asyncio
async def test_hundred_compactions_single_thread(
    history_target: HistoryTarget, request: pytest.FixtureRequest, fork_deadlines: ForkDeadlineRegistry,
) -> None:
    target = history_target
    control = target.replay.control
    run = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    rng = random.Random(20261216)
    started = monotonic()
    first_user_messages = []
    baseline: dict[str, int] | None = None
    progress_path = run.artifacts_dir / "capacity.jsonl"
    breakdown_path = run.artifacts_dir / "capacity-tables.jsonl"
    async with (
        httpx.AsyncClient(base_url=f"http://127.0.0.1:{target.gateway_port}", timeout=110,
                          headers={**LOCAL_TOKEN_HEADERS, "X-Workspace-ID": target.mount.workspace_id}) as client,
        httpx.AsyncClient(base_url=f"http://127.0.0.1:{target.backend_port}", timeout=110,
                          headers={"X-Backyard-Workspace-Id": target.mount.workspace_id}) as observer,
    ):
        session = await create_session(client, "单 Thread 连续摘要容量")
        root = f"/api/v1/sessions/{session}"
        thread = (await client.get(f"{root}/main-thread")).raise_for_status().json()["data"]["thread_id"]
        resolver = get_session_path_resolver(target.workspace / ".bkyd/sessions")
        index = resolver.resolve_thread_node(session, thread) / "rollout/index.sqlite"

        for cycle in range(1, _CYCLES + 1):
            for turn in range(1, 5):
                label = f"cycle-{cycle:02}-turn-{turn}"
                planned = []
                if turn in (1, 3):
                    name = f"capacity-{label}.txt"
                    (target.workspace / name).write_text(_material(rng, label, 105) + "\n", encoding="utf-8")
                    planned.append(_interaction({"tool_calls": [{
                        "index": 0, "id": label, "type": "function",
                        "function": {"name": "read_file", "arguments": json.dumps({"path": name})},
                    }]}))
                answer = _material(rng, label + "-answer", 24)
                prompt = _material(rng, label + "-prompt", 42)
                planned.append(_interaction({"content": answer}))
                calls = control.plan_model_calls(session, thread, planned)
                accepted = await _complete(client, session, prompt)
                if cycle == 1:
                    first_user_messages.append(accepted["message_id"])
                if turn in (1, 3):
                    assert any(label in message["content"] for message in _request(target, calls[-1])["messages"]
                               if message["role"] == "tool")

            summary = _material(rng, f"summary-{cycle:02}", 8)
            control.plan_model_calls(session, thread, [_interaction({"content": summary})])
            response = await client.post(f"{root}/compact")
            receipt = response.raise_for_status().json()["data"]
            assert receipt["status"] == "scheduled", receipt
            async with asyncio.timeout(180):
                while True:
                    with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True)) as connection:
                        candidate = connection.execute(
                            "SELECT result_detail_ref,discarded_reason FROM context_compaction_candidates WHERE task_id=?",
                            (receipt["task_id"],),
                        ).fetchone()
                    if candidate is not None:
                        assert candidate[1] is None, candidate
                        if candidate[0] is not None:
                            break
                    await asyncio.sleep(0.15)
            call, = control.plan_model_calls(session, thread, [_interaction({"content": f"adopted-summary-{cycle:02}"})])
            await _complete(client, session, f"采用第 {cycle} 份摘要并继续处理。")
            assert f"summary-{cycle:02}" in json.dumps(_request(target, call)["messages"])
            (await observer.post("/__test__/history-storage-maintenance")).raise_for_status()
            measured = _capacity(index)
            assert measured["adopted"] == cycle
            with progress_path.open("a", encoding="utf-8") as progress:
                print(json.dumps({"cycle": cycle, "elapsed_seconds": monotonic() - started, **measured}), file=progress)
            with (closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True)) as connection,
                  breakdown_path.open("a", encoding="utf-8") as breakdown):
                pages = dict(connection.execute("SELECT name,sum(pgsize) FROM dbstat GROUP BY name"))
                print(json.dumps({"cycle": cycle, "allocated_by_object": pages}), file=breakdown)
            if baseline is None:
                baseline = measured
            else:
                _assert_growth(baseline, measured)

        # 用常规有界维护结清剩余空闲页；只采样实际文件，禁止用 VACUUM 副本代替。
        async with asyncio.timeout(180):
            while measured["freelist_count"] >= 32 or measured["sqlite_bytes"] != measured["page_count"] * measured["page_size"]:
                previous = measured
                (await observer.post("/__test__/history-storage-maintenance")).raise_for_status()
                measured = _capacity(index)
                assert measured != previous, ("正常维护未推进空闲页回收", measured)
        assert measured["adopted"] == _CYCLES
        assert baseline is not None
        _assert_growth(baseline, measured)
        (run.artifacts_dir / "capacity-settled.json").write_text(json.dumps(measured), encoding="utf-8")
        with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True)) as connection:
            assert connection.execute("PRAGMA quick_check").fetchall() == [("ok",)]
            assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        before_crash = _request(target, call)
        control_route = f"/api/v1/jobs/control?session_id={session}&thread_id={thread}"
        paused = (await client.post(control_route, json={"action": "pause", "operation_id": uuid4().hex})).raise_for_status()
        assert paused.json()["data"]["state"] == "paused"
        queued = await _submit(client, session, "暂停后重启，沿用现有摘要继续。")
        assert queued["disposition"] == "queued"
        assert target.backend is not None
        await asyncio.to_thread(terminate_process, target.backend.process, force=True)
        await asyncio.to_thread(target.restart)
        assert (await client.get(control_route)).raise_for_status().json()["data"]["state"] == "paused"

        resumed_call, = control.plan_model_calls(session, thread, [_interaction({"content": "崩溃续聊成功"})])
        (await client.post(control_route, json={"action": "resume", "expected_execution_id": None, "expected_pause_id": paused.json()["data"]["pause_id"]})).raise_for_status()
        opened = await wait_for_opened_message(client, queued, timeout=75)
        await wait_for_job_done(client, opened["job_id"])
        resumed_wire = _request(target, resumed_call)
        prefix = before_crash.pop("messages")
        assert resumed_wire.pop("messages")[:len(prefix)] == prefix
        assert resumed_wire == before_crash

        interrupted_call, = control.plan_model_calls(session, thread, [_interaction({"content": "这段回复应被打断"})])
        phase = "model.response_ready"
        control.arm(interrupted_call, phase)
        try:
            stopped_job = await _submit(client, session, "打断这条正在执行的请求。")
            await asyncio.to_thread(control.acknowledged, interrupted_call, phase, 25)
            stopping = asyncio.create_task(client.post(f"{root}/interrupt"))
            async with asyncio.timeout(15):
                while True:
                    status = (await client.get(f"/api/v1/jobs/{stopped_job['job_id']}")).raise_for_status().json()["data"]["status"]
                    if status in {"cancelling", "cancelled"}:
                        break
                    await asyncio.sleep(0.05)
        finally:
            control.release(interrupted_call, phase)
        (await stopping).raise_for_status()
        after_interrupt, = control.plan_model_calls(session, thread, [_interaction({"content": "从打断继续"})])
        await _complete(client, session, "继续之前的会话。")
        assert _request(target, after_interrupt)["messages"][:len(prefix)] == prefix

        head = (await client.post(f"{root}/history", json={"direction": "head", "turns": 1})).raise_for_status().json()["data"]
        first, = head["items"]
        assert "cycle-01-turn-1-prompt" in json.dumps(first)
        next_page = (await client.post(f"{root}/history", json={
            "direction": "after", "cursor": head["next_cursor"], "turns": 1,
        })).raise_for_status().json()["data"]
        assert "cycle-01-turn-2-prompt" in json.dumps(next_page["items"])
        answer, = [part for part in first["response_items"] if part["kind"] == "final_text"]
        point = (await client.get(f"{root}/fork-source-point", params={
            # 展示 view 保留已压缩原文，但旧 Item 在其中没有上下文资格。
            # 由 Fork owner 按 Item 定位仍曾采用它的冻结选集。
            "mode": "view_prefix_fork", "item_id": answer["source"]["item_id"],
        })).raise_for_status().json()["data"]
        child = await _fork(client, session, point, fork_deadlines, mode="view_prefix_fork", key="capacity-old-turn")
        child_session = child["session"]["session_id"]
        child_thread = child["thread_id"]
        child_call, = control.plan_model_calls(child_session, child_thread, [_interaction({"content": "从旧 Fork 继续"})])
        await _complete(client, child_session, "从第一个历史轮次继续。")
        child_messages = json.dumps(_request(target, child_call)["messages"])
        assert "cycle-01-turn-1-answer" in child_messages
        assert "cycle-01-turn-2-prompt" not in child_messages

        edit_call, = control.plan_model_calls(session, thread, [_interaction({"content": "从旧轮次继续"})])
        edit = await client.post(f"{root}/messages/{first_user_messages[1]}/replay", json={
            "action": "edit_and_continue", "content": "改写第一轮压缩前的第二条消息", "acknowledge_context_only": True,
        })
        await wait_for_job_done(client, edit.raise_for_status().json()["data"]["job_id"])
        edited_messages = json.dumps(_request(target, edit_call)["messages"])
        assert "cycle-01-turn-1-answer" in edited_messages
        assert "cycle-01-turn-2-answer" not in edited_messages and f"summary-{_CYCLES:02}" not in edited_messages
