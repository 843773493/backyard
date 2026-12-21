"""经真实 Gateway 验收 Workbench 背景；可选样本只从显式验收路径读取。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from PIL import Image

from tests.harness.python.run_context import TestRunContext
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.paths import chromium_temporary_environment
from tests.support.plugin_package import install_plugin, write_scene_theme
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)


@pytest.fixture
def wallpaper_sample(request: pytest.FixtureRequest) -> tuple[Path, bool]:
    supplied = os.getenv("BACKYARD_TEST_WALLPAPER_SCENE")
    if supplied:
        path = Path(supplied).resolve(strict=True)
        assert all((path / filename).is_file() for filename in ("project.json", "scene.pkg", "preview.jpg"))
        return path, True
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    path = context.artifacts_dir / "invalid-render-source"
    path.mkdir()
    Image.new("RGB", (48, 24), "navy").save(path / "preview.jpg")
    (path / "project.json").write_text('{"type":"scene","file":"scene.pkg"}', encoding="utf8")
    (path / "scene.pkg").write_bytes(b"not a renderable scene")
    return path, False


@pytest.fixture
def local_wallpaper_library(
    request: pytest.FixtureRequest, wallpaper_sample: tuple[Path, bool],
) -> tuple[Path, dict[str, str]]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    runtime = context.runtime_root_for_node("wallpaper-library")
    scene, _ = wallpaper_sample
    manual = runtime / "manual"
    shutil.copytree(scene, manual)
    project = json.loads((manual / "project.json").read_bytes())
    project.update(title="Manual scene fixture", preview="preview.jpg")
    (manual / "project.json").write_text(json.dumps(project), encoding="utf-8")
    if not sys.platform.startswith("linux"):
        return manual, {}

    steam = runtime / "xdg" / "Steam/steamapps"
    steam.mkdir(parents=True)
    extra = runtime / "Additional Steam library"
    (steam / "libraryfolders.vdf").write_text(
        f'"libraryfolders"\n{{\n "1"\n {{\n "path" "{extra}"\n }}\n}}\n', encoding="utf-8",
    )
    workshop = extra / "steamapps/workshop/content/431960/2567855044"
    shutil.copytree(manual, workshop)
    (workshop / "project.json").write_text(json.dumps({**project, "title": "Steam scene fixture"}), encoding="utf-8")
    return manual, {"XDG_DATA_HOME": str(runtime / "xdg")}


def test_scene_wallpaper_background_settings(
    request: pytest.FixtureRequest, theme_preview_backend: tuple[Path, str, ModelStreamReplay],
    theme_workbench_assets: Path, wallpaper_sample: tuple[Path, bool],
    local_wallpaper_library: tuple[Path, dict[str, str]],
) -> None:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    workspace, backend_url, _ = theme_preview_backend
    scene, playable = wallpaper_sample
    manual, source_environment = local_wallpaper_library
    port = integration_ports_for_file(Path(request.node.path)).port(20)
    archive, replacement = (context.artifacts_dir / name for name in ("wallpaper-v1.zip", "wallpaper-v2.zip"))
    write_scene_theme(archive, version="1.0.0", scene_dir=scene)
    write_scene_theme(replacement, version="2.0.0", scene_dir=None)
    server = start_gateway_process(workspace_root=workspace, default_backend_url=backend_url, port=port,
        backyard_home=context.backyard_home_for_node(request.node.nodeid), artifacts_dir=context.artifacts_dir / "gateway",
        extra_env={"BACKYARD_WEB_ASSETS": str(theme_workbench_assets), **source_environment})
    try:
        url = f"http://127.0.0.1:{port}"
        with httpx.Client(base_url=url, headers=LOCAL_TOKEN_HEADERS, timeout=30) as client:
            gateway_id = client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]
            install_plugin(lambda path, data: client.post(path, json=data), gateway_id=gateway_id, path=str(archive))
        executable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
        assert executable, "工作台场景验收需要 Chromium"
        driver = ["node", "tests/integration/clients/web/appearance/scene_wallpapers.mjs"]
        with chromium_temporary_environment(context.runtime_root_for_node("browser") / "chromium-tmp") as temporary:
            result = subprocess.run(driver, cwd=context.project_root, check=False,
                capture_output=True, text=True, timeout=120, env={**os.environ, **temporary,
                    "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": executable,
                    "BACKYARD_SCENE_UI_FIXTURE": json.dumps({
                        "baseUrl": url, "artifacts": str(context.artifacts_dir), "gatewayId": gateway_id,
                        "replacement": str(replacement), "playable": playable,
                        "manualDirectory": str(manual), "expectSteam": bool(source_environment),
                    }),
                })
        (context.artifacts_dir / "browser.stdout.raw").write_text(result.stdout)
        (context.artifacts_dir / "browser.stderr.raw").write_text(result.stderr)
        (context.artifacts_dir / "browser-process.json").write_text(json.dumps({"command": driver, "exit_code": result.returncode}))
        assert result.returncode == 0, f"{result.stdout}\n{result.stderr}\n{context.artifacts_dir}"
    finally:
        close_gateway_process(server)
