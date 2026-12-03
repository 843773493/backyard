"""Web 和 Electron 原 Markdown Webview 缓存的共享装具和断言。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path

import httpx
import pytest

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.support.workbench.metadata import (
    metadata_data,
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
    prepare_test_workspace,
)


@pytest.fixture(autouse=True)
def metadata_web_assets(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    prepared = os.getenv("BOXTEAM_WEBVIEW_CACHE_ASSETS")
    assets = source_workbench_assets(request, prepared)
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    with (assets / "out/main.js").open("rb") as main:
        fingerprint = hashlib.file_digest(main, "sha256").hexdigest()
    (context.artifacts_dir / "assets.json").write_text(json.dumps({
        "assets": str(assets), "main_sha256": fingerprint, "prepared": bool(prepared),
    }) + "\n", encoding="utf-8")
    monkeypatch.setenv("BOXTEAM_WEB_ASSETS", str(assets))


async def prepare_webview_files(
    client: httpx.AsyncClient, context: TestRunContext, workspace: Path,
) -> dict[str, str]:
    target = prepare_default_test_workspace(
        workspace_root=workspace.with_name("webview-cache-target"),
        template_root=context.project_root / "tests/fixtures/workspaces/default_test_workspace",
        fresh_identity=True,
    )
    install_test_workspace_config(
        workspace_root=target, config_path=workspace / ".boxteam/workspace.jsonc",
        schema_path=context.project_root / "configs/workspace_schema.jsonc",
    )
    registered = await client.post("/api/gateway/managed-workspaces", json={
        "root_path": str(target), "name": "Webview Cache Target",
    })
    assert registered.status_code == 200, registered.text
    assert registered.headers["X-Request-ID"] == registered.json()["request_id"]
    current = await metadata_data(client, "/api/gateway/workspaces")
    owner = next(item for item in current["items"] if item["name"] == "Webview Cache Target")
    assert owner["workspace_id"] != current["active_workspace"]["workspace_id"]
    client.headers.update({"X-BoxTeam-Target-Gateway-Id": owner["gateway_id"],
                           "X-BoxTeam-Workspace-Id": owner["workspace_id"]})
    roots = await metadata_data(client, "/api/v1/workspace/files/roots")
    directory = target / "webview-cache"
    directory.mkdir()
    (directory / "preview.md").write_text(
        '# 原 Webview 缓存\n\n<link rel="stylesheet" href="./style.css">\n\n'
        '<link rel="stylesheet" href="./retained.css">\n\n'
        '<p class="cache-probe">原文件 CSS 与字体</p>\n', encoding="utf-8",
    )
    (directory / "retained.css").write_text(
        '.cache-probe { background-color: rgb(90, 91, 92); }\n', encoding="utf-8",
    )
    (directory / "style.css").write_text(
        '@font-face { font-family: CacheProbe; src: url("./font.ttf"); }\n'
        '.cache-probe { font-family: CacheProbe; color: rgb(17, 34, 51); }\n', encoding="utf-8",
    )
    shutil.copyfile(context.project_root / "src/clients/workbench/node_modules/@vscode/codicons/dist/codicon.ttf",
                    directory / "font.ttf")
    replacement = prepare_test_workspace(
        workspace_root=workspace.with_name("webview-cache-replacement"),
        template_root=context.project_root / "tests/fixtures/workspaces/default_test_workspace",
        template_items=(),
    )
    install_test_workspace_config(
        workspace_root=replacement, config_path=workspace / ".boxteam/workspace.jsonc",
        schema_path=context.project_root / "configs/workspace_schema.jsonc",
    )
    replacement_files = replacement / "webview-cache"
    replacement_files.mkdir()
    (replacement_files / "preview.md").write_text(
        '<link rel="stylesheet" href="./style.css">\n\n<p class="cache-probe">替代目标的同名文件</p>\n',
        encoding="utf-8",
    )
    (replacement_files / "style.css").write_text(
        '.cache-probe { color: rgb(201, 202, 203); }\n', encoding="utf-8",
    )
    return {"gatewayId": owner["gateway_id"], "workspaceId": owner["workspace_id"],
            "rootUri": roots["workspace_uri"], "directory": str(directory),
            "root": str(target), "replacementRoot": str(replacement)}


def assert_webview_result(result_path: Path) -> dict:
    result = json.loads(result_path.read_text())
    assert result["phase"] == "complete" and result["pageErrors"] == []
    assert len(result["eviction"]["removed"]) == len(result["eviction"]["restored"]) == 2
    assert any("/webview-cache/retained.css" in entry["url"] for entry in result["eviction"]["retained"])
    assert result["restart"]["before"] == result["restart"]["after"]
    deletion = result["deletion"]
    assert deletion["cached"] == deletion["cachedAfterFailure"]
    assert deletion["rawReadsBefore"] == deletion["rawReadsAfter"]
    assert deletion["rejection"]["status"] == 404
    assert deletion["restored"]["etag"] != deletion["cached"]["etag"]
    permission = result["permission"]
    if os.name != "nt" and os.geteuid() != 0:
        assert permission["cachedBefore"] == permission["cachedDuring"] == permission["cachedAfter"]
        assert permission["rejection"]["status"] == 400
        assert permission["rawReadsBefore"] == permission["rawReadsWhileDenied"] == permission["rawReadsAfterRecovery"]
    else:
        assert permission["unsupported"]
    disconnection = result["disconnection"]
    assert disconnection["rejection"]["status"] == 503
    assert disconnection["cachedBefore"] == disconnection["cachedDuring"] == disconnection["cachedAfter"]
    assert disconnection["rawReadsBefore"] == disconnection["rawReadsWhileDisconnected"] == disconnection["rawReadsAfterReconnect"]
    identity = result["identity"]
    assert identity["rejection"]["status"] == 401
    assert identity["revokedDisplay"] and identity["reopenedWithOriginalOwner"]
    assert identity["rawReadsBefore"] == identity["rawReadsAfter"]
    routing = result["routing"]
    assert routing["replacement"]["workspaceId"] != routing["original"]["workspaceId"]
    assert routing["relocated"]["workspaceId"] == routing["original"]["workspaceId"]
    assert routing["relocated"]["backendGeneration"] != routing["original"]["backendGeneration"]
    assert routing["rejectedWithoutResourceReads"]
    assert routing["cachedBefore"] == routing["cachedAfter"]
    assert routing["rawReadsBefore"] == routing["rawReadsAfter"]
    return result
