from __future__ import annotations

import json
from pathlib import Path

import commentjson
import pytest

from configs.installer import atomic_write
from configs.maintenance.layout import (
    migrate_legacy_user_configuration,
    migrate_legacy_workspace_configuration,
)


def _legacy_user_config_payload() -> dict[str, object]:
    workspace_config = commentjson.loads(
        Path("configs/workspace_inline.jsonc").read_text(encoding="utf-8")
    )
    assert isinstance(workspace_config, dict)
    workspace_config.pop("$schema")
    workspace_config["config_version"] = 4
    workspace_config["gateway"] = {
        "workspaces": [
            {
                "kind": "remote_gateway",
                "host": "remote.example.com",
                "username": "developer",
                "private_key_path": "~/.ssh/id_ed25519",
            }
        ]
    }
    return workspace_config


def _gateway_and_workspace_schema_paths() -> tuple[Path, Path]:
    return Path("configs/gateway_schema.jsonc"), Path("configs/workspace_schema.jsonc")


def test_migrate_legacy_user_configuration_splits_domains(tmp_path: Path) -> None:
    legacy_path = tmp_path / "backyard.jsonc"
    legacy_path.write_text(json.dumps(_legacy_user_config_payload()), encoding="utf-8")
    gateway_schema_path, workspace_schema_path = _gateway_and_workspace_schema_paths()

    assert migrate_legacy_user_configuration(
        config_root=tmp_path,
        gateway_schema_path=gateway_schema_path,
        workspace_schema_path=workspace_schema_path,
    )

    gateway = json.loads((tmp_path / "gateway.jsonc").read_text(encoding="utf-8"))
    workspace_config = json.loads(
        (tmp_path / "workspace.jsonc").read_text(encoding="utf-8")
    )
    assert gateway["config_version"] == 1
    assert gateway["workspaces"][0]["host"] == "remote.example.com"
    assert workspace_config["config_version"] == 1
    assert "gateway" not in workspace_config
    assert not legacy_path.exists()


def test_user_layout_migration_recovers_after_one_target_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_path = tmp_path / "backyard.jsonc"
    legacy_path.write_text(json.dumps(_legacy_user_config_payload()), encoding="utf-8")
    gateway_schema_path, workspace_schema_path = _gateway_and_workspace_schema_paths()
    writes = 0

    def interrupt_third_write(path: Path, content: bytes, mode: int) -> None:
        nonlocal writes
        writes += 1
        if writes == 3:
            raise OSError("模拟第二个目标提交前中断")
        atomic_write(path, content, mode)

    monkeypatch.setattr(
        "configs.maintenance.layout.atomic_write",
        interrupt_third_write,
    )
    with pytest.raises(OSError, match="模拟第二个目标"):
        migrate_legacy_user_configuration(
            config_root=tmp_path,
            gateway_schema_path=gateway_schema_path,
            workspace_schema_path=workspace_schema_path,
        )

    monkeypatch.setattr("configs.maintenance.layout.atomic_write", atomic_write)
    assert migrate_legacy_user_configuration(
        config_root=tmp_path,
        gateway_schema_path=gateway_schema_path,
        workspace_schema_path=workspace_schema_path,
    )
    assert (tmp_path / "gateway.jsonc").is_file()
    assert (tmp_path / "workspace.jsonc").is_file()
    assert not (tmp_path / ".config-layout-migration.json").exists()


def test_user_layout_migration_rejects_conflicting_new_target(tmp_path: Path) -> None:
    (tmp_path / "backyard.jsonc").write_text(
        json.dumps(_legacy_user_config_payload()), encoding="utf-8"
    )
    (tmp_path / "gateway.jsonc").write_text('{"user": "owned"}\n')
    gateway_schema_path, workspace_schema_path = _gateway_and_workspace_schema_paths()

    with pytest.raises(RuntimeError, match="新旧配置布局同时存在"):
        migrate_legacy_user_configuration(
            config_root=tmp_path,
            gateway_schema_path=gateway_schema_path,
            workspace_schema_path=workspace_schema_path,
        )


def test_workspace_layout_migration_rejects_gateway_field(tmp_path: Path) -> None:
    legacy_path = tmp_path / ".bkyd" / "backyard.jsonc"
    legacy_path.parent.mkdir()
    legacy_path.write_text(
        json.dumps({"config_version": 4, "gateway": {"workspaces": []}}),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Gateway 配置只能迁移"):
        migrate_legacy_workspace_configuration(
            workspace_root=tmp_path,
            workspace_schema_path=Path("configs/workspace_schema.jsonc"),
        )


@pytest.mark.parametrize("preview", [True, False])
@pytest.mark.parametrize("fault", ["backup", "resumed_target"])
def test_layout_checks_all_conflicts_before_writing_backup_or_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preview: bool, fault: str,
) -> None:
    legacy_path = tmp_path / "backyard.jsonc"
    legacy_path.write_text(json.dumps(_legacy_user_config_payload()), encoding="utf-8")
    gateway_schema, workspace_schema = _gateway_and_workspace_schema_paths()
    if fault == "backup":
        legacy_path.with_name("backyard.jsonc.migrated.bak").write_bytes(b"different original")
        reason = "备份已存在不同内容"
    else:
        def interrupt(path: Path, content: bytes, mode: int) -> None:
            if path.name == "workspace.jsonc":
                raise OSError("目标发布中断")
            atomic_write(path, content, mode)

        with monkeypatch.context() as patch:
            patch.setattr("configs.maintenance.layout.atomic_write", interrupt)
            with pytest.raises(OSError, match="目标发布中断"):
                migrate_legacy_user_configuration(
                    config_root=tmp_path, gateway_schema_path=gateway_schema,
                    workspace_schema_path=workspace_schema,
                )
        (tmp_path / "gateway.jsonc").write_text('{"externally_modified":true}', encoding="utf-8")
        reason = "迁移目标被修改"
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in tmp_path.iterdir()}
    with pytest.raises(RuntimeError, match=reason):
        migrate_legacy_user_configuration(
            config_root=tmp_path, gateway_schema_path=gateway_schema,
            workspace_schema_path=workspace_schema, preview=preview,
        )
    assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in tmp_path.iterdir()} == before
