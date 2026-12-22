from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.messages import (
    list_main_thread_pending_requests,
    list_pending_requests,
    submit_session_composer_input,
    update_pending_request_policy,
    withdraw_pending_requests,
)
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.schemas.internal_v2.common import JobStatus
from app.schemas.internal_v2.message import MessageRunRequest
from app.schemas.internal_v2.pending_request import (
    PendingRequestListDTO,
    PendingRequestPolicyUpdateRequest,
    PendingRequestWithdrawalDTO,
    PendingRequestWithdrawalRequest,
)


class _JobService:
    def __init__(self, *, error: RuntimeError | None = None) -> None:
        self.calls: list[tuple[str, str, str, str, int]] = []
        self.error = error

    async def update_pending_policy(
        self,
        session_id: str,
        message_id: str,
        *,
        queue_dispatch_policy: str,
        thread_id: str,
        expected_thread_revision: int,
    ) -> PendingRequestListDTO:
        if self.error is not None:
            raise self.error
        self.calls.append(
            (session_id, message_id, queue_dispatch_policy, thread_id, expected_thread_revision)
        )
        return PendingRequestListDTO(
            session_id=session_id,
            snapshot_version=4,
        )


class _SessionMessageOrchestrator:
    def __init__(self) -> None:
        self.payload: MessageRunRequest | None = None

    async def submit_user_message(
        self,
        session_id: str,
        payload: MessageRunRequest,
        *,
        thread_id: str | None = None,
    ) -> dict[str, str]:
        del session_id, thread_id
        self.payload = payload
        return {"status": JobStatus.queued.value}


@pytest.fixture
def scoped_pending_readers(request: pytest.FixtureRequest):
    calls = []
    main_thread = "thr_018f0000000070008000000000000001"
    error = getattr(request, "param", None)

    class SessionReader:
        @asynccontextmanager
        async def session_read_admission(self, session_id):
            calls.append(("enter", session_id))
            if error is not None:
                raise error
            yield
            calls.append(("exit", session_id))

        async def resolve_thread(self, session_id, thread_id):
            calls.append(("resolve_thread", session_id, thread_id))
            return thread_id

        async def resolve_main_thread(self, session_id):
            calls.append(("resolve", session_id))
            return main_thread

    class PendingReader:
        async def withdraw_pending(self, session_id, thread_id, *, message_ids, for_edit=False):
            calls.append(("withdraw", session_id, thread_id, message_ids))
            return PendingRequestWithdrawalDTO(
                snapshot=PendingRequestListDTO(session_id=session_id, thread_id=thread_id),
                outcomes={message_id: "withdrawn" for message_id in message_ids},
            )

        async def list_pending(self, session_id, *, thread_id=None):
            calls.append(("pending", session_id, thread_id))
            if error is not None:
                raise error
            return PendingRequestListDTO(session_id=session_id, thread_id=thread_id)

    return PendingReader(), SessionReader(), calls, main_thread


@pytest.mark.asyncio
async def test_main_pending_route_resolves_canonical_scope_while_session_route_aggregates(
    scoped_pending_readers,
) -> None:
    job_service, session_service, calls, main_thread = scoped_pending_readers
    session_id = "ses_018f0000000070008000000000000001"
    main = await list_main_thread_pending_requests(
        session_id, _="local", request_id="request_scope",
        job_service=job_service, session_service=session_service,
    )
    aggregate = await list_pending_requests(
        session_id, _="local", request_id="request_scope", job_service=job_service, session_service=session_service,
    )
    assert main.data.thread_id == main_thread and aggregate.data.thread_id is None
    assert calls == [
        ("enter", session_id), ("resolve", session_id),
        ("pending", session_id, main_thread), ("exit", session_id),
        ("enter", session_id), ("pending", session_id, None), ("exit", session_id),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("main_scope", [False, True])
@pytest.mark.parametrize("scoped_pending_readers", [
    SessionDeletionPendingError("session_deletion_pending: 原 catalog 正在删除"),
    RuntimeError("原 pending owner 完整性故障"),
], indirect=True)
async def test_pending_read_maps_deleting_and_preserves_real_owner_failure(
    scoped_pending_readers, main_scope: bool,
) -> None:
    job_service, session_service, calls, _main_thread = scoped_pending_readers
    session_id = "ses_018f0000000070008000000000000001"
    try:
        if main_scope:
            await list_main_thread_pending_requests(
                session_id, _="local", request_id="request_deleting",
                job_service=job_service, session_service=session_service,
            )
        else:
            await list_pending_requests(
                session_id, _="local", request_id="request_deleting", job_service=job_service, session_service=session_service,
            )
    except HTTPException as error:
        assert error.status_code == 409
        assert error.detail == {
            "code": "session_deletion_pending",
            "message": "session_deletion_pending: 原 catalog 正在删除",
        }
    except RuntimeError as error:
        assert type(error) is RuntimeError
        assert str(error) == "原 pending owner 完整性故障"
    else:
        pytest.fail("失败的 pending owner 不能返回虚假的队列")
    assert calls == [("enter", session_id)]


@pytest.mark.asyncio
async def test_policy_api_forwards_target_thread_and_revision() -> None:
    service = _JobService()
    response = await update_pending_request_policy(
        "session_1",
        "message_1",
        PendingRequestPolicyUpdateRequest(
            queue_dispatch_policy="after_execution_interrupt",
            thread_id="thr_018f0000000070008000000000000001",
            expected_thread_revision=3,
        ),
        _="local",
        request_id="request_1",
        job_service=service,
    )

    assert response.data.snapshot_version == 4
    assert service.calls == [("session_1", "message_1", "after_execution_interrupt", "thr_018f0000000070008000000000000001", 3)]


@pytest.mark.asyncio
async def test_policy_api_maps_stale_snapshot_to_conflict() -> None:
    service = _JobService(error=RuntimeError("队列快照已过期"))

    with pytest.raises(HTTPException) as raised:
        await update_pending_request_policy(
            "session_1",
            "message_1",
            PendingRequestPolicyUpdateRequest(queue_dispatch_policy="after_execution",
                thread_id="thr_018f0000000070008000000000000001", expected_thread_revision=3),
            _="local",
            request_id="request_1",
            job_service=service,
        )

    assert raised.value.status_code == 409
    assert raised.value.detail == "队列快照已过期"


@pytest.mark.asyncio
async def test_message_api_forwards_queue_dispatch_policy() -> None:
    orchestrator = _SessionMessageOrchestrator()
    payload = MessageRunRequest.model_validate(
        {
            "operation_id": "op_test_queue_dispatch_policy",
            "message": {"content": "按工具结果投递"},
            "run": {
                "mode": "single_agent",
                "agent_id": "default",
                "queue_dispatch_policy": "after_execution_interrupt",
            },
        }
    )

    response = await submit_session_composer_input(
        "session_1",
        payload,
        _="local",
        request_id="request_1",
        session_orchestrator=orchestrator,
    )

    assert response.data == {"status": "queued"}
    assert orchestrator.payload is payload
    assert payload.run.queue_dispatch_policy == "after_execution_interrupt"


def test_old_dispatch_fields_are_rejected_explicitly() -> None:
    with pytest.raises(ValidationError):
        MessageRunRequest.model_validate(
            {
                "operation_id": "op_test_old_dispatch_fields",
                "message": {"content": "旧字段不能静默兼容"},
                "run": {
                    "mode": "single_agent",
                    "agent_id": "default",
                    "pending_kind": "steering",
                },
            }
        )

    for field in ("expected_snapshot_version", "enqueue_sequence"):
        with pytest.raises(ValidationError):
            PendingRequestPolicyUpdateRequest.model_validate({
                "queue_dispatch_policy": "after_execution",
                "thread_id": "thr_018f0000000070008000000000000001",
                "expected_thread_revision": 3,
                field: 99,
            })


@pytest.mark.asyncio
async def test_withdraw_pending_forwards_targets_and_keeps_request_identity(scoped_pending_readers):
    job_service, session_service, calls, _ = scoped_pending_readers
    session_id = "ses_018f0000000070008000000000000001"
    thread_id = "thr_018f0000000070008000000000000002"
    targets = ("msg_one", "msg_two")
    response = await withdraw_pending_requests(
        session_id, thread_id, PendingRequestWithdrawalRequest(message_ids=list(targets)),
        _="local", request_id="request_withdraw_scope", job_service=job_service, session_service=session_service,
    )
    assert response.request_id == "request_withdraw_scope"
    assert response.data.snapshot.thread_id == thread_id
    assert response.data.outcomes == dict.fromkeys(targets, "withdrawn")
    assert calls == [("enter", session_id), ("resolve_thread", session_id, thread_id),
                     ("exit", session_id), ("withdraw", session_id, thread_id, targets)]
