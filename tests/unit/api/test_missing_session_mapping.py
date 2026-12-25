"""验证缺失会话在 API 边界统一返回 404。"""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from fastapi import HTTPException

from app.api import messages as messages_api
from app.api import sessions as sessions_api
from app.core.exceptions import NotFoundError
from app.core.execution_identity import reset_current_gateway_id, set_current_gateway_id
from app.schemas.internal_v2.pending_request import PendingRequestWithdrawalRequest
from app.schemas.internal_v2.session_resource import SessionResourceControlRequest

MISSING = "ses_019c1ef767ab76f28d14b4197977b6c3"
CATALOG_KEY_ERROR = KeyError(f"会话目录节点不存在: {MISSING}")


def _raise(error: Exception):
    async def _call(*args, **kwargs):
        raise error

    return _call


class _FakeJobService:
    """pending-request 入口在会话缺失时由存储层抛 KeyError。"""

    async def list_pending(self, session_id: str, *, thread_id=None, after_commit=None, expected_revision=None):
        raise CATALOG_KEY_ERROR

    async def withdraw_pending(self, session_id: str, thread_id: str, *, message_ids, for_edit=False):
        raise CATALOG_KEY_ERROR


class _FakeMessageService:
    async def list(self, *, session_id: str, limit: int, cursor: str | None):
        raise CATALOG_KEY_ERROR

    async def get(self, *, session_id: str, message_id: str):
        raise CATALOG_KEY_ERROR

    async def get_agent_state_messages(self, *, session_id: str):
        raise CATALOG_KEY_ERROR


@pytest.fixture
def read_session_service():
    class ReadSessionService:
        workspace_id = "workspace-test"
        @asynccontextmanager
        async def session_read_admission(self, session_id: str):
            yield

        async def resolve_thread(self, session_id: str, thread_id: str):
            raise CATALOG_KEY_ERROR

    return ReadSessionService()


class _FakeGoalService:
    async def get_snapshot(self, session_id: str):
        raise NotFoundError(f"Session {session_id} not found")


class _FakeInformationService:
    async def get_information(self, session_id: str):
        raise NotFoundError(f"Session {session_id} not found")


class _FakeTraceSessionService:
    async def list_trace_events(self, session_id: str, *, cursor, limit, thread_id=None):
        raise NotFoundError(f"Session {session_id} not found")


class _FakeLlmLogService:
    def list_session_log_summaries(self, session_id: str, **_options):
        raise CATALOG_KEY_ERROR


class _FakeCompactionService:
    async def request_compaction(self, *, session_id: str, thread_id: str | None = None):
        raise NotFoundError(f"Session {session_id} not found")


class _FakeSessionResourceService:
    """control 在会话缺失时先由 SessionService.get 抛 NotFoundError。"""

    async def control(
        self, *, session_id: str, kind: str, resource_id: str, action: str, operation_id: str,
    ):
        raise NotFoundError(f"Session {session_id} not found")


@pytest.mark.asyncio
async def test_list_pending_requests_maps_missing_session_to_404(read_session_service) -> None:
    with pytest.raises(HTTPException) as captured:
        await messages_api.list_pending_requests(
            MISSING,
            _="local",
            request_id="req",
            job_service=_FakeJobService(),
            session_service=read_session_service,
        )

    assert captured.value.status_code == 404


@pytest.mark.asyncio
async def test_withdraw_pending_requests_maps_missing_session_to_404(read_session_service) -> None:
    with pytest.raises(HTTPException) as captured:
        await messages_api.withdraw_pending_requests(
            MISSING,
            "thr_018f0000000070008000000000000002",
            PendingRequestWithdrawalRequest(message_ids=["msg_one"]),
            _="local",
            request_id="req",
            job_service=_FakeJobService(),
            session_service=read_session_service,
        )

    assert captured.value.status_code == 404


@pytest.mark.asyncio
async def test_list_messages_maps_missing_session_to_404(read_session_service) -> None:
    with pytest.raises(HTTPException) as captured:
        await messages_api.list_messages(
            MISSING,
            limit=50,
            cursor=None,
            _="local",
            request_id="req",
            message_service=_FakeMessageService(),
            session_service=read_session_service,
        )

    assert captured.value.status_code == 404


@pytest.mark.asyncio
async def test_get_message_maps_missing_session_to_404(read_session_service) -> None:
    with pytest.raises(HTTPException) as captured:
        await messages_api.get_message(
            MISSING,
            "msg_x",
            _="local",
            request_id="req",
            message_service=_FakeMessageService(),
            session_service=read_session_service,
        )

    assert captured.value.status_code == 404


@pytest.mark.asyncio
async def test_agent_state_messages_maps_missing_session_to_404(read_session_service) -> None:
    with pytest.raises(HTTPException) as captured:
        await messages_api.get_agent_state_messages(
            MISSING,
            _="local",
            request_id="req",
            message_service=_FakeMessageService(),
            session_service=read_session_service,
        )

    assert captured.value.status_code == 404


@pytest.mark.asyncio
async def test_get_session_goal_maps_missing_session_to_404() -> None:
    with pytest.raises(HTTPException) as captured:
        await sessions_api.get_session_goal(
            MISSING,
            _="local",
            request_id="req",
            goal_service=_FakeGoalService(),
        )

    assert captured.value.status_code == 404


@pytest.mark.asyncio
async def test_get_session_goal_rejects_snapshot_below_minimum_sync_version() -> None:
    class GoalService:
        async def get_snapshot(self, session_id: str):
            return type("Snapshot", (), {"sync_version": 3})()

    with pytest.raises(HTTPException) as captured:
        await sessions_api.get_session_goal(
            "ses_019c1ef767ab76f28d14b419797b6c3",
            minimum_sync_version=4,
            _="local",
            request_id="req",
            goal_service=GoalService(),
        )

    assert captured.value.status_code == 409


@pytest.mark.asyncio
async def test_get_session_information_maps_missing_session_to_404() -> None:
    with pytest.raises(HTTPException) as captured:
        await sessions_api.get_session_information(
            MISSING,
            _="local",
            request_id="req",
            information_service=_FakeInformationService(),
        )

    assert captured.value.status_code == 404


@pytest.mark.asyncio
async def test_list_session_traces_maps_missing_session_to_404() -> None:
    with pytest.raises(HTTPException) as captured:
        await sessions_api.list_session_traces(
            MISSING,
            cursor=None,
            limit=100,
            _="local",
            request_id="req",
            session_service=_FakeTraceSessionService(),
        )

    assert captured.value.status_code == 404


@pytest.mark.asyncio
async def test_llm_request_logs_maps_missing_session_to_404(read_session_service) -> None:
    token = set_current_gateway_id("gateway_0123456789abcdef0123456789abcdef")
    try:
        with pytest.raises(HTTPException) as captured:
            await sessions_api.list_session_llm_request_logs(
                MISSING,
                _="local",
                request_id="req",
                llm_request_log_reader=_FakeLlmLogService(),
                sessions=read_session_service,
            )
    finally:
        reset_current_gateway_id(token)

    assert captured.value.status_code == 404


@pytest.mark.asyncio
async def test_compact_session_context_maps_missing_session_to_404() -> None:
    with pytest.raises(HTTPException) as captured:
        await sessions_api.compact_session_context(
            MISSING,
            _="local",
            request_id="req",
            context_compaction_service=_FakeCompactionService(),
        )

    assert captured.value.status_code == 404


@pytest.mark.asyncio
async def test_control_session_resource_maps_missing_session_to_404() -> None:
    with pytest.raises(HTTPException) as captured:
        await sessions_api.control_session_resource(
            MISSING,
            "terminal",
            "res_x",
            SessionResourceControlRequest(action="cancel"),
            _="local",
            request_id="req",
            session_resource_service=_FakeSessionResourceService(),
        )

    assert captured.value.status_code == 404
    assert captured.value.detail == f"Session {MISSING} not found"
