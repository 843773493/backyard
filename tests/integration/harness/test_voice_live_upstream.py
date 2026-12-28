"""用本机 socket 验证真实语音验收装具的前置、代理拒绝和回环边界。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack
from dataclasses import dataclass, field
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from dotenv import dotenv_values
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidProxyStatus

from app.core.filesystem import open_private_file
from tests.harness.python.run_context import TestRunContext
from tests.support.http_server import running_http_server
from tests.support.voice_exchange import VoiceExchange
from tests.support.voice_live_upstream import (
    LiveVoiceUpstream,
    isolated_voice_credentials,
    voice_proxy,
)


@dataclass
class LocalEndpoints:
    upstream: httpx.URL
    proxy: str
    loopback: str
    proxy_requests: list[str] = field(default_factory=list)
    direct_connections: int = 0


@pytest.fixture
async def endpoints() -> AsyncIterator[LocalEndpoints]:
    async def capture_direct(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        local.direct_connections += 1
        writer.close()
        await writer.wait_closed()

    class RejectProxy(BaseHTTPRequestHandler):
        def do_CONNECT(self) -> None:
            local.proxy_requests.append(self.path)
            self.send_response(403)
            self.end_headers()

        def log_message(self, _format: str, *args: object) -> None:
            pass

    class Health(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()

        def log_message(self, _format: str, *args: object) -> None:
            pass

    origin = await asyncio.start_server(capture_direct, "127.0.0.2", 0)
    async with origin:
        with ExitStack() as services:
            proxy = services.enter_context(running_http_server(ThreadingHTTPServer(("127.0.0.1", 0), RejectProxy)))
            health = services.enter_context(running_http_server(ThreadingHTTPServer(("127.0.0.1", 0), Health)))
            # 区分外部测试目标与自动绕过的数字回环地址，二者都只在本机监听。
            local = LocalEndpoints(
                upstream=httpx.URL(f"https://127.0.0.2:{origin.sockets[0].getsockname()[1]}/v1/live"),
                proxy=f"http://127.0.0.1:{proxy.server_port}", loopback=f"http://127.0.0.1:{health.server_port}/health",
            )
            yield local


@pytest.fixture
def isolated_paths(tmp_path: Path, request: pytest.FixtureRequest) -> tuple[Path, Path, Path]:
    artifacts = TestRunContext.from_test_file(request.node.path).prepare().artifacts_dir
    return tmp_path / "fixture.env", tmp_path / "backyard-home", artifacts


@pytest.mark.parametrize("case", ["missing", "bypass", "wildcard"])
async def test_missing_or_bypassed_proxy_blocks_before_launch(
    case: str, endpoints: LocalEndpoints, isolated_paths: tuple[Path, Path, Path],
) -> None:
    source, home, _ = isolated_paths
    entries = ["OPENAI_API_KEY=synthetic-voice-key"]
    if case != "missing":
        entries.append(f"HTTPS_PROXY={endpoints.proxy}")
        entries.append(f"no_proxy={endpoints.upstream.host if case == 'bypass' else '*'}")
    source.write_text("\n".join(entries), encoding="utf-8")
    with (pytest.raises(ValueError, match="需要有效的 HTTPS 代理"),
          isolated_voice_credentials(source, home, upstream=endpoints.upstream)):
        pytest.fail("缺少安全出口时不能启动产品进程")
    assert not (home / "config/.env").exists()
    assert endpoints.proxy_requests == []
    assert endpoints.direct_connections == 0


@pytest.fixture
def voice_credentials(
    endpoints: LocalEndpoints, isolated_paths: tuple[Path, Path, Path],
) -> Iterator[LiveVoiceUpstream]:
    source, home, artifacts = isolated_paths
    source.write_text(
        f"OPENAI_API_KEY=synthetic-voice-key\nHTTPS_PROXY={endpoints.proxy}\n"
        "UNRELATED_SECRET=synthetic-other-key\n", encoding="utf-8",
    )
    with isolated_voice_credentials(source, home, upstream=endpoints.upstream) as routes:
        yield LiveVoiceUpstream(home, artifacts, routes, "/unused/in-offline-test")


async def test_rejected_proxy_receives_https_and_wss_connect_without_direct_fallback(
    endpoints: LocalEndpoints, isolated_paths: tuple[Path, Path, Path],
) -> None:
    source, home, _ = isolated_paths
    source.write_text(f"OPENAI_API_KEY=synthetic-voice-key\nHTTPS_PROXY={endpoints.proxy}\n", encoding="utf-8")
    target = endpoints.upstream
    with isolated_voice_credentials(source, home, upstream=target) as routes:
        async with httpx.AsyncClient(trust_env=False, proxy=voice_proxy(routes, target), timeout=2) as client:
            with pytest.raises(httpx.ProxyError, match="403"):
                await client.get(target)
        wss = target.copy_with(scheme="wss")
        with pytest.raises(InvalidProxyStatus) as error:
            async with connect(str(wss), proxy=str(voice_proxy(routes, wss).url), open_timeout=2):
                pytest.fail("拒绝代理不能被绕过")
        assert error.value.response.status_code == 403
    assert endpoints.proxy_requests == [f"{target.host}:{target.port}"] * 2
    assert endpoints.direct_connections == 0


async def test_loopback_is_real_and_credential_file_is_private(
    endpoints: LocalEndpoints, voice_credentials: LiveVoiceUpstream,
) -> None:
    config = voice_credentials.home / "config/.env"
    with open_private_file(config):
        assert dotenv_values(config, interpolate=False) == {
            "OPENAI_API_KEY": "synthetic-voice-key", "HTTPS_PROXY": endpoints.proxy,
            "NO_PROXY": "localhost,127.0.0.1,::1", "no_proxy": "localhost,127.0.0.1,::1",
        }
    await voice_credentials.verify_loopback(endpoints.loopback)
    assert endpoints.proxy_requests == []


def test_credentials_are_removed_on_failure(
    endpoints: LocalEndpoints, isolated_paths: tuple[Path, Path, Path],
) -> None:
    source, home, _ = isolated_paths
    source.write_text(f"OPENAI_API_KEY=synthetic-voice-key\nHTTPS_PROXY={endpoints.proxy}\n", encoding="utf-8")
    with (pytest.raises(RuntimeError, match="场景提前结束"),
          isolated_voice_credentials(source, home, upstream=endpoints.upstream)):
        assert (home / "config/.env").is_file()
        raise RuntimeError("场景提前结束")
    assert not (home / "config/.env").exists()
    assert source.is_file()


def test_egress_checks_new_proxy_connections_and_rejects_external_direct_connections(
    voice_credentials: LiveVoiceUpstream, endpoints: LocalEndpoints,
) -> None:
    trace = voice_credentials.artifacts_dir / "voice-connect-gateway.999"
    target = httpx.URL(endpoints.proxy)
    proxied = f'1.00 connect(10, {{sa_family=AF_INET, sin_port=htons({target.port}), sin_addr=inet_addr("{target.host}")}}, 16) = 0\n'
    trace.write_text(proxied, encoding="utf-8")
    checkpoint = voice_credentials.egress_checkpoint()
    with trace.open("a", encoding="utf-8") as stream:
        stream.write(proxied)
    voice_credentials.verify_egress(checkpoint, "transcription")
    with pytest.raises(AssertionError, match="缺少语音 HTTPS 或 WSS"):
        voice_credentials.verify_egress(checkpoint, "call")
    with trace.open("a", encoding="utf-8") as stream:
        stream.write(proxied)
    voice_credentials.verify_egress(checkpoint, "call")
    trace = voice_credentials.artifacts_dir / "voice-connect-gateway.1000"
    trace.write_text('1.01 connect(11, {sa_family=AF_INET6, sin6_port=htons(443), inet_pton(AF_INET6, "2001:db8::1", &sin6_addr)}, 28) = 0\n', encoding="utf-8")
    with pytest.raises(AssertionError, match="未经过所选代理"):
        voice_credentials.verify_egress(checkpoint, "call")
    receipt = json.loads((voice_credentials.artifacts_dir / "voice-call-egress.json").read_text(encoding="utf-8"))
    assert receipt["proxy_connections"] == 2
    assert receipt["other_external_connections"] == 1


@pytest.mark.parametrize("mode", ["replay", "record", "live"])
async def test_voice_rejects_wrong_step_or_target_before_connect(
    mode: str, endpoints: LocalEndpoints, tmp_path: Path,
) -> None:
    exchange = VoiceExchange(mode=mode, operation="transcription", artifacts=str(tmp_path), phrase="test",
                             answer="", audio_sha256=None, asset={"request": "unused"} if mode == "replay" else None)
    async with exchange.http_client()(trust_env=False, proxy=endpoints.proxy, timeout=2) as client:
        for target in (endpoints.upstream, "https://api.openai.com/v1/live/sessions"):
            with pytest.raises(ValueError, match="语音请求"):
                await client.post(target)
        with pytest.raises(ValueError, match="语音请求"):
            await exchange.connect("wss://api.openai.com/v1/live/sessions/wrong/attach", proxy=endpoints.proxy)
        assert endpoints.proxy_requests == [] and not endpoints.direct_connections
        assert exchange.receipt["denied"] == 3 and exchange.receipt["sent"] == 0
        if mode != "replay":
            with pytest.raises(httpx.ProxyError, match="403"):
                await client.post("https://api.openai.com/v1/audio/transcriptions",
                                  files={"file": ("dictation.wav", b"synthetic")}, data={"model": "gpt-transcribe"})
            assert endpoints.proxy_requests == ["api.openai.com:443"] and not endpoints.direct_connections
            assert exchange.receipt["sent"] == 1 and not exchange.receipt["accepted"]


async def test_actual_transcription_sdk_records_then_replays_without_new_exit(tmp_path, monkeypatch):
    from app.runtime import voice_transcription
    from app.runtime.network_proxy import ProxyRoutes

    audio = b"synthetic voice input"
    model = {"endpoint": "https://api.openai.com/v1", "model": "gpt-transcribe", "api_key": "test",
             "proxy_routes": ProxyRoutes(())}
    requests = []

    async def respond(_transport, request):
        requests.append(str(request.url))
        return httpx.Response(200, json={"text": "Read the file."})

    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    for mode in ("record", "replay"):
        asset = json.loads((tmp_path / "voice-asset.json").read_bytes()) if mode == "replay" else None
        exchange = VoiceExchange(mode=mode, operation="transcription", artifacts=str(tmp_path),
                                 phrase="Read the file.", answer="", audio_sha256=sha256(audio).hexdigest(), asset=asset)
        with monkeypatch.context() as patch:
            from types import SimpleNamespace
            patch.setattr(voice_transcription, "httpx", SimpleNamespace(**(vars(httpx) | {"AsyncClient": exchange.http_client()})))
            with BytesIO(audio) as recording:
                recording.name = "dictation.wav"
                assert await voice_transcription.transcribe_recording(model, recording) == "Read the file."
        assert requests == [model["endpoint"] + "/audio/transcriptions"]
        assert exchange.receipt["accepted"] and exchange.receipt["sent"] == int(mode == "record")
