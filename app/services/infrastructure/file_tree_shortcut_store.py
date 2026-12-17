from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from typing import Annotated

from pydantic import ValidationError

from app.core.filesystem import atomic_write
from app.core.resource_uri import parse_resource_uri
from app.core.session_catalog_resolver import SessionCatalogPathResolver
from app.schemas.internal_v2.workspace import (
    FileTreeShortcutDTO,
    FileTreeShortcutSource,
    SessionFileTreeSettingsDTO,
)
from app.services.infrastructure.workspace_files.migrations.v2_json_to_v3_json import (
    merge_session_favorites,
)
from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths

_SESSION_FAVORITES_VERSION: Annotated[int, "boxteam.version:workspace.session-file-favorites.json"] = 3


class FileTreeShortcutStore:
    """持久化互相独立的工作区和会话文件夹收藏。"""

    def __init__(
        self,
        *,
        workspace_root: Path,
        path_resolver: SessionCatalogPathResolver,
        file_paths: WorkspaceFilePaths,
    ) -> None:
        self._path_resolver = path_resolver
        self._file_paths = file_paths
        self._workspace_shortcuts_path = (
            workspace_root.resolve() / ".boxteam" / "ui" / "file-tree-shortcuts.json"
        )
        self._workspace_shortcuts_lock = Lock()
        self._initialize_session_snapshots()

    def read_session_shortcuts(self, session_id: str) -> SessionFileTreeSettingsDTO:
        return SessionFileTreeSettingsDTO(
            session_id=session_id,
            session_shortcuts=self._read_session_snapshot(self._session_snapshot_path(session_id)),
        )

    def handle_session_change(self, action: str, session_id: str) -> None:
        if action == "create":
            self.create_session_snapshot(session_id)

    def create_session_snapshot(self, session_id: str) -> None:
        snapshot_path = self._session_snapshot_path(session_id)
        if self._exists(snapshot_path):
            raise FileExistsError(f"新会话快捷路径快照已存在: session_id={session_id}, artifact=file_tree_shortcuts")
        self._write_session_snapshot(snapshot_path, [])

    def add_session_shortcut(
        self,
        session_id: str,
        *,
        path: str,
        label: str | None,
    ) -> SessionFileTreeSettingsDTO:
        normalized_path = self._normalize_directory(path)
        snapshot_path = self._session_snapshot_path(session_id)
        shortcuts = self._upsert(
            self._read_session_snapshot(snapshot_path), normalized_path, label, source="session",
        )
        self._write_session_snapshot(snapshot_path, shortcuts)
        return SessionFileTreeSettingsDTO(session_id=session_id, session_shortcuts=shortcuts)

    def remove_session_shortcut(
        self,
        session_id: str,
        *,
        path: str,
    ) -> SessionFileTreeSettingsDTO:
        normalized_path = self._normalize_path(path)
        snapshot_path = self._session_snapshot_path(session_id)
        shortcuts = self._read_session_snapshot(snapshot_path)
        remaining = [item for item in shortcuts if item.path != normalized_path]
        if len(remaining) == len(shortcuts):
            raise KeyError(f"会话快捷路径不存在: {normalized_path}")
        self._write_session_snapshot(snapshot_path, remaining)
        return SessionFileTreeSettingsDTO(session_id=session_id, session_shortcuts=remaining)

    def add_workspace_shortcut(
        self, *, path: str, label: str | None = None,
    ) -> list[FileTreeShortcutDTO]:
        normalized_path = self._normalize_directory(path)
        with self._workspace_shortcuts_lock:
            shortcuts = self._upsert(
                self.read_workspace_shortcuts(), normalized_path, label, source="workspace",
            )
            self._write_workspace_shortcuts(shortcuts)
        return shortcuts

    def remove_workspace_shortcut(self, *, path: str) -> list[FileTreeShortcutDTO]:
        normalized_path = self._normalize_path(path)
        with self._workspace_shortcuts_lock:
            shortcuts = self.read_workspace_shortcuts()
            remaining = [item for item in shortcuts if item.path != normalized_path]
            if len(remaining) != len(shortcuts):
                self._write_workspace_shortcuts(remaining)
        return remaining

    def _initialize_session_snapshots(self) -> None:
        for node in self._path_resolver.list_nodes(kind="session"):
            snapshot_path = (
                self._path_resolver.resolve_session_node(node.node_id)
                / "ui"
                / "file-tree-shortcuts.json"
            )
            if not self._exists(snapshot_path):
                self._write_session_snapshot(snapshot_path, [])
                continue
            raw = self._read_settings_payload(snapshot_path)
            if raw.get("version") == _SESSION_FAVORITES_VERSION:
                continue
            if raw.get("version") not in (1, 2):
                raise ValueError("会话收藏版本未知，保留原件: artifact=file_tree_shortcuts")
            shortcuts = self._parse_shortcuts(raw.get("shortcuts"), source="session")
            if raw["version"] == 2:
                shortcuts = merge_session_favorites(
                    self._parse_shortcuts(raw.get("workspace_shortcuts"), source="session"),
                    shortcuts,
                )
            backup = snapshot_path.with_suffix(f".v{raw['version']}.json.bak")
            with self._access("backup"):
                original = snapshot_path.read_bytes()
                if backup.exists():
                    if backup.read_bytes() != original:
                        raise ValueError("会话收藏迁移备份与原件不一致: artifact=file_tree_shortcuts")
                else:
                    atomic_write(backup, original, exclusive=True, sync_directory=False)
            self._write_session_snapshot(snapshot_path, shortcuts)

    def _session_snapshot_path(self, session_id: str) -> Path:
        try:
            session_node = self._path_resolver.resolve_session_node(session_id)
        except KeyError as error:
            raise KeyError(f"会话不存在: {session_id}") from error
        return session_node / "ui" / "file-tree-shortcuts.json"

    def _normalize_path(self, path: str) -> str:
        return self._file_paths.resolve(path, allow_empty=False)[1]

    def _normalize_directory(self, path: str) -> str:
        normalized = self._normalize_path(path)
        candidate = self._file_paths.native(normalized)
        with self._access("directory_stat", uri=normalized):
            exists = candidate.exists()
            is_directory = candidate.is_dir() if exists else False
        if not exists:
            raise FileNotFoundError(f"快捷路径不存在: {normalized}")
        if not is_directory:
            raise NotADirectoryError(f"快捷路径不是目录: {normalized}")
        return normalized

    @staticmethod
    def _default_label(path: str) -> str:
        parsed = parse_resource_uri(path)
        return parsed.tail_segments[-1] if len(parsed.tail_segments) > 1 else "目录"

    @classmethod
    def _upsert(
        cls,
        shortcuts: list[FileTreeShortcutDTO],
        path: str,
        label: str | None,
        *,
        source: FileTreeShortcutSource,
    ) -> list[FileTreeShortcutDTO]:
        normalized_label = (label or "").strip() or cls._default_label(path)
        updated = [item for item in shortcuts if item.path != path]
        updated.append(
            FileTreeShortcutDTO(
                path=path,
                label=normalized_label,
                source=source,
            )
        )
        return updated

    def read_workspace_shortcuts(self) -> list[FileTreeShortcutDTO]:
        if not self._exists(self._workspace_shortcuts_path):
            return []
        raw = self._read_settings_payload(self._workspace_shortcuts_path)
        return self._parse_shortcuts(
            raw.get("shortcuts"), source="workspace"
        )

    def _read_session_snapshot(
        self,
        path: Path,
    ) -> list[FileTreeShortcutDTO]:
        if not self._exists(path):
            raise FileNotFoundError("会话快捷路径快照不存在: artifact=file_tree_shortcuts")
        raw = self._read_settings_payload(path)
        if raw.get("version") != _SESSION_FAVORITES_VERSION:
            raise ValueError("会话快捷路径快照版本错误: artifact=file_tree_shortcuts")
        return self._parse_shortcuts(raw.get("shortcuts"), source="session")

    def _read_settings_payload(self, path: Path) -> dict[str, object]:
        with self._access("read"):
            raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise TypeError("文件树快捷路径配置必须为对象: artifact=file_tree_shortcuts")
        return raw

    def _parse_shortcuts(
        self,
        raw: object,
        *,
        source: FileTreeShortcutSource,
    ) -> list[FileTreeShortcutDTO]:
        if not isinstance(raw, list):
            raise TypeError("文件树快捷路径配置必须为列表: artifact=file_tree_shortcuts")
        if any(not isinstance(item, dict) for item in raw):
            raise TypeError("文件树快捷路径配置项必须为对象: artifact=file_tree_shortcuts")
        with self._access("validate"):
            return [
                FileTreeShortcutDTO.model_validate({**item, "source": source})
                for item in raw
            ]

    def _write_workspace_shortcuts(
        self,
        shortcuts: list[FileTreeShortcutDTO],
    ) -> None:
        payload = {
            "version": 1,
            "shortcuts": [
                {"path": item.path, "label": item.label} for item in shortcuts
            ],
        }
        self._write_payload(self._workspace_shortcuts_path, payload)

    def _write_session_snapshot(
        self,
        path: Path,
        session_shortcuts: list[FileTreeShortcutDTO],
    ) -> None:
        payload = {
            "version": _SESSION_FAVORITES_VERSION,
            "shortcuts": [
                {"path": item.path, "label": item.label} for item in session_shortcuts
            ],
        }
        self._write_payload(path, payload)

    def _write_payload(self, path: Path, payload: dict[str, object]) -> None:
        with self._access("write"):
            atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n", sync_directory=False)

    def _exists(self, path: Path) -> bool:
        with self._access("stat"):
            return path.exists()

    @contextmanager
    def _access(self, stage: str, *, uri: str | None = None) -> Iterator[None]:
        """仅在存储边界发布稳定诊断，物理位置和原始校验值保留在原因链。"""
        try:
            yield
        except (OSError, ValidationError, json.JSONDecodeError, UnicodeDecodeError) as error:
            detail = (
                f"workspace_id={self._file_paths.workspace_id}, artifact=file_tree_shortcuts, "
                f"stage={stage}, error={type(error).__name__}"
            )
            if uri is not None:
                detail += f", uri={uri}"
            if isinstance(error, OSError):
                raise type(error)(error.errno, f"{detail}, errno={error.errno}") from error
            if isinstance(error, ValidationError):
                rules = sorted({item["type"] for item in error.errors(include_input=False)})
                detail += f", error_count={error.error_count()}, rules={','.join(rules)}"
            elif isinstance(error, json.JSONDecodeError):
                detail += f", line={error.lineno}, column={error.colno}"
            else:
                detail += f", start={error.start}, end={error.end}"
            raise ValueError(detail) from error
