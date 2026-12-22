"""日志迁移预览必须看到权威快照，且不能替用户应用或改写配置。"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import cast

import pytest

from app.core.config_sources import config_revision
from app.gateway.control.gateway_state import GatewayStateStore
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from configs import WORKSPACE_CONFIG_VERSION
from configs.cli import main
from configs.installer import install_user_configuration
from configs.maintenance import runtime_logging_migration
from configs.maintenance.runtime_logging_commit import commit_runtime_logging_migration
from configs.maintenance.runtime_logging_migration import (
    preview_runtime_logging_migration,
)
from configs.runtime import read_jsonc_object
from tests.harness.python.run_context import TestRunContext


@pytest.fixture
def migration_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "backyard-home"
    monkeypatch.setenv("BACKYARD_HOME", str(home))
    monkeypatch.delenv("BACKYARD_GATEWAY_ROOT", raising=False)
    return home


@pytest.fixture
def migration_workspaces(request: pytest.FixtureRequest) -> tuple[Path, Path]:
    output = TestRunContext.from_test_file(Path(request.node.path))
    identity = hashlib.sha256(request.node.nodeid.encode()).hexdigest()[:12]
    root = output.workspace_root / identity
    if root.exists():
        shutil.rmtree(root)
    first, second = root / "first", root / "second"
    first.mkdir(parents=True)
    second.mkdir()
    return first, second


@pytest.fixture
def workspace_store(migration_workspaces: tuple[Path, Path]) -> Iterator[WorkspaceStateStore]:
    with WorkspaceStateStore(workspace_root=migration_workspaces[0]) as store:
        yield store


@pytest.fixture
def gateway_store(migration_home: Path) -> Iterator[GatewayStateStore]:
    with GatewayStateStore(path=migration_home / "state/gateway/gateway.sqlite") as store:
        yield store


def _write(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("// 用户配置原始注释\n" + json.dumps(payload) + "\n", encoding="utf-8")


def _active(store: WorkspaceStateStore | GatewayStateStore, domain: str, payload: dict[str, object]) -> None:
    store.ensure_active_config_snapshot(
        config_domain=domain, payload=payload, source_baseline={}, source_generation=0,
        layer_revisions={}, layer_digests={}, effective_digest=config_revision(payload),
        secret_bindings={}, schema_version=int(payload.get("config_version", 1)),
    )


def _database_dump(path: Path) -> str:
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
        return "\n".join(connection.iterdump())


def _cli(monkeypatch: pytest.MonkeyPatch, *args: str) -> None:
    monkeypatch.setattr("sys.argv", ["backyard", "migrate-runtime-config", *args])
    main()


def test_default_legacy_appearance_is_retired_from_file_with_original_backup(
    migration_home: Path,
) -> None:
    path = migration_home / "config/gateway.jsonc"
    legacy = {"config_version": 4, "workspaces": []}
    legacy["ui"] = {"theme": {"default_theme_id": "warm", "custom_themes": []}}
    _write(path, legacy)
    original = path.read_bytes()
    result = commit_runtime_logging_migration(backyard_home=migration_home)
    document = read_jsonc_object(path)
    assert "ui" not in document["settings"]["gateway"]
    assert document["config_version"] == 6
    backup = Path(result["backup_root"])
    assert original in [file.read_bytes() for file in backup.glob("file-*.before")]


@pytest.mark.parametrize("theme", [
    {"default_theme_id": "dark", "custom_themes": []},
    {"default_theme_id": "warm", "custom_themes": [{"id": "my-theme"}]},
])
def test_custom_legacy_appearance_requires_choice_without_writing(
    migration_home: Path, monkeypatch: pytest.MonkeyPatch, theme: dict[str, object],
) -> None:
    path = migration_home / "config/gateway.jsonc"
    _write(path, {"config_version": 4, "ui": {"theme": theme}})
    before = {file: file.read_bytes() for file in migration_home.rglob("*") if file.is_file()}
    monkeypatch.setattr("sys.argv", ["backyard", "initialize", "--preview"])
    with pytest.raises(ValueError, match="自定义值，需要用户决定"):
        main()
    assert {file: file.read_bytes() for file in migration_home.rglob("*") if file.is_file()} == before


@pytest.mark.parametrize("action", ["initialize", "migrate-runtime-config"])
def test_preflight_rejects_invalid_target_before_stop_or_backup(
    migration_home: Path, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    path = migration_home / "config/gateway.jsonc"
    _write(path, {"config_version": 4, "unknown_business_option": True})
    before = {file: file.read_bytes() for file in migration_home.rglob("*") if file.is_file()}
    monkeypatch.setattr("sys.argv", ["backyard", action, "--preview"])
    with pytest.raises(ValueError, match="配置验证失败: stage=config.*additionalProperties"):
        main()
    assert {file: file.read_bytes() for file in migration_home.rglob("*") if file.is_file()} == before


@pytest.mark.parametrize("custom", [False, True])
def test_retired_workspace_auxiliary_settings_preserve_original_without_baseline(
    migration_home: Path, monkeypatch: pytest.MonkeyPatch, custom: bool,
) -> None:
    path = migration_home / "config/workspace.jsonc"
    _write(path, {"config_version": 2, "runtime": {"auxiliary_services": {
        "terminal_backend": {"url": "http://127.0.0.1:9800" if custom else "http://127.0.0.1:8012"},
        "browser_backend": {"url": "http://127.0.0.1:8015"},
    }}})
    original = path.read_bytes()
    for preview in (True, False):
        monkeypatch.setattr("sys.argv", ["backyard", "initialize", *(["--preview"] if preview else [])])
        with pytest.raises(ValueError, match="缺少已验收升级基线"):
            main()
        assert list(path.parent.iterdir()) == [path] and path.read_bytes() == original


def test_cli_preview_empty_home_does_not_install_or_create_databases(
    migration_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def reject_write(*_args: object, **_kwargs: object) -> None:
        pytest.fail("预览不能进入可写配置安装或存储初始化")

    monkeypatch.setattr("configs.cli.migrate_gateway_storage_layout", reject_write)
    monkeypatch.setattr("configs.cli.install_user_configuration", reject_write)
    monkeypatch.setattr(GatewayStateStore, "__init__", reject_write)
    monkeypatch.setattr(WorkspaceStateStore, "__init__", reject_write)
    _cli(monkeypatch, "--preview")
    report = json.loads(capsys.readouterr().out)
    assert report["action"] == "migrate-runtime-config"
    assert report["validation_stage"] == "logging_preflight"
    assert report["target_config_versions"] == {"gateway": 6, "workspace": WORKSPACE_CONFIG_VERSION}
    assert report["settings"] is None
    assert report["conflicts"] == report["unsettled"] == []
    assert all(source["presence"] == "absent" for source in report["sources"])
    assert not migration_home.exists()


def test_all_explicit_layers_are_read_without_scanning_other_workspaces(
    migration_home: Path, migration_workspaces: tuple[Path, Path],
) -> None:
    first, second = migration_workspaces
    paths = [migration_home / "config/workspace.jsonc", migration_home / "config/workspace_local.jsonc",
             first / ".bkyd/workspace.jsonc"]
    for path in paths:
        _write(path, {"config_version": WORKSPACE_CONFIG_VERSION, "settings": {}})
    _write(second / ".bkyd/workspace.jsonc", {"logger": {"level": "invalid"}})
    originals = {path: path.read_bytes() for path in paths}

    plan = preview_runtime_logging_migration(backyard_home=migration_home, workspaces=(first, first))

    assert plan.settings is None
    assert plan.conflicts == plan.unsettled == ()
    assert sum(item.path == paths[-1] for item in plan.inputs) == 1
    assert not any(item.path.is_relative_to(second) for item in plan.inputs)
    assert {path: path.read_bytes() for path in paths} == originals
    assert not (first / ".bkyd/state").exists()


async def test_gateway_migration_preserves_the_current_workspace_graph_snapshot(
    migration_home: Path, migration_workspaces: tuple[Path, Path], workspace_store: WorkspaceStateStore,
) -> None:
    workspace = migration_workspaces[0]
    config_root = migration_home / "config"
    install_user_configuration(config_root=config_root, profile="default", workspace_root=workspace)
    model_parent = workspace / ".bkyd/model-parent.jsonc"
    _write(model_parent, read_jsonc_object(Path("configs/tests/workspace/default.jsonc")))
    _write(workspace / ".bkyd/workspace.jsonc", {
        "config_version": WORKSPACE_CONFIG_VERSION, "extends": "./model-parent.jsonc", "settings": {},
    })
    service = ConfigService(config_dir=config_root, config_path=config_root / "workspace.jsonc",
        workspace_root=workspace, workspace_state_store=workspace_store)
    try:
        service.validate_workspace_config()
        snapshot = service.get_snapshot()
        assert snapshot.revision != config_revision(snapshot.to_dict())
    finally:
        await service.close()
    original = _database_dump(workspace_store.path)
    workspace_store.close()
    _write(config_root / "gateway.jsonc", {"config_version": 4, "logging": {"runtime": {"level": "debug"}}})

    commit_runtime_logging_migration(backyard_home=migration_home, workspaces=(workspace,))

    assert _database_dump(workspace_store.path) == original
    with WorkspaceStateStore(workspace_root=workspace) as store:
        restored = ConfigService(config_dir=config_root, config_path=config_root / "workspace.jsonc",
            workspace_root=workspace, workspace_state_store=store)
        try:
            restored.validate_workspace_config()
            assert restored.get_snapshot().revision == snapshot.revision
        finally:
            await restored.close()


def test_conflicts_require_explicit_selection_per_field(
    migration_home: Path, migration_workspaces: tuple[Path, Path],
) -> None:
    first, second = migration_workspaces
    _write(migration_home / "config/gateway.jsonc", {"logging": {"runtime": {"level": "warning", "pretty": True}}})
    _write(migration_home / "config/gateway_local.jsonc", {"config_version": 4, "logging": {"runtime": {"level": "debug", "pretty": False}}})

    plan = preview_runtime_logging_migration(backyard_home=migration_home, workspaces=(first, second), pretty=True)
    assert {conflict["field"] for conflict in plan.conflicts} == {"level"}
    assert plan.settings == {"pretty": True}
    partial = preview_runtime_logging_migration(backyard_home=migration_home, workspaces=(first, second), level="ERROR")
    assert partial.settings == {"level": "error"}
    assert [conflict["field"] for conflict in partial.conflicts] == ["pretty"]
    selected = preview_runtime_logging_migration(backyard_home=migration_home, workspaces=(first, second), level="error", pretty=True)
    assert selected.settings == {"level": "error", "pretty": True}
    assert selected.conflicts == ()


def test_new_gateway_layers_keep_their_existing_precedence(migration_home: Path) -> None:
    _write(migration_home / "config/gateway.jsonc", {"config_version": 3, "logging": {"runtime": {"level": "debug"}}})
    _write(migration_home / "config/gateway_local.jsonc", {"logging": {"runtime": {"level": "error"}}})
    report = preview_runtime_logging_migration(backyard_home=migration_home).report()
    assert report["settings"] is None
    assert report["preserve_gateway_layers"] is True
    assert report["conflicts"] == []


def test_partial_legacy_settings_use_shared_contract_defaults(migration_home: Path) -> None:
    _write(migration_home / "config/gateway.jsonc", {"config_version": 4, "logging": {"runtime": {"pretty": False}}})
    plan = preview_runtime_logging_migration(backyard_home=migration_home, pretty=False)
    assert plan.settings == {"level": plan.contract.default_level, "pretty": False}


@pytest.mark.parametrize("payload", [
    {"logger": None}, {"logger": {"level": "verbose"}}, {"logger": {"level": 1}},
    {"logger": {"pretty": "false"}}, {"logger": {"pretty": 0}},
    {"logger": {"unknown": True}}, {"logging": {"runtime": {"level": "info"}}},
    {"config_version": 4}, {"config_version": WORKSPACE_CONFIG_VERSION + 1},
    {"config_version": 0}, {"config_version": True}, {"config_version": None},
])
def test_invalid_workspace_logging_is_rejected_even_with_explicit_choices(
    migration_home: Path, payload: dict[str, object],
) -> None:
    path = migration_home / "config/workspace.jsonc"
    _write(path, payload)
    original = path.read_bytes()
    with pytest.raises((ValueError, TypeError)):
        preview_runtime_logging_migration(backyard_home=migration_home, level="info", pretty=True)
    assert path.read_bytes() == original


@pytest.mark.parametrize("payload", [
    {"logging": None}, {"logging": {"runtime": []}},
    {"logging": {"runtime": {"level": "trace"}}},
    {"logging": {"runtime": {"pretty": 1}}},
    {"logging": {"runtime": {"format": "json"}}}, {"config_version": 6},
])
def test_invalid_gateway_logging_is_rejected(migration_home: Path, payload: dict[str, object]) -> None:
    _write(migration_home / "config/gateway.jsonc", payload)
    with pytest.raises((ValueError, TypeError)):
        preview_runtime_logging_migration(backyard_home=migration_home)


def test_team_switch_retirement_keeps_active_and_pending_configuration(
    migration_home: Path, migration_workspaces: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], team_runtime_manifest_path: Path,
) -> None:
    monkeypatch.setenv("BACKYARD_RUNTIME_MANIFEST", str(team_runtime_manifest_path))
    workspace = migration_workspaces[0]
    user = migration_home / "config/workspace.jsonc"
    install_user_configuration(config_root=user.parent, profile="default", workspace_root=workspace)
    path = workspace / ".bkyd/workspace.jsonc"
    entry = read_jsonc_object(path)
    binding = {"package_id": "backyard.team", "plugin_id": "team", "package_version": "@bundled", "enabled": False}
    with WorkspaceStateStore(workspace_root=workspace) as store:
        service = ConfigService(config_path=user, workspace_root=workspace, workspace_state_store=store)
        active = service._build_candidate_snapshot(import_sources=False)
        baseline, generation, revisions, digests = service._source_baseline(active)
        payload = active.to_dict()
        payload["runtime"]["team"] = {"enabled": False}
        active_record = store.ensure_active_config_snapshot(
            config_domain="workspace", payload=payload, source_baseline=baseline, source_generation=generation,
            layer_revisions=revisions, layer_digests=digests, effective_digest=config_revision(payload),
            secret_bindings={}, schema_version=WORKSPACE_CONFIG_VERSION,
        )
        settings = {"runtime": {"browser": {"recording_max_bytes": 536870912}},
                    "plugins": {"runtime": {"entries": [binding]}}}
        _write(path, {**entry, "settings": {"workspace": settings}})
        candidate = service._build_candidate_snapshot(import_sources=False)
        baseline, generation, _, _ = service._source_baseline(candidate)
        payload = candidate.to_dict()
        payload["runtime"]["team"] = {"enabled": True}
        root_layer = baseline["workspace_root_mutable_override"]
        root_layer["document"]["settings"]["workspace"]["runtime"]["team"] = {"enabled": True}
        _write(path, root_layer["document"])
        layer = store.sync_config_source(
            config_key="workspace_root_mutable_override", uri=root_layer["uri"],
            config_version=WORKSPACE_CONFIG_VERSION, presence="present", payload=root_layer["document"],
            layer_digest=hashlib.sha256(path.read_bytes()).hexdigest(),
        )
        root_layer.update(layer_digest=layer.layer_digest, layer_revision=layer.layer_revision,
                          source_generation=layer.source_generation)
        store.create_pending_config_candidate(
            config_domain="workspace", candidate_id="legacy-team", idempotency_key="legacy-team",
            payload=payload, source_baseline=baseline, candidate_digest=config_revision(payload),
            effective_digest=config_revision(payload), target_generation=None, fencing_token=None,
            state="candidate_validated", base_active_revision=active_record.active_revision,
            source_generation=max(generation, layer.source_generation),
        )
        store.update_pending_config_candidate_state(
            config_domain="workspace", candidate_id="legacy-team", expected_state="candidate_validated",
            state="pending_restart", candidate_ref="legacy-team-ref",
        )
        database = store.path
    original = path.read_bytes()
    before = _database_dump(database)
    _cli_startup(monkeypatch, workspace, "--preview")
    assert "retired_workspace_team_sources" in capsys.readouterr().out
    assert path.read_bytes() == original and _database_dump(database) == before
    _cli_startup(monkeypatch, workspace)
    assert "retired_workspace_team_sources" in capsys.readouterr().out
    assert read_jsonc_object(path)["settings"]["workspace"] == settings
    with WorkspaceStateStore(workspace_root=workspace) as store:
        service = ConfigService(config_path=user, workspace_root=workspace, workspace_state_store=store)
        service.validate_workspace_config()
        active_record = store.get_active_config_snapshot("workspace")
        pending = store.get_pending_config_candidate(config_domain="workspace")
        assert "team" not in active_record.payload["runtime"]
        assert pending.candidate_ref == "legacy-team-ref" and pending.state == "pending_restart"
        assert pending.base_active_revision == active_record.active_revision
        converted = store.get_source_layer("workspace_root_mutable_override")
        assert converted.payload == read_jsonc_object(path)
        assert converted.layer_revision == layer.layer_revision + 1
        assert pending.source_baseline["workspace_root_mutable_override"]["layer_digest"] == converted.layer_digest
        pending_snapshot = service._build_persisted_snapshot(pending, loaded_source="pending")
        service._verify_snapshot_sources(pending_snapshot)
        restored = pending_snapshot.to_dict()
        assert "team" not in restored["runtime"]
        assert restored["plugins"]["runtime"]["entries"] == [binding]
        assert restored["runtime"]["browser"]["recording_max_bytes"] == 536870912
    _cli_startup(monkeypatch, workspace)
    assert "retired_workspace_team_sources" not in capsys.readouterr().out


def _cli_startup(monkeypatch: pytest.MonkeyPatch, workspace: Path, *flags: str) -> None:
    monkeypatch.setattr("sys.argv", ["backyard", "migrate", "--workspace", str(workspace), *flags])
    main()


@pytest.mark.parametrize("legacy", ["inline", "explicit", "missing-origin"])
def test_startup_retires_only_frozen_inline_session_naming_default(
    migration_home: Path, migration_workspaces: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch, team_runtime_manifest_path: Path, legacy: str,
) -> None:
    monkeypatch.setenv("BACKYARD_RUNTIME_MANIFEST", str(team_runtime_manifest_path))
    workspace = migration_workspaces[0]
    user = migration_home / "config/workspace.jsonc"
    install_user_configuration(config_root=user.parent, profile="default", workspace_root=workspace)
    entry_path = workspace / ".bkyd/workspace.jsonc"
    entry = read_jsonc_object(entry_path)
    preserved = {"runtime": {"browser": {"recording_max_bytes": 536870912}}}
    _write(entry_path, {**entry, "settings": {"workspace": preserved}})
    old_tasks = {"session_naming": {"mode": "off"}}
    with WorkspaceStateStore(workspace_root=workspace) as store:
        service = ConfigService(config_path=user, workspace_root=workspace, workspace_state_store=store)
        snapshot = service._build_candidate_snapshot(import_sources=False)
        baseline, generation, revisions, digests = service._source_baseline(snapshot)
        current = snapshot.to_dict()
        payload = snapshot.to_dict()
        payload["llm"]["tasks"] = old_tasks
        if legacy != "missing-origin":
            source = baseline["inline" if legacy == "inline" else "workspace_root_mutable_override"]
            document = source["document"]
            document["settings"]["workspace"].setdefault("llm", {})["tasks"] = old_tasks
            source["layer_digest"] = config_revision(document)
        store.ensure_active_config_snapshot(
            config_domain="workspace", payload=payload, source_baseline=baseline, source_generation=generation,
            layer_revisions=revisions, layer_digests=digests, effective_digest=config_revision(payload),
            secret_bindings={}, schema_version=WORKSPACE_CONFIG_VERSION,
        )
        database = store.path
    before = _database_dump(database)
    original = entry_path.read_bytes()
    if legacy != "inline":
        with pytest.raises(ValueError, match=r"llm\.tasks\.session_naming"):
            _cli_startup(monkeypatch, workspace, "--preview")
        assert _database_dump(database) == before
        assert entry_path.read_bytes() == original
        return
    _cli_startup(monkeypatch, workspace, "--preview")
    assert _database_dump(database) == before
    _cli_startup(monkeypatch, workspace)
    assert entry_path.read_bytes() == original
    journal = json.loads((user.parent / ".runtime-logging-migration.json").read_text())
    backup = next(Path(asset["before"]) for asset in journal["assets"] if asset["path"] == str(database))
    assert _database_dump(backup) == before
    with WorkspaceStateStore(workspace_root=workspace) as store:
        service = ConfigService(config_path=user, workspace_root=workspace, workspace_state_store=store)
        assert service.get_snapshot().to_dict() == current
        service._verify_snapshot_sources(service.get_snapshot())
    migrated = _database_dump(database)
    _cli_startup(monkeypatch, workspace)
    assert _database_dump(database) == migrated


@pytest.mark.parametrize("private_profile", [False, True], ids=["inherited-provider", "private-profile"])
def test_startup_retains_removed_inline_models_used_by_partial_overrides(
    migration_home: Path, migration_workspaces: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch, team_runtime_manifest_path: Path, tmp_path: Path,
    capsys: pytest.CaptureFixture[str], private_profile: bool,
) -> None:
    monkeypatch.setenv("BACKYARD_RUNTIME_MANIFEST", str(team_runtime_manifest_path))
    workspace = migration_workspaces[0]
    config_root = migration_home / "config"
    user = config_root / "workspace.jsonc"
    local = config_root / "workspace_local.jsonc"
    install_user_configuration(config_root=config_root, profile="default", workspace_root=workspace)
    legacy_inline = tmp_path / "old" / "workspace_inline.jsonc"
    old = read_jsonc_object(Path("configs/workspace_inline.jsonc"))
    llm = old["settings"]["workspace"]["llm"]
    profiles = old.setdefault("profiles", {})
    model = {"model": "sample-model", "config_ref": "context:provider/old-provider"}
    llm["providers"].update({
        "old-provider": {"models": {"default": model}, "config_ref": "#/profiles/old"},
        "unused-provider": {"models": {}, "config_ref": "#/profiles/old"},
    })
    llm["model_plans"]["old-plan"] = {
        "name": "Original plan", "primary": {"provider_id": "old-provider", "model_id": "default"},
    }
    profiles["old"] = {"extends": "context:workspace", "settings": {"model_options": {
        "endpoint": "https://example.invalid/v1", "custom_llm_provider": "openai",
        "api_key": "${BACKYARD_TEST_INLINE_PROVIDER}",
        "api_mode": {"protocol": "chat_completions"},
    }}}
    _write(legacy_inline, old)
    documents = read_jsonc_object(local)
    provider_override = {"name": "My provider"}
    if private_profile:
        provider_override["config_ref"] = "#/profiles/private"
        documents["profiles"] = {"private": {"extends": "builtin:workspace#/profiles/old", "settings": {
            "model_options": {"api_key": "${BACKYARD_TEST_PRIVATE_PROVIDER}"},
        }}}
    documents["settings"] = {"workspace": {"llm": {
        "providers": {"old-provider": provider_override},
        "model_plans": {"old-plan": {"name": "My plan"}},
    }}}
    _write(local, documents)
    original = local.read_bytes()
    monkeypatch.setattr(runtime_logging_migration, "_CONFIG_0_0_83_INLINE", hashlib.sha256(legacy_inline.read_bytes()).hexdigest())
    with WorkspaceStateStore(workspace_root=workspace) as store:
        service = ConfigService(config_path=user, workspace_root=workspace,
                                inline_config_path=legacy_inline, workspace_state_store=store)
        service.validate_workspace_config()
        active = store.get_active_config_snapshot("workspace")
        assert active is not None
        monkeypatch.setattr(runtime_logging_migration, "_CONFIG_0_0_83_FROZEN_INLINE",
                            config_revision(active.source_baseline["inline"]["document"]))

    if private_profile:
        conflict = read_jsonc_object(local)
        conflict["profiles"]["old"] = {"settings": {}}
        _write(local, conflict)
        conflicting_bytes = local.read_bytes()
        with pytest.raises(ValueError, match="同名用户定义冲突"):
            _cli_startup(monkeypatch, workspace)
        assert local.read_bytes() == conflicting_bytes
        assert not (config_root / ".runtime-logging-migration.json").exists()
        local.write_bytes(original)

    plan = preview_runtime_logging_migration(backyard_home=migration_home, workspaces=(workspace,))
    assert list(plan.retained_model_files) == [local]
    _cli_startup(monkeypatch, workspace, "--preview")
    assert local.read_bytes() == original
    _cli_startup(monkeypatch, workspace)
    assert any(path.read_bytes() == original for path in (config_root / "runtime-logging-migrations").glob("*/*.before"))
    saved = read_jsonc_object(local)
    assert saved["settings"]["workspace"]["llm"] == {
        "providers": {"old-provider": {"models": {"default": model}, "config_ref": "#/profiles/old", **provider_override}},
        "model_plans": {"old-plan": {"name": "My plan", "primary": {"provider_id": "old-provider", "model_id": "default"}}},
    }
    assert set(saved["profiles"]) == ({"old", "private"} if private_profile else {"old"})
    assert saved["profiles"]["old"]["settings"]["model_options"]["api_key"] == "${BACKYARD_TEST_INLINE_PROVIDER}"
    if private_profile:
        assert saved["profiles"]["private"]["extends"] == "#/profiles/old"
        assert saved["profiles"]["private"]["settings"]["model_options"]["api_key"] == "${BACKYARD_TEST_PRIVATE_PROVIDER}"
    current = ConfigService(config_path=user, workspace_root=workspace)
    current.validate_workspace_config()
    assert current.get_snapshot().to_dict()["llm"]["model_plans"]["old-plan"]["name"] == "My plan"
    journal = config_root / ".runtime-logging-migration.json"
    completed = journal.read_bytes()
    capsys.readouterr()
    _cli_startup(monkeypatch, workspace)
    assert journal.read_bytes() == completed


@pytest.mark.parametrize("shared", [True, False], ids=["shared-parent", "conflicting-binding"])
def test_startup_migration_retires_legacy_team_in_explicit_parent(
    migration_home: Path, migration_workspaces: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch, shared: bool, team_runtime_manifest_path: Path,
) -> None:
    monkeypatch.setenv("BACKYARD_RUNTIME_MANIFEST", str(team_runtime_manifest_path))
    workspace = migration_workspaces[0]
    config_root = migration_home / "config"
    install_user_configuration(config_root=config_root, profile="default", workspace_root=workspace)
    entry = config_root / "workspace_local.jsonc" if shared else workspace / ".bkyd/workspace.jsonc"
    original_parent = read_jsonc_object(entry)["extends"]
    parent = entry.with_name("team-parent.jsonc")
    _write(parent, {
        "config_version": WORKSPACE_CONFIG_VERSION, "extends": original_parent,
        "settings": {"workspace": {"runtime": {"team": {"enabled": False}}}},
    })
    settings = {} if shared else {"workspace": {"plugins": {"runtime": {"entries": [{
        "package_id": "backyard.team", "plugin_id": "team", "package_version": "@bundled", "enabled": True,
    }]}}}}
    _write(entry, {
        "config_version": WORKSPACE_CONFIG_VERSION, "extends": "./team-parent.jsonc", "settings": settings,
    })
    original = parent.read_bytes()
    entry_before = entry.read_bytes()
    _cli_startup(monkeypatch, workspace, "--preview")
    assert parent.read_bytes() == original
    _cli_startup(monkeypatch, workspace)
    assert entry.read_bytes() == entry_before
    assert read_jsonc_object(parent)["settings"]["workspace"] == {"runtime": {}}
    assert any(backup.read_bytes() == original
               for backup in (config_root / "runtime-logging-migrations").glob("*/*.before"))


def test_startup_migration_keeps_unknown_team_configuration(
    migration_home: Path, migration_workspaces: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = migration_workspaces[0]
    install_user_configuration(config_root=migration_home / "config", profile="default", workspace_root=workspace)
    entry = workspace / ".bkyd/workspace.jsonc"
    _write(entry, {**read_jsonc_object(entry), "settings": {
        "workspace": {"runtime": {"team": {"enabled": False, "unknown": True}}},
    }})
    original = entry.read_bytes()
    with pytest.raises(ValueError, match=r"runtime\.team.*结构未识别.*workspace\.jsonc"):
        _cli_startup(monkeypatch, workspace)
    assert entry.read_bytes() == original


@pytest.mark.parametrize("kind", ["source", "active", "pending"])
@pytest.mark.parametrize("version", [1, 2, 3])
def test_unsupported_workspace_database_facts_are_preserved_without_baseline(
    migration_home: Path, migration_workspaces: tuple[Path, Path], workspace_store: WorkspaceStateStore,
    kind: str, version: int,
) -> None:
    secret = "test-provider-secret-must-not-appear"
    payload = {"config_version": version, "llm": {"api_key": secret}}
    if kind == "source":
        workspace_store.sync_config_source(config_key="workspace_root_mutable_override", uri=None,
            config_version=version, presence="present", payload=payload, layer_digest="frozen-file-byte-digest")
    elif kind == "active":
        _active(workspace_store, "workspace", payload)
    else:
        workspace_store.create_pending_config_candidate(config_domain="workspace", candidate_id="old",
            idempotency_key="old", payload=payload, source_baseline={}, candidate_digest=config_revision(payload),
            effective_digest=config_revision(payload), target_generation=None, fencing_token=None, state="candidate_validated")
    before = _database_dump(workspace_store.path)
    with pytest.raises(ValueError, match="缺少已验收升级基线") as failure:
        preview_runtime_logging_migration(backyard_home=migration_home, workspaces=(migration_workspaces[0],))
    assert secret not in str(failure.value)
    assert _database_dump(workspace_store.path) == before
    workspace_store.close()
    with pytest.raises(ValueError, match="缺少已验收升级基线"):
        commit_runtime_logging_migration(backyard_home=migration_home, workspaces=(migration_workspaces[0],))
    assert _database_dump(workspace_store.path) == before
    assert not (migration_home / "config/.runtime-logging-migration.json").exists()


def test_workspace_active_format_version_cannot_be_hidden_by_a_current_payload(
    migration_home: Path, migration_workspaces: tuple[Path, Path], workspace_store: WorkspaceStateStore,
) -> None:
    workspace_store.ensure_active_config_snapshot(config_domain="workspace", payload={"config_version": WORKSPACE_CONFIG_VERSION},
        source_baseline={}, source_generation=0, layer_revisions={}, layer_digests={},
        effective_digest="old-format", secret_bindings={}, schema_version=3)
    before = _database_dump(workspace_store.path)
    with pytest.raises(ValueError, match="缺少已验收升级基线"):
        preview_runtime_logging_migration(backyard_home=migration_home, workspaces=(migration_workspaces[0],))
    assert _database_dump(workspace_store.path) == before


@pytest.mark.parametrize("state", ["candidate_validated", "pending_restart", "conflict", "recovery_required"])
def test_unsettled_candidates_claims_and_journals_are_reported_without_mutation(
    migration_home: Path, migration_workspaces: tuple[Path, Path], workspace_store: WorkspaceStateStore, state: str,
) -> None:
    candidate = workspace_store.create_pending_config_candidate(
        config_domain="workspace", candidate_id="candidate", idempotency_key="preview-candidate",
        payload={"config_version": WORKSPACE_CONFIG_VERSION}, source_baseline={}, candidate_digest="candidate-digest",
        effective_digest="effective-digest", target_generation=None, fencing_token=None, state="candidate_validated",
    )
    workspace_store.acquire_config_apply_claim(
        config_domain="workspace", candidate_id="candidate", attempt_id="attempt", apply_id="apply",
        owner="preview-test", base_active_revision=None, target_generation=None,
    )
    workspace_store.start_config_apply_journal(
        config_domain="workspace", apply_id="apply", candidate_id="candidate", attempt_id="attempt",
        owner="preview-test", base_active_revision=None, pending_revision=candidate.pending_revision,
        source_baseline={}, active_baseline={},
    )
    # 查询测试允许准备状态；不冒充执行、热更新或恢复验收。
    with closing(workspace_store.connection()) as connection, connection:
        connection.execute("UPDATE config_pending_candidate SET state = ?", (state,))
    before = _database_dump(workspace_store.path)
    plan = preview_runtime_logging_migration(backyard_home=migration_home, workspaces=(migration_workspaces[0],))
    assert {(item["kind"], item["state"]) for item in plan.unsettled} == {
        ("candidate", state), ("apply", "applying"), ("claim", "claimed"),
    }
    assert _database_dump(workspace_store.path) == before


def test_readonly_preview_observes_committed_wal_without_checkpointing(
    migration_home: Path, migration_workspaces: tuple[Path, Path], workspace_store: WorkspaceStateStore,
) -> None:
    _active(workspace_store, "workspace", {"config_version": WORKSPACE_CONFIG_VERSION})
    with closing(workspace_store.connection()) as writer:
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        original = workspace_store.path.read_bytes()
        writer.execute("UPDATE config_active_snapshot SET payload_json = ?, effective_digest = ?",
                       (json.dumps({"config_version": WORKSPACE_CONFIG_VERSION}), "wal-effective-digest"))
        writer.commit()
        assert workspace_store.path.read_bytes() == original
        wal_path = Path(f"{workspace_store.path}-wal")
        wal = wal_path.read_bytes()
        assert wal
        plan = preview_runtime_logging_migration(backyard_home=migration_home, workspaces=(migration_workspaces[0],))
        assert plan.settings is None
        assert next(item.digest for item in plan.inputs if item.kind == "active") == "wal-effective-digest"
        assert workspace_store.path.read_bytes() == original
        assert wal_path.read_bytes() == wal


def test_cli_uses_selected_gateway_database_and_reports_legacy_layout(
    migration_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "selected-gateway"
    with GatewayStateStore(path=root / "gateway.sqlite") as store:
        _active(store, "gateway", {"config_version": 2, "logging": {"runtime": {"level": "error"}}})
    _write(migration_home / "config/backyard.jsonc", {"logger": {"level": "debug"}})
    monkeypatch.setenv("BACKYARD_GATEWAY_ROOT", str(root))
    _cli(monkeypatch, "--preview")
    report = json.loads(capsys.readouterr().out)
    assert any(source["source"].startswith(str(root / "gateway.sqlite")) for source in report["sources"])
    assert report["unsettled"][0]["kind"] == "legacy_layout"
    assert not (migration_home / "config/gateway.jsonc").exists()


def test_cli_migrates_gateway_and_backs_up_original_bytes(
    migration_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    path = migration_home / "config/gateway.jsonc"
    _write(path, {"config_version": 4, "logging": {"runtime": {"level": "debug"}}})
    original = path.read_bytes()
    _cli(monkeypatch)
    report = json.loads(capsys.readouterr().out)
    assert report["state"] == "completed"
    assert any(item.read_bytes() == original for item in Path(report["backup_root"]).glob("file-*.before"))
    document = read_jsonc_object(path)
    assert document["config_version"] == 6
    assert document["settings"]["gateway"]["logging"]["runtime"]["level"] == "debug"
    assert not (migration_home / "state/gateway/gateway.sqlite").exists()


def test_cli_accepts_multiple_explicit_workspaces_and_choices(
    migration_home: Path, migration_workspaces: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    first, second = migration_workspaces
    _write(first / ".bkyd/workspace.jsonc", {"config_version": WORKSPACE_CONFIG_VERSION, "settings": {}})
    _write(second / ".bkyd/workspace.jsonc", {"config_version": WORKSPACE_CONFIG_VERSION, "settings": {}})
    _cli(monkeypatch, "--preview", "--workspace", str(first), "--migration-workspace", str(second),
         "--level", "warning", "--pretty", "false")
    report = json.loads(capsys.readouterr().out)
    assert report["settings"] == report["explicit_choices"] == {"level": "warning", "pretty": False}
    assert report["conflicts"] == []
    assert sum(source["legacy_logger"] for source in report["sources"]) == 0
    assert not migration_home.exists()


def test_sqlite_source_version_is_validated_even_without_payload_version(
    migration_home: Path, migration_workspaces: tuple[Path, Path], workspace_store: WorkspaceStateStore,
) -> None:
    workspace_store.sync_config_source(
        config_key="workspace_mutable_override", uri=None, config_version=WORKSPACE_CONFIG_VERSION + 1,
        presence="present", payload={"logger": {"level": "info"}}, layer_digest="future-version",
    )
    with pytest.raises(ValueError, match="缺少已验收升级基线"):
        preview_runtime_logging_migration(backyard_home=migration_home, workspaces=(migration_workspaces[0],))


@pytest.mark.parametrize("state", ["committed", "failed", "compensated", "recovery_required"])
def test_completed_journals_remain_history_and_active_recovery_is_reported(
    migration_home: Path, migration_workspaces: tuple[Path, Path], workspace_store: WorkspaceStateStore, state: str,
) -> None:
    _active(workspace_store, "workspace", {"config_version": WORKSPACE_CONFIG_VERSION})
    workspace_store.start_config_apply_journal(
        config_domain="workspace", apply_id="historical", candidate_id="old", attempt_id="attempt",
        owner="preview-test", base_active_revision=None, pending_revision=None,
        source_baseline={}, active_baseline={},
    )
    workspace_store.update_config_apply_journal(apply_id="historical", expected_state="applying", state=state)
    workspace_store.mark_active_config_snapshot_recovery_required(config_domain="workspace", error="requires original owner")
    before = _database_dump(workspace_store.path)
    plan = preview_runtime_logging_migration(backyard_home=migration_home, workspaces=(migration_workspaces[0],))
    expected = {("active", "recovery_required")}
    if state == "recovery_required":
        expected.add(("apply", state))
    assert {(item["kind"], item["state"]) for item in plan.unsettled} == expected
    assert _database_dump(workspace_store.path) == before


def test_missing_explicit_workspace_fails_without_creating_it(migration_home: Path, tmp_path: Path) -> None:
    workspace = tmp_path / "missing-workspace"
    with pytest.raises(NotADirectoryError, match="显式迁移工作区不存在"):
        preview_runtime_logging_migration(backyard_home=migration_home, workspaces=(workspace,))
    assert not workspace.exists()
    assert not migration_home.exists()


def test_migration_flags_are_not_silently_accepted_by_other_actions(
    migration_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("sys.argv", ["backyard", "doctor", "--preview"])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert not migration_home.exists()


def _legacy_payload() -> dict[str, object]:
    return {"config_version": 1, "logger": {"level": "info", "pretty": True}}




def test_legacy_workspace_source_and_active_are_not_reconstructed_from_inline_defaults(
    migration_home: Path, migration_workspaces: tuple[Path, Path], workspace_store: WorkspaceStateStore,
    legacy_model_configuration: dict[str, object],
) -> None:
    first = migration_workspaces[0]
    path = first / ".bkyd/workspace.jsonc"
    payload = legacy_model_configuration
    _write(path, payload)
    original = path.read_bytes()
    source = workspace_store.sync_config_source(config_key="workspace_root_mutable_override", uri=None,
        config_version=2, presence="present", payload=payload, layer_digest=hashlib.sha256(original).hexdigest())
    workspace_store.ensure_active_config_snapshot(config_domain="workspace", payload=payload,
        source_baseline={source.config_key: {"presence": "present", "layer_digest": source.layer_digest}},
        source_generation=source.source_generation, layer_revisions={source.config_key: source.layer_revision},
        layer_digests={source.config_key: source.layer_digest}, effective_digest=config_revision(payload),
        secret_bindings={}, schema_version=2)
    before = _database_dump(workspace_store.path)
    workspace_store.close()
    with pytest.raises(ValueError, match="缺少已验收升级基线"):
        commit_runtime_logging_migration(backyard_home=migration_home, workspaces=(first,))
    assert path.read_bytes() == original
    assert _database_dump(workspace_store.path) == before
    assert not (migration_home / "config/.runtime-logging-migration.json").exists()






def test_live_owner_blocks_migration_before_publishing_any_configuration(
    migration_home: Path, migration_workspaces: tuple[Path, Path], workspace_store: WorkspaceStateStore,
) -> None:
    first = migration_workspaces[0]
    path = first / ".bkyd/workspace.jsonc"
    _write(path, {"config_version": WORKSPACE_CONFIG_VERSION, "settings": {}})
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="已被另一个进程占用"):
        commit_runtime_logging_migration(backyard_home=migration_home, workspaces=(first,))
    assert path.read_bytes() == before
    assert not (migration_home / "config/gateway.jsonc").exists()


def test_unmigrated_workspace_is_rejected_before_writing_legacy_source(
    migration_workspaces: tuple[Path, Path], workspace_store: WorkspaceStateStore,
) -> None:
    from app.services.infrastructure.config_service import ConfigService

    path = migration_workspaces[0] / ".bkyd/workspace.jsonc"
    _write(path, {"logger": {"level": "info"}})
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=path, workspace_root=migration_workspaces[0], workspace_state_store=workspace_store)
    with pytest.raises(ValueError, match="配置节点校验失败"):
        service.get_snapshot()
    assert workspace_store.get_source_layer("workspace_mutable_override") is None




@pytest.mark.parametrize("registered", [False, True])
def test_gateway_connection_ids_are_frozen_once_and_reuse_existing_identity(
    migration_home: Path, gateway_store: GatewayStateStore, registered: bool,
) -> None:
    path = migration_home / "config/gateway.jsonc"
    connection = {"kind": "remote_gateway", "host": "example.test", "username": "developer", "private_key_path": "~/.ssh/key"}
    _write(path, {"config_version": 1, "workspaces": [connection]})
    if registered:
        gateway_store.set_config(config_key="gateway_connection_ids", config_version=4, payload={"entries": [
            {"connection_id": "connection_original", "fingerprint": ["example.test", 22, "developer", "~/.ssh/key", None, 8014]},
        ]})
    gateway_store.close()
    commit_runtime_logging_migration(backyard_home=migration_home)
    migrated = json.loads(path.read_text())
    identity = migrated["settings"]["gateway"]["workspaces"][0]["connection_id"]
    assert identity
    if registered:
        assert identity == "connection_original"
    assert migrated["config_version"] == 6
    assert commit_runtime_logging_migration(backyard_home=migration_home)["state"] == "unchanged"
    assert json.loads(path.read_text())["settings"]["gateway"]["workspaces"][0]["connection_id"] == identity


def test_shared_source_pending_fanout_blocks_explicit_migration(migration_home: Path) -> None:
    from app.services.infrastructure.config.source_owner import WorkspaceSourceOwner

    owner = WorkspaceSourceOwner(path=migration_home / "config/workspace-source.sqlite")
    owner.observe(uri=None, presence="present", layer_digest="old", origin="test")
    owner.prepare_fanout(workspace_id="workspace_awaiting", after_generation=0)
    report = preview_runtime_logging_migration(backyard_home=migration_home).report()
    unsettled = cast(list[dict[str, str]], report["unsettled"])
    assert unsettled[0]["kind"] == "source_fanout"
    with pytest.raises(ValueError, match="未结算配置"):
        commit_runtime_logging_migration(backyard_home=migration_home)
    assert not (migration_home / "config/gateway.jsonc").exists()


@pytest.mark.parametrize("registered", [False, True])
def test_cli_upgrades_v3_connection_ledger_and_restores_exact_original(
    migration_home: Path, gateway_store: GatewayStateStore, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], registered: bool,
) -> None:
    path = migration_home / "config/gateway.jsonc"
    remote = {"kind": "remote_gateway", "host": "example.test", "username": "developer", "private_key_path": "~/.ssh/key"}
    entries = [{"connection_id": "connection_original", "fingerprint": ["example.test", 22, "developer", "~/.ssh/key", None, 8014]}] if registered else []
    payload = {"config_version": 1, "workspaces": [remote] if registered else []}
    _write(path, payload)
    raw = path.read_bytes()
    gateway_store.set_config(config_key="gateway_connection_ids", config_version=3, payload={"entries": entries})
    gateway_store.set_config(config_key="unrelated_setting", config_version=17, payload={"preserve": True})
    gateway_store.sync_config_source(config_key="gateway_mutable_override", uri=None, config_version=1,
        presence="present", payload=payload, layer_digest=hashlib.sha256(raw).hexdigest())
    before = _database_dump(gateway_store.path)
    gateway_store.close()

    _cli(monkeypatch, "--preview")
    preview = json.loads(capsys.readouterr().out)
    assert any(item["source"].endswith("#connection_identity:gateway_connection_ids") and item["config_version"] == 3
               for item in preview["sources"])
    assert "connection_original" not in json.dumps(preview)
    assert _database_dump(gateway_store.path) == before and path.read_bytes() == raw
    _cli(monkeypatch)
    report = json.loads(capsys.readouterr().out)
    assert report["state"] == "completed"
    with GatewayStateStore(path=gateway_store.path) as store:
        ledger = store.get_config("gateway_connection_ids")
        assert ledger is not None and ledger.config_version == 4 and ledger.payload == {"entries": entries}
        assert store.get_config("unrelated_setting").payload == {"preserve": True}
        assert store.get_active_config_snapshot("gateway") is None
        if registered:
            assert json.loads(path.read_text())["settings"]["gateway"]["workspaces"][0]["connection_id"] == "connection_original"
    after = _database_dump(gateway_store.path)
    _cli(monkeypatch)
    assert json.loads(capsys.readouterr().out)["state"] == "unchanged"
    assert _database_dump(gateway_store.path) == after
    _cli(monkeypatch, "--restore")
    assert json.loads(capsys.readouterr().out)["state"] == "restored"
    assert _database_dump(gateway_store.path) == before and path.read_bytes() == raw


@pytest.mark.parametrize("restore", [False, True])
def test_v3_connection_ledger_can_resume_or_restore_after_database_publication(
    migration_home: Path, gateway_store: GatewayStateStore, monkeypatch: pytest.MonkeyPatch, restore: bool,
) -> None:
    import configs.maintenance.runtime_logging_commit as commit

    gateway_store.set_config(config_key="gateway_connection_ids", config_version=3, payload={"entries": []})
    before = _database_dump(gateway_store.path)
    gateway_store.close()
    write = commit.atomic_write

    def interrupted(path: Path, content: bytes, mode: int) -> None:
        if path == migration_home / "config/workspace_schema.jsonc":
            raise OSError("注入连接身份发布后中断")
        write(path, content, mode)

    with monkeypatch.context() as patch:
        patch.setattr(commit, "atomic_write", interrupted)
        with pytest.raises(OSError, match="连接身份发布后中断"):
            commit_runtime_logging_migration(backyard_home=migration_home)
    with pytest.raises(RuntimeError, match="禁止读取部分迁移状态"):
        GatewayStateStore(path=gateway_store.path)
    report = commit_runtime_logging_migration(backyard_home=migration_home, restore=restore)
    assert report["state"] == ("restored" if restore else "completed")
    if restore:
        assert _database_dump(gateway_store.path) == before
    else:
        with GatewayStateStore(path=gateway_store.path) as store:
            assert store.get_config("gateway_connection_ids").config_version == 4


@pytest.mark.parametrize(("version", "payload"), [
    (2, {"entries": []}), (5, {"entries": []}),
    (3, {"entries": [], "migration": {"state": "completed", "backup_path": "/unrelated/backup"}}),
    (3, {"entries": [{"connection_id": "same", "fingerprint": []}] * 2}),
])
def test_invalid_connection_ledger_is_rejected_in_preview_without_writes(
    migration_home: Path, gateway_store: GatewayStateStore, version: int, payload: dict[str, object],
) -> None:
    gateway_store.set_config(config_key="gateway_connection_ids", config_version=version, payload=payload)
    before = _database_dump(gateway_store.path)
    gateway_store.close()
    with pytest.raises(ValueError, match="connection_id"):
        preview_runtime_logging_migration(backyard_home=migration_home)
    with pytest.raises(ValueError, match="connection_id"):
        commit_runtime_logging_migration(backyard_home=migration_home)
    assert _database_dump(gateway_store.path) == before
    assert not (migration_home / "config/gateway.jsonc").exists()


def test_unsupported_workspace_migration_preserves_shared_source_owner_history(
    migration_home: Path, migration_workspaces: tuple[Path, Path], workspace_store: WorkspaceStateStore,
) -> None:
    from app.core.workspace_identity import load_or_create_workspace_id
    from app.services.infrastructure.config.source_owner import WorkspaceSourceOwner

    first = migration_workspaces[0]
    workspace_id = load_or_create_workspace_id(first)
    path = migration_home / "config/workspace.jsonc"
    payload = _legacy_payload()
    _write(path, payload)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    layer = workspace_store.sync_config_source(config_key="workspace_mutable_override", uri=None,
        config_version=1, presence="present", payload=payload, layer_digest=digest)
    _active(workspace_store, "workspace", payload)
    owner = WorkspaceSourceOwner(path=migration_home / "config/workspace-source.sqlite")
    observed = owner.observe(uri=None, presence="present", layer_digest=digest, origin="historical-runtime")
    owner.prepare_fanout(workspace_id=workspace_id, after_generation=0)
    owner.record_fanout(source_generation=observed.source_generation, workspace_id=workspace_id,
        status="applied", layer_revision=layer.layer_revision, layer_digest=digest)
    history = owner.list_journal()
    workspace_store.close()
    with pytest.raises(ValueError, match="缺少已验收升级基线"):
        commit_runtime_logging_migration(backyard_home=migration_home, workspaces=(first,))
    assert owner.list_journal() == history
    assert owner.list_fanout(source_generation=observed.source_generation)[0].status == "applied"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest


def test_gateway_v3_migration_retires_generator_config_with_backup(migration_home: Path) -> None:
    path = migration_home / "config/gateway.jsonc"
    _write(path, {"config_version": 3, "features": {"session_generators": {"poll_interval_seconds": 3}},
                  "logging": {"runtime": {"level": "debug", "pretty": False}}})
    original = path.read_bytes()
    preview = preview_runtime_logging_migration(backyard_home=migration_home).report()
    assert preview["target_config_versions"]["gateway"] == 6
    assert path.read_bytes() == original
    result = commit_runtime_logging_migration(backyard_home=migration_home)
    migrated = json.loads(path.read_text())
    assert migrated["config_version"] == 6 and "session_generators" not in migrated["settings"]["gateway"]["features"]
    assert migrated["settings"]["gateway"]["logging"]["runtime"] == {"level": "debug", "pretty": False}
    assert result["state"] == "completed"
    assert commit_runtime_logging_migration(backyard_home=migration_home)["state"] == "unchanged"
