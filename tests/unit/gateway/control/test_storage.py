from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.core.filesystem import _atomic as atomic_fs
from app.core.filesystem import _permissions as file_permissions
from app.gateway.control import storage


def test_read_json_object_skips_existence_probe_for_existing_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "gateway.json"
    target.write_text('{"name": "工作区"}', encoding="utf-8")

    with monkeypatch.context() as patch:
        patch.setattr(
            Path,
            "exists",
            lambda _path: pytest.fail("JSON 读取不应先执行 exists 查询"),
        )
        payload = storage.read_json_object(target, default={})

    assert payload == {"name": "工作区"}


def test_read_json_object_returns_a_copy_of_default_for_missing_file(
    tmp_path: Path,
) -> None:
    default = {"schema_version": 1}
    target = tmp_path / "missing.json"

    first = storage.read_json_object(target, default=default)
    second = storage.read_json_object(target, default=default)

    assert first == second == default
    assert first is not default
    assert second is not default
    assert first is not second


def test_atomic_write_json_uses_directory_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def reject_acl_call(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("普通 JSON 不应查询或重设私有权限")

    monkeypatch.setattr(file_permissions, "_is_windows", lambda: True)
    monkeypatch.setattr(
        file_permissions._windows,
        "private_acl_is_current",
        reject_acl_call,
    )
    monkeypatch.setattr(file_permissions._windows, "set_private_acl", reject_acl_call)
    target = tmp_path / "gateway.json"

    storage.atomic_write_json(target, {"value": "serializable"})

    assert target.is_file()


def test_write_error_remains_primary_when_temporary_cleanup_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "gateway.json"
    primary_error = ValueError("injected serialization failure")
    cleanup_error = PermissionError("injected temporary-file cleanup failure")
    cleanup_paths: list[Path] = []
    original_unlink = Path.unlink

    def fail_write(*_args: object, **_kwargs: object) -> None:
        raise primary_error

    def fail_temporary_unlink(
        path: Path,
        *,
        missing_ok: bool = False,
    ) -> None:
        if path.parent == atomic_fs.native_io_path(tmp_path) and path.name.startswith(f".{target.name}."):
            cleanup_paths.append(path)
            raise cleanup_error
        original_unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(atomic_fs.os, "fsync", fail_write)
        patch.setattr(Path, "unlink", fail_temporary_unlink)
        with pytest.raises(ValueError) as caught:
            storage.atomic_write_json(target, {"value": "serializable"})

    assert caught.value is primary_error
    assert len(cleanup_paths) == 1
    assert primary_error.__notes__ == [
        f"原子写入收尾失败: stage=cleanup, path={cleanup_paths[0]}, error={cleanup_error!r}"
    ]
    assert cleanup_paths[0].exists()
    cleanup_paths[0].unlink()


def test_no_temporary_cleanup_after_successful_replace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "gateway.json"
    payload = {"name": "工作区"}
    cleanup_error = PermissionError("injected temporary-file cleanup failure")
    cleanup_paths: list[Path] = []
    original_unlink = Path.unlink

    def fail_temporary_unlink(
        path: Path,
        *,
        missing_ok: bool = False,
    ) -> None:
        if path.parent == atomic_fs.native_io_path(tmp_path) and path.name.startswith(f".{target.name}."):
            cleanup_paths.append(path)
            raise cleanup_error
        original_unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_temporary_unlink)
        storage.atomic_write_json(target, payload)

    assert cleanup_paths == []
    assert target.read_text(encoding="utf-8") == json.dumps(
        payload,
        ensure_ascii=False,
        indent=2,
    ) + "\n"
