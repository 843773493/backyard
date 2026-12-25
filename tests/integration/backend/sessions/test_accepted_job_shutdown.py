"""真实任务准入后装载失败，原 Job 仍可取消、重试或留给下次启动。"""

from __future__ import annotations

import json
import sqlite3

import pytest

from app import main
from app.core.path_utils import workspace_context
from app.prompting import internal_message_factory
from app.schemas.internal_v2.common import ControlAction, JobStatus
from app.schemas.internal_v2.job import JobControlRequest
from app.services.business.job.service import JobService
from tests.integration.backend.sessions.test_persistent_tasks import (
    _target,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    RuntimeSourceCase,
    _job,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    source_case as source_case,  # noqa: PLC0414 - 沿当前文件隔离产品工作区。
)
from tests.support.trace_storage import trace_bytes


@pytest.mark.parametrize("operation", ["cancel", "shutdown", "redispatch"])
async def test_accepted_job_survives_projection_failure(
    source_case: RuntimeSourceCase, monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    case = source_case
    session_id, thread_id, _ = await _target(case)
    jobs = case.container.job_service
    assert isinstance(jobs, JobService)
    assert jobs._bus is not None
    saver, dispatcher = case.container.checkpointer, case.container.runtime_source_dispatcher
    backend = main.app.state.workspace_lifespan
    raw_error = ValueError("注入已接受 Job 的队列装载失败")

    def fail_projection(*_args: object, **_kwargs: object) -> str:
        raise raw_error

    await case.plan(session_id, [{"content": "原接受项经唯一队列重试完成。"}])
    try:
        with monkeypatch.context() as fault:
            fault.setattr(jobs._pending_requests, "load", fail_projection)
            message = internal_message_factory.build(kind="checkpoint_reminder", control="用原身份恢复待派发工作。")
            with pytest.raises(ValueError) as failed:
                await dispatcher.submit(session_id, thread_id, message, source_id="test:recovery",
                                        idempotency_key="accepted-projection", task_trigger="follow_up")
        assert failed.value is raw_error
        wakeup = dispatcher.submitted(session_id, thread_id, idempotency_key="accepted-projection")
        assert wakeup is not None
        job = jobs._jobs[wakeup.job_id]
        assert job.task is None and jobs._thread_current_job == {}
        assert jobs._pending_queue.queued_job_ids(session_id) == ()
        identity = case.sql(session_id, thread_id,
            "SELECT execution_id,job_id,admission_idempotency_key,admission_payload_hash FROM executions")
        assert len(identity) == 1 and identity[0][:3] == (
            wakeup.execution_id, wakeup.job_id, wakeup.admission_idempotency_key,
        )
        assert saver.runtime_execution_outcome(session_id, thread_id, wakeup.execution_id) == "unknown"
        database = saver._storage.storage.root(session_id, thread_id=thread_id) / "index.sqlite"
        with workspace_context(case.container.workspace_id, case.workspace):
            assert len(await jobs.drain_blockers()) == 1
        assert case.call_count(session_id, thread_id) == 0

        trace_path = case.container.session_service.path_resolver.resolve_session_node(session_id) / "logs/traces/trace.sqlite"
        if operation == "shutdown":
            # 停机不是取消：后继 Backend 继续拥有尚未开始的原持久接受项。
            queue_sql = (
                "SELECT job_id,execution_id,phase,claim_owner,input_json,input_hash "
                "FROM execution_queue WHERE job_id=?"
            )
            queue_before = case.sql(session_id, thread_id, queue_sql, (job.job_id,))
            entry, = queue_before
            assert entry[:4] == (job.job_id, wakeup.execution_id, "queued", None)
            await backend.close()
            assert backend.closed and main.app.state.workspace_lifespan is None
            assert jobs._jobs[wakeup.job_id] is job and job.status == JobStatus.accepted
            assert job.task is None and job.ended_at is None
            assert case.call_count(session_id, thread_id) == 0 and case.requests() == []
            events = [json.loads(line) for line in trace_bytes(trace_path).splitlines()]
            assert not any(event["job_id"] == wakeup.job_id and event["type"] in {
                "job_cancelled", "session_interrupted",
            } for event in events)
            with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as cold:
                assert cold.execute(queue_sql, (job.job_id,)).fetchall() == queue_before
                assert cold.execute(
                    "SELECT execution_id,job_id,admission_idempotency_key,admission_payload_hash,outcome FROM executions"
                ).fetchall() == [(*identity[0], "unknown")]
            case.write_actual("accepted-shutdown", {"identity": identity, "error": str(failed.value), "status": job.status.value})
            return
        if operation == "cancel":
            response = await jobs.control(wakeup.job_id, JobControlRequest(action=ControlAction.cancel))
            assert response.status == JobStatus.cancelled
        else:
            await dispatcher.dispatch(wakeup)
            await _job(case, wakeup.job_id)
            assert jobs._jobs[wakeup.job_id] is job
            assert job.status == JobStatus.completed
            assert case.call_count(session_id, thread_id) == 1
            case.write_actual("accepted-redispatch", {"identity": identity, "status": job.status.value})
            return

        assert job.status == JobStatus.cancelled and job.ended_at is not None
        assert jobs._pending_queue.queued_job_ids(session_id) == ()
        assert await jobs.drain_blockers() == [] and jobs._thread_current_job == {}
        assert jobs._pending_queue.snapshot_version(session_id) > 0
        assert case.call_count(session_id, thread_id) == 0 and case.requests() == []
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as cold:
            assert cold.execute("SELECT execution_id,job_id,admission_idempotency_key,admission_payload_hash,outcome FROM executions").fetchall() == [(*identity[0], "cancelled")]
        if operation == "cancel":
            await dispatcher.dispatch(wakeup)
            assert jobs._jobs[wakeup.job_id] is job and job.task is None
            assert case.call_count(session_id, thread_id) == 0
        case.write_actual(f"accepted-{operation}", {"identity": identity, "error": str(failed.value), "status": job.status.value})
    finally:
        # 红测也沿原装载/关闭入口结清，避免残留 Backend 污染后续用例。
        if not backend.closed:
            try:
                await backend.close()
            finally:
                if not backend.closed:
                    await backend.close()
