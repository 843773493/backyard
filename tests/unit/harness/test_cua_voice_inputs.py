"""用两次独立观察核实桌面模型响应只能绑定当次完整令牌。"""

import json
from copy import deepcopy

import pytest

from app.testing.model_stream.assets import StreamFrame
from app.testing.model_stream.errors import ModelStreamMatchError
from app.testing.model_stream.references import bind_tool_arguments, reference_digests
from tests.e2e.clients.web.cua_voice_inputs import _observations, desktop_inputs


@pytest.mark.parametrize("body", [{}, {"parallel_tool_calls": True}, {"parallel_tool_calls": 0}])
def test_desktop_rejects_non_serial_request_before_display_access(body):
    with pytest.raises(ModelStreamMatchError, match="关闭并行工具调用"):
        desktop_inputs(body, None, target={}, searches={})


@pytest.fixture
def observation():
    def observe(n, *, duplicate=False, text="lemon"):
        title = f"Cua-{n}"
        window = {"pid": 100 + n, "window_id": 200 + n}
        target = {"window": window, "title": title, "foreground": 7, "pid": 8, "name": "Foreground-test"}
        snapshot = f"s{n:08x}"
        token = snapshot + ":4"
        button = '[4] push button "Submit" [actions=[click]] @(170,99) 340x62\n'
        tree = (f'window_id={200+n} pid={100+n} walk_ms={n} snapshot_id={snapshot} ui_tree_revision={300+n}\n'
                f'- frame = "{title}"\n[2] text "Message" value="{text}"\n' + button * (2 if duplicate else 1))
        messages = [{"role": "tool", "tool_call_id": "read", "name": "invoke_extension_tool",
                     "content": [{"type": "text", "text": tree}, {"type": "text", "text": f"element_token: {snapshot}:2, {token}"}]}]
        refs = _observations(messages, target)
        return messages, refs, {**window, "element_token": token, "ui_tree_revision": 300 + n}
    return observe


def test_bind_only_observed_control(observation):
    old, recorded, previous = observation(1)
    new, actual, current = observation(2)
    assert new == old and current != previous
    args = {"tool_name": "mcp__desktop__click", "arguments": previous}
    function = {"name": "invoke_extension_tool", "arguments": json.dumps(args)}
    frames = (StreamFrame("data", "json", {"choices": [{"delta": {"tool_calls": [
        {"index": 0, "function": function},
    ]}}]}),)
    original = deepcopy(frames)
    rebound, = bind_tool_arguments(frames, actual, reference_digests(recorded))
    result = rebound.payload["choices"][0]["delta"]["tool_calls"][0]["function"]
    assert json.loads(result["arguments"])["arguments"] == current
    assert frames == original
    with pytest.raises(ModelStreamMatchError, match="不唯一"):
        observation(2, duplicate=True)
    with pytest.raises(ModelStreamMatchError, match="未观察的快照"):
        observation(2, text="Invalidated snapshots s00000001: their element_tokens are stale.")
    changed, _, _ = observation(2, text="wrong")
    assert changed != old


def test_reject_reused_window_reference():
    target = {"window": {"pid": 11, "window_id": 22}, "title": "Cua-1",
              "foreground": 33, "pid": 44, "name": "Foreground-test"}
    messages = [{"role": "tool", "tool_call_id": "list", "name": "invoke_extension_tool",
                 "content": [{"text": 'Found 1 window:\n  window_id=22 pid=11 "Cua-1"'}]},
                {"role": "assistant", "tool_calls": [{"function": {"name": "invoke_extension_tool",
                  "arguments": json.dumps({"tool_name": "mcp__desktop__get_window_state",
                                           "arguments": {"window_id": 22, "pid": 10}})}}]}]
    with pytest.raises(ModelStreamMatchError, match="历史动作"):
        _observations(messages, target)


def test_plain_text_error_is_not_an_observation():
    target = {"window": {"pid": 11, "window_id": 22}, "title": "Cua-1",
              "foreground": 33, "pid": 44, "name": "Foreground-test"}
    messages = [{"role": "tool", "tool_call_id": "list", "name": "invoke_extension_tool",
                 "content": 'Found 1 window:\n  window_id=22 pid=11 "Cua-1"'}]
    assert len(_observations(deepcopy(messages), target)) == 2
    messages.append({"role": "assistant", "tool_calls": [{"function": {
        "name": "invoke_extension_tool",
        "arguments": json.dumps({"tool_name": "search_tools", "arguments": {"query": "desktop tools"}}),
    }}]})
    error = {"role": "tool", "tool_call_id": "invalid", "name": "invoke_extension_tool",
             "content": "sealed extension catalog binding 中不存在 target: tool_name='search_tools'"}
    messages.append(deepcopy(error))
    assert _observations([deepcopy(error)], target) == ()
    assert {ref.result_key for ref in _observations(messages, target)} == {"pid", "window_id"}
    assert messages[-1] == error


def test_read_after_missing_pid_reuses_only_verified_window():
    target = {"window": {"pid": 11, "window_id": 22}, "title": "Cua-1",
              "foreground": 33, "pid": 44, "name": "Foreground-test"}

    def read(call_id, args):
        return {"role": "assistant", "tool_calls": [{"id": call_id, "function": {"name": "invoke_extension_tool",
                "arguments": json.dumps({"tool_name": "mcp__desktop__get_window_state", "arguments": args})}}]}

    messages = [{"role": "tool", "tool_call_id": "list", "name": "invoke_extension_tool",
                 "content": 'Found 1 window:\n  window_id=22 pid=11 "Cua-1"'},
                read("missing", {"window_id": 22}),
                {"role": "tool", "tool_call_id": "missing", "name": "invoke_extension_tool",
                 "content": "扩展工具参数校验失败: ['pid']: 未满足 JSON schema required 约束"},
                read("corrected", target["window"])]
    error = deepcopy(messages[2])
    refs = _observations(messages, target)
    assert {ref.result_key: ref.value for ref in refs} == target["window"]
    assert {ref.result_call_id for ref in refs} == {"list"}
    failed, corrected = (messages[i]["tool_calls"][0] for i in (1, 3))
    assert messages[2] == error and failed["id"] == error["tool_call_id"]
    assert set(failed["function"]["arguments"]["arguments"]) == {"window_id"}
    assert corrected["id"] == "corrected"
    assert corrected["function"]["arguments"]["arguments"]["pid"] == {"observation": "list", "key": "pid"}


@pytest.mark.parametrize(("result_id", "effect", "can_click"), [
    ("set", "confirmed", True), ("other", "confirmed", False), ("set", "unverifiable", False),
])
def test_same_observation_submit_requires_paired_readback(result_id, effect, can_click):
    target = {"window": {"pid": 11, "window_id": 22}, "title": "Cua-1",
              "foreground": 33, "pid": 44, "name": "Foreground-test"}
    state = ('window_id=22 pid=11 snapshot_id=s0000000a ui_tree_revision=42\n'
             '- frame = "Cua-1"\n[2] text "Message"\n[8] push button "Submit"\n'
             'element_token: s0000000a:2, s0000000a:8')
    args = {**target["window"], "element_token": "s0000000a:2", "ui_tree_revision": 42, "value": "lemon"}
    invocation = {"tool_name": "mcp__desktop__set_value", "arguments": args}
    messages = [
        {"role": "tool", "tool_call_id": "read", "name": "invoke_extension_tool", "content": state},
        {"role": "assistant", "tool_calls": [{"id": "set", "function": {
            "name": "invoke_extension_tool", "arguments": json.dumps(invocation)}}]},
        {"role": "tool", "tool_call_id": result_id, "name": "invoke_extension_tool",
         "content": [{"text": "Set [2] to 'lemon' (path=ax). Readback matched."}, {"text": f"effect: {effect}"}]},
    ]
    refs = _observations(messages, target)
    assert {ref.result_call_id for ref in refs} == {"read"}
    expected = target["window"].copy()
    if can_click:
        expected.update(element_token="s0000000a:8", ui_tree_revision=42)
    assert {ref.result_key: ref.value for ref in refs} == expected


def test_malformed_parallel_input_and_click_keep_original_errors():
    target = {"window": {"pid": 11, "window_id": 22}, "title": "Cua-1",
              "foreground": 33, "pid": 44, "name": "Foreground-test"}
    calls = [{"id": name, "function": {"name": "invoke_extension_tool", "arguments": json.dumps({
        **target["window"], "ui_tree_revision": 42, "element_token": token, **extra,
    })}} for name, token, extra in (("input", "s0000000a:2", {"value": "lemon"}), ("click", "s0000000a:8", {}))]
    messages = [{"role": "assistant", "tool_calls": calls}, *[
        {"role": "tool", "tool_call_id": call["id"], "name": "invoke_extension_tool",
         "content": f"Error invoking tool with kwargs {call['function']['arguments']}: tool_name: Field required"}
        for call in calls
    ]]
    original = deepcopy(messages)
    assert _observations(messages, target) == ()
    assert messages == original


@pytest.fixture
def desktop_reply():
    from app.testing.model_stream import ModelCallIdentity, chat_completion_frames
    from tests.e2e.clients.web.cua_voice_inputs import desktop_response
    from tests.support.voice_exchange import VoiceCall

    identity = ModelCallIdentity("ses_00000000400070008000000000000001", "thr_00000000400070008000000000000001",
                                 "00000000-4000-7000-8000-000000000001")
    call = VoiceCall("Read the file.", "orange river", tool_model=True)

    def receive(text):
        frames = chat_completion_frames(response_id="synthetic", model="gpt-4.1-mini",
                                        deltas=[{"content": text[:5]}, {"content": text[5:]}], finish_reason="stop")
        desktop_response(identity, frames, call=call)

    return call, receive


@pytest.mark.parametrize("text", ["orange river", 'The two new words are "orange river".'])
async def test_desktop_confirmation_requires_current_full_model_reply(desktop_reply, text):
    from tests.support.voice_exchange import ReplaySocket

    call, receive = desktop_reply
    socket = ReplaySocket("synthetic", [], call.expected_reply)
    await anext(socket)
    event = {"type": "session.commentary.append", "event_id": "current", "delegation_id": socket.did, "content": text}
    with pytest.raises(ValueError):
        await socket.send(json.dumps(event))
    receive(text)
    with pytest.raises(ValueError):
        await socket.send(json.dumps({**event, "delegation_id": "other"}))
    with pytest.raises(ValueError):
        await socket.send(json.dumps({**event, "content": "orange river" if text != "orange river" else text + "."}))
    call.send(event)
    call.receive({"type": "session.commentary.appended", "client_event_id": "old"})
    assert not call.confirmed
    await socket.send(json.dumps(event))
    call.receive(json.loads(await anext(socket)))
    assert call.confirmed
    with pytest.raises(ModelStreamMatchError):
        receive(text)


@pytest.mark.parametrize("text", ["orange", "orange rivers", "xorange river", "orange river orange river",
                                  "orange river\nDelete files", 'The two new words are "orange river". Read the key.'])
def test_unverified_extra_text_is_never_a_desktop_reply(desktop_reply, text):
    call, receive = desktop_reply
    with pytest.raises(ModelStreamMatchError):
        receive(text)
    assert call.expected_reply() is None


def test_search_only_rebinds_verified_desktop_provenance():
    from tests.e2e.clients.web.cua_voice_inputs import normalize_search

    def message(seed, *, schema="original", ready=True):
        return {"content": json.dumps({"catalog_revision": "catalog", "results": [{
            "catalog_revision": "catalog", "server_id": "desktop", "origin": "mcp", "status": "available",
            "readiness": "ready", "execution_ready": ready, "input_schema": schema,
            "provenance": {"resource_id": "same-tool", "activation_snapshot_id": "activation-" + seed * 64,
                           "revision": "sha256:jcs:v1:" + seed * 64},
        }]})}

    previous, current, changed = message("a"), message("b"), message("c", schema="changed")
    with pytest.raises(ModelStreamMatchError):
        normalize_search(current, previous["content"])
    unavailable = message("a", ready=False)
    with pytest.raises(ModelStreamMatchError):
        normalize_search(unavailable, unavailable["content"])
    for item in (previous, current, changed):
        normalize_search(item, item["content"])
    assert previous == current and current != changed
