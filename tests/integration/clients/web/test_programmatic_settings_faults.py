"""通过真实 Workbench 手工 SSE 验收设置编排的拒绝与放弃路径。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from backyard_process_runtime import bounded_command_args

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
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import close_gateway_process, start_gateway_process


@pytest.mark.parametrize(
    "chat_backend",
    [pytest.param({"assisted_settings": True}, id="manual-sse-faults")],
    indirect=True,
    scope="module",
)
async def test_programmatic_settings_fault_branches(
    request: pytest.FixtureRequest,
    chat_backend: tuple[str, Path, object],
    chat_backend_backyard_home: Path,
    chat_loop_web_assets: Path,
) -> None:
    backend_url, workspace, replay = chat_backend
    test_file = Path(request.node.path)
    run = TestRunContext.from_test_file(test_file).prepare()
    ports = integration_ports_for_file(test_file)
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "需要真实 Chromium"
    gateway = start_gateway_process(
        workspace_root=workspace,
        default_backend_url=backend_url,
        port=ports.port(20),
        backyard_home=chat_backend_backyard_home,
        artifacts_dir=run.artifacts_dir / "gateway",
        extra_env={"BACKYARD_WEB_ASSETS": str(chat_loop_web_assets)},
    )
    command = [
        *bounded_command_args(run.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "235", "--",
        "bun", "tests/integration/clients/web/programmatic_settings_faults.mjs",
    ]
    try:
        with chromium_temporary_environment(run.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
            completed = await asyncio.to_thread(
                subprocess.run,
                command,
                cwd=run.project_root,
                capture_output=True,
                text=True,
                timeout=250,
                check=False,
                env={
                    **os.environ,
                    **temporary,
                    **replay.environment,
                    "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                    "BACKYARD_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}",
                    "BACKYARD_BROWSER_MODEL_ENDPOINT": f"http://127.0.0.1:{ports.port(10)}/v1/chat/completions",
                    "BACKYARD_BROWSER_CDP_PORT": str(ports.port(22)),
                    "BACKYARD_BROWSER_ARTIFACT_ROOT": str(run.artifacts_dir),
                },
            )
    finally:
        await asyncio.to_thread(close_gateway_process, gateway)

    (run.artifacts_dir / "browser.stdout.raw").write_text(completed.stdout, encoding="utf-8")
    (run.artifacts_dir / "browser.stderr.raw").write_text(completed.stderr, encoding="utf-8")
    (run.artifacts_dir / "browser-process.json").write_text(
        json.dumps({"command": command, "exit_code": completed.returncode}, indent=2), encoding="utf-8",
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    evidence = json.loads((run.artifacts_dir / "browser-result.json").read_text(encoding="utf-8"))
    records = {
        record["identity"]["model_call_id"]: record["request"]
        for path in replay.artifacts.glob("*.json")
        if (record := json.loads(path.read_text(encoding="utf-8")))['identity']["session_id"] in evidence["sessions"]
    }
    assert set(records) == set(evidence["planned"])
    assert evidence["mode"] == "handwritten-sse"
    assert evidence["model_calls"] == len(evidence["planned"])
    assert evidence["cases"] == ["diff-abandoned", "stale-revision", "expired-preview", "cross-execution", "source-conflict", "permission-revoked", "response-lost-after-save", "delayed-next-job"]
    assert len(records) == 19
    assert all(records[call]["model"] == "browser-chat-tool-loop-stub" for call in evidence["planned"][:-1])
    assert records[evidence["planned"][-1]]["model"] == "browser-chat-next-job"
    replies = [json.loads(next(message["content"] for message in reversed(records[call]["messages"]) if message["role"] == "tool"))
               for call in evidence["planned"][1::2]]
    assert len(replies) == 9
    abandoned, stale, expired, preview, cross, conflict, revoked, response_lost, delayed = replies
    assert abandoned["return_value"]["state"] == "abandoned"
    assert not any(call.get("target") == "apply_settings" for call in abandoned["calls"])
    assert stale["return_value"]["result"]["reason"] == "draft_revision_conflict"
    assert preview["status"] == "completed" and preview["return_value"]
    for result in (expired, cross, conflict, revoked):
        assert result["status"] == "partial"
        assert result["calls"][-1]["target"] == "apply_settings"
        assert result["calls"][-1]["status"] != "succeeded"
    assert conflict["return_value"]["result"]["reason"] == "source_baseline_conflict"
    assert "禁用" in revoked["calls"][-1]["error"]
    assert all(row["status"] == "succeeded" for row in revoked["calls"][:-1])
    assert expired["return_value"]["result"]["reason"] == "preview_invalid"
    assert cross["return_value"]["result"]["reason"] == "preview_invalid"
    assert delayed["status"] == "completed"
    assert delayed["return_value"]["commit"]["state"] == "active"
    assert delayed["return_value"]["activation_conditions"]["current_execution_unchanged"] is True
    assert response_lost["status"] == "completed"
    receipt = response_lost["return_value"]["result"]
    assert receipt["state"] == "active" and receipt["saved"] is True
    assert receipt["operation_id"] == evidence["response_lost_after_save"]["operation_id"]
    assert sum(event["phase"] == "programmatic.settings.before_commit"
               and event["operation_id"] == receipt["operation_id"] for event in replay.control.events) == 1
