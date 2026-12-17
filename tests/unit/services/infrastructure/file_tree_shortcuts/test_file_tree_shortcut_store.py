from __future__ import annotations

import json
from pathlib import Path
from typing import NamedTuple

import pytest

from app.core.path_utils import get_session_path_resolver
from app.core.session_catalog_resolver import SessionCatalogPathResolver
from app.services.infrastructure.file_tree_shortcut_store import (
    FileTreeShortcutStore,
)
from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths
from tests.support.catalog_session_bundle import seed_catalog_session_bundle


class FileTreeShortcutFixture(NamedTuple):
    store: FileTreeShortcutStore
    shortcut_path: Path
    first_session_id: str
    second_session_id: str
    workspace_root: Path
    session_path_resolver: SessionCatalogPathResolver


@pytest.fixture
def file_tree_shortcuts(
    empty_workspace_scope: tuple[str, Path],
) -> FileTreeShortcutFixture:
    workspace_id, workspace_root = empty_workspace_scope
    sessions_root = workspace_root / ".boxteam" / "sessions"

    session_path_resolver = get_session_path_resolver(sessions_root)
    session_path_resolver.initialize()
    session_ids = (
        "ses_00000000400070008000000000000011",
        "ses_00000000400070008000000000000012",
    )
    for session_id in session_ids:
        seed_catalog_session_bundle(sessions_root, session_id, title=session_id)
    store = FileTreeShortcutStore(
        workspace_root=workspace_root,
        path_resolver=session_path_resolver,
        file_paths=WorkspaceFilePaths(
            workspace=workspace_root,
            workspace_id=workspace_id,
            bindings=None,
        ),
    )
    shortcut_path = workspace_root / "torch_home"
    shortcut_path.mkdir()
    return FileTreeShortcutFixture(
        store,
        shortcut_path,
        session_ids[0],
        session_ids[1],
        workspace_root,
        session_path_resolver,
    )


def test_session_shortcut_is_stored_inside_session_node(
    file_tree_shortcuts: FileTreeShortcutFixture,
) -> None:
    store = file_tree_shortcuts.store
    shortcut_path = file_tree_shortcuts.shortcut_path
    first_session_id = file_tree_shortcuts.first_session_id

    settings = store.add_session_shortcut(
        first_session_id,
        path=str(shortcut_path),
        label="Torch Home",
    )

    assert [(item.label, item.source) for item in settings.session_shortcuts] == [
        ("Torch Home", "session")
    ]
    session_settings_path = (
        file_tree_shortcuts.session_path_resolver.resolve_session_node(first_session_id)
        / "ui"
        / "file-tree-shortcuts.json"
    )
    assert session_settings_path.is_file()


def test_workspace_favorites_stay_in_workspace_when_initializing_session_snapshots(
    file_tree_shortcuts: FileTreeShortcutFixture,
) -> None:
    settings_path = (
        file_tree_shortcuts.session_path_resolver.resolve_session_node(
            file_tree_shortcuts.first_session_id
        )
        / "ui"
        / "file-tree-shortcuts.json"
    )
    settings_path.unlink()
    workspace_settings_path = (
        file_tree_shortcuts.workspace_root
        / ".boxteam"
        / "ui"
        / "file-tree-shortcuts.json"
    )
    workspace_settings_path.parent.mkdir(parents=True, exist_ok=True)
    workspace_settings_path.write_text(
        json.dumps(
            {
                "version": 1,
                "shortcuts": [
                    {
                        "path": file_tree_shortcuts.store._file_paths.reference(file_tree_shortcuts.shortcut_path),
                        "label": "Torch Home",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    migrated_store = FileTreeShortcutStore(
        workspace_root=file_tree_shortcuts.workspace_root,
        path_resolver=file_tree_shortcuts.session_path_resolver,
        file_paths=file_tree_shortcuts.store._file_paths,
    )

    settings = migrated_store.read_session_shortcuts(file_tree_shortcuts.first_session_id)
    assert settings.session_shortcuts == []
    assert [(item.label, item.source) for item in migrated_store.read_workspace_shortcuts()] == [
        ("Torch Home", "workspace")
    ]
    assert json.loads(settings_path.read_text(encoding="utf-8")) == {"version": 3, "shortcuts": []}


def test_workspace_favorites_are_independent_of_current_and_new_sessions(
    file_tree_shortcuts: FileTreeShortcutFixture,
) -> None:
    case = file_tree_shortcuts
    store = case.store
    saved = store.add_workspace_shortcut(path=str(case.shortcut_path), label="Torch Home")
    assert [(item.label, item.source) for item in saved] == [("Torch Home", "workspace")]
    assert store.read_session_shortcuts(case.first_session_id).session_shortcuts == []
    store.add_session_shortcut(case.first_session_id, path=str(case.shortcut_path), label="会话中的标签")

    new_session_id = "ses_00000000400070008000000000000013"
    seed_catalog_session_bundle(case.workspace_root / ".boxteam" / "sessions", new_session_id, title=new_session_id)
    store.handle_session_change("create", new_session_id)
    assert store.read_session_shortcuts(new_session_id).session_shortcuts == []

    assert store.remove_workspace_shortcut(path=saved[0].path) == []
    assert store.read_workspace_shortcuts() == []
    assert [item.label for item in store.read_session_shortcuts(case.first_session_id).session_shortcuts] == ["会话中的标签"]


def test_v2_json_to_v3_json_keeps_existing_favorite_as_session_favorite(
    file_tree_shortcuts: FileTreeShortcutFixture,
) -> None:
    case = file_tree_shortcuts
    session = case.first_session_id
    snapshot = case.session_path_resolver.resolve_session_node(session) / "ui/file-tree-shortcuts.json"
    saved, = case.store.add_workspace_shortcut(path=str(case.shortcut_path), label="原收藏")
    entry = {"path": saved.path, "label": saved.label}
    explicit_dir = case.workspace_root / "explicit-favorite"
    explicit_dir.mkdir()
    explicit = {"path": case.store._file_paths.reference(explicit_dir), "label": "会话手动收藏"}
    original = json.dumps(
        {"version": 2, "shortcuts": [{**entry, "label": "旧重复标签"}, explicit], "workspace_shortcuts": [entry]},
        ensure_ascii=False,
    ).encode()
    snapshot.write_bytes(original)

    store = FileTreeShortcutStore(
        workspace_root=case.workspace_root,
        path_resolver=case.session_path_resolver,
        file_paths=case.store._file_paths,
    )
    assert snapshot.with_suffix(".v2.json.bak").read_bytes() == original
    assert json.loads(snapshot.read_bytes()) == {"version": 3, "shortcuts": [entry, explicit]}
    assert [(item.path, item.label, item.source) for item in store.read_session_shortcuts(session).session_shortcuts] == [
        (entry["path"], entry["label"], "session"),
        (explicit["path"], explicit["label"], "session"),
    ]
    remaining = store.remove_session_shortcut(session, path=saved.path).session_shortcuts
    assert [item.path for item in remaining] == [explicit["path"]]
    assert store.read_workspace_shortcuts() == [saved]


def test_shortcut_rejects_relative_or_missing_directories(
    file_tree_shortcuts: FileTreeShortcutFixture,
) -> None:
    store = file_tree_shortcuts.store
    shortcut_path = file_tree_shortcuts.shortcut_path
    first_session_id = file_tree_shortcuts.first_session_id

    relative = store.add_session_shortcut(first_session_id, path="torch_home", label=None)
    assert relative.session_shortcuts[0].path == store._file_paths.reference(shortcut_path)

    with pytest.raises(FileNotFoundError, match="不存在"):
        store.add_session_shortcut(
            first_session_id,
            path=str(shortcut_path / "missing"),
            label=None,
        )
