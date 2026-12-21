"""固定 dev Workspace 的活动配置和重启候选独立升级。"""

import json
from pathlib import Path

import pytest

from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from configs.installer import install_user_configuration
from configs.maintenance.startup import prepare_startup_migrations
from configs.runtime import read_jsonc_object


@pytest.fixture
def dev_snapshot(tmp_path, monkeypatch):
    home, root = tmp_path / "home", tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setenv("BOXTEAM_HOME", str(home))
    user = home / "config/workspace.jsonc"
    install_user_configuration(config_root=user.parent, profile="default", workspace_root=root)
    active_path = root / ".boxteam/workspace.jsonc"
    active_document = read_jsonc_object(active_path)
    inline = read_jsonc_object(Path.cwd() / "configs/workspace_inline.jsonc")
    inline["settings"]["workspace"].pop("logging")
    old_inline = tmp_path / "workspace_inline.jsonc"
    old_inline.write_text(json.dumps(inline), encoding="utf-8")
    with WorkspaceStateStore(workspace_root=root) as store:
        service = ConfigService(config_path=user, workspace_root=root, workspace_state_store=store,
                                inline_config_path=old_inline)

        def frozen_legacy(snapshot):
            baseline, generation, revisions, digests = service._source_baseline(snapshot)
            source, = (layer for layer in baseline.values() if layer["layer"] == "inline")
            source["document"]["settings"]["workspace"]["runtime"]["team"] = {"enabled": True}
            payload = snapshot.to_dict()
            payload["runtime"]["team"] = {"enabled": True}
            return payload, baseline, generation, revisions, digests

        snapshot = service._build_candidate_snapshot(import_sources=False)
        payload, baseline, generation, revisions, digests = frozen_legacy(snapshot)
        assert "logging" not in payload
        active = store.ensure_active_config_snapshot(config_domain="workspace", payload=payload,
            source_baseline=baseline, source_generation=generation, layer_revisions=revisions, layer_digests=digests,
            effective_digest=snapshot.revision, secret_bindings={}, schema_version=7)
        pending_document = {**active_document, "settings": {"workspace": {
            "runtime": {"browser": {"recording_max_bytes": 536870912}},
            "logging": {"llm_requests": {"retention": {"max_records": 8}}},
        }}}
        active_path.write_text(json.dumps(pending_document), encoding="utf-8")
        candidate = service._build_candidate_snapshot(import_sources=False)
        payload, baseline, generation, _, _ = frozen_legacy(candidate)
        store.create_pending_config_candidate(
            config_domain="workspace", candidate_id="dev-pending", idempotency_key="dev-pending",
            payload=payload, source_baseline=baseline, candidate_digest=candidate.revision,
            effective_digest=candidate.revision, target_generation=None, fencing_token=None,
            state="candidate_validated", base_active_revision=active.active_revision, source_generation=generation,
        )
    return home, root, user, active.active_revision


def test_dev_frozen_workspace_upgrades_active_and_pending_independently(dev_snapshot):
    home, root, user, old_revision = dev_snapshot
    options = {"boxteam_home": home, "gateway_root": home / "state/gateway", "workspaces": (root,), "project_root": Path.cwd()}
    entry = root / ".boxteam/workspace.jsonc"
    original = entry.read_bytes()
    assert prepare_startup_migrations(preview=True, **options)["configuration"]["state"] == "migration_required"
    report = prepare_startup_migrations(**options)["configuration"]
    assert Path(report["backup_root"]).is_dir()
    assert entry.read_bytes() == original
    with WorkspaceStateStore(workspace_root=root) as store:
        service = ConfigService(config_path=user, workspace_root=root, workspace_state_store=store)
        service.validate_workspace_config()
        assert service.get_llm_request_log_limits("agent") == (1, 1024**2)
        active = store.get_active_config_snapshot("workspace")
        pending = store.get_pending_config_candidate(config_domain="workspace")
        assert active.active_revision > old_revision and pending.base_active_revision == active.active_revision
        snapshot = service._build_persisted_snapshot(pending, loaded_source="pending")
        assert snapshot.to_dict()["logging"]["llm_requests"]["retention"] == {"max_records": 8, "max_bytes": 1024**2}
        assert snapshot.to_dict()["runtime"]["browser"] != active.payload["runtime"]["browser"]
        assert all("team" not in value["runtime"] for value in (active.payload, snapshot.to_dict()))
    assert "configuration" not in prepare_startup_migrations(**options)


def test_dev_custom_chain_keeps_explicit_quota_and_skips_inline(tmp_path, monkeypatch):
    home, root = tmp_path / "home", tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setenv("BOXTEAM_HOME", str(home))
    user = home / "config/workspace.jsonc"
    install_user_configuration(config_root=user.parent, profile="default", workspace_root=root)
    entry = root / ".boxteam/workspace.jsonc"
    document = read_jsonc_object(Path.cwd() / "configs/workspace_inline.jsonc")
    limits = document["settings"]["workspace"]["logging"]["llm_requests"]["retention"]
    limits.update(max_records=9, max_bytes=512 * 1024)
    entry.write_text(json.dumps(document), encoding="utf-8")
    with WorkspaceStateStore(workspace_root=root) as store:
        service = ConfigService(config_path=user, workspace_root=root, workspace_state_store=store)
        service.validate_workspace_config()
        active = store.get_active_config_snapshot("workspace")
        assert active and all(layer["layer"] != "inline" for layer in active.source_baseline.values())

    options = {"boxteam_home": home, "gateway_root": home / "state/gateway", "workspaces": (root,), "project_root": Path.cwd()}
    assert "configuration" not in prepare_startup_migrations(**options)
    with WorkspaceStateStore(workspace_root=root) as store:
        service = ConfigService(config_path=user, workspace_root=root, workspace_state_store=store)
        service.validate_workspace_config()
        assert service.get_llm_request_log_limits("session_naming") == (9, 512 * 1024)
        assert store.get_active_config_snapshot("workspace").active_revision == active.active_revision
