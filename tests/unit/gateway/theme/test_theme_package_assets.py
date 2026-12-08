"""主题包沿真实安装校验发布，声明资产不能越界或伪装格式。"""
from __future__ import annotations

import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from app.gateway.plugins.packages import PluginPackageStore


_THEME_SOURCE = Path("plugins/alpine-lake")


def _write_theme_assets(archive: ZipFile) -> None:
    archive.write(_THEME_SOURCE / "clear-base.webp", "clear-base.webp")
    for asset in _THEME_SOURCE.glob("*.png"):
        archive.write(asset, asset.name)


@pytest.fixture
def theme_package(tmp_path: Path) -> tuple[PluginPackageStore, dict, bytes, Path]:
    return (PluginPackageStore(tmp_path / "installed"),
            json.loads((_THEME_SOURCE / "plugin.jsonc").read_text()),
            (_THEME_SOURCE / "alpine-lake.webp").read_bytes(), tmp_path / "theme.zip")


def test_theme_installs_without_runtime_and_preserves_asset(theme_package: tuple) -> None:
    store, manifest, image, archive_path = theme_package
    with ZipFile(archive_path, "w") as archive:
        archive.writestr("plugin.jsonc", json.dumps(manifest))
        archive.writestr("alpine-lake.webp", image)
        _write_theme_assets(archive)
    package = store.install_zip(archive_path)
    plugin = package.manifest.plugins[0]
    assert plugin.runtime is None and plugin.entrypoint is None
    surface = plugin.contributes.themes[0].surfaces["sidebar"]
    assert surface.tint is not None
    assert surface.tint.top == "#08252d66" and surface.tint.middle == "#08252d20"
    assert surface.saturation == 110
    assert surface.fade == "outer-corners"
    assert (package.root / plugin.contributes.themes[0].background.image).read_bytes() == image
    clear = next(theme for theme in plugin.contributes.themes if theme.id == "clear")
    assert (package.root / clear.background.image).read_bytes() == (_THEME_SOURCE / "clear-base.webp").read_bytes()
    ornament = plugin.contributes.themes[0].surfaces["composer"].ornament
    assert set(ornament) == {"center", "cap", "body", "corner", "edging"}
    for asset in ornament.values():
        assert (package.root / asset).read_bytes() == (_THEME_SOURCE / asset).read_bytes()
    store.uninstall(package.manifest.package_id, package.manifest.version, references=[])
    assert store.inventory() == []


@pytest.mark.parametrize("case", ["escape", "missing", "fake-image", "wrong-extension", "color", "overlay", "tint", "saturation", "fade-role", "ornament-escape", "ornament-missing", "ornament-partial", "ornament-role", "texture-slice", "texture-slot", "workspace"])
def test_invalid_theme_is_not_published(theme_package: tuple, case: str) -> None:
    store, manifest, image, archive_path = theme_package
    plugin = manifest["plugins"][0]
    theme = plugin["contributes"]["themes"][0]
    if case == "escape":
        theme["background"]["image"] = "../alpine-lake.webp"
    elif case == "missing":
        theme["background"]["image"] = "missing.webp"
    elif case == "fake-image":
        image = b"not an image"
    elif case == "wrong-extension":
        theme["background"]["image"] = "alpine-lake.png"
    elif case == "color":
        theme["colors"]["editor.background"] = "url(https://invalid.example/payload)"
    elif case == "overlay":
        theme["background"]["overlay"] = "url(https://invalid.example/payload)"
    elif case == "tint":
        theme["surfaces"]["sidebar"]["tint"]["top"] = "url(https://invalid.example/payload)"
    elif case == "saturation":
        theme["surfaces"]["sidebar"]["saturation"] = 201
    elif case == "fade-role":
        theme["surfaces"]["composer"]["fade"] = "outer-corners"
    elif case == "ornament-escape":
        theme["surfaces"]["composer"]["ornament"]["corner"] = "../alpine-lake.webp"
    elif case == "ornament-missing":
        theme["surfaces"]["composer"]["ornament"]["body"] = "missing.png"
    elif case == "ornament-partial":
        del theme["surfaces"]["composer"]["ornament"]["body"]
    elif case == "ornament-role":
        theme["surfaces"]["sidebar"]["ornament"] = theme["surfaces"]["composer"]["ornament"]
    elif case in {"texture-slice", "texture-slot"}:
        texture = {"border_texture": {"mode": "image", "path": "foliage-corner.png", "slice": 10_000}}
        button = {"default": texture} if case == "texture-slice" else {"slots": {"unknown": texture}}
        theme["controls"] = {"button": button}
    else:
        plugin["instance_scope"] = "workspace"
    with ZipFile(archive_path, "w") as archive:
        archive.writestr("plugin.jsonc", json.dumps(manifest))
        archive.writestr("alpine-lake.png" if case == "wrong-extension" else "alpine-lake.webp", image)
        _write_theme_assets(archive)
    with pytest.raises((ValueError, OSError)) as failure:
        store.install_zip(archive_path)
    if case == "texture-slice":
        assert "controls.button.default.border_texture.slice" in str(failure.value)
    assert store.inventory() == []


@pytest.mark.parametrize(("path", "project", "include_pkg"), [
    ("../scene", {"type": "scene", "file": "scene.json"}, True),
    ("scene", {"type": "scene", "file": "scene.json"}, False),
    ("scene", {"type": "web", "file": "scene.json"}, True),
    ("scene", {"type": "scene", "file": "nested/scene.json"}, True),
    ("scene", {"type": "scene", "file": "scene.json", "dependency": "another-project"}, True),
])
def test_scene_asset_validation_is_shared_by_install_and_development(
    theme_package: tuple, tmp_path: Path, path: str, project: dict, include_pkg: bool,
) -> None:
    store, manifest, image, archive_path = theme_package
    manifest["plugins"][0]["contributes"]["themes"] = [{
        "id": "scene", "name": "Scene", "background": {"image": "preview.webp", "scene": {"path": path}},
    }]
    with ZipFile(archive_path, "w") as archive:
        archive.writestr("plugin.jsonc", json.dumps(manifest))
        archive.writestr("preview.webp", image)
        archive.writestr("scene/project.json", json.dumps(project))
        if include_pkg:
            archive.writestr("scene/scene.pkg", b"scene package")
    reason = "路径越界" if path.startswith("../") else "场景"
    with pytest.raises(ValueError, match=reason):
        store.install_zip(archive_path)
    unpacked = tmp_path / "development"
    with ZipFile(archive_path) as archive:
        archive.extractall(unpacked)
    with pytest.raises(ValueError, match=reason):
        store.install_directory(unpacked)
    assert store.inventory() == []
