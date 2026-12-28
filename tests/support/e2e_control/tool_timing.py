"""工具续跑计量。所有进程共用本机 monotonic，模型请求正文由调用场景另行核验。"""

import math
from collections import defaultdict
from itertools import pairwise


def measure_tool_batch(events, call: str, following: str, tool_ids: list[str]) -> dict:
    """原始结果交接按业务返回计，后续多个提交通知只用于诊断。"""
    assert tool_ids and len(set(tool_ids)) == len(tool_ids) and call != following
    by_phase = defaultdict(list)
    for event in events:
        by_phase[event["operation_id"], event["phase"]].append(event)

    def once(key, phase):
        matches = by_phase[key, phase]
        assert len(matches) == 1, (key, phase, matches)
        return matches[0]

    first = once(call, "model.response_frame/0")
    start = first["at"]
    frame_count = first["details"]["frameCount"]
    assert frame_count > 0
    frames = [once(call, f"model.response_frame/{index}") for index in range(frame_count)]
    assert all(frame["details"]["frameCount"] == frame_count for frame in frames)
    assert all(a["at"] <= b["at"] for a, b in pairwise(frames))
    last = frames[-1]["at"]
    ready = once(call, "test.model.tool_response")["details"]["ready"]
    received = once(following, "model.request_received")
    end = received["at"]
    request_bytes = received["details"]["requestBytes"]
    assert request_bytes > 0
    tools = []
    boundaries = []
    owners = set()
    keys = {f"{call}:tool-call:{tool_id}" for tool_id in tool_ids}
    assert {op for op, phase in by_phase if phase == "test.tool.business"
            and op.startswith(f"{call}:tool-call:")} == keys
    for tool_id in tool_ids:
        key = f"{call}:tool-call:{tool_id}"
        invoke = once(key, "agent.tool.before_invoke")["at"]
        actual = once(key, "test.tool.business")["details"]
        owners.add(tuple(actual[name] for name in ("session_id", "thread_id", "execution_id", "job_id")))
        enter, leave = actual["start"], actual["end"]
        commits = by_phase[key, "canonical.tool_result.before_commit"]
        assert start <= ready <= invoke <= enter <= leave <= end, (key, start, ready, invoke, actual, end)
        assert last <= invoke
        boundaries.extend(((enter, 1), (leave, -1)))
        tools.append({"id": tool_id, "invoke": invoke, **actual, "startupMs": (enter - ready) * 1000,
                      "lastFrameToToolMs": (enter - last) * 1000, "handoffToRequestMs": (end - leave) * 1000,
                      "commitNotifications": len(commits), "businessMs": (leave - enter) * 1000})
    assert len(owners) == 1 and all(next(iter(owners)))
    active = peak = 0
    union = 0.0
    prior = start
    for at, delta in sorted(boundaries):
        if active:
            union += at - prior
        active += delta
        peak = max(peak, active)
        prior = at
    return {
        "modelCallId": call, "resultRequest": following, "requestBytes": request_bytes,
        # finish_reason 可先于 usage 和 [DONE] 抵达，保留带符号的末帧差。
        "lastFrame": last, "responseReady": ready, "lastFrameToReadyMs": (ready - last) * 1000,
        "startupMs": max(tool["startupMs"] for tool in tools),
        "lastFrameToToolMs": max(tool["lastFrameToToolMs"] for tool in tools),
        "ms": (end - start) * 1000, "frameworkMs": (end - start - union) * 1000,
        "handoffToNextRequestMs": (end - max(tool["end"] for tool in tools)) * 1000,
        "firstFrame": start, "received": end, "businessMs": union * 1000, "peakConcurrency": peak, "tools": tools,
    }


def summarize_batches(samples: list[dict]) -> dict:
    """只汇总连续暖样本；调用方按组分别执行预算断言。"""
    assert len(samples) >= 20
    summary = {}
    for name in ("ms", "frameworkMs", "handoffToNextRequestMs", "startupMs", "lastFrameToReadyMs", "lastFrameToToolMs"):
        values = sorted(item[name] for item in samples)
        summary[name] = {"p50": values[math.ceil(len(values) * .5) - 1],
                         "p95": values[math.ceil(len(values) * .95) - 1], "max": values[-1]}
    handoff = summary["handoffToNextRequestMs"]
    startup = summary["startupMs"]["p95"]
    framework = summary["frameworkMs"]
    summary["firstStageMet"] = (
        summary["ms"]["p95"] <= 300 and startup <= 50 and handoff["p50"] <= 100 and handoff["p95"] <= 200
        and framework["p95"] <= 250 and framework["max"] <= 500
    )
    summary["longTermTargetMet"] = (
        startup <= 10 and handoff["p50"] <= 10 and handoff["p95"] <= 30 and framework["p95"] <= 40
    )
    summary["violations"] = {
        key: sum(sample[field] > bound for sample in samples)
        for key, field, bound in (("fullP95", "ms", 300), ("startupP95", "startupMs", 50),
                                  ("frameworkP95", "frameworkMs", 250), ("handoffP50", "handoffToNextRequestMs", 100),
                                  ("handoffP95", "handoffToNextRequestMs", 200), ("frameworkMax", "frameworkMs", 500),
                                  ("longTermStartupP95", "startupMs", 10), ("longTermFrameworkP95", "frameworkMs", 40),
                                  ("longTermP50", "handoffToNextRequestMs", 10), ("longTermP95", "handoffToNextRequestMs", 30))
    }
    return summary
