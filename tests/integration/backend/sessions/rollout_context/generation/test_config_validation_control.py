"""在真实热重载校验中打断旧 Job，核对控制、模型请求与发布锁的先后关系。"""

from __future__ import annotations

import asyncio
from threading import Event, get_ident
from time import perf_counter_ns
from uuid import uuid4

import pytest

from tests.harness.performance.observers import observe_calls, observe_loop
from tests.integration.backend.sessions.rollout_context.generation.test_job_config_reload import (
    _publish,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    RuntimeSourceCase,
    _composer_job,
    _job,
    _send,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    source_case as source_case,  # noqa: PLC0414 — 由本文件独立分配工作区、端口与回放。
)
from tests.support.api_helpers import create_session


async def _wait_for_cancellation(case: RuntimeSourceCase, job_id: str) -> None:
    async with asyncio.timeout(20):
        while True:
            status = (await case.client.get(f"/api/v1/jobs/{job_id}")).raise_for_status().json()["data"]
            if status["status"] in {"cancelling", "cancelled"}:
                return
            await asyncio.sleep(0.05)


@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
@pytest.mark.parametrize("entry", ["settings", "watcher"])
async def test_interrupt_and_send_while_candidate_validation_is_blocked(
    source_case: RuntimeSourceCase, entry: str, monkeypatch: pytest.MonkeyPatch, perf,
) -> None:
    case = source_case
    config = case.container.config_service
    store = config._snapshot_store
    previous = config.get_active_snapshot()
    session = await create_session(case.client, "候选校验期间的控制与发送")
    thread = await case.container.session_service.resolve_main_thread(session)
    first, during, changed, warm = await case.plan(session, [
        {"content": text} for text in ("打断", "原配置", "新配置", "同代复用")
    ])
    params = {"session_id": session, "thread_id": thread}
    control = "/api/v1/jobs/control"
    operation = {"action": "interrupt", "operation_id": uuid4().hex}
    owner = config._shadow_lifecycle._owner
    validate = owner._validator
    entered, release = Event(), Event()
    loop_thread = get_ident()

    def validate_candidate(payload):
        assert get_ident() != loop_thread
        with perf.stage("config.shadow.validate"):
            validate(payload)
        if not entered.is_set():
            entered.set()
            with perf.stage("config.shadow.test_barrier"):
                assert release.wait(45), "候选校验期间打断或新消息无法完成"

    # 继续使用所有业务方共享的原 RLock。只记录确实切换有效版本的最外层临界区。
    lock = store.publication_lock
    publications = []

    class ObservePublication:
        depth = 0

        def __enter__(self):
            start = perf_counter_ns()
            lock.acquire()
            if self.depth == 0:
                self.acquired = perf_counter_ns()
                self.wait = self.acquired - start
                self.before = store._snapshot.revision
            self.depth += 1

        def __exit__(self, *_exc):
            self.depth -= 1
            if self.depth == 0 and self.before != store._snapshot.revision:
                publications.append({
                    "from": self.before, "to": store._snapshot.revision,
                    "wait_ns": self.wait, "held_ns": perf_counter_ns() - self.acquired,
                })
            lock.release()

    phase = "model.response_ready"
    case.control.arm(first, phase)
    async with asyncio.TaskGroup() as tasks:
        try:
            initial = await _send(case, session, "打断这一轮")
            await asyncio.to_thread(case.control.acknowledged, first, phase, 30)
            running = (await case.client.get(control, params=params)).raise_for_status().json()["data"]
            assert running["job_id"] == initial["job_id"] and running["execution_id"]
            monkeypatch.setattr(store, "publication_lock", ObservePublication())
            monkeypatch.setattr(owner, "_validator", validate_candidate)
            async with observe_loop(perf):
                with (
                    observe_calls(store, ("_candidate_builder",)),
                    observe_calls(config, ("_preflight_source_edit", "get_source_document", "_read_saved_source_view")),
                ):
                    publishing = tasks.create_task(_publish(case, entry, "model"))
                    assert await asyncio.to_thread(entered.wait, 30)
                    stopping = tasks.create_task(case.client.post(control, params=params, json=operation))
                    await _wait_for_cancellation(case, initial["job_id"])
                    case.control.release(first, phase)
                    receipt = (await stopping).raise_for_status().json()["data"]["interrupt_receipt"]
                    assert receipt == {"operation_id": operation["operation_id"], "execution_id": running["execution_id"]}
                    await _job(case, initial["job_id"], "cancelled")
                    await _composer_job(case, await _send(case, session, "候选校验中继续"))
                    assert not publishing.done() and not publications
                    assert config.get_active_snapshot().revision == previous.revision
                    assert "top_p" not in case.request(first) and "top_p" not in case.request(during)
                    release.set()
                    current = await publishing
        finally:
            release.set()
            case.control.release(first, phase)
    publication, = publications
    assert (publication["from"], publication["to"]) == (previous.revision, current.revision)
    assert [event.result for event in config.list_config_events()] == ["applied"]
    for name, call in (("first", changed), ("warm", warm)):
        with perf.stage(f"config.next_job.{name}"):
            await _composer_job(case, await _send(case, session, name))
        assert case.request(call)["top_p"] == 0.73
    assert case.call_count(session, thread) == 4
    builds = [event for event in case.control.events
              if event["phase"] == "thread.runtime.built" and event["operation_id"] == thread]
    assert len(builds) == 2
    case.write_actual("validation-control", {
        "entry": entry, "receipt": receipt, "publication": publication, "builds": builds,
        "calls": [first, during, changed, warm],
    })
