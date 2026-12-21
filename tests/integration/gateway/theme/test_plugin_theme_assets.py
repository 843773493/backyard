"""以真实安装入口交付同源、精确版本的包内主题场景。"""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path

import httpx
import pytest
from PIL import Image

from tests.harness.python.run_context import TestRunContext
from tests.support.plugin_package import install_plugin, write_scene_theme
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)


@pytest.fixture
def scene_asset_bytes() -> dict[str, bytes]:
    # 这里只验证字节交付和权限，不把任意字节当成可播样本。
    return {"project.json": b'{"type":"Scene","file":"scene.json"}', "scene.pkg": b"runtime-opaque-scene-package"}


def test_installed_scene_assets_use_declared_theme_and_version(
    request: pytest.FixtureRequest, integration_workspace_root_path: str, scene_asset_bytes: dict[str, bytes],
) -> None:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    scene = context.artifacts_dir / "source-scene"
    scene.mkdir()
    Image.new("RGB", (24, 16), "navy").save(scene / "preview.jpg")
    for filename, content in scene_asset_bytes.items():
        (scene / filename).write_bytes(content)
    version = "1.0.0"
    archive = context.artifacts_dir / "scene.zip"
    write_scene_theme(archive, version=version, scene_dir=scene)
    with ExitStack() as cleanup:
        gateway = start_gateway_process(workspace_root=Path(integration_workspace_root_path),
            default_backend_url=None, port=integration_ports_for_file(Path(request.node.path)).port(0),
            backyard_home=context.backyard_home_for_node(request.node.nodeid), artifacts_dir=context.artifacts_dir)
        cleanup.callback(close_gateway_process, gateway)
        origin = f"http://127.0.0.1:{gateway.port}"
        client = cleanup.enter_context(httpx.Client(base_url=origin, headers=LOCAL_TOKEN_HEADERS))
        guest = cleanup.enter_context(httpx.Client(base_url=origin))
        gateway_id = client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]
        install_plugin(lambda path, data: client.post(path, json=data), gateway_id=gateway_id, path=str(archive))
        inventory = client.post("/api/gateway/service-plugins/inventory", json={"gateway_id": gateway_id})
        background = inventory.raise_for_status().json()["data"]["packages"][0]["manifest"]["plugins"][0]["contributes"]["themes"][0]["background"]
        assert background["scene"] == {"path": "wallpaper"}

        base = f"/api/gateway/theme-packages/{gateway_id}/backyard.test-scene/{version}/scene/wallpaper/scene"
        for filename, content in scene_asset_bytes.items():
            url = f"{base}/{filename}"
            delivered = client.get(url).raise_for_status()
            assert delivered.content == content
            assert delivered.headers["content-type"] == (
                "application/json" if filename == "project.json" else "application/octet-stream")
            assert delivered.headers["cache-control"] == "private, max-age=31536000, immutable"
            assert guest.get(url).status_code == 403
            assert client.get(url.replace(gateway_id, "wrong-gateway")).status_code == 409
            assert client.get(url.replace(version, "9.9.9")).status_code == 404
        for filename in ("scene.json", "preview.jpg", "plugin.jsonc"):
            assert client.get(f"{base}/{filename}").status_code == 404
