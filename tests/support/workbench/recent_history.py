"""Web 和 Electron 最近历史、缓存清理共用的数据前提与断言。"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import httpx
import pytest

from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.support.api_helpers import with_message_run_operation_id
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import close_gateway_process, start_gateway_process
from tests.support.workbench.metadata import (
    metadata_data,
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)


@pytest.fixture(autouse=True)
def metadata_web_assets(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    prepared = os.getenv("BACKYARD_HISTORY_WEB_ASSETS")
    assets = source_workbench_assets(request, prepared)
    assert (assets / "version.json").is_file(), assets
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(assets))


@pytest.fixture
async def history_cache_case(
    request: pytest.FixtureRequest,
    browser_backend: tuple[str, Path, ModelStreamReplay],
) -> AsyncIterator[tuple[httpx.AsyncClient, TestRunContext, ModelStreamReplay]]:
    backend_url, workspace, replay = browser_backend
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    gateway = start_gateway_process(
        workspace_root=workspace, default_backend_url=backend_url,
        port=integration_ports_for_file(Path(request.node.path)).port(20),
        artifacts_dir=context.artifacts_dir / "cache-gateway",
    )
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{gateway.port}",
                                    headers={"X-Local-Token": "local-dev-token"}, timeout=60) as client:
            yield client, context, replay
    finally:
        close_gateway_process(gateway)


@dataclass(frozen=True)
class RecentHistoryCase:
    context: TestRunContext
    gateway_url: str
    workspace: Path
    other: Path
    replacement: Path
    provider: ModelStreamReplay


@pytest.fixture
def recent_history_case(
    request: pytest.FixtureRequest,
    metadata_case: tuple[httpx.AsyncClient, TestRunContext, Path, ModelStreamReplay],
) -> RecentHistoryCase:
    client, context, workspace, provider = metadata_case
    (workspace / "history.txt").write_text("A history file", encoding="utf-8")
    (workspace / "AGENTS.md").write_text("A history source", encoding="utf-8")
    workspaces = [prepare_default_test_workspace(
        workspace_root=context.workspace_root / context.run_root.name / context.runtime_root_for_node(request.node.nodeid).name / name,
        template_root=context.project_root / "tests/fixtures/workspaces/default_test_workspace", fresh_identity=True,
    ) for name in ("history-B", "history-C")]
    for target in workspaces:
        install_test_workspace_config(workspace_root=target, config_path=workspace / ".bkyd/workspace.jsonc",
                                      schema_path=context.project_root / "configs/workspace_schema.jsonc")
    return RecentHistoryCase(context, str(client.base_url).rstrip("/"), workspace, *workspaces, provider)


def assert_recent_history_result(output: Path, case: RecentHistoryCase) -> dict:
    result = json.loads(output.read_text())
    assert result["phase"] == "complete" and result["pageErrors"] == []
    assert result["restoredClosedHistory"] and result["reopenDeduplicated"] and result["removedHistoryOnly"]
    assert result["draftRestored"] and result["businessPreserved"] and result["scopedOwners"]
    assert [item["mode"] for item in result["recovery"]] == ["unknown-version", "missing-owner", "broken-json"]
    assert all(item["retainedAcrossReload"] and item["displayOnlyRemoval"] and item["targetReads"] == 0
               for item in result["recovery"])
    assert result["searches"] and all(item["phase"] == "original-input-memory-and-command-history" for item in result["searches"])
    assert result["executions"] == []
    assert [item["preserve"] for item in result["inputMemory"]] == [True, False]
    assert all(item["defaultRestored"] == item["commandRestored"] == item["textRestored"] == item["preserve"]
               for item in result["inputMemory"])
    assert result["commandHistory"]["restoredAfterRestart"] and result["commandHistory"]["displayOnlyRemoval"]
    assert result["credentialRecovery"]["rejectedBeforeBusinessReads"] and result["credentialRecovery"]["freshReopen"]
    assert result["credentialRecovery"]["failedHistoryRemoved"]
    assert result["storedIdentity"] == {"tokenStored": False, "transportEndpointStored": False}
    assert result["routeRecovery"]["rejectedWithoutBusinessReads"] and result["routeRecovery"]["reopenedOriginalDraft"]
    assert result["routeRecovery"]["failedHistoryRemoved"]
    assert result["routeRecovery"]["replacement"]["workspaceId"] != result["routeRecovery"]["previous"]["workspaceId"]
    assert result["routeRecovery"]["relocated"]["workspaceId"] == result["routeRecovery"]["previous"]["workspaceId"]
    assert (case.workspace / "history.txt").read_text(encoding="utf-8") == "A history file"
    with case.provider.control._condition:
        calls = {key: count for key, count in case.provider.control._counters.items() if key.startswith("model_call/")}
    assert calls == {}, "浏览历史和编辑草稿不得触发模型调用"
    return result


@dataclass(frozen=True)
class ThreadCacheCleanupCase:
    context: TestRunContext
    gateway_url: str
    provider: ModelStreamReplay
    recovery_file: Path
    root_uri: str
    threads: list[dict[str, str]]


@pytest.fixture
async def cache_cleanup_case(
    request: pytest.FixtureRequest,
    history_cache_case: tuple[httpx.AsyncClient, TestRunContext, ModelStreamReplay],
    browser_backend: tuple[str, Path, ModelStreamReplay],
) -> ThreadCacheCleanupCase:
    client, context, provider = history_cache_case
    health = await metadata_data(client, "/api/gateway/health")
    targets = await metadata_data(client, "/api/gateway/workspaces")
    owner = targets["active_workspace"]
    assert owner["gateway_id"] == health["gateway_id"]
    client.headers.update({"X-Backyard-Target-Gateway-Id": owner["gateway_id"],
                           "X-Backyard-Workspace-Id": owner["workspace_id"]})
    roots = await metadata_data(client, "/api/v1/workspace/files/roots")
    recovery_file = browser_backend[1] / "cache-protected.txt"
    recovery_file.write_text("原始磁盘正文\n", encoding="utf-8")
    endpoint = integration_ports_for_file(Path(request.node.path)).port(10)
    identities: list[dict[str, str]] = []
    for label in ("A", "B"):
        response = await client.post("/api/v1/sessions", json={"title": f"缓存清理 {label}"})
        assert response.status_code == 200, response.text
        created = response.json()["data"]
        session_id, thread_id = created["session_id"], created["thread_id"]
        answer = f"缓存助手 {label} 的真实历史正文"
        cassette = build_cassette(asset_id=f"history-cache-{label.lower()}", model="e2e-stub-model",
            url=f"http://127.0.0.1:{endpoint}/v1/chat/completions",
            frames=chat_completion_frames(response_id=f"history-cache-{label}", model="e2e-stub-model",
                deltas=[{"role": "assistant", "content": answer}], finish_reason="stop"))
        provider.control.plan_model_calls(session_id, thread_id,
            cast(list[dict[str, object]], cassette.raw["interactions"]))
        accepted = await client.post(f"/api/v1/sessions/{session_id}/threads/{thread_id}/messages",
                                     json=with_message_run_operation_id({"message": {"content": f"缓存用户 {label}"}, "run": {}}))
        assert accepted.status_code == 200, accepted.text
        job_id = accepted.json()["data"]["job_id"]
        async with asyncio.timeout(45):
            while True:
                job = await metadata_data(client, f"/api/v1/jobs/{job_id}")
                assert job["status"] not in {"failed", "cancelled", "timed_out", "execution_lost"}, job
                if job["status"] == "completed":
                    break
                await asyncio.sleep(0.1)
        identities.append({**owner, "session_id": session_id, "thread_id": thread_id, "answer": answer})
    return ThreadCacheCleanupCase(context, str(client.base_url).rstrip("/"), provider,
                                  recovery_file, roots["workspace_uri"], identities)


def assert_deleted_history_result(output: Path, case: ThreadCacheCleanupCase) -> dict:
    result = json.loads(output.read_text())
    assert result["phase"] == "complete" and result["pageErrors"] == []
    assert all(result[key] for key in ("oldTargetRejected", "oldCacheRemoved", "sameNameNotOpened", "historyRemovalOnly",
                                      "survivorPreserved", "removalRestored"))
    assert result["deleteReceipt"]["state"] == "committed" and result["deleteReceipt"]["settlement"] == "settled"
    assert len(result["writes"]) == 1 and result["executions"] == []
    with case.provider.control._condition:
        calls = [count for key, count in case.provider.control._counters.items() if key.startswith("model_call/")]
    assert sorted(calls) == [1, 1], "历史拒绝及移除不能重新执行消息"
    assert case.recovery_file.read_text(encoding="utf-8") == "原始磁盘正文\n"
    return result


def assert_cache_cleanup_result(output: Path, case: ThreadCacheCleanupCase) -> dict:
    result = json.loads(output.read_text())
    assert result["phase"] == "complete" and result["pageErrors"] == []
    assert all(result[key] for key in ("commandDiscoverable", "cancelPreserved", "capturedOwnerCleared",
                                      "otherThreadPreserved", "draftsRestored", "settingsRestored", "historyRebuilt"))
    assert result["forbiddenWrites"] == []
    assert all(result[key] for key in ("automaticLocalHistory", "manualLocalHistory", "timelineOwnerPreserved",
                                      "localHistoryPreserved", "dirtyBackupRestored", "splitViewsRestored"))
    assert result["backupCorruption"]["rejectedAndPreserved"]
    assert result["backupCorruption"]["recoveredAfterRepair"]
    assert result["historyCorruption"]["rejectedAndPreserved"]
    assert result["historyCorruption"]["recoveredAfterRepair"]
    assert case.recovery_file.read_text(encoding="utf-8").startswith("已保存的历史正文\n")
    assert "尚未保存的正文" not in case.recovery_file.read_text(encoding="utf-8")
    with case.provider.control._condition:
        calls = [count for key, count in case.provider.control._counters.items() if key.startswith("model_call/")]
    assert sorted(calls) == [1, 1], "清理、打开和恢复不得新增模型调用"
    return result
