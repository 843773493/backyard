"""真实 Gateway 下记录长历史队列预算，并核验领取和封存跨进程恢复。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from time import perf_counter, time

import pytest

from tests.support.api_helpers import create_session
from tests.support.communication.cases import (
    CommunicationCase,
    _completed,
)
from tests.support.communication.cases import (
    communication_case as communication_case,  # noqa: PLC0414
)
from tests.support.e2e_control.harness import control_request


@pytest.mark.parametrize("provider_phase", ["model.transport.before_invoke", "model.response_ready"],
                         ids=["sealed-before-dispatch", "dispatched-before-reply"])
async def test_composer_queue_reconciles_original_input_across_restart(
    communication_case: CommunicationCase, provider_phase: str,
) -> None:
    case = communication_case
    session = await create_session(case.client, "长历史中的 Composer 待发消息")
    root = f"/api/v1/sessions/{session}"
    thread = (await case.client.get(f"{root}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    messages = f"{root}/threads/{thread}/messages"
    queue = f"{root}/pending-requests?thread_id={thread}"
    control = f"/api/v1/jobs/control?session_id={session}&thread_id={thread}"

    def submission(operation: str, content: str, delivery: str = "after_execution") -> dict[str, object]:
        return {
            "operation_id": operation, "message": {"content": content},
            "run": {"agent_id": "default", "delivery": delivery},
        }

    async def read_receipt(operation: str) -> dict[str, object]:
        return (await case.client.get(
            f"{root}/threads/{thread}/message-submissions/{operation}",
        )).raise_for_status().json()["data"]["accepted"]

    turns = 12
    text = "历史正文只沿正常模型请求读取，不进入待发队列 HTTP 结果。" * 200
    calls = await case.plan(session, [{"content": f"{i}:{text}"} for i in range(turns)] + [{"content": "复用原操作完成"}])
    for i in range(turns):
        response = await case.client.post(messages, json=submission(f"history-{i}", f"历史第 {i} 轮"))
        await _completed(case.client, response.raise_for_status().json()["data"]["job_id"])

    assert (await case.client.post(control, json={"action": "pause", "expected_execution_id": None})).raise_for_status().json()[
        "data"
    ]["state"] == "paused"
    index = case.main_thread_node(session) / "rollout/index.sqlite"
    with closing(sqlite3.connect(index)) as connection:
        items = connection.execute("SELECT count(*) FROM item_catalog").fetchone()[0]
    size = index.with_name("rollout.jsonl").stat().st_size
    assert items >= turns * 2 and size >= turns * len(text.encode())

    async def submit(body: dict[str, object]) -> tuple[dict[str, object], dict[str, object]]:
        started = perf_counter()
        response = await case.client.post(messages, json=body)
        envelope = response.raise_for_status().json()
        assert envelope["request_id"] == response.headers["X-Request-ID"]
        return envelope["data"], {
            "ms": (perf_counter() - started) * 1000, "request_id": envelope["request_id"],
            "bytes": len(response.content),
        }

    first = submission("lost-reply-root", "重启后保留的主输入", "start_or_steer_turn")
    second = submission("lost-reply-steer", "重启后按原身份应用的长引导。" * 30, "start_or_steer_turn")
    queued_root, root_timing = await submit(first)
    queued_steering, steering_timing = await submit(second)
    queued_at = perf_counter()
    assert [(item["disposition"], item["job_id"], item["turn_id"]) for item in (queued_root, queued_steering)] == [
        ("pending_steering", None, None), ("pending_steering", None, None),
    ]

    samples = []
    for _ in range(21):
        started = perf_counter()
        response = await case.client.get(queue)
        envelope = response.raise_for_status().json()
        samples.append({"ms": (perf_counter() - started) * 1000, "bytes": len(response.content),
                        "request_id": response.headers["X-Request-ID"], "response": envelope})
        assert envelope["request_id"] == samples[-1]["request_id"]
        assert [(row["message_id"], row["job_id"]) for row in envelope["data"]["requests"]] == [
            (queued_root["message_id"], None), (queued_steering["message_id"], None),
        ]
        assert text not in response.text
    warm = sorted(sample["ms"] for sample in samples[1:])
    assert samples[0]["ms"] <= 3000 and warm[18] <= 500 and warm[-1] <= 1500
    assert max(sample["bytes"] for sample in samples) <= 512 * 1024

    await case.hard_restart()
    # 模拟未得到 POST 回执，先定点对账，再以同操作重试，而非产生新的用户输入。
    for body, original in ((first, queued_root), (second, queued_steering)):
        current = await read_receipt(body["operation_id"])
        assert current["revision"] >= original["revision"]
        assert current == original | {"revision": current["revision"]}
        assert (await submit(body))[0] == current

    call = calls[-1]
    replay = case.replay.control
    replay.arm(call, provider_phase)
    claim_barrier = "composer-durable-claim"
    replay.arm_match(claim_barrier, "execution.queue.claimed", {
        "session_id": session, "thread_id": thread, "claim_generation": 1,
    })
    control_endpoint = json.loads(replay.environment["BACKYARD_E2E_TEST_CONTROL"])
    resumed_at = perf_counter()
    resume_request = asyncio.create_task(case.client.post(control, json={"action": "resume", "expected_execution_id": None}))
    try:
        claim = await asyncio.to_thread(replay.acknowledged_match, claim_barrier)
        with closing(sqlite3.connect(index)) as connection:
            claimed = connection.execute(
                "SELECT q.phase,e.job_id,e.execution_id,e.turn_id FROM execution_queue q "
                "JOIN executions e ON e.execution_id=q.execution_id WHERE q.composer_operation_id=?",
                (first["operation_id"],),
            ).fetchone()
            assert claimed[:3] == ("claimed", claim["operation_id"], claim["details"]["execution_id"])
            assert connection.execute(
                "SELECT phase,composer_result FROM execution_queue WHERE composer_operation_id=?",
                (second["operation_id"],),
            ).fetchone() == ("queued", None)
        await case.hard_restart()
        # 旧 HTTP 请求失去连接不改变持久 Job。启动恢复必须接同一已领取项。
        await asyncio.gather(resume_request, return_exceptions=True)
        await asyncio.to_thread(replay.acknowledged, call, provider_phase, 25)
        reached_barrier = time()
        opened, applied = await read_receipt(first["operation_id"]), await read_receipt(second["operation_id"])
        assert opened["disposition"] == "opened"
        assert (opened["job_id"], opened["execution_id"], opened["turn_id"]) == claimed[1:]
        assert opened["message_id"] == queued_root["message_id"]
        assert applied["disposition"] == "applied" and applied["assembly_id"]
        assert (applied["execution_id"], applied["turn_id"], applied["job_id"]) == (
            opened["execution_id"], opened["turn_id"], None,
        )
        expected = [body["message"]["content"] for body in (first, second)]
        call_count = int(provider_phase == "model.response_ready")
        provider_received = case.replay.artifacts / f"{call}.json"
        if call_count:
            wire = case.request(call)["messages"]
            assert [msg["content"] for msg in wire if msg["role"] == "user" and msg["content"] in expected] == expected
        else:
            assert not provider_received.exists()
        assembly = ("SELECT request_hash,snapshot_json,sealed_at FROM context_assemblies WHERE assembly_id=?",
                    (applied["assembly_id"],))
        with closing(sqlite3.connect(index)) as connection:
            frozen = connection.execute(*assembly).fetchone()
            started_at, sealed_at = connection.execute(
                "SELECT e.started_at,a.sealed_at FROM executions e JOIN context_assemblies a ON a.execution_id=e.execution_id "
                "WHERE a.assembly_id=?", (applied["assembly_id"],),
            ).fetchone()
        started, sealed = (datetime.fromisoformat(value).timestamp() for value in (started_at, sealed_at))
        assert started <= sealed <= reached_barrier
        # 封存已证明采用。进程退出后按原派发事实恢复，不重新封存或重新采用输入。
        await case.hard_restart()
        observed = [await read_receipt(body["operation_id"]) for body in (first, second)]
        for current, previous in zip(observed, (opened, applied), strict=True):
            assert current["revision"] >= previous["revision"]
            assert current == previous | {"revision": current["revision"]}
        assert (await submit(second))[0] == observed[1]
        assert (await case.client.get(queue)).raise_for_status().json()["data"]["requests"] == []
        assert provider_received.exists() == bool(call_count)
        with closing(sqlite3.connect(index)) as connection:
            assert connection.execute(*assembly).fetchone() == frozen
            assert connection.execute("SELECT count(*) FROM executions").fetchone()[0] == turns + 1
            assert connection.execute(
                "SELECT count(*) FROM model_calls WHERE assembly_id=?", (applied["assembly_id"],),
            ).fetchone()[0] == call_count
        case.record("composer-queue-restart-budget", {
            "turns": turns, "items": items, "rollout_bytes": size, "first_read": samples[0], "warm_reads": samples[1:],
            "warm_p95_ms": warm[18], "warm_max_ms": warm[-1], "admissions": [root_timing, steering_timing],
            "queued_until_resume_ms": (resumed_at - queued_at) * 1000,
            "recovered_start_until_seal_ms": (sealed - started) * 1000,
            "provider_phase": provider_phase, "seal_until_barrier_ms": (reached_barrier - sealed) * 1000,
            "opened": opened, "applied": applied, "wire_user_inputs": expected if call_count else [],
        })
    finally:
        resume_request.cancel()
        await asyncio.gather(resume_request, return_exceptions=True)
        await asyncio.to_thread(control_request, control_endpoint, {"action": "release_match", "barrier_id": claim_barrier})
        replay.release(call, provider_phase)


async def test_steering_keeps_inflight_request_and_bypasses_ordinary_queue(communication_case: CommunicationCase) -> None:
    case = communication_case
    session = await create_session(case.client, "引导不抢占在途请求")
    root = f"/api/v1/sessions/{session}"
    thread = (await case.client.get(f"{root}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    target = f"{root}/threads/{thread}"
    queue = f"{root}/pending-requests?thread_id={thread}"
    first, followup, next_turn = await case.plan(session, [
        {"content": "", "tool_calls": [
            {"index": 0, "id": "steering-glob", "type": "function",
             "function": {"name": "glob", "arguments": '{"path":".","pattern":"*"}'}},
        ]},
        {"content": "引导在同一轮采用"}, {"content": "普通消息另开一轮"},
    ])
    replay = case.replay.control

    async def submit(operation: str, delivery: str = "after_execution"):
        response = await case.client.post(f"{target}/messages", json={
            "operation_id": operation, "message": {"content": operation}, "run": {"delivery": delivery},
        })
        return response.raise_for_status().json()["data"]

    async def receipt(operation: str):
        response = await case.client.get(f"{target}/message-submissions/{operation}")
        return response.raise_for_status().json()["data"]["accepted"]

    replay.arm(first, "model.response_ready")
    replay.arm(followup, "model.response_ready")
    replay.arm(next_turn, "model.response_ready")
    try:
        running = await submit("A")
        await asyncio.to_thread(replay.acknowledged, first, "model.response_ready", 25)
        normal = await submit("B")
        will_steer = await submit("C")
        snapshot = (await case.client.get(queue)).raise_for_status().json()["data"]
        action = {"operation_id": "steer-C", "expected_thread_revision": snapshot["thread_revision"]}
        route = f"{target}/pending-requests/{will_steer['message_id']}/steer"
        started = perf_counter()
        response = await case.client.post(route, json=action)
        transfer_ms = (perf_counter() - started) * 1000
        transferred = response.raise_for_status().json()["data"]
        assert (transferred["operation_id"], transferred["message_id"], transferred["disposition"]) == (
            "C", will_steer["message_id"], "pending_steering",
        )
        assert (await case.client.post(route, json=action)).raise_for_status().json()["data"] == transferred
        draft = await submit("D", "start_or_steer_turn")
        assert draft["disposition"] == "pending_steering"
        observed = (await case.client.get(queue)).raise_for_status().json()["data"]["requests"]
        assert {row["message_id"]: row["pending_steering"] for row in observed} == {
            normal["message_id"]: False, transferred["message_id"]: True, draft["message_id"]: True,
        }
        assert not (case.replay.artifacts / f"{followup}.json").exists()
        replay.release(first, "model.response_ready")
        await asyncio.to_thread(replay.acknowledged, followup, "model.response_ready", 25)
        wire = case.request(followup)["messages"]
        assert [msg["content"] for msg in wire if msg["role"] == "user" and msg["content"] in {"A", "B", "C", "D"}] == [
            "A", "C", "D",
        ]
        assert any(msg["role"] == "tool" for msg in wire)
        for operation in ("C", "D"):
            applied = await receipt(operation)
            assert (applied["disposition"], applied["execution_id"], applied["turn_id"]) == (
                "applied", running["execution_id"], running["turn_id"],
            )
        assert (await receipt("B"))["disposition"] == "queued"
        replay.release(followup, "model.response_ready")
        await _completed(case.client, running["job_id"])
        await asyncio.to_thread(replay.acknowledged, next_turn, "model.response_ready", 25)
        opened = await receipt("B")
        assert opened["disposition"] == "opened" and opened["turn_id"] != running["turn_id"]
        replay.release(next_turn, "model.response_ready")
        await _completed(case.client, opened["job_id"])
        case.record("thread-steering-boundary", {
            "transfer_ms": transfer_ms, "request_id": response.headers["X-Request-ID"],
            "running": running, "transferred": transferred, "draft": draft, "normal": opened,
        })
    finally:
        replay.release(first, "model.response_ready")
        replay.release(followup, "model.response_ready")
        replay.release(next_turn, "model.response_ready")
