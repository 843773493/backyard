"""用户文件的管理入口。只接受原 Gateway 自有的固定文件，不使用工作区路径。"""

import os
import stat
from collections.abc import Callable
from pathlib import Path

from app.core.filesystem import atomic_write, validate_portable_path_component
from app.core.resource_uri import gateway_agent_spec_display_uri
from app.domain.itemized.hashing import sha256_jcs
from app.domain.skill_frontmatter import (
    SKILL_NAME_MAX_LENGTH,
    SKILL_NAME_PATTERN,
    parse_skill_frontmatter,
)
from app.schemas.gateway.user_data import (
    FileKind,
    GatewayUserDataFileDTO,
    GatewayUserDataFileSaveRequest,
)
from app.services.infrastructure.resource_platform.sources.observed_source import (
    MAX_STABLE_READ_BYTES,
    ObservedSourceDescriptor,
    ObservedSourceHandle,
    StableSourceReader,
    StableSourceReadError,
)
from app.services.infrastructure.resource_platform.sources.skill_source_identity import (
    user_skill_identity,
)


class UserFileConflict(ValueError):
    """文件已变化或拒绝跟随链接。"""


def _check_path(path: Path) -> os.stat_result | None:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(metadata.st_mode) or getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise UserFileConflict("用户文件或所在目录为链接或重解析点，拒绝访问")
    return metadata


class GatewayUserFiles:
    def __init__(self, home: Path, gateway_id: str) -> None:
        self._home = home
        self._gateway_id = gateway_id
        self._identity = _check_path(home)
        if self._identity is None:
            raise FileNotFoundError("用户 Home 尚未初始化")

    def _root(self) -> None:
        current = _check_path(self._home)
        if current is None or not os.path.samestat(current, self._identity):
            raise UserFileConflict("用户 Home 已替换")

    def _handle(self, kind: FileKind, name: str) -> ObservedSourceHandle:
        self._root()
        if kind == "instructions":
            if name != "AGENTS.md":
                raise ValueError("用户指令只能使用 AGENTS.md")
            path = self._home / name
            uri = gateway_agent_spec_display_uri(self._gateway_id)
            source, entry = f"gateway-agents-source:{self._gateway_id}", f"gateway-agents-entry:{self._gateway_id}"
        else:
            if len(name) > SKILL_NAME_MAX_LENGTH or not SKILL_NAME_PATTERN.fullmatch(name):
                raise ValueError("无效的用户 Skill 名称")
            if os.name == "nt":
                validate_portable_path_component(name)
            path = self._home / "skills" / name / "SKILL.md"
            _check_path(self._home / "skills")
            _check_path(path.parent)
            source, entry, uri = user_skill_identity(self._gateway_id, name)
        return ObservedSourceHandle(
            descriptor=ObservedSourceDescriptor(source, "file", uri, entry), file_path=str(path),
            allowed_root=str(self._home), allow_missing=True,
        )

    def read(self, kind: FileKind, name: str) -> GatewayUserDataFileDTO:
        try:
            handle = self._handle(kind, name)
            path = Path(handle.file_path or "")
            before = _check_path(path)
            snapshot = StableSourceReader().read(handle)
            self._handle(kind, name)
        except StableSourceReadError as error:
            raise UserFileConflict(str(error)) from error
        after = _check_path(path)
        if (before is None) != (after is None) or snapshot.exists != (after is not None) or (
            after is not None and before is not None and not os.path.samestat(before, after)
        ):
            raise UserFileConflict("用户文件在读取期间发生变化")
        identity = f"{after.st_dev}/{after.st_ino}/{after.st_mtime_ns}" if after else None
        parent = path.parent
        while parent != self._home and _check_path(parent) is None:
            parent = parent.parent
        writable = os.access(parent, os.W_OK) and bool(parent.stat().st_mode & 0o222)
        if after:
            writable = writable and os.access(path, os.W_OK) and bool(after.st_mode & 0o222)
        return GatewayUserDataFileDTO(
            name=name, text=snapshot.content if snapshot.exists else None,
            revision=sha256_jcs([handle.descriptor.source_id, identity, snapshot.revision]),
            writable=writable, reason=None if writable else "目标文件或目录只读",
        )

    def files(self, kind: FileKind, name: str | None = None) -> list[GatewayUserDataFileDTO]:
        if name is not None or kind == "instructions":
            return [self.read(kind, name if name is not None else "AGENTS.md")]
        self._root()
        root = self._home / "skills"
        if _check_path(root) is None:
            return []
        result = []
        for entry in sorted(root.iterdir()):
            try:
                _check_path(entry)
                if not entry.is_dir():
                    continue
                file = self.read(kind, entry.name)
                if file.text is not None:
                    result.append(file)
            except (OSError, ValueError):
                result.append(GatewayUserDataFileDTO(
                    name=entry.name, text=None, revision="", writable=False,
                    reason="用户 Skill 名称或路径不合法，或无法稳定读取",
                ))
        return result

    def write(self, payload: GatewayUserDataFileSaveRequest, authorize: Callable[[], None]) -> None:
        raw = payload.text.encode("utf-8")
        if len(raw) > MAX_STABLE_READ_BYTES:
            raise ValueError("文件超过稳定读取上限")
        if payload.kind == "skills" and parse_skill_frontmatter(payload.text).name != payload.name:
            raise ValueError("Skill 名称与文件夹名称不一致")

        def verify() -> GatewayUserDataFileDTO:
            current = self.read(payload.kind, payload.name)
            if current.revision != payload.revision:
                raise UserFileConflict("目标文件已变化，请重新预览")
            if not current.writable:
                raise PermissionError("目标文件或目录只读")
            authorize()
            return current

        current = verify()
        handle = self._handle(payload.kind, payload.name)
        path = Path(handle.file_path or "")
        atomic_write(path, raw, before_publish=verify, exclusive=current.text is None)
