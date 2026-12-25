"""Gateway v6 直连规则只在可核实授权接管后随原维护事务退休。"""

import json
from hashlib import sha256
from pathlib import Path

import pytest

from app.core.config_sources import config_revision
from app.gateway.config.loader import load_gateway_config
from app.gateway.config.source_edit import GatewaySourceEditMixin
from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.credentials import FederationCredentialStore
from app.gateway.federation.ports import principal_ref_for_gateway
from configs.maintenance.runtime_logging_commit import commit_runtime_logging_migration
from configs.maintenance.startup import prepare_startup_migrations
from configs.runtime import read_jsonc_object


@pytest.fixture
def old_federation(tmp_path: Path) -> tuple[Path, dict, dict]:
    home = tmp_path / "home"
    path = home / "config/gateway.jsonc"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"config_version": 6, "extends": "builtin:gateway", "settings": {}}))
    peer = "gateway_origin"
    FederationCredentialStore(storage_path=home / "state/gateway/credentials/federation.json").issue(
        connection_id="connection_paired", peer_gateway_id=peer, issued_via_ssh_pairing=True,
    )
    allow = {"capability": "configuration_write", "effect": "allow",
             "origin_gateway_id": peer, "principal_ref": principal_ref_for_gateway(peer)}
    transit = {**allow, "capability": "transit", "effect": "deny"}
    return home, allow, transit


def _stage_legacy(home: Path, policy: dict) -> tuple[Path, bytes]:
    path = home / "config/gateway.jsonc"
    database = home / "state/gateway/gateway.sqlite"
    with GatewayStateStore(path=database) as store:
        config = load_gateway_config(config_path=path, state_store=store)
        baseline, generation, revisions, digests = GatewaySourceEditMixin()._source_baseline(config)
        key = "gateway_mutable_override"
        document = read_jsonc_object(path)
        document["settings"] = {"gateway": {"permissions": {"federation": policy}}}
        original = ("// 1.0.21 原件\n" + json.dumps(document) + "\n").encode()
        path.write_bytes(original)
        layer = store.sync_config_source(
            config_key=key, uri=baseline[key]["uri"], config_version=6, presence="present",
            payload=document, layer_digest=sha256(original).hexdigest(),
        )
        baseline[key].update(document=document, layer_digest=layer.layer_digest, layer_revision=layer.layer_revision,
                             source_generation=layer.source_generation)
        revisions[key], digests[key] = layer.layer_revision, layer.layer_digest
        payload = {**config.payload, "permissions": {"federation": policy}}
        store.ensure_active_config_snapshot(
            config_domain="gateway", payload=payload, source_baseline=baseline,
            source_generation=max(generation, layer.source_generation), layer_revisions=revisions, layer_digests=digests,
            effective_digest=config_revision(payload), secret_bindings={}, schema_version=6,
        )
    return path, original


@pytest.mark.parametrize("keep_transit", [True, False])
def test_startup_retires_verified_rules_and_retains_backup_and_layer_binding(
    old_federation: tuple[Path, dict, dict], keep_transit: bool,
) -> None:
    home, allow, transit = old_federation
    kept = [transit] if keep_transit else []
    path, original = _stage_legacy(home, {"rules": [allow, *kept], "default_effect": "allow", "hardening_enabled": False})
    gateway_root = home / "state/gateway"
    arguments = {"backyard_home": home, "project_root": Path.cwd(), "gateway_root": gateway_root}
    assert prepare_startup_migrations(**arguments, preview=True)["configuration"]["state"] == "migration_required"
    assert path.read_bytes() == original
    report = prepare_startup_migrations(**arguments)["configuration"]
    assert report["state"] == "completed"
    backup = Path(report["backup_root"])
    assert any(file.read_bytes() == original for file in backup.glob("file-*.before"))
    expected = {"rules": kept}
    document = read_jsonc_object(path)
    assert document["settings"]["gateway"]["permissions"]["federation"] == expected
    with GatewayStateStore(path=gateway_root / "gateway.sqlite") as store:
        key = "gateway_mutable_override"
        source = store.get_source_layer(key)
        active = store.get_active_config_snapshot("gateway")
        assert source.payload == document
        assert active.payload["permissions"]["federation"] == expected
        assert active.source_baseline[key]["document"] == document
        assert active.source_baseline[key]["layer_digest"] == source.layer_digest
    assert prepare_startup_migrations(**arguments) == {}
    assert commit_runtime_logging_migration(backyard_home=home, project_root=Path.cwd(), restore=True)["state"] == "restored"
    assert path.read_bytes() == original


@pytest.mark.parametrize("change", [{"effect": "deny"}, {"principal_ref": None}, {"origin_gateway_id": "gateway_other"}])
def test_startup_preserves_ambiguous_or_restrictive_originals(
    old_federation: tuple[Path, dict, dict], change: dict,
) -> None:
    home, allow, _ = old_federation
    path, original = _stage_legacy(home, {"rules": [{**allow, **change}]})
    gateway_root = home / "state/gateway"
    database = gateway_root / "gateway.sqlite"
    original_database = database.read_bytes()
    with pytest.raises(ValueError, match="旧联邦直连规则无法由 SSH 授权接管"):
        prepare_startup_migrations(backyard_home=home, project_root=Path.cwd(), gateway_root=gateway_root)
    assert path.read_bytes() == original
    assert database.read_bytes() == original_database
    assert not (home / "config/runtime-logging-migrations").exists()
