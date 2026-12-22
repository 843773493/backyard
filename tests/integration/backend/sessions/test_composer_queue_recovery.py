"""真实 Gateway 下记录长历史队列预算，并核验领取和封存跨进程恢复。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from time import perf_counter, time
from uuid import uuid4

from app.protocol.gateway_http import MESSAGE_SUBMISSION_OUTCOME_HEADER
from tests.support.api_helpers import create_session
from tests.support.communication.cases import (
    CommunicationCase,
    _completed,
)
from tests.support.communication.cases import (
    communication_case as communication_case,  # noqa: PLC0414
)
from tests.support.e2e_control.harness import control_request
from tests.support.session_navigation.http_operations import (
    wait_for_navigation_operation,
)


async def test_composer_queue_reconciles_original_input_across_restart(communication_case: CommunicationCase) -> None:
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
            "run": {"agent_id": "default", "queue_dispatch_policy": delivery},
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

    first = submission("lost-reply-root", "重启后保留的主输入")
    second = submission("lost-reply-supplement", "重启后按原身份应用的长补充。" * 30, "supplement")
    queued_root, root_timing = await submit(first)
    queued_supplement, supplement_timing = await submit(second)
    queued_at = perf_counter()
    assert [(item["disposition"], item["job_id"], item["turn_id"]) for item in (queued_root, queued_supplement)] == [
        ("queued", None, None), ("queued", None, None),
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
            (queued_root["message_id"], None), (queued_supplement["message_id"], None),
        ]
        assert text not in response.text
    warm = sorted(sample["ms"] for sample in samples[1:])
    assert samples[0]["ms"] <= 3000 and warm[18] <= 500 and warm[-1] <= 1500
    assert max(sample["bytes"] for sample in samples) <= 512 * 1024

    await case.hard_restart()
    # 模拟未得到 POST 回执，先定点对账，再以同操作重试，而非产生新的用户输入。
    for body, original in ((first, queued_root), (second, queued_supplement)):
        current = await read_receipt(body["operation_id"])
        assert current["revision"] >= original["revision"]
        assert current == original | {"revision": current["revision"]}
        assert (await submit(body))[0] == current

    call = calls[-1]
    replay = case.replay.control
    replay.arm(call, "model.response_ready")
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
        await asyncio.to_thread(replay.acknowledged, call, "model.response_ready", 25)
        reached_upstream = time()
        opened, applied = await read_receipt(first["operation_id"]), await read_receipt(second["operation_id"])
        assert opened["disposition"] == "opened"
        assert (opened["job_id"], opened["execution_id"], opened["turn_id"]) == claimed[1:]
        assert opened["message_id"] == queued_root["message_id"]
        assert applied["disposition"] == "applied" and applied["assembly_id"]
        assert (applied["execution_id"], applied["turn_id"], applied["job_id"]) == (
            opened["execution_id"], opened["turn_id"], None,
        )
        wire = case.request(call)["messages"]
        expected = [body["message"]["content"] for body in (first, second)]
        assert [msg["content"] for msg in wire if msg["role"] == "user" and msg["content"] in expected] == expected
        with closing(sqlite3.connect(index)) as connection:
            started_at, sealed_at = connection.execute(
                "SELECT e.started_at,a.sealed_at FROM executions e JOIN context_assemblies a ON a.execution_id=e.execution_id "
                "WHERE a.assembly_id=?", (applied["assembly_id"],),
            ).fetchone()
        started, sealed = (datetime.fromisoformat(value).timestamp() for value in (started_at, sealed_at))
        assert started <= sealed <= reached_upstream
        # Provider 已见到这个请求但未返回；重启不得再派发同一次请求或重绑补充。
        await case.hard_restart()
        observed = [await read_receipt(body["operation_id"]) for body in (first, second)]
        for current, previous in zip(observed, (opened, applied), strict=True):
            assert current["revision"] >= previous["revision"]
            assert current == previous | {"revision": current["revision"]}
        assert (await submit(second))[0] == observed[1]
        assert (await case.client.get(queue)).raise_for_status().json()["data"]["requests"] == []
        with closing(sqlite3.connect(index)) as connection:
            assert connection.execute("SELECT count(*) FROM executions").fetchone()[0] == turns + 1
            assert connection.execute(
                "SELECT count(*) FROM model_calls WHERE assembly_id=?", (applied["assembly_id"],),
            ).fetchone()[0] == 1
        case.record("composer-queue-restart-budget", {
            "turns": turns, "items": items, "rollout_bytes": size, "first_read": samples[0], "warm_reads": samples[1:],
            "warm_p95_ms": warm[18], "warm_max_ms": warm[-1], "admissions": [root_timing, supplement_timing],
            "queued_until_resume_ms": (resumed_at - queued_at) * 1000,
            "recovered_start_until_seal_ms": (sealed - started) * 1000,
            "seal_until_provider_received_ms": (reached_upstream - sealed) * 1000,
            "opened": opened, "applied": applied, "wire_user_inputs": expected,
        })
    finally:
        resume_request.cancel()
        await asyncio.gather(resume_request, return_exceptions=True)
        await asyncio.to_thread(control_request, control_endpoint, {"action": "release_match", "barrier_id": claim_barrier})
        replay.release(call, "model.response_ready")


async def test_passive_head_blocks_supplement_and_archive_keeps_original_queue(
    communication_case: CommunicationCase,
) -> None:
    case = communication_case
    session = await create_session(case.client, "被动队首与归档边界")
    root = f"/api/v1/sessions/{session}"
    thread = (await case.client.get(f"{root}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    thread_root = f"{root}/threads/{thread}"
    queue = f"{root}/pending-requests?thread_id={thread}"
    model_call, blocked_call = await case.plan(session, [{"content": "自然结束"}, {"content": "不得运行"}])
    replay = case.replay.control

    async def submit(operation: str, policy: str = "after_execution"):
        return await case.client.post(f"{thread_root}/messages", json={
            "operation_id": operation, "message": {"content": operation}, "run": {"queue_dispatch_policy": policy},
        })

    async def assert_waiting():
        snapshot = (await case.client.get(queue)).raise_for_status().json()["data"]
        assert [(row["message_id"], row["job_id"]) for row in snapshot["requests"]] == [
            (head["message_id"], None), (tail["message_id"], None),
        ]
        assert not (case.replay.artifacts / f"{blocked_call}.json").exists()
        return snapshot

    replay.arm(model_call, "model.response_ready")
    try:
        running = (await submit("running")).raise_for_status().json()["data"]
        await asyncio.to_thread(replay.acknowledged, model_call, "model.response_ready", 25)
        head = (await submit("passive-head", "after_execution_interrupt")).raise_for_status().json()["data"]
        tail = (await submit("queued-tail", "supplement")).raise_for_status().json()["data"]
        assert head["disposition"] == tail["disposition"] == "queued"
        await assert_waiting()
    finally:
        replay.release(model_call, "model.response_ready")
    await _completed(case.client, running["job_id"])
    await assert_waiting()

    operation = f"op_{uuid4().hex}"
    phase = "archive.stop.admitted"
    replay.arm(session, phase)
    try:
        catalog = (await case.client.get("/api/v1/session-catalog/snapshot")).raise_for_status().json()["data"]
        selection = (await case.client.get(f"{thread_root}/selection")).raise_for_status().json()["data"]
        admitted = await case.client.post("/api/v1/session-catalog/operations:enqueue", json={"intents": [{
            "client_operation_id": operation, "client_sequence": 1, "kind": "archive_session",
            "base_catalog_revision": catalog["catalog_revision"], "target_node_id": session,
            "expected_revision": selection["session_node_revision"],
        }]})
        assert admitted.status_code == 202, admitted.text
        await asyncio.to_thread(replay.acknowledged, session, phase, 15)
        competing = await submit("archive-racer", "supplement")
        assert competing.status_code == 409 and competing.json()["detail"]["code"] == "archive_in_progress"
        assert competing.headers[MESSAGE_SUBMISSION_OUTCOME_HEADER] == "not_received"
        await assert_waiting()
    finally:
        replay.release(session, phase)
    archived = await wait_for_navigation_operation(case.client, operation)
    assert archived["state"] == "committed", archived
    competing = await submit("archive-racer", "supplement")
    assert competing.status_code == 409 and competing.json()["detail"]["code"] == "session_archived"
    assert competing.headers[MESSAGE_SUBMISSION_OUTCOME_HEADER] == "not_received"
    for original in (head, tail):
        receipt_path = f"{thread_root}/message-submissions/{original['operation_id']}"
        receipt = (await case.client.get(receipt_path)).raise_for_status().json()["data"]["accepted"]
        assert receipt == original | {"revision": receipt["revision"]}
    case.record("passive-queue-archive", {"archive": archived, "queue": await assert_waiting()})
