"""原安装器安装随包主题，真实 Workbench 选择、撤销和刷新恢复。"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from zipfile import ZipFile

import httpx
import pytest
from PIL import Image, ImageChops, ImageStat

from configs.installer import install_bundled_plugins
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.model_stream.config import ModelStreamReplay, model_stream_replay
from tests.support.paths import chromium_temporary_environment
from tests.support.plugin_package import install_plugin
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
)
from tests.support.workspaces import (
    clear_test_provider_api_keys,
    install_test_workspace_config,
    prepare_default_test_workspace,
)


@pytest.fixture
def theme_workbench_assets(request: pytest.FixtureRequest) -> Path:
    prepared = os.getenv("BOXTEAM_SOURCE_WEB_ASSETS")
    return source_workbench_assets(request, prepared)


@pytest.mark.asyncio
async def test_installed_theme_hot_switch_and_restore(request: pytest.FixtureRequest,
    theme_preview_backend: tuple[Path, str, ModelStreamReplay], theme_workbench_assets: Path,
) -> None:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    port = integration_ports_for_file(Path(request.node.path)).port(20)
    workspace, backend_url, replay = theme_preview_backend
    version = json.loads((Path.cwd() / "plugins/alpine-lake/plugin.jsonc").read_text())["version"]
    archive_path = context.artifacts_dir / f"boxteam.alpine-lake-{version}.zip"
    command = ["bun", "scripts/plugins/pack-alpine-lake.mjs", "--output", str(archive_path)]
    packed = await asyncio.to_thread(subprocess.run, command, cwd=Path.cwd(), check=False,
        capture_output=True, text=True, timeout=60)
    (context.artifacts_dir / "theme-package.stdout.raw").write_text(packed.stdout)
    (context.artifacts_dir / "theme-package.stderr.raw").write_text(packed.stderr)
    (context.artifacts_dir / "theme-package-process.json").write_text(json.dumps({"command": command, "exit_code": packed.returncode}))
    assert packed.returncode == 0, f"{packed.stderr}\n{context.artifacts_dir}"
    with ZipFile(archive_path) as archive:
        expected_files = ["LICENSE", "alpine-lake.webp", "snowy-valley.webp", "plugin.jsonc", "foliage-center.png", "foliage-vine-cap.png",
                          "foliage-vine-body.png", "foliage-corner.png", "foliage-edging.png"]
        assert sorted(archive.namelist()) == sorted(expected_files)
        for name in expected_files:
            if name == "plugin.jsonc":
                continue
            assert archive.read(name) == (Path.cwd() / "plugins/alpine-lake" / name).read_bytes()
        packaged_manifest = archive.read("plugin.jsonc")
    updates = []
    for offset in (1, 2):
        manifest = json.loads(packaged_manifest)
        major, minor, patch = version.split(".")
        manifest["version"] = f"{major}.{minor}.{int(patch) + offset}"
        themes = manifest["plugins"][0]["contributes"]["themes"]
        theme = themes[0]
        theme["surfaces"]["composer"]["blur"] = 6
        texture = {"mode": "image", "path": "foliage-corner.png", "slice": 8}
        theme["controls"] = {"button": {"default": {"border_texture": texture}, "slots": {
            "composer.primary_action": {"border_texture": {**texture, "slice": 10}},
        }}}
        if offset == 2:
            themes[:] = [theme]
            theme["id"] = "replacement"
            theme["name"] = "替代主题"
            theme["controls"]["button"]["slots"]["composer.primary_action"]["border_texture"] = {"mode": "none"}
        updated_archive = context.artifacts_dir / f"boxteam.alpine-lake-{manifest['version']}.zip"
        with ZipFile(updated_archive, "w") as archive:
            for name in expected_files:
                if name == "plugin.jsonc":
                    archive.writestr(name, json.dumps(manifest))
                else:
                    archive.write(Path.cwd() / "plugins/alpine-lake" / name, name)
        updates.append({"path": str(updated_archive), "version": manifest["version"]})
    home = context.boxteam_home_for_node(request.node.nodeid)
    packages = [{"package_id": "boxteam.alpine-lake", "package_version": version, "archive": str(archive_path)}]
    assert install_bundled_plugins(boxteam_home=home, packages=packages) == [f"boxteam.alpine-lake@{version}"]
    assert install_bundled_plugins(boxteam_home=home, packages=packages) == []
    server = start_gateway_process(workspace_root=workspace, default_backend_url=backend_url, port=port,
        boxteam_home=home, artifacts_dir=context.artifacts_dir / "gateway",
        extra_env={"BOXTEAM_WEB_ASSETS": str(theme_workbench_assets)})
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers=LOCAL_TOKEN_HEADERS, timeout=30) as client:
            health = client.get("/api/gateway/health").raise_for_status().json()["data"]
            gateway_id = health["gateway_id"]
            image_path = f"/api/gateway/theme-packages/{gateway_id}/boxteam.alpine-lake/{version}/alpine-lake/alpine-lake/background"
            image = client.get(image_path).raise_for_status()
            assert image.content == (Path.cwd() / "plugins/alpine-lake/alpine-lake.webp").read_bytes()
            assert image.headers["content-type"] == "image/webp"
            assert client.get(image_path.replace(gateway_id, "other-gateway")).status_code == 409
            for role, asset in json.loads(packaged_manifest)["plugins"][0]["contributes"]["themes"][0]["surfaces"]["composer"]["ornament"].items():
                url = image_path.removesuffix("/background") + "/ornament/" + role
                response = client.get(url).raise_for_status()
                assert response.content == (Path.cwd() / "plugins/alpine-lake" / asset).read_bytes()
                assert response.headers["content-type"] == "image/png"
                assert client.get(url.replace(gateway_id, "other-gateway")).status_code == 409
                with httpx.Client(base_url=client.base_url) as unauthenticated:
                    assert unauthenticated.get(url).status_code == 403
            assert client.get(image_path.removesuffix("/background") + "/ornament/unknown").status_code == 404
            with httpx.Client(base_url=client.base_url) as unauthenticated:
                assert unauthenticated.get(image_path).status_code == 403
        chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
        assert chromium, "主题产品验收需要 Chromium"
        driver = ["node", "tests/integration/clients/web/plugin_themes.mjs"]
        with chromium_temporary_environment(context.runtime_root_for_node("browser") / "chromium-tmp") as temporary:
            result = await asyncio.to_thread(subprocess.run, driver, cwd=Path.cwd(), check=False,
                capture_output=True, text=True, timeout=240, env={**os.environ, **temporary, **replay.environment,
                "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                "BOXTEAM_THEME_UI_FIXTURE": json.dumps({"baseUrl": f"http://127.0.0.1:{port}",
                    "gatewayId": gateway_id, "artifacts": str(context.artifacts_dir), "updates": updates, "initialVersion": version,
                    "performanceBaseline": os.getenv("BOXTEAM_THEME_PERFORMANCE_BASELINE") == "1",
                    "userImage": str(Path.cwd() / "plugins/alpine-lake/foliage-vine-cap.png"),
                    "modelUrl": f"http://127.0.0.1:{integration_ports_for_file(Path(request.node.path)).port(10)}/v1/chat/completions"})})
        (context.artifacts_dir / "browser.stdout.raw").write_text(result.stdout)
        (context.artifacts_dir / "browser.stderr.raw").write_text(result.stderr)
        (context.artifacts_dir / "browser-process.json").write_text(json.dumps({"command": driver, "exit_code": result.returncode}))
        assert result.returncode == 0, f"{result.stdout}\n{result.stderr}\n{context.artifacts_dir}"
        evidence = json.loads((context.artifacts_dir / "theme-result.json").read_text())
        if os.getenv("BOXTEAM_THEME_PERFORMANCE_BASELINE") == "1":
            assert evidence["phase"] == "performance-baseline-complete"
            return
        # 页面全程只用预装包；结束后再核普通安装入口可幂等安装同一份包。
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers=LOCAL_TOKEN_HEADERS, timeout=30) as client:
            operation = install_plugin(lambda path, data: client.post(path, json=data), gateway_id=gateway_id, path=str(archive_path))
            assert operation.status == "succeeded"
        # 从真实设置入口分别关闭模糊和全部材质，独立验证角落与外侧中点的实际材质。
        with Image.open(context.artifacts_dir / "alpine-lake-workbench.png") as rendered, Image.open(
            context.artifacts_dir / "corner-material-transparent.png"
        ) as clear, Image.open(context.artifacts_dir / "corner-material-no-blur.png") as sharp:
            scale = rendered.width / evidence["screenshotViewport"]["width"]
            bounds = evidence["cornerMaterialBounds"]
            differences, blur_differences = {}, {}
            rendered_rgb, clear_rgb, sharp_rgb = (image.convert("RGB") for image in (rendered, clear, sharp))
            for name, horizontal, vertical in (("middle", .55, .5), ("outer_middle", .12, .5), ("inner", .93, .22),
                                                ("top_corner", .22, .18), ("bottom_corner", .22, .82),
                                                ("diagonal_middle_top", .65, .20), ("diagonal_middle_bottom", .65, .80)):
                x = (bounds["x"] + bounds["width"] * horizontal) * scale
                y = (bounds["y"] + bounds["height"] * vertical) * scale
                for target, reference, radius in ((differences, clear_rgb, 4), (blur_differences, sharp_rgb, 16)):
                    patch = tuple(round(value) for value in (x - radius * scale, y - radius * scale,
                                                            x + radius * scale, y + radius * scale))
                    difference = ImageChops.difference(rendered_rgb.crop(patch), reference.crop(patch))
                    target[name] = sum(ImageStat.Stat(difference).mean) / 3
        (context.artifacts_dir / "corner-material-pixels.json").write_text(json.dumps(differences))
        (context.artifacts_dir / "corner-blur-pixels.json").write_text(json.dumps(blur_differences))
        assert blur_differences["outer_middle"] > 3, blur_differences
        assert blur_differences["top_corner"] > 3 and blur_differences["bottom_corner"] > 3, blur_differences
        assert differences["top_corner"] > 3 and differences["bottom_corner"] > 3, differences
        with Image.open(context.artifacts_dir / "sidebar-applied-mask.png") as applied:
            mask = applied.convert("L")
            values = []
            for y in (0, mask.height // 4, mask.height // 2 - 1, mask.height // 2,
                      mask.height // 2 + 1, 3 * mask.height // 4, mask.height - 1):
                for x in (0, mask.width // 4, mask.width // 2, 3 * mask.width // 4, mask.width - 1):
                    expected = 255 * (1 - (x + .5) / mask.width + abs(2 * (y + .5) / mask.height - 1)) / 2
                    values.append({"x": x, "y": y, "expected": expected, "actual": mask.getpixel((x, y))})
        (context.artifacts_dir / "mask-strength-pixels.json").write_text(json.dumps(values))
        assert max(abs(sample["actual"] - sample["expected"]) for sample in values) <= 2, values
    finally:
        close_gateway_process(server)


@pytest.fixture
def theme_preview_backend(request: pytest.FixtureRequest, integration_workspace_config_path: str,
) -> Iterator[tuple[Path, str, ModelStreamReplay]]:
    import commentjson

    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    ports = integration_ports_for_file(Path(request.node.path))
    backend_port, model_port, gateway_port = (ports.port(offset) for offset in (0, 10, 20))
    workspace = prepare_default_test_workspace(workspace_root=context.workspace_root / "theme-ui",
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
        shared_skill_root=Path.cwd() / "resources/skills", fresh_identity=True)
    configuration_path = install_test_workspace_config(workspace_root=workspace,
        config_path=Path(integration_workspace_config_path), schema_path=Path.cwd() / "configs/workspace_schema.jsonc")
    configuration = commentjson.loads(configuration_path.read_text())
    clear_test_provider_api_keys(configuration)
    configuration["profiles"]["provider.primary"]["settings"]["model_options"].update({
        "endpoint": f"http://127.0.0.1:{model_port}/v1", "api_key": "${BOXTEAM_TEST_MODEL_API_KEY}",
        "custom_llm_provider": "openai",
    })
    settings = configuration["settings"]["workspace"]
    settings["llm"]["providers"]["primary"]["models"]["default"]["model"] = "theme-preview"
    settings["llm"]["model_plans"]["default"]["fallbacks"] = []
    for agent in settings["agents"].values():
        agent["tools"]["custom"] = []
    settings.setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})["url"] = f"http://127.0.0.1:{gateway_port}"
    configuration_path.write_text(json.dumps(configuration) + "\n")
    with model_stream_replay(context.artifacts_dir, runtime_root=context.runtime_root_for_node("model"),
        business_assertion="theme-real-composer-and-message-surfaces") as replay:
        backend = start_backend_process(workspace_root=str(workspace), port=backend_port,
            log_name="theme-preview-backend", asgi_app="tests.support.e2e_control.backend_app:app",
            boxteam_home=context.boxteam_home_for_node(request.node.nodeid), env_overrides={**replay.environment,
            "BOXTEAM_TEST_MODEL_API_KEY": "theme-isolated-model-key", "BOXTEAM_GATEWAY_URL": f"http://127.0.0.1:{gateway_port}",
            "BOXTEAM_RUNTIME_CONTROL_TOKEN": LOCAL_TOKEN_HEADERS["X-Local-Token"]})
        try:
            yield workspace, f"http://127.0.0.1:{backend.port}", replay
        finally:
            close_backend_process(backend)
