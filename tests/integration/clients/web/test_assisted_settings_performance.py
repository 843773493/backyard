"""正式 Workbench 经 Gateway 发起普通对话、搜索、读取和审批，只有模型 HTTP 使用精确回放。"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from backyard_process_runtime import bounded_command_args

from app.core.path_utils import get_session_path_resolver
from app.core.workspace_identity import read_workspace_id
from app.prompting.validation import parse_root_section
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
from tests.support.e2e_control.tool_timing import measure_tool_batch, summarize_batches
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import close_gateway_process, start_gateway_process


def _measure(replay, evidence, workspace, *, probe):
    # 同一个外置控制器的单调时钟。回放首帧起计，到下次模型 HTTP 收到含完整结果的真实请求。
    events = {(event["operation_id"], event["phase"]): event["at"] for event in replay.control.events}
    records = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in replay.artifacts.glob("*.json")}
    resolver = get_session_path_resolver(workspace / ".bkyd/sessions")
    samples = {"search": [], "read": [], "file": []}
    expected_calls = [call for case in evidence["cases"] for call in case["calls"]]
    assert len(set(expected_calls)) == len(expected_calls)
    assert [event["operation_id"] for event in replay.control.events if event["phase"] == "model.request_received"] == expected_calls
    assert set(records) == set(expected_calls)
    for case in evidence["cases"]:
        calls = case["calls"]
        assert {key for key, record in records.items() if record["identity"]["session_id"] == case["session"]} == set(calls)
        first = records[calls[0]]["request"]
        case["catalogBytes"] = len(json.dumps(first["tools"], separators=(",", ":"), ensure_ascii=False).encode())
        case["contextCatalogBytes"] = {
            source["source_kind"]: len(source["body"].encode())
            for message in first["messages"]
            if isinstance(message["content"], str) and message["content"].startswith("<context_sources ")
            for source in parse_root_section(message["content"], tag="context_sources")["sources"]
            if source["source_kind"] in {"skill_catalog_metadata", "mcp_tool_catalog"}
        }
        case["modelCalls"] = len(calls)
        case["replayWaitMs"] = [
            (events[key, "model.response_frame/0"] - events[key, "model.request_received"]) * 1000 for key in calls
        ]
        session = resolver.resolve_session_node(case["session"])
        case["newSessionBytes"] = sum(p.stat().st_size for p in session.rglob("*") if p.is_file())
        if case["kind"] == "apply":
            assert len(calls) == 3 and "approvalRequestId" not in case
            result, = [item for item in records[calls[-1]]["request"]["messages"]
                       if item.get("role") == "tool" and item.get("tool_call_id") == "apply"]
            receipt = json.loads(result["content"])["result"]
            assert receipt["saved"] and receipt["state"] == "active" and receipt["operation_id"]
        if case["kind"] not in {"query", "file"}:
            continue
        operations = ["file"] if case["kind"] == "file" else ["search", "read"]
        assert len(calls) == len(operations) + 1
        for index, operation in enumerate(operations):
            call = calls[index]
            following = calls[index + 1]
            request = records[following]["request"]
            assert request["tools"] == first["tools"] and request["model"] == first["model"]
            assert request["messages"][:-2] == records[call]["request"]["messages"]
            emitter, result = request["messages"][-2:]
            declared, = emitter["tool_calls"]
            assert emitter["role"] == "assistant" and result["role"] == "tool"
            assert declared["id"] == result["tool_call_id"] == operation
            output = result["content"]
            arguments = json.loads(declared["function"]["arguments"])
            if operation == "file":
                assert declared["function"]["name"] == "read_file" and arguments == {"path": "continuation-0.txt"}
                assert "continuation-0:" + "x" * 497 in output
            else:
                assert declared["function"]["name"] == "invoke_extension_tool"
                assert arguments["tool_name"] == operation + "_settings"
                data = json.loads(output)["result"]
                target = data["sources"]["workspace"]["target"] if operation == "search" else data
                assert target["workspace_id"] == evidence["owner"]["workspace_id"]
                assert target["gateway_id"] == evidence["owner"]["gateway_id"]
                item = data["items"][0]
                assert item["scope"] == "workspace"
                if operation == "read":
                    assert data["agent_id"] == "default"
                    assert item["id"] == "automatic" and item["effective"] == {"enabled": False}
                else:
                    assert item["id"].endswith("/automatic") and item["domain"] == "field"
            sample = measure_tool_batch(replay.control.events, call, following, [operation])
            tool, = sample["tools"]
            assert (tool["session_id"], tool["thread_id"], tool["job_id"]) == (case["session"], case["thread"], case["job_id"])
            start, received = sample["firstFrame"], sample["received"]
            samples[operation].append({
                **sample, "request_id": case["request_id"], "bytes": len(output.encode()), "items": 1,
                "beforeInvokeMs": (tool["invoke"] - start) * 1000,
                "invokeToHandoffMs": (tool["end"] - tool["invoke"]) * 1000,
                "admissionToSettlementMs": sum(
                    events[op, "context.control.settled"] - at
                    for (op, phase), at in events.items() if phase == "context.control.admitted" and start < at < received
                ) * 1000,
            })
    if probe == "approval":
        approval, = evidence["cases"]
        assert approval["kind"] == "approval" and approval["modelCalls"] == 3
        assert approval["approvalRequestId"] and approval["idleRequests"] == []
        assert approval["actionableMs"] > 0 and approval["decisionMs"] > 0
        return
    if probe:
        assert [case["kind"] for case in evidence["cases"]] == ["file"]
        evidence["probe"], = samples["file"]
        return
    samples["source"] = evidence.pop("source")
    evidence["measurements"] = {}
    for name, (cold, *warm) in samples.items():
        ordered = sorted(sample["ms"] for sample in warm)
        evidence["measurements"][name] = {
            "cold": cold, "warm": warm,
            "p50": ordered[math.ceil(len(warm) * .5) - 1], "p95": ordered[math.ceil(len(warm) * .95) - 1],
            "max": ordered[-1], "over1500": sum(value > 1500 for value in ordered),
            **({"continuation": summarize_batches(warm)} if name != "source" else {}),
        }


_PROBE = os.getenv("BACKYARD_TOOL_PROBE")


@pytest.mark.parametrize("chat_backend", [{
    "assisted_settings": True, "tool_continuation": True, "settings_approval": _PROBE == "approval",
}], indirect=True)
@pytest.mark.parametrize("probe", [{
    "1": pytest.param("file", id="probe"),
    "approval": pytest.param("approval", id="approval-probe"),
    None: pytest.param(None, id="budget"),
}[_PROBE]])
def test_settings_tool_latency_replay(chat_backend, chat_backend_backyard_home, chat_loop_web_assets, request, probe):
    backend, workspace, replay = chat_backend
    (workspace / "continuation-0.txt").write_bytes(b"continuation-0:" + b"x" * 497)
    path = Path(request.node.path)
    run = TestRunContext.from_test_file(path).prepare()
    ports = integration_ports_for_file(path)
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium
    gateway = start_gateway_process(
        workspace_root=workspace, default_backend_url=backend, port=ports.port(20),
        backyard_home=chat_backend_backyard_home, artifacts_dir=run.artifacts_dir / "gateway",
        extra_env={"BACKYARD_WEB_ASSETS": str(chat_loop_web_assets)},
    )
    command = [*bounded_command_args(run.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "900",
               "--", "bun", "tests/integration/clients/web/assisted_settings_performance.mjs"]
    if probe:
        command.append(f"--{probe}")
    try:
        with chromium_temporary_environment(run.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
            completed = subprocess.run(command, timeout=915, check=False, capture_output=True, env={
                **os.environ, **temporary, **replay.environment,
                "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                "BACKYARD_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}",
                "BACKYARD_BROWSER_MODEL_ENDPOINT": f"http://127.0.0.1:{ports.port(10)}/v1/chat/completions",
                "BACKYARD_BROWSER_ARTIFACT_ROOT": str(run.artifacts_dir),
            })
    finally:
        close_gateway_process(gateway)
    (run.artifacts_dir / "browser.stdout.raw").write_bytes(completed.stdout)
    (run.artifacts_dir / "browser.stderr.raw").write_bytes(completed.stderr)
    (run.artifacts_dir / "browser-process.json").write_text(json.dumps({
        "command": command, "exit_code": completed.returncode,
        "build": json.loads((chat_loop_web_assets / "build-receipt.json").read_text()),
    }, indent=2))
    (run.artifacts_dir / "phases.json").write_text(json.dumps(replay.control.events))
    assert completed.returncode == 0, completed.stderr.decode()
    evidence = json.loads((run.artifacts_dir / "browser-result.json").read_text())
    assert evidence["owner"]["workspace_id"] == read_workspace_id(workspace)
    _measure(replay, evidence, workspace, probe=probe)
    if probe:
        (run.artifacts_dir / "probe.json").write_text(json.dumps(evidence, indent=2))
        return
    (run.artifacts_dir / "measurements.json").write_text(json.dumps(evidence, indent=2))
    assert len({case["catalogBytes"] for case in evidence["cases"]}) == 1
    ordinary = evidence["cases"][0]
    assert evidence["cases"][-1]["kind"] == "apply"
    assert ordinary["modelCalls"] == 1 and ordinary["contextCatalogBytes"]["skill_catalog_metadata"] > 0
    assert all(case["contextCatalogBytes"] == ordinary["contextCatalogBytes"] for case in evidence["cases"])
    assert [case["idleRequests"] for case in evidence["cases"] if "idleRequests" in case] == [[], []]
    failures = {}
    for name, result in evidence["measurements"].items():
        assert len(result["warm"]) == 20
        sizes = [sample["bytes"] for sample in [result["cold"], *result["warm"]]]
        assert min(sizes) > 0
        if name == "source" and min(sizes) > 512 * 1024:
            continue
        assert max(sizes) <= 512 * 1024
        if result["cold"]["ms"] > 3000 or result["p95"] > 500 or result["max"] > 1500:
            failures[name] = {key: result[key] for key in ("p95", "max", "over1500")}
        if name != "source":
            stats = result["continuation"]
            if not stats["firstStageMet"]:
                failures[name + "-continuation"] = stats
    assert not failures, failures
