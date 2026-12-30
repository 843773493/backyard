"""模型客户端的最终 JSON、撤销与请求归属。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import patch

import httpx
import openai
import pytest
from pydantic import BaseModel

from app.agents.providers import provider_http_client as provider
from app.domain.itemized.hashing import freeze_item_value
from app.runtime.network_proxy import ProxyRoutes

_URL = "https://provider.invalid/v1"
_TEXT = '中文🚀\n{"name":"C:\\文件"}\t' * 16000


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch):
    sent: list[httpx.Request] = []
    encoded: list[bytes] = []
    original = provider.to_json

    def encode(body):
        encoded.append(original(body))
        return encoded[-1]

    def receive(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(provider, "to_json", encode)
    monkeypatch.setattr(provider, "model_stream_async_transport", lambda _: httpx.MockTransport(receive))
    monkeypatch.setattr(provider, "model_stream_sync_transport", lambda _: httpx.MockTransport(receive))
    return sent, encoded


@pytest.fixture
def chat(wire, direct_proxy_routes):
    with provider.build_provider_openai_client(
        is_async=False, base_url=_URL, api_key="local", routes=direct_proxy_routes,
    ) as client:
        yield client


@pytest.fixture
def responses(wire, direct_proxy_routes):
    owner = provider.build_provider_http_handler(is_async=False, routes=direct_proxy_routes, no_auth=False)
    with owner.client:
        yield owner.client


def _body(field: str) -> dict:
    return {
        "model": "test",
        field: [{"role": "user", "content": _TEXT}],
        "tools": [{"type": "function", "name": "read", "parameters": {"type": "object"}}],
        "stream": True,
    }


def test_chat_preserves_wire_bytes_and_extras(wire, chat):
    sent, encoded = wire
    body = _body("messages")
    chat.post("/chat/completions", cast_to=dict[str, bool], body=body)

    def receive(request):
        assert request.headers == sent[0].headers
        assert request.content == sent[0].content
        return httpx.Response(200, json={"ok": True})

    with openai.OpenAI(base_url=_URL, api_key="local", http_client=httpx.Client(transport=httpx.MockTransport(receive))) as original:
        original.post("/chat/completions", cast_to=dict[str, bool], body=body)
    assert encoded == [sent[0].content]
    chat.post("/chat/completions", cast_to=dict[str, bool], body=body, options={"extra_json": {"stream": False, "x": 1e-7}})
    assert sent[1].content == httpx.Request("POST", _URL, json={**body, "stream": False, "x": 1e-7}).content
    assert len(encoded) == 1


def test_responses_headers_and_preencoded_content(wire, responses):
    sent, encoded = wire
    url = _URL + "/responses"
    body = _body("input")
    body["input"][0]["content"] = freeze_item_value([{"type": "input_image", "image_url": _TEXT}])
    responses.post(url, json=body)
    assert encoded == [sent[0].content] == [httpx.Request("POST", url, json=body).content]
    assert sent[0].headers["content-type"] == "application/json"
    assert int(sent[0].headers["content-length"]) == len(encoded[0])
    raw = b'{ "frozen": 1e-07 }'
    responses.post(url, content=raw)
    assert sent[-1].content == raw
    responses.post(url, json=body, files={"name": b"data"})
    assert sent[-1].headers["content-type"].startswith("multipart/form-data")
    assert len(encoded) == 1


class _Extension(BaseModel):
    name: str
    unset: int = 0


def test_special_values_use_original_sdk_rules(wire, chat, responses):
    sent, encoded = wire
    chat.post("/chat/completions", cast_to=dict[str, bool], body={
        **_body("messages"), "x": [_Extension(name="abc"), datetime(2000, 1, 1, tzinfo=UTC), 1e-7],
    })
    assert b'"x":[{"name":"abc"},"2000-01-01T00:00:00+00:00",1e-07]' in sent[0].content
    with pytest.raises(TypeError):
        responses.post(_URL + "/responses", json={**_body("input"), "x": b"bytes"})
    assert len(sent) == 1 and not encoded


@pytest.mark.parametrize("number", [float("nan"), float("inf"), -float("inf")])
def test_nonfinite_schema_never_reaches_transport(number, wire, chat, responses):
    for field in ("input", "messages"):
        body = _body(field)
        body["tools"][0]["parameters"]["nested"] = [{"maximum": number}]
        with pytest.raises(ValueError):
            if field == "input":
                responses.post(_URL + "/responses", json=body)
            else:
                chat.post("/chat/completions", cast_to=dict[str, bool], body=body)
    assert wire == ([], [])


def test_signed_and_exact_replay_skip_acceleration(monkeypatch, wire, chat, responses):
    signed = {"X-Signature": "test"}
    responses.post(_URL + "/responses", json=_body("input"), headers=signed)
    chat.post("/chat/completions", cast_to=dict[str, bool], body=_body("messages"), options={"headers": signed})
    monkeypatch.setattr(provider, "is_exact_provider_replay", lambda: True)
    responses.post(_URL + "/responses", json=_body("input"))
    chat.post("/chat/completions", cast_to=dict[str, bool], body=_body("messages"))
    sent, encoded = wire
    assert len(sent) == 4 and not encoded


@pytest.mark.parametrize(("dependency", "attribute"), [
    (provider, "_LITELLM_VERSION"), (openai, "__version__"),
    (httpx, "__version__"), (provider.pydantic_core, "__version__"),
])
def test_unverified_sdk_keeps_original_large_json_encoder(monkeypatch, wire, chat, responses, dependency, attribute):
    monkeypatch.setattr(dependency, attribute, "0.0.0")
    chat.post("/chat/completions", cast_to=dict[str, bool], body=_body("messages"))
    responses.post(_URL + "/responses", json=_body("input"))
    sent, encoded = wire
    assert [request.content for request in sent] == [
        httpx.Request("POST", _URL, json=_body(field)).content for field in ("messages", "input")
    ]
    assert not encoded


def test_skip_small_or_unbounded_inputs(wire, responses):
    body = _body("input")
    body["input"].extend([{"role": "user", "content": "x"}] * 1000)
    url = _URL + "/responses"
    responses.post(url, json={"input": [{"role": "user", "content": "short"}]})
    responses.post(url, json=body)
    sent, encoded = wire
    assert len(sent) == 2 and not encoded


def test_encoding_error_has_no_second_attempt(monkeypatch, wire, responses):
    def fail(_):
        raise ValueError("controlled encoder failure")

    monkeypatch.setattr(provider, "to_json", fail)
    with pytest.raises(ValueError, match="controlled encoder failure"):
        responses.post(_URL + "/responses", json=_body("input"))
    assert wire == ([], [])


async def test_async_cancellation_does_not_send_again(monkeypatch, wire, direct_proxy_routes):
    sent, encoded = wire
    entered = asyncio.Event()

    async def hold(request):
        sent.append(request)
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(provider, "model_stream_async_transport", lambda _: httpx.MockTransport(hold))
    owner = provider.build_provider_http_handler(is_async=True, routes=direct_proxy_routes, no_auth=True)
    try:
        task = asyncio.create_task(owner.post(_URL + "/responses", json=_body("input")))
        await asyncio.wait_for(entered.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(sent) == 1 and encoded == [sent[0].content]
    finally:
        await owner.client.aclose()


async def test_retry_reuses_original_route_and_encodes_once_per_send(monkeypatch, wire, direct_proxy_routes):
    sent, encoded = wire

    def receive(request):
        sent.append(request)
        if len(sent) == 1:
            raise httpx.ConnectError("connect failed", request=request)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(provider, "model_stream_async_transport", lambda _: httpx.MockTransport(receive))
    owner = provider.build_provider_http_handler(is_async=True, routes=direct_proxy_routes, no_auth=True)
    try:
        body = _body("input")
        result = await owner.post(_URL + "/responses", json=body, timeout=12, headers={"Authorization": "Bearer test"})
        assert result.json() == {"ok": True}
        assert len(sent) == 2 and encoded == [request.content for request in sent]
        assert sent[0].content == sent[1].content
        assert all(request.extensions["timeout"]["read"] == 12 for request in sent)
        assert all("authorization" not in request.headers for request in sent)
    finally:
        await owner.client.aclose()


async def test_model_transports_keep_idle_connections_for_one_minute():
    proxy = httpx.Proxy("http://proxy.invalid")
    routes = ProxyRoutes((("https://", proxy),))
    expected = httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=60.0)
    with (
        patch.object(httpx, "HTTPTransport", wraps=httpx.HTTPTransport) as sync_transport,
        patch.object(httpx, "AsyncHTTPTransport", wraps=httpx.AsyncHTTPTransport) as async_transport,
    ):
        provider._sync_client(routes=routes, auth=None).close()
        await provider._async_client_factory(routes=routes, auth=None)().aclose()
    for transport in (sync_transport, async_transport):
        assert {call.kwargs["proxy"]: call.kwargs["limits"] for call in transport.call_args_list} == {
            None: expected, proxy: expected,
        }


def test_provider_tls_respects_certificate_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    assert provider._provider_tls_context() is provider.auxiliary_service_tls_context(http2=True)
    assert provider._provider_tls_context() is not provider.auxiliary_service_tls_context()
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
    assert provider._provider_tls_context() is not provider.auxiliary_service_tls_context(http2=True)
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing.pem"))
    with pytest.raises(FileNotFoundError):
        provider._provider_tls_context()
