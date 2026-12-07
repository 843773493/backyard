"""浏览器已发布媒体通过工作区文件权限读取，不开放 .boxteam 通用访问。"""

from __future__ import annotations

import re
import stat
from heapq import nlargest
from pathlib import Path

from app.core.atomic_fs import native_io_path
from app.core.exceptions import ForbiddenError
from app.services.infrastructure.workspace_files.filesystem import PreparedFileDownload

_CAPTURE_ID = re.compile(r"\d{4}-\d{2}-\d{2}-[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}\.(jpg|webm)")
_CONTENT_TYPES = {"jpg": "image/jpeg", "webm": "video/webm"}


def browser_capture_directory(workspace_root: Path) -> Path:
    return workspace_root.resolve(strict=True) / ".boxteam" / "browser-manager" / "captures"


def list_browser_captures(workspace_root: Path, before: str | None, limit: int) -> list[str]:
    directory = browser_capture_directory(workspace_root)
    if directory.resolve() != directory:
        raise ForbiddenError("浏览器产物目录指向符号链接")
    if before is not None and _CAPTURE_ID.fullmatch(before) is None:
        raise ValueError("浏览器产物游标无效")
    try:
        return nlargest(limit, (
            item.name for item in native_io_path(directory).iterdir()
            if (before is None or item.name < before) and _CAPTURE_ID.fullmatch(item.name)
            and stat.S_ISREG(item.lstat().st_mode)
        ))
    except FileNotFoundError:
        if not native_io_path(directory).exists():
            return []
        raise


def resolve_browser_capture(workspace_root: Path, capture_id: str) -> PreparedFileDownload:
    match = _CAPTURE_ID.fullmatch(capture_id)
    if match is None:
        raise FileNotFoundError(capture_id)
    directory = browser_capture_directory(workspace_root)
    path = directory / capture_id
    if path.resolve(strict=True) != path:
        raise ForbiddenError("浏览器产物指向符号链接或其它工作区")
    metadata = native_io_path(path).lstat()
    if not stat.S_ISREG(metadata.st_mode):
        raise FileNotFoundError(capture_id)
    return PreparedFileDownload(path, f"browser-capture:{capture_id}", capture_id, _CONTENT_TYPES[match[1]], metadata)
