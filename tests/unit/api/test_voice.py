"""真实 HTTP 解析、LiteLLM 与 OpenAI SDK，仅替换外部 HTTP 传输。"""

from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import voice
from app.api.deps import get_config_service, verify_local_token
from app.core.trace_middleware import TraceMiddleware
from app.runtime.network_proxy import ProxyRoutes


@pytest.fixture
def voice_api(monkeypatch):
    calls = []

    async def prepare(purpose):
        assert purpose == "transcription"
        return {"endpoint": "https://speech.invalid/v1", "model": "gpt-transcribe",
                "api_key": "fixture-key", "proxy_routes": ProxyRoutes(()),
                "request_options": {"default_headers": {"X-Speech-Route": "fixture"}}}

    async def upstream(_transport, request):
        calls.append(request)
        await request.aread()
        if b"timeout" in request.content:
            raise httpx.ReadTimeout("private upstream", request=request)
        if b"refused" in request.content or b"busy" in request.content:
            return httpx.Response(401 if b"refused" in request.content else 429,
                                  json={"error": {"message": "private upstream", "type": "upstream_error"}})
        return httpx.Response(200, json={"text": " " if b"silent" in request.content else "检查当前目录"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", upstream)
    app = FastAPI()
    app.add_middleware(TraceMiddleware)
    app.include_router(voice.router, prefix="/api/v1")
    app.dependency_overrides[get_config_service] = lambda: SimpleNamespace(prepare_voice_model=prepare)
    app.dependency_overrides[verify_local_token] = lambda: "local"
    with TestClient(app, headers={"Content-Type": "audio/webm;codecs=opus"}) as client:
        yield client, calls


def test_transcription_uses_explicit_provider_and_no_chat_parameters(voice_api):
    client, calls = voice_api
    result = client.post("/api/v1/voice/transcriptions", content=b"recorded-voice")
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "no-store"
    assert result.json() == {"code": 0, "message": "ok", "data": {"text": "检查当前目录"}, "request_id": result.headers["x-request-id"]}
    request, = calls
    assert request.url == "https://speech.invalid/v1/audio/transcriptions"
    assert request.headers["authorization"] == "Bearer fixture-key"
    assert request.headers["x-speech-route"] == "fixture"
    assert b'filename="dictation.webm"' in request.content
    assert b"recorded-voice" in request.content and b"gpt-transcribe" in request.content
    assert request.content.count(b"Content-Disposition: form-data") == 2


@pytest.mark.parametrize(("content", "status", "message"), [
    (b"silent", 502, "有效文字"), (b"refused", 502, "401"), (b"busy", 502, "429"), (b"timeout", 504, "超时"),
])
def test_transcription_failure_does_not_retry_or_echo_audio(voice_api, content, status, message):
    client, calls = voice_api
    result = client.post("/api/v1/voice/transcriptions", content=content)
    assert result.status_code == status and message in result.text
    assert "private upstream" not in result.text and "fixture-key" not in result.text
    assert len(calls) == 1


def test_transcription_rejects_empty_oversize_and_unknown_input_before_sending(voice_api, monkeypatch):
    client, calls = voice_api
    monkeypatch.setattr(voice, "MAX_RECORDING_BYTES", 4)
    path = "/api/v1/voice/transcriptions"
    assert client.post(path, content=b"").status_code == 400
    assert client.post(path, content=b"12345").status_code == 413
    assert client.post(path, content=b"1234", headers={"content-type": "text/plain"}).status_code == 415
    assert not calls
