"""真实原图片编辑器经 Gateway 复用 HTTP 字节，缓存不绕过目标与授权。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import zlib
from collections.abc import Iterator
from pathlib import Path

import pytest

from app.core.workspace_identity import read_workspace_id
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import source_workbench_assets
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import e2e_ports_for_file
from tests.support.processes.gateway import close_gateway_process, start_gateway_process
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_test_workspace,
)


@pytest.fixture(scope="module")
def e2e_workspace_root_path(request: pytest.FixtureRequest) -> str:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    return str(prepare_test_workspace(
        workspace_root=context.output_root / "workspace",
        template_root=context.project_root / "tests/fixtures/workspaces/default_test_workspace",
        template_items=(".boxteam/workspace-identity.json",),
    ))


@pytest.fixture
def image_versions() -> tuple[bytes, bytes]:
    def png(width: int) -> bytes:
        def chunk(kind: bytes, data: bytes) -> bytes:
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, 1, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(b"\0" + b"\xff\0\0" * width)) + chunk(b"IEND", b""))

    return png(1), png(2)


@pytest.fixture
def cache_gateway_port(request: pytest.FixtureRequest) -> Iterator[int]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    port = e2e_ports_for_file(Path(request.node.path)).port(20)
    (context.artifacts_dir / "port-allocation.json").write_text(
        json.dumps({"gateway": port}) + "\n", encoding="utf-8",
    )
    yield port


@pytest.fixture
def cache_web_assets(request: pytest.FixtureRequest) -> Path:
    prepared = os.getenv("BOXTEAM_FILE_CACHE_ASSETS")
    assets = source_workbench_assets(request, prepared)
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    with (assets / "out/main.js").open("rb") as main:
        fingerprint = hashlib.file_digest(main, "sha256").hexdigest()
    (context.artifacts_dir / "assets.json").write_text(json.dumps({
        "assets": str(assets), "main_sha256": fingerprint, "prepared": bool(prepared),
    }) + "\n", encoding="utf-8")
    return assets


async def test_original_image_editor_revalidates_private_file_cache(
    request: pytest.FixtureRequest, e2e_workspace_root_path: str, e2e_workspace_config_path: str,
    cache_gateway_port: int, cache_web_assets: Path, image_versions: tuple[bytes, bytes],
) -> None:
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "原图片缓存验收需要 Chromium"
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    immutable = json.loads((cache_web_assets / "immutable-assets.json").read_text())
    assert immutable and "out/main.js" not in immutable
    assert all((cache_web_assets / path).is_file() for path in immutable)
    workspace = Path(e2e_workspace_root_path)
    other = prepare_test_workspace(
        workspace_root=workspace / "B", template_root=context.project_root / "tests/fixtures/workspaces/default_test_workspace",
        template_items=(),
    )
    install_test_workspace_config(workspace_root=other, config_path=Path(e2e_workspace_config_path),
                                  schema_path=workspace / ".boxteam/workspace_schema.jsonc")
    for target, content in ((workspace, "原文件 A 🧪\n"), (other, "原文件 B 🧪\n")):
        (target / "cache-image.png").write_bytes(image_versions[0])
        (target / "cache-text.txt").write_text(content, encoding="utf-8")
        owner = "B" if target == other else "A"
        (target / "cache-model.txt").write_text(
            "".join(f"{owner} source {index:02d}\n" for index in range(1, 31)), encoding="utf-8",
        )
    result_path = context.artifacts_dir / "file-cache.json"
    gateway = await asyncio.to_thread(start_gateway_process,
        workspace_root=workspace, default_backend_url=None, port=cache_gateway_port,
        boxteam_home=context.boxteam_home_for_node(request.node.nodeid), artifacts_dir=context.artifacts_dir / "gateway",
        extra_env={"BOXTEAM_WEB_ASSETS": str(cache_web_assets), "LITELLM_LOCAL_MODEL_COST_MAP": "true"})
    supervisor = context.project_root / "app/runtime" / ("windows_job.py" if sys.platform == "win32" else "posix_job.py")
    command = [sys.executable, str(supervisor), "--memory-limit-kb", "4194304", "--timeout-seconds", "150", "--",
               "node", "tests/e2e/clients/web/quick_access_file_cache.mjs"]
    try:
        with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
            process = await asyncio.to_thread(subprocess.run, command, cwd=context.project_root,
                env={**os.environ, **temporary, "BOXTEAM_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}",
                     "BOXTEAM_BROWSER_RESULT_PATH": str(result_path), "BOXTEAM_CACHE_WORKSPACE": str(workspace),
                     "BOXTEAM_CACHE_OTHER": str(other), "BOXTEAM_CACHE_UPDATE": base64.b64encode(image_versions[1]).decode(),
                     "BOXTEAM_CACHE_ORIGINAL": base64.b64encode(image_versions[0]).decode(),
                     "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium}, capture_output=True, text=True, timeout=165, check=False)
        (context.artifacts_dir / "browser.stdout.raw").write_text(process.stdout)
        (context.artifacts_dir / "browser.stderr.raw").write_text(process.stderr)
        (context.artifacts_dir / "browser-process.json").write_text(json.dumps({"command": command, "exit_code": process.returncode}) + "\n")
        assert process.returncode == 0, f"{process.stdout}\n{process.stderr}\n{result_path}"
        result = json.loads(result_path.read_text())
        first, second = result["targets"]
        assert first["gatewayId"] == second["gatewayId"] and first["gatewayId"]
        assert first["workspaceId"] == read_workspace_id(workspace)
        assert second["workspaceId"] == read_workspace_id(other)
        assert first["workspaceId"] != second["workspaceId"]
        assert result["phase"] == "passed" and result["pageErrors"] == []
        assert result["imageRevalidated"] and result["updatedImage"] and result["ownerIsolated"]
        assert result["watcherUpdatedImage"]
        assert result["hardReload"]["status"] == 304 and result["hardReload"]["bytes"] == 0
        assert result["forcedResourceRead"]["status"] == 200
        assert result["forcedResourceRead"]["bytes"] == len(image_versions[0])
        assert result["deletedImageFailureVisible"] and result["deletedImageRecovery"]
        if os.name != "nt":
            assert result["permissionFailureVisible"] and result["permissionRecovery"]
        assert result["staticCachePolicy"]
        assert result["textRevalidated"] and result["textOwnersIsolated"]
        assert result["staleSaveRejected"] and result["errorsNoStore"]
        assert result["textModels"]["ownerIsolated"] and result["textModels"]["dirtyExternalConflict"]
    finally:
        await asyncio.to_thread(close_gateway_process, gateway)
