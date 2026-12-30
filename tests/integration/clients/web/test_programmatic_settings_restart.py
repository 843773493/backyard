"""手工 SSE 设置编排在三个提交窗口强退后的真实重开对账。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import psutil
import pytest
from backyard_process_runtime import bounded_command_args

from app.core.process_exit import wait_process_exit
from app.domain.itemized.identity.tool_call_identity import provider_tool_call_id
from app.services.infrastructure.rollout_context.store import RolloutContextStore
from app.services.infrastructure.tool_output_store import read_program_calls
from tests.harness.python.run_context import TestRunContext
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
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import close_gateway_process, start_gateway_process

PHASES = {
    "before_commit": "programmatic.settings.before_commit",
    "accepted": "programmatic.settings.accepted",
    "before_parent_result": "programmatic.before_parent_result",
}


@pytest.mark.parametrize("chat_backend", [{"assisted_settings": True, "tool_continuation": True}],
                         indirect=True, scope="function")
@pytest.mark.parametrize(("window", "victim"), [
    (window, victim) for window in PHASES for victim in ("backend", "worker", "direct")
    if victim != "direct" or window != "before_parent_result"
])
def test_programmatic_settings_crash_reconciles_without_replay(
    request: pytest.FixtureRequest,
    chat_backend: tuple[str, Path, object],
    chat_backend_backyard_home: Path,
    chat_loop_web_assets: Path,
    window: str,
    victim: str,
) -> None:
    backend_url, workspace, replay = chat_backend
    run = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    runtime = run.runtime_root_for_node(request.node.nodeid)
    ports = integration_ports_for_file(Path(request.node.path))
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "需要真实 Chromium"
    gateway = start_gateway_process(
        workspace_root=workspace, default_backend_url=backend_url, port=ports.port(20),
        backyard_home=chat_backend_backyard_home, artifacts_dir=run.artifacts_dir / "gateway",
        extra_env={"BACKYARD_WEB_ASSETS": str(chat_loop_web_assets)},
    )
    address = json.loads(replay.environment["BACKYARD_E2E_TEST_CONTROL"])
    artifact_root = run.artifacts_dir / window
    artifact_root.mkdir(parents=True, exist_ok=True)
    ready_path = runtime / f"{window}-prepared.json"
    go_path = runtime / f"{window}-go"
    restart_path = runtime / f"{window}-restarted.json"
    ready_path.unlink(missing_ok=True)
    go_path.unlink(missing_ok=True)
    restart_path.unlink(missing_ok=True)
    command = [
        *bounded_command_args(run.project_root), "--memory-limit-kb", "4194304",
        "--timeout-seconds", "210", "--", "bun",
        "tests/integration/clients/web/programmatic_settings_restart.mjs",
    ]
    try:
        with chromium_temporary_environment(runtime / "chromium-tmp") as temporary:
            process = subprocess.Popen(command, cwd=run.project_root, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, env={
                **os.environ, **temporary, **replay.environment,
                "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                "BACKYARD_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}",
                "BACKYARD_BROWSER_BACKEND_URL": backend_url,
                "BACKYARD_BROWSER_MODEL_ENDPOINT": f"http://127.0.0.1:{ports.port(10)}/v1/chat/completions",
                "BACKYARD_BROWSER_CDP_PORT": str(ports.port(22)),
                "BACKYARD_BROWSER_ARTIFACT_ROOT": str(artifact_root),
                "BACKYARD_PTC_CRASH_WINDOW": window,
                "BACKYARD_PTC_VICTIM": victim,
                "BACKYARD_PTC_READY_FILE": str(ready_path),
                "BACKYARD_PTC_GO_FILE": str(go_path),
                "BACKYARD_PTC_RESTART_FILE": str(restart_path),
            })
            try:
                deadline = time.monotonic() + 60
                while not ready_path.is_file():
                    assert process.poll() is None, "浏览器在准备精确 Thread 屏障前退出"
                    assert time.monotonic() < deadline, "Workbench 未准备好设置崩溃场景"
                    time.sleep(.05)
                identity = json.loads(ready_path.read_text(encoding="utf-8"))
                barrier_id = f"ptc-settings-{window}"
                replay.control.arm_match(barrier_id, PHASES[window], {
                    "session_id": identity["session_id"], "thread_id": identity["thread_id"],
                })
                go_path.write_text("go", encoding="utf-8")
                event = replay.control.acknowledged_match(barrier_id)
                assert event["details"]["session_id"] == identity["session_id"]
                assert event["details"]["thread_id"] == identity["thread_id"]
                backend_pid = event["pid"]
                assert backend_pid == control_request(address, {
                    "action": "process", "name": "chat_backend", "operation": "status",
                })["pid"]
                backend = psutil.Process(backend_pid)
                workers = [child for child in backend.children() if child.name() in {"monty", "monty.exe"}]
                if victim == "direct":
                    assert not workers
                killed = backend
                if victim == "worker":
                    killed, = workers
                killed.kill()
                # 等待系统退出通知。空闲 Worker 的父池可在下一次领取或关闭时回收退出码。
                asyncio.run(asyncio.wait_for(wait_process_exit(killed.pid), 10))
                control_request(address, {"action": "release_match", "barrier_id": barrier_id})
                if victim != "worker":
                    stopped = control_request(address, {
                        "action": "process", "name": "chat_backend", "operation": "stop",
                    })
                    assert stopped["pid"] == backend_pid
                    status = control_request(address, {
                        "action": "process", "name": "chat_backend", "operation": "start",
                    })
                    assert status["port"] == int(backend_url.rsplit(":", 1)[1])
                    # 二次启动复核第一次恢复写回的结果不会重复派发。
                    control_request(address, {"action": "process", "name": "chat_backend", "operation": "stop"})
                    status = control_request(address, {"action": "process", "name": "chat_backend", "operation": "start"})
                else:
                    status = control_request(address, {
                        "action": "process", "name": "chat_backend", "operation": "status",
                    })
                    assert status["pid"] == backend_pid and backend.is_running()
                restart_path.write_text(json.dumps(status), encoding="utf-8")
                stdout, stderr = process.communicate(timeout=220)
                (artifact_root / "browser.stdout.raw").write_bytes(stdout)
                (artifact_root / "browser.stderr.raw").write_bytes(stderr)
                (artifact_root / "browser-process.json").write_text(
                    json.dumps({"command": command, "exit_code": process.returncode,
                                "victim": victim, "killed_pid": killed.pid, "backend_pid": status["pid"]}, indent=2),
                    encoding="utf-8",
                )
                assert process.returncode == 0, stderr.decode(errors="replace")
                result = json.loads((artifact_root / "browser-result.json").read_text(encoding="utf-8"))
                assert result["phase"] == "complete", result
                assert result["crash_window"] == window
                assert result["reopened"] is True
                assert result["settings_write_count"] == (0 if window == "before_commit" else 1)
                assert result["source_request_id"] and result["session_request_id"]
                assert len([event for event in replay.control.events
                            if event["phase"] == "programmatic.before_dispatch"
                            and event.get("details", {}).get("thread_id") == identity["thread_id"]]) == (0 if victim == "direct" else 7)
                assert result["errors"] == []
                storage = RolloutContextStore(workspace / ".bkyd" / "sessions").storage
                items = storage.read_items(identity["session_id"], identity["thread_id"])
                parent_calls = [item for item in items
                                if item.semantic_kind == "tool_call" and item.tool_call_id == "crash-parent-call"]
                assert len(parent_calls) == 1
                provider_id = provider_tool_call_id(parent_calls[0].projection_identity, parent_calls[0].tool_call_id)
                parent_results = [item for item in items
                                  if item.semantic_kind == "tool_result"
                                  and provider_tool_call_id(item.projection_identity, item.tool_call_id) == provider_id]
                (artifact_root / "parent-results.json").write_text(json.dumps([
                    item.to_dict() for item in parent_results
                ], ensure_ascii=False, indent=2), encoding="utf-8")
                # 真实 attempt 与下一轮的 Provider 投影各有独立载体，正文和调用身份必须相同。
                # Backend 被杀后本轮终止，没有下一轮投影。
                parent_result, = (item for item in parent_results if item.producer_ref["producer_kind"] == "tool")
                assert len(parent_results) == (2 if victim == "worker" else 1)
                if victim == "worker":
                    projection, = (item for item in parent_results if item.producer_ref["producer_kind"] == "provider")
                    assert projection.projection_identity.model_call_id == parent_result.projection_identity.model_call_id
                    assert projection.payload["content"] == parent_result.payload["content"]
                parent_payload = json.loads(parent_result.payload["content"])
                if victim == "direct":
                    assert parent_payload["status"] == ("error" if window == "before_commit" else "partial")
                    assert parent_payload["error"]["code"] == (
                        "tool_outcome_unknown" if window == "before_commit" else "result_unavailable"
                    )
                    receipt = parent_payload["result"]
                    assert receipt["state"] == ("unknown" if window == "before_commit" else "active")
                    assert receipt["operation_id"] == event["operation_id"]
                    return
                if victim != "worker":
                    assert parent_result.payload["tool_outcome"] == "unknown"
                    assert parent_payload["status"] == "partial"
                else:
                    # 返回值已交给宿主后销毁空闲 Worker 不改变已完成的结果。
                    assert parent_payload["status"] == ("success" if window == "before_parent_result" else "partial")
                    records = [json.loads(path.read_text(encoding="utf-8")) for path in replay.artifacts.glob("*.json")]
                    captured = {item["identity"]["model_call_id"]: item["request"] for item in records
                                if item["identity"]["session_id"] == identity["session_id"]}
                    assert set(captured) == set(result["planned"]) and len(captured) == 2
                    message, = (message for message in captured[result["planned"][-1]]["messages"]
                                if message.get("role") == "tool")
                    assert message["tool_call_id"] == "crash-parent-call"
                    assert json.loads(message["content"]) == parent_payload
                assert "calls" not in parent_payload
                details = read_program_calls(storage.root(identity["session_id"], thread_id=identity["thread_id"]),
                                             parent_result.payload["artifact"]["calls"])
                assert len(details) == 7
                settings_calls = [call for call in details
                                  if call["target"] == "apply_settings"]
                (settings_call,) = settings_calls
                receipt = settings_call["receipt"]
                relevant_phase = "programmatic.settings.before_commit" if window == "before_commit" else "programmatic.settings.accepted"
                phase_event, = [event for event in replay.control.events
                                if event["phase"] == relevant_phase
                                and event.get("details", {}).get("session_id") == identity["session_id"]
                                and event.get("details", {}).get("thread_id") == identity["thread_id"]]
                assert receipt["operation_id"] == phase_event["operation_id"]
                assert receipt["state"] == ("unknown" if window == "before_commit" else "active")
                assert settings_call["status"] == ("error" if window == "before_commit" else "success")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)
    finally:
        close_gateway_process(gateway)
