"""正式 Gateway 入口读取明确父链，来源定义随原快照恢复。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from app.gateway.config import GatewayConfigReloadService, load_gateway_config
from app.gateway.control.gateway_state import GatewayStateStore
from configs.inheritance.resolver import ConfigNodeValidationError
from configs.installer import install_user_configuration
from configs.runtime import read_jsonc_object


@pytest.fixture
def gateway_files(tmp_path: Path):
    root = tmp_path / "config"
    install_user_configuration(config_root=root, profile="default")
    return root


def test_installed_entry_has_only_explicit_ancestors(gateway_files: Path):
    root = gateway_files
    config = load_gateway_config(
        config_path=root / "gateway.jsonc", entry_path=root / "gateway_local.jsonc",
        schema_path=root / "gateway_schema.jsonc",
    )
    assert config.payload["config_version"] == 6
    assert [s.layer for s in config.source_details] == ["inline", "user", "user_local"]
    assert config.payload["network"] == {"proxy": {"mode": "environment"}}
    assert json.loads((root / "gateway.jsonc").read_text())["settings"] == {}


def test_custom_parent_bypasses_user_source(gateway_files: Path):
    root = gateway_files
    (root / "gateway.jsonc").write_text('invalid ignored file')
    custom = root / "custom.jsonc"
    custom.write_text(json.dumps({
        "config_version": 6, "extends": "builtin:gateway", "settings": {
            "gateway": {"logging": {"runtime": {"level": "debug"}}},
        },
    }))
    (root / "gateway_local.jsonc").write_text(json.dumps({
        "config_version": 6, "extends": "custom.jsonc", "settings": {},
    }))
    config = load_gateway_config(config_path=root / "gateway.jsonc", entry_path=root / "gateway_local.jsonc",
                                 schema_path=root / "gateway_schema.jsonc")
    assert config.payload["logging"]["runtime"]["level"] == "debug"
    assert root / "gateway.jsonc" not in config.source_paths
    assert [s.layer for s in config.source_details] == ["inline", "source", "user_local"]


def test_missing_parent_never_uses_previous_fixed_layers(gateway_files: Path):
    root = gateway_files
    (root / "gateway_local.jsonc").write_text(json.dumps({
        "config_version": 6, "extends": "missing.jsonc", "settings": {},
    }))
    with pytest.raises(FileNotFoundError):
        load_gateway_config(config_path=root / "gateway.jsonc", entry_path=root / "gateway_local.jsonc",
                            schema_path=root / "gateway_schema.jsonc")


def test_active_restores_its_source_documents_without_current_parent(gateway_files: Path):
    root = gateway_files
    args = {"config_path": root / "gateway.jsonc", "entry_path": root / "gateway_local.jsonc",
            "schema_path": root / "gateway_schema.jsonc", "gateway_id": "gateway-test"}
    with GatewayStateStore(path=root / "gateway.sqlite") as store:
        config = load_gateway_config(**args, state_store=store)
        service = GatewayConfigReloadService(
            state_store=store, config=config, config_path=root / "gateway.jsonc",
            local_config_path=root / "gateway_local.jsonc", gateway_id="gateway-test",
        )
        service.initialize_active_snapshot()
        (root / "gateway.jsonc").write_text('invalid current source')
        restored = load_gateway_config(**args, state_store=store, startup=True)
        assert restored.payload == config.payload
        assert restored.graph.source_documents == config.graph.source_documents


@pytest.fixture
def source_service(gateway_files: Path):
    root = gateway_files
    args = {"config_path": root / "gateway.jsonc", "entry_path": root / "gateway_local.jsonc",
            "schema_path": root / "gateway_schema.jsonc", "gateway_id": "gateway-test"}
    with GatewayStateStore(path=root / "gateway.sqlite") as store:
        config = load_gateway_config(**args, state_store=store)
        service = GatewayConfigReloadService(
            state_store=store, config=config, config_path=root / "gateway.jsonc",
            local_config_path=root / "gateway_local.jsonc", schema_path=root / "gateway_schema.jsonc",
            gateway_id="gateway-test",
        )
        service.initialize_active_snapshot()
        yield service, store, root, args


def write_node(path: Path, *, parent: str, settings: dict[str, object] | None = None):
    path.write_text(json.dumps({"config_version": 6, "extends": parent, "settings": settings or {}}))


def test_user_data_replaces_the_route_and_inherits_categories_independently(gateway_files: Path):
    root = gateway_files
    user, local = root / "gateway.jsonc", root / "gateway_local.jsonc"
    peer = "gateway_" + "a" * 32
    write_node(user, parent="builtin:gateway", settings={"gateway": {"user_data": {
        "shared_source": {"gateway_id": peer, "connection_id": "first"}, "memory": {"enabled": False},
    }}})
    for gateway_id in (peer, None):
        write_node(local, parent="user:gateway", settings={"gateway": {"user_data": {
            "shared_source": {"gateway_id": gateway_id}, "skills": {"enabled": False},
        }}})
        config = load_gateway_config(config_path=user, entry_path=local, schema_path=root / "gateway_schema.jsonc")
        assert config.user_data.shared_source.gateway_id == gateway_id
        assert config.user_data.shared_source.connection_id is None
        assert not config.user_data.memory.enabled and not config.user_data.skills.enabled
        assert config.user_data.instructions.enabled
        assert config.payload["user_data"]["shared_source"] == {"gateway_id": gateway_id}


@pytest.mark.parametrize("user_data", [
    {"shared_source": {"gateway_id": None, "connection_id": "invalid"}},
    {"shared_source": {"gateway_id": "host-name"}},
    {"shared_source": {"connection_id": "missing-target"}},
    {"instructions": {"enabled": 1}},
    {"skills": {"shared_source": {"gateway_id": None}}},
])
def test_user_data_invalid_definitions_rejected_before_materialization(gateway_files: Path, user_data):
    user = gateway_files / "gateway.jsonc"
    write_node(user, parent="builtin:gateway", settings={"gateway": {"user_data": user_data}})
    with GatewayStateStore(path=gateway_files / "gateway.sqlite") as store:
        with pytest.raises(ConfigNodeValidationError):
            load_gateway_config(config_path=user, schema_path=gateway_files / "gateway_schema.jsonc", state_store=store)
        assert store.get_source_layer("gateway_mutable_override") is None


def test_v6_without_user_data_retains_frozen_sources_and_digest(gateway_files: Path):
    root = gateway_files
    inline = root / "gateway_inline.jsonc"
    original = read_jsonc_object(Path.cwd() / "configs/gateway_inline.jsonc")
    defaults = original["settings"]["gateway"].pop("user_data")
    inline.write_text(json.dumps(original))
    args = {"config_path": root / "gateway.jsonc", "entry_path": root / "gateway_local.jsonc",
            "schema_path": root / "gateway_schema.jsonc", "inline_config_path": inline, "gateway_id": "gateway-test"}
    with GatewayStateStore(path=root / "gateway.sqlite") as store:
        config = load_gateway_config(**args, state_store=store)
        service = GatewayConfigReloadService(
            state_store=store, config=config, config_path=root / "gateway.jsonc",
            local_config_path=root / "gateway_local.jsonc", gateway_id="gateway-test",
        )
        service.initialize_active_snapshot()
        document = service.get_source_document(source_key="gateway_mutable_override")
        assert document.effective["user_data"] == document.source_effective["user_data"] == defaults
        assert "user_data" not in document.source_inherited
        assert not any(origin.path.startswith("/user_data") for origin in document.origins)
        inline.write_bytes((Path.cwd() / "configs/gateway_inline.jsonc").read_bytes())
        restored = load_gateway_config(**args, state_store=store, startup=True)
        assert restored.revision == config.revision
        assert restored.graph.source_documents == config.graph.source_documents
        assert "user_data" not in restored.payload
        assert restored.user_data.model_dump() == defaults


@pytest.mark.asyncio
async def test_parent_switch_updates_sources_without_business_revision(source_service):
    service, store, root, args = source_service
    initial = store.get_active_config_snapshot("gateway")
    write_node(root / "alternative.jsonc", parent="builtin:gateway")
    write_node(root / "gateway_local.jsonc", parent="alternative.jsonc")
    await service.reload()
    current = store.get_active_config_snapshot("gateway")
    assert current.active_revision == initial.active_revision
    assert current.effective_digest == initial.effective_digest
    assert current.source_baseline != initial.source_baseline
    assert "gateway_mutable_override" not in current.source_baseline
    # 旧物化行仍存在，但不能被当作当前依赖或重新参与合并。
    assert store.get_source_layer("gateway_mutable_override") is not None
    restored = load_gateway_config(**args, state_store=store, startup=True)
    assert restored.graph.source_documents == service.config.graph.source_documents
    assert root / "gateway.jsonc" not in restored.source_paths
    events = service.list_events()
    assert len(events) == 1 and events[0].result == "unchanged"
    assert events[0].active_revision == initial.active_revision


@pytest.mark.asyncio
async def test_parent_change_during_runtime_apply_rejects_promotion(source_service):
    from app.gateway.runtime.consumer_protocol import GatewayRuntimeConsumerApplyResult
    from app.services.infrastructure.config.state import ConfigConflictError

    service, store, root, _ = source_service
    initial = store.get_active_config_snapshot("gateway")
    write_node(root / "gateway.jsonc", parent="builtin:gateway", settings={
        "gateway": {"logging": {"runtime": {"level": "debug"}}},
    })

    async def apply(candidate, previous, fence, assert_claim):
        assert_claim()
        write_node(root / "gateway.jsonc", parent="builtin:gateway", settings={
            "gateway": {"logging": {"runtime": {"level": "error"}}},
        })
        return GatewayRuntimeConsumerApplyResult(stages=(), proofs=())

    service._on_runtime_config = apply
    with pytest.raises(ConfigConflictError):
        await service.reload()
    assert store.get_active_config_snapshot("gateway") == initial
    assert service.config.payload["logging"]["runtime"]["level"] != "debug"
    assert service.status().state == "conflict"


@pytest.mark.asyncio
async def test_watcher_repairs_missing_parent_directory(source_service):
    service, store, root, _ = source_service
    await service.start()
    try:
        write_node(root / "gateway_local.jsonc", parent="new_parent/parent.jsonc")
        async with asyncio.timeout(8):
            while service.status().healthy:
                await asyncio.sleep(0.05)
        assert root / "new_parent/parent.jsonc" in service._watcher._candidate_paths
        (root / "new_parent").mkdir()
        write_node(root / "new_parent/parent.jsonc", parent="builtin:gateway", settings={
            "gateway": {"logging": {"runtime": {"level": "debug"}}},
        })
        async with asyncio.timeout(8):
            while service.config.payload["logging"]["runtime"]["level"] != "debug":
                await asyncio.sleep(0.05)
        assert service.status().healthy
        assert store.get_active_config_snapshot("gateway").payload["logging"]["runtime"]["level"] == "debug"
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_hot_parent_switch_ignores_retired_source_rows(source_service):
    service, store, root, _ = source_service
    initial = store.get_active_config_snapshot("gateway")
    write_node(root / "alternative.jsonc", parent="builtin:gateway", settings={
        "gateway": {"logging": {"runtime": {"level": "debug"}}},
    })
    write_node(root / "gateway_local.jsonc", parent="alternative.jsonc")
    await service.reload()
    current = store.get_active_config_snapshot("gateway")
    assert current.active_revision > initial.active_revision
    assert current.payload["logging"]["runtime"]["level"] == "debug"
    assert "gateway_mutable_override" not in current.source_baseline
    assert store.get_source_layer("gateway_mutable_override") is not None


@pytest.mark.asyncio
async def test_source_writer_rechecks_all_parents_before_file_write(source_service):
    from app.schemas.gateway.config import GatewayConfigSourceEditRequest
    from app.services.infrastructure.config.state import ConfigConflictError

    service, _, root, _ = source_service
    key = "gateway_local_mutable_override"
    document = service.get_source_document(source_key=key)
    original = (root / "gateway_local.jsonc").read_bytes()
    text = json.dumps({"config_version": 6, "extends": "user:gateway", "settings": {
        "gateway": {"logging": {"runtime": {"level": "debug"}}},
    }})
    request = GatewayConfigSourceEditRequest(
        gateway_id=document.gateway_id, source_key=key, jsonc=text, idempotency_key="parent-cas",
        base_file_digest=document.file_digest, base_layer_revision=document.layer_revision,
        base_layer_digest=document.layer_digest, expected_active_revision=document.active_revision,
        expected_active_digest=document.active_digest,
    )

    def change_parent(_candidate):
        write_node(root / "gateway.jsonc", parent="builtin:gateway", settings={
            "gateway": {"logging": {"runtime": {"level": "error"}}},
        })

    with pytest.raises(ConfigConflictError, match="父依赖"):
        await service.save_source_edit(source_key=key, request=request, validate_candidate=change_parent)
    assert (root / "gateway_local.jsonc").read_bytes() == original


def test_invalid_proxy_is_rejected_before_source_materialization(gateway_files: Path):
    root = gateway_files
    write_node(root / "gateway.jsonc", parent="builtin:gateway", settings={
        "network": {"proxy": {"mode": "explicit", "url": "http://user:password@example.com"}},
    })
    with GatewayStateStore(path=root / "gateway.sqlite") as store:
        with pytest.raises(ValueError):
            load_gateway_config(config_path=root / "gateway.jsonc", schema_path=root / "gateway_schema.jsonc", state_store=store)
        assert store.get_source_layer("gateway_mutable_override") is None


def test_same_file_profile_is_materialized_once(gateway_files: Path):
    root = gateway_files
    (root / "gateway_local.jsonc").write_text(json.dumps({
        "config_version": 6, "extends": "#/profiles/network", "settings": {},
        "profiles": {"network": {"extends": "user:gateway", "settings": {"network": {"proxy": {"mode": "direct"}}}}},
    }))
    config = load_gateway_config(config_path=root / "gateway.jsonc", entry_path=root / "gateway_local.jsonc",
                                 schema_path=root / "gateway_schema.jsonc")
    assert len(config.source_details) == 3
    assert config.payload["network"] == {"proxy": {"mode": "direct"}}


@pytest.mark.asyncio
async def test_restart_promotion_rejects_changed_parent_before_acquiring_claim(source_service):
    from app.gateway.config import REQUIRED_GATEWAY_CONSUMER_HEALTH_IDS
    from app.services.infrastructure.config.state import ConfigConflictError

    service, store, root, _ = source_service
    initial = store.get_active_config_snapshot("gateway")
    write_node(root / "gateway.jsonc", parent="builtin:gateway", settings={
        "gateway": {"runtime": {"gateway": {"process": {"health": {"poll_interval_seconds": 1}}}}},
    })
    await service.reload()
    status = service.status()
    assert status.state == "pending_restart"
    intent = store.get_gateway_restart_intent(candidate_ref=status.candidate_ref)
    proof = service.build_pending_restart_health_proof(
        candidate_ref=status.candidate_ref, generation=intent.target_generation,
        consumer_health_digests={key: "a" * 64 for key in REQUIRED_GATEWAY_CONSUMER_HEALTH_IDS},
    )
    # 准备完成后父文件被外部编辑，数据库来源行尚未被 watcher 导入。
    write_node(root / "gateway.jsonc", parent="builtin:gateway", settings={
        "gateway": {"runtime": {"gateway": {"process": {"health": {"poll_interval_seconds": 2}}}}},
    })
    with pytest.raises(ConfigConflictError, match="父依赖"):
        service.record_pending_restart_proof(candidate_ref=status.candidate_ref, health_proof=proof)
    assert store.get_active_config_snapshot("gateway") == initial
    assert store.get_config_apply_claim(config_domain="gateway") is None
    assert store.get_gateway_restart_intent(candidate_ref=status.candidate_ref).state == "pending"


@pytest.mark.asyncio
async def test_source_only_commit_rejects_stale_active_provenance(source_service):
    from app.services.infrastructure.config.state import ConfigConflictError

    service, store, root, _ = source_service
    initial = store.get_active_config_snapshot("gateway")
    write_node(root / "alternative.jsonc", parent="builtin:gateway")
    write_node(root / "gateway_local.jsonc", parent="alternative.jsonc")
    await service.reload()
    current = store.get_active_config_snapshot("gateway")
    assert current.active_revision == initial.active_revision
    with pytest.raises(ConfigConflictError, match="active CAS"):
        store.refresh_active_config_sources(
            config_domain="gateway", expected_active_revision=initial.active_revision,
            effective_digest=initial.effective_digest, expected_source_baseline=initial.source_baseline,
            source_baseline=current.source_baseline, source_generation=current.source_generation,
            layer_revisions=current.layer_revisions, layer_digests=current.layer_digests,
        )
    assert store.get_active_config_snapshot("gateway") == current


def test_source_inspection_inherits_actual_profile_parent(source_service):
    service, _, root, _ = source_service
    (root / "gateway_local.jsonc").write_text(json.dumps({
        "config_version": 6, "extends": "#/profiles/network", "settings": {},
        "profiles": {"network": {"extends": "user:gateway", "settings": {"network": {"proxy": {"mode": "direct"}}}}},
    }))
    document = service.get_source_document(source_key="gateway_local_mutable_override")
    assert document.source_inherited["network"] == {"proxy": {"mode": "direct"}}
    assert document.source_effective["network"] == {"proxy": {"mode": "direct"}}
    assert document.model_dump(mode="json")["source_inherited"] == document.source_inherited
    selected = [node for node in document.nodes if node.source_key == "gateway_local_mutable_override"]
    assert {node.definition_path for node in selected} == {"", "/profiles/network"}
    root = next(node for node in selected if not node.definition_path)
    profile = next(node for node in selected if node.definition_path)
    assert root.parent_id == profile.node_id


async def test_source_document_reads_profile_only_file_without_resolving_unused_root(source_service):
    service, store, root, _ = source_service
    path = root / "profile-only.jsonc"
    text = "// 仅 profile 参与，根继承不得被展开\n" + json.dumps({
        "config_version": 6, "extends": "unused-missing.jsonc", "settings": {}, "profiles": {
            "network": {"extends": "user:gateway", "settings": {"network": {"proxy": {"mode": "direct"}}}},
            "unused": {"extends": "another-missing.jsonc", "settings": {}},
        },
    })
    path.write_text(text)
    write_node(root / "gateway_local.jsonc", parent="profile-only.jsonc#/profiles/network")
    await service.reload()
    config = service.config
    source_key = next(source.source_key for source in config.source_details if source.layer == "source")
    initial = store.get_active_config_snapshot("gateway")

    document = service.get_source_document(source_key=source_key)

    assert document.jsonc == text
    assert document.source_inherited == {}
    assert document.source_effective["network"] == {"proxy": {"mode": "direct"}}
    actual = [node for node in document.model_dump(mode="json")["nodes"] if node["source_key"] == source_key]
    assert len(actual) == 1 and actual[0]["definition_path"] == "/profiles/network"
    assert actual[0]["reference"] == str(path) + "#/profiles/network"
    assert all(node.parent_id is None or any(parent.node_id == node.parent_id for parent in document.nodes)
               for node in document.nodes)
    assert store.get_active_config_snapshot("gateway") == initial
    assert path.read_text() == text


def test_absent_source_preview_keeps_real_disk_dependency(gateway_files: Path):
    root = gateway_files
    path = root / "gateway.jsonc"
    path.unlink()
    config = load_gateway_config(config_path=path, schema_path=root / "gateway_schema.jsonc",
        persist_migrations=False, source_overrides={"gateway_mutable_override": {
            "config_version": 6, "extends": "builtin:gateway", "settings": {},
        }})
    assert config.payload["config_version"] == 6
    assert not path.exists()
    assert config.graph.dependencies[path].presence == "absent"
    GatewayConfigReloadService._verify_source_dependencies(config)


@pytest.mark.asyncio
@pytest.mark.parametrize("reload_parent", [False, True])
async def test_source_edit_rejects_retired_source_without_writing(source_service, reload_parent):
    from app.schemas.gateway.config import GatewayConfigSourceEditRequest
    from app.services.infrastructure.config.state import ConfigConflictError

    service, store, root, _ = source_service
    key = "gateway_mutable_override"
    document = service.get_source_document(source_key=key)
    original = (root / "gateway.jsonc").read_bytes()
    initial = store.get_active_config_snapshot("gateway")
    request = GatewayConfigSourceEditRequest(
        gateway_id=document.gateway_id, source_key=key,
        jsonc=json.dumps({"config_version": 6, "extends": "builtin:gateway", "settings": {
            "gateway": {"logging": {"runtime": {"level": "debug"}}},
        }}), idempotency_key="retired-source",
        base_file_digest=document.file_digest, base_layer_revision=document.layer_revision,
        base_layer_digest=document.layer_digest, expected_active_revision=document.active_revision,
        expected_active_digest=document.active_digest,
    )
    write_node(root / "alternative.jsonc", parent="builtin:gateway")
    write_node(root / "gateway_local.jsonc", parent="alternative.jsonc")
    if reload_parent:
        await service.reload()
    with pytest.raises(ConfigConflictError, match="父链"):
        await service.save_source_edit(source_key=key, request=request)
    assert (root / "gateway.jsonc").read_bytes() == original
    assert store.get_active_config_snapshot("gateway").active_revision == initial.active_revision
    assert store.get_pending_config_candidate(config_domain="gateway", idempotency_key="retired-source") is None
