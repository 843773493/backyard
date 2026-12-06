"""入口 Gateway 的 Wallpaper Engine 自包含场景库。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sys
from functools import lru_cache
from pathlib import Path
from typing import Literal

from PIL import Image
from pydantic import BaseModel

from app.gateway.control.storage import atomic_write_json

WallpaperSource = Literal["steam", "manual"]
_PREVIEWS = (".jpg", ".jpeg", ".png", ".webp", ".gif")
_LIBRARY_PATH = re.compile(r'^\s*"path"\s+"((?:[^"\\]|\\.)+)"', re.MULTILINE)


class WallpaperEntry(BaseModel):
    library_id: str
    project_id: str
    title: str


class WallpaperCatalog(BaseModel):
    items: list[WallpaperEntry]
    has_directory: bool
    skipped: int = 0


def _steam_installations() -> list[Path]:
    home = Path.home()
    if sys.platform == "win32":
        import winreg

        roots = []
        for hive, key in ((winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam"),
                          (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Valve\Steam")):
            try:
                with winreg.OpenKey(hive, key) as handle:
                    name = "SteamPath" if hive == winreg.HKEY_CURRENT_USER else "InstallPath"
                    value, _ = winreg.QueryValueEx(handle, name)
                    roots.append(Path(value))
            except FileNotFoundError:
                continue
        default = os.environ.get("ProgramFiles(x86)")
        return roots + ([Path(default) / "Steam"] if default else [])
    if sys.platform == "darwin":
        return [home / "Library/Application Support/Steam"]
    local = Path(os.environ.get("XDG_DATA_HOME") or (home / ".local/share"))
    return [home / ".steam/steam", local / "Steam",
            home / ".var/app/com.valvesoftware.Steam/.local/share/Steam"]


def _library_id(root: Path) -> str:
    return hashlib.sha256(os.path.normcase(str(root)).encode("utf-8")).hexdigest()


@lru_cache(maxsize=1)
def _steam_libraries() -> dict[str, Path]:
    """恢复选中项时只解析库位置，不遍历工坊项目。"""
    steam_roots = dict.fromkeys(root.resolve() for root in _steam_installations())
    libraries = dict.fromkeys(steam_roots)
    for steam in steam_roots:
        config = steam / "steamapps/libraryfolders.vdf"
        if config.is_file():
            for raw in _LIBRARY_PATH.findall(config.read_text(encoding="utf-8-sig")):
                library = Path(re.sub(r'\\(["\\])', r'\1', raw))
                if library.is_absolute():
                    libraries[library.resolve()] = None
    result = {}
    for library in libraries:
        root = library / "steamapps/workshop/content/431960"
        if root.is_dir():
            root = root.resolve()
            result[_library_id(root)] = root
    return result


def _manual_config(gateway_root: Path) -> Path:
    return gateway_root / "wallpaper-library" / "source.json"


def _manual_root(gateway_root: Path) -> Path | None:
    try:
        raw = _manual_config(gateway_root).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    config = json.loads(raw)
    if (not isinstance(config, dict) or config.get("version") != 1
            or not isinstance(config.get("directory"), str) or not Path(config["directory"]).is_absolute()):
        raise ValueError("手动壁纸来源记录无效")
    return Path(config["directory"])


def _child(root: Path, name: str) -> Path:
    if not name or name in {".", ".."} or any(char in name for char in '/\\:\0'):
        raise ValueError("壁纸项目名称无效")
    path = (root / name).resolve()
    if path.parent != root:
        raise ValueError("壁纸资源不在已选目录中")
    return path


def _read_project(path: Path) -> dict[str, object] | None:
    with _child(path, "project.json").open("rb") as handle:
        content = handle.read(1024 * 1024 + 1)
    if len(content) > 1024 * 1024:
        raise ValueError("壁纸 project.json 不得超过 1 MiB")
    project = json.loads(content)
    if not isinstance(project, dict):
        raise TypeError("壁纸 project.json 必须为对象")
    if str(project.get("type", "")).lower() != "scene":
        return None
    if (project.get("file") not in ("scene.json", "scene.pkg") or project.get("dependency")
            or not _child(path, "scene.pkg").is_file()):
        raise ValueError("壁纸必须是自包含的打包 Scene")
    return project


def _preview_file(path: Path, project: dict[str, object]) -> Path:
    declared = project.get("preview")
    names = (declared,) if isinstance(declared, str) and declared else tuple("preview" + suffix for suffix in _PREVIEWS)
    for name in names:
        preview = _child(path, name)
        if preview.suffix.lower() in _PREVIEWS and preview.is_file():
            return preview
    raise FileNotFoundError("壁纸项目没有受支持的预览图")


def _catalog(roots: dict[str, Path], *, manual: bool = False) -> WallpaperCatalog:
    result = WallpaperCatalog(items=[], has_directory=bool(roots))
    for library_id, root in roots.items():
        single_project = manual and (root / "project.json").is_file()
        projects = [("-", root)] if single_project else (("d-" + path.name, path) for path in root.iterdir() if path.is_dir())
        for project_id, directory in projects:
            if not (directory / "project.json").is_file():
                continue
            try:
                path = root if single_project else _child(root, directory.name)
                project = _read_project(path)
                if project is None:
                    if single_project:
                        raise ValueError("手动项目不是 Scene 壁纸")
                    continue
                _preview_file(path, project)
            except (OSError, TypeError, ValueError, RecursionError):
                if single_project:
                    raise
                result.skipped += 1
                continue
            title = project.get("title")
            result.items.append(WallpaperEntry(library_id=library_id, project_id=project_id,
                                              title=title.strip() if isinstance(title, str) and title.strip() else directory.name))
    result.items.sort(key=lambda item: (item.title.casefold(), item.library_id, item.project_id))
    return result


def list_wallpapers(source: WallpaperSource, gateway_root: Path) -> WallpaperCatalog:
    if source == "steam":
        _steam_libraries.cache_clear()
        return _catalog(_steam_libraries())
    root = _manual_root(gateway_root)
    return _catalog({_library_id(root): root} if root else {}, manual=True)


def configure_manual_wallpapers(directory: str, gateway_root: Path) -> WallpaperCatalog:
    root = Path(directory)
    if not root.is_absolute():
        raise ValueError("请输入 Gateway 主机上的绝对目录")
    root = root.resolve(strict=True)
    catalog = _catalog({_library_id(root): root}, manual=True)
    atomic_write_json(_manual_config(gateway_root), {
        "version": 1, "directory": str(root),
    })
    return catalog


def resolve_wallpaper_file(source: WallpaperSource, library_id: str, project_id: str, filename: str,
                           gateway_root: Path) -> Path:
    if source == "steam":
        root = _steam_libraries().get(library_id)
    else:
        manual = _manual_root(gateway_root)
        root = manual if manual and _library_id(manual) == library_id else None
    if root is None or not root.is_dir() or root.resolve() != root:
        raise FileNotFoundError("壁纸来源已变更或不再可用")
    if source == "manual" and project_id == "-":
        path = root
    elif project_id.startswith("d-"):
        path = _child(root, project_id[2:])
    else:
        raise FileNotFoundError("不存在该壁纸项目")
    project = _read_project(path)
    if project is None:
        raise FileNotFoundError("该壁纸不再是 Scene 项目")
    return _preview_file(path, project) if filename in {"preview", "thumbnail"} else _child(path, filename)


def wallpaper_preview(path: Path, *, thumbnail: bool) -> bytes:
    # GIF/动画 WebP 只取首帧；列表用的小图不加载或传输 scene.pkg。
    try:
        with Image.open(path, formats=["PNG", "JPEG", "WEBP", "GIF"]) as image:
            image.thumbnail((320, 200) if thumbnail else (1920, 1200))
            output = io.BytesIO()
            image.convert("RGB").save(output, format="JPEG", quality=85)
            return output.getvalue()
    except Image.DecompressionBombError as error:
        raise ValueError(f"壁纸预览图尺寸过大: {path.name}") from error
