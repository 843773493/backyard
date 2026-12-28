"""强退后首次显式发送。真实 Workbench、Gateway、Workspace 和本机精确 httpx 回放。"""

import hashlib
import json
import math
import os
import platform
import shutil
import signal
import sqlite3
import subprocess
import time
from contextlib import ExitStack, closing
from functools import partial
from pathlib import Path

import httpx
import psutil
import pytest
from backyard_process_runtime import bounded_command_args

from app.core.path_utils import get_session_path_resolver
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
from tests.integration.clients.web.test_tool_continuation_history import (
    FILES,
    PROMPT,
    REPLY,
    _drive,
    _size,
    _source,
    _verify,
)
from tests.support.api_helpers import with_message_run_operation_id
from tests.support.communication.cases import _tool
from tests.support.e2e_control.harness import control_request
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
    terminate_process,
)
from tests.support.session_catalog_owner import fixture_catalog_scope

OLD = "请读取尚未确认的文件。"
NEW = "请核对已有历史，不要重复执行。"
ANSWER = "已核对，无需重复执行。"
STARTUP = ("restart.diagnostics", "restart.idle_compaction")
PHASES = (*STARTUP, "restart.display", "restart.compaction")
FILE, MISSING = list(FILES)[:2]
SAMPLES = 20


def _fingerprint():
    digest = hashlib.sha256(_source().encode())
    for name in ("test_restart_send.py", "restart_send_backend.py", "restart_send.mjs"):
        digest.update((Path("tests/integration/clients/web") / name).read_bytes())
    return digest.hexdigest()


def _browser(run, runtime, directory, replay, gateway, plan):
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium
    command = [
        *bounded_command_args(run.project_root), "--memory-limit-kb", "4194304",
        "--timeout-seconds", "180", "--", "node", "tests/integration/clients/web/restart_send.mjs",
    ]
    with chromium_temporary_environment(runtime / "chromium-tmp") as temporary:
        completed = subprocess.run(command, timeout=195, check=False, capture_output=True, env={
            **os.environ, **temporary, **replay.environment,
            "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
            "BACKYARD_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}",
            "BACKYARD_BROWSER_ARTIFACT_ROOT": str(directory),
            "BACKYARD_RESTART_PLAN": json.dumps(plan),
        })
    (directory / "browser.stdout.raw").write_bytes(completed.stdout)
    (directory / "browser.stderr.raw").write_bytes(completed.stderr)
    (directory / "browser-process.json").write_text(json.dumps({"command": command, "exitCode": completed.returncode}))
    assert completed.returncode == 0, completed.stderr.decode()
    return json.loads((directory / "browser-result.json").read_text())


def _check_boundary(database, scoped, job):
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute(
            "SELECT semantic_kind, item_id, execution_id FROM item_catalog WHERE tool_call_id IN (?, ?) "
            "AND semantic_kind IN ('tool_call', 'tool_result')", ("pending", scoped),
        ).fetchall()
        (kind, item, execution), = rows
        assert kind == "tool_call"
        (outcome,), = db.execute("SELECT outcome FROM executions WHERE job_id=? AND execution_id=?", (job, execution))
        return {"execution": execution, "item": item, "outcome": outcome, "missingResult": scoped}


def _verify_wire(replay, target, call, history, catalog):
    capture = json.loads((replay.artifacts / f"{call}.json").read_text())
    assert capture["identity"] == {**target, "model_call_id": call}
    request = capture["request"]
    assert request["model"] == "browser-chat-tool-loop-stub" and request["tools"] == catalog
    messages = request["messages"]
    assert messages[-1] == {"role": "user", "content": NEW}
    selected = [m for m in messages if m["role"] in ("assistant", "tool")
                or (m["role"] == "user" and m["content"] in (PROMPT, OLD, NEW))]
    assert selected[:-4] == history
    old, assistant, aborted, new = selected[-4:]
    assert old == {"role": "user", "content": OLD} and new == messages[-1]
    tool, = assistant["tool_calls"]
    assert assistant["role"] == "assistant" and tool["id"] == "pending"
    assert tool["function"]["name"] == "read_file" and json.loads(tool["function"]["arguments"]) == {"path": MISSING}
    assert aborted["role"] == "tool" and aborted["tool_call_id"] == tool["id"]
    assert "aborted" in aborted["content"] and FILES[MISSING] not in aborted["content"]


def _summary(rows):
    assert len(rows) == SAMPLES
    summary = {}
    for field in ("readyMs", "workbenchLoadMs", "openToSendableMs", "sendToReceivedMs"):
        values = sorted(row[field] for row in rows)
        summary[field] = {"p50": values[math.ceil(len(rows) * .5) - 1],
                          "p95": values[math.ceil(len(rows) * .95) - 1], "max": values[-1]}
    for point in ("blockedAtReceipt", "blockedBeforeRelease", "scheduled"):
        summary[point] = {phase: sum(phase in row[point] for row in rows) for phase in PHASES}
    return summary


@pytest.mark.parametrize("chat_backend", [{"assisted_settings": True, "tool_continuation": True}], indirect=True, scope="function")
@pytest.mark.parametrize("turns", [1, 128], ids=["short", "long"])
def test_first_send_after_tool_crash(chat_backend, chat_backend_backyard_home, chat_loop_web_assets, request, turns):
    url, workspace, replay = chat_backend
    path = Path(request.node.path)
    run = TestRunContext.from_test_file(path).prepare()
    runtime = run.runtime_root_for_node(request.node.nodeid)
    ports = integration_ports_for_file(path)
    home = chat_backend_backyard_home
    data = workspace / ".bkyd"
    address = json.loads(replay.environment["BACKYARD_E2E_TEST_CONTROL"])
    gateway_url = f"http://127.0.0.1:{ports.port(20)}"
    evidence = {
        "sourceSha256": _fingerprint(), "platform": platform.platform(), "cpuCount": psutil.cpu_count(),
        "memoryBytes": psutil.virtual_memory().total, "modelTransport": "httpx exact replay",
        "build": json.loads((chat_loop_web_assets / "build-receipt.json").read_text()), "turns": turns,
        "samples": [], "summary": {},
    }

    def save():
        (run.artifacts_dir / "measurements.json").write_text(json.dumps(evidence, indent=2))

    def gateway(stack, directory):
        handle = start_gateway_process(
            workspace_root=workspace, default_backend_url=url, port=ports.port(20),
            backyard_home=home, artifacts_dir=directory / "gateway",
            extra_env={"BACKYARD_WEB_ASSETS": str(chat_loop_web_assets)},
        )
        stack.callback(close_gateway_process, handle)
        return handle

    def backend(stack, directory, sample=None):
        handle = start_backend_process(
            workspace_root=str(workspace), port=ports.port(0), backyard_home=home, log_name="backend",
            refresh_user_configuration=False, artifacts_dir=directory,
            asgi_app=("tests.integration.clients.web.restart_send_backend:app" if sample
                      else "tests.support.e2e_control.tool_timing_backend_app:app"),
            env_overrides={**replay.environment, "BACKYARD_GATEWAY_URL": gateway_url,
                           "BACKYARD_TEST_MODEL_API_KEY": "e2e-local-model-key", "BACKYARD_RESTART_SAMPLE": sample or ""},
        )
        stack.callback(close_backend_process, handle)
        return handle

    def plan(response):
        call, = control_request(address, {
            "action": "plan_chat", **target, "model": "browser-chat-tool-loop-stub",
            "url": f"http://127.0.0.1:{ports.port(10)}/v1/chat/completions",
            "responses": [{"response_id": "restart", "deltas": [{"role": "assistant", **response}],
                           "finish_reason": "tool_calls" if "tool_calls" in response else "stop"}],
        })
        return call

    for name in (FILE, MISSING):
        assert (workspace / name).write_bytes(FILES[name].encode()) == 512
    history, catalog = [], []
    seed_event = len(replay.control.events)
    directory = run.artifacts_dir / "seed"
    directory.mkdir()
    with ExitStack() as stack:
        replay.control.bind_process_control("verify_turn", partial(
            _verify, replay, files=[FILE], history=history, catalog=catalog, results={},
        ))
        stack.callback(replay.control.unbind_process_control, "verify_turn")
        seed = _drive(run, runtime, ports, replay, gateway(stack, directory), directory, {
            "phase": "seed", "turns": turns, "files": [FILE], "previous": None, "prompt": PROMPT, "reply": REPLY,
        })
    control_request(address, {"action": "process", "name": "chat_backend", "operation": "stop"})
    session, thread = seed["target"]["session_id"], seed["target"]["thread_id"]
    target = {"session_id": session, "thread_id": thread}
    assert len(history) == 4 * turns
    assert len(seed["cases"]) == len({case["turn"] for case in seed["cases"]}) == turns
    evidence["seedModelCalls"] = [call for case in seed["cases"] for call in case["calls"]]
    evidence["seedTools"] = len([e for e in replay.control.events
                                 if e["phase"] == "test.tool.business" and e["details"]["session_id"] == session])
    assert evidence["seedTools"] == turns
    with fixture_catalog_scope():
        database = get_session_path_resolver(data / "sessions").resolve_thread_node(session, thread) / "rollout/index.sqlite"
    evidence.update(owner=seed["owner"], **target, baselineBytes=_size(data))
    baseline = runtime / "baseline"
    baseline.parent.mkdir(parents=True, exist_ok=True)
    data.rename(baseline)
    headers = {**LOCAL_TOKEN_HEADERS, "X-Backyard-Workspace-Id": seed["owner"]["workspace_id"],
               "X-Backyard-Target-Gateway-Id": seed["owner"]["gateway_id"]}
    for index in range(SAMPLES):
        shutil.copytree(baseline, data)
        start_event = len(replay.control.events)
        row = {"index": index, "mode": "crash", "loadAverage": psutil.getloadavg()}
        evidence["samples"].append(row)
        directory = run.artifacts_dir / f"crash-{index:02}"
        with ExitStack() as stack:
            original = backend(stack, directory / "before")
            gateway(stack, directory / "before")
            first = plan(_tool("read_file", {"path": MISSING}, "pending"))
            scoped = first + ":tool-call:pending"
            phase = "agent.tool.before_invoke"
            replay.control.arm(scoped, phase)
            stack.callback(replay.control.release, scoped, phase)
            accepted = httpx.post(
                f"{gateway_url}/api/v1/sessions/{session}/messages", headers=headers, trust_env=False, timeout=30,
                json=with_message_run_operation_id({"message": {"content": OLD},
                                                   "run": {"mode": "single_agent", "agent_id": "default"}}),
            ).raise_for_status()
            assert accepted.headers["x-request-id"] == accepted.json()["request_id"]
            job = accepted.json()["data"]["job_id"]
            replay.control.acknowledged(scoped, phase)
            # 工具进入屏障时原调度队列可能仍在提交。只读等待调用真正可见后再强退。
            deadline = time.monotonic() + 30
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
                while not db.execute("SELECT 1 FROM item_catalog WHERE semantic_kind='tool_call' AND tool_call_id=?",
                                     ("pending",)).fetchone():
                    assert time.monotonic() < deadline, scoped
                    time.sleep(.01)
            terminate_process(original.process, force=True)
            assert original.process.returncode == (1 if os.name == "nt" else -signal.SIGKILL)
            row.update(oldRequestId=accepted.headers["x-request-id"], oldJob=job, oldCall=first,
                       exitCode=original.process.returncode, oldPid=original.process.pid)
        row["boundary"] = _check_boundary(database, scoped, job)
        save()
        assert row["boundary"]["outcome"] == "unknown"
        events = replay.control.events[start_event:]
        row["beforeReceived"] = [e for e in events if e["phase"] == "model.request_received"]
        assert [e["operation_id"] for e in row["beforeReceived"]] == [first]
        assert [e["operation_id"] for e in events if e["phase"] == "agent.tool.before_invoke"] == [scoped]
        assert not any(e["phase"] == "test.tool.business" for e in events)
        # 两个分支均取本次真实强退的同一提交边界。对照仅额外启动并正常关闭一次，不打开会话。
        copy = runtime / "paired"
        shutil.copytree(data, copy)
        for mode in ("crash", "normal"):
            start_event = len(replay.control.events)
            directory = run.artifacts_dir / f"{mode}-{index:02}"
            sample = f"{turns}-{directory.name}"
            directory.mkdir(exist_ok=True)
            if mode == "normal":
                copy.rename(data)
                with ExitStack() as stack:
                    normal = backend(stack, directory / "settle")
                assert normal.process.returncode in (0, -signal.SIGTERM)
                assert _check_boundary(database, scoped, job) == {**row["boundary"], "outcome": "execution_lost"}
                row = {**{k: row[k] for k in ("index", "oldRequestId", "oldJob", "oldCall", "boundary")},
                       "mode": mode, "loadAverage": psutil.getloadavg(), "normalExitCode": normal.process.returncode}
                evidence["samples"].append(row)
            call = plan({"content": ANSWER})
            row["call"] = call
            save()
            started = time.monotonic()
            with ExitStack() as stack:
                for key, phase in [(sample, p) for p in PHASES] + [(call, "model.request_received")]:
                    replay.control.arm(key, phase)
                recovered = backend(stack, directory, sample)
                # 收尾先解除所有屏障，避免浏览器失败时阻塞真实进程的正常退出。
                for phase in PHASES:
                    stack.callback(replay.control.release, sample, phase)
                stack.callback(replay.control.release, call, "model.request_received")
                row["backendReadyMs"] = (time.monotonic() - started) * 1000
                service = gateway(stack, directory)
                row["readyMs"] = (time.monotonic() - started) * 1000
                row["pid"] = recovered.process.pid
                offset = time.time() - time.monotonic()
                try:
                    row.update(_browser(run, runtime, directory, replay, service, {
                        "owner": seed["owner"], **target, "call": call, "phases": PHASES, "sample": sample,
                        "prompt": NEW, "reply": ANSWER,
                    }))
                finally:
                    events = replay.control.events[start_event:]
                    row["received"] = [e for e in events if e["phase"] == "model.request_received"]
                    row["tools"] = [e for e in events if e["phase"] == "test.tool.business"]
                    row["clockOffsets"] = [offset, time.time() - time.monotonic()]
                    save()
                assert abs(row["clockOffsets"][1] - offset) < .005
                assert [e["operation_id"] for e in row["received"]] == [call]
                received = row["received"][-1]
                assert received["details"]["requestBytes"] > 0
                row["sendToReceivedMs"] = (received["at"] + offset) * 1000 - row["clickEpochMs"]
                barriers = [e for e in events if e["operation_id"] == sample]
                release, = [e["at"] for e in barriers if e["phase"] == "restart.release"]
                row["blockedAtReceipt"] = sorted({e["phase"] for e in barriers if e["at"] <= received["at"]})
                row["blockedBeforeRelease"] = sorted({e["phase"] for e in barriers if e["at"] < release})
                row["scheduled"] = sorted({e["phase"] for e in barriers if e["phase"] in PHASES})
                save()
                assert release > received["at"] and row["sendToReceivedMs"] > 0
                assert set(STARTUP) <= set(row["blockedAtReceipt"])
                assert "restart.display" in row["blockedBeforeRelease"]
                assert not row["tools"]
                assert not any(e["phase"] == "agent.tool.before_invoke" for e in events)
                _verify_wire(replay, target, call, history, catalog)
            row["recovered"] = _check_boundary(database, scoped, job)
            assert row["recovered"] == {**row["boundary"], "outcome": "execution_lost"}
            save()
            shutil.rmtree(data)

    baseline.rename(data)
    planned = list(evidence["seedModelCalls"])
    for row in evidence["samples"]:
        if row["mode"] == "crash":
            planned.append(row["oldCall"])
        planned.append(row["call"])
    assert len(set(planned)) == len(planned)
    assert [e["operation_id"] for e in replay.control.events[seed_event:] if e["phase"] == "model.request_received"] == planned
    for mode in ("crash", "normal"):
        evidence["summary"][mode] = _summary([row for row in evidence["samples"] if row["mode"] == mode])
    save()
    assert _fingerprint() == evidence["sourceSha256"]
    for summary in evidence["summary"].values():
        assert summary["openToSendableMs"]["max"] <= 2000, summary
        assert summary["sendToReceivedMs"]["p95"] <= 500, summary
