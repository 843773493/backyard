"""浏览器已发布截图及录制的物理存放与 URI 解析。"""

from __future__ import annotations

import stat
from heapq import nlargest
from os import scandir
from pathlib import Path

from app.core.exceptions import ForbiddenError
from app.core.filesystem import native_io_path
from app.core.resource_uri import (
    BROWSER_CAPTURE_ID,
    parse_resource_uri,
    resource_display_uri,
)
from app.schemas.internal_v2.workspace_resource import (
    BrowserCaptureDTO,
    BrowserCapturePageDTO,
)
from app.services.infrastructure.workspace_files.filesystem import PreparedFileDownload

_CONTENT_TYPES = {"jpg": "image/jpeg", "webm": "video/webm"}


def _capture_directory(workspace_root: Path) -> Path:
    return workspace_root.resolve(strict=True) / ".boxteam" / "browser-manager" / "captures"


def list_browser_captures(
    workspace_root: Path, workspace_id: str, gateway_id: str, before: str | None, limit: int,
) -> BrowserCapturePageDTO:
    directory = _capture_directory(workspace_root)
    if directory.resolve() != directory:
        raise ForbiddenError("浏览器产物目录指向符号链接")
    if before is not None and BROWSER_CAPTURE_ID.fullmatch(before) is None:
        raise ValueError("浏览器产物游标无效")
    try:
        with scandir(native_io_path(directory)) as entries:
            names = nlargest(limit + 1, (
                item.name for item in entries
                if (before is None or item.name < before) and BROWSER_CAPTURE_ID.fullmatch(item.name)
                and item.is_file(follow_symlinks=False)
            ))
    except FileNotFoundError:
        return BrowserCapturePageDTO(items=[])
    return BrowserCapturePageDTO(
        items=[BrowserCaptureDTO(id=name, uri=resource_display_uri(
            scope="workspace", scope_id=workspace_id, gateway_authority=gateway_id,
            kind="browser-captures", tail_segments=(name,),
        ), media_type=_CONTENT_TYPES[name.rsplit(".", 1)[1]]) for name in names[:limit]],
        before=names[limit - 1] if len(names) > limit else None,
    )


def resolve_browser_capture(
    workspace_root: Path, workspace_id: str, gateway_id: str, uri: str,
) -> PreparedFileDownload:
    resource = parse_resource_uri(uri, local_gateway_id=gateway_id)
    if (resource.kind, resource.scope, resource.scope_id, resource.gateway_authority) != (
        "browser-captures", "workspace", workspace_id, None,
    ):
        raise ForbiddenError("浏览器产物 URI 与所选工作区不一致")
    capture_id = resource.logical_name
    media_type = _CONTENT_TYPES[capture_id.rsplit(".", 1)[1]]
    directory = _capture_directory(workspace_root)
    path = directory / capture_id
    if path.resolve(strict=True) != path:
        raise ForbiddenError("浏览器产物指向符号链接或其它工作区")
    metadata = native_io_path(path).lstat()
    if not stat.S_ISREG(metadata.st_mode):
        raise FileNotFoundError(capture_id)
    return PreparedFileDownload(path, uri, capture_id, media_type, metadata)
