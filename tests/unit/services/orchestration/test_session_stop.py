"""同一打断操作在策略发布后继续沿原 Thread 控制决定收尾。"""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.core.identifier import create_uuid_hex
from app.domain.session_stop import SessionStopPolicy, ThreadInterruptBinding
from app.schemas.internal_v2.execution_control import ThreadActivityControlRequest
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.orchestration.execution_queue import ExecutionQueueService
from app.services.orchestration.session_stop import SessionStopService


@pytest.mark.asyncio
async def test_interrupt_retry_uses_bound_queue_goal_and_resource_actions(tmp_path, session_bundle_factory):
    session = f"ses_{create_uuid_hex()}"
    session_bundle_factory(tmp_path, session)
    saver = RolloutCheckpointSaver(tmp_path)
    thread = saver._storage.storage.main_thread_id(session)
    queue = ExecutionQueueService(sessions_dir=tmp_path, owner=saver, input_reader=Mock())
    policy = SessionStopPolicy(
        scope="thread", jobs="interrupt", pending_messages="continue", debug="keep", background_task="keep",
        terminal="keep", browser="keep", collaboration="keep", goal="keep", thread_runtime="keep",
    )

    async def bind(session_id, thread_id, operation_id, *, policy):
        return await queue.bind_thread_interrupt(
            session_id, thread_id, operation_id=operation_id,
            binding=ThreadInterruptBinding(execution_id="execution", policy=policy),
        )

    async def run_control(session_id, operation, **kwargs):
        return await operation()

    sessions = Mock(session_read_admission=lambda _: nullcontext(), session_write_admission=lambda _: nullcontext(),
                    assert_stop_scope_open=Mock(), resolve_thread=AsyncMock(return_value=thread))
    jobs = Mock(bind_thread_interrupt=bind, run_session_control_operation=run_control,
                thread_control_snapshot=AsyncMock(return_value=Mock()),
                stop_session_jobs=AsyncMock(side_effect=[RuntimeError("收尾中断"), None, None]),
                notify_execution_boundary=AsyncMock())
    resources = AsyncMock()
    pause_goal = AsyncMock()
    service = SessionStopService(
        sessions=sessions, jobs=jobs, resources=resources, policy=lambda _: policy,
        interrupt=Mock(interrupt=AsyncMock(return_value=SimpleNamespace(status="cancelling"))),
        drain_collaboration=AsyncMock(), pause_goal=pause_goal, close_runtime=AsyncMock(),
        holders=(), advancement_changed=Mock(), pause_persistent_tasks=AsyncMock(), resume_execution=AsyncMock(),
    )
    command = ThreadActivityControlRequest(action="interrupt", operation_id=create_uuid_hex())
    with pytest.raises(RuntimeError, match="收尾中断"):
        await service.control_execution(session, thread, command)
    policy = policy.model_copy(update={"pending_messages": "discard", "goal": "pause", "terminal": "delete"})
    await service.control_execution(session, thread, command)
    assert jobs.notify_execution_boundary.await_count == 1
    assert jobs.stop_session_jobs.await_count == 2
    assert all(not call.kwargs["discard_pending"] for call in jobs.stop_session_jobs.await_args_list)
    pause_goal.assert_not_awaited()
    resources.cleanup_session.assert_not_awaited()

    await service.control_execution(session, thread, ThreadActivityControlRequest(action="interrupt", operation_id=create_uuid_hex()))
    assert jobs.stop_session_jobs.await_args.kwargs["discard_pending"]
    assert jobs.notify_execution_boundary.await_count == 1
    pause_goal.assert_awaited_once_with(session, thread)
    resources.cleanup_session.assert_awaited_once_with(session, policy=policy, thread_id=thread)
