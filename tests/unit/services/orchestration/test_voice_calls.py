"""合成的 Live HTTP 响应和双向 sideband；Thread 端口按测试控制接收与采用时点。"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.core.identifier import create_prefixed_id
from app.core.job_event_bus import EventType, JobEventBus
from app.runtime import voice_live
from app.runtime.network_proxy import ProxyRoutes
from app.schemas.internal_v2.message import ComposerInputAccepted
from app.schemas.voice_calls import VoiceCallRequest, VoicePreview
from app.services.orchestration.session_messages import ComposerInputNotReceived
from app.services.orchestration.voice_calls import VoiceCalls


class Socket:
    def __init__(self):
        self.input = asyncio.Queue()
        self.output = asyncio.Queue()
        self.closed = asyncio.Event()

    def __aiter__(self):
        return self

    async def __anext__(self):
        return json.dumps(await self.input.get())

    async def send(self, raw):
        frame = json.loads(raw)
        self.output.put_nowait(frame)
        if frame["type"].endswith(".append"):
            self.input.put_nowait({"type": frame["type"] + "ed", "client_event_id": frame["event_id"]})

    async def close(self):
        self.closed.set()

    def delta(self, text, start, end, role="input", key=None):
        self.input.put_nowait({
            "type": f"session.{role}_transcript.delta", "delta": text, "start_ms": start,
            "end_ms": end, "event_id": key or str(start),
        })

    def delegate(self, did, offset):
        self.input.put_nowait({"type": "session.delegation.created", "offset_ms": offset, "delegation": {"id": did}})

    async def expect(self, kind, did=None):
        async with asyncio.timeout(3):
            frame = await self.output.get()
        assert frame["type"] == "session." + kind and frame.get("delegation_id") == did, frame
        return frame.get("content")

    async def accepted(self, did):
        await self.expect("thinking.append", did)
        return await self.expect("thinking.append", did)


@pytest.fixture
async def live(monkeypatch):
    sockets = []
    offers = []
    target = VoiceCallRequest(session_id=create_prefixed_id("ses"), thread_id=create_prefixed_id("thr"), sdp="offer")
    model = {"api_key": "private-key", "model": "gpt-live-1.2", "endpoint": "https://speech.invalid/v1",
             "proxy_routes": ProxyRoutes((("https://", httpx.Proxy("http://proxy.invalid:12345")),))}
    config = SimpleNamespace(prepare_voice_model=AsyncMock(return_value=model))
    sessions = SimpleNamespace(resolve_thread=AsyncMock())
    receipts = {}

    async def submit(session_id, request, *, thread_id):
        assert (session_id, thread_id) == (target.session_id, target.thread_id)
        assert request.run.delivery == "start_or_steer_turn"
        receipt = ComposerInputAccepted(
            session_id=session_id, thread_id=thread_id, operation_id=request.operation_id, message_id="mid",
            delivery=request.run.delivery, disposition="queued", received_commit_id=1, revision=1,
            job_id=None, execution_id=None, turn_id=None, assembly_id=None,
        )
        receipts[request.operation_id] = receipt
        return receipt

    async def query(session_id, thread_id, operation_id):
        assert (session_id, thread_id) == (target.session_id, target.thread_id)
        return SimpleNamespace(accepted=receipts.get(operation_id))

    messages = SimpleNamespace(submit_user_message=AsyncMock(side_effect=submit), message_submission=AsyncMock(side_effect=query))
    saver = SimpleNamespace(execution_output=Mock(return_value=("公开正文 password=hidden", None)))
    jobs = SimpleNamespace(advancement_paused=Mock(return_value=False))
    calls = VoiceCalls(config, sessions, messages, saver, JobEventBus(), jobs)

    async def create(_transport, request):
        assert request.headers["authorization"] == "Bearer private-key"
        offers.append(json.loads(await request.aread()))
        return httpx.Response(201, json={"session": {"id": f"sid_{len(offers)}"},
                                        "transport": {"type": "webrtc", "sdp": "answer"}})

    async def connect(url, **options):
        assert url == f"wss://speech.invalid/v1/live/sessions/sid_{len(offers)}/attach"
        assert options["proxy"] == "http://proxy.invalid:12345"
        socket = Socket()
        sockets.append(socket)
        socket.input.put_nowait({"type": "session.started", "session": {"id": f"sid_{len(offers)}"}})
        return socket

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", create)
    monkeypatch.setattr(voice_live, "connect", connect)
    answer = await calls.open(target)
    try:
        yield SimpleNamespace(calls=calls, socket=sockets[0], sockets=sockets, offers=offers, target=target,
                              answer=answer, receipts=receipts, submit=submit, messages=messages)
    finally:
        await calls.close()


@pytest.mark.parametrize("invalid", ["好的", "那个", "确认", "继续", "嗯", "谢谢！", "a" * 16385])
async def test_no_side_effect_for_unclear_or_excessive_input(live, invalid):
    socket = live.socket
    socket.delta(invalid, 0, 100)
    socket.delegate("d", 100)
    assert "请重新" in await socket.expect("commentary.append", "d")
    live.messages.submit_user_message.assert_not_awaited()


async def test_time_boundary_roles_duplicates_and_concurrent_delegations(live):
    socket = live.socket
    socket.delegate("empty", 1)
    socket.delta("助手不能委派", 3, 6, "output")
    socket.delegate("assistant", 6)
    socket.delta("请读取", 7, 10)
    socket.delta("请读取", 7, 10)
    socket.delta("文件", 10, 20)
    socket.delta("再检查测试", 25, 30)
    socket.delegate("first", 20)
    socket.delegate("first", 20)
    socket.delta("迟到", 8, 12)
    socket.delegate("concurrent", 21)
    socket.delegate("next", 30)
    for did in ("empty", "assistant"):
        await socket.expect("commentary.append", did)
    await socket.accepted("first")
    await socket.expect("commentary.append", "concurrent")
    await socket.accepted("next")
    first, second = (call.args[1] for call in live.messages.submit_user_message.await_args_list)
    assert first.message.content.count("请读取文件") == 1 and "语音助手" in first.message.content
    assert "再检查测试" not in first.message.content and "再检查测试" in second.message.content
    assert "请读取" not in second.message.content and "迟到" not in second.message.content
    assert first.operation_id != second.operation_id


async def test_refusal_retains_context_and_unknown_is_reconciled_without_resubmit(live):
    socket = live.socket
    live.messages.submit_user_message.side_effect = [
        ComposerInputNotReceived(ValueError("拒绝")), TimeoutError(),
    ]
    socket.delta("请读取文件", 0, 10)
    socket.delegate("refused", 10)
    await socket.expect("thinking.append", "refused")
    assert "未接收" in await socket.expect("commentary.append", "refused")
    socket.delta("是 README", 11, 16)
    socket.delegate("unknown", 16)
    await socket.expect("thinking.append", "unknown")
    assert "未知" in await socket.expect("commentary.append", "unknown")
    socket.delegate("other", 17)
    assert "待核实" in await socket.expect("commentary.append", "other")
    request = live.messages.submit_user_message.await_args.args[1]
    assert "请读取文件" in request.message.content and "README" in request.message.content
    await live.submit(live.target.session_id, request, thread_id=live.target.thread_id)
    socket.delegate("unknown", 16)
    assert "已接收" in await socket.expect("thinking.append", "unknown")
    assert live.messages.submit_user_message.await_count == 2
    assert {call.args[-1] for call in live.messages.message_submission.await_args_list} == {request.operation_id}


@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled", "interrupted"])
async def test_only_one_public_result_per_execution(live, outcome):
    socket = live.socket
    live.calls.jobs.advancement_paused.return_value = True
    for index, did in enumerate(("a", "b")):
        socket.delta("检查文件" + did, index * 10, index * 10 + 10)
        socket.delegate(did, index * 10 + 10)
        assert "暂停" in await socket.accepted(did)
    for index, receipt in enumerate(live.receipts.values()):
        receipt.execution_id, receipt.turn_id = "actual", "turn"
        receipt.disposition = "applied" if index else "opened"
        receipt.execution_outcome = outcome
    await live.calls.events.publish("job", EventType.JOB_COMPLETED, {"session_id": live.target.session_id})
    result = await socket.expect("commentary.append", "a")
    if outcome == "completed":
        assert "公开正文" in result and "hidden" not in result
        live.calls.saver.execution_output.assert_called_once_with(live.target.session_id, live.target.thread_id,
                                                                  "actual", final_only=True)
    else:
        assert outcome in result
        live.calls.saver.execution_output.assert_not_called()
    assert "共用" in await socket.expect("thinking.append", "b")
    await live.calls.hang_up(live.answer.call_id)
    await socket.expect("close")
    assert socket.closed.is_set() and socket.output.empty()


async def test_hangup_disconnect_and_preview_isolation(live):
    first = live.socket
    first.delta("读取文件", 0, 20)
    first.delegate("d1", 20)
    await first.accepted("d1")
    await live.calls.hang_up(live.answer.call_id)
    await first.expect("close")
    assert first.closed.is_set()
    next_call = await live.calls.open(live.target)
    assert next_call.call_id != live.answer.call_id
    second = live.sockets[1]
    first.delegate("late", 20)
    second.delegate("d1", 20)
    assert "请重新" in await second.expect("commentary.append", "d1")
    preview = await live.calls.open(VoicePreview(sdp="recvonly", voice="marin"))
    third = live.sockets[2]
    assert live.offers[2]["session"]["delegation"] is None
    await third.expect("commentary.append")
    third.delegate("fake", 30)
    second.input.put_nowait({"type": "session.closed"})
    async with asyncio.timeout(2):
        await second.closed.wait()
    assert not third.closed.is_set()
    await live.calls.hang_up(preview.call_id)
    await third.expect("close")
    assert first.output.empty() and third.output.empty()
    live.messages.submit_user_message.assert_awaited_once()


async def test_attach_failure_does_not_expose_credentials_or_leave_a_call(live, monkeypatch):
    monkeypatch.setattr(voice_live, "connect", AsyncMock(side_effect=ConnectionRefusedError("private-key")))
    with pytest.raises(ConnectionError, match="附接失败") as error:
        await live.calls.open(live.target)
    assert "private-key" not in str(error.value)
    assert list(live.calls.calls) == [live.answer.call_id]


async def test_only_media_events_are_allowed_and_unfinished_input_is_not_dispatched(live):
    channel = live.offers[0]["session"]["client"]["data_channel"]
    assert {selector["type"] for selector in channel["allowed_server_events"]} == {
        "session.started", "session.closed", "error", "session.input_transcript.delta", "session.output_transcript.delta",
    }
    assert set(channel["allowed_client_events"]) == {
        "session.input_audio.mute", "session.input_audio.unmute", "session.close",
    }
    socket = live.socket
    socket.delta("跨越委派时间的片段", 0, 20)
    socket.delegate("incomplete", 15)
    socket.delta("过时指令", 20, 30)
    socket.delegate("expired", 120030)
    await socket.expect("commentary.append", "incomplete")
    await socket.expect("commentary.append", "expired")
    live.messages.submit_user_message.assert_not_awaited()


async def test_inflight_limit_and_unadopted_input_never_report_success(live):
    socket = live.socket
    for index in range(5):
        socket.delta("检查文件" + str(index), index * 10, index * 10 + 10)
        socket.delegate(str(index), index * 10 + 10)
    for index in range(4):
        await socket.accepted(str(index))
    assert "待核实" in await socket.expect("commentary.append", "4")
    assert live.messages.submit_user_message.await_count == 4
    receipt = next(iter(live.receipts.values()))
    receipt.disposition = "not_applied"
    receipt.execution_outcome = "completed"
    receipt.execution_id = "unrelated"
    socket.delegate("0", 10)
    assert "未被采用" in await socket.expect("commentary.append", "0")
    live.calls.saver.execution_output.assert_not_called()


async def test_disconnect_during_start_and_close_during_dispatch(live, monkeypatch):
    entered = asyncio.Event()
    released = asyncio.Event()

    async def block(*_args, **_kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            released.set()

    monkeypatch.setattr(voice_live, "connect", block)
    async with asyncio.timeout(3):
        opening = asyncio.create_task(live.calls.open(live.target))
        await entered.wait()
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await opening
        assert released.is_set()
        assert list(live.calls.calls) == [live.answer.call_id]
        entered.clear()
        released.clear()
        live.messages.submit_user_message.side_effect = block
        live.socket.delta("打开文件", 0, 10)
        live.socket.delegate("busy", 10)
        await live.socket.expect("thinking.append", "busy")
        await entered.wait()
        await live.calls.close()
        await live.socket.expect("close")
    assert released.is_set() and live.socket.closed.is_set() and not live.calls.calls


async def test_mismatched_receipt_is_not_consumed_or_broadcast(live):
    async def wrong(*args, **kwargs):
        receipt = await live.submit(*args, **kwargs)
        return receipt.model_copy(update={"operation_id": "unrelated"})

    live.messages.submit_user_message.side_effect = wrong
    live.socket.delta("读取文件", 0, 10)
    live.socket.delegate("d", 10)
    await live.socket.expect("thinking.append", "d")
    await live.socket.expect("close")
    live.calls.saver.execution_output.assert_not_called()


@pytest.mark.parametrize("status", [401, 429, 503])
async def test_http_error_discards_upstream_body_and_never_attaches(live, monkeypatch, status):
    async def refuse(_transport, _request):
        return httpx.Response(status, json={"error": "private-key"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    with pytest.raises(ConnectionError, match=f"HTTP {status}") as error:
        await live.calls.open(live.target)
    assert "private-key" not in str(error.value)
    assert len(live.sockets) == 1
