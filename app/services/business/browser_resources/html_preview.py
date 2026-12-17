"""仅给同机 Browser 插件签发按工作区、资源版本和父目录收窄的文件读能力。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ValidationError

from app.core.exceptions import ForbiddenError
from app.core.execution_identity import get_current_gateway_id
from app.core.resource_uri import parse_resource_uri, resource_display_uri
from app.services.infrastructure.resource_platform.navigation_contract import (
    ResourceFileOperationError,
)
from app.services.infrastructure.workspace_files.filesystem import PreparedFileDownload
from app.services.infrastructure.workspace_service import WorkspaceService

MAX_PREVIEW_FILE_BYTES = 16 * 1024 * 1024
_KEY = secrets.token_bytes(32)


class PreviewScope(BaseModel):
    workspace_id: str
    resource_id: str
    revision: int
    directory: tuple[str, ...]
    entry: str


@dataclass(frozen=True, slots=True)
class PreviewSource:
    scope: PreviewScope
    callback: str

    def transport_payload(self) -> dict[str, object]:
        data = self.scope.model_dump_json().encode()
        signature = hmac.digest(_KEY, data, hashlib.sha256)
        return {
            "entry": self.scope.entry,
            "read_url": self.callback,
            "read_grant": base64.urlsafe_b64encode(signature + data).decode("ascii"),
        }


def verify_preview_grant(grant: str) -> PreviewScope:
    try:
        sealed = base64.b64decode(grant, altchars=b"-_", validate=True)
        signature, data = sealed[:32], sealed[32:]
        if not hmac.compare_digest(signature, hmac.digest(_KEY, data, hashlib.sha256)):
            raise ForbiddenError("浏览器 HTML 预览授权已失效")
        return PreviewScope.model_validate_json(data)
    except (ValueError, ValidationError) as error:
        raise ForbiddenError("浏览器 HTML 预览授权无效") from error


def source_for_html(
    workspace: WorkspaceService, uri: str, *, resource_id: str, revision: int, callback: str,
) -> PreviewSource:
    parsed = parse_resource_uri(uri, local_gateway_id=get_current_gateway_id())
    if (parsed.gateway_authority is not None or parsed.scope != "workspace" or parsed.scope_id != workspace.workspace_id
            or parsed.kind != "files" or len(parsed.tail_segments) < 2
            or Path(parsed.tail_segments[-1]).suffix.lower() not in {".html", ".htm"}):
        raise ForbiddenError("请选择当前目标工作区的 HTML 文件")
    directory, entry = parsed.tail_segments[1:-1], parsed.tail_segments[-1]
    scope = PreviewScope(workspace_id=workspace.workspace_id, resource_id=resource_id, revision=revision,
                         directory=directory, entry=entry)
    prepare_preview_file(workspace, scope, (entry,))
    return PreviewSource(scope, callback)


def prepare_preview_file(workspace: WorkspaceService, scope: PreviewScope, segments: tuple[str, ...]) -> PreparedFileDownload:
    source = resource_display_uri(
        scope="workspace", scope_id=scope.workspace_id, kind="files", tail_segments=("root", *scope.directory, *segments),
    )
    download = workspace.prepare_file_download(path=source, archive_directory=False)
    directory = Path(workspace.root_path).resolve(strict=True).joinpath(*scope.directory)
    if not download.path.is_relative_to(directory):
        raise ForbiddenError("HTML 预览文件越出选中文档的目录")
    if download.metadata.st_size > MAX_PREVIEW_FILE_BYTES:
        raise ResourceFileOperationError("output_limit_exceeded", "单个 HTML 预览文件超过 16 MiB", reason="preview_file_size")
    return download
