"""Workspace v6 升级保持 active 和 pending 的独立冻结语义。"""

import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

import pytest

from app.agents.policy import ToolMetadata
from app.core.config_sources import config_revision
from app.core.workspace_identity import read_workspace_id
from app.gateway.config.loader import load_gateway_config
from app.gateway.config.source_edit import GatewaySourceEditMixin
from app.gateway.control.gateway_state import GatewayStateStore
from app.schemas.internal_v2.config import ConfigSourceEditRequest
from app.services.infrastructure.config.state import ConfigConflictError
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from configs.installer import install_user_configuration
from configs.maintenance.runtime_logging_commit import commit_runtime_logging_migration
from configs.maintenance.startup import prepare_startup_migrations
from configs.migrations.gateway.v6_jsonc_to_v6_jsonc import (
    _FROZEN_0_0_65_SKILL_DEFAULT,
    _HISTORY_DEFAULT,
    _SKILL_DEFAULT,
)
from configs.runtime import read_jsonc_object


@pytest.fixture
def workspace_v6(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    home, root = tmp_path / "home", tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setenv("BOXTEAM_HOME", str(home))
    user = home / "config/workspace.jsonc"
    install_user_configuration(config_root=user.parent, profile="default", workspace_root=root)
    entry = root / ".boxteam/workspace.jsonc"
    entry.write_text('// 旧工作区配置\n{"config_version": 6, "extends": "./gateway-provider.jsonc", "settings": {}}\n', encoding="utf-8")
    parent = entry.with_name("gateway-provider.jsonc")
    source = {"config_version": 7, "extends": "user:workspace_local", "settings": {"workspace": {
        "runtime": {"agent": {"run": {"max_steps": 31}}},
        "tooling": {
            "restrictions": {"execution_disabled": ["group:agent-collaboration"], "confirmation_required": ["origin:builtin"]},
            "policy_rules": {"by_kind": {"collaboration": {"limits": {"timeout_ms": 3400}}}},
        },
    }}}
    parent.write_text(json.dumps(source), encoding="utf-8")
    current_entry = {**json.loads(entry.read_text(encoding="utf-8").splitlines()[1]), "config_version": 7}
    legacy_entry = entry.read_bytes()
    entry.write_text(json.dumps(current_entry), encoding="utf-8")
    with WorkspaceStateStore(workspace_root=root) as store:
        service = ConfigService(config_path=user, workspace_root=root, workspace_state_store=store)
        first = service.get_snapshot()
        active_baseline, generation, revisions, digests = service._source_baseline(first)
        active = first.to_dict()
        active["config_version"] = 6
        active["runtime"]["agent"]["run"]["mode"] = "team"
        active["agents"].pop("memory")
        active["runtime"].pop("team")
        active.pop("session_history")
        active["resources"]["skill_sources"].pop("bundled_groups")
        source["config_version"] = 6
        run = source["settings"]["workspace"]["runtime"]["agent"]["run"]
        run["mode"] = "team"
        for detail in active_baseline.values():
            detail["document"]["config_version"] = 6
            if detail["layer"] == "inline":
                defaults = detail["document"]["settings"]["workspace"]
                defaults["runtime"]["agent"]["run"]["mode"] = "single_agent"
                defaults["agents"].pop("memory")
                defaults["runtime"].pop("team")
                defaults.pop("session_history")
                defaults["resources"]["skill_sources"].pop("bundled_groups")
            if detail["layer"] == "source":
                detail["document"] = deepcopy(source)
        saved = first.revision
        active_record = store.ensure_active_config_snapshot(
            config_domain="workspace", payload=active, source_baseline=active_baseline, source_generation=generation,
            layer_revisions=revisions, layer_digests=digests, effective_digest=saved, secret_bindings={}, schema_version=6,
        )
        pending = deepcopy(active)
        pending["runtime"]["agent"]["run"]["max_steps"] = 37
        frozen_pending = deepcopy(active_baseline)
        for detail in frozen_pending.values():
            if detail["layer"] == "source":
                detail["document"]["settings"]["workspace"]["runtime"]["agent"]["run"]["max_steps"] = 37
        store.create_pending_config_candidate(
            config_domain="workspace", candidate_id="pending", idempotency_key="old-pending",
            payload=pending, source_baseline=frozen_pending, candidate_digest=saved, effective_digest=saved,
            target_generation=None, fencing_token=None, state="candidate_validated",
            base_active_revision=active_record.active_revision, source_generation=generation,
        )
    run["max_steps"] = 39
    parent.write_text(json.dumps(source), encoding="utf-8")
    entry.write_bytes(legacy_entry)
    return home, root, parent


@pytest.fixture(params=["current-inline", "frozen-0.0.65-inline", "explicit-0.0.75-local"])
def gateway_v6(workspace_v6: tuple[Path, Path, Path], request: pytest.FixtureRequest) -> Path:
    home, _, _ = workspace_v6
    folder = home / "config"
    database = home / "state/gateway/gateway.sqlite"
    with GatewayStateStore(path=database) as store:
        config = load_gateway_config(
            config_path=folder / "gateway.jsonc", local_config_path=folder / "gateway_local.jsonc",
            entry_path=folder / "gateway_local.jsonc", state_store=store,
        )
        baseline, generation, revisions, digests = GatewaySourceEditMixin()._source_baseline(config)
        payload = deepcopy(config.payload)
        inline_layer = baseline["inline:0"]
        inline = inline_layer["document"]["settings"]["gateway"]
        skill_groups = _SKILL_DEFAULT
        if request.param == "frozen-0.0.65-inline":
            inline_layer["uri"] = "boxteam://inline/standalone-0_0_65/resources/config/gateway_inline"
            skill_groups = _FROZEN_0_0_65_SKILL_DEFAULT
        for gateway in (inline, payload):
            gateway["features"]["session_history"] = deepcopy(_HISTORY_DEFAULT)
            gateway["runtime"]["workspace"] = {"default_skill_groups": list(skill_groups)}
        if request.param == "explicit-0.0.75-local":
            key = "gateway_local_mutable_override"
            baseline[key]["document"]["settings"]["gateway"] = {
                "runtime": {"workspace": {"default_skill_groups": _FROZEN_0_0_65_SKILL_DEFAULT}},
            }
            (folder / "gateway_local.jsonc").write_text(json.dumps(baseline[key]["document"]), encoding="utf-8")
            payload["runtime"]["workspace"]["default_skill_groups"] = _FROZEN_0_0_65_SKILL_DEFAULT
        store.ensure_active_config_snapshot(
            config_domain="gateway", payload=payload, source_baseline=baseline, source_generation=generation,
            layer_revisions=revisions, layer_digests=digests, effective_digest=config_revision(payload),
            secret_bindings={}, schema_version=6,
        )
    return database


def test_workspace_v6_upgrade_and_restore(workspace_v6: tuple[Path, Path, Path], gateway_v6: Path) -> None:
    home, root, parent = workspace_v6
    original = parent.read_bytes()
    original_gateway = (home / "config/gateway_local.jsonc").read_bytes()
    transferred = b"default_skill_groups" in original_gateway
    gateway = home / "state/gateway"
    options = {"boxteam_home": home, "workspaces": (root,), "project_root": Path.cwd()}
    preview = prepare_startup_migrations(gateway_root=gateway, preview=True, **options)
    assert preview["configuration"] == {"state": "migration_required"}
    assert parent.read_bytes() == original

    upgraded = prepare_startup_migrations(gateway_root=gateway, **options)
    backup = Path(upgraded["configuration"]["backup_root"])
    assert original in [path.read_bytes() for path in backup.glob("file-*.before")]
    with closing(sqlite3.connect(next(backup.glob("db-*.before.sqlite")))) as connection:
        assert connection.execute("SELECT schema_version FROM config_active_snapshot").fetchone() == (6,)
    assert json.loads(parent.read_text(encoding="utf-8"))["settings"]["workspace"]["runtime"]["agent"]["run"] == {"max_steps": 39}

    with GatewayStateStore(path=gateway_v6) as store:
        config = load_gateway_config(
            config_path=home / "config/gateway.jsonc", entry_path=home / "config/gateway_local.jsonc",
            state_store=store, startup=True,
        )
        assert "session_history" not in config.payload["features"]
        assert "workspace" not in config.payload["runtime"]
    with WorkspaceStateStore(workspace_root=root) as store:
        service = ConfigService(config_path=home / "config/workspace.jsonc", workspace_root=root, workspace_state_store=store)
        policy = service.get_tool_policy_resolver().resolve(ToolMetadata("create_team", "custom", "extension", "team"))
        assert policy.execution_locked and not policy.model_discoverable
        assert policy.confirmation_required and policy.timeout_ms == 3400
        pending = store.get_pending_config_candidate(config_domain="workspace")
        assert pending is not None and pending.idempotency_key == "old-pending"
        for snapshot, steps in ((service.get_snapshot(), 31),
                                (service._build_persisted_snapshot(pending, loaded_source="pending"), 37)):
            assert snapshot.to_dict()["config_version"] == 7
            assert snapshot.to_dict()["runtime"]["team"]["enabled"]
            assert "memory" in snapshot.to_dict()["agents"]
            if transferred:
                assert snapshot.to_dict()["resources"]["skill_sources"]["bundled_groups"] == _FROZEN_0_0_65_SKILL_DEFAULT
            assert snapshot.to_dict()["runtime"]["agent"]["run"] == {
                "max_steps": steps, "timeout_seconds": 600, "async": True, "response_mode": "stream",
            }
    assert "configuration" not in prepare_startup_migrations(gateway_root=gateway, **options)

    commit_runtime_logging_migration(restore=True, **options)
    assert parent.read_bytes() == original
    assert (home / "config/gateway_local.jsonc").read_bytes() == original_gateway
    with pytest.raises(RuntimeError, match="已显式回退"):
        prepare_startup_migrations(gateway_root=gateway, **options)


def test_gateway_v6_custom_value_blocks_without_rewriting(workspace_v6, gateway_v6) -> None:
    home, root, _ = workspace_v6
    local = home / "config/gateway_local.jsonc"
    document = read_jsonc_object(local)
    document["settings"] = {"gateway": {"runtime": {"workspace": {"default_skill_groups": []}}}}
    original = json.dumps(document)
    local.write_text(original, encoding="utf-8")
    with pytest.raises(ValueError, match="需要用户决定.*default_skill_groups"):
        prepare_startup_migrations(boxteam_home=home, gateway_root=gateway_v6.parent, workspaces=(root,),
                                   project_root=Path.cwd(), preview=True)
    assert local.read_text(encoding="utf-8") == original


def test_workspace_v6_blocks_ambiguous_inherited_team_rules(workspace_v6) -> None:
    home, root, parent = workspace_v6
    document = read_jsonc_object(parent)
    settings = document["settings"]["workspace"]
    settings["tooling"]["policy_rules"] = {"by_group": {"agent-collaboration": {"confirmation_required": True}}}
    settings["agents"] = {"default": {"tools": {"policy": {"rules": {
        "by_origin": {"builtin": {"confirmation_required": False}},
    }}}}}
    original = json.dumps(document)
    parent.write_text(original, encoding="utf-8")
    with pytest.raises(ValueError, match="团队工具规则合并后优先级冲突"):
        prepare_startup_migrations(boxteam_home=home, gateway_root=home / "state/gateway", workspaces=(root,),
                                   project_root=Path.cwd(), preview=True)
    assert parent.read_text(encoding="utf-8") == original


@pytest.fixture
def imported_v6_edit(tmp_path, monkeypatch):
    home, root = tmp_path / "home", tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setenv("BOXTEAM_HOME", str(home))
    install_user_configuration(config_root=home / "config", profile="default", workspace_root=root)
    user = home / "config/workspace.jsonc"
    entry = root / ".boxteam/workspace.jsonc"
    source_key = "workspace_root_mutable_override"
    original = read_jsonc_object(entry)
    changed = {**original, "settings": {"workspace": {"runtime": {"agent": {"run": {"max_steps": 37}}}}}}

    with WorkspaceStateStore(workspace_root=root) as store:
        service = ConfigService(config_path=user, workspace_root=root, workspace_state_store=store)
        service.validate_workspace_config()
        active = store.get_active_config_snapshot("workspace")
        assert active is not None
        candidate = service._build_candidate_snapshot(source_override=(source_key, changed), import_sources=False)
        baseline, generation, _, _ = service._source_baseline(candidate)
        source = store.get_source_layer(source_key)
        assert source is not None

        active_payload, pending_payload = active.payload, candidate.to_dict()
        for payload in (active_payload, pending_payload):
            payload["config_version"] = 6
            payload["runtime"]["agent"]["run"]["mode"] = "single_agent"
        for inherited in (active.source_baseline, baseline):
            for layer in inherited.values():
                layer["document"]["config_version"] = 6
        original["config_version"] = changed["config_version"] = 6
        original_digest = sha256(json.dumps(original).encode()).hexdigest()
        text = json.dumps(changed)
        file_digest = sha256(text.encode()).hexdigest()
        entry.write_text(text, encoding="utf-8")
        request = ConfigSourceEditRequest(
            gateway_id="gateway-test", workspace_id=read_workspace_id(root), source_key=source_key,
            jsonc=text, base_file_digest=original_digest, base_layer_revision=source.layer_revision,
            base_layer_digest=original_digest, expected_active_revision=active.active_revision,
            expected_active_digest=active.effective_digest, idempotency_key="imported-v6",
        )
        imported_revision = source.layer_revision + 1
        baseline[source_key].update(layer_digest=file_digest, layer_revision=imported_revision,
                                    source_generation=source.source_generation + 1, document=changed)
        active.source_baseline[source_key]["layer_digest"] = original_digest
        active.layer_digests[source_key] = original_digest
        intent = {
            **request.model_dump(exclude={"idempotency_key", "jsonc"}),
            "stage": "imported", "file_digest": file_digest, "request_digest": config_revision(request.model_dump()),
        }
        candidate_id = "candidate_source_" + sha256(request.idempotency_key.encode()).hexdigest()
        store.create_pending_config_candidate(
            config_domain="workspace", candidate_id=candidate_id, idempotency_key=request.idempotency_key,
            payload=pending_payload, source_baseline=baseline, candidate_digest=candidate.revision,
            effective_digest=candidate.revision, target_generation=None, fencing_token=None, state="candidate_validated",
            base_active_revision=active.active_revision, source_generation=generation, source_edit=intent,
        )
        with closing(sqlite3.connect(root / ".boxteam/state/workspace.sqlite")) as connection, connection:
            connection.execute(
                "UPDATE config_active_snapshot SET schema_version=6,payload_json=?,source_baseline_json=?,layer_digests_json=?",
                (json.dumps(active_payload), json.dumps(active.source_baseline), json.dumps(active.layer_digests)),
            )
            for key, detail in baseline.items():
                connection.execute(
                    "UPDATE config_source_layers SET config_version=6,payload_json=?,layer_revision=?,layer_digest=?,source_generation=? "
                    "WHERE config_key=? AND presence='present'",
                    (json.dumps(detail["document"]), detail["layer_revision"], detail["layer_digest"], detail["source_generation"], key),
                )
    return home, root, request, candidate_id


async def test_workspace_v6_imported_edit_retries_the_original_candidate(
    imported_v6_edit, runtime_manifest_path, tmp_path, monkeypatch,
):
    home, root, request, candidate_id = imported_v6_edit
    manifest = tmp_path / "candidate-manifest.json"
    manifest.write_text(json.dumps({**json.loads(runtime_manifest_path.read_bytes()), "version": "0.0.77"}), encoding="utf-8")
    monkeypatch.setenv("BOXTEAM_RUNTIME_MANIFEST", str(manifest))
    prepare_startup_migrations(boxteam_home=home, gateway_root=home / "state/gateway",
                               workspaces=(root,), project_root=Path.cwd())
    with WorkspaceStateStore(workspace_root=root) as store:
        service = ConfigService(config_path=home / "config/workspace.jsonc", workspace_root=root, workspace_state_store=store)
        service.validate_workspace_config()
        entry = root / ".boxteam/workspace.jsonc"
        migrated = entry.read_bytes()
        entry.write_bytes(migrated + b"\n// concurrent edit\n")
        with pytest.raises(ConfigConflictError, match="CAS 基线已改变"):
            await service.save_source_edit(source_key=request.source_key, gateway_id=request.gateway_id, request=request)
        entry.write_bytes(migrated)
        saved = await service.save_source_edit(source_key=request.source_key, gateway_id=request.gateway_id, request=request)
        assert saved.edit is not None
        assert saved.edit.state == "active"
        active = store.get_active_config_snapshot("workspace")
        assert active is not None and active.candidate_id == candidate_id
        assert active.payload["runtime"]["agent"]["run"]["max_steps"] == 37
