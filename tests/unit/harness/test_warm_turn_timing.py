"""热续聊必须按相同点击计时，接收端核对真实的原模型请求。"""

import json
from types import SimpleNamespace

import pytest

from tests.support.e2e_control.warm_turn_timing import summarize, verify_samples


def test_nearest_rank_and_limits():
    samples = [{"ackMs": 150, "receivedMs": value}
               for value in [299] * 19 + [300] + [499] * 17 + [500, 501, 1000]]
    measured = summarize(samples[::-1])
    assert measured["ackMs"]["firstExcessP95"] == 0
    received = measured["receivedMs"]
    assert [received[f"p{rank}"] for rank in (50, 95, 100)] == [300, 500, 1000]
    assert received["firstOver500"] == 2 and received["firstExcessP100"] == 0
    samples[-1]["receivedMs"] += 1
    assert summarize(samples)["receivedMs"]["firstExcessP100"] == 1
    with pytest.raises(AssertionError):
        summarize(samples[:-1])


@pytest.fixture
def delivery(tmp_path):
    target = {"session_id": "session", "thread_id": "thread"}
    prompt = {"role": "user", "content": "本轮序号1"}
    record = {"identity": {**target, "model_call_id": "call"}, "request": {
        "model": "browser-chat-tool-loop-stub", "stream": True, "tools": ["read_file"], "messages": [prompt],
    }}
    sample = {"click": 1000, "ack": 1100, "prompt": prompt["content"], "reply": "ok",
              **{key: key for key in ("call", "job", "operation", "execution", "turn", "requestId")}}
    event = {"operation_id": "call", "phase": "model.request_received", "at": 1.25, "details": {"requestBytes": 300}}
    replay = SimpleNamespace(artifacts=tmp_path, control=SimpleNamespace(events=[event]))

    def verify():
        (tmp_path / "call.json").write_text(json.dumps(record))
        return verify_samples(replay, {"samples": [sample], "target": target, "cases": []},
                              [], [], 0, seed_prompt="seed", count=1)

    return verify, sample, record, replay.control.events


def test_independent_endpoints(delivery):
    verify, sample, _, _ = delivery
    assert verify()["receivedMs"]["p50"] == 250
    sample["ack"] = 1300
    assert verify()["receivedMs"]["p50"] == 250
    assert verify()["ackMs"]["p95"] == 300


@pytest.mark.parametrize("fault", ["target", "duplicate_input", "duplicate_call", "missing", "zero_bytes", "clock"])
def test_invalid_delivery_fails(delivery, fault):
    verify, sample, record, events = delivery
    if fault == "target":
        record["identity"]["thread_id"] = "other"
    elif fault == "duplicate_input":
        record["request"]["messages"] *= 2
    elif fault == "duplicate_call":
        events *= 2
    elif fault == "missing":
        events.clear()
    elif fault == "zero_bytes":
        events[0]["details"]["requestBytes"] = 0
    else:
        sample["click"] = 1400
    with pytest.raises(AssertionError):
        verify()
