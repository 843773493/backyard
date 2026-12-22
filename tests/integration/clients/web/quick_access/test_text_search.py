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
from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.paths import chromium_temporary_environment
from tests.support.processes.gateway import close_gateway_process, start_gateway_process
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)


@pytest.mark.asyncio
async def test_original_quick_text_search_and_view_keep_business_scope(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
    search_gateway_port: int,
) -> None:
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    if not chromium:
        pytest.fail("快速文本搜索验收需要 Chromium")
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    prepared = os.getenv("BACKYARD_TEXT_SEARCH_WEB_ASSETS")
    assets = source_workbench_assets(request, prepared)
    with (assets / "out/main.js").open("rb") as main:
        fingerprint = hashlib.file_digest(main, "sha256").hexdigest()
    (context.artifacts_dir / "assets.json").write_text(json.dumps({
        "assets": str(assets), "main_sha256": fingerprint, "prepared": bool(prepared),
    }) + "\n", encoding="utf-8")
    workspaces = Path(integration_workspace_root_path)
    template = context.project_root / "tests/fixtures/workspaces/default_test_workspace"
    workspace, other, replacement = [
        prepare_default_test_workspace(workspace_root=workspaces / name, template_root=template)
        for name in ("A", "B", "C")
    ]
    # B/C 是全新工作区，稳定身份由正式注册／启动入口生成。
    (other / ".bkyd/workspace-identity.json").unlink()
    (replacement / ".bkyd/workspace-identity.json").unlink()
    for target in (workspace, other, replacement):
        install_test_workspace_config(
            workspace_root=target, config_path=Path(integration_workspace_config_path),
            schema_path=workspaces / ".bkyd/workspace_schema.jsonc",
        )
    (workspace / "quick-scope.txt").write_text("diskword quickscope\n", encoding="utf-8")
    (workspace / "watch-contract.txt").write_text("watch initial\n", encoding="utf-8")
    (other / "quick-scope.txt").write_text("foreign-disk quickscope\n", encoding="utf-8")
    (workspace / "native-host-save.txt").write_text("source A unchanged\n", encoding="utf-8")
    (other / "native-host-save.txt").write_text("source B before save\n", encoding="utf-8")
    for target, ignore_files in ((workspace, False), (other, True)):
        settings = target / ".vscode/settings.json"
        settings.parent.mkdir(exist_ok=True)
        settings.write_text(json.dumps({"search.useIgnoreFiles": ignore_files}), encoding="utf-8")
    (other / "legacy.code-search").write_text(
        "# Query: quickscope\n# Excluding: *.code-search\n# Flags: IgnoreExcludeSettings\n"
        "\n1 result - 1 file\n\nquick-scope.txt:\n  1: legacy-display-only\n",
        encoding="utf-8",
    )
    for name, scope in (("unknown", '{"version":99,"kind":"native"}'), ("broken", "{broken")):
        (other / f"{name}.code-search").write_text(
            f"# Query: malformed-history\n# BackyardScope: {scope}\n\nold results", encoding="utf-8",
        )
    (workspace / "quickdiscover-file.txt").write_text("discover A line one\nabcdef\n", encoding="utf-8")
    (other / "quickdiscover-file.txt").write_text("discover B line one\nuvwxyz\n", encoding="utf-8")
    (workspace / "mode-scope.txt").write_text("mode scope A quickmodeword\n", encoding="utf-8")
    (other / "mode-scope.txt").write_text("mode scope B quickmodeword\n", encoding="utf-8")
    (workspace / "quickdiscover-dir").mkdir()
    (workspace / "quickdiscover-dir/deep-file.txt").write_text("nested discover A\n", encoding="utf-8")
    (workspace / "symbol-origin.txt").write_text("symbol origin\n", encoding="utf-8")
    for name in ("a", "b"):
        (workspace / f"symbol-target-{name}.json").write_text(
            '{\n  "alpha": 1,\n  "beta": {"value": "owner A"}\n}\n', encoding="utf-8",
        )
    (replacement / "quick-scope.txt").write_text("replacement-C quickscope\n", encoding="utf-8")
    (workspace / "context-lines.txt").write_text("A context before\ncontextbranchonly\ncontextbranchonly\nA context after", encoding="utf-8")
    (other / "context-lines.txt").write_text("B context before\ncontextbranchonly\nB context after", encoding="utf-8")
    (workspace / ".gitignore").write_text("ignored-search.txt\n", encoding="utf-8")
    (workspace / "ignored-search.txt").write_text("hidden ignorescopeonly\n", encoding="utf-8")
    (workspace / "allowed-search.txt").write_text("visible ignorescopeonly\n", encoding="utf-8")
    partial = workspace / "partial-coverage"
    partial.mkdir()
    (partial / "readable.txt").write_text("coverage needle from a readable file\n", encoding="utf-8")
    result_path = context.artifacts_dir / "search-result.json"
    screenshot_path = context.artifacts_dir / "search-failure.png"
    gateway = start_gateway_process(
        workspace_root=workspace, default_backend_url=None, port=search_gateway_port,
        asgi_app="tests.integration.clients.web.quick_access.query_gateway_fixture:app",
        backyard_home=context.backyard_home_for_node(request.node.nodeid), artifacts_dir=context.artifacts_dir / "gateway",
        extra_env={"BACKYARD_WEB_ASSETS": str(assets), "LITELLM_LOCAL_MODEL_COST_MAP": "true"},
    )
    try:
        command = ["node", "tests/integration/clients/web/quick_access/text_search.mjs"]
        with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
            result = await asyncio.to_thread(
                subprocess.run, command, cwd=context.project_root,
                env={**os.environ, **temporary, "BACKYARD_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}",
                     "BACKYARD_BROWSER_RESULT_PATH": str(result_path), "BACKYARD_BROWSER_SCREENSHOT_PATH": str(screenshot_path),
                     "BACKYARD_SEARCH_OTHER_WORKSPACE": str(other),
                     "BACKYARD_SEARCH_WORKSPACE": str(workspace),
                     "BACKYARD_SEARCH_REPLACEMENT_WORKSPACE": str(replacement),
                     "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium},
                capture_output=True, text=True, timeout=210, check=False,
            )
        (context.artifacts_dir / "browser.stdout.raw").write_text(result.stdout)
        (context.artifacts_dir / "browser.stderr.raw").write_text(result.stderr)
        (context.artifacts_dir / "browser-process.json").write_text(json.dumps({"command": command, "exit_code": result.returncode}) + "\n")
        assert result.returncode == 0, f"{result.stdout}\n{result.stderr}\n{result_path}"
        receipt = json.loads(result_path.read_text())
        assert receipt["dirtyModelSearch"] is True
        assert receipt["viewTransferAndRerun"] is True
        assert receipt["partialCoverage"]["requestId"]
        assert receipt["movedViewRerun"] is True
        assert receipt["crossWorkspaceIsolation"] is True
        assert receipt["reverseOwnerIsolation"] is True
        assert receipt["onlyOpenIsolation"] is True
        assert receipt["defaultIgnoreRules"] is True
        assert receipt["disabledIgnoreRules"] is True
        assert receipt["editorViewScope"] is True
        assert receipt["editorSplitScopes"] is True
        assert receipt["editorSavedScope"] is True
        assert receipt["nativeProjectsRejected"] is True
        assert receipt["splitNativeSave"]["requestId"]
        assert len(receipt["workspaceSwitches"]) == 4
        assert all(sample["requestId"] for sample in receipt["workspaceSwitches"])
        assert (workspace / "native-host-save.txt").read_text(encoding="utf-8") == "source A unchanged\n"
        assert (other.with_name("B-relocated") / "native-host-save.txt").read_text(encoding="utf-8") == "source B after save\n"
        assert not (other / "native-host-save.txt").exists()
        assert not (workspace / "saved-A.code-search").exists()
        assert not list(workspaces.rglob("*.code-workspace"))
        assert receipt["editorReloadScopes"] is True
        assert receipt["editorDefinitionOwner"] is True
        assert receipt["editorLegacyScope"] is True
        assert receipt["editorInvalidScope"] is True
        assert receipt["editorDirtyContext"] is True
        assert receipt["editorAutomaticContextRerun"] is True
        assert receipt["editorDeepBackupRecovery"] is True
        assert receipt["fileWatch"]["idleContentReads"] == 0
        assert receipt["fileWatch"]["externalUpdate"] is True
        assert receipt["fileWatch"]["dirtyConflict"] is True
        assert receipt["defaultQuickAccess"]["progressive"] is True
        assert receipt["defaultQuickAccess"]["emptyHasNoQueries"] is True
        assert receipt["defaultQuickAccess"]["helpHasNoQueries"] is True
        assert receipt["defaultQuickAccess"]["helpKeepsInvocation"] is True
        assert receipt["quickNavigateHistory"]["zeroSearchRequests"] is True
        assert receipt["quickNavigateHistory"]["keyboardAccepted"] is True
        assert receipt["fileSymbolCancel"]["zeroAdditionalSearch"] is True
        assert receipt["fileSymbolCancel"]["dirtyPreserved"] is True
        assert receipt["fileSymbolAccept"]["keyboardAccepted"] is True
        assert receipt["originalTextNavigation"]["zeroSearchRequests"] is True
        assert (workspace / "symbol-origin.txt").read_text(encoding="utf-8") == "symbol origin\n"
        assert len(receipt["defaultListPresentation"]) == 3
        assert receipt["workspaceSymbolsUnavailable"] is True
        assert receipt["defaultScope"]["cancelKeepsQueryAndSelection"] is True
        assert receipt["defaultScope"]["explicitAB"] is True
        assert receipt["defaultScope"]["helpKeepsScopes"] is True
        assert receipt["defaultScope"]["boundedQueueCancelled"] is True
        assert receipt["defaultScope"]["stoppedHasNoBusinessRequests"] is True
        assert receipt["defaultOpenActions"] == {
            "keyboardSideButton": True, "sidePreview": True, "continuousBackground": True,
            "backgroundPinned": True, "sourceGroupPreserved": True, "historyRemovalKeepsTabAndSession": True,
        }
        assert receipt["editorLatePaneIsolation"] is True
        recovered = receipt["editorOwnerRecovery"]
        assert recovered["original"] == recovered["current"]
        assert recovered["replacement"] != recovered["current"]
        assert recovered["gatewayId"] == receipt["otherOwner"]["gatewayId"]
        assert receipt["pageErrors"] == []
        assert (workspace / "quick-scope.txt").read_text(encoding="utf-8") == "diskword quickscope\n"
        assert (other / "quick-scope.txt").read_text(encoding="utf-8") == "replacement-C quickscope\n"
        assert (other.with_name(other.name + "-relocated") / "quick-scope.txt").read_text(encoding="utf-8") == "foreign-disk quickscope\n"
    finally:
        close_gateway_process(gateway)
