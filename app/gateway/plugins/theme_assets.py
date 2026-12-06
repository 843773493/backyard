"""已安装插件包内的主题资产验证。"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import PurePosixPath

from app.gateway.theme.assets import SUPPORTED_EXTENSIONS, validate_ui_image
from app.schemas.gateway.service_plugin import PluginThemeContribution

SCENE_ASSET_TYPES = {
    "project.json": "application/json",
    "scene.pkg": "application/octet-stream",
}
_MAX_PROJECT_BYTES = 1024 * 1024


def validate_theme_assets(
    theme: PluginThemeContribution,
    declared: Callable[[str, str], bool],
    read_file: Callable[[str, int], bytes],
) -> None:
    images = ([theme.background.image] if theme.background else [])
    images += [image for surface in theme.surfaces.values() for image in surface.ornament.values()]
    image_slices: dict[str, list[tuple[str, int]]] = {image: [] for image in images}
    for field, texture in theme.button_textures():
        image_slices.setdefault(texture.path, []).append((field, texture.slice))
    for image, declarations in image_slices.items():
        label = f"主题 {theme.id} 纹理 {declarations[0][0]}.path" if declarations else f"主题图片 {theme.id}"
        if not declared(image, label):
            raise ValueError(f"{label} 指定的文件不存在: {image}")
        try:
            image_format, _, _, dimensions = validate_ui_image(read_file(image, -1))
        except (OSError, ValueError) as error:
            raise ValueError(f"{label} 无法读取 {image}: {error}") from error
        if PurePosixPath(image).suffix.lower() not in SUPPORTED_EXTENSIONS[image_format]:
            raise ValueError(f"{label} 的扩展名与图片格式不符: {image}")
        if declarations and image_format not in {"PNG", "WEBP"}:
            raise ValueError(f"{label} 须引用 PNG 或 WebP: {image}")
        for field, slice_size in declarations:
            if 2 * slice_size >= min(dimensions):
                raise ValueError(f"主题 {theme.id} 的 {field}.slice 须小于图片宽高的一半: {image}")

    scene = theme.background.scene if theme.background else None
    if scene is None:
        return
    label = f"主题 {theme.id} 场景"
    for name in SCENE_ASSET_TYPES:
        relative = f"{scene.path}/{name}"
        if not declared(relative, label):
            raise ValueError(f"{label} 指定的文件不存在: {relative}")
    content = read_file(f"{scene.path}/project.json", _MAX_PROJECT_BYTES + 1)
    if len(content) > _MAX_PROJECT_BYTES:
        raise ValueError(f"{label} 的 project.json 不得超过 1 MiB")
    try:
        project = json.loads(content)
    except (ValueError, RecursionError) as error:
        raise ValueError(f"{label} 的 project.json 无效: {error}") from error
    if (not isinstance(project, dict)
            or str(project.get("type", "")).lower() != "scene"
            or project.get("file") not in ("scene.json", "scene.pkg")
            or project.get("dependency")):
        raise ValueError(f"{label} 需要自包含的打包 Scene")
