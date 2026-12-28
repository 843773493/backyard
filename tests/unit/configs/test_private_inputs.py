"""1.0.23 Insiders 私有文件离线升级，配置只保留不可变版本，原件只作加密备份。"""

from __future__ import annotations

import json
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

import pytest

from app.core.filesystem import atomic_write_private
from app.gateway.plugins.packages import PluginPackageStore
from app.gateway.secrets.vault import SecretVault
from app.services.infrastructure.config.plugin_private_inputs import (
    PluginPrivateInputStore,
)
from app.services.infrastructure.mcp.config import parse_mcp_server_configs
from app.services.infrastructure.mcp.private_inputs import _use
from configs.installer import install_user_configuration
from configs.maintenance import private_inputs
from configs.maintenance.runtime_logging_commit import (
    _lock_databases,
    validate_runtime_logging_plan,
)
from configs.maintenance.runtime_logging_migration import (
    preview_runtime_logging_migration,
)
from configs.runtime import read_jsonc_object
from tests.support.plugin_package import native_plugin_target

_GATEWAY = "gateway_" + "a" * 32
_SECRET = "test-private-input-only"
_SCHEMA = {"type": "object", "properties": {"token": {"type": "string", "writeOnly": True}}}


@pytest.fixture
def legacy(tmp_path, empty_workspace_scope, monkeypatch):
    workspace_id, root = empty_workspace_scope
    home = tmp_path / "home"
    monkeypatch.setenv("BACKYARD_HOME", str(home))
    install_user_configuration(config_root=home / "config", workspace_root=root, profile="default")
    ref = {"kind": "mcp_private_header", "workspace_id": workspace_id, "version": "b" * 32,
           "server_id": "test", "header_name": "Authorization", "endpoint": "https://example.com/endpoint"}
    path = root / ".bkyd/credentials/mcp-headers" / f"{ref['version']}.json"
    path.parent.mkdir(parents=True)
    atomic_write_private(path, json.dumps({"schema_version": 1, "reference": ref, "value": _SECRET}))
    file = root / ".bkyd/workspace.jsonc"
    doc = read_jsonc_object(file)
    doc["settings"].setdefault("workspace", {})["mcp"] = {"servers": {"test": {
        "transport": "streamable_http", "url": ref["endpoint"], "headers": {"Authorization": ref}}}}
    file.write_text(json.dumps(doc))
    return home, root, path


def _migrate(legacy, *, preview, proof=None):
    home, root, _ = legacy
    plan = preview_runtime_logging_migration(backyard_home=home, workspaces=(root,))
    projected = []
    with ExitStack() as stack:
        result = private_inputs.migrate_private_inputs(
            backyard_home=home, workspaces=(root,), gateway_root=home / "state/gateway", gateway_id=_GATEWAY,
            preview=preview, plan=plan, projected_inputs=projected,
            connections=None if preview else _lock_databases([path for _, path in plan.databases], stack), proof=proof,
        )
    if projected:
        validate_runtime_logging_plan(replace(plan, inputs=tuple(projected)))
    return result


@pytest.mark.parametrize("stage", ["vault", "publication", "cleanup"])
def test_private_migration_recovers_after_publish_interruption(legacy, monkeypatch, stage):
    home, root, path = legacy
    before = {p: p.read_bytes() for p in home.parent.rglob("*") if p.is_file()}
    proof = {}
    assert _migrate(legacy, preview=True, proof=proof)["inputs"] == 1
    assert before == {p: p.read_bytes() for p in home.parent.rglob("*") if p.is_file()}
    with monkeypatch.context() as patch:
        def interrupt(*args, **kwargs):
            raise OSError("发布中断")
        if stage == "vault":
            patch.setattr(SecretVault, "create", interrupt)
        elif stage == "publication":
            patch.setattr(private_inputs, "_publish", interrupt)
        else:
            unlink = Path.unlink
            def fail_cleanup(self, *args, **kwargs):
                if self == path:
                    interrupt()
                return unlink(self, *args, **kwargs)
            patch.setattr(Path, "unlink", fail_cleanup)
        with pytest.raises(OSError, match="中断"):
            _migrate(legacy, preview=False, proof=proof)
    assert path.is_file()
    assert _migrate(legacy, preview=True)
    backup = Path(_migrate(legacy, preview=False)["backup_root"])
    assert not path.exists()
    assert _migrate(legacy, preview=True) is None
    assert all(_SECRET.encode() not in file.read_bytes() for file in backup.rglob("*") if file.is_file())
    vault = SecretVault(home / "state/gateway/credentials/secrets", gateway_id=_GATEWAY)
    servers = read_jsonc_object(root / ".bkyd/workspace.jsonc")["settings"]["workspace"]["mcp"]
    (server,) = parse_mcp_server_configs(servers, workspace_root=root)
    use = _use(server.private_headers[0])
    assert vault.resolve([use])[use.id].value.get_secret_value() == _SECRET
    assert len(vault.list()) == 1


@pytest.mark.parametrize("scope", ["workspace", "gateway"])
def test_plugin_owner_and_real_package_consumer(legacy, scope):
    home, root, _ = legacy
    source = home / "test-package"
    source.mkdir()
    manifest = {"manifest_version": 1, "package_id": "test.private", "version": "1.0.0",
        "name": "Probe", "target": native_plugin_target("python"), "extension_contract_version": 1,
        "plugins": [{"id": "probe", "name": "Probe", "instance_scope": scope,
            "requires": [{"extension_point": point, "version": 1} for point in ("configuration", "services")],
            "contributes": {"configuration": _SCHEMA,
                "services": [{"service_id": "echo", "service_type": "terminal", "protocol": "http"}]},
            "runtime": "python", "entrypoint": ["probe.py"], "management_protocol_version": 1}]}
    (source / "plugin.jsonc").write_text(json.dumps(manifest))
    (source / "probe.py").write_text("pass")
    PluginPackageStore(home / "plugins/packages").install_directory(source)
    is_workspace = scope == "workspace"
    workspace_id = private_inputs.read_workspace_id(root) if is_workspace else None
    path = (root / ".bkyd" if is_workspace else home) / "credentials/plugins" / ("c" * 32 + ".json")
    path.parent.mkdir(parents=True)
    ref = {"kind": "plugin_private_file", "version": path.stem, "gateway_id": _GATEWAY,
           "workspace_id": workspace_id, "package_id": "test.private", "plugin_id": "probe", "parameter_pointer": "/token"}
    atomic_write_private(path, json.dumps({"reference": ref, "value": _SECRET}), readonly=True)
    file = root / ".bkyd/workspace.jsonc" if is_workspace else home / "config/gateway.jsonc"
    doc = read_jsonc_object(file)
    doc["settings"].setdefault(scope, {})["plugins"] = {
        "configuration": {"values": {"test.private": {"probe": {"token": ref}}}},
        "runtime": {"entries": [{"package_id": "test.private", "package_version": "1.0.0",
                                 "plugin_id": "probe", "enabled": False}]}}
    file.write_text(json.dumps(doc))
    proof = {}
    assert _migrate(legacy, preview=True, proof=proof)["inputs"] == 2
    assert _migrate(legacy, preview=False, proof=proof)["inputs"] == 2
    assert not path.exists()
    vault = SecretVault(home / "state/gateway/credentials/secrets", gateway_id=_GATEWAY)
    store = PluginPrivateInputStore(vault=vault, workspace_id=workspace_id)
    values = read_jsonc_object(file)["settings"][scope]["plugins"]["configuration"]["values"]["test.private"]["probe"]
    assert values["token"]["source_key"] == ("workspace_root_mutable_override" if is_workspace else "gateway_mutable_override")
    assert store.resolve(values, package_id="test.private", plugin_id="probe", package_version="1.0.0",
                         schema=_SCHEMA)["token"] == _SECRET


def test_changed_private_input_is_rechecked_before_write(legacy):
    home, _, path = legacy
    proof = {}
    _migrate(legacy, preview=True, proof=proof)
    raw = json.loads(path.read_bytes())
    atomic_write_private(path, json.dumps({**raw, "value": _SECRET + "-changed"}))
    with pytest.raises(RuntimeError, match="锁内复核"):
        _migrate(legacy, preview=False, proof=proof)
    assert not (home / "state/gateway/credentials").exists()
    atomic_write_private(path, json.dumps({**raw, "schema_version": 2}))
    with pytest.raises(ValueError, match="私有输入格式") as error:
        _migrate(legacy, preview=True)
    assert _SECRET not in str(error.value)


@pytest.mark.parametrize("candidate_state", ["pending_restart", "conflict"])
def test_workspace_snapshots_reopen_with_exact_migrated_source(legacy, monkeypatch, capsys, candidate_state, insiders_inline):
    import hashlib

    from app.core.config_sources import config_revision
    from app.gateway.control.gateway_state import GatewayStateStore
    from app.gateway.credentials import load_or_create_gateway_id
    from app.services.infrastructure.config_service import ConfigService
    from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
    from configs.cli import main
    from configs.inheritance.values import thaw

    home, root, _ = legacy
    gateway = home / "state/gateway"
    monkeypatch.setenv("BACKYARD_GATEWAY_ROOT", str(gateway))
    gateway_id = load_or_create_gateway_id(gateway / "identity.json")
    with GatewayStateStore(path=gateway / "gateway.sqlite") as store:
        target = {"gateway_id": gateway_id, "workspace_id": private_inputs.read_workspace_id(root)}
        store.replace_workspace_registry({
            "schema_version": 14, "gateway_id": gateway_id, "active_workspace": target,
            "targets": [{**target, "root_path": str(root), "connection_kind": "local"}],
        }, expected_revision=0)
    user = home / "config/workspace.jsonc"
    file = root / ".bkyd/workspace.jsonc"
    old = file.read_bytes()
    doc = json.loads(old)

    def header(node):
        return node["mcp"]["servers"]["test"]["headers"]["Authorization"]

    header(doc["settings"]["workspace"])["gateway_id"] = _GATEWAY
    file.write_text(json.dumps(doc))
    key = "workspace_root_mutable_override"
    with WorkspaceStateStore(workspace_root=root) as store:
        service = ConfigService(config_path=user, workspace_root=root, workspace_state_store=store,
                                inline_config_path=insiders_inline)
        snapshot = service._build_candidate_snapshot(import_sources=False)
        baseline, generation, revisions, digests = service._source_baseline(snapshot)
        payload, effective = snapshot.to_dict(), thaw(snapshot.effective_values)
        for node in (payload, effective, baseline[key]["document"]["settings"]["workspace"]):
            header(node).pop("gateway_id")
        file.write_bytes(old)
        layer = store.sync_config_source(config_key=key, uri=baseline[key]["uri"], config_version=7,
            presence="present", payload=baseline[key]["document"], layer_digest=hashlib.sha256(old).hexdigest())
        baseline[key].update(layer_digest=layer.layer_digest, layer_revision=layer.layer_revision,
                             source_generation=layer.source_generation)
        active = store.ensure_active_config_snapshot(
            config_domain="workspace", payload=payload, source_baseline=baseline, source_generation=max(generation, layer.source_generation),
            layer_revisions={**revisions, key: layer.layer_revision}, layer_digests={**digests, key: layer.layer_digest},
            effective_digest=config_revision(effective), secret_bindings={}, schema_version=7)
        store.create_pending_config_candidate(
            config_domain="workspace", candidate_id="pending-header", idempotency_key="pending-header", payload=payload,
            source_baseline=baseline, candidate_digest=config_revision(effective), effective_digest=config_revision(effective),
            target_generation=None, fencing_token=None, state="candidate_validated", base_active_revision=active.active_revision,
            source_generation=max(generation, layer.source_generation))
        store.update_pending_config_candidate_state(config_domain="workspace", candidate_id="pending-header",
            expected_state="candidate_validated", state=candidate_state, candidate_ref="header-ref")
    for args in (["--preview"], []):
        monkeypatch.setattr("sys.argv", ["configs.backyard", "migrate", "--project-root", str(Path.cwd()), *args])
        if candidate_state == "conflict":
            with pytest.raises(ValueError, match="未结算的配置操作"):
                main()
            assert file.read_bytes() == old and legacy[2].exists()
            assert not (gateway / "credentials/secrets/vault.json").exists()
            continue
        main()
        output = capsys.readouterr().out
        assert _SECRET not in output
        assert json.loads(output)["upgrades"]["credentials"]["private_inputs"]["inputs"] == 1
    if candidate_state == "conflict":
        return
    with WorkspaceStateStore(workspace_root=root) as store:
        service = ConfigService(config_path=user, workspace_root=root, workspace_state_store=store)
        active = store.get_active_config_snapshot("workspace")
        pending = store.get_pending_config_candidate(config_domain="workspace")
        assert pending.base_active_revision == active.active_revision and pending.candidate_ref == "header-ref"
        for record, kind in ((active, "active"), (pending, "pending")):
            result = service._build_persisted_snapshot(record, loaded_source=kind)
            service._verify_snapshot_sources(result)
            assert header(result.to_dict())["gateway_id"] == gateway_id
            assert result.to_dict()["tooling"]["restrictions"]["confirmation_required"] == []
            assert record.source_baseline[key]["layer_digest"] == store.get_source_layer(key).layer_digest
