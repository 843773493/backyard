"""真实 Workbench 读取相同小文件。对照发行与开发模板的日志额度与独立消费者暂停。"""

import json
import math
import time
from itertools import pairwise
from pathlib import Path

import commentjson
import pytest

from app.core.workspace_identity import read_workspace_id
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_backend as chat_backend,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_backend_backyard_home as chat_backend_backyard_home,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_loop_web_assets as chat_loop_web_assets,  # noqa: PLC0414
)
from tests.integration.clients.web.test_tool_continuation_media import (
    CONTENT,
    FILE,
    _drive,
    _verify,
)
from tests.support.e2e_control.harness import control_request
from tests.support.e2e_control.tool_timing import summarize_batches
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import close_gateway_process, start_gateway_process

COUNT = 21
BACKEND = {"tool_continuation": True, "media": True, "assisted_settings": True,
           "asgi_app": "tests.integration.clients.web.tool_continuation_blocked_backend:app"}


@pytest.fixture(scope="module", params=["inline", "dev"])
def retention(request):
    template = commentjson.loads(Path(f"configs/workspace_{request.param}.jsonc").read_text())
    return template["settings"]["workspace"]["logging"]["llm_requests"]["retention"]


@pytest.fixture(scope="module", params=["normal", "diagnostics", "display", "rollout", "block_close"])
def consumer(request):
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv("BACKYARD_BLOCKED_CONSUMER", request.param)
        environment.setenv("BACKYARD_BLOCKED_READS", str(COUNT))
        yield request.param


@pytest.fixture(scope="module")
def integration_workspace_config_path(integration_workspace_config_path, retention, consumer):
    path = Path(integration_workspace_config_path)
    config = commentjson.loads(path.read_text())
    config["settings"]["workspace"]["logging"] = {"llm_requests": {"retention": retention}}
    path.write_text(json.dumps(config, ensure_ascii=False))
    return str(path)


def _measure_stages(sample, stats, events):
    tool, = sample["tools"]
    call, following = sample["modelCallId"], sample["resultRequest"]
    current, request = stats["marks"][call], stats["marks"][following]
    accepted = stats["marks"][f"{call}:tool-call:{tool['id']}"]
    transport, = [e["at"] for e in events if e["operation_id"] == following and e["phase"] == "model.transport.before_invoke"]
    encode, = [e["details"] for e in events if e["operation_id"] == following and e["phase"] == "test.model.encode"]
    startup = {
        "ready": sample["responseReady"], "adopted": current["adopted"], "registered": accepted["tool_call"],
        "scopeClosing": current["scopeClosing"], "scopeClosed": current["scopeClosed"],
        "executionDone": current["executionDone"], "graphDone": current["graphDone"],
        "toolNode": accepted["toolNode"], "toolRun": accepted["toolRun"],
        "context": accepted["context"], "bound": accepted["bound"], "invoke": tool["invoke"], "enter": tool["start"],
    }
    prepare = {
        "returned": tool["end"], "graph": request["graph"], "execution": request["execution"],
        "prepare": request["prepare"], "selection": request["selectionStart"], "selected": request["selectionEnd"],
        "prepared": request["prepared"], "transport": transport, "encode": encode["start"], "encoded": encode["end"],
        "send": request["send"], "received": sample["received"],
    }
    # 实时结果接纳可能与图调度交错，只记录独立区间，不累加到交接总耗时。
    assert tool["end"] <= accepted["tool_result"] <= transport, (accepted, prepare)
    stages = sample["stageMs"] = {"resultAcceptance": (accepted["tool_result"] - tool["end"]) * 1000}
    for path in (startup, prepare):
        for (source, start), (target, end) in pairwise(path.items()):
            assert start <= end, (source, target, path)
            stages[f"{source}To{target[:1].upper()}{target[1:]}"] = (end - start) * 1000
    for key, target in (("gc", "overlappingGC"), ("queueWaits", "overlappingQueueWaits")):
        sample[target] = [row for row in stats[key]
                          if row["start"] < sample["received"] and row["end"] > sample["firstFrame"]]


def _check(stats, consumer, retention, samples, calls, dispatches):
    assert len(stats["responses"]) == COUNT + 1
    assert [entry["modelCallId"] for entry in dispatches] == calls
    assert all(entry["accepted"] for entry in stats["display"]) and stats["display"]
    assert stats["remainingRecords"] == stats["remainingBytes"] == 0
    assert [entry["calls"] for entry in stats["logs"]] == [[call] for call in calls]
    published = stats["published"]
    assert all(entry["limits"] == [retention["max_records"], retention["max_bytes"]] for entry in published)
    assert len(stats["encoded"]) == len(published) and all(item["bytes"] for item in stats["encoded"])
    assert stats["hashBytes"] == [item["bytes"] for item in stats["encoded"]]
    assert len(published) + stats["diagnosticCounts"].get("merged", 0) == len(calls)
    windows = stats["windows"]
    delivered = stats["delivered"]
    assert [event["call"] for event in delivered] == calls[:-1]
    assert all(a["seq"] < b["seq"] for a, b in pairwise(delivered))
    if consumer in {"block_close", "display", "rollout"}:
        # 取另一侧的实际提交，不用入队、浏览器最终历史或模型实收代替。
        commits = delivered if consumer == "rollout" else stats["batches"]
        assert all(any(w["start"] < entry["at"] < w["end"] for entry in commits) for w in windows)
    if consumer == "block_close":
        before, after = windows
        assert (before["phase"], after["phase"]) == ("beforeCommit", "afterCommit")
        assert before["block"] == after["block"] and before["call"] == calls[0]
        assert before["end"] <= before["committed"] <= after["start"]
        assert before["seq"] < delivered[0]["seq"] and after["end"] <= delivered[0]["at"]
        for window, index in ((before, 1), (after, 3)):
            assert window["released"] and window["start"] < samples[index]["tools"][0]["start"]
            assert samples[index + 1]["received"] <= window["end"]
        return
    assert len(windows) == {"normal": 0, "diagnostics": 1, "display": 10, "rollout": 10}[consumer]
    for index, window in enumerate(windows):
        first = 1 + 2 * index if consumer != "diagnostics" else 0
        last = first + 1 if consumer != "diagnostics" else COUNT - 1
        assert window["released"] and window["start"] < samples[first]["received"]
        if consumer == "rollout":
            dispatch = dispatches[last + 1]
            assert dispatch["prior"] < dispatch["floor"] == dispatch["committed"]
            assert samples[last]["tools"][0]["end"] <= dispatch["start"] <= window["end"]
            assert window["end"] <= dispatch["end"] <= samples[last]["received"]
        else:
            assert samples[last]["received"] <= window["end"]
    if consumer == "diagnostics":
        expected = [calls[0], calls[-2], calls[-1]] if retention["max_records"] == 1 else calls
        assert [entry["calls"] for entry in published] == [[call] for call in expected]


@pytest.mark.parametrize("chat_backend", [BACKEND], indirect=True)
def test_tool_continuation_blocked(request, chat_backend, chat_backend_backyard_home, chat_loop_web_assets,
                                   retention, consumer):
    backend, workspace, replay = chat_backend
    run = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    out = run.artifacts_dir
    ports = integration_ports_for_file(run.test_file)
    assert (workspace / FILE).write_bytes(CONTENT.encode()) == 512
    address = json.loads(replay.environment["BACKYARD_E2E_TEST_CONTROL"])

    def process(operation):
        return control_request(address, {"action": "process", "name": "chat_backend", "operation": operation})

    pid = process("status")["pid"]
    data = {"consumer": consumer, "retention": retention, "transport": "HTTPX exact replay",
            "build": json.loads((chat_loop_web_assets / "build-receipt.json").read_text()), "samples": []}
    gateway = start_gateway_process(
        workspace_root=workspace, default_backend_url=backend, port=ports.port(20),
        backyard_home=chat_backend_backyard_home, extra_env={"BACKYARD_WEB_ASSETS": str(chat_loop_web_assets)},
    )
    before = set(replay.artifacts.glob("*.json"))
    try:
        try:
            evidence = _drive(run, run.runtime_root_for_node(request.node.nodeid), ports, replay,
                              f"http://127.0.0.1:{gateway.port}", "file", pid, count=COUNT)
        finally:
            start = time.monotonic()
            process("stop")
            data["shutdownMs"] = (time.monotonic() - start) * 1000
        events = replay.control.events
        assert len(evidence["clients"]) == 2
        assert evidence["owner"]["workspace_id"] == read_workspace_id(workspace)
        assert {p.stem for p in set(replay.artifacts.glob("*.json")) - before} == set(evidence["calls"])
        samples = data["samples"]
        _verify(evidence, events, replay, workspace, samples, count=COUNT)
        data["summary"] = summarize_batches(samples[1:])
        data["settlementMs"] = (evidence["completed"]["at"] - samples[-1]["received"]) * 1000
        data["resources"] = json.loads((out / "resources-summary.json").read_text())
        writes, = [e["details"] for e in events if e["phase"] == "test.execution.writes" and e["details"]["accepted"]]
        stats, = [e["details"] for e in events if e["phase"] == "test.blocked.settled"]
        data.update(executionWrites=writes, consumers=stats)
        for sample in samples:
            _measure_stages(sample, stats, events)
        data["stageMs"] = {}
        for name in samples[0]["stageMs"]:
            ordered = sorted(sample["stageMs"][name] for sample in samples[1:])
            data["stageMs"][name] = {"p50": ordered[math.ceil(len(ordered) * .5) - 1],
                                     "p95": ordered[math.ceil(len(ordered) * .95) - 1], "max": ordered[-1]}
        assert writes["accepted"] == writes["committed"] == sum(batch["count"] for batch in stats["batches"])
        assert writes["remainingBytes"] == writes["blockedWrites"] == 0
        _check(stats, consumer, retention, samples, evidence["calls"], writes["dispatches"])
        assert data["summary"]["firstStageMet"], data["summary"]
    finally:
        (out / "events.json").write_text(json.dumps(replay.control.events))
        (out / "measurements.json").write_text(json.dumps(data, indent=2))
        close_gateway_process(gateway)
