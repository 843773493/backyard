from pathlib import Path

import pytest

from app.core.user_storage_migration import migrate_gateway_storage_layout


@pytest.mark.parametrize("preview", [True, False])
def test_gateway_storage_layout_preserves_database(tmp_path: Path, preview: bool) -> None:
    source = tmp_path / "workspace/.bkyd/gateway"
    target = tmp_path / "home/.backyard/state/gateway"
    source.mkdir(parents=True)
    (source / "gateway.sqlite").write_bytes(b"gateway database")

    migrate_gateway_storage_layout(source=source, target=target, preview=preview)

    assert source.is_dir() == preview
    assert target.is_dir() != preview
    assert ((source if preview else target) / "gateway.sqlite").read_bytes() == b"gateway database"


@pytest.mark.parametrize("preview", [True, False])
def test_gateway_storage_layout_rejects_target_conflict(tmp_path: Path, preview: bool) -> None:
    source = tmp_path / "workspace/.bkyd/gateway"
    target = tmp_path / "home/.backyard/state/gateway"
    for path in (source, target):
        path.mkdir(parents=True)
        (path / "gateway.sqlite").write_text(str(path), encoding="utf-8")

    with pytest.raises(FileExistsError, match="迁移目标已存在"):
        migrate_gateway_storage_layout(source=source, target=target, preview=preview)

    for path in (source, target):
        assert (path / "gateway.sqlite").read_text(encoding="utf-8") == str(path)
