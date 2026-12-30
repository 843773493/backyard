"""手工 SSE 设置编排在三个提交窗口强退后的真实重开对账。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import psutil
import pytest
from backyard_process_runtime import bounded_command_args

from app.domain.itemized.identity.tool_call_identity import provider_tool_call_id
from app.services.infrastructure.rollout_context.store import RolloutContextStore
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
@pytest.mark.parametrize("window", tuple(PHASES), ids=tuple(PHASES))
def test_programmatic_settings_crash_reconciles_without_replay(
    request: pytest.FixtureRequest,
    chat_backend: tuple[str, Path, object],
    chat_backend_backyard_home: Path,
    chat_loop_web_assets: Path,
    window: str,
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
                psutil.Process(backend_pid).kill()
                control_request(address, {"action": "release_match", "barrier_id": barrier_id})
                stopped = control_request(address, {
                    "action": "process", "name": "chat_backend", "operation": "stop",
                })
                assert stopped["pid"] == backend_pid
                status = control_request(address, {
                    "action": "process", "name": "chat_backend", "operation": "start",
                })
                assert status["port"] == int(backend_url.rsplit(":", 1)[1])
                restart_path.write_text(json.dumps(status), encoding="utf-8")
                stdout, stderr = process.communicate(timeout=220)
                (artifact_root / "browser.stdout.raw").write_bytes(stdout)
                (artifact_root / "browser.stderr.raw").write_bytes(stderr)
                (artifact_root / "browser-process.json").write_text(
                    json.dumps({"command": command, "exit_code": process.returncode,
                                "killed_backend_pid": backend_pid, "restarted_backend_pid": status["pid"]}, indent=2),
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
                            and event.get("details", {}).get("thread_id") == identity["thread_id"]]) == 7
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
                assert len(parent_results) == 1
                parent_result = parent_results[0]
                assert parent_result.payload["tool_outcome"] == "unknown"
                parent_payload = json.loads(parent_result.payload["content"])
                assert parent_payload["status"] == "unknown"
                assert len(parent_payload["calls"]) == 7
                settings_calls = [call for call in parent_payload["calls"]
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
                assert settings_call["status"] == ("unknown" if window == "before_commit" else "succeeded")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)
    finally:
        close_gateway_process(gateway)
