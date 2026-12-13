from __future__ import annotations

import json
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from jsonschema import ValidationError

from app.gateway.auth import GatewayAuthContext
from app.gateway.config import (
    REQUIRED_GATEWAY_CONSUMER_HEALTH_IDS,
    GatewayConfig,
    GatewayConfigReloadService,
    load_gateway_config,
    resolve_gateway_path,
)
from app.gateway.config.sources import _gateway_persisted_source_details
from app.gateway.control.catalog_search import GatewaySessionCatalogSearchService
from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.routes.health_config import gateway_config_sources
from app.gateway.runtime.controller import GatewayWorkspaceRuntimeController
from app.gateway.runtime.port_forwarding import PortForwardManager
from app.gateway.runtime_proof import (
    _apply_gateway_runtime_config,
    _gateway_pending_consumer_health_digests,
    _gateway_runtime_consumer_stages,
    _should_preserve_gateway_generation_for_handoff,
)
from app.schemas.internal_v2.common import APIResponse
from app.services.infrastructure.config.policy import gateway_config_policy
from app.services.infrastructure.config.state import ConfigConflictError
from configs.inheritance.resolver import ConfigNodeValidationError


def _write_gateway_config(
    config_root: Path,
    workspaces: list[dict[str, object]],
) -> tuple[Path, Path]:
    config_root.mkdir(parents=True, exist_ok=True)
    config_path = config_root / "gateway.jsonc"
    schema_path = config_root / "gateway_schema.jsonc"
    config_path.write_text(
        json.dumps(
            {
                "$schema": "./gateway_schema.jsonc",
                "config_version": 6,
                "extends": "builtin:gateway",
                "settings": {"gateway": {"workspaces": workspaces}},
            }
        ),
        encoding="utf-8",
    )
    schema_path.write_bytes(Path("configs/gateway_schema.jsonc").read_bytes())
    return config_path, schema_path


def _replace_gateway_settings(config_path: Path, settings: dict[str, object]) -> None:
    config_path.write_text(json.dumps({
        "config_version": 6,
        "extends": "builtin:gateway",
        "settings": {"gateway": settings},
    }), encoding="utf-8")


def _gateway_consumer_health_digests(value: str = "a") -> dict[str, str]:
    return {
        consumer_id: value * 64
        for consumer_id in sorted(REQUIRED_GATEWAY_CONSUMER_HEALTH_IDS)
    }


@pytest.mark.parametrize("mode,interval,seconds", [("event", None, None), ("manual", None, None), ("poll", "2m", 120), ("event_poll", "1h", 3600)])
def test_gateway_local_skill_update_policy_uses_final_config_and_schema(
    tmp_path: Path, mode: str, interval: str | None, seconds: int | None,
) -> None:
    path, schema = _write_gateway_config(tmp_path, [])
    payload = json.loads(path.read_text())
    payload["settings"]["gateway"]["resources"] = {"skill_sources": {"local_updates": {"mode": mode, "poll_interval": interval}}}
    path.write_text(json.dumps(payload))
    config = load_gateway_config(config_path=path, schema_path=schema)
    assert config.local_skill_updates.mode == mode
    assert config.local_skill_updates.poll_seconds == seconds
    assert config.payload["config_version"] == 6


@pytest.mark.parametrize("policy", [
    {"mode": "event", "poll_interval": "1h"}, {"mode": "manual", "poll_interval": "1m"},
    {"mode": "poll", "poll_interval": None}, {"mode": "poll", "poll_interval": "30s"},
    {"mode": "event_poll", "poll_interval": "0m"}, {"mode": "fallback", "poll_interval": None},
    {"mode": "event", "poll_interval": None, "unknown": True},
])
def test_gateway_local_skill_update_policy_rejects_invalid_combinations(tmp_path: Path, policy: dict[str, object]) -> None:
    path, schema = _write_gateway_config(tmp_path, [])
    payload = json.loads(path.read_text())
    payload["settings"]["gateway"]["resources"] = {"skill_sources": {"local_updates": policy}}
    path.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="配置节点校验失败") as failure:
        load_gateway_config(config_path=path, schema_path=schema)
    assert isinstance(failure.value.__cause__, ValidationError)


def test_additive_local_skill_namespace_does_not_require_gateway_restart() -> None:
    registry = gateway_config_policy()
    paths = ("/resources", "/resources/skill_sources", "/resources/skill_sources/local_updates", "/resources/skill_sources/local_updates/mode")
    assert registry.restart_paths(paths) == ()
    assert registry.activation_scope_for(paths) == "current"
    assert all(not decision.policy_missing for decision in registry.classify(paths))


@pytest.mark.asyncio
async def test_gateway_runtime_apply_rolls_back_consumers_on_partial_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "workspaces.json")
    catalog = GatewaySessionCatalogSearchService(
        registry=registry,
        http_client=SimpleNamespace(),  # 仅测试配置提交，不启动目录请求
        cache_dir=tmp_path / "indexes",
        gateway_id="gateway_catalog_test",
    )
    initial = GatewayConfig(
        payload={"logging": {"runtime": {"level": "info", "pretty": True}}},
        session_catalog_refresh_interval_seconds=30,
        session_catalog_max_concurrency=8,
        session_catalog_request_timeout_seconds=30,
    )
    candidate = GatewayConfig(
        payload=initial.payload,
        session_catalog_refresh_interval_seconds=5,
        session_catalog_max_concurrency=2,
        session_catalog_request_timeout_seconds=6,
    )
    app = SimpleNamespace(
        state=SimpleNamespace(
            gateway_config=initial,
            session_catalog_search_service=catalog,
        )
    )

    def fail_catalog_health(self, **kwargs):
        raise RuntimeError("模拟 catalog health 失败")

    monkeypatch.setattr(GatewaySessionCatalogSearchService, "runtime_health_proof", fail_catalog_health)
    with pytest.raises(RuntimeError, match="模拟 catalog health 失败"):
        await _apply_gateway_runtime_config(app, candidate, initial)

    assert app.state.gateway_config is initial
    assert catalog._refresh_interval_seconds == 30
    assert catalog._max_concurrency == 8
    assert catalog._request_timeout_seconds == 30


def test_gateway_runtime_consumer_generation_is_unique_for_same_config(
    tmp_path: Path,
) -> None:
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "workspaces.json")
    catalog = GatewaySessionCatalogSearchService(
        registry=registry,
        http_client=SimpleNamespace(),
        cache_dir=tmp_path / "indexes",
        gateway_id="gateway_catalog_test",
    )
    app = SimpleNamespace(
        state=SimpleNamespace(
            session_catalog_search_service=catalog,
            workspace_runtime_controller=None,
        )
    )
    config = GatewayConfig(revision="same-digest", payload={"logging": {"runtime": {"level": "info", "pretty": True}}})

    first = _gateway_runtime_consumer_stages(app, config, config)
    second = _gateway_runtime_consumer_stages(app, config, config)

    assert len(first) == 2
    assert len(second) == 2
    assert {stage.consumer_id for stage in first} == {"session-catalog", "gateway-config-snapshot"}
    assert first[0].generation != second[0].generation
    assert registry.registry_revision == 0
    registry.close()


def test_gateway_runtime_consumer_health_proof_carries_fencing_digest(
    tmp_path: Path,
) -> None:
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "workspaces.json")
    catalog = GatewaySessionCatalogSearchService(
        registry=registry,
        http_client=SimpleNamespace(),
        cache_dir=tmp_path / "indexes",
        gateway_id="gateway_catalog_test",
    )
    catalog._task = SimpleNamespace(done=lambda: False)  # type: ignore[assignment]
    app = SimpleNamespace(
        state=SimpleNamespace(
            session_catalog_search_service=catalog,
            workspace_runtime_controller=None,
        )
    )

    stages = _gateway_runtime_consumer_stages(
        app,
        GatewayConfig(revision="fenced-digest", payload={"logging": {"runtime": {"level": "info", "pretty": True}}}),
        GatewayConfig(revision="previous", payload={"logging": {"runtime": {"level": "info", "pretty": True}}}),
        fencing_token="fence-token",
    )

    assert len(stages) == 2
    proof = stages[0].health()
    assert proof.fencing_token_digest is not None
    assert proof.fencing_token_digest == stages[0].fencing_token_digest
    registry.close()


def test_gateway_pending_proof_collects_all_runtime_consumer_digests(
    tmp_path: Path,
) -> None:
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "workspaces.json")
    catalog = GatewaySessionCatalogSearchService(
        registry=registry,
        http_client=SimpleNamespace(),
        cache_dir=tmp_path / "indexes",
        gateway_id="gateway_catalog_test",
    )
    catalog._task = SimpleNamespace(done=lambda: False)  # type: ignore[assignment]
    controller = GatewayWorkspaceRuntimeController(
        registry=registry,
        project_root=tmp_path,
        log_dir=tmp_path / "logs",
    )
    port_forward_manager = PortForwardManager(
        registry=registry,
        storage_path=tmp_path / "port-forwards.json",
        log_dir=tmp_path / "logs",
    )
    app = SimpleNamespace(
        state=SimpleNamespace(
            registry=registry,
            session_catalog_search_service=catalog,
            workspace_runtime_controller=controller,
            port_forward_manager=port_forward_manager,
        )
    )

    digests = _gateway_pending_consumer_health_digests(
        app,
        generation="gateway-generation",
        fencing_token_digest="f" * 64,
    )

    assert set(digests) == {
        "session-catalog",
        "health-controller",
        "registry-batch",
        "ssh-tunnel-proxy",
        "workspace-process",
        "remote-projection",
    }
    assert all(len(digest) == 64 for digest in digests.values())
    registry.close()


def test_load_gateway_config_accepts_remote_gateway(tmp_path: Path) -> None:
    config_path, schema_path = _write_gateway_config(
        tmp_path,
        [
            {
                "kind": "remote_gateway",
                "host": "remote.example.com",
                "username": "developer",
                "private_key_path": "keys/id_ed25519",
                "ssh_config_host": "developer-server",
                "remote_pair_command": "boxteam gateway issue-federation-token",
                "remote_gateway_port": 9014,
            }
        ],
    )
    result = load_gateway_config(config_path=config_path, schema_path=schema_path)

    assert len(result.workspaces) == 1
    workspace = result.workspaces[0]
    assert workspace.port == 22
    assert workspace.ssh_config_host == "developer-server"
    assert workspace.remote_pair_command == "boxteam gateway issue-federation-token"
    assert workspace.remote_gateway_port == 9014
    assert workspace.activate is False
    assert result.default_workspace_skill_groups == (
        "gateway-context",
        "web-search-fetch",
        "skill-creator",
    )


def test_load_gateway_config_accepts_ssh_config_host_without_private_key_path(tmp_path: Path) -> None:
    config_path, schema_path = _write_gateway_config(
        tmp_path,
        [{
            "kind": "remote_gateway",
            "host": "remote.example.com",
            "username": "developer",
            "ssh_config_host": "developer-server",
        }],
    )

    result = load_gateway_config(config_path=config_path, schema_path=schema_path)

    assert len(result.workspaces) == 1
    workspace = result.workspaces[0]
    assert workspace.private_key_path is None
    assert workspace.ssh_config_host == "developer-server"


def test_gateway_shutdown_preserves_old_generation_for_pending_handoff(
    tmp_path: Path,
) -> None:
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        state.create_pending_config_candidate(
            config_domain="gateway",
            candidate_id="candidate-handoff",
            idempotency_key="reload:handoff",
            payload={"config_version": 2, "workspaces": []},
            source_baseline={},
            candidate_digest="candidate-handoff-digest",
            effective_digest="candidate-handoff-digest",
            target_generation="gateway-new",
            fencing_token=None,
            state="candidate_validated",
        )
        state.update_pending_config_candidate_state(
            config_domain="gateway",
            candidate_id="candidate-handoff",
            expected_state="candidate_validated",
            state="pending_restart",
        )
        state.request_gateway_restart(
            candidate_ref="candidate-ref-handoff",
            candidate_id="candidate-handoff",
            base_active_revision=None,
            old_generation="gateway-old",
            target_generation="gateway-new",
            requested_by="test",
        )
        state.record_gateway_runtime_generation(
            generation_id="gateway-old", process_id=123, loaded_source="active", candidate_id=None,
            active_revision=1, pending_revision=None, candidate_digest=None, effective_digest="old",
            secret_binding_digest=None, fencing_token=None, listener_state="serving", state="active",
        )
        reload_service = SimpleNamespace(
            status=lambda: SimpleNamespace(
                candidate_ref="candidate-ref-handoff",
                state="pending_restart",
            )
        )

        assert _should_preserve_gateway_generation_for_handoff(
            gateway_state=state,
            gateway_config_reload=reload_service,
            startup_candidate_ref=None,
            generation_id="gateway-old",
        )
        # 候选 Gateway 在生成行落盘前失败；旧 Gateway 仍服务时需保留其进程给重试候选接管。
        assert _should_preserve_gateway_generation_for_handoff(
            gateway_state=state,
            gateway_config_reload=reload_service,
            startup_candidate_ref="candidate-ref-handoff",
            generation_id="gateway-new",
        )
        assert not _should_preserve_gateway_generation_for_handoff(
            gateway_state=state, gateway_config_reload=reload_service,
            startup_candidate_ref="candidate-ref-handoff", generation_id="gateway-old",
        )
        assert not _should_preserve_gateway_generation_for_handoff(
            gateway_state=state,
            gateway_config_reload=reload_service,
            startup_candidate_ref=None,
            generation_id="another-generation",
        )
    finally:
        state.close()


@pytest.mark.parametrize("startup_candidate_ref", [None, "previous-candidate-ref"])
def test_gateway_shutdown_preserves_runtime_after_promoted_generation_handoff(
    tmp_path: Path, startup_candidate_ref: str | None,
) -> None:
    # 已晋升的候选在下一次切换时也是旧 active；启动来源不改变进程归属。
    config_path, schema_path = _write_gateway_config(tmp_path, [])
    with closing(GatewayStateStore(path=tmp_path / "gateway.sqlite")) as state:
        config = load_gateway_config(config_path=config_path, schema_path=schema_path, state_store=state)
        reload_service = GatewayConfigReloadService(
            state_store=state, config=config, config_path=config_path,
            local_config_path=tmp_path / "gateway_local.jsonc", schema_path=schema_path,
        )
        for generation, listener in (("previous-generation", "draining"), ("current-generation", "serving")):
            state.record_gateway_runtime_generation(
                generation_id=generation, process_id=123,
                loaded_source="pending" if startup_candidate_ref else "active",
                candidate_id=startup_candidate_ref, active_revision=1, pending_revision=None,
                candidate_digest=None, effective_digest="runtime-config", secret_binding_digest=None,
                fencing_token=None, listener_state=listener, state="active",
            )
        assert _should_preserve_gateway_generation_for_handoff(
            gateway_state=state, gateway_config_reload=reload_service,
            startup_candidate_ref=startup_candidate_ref, generation_id="previous-generation",
        )
        assert not _should_preserve_gateway_generation_for_handoff(
            gateway_state=state, gateway_config_reload=reload_service,
            startup_candidate_ref=startup_candidate_ref, generation_id="current-generation",
        )


@pytest.mark.parametrize(
    ("workspace", "rule", "path"),
    [
        ({
            "kind": "remote_gateway",
            "host": "remote.example.com",
            "username": "developer",
            "private_key_path": "keys/id_ed25519",
            "remote_workspace_path": "/workspace/project",
        }, "additionalProperties", ["workspaces", 0]),
        ({
            "kind": "remote_gateway",
            "host": "remote.example.com",
            "username": "developer",
            "private_key_path": "keys/id_ed25519",
            "port": 70000,
        }, "maximum", ["workspaces", 0, "port"]),
    ],
)
def test_load_gateway_config_rejects_schema_violation(
    tmp_path: Path,
    workspace: dict[str, object],
    rule: str,
    path: list[str | int],
) -> None:
    config_path, schema_path = _write_gateway_config(tmp_path, [workspace])

    with pytest.raises(ConfigNodeValidationError, match="配置节点校验失败") as failure:
        load_gateway_config(config_path=config_path, schema_path=schema_path)
    cause = failure.value.__cause__
    assert isinstance(cause, ValidationError)
    assert list(cause.absolute_path) == ["gateway", *path]
    assert cause.validator == rule
    assert failure.value.issues[0]["code"] == rule
    assert failure.value.issues[0]["path"] == ["gateway", *path, *(["<extra>"] if rule == "additionalProperties" else [])]
    assert failure.value.issues[0]["path_exact"] is False
    assert failure.value.source_uri not in str(failure.value)
    assert str(config_path) not in str(failure.value)
    assert str(schema_path) not in str(failure.value)


def test_load_gateway_config_skips_disabled_workspace(tmp_path: Path) -> None:
    config_path, schema_path = _write_gateway_config(
        tmp_path,
        [
            {
                "enabled": False,
                "kind": "remote_gateway",
                "host": "127.0.0.1",
                "username": "boxteam",
                "private_key_path": "~/.ssh/boxteam_gateway_e2e_ed25519",
            }
        ],
    )
    assert (
        load_gateway_config(
            config_path=config_path,
            schema_path=schema_path,
        ).workspaces
        == ()
    )


def test_gateway_history_loading_config_is_nested_and_uses_anchor_window(
    tmp_path: Path,
) -> None:
    config_path, schema_path = _write_gateway_config(tmp_path, [])
    config_path.write_text(
        json.dumps(
            {
                "$schema": "./gateway_schema.jsonc",
                "config_version": 6,
                "extends": "builtin:gateway",
                "settings": {"gateway": {"features": {
                    "session_history": {
                        "loading": {
                            "progressive": {
                                "initial": {
                                    "turns": 1,
                                    "include": [
                                        "user",
                                        "tool_summary",
                                        "final_response",
                                    ],
                                },
                                "anchor": {
                                    "before_turns": 2,
                                    "after_turns": 5,
                                    "include": ["user", "final_response"],
                                },
                            }
                        }
                    }
                }}},
            }
        ),
        encoding="utf-8",
    )

    result = load_gateway_config(config_path=config_path, schema_path=schema_path)

    assert result.history_loading.initial_turns == 1
    assert result.history_loading.anchor_before_turns == 2
    assert result.history_loading.anchor_after_turns == 5
    assert result.history_loading.anchor_limit("before") == 2
    assert result.history_loading.anchor_limit("after") == 5
    assert result.history_loading.initial_include == ("user", "tool_summary", "final_response")
    assert result.history_loading.anchor_include == ("user", "final_response")


def test_gateway_history_loading_defaults_use_five_initial_and_three_sided_turns(
    tmp_path: Path,
) -> None:
    config_path, schema_path = _write_gateway_config(tmp_path, [])

    result = load_gateway_config(config_path=config_path, schema_path=schema_path)

    assert result.history_loading.initial_turns == 5
    assert result.history_loading.anchor_before_turns == 3
    assert result.history_loading.anchor_after_turns == 3
    assert "internal" in result.history_loading.initial_include
    assert "internal" in result.history_loading.anchor_include
    assert "metadata" in result.history_loading.initial_include
    assert "metadata" in result.history_loading.anchor_include


def test_load_gateway_config_follows_explicit_local_entry_and_records_sources(
    tmp_path: Path,
) -> None:
    config_path, schema_path = _write_gateway_config(tmp_path, [])
    local_config_path = tmp_path / "gateway_local.jsonc"
    local_config_path.write_text(
        json.dumps(
            {
                "config_version": 6,
                "extends": "user:gateway",
                "settings": {"gateway": {"logging":{"runtime":{"level":"warning"},"retention":{"inactive_max_bytes":1234}}}},
            }
        ),
        encoding="utf-8",
    )

    result = load_gateway_config(
        config_path=config_path,
        entry_path=local_config_path,
        schema_path=schema_path,
    )

    assert result.payload["logging"]["runtime"]["level"] == "warning"
    assert result.payload["logging"]["retention"]["inactive_max_bytes"] == 1234
    assert gateway_config_policy().activation_scope_for(("/logging/retention/inactive_max_bytes",)) == "current"
    assert result.source_paths == (
        Path("configs/gateway_inline.jsonc").resolve(),
        config_path,
        local_config_path,
    )
    assert [source.layer for source in result.source_details] == [
        "inline",
        "user",
        "user_local",
    ]
    assert result.source_details[-1].loaded is True


@pytest.mark.asyncio
async def test_gateway_config_sources_endpoint_exposes_effective_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, schema_path = _write_gateway_config(tmp_path, [])
    local_config_path = tmp_path / "gateway_local.jsonc"
    local_config_path.write_text(
        json.dumps({"config_version": 6, "extends": "user:gateway", "settings": {"gateway": {"logging": {"runtime": {"level": "debug"}}}}}),
        encoding="utf-8",
    )
    config = load_gateway_config(config_path=config_path, entry_path=local_config_path, schema_path=schema_path)
    monkeypatch.setattr(
        "app.gateway.routes.health_config.load_gateway_config", lambda: config
    )

    response = await gateway_config_sources(
        # state 上无 gateway_state，等价于拆分前模块级 app 的初始状态，
        # 走 load_gateway_config() 分支（已被 monkeypatch）。
        request=SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace())),
        auth=GatewayAuthContext(kind="local"),
        target=None,
        request_id="req-gateway-config-sources",
    )

    assert isinstance(response, APIResponse)
    assert response.request_id == "req-gateway-config-sources"
    assert response.data is not None
    assert response.data.schema_uri.startswith("boxteam://inline/")
    assert response.data.schema_uri.endswith("/resources/config/gateway_schema")
    body = response.model_dump_json()
    assert str(tmp_path) not in body
    assert '"path"' not in body
    assert '"schema_path"' not in body
    assert [source.layer for source in response.data.sources] == [
        "inline",
        "user",
        "user_local",
    ]
    assert response.data.sources[1].loaded is True
    assert response.data.policy_manifest
    assert response.data.sources[0].uri.startswith("boxteam://inline/")
    assert response.data.sources[0].uri.endswith("/resources/config/gateway_inline")
    assert response.data.sources[1].uri.endswith("/resources/config/gateway_mutable_override")
    assert response.data.sources[2].uri.endswith("/resources/config/gateway_local_mutable_override")
    assert response.data.sources[0].layer == "inline"
    assert response.data.sources[0].precedence == 0
    assert response.data.sources[0].source_key == "inline:0"
    assert response.data.sources[1].layer == "user"
    assert response.data.sources[1].precedence == 1
    assert response.data.sources[2].layer == "user_local"
    assert response.data.sources[2].precedence == 2


@pytest.mark.asyncio
async def test_gateway_config_sources_schema_uri_only_for_release_inline_schema(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非发行包 gateway schema MUST NOT 编 inline URI：返回 null 且端点不崩。

    改前实现直接以 `config.schema_path.stem` 编 inline URI，点号 stem 会抛
    `ResourceUriGrammarError` 令端点 500，普通自定义 schema 会被谎报成 inline 来源。
    """

    config_path, schema_path = _write_gateway_config(tmp_path, [])
    config = load_gateway_config(config_path=config_path, schema_path=schema_path)

    for custom_name in ("my.company.schema.jsonc", "custom_gateway_schema.jsonc"):
        custom_schema = tmp_path / custom_name
        custom_schema.write_text(
            json.dumps(
                {
                    "type": "object",
                    "properties": {"config_version": {"type": "integer"}},
                    "required": ["config_version"],
                }
            ),
            encoding="utf-8",
        )
        non_inline = replace(config, schema_path=custom_schema)
        monkeypatch.setattr(
            "app.gateway.routes.health_config.load_gateway_config",
            lambda cfg=non_inline: cfg,
        )

        response = await gateway_config_sources(
            request=SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace())),
            auth=GatewayAuthContext(kind="local"),
            target=None,
            request_id="req-gateway-custom-schema",
        )

        assert isinstance(response, APIResponse)
        assert response.data is not None
        assert response.data.schema_uri is None
        assert str(tmp_path) not in response.model_dump_json()
        assert '"path"' not in response.model_dump_json()
        assert '"schema_path"' not in response.model_dump_json()


def test_gateway_loader_does_not_read_workspace_configuration(tmp_path: Path) -> None:
    config_path, schema_path = _write_gateway_config(tmp_path / "home", [])
    workspace_config = tmp_path / "workspace" / ".boxteam" / "workspace.jsonc"
    workspace_config.parent.mkdir(parents=True)
    workspace_config.write_text(
        '{"gateway": {"workspaces": "invalid"}}\n',
        encoding="utf-8",
    )

    assert (
        load_gateway_config(
            config_path=config_path,
            schema_path=schema_path,
        ).workspaces
        == ()
    )


def test_resolve_gateway_relative_path_uses_installed_config_directory(
    tmp_path: Path,
) -> None:
    assert (
        resolve_gateway_path(
            "keys/gateway_ed25519",
            config_root=tmp_path,
        )
        == (tmp_path / "keys" / "gateway_ed25519").resolve()
    )


def test_gateway_config_registers_reachable_json_sources_in_sqlite(tmp_path: Path) -> None:
    config_path, schema_path = _write_gateway_config(tmp_path, [])
    local_config_path = tmp_path / "gateway_local.jsonc"
    local_config_path.write_text(
        json.dumps({"config_version": 6, "extends": "user:gateway", "settings": {"gateway": {"logging": {"runtime": {"level": "debug"}}}}}),
        encoding="utf-8",
    )
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        config = load_gateway_config(
            config_path=config_path,
            schema_path=schema_path,
            local_config_path=local_config_path,
            entry_path=local_config_path,
            state_store=state,
        )
        assert config.payload["logging"]["runtime"]["level"] == "debug"
        # config 来源层只以权威 config_source_layers 为唯一载体；gateway_config
        # 不再镜像这些来源层 key。
        assert state.get_source_layer("gateway_mutable_override") is not None
        assert state.get_source_layer("gateway_local_mutable_override") is not None
        assert state.get_config("gateway_mutable_override") is None
        assert state.get_config("gateway_local_mutable_override") is None
        assert not config_path.with_name("gateway.jsonc.migrated.bak").exists()
        assert not local_config_path.with_name("gateway_local.jsonc.migrated.bak").exists()
    finally:
        state.close()


def test_gateway_source_layer_consistent_across_read_paths(tmp_path: Path) -> None:
    """D-A2：gateway 可变 override 层在有/无 state store 两条路径 MUST 报同一 layer。

    `_gateway_source_detail`（有 store）此前硬编码 `layer="sqlite"`，而无 store 分支报
    `user`/`user_local`，同一 source_key 两条路径给出两套层名。本用例锁定两路一致。
    """

    config_path, schema_path = _write_gateway_config(tmp_path, [])
    local_config_path = tmp_path / "gateway_local.jsonc"
    local_config_path.write_text(
        json.dumps({"config_version": 6, "extends": "user:gateway", "settings": {"gateway": {"logging": {"runtime": {"level": "debug"}}}}}),
        encoding="utf-8",
    )

    expected = {
        "inline": 0,
        "user": 1,
        "user_local": 2,
    }

    # 无 state store 路径。
    without_store = load_gateway_config(
        config_path=config_path,
        schema_path=schema_path,
        local_config_path=local_config_path,
        entry_path=local_config_path,
    )
    without_map = {
        source.layer: source.precedence for source in without_store.source_details
    }
    assert without_map == expected
    assert "sqlite" not in without_map

    # 有 state store 路径（命中 `_gateway_source_detail`）。
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        with_store = load_gateway_config(
            config_path=config_path,
            schema_path=schema_path,
            local_config_path=local_config_path,
            entry_path=local_config_path,
            state_store=state,
        )
    finally:
        state.close()
    with_map = {source.layer: source.precedence for source in with_store.source_details}
    assert with_map == expected
    # D-A2 定点：可变 override 层 MUST NOT 被有损改写成 `sqlite`。
    assert "sqlite" not in with_map


@pytest.mark.parametrize(
    "source_key",
    ("active_snapshot", "pending_snapshot", "sqlite:1"),
)
def test_gateway_persisted_source_details_reject_non_source_layers(
    source_key: str,
) -> None:
    with pytest.raises(ValueError, match="baseline layer 无效"):
        _gateway_persisted_source_details(
            {
                source_key: {
                    "uri": None,
                    "presence": "present",
                    "layer_revision": None,
                    "layer_digest": None,
                    "source_generation": None,
                }
            }
        )


def test_gateway_persisted_source_details_restores_actual_chain_precedence() -> None:
    details = _gateway_persisted_source_details(
        {
            "gateway_local_mutable_override": {
                "uri": "boxteam://user/local/resources/config/gateway_local_mutable_override",
                "presence": "present",
                "layer": "user_local",
                "precedence": 2,
                "document": {"config_version": 6, "extends": "user:gateway", "settings": {}},
                "layer_revision": 3,
                "layer_digest": "digest-local",
                "source_generation": 4,
            },
            "inline:0": {
                "uri": "boxteam://inline/distribution/resources/config/gateway_inline",
                "presence": "present",
                "layer": "inline",
                "precedence": 0,
                "document": {"config_version": 6, "settings": {"gateway": {}}},
                "layer_revision": None,
                "layer_digest": None,
                "source_generation": None,
            },
            "gateway_mutable_override": {
                "uri": "boxteam://user/local/resources/config/gateway_mutable_override",
                "presence": "present",
                "layer": "user",
                "precedence": 1,
                "document": {"config_version": 6, "extends": "builtin:gateway", "settings": {}},
                "layer_revision": 2,
                "layer_digest": "digest-user",
                "source_generation": 4,
            },
        }
    )

    assert [(source.layer, source.precedence) for source in details] == [
        ("inline", 0),
        ("user", 1),
        ("user_local", 2),
    ]
    assert [source.presence for source in details] == ["present", "present", "present"]
    assert [source.loaded for source in details] == [True, True, True]
    assert details[2].layer_revision == 3
    assert details[2].source_generation == 4


def test_gateway_persisted_source_details_rejects_empty_baseline() -> None:
    with pytest.raises(ValueError, match="来源基线不能为空"):
        _gateway_persisted_source_details({})


@pytest.mark.parametrize("version", [1, 4])
def test_old_gateway_versions_require_explicit_migration(tmp_path: Path, version: int) -> None:
    config_path, schema_path = _write_gateway_config(
        tmp_path,
        [{
            "kind": "remote_gateway",
            "host": "remote.example.com",
            "username": "developer",
            "private_key_path": "keys/id_ed25519",
        }],
    )
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    payload["config_version"] = version
    config_path.write_text(json.dumps(payload), encoding="utf-8")
    original = config_path.read_bytes()
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        with pytest.raises(ConfigNodeValidationError, match="JSON schema const"):
            load_gateway_config(
                config_path=config_path,
                schema_path=schema_path,
                state_store=state,
            )
        assert config_path.read_bytes() == original
        assert state.get_config("gateway_connection_ids") is None
    finally:
        state.close()


def test_current_gateway_connection_id_is_stable_without_file_rewrite(
    tmp_path: Path,
) -> None:
    config_path, schema_path = _write_gateway_config(
        tmp_path,
        [{
            "kind": "remote_gateway",
            "host": "remote.example.com",
            "username": "developer",
            "private_key_path": "keys/id_ed25519",
        }],
    )
    original = config_path.read_bytes()
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        first = load_gateway_config(
            config_path=config_path,
            schema_path=schema_path,
            state_store=state,
        )
        identity = first.workspaces[0].connection_id
        assert identity
        assert config_path.read_bytes() == original
        state.close()

        state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
        second = load_gateway_config(
            config_path=config_path,
            schema_path=schema_path,
            state_store=state,
        )
        assert second.workspaces[0].connection_id == identity
        assert config_path.read_bytes() == original
    finally:
        state.close()


def test_gateway_startup_without_ref_uses_persisted_active_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, schema_path = _write_gateway_config(tmp_path, [])
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        initial = load_gateway_config(
            config_path=config_path,
            schema_path=schema_path,
            state_store=state,
            gateway_id="gateway-test",
        )
        service = GatewayConfigReloadService(
            state_store=state,
            config=initial,
            config_path=config_path,
            local_config_path=tmp_path / "gateway_local.jsonc",
            schema_path=schema_path,
            gateway_id="gateway-test",
        )
        service.initialize_active_snapshot()
        next_manifest = tmp_path / "next-runtime-manifest.json"
        next_manifest.write_text('{"distribution":"standalone","version":"0.0.23"}', encoding="utf-8")
        monkeypatch.setenv("BOXTEAM_RUNTIME_MANIFEST", str(next_manifest))
        _replace_gateway_settings(config_path, {"logging": {"runtime": {"level": "debug"}}})
        monkeypatch.delenv("BOXTEAM_CONFIG_CANDIDATE_REF", raising=False)
        restored = load_gateway_config(
            config_path=config_path,
            schema_path=schema_path,
            state_store=state,
            startup=True,
            gateway_id="gateway-test",
        )
        assert restored.revision == initial.revision
        assert restored.payload["logging"]["runtime"]["level"] == initial.payload["logging"]["runtime"]["level"]
        assert [
            (source.layer, source.precedence) for source in restored.source_details
        ] == [("inline", 0), ("user", 1)]
        assert [source.presence for source in restored.source_details] == ["present", "present"]
        active = state.get_active_config_snapshot("gateway")
        assert active is not None
        for source in restored.source_details:
            baseline = active.source_baseline[source.source_key]
            assert isinstance(baseline, dict)
            assert source.uri == baseline["uri"]
            assert source.presence == baseline["presence"]
            assert source.layer_revision == baseline["layer_revision"]
            assert source.layer_digest == baseline["layer_digest"]
            assert source.source_generation == baseline["source_generation"]
        assert all(
            source.source_key not in {"active_snapshot", "pending_snapshot"}
            for source in restored.source_details
        )
    finally:
        state.close()


@pytest.mark.asyncio
async def test_gateway_pending_startup_loads_exact_candidate_and_promotes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, schema_path = _write_gateway_config(tmp_path, [])
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        initial = load_gateway_config(
            config_path=config_path,
            schema_path=schema_path,
            state_store=state,
            gateway_id="gateway-test",
        )
        service = GatewayConfigReloadService(
            state_store=state,
            config=initial,
            config_path=config_path,
            local_config_path=tmp_path / "gateway_local.jsonc",
            schema_path=schema_path,
            gateway_id="gateway-test",
        )
        service.initialize_active_snapshot()
        state.record_gateway_runtime_generation(
            generation_id="gateway-bootstrap",
            process_id=100,
            loaded_source="active",
            candidate_id=None,
            active_revision=1,
            pending_revision=None,
            candidate_digest=None,
            effective_digest=initial.revision,
            secret_binding_digest="bootstrap-secret-digest",
            fencing_token=None,
            listener_state="serving",
            state="active",
        )
        _replace_gateway_settings(config_path, {
            "runtime": {"gateway": {"process": {"health": {"poll_interval_seconds": 1}}}},
        })
        await service.reload()
        pending_status = service.status()
        assert pending_status.candidate_ref is not None
        intent = state.get_gateway_restart_intent(
            candidate_ref=pending_status.candidate_ref
        )
        assert intent is not None
        monkeypatch.delenv("BOXTEAM_CONFIG_CANDIDATE_REF", raising=False)
        monkeypatch.delenv("BOXTEAM_CONFIG_GENERATION", raising=False)
        monkeypatch.delenv("BOXTEAM_CONFIG_FENCING_TOKEN", raising=False)
        crash_recovered = load_gateway_config(
            config_path=config_path,
            schema_path=schema_path,
            state_store=state,
            startup=True,
            gateway_id="gateway-test",
        )
        assert crash_recovered.revision == initial.revision
        assert (
            state.get_pending_config_candidate(config_domain="gateway").state
            == "pending_restart"
        )
        monkeypatch.setenv("BOXTEAM_CONFIG_CANDIDATE_REF", pending_status.candidate_ref)
        monkeypatch.setenv("BOXTEAM_CONFIG_GENERATION", intent.target_generation)
        monkeypatch.setenv("BOXTEAM_CONFIG_FENCING_TOKEN", intent.fencing_token)
        restored = load_gateway_config(
            config_path=config_path,
            schema_path=schema_path,
            state_store=state,
            startup=True,
            gateway_id="gateway-test",
        )
        assert restored.revision != initial.revision
        assert restored.payload["runtime"] != initial.payload.get("runtime")
        assert [
            (source.layer, source.precedence) for source in restored.source_details
        ] == [("inline", 0), ("user", 1)]
        assert [source.presence for source in restored.source_details] == ["present", "present"]
        pending = state.get_pending_config_candidate(config_domain="gateway")
        assert pending is not None
        for source in restored.source_details:
            baseline = pending.source_baseline[source.source_key]
            assert isinstance(baseline, dict)
            assert source.uri == baseline["uri"]
            assert source.presence == baseline["presence"]
            assert source.layer_revision == baseline["layer_revision"]
            assert source.layer_digest == baseline["layer_digest"]
            assert source.source_generation == baseline["source_generation"]
        assert all(
            source.source_key not in {"active_snapshot", "pending_snapshot"}
            for source in restored.source_details
        )
        restarted_service = GatewayConfigReloadService(
            state_store=state,
            config=restored,
            config_path=config_path,
            local_config_path=tmp_path / "gateway_local.jsonc",
            schema_path=schema_path,
            gateway_id="gateway-test",
        )
        restarted_service.begin_pending_restart(
            candidate_ref=pending_status.candidate_ref
        )
        proof = restarted_service.build_pending_restart_health_proof(
            candidate_ref=pending_status.candidate_ref,
            generation=intent.target_generation,
            consumer_health_digests=_gateway_consumer_health_digests(),
        )
        assert proof["consumer_health_digests"] == _gateway_consumer_health_digests()
        pending = state.get_pending_config_candidate(config_domain="gateway")
        claim = state.get_config_apply_claim(config_domain="gateway")
        assert pending is not None
        assert claim is not None
        state.record_gateway_runtime_generation(
            generation_id=intent.target_generation,
            process_id=101,
            loaded_source="pending",
            candidate_id=pending.candidate_id,
            active_revision=(
                state.get_active_config_snapshot("gateway").active_revision
            ),
            pending_revision=pending.pending_revision,
            candidate_digest=pending.candidate_digest,
            effective_digest=pending.effective_digest,
            secret_binding_digest=proof["secret_binding_digest"],
            fencing_token=claim.fencing_token,
            listener_state="reserved",
            state="healthy",
            health_proof=proof,
        )
        state.update_gateway_runtime_generation(
            generation_id="gateway-bootstrap",
            expected_state="active",
            state="active",
            listener_state="draining",
        )
        with pytest.raises(ConfigConflictError, match="完整 consumer"):
            restarted_service.record_pending_restart_proof(
                candidate_ref=pending_status.candidate_ref,
                health_proof={
                    **proof,
                    "consumer_health_digests": {
                        "health-controller": "a" * 64,
                    },
                },
            )
        with pytest.raises(ConfigConflictError, match="health proof"):
            restarted_service.record_pending_restart_proof(
                candidate_ref=pending_status.candidate_ref,
                health_proof={
                    **proof,
                    "consumer_health_digests": {"health-controller": "b" * 64},
                },
            )
        promoted = restarted_service.record_pending_restart_proof(
            candidate_ref=pending_status.candidate_ref,
            health_proof=proof,
        )
        assert promoted.effective_digest == restored.revision
        assert (
            state.get_gateway_restart_intent(
                candidate_ref=pending_status.candidate_ref
            ).state
            == "active"
        )
        assert (
            state.get_pending_config_candidate(config_domain="gateway").state
            == "active"
        )
        promoted_status = restarted_service.status()
        assert promoted_status.state == "active"
        assert promoted_status.pending_revision is None
        assert promoted_status.candidate_id is None
        assert promoted_status.candidate_ref is None
        assert promoted_status.attempt_id is None
        assert promoted_status.apply_id is None
        promoted_generation = state.get_gateway_runtime_generation(
            generation_id=intent.target_generation
        )
        old_generation = state.get_gateway_runtime_generation(
            generation_id="gateway-bootstrap"
        )
        assert promoted_generation is not None
        assert old_generation is not None
        assert promoted_generation.state == "active"
        assert promoted_generation.listener_state == "serving"
        assert old_generation.state == "active"
        assert old_generation.listener_state == "draining"
    finally:
        state.close()


@pytest.mark.asyncio
async def test_gateway_config_reload_promotes_ui_candidate_and_emits_event(
    tmp_path: Path,
) -> None:
    config_path, schema_path = _write_gateway_config(tmp_path, [])
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        initial = load_gateway_config(
            config_path=config_path,
            schema_path=schema_path,
            state_store=state,
            gateway_id="gateway-test",
        )
        service = GatewayConfigReloadService(
            state_store=state,
            config=initial,
            config_path=config_path,
            local_config_path=tmp_path / "gateway_local.jsonc",
            schema_path=schema_path,
            gateway_id="gateway-test",
        )
        service.initialize_active_snapshot()
        claims_during_cleanup = []

        def observe_claim_during_cleanup(_released: object) -> None:
            claims_during_cleanup.append(state.get_config_apply_claim(config_domain="gateway"))

        service._remove_released_plugin_private_inputs = observe_claim_during_cleanup
        _replace_gateway_settings(config_path, {"logging": {"runtime": {"level": "debug"}}})
        await service.reload()
        assert len(claims_during_cleanup) == 1
        assert claims_during_cleanup[0] is not None
        assert state.get_config_apply_claim(config_domain="gateway") is None
        status = service.status()
        assert status.state == "active"
        assert status.restart_required is False
        assert status.revision != initial.revision
        assert status.pending_revision is None
        assert status.candidate_id is None
        assert status.candidate_ref is None
        assert status.attempt_id is None
        assert status.apply_id is None
        assert [event.result for event in service.list_events()] == ["applied"]
    finally:
        state.close()


@pytest.mark.asyncio
async def test_gateway_config_reload_compensates_runtime_apply_on_promotion_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    runtime_apply_result_factory,
) -> None:
    config_path, schema_path = _write_gateway_config(tmp_path, [])
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    applied: list[tuple[str, str]] = []

    async def on_runtime_config(candidate, previous, fencing_token, fence_check):
        assert fencing_token
        fence_check()
        applied.append(("apply", candidate.revision))

        async def rollback() -> None:
            applied.append(("rollback", previous.revision))

        return runtime_apply_result_factory(rollback)

    try:
        initial = load_gateway_config(
            config_path=config_path,
            schema_path=schema_path,
            state_store=state,
            gateway_id="gateway-test",
        )
        service = GatewayConfigReloadService(
            state_store=state,
            config=initial,
            config_path=config_path,
            local_config_path=tmp_path / "gateway_local.jsonc",
            schema_path=schema_path,
            gateway_id="gateway-test",
            on_runtime_config=on_runtime_config,
        )
        service.initialize_active_snapshot()
        _replace_gateway_settings(config_path, {"logging": {"runtime": {"level": "debug"}}})

        def reject_promotion(*args, **kwargs):
            raise ConfigConflictError("模拟 promotion CAS 冲突")

        monkeypatch.setattr(state, "promote_active_config_snapshot", reject_promotion)
        with pytest.raises(ConfigConflictError, match="stage=promotion") as failure:
            await service.reload()
        assert isinstance(failure.value.__cause__, ConfigConflictError)
        assert str(failure.value.__cause__) == "模拟 promotion CAS 冲突"

        assert [item[0] for item in applied] == ["apply", "rollback"]
        assert applied[0][1] != initial.revision
        assert applied[1][1] == initial.revision
        active = state.get_active_config_snapshot("gateway")
        pending = state.get_pending_config_candidate(config_domain="gateway")
        assert active is not None
        assert pending is not None
        assert active.effective_digest == initial.revision
        assert pending.state == "conflict"
        assert pending.last_apply_id is not None
        journal = state.get_config_apply_journal(apply_id=pending.last_apply_id)
        assert journal is not None
        assert journal.state == "compensated"
        assert {
            (str(effect.get("resource")), str(effect.get("action")))
            for effect in journal.side_effects
        } == {
            ("gateway-runtime-config", "apply"),
            ("gateway-runtime-config", "rollback"),
        }
    finally:
        state.close()


@pytest.mark.asyncio
async def test_gateway_config_reload_keeps_old_active_for_runtime_pending(
    tmp_path: Path,
) -> None:
    config_path, schema_path = _write_gateway_config(tmp_path, [])
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        initial = load_gateway_config(
            config_path=config_path,
            schema_path=schema_path,
            state_store=state,
            gateway_id="gateway-test",
        )
        service = GatewayConfigReloadService(
            state_store=state,
            config=initial,
            config_path=config_path,
            local_config_path=tmp_path / "gateway_local.jsonc",
            schema_path=schema_path,
            gateway_id="gateway-test",
        )
        service.initialize_active_snapshot()
        _replace_gateway_settings(config_path, {
            "runtime": {"gateway": {"process": {"health": {"poll_interval_seconds": 1}}}},
        })
        await service.reload()
        status = service.status()
        assert status.state == "pending_restart"
        assert status.restart_required is True
        active = state.get_active_config_snapshot("gateway")
        pending = state.get_pending_config_candidate(config_domain="gateway")
        assert active is not None
        assert pending is not None
        assert active.effective_digest == initial.revision
        assert pending.state == "pending_restart"
        assert status.candidate_ref is not None
        with closing(state.connection()) as connection:
            persisted = dict(connection.execute("SELECT * FROM config_pending_candidate").fetchone())
        assert "persistence_location" not in persisted
        assert str(state.path) not in json.dumps(persisted)
        restart_intent = state.get_gateway_restart_intent(
            candidate_ref=status.candidate_ref
        )
        assert restart_intent is not None
        assert restart_intent.candidate_id == pending.candidate_id
        assert (
            service.load_pending_candidate(
                candidate_ref=status.candidate_ref
            ).candidate_id
            == pending.candidate_id
        )
        assert [event.result for event in service.list_events()] == ["restart_required"]
        failed_status = service.record_pending_restart_failure(
            candidate_ref=status.candidate_ref,
            target_generation=restart_intent.target_generation,
            fencing_token=restart_intent.fencing_token,
            error=RuntimeError("新 Gateway generation 健康检查失败"),
        )
        assert failed_status.state == "recovery_required"
        failed_intent = state.get_gateway_restart_intent(
            candidate_ref=status.candidate_ref
        )
        assert failed_intent is not None
        assert failed_intent.state == "recovery_required"
        retried_status = service.retry_pending_restart(
            candidate_ref=status.candidate_ref
        )
        assert retried_status.state == "pending_restart"
        retried_intent = state.get_gateway_restart_intent(
            candidate_ref=status.candidate_ref
        )
        assert retried_intent is not None
        assert retried_intent.state == "pending"
        assert retried_intent.fencing_token != failed_intent.fencing_token
    finally:
        state.close()


@pytest.mark.asyncio
async def test_gateway_pending_restart_failure_rejects_stale_startup_contract(
    tmp_path: Path,
) -> None:
    config_path, schema_path = _write_gateway_config(tmp_path, [])
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        initial = load_gateway_config(
            config_path=config_path,
            schema_path=schema_path,
            state_store=state,
            gateway_id="gateway-test",
        )
        service = GatewayConfigReloadService(
            state_store=state,
            config=initial,
            config_path=config_path,
            local_config_path=tmp_path / "gateway_local.jsonc",
            schema_path=schema_path,
            gateway_id="gateway-test",
        )
        service.initialize_active_snapshot()
        _replace_gateway_settings(config_path, {
            "runtime": {"gateway": {"process": {"health": {"poll_interval_seconds": 1}}}},
        })
        await service.reload()
        candidate_ref = service.status().candidate_ref
        assert candidate_ref is not None
        intent = state.get_gateway_restart_intent(candidate_ref=candidate_ref)
        assert intent is not None
        pending_before = state.get_pending_config_candidate(config_domain="gateway")
        assert pending_before is not None
        event_count = len(service.list_events())

        for generation, fencing_token in (
            (f"stale-{intent.target_generation}", intent.fencing_token),
            (intent.target_generation, "stale-fencing-token"),
        ):
            with pytest.raises(ConfigConflictError):
                service.record_pending_restart_failure(
                    candidate_ref=candidate_ref,
                    target_generation=generation,
                    fencing_token=fencing_token,
                    error=RuntimeError("迟到的 Gateway generation 失败回报"),
                )

        unchanged_intent = state.get_gateway_restart_intent(
            candidate_ref=candidate_ref
        )
        unchanged_pending = state.get_pending_config_candidate(
            config_domain="gateway",
            candidate_id=intent.candidate_id,
        )
        assert unchanged_intent is not None
        assert unchanged_intent.state == "pending"
        assert unchanged_intent.last_error is None
        assert unchanged_pending is not None
        assert unchanged_pending.state == "pending_restart"
        assert unchanged_pending.last_error == pending_before.last_error
        assert len(service.list_events()) == event_count

        failed_status = service.record_pending_restart_failure(
            candidate_ref=candidate_ref,
            target_generation=intent.target_generation,
            fencing_token=intent.fencing_token,
            error=RuntimeError("匹配契约的 Gateway generation 失败回报"),
        )
        assert failed_status.state == "recovery_required"
        recovery_event = service.list_events()[-1]
        assert recovery_event.result == "recovery_required"
        assert recovery_event.idempotency_key == pending_before.idempotency_key
    finally:
        state.close()


@pytest.mark.asyncio
async def test_gateway_recovery_pending_requires_matching_proof_before_resolve(
    tmp_path: Path,
) -> None:
    config_path, schema_path = _write_gateway_config(tmp_path, [])
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        initial = load_gateway_config(
            config_path=config_path,
            schema_path=schema_path,
            state_store=state,
            gateway_id="gateway-test",
        )
        service = GatewayConfigReloadService(
            state_store=state,
            config=initial,
            config_path=config_path,
            local_config_path=tmp_path / "gateway_local.jsonc",
            schema_path=schema_path,
            gateway_id="gateway-test",
        )
        service.initialize_active_snapshot()
        state.record_gateway_runtime_generation(
            generation_id="gateway-bootstrap",
            process_id=100,
            loaded_source="active",
            candidate_id=None,
            active_revision=1,
            pending_revision=None,
            candidate_digest=None,
            effective_digest=initial.revision,
            secret_binding_digest="bootstrap-secret-digest",
            fencing_token=None,
            listener_state="serving",
            state="active",
        )
        _replace_gateway_settings(config_path, {
            "runtime": {"gateway": {"process": {"health": {"poll_interval_seconds": 1}}}},
        })
        await service.reload()
        pending = state.get_pending_config_candidate(config_domain="gateway")
        assert pending is not None
        candidate_ref = service.status().candidate_ref
        assert candidate_ref is not None
        restart_intent = state.get_gateway_restart_intent(
            candidate_ref=candidate_ref
        )
        assert restart_intent is not None
        service.record_pending_restart_failure(
            candidate_ref=candidate_ref,
            target_generation=restart_intent.target_generation,
            fencing_token=restart_intent.fencing_token,
            error=RuntimeError("新 generation 启动失败"),
        )
        failed_intent = state.get_gateway_restart_intent(candidate_ref=candidate_ref)
        assert failed_intent is not None
        assert failed_intent.state == "recovery_required"

        proof = service.build_pending_restart_health_proof(
            candidate_ref=candidate_ref,
            generation=failed_intent.target_generation,
            consumer_health_digests=_gateway_consumer_health_digests(),
        )
        wrong_proof = {**proof, "effective_digest": "wrong"}
        with pytest.raises(ConfigConflictError, match="health proof"):
            service.resolve_pending_restart(
                candidate_ref=candidate_ref,
                health_proof=wrong_proof,
            )
        assert (
            state.get_gateway_restart_intent(candidate_ref=candidate_ref).state
            == "recovery_required"
        )
        assert (
            state.get_pending_config_candidate(config_domain="gateway").state
            == "recovery_required"
        )

        service.begin_pending_restart(candidate_ref=candidate_ref)
        retry_claim = state.get_config_apply_claim(config_domain="gateway")
        assert retry_claim is not None
        state.record_gateway_runtime_generation(
            generation_id=failed_intent.target_generation,
            process_id=102,
            loaded_source="pending",
            candidate_id=pending.candidate_id,
            active_revision=(
                state.get_active_config_snapshot("gateway").active_revision
            ),
            pending_revision=pending.pending_revision,
            candidate_digest=pending.candidate_digest,
            effective_digest=pending.effective_digest,
            secret_binding_digest=proof["secret_binding_digest"],
            fencing_token=retry_claim.fencing_token,
            listener_state="reserved",
            state="healthy",
            health_proof=proof,
        )
        service.resolve_pending_restart(
            candidate_ref=candidate_ref,
            health_proof=proof,
        )
        active = state.get_active_config_snapshot("gateway")
        resolved = state.get_pending_config_candidate(config_domain="gateway")
        assert active is not None
        assert resolved is not None
        assert active.effective_digest == resolved.effective_digest
        assert resolved.state == "active"
        assert [event.result for event in service.list_events()] == [
            "restart_required",
            "recovery_required",
            "applied",
        ]
    finally:
        state.close()


@pytest.mark.asyncio
async def test_gateway_pending_discard_requires_safe_active_baseline(
    tmp_path: Path,
) -> None:
    config_path, schema_path = _write_gateway_config(tmp_path, [])
    state = GatewayStateStore(path=tmp_path / "gateway.sqlite")
    try:
        initial = load_gateway_config(
            config_path=config_path,
            schema_path=schema_path,
            state_store=state,
            gateway_id="gateway-test",
        )
        service = GatewayConfigReloadService(
            state_store=state,
            config=initial,
            config_path=config_path,
            local_config_path=tmp_path / "gateway_local.jsonc",
            schema_path=schema_path,
            gateway_id="gateway-test",
        )
        service.initialize_active_snapshot()
        _replace_gateway_settings(config_path, {
            "runtime": {"gateway": {"process": {"health": {"poll_interval_seconds": 1}}}},
        })
        await service.reload()
        pending = state.get_pending_config_candidate(config_domain="gateway")
        active = state.get_active_config_snapshot("gateway")
        assert pending is not None
        assert active is not None
        candidate_ref = service.status().candidate_ref
        assert candidate_ref is not None

        with pytest.raises(ConfigConflictError, match="安全 active"):
            service.discard_pending_restart(
                candidate_ref=candidate_ref,
                expected_active_revision=active.active_revision,
                expected_active_digest="stale",
            )
        assert (
            state.get_pending_config_candidate(config_domain="gateway").state
            == "pending_restart"
        )

        status = service.discard_pending_restart(
            candidate_ref=candidate_ref,
            expected_active_revision=active.active_revision,
            expected_active_digest=active.effective_digest,
        )
        assert status.state == "discarded"
        assert status.reason is None
        assert (
            state.get_pending_config_candidate(config_domain="gateway").state
            == "discarded"
        )
        assert service.list_events()[-1].result == "discarded"
    finally:
        state.close()
