"""语音录放协议的合成输入、委派截点和逐通话身份。"""

import json
from hashlib import sha256
from pathlib import Path

import httpx
import pytest

from tests.support import voice_exchange
from tests.support.voice_exchange import VoiceExchange

_TRANSCRIBE = "https://api.openai.com/v1/audio/transcriptions"
_SESSIONS = "https://api.openai.com/v1/live/sessions"


@pytest.fixture
def audio():
    return b"synthetic-voice-input"


@pytest.fixture
def exchange(tmp_path):
    def build(operation="transcription", *, asset=None, answer="public result", audio=None):
        return VoiceExchange(mode="record" if asset is None else "replay", operation=operation,
                             artifacts=str(tmp_path), phrase="Read the file.", answer=answer,
                             audio_sha256=sha256(audio).hexdigest() if audio else None, asset=asset)
    return build


async def test_transcription_uses_content_and_parameters_not_boundary(exchange, tmp_path, audio):
    requests = []

    def provider(request):
        requests.append(request.headers["content-type"])
        return httpx.Response(200, json={"text": "Read the file.", "usage": {"total_tokens": 12, "private": 13}})

    params = {"files": {"file": ("dictation.wav", audio)}, "data": {"model": "gpt-transcribe"}}
    record = exchange(audio=audio)
    async with record.http_client()(transport=httpx.MockTransport(provider)) as client:
        response = await client.post(_TRANSCRIBE, headers={"authorization": "Bearer private-key"}, **params)
        assert response.json()["text"] == "Read the file."
    raw = (tmp_path / "voice-asset.json").read_bytes()
    for private in (b"Read the file.", b"private", audio):
        assert private not in raw and private not in (tmp_path / "voice-receipt.json").read_bytes()
    asset = json.loads(raw)
    replay = exchange(asset=asset, audio=audio)
    async with replay.http_client()(transport=httpx.MockTransport(provider)) as client:
        response = await client.post(_TRANSCRIBE, **params)
        assert response.request.headers["content-type"] != requests[0]
        assert response.json() == {"text": "Read the file."}
    assert replay.receipt["accepted"] and replay.receipt["sent"] == 0 and replay.receipt["usage"] is None
    assert replay.receipt["historical_usage"] == {"total_tokens": 12}
    for changed in ({"files": {"file": ("dictation.wav", b"wrong")}},
                    {"data": {"model": "changed"}}, {"data": {"model": "gpt-transcribe", "language": "en"}}):
        refused = exchange(asset=asset, audio=audio)
        async with refused.http_client()(transport=httpx.MockTransport(provider)) as client:
            with pytest.raises(ValueError):
                await client.post(_TRANSCRIBE, **(params | changed))
        assert not refused.receipt["accepted"]
    assert len(requests) == 1


async def test_failed_capture_preserves_response_without_resend(exchange, tmp_path, audio, monkeypatch):
    calls = []

    def provider(request):
        calls.append(request)
        return httpx.Response(200, json={"text": "Read the file."})

    write = voice_exchange.atomic_write

    def fail_asset(path, data):
        if path.name == "voice-asset.json":
            raise OSError("synthetic disk error")
        write(path, data)

    monkeypatch.setattr(voice_exchange, "atomic_write", fail_asset)
    record = exchange(audio=audio)
    async with record.http_client()(transport=httpx.MockTransport(provider)) as client:
        response = await client.post(_TRANSCRIBE, files={"file": ("dictation.wav", audio)}, data={"model": "gpt-transcribe"})
    assert response.json()["text"] == "Read the file." and len(calls) == 1
    assert not (tmp_path / "voice-asset.json").exists() and not record.receipt["accepted"]
    assert record.receipt["error"] == "OSError" and record.receipt["sent"] == 1


@pytest.fixture
def offer():
    return {"transport": {"type": "webrtc", "sdp": "private-offer"},
            "session": {"model": "gpt-live-1.2", "delegation": {"type": "client"},
                        "instructions": "delegate", "audio": {"output": {"voice": "marin"}}}}


@pytest.fixture
async def captured(exchange, tmp_path: Path, offer, monkeypatch):
    from unittest.mock import AsyncMock

    record = exchange("call")
    sid = "private-session"
    did = "private-delegation"
    response = {"session": {"id": sid}, "transport": {"type": "webrtc", "sdp": "private-answer"}}
    first = {"type": "session.output_transcript.delta", "event_id": "private-event",
             "delta": "Read ", "start_ms": 0, "end_ms": 20}
    second = {**first, "type": "session.input_transcript.delta", "event_id": "user", "delta": "the file.",
              "start_ms": 20, "end_ms": 40}
    future = {**second, "event_id": "future", "start_ms": 40, "end_ms": 50, "delta": "private-future"}
    delegate = {"type": "session.delegation.created", "offset_ms": 40, "delegation": {"id": did}}
    frames = [first, first, second, future, delegate, delegate, {**future, "delta": "private-tail"},
              {"type": "session.commentary.appended", "client_event_id": "private-ack"}]
    socket = AsyncMock()
    socket.__aiter__.return_value = iter(json.dumps(frame) for frame in frames)
    monkeypatch.setattr(voice_exchange, "_NoRedirect", AsyncMock(return_value=socket))
    async with record.http_client()(transport=httpx.MockTransport(lambda _: httpx.Response(201, json=response))) as client:
        await client.post(_SESSIONS, json=offer)
    stream = await record.connect(f"wss://api.openai.com/v1/live/sessions/{sid}/attach")
    for _ in range(7):
        await anext(stream)
    record.call.accepted.add(did)
    for kind in ["thinking", "thinking", "commentary"]:
        await stream.send(json.dumps({"type": f"session.{kind}.append", "delegation_id": did, "event_id": "private-ack",
                                      "content": "public result"}))
    await anext(stream)
    await stream.send('{"type":"session.close"}')
    await stream.close()
    raw = (tmp_path / "voice-asset.json").read_bytes()
    assert b"private" not in raw and b"public result" not in raw
    assert record.receipt["sent"] == 2 and record.receipt["accepted"]
    return json.loads(raw)


async def test_call_rebuilds_identity_preserves_cut_and_requires_current_send(exchange, offer, captured):
    previous = None
    for index in range(2):
        current = exchange("call", asset=captured, answer=f"result {index}")
        async with current.http_client()() as client:
            response = await client.post(_SESSIONS, json={**offer, "transport": {"type": "webrtc", "sdp": "new-offer"}})
        sid = response.json()["session"]["id"]
        socket = await current.connect(f"wss://api.openai.com/v1/live/sessions/{sid}/attach")
        started, first, duplicate, second, delegate, repeated = [json.loads(await anext(socket)) for _ in range(6)]
        assert started["session"]["id"] == sid and first == duplicate and repeated == delegate
        assert first["type"] == "session.output_transcript.delta" and second["type"] == "session.input_transcript.delta"
        assert first["delta"] + second["delta"] == "Read the file." and second["end_ms"] == delegate["offset_ms"] == 40
        did = delegate["delegation"]["id"]
        if previous:
            assert all(a != b for a, b in zip(previous, (sid, did, first["event_id"]), strict=True))
        previous = sid, did, first["event_id"]
        current.call.accepted.add(did)
        for kind in ["thinking", "thinking", "commentary"]:
            await socket.send(json.dumps({"type": f"session.{kind}.append", "delegation_id": did,
                                          "event_id": f"ack-{index}", "content": f"result {index}"}))
            current.call.receive({"type": "session.commentary.appended", "client_event_id": "ack-old"})
            assert not current.call.confirmed
            assert json.loads(await anext(socket))["client_event_id"] == f"ack-{index}"
        await socket.send('{"type":"session.close"}')
        await socket.close()
        assert current.receipt["accepted"] and current.receipt["sent"] == 0
    missing = exchange("call", asset=captured)
    missing.call.receive({"type": "session.commentary.appended", "client_event_id": "ack-1"})
    missing.complete()
    assert not missing.call.confirmed and not missing.receipt["accepted"]


@pytest.mark.parametrize("change", [{"audio": {"output": {"voice": "ash"}}}, {"instructions": "changed"},
                                    {"model": "changed"}, {"delegation": None}])
async def test_changed_call_rejected_before_first_transcript(exchange, offer, captured, change):
    replay = exchange("call", asset=captured)
    async with replay.http_client()() as client:
        with pytest.raises(ValueError):
            await client.post(_SESSIONS, json={**offer, "session": offer["session"] | change})
    assert replay.sid is None and not replay.receipt["sent"]


def test_voice_publication_checks_staged_bytes_and_delegation_capture(tmp_path, captured):
    from unittest.mock import Mock

    from tests.support.voice_live_upstream import VoiceScenario

    cache = Mock()
    scenario = VoiceScenario(tmp_path, cache, "record")
    receipt = scenario.receipt()
    assert receipt["accepted"]
    scenario.publish(receipt)
    assert json.loads(cache.publish.call_args.args[0]["voice"]) == captured
    (tmp_path / "voice-asset.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="暂存摘要"):
        scenario.publish(receipt)
    assert cache.publish.call_count == 1


def test_unaccepted_or_conflicting_fragment_is_never_cached(exchange, tmp_path):
    record = exchange("call")
    first = {"type": "session.input_transcript.delta", "event_id": "user",
             "delta": "Read the file.", "start_ms": 10, "end_ms": 30}
    record.call.receive(first)
    record.call.receive({**first, "delta": "private unaccepted content"})
    record.call.receive({"type": "session.delegation.created", "offset_ms": 30, "delegation": {"id": "d"}})
    for kind in ("thinking", "thinking", "commentary"):
        record.call.send({"type": f"session.{kind}.append", "delegation_id": "d", "content": "public result", "event_id": "x"})
    record.call.receive({"type": "session.commentary.appended", "client_event_id": "x"})
    record.call.send({"type": "session.close"})
    record.complete()
    assert not record.receipt["accepted"]
    record.call.accepted.add("d")
    record.complete()
    assert not record.receipt["accepted"]
    assert not (tmp_path / "voice-asset.json").exists()
    assert b"private" not in (tmp_path / "voice-receipt.json").read_bytes()
