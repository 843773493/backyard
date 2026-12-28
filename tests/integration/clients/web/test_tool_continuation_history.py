"""Workbench 长历史续跑。仅模型使用精确 httpx transport 回放。"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import time
from functools import partial
from pathlib import Path

import psutil
import pytest
from backyard_process_runtime import bounded_command_args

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
from tests.support.e2e_control.harness import control_request
from tests.support.e2e_control.tool_timing import measure_tool_batch, summarize_batches
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import close_gateway_process, start_gateway_process

FILES = {f"continuation-{i}.txt": f"continuation-{i}:" + "x" * 497 for i in range(8)}
PROMPT = "请读取指定文件。"
REPLY = "已完成。"


def _source():
    digest = hashlib.sha256()
    for source in ("test_basic_chat_tool_loop.py", "test_tool_continuation_history.py", "tool_continuation_history.mjs"):
        digest.update((Path("tests/integration/clients/web") / source).read_bytes())
    for root in ("app", "configs", "tests/support/e2e_control"):
        for path in sorted(Path(root).rglob("*")):
            if path.suffix in {".py", ".mjs", ".jsonc"} and path.is_file():
                digest.update(str(path).encode())
                digest.update(path.read_bytes())
    return digest.hexdigest()


def _size(root):
    return sum(path.stat().st_size for path in root.rglob("*") if path.is_file())


def _drive(run, runtime, ports, replay, gateway, directory, plan):
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium
    command = [
        *bounded_command_args(run.project_root), "--memory-limit-kb", "4194304",
        "--timeout-seconds", "3600", "--", "node", "tests/integration/clients/web/tool_continuation_history.mjs",
    ]
    with chromium_temporary_environment(runtime / "chromium-tmp") as temporary:
        completed = subprocess.run(command, timeout=3615, check=False, capture_output=True, env={
            **os.environ, **temporary, **replay.environment,
            "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
            "BACKYARD_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}",
            "BACKYARD_BROWSER_MODEL_ENDPOINT": f"http://127.0.0.1:{ports.port(10)}/v1/chat/completions",
            "BACKYARD_BROWSER_ARTIFACT_ROOT": str(directory),
            "BACKYARD_HISTORY_PLAN": json.dumps({**plan, "testFile": str(run.test_file)}),
        })
    (directory / "browser.stdout.raw").write_bytes(completed.stdout)
    (directory / "browser.stderr.raw").write_bytes(completed.stderr)
    (directory / "browser-process.json").write_text(json.dumps({"command": command, "exitCode": completed.returncode}))
    assert completed.returncode == 0, completed.stderr.decode()
    return json.loads((directory / "browser-result.json").read_text())


def _verify(replay, operation, files, history, catalog, results):
    job_observed = time.monotonic()
    target = json.loads(operation)
    entry = target["entry"]
    call, following = entry["calls"]
    requests = []
    for key in (call, following):
        record = json.loads((replay.artifacts / f"{key}.json").read_text())
        assert record["identity"] == {
            "session_id": target["session_id"], "thread_id": target["thread_id"], "model_call_id": key,
        }
        request = record["request"]
        assert request["model"] == "browser-chat-tool-loop-stub" and request["stream"]
        if not catalog:
            catalog.extend(request["tools"])
            assert any(tool["function"]["name"] == "read_file" for tool in catalog)
        assert request["tools"] == catalog
        requests.append(request["messages"])
    before, after = requests
    assert before[-1] == {"role": "user", "content": PROMPT}
    # 检查全部历史工具组与回复，避免压缩、截断或重复交付缩短后续负载。
    selected = [message for message in before[:-1] if message["role"] in ("assistant", "tool") or message == before[-1]]
    assert selected == history
    assert after[:len(before)] == before
    assistant, *outputs = after[len(before):]
    assert assistant["role"] == "assistant"
    ids = entry["toolIds"]
    assert len(ids) == len(set(ids)) == len(files)
    for tool, output, name, identifier in zip(assistant["tool_calls"], outputs, files, ids, strict=True):
        assert tool["id"] == output["tool_call_id"] == identifier
        assert tool["function"]["name"] == "read_file"
        assert json.loads(tool["function"]["arguments"]) == {"path": name}
        assert output["role"] == "tool" and FILES[name] in output["content"]
        assert results.setdefault(name, output["content"]) == output["content"]
    entry = measure_tool_batch(replay.control.events, call, following, ids)
    entry["requestToJobObservedMs"] = (job_observed - entry["received"]) * 1000
    initial, = [event for event in replay.control.events
                if event["phase"] == "model.request_received" and event["operation_id"] == call]
    entry["initialRequestBytes"] = initial["details"]["requestBytes"]
    entry["backendRssBytes"] = psutil.Process(initial["pid"]).memory_info().rss
    for tool in entry["tools"]:
        assert tool["session_id"] == target["session_id"] and tool["thread_id"] == target["thread_id"]
        assert tool["job_id"] == target["entry"]["job"]
    entry["resultBytes"] = sum(len(output["content"].encode()) for output in outputs)
    entry["selectedHistoryMessages"] = len(selected)
    entry["priorTurns"] = history.count(before[-1])
    entry["unselectedHistoryMessages"] = len(history) - len(selected)
    history.extend([before[-1], assistant, *outputs, {"role": "assistant", "content": [{"type": "text", "text": REPLY}]}])
    return entry


@pytest.mark.parametrize("chat_backend", [{"assisted_settings": True, "tool_continuation": True}], indirect=True, scope="function")
@pytest.mark.parametrize("phases", [
    pytest.param((("seed", 2, 8), ("restart", 1, 8)), id="parallel-restart"),
    pytest.param((("seed", 128, 1), ("single", 21, 1), ("batch", 20, 8)), id="history-budget"),
])
def test_tool_continuation_history_replay(chat_backend, chat_backend_backyard_home, chat_loop_web_assets, request, phases):
    backend, workspace, replay = chat_backend
    path = Path(request.node.path)
    run = TestRunContext.from_test_file(path).prepare()
    runtime = run.runtime_root_for_node(request.node.nodeid)
    ports = integration_ports_for_file(path)
    for name, content in FILES.items():
        assert (workspace / name).write_bytes(content.encode()) == 512
    data = workspace / ".bkyd"
    seed = runtime / "seed"
    address = json.loads(replay.environment["BACKYARD_E2E_TEST_CONTROL"])
    measurements = {
        "sourceSha256": _source(), "platform": platform.platform(), "cpuCount": psutil.cpu_count(),
        "memoryBytes": psutil.virtual_memory().total, "modelTransport": "httpx exact replay",
        "build": json.loads((chat_loop_web_assets / "build-receipt.json").read_text()), "runs": {},
    }
    previous = None
    history = []
    planned = []
    catalog = []
    for phase, turns, width in phases:
        directory = run.artifacts_dir / phase
        directory.mkdir()
        evidence = measurements["runs"][phase] = {"turns": turns, "width": width, "loadAverage": psutil.getloadavg()}
        # 仅在本次 Gateway 与 Workspace 都关闭后复制，原始副本不挂载到其它路径。
        if phase == "single":
            shutil.copytree(data, seed)
        if phase == "batch":
            data.rename(runtime / "single-ended")
            seed.rename(data)
        evidence["initialBytes"] = _size(data)
        if previous:
            assert evidence["initialBytes"] == measurements["runs"]["seed"]["settledBytes"]
            started = time.monotonic()
            process = control_request(address, {"action": "process", "name": "chat_backend", "operation": "start"})
            evidence["restartMs"] = (time.monotonic() - started) * 1000
            assert process["port"] == ports.port(0)
        started = time.monotonic()
        gateway = start_gateway_process(
            workspace_root=workspace, default_backend_url=backend, port=ports.port(20),
            backyard_home=chat_backend_backyard_home, artifacts_dir=directory / "gateway",
            extra_env={"BACKYARD_WEB_ASSETS": str(chat_loop_web_assets)},
        )
        evidence["gatewayStartMs"] = (time.monotonic() - started) * 1000
        files = list(FILES)[:width]
        branch = list(history)
        results = {}

        verify_turn = partial(_verify, replay, files=files, history=branch, catalog=catalog, results=results)

        replay.control.bind_process_control("verify_turn", verify_turn)
        try:
            evidence.update(_drive(run, runtime, ports, replay, gateway, directory, {
                "phase": phase, "turns": turns, "files": files, "previous": previous, "prompt": PROMPT, "reply": REPLY,
            }))
            assert len(evidence["cases"]) == turns
            assert evidence["owner"]["workspace_id"] == read_workspace_id(workspace)
            first, last = evidence["cases"][0], evidence["cases"][-1]
            pid, = {event["pid"] for event in replay.control.events
                    if event["operation_id"] == last["calls"][1] and event["phase"] == "model.request_received"}
            evidence["settledRssBytes"] = psutil.Process(pid).memory_info().rss
        finally:
            replay.control.unbind_process_control("verify_turn")
            close_gateway_process(gateway)
        started = time.monotonic()
        control_request(address, {"action": "process", "name": "chat_backend", "operation": "stop"})
        evidence["stopMs"] = (time.monotonic() - started) * 1000
        evidence["settledBytes"] = _size(data)
        evidence["persistenceDeltaBytes"] = evidence["settledBytes"] - evidence["initialBytes"]
        planned.extend(key for entry in evidence["cases"] for key in entry["calls"])
        if phase == "seed":
            history = branch
            previous = {"owner": evidence["owner"], "target": evidence["target"], "lastTurn": last["turn"]}
        assert len({entry["turn"] for entry in evidence["cases"]}) == turns
        evidence["modelCalls"] = turns * 2
        evidence["toolCalls"] = turns * width
        evidence["cold"] = first["calls"]
        if phase == "single":
            evidence["warm"] = summarize_batches([entry["measurement"] for entry in evidence["cases"][1:]])
        (run.artifacts_dir / "measurements.json").write_text(json.dumps(measurements, indent=2))
    assert len(set(planned)) == len(planned)
    assert {path.stem for path in replay.artifacts.glob("*.json")} == set(planned)
    assert [event["operation_id"] for event in replay.control.events if event["phase"] == "model.request_received"] == planned
    assert _source() == measurements["sourceSha256"]
    if "single" in measurements["runs"]:
        warm = measurements["runs"]["single"]["warm"]
        assert warm["firstStageMet"], warm
