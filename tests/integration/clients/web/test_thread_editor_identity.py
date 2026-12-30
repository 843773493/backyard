from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - pytest 显式注册共享 fixture
)
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import close_gateway_process, start_gateway_process
from tests.support.processes.workspace import TEST_LOCAL_CONTROL_TOKEN


async def _seed_real_recovery_failure(gateway_port: int, workspace_root: Path) -> dict[str, str]:
    base_url = f"http://127.0.0.1:{gateway_port}"
    async with httpx.AsyncClient(
        base_url=base_url, headers={"X-Local-Token": TEST_LOCAL_CONTROL_TOKEN}, timeout=30,
    ) as client:
        deadline = asyncio.get_running_loop().time() + 60
        while True:
            workspace_response = await client.get("/api/v1/workspace")
            if workspace_response.status_code == 200:
                workspace_response.raise_for_status()
                break
            body = workspace_response.json()
            if workspace_response.status_code != 503:
                workspace_response.raise_for_status()
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError(f"隔离 Workspace backend 在 60 秒内未就绪: {body}")
            await asyncio.sleep(0.25)
        health = (await client.get("/api/gateway/health")).raise_for_status().json()["data"]
        registry = (await client.get("/api/gateway/workspaces")).raise_for_status().json()["data"]
        active = registry["active_workspace"]
        headers = {
            "X-Backyard-Workspace-Id": active["workspace_id"],
            "X-Backyard-Target-Gateway-Id": health["gateway_id"],
        }
        session = (await client.post(
            "/api/v1/sessions", headers=headers, json={"title": "真实 Thread 恢复故障验收", "agent_id": "default"},
        )).raise_for_status().json()["data"]
        main = (await client.get(f"/api/v1/sessions/{session['session_id']}/main-thread", headers=headers))\
            .raise_for_status().json()["data"]
        # 通过真实 bootstrap owner 物化空 Rollout，确保损坏的是受支持初始化的 SQLite。
        bootstrap = await client.get(
            f"/api/v1/sessions/{session['session_id']}/bootstrap",
            headers=headers, params={"thread_id": main["thread_id"]},
        )
        bootstrap.raise_for_status()

    from app.core.path_utils import get_session_path_resolver

    node = get_session_path_resolver(workspace_root / ".bkyd" / "sessions").resolve_thread_node(
        session["session_id"], main["thread_id"],
    )
    index = node / "rollout" / "index.sqlite"
    return {
        "gatewayId": health["gateway_id"], "workspaceId": active["workspace_id"],
        "sessionId": session["session_id"], "threadId": main["thread_id"],
        "rolloutIndexPath": str(index),
    }


def _initialize_stopped_empty_rollout(owner: dict[str, str], workspace_root: Path) -> Path:
    from app.services.infrastructure.rollout_context.activation.schema import (
        create_resource_activation_schema,
    )
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )

    storage = RolloutStorage(
        workspace_root / ".bkyd" / "sessions",
        fork_recovery=lambda *_args: None,
        initialize_activation=create_resource_activation_schema,
    )
    storage.initialize(owner["sessionId"], thread_id=owner["threadId"])
    return storage.index_path(owner["sessionId"], thread_id=owner["threadId"])


def _backup_stopped_rollout(index: Path, artifacts: Path) -> dict[str, str | None]:
    if not index.is_file():
        raise AssertionError(f"停机后缺少真实 Rollout 索引: {index}")
    with sqlite3.connect(f"file:{index}?mode=ro", uri=True) as connection:
        if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise AssertionError(f"停机后的 Rollout 索引不完整: {index}")
    backups: dict[str, str | None] = {}
    for suffix in ("", "-wal", "-shm"):
        source = Path(f"{index}{suffix}")
        destination = artifacts / f"real-recovery-rollout-index.sqlite{suffix}"
        if source.is_file():
            shutil.copyfile(source, destination)
            backups[suffix or "index"] = str(destination)
        else:
            backups[suffix or "index"] = None
    return backups


@pytest.fixture
def thread_identity_gateway_port(request: pytest.FixtureRequest) -> Iterator[int]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    port = integration_ports_for_file(Path(request.node.path)).port(20)
    (context.artifacts_dir / "port-allocation.json").write_text(
        json.dumps({"gateway": port}) + "\n", encoding="utf-8",
    )
    yield port


@pytest.mark.asyncio
async def test_thread_editor_stable_owner_and_restore(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
    thread_identity_gateway_port: int,
    web_workbench_assets: Path,
) -> None:
    del integration_workspace_config_path  # fixture 在 Gateway 启动前安装隔离工作区配置。
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    if not chromium:
        pytest.fail("Thread 编辑器身份验收需要 Chromium")
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    result_path = context.artifacts_dir / "thread-editor-result.json"
    screenshot_path = context.artifacts_dir / "thread-editor-failure.png"
    gateway = start_gateway_process(
        workspace_root=Path(integration_workspace_root_path), default_backend_url=None,
        port=thread_identity_gateway_port,
        backyard_home=context.backyard_home_for_node(request.node.nodeid),
        artifacts_dir=context.artifacts_dir / "gateway",
        # 本场景不调用 Provider，不让在线模型目录刷新阻塞编辑器身份验收。
        extra_env={"BACKYARD_WEB_ASSETS": str(web_workbench_assets), "LITELLM_LOCAL_MODEL_COST_MAP": "true"},
    )
    try:
        owner = await _seed_real_recovery_failure(gateway.port, Path(integration_workspace_root_path))
        close_gateway_process(gateway)
        index = _initialize_stopped_empty_rollout(owner, Path(integration_workspace_root_path))
        owner["rolloutIndexPath"] = str(index)
        owner["rolloutBackup"] = _backup_stopped_rollout(index, context.artifacts_dir)
        with sqlite3.connect(Path(integration_workspace_root_path) / ".bkyd/state/workspace.sqlite") as connection:
            connection.execute(
                "INSERT INTO thread_recovery_candidates(session_id, thread_id) VALUES (?, ?)",
                (owner["sessionId"], owner["threadId"]),
            )
        for suffix in ("-wal", "-shm"):
            Path(f"{index}{suffix}").unlink(missing_ok=True)
        index.write_bytes("真实恢复故障验收：损坏的 Rollout SQLite 索引".encode())
        gateway = start_gateway_process(
            workspace_root=Path(integration_workspace_root_path), default_backend_url=None,
            port=thread_identity_gateway_port,
            backyard_home=context.backyard_home_for_node(request.node.nodeid),
            artifacts_dir=context.artifacts_dir / "gateway-restarted-after-real-thread-fault",
            extra_env={"BACKYARD_WEB_ASSETS": str(web_workbench_assets), "LITELLM_LOCAL_MODEL_COST_MAP": "true"},
        )
        command = ["bun", "tests/integration/clients/web/thread_editor_identity.mjs"]
        with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
            result = await asyncio.to_thread(
                subprocess.run, command, cwd=context.project_root,
                env={**os.environ, **temporary,
                     "BACKYARD_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}",
                     "BACKYARD_BROWSER_RESULT_PATH": str(result_path),
                     "BACKYARD_BROWSER_SCREENSHOT_PATH": str(screenshot_path),
                     "BACKYARD_BROWSER_SEEDED_OWNER": json.dumps(owner),
                     "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium},
                capture_output=True, text=True, timeout=150, check=False,
            )
        (context.artifacts_dir / "browser.stdout.raw").write_text(result.stdout)
        (context.artifacts_dir / "browser.stderr.raw").write_text(result.stderr)
        (context.artifacts_dir / "browser-process.json").write_text(json.dumps({
            "command": command, "exit_code": result.returncode,
        }) + "\n")
        assert result.returncode == 0, f"{result.stdout}\n{result.stderr}\n{result_path}"
        receipt = json.loads(result_path.read_text())
        assert receipt["realBackendRecoveryFailure"]["status"] == 503
        assert receipt["realBackendRecoveryFailure"]["stage"] == "prepare"
        assert receipt["realBackendRecoveryFailure"]["retryRequests"] == 1
        assert receipt["realRecoveryComposerAvailableMs"] <= 2000
        assert receipt["secondClientComposerAvailableMs"] <= 2000
        assert receipt["realRecoveryWarmReads"]["warmCount"] == 20
        assert receipt["secondWorkbenchObservedSameRealFailure"] is True
        assert receipt["secondClientThreadAvailable"] is True
        assert receipt["stableOpenDeduplicated"] is True
        assert receipt["splitAndReloadPreserved"] is True
        assert receipt["unavailableRecordsPreserved"] is True
        assert receipt["removalPreservedSessionAndDraft"] is True
        assert receipt["unknownGatewayRejected"] is True
        assert receipt["ambiguousRouteRejected"] is True
        assert receipt["pageErrors"] == []
    finally:
        close_gateway_process(gateway)
