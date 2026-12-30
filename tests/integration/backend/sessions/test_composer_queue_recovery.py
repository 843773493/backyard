"""真实 Gateway 下记录长历史队列预算，并核验领取和封存跨进程恢复。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from time import perf_counter, time
from uuid import uuid4

import pytest

from app.services.infrastructure.rollout_context.execution.queue import (
    RolloutExecutionQueueMixin,
)
from tests.support.api_helpers import create_session
from tests.support.communication.cases import (
    CommunicationCase,
    _completed,
    _tool,
)
from tests.support.communication.cases import (
    communication_case as communication_case,  # noqa: PLC0414
)
from tests.support.e2e_control.harness import control_request


@pytest.mark.parametrize("turns", [2, 24], ids=["short-history", "long-history"])
async def test_pending_reads_keep_the_same_budget_as_history_grows(
    communication_case: CommunicationCase, turns: int,
) -> None:
    case = communication_case
    session = await create_session(case.client, "待发队列的历史长度对照")
    root = f"/api/v1/sessions/{session}"
    thread = (await case.client.get(f"{root}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    target = f"{root}/threads/{thread}"
    history = "已结算的历史不会出现在待发队列响应中。" * 120
    await case.plan(session, [{"content": f"{number}:{history}"} for number in range(turns)])

    async def submit(operation_id: str, content: str) -> dict[str, object]:
        response = await case.client.post(f"{target}/messages", json={
            "operation_id": operation_id, "message": {"content": content},
            "run": {"delivery": "after_execution"},
        })
        return response.raise_for_status().json()["data"]

    for number in range(turns):
        accepted = await submit(f"history-{number}", f"历史第 {number} 轮")
        await _completed(case.client, accepted["job_id"])
    response = await case.client.post(
        f"/api/v1/jobs/control?session_id={session}&thread_id={thread}",
        json={"action": "pause", "operation_id": uuid4().hex},
    )
    assert response.raise_for_status().json()["data"]["state"] == "paused"
    first = await submit("fixed-queue-1", "待发正文甲")
    second = await submit("fixed-queue-2", "待发正文乙")
    assert first["disposition"] == second["disposition"] == "queued"
    await case.hard_restart()

    def provider_requests() -> int:
        return sum(event["phase"] == "model.request_received" for event in case.replay.control.events)

    call_count = provider_requests()
    assert call_count == turns
    paths = {
        "bootstrap": f"{root}/bootstrap?thread_id={thread}",
        "pending": f"{root}/pending-requests?thread_id={thread}",
        "receipt": f"{target}/message-submissions/fixed-queue-2",
    }
    samples: dict[str, list[dict[str, object]]] = {name: [] for name in paths}
    for _ in range(21):
        for name, path in paths.items():
            started = perf_counter()
            response = (await case.client.get(path)).raise_for_status()
            elapsed_ms = (perf_counter() - started) * 1000
            envelope = response.json()
            assert envelope["request_id"] == response.headers["X-Request-ID"]
            if name == "bootstrap":
                bootstrap = envelope["data"]
                assert bootstrap["thread_id"] == thread
                assert bootstrap["latest_turn"]["ordinal"] == turns
                assert bootstrap["active_jobs"] == [] and bootstrap["active_job_count"] == 0
                assert bootstrap["active_job_id"] is None and not bootstrap["active_jobs_truncated"]
            elif name == "pending":
                assert history not in response.text
                assert [row["message_id"] for row in envelope["data"]["requests"]] == [
                    first["message_id"], second["message_id"],
                ]
            else:
                assert history not in response.text
                accepted = envelope["data"]["accepted"]
                assert accepted["message_id"] == second["message_id"] and accepted["disposition"] == "queued"
                assert accepted["job_id"] is None and accepted["assembly_id"] is None
                assert accepted["model_call_id"] is None and accepted["model_dispatch_state"] is None
                assert accepted["execution_outcome"] is None
            samples[name].append({"ms": elapsed_ms, "request_id": envelope["request_id"], "bytes": len(response.content)})

    index = case.main_thread_node(session) / "rollout/index.sqlite"
    with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True)) as connection:
        item_count = connection.execute("SELECT count(*) FROM item_catalog").fetchone()[0]
    metrics = {}
    for name, (first_read, *warm_reads) in samples.items():
        warm = sorted(sample["ms"] for sample in warm_reads)
        metrics[name] = {
            "first_read": first_read, "warm_reads": warm_reads,
            "warm_p50_ms": warm[9], "warm_p95_ms": warm[18], "warm_max_ms": warm[-1],
            "max_bytes": max(sample["bytes"] for sample in samples[name]),
        }
    case.record("pending-read-history-comparison", {
        "turns": turns, "items": item_count, "rollout_bytes": index.with_name("rollout.jsonl").stat().st_size,
        "queued_inputs": 2, "provider_requests_after_reads": provider_requests(), "endpoints": metrics,
    })
    assert provider_requests() == call_count
    for result in metrics.values():
        assert result["first_read"]["ms"] <= 3000
        assert result["warm_p95_ms"] <= 500 and result["warm_max_ms"] <= 1500
        assert result["max_bytes"] <= 512 * 1024


async def test_pending_queue_pages_follow_order_and_reject_an_old_revision(communication_case: CommunicationCase) -> None:
    case = communication_case
    session = await create_session(case.client, "待发队列续页与调序")
    root = f"/api/v1/sessions/{session}"
    thread = (await case.client.get(f"{root}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    target = f"{root}/threads/{thread}"
    (await case.client.post("/api/v1/jobs/control", params={"session_id": session, "thread_id": thread}, json={
        "action": "pause", "operation_id": uuid4().hex,
    })).raise_for_status()
    accepted = []
    for number in range(35):
        message = (await case.client.post(f"{target}/messages", json={
            "operation_id": f"queue-page-{number}", "message": {"content": f"待发第{number}条"},
            "run": {"delivery": "after_execution"},
        })).raise_for_status().json()["data"]
        assert message["job_id"] is None
        accepted.append(message["message_id"])

    async def first_page() -> dict[str, object]:
        return (await case.client.get(f"{root}/pending-requests", params={"thread_id": thread})).raise_for_status().json()["data"]

    def continuation(page: dict[str, object]) -> dict[str, object]:
        return {"thread_id": thread, "after_commit": page["next_after_commit"], "expected_revision": page["thread_revision"]}

    first = await first_page()
    second = (await case.client.get(f"{root}/pending-requests", params=continuation(first))).raise_for_status().json()["data"]
    assert first["request_count"] == second["request_count"] == 35
    assert [item["message_id"] for item in first["requests"]] == accepted[:32]
    assert [item["message_id"] for item in second["requests"]] == accepted[32:]
    assert second["next_after_commit"] is None
    reordered = (await case.client.put(f"{target}/pending-requests/order", json={
        "message_ids": [accepted[33], accepted[31], accepted[32]],
        "expected_thread_revision": first["thread_revision"],
    })).raise_for_status().json()["data"]
    assert [item["message_id"] for item in reordered["requests"]] == [*accepted[:31], accepted[33]]
    assert (await case.client.get(f"{root}/pending-requests", params=continuation(first))).status_code == 409
    updated = (await case.client.get(f"{root}/pending-requests", params=continuation(reordered))).raise_for_status().json()["data"]
    assert [item["message_id"] for item in updated["requests"]] == [accepted[31], accepted[32], accepted[34]]

    samples = []
    for _ in range(21):
        started = perf_counter()
        response = (await case.client.get(f"{root}/pending-requests", params=continuation(reordered))).raise_for_status()
        elapsed_ms = (perf_counter() - started) * 1000
        envelope = response.json()
        assert envelope["data"] == updated
        assert envelope["request_id"] == response.headers["X-Request-ID"]
        samples.append({"ms": elapsed_ms, "bytes": len(response.content), "request_id": envelope["request_id"]})

    captured: list[str] = []
    index = case.main_thread_node(session) / "rollout/index.sqlite"
    with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True)) as connection:
        connection.set_trace_callback(captured.append)
        RolloutExecutionQueueMixin._validate_snapshot_inputs(connection, session, thread, "")
        RolloutExecutionQueueMixin._composer_page_rows(connection, after_commit=reordered["next_after_commit"], limit=33)
        connection.set_trace_callback(None)
        plans = [[row[3] for row in connection.execute(f"EXPLAIN QUERY PLAN {sql}")] for sql in captured]

    assert not any(event["phase"] == "model.request_received" for event in case.replay.control.events)
    warm = sorted(sample["ms"] for sample in samples[1:])
    case.record("composer-queue-pagination", {
        "head": first, "tail": second, "reordered_tail": updated, "read_samples": samples, "query_plans": plans,
        "warm_p50_ms": warm[9], "warm_p95_ms": warm[18], "warm_max_ms": warm[-1],
    })
    assert any("SEARCH execution USING INDEX executions_unsettled_owner" in step for step in plans[0])
    assert any("SEARCH execution_queue USING INDEX execution_queue_dispatch_head" in step for plan in plans[2:] for step in plan)
    assert all("USE TEMP B-TREE" not in step and "SCAN execution_queue" not in step for plan in plans for step in plan)
    assert samples[0]["ms"] <= 3000 and warm[18] <= 500 and warm[-1] <= 1500
    assert max(sample["bytes"] for sample in samples) <= 512 * 1024


@pytest.mark.parametrize(
    ("provider_phase", "complete_after_claim"),
    [("model.transport.before_invoke", True), ("model.transport.before_invoke", False),
     ("model.response_ready", False)],
    ids=["claimed-before-preparation", "sealed-without-transport-evidence", "dispatched-before-reply"],
)
async def test_composer_queue_reconciles_original_input_across_restart(
    communication_case: CommunicationCase, provider_phase: str, complete_after_claim: bool,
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

    paused = (await case.client.post(control, json={"action": "pause", "operation_id": uuid4().hex})).raise_for_status().json()["data"]
    assert paused["state"] == "paused"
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
    case.record("composer-queue-read-budget", {
        "turns": turns, "items": items, "rollout_bytes": size, "first": samples[0], "warm": samples[1:],
        "warm_p50_ms": warm[9], "warm_p95_ms": warm[18], "warm_max_ms": warm[-1],
    })

    await case.hard_restart()
    # 模拟未得到 POST 回执，先定点对账，再以同操作重试，而非产生新的用户输入。
    for body, original in ((first, queued_root), (second, queued_steering)):
        current = await read_receipt(body["operation_id"])
        assert current["revision"] >= original["revision"]
        assert current == original | {"revision": current["revision"]}
        assert (await submit(body))[0] == current

    call = calls[-1]
    replay = case.replay.control

    def provider_requests() -> int:
        return sum(event["phase"] == "model.request_received" and event["operation_id"] == call
                   for event in replay.events)

    replay.arm(call, provider_phase)
    claim_barrier = "composer-durable-claim"
    replay.arm_match(claim_barrier, "execution.queue.claimed", {
        "session_id": session, "thread_id": thread, "claim_generation": 1,
    })
    control_endpoint = json.loads(replay.environment["BACKYARD_E2E_TEST_CONTROL"])
    resumed_at = perf_counter()
    resume_request = asyncio.create_task(case.client.post(control, json={"action": "resume", "expected_execution_id": None, "expected_pause_id": paused["pause_id"]}))
    try:
        claim = await asyncio.to_thread(replay.acknowledged_match, claim_barrier)
        with closing(sqlite3.connect(index)) as connection:
            claimed = connection.execute(
                "SELECT q.phase,e.job_id,e.execution_id,e.turn_id,q.composer_root_assembly_id FROM execution_queue q "
                "JOIN executions e ON e.execution_id=q.execution_id WHERE q.composer_operation_id=?",
                (first["operation_id"],),
            ).fetchone()
            assert claimed[:3] == ("claimed", claim["operation_id"], claim["details"]["execution_id"])
            assert claimed[4] is None
            assert connection.execute(
                "SELECT phase,composer_result FROM execution_queue WHERE composer_operation_id=?",
                (second["operation_id"],),
            ).fetchone() == ("queued", None)
        assert provider_requests() == 0
        await case.hard_restart()
        # 发起端已经丢失响应。结束原 HTTP 等待，直接核对后端接回同一持久 Job。
        resume_request.cancel()
        await asyncio.gather(resume_request, return_exceptions=True)
        await asyncio.to_thread(replay.acknowledged, call, provider_phase, 25)
        if complete_after_claim:
            # 强退点在领取后、首次装配前。恢复必须沿原准入继续，并且只发送一次。
            assert provider_requests() == 0
            replay.release(call, provider_phase)
            async with asyncio.timeout(30):
                while provider_requests() != 1:
                    await asyncio.sleep(0.02)
            async with asyncio.timeout(30):
                opened = await read_receipt(first["operation_id"])
                while opened["execution_outcome"] not in {"completed", "completed_empty"}:
                    await asyncio.sleep(0.02)
                    opened = await read_receipt(first["operation_id"])
            assert (opened["job_id"], opened["execution_id"], opened["turn_id"]) == claimed[1:4]
            assert opened["message_id"] == queued_root["message_id"]
            applied = await read_receipt(second["operation_id"])
            assert applied["assembly_id"] == opened["assembly_id"] and applied["disposition"] == "applied"
            expected = [body["message"]["content"] for body in (first, second)]
            assert [msg["content"] for msg in case.request(call)["messages"]
                    if msg["role"] == "user" and msg["content"] in expected] == expected
            with closing(sqlite3.connect(index)) as connection:
                row = connection.execute(
                    "SELECT model_call_id,dispatch_state,outcome FROM model_calls WHERE assembly_id=?",
                    (opened["assembly_id"],),
                ).fetchone()
                assert row == (call, "completed", "completed")
                assert connection.execute("SELECT count(*) FROM executions").fetchone()[0] == turns + 1
            assert provider_requests() == 1
            assert (await case.client.get(queue)).raise_for_status().json()["data"]["requests"] == []
            return
        reached_barrier = time()
        opened, applied = await read_receipt(first["operation_id"]), await read_receipt(second["operation_id"])
        if provider_phase == "model.response_ready":
            # 实收和登记提交可以交叠。此窗口要在登记已提交、回复未返回时强退。
            async with asyncio.timeout(10):
                while opened["model_call_id"] is None or applied["model_call_id"] is None:
                    await asyncio.sleep(0.02)
                    opened, applied = await read_receipt(first["operation_id"]), await read_receipt(second["operation_id"])
        assert opened["disposition"] == "opened"
        assert (opened["job_id"], opened["execution_id"], opened["turn_id"]) == claimed[1:4]
        assert opened["message_id"] == queued_root["message_id"]
        assert applied["disposition"] == "applied" and applied["assembly_id"]
        assert opened["assembly_id"] == applied["assembly_id"]
        assert opened["execution_outcome"] == applied["execution_outcome"] == "unknown"
        assert (applied["execution_id"], applied["turn_id"], applied["job_id"]) == (
            opened["execution_id"], opened["turn_id"], opened["job_id"],
        )
        bootstrap = (await case.client.get(f"{root}/bootstrap", params={"thread_id": thread})).raise_for_status()
        active = bootstrap.json()["data"]
        assert active["active_job_id"] == opened["job_id"] and active["active_job_count"] == 1
        assert [job["job_id"] for job in active["active_jobs"]] == [opened["job_id"]]
        expected = [body["message"]["content"] for body in (first, second)]
        call_count = int(provider_phase == "model.response_ready")
        assert provider_requests() == call_count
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
            dispatch_query = (
                "SELECT model_call_id,execution_id,outcome,dispatch_state FROM model_calls WHERE assembly_id=?",
                (applied["assembly_id"],),
            )
            before_loss = connection.execute(*dispatch_query).fetchall()
            if call_count:
                # 传输桩证明实际接收。登记的派发阶段可能已开始，但本地未提交响应终态。
                (model_call, execution, outcome, dispatch_state), = before_loss
                assert (model_call, execution, outcome) == (call, opened["execution_id"], "unknown")
                assert dispatch_state in {"unknown", "dispatched"}
            else:
                assert before_loss == []
            for input_receipt in (opened, applied):
                assert input_receipt["model_call_id"] == (call if call_count else None)
                assert input_receipt["model_dispatch_state"] == (dispatch_state if call_count else None)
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
            assert current == previous | {
                "revision": current["revision"],
                "model_dispatch_state": "unknown" if call_count else None,
                "execution_outcome": "execution_lost",
            }
        assert (await submit(second))[0] == observed[1]
        assert (await case.client.get(queue)).raise_for_status().json()["data"]["requests"] == []
        assert provider_received.exists() == bool(call_count)
        assert provider_requests() == call_count
        with closing(sqlite3.connect(index)) as connection:
            assert connection.execute(*assembly).fetchone() == frozen
            assert connection.execute("SELECT count(*) FROM executions").fetchone()[0] == turns + 1
            after_loss = connection.execute(*dispatch_query).fetchall()
            assert after_loss == ([(call, opened["execution_id"], "unknown", "unknown")] if call_count else [])
            assert connection.execute(
                "SELECT outcome FROM executions WHERE execution_id=?", (opened["execution_id"],),
            ).fetchone() == ("execution_lost",)
        case.record("composer-queue-restart-budget", {
            "turns": turns, "items": items, "rollout_bytes": size, "first_read": samples[0], "warm_reads": samples[1:],
            "warm_p95_ms": warm[18], "warm_max_ms": warm[-1], "admissions": [root_timing, steering_timing],
            "queued_until_resume_ms": (resumed_at - queued_at) * 1000,
            "recovered_start_until_seal_ms": (sealed - started) * 1000,
            "provider_phase": provider_phase, "seal_until_barrier_ms": (reached_barrier - sealed) * 1000,
            "opened": opened, "applied": applied, "receipts_after_restart": observed,
            "active_bootstrap_job": active["active_jobs"][0], "wire_user_inputs": expected if call_count else [],
            "provider_request_count": provider_requests(), "model_dispatch_after_restart": after_loss,
        })
        assert samples[0]["ms"] <= 3000 and warm[18] <= 500 and warm[-1] <= 1500
        assert max(sample["bytes"] for sample in samples) <= 512 * 1024
    finally:
        resume_request.cancel()
        await asyncio.gather(resume_request, return_exceptions=True)
        await asyncio.to_thread(control_request, control_endpoint, {"action": "release_match", "barrier_id": claim_barrier})
        replay.release(call, provider_phase)


async def test_converted_queue_input_recovers_after_lost_response(communication_case: CommunicationCase) -> None:
    case = communication_case
    session = await create_session(case.client, "转引导回执恢复")
    other_session = await create_session(case.client, "独立队列")

    async def target(owner: str) -> tuple[str, str, str]:
        root = f"/api/v1/sessions/{owner}"
        thread = (await case.client.get(f"{root}/main-thread")).raise_for_status().json()["data"]["thread_id"]
        return f"{root}/threads/{thread}", f"{root}/pending-requests?thread_id={thread}", thread

    root, queue, thread = await target(session)
    unrelated, other_queue, other_thread = await target(other_session)
    active, = await case.plan(session, [_tool("read_file", {"path": "README.md"}, "hold-conversion")], thread_id=thread)
    replay = case.replay.control
    tool = f"{active}:tool-call:hold-conversion"
    phase = "canonical.tool_result.before_commit"
    replay.arm(tool, phase)

    async def submit(owner: str, operation: str) -> dict[str, object]:
        return (await case.client.post(f"{owner}/messages", json={
            "operation_id": operation, "message": {"content": operation}, "run": {"delivery": "after_execution"},
        })).raise_for_status().json()["data"]

    try:
        await submit(root, "active")
        await asyncio.to_thread(replay.acknowledged, tool, phase, 25)
        control = f"/api/v1/jobs/control?session_id={other_session}&thread_id={other_thread}"
        (await case.client.post(control, json={"action": "pause", "operation_id": uuid4().hex})).raise_for_status()
        foreign = await submit(unrelated, "unrelated-pending")
        original = await submit(root, "to-convert")
        before = (await case.client.get(queue)).raise_for_status().json()["data"]
        await submit(root, "successor")
        current = (await case.client.get(queue)).raise_for_status().json()["data"]
        route = f"{root}/pending-requests/{original['message_id']}/steer"
        action = {"operation_id": "convert-queue-input", "expected_thread_revision": current["thread_revision"]}
        assert (await case.client.post(route, json=action | {"expected_thread_revision": before["thread_revision"]})).status_code == 409
        assert (await case.client.post(f"{root}/pending-requests/{foreign['message_id']}/steer", json=action)).status_code == 409
        assert (await case.client.get(queue)).raise_for_status().json()["data"] == current
        converted = await case.client.post(route, json=action)
        converted.raise_for_status()
        # 工具结果仍在提交边界，暂停阻止重启时领取尚未采用的输入。
        target_control = f"/api/v1/jobs/control?session_id={session}&thread_id={thread}"
        (await case.client.post(target_control, json={"action": "pause", "operation_id": uuid4().hex})).raise_for_status()
        # 请求端只知道操作身份，重启后先查原输入再沿原动作重试。
        await case.hard_restart()
        receipt = (await case.client.get(f"{root}/message-submissions/to-convert")).raise_for_status().json()["data"]["accepted"]
        retried = (await case.client.post(route, json=action)).raise_for_status().json()["data"]
        assert retried == receipt
        assert receipt["message_id"] == original["message_id"]
        assert receipt["operation_id"] == original["operation_id"]
        assert receipt["received_commit_id"] == original["received_commit_id"]
        assert receipt["delivery"] == "start_or_steer_turn" and receipt["assembly_id"] is None
        other = (await case.client.get(other_queue)).raise_for_status().json()["data"]["requests"]
        assert [item["message_id"] for item in other] == [foreign["message_id"]]
        provider_receives = [event["operation_id"] for event in replay.events if event["phase"] == "model.request_received"]
        assert provider_receives == [active]
        case.record("converted-queue-input-cold", {"before": original, "after": receipt, "foreign": other,
                                                 "request_id": converted.headers["X-Request-ID"], "provider_receives": provider_receives})
    finally:
        replay.release(tool, phase)


@pytest.mark.parametrize("phase", ["model.response_ready", "model.response_frame/1"])
async def test_steering_replaces_inflight_request_and_bypasses_ordinary_queue(
    communication_case: CommunicationCase, phase: str,
) -> None:
    case = communication_case
    session = await create_session(case.client, "引导替换在途请求")
    root = f"/api/v1/sessions/{session}"
    thread = (await case.client.get(f"{root}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    target = f"{root}/threads/{thread}"
    queue = f"{root}/pending-requests?thread_id={thread}"
    first, followup, next_turn = await case.plan(session, [
        {"content": "原流输出不得进入替换请求"},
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

    replay.arm(first, phase)
    replay.arm(followup, "model.response_ready")
    replay.arm(next_turn, "model.response_ready")
    try:
        # 首次采用根输入会推进队列版本。第一条回复仍被阻塞时，订阅者应已拿到可用于 CAS 的版本。
        events = f"/api/v1/jobs/control/events?session_id={session}&thread_id={thread}"
        async with case.client.stream("GET", events) as stream, asyncio.timeout(35):
            records = stream.raise_for_status().aiter_lines()
            await anext(records)
            running = await submit("A")
            await asyncio.to_thread(replay.acknowledged, first, phase, 25)
            opened = await receipt("A")
            assert opened["assembly_id"]
            async for line in records:
                frame = json.loads(line)
                if frame.get("event") == "pending" and frame["data"]["thread_revision"] == opened["revision"]:
                    assert frame["data"]["active_job_id"] == running["job_id"]
                    break
            else:
                pytest.fail("根输入封存后未收到同版本的待发队列")
        assert (await submit("B"))["disposition"] == "queued"
        will_steer = await submit("C")
        snapshot = (await case.client.get(queue)).raise_for_status().json()["data"]
        action = {"operation_id": "steer-C", "expected_thread_revision": snapshot["thread_revision"]}
        route = f"{target}/pending-requests/{will_steer['message_id']}/steer"
        started = perf_counter()
        response = await case.client.post(route, json=action)
        transfer_ms = (perf_counter() - started) * 1000
        transferred = response.raise_for_status().json()["data"]
        assert (transferred["operation_id"], transferred["message_id"]) == ("C", will_steer["message_id"])
        assert transferred["disposition"] in {"pending_steering", "applied"}
        assert transferred["delivery"] == "start_or_steer_turn"
        # 原流始终关在屏障前。下一请求抵达证明引导没有等待原流结束。
        await asyncio.to_thread(replay.acknowledged, followup, "model.response_ready", 25)
        wire = case.request(followup)["messages"]
        assert [msg["content"] for msg in wire if msg["role"] == "user"][-2:] == ["A", "C"]
        assert "原流输出不得进入替换请求" not in str(wire)
        stream = (await case.client.get(
            f"{root}/turns/{running['turn_id']}/message-stream/snapshot", params={"thread_id": thread},
        )).raise_for_status().json()["data"]
        original_call = next(call for call in stream["model_calls"] if call["model_call_id"] == first)
        assert (original_call["outcome"], original_call["completion_reason"]) == ("interrupted", "steer")
        assert stream["stream_status"] == "open" and stream.get("failure") is None
        applied = await receipt("C")
        assert (applied["disposition"], applied["job_id"], applied["execution_id"], applied["turn_id"]) == (
            "applied", running["job_id"], running["execution_id"], running["turn_id"],
        )
        repeated = (await case.client.post(route, json=action)).raise_for_status().json()["data"]
        assert repeated["assembly_id"] == applied["assembly_id"]
        assert (await receipt("B"))["disposition"] == "queued"
        replay.release(followup, "model.response_ready")
        await _completed(case.client, running["job_id"])
        complete = await receipt("C")
        assert complete["model_call_id"] == followup
        assert complete["model_dispatch_state"] == "completed"
        assert complete["execution_outcome"] == "completed"
        await asyncio.to_thread(replay.acknowledged, next_turn, "model.response_ready", 25)
        opened = await receipt("B")
        assert opened["disposition"] == "opened" and opened["turn_id"] != running["turn_id"]
        assert opened["assembly_id"] and opened["assembly_id"] != (await receipt("C"))["assembly_id"]
        assert case.request(next_turn)["messages"][-1]["content"] == "B"
        replay.release(next_turn, "model.response_ready")
        await _completed(case.client, opened["job_id"])
        assert [event["operation_id"] for event in replay.events if event["phase"] == "model.request_received"] == [
            first, followup, next_turn,
        ]
        case.record("thread-steering-boundary", {
            "transfer_ms": transfer_ms, "request_id": response.headers["X-Request-ID"],
            "running": running, "transferred": transferred, "applied": applied, "normal": opened,
        })
    finally:
        replay.release(first, phase)
        replay.release(followup, "model.response_ready")
        replay.release(next_turn, "model.response_ready")
