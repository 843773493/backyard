"""固定来源的 Workspace 活动配置和重启候选独立升级。"""

import json
import subprocess
from pathlib import Path

import pytest

from app.agents import builtin_tool_registry
from app.agents.policy.tool_capability import ToolMetadata
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from configs.installer import install_user_configuration
from configs.maintenance.startup import prepare_startup_migrations
from configs.runtime import read_jsonc_object


@pytest.mark.parametrize("override", ["none", "user", "user_local", "agent", "workspace", "unknown"])
def test_insiders_memory_confirmation_preserves_explicit_policy(
    tmp_path, monkeypatch, insiders_inline, runtime_manifest_path, override,
):
    home, root = tmp_path / "home", tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setenv("BACKYARD_HOME", str(home))
    user = home / "config/workspace.jsonc"
    install_user_configuration(config_root=user.parent, profile="default", workspace_root=root)
    entry = root / ".bkyd/workspace.jsonc"
    local = user.with_name("workspace_local.jsonc")
    policy = {"confirmation_required": ["manage_memory"]}
    if override == "unknown":
        document = read_jsonc_object(insiders_inline)
        document["settings"]["workspace"]["agents"]["memory"]["name"] = "自定义记忆助手"
        insiders_inline.write_text(json.dumps(document))
    elif override != "none":
        path = {"user": user, "user_local": local}.get(override, entry)
        document = read_jsonc_object(path)
        settings = document.setdefault("settings", {}).setdefault("workspace", {})
        if override == "agent":
            settings["agents"] = {"memory": {"tools": policy}}
        else:
            settings["tooling"] = {"restrictions": policy}
        path.write_text(json.dumps(document))
    if override == "user_local":
        insiders_inline.write_bytes(insiders_inline.read_bytes().replace(b"\n", b"\r\n"))
    original = user.read_bytes(), local.read_bytes(), entry.read_bytes()
    metadata = ToolMetadata("manage_memory", "custom", "extension", "memory")
    with WorkspaceStateStore(workspace_root=root) as store, monkeypatch.context() as old:
        manifest = tmp_path / "runtime-manifest.json"
        manifest.write_text(json.dumps({**json.loads(runtime_manifest_path.read_bytes()), "version": "1.0.23-insiders"}))
        old.setenv("BACKYARD_RUNTIME_MANIFEST", str(manifest))
        service = ConfigService(config_path=user, workspace_root=root, workspace_state_store=store,
                                inline_config_path=insiders_inline)
        service.validate_workspace_config()
        assert service.get_tool_policy_resolver("memory").resolve(metadata).confirmation_required
        before = store.get_active_config_snapshot("workspace")
    if override == "none":
        source = "d35ea6a012424ce71014b0a1d14e5f67af5f8fe0:configs/workspace_schema.jsonc"
        user.with_name("workspace_schema.jsonc").write_bytes(subprocess.check_output(["git", "cat-file", "blob", source], timeout=10))
    options = {"backyard_home": home, "gateway_root": home / "state/gateway", "workspaces": (root,), "project_root": Path.cwd()}
    preview = prepare_startup_migrations(preview=True, **options)
    with WorkspaceStateStore(workspace_root=root) as store:
        assert store.get_active_config_snapshot("workspace") == before
    if override == "unknown":
        assert "configuration" not in preview
    else:
        assert preview["configuration"]["state"] == "migration_required"
        assert Path(prepare_startup_migrations(**options)["configuration"]["backup_root"]).is_dir()
    with WorkspaceStateStore(workspace_root=root) as store:
        service = ConfigService(config_path=user, workspace_root=root, workspace_state_store=store)
        service.validate_workspace_config()
        assert service.get_tool_policy_resolver("memory").resolve(metadata).confirmation_required == (override != "none")
        active = store.get_active_config_snapshot("workspace")
        restrictions = active.source_baseline["inline"]["document"]["settings"]["workspace"]["tooling"]["restrictions"]
        assert restrictions["confirmation_required"] == (["manage_memory"] if override == "unknown" else [])
        if override != "unknown":
            service._verify_snapshot_sources(service.get_snapshot())
            assert active.source_baseline["inline"]["uri"] == service._inline_source_uri() != before.source_baseline["inline"]["uri"]
            origins = active.source_baseline["inline"]["value_origins"]
            assert ("/tooling/restrictions/confirmation_required" in origins) == (override in {"none", "agent"})
    assert original == (user.read_bytes(), local.read_bytes(), entry.read_bytes())
    assert "configuration" not in prepare_startup_migrations(**options)


@pytest.mark.parametrize("candidate_only", [False, True])
def test_insiders_rejects_unverified_restart_candidate(tmp_path, monkeypatch, insiders_inline, candidate_only):
    home, root = tmp_path / "home", tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setenv("BACKYARD_HOME", str(home))
    user = home / "config/workspace.jsonc"
    install_user_configuration(config_root=user.parent, profile="default", workspace_root=root)
    with WorkspaceStateStore(workspace_root=root) as store:
        service = ConfigService(config_path=user, workspace_root=root, workspace_state_store=store,
                                inline_config_path=insiders_inline)
        service.validate_workspace_config()
        active = store.get_active_config_snapshot("workspace")
        store.create_pending_config_candidate(
            config_domain="workspace", candidate_id="unverified", idempotency_key="unverified",
            payload=active.payload, source_baseline=active.source_baseline, candidate_digest="0" * 64,
            effective_digest=active.effective_digest if candidate_only else "0" * 64, target_generation=None, fencing_token=None,
            state="candidate_validated", base_active_revision=active.active_revision, source_generation=active.source_generation,
        )
        pending = store.get_pending_config_candidate(config_domain="workspace")
    for preview in (True, False):
        with pytest.raises(ValueError, match="原快照摘要不一致"):
            prepare_startup_migrations(preview=preview, backyard_home=home, gateway_root=home / "state/gateway",
                                       workspaces=(root,), project_root=Path.cwd())
        with WorkspaceStateStore(workspace_root=root) as store:
            assert store.get_active_config_snapshot("workspace") == active
            assert store.get_pending_config_candidate(config_domain="workspace") == pending


def test_insiders_134_retires_frozen_toolbar_defaults_without_granting_ui(tmp_path, monkeypatch):
    from configs.maintenance.runtime_logging_storage import INSIDERS_134_CONFIG_SOURCE

    home, root = tmp_path / "home", tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setenv("BACKYARD_HOME", str(home))
    user = home / "config/workspace.jsonc"
    install_user_configuration(config_root=user.parent, profile="default", workspace_root=root)
    inline = tmp_path / "workspace_inline.jsonc"
    schema = user.with_name("workspace_schema.jsonc")
    current_schema = schema.read_bytes()
    for target in (inline, schema):
        source = f"{INSIDERS_134_CONFIG_SOURCE}:configs/{target.name}"
        target.write_bytes(subprocess.check_output(["git", "cat-file", "blob", source], timeout=10))
    entry = root / ".bkyd/workspace.jsonc"
    document = read_jsonc_object(entry)
    document.setdefault("settings", {}).setdefault("workspace", {}).setdefault("agents", {})["default"] = {
        "tools": {"denylist": ["search_settings"]},
    }
    entry.write_text(json.dumps(document), encoding="utf-8")
    original = entry.read_bytes()
    with WorkspaceStateStore(workspace_root=root) as store, monkeypatch.context() as old:
        factories = dict(builtin_tool_registry._BUILTIN_TOOL_FACTORIES)
        # 仅重建旧版本的配置快照；切到候选前恢复真实工具注册表。
        factories.update({name: factories["workbench_ui"] for name in ("workbench_settings", "workspace_management")})
        old.setattr(builtin_tool_registry, "_BUILTIN_TOOL_FACTORIES", factories)
        service = ConfigService(config_path=user, workspace_root=root, workspace_state_store=store, inline_config_path=inline)
        service.validate_workspace_config()
        active = store.get_active_config_snapshot("workspace")
        assert "workbench_settings" in {tool.get("tool_id") for tool in active.payload["agents"]["default"]["tools"]["custom"]}
        # 1.0.34 的活动快照和未应用的重启候选可以分别冻结不同发行的内置层。
        source = "5caafe2f8cf716886b95b9aa04d5cf0d68b2aaa0:configs/workspace_inline.jsonc"
        inline.write_bytes(subprocess.check_output(["git", "cat-file", "blob", source], timeout=10))
        candidate = service._build_candidate_snapshot(import_sources=False)
        baseline, generation, _, _ = service._source_baseline(candidate)
        pending = store.create_pending_config_candidate(
            config_domain="workspace", candidate_id="earlier-restart", idempotency_key="earlier-restart",
            payload=candidate.to_dict(), source_baseline=baseline, candidate_digest=candidate.revision,
            effective_digest=candidate.revision, target_generation=None, fencing_token=None, state="candidate_validated",
            base_active_revision=active.active_revision, source_generation=generation,
        )
        store.update_pending_config_candidate_state(
            config_domain="workspace", candidate_id=pending.candidate_id, expected_state="candidate_validated",
            state="pending_restart", candidate_ref="original-restart-ref",
        )
        pending = store.get_pending_config_candidate(config_domain="workspace")
    schema.write_bytes(current_schema)
    options = {"backyard_home": home, "gateway_root": home / "state/gateway", "workspaces": (root,), "project_root": Path.cwd()}
    assert prepare_startup_migrations(preview=True, **options)["configuration"]["state"] == "migration_required"
    with WorkspaceStateStore(workspace_root=root) as store:
        assert store.get_active_config_snapshot("workspace") == active
        assert store.get_pending_config_candidate(config_domain="workspace") == pending
    assert Path(prepare_startup_migrations(**options)["configuration"]["backup_root"]).is_dir()
    with WorkspaceStateStore(workspace_root=root) as store:
        migrated_active = store.get_active_config_snapshot("workspace")
        migrated_pending = store.get_pending_config_candidate(config_domain="workspace")
        assert migrated_pending.candidate_id == pending.candidate_id
        assert migrated_pending.candidate_ref == pending.candidate_ref
        assert migrated_pending.state == "pending_restart"
        assert migrated_pending.base_active_revision == migrated_active.active_revision
        for before, after in ((active, migrated_active), (pending, migrated_pending)):
            expected = before.payload["agents"]["default"]["tools"]
            tools = after.payload["agents"]["default"]["tools"]
            retired = {"workbench_settings", "workspace_management"}
            assert tools == {
                **expected, "custom": [tool for tool in expected["custom"] if tool.get("tool_id") not in retired],
            }
            assert all(tool.get("tool_id") != "workbench_ui" for tool in tools["custom"])
            assert after.payload["tooling"] == before.payload["tooling"]
    assert entry.read_bytes() == original
    assert "configuration" not in prepare_startup_migrations(**options)


@pytest.fixture
def dev_snapshot(tmp_path, monkeypatch):
    home, root = tmp_path / "home", tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setenv("BACKYARD_HOME", str(home))
    user = home / "config/workspace.jsonc"
    install_user_configuration(config_root=user.parent, profile="default", workspace_root=root)
    active_path = root / ".bkyd/workspace.jsonc"
    active_document = read_jsonc_object(active_path)
    source = "acd717d86b0882b348cf3653ec3399c027472726:configs/workspace_inline.jsonc"
    original = tmp_path / "workspace_inline.jsonc"
    original.write_bytes(subprocess.check_output(["git", "cat-file", "blob", source], timeout=10))
    inline = read_jsonc_object(original)
    settings = inline["settings"]["workspace"]
    team, tasks = settings["runtime"].pop("team"), settings["llm"].pop("tasks")
    old_inline = tmp_path / "supported.jsonc"
    old_inline.write_text(json.dumps(inline), encoding="utf-8")
    with WorkspaceStateStore(workspace_root=root) as store:
        service = ConfigService(config_path=user, workspace_root=root, workspace_state_store=store,
                                inline_config_path=old_inline)

        def frozen_legacy(snapshot):
            baseline, generation, revisions, digests = service._source_baseline(snapshot)
            source, = (layer for layer in baseline.values() if layer["layer"] == "inline")
            payload = snapshot.to_dict()
            for layer in (source["document"]["settings"]["workspace"], payload):
                layer["runtime"]["team"] = team
                layer["llm"]["tasks"] = tasks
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
    return home, root, user, active.active_revision, settings["agents"]["memory"]["tools"]["allowlist"]


def test_dev_frozen_workspace_upgrades_active_and_pending_independently(dev_snapshot):
    home, root, user, old_revision, old_allowlist = dev_snapshot
    options = {"backyard_home": home, "gateway_root": home / "state/gateway", "workspaces": (root,), "project_root": Path.cwd()}
    entry = root / ".bkyd/workspace.jsonc"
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
        for value in (active.payload, snapshot.to_dict()):
            assert "team" not in value["runtime"] and "tasks" not in value["llm"]
            assert value["tooling"]["restrictions"]["confirmation_required"] == []
            assert value["agents"]["memory"]["tools"]["allowlist"] == old_allowlist
    assert "configuration" not in prepare_startup_migrations(**options)


def test_dev_custom_chain_keeps_explicit_quota_and_skips_inline(tmp_path, monkeypatch):
    home, root = tmp_path / "home", tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setenv("BACKYARD_HOME", str(home))
    user = home / "config/workspace.jsonc"
    install_user_configuration(config_root=user.parent, profile="default", workspace_root=root)
    entry = root / ".bkyd/workspace.jsonc"
    document = read_jsonc_object(Path.cwd() / "configs/workspace_inline.jsonc")
    limits = document["settings"]["workspace"]["logging"]["llm_requests"]["retention"]
    limits.update(max_records=9, max_bytes=512 * 1024)
    entry.write_text(json.dumps(document), encoding="utf-8")
    with WorkspaceStateStore(workspace_root=root) as store:
        service = ConfigService(config_path=user, workspace_root=root, workspace_state_store=store)
        service.validate_workspace_config()
        active = store.get_active_config_snapshot("workspace")
        assert active and all(layer["layer"] != "inline" for layer in active.source_baseline.values())

    options = {"backyard_home": home, "gateway_root": home / "state/gateway", "workspaces": (root,), "project_root": Path.cwd()}
    assert "configuration" not in prepare_startup_migrations(**options)
    with WorkspaceStateStore(workspace_root=root) as store:
        service = ConfigService(config_path=user, workspace_root=root, workspace_state_store=store)
        service.validate_workspace_config()
        assert service.get_llm_request_log_limits("session_naming") == (9, 512 * 1024)
        assert store.get_active_config_snapshot("workspace").active_revision == active.active_revision
