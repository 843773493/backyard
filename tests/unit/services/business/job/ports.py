"""Job 单元测试的显式端口替身；SQLite/崩溃正确性由集成测试证明。"""
from __future__ import annotations

from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from app.abstractions.execution_queue import ExecutionQueueLoad
from app.domain.itemized.execution_admission import (
    ExecutionAdmission,
    ExecutionAdmissionCursor,
    TurnExecutionIdentity,
)
from app.domain.itemized.execution_queue import (
    ExecutionQueueInput,
    ExecutionQueuePause,
    ExecutionQueueRecord,
)
from app.domain.itemized.execution_steering import ExecutionSteerSnapshot
from app.schemas.internal_v2.message import MessageDTO
from app.schemas.internal_v2.pending_request import (
    PendingRequestDTO,
    PendingRequestListDTO,
)
from app.services.business.job.service import JobService
from app.services.business.message_display import project_message_for_display


def queue_input(job) -> ExecutionQueueInput:
    return ExecutionQueueInput(execution_binding=job.execution_binding, message_id=job.message_id,
        agent_id=job.agent_id, model_plan_id=job.message_metadata.get("backyard_model_plan_id", "default"),
        queue_dispatch_policy=job.queue_dispatch_policy or "after_execution", gateway_id=job.gateway_id,
        request_id=job.request_id, created_at=job.message_created_at)


def enqueue_job(service, job, policy):
    """控制类单测显式装配准入端口回执，不声称由真实业务入口生成。"""
    job.queue_dispatch_policy = policy
    job.queue_record = service._input_owner.accept_job_input(job, queue_input=queue_input(job))
    return service._pending_queue.append(job.session_id, job.job_id, policy,
        thread_id=job.thread_id, enqueue_sequence=job.queue_record.cursor.commit_id)


@pytest.fixture
def job_service_factory():
    def make(**kwargs):
        if "input_owner" in kwargs:
            return JobService(**kwargs)
        states = {}
        records = {}
        revision = 0
        pauses = {}
        owner = Mock()
        store = Mock()

        def accept(job, *, queue_input):
            nonlocal revision
            if job.job_id in records:
                return records[job.job_id]
            binding = job.execution_binding
            user = isinstance(binding, TurnExecutionIdentity)
            admission = ExecutionAdmission(job.session_id, job.thread_id,
                f"execution-{job.job_id}" if user else binding.execution_id,
                job.job_id, binding.admission_idempotency_key, "turn" if user else "internal",
                binding.turn_id if user else None)
            record = ExecutionQueueRecord(ExecutionAdmissionCursor(admission, len(records) + 1,
                "acceptance" if user else "execution_admission"), queue_input,
                queue_input.queue_dispatch_policy, "queued", None, 0, queue_input.created_at, "unknown",
                not any(existing.cursor.admission.session_id == job.session_id
                        and existing.cursor.admission.thread_id == job.thread_id
                        and states[existing.cursor.admission.job_id].status.value not in
                        {"completed", "succeeded", "failed", "cancelled", "timed_out"}
                        for existing in records.values()), reorderable=user)
            states[job.job_id] = job
            records[job.job_id] = record
            revision += 1
            return record

        def message(reference):
            job = states[reference.job_id]
            return MessageDTO(message_id=job.message_id, session_id=job.session_id, thread_id=job.thread_id,
                role="user", content=job.message,
                metadata=job.message_metadata, attachments=job.attachments,
                created_at=job.message_created_at, updated_at=job.message_created_at)

        async def load(session_id):
            return ExecutionQueueLoad(
                tuple(record for record in records.values()
                      if record.cursor.admission.session_id == session_id and record.phase == "queued"),
                revision,
            )

        async def read_input(record, *, position, snapshot_version):
            identity = record.cursor.admission.job_id
            job = states[identity]
            binding = job.execution_binding
            return PendingRequestDTO(job_id=identity, execution_binding=binding, message_id=job.message_id,
                session_id=job.session_id, thread_id=job.thread_id,
                turn_id=binding.turn_id if isinstance(binding, TurnExecutionIdentity) else None,
                agent_id=job.agent_id, gateway_id=job.gateway_id, request_id=job.request_id,
                content=job.message, attachments=job.attachments, message_metadata=job.message_metadata,
                message_created_at=job.message_created_at, enqueue_sequence=record.cursor.commit_id,
                queue_dispatch_policy=record.queue_dispatch_policy, created_at=job.created_at, updated_at=job.updated_at,
                snapshot_version=snapshot_version, position=position)

        async def project(record, *, position, snapshot_version):
            request = await read_input(record, position=position, snapshot_version=snapshot_version)
            display = project_message_for_display(request.content, request.message_metadata)
            return request.model_copy(update={"content": display.content, "message_metadata": display.metadata})

        async def claim(record, *, completed_execution_id=None):
            nonlocal revision
            identity = record.cursor.admission.job_id
            previous = next((candidate for candidate in reversed(tuple(records.values()))
                             if candidate.claim_generation > 0 and candidate.cursor.admission.session_id == record.cursor.admission.session_id
                             and candidate.cursor.admission.thread_id == record.cursor.admission.thread_id), None)
            if completed_execution_id is not None and (previous is None or previous.cursor.admission.execution_id != completed_execution_id):
                return None
            if record.phase == "queued" and previous is not None:
                job = states[previous.cursor.admission.job_id]
                if job.status.value not in {"completed", "succeeded", "failed", "cancelled", "timed_out"}:
                    return None
                if record.queue_dispatch_policy == "after_execution_interrupt" and job.user_interrupt.request_id is None and not record.idle_eligible:
                    return None
            record = replace(record, phase="claimed", claim_owner="unit-holder", claim_generation=record.claim_generation + 1)
            records[identity] = record
            revision += 1
            handle = Mock(record=record)
            async def start(*, completed_execution_id=None):
                records[identity] = replace(record, phase="started")
            handle.start = AsyncMock(side_effect=start)
            handle.close = AsyncMock()
            return handle

        async def snapshot(session_id, thread_id, *, selected=None):
            loaded = await load(session_id)
            records_to_project = [record for record in (loaded.records if selected is None else selected.records)
                                  if (thread_id is None or record.cursor.admission.thread_id == thread_id) and record.phase == "queued"]
            return PendingRequestListDTO(session_id=session_id, thread_id=thread_id,
                requests=[await project(record, position=position, snapshot_version=loaded.snapshot_version)
                          for position, record in enumerate(records_to_project)],
                active_job_id=next((identity for identity, record in records.items()
                    if record.phase in {"claimed", "started"}
                    and record.cursor.admission.session_id == session_id
                    and (thread_id is None or record.cursor.admission.thread_id == thread_id)), None),
                snapshot_version=revision, thread_revision=revision if thread_id is not None else None)

        async def update(session_id, thread_id, job_id, policy, *, expected_thread_revision):
            nonlocal revision
            if expected_thread_revision != revision:
                raise RuntimeError("队列快照已过期")
            records[job_id] = replace(records[job_id], queue_dispatch_policy=policy)
            revision += 1

        async def pause_state(session_id, thread_id):
            pause = pauses.get((session_id, thread_id))
            if pause is not None and pause.execution_id is not None:
                job = next(job for job in states.values() if job.queue_record.cursor.admission.execution_id == pause.execution_id)
                outcome = "unknown" if job.status.value in {"running", "cancelling"} else "cancelled"
                return replace(pause, outcome=outcome)
            return pause

        async def pause(session_id, thread_id, *, execution_id):
            value = ExecutionQueuePause(session_id, thread_id, f"pause-{session_id}/{thread_id}", execution_id, "unknown" if execution_id else None)
            pauses[(session_id, thread_id)] = value
            return value

        async def resume(session_id, thread_id, *, pause_id, continuation_job_id=None):
            del pauses[(session_id, thread_id)]

        store.pause_state = AsyncMock(side_effect=pause_state)
        store.pause = AsyncMock(side_effect=pause)
        store.resume = AsyncMock(side_effect=resume)
        store.pauses = AsyncMock(return_value=())
        store.steer_snapshot = AsyncMock(side_effect=lambda session_id, thread_id: ExecutionSteerSnapshot(
            revision, (), any(record.cursor.admission.session_id == session_id
                              and record.cursor.admission.thread_id == thread_id and record.phase == "queued"
                              and record.cursor.admission.turn_id is not None for record in records.values()),
        ))
        owner.accept_job_input.side_effect = accept
        owner.accepted_job_message.side_effect = message
        store.load = AsyncMock(side_effect=load)
        store.project = AsyncMock(side_effect=project)
        store.read_input = AsyncMock(side_effect=read_input)
        store.snapshot = AsyncMock(side_effect=snapshot)
        store.record = AsyncMock(side_effect=lambda _session, _thread, identity: records[identity])
        store.records = AsyncMock(return_value=())
        store.composer_head = AsyncMock(return_value=None)
        store.unpaused_composer_inputs = AsyncMock(return_value=())
        store.snapshot_version = AsyncMock(side_effect=lambda _session, *, thread_id=None: revision)
        store.claim = AsyncMock(side_effect=claim)
        store.update_policy = AsyncMock(side_effect=update)
        return JobService(input_owner=owner, execution_queue_service=store, **kwargs)
    return make
