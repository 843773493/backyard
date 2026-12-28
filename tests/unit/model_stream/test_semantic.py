"""在原 HTTPX 入口录制可控 SSE。不访问外部 Provider。"""

from __future__ import annotations

import asyncio
import copy
import json
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from app.agents.sealed_assembly_dispatch import composer_prediction_dispatch_scope
from app.runtime.model_stream import (
    ModelStreamTransportController,
    model_stream_async_transport,
    model_stream_sync_transport,
)
from app.testing.model_stream import (
    ModelCallIdentity,
    ModelStreamError,
    ModelStreamHTTPTransport,
    ModelStreamMatchError,
    StreamScenario,
    build_cassette,
    chat_completion_frames,
    data_frame,
    done_frame,
    get_protocol_codec,
    load_cassette_from_object,
    load_model_stream_config,
    load_scenario,
    replay_model_call,
    responses_frames,
)
from app.testing.model_stream.references import (
    ToolReference,
    bind_tool_arguments,
    reference_digests,
    verified_model_inputs,
)

_ROOT = Path.cwd() / "tests/fixtures/model_stream"
_CONFIG = Path.cwd() / "configs/tests/model_stream/model_stream_chat_basic.jsonc"


def _identity(number: int, call: int = 0) -> ModelCallIdentity:
    return ModelCallIdentity(
        f"ses_0000000040007000800000000000{number:04x}",
        f"thr_0000000040007000800000000000{number:04x}",
        f"00000000-4000-7000-8000-{number:08x}{call:04x}",
    )


def _request(text: str = "私有输入") -> dict:
    return {
        "model": "fixture-chat", "stream": True,
        "messages": [{"role": "system", "content": "系统指令"}, {"role": "user", "content": [
            {"type": "text", "text": text}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}},
        ]}, {"role": "assistant", "tool_calls": [{"id": "call_one", "function": {"name": "read", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "call_one", "content": "实际结果"}],
        "tools": [{"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}}],
    }


@pytest.fixture
def scenario():
    return load_scenario(_ROOT, "basic-text")


def _transport(scenario, directory, mode="record", **kwargs):
    return ModelStreamHTTPTransport(scenario=scenario, mode=mode, replay_policy="semantic",
                                    artifact_root=directory, **kwargs)


def _wire(scenario):
    item = scenario.cassette.interactions[0]
    return b"".join(get_protocol_codec(item.protocol).encode(frame) for frame in item.response.frames)


def _recorded(scenario, directory):
    receipt = json.loads((directory / "receipt.json").read_text())
    assert receipt["accepted"] and receipt["sent"] == len(receipt["attempts"])
    assets = [json.loads((directory / row["asset"]).read_text()) for row in receipt["attempts"]]
    raw = {**assets[0], "interactions": [item for asset in assets for item in asset["interactions"]]}
    return replace(scenario, cassette=load_cassette_from_object(raw))


def test_sensitive_request_changes_are_checked_before_returning_any_frames(scenario, tmp_path):
    url = scenario.cassette.interactions[0].request.url
    live = httpx.MockTransport(lambda _: httpx.Response(200, content=_wire(scenario)))
    recorder = _transport(scenario, tmp_path, sync_live_transport=live)
    with httpx.Client(transport=recorder) as client, replay_model_call(_identity(1)):
        assert client.post(url, json=_request(), headers={"authorization": "Bearer auth-secret"}).content == _wire(scenario)
    assert recorder.hit_counts == {}
    for path in tmp_path.glob("*.json"):
        assert all(value not in path.read_text() for value in ("私有输入", "auth-secret", "实际结果", "data:image"))
    replay = _transport(_recorded(scenario, tmp_path), tmp_path / "replay", "replay")
    with httpx.Client(transport=replay) as client, replay_model_call(_identity(3)):
        for path, value in (
            (("messages", 1, "content", 0, "text"), "另一条秘密输入"),
            (("messages", 0, "content"), "不同的系统指令"),
            (("messages", 1, "content", 1, "image_url", "url"), "data:image/png;base64,Yg=="),
            (("messages", 3, "tool_call_id"), "wrong_call"),
            (("messages", 3, "content"), "失败"),
            (("tools", 0, "function", "parameters", "type"), "string"),
            (("temperature",), 0),
        ):
            changed = _request()
            target = changed
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            with pytest.raises(ModelStreamMatchError, match=path[0] if len(path) > 1 else "parameters") as error:
                client.post(url, json=changed)
            assert not isinstance(value, str) or value not in str(error.value)
            assert replay.hit_counts == {}
        assert client.post(url, json=_request()).content == _wire(scenario)
        with pytest.raises(ModelStreamMatchError, match="重复"):
            client.post(url, json=_request())
    receipt = json.loads((tmp_path / "replay/receipt.json").read_text())
    assert receipt["sent"] == 0 and not receipt["accepted"]
    assert receipt["attempts"][-2]["historical_usage"]["total_tokens"] == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [True, False])
@pytest.mark.parametrize("mode", ["off", "record"])
async def test_selected_routes_refuse_wrong_model_purpose_and_expired_clients(tmp_path, scenario, mode, asynchronous):
    config = load_model_stream_config(_CONFIG)
    config = replace(config, transport=replace(config.transport, mode=mode, replay_policy="semantic", artifact_root=tmp_path))
    controller = ModelStreamTransportController.configure(config)
    received = []

    def respond(request):
        received.append(request)
        if len(received) == 1:
            raise httpx.ReadError("controlled disconnect")
        return httpx.Response(200, content=_wire(scenario))

    factory = model_stream_async_transport if asynchronous else model_stream_sync_transport
    route = factory(lambda: httpx.MockTransport(respond))
    url = scenario.cassette.interactions[0].request.url

    async def send(target=url, **overrides):
        request = httpx.Request("POST", target, json={**_request(), **overrides})
        if asynchronous:
            response = await route.handle_async_request(request)
            return await response.aread()
        return route.handle_request(request).read()

    try:
        with pytest.raises(ModelStreamMatchError):
            await send()
        identity = _identity(1)
        with (
            composer_prediction_dispatch_scope(tuple(identity.to_dict().values()), "", "", "", lambda: None),
            pytest.raises(ModelStreamMatchError, match="composer_prediction"),
        ):
            await send()
        with replay_model_call(identity):
            for overrides in ({"model": "fallback"}, {"stream": False}, {"target": "https://unknown.invalid"}):
                with pytest.raises(ModelStreamMatchError):
                    await send(**overrides)
            assert not received
            with pytest.raises(httpx.ReadError):
                await send()
            assert await send() == _wire(scenario)
        assert len(received) == 2
        await controller.aclose()
        with replay_model_call(identity), pytest.raises(ModelStreamError, match="关闭"):
            await send()
        assert len(received) == 2
        receipt = json.loads((tmp_path / "receipt.json").read_text())
        assert not receipt["accepted"] and receipt["sent"] == 2 and receipt["denied"] == 5
        assert [row["attempt"] for row in receipt["attempts"]] == [1, 2]
        assert [row["status"] for row in receipt["attempts"]] == ["upstream_failure", "complete"]
        if mode == "off":
            assert list(tmp_path.glob("*.json")) == [tmp_path / "receipt.json"]
    finally:
        await controller.aclose()
        if asynchronous:
            await route.aclose()
        else:
            route.close()


@pytest.mark.asyncio
async def test_reverse_completion_and_replay_use_both_identity_and_request(scenario, tmp_path):
    url = scenario.cassette.interactions[0].request.url
    second = asyncio.Event()

    async def respond(request):
        text = json.loads(request.content)["messages"][1]["content"][0]["text"]
        if text == "A":
            await second.wait()
        else:
            second.set()
        return httpx.Response(200, content=_wire(scenario).replace("基础".encode(), text.encode()))

    async def invoke(client, owner, text):
        with replay_model_call(_identity(owner)):
            return (await client.post(url, json=_request(text))).content

    recorder = _transport(scenario, tmp_path, live_transport=httpx.MockTransport(respond))
    async with httpx.AsyncClient(transport=recorder) as client:
        a, b = await asyncio.gather(invoke(client, 1, "A"), invoke(client, 2, "B"))
    assert a != b
    replay = _transport(_recorded(scenario, tmp_path), tmp_path / "replay", "replay")
    async with httpx.AsyncClient(transport=replay) as client:
        assert await asyncio.gather(invoke(client, 3, "B"), invoke(client, 4, "A")) == [b, a]
    assert json.loads((tmp_path / "replay/receipt.json").read_text())["accepted"]


@pytest.mark.parametrize("fault", ["private", "split", "disk", "incomplete", "decode"])
def test_capture_failure_does_not_request_retry_or_write_private_content(scenario, tmp_path, monkeypatch, fault):
    import app.testing.model_stream.transport as implementation

    url = scenario.cassette.interactions[0].request.url
    wire = _wire(scenario)
    if fault == "private":
        wire = wire.replace(b'"content":', b'"reasoning_content":"hidden-secret","content":')
    elif fault == "split":
        wire = wire.replace("基础".encode(), b"hidden-").replace("回放".encode(), b"secret")
    elif fault == "incomplete":
        wire = wire[:-4]
    elif fault == "decode":
        wire = b"data: \xff\n\n"
    writes = []
    original = implementation._write_json_atomically

    def write(path, data):
        writes.append(path.name)
        assert "hidden-secret" not in json.dumps(data)
        if path.name != "receipt.json" and fault == "disk":
            raise OSError("no disk")
        original(path, data)

    monkeypatch.setattr(implementation, "_write_json_atomically", write)
    received = []

    def respond(request):
        received.append(request)
        return httpx.Response(200, content=wire)

    recorder = _transport(scenario, tmp_path, sync_live_transport=httpx.MockTransport(respond))
    with httpx.Client(transport=recorder) as client, replay_model_call(_identity(1)):
        assert client.post(url, json=_request(), headers={"authorization": "Bearer hidden-secret"}).content == wire
    assert len(received) == 1 and len(writes) == (2 if fault == "disk" else 1)
    receipt = json.loads((tmp_path / "receipt.json").read_text())
    assert not receipt["accepted"] and receipt["sent"] == 1
    assert receipt["attempts"][0]["status"] == "recording_failed"


def _tool_scenario(protocol, old):
    raw = json.dumps({"handle": old, "label": "unchanged"})
    if protocol == "openai_responses_sse":
        frames = list(responses_frames(response_id="response", model="fixture-chat", output=[{
            "id": "item", "type": "function_call", "name": "click", "call_id": "next", "arguments": raw,
        }]))
        entry = frames[2]
        frames[2:3] = [replace(entry, payload={**entry.payload, "delta": chunk}) for chunk in (raw[:14], raw[14:])]
    elif protocol == "openai_chat_sse":
        frames = chat_completion_frames(response_id="response", model="fixture-chat", deltas=[
            {"tool_calls": [{"index": 0, "function": {"name": "click", "arguments": raw[:14]}}]},
            {"tool_calls": [{"index": 0, "function": {"arguments": raw[14:]}}]},
        ], finish_reason="tool_calls")
    else:
        frames = [
            data_frame({"type": "content_block_start", "index": 0, "content_block": {
                "type": "tool_use", "name": "click", "input": {},
            }}, event="content_block_start"),
            *(data_frame({"type": "content_block_delta", "index": 0, "delta": {
                "type": "input_json_delta", "partial_json": chunk,
            }}, event="content_block_delta") for chunk in (raw[:14], raw[14:])),
            done_frame(event="message_stop", encoding="json", payload={"type": "message_stop"}),
        ]
    cassette = build_cassette(asset_id="tool", protocol=protocol, frames=frames,
                              model="fixture-chat", url="https://model.invalid/v1/endpoint")
    return StreamScenario("tool", Path("<memory>"), cassette, None, {})


@pytest.mark.parametrize("protocol", ["openai_responses_sse", "openai_chat_sse", "anthropic_messages_sse"])
def test_tool_references_are_rebound_in_each_fragment_and_final_event(tmp_path, protocol):
    scenario = _tool_scenario(protocol, "previous-handle")
    url = scenario.cassette.interactions[0].request.url
    live = httpx.MockTransport(lambda _: httpx.Response(200, content=_wire(scenario)))
    recorder = _transport(scenario, tmp_path, sync_live_transport=live)

    def invoke(client, owner, handle, *, bind=True):
        result = json.dumps({"element": handle, "status": "ok"})
        body = {"model": "fixture-chat", "stream": True}
        if protocol == "openai_responses_sse":
            body["input"] = [{"type": "function_call_output", "call_id": "tool1", "output": result}]
        elif protocol == "openai_chat_sse":
            body["messages"] = [{"role": "tool", "tool_call_id": "tool1", "content": result}]
        else:
            body["messages"] = [{"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "tool1", "content": result},
            ]}]
        refs = (ToolReference("tool1", "element", "click", "handle", handle),) if bind else ()
        with replay_model_call(owner), verified_model_inputs(owner, references=refs):
            return client.post(url, json=body).content

    with httpx.Client(transport=recorder) as client:
        assert invoke(client, _identity(1), "previous-handle") == _wire(scenario)
    recorded = _recorded(scenario, tmp_path)
    original = copy.deepcopy(recorded.cassette.raw)
    with httpx.Client(transport=_transport(recorded, tmp_path / "replay", "replay")) as client:
        with pytest.raises(ModelStreamMatchError):
            invoke(client, _identity(2), "new-handle", bind=False)
        wire = invoke(client, _identity(2), "new-handle")
    events = [json.loads(line[6:]) for line in wire.splitlines() if line.startswith(b"data: {")]
    if protocol == "openai_responses_sse":
        fragments = "".join(item["delta"] for item in events if item["type"] == "response.function_call_arguments.delta")
        assert events[-3]["arguments"] == events[-2]["item"]["arguments"] == events[-1]["response"]["output"][0]["arguments"] == fragments
        damaged = copy.deepcopy(original)
        damaged["interactions"][0]["response"]["frames"][-1]["payload"]["response"]["output"][0]["arguments"] = "{}"
        inconsistent = replace(recorded, cassette=load_cassette_from_object(damaged))
        with (
            httpx.Client(transport=_transport(inconsistent, tmp_path / "bad", "replay")) as client,
            pytest.raises(ModelStreamMatchError, match="不一致"),
        ):
            invoke(client, _identity(2), "new-handle")
    elif protocol == "openai_chat_sse":
        fragments = "".join(event["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"] for event in events[:-1])
    else:
        fragments = "".join(event["delta"]["partial_json"] for event in events[1:-1])
    assert json.loads(fragments) == {"handle": "new-handle", "label": "unchanged"}
    assert original == recorded.cassette.raw


@pytest.mark.parametrize("as_json", [False, True])
def test_extension_arguments_rebind_only_present_verified_fields(as_json):
    args = {"pid": 123, "token": "old", "label": "old"}
    raw = json.dumps({"arguments": json.dumps(args) if as_json else args})
    tool = "invoke_extension_tool"
    call = {"id": "item", "type": "function_call", "name": tool, "call_id": "next", "arguments": raw}
    frames = responses_frames(response_id="response", model="fixture-chat", output=[call])
    refs = tuple(
        ToolReference("tool1", key, tool, ("arguments", key), value, optional=True)
        for key, value in (("pid", 123), ("token", "old"), ("window_id", 42))
    )
    recorded = reference_digests(refs)
    current = (replace(refs[0], value=98765), replace(refs[1], value="new"), refs[2])
    bound = bind_tool_arguments(frames, current, recorded)
    result = json.loads(bound[-1].payload["response"]["output"][0]["arguments"])["arguments"]
    assert (json.loads(result) if as_json else result) == {"pid": 98765, "token": "new", "label": "old"}
    assert frames[-1].payload["response"]["output"][0]["arguments"] == raw
    with pytest.raises(ModelStreamMatchError, match="不一致"):
        bind_tool_arguments(frames, current, ["wrong", *recorded[1:]])
    with pytest.raises(ModelStreamMatchError, match="类型"):
        bind_tool_arguments(frames, (replace(current[0], value="123"),), recorded[:1])
    ambiguous = responses_frames(response_id="response", model="fixture-chat", output=[call, dict(call, id="second")])
    with pytest.raises(ModelStreamMatchError, match="唯一"):
        bind_tool_arguments(ambiguous, current, recorded)


def test_declared_prediction_is_recorded_without_agent_access(tmp_path, scenario):
    url = scenario.cassette.interactions[0].request.url
    live = httpx.MockTransport(lambda _: httpx.Response(200, content=_wire(scenario)))
    recorder = _transport(scenario, tmp_path, sync_live_transport=live, purpose="composer_prediction")
    identity = _identity(1)
    with (
        httpx.Client(transport=recorder) as client,
        composer_prediction_dispatch_scope(tuple(identity.to_dict().values()), "", "", "", lambda: None),
    ):
        assert client.post(url, json=_request()).content == _wire(scenario)
    recorded = _recorded(scenario, tmp_path)
    assert recorded.cassette.interactions[0].request.match["purpose"] == "composer_prediction"


def test_exact_diagnostics_do_not_persist_sensitive_input(scenario, tmp_path):
    identity = _identity(1)
    raw = copy.deepcopy(scenario.cassette.raw)
    raw["interactions"][0]["identity"] = identity.to_dict()
    exact = replace(scenario, cassette=load_cassette_from_object(raw))
    replay = ModelStreamHTTPTransport(scenario=exact, mode="replay", replay_policy="call_identity", artifact_root=tmp_path)
    with httpx.Client(transport=replay) as client, replay_model_call(identity):
        client.post(exact.cassette.interactions[0].request.url, json=_request("Bearer sensitive-credential"))
    diagnostic = (tmp_path / f"{identity.model_call_id}.json").read_text()
    assert "sensitive-credential" not in diagnostic and json.loads(diagnostic)["request"] == {"redacted": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_stream_close_records_failure_without_resending(scenario, tmp_path, monkeypatch, asynchronous):
    """收到终止帧后 SDK 主动关闭，暂存失败不能变成上游失败或触发重试。"""
    import app.testing.model_stream.transport as implementation

    wire = _wire(scenario)
    sent, staged = [], []
    original = implementation._write_json_atomically

    def write(path, data):
        if path.name == "receipt.json":
            return original(path, data)
        staged.append(path)
        raise OSError("controlled close failure")

    def respond(request):
        sent.append(request)
        return httpx.Response(200, stream=httpx.ByteStream(wire))

    monkeypatch.setattr(implementation, "_write_json_atomically", write)
    url = scenario.cassette.interactions[0].request.url
    route = "live_transport" if asynchronous else "sync_live_transport"
    owner = _transport(scenario, tmp_path, **{route: httpx.MockTransport(respond)})
    with replay_model_call(_identity(1)):
        if asynchronous:
            async with httpx.AsyncClient(transport=owner) as client, client.stream("POST", url, json=_request()) as response:
                chunks = response.aiter_bytes()
                assert await anext(chunks) == wire and not staged
        else:
            with httpx.Client(transport=owner) as client, client.stream("POST", url, json=_request()) as response:
                chunks = response.iter_bytes()
                assert next(chunks) == wire and not staged
    receipt = json.loads((tmp_path / "receipt.json").read_text())
    assert len(sent) == len(staged) == receipt["sent"] == 1 and not receipt["accepted"]
    attempt, = receipt["attempts"]
    assert attempt["status"] == "recording_failed" and attempt["reason"] == "OSError"
    assert not staged[0].exists()
