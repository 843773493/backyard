"""仅替换已采用的前缀与网络出口，实际请求继续经 LiteLLM 和原客户端。"""

from __future__ import annotations

import asyncio
import json
from contextvars import copy_context
from dataclasses import dataclass, field
from types import SimpleNamespace

import httpx
import pytest

from app.agents.providers import provider_http_client as sdk
from app.domain.itemized.hashing import freeze_item_value
from app.services.infrastructure.provider_usage.capture import UsageTarget, capture
from app.services.infrastructure.provider_usage.models import UsageDimensions

_BASE = "https://provider.invalid/v1"
_HEAD = {"role": "user", "content": '中文 \\ "]},[{ 末尾\n'}
_TAIL = {"role": "user", "content": "新增"}


@dataclass
class _Attempt:
    blocks: tuple[bytes, ...] = ()
    offset: int = 0
    published: list[bytes] = field(default_factory=list)
    closed: bool = False

    def borrow_blocks(self):
        assert not self.closed
        return self.blocks

    def publish(self, block: bytes) -> bool:
        self.published.append(block)
        return True

    def close(self) -> None:
        self.closed = True
        self.blocks = ()


@pytest.fixture
def attempt(monkeypatch):
    current = _Attempt()
    monkeypatch.setattr(sdk, "begin_provider_encoding", lambda *_: current)
    return current


@pytest.fixture
def usage():
    rows = []
    target = UsageTarget(
        SimpleNamespace(submit=rows.append),
        UsageDimensions(model="gpt-4.1", provider_id="test", provider_source="test", purpose="model_test"),
        "test", "openai",
    )
    return target, rows


@pytest.fixture
def sent(monkeypatch):
    requests = []

    def receive(request):
        requests.append(request)
        return httpx.Response(400, json={"error": {"message": "受控请求终点", "type": "invalid_request_error"}})

    monkeypatch.setattr(sdk, "model_stream_async_transport", lambda _: httpx.MockTransport(receive))
    return requests


@pytest.fixture
async def payload(request, sent, direct_proxy_routes):
    chat = request.param == "chat"
    provider = "chatgpt" if request.param == "chatgpt" else "openai"
    client = (
        sdk.build_provider_openai_client(
            is_async=True, base_url=_BASE, api_key="test", routes=direct_proxy_routes,
        )
        if chat else sdk.build_provider_http_handler(is_async=True, routes=direct_proxy_routes, no_auth=False)
    )
    try:
        yield {
            "client": client, "custom_llm_provider": provider, "stream": True,
            "api_base": _BASE, "api_key": "test", "model": "gpt-5.4" if provider == "chatgpt" else "gpt-4.1",
            "num_retries": 0, "max_retries": 0, "parallel_tool_calls": True,
            **({"extra_body": {"instructions": ""}, "litellm_session_id": "session"} if provider == "chatgpt" else {}),
            **({"messages": freeze_item_value([_HEAD, _TAIL]), "stream_options": {"include_usage": True}}
               if chat else {"input": freeze_item_value([_HEAD, _TAIL]), "store": False}),
        }
    finally:
        if chat:
            await client.close()
        else:
            await client.client.aclose()


@pytest.mark.parametrize("payload", ["chat", "responses", "chatgpt"], indirect=True)
async def test_real_sdk_keeps_full_body_for_cold_increment_and_empty(payload, attempt, sent):
    chat = "messages" in payload
    key = "messages" if chat else "input"
    send = sdk.litellm.acompletion if chat else sdk.litellm.aresponses
    blocks = ()
    previous = 0
    head = _HEAD if payload["custom_llm_provider"] != "chatgpt" else {
        "type": "message", "role": "developer", "content": [{"type": "input_text", "text": "冻结说明"}],
    }
    for end in (1, 2, 2):
        payload[key] = freeze_item_value([head, _TAIL][:end])
        payload["parallel_tool_calls"] = not payload["parallel_tool_calls"]
        with pytest.raises(sdk.litellm.BadRequestError):
            await send(**{**payload, key: sdk.sdk_history(payload[key])})
        attempt.offset = previous
        attempt.blocks = blocks
        attempt.closed = False
        with sdk.sdk_delivery(payload, key) as kwargs:
            assert kwargs[key] == payload[key][previous:]
            with pytest.raises(sdk.litellm.BadRequestError):
                await send(**kwargs)
        assert attempt.closed
        block, = attempt.published
        attempt.published.clear()
        if end != previous:
            assert json.loads(b"[" + block + b"]") == payload[key][previous:]
            blocks += (block,)
        else:
            assert block == b""
        assert sent[-1].content == sent[-2].content
        assert json.loads(sent[-1].content)["stream"] is True
        assert len(sent[-1].content) == int(sent[-1].headers["content-length"])
        previous = end
    assert len(sent) == 6


@pytest.mark.parametrize("payload", ["responses"], indirect=True)
async def test_dense_prefix_catches_up_after_encoding_failure(payload, attempt, sent, monkeypatch):
    def group(n):
        key = f"call-{n}"
        return [
            {"type": "function_call", "name": "read", "arguments": "{}", "call_id": key},
            {"type": "function_call_output", "call_id": key, "output": f"结果 {n}"},
        ]

    async def send(items, delta):
        payload["input"] = freeze_item_value(items)
        with sdk.sdk_delivery(payload, "input") as kwargs:
            assert kwargs["input"] == delta
            await sdk.litellm.aresponses(**kwargs)

    history = [_HEAD, *(item for n in range(768) for item in group(n))]
    with pytest.raises(sdk.litellm.BadRequestError):
        await send(history, history)
    block, = attempt.published
    attempt.published.clear()
    attempt.offset = len(history)
    attempt.closed = False
    attempt.blocks = (block,)
    with monkeypatch.context() as patch:
        def reject(_):
            raise ValueError("受控增量错误")

        patch.setattr(sdk, "to_json", reject)
        with pytest.raises(ValueError, match="受控增量错误"):
            await send(history + group(768), group(768))
    assert attempt.closed and not attempt.published and len(sent) == 1
    attempt.closed = False
    attempt.blocks = (block,)
    delta = group(768) + group(769)
    with pytest.raises(sdk.litellm.BadRequestError):
        await send(history + delta, delta)
    with pytest.raises(sdk.litellm.BadRequestError):
        await sdk.litellm.aresponses(**{**payload, "input": history + delta})
    assert len(sent) == 3 and sent[1].content == sent[2].content
    assert json.loads(sent[1].content)["input"] == history + delta


@pytest.mark.parametrize("payload", ["chat", "responses"], indirect=True)
async def test_unsupported_dispatch_is_full_before_sdk(payload, attempt, monkeypatch):
    chat = "messages" in payload
    key = "messages" if chat else "input"
    attempt.offset = 1
    attempt.blocks = (sdk.to_json(_HEAD),)
    bridge = "openai/responses/gpt-4.1" if chat else "openai/chat_completions/gpt-4.1"
    for options in (
        {"model": bridge}, {"extra_body": {"extension": True}}, {"extra_headers": {"X-Signature": "test"}},
        {"stream": False}, {"tools": [{"type": "mcp"}]},
    ):
        with sdk.sdk_delivery({**payload, **options}, key) as kwargs:
            assert kwargs[key] == [_HEAD, _TAIL]
            assert kwargs[key][0] is not payload[key][0]
    with monkeypatch.context() as patch:
        patch.setattr(sdk, "_LITELLM_VERSION", "unverified")
        with sdk.sdk_delivery(payload, key) as kwargs:
            assert kwargs[key] == [_HEAD, _TAIL]
    with monkeypatch.context() as patch:
        patch.setattr(sdk, "is_exact_provider_replay", lambda: True)
        with sdk.sdk_delivery(payload, key) as kwargs:
            assert kwargs[key] == [_HEAD, _TAIL]
    assert not attempt.closed


@pytest.mark.parametrize("payload", ["responses"], indirect=True)
async def test_delta_above_limit_uses_complete_history(payload, attempt, monkeypatch, sent):
    attempt.offset = 1
    attempt.blocks = (sdk.to_json(_HEAD),)
    # 收紧容器检查上限，复现新增内容比本次允许检查的范围更大。
    monkeypatch.setattr(sdk, "_MAX_PREFIX_SYNTAX_BYTES", 64)
    with pytest.raises(sdk.litellm.BadRequestError), sdk.sdk_delivery(payload, "input") as kwargs:
        await sdk.litellm.aresponses(**kwargs)
    assert attempt.closed and not attempt.published
    request, = sent
    assert json.loads(request.content)["input"] == [_HEAD, _TAIL]


def test_prefix_syntax_budget_charges_numbers_and_escaped_text_separately(monkeypatch):
    monkeypatch.setattr(sdk, "_MAX_PREFIX_SYNTAX_BYTES", 64)
    def eligible(*values):
        return sdk._plain_json({"input": list(values)}, "input", large_only=False)

    assert eligible(-(2**63))
    assert not eligible(-(2**63), "")
    assert eligible("\x00", '"')
    assert not eligible("", "", "")
    assert not eligible("\x00" * (((32 << 20) - 64) // 6))


@pytest.mark.parametrize("payload", ["chatgpt"], indirect=True)
async def test_preamble_belongs_to_the_encoding_identity(payload):
    assert sdk._verified_adapter(payload, "input") is None

    def identity(instructions):
        payload["input"] = freeze_item_value([{
            "role": "developer", "type": "message", "content": [{"type": "input_text", "text": instructions}],
        }, _TAIL])
        return sdk._verified_adapter(payload, "input")

    assert identity("第一版") != identity("第二版")


@pytest.mark.parametrize("payload", ["chat", "responses"], indirect=True)
@pytest.mark.parametrize("failure", ["extension", "prefix", "encoding", "disconnect"])
async def test_failed_finalization_or_unknown_result_never_resends(
    payload, attempt, sent, usage, failure, monkeypatch,
):
    chat = "messages" in payload
    key = "messages" if chat else "input"
    send = sdk.litellm.acompletion if chat else sdk.litellm.aresponses
    attempt.offset = 1
    attempt.blocks = (sdk.to_json(_HEAD),)
    if failure == "prefix":
        attempt.blocks = ()
    elif failure == "encoding":
        def fail(_):
            raise ValueError("受控编码失败")

        monkeypatch.setattr(sdk, "to_json", fail)
    elif failure == "extension":
        if chat:
            original = sdk._chat_content

            def inject_extra(client, path, kwargs):
                kwargs["options"] = {**kwargs["options"], "extra_json": {"test": 1}}
                original(client, path, kwargs)

            monkeypatch.setattr(sdk, "_chat_content", inject_extra)
        else:
            original = sdk._responses_content

            def inject_signature(client, method, url, kwargs):
                kwargs["headers"] = {"X-Signature": "test"}
                original(client, method, url, kwargs)

            monkeypatch.setattr(sdk, "_responses_content", inject_signature)
    else:
        async def disconnect(self, request):
            sent.append(request)
            raise httpx.RemoteProtocolError("接收后断连", request=request)

        monkeypatch.setattr(httpx.MockTransport, "handle_async_request", disconnect)
    target, rows = usage
    expected = sdk.litellm.InternalServerError if failure == "disconnect" else ValueError
    with pytest.raises(expected) as caught, capture(target) as meter, meter.sending(), sdk.sdk_delivery(payload, key) as kwargs:
        assert kwargs[key] == [_TAIL]
        await send(**kwargs)
    assert attempt.closed and not attempt.blocks
    if failure == "disconnect":
        assert len(sent) == len(rows) == len(attempt.published) == 1
        assert json.loads(sent[0].content)[key] == [_HEAD, _TAIL]
        assert rows[0].status == "failed"
    else:
        assert ("受控编码失败" if failure == "encoding" else "不完整的历史") in str(caught.value)
        assert sent == rows == attempt.published == []


@pytest.mark.parametrize("payload", ["chat"], indirect=True)
async def test_callback_uses_complete_history_once(payload, attempt, sent, usage):
    callbacks = []

    def observe(details):
        if details.get("log_event_type") == "pre_api_call":
            callbacks.append(details["messages"])

    target, rows = usage
    payload["logger_fn"] = observe
    with pytest.raises(sdk.litellm.BadRequestError), capture(target) as meter, meter.sending(), sdk.sdk_delivery(
        payload, "messages",
    ) as kwargs:
        await sdk.litellm.acompletion(**kwargs)
    assert len(rows) == len(sent) == 1
    assert callbacks == [[_HEAD, _TAIL]]
    assert not attempt.closed


@pytest.mark.parametrize("payload", ["responses"], indirect=True)
async def test_shared_client_cancellation_and_late_encoder(payload, sent, usage, monkeypatch):
    borrowed = []
    held = asyncio.Event()
    old = []

    def borrow(adapter, items):
        attempt = _Attempt((sdk.to_json(items[0]),), 1)
        borrowed.append(attempt)
        return attempt

    async def receive(self, request):
        sent.append(request)
        if len(sent) == 1:
            old.append(copy_context())
            held.set()
            await asyncio.Future()
        return httpx.Response(200, json={"ok": True})

    target, rows = usage
    monkeypatch.setattr(sdk, "begin_provider_encoding", borrow)
    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", receive)
    client = payload["client"].client

    async def send(name):
        items = [{"role": "user", "content": name}, _TAIL]
        request = {**payload, "input": freeze_item_value(items)}
        with capture(target) as meter, meter.sending(), sdk.sdk_delivery(request, "input") as kwargs:
            assert kwargs["input"] == [_TAIL]
            await client.post(_BASE + "/responses", json={"input": kwargs["input"]})

    task = asyncio.create_task(send("甲"))
    await asyncio.wait_for(held.wait(), timeout=3)
    await send("乙")
    assert not borrowed[0].closed and borrowed[1].closed
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await send("甲")
    with pytest.raises(RuntimeError, match="尝试已结束"):
        old[0].run(client.build_request, "POST", _BASE + "/responses", json={"input": [_TAIL]})
    assert [json.loads(request.content)["input"][0]["content"] for request in sent] == ["甲", "乙", "甲"]
    assert [row.status for row in rows] == ["succeeded", "cancelled", "succeeded"]
    assert all(attempt.closed and not attempt.blocks for attempt in borrowed)
