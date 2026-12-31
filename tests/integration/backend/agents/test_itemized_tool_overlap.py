"""逐项采用与整次确认的真实接收端计时。"""

import asyncio
import json
from time import perf_counter as monotonic

import pytest

from app.agents.tool_node_adapter import AgentToolNode
from app.services.orchestration.execution.stream_bindings import CanonicalItemSink
from app.services.orchestration.message_stream.tool_calls import (
    MessageStreamToolCallsMixin,
)
from app.testing.model_stream import responses_frames
from tests.integration.backend.agents.test_itemized_tool_execution import (
    _start,
)
from tests.integration.backend.agents.test_itemized_tool_execution import (
    fallback_backend as fallback_backend,  # noqa: PLC0414 - 共享真实工作区装具
)
from tests.integration.backend.agents.test_itemized_tool_execution import (
    native_http_server as native_http_server,  # noqa: PLC0414 - 共享模型 HTTP 接收端
)
from tests.integration.backend.sessions import itemized_dispatch_helpers as upstream
from tests.support.api_waiters import wait_for_job_done


@pytest.mark.parametrize("shape", ["equal", "first", "last", "limited", "serial"])
@pytest.mark.parametrize("itemized", [True, False])
async def test_generation_overlap(fallback_backend, monkeypatch, shape, itemized):
    """真实 SDK 与工作区文件工具。仅控制输出间隔、业务耗时以及受限组的容量。"""
    import sys
    from itertools import pairwise
    from math import ceil
    from time import sleep

    import psutil

    from app.agents.providers.openai_responses import BackyardOpenAIResponsesModel

    client, workspace, context, state, _ = fallback_backend
    target = workspace / "counter.txt"
    target.write_text("marker-0", encoding="utf-8")
    process = psutil.Process()
    rounds = 21
    samples = [{"calls": [{} for _ in range(5)]} for _ in range(rounds)]
    reply = upstream.responses_reply_frames
    execute = AgentToolNode._execute_tool_async
    convert = BackyardOpenAIResponsesModel._convert_response_event
    capacity = asyncio.Semaphore(1 if shape == "limited" else 5)
    publish = MessageStreamToolCallsMixin._publish_adopted_call
    accept = CanonicalItemSink.complete_tool_result

    def lane_for(call_id):
        _, ordinal, index = call_id.split(":")[-1].split("-")
        return samples[int(ordinal) - 1]["calls"][int(index)]

    async def adopted(owner, model_id, tool_id):
        await publish(owner, model_id, tool_id)
        lane_for(tool_id).setdefault("adopted", monotonic())

    async def accepted(owner, completion):
        item = await accept(owner, completion)
        lane = lane_for(completion.tool_call_id)
        assert "accepted" not in lane
        lane["accepted"] = monotonic()
        return item

    def frames(ordinal, **kwargs):
        if ordinal > rounds:
            return reply(ordinal, **kwargs)
        output = []
        for i in range(5):
            offset = 5 * (ordinal - 1) + i
            write = shape == "serial"
            args = ({"file_path": target.name, "old_string": f"marker-{offset}", "new_string": f"marker-{offset + 1}"}
                    if write else {"path": target.name})
            output.append({"type": "function_call", "id": f"fc-{ordinal}-{i}", "call_id": f"call-{ordinal}-{i}",
                           "name": "edit_file" if write else "read_file", "status": "completed",
                           "arguments": json.dumps(args)})
        group = responses_frames(response_id=f"resp-{ordinal}", model="gpt-4.1", output=output)
        return tuple(f for f in group if itemized or f.event != "response.output_item.done")

    def pace(ordinal, frame):
        if ordinal > rounds:
            return
        if frame.event == "response.created":
            samples[ordinal - 1]["start"] = monotonic()
        # 在每项的参数到达前等待，包括第一项。两组末项确认后都立即发终帧。
        if frame.event == "response.output_item.added":
            sleep(0.2)

    def observe(model, event, **kwargs):
        result = convert(model, event, **kwargs)
        if len(state.requests) <= rounds:
            sample = samples[len(state.requests) - 1]
            if event.type == "response.output_item.done":
                sample["calls"][event.output_index]["confirmed"] = monotonic()
            if event.type == "response.completed":
                sample["terminal"] = monotonic()
        return result

    async def tool(node, request, *args, **kwargs):
        index = request.tool_call["id"].split("-")[-1]
        lane = lane_for(request.tool_call["id"])
        async with capacity:
            assert "begin" not in lane
            lane["begin"] = monotonic()
            await asyncio.sleep(1.4 if (shape, index) in {("first", "0"), ("last", "4")} else 0.2)
            message = await execute(node, request, *args, **kwargs)
            lane["end"] = monotonic()
            assert message.status == "success", message
            return message

    state.raw_requests = []
    state.after_frame = pace
    monkeypatch.setattr(upstream, "responses_reply_frames", frames)
    monkeypatch.setattr(MessageStreamToolCallsMixin, "_publish_adopted_call", adopted)
    monkeypatch.setattr(CanonicalItemSink, "complete_tool_result", accepted)
    monkeypatch.setattr(BackyardOpenAIResponsesModel, "_convert_response_event", observe)
    monkeypatch.setattr(AgentToolNode, "_execute_tool_async", tool)
    summary = {"itemized": itemized, "shape": shape, "cold": samples[0], "warm": samples[1:]}
    try:
        _, opened = await _start(client)
        await wait_for_job_done(client, opened["job_id"], max_attempts=150)
        assert len(state.requests) == rounds + 1
        if shape == "serial":
            assert target.read_text(encoding="utf-8") == f"marker-{5 * rounds}"
        for ordinal, sample in enumerate(samples, 1):
            sample["received"] = state.received_at[ordinal]
            items = state.requests[ordinal]["body"]["input"]
            sample["request_bytes"] = len(state.raw_requests[ordinal])
            for kind in ("function_call", "function_call_output"):
                ids = [it["call_id"] for it in items if it.get("type") == kind]
                assert ids[-5:] == [f"call-{ordinal}-{i}" for i in range(5)] and len(ids) == 5 * ordinal
            start, end, lanes = sample["start"], sample["terminal"], sample["calls"]
            assert end - start >= 1.0
            elapsed = cursor = 0
            for lane in sorted(lanes, key=lambda entry: entry["begin"]):
                elapsed += max(0, min(end, lane["end"]) - max(cursor, lane["begin"]))
                cursor = max(cursor, lane["end"])
                lane["delay_ms"] = 1000 * (lane["begin"] - lane.get("confirmed", end))
                assert lane.get("confirmed", end) <= lane["adopted"] <= lane["begin"] <= lane["end"]
                assert lane["end"] <= lane["accepted"] <= sample["received"]
            if shape in {"limited", "serial"}:
                assert all(left["end"] <= right["begin"] for left, right in pairwise(lanes))
            sample["ms"] = {"first": 1000 * (lanes[0]["begin"] - start), "overlap": 1000 * elapsed,
                            "after_end": 1000 * max(0, max(lane["end"] for lane in lanes) - end),
                            "loop": 1000 * (sample["received"] - start),
                            **{f"delay_{i}": lane["delay_ms"] for i, lane in enumerate(lanes)}}
        summary["requests"] = len(state.requests)
        summary["executions"] = sum("begin" in lane for s in samples for lane in s["calls"])
        summary["receipts"] = sum("accepted" in lane for s in samples for lane in s["calls"])
        summary["workspace_bytes"] = sum(p.stat().st_size for p in (workspace / ".bkyd").rglob("*") if p.is_file())
        summary["ms"] = {}
        for key in samples[0]["ms"]:
            ordered = sorted(sample["ms"][key] for sample in samples[1:])
            summary["ms"][key] = {f"p{p}": ordered[ceil(p / 100 * len(ordered)) - 1] for p in (50, 95, 100)}
        assert all((sample["ms"]["overlap"] > 0) == itemized for sample in samples[1:])
    finally:
        if sys.platform == "win32":
            summary["peak_rss"] = process.memory_info().peak_wset
        else:
            import resource
            summary["peak_rss"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == "darwin" else 1024)
        (context.artifacts_dir / "timing.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
