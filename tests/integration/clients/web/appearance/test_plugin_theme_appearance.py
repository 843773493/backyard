"""原安装器安装随包主题，真实 Workbench 选择、撤销和刷新恢复。"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path
from time import monotonic
from zipfile import ZipFile

import httpx
import pytest
from PIL import Image, ImageChops, ImageStat

from configs.installer import install_bundled_plugins
from tests.harness.python.run_context import TestRunContext
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.paths import chromium_temporary_environment
from tests.support.plugin_package import install_plugin
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)

# 这是整条浏览器场景的总时限；单项交互和网络操作仍保留各自的断言与期限。
BROWSER_SUITE_TIMEOUT_SECONDS = 300


@pytest.mark.asyncio
@pytest.mark.usefixtures("bundled_workspace_team")
async def test_installed_theme_hot_switch_and_restore(request: pytest.FixtureRequest,
    theme_preview_backend: tuple[Path, str, ModelStreamReplay], theme_workbench_assets: Path,
) -> None:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    port = integration_ports_for_file(Path(request.node.path)).port(20)
    workspace, backend_url, replay = theme_preview_backend
    version = json.loads((Path.cwd() / "plugins/alpine-lake/plugin.jsonc").read_text())["version"]
    archive_path = context.artifacts_dir / f"backyard.alpine-lake-{version}.zip"
    command = ["bun", "scripts/plugins/pack-alpine-lake.mjs", "--output", str(archive_path)]
    packed = await asyncio.to_thread(subprocess.run, command, cwd=Path.cwd(), check=False,
        capture_output=True, text=True, timeout=60)
    (context.artifacts_dir / "theme-package.stdout.raw").write_text(packed.stdout)
    (context.artifacts_dir / "theme-package.stderr.raw").write_text(packed.stderr)
    (context.artifacts_dir / "theme-package-process.json").write_text(json.dumps({"command": command, "exit_code": packed.returncode}))
    assert packed.returncode == 0, f"{packed.stderr}\n{context.artifacts_dir}"
    with ZipFile(archive_path) as archive:
        expected_files = ["LICENSE", "alpine-lake.webp", "snowy-valley.webp", "clear-base.webp", "plugin.jsonc", "foliage-center.png", "foliage-vine-cap.png",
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
        updated_archive = context.artifacts_dir / f"backyard.alpine-lake-{manifest['version']}.zip"
        with ZipFile(updated_archive, "w") as archive:
            for name in expected_files:
                if name == "plugin.jsonc":
                    archive.writestr(name, json.dumps(manifest))
                else:
                    archive.write(Path.cwd() / "plugins/alpine-lake" / name, name)
        updates.append({"path": str(updated_archive), "version": manifest["version"]})
    home = context.backyard_home_for_node(request.node.nodeid)
    packages = [{"package_id": "backyard.alpine-lake", "package_version": version, "archive": str(archive_path)}]
    assert install_bundled_plugins(backyard_home=home, packages=packages) == [f"backyard.alpine-lake@{version}"]
    assert install_bundled_plugins(backyard_home=home, packages=packages) == []
    server = start_gateway_process(workspace_root=workspace, default_backend_url=backend_url, port=port,
        backyard_home=home, artifacts_dir=context.artifacts_dir / "gateway",
        extra_env={"BACKYARD_WEB_ASSETS": str(theme_workbench_assets)})
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers=LOCAL_TOKEN_HEADERS, timeout=30) as client:
            health = client.get("/api/gateway/health").raise_for_status().json()["data"]
            gateway_id = health["gateway_id"]
            image_path = f"/api/gateway/theme-packages/{gateway_id}/backyard.alpine-lake/{version}/alpine-lake/alpine-lake/background"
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
        driver = ["node", "tests/integration/clients/web/appearance/plugin_theme_appearance.mjs"]
        started = monotonic()
        exit_code = None
        stdout = stderr = b""
        try:
            with chromium_temporary_environment(context.runtime_root_for_node("browser") / "chromium-tmp") as temporary:
                result = await asyncio.to_thread(subprocess.run, driver, cwd=Path.cwd(), check=False,
                    capture_output=True, timeout=BROWSER_SUITE_TIMEOUT_SECONDS, env={**os.environ, **temporary, **replay.environment,
                    "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                    "BACKYARD_THEME_UI_FIXTURE": json.dumps({"baseUrl": f"http://127.0.0.1:{port}",
                        "cdpPort": integration_ports_for_file(Path(request.node.path)).port(21),
                        "gatewayId": gateway_id, "artifacts": str(context.artifacts_dir), "updates": updates, "initialVersion": version,
                        "performanceBaseline": os.getenv("BACKYARD_THEME_PERFORMANCE_BASELINE") == "1",
                        "userImage": str(Path.cwd() / "plugins/alpine-lake/foliage-vine-cap.png"),
                        "modelUrl": f"http://127.0.0.1:{integration_ports_for_file(Path(request.node.path)).port(10)}/v1/chat/completions"})})
            stdout, stderr, exit_code = result.stdout, result.stderr, result.returncode
        except subprocess.TimeoutExpired as error:
            stdout, stderr = error.stdout or b"", error.stderr or b""
            raise
        finally:
            (context.artifacts_dir / "browser.stdout.raw").write_bytes(stdout)
            (context.artifacts_dir / "browser.stderr.raw").write_bytes(stderr)
            (context.artifacts_dir / "browser-process.json").write_text(json.dumps({"command": driver, "exit_code": exit_code,
                "elapsed_seconds": monotonic() - started, "timeout_seconds": BROWSER_SUITE_TIMEOUT_SECONDS}))
        assert exit_code == 0, f"{stdout.decode(errors='replace')}\n{stderr.decode(errors='replace')}\n{context.artifacts_dir}"
        evidence = json.loads((context.artifacts_dir / "theme-result.json").read_text())
        if os.getenv("BACKYARD_THEME_PERFORMANCE_BASELINE") == "1":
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


@pytest.mark.parametrize("host", ["web", "electron"])
def test_public_panel_entrypoints(request: pytest.FixtureRequest, host: str,
    theme_preview_backend: tuple[Path, str, ModelStreamReplay],
) -> None:
    """仅测试入口加载示例贡献，正式工作台不登记任何测试命令或面板。"""
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    ports = integration_ports_for_file(Path(request.node.path))
    workspace, backend_url, _ = theme_preview_backend
    home = context.backyard_home_for_node(request.node.nodeid)
    folder = Path(request.node.path).parent
    version = json.loads((Path.cwd() / "plugins/alpine-lake/plugin.jsonc").read_text())["version"]
    archive = context.artifacts_dir / f"backyard.alpine-lake-{version}.zip"
    subprocess.run(["bun", "scripts/plugins/pack-alpine-lake.mjs", "--output", str(archive)], timeout=60, check=True)
    install_bundled_plugins(backyard_home=home, packages=[{
        "package_id": "backyard.alpine-lake", "package_version": version, "archive": str(archive),
    }])
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "面板产品验收需要 Chromium"
    runtime = context.runtime_root_for_node("example")
    assets = runtime / "dist"
    with (context.artifacts_dir / "build.log").open("w") as log:
        subprocess.run(["bun", "--no-env-file", "src/clients/workbench/scripts/build.mjs",
            "--entry", str(folder / "entry.ts"), "--outdir", str(assets)],
            check=True, stdout=log, stderr=subprocess.STDOUT, timeout=240)
    shutil.copyfile(folder / "embedded.html", assets / "embedded.html")
    server = start_gateway_process(workspace_root=workspace, default_backend_url=backend_url, port=ports.port(20),
        backyard_home=home, artifacts_dir=context.artifacts_dir / "gateway",
        extra_env={"BACKYARD_WEB_ASSETS": str(assets)})
    try:
        if host == "electron":
            from tests.support.workbench.electron_package import run_electron_process

            shutil.copytree(assets, runtime / "app/renderer")
            assert run_electron_process(["bun", "packaging/electron/build-app.mjs", "--prepared-renderer",
                "--output-root", str(runtime)], cwd=Path.cwd(), log=context.artifacts_dir / "native-build.log", timeout=90) == 0
            assert run_electron_process(["xvfb-run", "-a", "node", "tests/integration/clients/electron/panel_controls.mjs",
                str(runtime), f"http://127.0.0.1:{server.port}", str(context.artifacts_dir)],
                cwd=Path.cwd(), log=context.artifacts_dir / "native.log", timeout=150) == 0
            return
        with chromium_temporary_environment(context.runtime_root_for_node("browser") / "chromium-tmp") as temporary:
            subprocess.run(["node", str(folder / "panel_entrypoints.mjs"), f"http://127.0.0.1:{server.port}",
                str(context.artifacts_dir), str(ports.port(21))], env={**os.environ, **temporary, "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium}, check=True,
                timeout=BROWSER_SUITE_TIMEOUT_SECONDS)
    finally:
        close_gateway_process(server)
