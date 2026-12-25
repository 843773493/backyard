"""会话管理经过真实 Gateway、Workbench 原命令及目录 outbox。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

import commentjson
import httpx
import pytest
from backyard_process_runtime import bounded_command_args

from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import source_workbench_assets
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.api_helpers import with_message_run_operation_id
from tests.support.api_waiters import wait_for_job_done
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.paths import chromium_temporary_environment
from tests.support.workbench.metadata import (
    metadata_case as metadata_case,  # noqa: PLC0414
)


@pytest.fixture(autouse=True)
def session_action_web_assets(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    prepared = os.getenv("BACKYARD_SOURCE_WEB_ASSETS")
    assets = source_workbench_assets(request, prepared)
    assert (assets / "version.json").is_file(), assets
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(assets))


async def _session_actions_browser(
    request: pytest.FixtureRequest, client: httpx.AsyncClient, context: TestRunContext,
    *, naming_session: str = "",
) -> dict[str, object]:
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "会话管理验收需要 Chromium"
    result_path = context.artifacts_dir / "session-actions.json"
    command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "180", "--",
               "node", "tests/integration/clients/web/quick_access/session_actions.mjs"]
    with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
        completed = await asyncio.to_thread(subprocess.run, command, cwd=context.project_root,
            env={**os.environ, **temporary, "BACKYARD_BROWSER_BASE_URL": str(client.base_url).rstrip("/"),
                 "BACKYARD_BROWSER_RESULT_PATH": str(result_path), "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                 "BACKYARD_TEST_NAMING_SESSION": naming_session},
            capture_output=True, text=True, timeout=195, check=False)
    (context.artifacts_dir / "browser.stdout.raw").write_text(completed.stdout, encoding="utf-8")
    (context.artifacts_dir / "browser.stderr.raw").write_text(completed.stderr, encoding="utf-8")
    (context.artifacts_dir / "browser-process.json").write_text(json.dumps({
        "command": command, "exit_code": completed.returncode,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    assert completed.returncode == 0, completed.stdout + completed.stderr
    result = json.loads(result_path.read_text())
    assert result["phase"] == "complete" and result["pageErrors"] == []
    return result


async def test_session_management_uses_original_dialog_confirmation_and_outbox(
    request: pytest.FixtureRequest,
    metadata_case: tuple[httpx.AsyncClient, TestRunContext, Path, ModelStreamReplay],
) -> None:
    client, context, _, replay = metadata_case
    result = await _session_actions_browser(request, client, context)
    assert all(result[name] for name in ["unopenedRename", "originalMenu", "selectionCancel", "deleteCancel", "deleted"])
    assert result["forbiddenWrites"] == []
    with replay.control._condition:
        calls = {key: count for key, count in replay.control._counters.items() if key.startswith("model_call/")}
    assert calls == {}, "查找、重命名及删除会话不能启动模型执行"


@pytest.mark.parametrize("metadata_case", [{
    "gateway_app": "tests.support.e2e_control.gateway_app:app", "name_suggestions": True,
}], indirect=True)
async def test_model_name_suggestion_preserves_draft_and_saves_user_edit(
    request: pytest.FixtureRequest,
    metadata_case: tuple[httpx.AsyncClient, TestRunContext, Path, ModelStreamReplay],
) -> None:
    client, context, workspace, replay = metadata_case
    async with asyncio.timeout(30):
        while True:
            readiness = await client.get("/api/v1/workspace")
            detail = readiness.json().get("detail")
            if readiness.status_code != 503 or not isinstance(detail, dict) or detail.get("code") != "workspace_starting":
                readiness.raise_for_status()
                break
            await asyncio.sleep(0.05)
    created = (await client.post("/api/v1/sessions", json={"title": "命名建议验收"})).raise_for_status().json()["data"]
    session, thread = created["session_id"], created["thread_id"]
    configuration = commentjson.loads((workspace / ".bkyd/workspace.jsonc").read_text(encoding="utf-8"))
    model = configuration["settings"]["workspace"]["llm"]["providers"]["primary"]["models"]["default"]["model"]
    endpoint = configuration["profiles"]["provider.primary"]["settings"]["model_options"]["endpoint"]
    def interaction(index: int, reply: str) -> dict[str, object]:
        return build_cassette(
            asset_id=f"session-name-{index}", model=model, url=endpoint + "/chat/completions",
            frames=chat_completion_frames(response_id=f"chatcmpl-session-name-{index}", model=model,
                deltas=({"role": "assistant", "content": reply},), finish_reason="stop"),
        ).raw["interactions"][0]

    calls = replay.control.plan_model_calls(session, thread, [interaction(0, "已记录。")])
    sent = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": "请检查命名建议保留草稿的行为。"}, "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    sent.raise_for_status()
    accepted = sent.json()["data"]
    async with asyncio.timeout(30):
        while accepted["job_id"] is None:
            receipt = await client.get(f"/api/v1/sessions/{session}/threads/{thread}/message-submissions/{accepted['operation_id']}")
            accepted = receipt.raise_for_status().json()["data"]["accepted"]
            if accepted["job_id"] is None:
                await asyncio.sleep(0.1)
    await wait_for_job_done(client, accepted["job_id"])
    calls.extend(replay.control.plan_model_calls(session, thread, [interaction(1, "中" * 21), interaction(2, "模型建议标题")]))
    result = await _session_actions_browser(request, client, context, naming_session=session)
    assert result["suggestionStatuses"] == [409, 200]
    assert result["savedName"] == "用户" + "a" * 36
    assert {path.stem for path in replay.artifacts.glob("*.json")} == set(calls)
