"""工具循环的计时边界不依赖回调次数、并发完成顺序或内部重试次数。"""

import pytest

from tests.support.e2e_control.tool_timing import measure_tool_batch, summarize_batches


@pytest.fixture
def phases():
    def event(key, phase, at, **details):
        return {"operation_id": key, "phase": phase, "at": at, "details": details}

    owner = {"session_id": "s", "thread_id": "t", "job_id": "j", "execution_id": "e"}
    return [
        event("a", "model.response_frame/0", 1, frameCount=2),
        event("a:tool-call:1", "agent.tool.before_invoke", 2),
        event("a:tool-call:2", "agent.tool.before_invoke", 3),
        event("a:tool-call:2", "test.tool.business", 6, start=4, end=6, **owner),
        event("a:tool-call:2", "canonical.tool_result.before_commit", 6),
        event("a:tool-call:1", "test.tool.business", 7, start=3, end=7, **owner),
        event("a:tool-call:1", "canonical.tool_result.before_commit", 8),
        event("retry", "context.control.admitted", 9),
        event("a:tool-call:2", "canonical.tool_result.before_commit", 10),
        event("b", "model.request_received", 11, requestBytes=99),
        event("a", "model.response_frame/1", 1.8, frameCount=2),
        event("a", "test.model.tool_response", 1.5, ready=1.5),
    ]


def test_batch_uses_union_and_last_raw_handoff(phases):
    sample = measure_tool_batch(phases, "a", "b", ["1", "2"])
    assert sample["businessMs"] == 4000 and sample["peakConcurrency"] == 2
    assert sample["frameworkMs"] == 6000 and sample["handoffToNextRequestMs"] == 4000
    assert sample["tools"][1]["commitNotifications"] == 2
    assert sample["lastFrameToReadyMs"] == pytest.approx(-300)
    assert sample["startupMs"] == 2500
    assert sample["lastFrameToToolMs"] == pytest.approx(2200)
    warm = [dict(sample, ms=i, startupMs=i, frameworkMs=i, handoffToNextRequestMs=i) for i in range(1, 20)] + [sample]
    result = summarize_batches(warm)
    assert result["ms"] == {"p50": 10, "p95": 19, "max": 10000}
    assert result["violations"]["frameworkMax"] == 1


@pytest.mark.parametrize("index", [0, 1, 3, 5, 9, 10, 11])
def test_missing_sample_is_an_error(phases, index):
    phases.pop(index)
    with pytest.raises(AssertionError):
        measure_tool_batch(phases, "a", "b", ["1", "2"])


@pytest.mark.parametrize("index", [0, 2, 3, 9, 10, 11])
def test_duplicate_actual_execution_or_request_is_an_error(phases, index):
    phases.append(phases[index])
    with pytest.raises(AssertionError):
        measure_tool_batch(phases, "a", "b", ["1", "2"])


def test_out_of_order_sample_is_an_error(phases):
    phases[9]["at"] = 5
    with pytest.raises(AssertionError):
        measure_tool_batch(phases, "a", "b", ["1", "2"])


def test_storage_callback_does_not_move_the_handoff(phases):
    events = [event for event in phases if event["phase"] != "canonical.tool_result.before_commit"]
    sample = measure_tool_batch(events, "a", "b", ["1", "2"])
    assert sample["handoffToNextRequestMs"] == 4000
    assert [tool["handoffToRequestMs"] for tool in sample["tools"]] == [4000, 5000]


@pytest.mark.parametrize(("index", "field", "value"), [(10, "at", .9), (10, "at", 2.1), (11, "ready", 2.5)])
def test_frame_and_ready_must_precede_invocation(phases, index, field, value):
    (phases[index] if field == "at" else phases[index]["details"])[field] = value
    with pytest.raises(AssertionError):
        measure_tool_batch(phases, "a", "b", ["1", "2"])


@pytest.mark.parametrize(("field", "limit", "count"), [
    ("ms", 300, 2), ("frameworkMs", 250, 2), ("frameworkMs", 500, 1),
    ("startupMs", 50, 2), ("handoffToNextRequestMs", 100, 11), ("handoffToNextRequestMs", 200, 2),
])
def test_each_first_stage_budget_includes_its_boundary(phases, field, limit, count):
    sample = measure_tool_batch(phases, "a", "b", ["1", "2"])
    fast = dict(sample, ms=40, startupMs=10, frameworkMs=40, handoffToNextRequestMs=10)
    group = [fast] * (20 - count)
    assert summarize_batches([fast] * 20)["longTermTargetMet"]
    assert summarize_batches(group + [dict(fast, **{field: limit})] * count)["firstStageMet"]
    assert not summarize_batches(group + [dict(fast, **{field: limit + 1})] * count)["firstStageMet"]
