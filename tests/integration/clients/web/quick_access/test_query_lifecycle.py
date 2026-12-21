from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import source_workbench_assets
from tests.support.paths import chromium_temporary_environment
from tests.support.processes.gateway import close_gateway_process, start_gateway_process
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_test_workspace,
)


@pytest.mark.asyncio
async def test_query_branches_cancel_expire_and_retry_only_their_selected_owner(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
    search_gateway_port: int,
) -> None:
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    if not chromium:
        pytest.fail("查询生命周期验收需要 Chromium")
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    prepared = os.getenv("BACKYARD_SOURCE_WEB_ASSETS")
    assets = source_workbench_assets(request, prepared)
    with (assets / "out/main.js").open("rb") as main:
        fingerprint = hashlib.file_digest(main, "sha256").hexdigest()
    (context.artifacts_dir / "assets.json").write_text(json.dumps({
        "assets": str(assets), "main_sha256": fingerprint, "prepared": bool(prepared),
    }) + "\n", encoding="utf-8")
    root = Path(integration_workspace_root_path)
    template = context.project_root / "tests/fixtures/workspaces/default_test_workspace"
    workspaces = [prepare_test_workspace(workspace_root=root / name, template_root=template, template_items=())
                  for name in ("A", "B", "C")]
    for target in workspaces:
        install_test_workspace_config(workspace_root=target, config_path=Path(integration_workspace_config_path),
                                      schema_path=root / ".bkyd/workspace_schema.jsonc")
        for filename in ("branchscope-file.txt", "streamdiagnostic-file.txt"):
            (target / filename).write_text(target.name + " query lifecycle\n", encoding="utf-8")
        for directory in ("src", "tests"):
            (target / directory).mkdir()
            (target / directory / "typingprobe.ts").write_text("export const typingprobe = true;\n", encoding="utf-8")
    for index in range(55):
        (workspaces[0] / f"latencyprobe-{index:03d}.txt").write_text(f"LATENCY FILE {index:03d}\n", encoding="utf-8")
    (workspaces[1] / "latencyprobe-sibling.txt").write_text("LATENCY SIBLING B\n", encoding="utf-8")
    for name, content in {
        "split-seed-a.txt": "SPLIT SEED A\n", "split-seed-b.txt": "SPLIT SEED B\n",
        **{f"late-open-{action}.txt": f"LATE OPEN {action}\nlocation target\n" for action in ("focus", "identity", "closed-group")},
    }.items():
        (workspaces[0] / name).write_text(content, encoding="utf-8")
    gateway = start_gateway_process(
        workspace_root=workspaces[0], default_backend_url=None, port=search_gateway_port,
        asgi_app="tests.integration.clients.web.quick_access.query_gateway_fixture:app",
        backyard_home=context.backyard_home_for_node(request.node.nodeid), artifacts_dir=context.artifacts_dir / "gateway",
        extra_env={"BACKYARD_WEB_ASSETS": str(assets), "LITELLM_LOCAL_MODEL_COST_MAP": "true"},
    )
    result_path = context.artifacts_dir / "query-lifecycle.json"
    command = ["node", "tests/integration/clients/web/quick_access/query_lifecycle.mjs"]
    try:
        with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
            completed = await asyncio.to_thread(
                subprocess.run, command, cwd=context.project_root,
                env={**os.environ, **temporary, "BACKYARD_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}",
                     "BACKYARD_BROWSER_RESULT_PATH": str(result_path), "BACKYARD_QUERY_WORKSPACE_A": str(workspaces[0]),
                     "BACKYARD_QUERY_WORKSPACE_B": str(workspaces[1]),
                     "BACKYARD_QUERY_WORKSPACE_C": str(workspaces[2]), "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium},
                capture_output=True, text=True, timeout=240, check=False,
            )
        (context.artifacts_dir / "browser.stdout.raw").write_text(completed.stdout)
        (context.artifacts_dir / "browser.stderr.raw").write_text(completed.stderr)
        (context.artifacts_dir / "browser-process.json").write_text(json.dumps({"command": command, "exit_code": completed.returncode}) + "\n")
        assert completed.returncode == 0, f"{completed.stdout}\n{completed.stderr}\n{result_path}"
        receipt = json.loads(result_path.read_text())
        assert receipt["onlySelectedOwners"] is True
        assert receipt["typingCoalescesAndReusesRoots"] is True
        assert receipt["disconnectPreservesRequestIdentity"] is True
        assert receipt["serverBudget"] is True
        assert receipt["cancelledQueueAndLateResponses"] is True
        assert receipt["timeoutKeepsOtherBranches"] is True
        assert receipt["allFailuresRemainFailures"] is True
        assert receipt["retryOnlyFailedBranch"] is True
        assert receipt["offlineHasNoBusinessQuery"] is True
        assert receipt["identityRevokesCandidates"] is True
        assert receipt["continuationRecovery"]["sameCursorRetry"] is True
        assert receipt["continuationRecovery"]["staleCursorRequery"] is True
        assert receipt["navigationCursorRecovery"]["requeryFromFirstPage"] is True
        assert len(receipt["secondaryInput"]) == 9
        assert len(receipt["acceptedActions"]) == 3
        assert len(receipt["normalLatency"]["samples"]) == 21
        assert len(receipt["normalLatency"]["opens"]) == 6
        assert receipt["pageErrors"] == []
        assert receipt["forbiddenWrites"] == []
        for index in range(55):
            assert (workspaces[0] / f"latencyprobe-{index:03d}.txt").read_text(encoding="utf-8") == f"LATENCY FILE {index:03d}\n"
    finally:
        close_gateway_process(gateway)
