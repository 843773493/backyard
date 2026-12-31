"""验证随发行的通道凭据与 Gateway 配置一同迁移。"""

import json
from pathlib import Path

import pytest
from pydantic import Secret

from app.core.config_migration_guard import require_settled_config_migration
from app.gateway.config import GatewayConfigReloadService, load_gateway_config
from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.credentials import load_or_create_gateway_id
from app.gateway.plugins.packages import PluginPackageStore
from app.gateway.secrets.vault import SecretVault
from app.services.infrastructure.config.plugin_private_inputs import (
    PluginPrivateInputStore,
)
from configs.cli import main
from configs.installer import install_user_configuration
from configs.maintenance import runtime_logging_commit
from configs.runtime import read_jsonc_object
from tests.support.plugin_package import native_plugin_target

_PACKAGE = "backyard.gateway-channels"
_OLD = "0.1.4+bundle.old"
_NEW = "0.1.4+bundle.new"
_SOURCE = "gateway_local_mutable_override"
_SCHEMA = {"type": "object", "properties": {"accounts": {
    "type": "array", "items": {"type": "object", "properties": {
        "app_secret": {"type": "string", "writeOnly": True}, "app_id": {"type": "string"},
    }},
}}}
_VALUE = "channel-test-secret"


@pytest.fixture
def upgrade(tmp_path, monkeypatch, request):
    home = tmp_path / "home"
    gateway = home / "state/gateway"
    config = home / "config"
    monkeypatch.setenv("BACKYARD_HOME", str(home))
    monkeypatch.setenv("BACKYARD_GATEWAY_ROOT", str(gateway))
    install_user_configuration(config_root=config, profile="default")
    gateway_id = load_or_create_gateway_id(gateway / "identity.json")
    paths = {}
    for version in (_OLD, _NEW):
        source = tmp_path / version
        source.mkdir()
        manifest = {
            "package_id": _PACKAGE, "version": version, "name": "Channels",
            "target": native_plugin_target("python"),
            "plugins": [{"id": "channels", "name": "Channels", "instance_scope": "gateway",
                "requires": [{"extension_point": point, "version": 1} for point in ("configuration", "services")],
                "contributes": {"configuration": _SCHEMA,
                    "services": [{"service_id": "echo", "service_type": "terminal", "protocol": "http"}]},
                "runtime": "python", "entrypoint": ["service.py"], "management_protocol_version": 1}],
        }
        (source / "plugin.jsonc").write_text(json.dumps(manifest))
        (source / "service.py").write_text("pass")
        paths[version] = source
    PluginPackageStore(home / "plugins/packages").install_directory(paths[_OLD])
    vault = SecretVault(gateway / "credentials/secrets", gateway_id=gateway_id)
    private = PluginPrivateInputStore(vault=vault, workspace_id=None)
    ref = private.write(package_id=_PACKAGE, plugin_id="channels", parameter_pointer="/accounts/0/app_secret",
                        source_key=_SOURCE, package_version=_OLD, value=Secret(_VALUE))
    user, local = config / "gateway.jsonc", config / "gateway_local.jsonc"
    source = read_jsonc_object(local)
    gateway_settings = source.setdefault("settings", {}).setdefault("gateway", {})
    gateway_settings["plugins"] = {"runtime": {
        "entries": [{"package_id": _PACKAGE, "plugin_id": "channels", "package_version": _OLD, "enabled": True,
                     "pinned": getattr(request, "param", False)}],
    }, "configuration": {"values": {_PACKAGE: {"channels": {
        "accounts": [{"app_id": "original-account", "app_secret": ref.model_dump(mode="json")}],
    }}}}}
    local.write_text(json.dumps(source))
    db = gateway / "gateway.sqlite"
    with GatewayStateStore(path=db) as store:
        store.replace_workspace_registry({
            "schema_version": 15, "gateway_id": gateway_id, "active_workspace": None, "targets": [],
        }, expected_revision=0)
        loaded = load_gateway_config(config_path=user, entry_path=local, gateway_id=gateway_id,
                                     schema_path=config / "gateway_schema.jsonc", state_store=store)
        GatewayConfigReloadService(state_store=store, config=loaded, config_path=user, local_config_path=local,
                                   gateway_id=gateway_id).initialize_active_snapshot()
        active = store.get_active_config_snapshot("gateway")
        store.create_pending_config_candidate(config_domain="gateway", candidate_id="channel-candidate",
            idempotency_key="channel-candidate", payload=active.payload, source_baseline=active.source_baseline,
            candidate_digest=active.effective_digest, effective_digest=active.effective_digest,
            target_generation=None, fencing_token=None, state="candidate_validated",
            base_active_revision=active.active_revision, source_generation=active.source_generation)
    runtime = tmp_path / "runtime-manifest.json"
    runtime.write_text(json.dumps({"distribution": "standalone", "version": "1.0.41",
        "bundled_plugins": [{"package_id": _PACKAGE, "package_version": _NEW, "directory": _NEW}]}))
    monkeypatch.setenv("BACKYARD_RUNTIME_MANIFEST", str(runtime))
    return local, db, private, paths[_NEW]


def _run(monkeypatch, *flags):
    monkeypatch.setattr("sys.argv", ["configs.backyard", "migrate", "--project-root", str(Path.cwd()), *flags])
    main()


def _parameters(node):
    return node["plugins"]["configuration"]["values"][_PACKAGE]["channels"]


def test_channel_bundle_upgrade_recovers_after_vault_write(upgrade, monkeypatch):
    local, db, private, _ = upgrade
    vault_path = private.vault.directory / "vault.json"
    files = (local, db, vault_path)
    before = tuple(path.read_bytes() for path in files)
    old_parameters = _parameters(read_jsonc_object(local)["settings"]["gateway"])
    with pytest.raises(ValueError, match="不属于当前目标"):
        private.resolve(old_parameters, package_id=_PACKAGE, plugin_id="channels", package_version=_NEW, schema=_SCHEMA)
    _run(monkeypatch, "--preview")
    assert tuple(path.read_bytes() for path in files) == before
    with monkeypatch.context() as patch:
        write = runtime_logging_commit.atomic_write

        def fail_after_vault(path, content, mode):
            if path == local:
                assert vault_path.read_bytes() != before[2]
                raise OSError("发布中断")
            return write(path, content, mode)

        patch.setattr(runtime_logging_commit, "atomic_write", fail_after_vault)
        with pytest.raises(OSError, match="发布中断"):
            _run(patch)
    with pytest.raises(RuntimeError, match="迁移尚未完成"):
        require_settled_config_migration(db)
    _run(monkeypatch, "--preview")
    _run(monkeypatch)
    local_values = _parameters(read_jsonc_object(local)["settings"]["gateway"])
    with GatewayStateStore(path=db) as store:
        active = store.get_active_config_snapshot(config_domain="gateway")
        pending, = store.list_pending_config_candidates(config_domain="gateway")
        assert _parameters(active.payload) == local_values
        assert _parameters(active.source_baseline[_SOURCE]["document"]["settings"]["gateway"]) == local_values
        assert pending.candidate_id == "channel-candidate"
        assert _parameters(pending.payload) == local_values
        assert _parameters(pending.source_baseline[_SOURCE]["document"]["settings"]["gateway"]) == local_values
    expected = {"accounts": [{"app_id": "original-account", "app_secret": _VALUE}]}
    assert private.resolve(local_values, package_id=_PACKAGE, plugin_id="channels", package_version=_NEW,
                           schema=_SCHEMA) == expected
    assert private.resolve(old_parameters, package_id=_PACKAGE, plugin_id="channels", package_version=_OLD,
                           schema=_SCHEMA) == expected
    assert len(private.vault.list()) == 2
    settled = tuple(path.read_bytes() for path in files)
    _run(monkeypatch)
    assert tuple(path.read_bytes() for path in files) == settled


def test_channel_bundle_upgrade_rejects_parameter_that_is_no_longer_private(upgrade, monkeypatch):
    local, db, private, target = upgrade
    manifest = target / "plugin.jsonc"
    document = json.loads(manifest.read_bytes())
    document["plugins"][0]["contributes"]["configuration"]["properties"]["accounts"]["items"]["properties"][
        "app_secret"].pop("writeOnly")
    manifest.write_text(json.dumps(document))
    files = (local, db, private.vault.directory / "vault.json")
    before = tuple(path.read_bytes() for path in files)
    with pytest.raises(ValueError, match="writeOnly") as error:
        _run(monkeypatch, "--preview")
    assert _VALUE not in str(error.value)
    assert tuple(path.read_bytes() for path in files) == before


@pytest.mark.parametrize("upgrade", [True], indirect=True)
def test_pinned_channel_keeps_its_exact_credential(upgrade, monkeypatch):
    local, db, private, _ = upgrade
    files = (local, db, private.vault.directory / "vault.json")
    before = tuple(path.read_bytes() for path in files)
    _run(monkeypatch, "--preview")
    _run(monkeypatch)
    assert tuple(path.read_bytes() for path in files) == before
    assert len(private.vault.list()) == 1
