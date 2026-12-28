"""冻结消息流/轨迹流/Turn 重放/变更审查入口的「会话不存在」404 映射。

这些入口都会先经 catalog 路径解析器定位会话物理目录：会话缺失时解析器抛
``KeyError``，SessionService.get 抛 ``NotFoundError``（基类默认 status_code=500）。
适配层漏接就会把客户端输入错误落成无上下文 500，且 KeyError 的 str() 还会补引号。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Response

from app.api import message_stream as message_stream_api
from app.api import messages as messages_api
from app.api import sessions as sessions_api
from app.core.exceptions import NotFoundError
from app.schemas.internal_v2.message import MessageReplayRequest
from app.services.infrastructure.message_stream_store import (
    MessageStreamExpiredError,
    MessageStreamMissingProcessError,
    MessageStreamRead,
)

MISSING = "ses_019c1ef767ab76f28d14b4197977b6c3"
CATALOG_KEY_ERROR = KeyError(f"会话目录节点不存在: {MISSING}")
NOT_FOUND = NotFoundError(f"Session {MISSING} not found")


class _MissingSessionStore:
    """MessageStreamStore 只实现本测试触及的入口，均按会话缺失失败。"""

    async def open_existing(
        self, *, session_id: str, thread_id: str, turn_id: str, turn_stream_id=None, execution_id=None, read_scope=None
    ):
        raise CATALOG_KEY_ERROR

    async def admit_public_read(self, session_id, thread_id, read, *, admission):
        async with admission:
            raise AssertionError("已退出的目录不得登记读取")


@pytest.fixture
def finite_message_stream_api():
    app = FastAPI()
    app.include_router(message_stream_api.router)
    app.dependency_overrides.update({
        message_stream_api.verify_local_token: lambda: "local",
        message_stream_api.get_request_id: lambda: "request",
        message_stream_api._message_stream_thread: lambda: "thr_00000000400070008000000000000002",
        message_stream_api.get_job_service: lambda: None,
    })
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["", "/events", "/snapshot"])
async def test_finite_stream_distinguishes_expiry_before_headers_from_lost_files(finite_message_stream_api, suffix):
    source = "strm_archived"
    path = f"/sessions/{MISSING}/turns/turn_x/message-stream{suffix}"

    async def open_expired(**_kwargs):
        raise MessageStreamExpiredError(source)

    async def open_lost(**_kwargs):
        raise MessageStreamMissingProcessError("保留期内原件缺失")

    transport = httpx.ASGITransport(app=finite_message_stream_api, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://workspace") as client:
        overrides = finite_message_stream_api.dependency_overrides
        overrides[message_stream_api.get_message_stream_store] = lambda: SimpleNamespace(open_existing=open_expired)
        expired = await client.get(path, params={"turn_stream_id": source})
        assert expired.status_code == 410
        assert expired.headers["content-type"] == "application/json"
        assert expired.json()["detail"]["code"] == "message_stream_expired"
        assert expired.json()["detail"]["turn_stream_id"] == source
        overrides[message_stream_api.get_message_stream_store] = lambda: SimpleNamespace(open_existing=open_lost)
        missing = await client.get(path, params={"turn_stream_id": source})
        assert missing.status_code == 500


class _MissingSessionService:
    async def resolve_thread(self, session_id: str, thread_id: str):
        raise CATALOG_KEY_ERROR

    @asynccontextmanager
    async def session_read_admission(self, session_id: str):
        await self.resolve_thread(session_id, "thr_missing")
        yield

    async def ensure_trace_cursor(self, session_id: str, after_event_id, *, thread_id=None) -> None:
        raise NOT_FOUND

    def stream_trace_events(self, session_id: str, after_event_id=None, *, thread_id=None):
        raise AssertionError("会话缺失时不得进入事件流生成")


class _StubConfigService:
    def get_trace_stream_heartbeat_interval_seconds(self) -> float:
        raise AssertionError("会话缺失时不得读取心跳配置")


class _MissingReplayService:
    async def replay_message(self, session_id: str, target_message_id: str, request):
        raise CATALOG_KEY_ERROR

    async def replay_turn(self, session_id: str, turn_id: str, request):
        raise CATALOG_KEY_ERROR


@pytest.mark.asyncio
async def test_thread_transcript_maps_missing_session_to_404() -> None:
    with pytest.raises(HTTPException) as captured:
        await message_stream_api.thread_transcript_events(
            MISSING,
            thread_id="thr_00000000400070008000000000000002",
            _="local",
            request=_request_stub(),
            service=_MissingSessionService(),
            history=None,
            store=_MissingSessionStore(),
            read_scope=MessageStreamRead(),
        )

    assert captured.value.status_code == 404
    assert captured.value.detail == f"会话目录节点不存在: {MISSING}"


@pytest.mark.asyncio
async def test_stream_message_events_maps_missing_session_to_404() -> None:
    with pytest.raises(HTTPException) as captured:
        await message_stream_api.stream_message_events(
            MISSING,
            "turn_x",
            _request_stub(),
            MessageStreamRead(),
            turn_stream_id=None,
            thread_id="thr_00000000400070008000000000000002",
            after_seq=None,
            last_event_id=None,
            _="local",
            request_id="req",
            store=_MissingSessionStore(),
        )

    assert captured.value.status_code == 404
    assert captured.value.detail == f"会话目录节点不存在: {MISSING}"


@pytest.mark.asyncio
async def test_message_stream_snapshot_maps_missing_session_to_404() -> None:
    with pytest.raises(HTTPException) as captured:
        await message_stream_api.get_message_stream_snapshot(
            MISSING,
            "turn_x",
            MessageStreamRead(),
            turn_stream_id=None,
            thread_id="thr_00000000400070008000000000000002",
            _="local",
            request_id="req",
            store=_MissingSessionStore(),
        )

    assert captured.value.status_code == 404
    assert captured.value.detail == f"会话目录节点不存在: {MISSING}"


@pytest.mark.asyncio
async def test_list_message_stream_events_maps_missing_session_to_404() -> None:
    with pytest.raises(HTTPException) as captured:
        await message_stream_api.list_message_stream_events(
            Response(),
            MISSING,
            "turn_x",
            MessageStreamRead(),
            execution_id=None,
            turn_stream_id=None,
            thread_id="thr_00000000400070008000000000000002",
            after_seq=0,
            limit=100,
            _="local",
            request_id="req",
            store=_MissingSessionStore(),
        )

    assert captured.value.status_code == 404
    assert captured.value.detail == f"会话目录节点不存在: {MISSING}"


@pytest.mark.asyncio
async def test_trace_stream_maps_missing_session_to_404() -> None:
    with pytest.raises(HTTPException) as captured:
        await sessions_api.stream_session_traces(
            MISSING,
            after_event_id=None,
            last_event_id=None,
            _="local",
            session_service=_MissingSessionService(),
            config_service=_StubConfigService(),
        )

    assert captured.value.status_code == 404
    assert captured.value.detail == f"Session {MISSING} not found"


@pytest.mark.asyncio
async def test_replay_message_turn_maps_missing_session_to_404() -> None:
    with pytest.raises(HTTPException) as captured:
        await messages_api.replay_message_turn(
            MISSING,
            "msg_x",
            _replay_request(),
            _="local",
            request_id="req",
            replay_service=_MissingReplayService(),
        )

    assert captured.value.status_code == 404
    assert captured.value.detail == f"会话目录节点不存在: {MISSING}"


@pytest.mark.asyncio
async def test_replay_turn_maps_missing_session_to_404() -> None:
    with pytest.raises(HTTPException) as captured:
        await messages_api.replay_turn(
            MISSING,
            "turn_x",
            _replay_request(),
            _="local",
            request_id="req",
            replay_service=_MissingReplayService(),
        )

    assert captured.value.status_code == 404
    assert captured.value.detail == f"会话目录节点不存在: {MISSING}"


def _replay_request() -> MessageReplayRequest:
    return MessageReplayRequest(
        action="retry_failed",
        acknowledge_context_only=True,
    )


def _request_stub():
    """stream_message_events 只在响应体内使用 request.is_disconnected。"""

    class _Request:
        async def is_disconnected(self) -> bool:
            return False

    return _Request()
