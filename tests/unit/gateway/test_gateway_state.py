from __future__ import annotations

import json
import sqlite3
import time
from copy import deepcopy
from datetime import datetime, timezone

import pytest

from app.core.sqlite_state import SQLiteStateDatabase
from app.gateway.control import gateway_state as gateway_state_module
from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.federation import FEDERATION_PROTOCOL_VERSION
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from app.services.infrastructure.config.state import (
    ConfigConflictError,
    ConfigEventCursorGoneError,
    ConfigEventInput,
)


@pytest.fixture
def registry_owner() -> dict[str, str]:
    return {
        "gateway_id": "gateway_11111111111111111111111111111111",
        "workspace_id": "11111111-1111-4111-8111-111111111111",
    }


@pytest.fixture
def registry_remote_connection_payload(registry_owner):
    return {
        "schema_version": 14,
        "gateway_id": registry_owner["gateway_id"],
        "active_workspace": None,
        "targets": [],
        "remote_gateway_connections": [
            {
                "connection_id": "config",
                "remote_gateway_id": "gateway_22222222222222222222222222222222",
                "source_owner": "config",
                "remote_config_event_cursor": 1,
            },
            {
                "connection_id": "manual",
                "remote_gateway_id": "gateway_22222222222222222222222222222222",
                "source_owner": "manual",
                "remote_config_event_cursor": 1,
            },
        ],
    }


@pytest.mark.parametrize(
    ("owner", "scope_ids", "changed_id", "incoming_ids", "expected_ids"),
    [
        ("config_batch", (), "config", ("config",), {"config", "manual"}),
        ("remote_projection", ("manual",), "manual", ("manual",), {"config", "manual"}),
        ("manual_crud", (), None, (), {"config", "manual"}),
        ("system", (), None, (), {"config", "manual"}),
        ("config_batch", (), None, (), {"manual"}),
        ("remote_projection", ("manual",), None, (), {"config"}),
    ],
)
def test_gateway_registry_connection_scope_persists_without_overwriting_peers(
    tmp_path,
    registry_remote_connection_payload,
    owner,
    scope_ids,
    changed_id,
    incoming_ids,
    expected_ids,
):
    path = tmp_path / "gateway.sqlite"
    payload = deepcopy(registry_remote_connection_payload)
    with GatewayStateStore(path=path) as state:
        state.replace_workspace_registry(payload, expected_revision=0)
        incoming = deepcopy(payload)
        incoming["remote_gateway_connections"] = [
            entry
            for entry in incoming["remote_gateway_connections"]
            if entry["connection_id"] in incoming_ids
        ]
        for entry in incoming["remote_gateway_connections"]:
            if entry["connection_id"] == changed_id:
                entry["remote_config_event_cursor"] = 2
        assert (
            state.replace_workspace_registry(
                incoming,
                expected_revision=1,
                owner=owner,
                remote_gateway_connection_ids=scope_ids,
            )
            == 2
        )
    with GatewayStateStore(path=path) as reopened:
        saved = reopened.load_workspace_registry()
        assert saved is not None
        connections = {
            entry["connection_id"]: entry
            for entry in saved["remote_gateway_connections"]
        }
        assert set(connections) == expected_ids
        for identity, entry in connections.items():
            assert entry["remote_config_event_cursor"] == (
                2 if identity == changed_id else 1
            )
        assert saved["registry_revision"] == reopened.get_registry_revision() == 2


@pytest.mark.parametrize(
    ("failure", "error_type", "message"),
    [
        ("source_owner", PermissionError, "改变 connection source owner"),
        ("foreign_connection", PermissionError, "其他 connection owner"),
        ("missing_connection", ValueError, "连接关联缺失或归属错误"),
        ("stale_revision", ConfigConflictError, "revision CAS"),
    ],
)
def test_gateway_registry_failed_connection_publication_is_atomic(
    tmp_path,
    registry_remote_connection_payload,
    failure,
    error_type,
    message,
):
    path = tmp_path / "gateway.sqlite"
    payload = deepcopy(registry_remote_connection_payload)
    payload["targets"] = [
        {
            "gateway_id": "gateway_22222222222222222222222222222222",
            "workspace_id": "11111111-1111-4111-8111-111111111111",
            "owner": "remote_projection",
            "target_namespace": "remote",
            "connection_kind": "remote_gateway",
            "remote_gateway_connection_ids": ["manual"],
        }
    ]
    with GatewayStateStore(path=path) as state:
        state.replace_workspace_registry(payload, expected_revision=0)
        before = state.load_workspace_registry()
        incoming = deepcopy(payload)
        if failure == "source_owner":
            incoming["remote_gateway_connections"][1]["source_owner"] = "config"
        elif failure == "foreign_connection":
            incoming["remote_gateway_connections"][0]["remote_config_event_cursor"] = 2
        elif failure == "missing_connection":
            incoming["remote_gateway_connections"].pop()
        else:
            incoming["remote_gateway_connections"][1]["remote_config_event_cursor"] = 2
        with pytest.raises(error_type, match=message):
            state.replace_workspace_registry(
                incoming,
                expected_revision=0 if failure == "stale_revision" else 1,
                owner="remote_projection",
                remote_gateway_connection_ids=("manual",),
            )
        assert state.load_workspace_registry() == before
        assert state.get_registry_revision() == 1
    with GatewayStateStore(path=path) as reopened:
        assert reopened.load_workspace_registry() == before
        assert reopened.get_registry_revision() == 1


def test_gateway_config_source_mirror_migrates_but_keeps_control_plane_kv(
    tmp_path, registry_owner,
):
    """legacy ``gateway_config`` 的 config 来源层镜像行并入权威 layer 表；
    控制面独有 KV（``workspace_registry_meta``/``gateway_connection_ids``）必须留下。"""

    path = tmp_path / "gateway.sqlite"
    database = SQLiteStateDatabase(
        path=path,
        schema_version=15,
        migrations=gateway_state_module._GATEWAY_MIGRATIONS[:15],
    )
    try:
        connection = database.connection()
        try:
            connection.execute(
                "INSERT INTO gateway_config(config_key, config_version, "
                "payload_json, updated_at) VALUES "
                "('gateway_mutable_override', 1, ?, '2026-01-01T00:00:00+00:00'), "
                "('workspace_registry_meta', 1, ?, '2026-01-01T00:00:00+00:00'), "
                "('gateway_connection_ids', 3, ?, '2026-01-01T00:00:00+00:00')",
                (
                    json.dumps({"ui": {"theme": "dark"}}),
                    json.dumps({"schema_version": 14, "gateway_id": registry_owner["gateway_id"], "registry_revision": 2}),
                    json.dumps({"entries": []}),
                ),
            )
            connection.execute(
                "DELETE FROM config_source_layers "
                "WHERE config_key = 'gateway_mutable_override'"
            )
        finally:
            connection.close()
    finally:
        database.close()

    state = GatewayStateStore(path=path)
    try:
        layer = state.get_source_layer("gateway_mutable_override")
        assert layer is not None
        assert layer.payload == {"ui": {"theme": "dark"}}
        # 镜像行被下线，但控制面 KV 原样保留。
        assert state.get_config("gateway_mutable_override") is None
        assert state.get_config("workspace_registry_meta") is not None
        assert state.get_config("gateway_connection_ids") is not None
    finally:
        state.close()


def test_gateway_state_shared_processes_must_be_explicit(tmp_path):
    first = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        with pytest.raises(RuntimeError, match="已被另一个进程占用"):
            GatewayStateStore(path=tmp_path / "gateway.sqlite")
        shared = GatewayStateStore(
            path=tmp_path / "gateway.sqlite",
            allow_shared_processes=True,
        )
        shared.close()
    finally:
        first.close()


def test_gateway_state_keeps_config_in_control_database(tmp_path):
    store = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        store.set_config(
            config_key="gateway",
            config_version=3,
            payload={"history_loading": {"initial_turns": 1}},
        )
        record = store.get_config("gateway")
        assert record is not None
        assert record.config_version == 3
        assert record.payload == {"history_loading": {"initial_turns": 1}}
        assert store.diagnostics().path.endswith("gateway.sqlite")
    finally:
        store.close()


def test_gateway_source_layer_records_uri_and_drops_real_path(tmp_path):
    """层行只记录来源 URI 兄弟字段，真实路径与备份路径列被物理移除。"""

    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        record = state.sync_config_source(
            config_key="gateway_inline",
            uri=(
                "backyard://inline/source-development-0_0_2/resources/config/"
                "gateway_inline"
            ),
            config_version=1,
            presence="present",
            payload={"ui": {"a": 1}},
            layer_digest="digest-1",
        )
        assert record.uri == (
            "backyard://inline/source-development-0_0_2/resources/config/gateway_inline"
        )
        columns = {
            str(row[1])
            for row in state.connection()
            .execute("PRAGMA table_info(config_source_layers)")
            .fetchall()
        }
        assert "uri" in columns
        assert "source_path" not in columns
        assert "backup_path" not in columns
    finally:
        state.close()


def test_gateway_source_layer_cas_and_owner_generation_guard(tmp_path):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        state.sync_config_source(
            config_key="workspace_mutable_override",
            uri=None,
            config_version=1,
            presence="present",
            payload={"ui": {"a": 1}},
            layer_digest="digest-1",
        )
        # layer revision / digest 显式 CAS 必须拒绝过期输入
        for key, kwargs in (
            ("revision", {"expected_layer_revision": 99}),
            ("digest", {"expected_layer_revision": 1, "expected_layer_digest": "stale"}),
        ):
            with pytest.raises(ConfigConflictError, match="source layer CAS"):
                state.sync_config_source(
                    config_key="workspace_mutable_override",
                    uri=None,
                    config_version=2,
                    presence="present",
                    payload={"ui": {"a": 2}},
                    layer_digest="digest-2",
                    **kwargs,
                )
        # 首次写入带期望 revision 时必须报初始 CAS 冲突
        with pytest.raises(ConfigConflictError, match="初始 CAS"):
            state.sync_config_source(
                config_key="brand_new_key",
                uri=None,
                config_version=1,
                presence="present",
                payload={"ui": {}},
                layer_digest="digest-new",
                expected_layer_revision=1,
            )
    finally:
        state.close()


def test_gateway_source_journal_owner_generation_guard_is_enforced(tmp_path):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        state.append_config_source_journal(
            source_key="user",
            source_event_id="event-1",
            uri=None,
            presence="present",
            layer_revision=1,
            layer_digest="a",
            previous_digest=None,
            origin="file-watcher",
            fanout_id="fanout-1",
        )
        # 人为把 owner 水位推到与 journal 水位不一致：下一次 append 必须 fail closed
        connection = state.connection()
        try:
            connection.execute(
                "UPDATE config_source_owner SET next_generation = ? WHERE source_key = 'user'",
                (99,),
            )
            connection.commit()
        finally:
            connection.close()
        with pytest.raises(ConfigConflictError, match="source owner generation CAS"):
            state.append_config_source_journal(
                source_key="user",
                source_event_id="event-2",
                uri=None,
                presence="absent",
                layer_revision=2,
                layer_digest="b",
                previous_digest="a",
                origin="file-watcher",
                fanout_id="fanout-2",
            )
    finally:
        state.close()


def test_gateway_source_high_water_mark_rejects_missing_owner_with_journal(tmp_path):
    """水位行被外部清空但 journal 仍在时必须报错，不能返回虚假 0 让 CAS 静默失配。"""

    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        assert state.source_generation_high_water_mark(source_key="user") == 0
        state.append_config_source_journal(
            source_key="user",
            source_event_id="event-1",
            uri=None,
            presence="present",
            layer_revision=1,
            layer_digest="a",
            previous_digest=None,
            origin="file-watcher",
            fanout_id="fanout-1",
        )
        assert state.source_generation_high_water_mark(source_key="user") == 1
        connection = state.connection()
        try:
            connection.execute("DELETE FROM config_source_owner WHERE source_key = 'user'")
            connection.commit()
        finally:
            connection.close()
        with pytest.raises(RuntimeError, match="水位缺失但 journal 已有 generation"):
            state.source_generation_high_water_mark(source_key="user")
    finally:
        state.close()


def test_gateway_source_high_water_mark_rejects_corrupt_next_generation(tmp_path):
    """next_generation 损坏为 0 时不得算出 -1 高水位，必须响亮失败。"""

    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        connection = state.connection()
        try:
            connection.execute(
                "INSERT INTO config_source_owner(source_key, next_generation) "
                "VALUES ('user', 0)"
            )
            connection.commit()
        finally:
            connection.close()
        with pytest.raises(RuntimeError, match="next_generation 非法"):
            state.source_generation_high_water_mark(source_key="user")
    finally:
        state.close()


def test_gateway_source_owner_guard_applies_inside_sync_transaction(tmp_path):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        # sync_config_source 在同一事务内经 _append_config_source_journal_in_connection
        # 追加 journal，owner 水位不一致时必须在事务内 fail closed 并回滚整个 sync。
        state.sync_config_source(
            config_key="workspace_mutable_override",
            uri=None,
            config_version=1,
            presence="present",
            payload={"ui": {"a": 1}},
            layer_digest="d1",
            journal_origin="file-watcher",
            source_event_id="sync-event-1",
            fanout_id="sync-fanout-1",
        )
        connection = state.connection()
        try:
            connection.execute(
                "UPDATE config_source_owner SET next_generation = 99"
            )
            connection.commit()
        finally:
            connection.close()
        with pytest.raises(ConfigConflictError, match="source owner generation CAS"):
            state.sync_config_source(
                config_key="workspace_mutable_override",
                uri=None,
                config_version=2,
                presence="present",
                payload={"ui": {"a": 2}},
                layer_digest="d2",
                journal_origin="file-watcher",
                source_event_id="sync-event-2",
                fanout_id="sync-fanout-2",
            )
        # 事务整体回滚：layer 仍停留在上一次成功提交的 revision
        assert state.get_source_layer("workspace_mutable_override").layer_revision == 1
    finally:
        state.close()


def test_gateway_registry_uses_sqlite_without_mixing_session_indexes(tmp_path, registry_owner):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        registry = GatewayWorkspaceRegistry(
            storage_path=tmp_path / "workspaces.json",
            state_store=state,
            gateway_id=registry_owner["gateway_id"],
        )
        registry.upsert(
            WorkspaceTarget(
                gateway_id=registry_owner["gateway_id"],
                workspace_id=registry_owner["workspace_id"],
                name="A",
                root_path=str(tmp_path / "workspace-a"),
                backend_url="http://127.0.0.1:8010",
                connection_kind="local",
            )
        )
        restored = GatewayWorkspaceRegistry(
            storage_path=tmp_path / "workspaces.json",
            state_store=state,
            gateway_id=registry_owner["gateway_id"],
        )
        assert [target.key for target in restored.targets()] == [(registry_owner["gateway_id"], registry_owner["workspace_id"])]
        assert state.diagnostics().path.endswith("gateway.sqlite")
        assert not (tmp_path / "workspace-a" / "rollout" / "index.sqlite").exists()
    finally:
        state.close()


def test_gateway_restart_intent_requires_matching_candidate_and_proof(tmp_path, registry_owner):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        state.create_pending_config_candidate(
            config_domain="gateway",
            candidate_id="candidate_1_hash",
            idempotency_key="reload:1:hash",
            payload={"workspaces": []},
            source_baseline={},
            candidate_digest="hash",
            effective_digest="hash",
            target_generation="gateway-runtime",
            fencing_token=None,
            state="candidate_validated",
            base_active_revision=7,
        )
        state.update_pending_config_candidate_state(
            config_domain="gateway",
            candidate_id="candidate_1_hash",
            expected_state="candidate_validated",
            state="pending_restart",
        )
        intent = state.request_gateway_restart(
            candidate_ref="candidate-ref-1",
            candidate_id="candidate_1_hash",
            base_active_revision=1,
            old_generation="gateway-generation-old",
            target_generation="gateway-generation-new",
            requested_by="test",
            gateway_id=registry_owner["gateway_id"],
        )
        assert intent.state == "pending"
        assert intent.gateway_id == registry_owner["gateway_id"]
        assert state.load_gateway_pending_candidate(
            candidate_ref="candidate-ref-1",
            gateway_id=registry_owner["gateway_id"],
        ).candidate_id == "candidate_1_hash"
        with pytest.raises(ConfigConflictError, match="不属于当前 Gateway"):
            state.load_gateway_pending_candidate(
                candidate_ref="candidate-ref-1",
                gateway_id="gateway_22222222222222222222222222222222",
            )
        connection = state.connection()
        try:
            connection.execute(
                "UPDATE gateway_restart_intent SET gateway_id = NULL "
                "WHERE candidate_ref = ?",
                ("candidate-ref-1",),
            )
            connection.commit()
        finally:
            connection.close()
        with pytest.raises(ConfigConflictError, match="缺少 gateway_id"):
            state.load_gateway_pending_candidate(
                candidate_ref="candidate-ref-1",
                gateway_id=registry_owner["gateway_id"],
            )
        connection = state.connection()
        try:
            connection.execute(
                "UPDATE gateway_restart_intent SET gateway_id = ?, expires_at = ? "
                "WHERE candidate_ref = ?",
                (
                    registry_owner["gateway_id"],
                    "1970-01-01T00:00:00+00:00",
                    "candidate-ref-1",
                ),
            )
            connection.commit()
        finally:
            connection.close()
        with pytest.raises(ConfigConflictError, match="已过期"):
            state.load_gateway_pending_candidate(
                candidate_ref="candidate-ref-1",
                gateway_id=registry_owner["gateway_id"],
            )
        pending = state.get_pending_config_candidate(
            config_domain="gateway",
            candidate_id="candidate_1_hash",
        )
        assert pending is not None
        assert pending.base_active_revision == 7
        assert pending.candidate_id == intent.candidate_id
        updated = state.update_gateway_restart_intent(
            candidate_ref="candidate-ref-1",
            expected_state="pending",
            state="applying",
            fencing_token=intent.fencing_token,
        )
        assert updated.state == "applying"
        proof = state.update_gateway_restart_intent(
            candidate_ref="candidate-ref-1",
            expected_state="applying",
            state="active",
            fencing_token=intent.fencing_token,
            health_proof={
                "generation": "gateway-generation-new",
                "health_digest": "health-hash",
            },
        )
        assert proof.health_proof == {
            "generation": "gateway-generation-new",
            "health_digest": "health-hash",
        }
    finally:
        state.close()


def test_gateway_apply_journal_records_idempotent_side_effect(tmp_path):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        state.start_config_apply_journal(
            config_domain="gateway",
            apply_id="apply-side-effect",
            candidate_id="candidate-side-effect",
            attempt_id="attempt-side-effect",
            owner="test",
            base_active_revision=1,
            pending_revision=2,
            source_baseline={},
            active_baseline={},
        )
        side_effect = {"resource": "registry", "action": "reconcile"}
        first = state.append_config_apply_side_effect(
            apply_id="apply-side-effect",
            side_effect=side_effect,
        )
        second = state.append_config_apply_side_effect(
            apply_id="apply-side-effect",
            side_effect=side_effect,
        )
        assert first.side_effects == (side_effect,)
        assert second.side_effects == (side_effect,)
        state.update_config_apply_journal(
            apply_id="apply-side-effect",
            expected_state="applying",
            state="committed",
        )
        with pytest.raises(RuntimeError, match="副作用追加状态 CAS"):
            state.append_config_apply_side_effect(
                apply_id="apply-side-effect",
                side_effect={"resource": "proxy", "action": "drain"},
            )
    finally:
        state.close()


def test_gateway_apply_journal_requires_explicit_compensation_result(tmp_path):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        state.start_config_apply_journal(
            config_domain="gateway",
            apply_id="apply-compensation",
            candidate_id="candidate-compensation",
            attempt_id="attempt-compensation",
            owner="test",
            base_active_revision=1,
            pending_revision=2,
            source_baseline={},
            active_baseline={},
        )
        state.append_config_apply_side_effect(
            apply_id="apply-compensation",
            side_effect={"resource": "registry", "action": "reconcile"},
        )
        failed = state.record_config_apply_compensation(
            apply_id="apply-compensation",
            expected_state="applying",
            compensation={
                "resource": "registry",
                "action": "rollback",
                "status": "failed",
                "error": "旧 registry 无法恢复",
            },
        )
        assert failed.state == "recovery_required"
        assert failed.last_error == "旧 registry 无法恢复"

        compensated = state.record_config_apply_compensation(
            apply_id="apply-compensation",
            compensation={
                "resource": "registry",
                "action": "rollback",
                "status": "succeeded",
            },
        )
        assert compensated.state == "compensated"
        assert [item["phase"] for item in compensated.side_effects if "phase" in item] == [
            "compensation",
            "compensation",
        ]
    finally:
        state.close()


def test_gateway_active_promotion_commits_apply_journal_atomically(tmp_path):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        active = state.ensure_active_config_snapshot(
            config_domain="gateway",
            payload={"config_version": 1, "workspaces": []},
            source_baseline={},
            source_generation=0,
            layer_revisions={},
            layer_digests={},
            effective_digest="active-digest",
            schema_version=2,
            secret_bindings={},
        )
        pending = state.create_pending_config_candidate(
            config_domain="gateway",
            candidate_id="candidate-atomic-promotion",
            idempotency_key="reload:atomic-promotion",
            payload={"config_version": 2, "workspaces": []},
            source_baseline={},
            candidate_digest="candidate-digest",
            effective_digest="candidate-digest",
            target_generation="gateway-runtime-2",
            fencing_token=None,
            state="candidate_validated",
            base_active_revision=active.active_revision,
            source_generation=0,
        )
        state.update_pending_config_candidate_state(
            config_domain="gateway",
            candidate_id=pending.candidate_id,
            expected_state="candidate_validated",
            state="applying",
        )
        pending = state.update_pending_config_candidate_state(
            config_domain="gateway",
            candidate_id=pending.candidate_id,
            expected_state="applying",
            state="recovery_required",
            last_error="旧 apply lease 已过期",
        )
        claim = state.begin_config_apply(
            config_domain="gateway",
            candidate_id=pending.candidate_id,
            attempt_id="attempt-atomic-promotion",
            apply_id="apply-atomic-promotion",
            owner="gateway-config-service",
            base_active_revision=active.active_revision,
            target_generation="gateway-runtime-2",
            pending_revision=pending.pending_revision,
            source_baseline={},
            active_baseline={},
            expected_candidate_state="recovery_required",
        )
        applying = state.get_pending_config_candidate(
            config_domain="gateway", candidate_id=pending.candidate_id
        )
        assert applying is not None
        assert applying.state == "applying"
        assert applying.last_error is None
        state.assert_config_apply_claim(
            config_domain="gateway",
            apply_id=claim.apply_id,
            fencing_token=claim.fencing_token,
        )
        with pytest.raises(ConfigConflictError, match="apply claim"):
            state.create_pending_config_candidate(
                config_domain="gateway", candidate_id="candidate-atomic-late",
                idempotency_key="reload:atomic-late", payload={"config_version": 3, "workspaces": []},
                source_baseline={}, candidate_digest="late-digest",
                effective_digest="late-digest", target_generation="gateway-runtime-3",
                fencing_token=None, state="candidate_validated", base_active_revision=active.active_revision,
            )
        with pytest.raises(ConfigConflictError, match="fencing"):
            state.assert_config_apply_claim(
                config_domain="gateway",
                apply_id=claim.apply_id,
                fencing_token="stale-fence",
            )

        promoted = state.promote_active_config_snapshot(
            config_domain="gateway",
            candidate_id=pending.candidate_id,
            payload={"config_version": 2, "workspaces": []},
            source_baseline={},
            source_generation=0,
            layer_revisions={},
            layer_digests={},
            effective_digest="candidate-digest",
            schema_version=2,
            expected_active_revision=active.active_revision,
            expected_pending_revision=pending.pending_revision,
            expected_pending_state="applying",
            expected_source_baseline={},
            expected_source_generation=0,
            expected_layer_revisions={},
            expected_layer_digests={},
            expected_fencing_token=claim.fencing_token,
            promoted_apply_id=claim.apply_id,
        )

        journal = state.get_config_apply_journal(apply_id=claim.apply_id)
        assert journal is not None
        assert journal.state == "committed"
        assert promoted.effective_digest == "candidate-digest"
        assert state.get_pending_config_candidate(
            config_domain="gateway", candidate_id=pending.candidate_id
        ).state == "active"
    finally:
        state.close()


def test_gateway_pending_candidate_persists_secret_binding_without_secret_value(
    tmp_path,
):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        pending = state.create_pending_config_candidate(
            config_domain="gateway",
            candidate_id="candidate-secret-binding",
            idempotency_key="reload:secret-binding",
            payload={"config_version": 1, "workspaces": [], "token": "env:BACKYARD_TOKEN"},
            source_baseline={},
            candidate_digest="candidate-secret-digest",
            effective_digest="candidate-secret-digest",
            target_generation="gateway-runtime-secret",
            fencing_token=None,
            state="candidate_validated",
            source_generation=1,
        )

        binding = pending.secret_bindings["/token"]
        assert binding["secret_ref"] == "env:BACKYARD_TOKEN"
        assert binding["secret_version"]
        assert binding["binding_digest"]
        with state.connection() as connection:
            persisted = connection.execute(
                "SELECT payload_json, secret_bindings_json FROM config_pending_candidate"
            ).fetchone()
        assert "BACKYARD_TOKEN" in persisted[0]
        assert "BACKYARD_TOKEN" in persisted[1]
    finally:
        state.close()


def test_gateway_restart_recovery_rotates_generation_and_fencing_token(tmp_path):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        state.create_pending_config_candidate(
            config_domain="gateway",
            candidate_id="candidate-recovery",
            idempotency_key="reload:recovery",
            payload={"workspaces": []},
            source_baseline={},
            candidate_digest="candidate-digest",
            effective_digest="effective-digest",
            target_generation="gateway-generation-old",
            fencing_token=None,
            state="candidate_validated",
        )
        state.update_pending_config_candidate_state(
            config_domain="gateway",
            candidate_id="candidate-recovery",
            expected_state="candidate_validated",
            state="pending_restart",
        )
        intent = state.request_gateway_restart(
            candidate_ref="candidate-ref-recovery",
            candidate_id="candidate-recovery",
            base_active_revision=None,
            old_generation="gateway-generation-before",
            target_generation="gateway-generation-old",
            requested_by="test",
        )
        claim = state.acquire_config_apply_claim(
            config_domain="gateway",
            candidate_id="candidate-recovery",
            attempt_id="attempt-recovery",
            apply_id="apply-recovery",
            owner="gateway-restart-supervisor",
            base_active_revision=None,
            target_generation=intent.target_generation,
            fencing_token=intent.fencing_token,
        )
        state.update_gateway_restart_intent(
            candidate_ref=intent.candidate_ref,
            expected_state="pending",
            state="applying",
            fencing_token=claim.fencing_token,
        )
        state.update_pending_config_candidate_state(
            config_domain="gateway",
            candidate_id="candidate-recovery",
            expected_state="pending_restart",
            state="applying",
        )
        state.start_config_apply_journal(
            config_domain="gateway",
            apply_id=claim.apply_id,
            candidate_id="candidate-recovery",
            attempt_id=claim.attempt_id,
            owner=claim.owner,
            base_active_revision=None,
            pending_revision=1,
            source_baseline={},
            active_baseline={},
        )
        connection = state.connection()
        try:
            connection.execute(
                "UPDATE config_apply_claim SET lease_expires_at = ? WHERE config_domain = 'gateway'",
                ("1970-01-01T00:00:00+00:00",),
            )
            connection.commit()
        finally:
            connection.close()

        assert state.recover_expired_config_applies(config_domain="gateway") == (
            "candidate-recovery",
        )
        assert state.get_pending_config_candidate(
            config_domain="gateway", candidate_id="candidate-recovery"
        ).state == "recovery_required"
        assert state.get_gateway_restart_intent(
            candidate_ref=intent.candidate_ref
        ).state == "recovery_required"
        assert state.get_config_apply_journal(
            apply_id=claim.apply_id
        ).state == "recovery_required"

        retried = state.retry_gateway_restart(
            candidate_ref=intent.candidate_ref,
            target_generation="gateway-generation-retry",
            requested_by="test-retry",
        )
        assert retried.state == "pending"
        assert retried.target_generation == "gateway-generation-retry"
        assert retried.fencing_token != intent.fencing_token
        pending = state.get_pending_config_candidate(
            config_domain="gateway", candidate_id="candidate-recovery"
        )
        assert pending is not None
        assert pending.state == "pending_restart"
        assert pending.target_generation == "gateway-generation-retry"
        assert pending.fencing_token == retried.fencing_token
    finally:
        state.close()


def test_expired_gateway_pending_restart_can_be_explicitly_retried(tmp_path, registry_owner):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        state.create_pending_config_candidate(
            config_domain="gateway",
            candidate_id="candidate-expired",
            idempotency_key="reload:expired",
            payload={"workspaces": []},
            source_baseline={},
            candidate_digest="candidate-expired-digest",
            effective_digest="effective-expired-digest",
            target_generation="gateway-generation-old",
            fencing_token=None,
            state="candidate_validated",
        )
        state.update_pending_config_candidate_state(
            config_domain="gateway",
            candidate_id="candidate-expired",
            expected_state="candidate_validated",
            state="pending_restart",
        )
        intent = state.request_gateway_restart(
            candidate_ref="candidate-ref-expired",
            candidate_id="candidate-expired",
            base_active_revision=None,
            old_generation="gateway-generation-before",
            target_generation="gateway-generation-old",
            requested_by="test",
            gateway_id=registry_owner["gateway_id"],
        )
        with state.connection() as connection:
            connection.execute(
                "UPDATE gateway_restart_intent SET expires_at = ? "
                "WHERE candidate_ref = ?",
                ("1970-01-01T00:00:00+00:00", intent.candidate_ref),
            )
            connection.commit()

        retried = state.retry_gateway_restart(
            candidate_ref=intent.candidate_ref,
            target_generation="gateway-generation-retry",
            requested_by="test-retry",
        )

        assert retried.state == "pending"
        assert retried.target_generation == "gateway-generation-retry"
        assert retried.fencing_token != intent.fencing_token
        assert retried.expires_at is not None
        assert retried.expires_at > datetime.now(timezone.utc)
    finally:
        state.close()


def test_corrupt_gateway_active_snapshot_enters_explicit_recovery_state(tmp_path):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        state.ensure_active_config_snapshot(
            config_domain="gateway",
            payload={"config_version": 1, "workspaces": []},
            source_baseline={},
            source_generation=0,
            layer_revisions={},
            layer_digests={},
            effective_digest="active-digest",
            secret_bindings={},
            schema_version=2,
        )
        connection = state.connection()
        try:
            connection.execute(
                "UPDATE config_active_snapshot SET payload_json = ? WHERE config_domain = 'gateway'",
                ("not-json",),
            )
            connection.commit()
        finally:
            connection.close()

        with pytest.raises(ValueError, match="Gateway active payload"):
            state.get_active_config_snapshot("gateway")
        connection = state.connection()
        try:
            row = connection.execute(
                "SELECT state, last_error FROM config_active_snapshot WHERE config_domain = 'gateway'"
            ).fetchone()
        finally:
            connection.close()
        assert row is not None
        assert row[0] == "recovery_required"
        assert "损坏" in row[1]
    finally:
        state.close()


def test_gateway_config_storage_persists_literal_secret_fields(tmp_path):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        state.set_config(
            config_key="gateway-secret",
            config_version=1,
            payload={"api_key": "local-dummy-key"},
        )
        record = state.get_config("gateway-secret")
        assert record is not None
        assert record.payload["api_key"] == "local-dummy-key"
    finally:
        state.close()


def test_legacy_gateway_secret_migration_blocks_irreversible_digest(tmp_path):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        connection = state.connection()
        try:
            connection.execute(
                """
                INSERT INTO gateway_config(config_key, config_version, payload_json, updated_at)
                VALUES ('legacy-digest', 1, ?, '2026-01-01T00:00:00+00:00')
                """,
                (json.dumps({"api_key": "literal-sha256:deadbeef"}),),
            )
            connection.commit()
        finally:
            connection.close()

        assert state.migrate_legacy_config_secrets("legacy-digest") == ("/api_key",)
        digest_record = state.get_config("legacy-digest")
        assert digest_record is not None
        assert digest_record.payload["api_key"] == "literal-sha256:deadbeef"
    finally:
        state.close()


def _append_gateway_event(
    state: GatewayStateStore, event_id: str, *, config_domain: str = "gateway"
) -> None:
    state.append_config_event(
        ConfigEventInput(
            event_id=event_id,
            config_domain=config_domain,
            candidate_id=None,
            attempt_id=None,
            apply_id=None,
            idempotency_key=None,
            commit_revision=None,
            active_revision=1,
            pending_revision=None,
            source="watcher",
            result="applied",
        )
    )


def test_gateway_config_event_bounds_distinguishes_lower_and_frontier(tmp_path):
    """下界按域受裁剪影响，前沿全局单调且裁剪后不回退。"""

    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        assert state.config_event_bounds(config_domain="gateway") == (None, 0)
        _append_gateway_event(state, "gateway-1")
        _append_gateway_event(state, "other-1", config_domain="other")
        # 本域下界只看本域；前沿是全局最大已分配 seq
        assert state.config_event_bounds(config_domain="gateway") == (1, 2)
        assert state.config_event_bounds(config_domain="unknown") == (None, 2)

        connection = state.connection()
        try:
            connection.execute(
                "UPDATE config_events SET occurred_at = '2000-01-01T00:00:00+00:00' "
                "WHERE event_id = 'gateway-1'"
            )
            connection.commit()
        finally:
            connection.close()
        assert state.prune_config_events(config_domain="gateway") == 1
        # 裁剪后本域下界消失，但前台前沿保持 2 不回退
        assert state.config_event_bounds(config_domain="gateway") == (None, 2)
    finally:
        state.close()


def test_gateway_config_event_bad_path_row_reports_locator(tmp_path):
    """外部篡改导致的坏行必须响亮失败，并在错误信息里指出是哪一条事件。"""

    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        _append_gateway_event(state, "gateway-poison")
        connection = state.connection()
        try:
            connection.execute(
                "UPDATE config_events SET changed_paths_json = '[1, 2]' "
                "WHERE event_id = 'gateway-poison'"
            )
            connection.commit()
        finally:
            connection.close()
        with pytest.raises(ValueError, match="event_id=gateway-poison"):
            state.list_config_events(config_domain="gateway")
        # 非法 JSON 时同样指出是哪一条事件
        connection = state.connection()
        try:
            connection.execute(
                "UPDATE config_events SET changed_paths_json = 'not-json' "
                "WHERE event_id = 'gateway-poison'"
            )
            connection.commit()
        finally:
            connection.close()
        with pytest.raises(ValueError, match="event_id=gateway-poison"):
            state.list_config_events(config_domain="gateway")
    finally:
        state.close()


def test_gateway_prune_config_events_rowcount_semantics(tmp_path):
    """prune 返回实际删除行数：0 行是合法结果（本域无事件或都在窗口内）。"""

    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        # 本域完全没有事件时清理 0 行，是合法结果而非「未执行」
        assert state.prune_config_events(config_domain="gateway") == 0
        _append_gateway_event(state, "gateway-fresh")
        # 新事件都在保留窗口内，清理仍为 0 行
        assert state.prune_config_events(config_domain="gateway", retention_days=30) == 0
        # 跨域隔离：其它域事件不受本域清理影响，且不计入返回值
        _append_gateway_event(state, "other-1", config_domain="other")
        connection = state.connection()
        try:
            connection.execute(
                "UPDATE config_events SET occurred_at = '2000-01-01T00:00:00+00:00'"
            )
            connection.commit()
        finally:
            connection.close()
        assert state.prune_config_events(config_domain="gateway", retention_days=30) == 1
        assert state.prune_config_events(config_domain="gateway", retention_days=30) == 0
        # 非法保留天数在入口直接抛错，绝不静默返回 0
        with pytest.raises(ValueError, match="保留天数必须大于 0"):
            state.prune_config_events(config_domain="gateway", retention_days=0)
    finally:
        state.close()


def test_gateway_config_event_cursor_gone_only_inside_pruned_window(tmp_path):
    """游标只在本域仍有进度却已落在被裁剪区间时报 CursorGone。"""

    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        for index in range(1, 5):
            _append_gateway_event(state, f"gateway-{index}")
        connection = state.connection()
        try:
            connection.execute("DELETE FROM config_events WHERE event_seq IN (1, 2)")
            connection.commit()
        finally:
            connection.close()
        assert state.config_event_bounds(config_domain="gateway") == (3, 4)
        # 连续窗口边界：after 恰好等于 first-1 时仍可续读
        state.ensure_config_event_cursor(config_domain="gateway", after=2)
        with pytest.raises(ConfigEventCursorGoneError):
            state.ensure_config_event_cursor(config_domain="gateway", after=1)
    finally:
        state.close()


def test_gateway_config_event_cursor_gone_after_full_prune(tmp_path):
    """本域被完全裁剪且前沿已前进时，落后游标必须报 CursorGone 而不是静默空页。"""

    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        _append_gateway_event(state, "gateway-1")
        state.append_config_event(
            ConfigEventInput(
                event_id="other-1",
                config_domain="other",
                candidate_id=None,
                attempt_id=None,
                apply_id=None,
                idempotency_key=None,
                commit_revision=None,
                active_revision=1,
                pending_revision=None,
                source="watcher",
                result="applied",
            )
        )
        connection = state.connection()
        try:
            connection.execute(
                "DELETE FROM config_events WHERE config_domain = 'gateway'"
            )
            connection.commit()
        finally:
            connection.close()
        # 本域已无保留事件，但全局前沿已推进到 2：落后游标不能再当空页
        assert state.config_event_bounds(config_domain="gateway") == (None, 2)
        state.ensure_config_event_cursor(config_domain="gateway", after=0)
        with pytest.raises(ConfigEventCursorGoneError):
            state.ensure_config_event_cursor(config_domain="gateway", after=1)
        # after 已追平前沿：没有新事件是合法结果
        state.ensure_config_event_cursor(config_domain="gateway", after=2)
    finally:
        state.close()


def test_gateway_relay_claimed_with_null_lease_is_reclaimable(tmp_path):
    """claim 租约列为 NULL 时不能被永丢弃，必须可被恢复者接管。"""

    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        _append_gateway_event(state, "gateway-null-lease")
        connection = state.connection()
        try:
            # 模拟异常中断：状态是 claimed 但没有租约时间（列可空）
            connection.execute(
                "UPDATE config_events SET relay_state = 'claimed', "
                "relay_claimed_until = NULL, relay_claimed_by = 'dead-relay'"
            )
            connection.commit()
        finally:
            connection.close()
        # outbox relay 读取必须把该行当作可投递，不能静默丢弃
        assert [
            event.event_id
            for event in state.list_config_events_for_relay(config_domain="gateway")
        ] == ["gateway-null-lease"]
        # 单事件 claim 也必须能接管
        reclaimed = state.claim_config_event_relay(
            event_id="gateway-null-lease", consumer_id="recovery-relay"
        )
        assert reclaimed is not None
        assert reclaimed.relay_claimed_by == "recovery-relay"
    finally:
        state.close()


def test_gateway_consumer_ledger_claimed_with_null_lease_is_reclaimable(tmp_path):
    """consumer 账本 claim 租约为 NULL 时也必须可被同一 consumer 重新认领。"""

    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        event = state.append_config_event(
            ConfigEventInput(
                event_id="gateway-ledger-null-lease",
                config_domain="gateway",
                candidate_id=None,
                attempt_id=None,
                apply_id=None,
                idempotency_key=None,
                commit_revision=None,
                active_revision=1,
                pending_revision=None,
                source="watcher",
                result="applied",
            )
        )
        state.claim_config_events_for_consumer(
            config_domain="gateway", after=0, consumer_id="consumer-a"
        )
        connection = state.connection()
        try:
            connection.execute(
                "UPDATE config_event_relay_delivery SET state = 'claimed', "
                "claimed_until = NULL WHERE consumer_id = 'consumer-a'"
            )
            connection.commit()
        finally:
            connection.close()
        reclaimed = state.claim_config_events_for_consumer(
            config_domain="gateway", after=0, consumer_id="consumer-a"
        )
        assert [record.event_id for record in reclaimed] == [event.event_id]
    finally:
        state.close()


def test_gateway_relay_next_attempt_at_is_not_null(tmp_path):
    """relay_next_attempt_at 是 NOT NULL 列，写入端不得让 failed 行落入 NULL 静默丢失。"""

    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        _append_gateway_event(state, "gateway-next-attempt")
        assert state.claim_config_event_relay(
            event_id="gateway-next-attempt", consumer_id="relay-a"
        )
        failed = state.fail_config_event_relay(
            event_id="gateway-next-attempt", consumer_id="relay-a", error="boom"
        )
        assert failed.relay_state == "failed"
        assert failed.relay_next_attempt_at is not None
        connection = state.connection()
        try:
            # 模式保证：无法写入 NULL，因此不存在「failed 但重试时间缺失」的静默死行
            with pytest.raises(sqlite3.IntegrityError, match="NOT NULL"):
                connection.execute(
                    "UPDATE config_events SET relay_next_attempt_at = NULL"
                )
        finally:
            connection.close()
    finally:
        state.close()


def test_gateway_expired_consumer_claims_are_swept(tmp_path):
    """新 consumer 认领时回收已过期 claim 行，但保留有效租约与 delivered 终态。"""

    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        event = state.append_config_event(
            ConfigEventInput(
                event_id="gateway-sweep",
                config_domain="gateway",
                candidate_id=None,
                attempt_id=None,
                apply_id=None,
                idempotency_key=None,
                commit_revision=None,
                active_revision=1,
                pending_revision=None,
                source="watcher",
                result="applied",
            )
        )
        # 过期 claim（租约已过）
        state.claim_config_events_for_consumer(
            config_domain="gateway", after=0, consumer_id="dead", lease_seconds=0.01
        )
        time.sleep(0.05)
        # 活跃 claim（长租约）
        state.claim_config_events_for_consumer(
            config_domain="gateway",
            after=0,
            consumer_id="alive",
            lease_seconds=3600,
        )
        # delivered 终态：先 claim 再确认
        state.claim_config_events_for_consumer(
            config_domain="gateway",
            after=0,
            consumer_id="done",
            lease_seconds=3600,
        )
        state.mark_config_event_delivered_for_consumer(
            event_id=event.event_id, consumer_id="done"
        )
        # 新 consumer 认领时触发回收
        state.claim_config_events_for_consumer(
            config_domain="gateway", after=0, consumer_id="fresh"
        )
        ledger = {
            str(row[0]): str(row[1])
            for row in state.connection().execute(
                "SELECT consumer_id, state FROM config_event_relay_delivery"
            )
        }
        assert "dead" not in ledger  # 过期 claim 已回收
        assert ledger["alive"] == "claimed"  # 有效租约保留
        assert ledger["fresh"] == "claimed"
    finally:
        state.close()


def test_gateway_delivered_consumer_ledger_survives_sweep(tmp_path):
    """delivered 是去重终态，不能被过期清理删除。"""

    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        event = state.append_config_event(
            ConfigEventInput(
                event_id="gateway-delivered-sweep",
                config_domain="gateway",
                candidate_id=None,
                attempt_id=None,
                apply_id=None,
                idempotency_key=None,
                commit_revision=None,
                active_revision=1,
                pending_revision=None,
                source="watcher",
                result="applied",
            )
        )
        state.claim_config_events_for_consumer(
            config_domain="gateway", after=0, consumer_id="done"
        )
        state.mark_config_event_delivered_for_consumer(
            event_id=event.event_id, consumer_id="done"
        )
        state.claim_config_events_for_consumer(
            config_domain="gateway", after=0, consumer_id="other"
        )
        assert (
            state.connection()
            .execute(
                "SELECT state FROM config_event_relay_delivery "
                "WHERE consumer_id = 'done'"
            )
            .fetchone()[0]
            == "delivered"
        )
        # delivered 仍然抑制同一 consumer 的重复投递
        assert (
            state.claim_config_events_for_consumer(
                config_domain="gateway", after=0, consumer_id="done"
            )
            == ()
        )
    finally:
        state.close()


def test_gateway_config_event_outbox_claim_retry_and_dedup(tmp_path):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        created = state.append_config_event(
            ConfigEventInput(
                event_id="gateway-outbox-1",
                config_domain="gateway",
                candidate_id="candidate-1",
                attempt_id="attempt-1",
                apply_id="apply-1",
                idempotency_key="reload-outbox-1",
                commit_revision=None,
                active_revision=1,
                pending_revision=2,
                source="watcher",
                result="restart_required",
                activation_scope="restart_gateway",
            )
        )
        assert created.relay_state == "pending"
        claimed = state.claim_config_event_relay(
            event_id=created.event_id,
            consumer_id="sse-relay",
        )
        assert claimed is not None
        assert state.fail_config_event_relay(
            event_id=created.event_id,
            consumer_id="sse-relay",
            error="client disconnected",
        ).relay_state == "failed"
        retried = state.claim_config_event_relay(
            event_id=created.event_id,
            consumer_id="sse-relay",
        )
        assert retried is not None
        assert retried.event_seq == created.event_seq
        assert retried.relay_attempts == 2
        assert state.mark_config_event_relay_delivered(
            event_id=created.event_id,
            consumer_id="sse-relay",
        ).relay_state == "delivered"
        assert state.list_config_events_for_relay(config_domain="gateway") == ()
    finally:
        state.close()


def test_gateway_outbox_relay_rejects_hijack_and_stale_finalize(tmp_path):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        event = state.append_config_event(
            ConfigEventInput(
                event_id="gateway-outbox-hijack",
                config_domain="gateway",
                candidate_id=None,
                attempt_id=None,
                apply_id=None,
                idempotency_key=None,
                commit_revision=None,
                active_revision=1,
                pending_revision=None,
                source="watcher",
                result="applied",
            )
        )
        claimed = state.claim_config_event_relay(
            event_id=event.event_id,
            consumer_id="relay-a",
        )
        assert claimed is not None
        # 已由 relay-a claim 的事件不能被 relay-b 确认或标记失败
        with pytest.raises(ConfigConflictError, match="不属于当前 consumer"):
            state.mark_config_event_relay_delivered(
                event_id=event.event_id,
                consumer_id="relay-b",
            )
        with pytest.raises(ConfigConflictError, match="不属于当前 consumer"):
            state.fail_config_event_relay(
                event_id=event.event_id,
                consumer_id="relay-b",
                error="hijack",
            )
        # relay-a 的确认是幂等的，重复确认不改变归属
        delivered = state.mark_config_event_relay_delivered(
            event_id=event.event_id,
            consumer_id="relay-a",
        )
        assert delivered.relay_state == "delivered"
        assert state.mark_config_event_relay_delivered(
            event_id=event.event_id,
            consumer_id="relay-a",
        ).relay_state == "delivered"
        # 已 delivered 是全局幂等终态：第三方确认同样返回 delivered 而不报错
        assert state.mark_config_event_relay_delivered(
            event_id=event.event_id,
            consumer_id="relay-b",
        ).relay_state == "delivered"
    finally:
        state.close()


def test_gateway_config_event_relay_is_independent_per_consumer(tmp_path):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        event = state.append_config_event(
            ConfigEventInput(
                event_id="gateway-consumer-independent",
                config_domain="gateway",
                candidate_id=None,
                attempt_id=None,
                apply_id=None,
                idempotency_key=None,
                commit_revision=None,
                active_revision=1,
                pending_revision=None,
                source="watcher",
                result="applied",
            )
        )
        first = state.claim_config_events_for_consumer(
            config_domain="gateway",
            after=0,
            consumer_id="consumer-a",
        )
        second = state.claim_config_events_for_consumer(
            config_domain="gateway",
            after=0,
            consumer_id="consumer-b",
        )
        assert [item.event_id for item in first] == [event.event_id]
        assert [item.event_id for item in second] == [event.event_id]
        state.mark_config_event_delivered_for_consumer(
            event_id=event.event_id,
            consumer_id="consumer-a",
        )
        assert state.claim_config_events_for_consumer(
            config_domain="gateway",
            after=0,
            consumer_id="consumer-a",
        ) == ()
    finally:
        state.close()


def test_gateway_registry_apply_journal_commits_with_registry_revision(tmp_path, registry_owner):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        revision = state.replace_workspace_registry(
            {
                "schema_version": 14,
                "gateway_id": registry_owner["gateway_id"],
                "active_workspace": registry_owner,
                "targets": [
                    {
                        **registry_owner,
                        "owner": "manual",
                        "target_namespace": "gateway",
                    }
                ],
                "remote_gateway_connections": [],
            },
            expected_revision=0,
            owner="manual_crud",
        )
        assert revision == 1
        journal = state.list_registry_apply_journal()
        assert len(journal) == 1
        assert journal[0]["owner"] == "manual_crud"
        assert journal[0]["state"] == "committed"
        assert journal[0]["target_revision"] == 1
    finally:
        state.close()


def test_gateway_pending_registry_baseline_rebases_only_startup_owned_changes(tmp_path, registry_owner):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        state.ensure_active_config_snapshot(
            config_domain="gateway",
            payload={"config_version": 1},
            source_baseline={},
            source_generation=0,
            layer_revisions={},
            layer_digests={},
            effective_digest="active-digest",
            schema_version=2,
        )
        pending = state.create_pending_config_candidate(
            config_domain="gateway",
            candidate_id="candidate-startup-registry-rebase",
            idempotency_key="reload:startup-registry-rebase",
            payload={"config_version": 2},
            source_baseline={},
            candidate_digest="candidate-digest",
            effective_digest="candidate-digest",
            target_generation="gateway-runtime",
            fencing_token=None,
            state="candidate_validated",
            base_active_revision=1,
        )
        claim = state.begin_config_apply(
            config_domain="gateway",
            candidate_id=pending.candidate_id,
            attempt_id="attempt-startup-registry-rebase",
            apply_id="apply-startup-registry-rebase",
            owner="gateway-restart-supervisor",
            base_active_revision=1,
            target_generation="gateway-runtime",
            pending_revision=pending.pending_revision,
            source_baseline={},
            active_baseline={},
            registry_revision=0,
        )
        state.replace_workspace_registry(
            {
                "schema_version": 14,
                "gateway_id": registry_owner["gateway_id"],
                "active_workspace": registry_owner,
                "targets": [
                    {
                        **registry_owner,
                        "owner": "system",
                        "target_namespace": "gateway",
                    }
                ],
                "remote_gateway_connections": [],
            },
            expected_revision=0,
            owner="system",
        )

        assert state.rebase_config_apply_registry_revision(
            apply_id=claim.apply_id,
            expected_registry_revision=0,
        ) == 1
        journal = state.get_config_apply_journal(apply_id=claim.apply_id)
        assert journal is not None
        assert journal.registry_revision == 1

        state.replace_workspace_registry(
            {
                "schema_version": 14,
                "gateway_id": registry_owner["gateway_id"],
                "active_workspace": registry_owner,
                "targets": [
                    {
                        **registry_owner,
                        "owner": "system",
                        "target_namespace": "gateway",
                    },
                    {
                        "gateway_id": registry_owner["gateway_id"],
                        "workspace_id": "22222222-2222-4222-8222-222222222222",
                        "owner": "manual",
                        "target_namespace": "gateway-manual",
                    },
                ],
                "remote_gateway_connections": [],
            },
            expected_revision=1,
            owner="manual_crud",
        )
        with pytest.raises(ConfigConflictError, match="非启动 registry 修改"):
            state.rebase_config_apply_registry_revision(
                apply_id=claim.apply_id,
                expected_registry_revision=1,
            )
    finally:
        state.close()


def test_gateway_system_registry_update_preserves_manual_target_owner(tmp_path, registry_owner):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        initial_payload = {
            "schema_version": 14,
            "gateway_id": registry_owner["gateway_id"],
            "active_workspace": registry_owner,
            "targets": [
                {
                    **registry_owner,
                    "owner": "manual",
                    "target_namespace": "gateway-manual",
                    "backend_url": "http://127.0.0.1:18010",
                    "connection_error": None,
                }
            ],
            "remote_gateway_connections": [],
        }
        state.replace_workspace_registry(
            initial_payload,
            expected_revision=0,
            owner="manual_crud",
        )

        updated_payload = {
            **initial_payload,
            "targets": [
                {
                    **initial_payload["targets"][0],
                    "backend_url": "http://127.0.0.1:18011",
                    "connection_error": "Gateway 正在恢复工作区运行时",
                }
            ],
        }
        assert state.replace_workspace_registry(
            updated_payload,
            expected_revision=1,
            owner="system",
        ) == 2

        restored = state.load_workspace_registry()
        assert restored is not None
        assert restored["targets"] == updated_payload["targets"]

        changed_identity_payload = {
            **updated_payload,
            "targets": [
                {
                    **updated_payload["targets"][0],
                    "target_namespace": "gateway-other",
                }
            ],
        }
        with pytest.raises(PermissionError, match="其他 target owner"):
            state.replace_workspace_registry(
                changed_identity_payload,
                expected_revision=2,
                owner="system",
            )
    finally:
        state.close()


def test_gateway_registry_normalizes_legacy_null_owner(tmp_path, registry_owner):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        connection = state.connection()
        try:
            connection.execute(
                """
                INSERT INTO gateway_workspace_registry(
                    gateway_id, workspace_id, position, active, payload_json, updated_at
                ) VALUES (?, ?, 0, 1, ?, ?)
                """,
                (
                    registry_owner["gateway_id"],
                    registry_owner["workspace_id"],
                    json.dumps(
                        {
                            **registry_owner,
                            "owner": None,
                            "target_namespace": "gateway",
                        },
                        ensure_ascii=False,
                    ),
                    "2026-01-01T00:00:00+00:00",
                ),
            )
            connection.commit()
        finally:
            connection.close()

        revision = state.replace_workspace_registry(
            {
                "schema_version": 14,
                "gateway_id": registry_owner["gateway_id"],
                "active_workspace": registry_owner,
                "targets": [
                    {
                        **registry_owner,
                        "owner": "system",
                        "target_namespace": "gateway",
                    }
                ],
                "remote_gateway_connections": [],
            },
            expected_revision=0,
            owner="system",
        )

        assert revision == 1
        restored = state.load_workspace_registry()
        assert restored is not None
        assert restored["targets"] == [
            {
                **registry_owner,
                "owner": "system",
                "target_namespace": "gateway",
            }
        ]
    finally:
        state.close()


def test_gateway_registry_apply_journal_recovery_is_explicit(tmp_path):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        connection = state.connection()
        try:
            connection.execute(
                """
                INSERT INTO registry_apply_journal(
                    apply_id, owner, base_revision, state, payload_digest,
                    created_at, updated_at
                ) VALUES ('apply-orphan', 'config_batch', 3, 'applying', 'digest',
                          '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')
                """
            )
        finally:
            connection.close()

        recovered = state.recover_registry_apply_journal()
        assert recovered[0]["apply_id"] == "apply-orphan"
        assert recovered[0]["state"] == "recovery_required"
        assert "提交前退出" in str(recovered[0]["last_error"])
    finally:
        state.close()


def test_gateway_registry_rejects_non_list_targets_and_connections(tmp_path, registry_owner):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        with pytest.raises(ValueError, match="payload 结构无效"):
            state.replace_workspace_registry(
                {
                    "schema_version": 14,
                    "gateway_id": registry_owner["gateway_id"],
                    "targets": "not-a-list",
                    "remote_gateway_connections": [],
                },
                expected_revision=0,
                owner="manual_crud",
            )
        with pytest.raises(ValueError, match="payload 结构无效"):
            state.replace_workspace_registry(
                {
                    "schema_version": 14,
                    "gateway_id": registry_owner["gateway_id"],
                    "targets": [],
                    "remote_gateway_connections": "not-a-list",
                },
                expected_revision=0,
                owner="manual_crud",
            )
    finally:
        state.close()


def test_gateway_registry_allows_multiple_remote_workspaces_per_connection(tmp_path):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        state.replace_workspace_registry(
            {
                "schema_version": 14,
                "gateway_id": "gateway_11111111111111111111111111111111",
                "active_workspace": {
                    "gateway_id": "gateway_22222222222222222222222222222222",
                    "workspace_id": "11111111-1111-4111-8111-111111111111",
                },
                "targets": [
                    {
                        "gateway_id": "gateway_22222222222222222222222222222222",
                        "workspace_id": "11111111-1111-4111-8111-111111111111",
                        "owner": "remote_projection",
                        "target_namespace": "remote:connection-1",
                        "connection_kind": "remote_gateway",
                        "remote_gateway_connection_ids": ["connection-1"],
                    },
                    {
                        "gateway_id": "gateway_22222222222222222222222222222222",
                        "workspace_id": "22222222-2222-4222-8222-222222222222",
                        "owner": "remote_projection",
                        "target_namespace": "remote:connection-1",
                        "connection_kind": "remote_gateway",
                        "remote_gateway_connection_ids": ["connection-1"],
                    },
                ],
                "remote_gateway_connections": [{
                    "connection_id": "connection-1",
                    "remote_gateway_id": "gateway_22222222222222222222222222222222",
                    "source_owner": "manual",
                }],
            },
            expected_revision=0,
        )
        restored = state.load_workspace_registry()
        assert restored is not None
        targets = restored["targets"]
        assert isinstance(targets, list)
        assert [(target["gateway_id"], target["workspace_id"]) for target in targets] == [
            ("gateway_22222222222222222222222222222222", "11111111-1111-4111-8111-111111111111"),
            ("gateway_22222222222222222222222222222222", "22222222-2222-4222-8222-222222222222"),
        ]
        assert all(target["remote_gateway_connection_ids"] == ["connection-1"] for target in targets)
    finally:
        state.close()


def test_gateway_registry_revision_rejects_out_of_band_meta_clear(tmp_path, registry_owner):
    """registry_meta 被外部清空时必须响亮报错，不能静默退化为 revision 0。"""

    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        assert (
            state.replace_workspace_registry(
                {
                    "schema_version": 14,
                    "gateway_id": registry_owner["gateway_id"],
                    "active_workspace": registry_owner,
                    "targets": [
                        {
                            **registry_owner,
                            "owner": "manual",
                            "target_namespace": "gateway",
                        }
                    ],
                    "remote_gateway_connections": [],
                },
                expected_revision=0,
                owner="manual_crud",
            )
            == 1
        )
        connection = state.connection()
        try:
            connection.execute("DELETE FROM registry_meta")
            connection.commit()
        finally:
            connection.close()
        # 注册表仍有内容却读不到 revision：必须报错而不是返回 0
        with pytest.raises(RuntimeError, match="检测到绕过软件直接修改"):
            state.get_registry_revision()
    finally:
        state.close()


def test_gateway_registry_revision_is_zero_for_untouched_registry(tmp_path):
    """完全未初始化的注册表仍视为合法 revision 0，不误触发响亮失败。"""

    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        assert state.get_registry_revision() == 0
        assert state.load_workspace_registry() is None
    finally:
        state.close()


def test_gateway_registry_start_journal_rejects_stale_expected_revision(tmp_path, registry_owner):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        assert (
            state.replace_workspace_registry(
                {
                    "schema_version": 14,
                    "gateway_id": registry_owner["gateway_id"],
                    "targets": [],
                    "remote_gateway_connections": [],
                },
                expected_revision=0,
                owner="manual_crud",
            )
            == 1
        )
        with pytest.raises(ConfigConflictError, match="revision CAS 冲突"):
            state.replace_workspace_registry(
                {
                    "schema_version": 14,
                    "gateway_id": registry_owner["gateway_id"],
                    "targets": [],
                    "remote_gateway_connections": [],
                },
                expected_revision=0,
                owner="manual_crud",
            )
        assert state.get_registry_revision() == 1
        journals = state.list_registry_apply_journal()
        assert [journal["state"] for journal in journals] == ["committed"]
    finally:
        state.close()


def test_gateway_registry_rejects_duplicate_workspace_owner(tmp_path, registry_owner):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        with pytest.raises(ValueError, match="工作区注册记录 workspace_id 重复"):
            state.replace_workspace_registry(
                {
                    "schema_version": 14,
                    "gateway_id": registry_owner["gateway_id"],
                    "active_workspace": registry_owner,
                    "targets": [
                        {
                            **registry_owner,
                            "owner": "config",
                            "target_namespace": "gateway-config",
                            "connection_id": "same-connection",
                        },
                        {
                            **registry_owner,
                            "owner": "config",
                            "target_namespace": "gateway-config",
                            "connection_id": "same-connection",
                        },
                    ],
                    "remote_gateway_connections": [],
                },
                expected_revision=0,
            )
        assert state.get_registry_revision() == 0
        journals = state.list_registry_apply_journal()
        assert len(journals) == 1
        assert journals[0]["state"] == "failed"
    finally:
        state.close()


def test_gateway_registry_scoped_batch_preserves_other_owners(tmp_path, registry_owner):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        state.replace_workspace_registry(
            {
                "schema_version": 14,
                "gateway_id": registry_owner["gateway_id"],
                "active_workspace": registry_owner,
                "targets": [
                    {
                        **registry_owner,
                        "owner": "config",
                        "target_namespace": "gateway-config",
                        "connection_id": "connection-old",
                    },
                    {
                        "gateway_id": registry_owner["gateway_id"],
                        "workspace_id": "22222222-2222-4222-8222-222222222222",
                        "owner": "manual",
                        "target_namespace": "gateway-manual",
                    },
                ],
                "remote_gateway_connections": [],
            },
            expected_revision=0,
            owner="registry",
        )

        revision = state.replace_workspace_registry(
            {
                "schema_version": 14,
                "gateway_id": registry_owner["gateway_id"],
                "active_workspace": {
                    "gateway_id": registry_owner["gateway_id"],
                    "workspace_id": "33333333-3333-4333-8333-333333333333",
                },
                "targets": [
                    {
                        "gateway_id": registry_owner["gateway_id"],
                        "workspace_id": "33333333-3333-4333-8333-333333333333",
                        "owner": "config",
                        "target_namespace": "gateway-config",
                        "connection_id": "connection-new",
                    }
                ],
                "remote_gateway_connections": [],
            },
            expected_revision=1,
            owner="config_batch",
        )

        assert revision == 2
        restored = state.load_workspace_registry()
        assert restored is not None
        assert [(target["gateway_id"], target["workspace_id"]) for target in restored["targets"]] == [
            (registry_owner["gateway_id"], "33333333-3333-4333-8333-333333333333"),
            (registry_owner["gateway_id"], "22222222-2222-4222-8222-222222222222"),
        ]
        assert restored["targets"][1]["owner"] == "manual"

        with pytest.raises(PermissionError, match="改变 target owner"):
            state.replace_workspace_registry(
                {
                    "schema_version": 14,
                    "gateway_id": registry_owner["gateway_id"],
                    "active_workspace": {
                        "gateway_id": registry_owner["gateway_id"],
                        "workspace_id": "22222222-2222-4222-8222-222222222222",
                    },
                    "targets": [
                        {
                            "gateway_id": registry_owner["gateway_id"],
                            "workspace_id": "22222222-2222-4222-8222-222222222222",
                            "owner": "config",
                            "target_namespace": "gateway-config",
                            "connection_id": "connection-manual",
                        }
                    ],
                    "remote_gateway_connections": [],
                },
                expected_revision=2,
                owner="config_batch",
            )
    finally:
        state.close()


def test_gateway_registry_manual_mutation_preserves_config_targets(tmp_path, registry_owner):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        registry = GatewayWorkspaceRegistry(
            storage_path=tmp_path / "workspaces.json",
            state_store=state,
            gateway_id=registry_owner["gateway_id"],
        )
        registry.upsert(
            WorkspaceTarget(
                gateway_id=registry_owner["gateway_id"],
                workspace_id=registry_owner["workspace_id"],
                name="配置目标",
                root_path=str(tmp_path / "config-target"),
                backend_url="http://127.0.0.1:18010",
                connection_kind="local",
                owner="config",
            )
        )
        registry.upsert(
            WorkspaceTarget(
                gateway_id=registry_owner["gateway_id"],
                workspace_id="22222222-2222-4222-8222-222222222222",
                name="手动目标",
                root_path=str(tmp_path / "manual-target"),
                backend_url="http://127.0.0.1:18011",
                connection_kind="local",
                owner="manual",
            )
        )

        config_key = (registry_owner["gateway_id"], registry_owner["workspace_id"])
        manual_key = (registry_owner["gateway_id"], "22222222-2222-4222-8222-222222222222")
        registry.rename(manual_key, "手动目标（已改名）")
        registry.activate(config_key)
        registry.reorder([manual_key, config_key])

        assert registry.resolve(config_key).owner == "config"
        assert registry.resolve(manual_key).name == "手动目标（已改名）"
        with pytest.raises(PermissionError, match="不能越过 target owner"):
            registry.remove(config_key, owner="manual_crud")
        assert registry.has_target(config_key)
    finally:
        state.close()


def test_gateway_config_promotion_rejects_registry_revision_race(tmp_path, registry_owner):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        state.ensure_active_config_snapshot(
            config_domain="gateway",
            payload={"config_version": 1, "workspaces": []},
            source_baseline={},
            source_generation=0,
            layer_revisions={},
            layer_digests={},
            effective_digest="active-digest",
            schema_version=2,
        )
        pending = state.create_pending_config_candidate(
            config_domain="gateway",
            candidate_id="candidate-registry-race",
            idempotency_key="reload:registry-race",
            payload={"config_version": 1, "workspaces": []},
            source_baseline={},
            candidate_digest="candidate-digest",
            effective_digest="candidate-digest",
            target_generation="gateway-runtime",
            fencing_token=None,
            state="candidate_validated",
            base_active_revision=1,
        )
        claim = state.begin_config_apply(
            config_domain="gateway",
            candidate_id=pending.candidate_id,
            attempt_id="attempt-registry-race",
            apply_id="apply-registry-race",
            owner="gateway-config-service",
            base_active_revision=1,
            target_generation="gateway-runtime",
            pending_revision=pending.pending_revision,
            source_baseline={},
            active_baseline={},
            registry_revision=0,
        )

        state.replace_workspace_registry(
            {
                "schema_version": 14,
                "gateway_id": registry_owner["gateway_id"],
                "active_workspace": registry_owner,
                "targets": [
                    {
                        **registry_owner,
                        "owner": "manual",
                        "target_namespace": "gateway-manual",
                    }
                ],
                "remote_gateway_connections": [],
            },
            expected_revision=0,
            owner="manual_crud",
        )

        with pytest.raises(ConfigConflictError, match="registry revision CAS"):
            state.promote_active_config_snapshot(
                config_domain="gateway",
                candidate_id=pending.candidate_id,
                payload={"config_version": 1, "workspaces": []},
                source_baseline={},
                source_generation=0,
                layer_revisions={},
                layer_digests={},
                effective_digest="candidate-digest",
                schema_version=2,
                expected_active_revision=1,
                expected_pending_revision=pending.pending_revision,
                expected_fencing_token=claim.fencing_token,
                expected_registry_revision=0,
            )
        assert state.get_active_config_snapshot("gateway").effective_digest == (
            "active-digest"
        )
    finally:
        state.close()


def test_gateway_runtime_handoff_requires_healthy_reserved_target(tmp_path):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        state.record_gateway_runtime_generation(
            generation_id="gateway-old",
            process_id=100,
            loaded_source="active",
            candidate_id=None,
            active_revision=1,
            pending_revision=None,
            candidate_digest=None,
            effective_digest="active-digest",
            secret_binding_digest=None,
            fencing_token=None,
            listener_state="serving",
            state="active",
        )
        # fencing token 正确，但目标 generation 不是 healthy/reserved：
        # 必须命中专门的 healthy/reserved 预检错误，而不是落到最终 CAS 失败。
        for listener_state, target_state in (
            ("reserved", "starting"),
            ("serving", "active"),
            ("closed", "failed"),
        ):
            generation_id = f"gateway-{target_state}"
            state.record_gateway_runtime_generation(
                generation_id=generation_id,
                process_id=101,
                loaded_source="pending",
                candidate_id=None,
                active_revision=1,
                pending_revision=None,
                candidate_digest=None,
                effective_digest="pending-digest",
                secret_binding_digest=None,
                fencing_token="fence-ok",
                listener_state=listener_state,
                state=target_state,
            )
            with pytest.raises(ConfigConflictError, match="healthy/reserved"):
                state.handoff_gateway_runtime_generation(
                    generation_id=generation_id,
                    expected_old_generation="gateway-old",
                    fencing_token="fence-ok",
                )
    finally:
        state.close()


def test_gateway_runtime_generation_handoff_and_rollback_are_fenced(tmp_path):
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        old = state.record_gateway_runtime_generation(
            generation_id="gateway-old",
            process_id=100,
            loaded_source="active",
            candidate_id=None,
            active_revision=1,
            pending_revision=None,
            candidate_digest=None,
            effective_digest="active-digest",
            secret_binding_digest="secret-digest",
            fencing_token=None,
            listener_state="serving",
            state="active",
        )
        new = state.record_gateway_runtime_generation(
            generation_id="gateway-new",
            process_id=101,
            loaded_source="pending",
            candidate_id="candidate-new",
            active_revision=1,
            pending_revision=2,
            candidate_digest="candidate-digest",
            effective_digest="candidate-digest",
            secret_binding_digest="secret-digest-2",
            fencing_token="fence-new",
            listener_state="reserved",
            state="healthy",
            health_proof={"protocol_version": FEDERATION_PROTOCOL_VERSION},
        )

        handed_off = state.handoff_gateway_runtime_generation(
            generation_id=new.generation_id,
            expected_old_generation=old.generation_id,
            fencing_token="fence-new",
        )
        assert handed_off.state == "active"
        assert handed_off.listener_state == "serving"
        draining = state.get_gateway_runtime_generation(
            generation_id=old.generation_id
        )
        assert draining is not None
        assert draining.state == "active"
        assert draining.listener_state == "draining"
        assert state.active_gateway_runtime_generation().generation_id == new.generation_id

        with pytest.raises(ConfigConflictError, match="fencing"):
            state.handoff_gateway_runtime_generation(
                generation_id=new.generation_id,
                expected_old_generation=old.generation_id,
                fencing_token="stale-fence",
            )

        failed, restored = state.rollback_gateway_runtime_handoff(
            generation_id=new.generation_id,
            old_generation_id=old.generation_id,
            fencing_token="fence-new",
        )
        assert failed.state == "failed"
        assert failed.listener_state == "closed"
        assert restored.state == "active"
        assert restored.listener_state == "serving"
        closed = state.close_gateway_runtime_generation(
            generation_id=old.generation_id,
            expected_states=("active",),
        )
        assert closed.state == "closed"
        assert closed.listener_state == "closed"
    finally:
        state.close()
